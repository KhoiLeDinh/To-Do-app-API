import hashlib
import json
from typing import Any
from fastapi import HTTPException, status
from fastapi.responses import JSONResponse
import redis

IDEMPOTENCY_TTL_SECONDS = 86400
IDEMPOTENCY_LOCK_TTL_SECONDS = 60


def hash_payload(payload_dict: dict[str, Any]) -> str:
    canonical = json.dumps(
        payload_dict,
        sort_keys=True,
        ensure_ascii=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _parse_existing_record(raw: str, payload_hash: str) -> JSONResponse:
    data = json.loads(raw)

    if data.get("payload_hash") != payload_hash:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Idempotency-Key reused with a different payload.",
        )

    if data.get("state") == "processing":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Request with this Idempotency-Key is already in progress.",
        )

    return JSONResponse(
        status_code=data["status_code"],
        content=data["response_body"],
    )


class IdempotencyGuard:
    def __init__(
        self,
        redis_client: redis.Redis | None,
        redis_key: str,
        payload_hash: str,
        lock_ttl: int = IDEMPOTENCY_LOCK_TTL_SECONDS,
        done_ttl: int = IDEMPOTENCY_TTL_SECONDS,
    ) -> None:
        self.redis_client = redis_client
        self.redis_key = redis_key
        self.payload_hash = payload_hash
        self.lock_ttl = lock_ttl
        self.done_ttl = done_ttl
        self.lock_acquired = False

    def begin(self) -> JSONResponse | None:
        """Trả về JSONResponse nếu đã có bản ghi cũ; trả None nếu được xử lý mới."""
        if self.redis_client is None:
            return None

        try:
            existing = self.redis_client.get(self.redis_key)
            if existing:
                return _parse_existing_record(existing, self.payload_hash)

            lock_data = json.dumps({
                "state": "processing",
                "payload_hash": self.payload_hash,
            })
            self.lock_acquired = bool(
                self.redis_client.set(
                    self.redis_key,
                    lock_data,
                    nx=True,
                    ex=self.lock_ttl,
                )
            )
            if not self.lock_acquired:
                raced = self.redis_client.get(self.redis_key)
                if raced:
                    return _parse_existing_record(raced, self.payload_hash)
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Request with this Idempotency-Key is already in progress.",
                )
        except redis.RedisError:
            # Fail-open: Redis gặp sự cố thì vẫn cho đi tiếp xuống DB
            self.lock_acquired = False

        return None

    def save_result(self, status_code: int, body: Any) -> None:
        if self.redis_client is None or not self.lock_acquired:
            return

        try:
            completed_data = json.dumps(
                {
                    "state": "completed",
                    "payload_hash": self.payload_hash,
                    "status_code": status_code,
                    "response_body": body,
                },
                ensure_ascii=False,
            )
            self.redis_client.set(self.redis_key, completed_data, ex=self.done_ttl)
        except redis.RedisError:
            pass

    def release(self) -> None:
        if self.redis_client is None or not self.lock_acquired:
            return

        try:
            self.redis_client.delete(self.redis_key)
        except redis.RedisError:
            pass