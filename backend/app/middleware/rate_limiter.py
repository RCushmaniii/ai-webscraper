"""
Rate Limiting Middleware

Implements request rate limiting based on subscription tiers.
Uses Upstash Redis for distributed rate limiting (production) or in-memory for
development. The middleware targets authenticated, mutating endpoints (the
expensive write operations: crawl creation and AI analysis) and identifies the
caller from the JWT `sub` claim, falling back to client IP. Read traffic, health
checks, and static assets are never throttled so normal SPA navigation is
unaffected and we avoid a remote round-trip on every request.
"""

import asyncio
import time
import logging
from typing import Optional, Dict, Tuple
from fastapi import Request, status
from fastapi.responses import JSONResponse
import jwt

from app.core.config import settings
from app.core.rate_limits import (
    SubscriptionTier,
    get_rate_limit,
    get_tier_from_user,
    get_upgrade_message,
)

logger = logging.getLogger(__name__)

# HTTP methods that mutate state / trigger expensive work. GETs are intentionally
# excluded — a dashboard page view fires several reads and must not hit limits.
_MUTATING_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


# ============================================================================
# IN-MEMORY RATE LIMITER (Development/Simple Deployments)
# ============================================================================

class InMemoryRateLimiter:
    """
    Simple in-memory rate limiter for development.

    WARNING: This is NOT suitable for production with multiple workers!
    Use Redis-based limiter for production.
    """

    def __init__(self):
        self.storage: Dict[str, Dict[str, any]] = {}
        self.cleanup_interval = 3600  # Clean up every hour
        self.last_cleanup = time.time()

    def _cleanup_old_entries(self):
        """Remove expired entries from storage."""
        current_time = time.time()
        if current_time - self.last_cleanup > self.cleanup_interval:
            to_delete = []
            for key, data in self.storage.items():
                if current_time > data.get("reset_time", 0):
                    to_delete.append(key)

            for key in to_delete:
                del self.storage[key]

            self.last_cleanup = current_time
            logger.debug(f"Cleaned up {len(to_delete)} expired rate limit entries")

    def check_rate_limit(
        self,
        key: str,
        limit: int,
        window_seconds: int
    ) -> Tuple[bool, int, int]:
        """
        Check if request is within rate limit.

        Args:
            key: Unique identifier for the rate limit (e.g., "user:123:rpm")
            limit: Maximum number of requests allowed
            window_seconds: Time window in seconds

        Returns:
            Tuple of (allowed, current_count, reset_time)
        """
        self._cleanup_old_entries()

        current_time = time.time()
        reset_time = current_time + window_seconds

        if key not in self.storage:
            # First request
            self.storage[key] = {
                "count": 1,
                "reset_time": reset_time
            }
            return (True, 1, int(reset_time))

        data = self.storage[key]

        # Check if window has expired
        if current_time > data["reset_time"]:
            # Reset counter
            self.storage[key] = {
                "count": 1,
                "reset_time": reset_time
            }
            return (True, 1, int(reset_time))

        # Increment counter
        data["count"] += 1

        if data["count"] > limit:
            return (False, data["count"], int(data["reset_time"]))

        return (True, data["count"], int(data["reset_time"]))


# Global rate limiter instance
_rate_limiter = InMemoryRateLimiter()


# ============================================================================
# UPSTASH REDIS RATE LIMITER (Production)
# ============================================================================

