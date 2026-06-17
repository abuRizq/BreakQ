---
name: jwt-authentication
description: "JWT Bearer authentication for FastAPI: access-token generation/validation with PyJWT, opaque refresh tokens (hashed at rest) in an HttpOnly cookie with rotation, password hashing with passlib, and a current-user dependency that extracts claims."
version: 2.0.0
language: Python
framework: Python 3.11+ / FastAPI
dependencies: PyJWT, passlib[bcrypt], pydantic-settings
---

# JWT Authentication (Python / FastAPI)

## Overview

- **Access token** — short-lived signed JWT, returned in the response body.
- **Refresh token** — opaque random string in an **HttpOnly, Secure, SameSite** cookie; only its SHA-256 hash is stored in the DB; rotated on every refresh.
- **Options pattern** — `JwtSettings` (pydantic-settings, see `25-options-pattern`).
- **Current user** — a FastAPI dependency decodes the bearer and exposes claims (id/email/roles/permissions).

| .NET | Python |
|------|--------|
| `System.IdentityModel.Tokens.Jwt` | **PyJWT** (`jwt.encode/decode`) |
| `SymmetricSecurityKey` + `HmacSha256` | `algorithm="HS256"` (or RS256 with a keypair) |
| `IJwtService` / `JwtService` | `TokenService` |
| password hashing (Identity) | **passlib** `CryptContext` (bcrypt/argon2) |
| `RefreshTokenCookieManager` | `Response.set_cookie(httponly=, secure=, samesite=)` |
| `IUserContext` / `[Authorize]` | `get_current_user` dependency (see `13-permission-authorization`) |

---

## Settings

```python
# src/<package>/infrastructure/auth/settings.py
from datetime import timedelta

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class JwtSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="JWT_")

    issuer: str = "your-app"
    audience: str = "your-app"
    secret_key: str = Field(min_length=32)         # 32+ chars; load from env/secret store
    algorithm: str = "HS256"
    access_token_minutes: int = 60
    refresh_token_days: int = 7

    # cookie
    cookie_name: str = "X-Refresh-Token"
    cookie_path: str = "/api/v1/auth"
    cookie_samesite: str = "strict"                # CSRF protection
    cookie_secure: bool = True                     # HTTPS only (always True in prod)

    @property
    def access_ttl(self) -> timedelta:
        return timedelta(minutes=self.access_token_minutes)

    @property
    def refresh_ttl(self) -> timedelta:
        return timedelta(days=self.refresh_token_days)
```

> **Never commit `secret_key`.** Load from an env var / secrets manager. For multi-service verification, prefer **RS256** (sign with a private key, verify with the public key).

---

## Token service

```python
# src/<package>/infrastructure/auth/token_service.py
from __future__ import annotations

import hashlib
import hmac
import secrets
from dataclasses import dataclass
from datetime import datetime, timezone
from uuid import UUID, uuid4

import jwt  # PyJWT

from ...application.abstractions.clock import IClock
from .settings import JwtSettings


@dataclass(frozen=True, slots=True)
class TokenPair:
    access_token: str
    refresh_token: str          # plain (goes into the cookie)
    access_expires_at: datetime
    refresh_expires_at: datetime


class TokenService:
    def __init__(self, settings: JwtSettings, clock: IClock) -> None:
        self._s = settings
        self._clock = clock

    def issue(self, user_id: UUID, email: str, *, roles: list[str],
              permissions: list[str] | None = None,
              extra: dict[str, str] | None = None) -> TokenPair:
        now = self._clock.utcnow()
        access_exp = now + self._s.access_ttl
        claims = {
            "sub": str(user_id),
            "email": email,
            "jti": str(uuid4()),
            "iat": int(now.timestamp()),
            "nbf": int(now.timestamp()),
            "exp": int(access_exp.timestamp()),
            "iss": self._s.issuer,
            "aud": self._s.audience,
            "roles": list(roles),
            "permissions": list(permissions or []),
            **(extra or {}),
        }
        access = jwt.encode(claims, self._s.secret_key, algorithm=self._s.algorithm)
        return TokenPair(
            access_token=access,
            refresh_token=secrets.token_urlsafe(64),       # opaque, high-entropy
            access_expires_at=access_exp,
            refresh_expires_at=now + self._s.refresh_ttl,
        )

    def decode(self, token: str) -> dict:
        """Raises jwt.PyJWTError (ExpiredSignatureError, InvalidTokenError, ...)."""
        return jwt.decode(
            token, self._s.secret_key, algorithms=[self._s.algorithm],
            audience=self._s.audience, issuer=self._s.issuer,
            options={"require": ["exp", "iat", "sub"]},
        )

    # refresh tokens: store only a hash; compare in constant time
    @staticmethod
    def hash_refresh(token: str) -> str:
        return hashlib.sha256(token.encode()).hexdigest()

    @staticmethod
    def verify_refresh(plain: str, hashed: str) -> bool:
        return hmac.compare_digest(TokenService.hash_refresh(plain), hashed)
```

