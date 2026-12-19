import time
import asyncio
import logging
import hashlib
import json
from typing import Any

import httpx
import jwt
from redis.asyncio import Redis
from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.core.config import settings


logger = logging.getLogger("uvicorn")


bearer_scheme = HTTPBearer(auto_error=False)


class JWKSCache:
    """
    In-memory JWKS cache.

    Why:
    - Without caching, every API request would fetch Supabase public keys.
    - With caching, JWT verification is still cryptographically valid,
      but much faster.
    """

    def __init__(self, ttl_seconds: int = 60 * 60):
        self.ttl_seconds = ttl_seconds
        self._jwks: dict[str, Any] | None = None
        self._expires_at: float = 0
        self._lock = asyncio.Lock()
        self._redis: Redis | None = None

    def _redis_client(self) -> Redis | None:
        if self._redis is None and settings.redis_url:
            try:
                self._redis = Redis.from_url(
                    settings.redis_url, decode_responses=True,
                    socket_connect_timeout=2, socket_timeout=2,
                )
            except ValueError:
                logger.warning("Redis JWKS cache URL is invalid; using process cache")
        return self._redis

    @staticmethod
    def _redis_key(base_url: str) -> str:
        fingerprint = hashlib.sha256(base_url.rstrip("/").encode()).hexdigest()[:24]
        return f"kchat:jwks:{fingerprint}"

    def _is_valid(self) -> bool:
        return self._jwks is not None and time.time() < self._expires_at

    async def get_jwks(self, force_refresh: bool = False) -> dict[str, Any]:
        if not force_refresh and self._is_valid():
            logger.info("JWKS cache hit")
            return self._jwks  # type: ignore[return-value]

        async with self._lock:
            if not force_refresh and self._is_valid():
                logger.info("JWKS cache hit (post-lock)")
                return self._jwks  # type: ignore[return-value]

            base_url = _get_supabase_base_url()
            if not base_url:
                raise RuntimeError("Supabase URL not configured")
            redis_key = self._redis_key(base_url)
            redis_client = self._redis_client()
            if redis_client is not None and not force_refresh:
                try:
                    cached = await redis_client.get(redis_key)
                    if cached:
                        jwks = json.loads(cached)
                        if isinstance(jwks, dict) and isinstance(jwks.get("keys"), list):
                            self._jwks = jwks
                            self._expires_at = time.time() + self.ttl_seconds
                            logger.info("JWKS cache hit (Redis)")
                            return jwks
                except Exception:
                    logger.warning("Redis JWKS cache unavailable; fetching from Supabase")

            logger.info("JWKS cache miss: fetching JWKS")
            jwks_url = base_url.rstrip("/") + "/auth/v1/.well-known/jwks.json"

            async with httpx.AsyncClient(timeout=10) as client:
                response = await client.get(jwks_url)
                response.raise_for_status()

            jwks = response.json()

            if "keys" not in jwks or not isinstance(jwks["keys"], list):
                raise RuntimeError("Invalid JWKS response from Supabase")

            self._jwks = jwks
            self._expires_at = time.time() + self.ttl_seconds
            if redis_client is not None:
                try:
                    await redis_client.setex(redis_key, self.ttl_seconds, json.dumps(jwks))
                except Exception:
                    logger.warning("Could not store JWKS in Redis; using process cache")

            return jwks

    async def get_signing_key(self, token: str) -> Any:
        """
        Get the public signing key matching the JWT header `kid`.
        If key is not found, refresh JWKS once. This handles key rotation.
        """

        try:
            header = jwt.get_unverified_header(token)
        except jwt.InvalidTokenError as exc:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid token header",
            ) from exc

        kid = header.get("kid")
        alg = header.get("alg")

        if not kid:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Token missing key id",
            )

        if alg not in {"RS256", "ES256"}:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Unsupported token algorithm",
            )

        jwks = await self.get_jwks()

        key_dict = self._find_key(jwks, kid)

        if key_dict is None:
            # Supabase may have rotated signing keys.
            jwks = await self.get_jwks(force_refresh=True)
            key_dict = self._find_key(jwks, kid)

        if key_dict is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Signing key not found",
            )

        return jwt.PyJWK.from_dict(key_dict).key

    @staticmethod
    def _find_key(jwks: dict[str, Any], kid: str) -> dict[str, Any] | None:
        for key in jwks.get("keys", []):
            if key.get("kid") == kid:
                return key
        return None


jwks_cache = JWKSCache(ttl_seconds=60 * 60)


async def close_jwks_cache() -> None:
    if jwks_cache._redis is not None:
        await jwks_cache._redis.aclose()
        jwks_cache._redis = None


def _get_supabase_base_url() -> str | None:
    return (
        settings.supabase_url
        or settings.next_public_supabase_url
        or None
    )