class UpstashRateLimiter:
    """
    Distributed rate limiter backed by Upstash Redis (REST API).

    Uses a fixed-window counter: INCR the key on every request and set an
    EXPIRE equal to the window on the first hit. The key self-cleans when the
    window elapses, so there is no separate cleanup job. Works across multiple
    workers/instances and survives process restarts (unlike the in-memory
    limiter), which is the whole point of using it in production.
    """

    def __init__(self, url: str, token: str):
        # Imported lazily so the dependency is only required when configured.
        from upstash_redis.asyncio import Redis

        self._redis = Redis(url=url, token=token)

    async def check_rate_limit(
        self,
        key: str,
        limit: int,
        window_seconds: int,
    ) -> Tuple[bool, int, int]:
        """
        Atomically increment the window counter and report status.

        Returns:
            Tuple of (allowed, current_count, reset_epoch_seconds).

        Raises:
            Exception: Any transport/Upstash error is propagated; the caller
            (_check_window) falls back to the local limiter. It must never
            fail open: that is exactly what an attacker exploits by
            exhausting the Upstash quota (2026-12-02).
        """
        count = await self._redis.incr(key)

        # Only the first request in a window needs to arm the TTL. Anchoring the
        # window to the first hit keeps this to one round-trip on every
        # subsequent request.
        if count == 1:
            await self._redis.expire(key, window_seconds)

        reset_time = int(time.time()) + window_seconds
        return (count <= limit, count, reset_time)


# Limiter selection: Upstash when configured, in-memory otherwise (dev only).
_upstash_limiter: Optional[UpstashRateLimiter] = None

if settings.RATE_LIMIT_ENABLED:
    try:
        _upstash_limiter = UpstashRateLimiter(
            url=settings.UPSTASH_REDIS_REST_URL,
            token=settings.UPSTASH_REDIS_REST_TOKEN,
        )
        logger.info("Rate limiting: Upstash Redis limiter active (distributed).")
    except Exception as e:  # pragma: no cover - import/config failure
        logger.error(f"Failed to initialize Upstash limiter, falling back to in-memory: {e}")
        _upstash_limiter = None
else:
    logger.info(
        "Rate limiting: Upstash not configured (UPSTASH_REDIS_REST_URL/TOKEN unset). "
        "Using in-memory limiter — NOT suitable for multi-instance production."
    )


# How long one Upstash call may take before we stop waiting for it.
UPSTASH_TIMEOUT_SECONDS = 1.0
# After an Upstash failure, skip it entirely for this long and use the local
# limiter, so a dead/throttled Redis neither adds latency to every request nor
# floods the log (1,026 identical warnings on 2026-12-02).
UPSTASH_COOLDOWN_SECONDS = 60.0
_upstash_down_until: float = 0.0


async def _check_window(key: str, limit: int, window: int) -> Tuple[bool, int, int]:
    """
    Count one request against a window. Upstash when healthy, otherwise the
    in-process limiter.

    NEVER fails open. Until 2026-12-02 any Upstash error meant "allow": an
    attacker flooded the API, Upstash answered "Your database has been
    temporarily rate-limited", and from then on every request was let through
    unthrottled -- the attack disabled its own brake. Production runs ONE
    uvicorn process in ONE container, so the local limiter is an exact
    substitute there; on a multi-instance deploy it would be per-instance,
    which is still a real limit rather than none.
    """
    global _upstash_down_until

    if _upstash_limiter is not None and time.monotonic() >= _upstash_down_until:
        try:
            return await asyncio.wait_for(
                _upstash_limiter.check_rate_limit(key, limit, window),
                timeout=UPSTASH_TIMEOUT_SECONDS,
            )
        except Exception as e:
            _upstash_down_until = time.monotonic() + UPSTASH_COOLDOWN_SECONDS
            logger.error(
                f"Upstash rate limiter failed ({type(e).__name__}: {e}); using the local "
                f"limiter for {int(UPSTASH_COOLDOWN_SECONDS)}s. Requests are still limited."
            )

    return _rate_limiter.check_rate_limit(key, limit, window)


