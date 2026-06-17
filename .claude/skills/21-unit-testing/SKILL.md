---
name: unit-testing
description: "Unit tests for command/query handlers, validators, and domain entities with pytest — Arrange-Act-Assert, async tests, fakes vs AsyncMock test doubles, parametrization, and success/failure/validation coverage. The xUnit + NSubstitute equivalent."
version: 2.0.0
language: Python
framework: Python 3.11+
dependencies: pytest, pytest-asyncio (or anyio), unittest.mock
pattern: Arrange-Act-Assert, Test Doubles
---

# Unit Test Generator (Python)

## Overview

Fast, isolated tests for handlers, validators, and entities. Dependencies (repos, UoW, clock) are replaced by **fakes** or `AsyncMock`s; no database, no network.

| .NET | Python |
|------|--------|
| xUnit `[Fact]` / `[Theory]` | `def test_*` / `@pytest.mark.parametrize` |
| NSubstitute `Substitute.For<T>()` | `unittest.mock.AsyncMock(spec=IFace)` or a hand-written fake |
| FluentAssertions `.Should().Be(...)` | plain `assert` (pytest rewrites for rich diffs) |
| `async Task` test + `await` | `async def test_*` + `pytest-asyncio`/`anyio` |
| `BaseTest` helpers | pytest fixtures in `conftest.py` |

> BreakQ already uses pytest (`testpaths=["tests"]` in `pyproject.toml`). Run with `.\.venv\Scripts\python -m pytest`.

---

## Project layout & config

```
tests/
├── conftest.py                       # shared fixtures
└── application/
    └── users/
        ├── test_create_user_handler.py
        └── test_create_user_validator.py
```

```toml
# pyproject.toml
[tool.pytest.ini_options]
testpaths = ["tests"]
asyncio_mode = "auto"        # so `async def test_*` runs without per-test markers
```

```bash
pip install pytest pytest-asyncio
```

---

## Fakes vs mocks

Prefer small **fakes** for repositories (they read better and catch real bugs); use `AsyncMock` for one-off interaction checks.

```python
# tests/fakes.py
from uuid import UUID

from <package>.domain.users.entity import User
from <package>.domain.users.repository import IUserRepository


class FakeUserRepository(IUserRepository):
    def __init__(self, seed: list[User] | None = None) -> None:
        self._store: dict[UUID, User] = {u.id: u for u in (seed or [])}
        self.added: list[User] = []

    async def get_by_id(self, id): return self._store.get(id)
    async def get_by_name(self, name):
        return next((u for u in self._store.values() if u.name == name), None)
    def add(self, user): self.added.append(user); self._store[user.id] = user
    def remove(self, user): self._store.pop(user.id, None)


class FakeUnitOfWork:
    def __init__(self) -> None:
        self.commits = 0
    async def save_changes(self) -> None:
        self.commits += 1
```

```python
# tests/conftest.py
from datetime import datetime, timezone

import pytest


@pytest.fixture
def clock():
    class FixedClock:
        def utcnow(self): return datetime(2026, 1, 1, tzinfo=timezone.utc)
    return FixedClock()
```

---

## Command handler tests (success / failure / behavior)

```python
# tests/application/users/test_create_user_handler.py
import pytest

from <package>.application.users.create_user.command import (
    CreateUserCommand, CreateUserCommandHandler)
from <package>.domain.users.errors import UserErrors
from tests.fakes import FakeUnitOfWork, FakeUserRepository


@pytest.fixture
def deps(clock):
    repo, uow = FakeUserRepository(), FakeUnitOfWork()
    return CreateUserCommandHandler(repo, clock, uow), repo, uow


async def test_returns_id_on_valid_request(deps):
    handler, repo, uow = deps
    result = await handler.handle(CreateUserCommand(name="Ada"))
    assert result.is_success
    assert repo.added and repo.added[0].id == result.value
    assert uow.commits == 1                      # behavior: committed exactly once


async def test_returns_failure_when_name_exists(deps, clock):
    handler, repo, _ = deps
    existing = (await _seed_user(repo, "Ada", clock))
    result = await handler.handle(CreateUserCommand(name="Ada"))
    assert result.is_failure
    assert result.error == UserErrors.ALREADY_EXISTS


async def test_does_not_commit_on_failure(deps):
    handler, _, uow = deps
    await handler.handle(CreateUserCommand(name="x" * 200))   # too long → factory fails
    assert uow.commits == 0
```

Mock-style interaction check when you specifically want to assert a call:

```python
from unittest.mock import AsyncMock

async def test_publishes_nothing_directly(clock):
    repo = AsyncMock(spec=IUserRepository); repo.get_by_name.return_value = None
    uow = AsyncMock(); 
    handler = CreateUserCommandHandler(repo, clock, uow)
    await handler.handle(CreateUserCommand(name="Ada"))
    repo.add.assert_called_once()
    uow.save_changes.assert_awaited_once()
```

---

## Validator & entity tests (parametrized)

```python
import pytest

from <package>.application.users.create_user.validator import CreateUserCommandValidator


@pytest.mark.parametrize("name,valid", [("Ada", True), ("", False), ("x" * 101, False)])
async def test_name_validation(name, valid):
    result = await CreateUserCommandValidator(FakeUserRepository()).validate(
        CreateUserCommand(name=name))
    assert result.is_valid is valid


def test_entity_factory_rejects_blank_name(clock):
    result = User.create("", None, clock.utcnow())
    assert result.is_failure and result.error.code == "User.NameRequired"
```

---

## Critical Rules

1. **AAA** — arrange, act, assert; one logical behavior per test.
2. **No real I/O** — fakes/mocks for repos, UoW, clock, email; unit tests are millisecond-fast.
3. **Inject a fixed clock** — deterministic timestamps.
4. **Assert on `Result`** (`is_success`/`error`), not on exceptions for business paths.
5. **Cover success, failure, and validation** branches.
6. **`spec=` your mocks** so a renamed method fails the test, not silently passes.
7. **`@pytest.mark.parametrize`** for table-driven cases (the `[Theory]` analog).
8. **Descriptive names** — `test_returns_failure_when_name_exists`.
9. **Test handlers in isolation** — integration concerns belong in `22-integration-testing`.
10. **Don't re-test the framework** — test your logic, not SQLAlchemy/FastAPI.

---

## Anti-Patterns to Avoid

```python
# ❌ WRONG: hitting a real DB in a unit test (slow, flaky)
handler = CreateUserCommandHandler(RealRepo(real_session), ...)
# ✅ CORRECT: a fake
handler = CreateUserCommandHandler(FakeUserRepository(), FixedClock(), FakeUnitOfWork())

# ❌ WRONG: non-deterministic time
assert user.created_at == datetime.now()      # flaky
# ✅ CORRECT: fixed clock injected, assert the known value

# ❌ WRONG: mock without spec (typos pass silently)
repo = AsyncMock(); repo.get_by_nme.return_value = None   # never called → false green
# ✅ CORRECT
repo = AsyncMock(spec=IUserRepository)
```

---

## Related Skills

- `02-cqrs-command-generator` / `03-cqrs-query-generator` — handlers under test
- `11-pydantic-validation` — validators under test
- `22-integration-testing` — full-stack tests with a real DB
- `08-result-pattern` — what assertions target
