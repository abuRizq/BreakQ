---
name: options-pattern
description: "Strongly-typed configuration with pydantic-settings — typed settings classes, env/.env/secret sources, validation that fails fast at startup, nested & named option groups, and runtime reload. The IOptions<T>/IOptionsSnapshot<T>/IOptionsMonitor<T> equivalent."
version: 2.0.0
language: Python
framework: Python 3.11+
dependencies: pydantic-settings
---

# Options Pattern (Python)

## Overview

`pydantic-settings.BaseSettings` is the Pythonic Options pattern: typed config groups, loaded from environment variables / `.env` / secret files, **validated at construction** (so misconfiguration fails fast at startup). Inject the settings object — never read raw env vars scattered through the code.

| .NET | Python |
|------|--------|
| `class XOptions { SectionName }` | `class XSettings(BaseSettings)` with `env_prefix` |
| `[Required]`/`[Range]`/`[MinLength]` | `Field(min_length=, ge=, le=)` + validators |
| `IValidateOptions<T>` | `@model_validator(mode="after")` |
| `.ValidateOnStart()` | construct settings at startup → raises immediately |
| `IOptions<T>` (singleton, read once) | a single settings instance built at startup |
| `IOptionsSnapshot<T>` (per request) | rebuild per request (rare) — env rarely changes mid-process |
| `IOptionsMonitor<T>` (live reload) | a reload provider (e.g. `watchfiles`) — uncommon; prefer restart |
| named options | distinct subclasses / nested groups with different prefixes |

> **12-factor note:** the Python norm is config via env vars, read once at startup; to change config you restart (or roll) the process. The `IOptionsMonitor` live-reload pattern is rarely needed — model it only for genuine feature flags.

---

## Template: Basic settings group

```python
# src/<package>/config/database.py
from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class DatabaseSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="DB_", env_file=".env", extra="ignore")

    connection_string: str                          # required — DB_CONNECTION_STRING
    max_pool_size: int = Field(default=100, ge=1)
    min_pool_size: int = Field(default=5, ge=0)
    connection_timeout: int = Field(default=30, ge=1)
    enable_pooling: bool = True
    enable_query_logging: bool = False
```

Reads `DB_CONNECTION_STRING`, `DB_MAX_POOL_SIZE`, … from the environment (or `.env`).

---

## Template: Validation (fail fast at startup)

```python
# src/<package>/config/jwt.py
from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class JwtSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="JWT_")

    secret: str = Field(min_length=32)              # MinLength(32)
    issuer: str
    audience: str
    access_token_minutes: int = Field(default=15, ge=1, le=1440)     # Range(1,1440)
    refresh_token_minutes: int = Field(default=10080, ge=1, le=43200)


class CacheSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="CACHE_")

    enabled: bool = True
    redis_url: str | None = None
    default_expiration_minutes: int = Field(default=5, ge=1)
    sliding_expiration_minutes: int = 2

    @model_validator(mode="after")                  # the IValidateOptions equivalent
    def _check(self) -> "CacheSettings":
        if self.enabled and not self.redis_url:
            raise ValueError("redis_url is required when cache is enabled")
        if self.sliding_expiration_minutes >= self.default_expiration_minutes:
            raise ValueError("sliding must be less than default expiration")
        return self
```

Constructing `JwtSettings()` raises `pydantic.ValidationError` if anything is missing/invalid — call it at startup so the process never boots misconfigured.

---

## Template: Composite / nested settings

```python
# src/<package>/config/app.py
from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class AppSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_nested_delimiter="__")

    environment: str = "development"
    database: DatabaseSettings = Field(default_factory=DatabaseSettings)
    jwt: JwtSettings = Field(default_factory=JwtSettings)
    cache: CacheSettings = Field(default_factory=CacheSettings)


@lru_cache
def get_settings() -> AppSettings:
    """Built once (the IOptions singleton). lru_cache => one shared instance."""
    return AppSettings()
```

`env_nested_delimiter="__"` lets `DATABASE__MAX_POOL_SIZE` populate `database.max_pool_size`.

---

## Usage

### Singleton-style (IOptions) — the default

```python
# FastAPI dependency exposes the cached settings
from fastapi import Depends

def get_jwt_settings(settings: AppSettings = Depends(get_settings)) -> JwtSettings:
    return settings.jwt

class TokenService:
    def __init__(self, settings: JwtSettings) -> None:   # injected, read once
        self._s = settings
```

### Named options (same shape, different values)

```python
class StorageSettings(BaseSettings):
    base_path: str
    max_file_size_mb: int = 10
    allowed_extensions: list[str] = []

local = StorageSettings(_env_prefix="STORAGE_LOCAL_")   # STORAGE_LOCAL_BASE_PATH ...
cloud = StorageSettings(_env_prefix="STORAGE_CLOUD_")   # STORAGE_CLOUD_BASE_PATH ...
```

### Live reload (IOptionsMonitor) — only when truly needed

```python
import threading


class ReloadableSettings:
    """Re-reads on demand; pair with watchfiles to refresh on .env change."""
    def __init__(self, factory) -> None:
        self._factory, self._lock = factory, threading.Lock()
        self._value = factory()

    @property
    def current(self):
        return self._value

    def reload(self) -> None:
        with self._lock:
            self._value = self._factory()
```

---

## Loading order & secrets

pydantic-settings resolves sources in priority order: init args → env vars → `.env` → secret files (e.g. Docker/K8s secrets via `secrets_dir`). Override `settings_customise_sources` to add Vault/AWS Secrets Manager. **Never hardcode secrets**; supply them via env/secret store.

```python
class JwtSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="JWT_", secrets_dir="/run/secrets")
    secret: str   # read from /run/secrets/jwt_secret if not in env
```

---

## Critical Rules

1. **One settings class per concern**, with an `env_prefix`.
2. **Validate at startup** — construct settings eagerly; let `ValidationError` abort boot.
3. **Inject the settings object**, never read raw env vars in business code.
4. **`@lru_cache` the root settings** so it's built once (the singleton).
5. **Use `Field` constraints + `@model_validator`** instead of scattered manual checks.
6. **Secrets from env/secret store**, never in code or `.env` committed to git.
7. **Sensible defaults** to minimize required config; required fields have no default.
8. **Nested settings + `env_nested_delimiter`** for grouped config.
9. **Named groups via distinct prefixes** for multiple configs of the same shape.
10. **Prefer restart over live reload**; reload only for genuine runtime feature flags.

---

## Anti-Patterns to Avoid

```python
# ❌ WRONG: reading env vars ad hoc
import os
conn = os.environ["DB_CONNECTION_STRING"]            # untyped, unvalidated, scattered
# ✅ CORRECT
conn = get_settings().database.connection_string

# ❌ WRONG: no validation → boots with a bad config
class JwtSettings(BaseSettings):
    secret: str
# ✅ CORRECT: constraints fail fast
class JwtSettings(BaseSettings):
    secret: str = Field(min_length=32)

# ❌ WRONG: rebuilding settings on every call (re-parses env each time)
def handler():
    s = AppSettings()
# ✅ CORRECT: cached singleton
def handler(settings: AppSettings = Depends(get_settings)): ...
```

---

## Related Skills

- `24-logging-configuration` — logging configured via settings
- `12-jwt-authentication` — `JwtSettings`
- `15-apscheduler-background-jobs` — job settings
- `01-python-clean-architecture` — where settings live in the layout
