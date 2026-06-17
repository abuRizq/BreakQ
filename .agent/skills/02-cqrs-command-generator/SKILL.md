---
name: cqrs-command-generator
description: "Generates CQRS Commands with Handlers, Validators, and request DTOs. Commands modify state and return Result types for explicit error handling. Ships a lightweight async in-process Mediator (the MediatR/Kommand equivalent for Python)."
version: 2.0.0
language: Python
framework: Python 3.11+
dependencies: custom Mediator, Pydantic, dependency-injector (optional)
---

# CQRS Command Generator (Python)

## Overview

Commands represent an intention to **change state**. Python has no MediatR/Kommand, so this skill ships a small async **Mediator** (≈80 lines) that dispatches a request to exactly one handler through a pipeline of behaviors, and fans events out to many handlers. Each command has:

- **Command** — an immutable `@dataclass(frozen=True)` carrying the request data.
- **Validator** — input validation (see `11-pydantic-validation`).
- **Handler** — orchestrates the domain; returns a `Result[T]` (see `08-result-pattern`).

| Command type | Returns | Use case |
|--------------|---------|----------|
| `ICommand[None]` | `Result[None]` | Update, Delete |
| `ICommand[T]` | `Result[T]` | Create (returns the new id) |

> **Design choice:** handlers return `Result` rather than raising for business errors (consistent with the Result-pattern skill). The Mediator never swallows `Result.fail` — it propagates it to the edge, which maps it to HTTP.

---

## The Mediator (the MediatR/Kommand replacement)

```python
# src/<package>/application/abstractions/messaging.py
from __future__ import annotations

import inspect
from typing import Awaitable, Callable, Generic, Protocol, TypeVar

from ...domain.abstractions.result import Result

TResponse = TypeVar("TResponse")
TRequest = TypeVar("TRequest", contravariant=True)


class ICommand(Generic[TResponse]):
    """Marker base for commands. ``ICommand[UUID]`` returns ``Result[UUID]``."""


class IQuery(Generic[TResponse]):
    """Marker base for queries (read-only)."""


class IRequestHandler(Protocol[TRequest, TResponse]):
    async def handle(self, request: TRequest) -> Result[TResponse]: ...


class INotificationHandler(Protocol[TRequest]):
    async def handle(self, event: TRequest) -> None: ...


# A behavior wraps the next step in the pipeline (the decorator pattern).
Next = Callable[[], Awaitable[Result[TResponse]]]
Behavior = Callable[[object, Next], Awaitable[Result]]

HandlerFactory = Callable[[], IRequestHandler]


class Mediator:
    """Resolves one handler per request and runs it through the behavior
    pipeline; publishes notifications to every subscribed handler."""

    def __init__(self) -> None:
        self._handlers: dict[type, HandlerFactory] = {}
        self._subscribers: dict[type, list[Callable[[], INotificationHandler]]] = {}
        self._behaviors: list[Behavior] = []

    # ── registration ────────────────────────────────────────────────────
    def register(self, request_type: type, factory: HandlerFactory) -> None:
        if request_type in self._handlers:
            raise ValueError(f"Handler already registered for {request_type.__name__}")
        self._handlers[request_type] = factory

    def subscribe(self, event_type: type, factory: Callable[[], INotificationHandler]) -> None:
        self._subscribers.setdefault(event_type, []).append(factory)

    def add_behavior(self, behavior: Behavior) -> None:
        """Behaviors run outermost-first, in registration order."""
        self._behaviors.append(behavior)

    # ── dispatch ─────────────────────────────────────────────────────────
    async def send(self, request: object) -> Result:
        factory = self._handlers.get(type(request))
        if factory is None:
            raise LookupError(f"No handler registered for {type(request).__name__}")
        handler = factory()

        async def terminal() -> Result:
            return await handler.handle(request)

        # Fold behaviors around the terminal handler (last added = innermost).
        pipeline = terminal
        for behavior in reversed(self._behaviors):
            nxt, b = pipeline, behavior
            pipeline = lambda b=b, nxt=nxt: b(request, nxt)  # noqa: E731
        return await pipeline()

    async def publish(self, event: object) -> None:
        """Fan out to all subscribers; isolate failures so one bad handler
        doesn't abort the rest (handlers must be independent + idempotent)."""
        import structlog
        log = structlog.get_logger(__name__)
        for factory in self._subscribers.get(type(event), []):
            try:
                await factory().handle(event)
            except Exception as exc:  # noqa: BLE001
                log.error("notification_handler_failed",
                          event=type(event).__name__, error=str(exc))
```

Wiring (a tiny composition root; `dependency-injector` works too):

