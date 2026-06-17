---
name: integration-testing
description: "Integration tests for FastAPI with a real PostgreSQL via Testcontainers — httpx.AsyncClient over ASGITransport (no live server), Alembic migrations, per-test transaction rollback isolation, and dependency-override auth. The WebApplicationFactory + Testcontainers + Respawn equivalent."
version: 2.0.0
language: Python
framework: Python 3.11+
dependencies: pytest, pytest-asyncio, httpx, testcontainers[postgres], SQLAlchemy, Alembic
pattern: Integration Testing, Test Fixtures
---

# Integration Test Setup (Python)

## Overview

Exercise the full request pipeline (routing → validation → mediator → handler → real DB) against a throwaway PostgreSQL.

| .NET | Python |
|------|--------|
| `WebApplicationFactory` (in-memory server) | `httpx.AsyncClient(transport=ASGITransport(app))` — calls the ASGI app directly |
| `Testcontainers.PostgreSql` | `testcontainers[postgres]` `PostgresContainer` |
| EF migrations on startup | `alembic upgrade head` against the container |
| Respawn (reset between tests) | wrap each test in a transaction and **roll back** (faster than truncate) |
| `TestAuthHandler` / fake user | FastAPI **dependency override** of `get_current_user` |
| `IClassFixture` / collection fixtures | session/function-scoped pytest fixtures |

```bash
pip install pytest pytest-asyncio httpx "testcontainers[postgres]"
```

---

## Fixtures (`conftest.py`)

```python
# tests/integration/conftest.py
from __future__ import annotations

import httpx
import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from testcontainers.postgres import PostgresContainer

from <package>.api.main import create_app
from <package>.api.security import CurrentUser, get_current_user
from <package>.api.dependencies import get_session


@pytest.fixture(scope="session")
def postgres():
    # one container for the whole test session
    with PostgresContainer("postgres:16-alpine", driver="asyncpg") as pg:
        yield pg


@pytest_asyncio.fixture(scope="session")
async def engine(postgres):
    eng = create_async_engine(postgres.get_connection_url())
    # apply schema once: run Alembic against the container url
    await _alembic_upgrade(postgres.get_connection_url(driver=None))
    yield eng
    await eng.dispose()


@pytest_asyncio.fixture
async def session(engine):
    """Per-test connection wrapped in a transaction that is ALWAYS rolled back
    → fast, total isolation between tests (the Respawn alternative)."""
    conn = await engine.connect()
    trans = await conn.begin()
    maker = async_sessionmaker(bind=conn, expire_on_commit=False)
    sess = maker()
    try:
        yield sess
    finally:
        await sess.close()
        await trans.rollback()     # discard everything this test wrote
        await conn.close()


@pytest_asyncio.fixture
async def client(session):
    app = create_app()
    # inject the test's transactional session + a fake authenticated user
    app.dependency_overrides[get_session] = lambda: session
    app.dependency_overrides[get_current_user] = lambda: CurrentUser(
        id=uuid4(), email="test@example.com", roles=("admin",),
        permissions=("users:read", "users:write"))
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c
    app.dependency_overrides.clear()
```

> Transaction-rollback isolation is the Pythonic Respawn: each test runs inside a transaction bound to one connection and rolls back at teardown, so nothing leaks between tests and there's no truncation cost.

---

## A feature test

```python
# tests/integration/users/test_create_user.py
import pytest


async def test_create_user_persists_and_returns_201(client):
    resp = await client.post("/api/users", json={"name": "Ada", "description": "math"})
    assert resp.status_code == 201
    new_id = resp.json()["id"]

    got = await client.get(f"/api/users/{new_id}")
    assert got.status_code == 200
    assert got.json()["name"] == "Ada"


async def test_create_user_rejects_blank_name_with_422(client):
    resp = await client.post("/api/users", json={"name": ""})
    assert resp.status_code == 422            # Pydantic boundary validation


async def test_get_missing_user_returns_404(client):
    resp = await client.get(f"/api/users/{uuid4()}")
    assert resp.status_code == 404
```

---

## Auth scenarios (override the dependency)

```python
@pytest_asyncio.fixture
async def anon_client(session):
    app = create_app()
    app.dependency_overrides[get_session] = lambda: session
    # no get_current_user override → real dependency runs → 401 without a token
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c
    app.dependency_overrides.clear()


async def test_write_requires_permission(session):
    app = create_app()
    app.dependency_overrides[get_session] = lambda: session
    app.dependency_overrides[get_current_user] = lambda: CurrentUser(
        id=uuid4(), email="v@x.com", roles=("viewer",), permissions=("users:read",))
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        resp = await c.post("/api/users", json={"name": "Ada"})
    assert resp.status_code == 403            # lacks users:write
```

---

## Migrations helper

```python
async def _alembic_upgrade(sync_url: str) -> None:
    import asyncio
    from alembic import command
    from alembic.config import Config

    def run():
        cfg = Config("alembic.ini")
        cfg.set_main_option("sqlalchemy.url", sync_url)   # sync driver for Alembic
        command.upgrade(cfg, "head")
    await asyncio.to_thread(run)
```

---

## Critical Rules

1. **Real Postgres via Testcontainers** — not SQLite; match production behavior (JSONB, ILIKE, partial indexes).
2. **`ASGITransport`** — drive the app in-process; no port, no live server.
3. **Apply real Alembic migrations** to the container — tests verify the actual schema.
4. **Per-test transaction rollback** for isolation and speed.
5. **Override dependencies, not internals** — `app.dependency_overrides` for session + auth.
6. **One container per session**, fresh transaction per test.
7. **Assert status codes + persisted state** (read-after-write), not just the immediate response.
8. **Cover auth/authorization** (401/403) by varying the overridden user.
9. **Clear overrides** in teardown.
10. **Mark slow/Docker tests** so they can be excluded in fast local loops.

---

## Anti-Patterns to Avoid

```python
# ❌ WRONG: SQLite stand-in (no JSONB/ILIKE/partial indexes; hides real bugs)
engine = create_async_engine("sqlite+aiosqlite:///:memory:")
# ✅ CORRECT: real Postgres via Testcontainers

# ❌ WRONG: shared mutable DB state across tests (order-dependent flakiness)
# (committing in test A, asserting in test B)
# ✅ CORRECT: per-test transaction rolled back at teardown

# ❌ WRONG: spinning up a real uvicorn server + sleeping for it to boot
# ✅ CORRECT: httpx.ASGITransport(app=create_app())

# ❌ WRONG: monkeypatching deep internals to fake auth
# ✅ CORRECT: app.dependency_overrides[get_current_user] = ...
```

---

## Related Skills

- `21-unit-testing` — fast isolated handler tests
- `07-fastapi-endpoints` — the app under test
- `06-sqlalchemy-configuration` — schema/migrations exercised here
- `12-jwt-authentication` / `13-permission-authorization` — auth paths to cover