---

## Password hashing (passlib)

```python
# src/<package>/infrastructure/auth/passwords.py
from passlib.context import CryptContext

_pwd = CryptContext(schemes=["bcrypt"], deprecated="auto")  # or "argon2"


def hash_password(plain: str) -> str:
    return _pwd.hash(plain)


def verify_password(plain: str, hashed: str) -> bool:
    return _pwd.verify(plain, hashed)
```

---

## Refresh-token cookie helpers

```python
# src/<package>/api/auth/cookies.py
from datetime import datetime

from fastapi import Request, Response

from ...infrastructure.auth.settings import JwtSettings


def set_refresh_cookie(resp: Response, token: str, expires: datetime, s: JwtSettings) -> None:
    resp.set_cookie(
        key=s.cookie_name, value=token,
        httponly=True,                         # not readable from JS (XSS defense)
        secure=s.cookie_secure,                # HTTPS only
        samesite=s.cookie_samesite,            # CSRF defense
        path=s.cookie_path,
        expires=int(expires.timestamp()),
    )


def read_refresh_cookie(req: Request, s: JwtSettings) -> str | None:
    return req.cookies.get(s.cookie_name)


def clear_refresh_cookie(resp: Response, s: JwtSettings) -> None:
    resp.delete_cookie(s.cookie_name, path=s.cookie_path)
```

---

## Current-user dependency (validates the bearer)

```python
# src/<package>/api/security.py
from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID

import jwt
from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from ..dependencies import get_token_service

_bearer = HTTPBearer(auto_error=True)


@dataclass(frozen=True, slots=True)
class CurrentUser:
    id: UUID
    email: str
    roles: tuple[str, ...]
    permissions: tuple[str, ...]


async def get_current_user(
    creds: HTTPAuthorizationCredentials = Depends(_bearer),
    tokens=Depends(get_token_service),
) -> CurrentUser:
    try:
        claims = tokens.decode(creds.credentials)
    except jwt.ExpiredSignatureError:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Token expired",
                            headers={"WWW-Authenticate": "Bearer"})
    except jwt.PyJWTError:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid token",
                            headers={"WWW-Authenticate": "Bearer"})
    return CurrentUser(
        id=UUID(claims["sub"]), email=claims["email"],
        roles=tuple(claims.get("roles", [])), permissions=tuple(claims.get("permissions", [])),
    )
```

---

## Auth endpoints (login / refresh / logout)