async def _enforce(identity: str, tier: str) -> Tuple[bool, Optional[str], Dict[str, str]]:
    """
    Check per-minute AND per-hour limits for an identity (user id or IP).

    Returns (allowed, message, headers). A limiter backend failure degrades to
    the local limiter (see _check_window), never to "allow everything".
    """
    limits = get_rate_limit(tier)
    windows = (
        ("rpm", limits.requests_per_minute, 60),
        ("rph", limits.requests_per_hour, 3600),
    )

    for limit_type, limit, window in windows:
        key = f"rl:{identity}:{limit_type}"
        allowed, current, reset_time = await _check_window(key, limit, window)

        if not allowed:
            logger.warning(
                f"Rate limit exceeded for {identity} ({tier}): {current}/{limit} {limit_type}."
            )
            headers = {
                "Retry-After": str(window),
                "X-RateLimit-Limit": str(limit),
                "X-RateLimit-Remaining": "0",
                "X-RateLimit-Reset": str(reset_time),
            }
            return (False, get_upgrade_message(tier, limit_type), headers)

    return (True, None, {})


def _identity_from_request(request: Request) -> Tuple[str, Optional[str]]:
    """
    Derive a rate-limit identity from the request.

    Prefers the authenticated user (JWT `sub`) so limits are per-account. The
    claim is read UNVERIFIED here purely as a bucketing key — forged tokens are
    rejected downstream by get_current_user with a 401, and the IP fallback
    still bounds anonymous/garbage-token floods. Returns (identity, user_id).
    """
    auth_header = request.headers.get("authorization", "")
    if auth_header.lower().startswith("bearer "):
        token = auth_header[7:].strip()
        try:
            sub = jwt.decode(token, options={"verify_signature": False}).get("sub")
            if sub:
                return (f"user:{sub}", sub)
        except Exception:
            pass  # Malformed token — fall through to IP-based bucketing.

    return (f"ip:{_client_ip(request)}", None)


def _client_ip(request: Request) -> str:
    """Behind Caddy the real client IP is the first entry of X-Forwarded-For."""
    fwd = request.headers.get("x-forwarded-for", "")
    return fwd.split(",")[0].strip() if fwd else (request.client.host if request.client else "unknown")


# ============================================================================
# FASTAPI MIDDLEWARE
# ============================================================================

async def rate_limit_middleware(request: Request, call_next):
    """
    FastAPI middleware for rate limiting.

    Only mutating API requests (POST/PUT/PATCH/DELETE under /api/v1) are
    throttled — these are the expensive operations (crawl creation, AI analysis)
    that need protection from abuse. Reads, preflight, health checks, and static
    assets pass straight through, so normal browsing never trips a limit and we
    avoid a remote round-trip on every page load.
    """
    # Fast path: skip anything that isn't a mutating API call.
    if (
        request.method not in _MUTATING_METHODS
        or not request.url.path.startswith(settings.API_V1_STR)
    ):
        return await call_next(request)

    identity, user_id = _identity_from_request(request)

    # Expose the user id to downstream handlers / logging (previously never set,
    # which is why the limiter was inert).
    request.state.user_id = user_id

    tier = get_tier_from_user(user_id) if user_id else SubscriptionTier.FREE.value

    # The per-IP bucket is ALWAYS enforced. The user bucket comes from an
    # UNVERIFIED `sub`, so on its own an attacker could mint a fresh `sub` per
    # request and never share a bucket. The IP bucket bounds that; the user
    # bucket still keeps one account behind a shared IP (office NAT) to its own
    # limit. Caddy also caps writes per IP at the edge.
    ip_identity = f"ip:{_client_ip(request)}"
    allowed, error_msg, headers = await _enforce(ip_identity, SubscriptionTier.FREE.value)
    if allowed and identity != ip_identity:
        allowed, error_msg, headers = await _enforce(identity, tier)

    if not allowed:
        headers = {**headers, "X-RateLimit-Remaining": "0"}
        return JSONResponse(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            content={
                "detail": error_msg,
                "retry_after": int(headers.get("Retry-After", "60")),
                "upgrade_url": "/pricing",
            },
            headers=headers,
        )

    return await call_next(request)
