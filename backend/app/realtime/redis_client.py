import logging
from typing import Any
from urllib.parse import urlsplit

import redis
import redis.asyncio as aioredis

logger = logging.getLogger(__name__)

_VALID_CERT_REQS = frozenset({"required", "optional", "none"})


def sanitize_redis_url(url: str | None) -> str | None:
    """Return scheme://host:port without exposing embedded usernames or passwords."""
    raw = (url or "").strip()
    if not raw:
        return None
    try:
        parsed = urlsplit(raw)
        scheme = parsed.scheme or "redis"
        host = parsed.hostname or "unknown-host"
        port_part = f":{parsed.port}" if parsed.port else ""
        return f"{scheme}://{host}{port_part}"
    except Exception:
        return "redis://<redacted>"


def build_redis_connection_kwargs(
    url: str,
    *,
    socket_timeout: float = 5.0,
    socket_connect_timeout: float = 5.0,
    tls_cert_reqs: str = "required",
    health_check_interval: int = 15,
) -> dict[str, Any]:
    """Build safe keyword arguments for redis-py sync and async clients."""
    kwargs: dict[str, Any] = {
        "decode_responses": True,
        "socket_timeout": max(0.5, float(socket_timeout)),
        "socket_connect_timeout": max(0.5, float(socket_connect_timeout)),
        "health_check_interval": max(0, int(health_check_interval)),
        "retry_on_timeout": True,
    }
    if url.strip().lower().startswith("rediss://"):
        normalized_reqs = (tls_cert_reqs or "required").strip().lower()
        if normalized_reqs not in _VALID_CERT_REQS:
            logger.warning("Unknown REDIS_TLS_CERT_REQS=%s; defaulting to 'required'", tls_cert_reqs)
            normalized_reqs = "required"
        # redis-py asyncio SSLContext specifically expects the string flag ("required"/"optional"/"none").
        kwargs["ssl_cert_reqs"] = normalized_reqs
    return kwargs


def create_sync_redis_client(
    url: str,
    *,
    socket_timeout: float = 5.0,
    socket_connect_timeout: float = 5.0,
    tls_cert_reqs: str = "required",
) -> redis.Redis:
    """Create a synchronous redis-py client supporting plain and TLS URLs."""
    kwargs = build_redis_connection_kwargs(
        url,
        socket_timeout=socket_timeout,
        socket_connect_timeout=socket_connect_timeout,
        tls_cert_reqs=tls_cert_reqs,
    )
    return redis.Redis.from_url(url, **kwargs)


def create_async_redis_client(
    url: str,
    *,
    socket_timeout: float = 5.0,
    socket_connect_timeout: float = 5.0,
    tls_cert_reqs: str = "required",
    health_check_interval: int = 15,
) -> aioredis.Redis:
    """Create an asyncio redis-py client supporting plain and TLS URLs."""
    kwargs = build_redis_connection_kwargs(
        url,
        socket_timeout=socket_timeout,
        socket_connect_timeout=socket_connect_timeout,
        tls_cert_reqs=tls_cert_reqs,
        health_check_interval=health_check_interval,
    )
    return aioredis.Redis.from_url(url, **kwargs)