```python
# src/<package>/api/auth/endpoints.py
from fastapi import APIRouter, Depends, HTTPException, Request, Response, status

from .cookies import clear_refresh_cookie, read_refresh_cookie, set_refresh_cookie

router = APIRouter(prefix="/api/v1/auth", tags=["Auth"])


@router.post("/login")
async def login(body: LoginRequest, response: Response,
                mediator=Depends(get_mediator), settings=Depends(get_jwt_settings)) -> dict:
    # LoginCommand verifies the password (verify_password) and issues a TokenPair
    pair = to_http(await mediator.send(LoginCommand(body.email, body.password)))
    set_refresh_cookie(response, pair.refresh_token, pair.refresh_expires_at, settings)
    return {"access_token": pair.access_token, "token_type": "Bearer",
            "expires_at": pair.access_expires_at.isoformat()}


@router.post("/refresh")
async def refresh(request: Request, response: Response,
                  mediator=Depends(get_mediator), settings=Depends(get_jwt_settings)) -> dict:
    token = read_refresh_cookie(request, settings)
    if token is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Missing refresh token")
    # RefreshCommand: look up the hashed token, verify (verify_refresh), ROTATE (issue new pair,
    # invalidate the old hash). Rotation detects token theft / replay.
    pair = to_http(await mediator.send(RefreshTokenCommand(token)))
    set_refresh_cookie(response, pair.refresh_token, pair.refresh_expires_at, settings)
    return {"access_token": pair.access_token, "token_type": "Bearer"}


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
async def logout(request: Request, response: Response,
                 mediator=Depends(get_mediator), settings=Depends(get_jwt_settings)) -> None:
    if (token := read_refresh_cookie(request, settings)):
        await mediator.send(RevokeRefreshTokenCommand(token))
    clear_refresh_cookie(response, settings)
```

---

## Composition root

```python
# src/<package>/infrastructure/configure.py
def add_auth(container) -> None:
    settings = JwtSettings()                       # reads JWT_* env vars
    container.jwt_settings = settings
    container.token_service = lambda: TokenService(settings, container.clock())
# FastAPI deps: get_token_service / get_jwt_settings read from the container
```

---

## Critical Rules

1. **`secret_key` from env/secret store**, never in code; ≥ 32 chars; rotate periodically.
2. **Short-lived access tokens** (≤ 60 min); long-lived refresh tokens, **rotated** on every use.
3. **Store only the refresh-token hash**; compare with `hmac.compare_digest`.
4. **Refresh token in an HttpOnly + Secure + SameSite cookie** — never localStorage.
5. **Validate `exp`/`iat`/`iss`/`aud`** on decode; map `PyJWTError` → 401.
6. **Hash passwords with bcrypt/argon2** (passlib) — never store or log plaintext.
7. **`secrets.token_urlsafe`** for opaque tokens — never `random`.
8. **Refresh rotation + reuse detection** — a replayed old token revokes the session.
9. **`get_current_user` is the single auth gate**; authorization layers on top (`13-...`).
10. **Don't leak claim details** in error messages; log full context server-side only.

---

## Anti-Patterns to Avoid

```python
# ❌ WRONG: storing the refresh token in plaintext / returning it in JSON body
return {"refresh_token": pair.refresh_token}
# ✅ CORRECT: HttpOnly cookie + DB stores only the hash

# ❌ WRONG: weak randomness
import random; token = str(random.random())
# ✅ CORRECT
import secrets; token = secrets.token_urlsafe(64)

# ❌ WRONG: skipping audience/expiry checks
jwt.decode(t, key, algorithms=["HS256"], options={"verify_aud": False, "verify_exp": False})
# ✅ CORRECT: verify everything
jwt.decode(t, key, algorithms=["HS256"], audience=aud, issuer=iss,
           options={"require": ["exp", "iat", "sub"]})

# ❌ WRONG: == comparison of token hashes (timing leak)
if computed == stored: ...
# ✅ CORRECT
if hmac.compare_digest(computed, stored): ...
```

---

## Related Skills

- `13-permission-authorization` — role/permission checks on top of the authenticated user
- `25-options-pattern` — `JwtSettings` via pydantic-settings
- `07-fastapi-endpoints` — wiring `get_current_user` into routes
- `02-cqrs-command-generator` — `LoginCommand`/`RefreshTokenCommand` handlers
