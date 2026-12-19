import json
import time
import uuid
from typing import Any

from redis import Redis
from redis.exceptions import RedisError

from app.core.config import settings


DEFAULT_SESSION_TTL_SECONDS = 24 * 60 * 60


class SessionStore:
    def __init__(self, ttl_seconds: int | None = None):
        if ttl_seconds is None:
            resolved_ttl = getattr(
                settings,
                "session_ttl_seconds",
                DEFAULT_SESSION_TTL_SECONDS,
            )
        else:
            resolved_ttl = ttl_seconds

        self.ttl_seconds = max(1, resolved_ttl)
        self.redis_url = settings.redis_url
        self.redis_client = None

        self._memory_store: dict[str, list[dict[str, Any]]] = {}
        self._memory_session_owners: dict[str, str] = {}

        if self.redis_url:
            try:
                self.redis_client = Redis.from_url(
                    self.redis_url,
                    decode_responses=True,
                )
                self.redis_client.ping()
            except RedisError:
                self.redis_client = None

    def create_session(
        self,
        session_id: str | None = None,
        owner_id: str | None = None,
    ) -> str:
        resolved_session_id = (session_id or "").strip() or str(uuid.uuid4())
        resolved_owner_id = (owner_id or "").strip() or None

        existing_owner = self.get_session_owner(resolved_session_id)

        if existing_owner and resolved_owner_id and existing_owner != resolved_owner_id:
            raise PermissionError("Session belongs to another user")

        if self.redis_client:
            self.redis_client.setex(
                self._session_key(resolved_session_id),
                self.ttl_seconds,
                "1",
            )

            self.redis_client.expire(
                self._messages_key(resolved_session_id),
                self.ttl_seconds,
            )

            if existing_owner:
                self.redis_client.expire(
                    self._owner_key(resolved_session_id),
                    self.ttl_seconds,
                )
            elif resolved_owner_id:
                self.redis_client.setex(
                    self._owner_key(resolved_session_id),
                    self.ttl_seconds,
                    resolved_owner_id,
                )

        else:
            self._memory_store.setdefault(resolved_session_id, [])

            if existing_owner:
                self._memory_session_owners[resolved_session_id] = existing_owner
            elif resolved_owner_id:
                self._memory_session_owners[resolved_session_id] = resolved_owner_id

        return resolved_session_id

    def append_message(self, session_id: str, role: str, content: str):
        message = {
            "role": role,
            "content": content,
            "timestamp": int(time.time()),
        }

        if self.redis_client:
            key = self._messages_key(session_id)
            self.redis_client.rpush(key, json.dumps(message))
            self._refresh_ttl(session_id)
            return

        messages = self._memory_store.setdefault(session_id, [])
        messages.append(message)

    def get_messages(
        self,
        session_id: str,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        if self.redis_client:
            key = self._messages_key(session_id)

            if limit is None:
                raw_messages = self.redis_client.lrange(key, 0, -1)
            else:
                raw_messages = self.redis_client.lrange(key, -limit, -1)

            return [json.loads(item) for item in raw_messages]

        messages = self._memory_store.get(session_id, [])

        if limit is None:
            return messages

        return messages[-limit:]

    def session_exists(self, session_id: str) -> bool:
        if self.redis_client:
            return bool(self.redis_client.exists(self._session_key(session_id)))

        return session_id in self._memory_store

    def get_session_owner(self, session_id: str) -> str | None:
        normalized_session_id = (session_id or "").strip()

        if not normalized_session_id:
            return None

        if self.redis_client:
            owner = self.redis_client.get(self._owner_key(normalized_session_id))

            if isinstance(owner, str):
                normalized_owner = owner.strip()
                return normalized_owner or None

            return None

        owner = self._memory_session_owners.get(normalized_session_id)

        if isinstance(owner, str):
            normalized_owner = owner.strip()
            return normalized_owner or None

        return None

    def set_session_owner(self, session_id: str, owner_id: str):
        normalized_session_id = (session_id or "").strip()
        normalized_owner_id = (owner_id or "").strip()

        if not normalized_session_id or not normalized_owner_id:
            return

        if self.redis_client:
            self.redis_client.setex(
                self._session_key(normalized_session_id),
                self.ttl_seconds,
                "1",
            )

            self.redis_client.expire(
                self._messages_key(normalized_session_id),
                self.ttl_seconds,
            )

            self.redis_client.setex(
                self._owner_key(normalized_session_id),
                self.ttl_seconds,
                normalized_owner_id,
            )

            return

        self._memory_store.setdefault(normalized_session_id, [])
        self._memory_session_owners[normalized_session_id] = normalized_owner_id

    def ensure_session_owner(
        self,
        session_id: str,
        owner_id: str,
        *,
        create_if_missing: bool = False,
        claim_unowned: bool = True,
    ) -> bool:
        normalized_session_id = (session_id or "").strip()
        normalized_owner_id = (owner_id or "").strip()

        if not normalized_session_id or not normalized_owner_id:
            return False

        if not self.session_exists(normalized_session_id):
            if not create_if_missing:
                return False

            self.create_session(
                session_id=normalized_session_id,
                owner_id=normalized_owner_id,
            )

            return True

        existing_owner = self.get_session_owner(normalized_session_id)

        if existing_owner is None:
            if not claim_unowned:
                return False

            self.set_session_owner(normalized_session_id, normalized_owner_id)

            return True

        if existing_owner != normalized_owner_id:
            return False

        self._refresh_ttl(normalized_session_id)
        return True

    def _refresh_ttl(self, session_id: str):
        if not self.redis_client:
            return

        normalized_session_id = (session_id or "").strip()

        if not normalized_session_id:
            return

        self.redis_client.expire(
            self._session_key(normalized_session_id),
            self.ttl_seconds,
        )

        self.redis_client.expire(
            self._messages_key(normalized_session_id),
            self.ttl_seconds,
        )

        self.redis_client.expire(
            self._owner_key(normalized_session_id),
            self.ttl_seconds,
        )

    @staticmethod
    def _messages_key(session_id: str) -> str:
        return f"chat:{session_id}:messages"

    @staticmethod
    def _session_key(session_id: str) -> str:
        return f"chat:{session_id}:session"

    @staticmethod
    def _owner_key(session_id: str) -> str:
        return f"chat:{session_id}:owner"