```python
# src/<package>/application/configure.py
def add_application(mediator: Mediator, container: Container) -> None:
    # one handler per command, resolved fresh (scoped) on each send
    mediator.register(CreateUserCommand, lambda: CreateUserCommandHandler(
        container.users(), container.clock(), container.uow()))
    mediator.add_behavior(logging_behavior)        # see 10-pipeline-behaviors
    mediator.add_behavior(validation_behavior)     # see 11-pydantic-validation
```

---

## Command Structure

```
src/<package>/application/<feature>/
├── create_<entity>/
│   ├── command.py        # command dataclass + handler
│   └── validator.py
├── update_<entity>/
│   ├── command.py
│   └── validator.py
└── delete_<entity>/
    ├── command.py
    └── validator.py
```

---

## Template: Create command (returns a value)

```python
# src/<package>/application/users/create_user/command.py
from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID

from ....domain.abstractions.result import Result
from ....domain.users.entity import User
from ....domain.users.errors import UserErrors
from ....domain.users.repository import IUserRepository
from ...abstractions.clock import IClock
from ...abstractions.messaging import ICommand, IUnitOfWork


@dataclass(frozen=True, slots=True)
class CreateUserCommand(ICommand[UUID]):
    name: str
    description: str | None = None
    parent_id: UUID | None = None


class CreateUserCommandHandler:
    def __init__(self, users: IUserRepository, clock: IClock, uow: IUnitOfWork) -> None:
        self._users = users
        self._clock = clock
        self._uow = uow

    async def handle(self, command: CreateUserCommand) -> Result[UUID]:
        # 1. business rule check
        if await self._users.get_by_name(command.name) is not None:
            return Result.fail(UserErrors.ALREADY_EXISTS)

        # 2. construct via factory (validates invariants, raises domain events)
        user_result = User.create(command.name, command.description, self._clock.utcnow())
        if user_result.is_failure:
            return Result.fail(user_result.error)

        # 3. persist + 4. commit through the Unit of Work
        self._users.add(user_result.value)
        await self._uow.save_changes()

        # 5. return the new id
        return Result.ok(user_result.value.id)
```

---

## Template: Validator

```python
# src/<package>/application/users/create_user/validator.py
from __future__ import annotations

from ...abstractions.validation import ValidationError, ValidationResult
from ....domain.users.repository import IUserRepository
from .command import CreateUserCommand


class CreateUserCommandValidator:
    """Collects ALL errors (never fail-fast). See 11-pydantic-validation for a
    declarative alternative using Pydantic models at the API boundary."""

    def __init__(self, users: IUserRepository) -> None:
        self._users = users

    async def validate(self, command: CreateUserCommand) -> ValidationResult:
        errors: list[ValidationError] = []

        if not command.name or not command.name.strip():
            errors.append(ValidationError("name", "Name is required", "REQUIRED"))
        elif len(command.name) > 100:
            errors.append(ValidationError("name", "Name must not exceed 100 characters", "MAX_LENGTH"))

        if command.description and len(command.description) > 500:
            errors.append(ValidationError("description", "Description too long", "MAX_LENGTH"))

        # async DB check only when the field is otherwise valid
        if command.name and not any(e.field == "name" for e in errors):
            if await self._users.get_by_name(command.name) is not None:
                errors.append(ValidationError("name", "Name already exists", "DUPLICATE"))

        return ValidationResult.failure(errors) if errors else ValidationResult.success()
```

---

## Template: Update command (no return value)

```python
# src/<package>/application/users/update_user/command.py
@dataclass(frozen=True, slots=True)
class UpdateUserCommand(ICommand[None]):
    id: UUID
    name: str
    description: str | None = None


class UpdateUserCommandHandler:
    def __init__(self, users: IUserRepository, clock: IClock, uow: IUnitOfWork) -> None:
        self._users, self._clock, self._uow = users, clock, uow

    async def handle(self, command: UpdateUserCommand) -> Result[None]:
        user = await self._users.get_by_id(command.id)
        if user is None:
            return Result.fail(UserErrors.not_found_by_id(command.id))

        update = user.update(command.name, command.description, self._clock.utcnow())
        if update.is_failure:
            return update

        await self._uow.save_changes()
        return Result.ok(None)
```

---

## Template: Delete command

```python
# src/<package>/application/users/delete_user/command.py
@dataclass(frozen=True, slots=True)
class DeleteUserCommand(ICommand[None]):
    id: UUID


class DeleteUserCommandHandler:
    def __init__(self, users: IUserRepository, uow: IUnitOfWork) -> None:
        self._users, self._uow = users, uow

    async def handle(self, command: DeleteUserCommand) -> Result[None]:
        user = await self._users.get_by_id(command.id)
        if user is None:
            return Result.fail(UserErrors.not_found_by_id(command.id))
        if user.has_active_relationships():
            return Result.fail(UserErrors.CANNOT_DELETE_WITH_ACTIVE_RELATIONSHIPS)
        self._users.remove(user)
        await self._uow.save_changes()
        return Result.ok(None)
```