def _get_supabase_anon_key() -> str | None:
    return (
        settings.supabase_anon_key
        or settings.next_public_supabase_anon_key
        or None
    )


async def _verify_supabase_user_via_http(token: str) -> dict[str, Any] | None:
    base_url = _get_supabase_base_url()
    anon_key = _get_supabase_anon_key()

    if not base_url or not anon_key:
        return None

    logger.info("Auth fallback: verifying via Supabase user endpoint")

    user_endpoint = base_url.rstrip("/") + "/auth/v1/user"

    try:
        async with httpx.AsyncClient(timeout=10) as client:
            response = await client.get(
                user_endpoint,
                headers={
                    "Authorization": f"Bearer {token}",
                    "apikey": anon_key,
                },
            )
    except httpx.HTTPError:
        return None

    if response.status_code != 200:
        return None

    payload = response.json() if response.content else {}

    if not isinstance(payload, dict):
        return None

    if not payload.get("id") or payload.get("role") != "authenticated":
        return None

    return payload


async def _verify_supabase_user_via_jwt(token: str) -> dict[str, Any]:
    base_url = _get_supabase_base_url()

    if not base_url:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Supabase URL not configured",
        )

    issuer = base_url.rstrip("/") + "/auth/v1"
    audience = getattr(settings, "supabase_jwt_audience", "authenticated")

    signing_key = await jwks_cache.get_signing_key(token)

    payload = jwt.decode(
        token,
        signing_key,
        algorithms=["RS256", "ES256"],
        audience=audience,
        issuer=issuer,
        options={
            "require": ["exp", "iat", "sub"],
        },
    )

    if payload.get("role") != "authenticated":
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid token role",
                            headers={"WWW-Authenticate": "Bearer"})
    if not isinstance(payload.get("sub"), str) or not payload["sub"].strip():
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid token subject",
                            headers={"WWW-Authenticate": "Bearer"})

    return payload


def _set_verified_request_identity(request: Request, user_id: str | None) -> None:
    request.state.auth_user_id = user_id
    recorder = getattr(request.state, "observability_context", None)
    if recorder is not None:
        recorder.auth_user_id = user_id


async def verify_supabase_user(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
) -> dict[str, Any]:
    """
    FastAPI dependency.

    Usage:
        @router.get("/protected")
        async def protected_route(auth_user: dict = Depends(verify_supabase_user)):
            return {"user_id": auth_user["sub"]}

    Returns:
        Decoded Supabase JWT claims.
    """

    if credentials is None or credentials.scheme.lower() != "bearer":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing bearer token",
            headers={"WWW-Authenticate": "Bearer"},
        )

    token = credentials.credentials

    try:
        claims = await _verify_supabase_user_via_jwt(token)
        _set_verified_request_identity(request, claims.get("sub"))
        return claims

    except jwt.ExpiredSignatureError as exc:
        legacy = await _verify_supabase_user_via_http(token)
        if legacy is not None:
            _set_verified_request_identity(request, legacy.get("id"))
            return legacy
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token expired",
            headers={"WWW-Authenticate": "Bearer"},
        ) from exc

    except jwt.InvalidAudienceError as exc:
        legacy = await _verify_supabase_user_via_http(token)
        if legacy is not None:
            _set_verified_request_identity(request, legacy.get("id"))
            return legacy
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid token audience",
            headers={"WWW-Authenticate": "Bearer"},
        ) from exc

    except jwt.InvalidIssuerError as exc:
        legacy = await _verify_supabase_user_via_http(token)
        if legacy is not None:
            _set_verified_request_identity(request, legacy.get("id"))
            return legacy
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid token issuer",
            headers={"WWW-Authenticate": "Bearer"},
        ) from exc

    except jwt.InvalidTokenError as exc:
        legacy = await _verify_supabase_user_via_http(token)
        if legacy is not None:
            _set_verified_request_identity(request, legacy.get("id"))
            return legacy
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid token",
            headers={"WWW-Authenticate": "Bearer"},
        ) from exc

    except httpx.HTTPError as exc:
        legacy = await _verify_supabase_user_via_http(token)
        if legacy is not None:
            _set_verified_request_identity(request, legacy.get("id"))
            return legacy
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Unable to fetch auth signing keys",
        ) from exc

    except RuntimeError as exc:
        legacy = await _verify_supabase_user_via_http(token)
        if legacy is not None:
            _set_verified_request_identity(request, legacy.get("id"))
            return legacy
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc


def get_authenticated_user_id(auth_user: dict[str, Any]) -> str:
    """
    Extract Supabase user id from verified JWT.

    In Supabase JWTs, `sub` is the user id.
    """

    user_id = auth_user.get("sub") or auth_user.get("id")

    if not user_id:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authenticated user id missing",
        )

    return str(user_id)
