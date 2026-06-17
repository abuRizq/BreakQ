---
name: rate-limiting
description: "API rate limiting for FastAPI with SlowAPI (built on the `limits` library) — fixed/moving-window strategies, per-route limits, user/IP partition keys, tier-based dynamic limits, 429 + Retry-After, concurrency limiting, and distributed limiting via a Redis storage backend."
version: 2.0.0
language: Python
framework: Python 3.11+ / FastAPI
dependencies: slowapi, limits, redis (optional)
---

# Rate Limiting (Python / FastAPI)

## Overview

ASP.NET Core has built-in rate limiting; the FastAPI equivalent is **SlowAPI** (a Starlette adapter over the `limits` library). It supports fixed-window and moving-window (sliding) strategies and pluggable storage (in-memory or **Redis** for multi-instance).

| .NET | Python |
|------|--------|
| `AddFixedWindowLimiter` | `@limiter.limit("100/minute")` (fixed-window strategy) |
| `AddSlidingWindowLimiter` | `Limiter(strategy="moving-window")` |
| Token bucket | not built into `limits`; use moving-window, or a custom limiter |
| Concurrency limiter | an `asyncio.Semaphore` dependency |
| partition by user/IP | a `key_func` (user id from JWT, IP fallback) |
| `OnRejected` + `RetryAfter` | a `RateLimitExceeded` handler with `Retry-After` |
| distributed (Redis) | `storage_uri="redis://..."` |
| `[DisableRateLimiting]` | `@limiter.exempt` (or just don't decorate) |
| per-tier limits | a `key_func`/dynamic limit string from the request |

---

## Setup

```python
# src/<package>/api/rate_limit.py
from __future__ import annotations

import structlog
from fastapi import Request, Response
from slowapi import Limiter
from slowapi.errors import RateLimitExceeded
from slowapi.util import get_remote_address

log = structlog.get_logger("ratelimit")


def partition_key(request: Request) -> str:
    """Partition by authenticated user id; fall back to client IP.
    Prefer user id — IP-only buckets punish everyone behind a NAT/proxy."""
    user = getattr(request.state, "user", None)
    if user is not None:
        return f"user:{user.id}"
    return f"ip:{get_remote_address(request)}"


limiter = Limiter(
    key_func=partition_key,
    strategy="moving-window",                 # smooth (sliding); use "fixed-window" for simple
    storage_uri="memory://",                  # or "redis://localhost:6379" for multi-instance
    default_limits=["1000/hour"],             # global backstop
)


async def rate_limit_handler(request: Request, exc: RateLimitExceeded) -> Response:
    log.warning("rate_limit_exceeded", key=partition_key(request), path=request.url.path)
    resp = Response(
        content='{"title":"Too Many Requests","detail":"Rate limit exceeded."}',
        media_type="application/json", status_code=429,
    )
    # SlowAPI sets the Retry-After header on the response it builds; mirror it here
    retry_after = exc.headers.get("Retry-After") if exc.headers else None
    if retry_after:
        resp.headers["Retry-After"] = retry_after
    return resp
```

Wire it into the app:

```python
# src/<package>/api/main.py
from slowapi import _rate_limit_exceeded_handler  # noqa: F401 (reference)
from slowapi.errors import RateLimitExceeded
from slowapi.middleware import SlowAPIMiddleware

from .rate_limit import limiter, rate_limit_handler


def create_app() -> FastAPI:
    app = FastAPI()
    app.state.limiter = limiter
    app.add_exception_handler(RateLimitExceeded, rate_limit_handler)
    app.add_middleware(SlowAPIMiddleware)     # enforce default_limits globally
    # NOTE: place rate-limit middleware BEFORE auth so anonymous traffic is limited too
    return app
```

---

## Per-route limits

SlowAPI requires the `request: Request` parameter on decorated routes:

```python
from fastapi import APIRouter, Request

from .rate_limit import limiter

router = APIRouter(prefix="/api/orders", tags=["Orders"])


@router.get("")
@limiter.limit("60/minute")                   # read endpoints
async def list_orders(request: Request, mediator=Depends(get_mediator)): ...


@router.post("")
@limiter.limit("10/minute")                   # stricter for writes
async def create_order(request: Request, body: CreateOrderRequest, mediator=Depends(get_mediator)): ...


@router.get("/health")
@limiter.exempt                               # never rate-limit health/monitoring
async def health(request: Request): ...
```

---

## Tier-based limits (the partitioned/tier policy equivalent)

Provide a callable that returns the limit string per request:

```python
def tier_limit(request: Request) -> str:
    tier = getattr(getattr(request.state, "user", None), "tier", "free")
    return {"enterprise": "10000/minute", "premium": "500/minute",
            "basic": "100/minute"}.get(tier, "20/minute")


@router.get("/search")
@limiter.limit(tier_limit)                    # dynamic limit, partitioned by partition_key
async def search(request: Request, q: str): ...
```

For unlimited tiers, `@limiter.exempt` the route conditionally or branch in a dependency.

---

## Concurrency limiting (the ConcurrencyLimiter equivalent)

Rate-limiting bounds requests-per-time; to bound *simultaneous* requests (e.g. uploads, heavy reports) use a semaphore dependency:

```python
import asyncio

from fastapi import Depends, HTTPException, status

_upload_slots = asyncio.Semaphore(5)          # max 5 concurrent uploads


async def limit_concurrency():
    if _upload_slots.locked():                # fast-fail instead of queueing unboundedly
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Server busy, retry shortly")
    async with _upload_slots:
        yield


@router.post("/upload", dependencies=[Depends(limit_concurrency)])
async def upload(request: Request, file: UploadFile): ...
```

---

## Distributed rate limiting (Redis)

For multiple app instances, share state by pointing the storage at Redis — no custom limiter needed (unlike the .NET version):

```python
limiter = Limiter(key_func=partition_key, strategy="moving-window",
                  storage_uri="redis://localhost:6379/0")
```

`limits` also supports `memcached://` and `mongodb://`. The strategy (window math) stays the same; only the counter store changes.

---

## Settings

```python
class RateLimitSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="RATELIMIT_")
    anonymous_per_minute: int = 30
    authenticated_per_minute: int = 100
    storage_uri: str = "memory://"
```

---

## Critical Rules

1. **Partition by user id, fall back to IP** — IP-only buckets break behind NAT/proxies.
2. **Pick the strategy deliberately** — `moving-window` smooth, `fixed-window` simple/cheap.
3. **Exempt health/monitoring** endpoints (`@limiter.exempt`).
4. **Return 429 + `Retry-After`** so clients back off correctly.
5. **Log rejections** with key + path to spot abuse.
6. **Use Redis storage for >1 instance** — in-memory limits are per-process.
7. **Bound concurrency separately** with a semaphore for heavy operations.
8. **Tier-based limits** via a dynamic limit callable.
9. **Rate-limit middleware before auth** so anonymous traffic is covered.
10. **`request: Request` is required** on `@limiter.limit`-decorated routes.

---

## Anti-Patterns to Avoid

```python
# ❌ WRONG: IP-only key (shared NAT IPs throttle each other)
limiter = Limiter(key_func=get_remote_address)
# ✅ CORRECT: user id with IP fallback
limiter = Limiter(key_func=partition_key)

# ❌ WRONG: in-memory storage across many pods (each pod limits independently)
Limiter(key_func=partition_key, storage_uri="memory://")   # behind a load balancer
# ✅ CORRECT: shared Redis store
Limiter(key_func=partition_key, storage_uri="redis://...")

# ❌ WRONG: rate-limiting the health probe
@router.get("/health")
@limiter.limit("60/minute")
async def health(request: Request): ...
# ✅ CORRECT
@router.get("/health")
@limiter.exempt
async def health(request: Request): ...

# ❌ WRONG: same limit for everyone
@limiter.limit("100/minute")
# ✅ CORRECT: tier-aware
@limiter.limit(tier_limit)
```

---

## Related Skills

- `07-fastapi-endpoints` — applying limits to routes
- `12-jwt-authentication` — `request.state.user` for partition keys/tiers
- `24-logging-configuration` — logging rejections
- `17-health-checks` — endpoints to exempt