---

## Template: FastAPI endpoint dispatching a command

```python
# src/<package>/api/users/endpoints.py
from fastapi import APIRouter, Depends, status

from ...application.abstractions.messaging import Mediator
from ..dependencies import get_mediator
from ..result_http import to_http   # the Result→HTTP helper from 08-result-pattern
from .requests import CreateUserRequest

router = APIRouter(prefix="/api/users", tags=["Users"])


@router.post("", status_code=status.HTTP_201_CREATED)
async def create_user(
    request: CreateUserRequest,
    mediator: Mediator = Depends(get_mediator),
) -> dict:
    command = CreateUserCommand(request.name, request.description, request.parent_id)
    result = await mediator.send(command)
    return {"id": str(to_http(result))}


@router.delete("/{user_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_user(user_id: UUID, mediator: Mediator = Depends(get_mediator)) -> None:
    to_http(await mediator.send(DeleteUserCommand(user_id)))
```

(Request-body validation happens at the Pydantic boundary; business validation happens in the validator behavior — see `11-pydantic-validation`.)

---

## Handler Patterns

```python
# Single entity
async def handle(self, command: CreateCommand) -> Result[UUID]:
    entity = Entity.create(command.name)
    if entity.is_failure:
        return Result.fail(entity.error)
    self._repo.add(entity.value)
    await self._uow.save_changes()
    return Result.ok(entity.value.id)

# Batch — one transaction
async def handle(self, command: CreateBatchCommand) -> Result[None]:
    for item in command.items:
        created = Entity.create(item.name)
        if created.is_failure:
            return Result.fail(created.error)   # nothing committed yet → atomic
        self._repo.add(created.value)
    await self._uow.save_changes()
    return Result.ok(None)
```

> Domain events are recorded on the entity and dispatched by the Unit of Work / outbox (see `09-domain-events-generator`) — **not** published from the handler.

---

## Critical Rules

1. **Commands are frozen dataclasses** — immutable, value equality.
2. **One handler per command** — registered exactly once.
3. **Handlers return `Result[T]`** — never raise for business errors.
4. **Use `Result.ok(None)`** for void operations.
5. **Inject the Unit of Work** — handlers commit, repositories don't.
6. **Pass `asyncio` cancellation through naturally** — don't block the event loop; never add a sync `CancellationToken` param.
7. **Orchestrate, don't implement** — business rules live in the domain.
8. **Validators collect all errors** — never fail-fast.
9. **Validators are application-internal** — not exposed to the API layer.
10. **Composition root wires handlers** — the Mediator stays dependency-free.

---

## Anti-Patterns to Avoid

```python
# ❌ WRONG: raising for a business error
if exists:
    raise DomainException("already exists")
# ✅ CORRECT
if exists:
    return Result.fail(UserErrors.ALREADY_EXISTS)

# ❌ WRONG: business logic in the handler
if command.amount > 1000 and user.level < 5:
    return Result.fail(...)
# ✅ CORRECT: ask the domain
return user.process_order(command.amount)

# ❌ WRONG: fail-fast validator
if not command.name:
    raise ValidationError(...)
# ✅ CORRECT: accumulate
if not command.name:
    errors.append(ValidationError("name", "required"))
# ...keep checking other fields

# ❌ WRONG: mutable command
@dataclass
class CreateCommand:
    name: str
# ✅ CORRECT: frozen
@dataclass(frozen=True, slots=True)
class CreateCommand(ICommand[UUID]):
    name: str
```

---

## Observability (the OpenTelemetry equivalent)

Add a tracing behavior instead of Kommand's built-in source. With `opentelemetry-api`:

```python
from opentelemetry import trace
tracer = trace.get_tracer("application")

async def tracing_behavior(request: object, next: Next) -> Result:
    with tracer.start_as_current_span(f"Command.{type(request).__name__}") as span:
        result = await next()
        span.set_attribute("result.success", result.is_success)
        if result.is_failure:
            span.set_attribute("error.code", result.error.code)
        return result

mediator.add_behavior(tracing_behavior)
```

---

## Related Skills

- `03-cqrs-query-generator` — read-side queries (Dapper→SQLAlchemy Core)
- `04-domain-entity-generator` — entities with factory methods
- `08-result-pattern` — the `Result`/`Error` types handlers return
- `10-pipeline-behaviors` — logging/validation/caching behaviors for the Mediator
- `11-pydantic-validation` — declarative validation
