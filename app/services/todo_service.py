from fastapi import HTTPException, status
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session
from app.core.security import decrypt_text, encrypt_text
from app.core.time import to_utc, utcnow
from app.core.idempotency import hash_payload, IdempotencyGuard
from app.models.todo import Todo
from app.models.users import User
from app.schemas.todo import TodoCreate, TodoResponse, TodoUpdate
import json
import redis
from app.core.redis import redis_client

CACHE_TTL_SECONDS = 30

def _build_todo_list_cache_key(
        user_id: int,
        skip: int,
        limit: int,
        keyword: str | None = None,
        sort_by_deadline: bool=False
) -> str:
    kw = keyword.strip().lower() if keyword else ""
    return f"todos:user:{user_id}:skip={skip}:limit={limit}:kw={kw}:sort={sort_by_deadline}"

def _get_cached_todo(cache_key: str) -> list[TodoResponse] | None:
    try:
        raw = redis_client.get(cache_key)
        if not raw:
            return None
        data = json.loads(raw)
        return [TodoResponse.model_validate(item) for item in data]
    except redis.RedisError:
        return None

def _set_cached_todo(cache_key: str, todos: list[TodoResponse]) -> None:
    try:
        payload = json.dumps([item.model_dump(mode="json") for item in todos])
        redis_client.setex(cache_key, CACHE_TTL_SECONDS, payload)                    
    except redis.RedisError:
        pass

def _invalidate_user_todo_cache(
    user_id: int,
    client: redis.Redis | None = None,
) -> None:
    target_redis = client if client is not None else redis_client
    if target_redis is None:
        return
    try:
        pattern = f"todos:user:{user_id}:*"
        keys = list(target_redis.scan_iter(match=pattern))
        if keys:
            target_redis.delete(*keys)
    except redis.RedisError:
        pass           

def _to_todo_response(todo: Todo) -> TodoResponse:
    return TodoResponse(
        id=todo.id,
        title=decrypt_text(todo.title) or "",
        description=decrypt_text(todo.description),
        deadline=todo.deadline,
        created_at=todo.created_at,
        completed=todo.completed,
        past_deadline=todo.past_deadline,
    )

def _get_owned_todo(todo_id: int, current_user: User, db: Session) -> Todo:
    todo = db.query(Todo).filter(Todo.id == todo_id, Todo.user_id == current_user.id).first()
    if todo is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Item not found")
    return todo 

def _persist_todo_in_db(payload: TodoCreate, current_user: User, db: Session) -> Todo:
    deadline_utc = to_utc(payload.deadline)
    is_past = deadline_utc < utcnow() if deadline_utc is not None else False

    todo = Todo(
        title=encrypt_text(payload.title),
        description=encrypt_text(payload.description) if payload.description is not None else None,
        deadline=deadline_utc,
        completed=False,
        past_deadline=is_past,
        user_id=current_user.id,
    )
    db.add(todo)
    db.commit()
    db.refresh(todo)
    return todo


def create_todo_item(
    payload: TodoCreate,
    current_user: User,
    db: Session,
    redis_client: redis.Redis | None,
    idempotency_key: str | None = None,
) -> TodoResponse | JSONResponse:
    if not idempotency_key:
        created = _persist_todo_in_db(payload=payload, current_user=current_user, db=db)
        _invalidate_user_todo_cache(current_user.id, client=redis_client)
        return _to_todo_response(created)

    payload_hash = hash_payload(payload.model_dump(mode="json"))
    redis_key = f"idem:post_todos:{current_user.id}:{idempotency_key}"

    guard = IdempotencyGuard(
        redis_client=redis_client,
        redis_key=redis_key,
        payload_hash=payload_hash,
    )

    replayed = guard.begin()
    if replayed is not None:
        return replayed

    try:
        created = _persist_todo_in_db(payload=payload, current_user=current_user, db=db)
    except Exception:
        db.rollback()
        guard.release()
        raise

    _invalidate_user_todo_cache(current_user.id)
    body = _to_todo_response(created).model_dump(mode="json")
    guard.save_result(status_code=status.HTTP_201_CREATED, body=body)
    return JSONResponse(status_code=status.HTTP_201_CREATED, content=body)

def list_todo_items(
        current_user: User,
        db: Session,
        skip: int=0,
        limit: int=10,
        keyword: str | None = None,
        sort_by_deadline: bool=False,
) -> list[TodoResponse]:
    cache_key = _build_todo_list_cache_key(
        user_id=current_user.id,
        skip=skip,
        limit=limit,
        keyword=keyword,
        sort_by_deadline=sort_by_deadline
    )
    cached = _get_cached_todo(cache_key)
    if cached is not None:
        return cached
    
    query = db.query(Todo).filter(Todo.user_id == current_user.id)
    if sort_by_deadline:
        query = query.order_by(Todo.deadline.asc())
    todos = query.offset(skip).limit(limit).all()
    result: list[TodoResponse] = []

    for todo in todos:
        decrypted_title = decrypt_text(todo.title) or ""
        decrypted_description = decrypt_text(todo.description)

        if keyword:
            keyword_lower = keyword.lower()
            title_lower = decrypted_title.lower() 
            desc_lower = decrypted_description.lower() if decrypted_description is not None else ""
            if keyword_lower not in decrypted_title.lower() and keyword_lower not in desc_lower:
                continue
        result.append(
            TodoResponse(
                id=todo.id,
                title=decrypted_title,
                description=decrypted_description,
                deadline=todo.deadline,
                created_at=todo.created_at,
                completed=todo.completed,
                past_deadline=todo.past_deadline,
            )
        )
    _set_cached_todo(cache_key, result)
    return result

def update_todo_item(
        todo_id: int,
        payload: TodoUpdate,
        current_user: User,
        db: Session,
) -> TodoResponse:
    todo = _get_owned_todo(todo_id=todo_id, current_user=current_user, db=db)

    if payload.title is not None:
        todo.title = encrypt_text(payload.title)
    if payload.description is not None:
        todo.description = encrypt_text(payload.description)
    if payload.deadline is not None:
        deadline_utc = to_utc(payload.deadline)
        todo.deadline = deadline_utc
        todo.past_deadline = deadline_utc< utcnow() if deadline_utc is not None else False 
    if payload.completed is not None:
        todo.completed = payload.completed

    db.commit()
    db.refresh(todo)
    _invalidate_user_todo_cache(current_user.id, client=redis_client)
    return _to_todo_response(todo)

def delete_todo_item(
        todo_id: int,
        current_user: User,
        db: Session
) -> None:
    todo = _get_owned_todo(todo_id=todo_id, current_user=current_user, db=db)
    db.delete(todo)
    db.commit()

    _invalidate_user_todo_cache(current_user.id, client=redis_client)