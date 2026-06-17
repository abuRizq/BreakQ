---
name: result-pattern
description: "Implements the Result pattern for explicit error handling without exceptions. Provides Result, Result[T], and Error types for clean, predictable control flow in domain-driven Python applications."
version: 2.0.0
language: Python
framework: Python 3.11+
pattern: Railway-Oriented Programming
---

# Result Pattern Implementation (Python)

## Overview

The Result pattern provides explicit error handling without exceptions:

- **No exceptions for business errors** — exceptions are reserved for truly exceptional cases (I/O, programming bugs).
- **Explicit success/failure** — every caller is steered to handle both branches.
- **Composable** — chain operations with `map`/`bind`, fail fast.
- **Self-documenting** — a return type of `Result[User]` advertises that the call can fail.

Python has no `Either`/`Result` in the stdlib. This skill ships a small, dependency-free, fully typed implementation. (If you prefer a third-party library, [`returns`](https://github.com/dry-python/returns) provides an equivalent `Result` container — but the in-house type below keeps the domain layer free of external deps, mirroring the "Domain has zero dependencies" rule.)

## Quick Reference

| Type | Purpose | Usage |
|------|---------|-------|
| `Result[None]` | Operation without a return value | Update, Delete |
| `Result[T]` | Operation with a return value | Create, Get |
| `Error` | Error information (`code` + `description`) | Returned on failure |

Pythonic differences from the C# original:
- One generic `Result[T]` (use `Result[None]` for void). No separate non-generic class.
- Railway helpers are **methods** (`result.map(...)`, `result.bind(...)`) rather than extension methods.
- No implicit conversions; construct explicitly with `Result.ok(...)` / `Result.fail(...)`.
- `frozen` dataclasses give immutability and value equality for free.

---

## Implementation Structure

```
src/<package>/domain/abstractions/
├── result.py            # Result[T], ResultError
├── error.py             # Error frozen dataclass
└── validation_result.py # Multiple-error support
```

---

## Template: Error

```python
# src/<package>/domain/abstractions/error.py
from __future__ import annotations

from dataclasses import dataclass
from typing import ClassVar


@dataclass(frozen=True, slots=True)
class Error:
    """An immutable error with a stable code and a human description.

    Equality is by value (code + description), provided free by ``frozen``.
    """

    code: str
    description: str

    # Sentinels (assigned just below the class body).
    NONE: ClassVar["Error"]
    NULL_VALUE: ClassVar["Error"]

    @classmethod
    def from_exception(cls, exc: BaseException) -> "Error":
        return cls("Error.Exception", str(exc))

    def __str__(self) -> str:  # behaves like the C# implicit string conversion
        return self.code


Error.NONE = Error("", "")
Error.NULL_VALUE = Error("Error.NullValue", "A null value was provided")
```

---

## Template: Core Result type

```python
# src/<package>/domain/abstractions/result.py
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Awaitable, Callable, Generic, TypeVar, cast

from .error import Error

T = TypeVar("T")
U = TypeVar("U")


class ResultError(Exception):
    """Raised when ``.value`` is read off a failed Result (a programming error)."""


@dataclass(frozen=True, slots=True)
class Result(Generic[T]):
    """The outcome of an operation: either success (carrying a value) or failure
    (carrying an :class:`Error`). Immutable; compare by value."""

    is_success: bool
    error: Error = Error.NONE
    _value: T | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        if self.is_success and self.error != Error.NONE:
            raise ResultError("Cannot create a successful result with an error")
        if not self.is_success and self.error == Error.NONE:
            raise ResultError("Cannot create a failed result without an error")

    # ── State ────────────────────────────────────────────────────────────
    @property
    def is_failure(self) -> bool:
        return not self.is_success

    @property
    def value(self) -> T:
        if not self.is_success:
            raise ResultError(
                f"Cannot access value of a failed result. Error: {self.error.code}"
            )
        return cast(T, self._value)

    # ── Factories ────────────────────────────────────────────────────────
    @classmethod
    def ok(cls, value: T = cast(T, None)) -> "Result[T]":
        return cls(True, Error.NONE, value)

    @classmethod
    def fail(cls, error: Error) -> "Result[T]":
        return cls(False, error, None)

    @classmethod
    def create(cls, value: T | None, error: Error) -> "Result[T]":
        """Success if ``value is not None`` else failure with ``error``."""
        return cls.ok(cast(T, value)) if value is not None else cls.fail(error)

    # ── map: transform the success value ─────────────────────────────────
    def map(self, fn: Callable[[T], U]) -> "Result[U]":
        return Result.ok(fn(self.value)) if self.is_success else Result.fail(self.error)

    async def map_async(self, fn: Callable[[T], Awaitable[U]]) -> "Result[U]":
        return Result.ok(await fn(self.value)) if self.is_success else Result.fail(self.error)

    # ── bind: chain another Result-returning operation ───────────────────
    def bind(self, fn: Callable[[T], "Result[U]"]) -> "Result[U]":
        return fn(self.value) if self.is_success else Result.fail(self.error)

    async def bind_async(self, fn: Callable[[T], Awaitable["Result[U]"]]) -> "Result[U]":
        return await fn(self.value) if self.is_success else Result.fail(self.error)

    # ── tap: side effect, result unchanged ───────────────────────────────
    def tap(self, action: Callable[[T], object]) -> "Result[T]":
        if self.is_success:
            action(self.value)
        return self

    async def tap_async(self, action: Callable[[T], Awaitable[object]]) -> "Result[T]":
        if self.is_success:
            await action(self.value)
        return self

    # ── ensure: post-hoc validation ──────────────────────────────────────
    def ensure(self, predicate: Callable[[T], bool], error: Error) -> "Result[T]":
        if self.is_failure:
            return self
        return self if predicate(self.value) else Result.fail(error)

    # ── match: collapse to a single value ────────────────────────────────
    def match(
        self,
        on_success: Callable[[T], U],
        on_failure: Callable[[Error], U],
    ) -> U:
        return on_success(self.value) if self.is_success else on_failure(self.error)

    # ── get value or fallback ────────────────────────────────────────────
    def get_value_or(self, default: T | Callable[[], T]) -> T:
        if self.is_success:
            return self.value
        return cast(Callable[[], T], default)() if callable(default) else default


def combine(*results: Result[object]) -> Result[None]:
    """Return the first failure, or success if all succeed."""
    for r in results:
        if r.is_failure:
            return Result.fail(r.error)
    return Result.ok(None)


def combine_values(*results: Result[object]) -> Result[tuple[object, ...]]:
    """Return the first failure, or a tuple of all values on success."""
    for r in results:
        if r.is_failure:
            return Result.fail(r.error)
    return Result.ok(tuple(r.value for r in results))
```

> **Async note:** unlike C#'s many `Task<Result<T>>` overloads, Python only needs the four `*_async` variants above. To chain awaitables, `await` each step inline (see the *Chaining* example) — clearer than a fluent `Task` pipeline and avoids un-awaited-coroutine bugs.

---

## Template: ValidationResult (multiple errors)

```python
# src/<package>/domain/abstractions/validation_result.py
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Sequence

from .error import Error
from .result import Result

VALIDATION_ERROR = Error("Validation.Error", "One or more validation errors occurred")


@dataclass(frozen=True, slots=True)
class ValidationResult(Result[None]):
    """A failed result carrying a list of validation errors."""

    errors: tuple[Error, ...] = field(default=())

    @classmethod
    def with_errors(cls, errors: Sequence[Error]) -> "ValidationResult":
        return cls(False, VALIDATION_ERROR, None, tuple(errors))
```

---

## Usage Examples

### Basic usage in a domain entity

```python
class User(Entity):
    @classmethod
    def create(cls, email: str, name: str) -> Result["User"]:
        email_result = Email.create(email)
        if email_result.is_failure:
            return Result.fail(email_result.error)

        if not name or not name.strip():
            return Result.fail(UserErrors.NAME_REQUIRED)
        if len(name) > 100:
            return Result.fail(UserErrors.NAME_TOO_LONG)

        return Result.ok(cls(uuid4(), email_result.value, name))

    def update_name(self, name: str) -> Result[None]:
        if not name or not name.strip():
            return Result.fail(UserErrors.NAME_REQUIRED)
        self._name = name
        return Result.ok(None)
```

### Usage in a command handler

```python
class CreateUserCommandHandler(ICommandHandler[CreateUserCommand, UUID]):
    def __init__(self, users: IUserRepository, uow: IUnitOfWork) -> None:
        self._users = users
        self._uow = uow

    async def handle(self, command: CreateUserCommand) -> Result[UUID]:
        if await self._users.get_by_email(command.email) is not None:
            return Result.fail(UserErrors.EMAIL_ALREADY_EXISTS)

        user_result = User.create(command.email, command.name)
        if user_result.is_failure:
            return Result.fail(user_result.error)

        self._users.add(user_result.value)
        await self._uow.save_changes()
        return Result.ok(user_result.value.id)
```

### Chaining with bind (sync + async)

```python
async def place_order(user_id: UUID, request: CreateOrderRequest) -> Result[OrderConfirmation]:
    user_result = await get_user(user_id)
    return await (
        user_result
        .bind(validate_user_can_order)          # Result -> Result
        .bind(lambda user: create_order(user, request))
    ).bind_async(process_payment).bind_async(send_confirmation)
```

For long pipelines, explicit early-returns are often clearer than fluent chains:

```python
async def place_order(user_id: UUID, request: CreateOrderRequest) -> Result[OrderConfirmation]:
    user = await get_user(user_id)
    if user.is_failure:
        return Result.fail(user.error)
    order = create_order(user.value, request)
    if order.is_failure:
        return order
    return await process_payment(order.value)
```

### Mapping a Result onto an HTTP response (FastAPI)

```python
from fastapi import APIRouter, HTTPException, status

router = APIRouter()

# Map domain error codes -> HTTP status, in one place.
_STATUS_BY_CODE = {
    "User.EmailExists": status.HTTP_409_CONFLICT,
    "User.NotFound": status.HTTP_404_NOT_FOUND,
}


def to_http(result: Result[T]) -> T:
    """Unwrap a Result for an endpoint, raising a ProblemDetails-style HTTPException."""
    if result.is_success:
        return result.value
    code = _STATUS_BY_CODE.get(result.error.code, status.HTTP_400_BAD_REQUEST)
    raise HTTPException(status_code=code, detail={"code": result.error.code,
                                                  "description": result.error.description})


@router.post("/users", status_code=status.HTTP_201_CREATED)
async def create_user(request: CreateUserRequest, sender: Sender = Depends(get_sender)) -> UUID:
    result = await sender.send(CreateUserCommand(request.email, request.name))
    return to_http(result)
```

Or use `match` directly when you want full control:

```python
return result.match(
    on_success=lambda uid: JSONResponse({"id": str(uid)}, status_code=201),
    on_failure=lambda err: JSONResponse(
        {"code": err.code, "description": err.description},
        status_code=_STATUS_BY_CODE.get(err.code, 400),
    ),
)
```

### Combining multiple results

```python
def create_order(request: CreateOrderRequest) -> Result[Order]:
    customer = CustomerId.create(request.customer_id)
    address = Address.create(request.street, request.city)
    amount = Money.create(request.amount)

    combined = combine_values(customer, address, amount)  # first failure wins
    if combined.is_failure:
        return Result.fail(combined.error)

    customer_id, addr, money = combined.value
    return Order.create(customer_id, addr, money)
```

---

## Domain Errors Pattern

```python
# src/<package>/domain/users/errors.py
from __future__ import annotations

from uuid import UUID

from ..abstractions.error import Error


class UserErrors:
    """Typed, reusable errors for the User aggregate. Codes follow ``Entity.ErrorType``."""

    NOT_FOUND = Error("User.NotFound", "The user with the specified ID was not found")
    EMAIL_ALREADY_EXISTS = Error("User.EmailExists", "A user with this email already exists")
    NAME_REQUIRED = Error("User.NameRequired", "User name is required")
    NAME_TOO_LONG = Error("User.NameTooLong", "User name cannot exceed 100 characters")
    INVALID_CREDENTIALS = Error("User.InvalidCredentials", "The provided credentials are invalid")
    ACCOUNT_LOCKED = Error("User.AccountLocked", "The user account is locked")

    # Parameterized errors are classmethods.
    @staticmethod
    def not_found_by_id(user_id: UUID) -> Error:
        return Error("User.NotFound", f"The user with ID '{user_id}' was not found")

    @staticmethod
    def unauthorized(resource: str) -> Error:
        return Error("User.Unauthorized", f"User is not authorized to access '{resource}'")
```

---

## Critical Rules

1. **Never raise for business errors** — return `Result.fail(...)`. Reserve exceptions for I/O and bugs.
2. **Always check `is_success`/`is_failure`** before reading `.value` (reading it on a failure raises `ResultError`).
3. **Use factory methods** — `Result.ok(...)`, `Result.fail(...)` — not the constructor directly.
4. **Errors are immutable** — `@dataclass(frozen=True)`.
5. **Error codes are unique** — follow the `Entity.ErrorType` convention.
6. **Chain with `bind`/`bind_async`** for sequential operations; prefer early returns when pipelines get long.
7. **Map to HTTP at the edge** — use a single `to_http` / `match` helper in the API layer.
8. **Value objects validate in `create`** — factories return `Result`.
9. **`combine`/`combine_values` for multiple validations** — first failure wins.
10. **Keep `Result` in domain/application** — translate to HTTP responses at the API boundary, don't leak it into client payloads.

---

## Anti-Patterns to Avoid

```python
# ❌ WRONG: raising for a business error
if user is None:
    raise NotFoundException("User not found")
# ✅ CORRECT
if user is None:
    return Result.fail(UserErrors.NOT_FOUND)

# ❌ WRONG: reading .value without checking (raises ResultError)
user = result.value
# ✅ CORRECT
if result.is_failure:
    return Result.fail(result.error)
user = result.value

# ❌ WRONG: ignoring the Result
await create_user(request)
# ✅ CORRECT
result = await create_user(request)
if result.is_failure:
    ...  # handle

# ❌ WRONG: exceptions as control flow
try:
    return Result.ok(process(input))
except ValidationException as ex:
    return Result.fail(ex.error)
# ✅ CORRECT: design to return Result
validation = validate(input)
if validation.is_failure:
    return validation
return Result.ok(process(input))
```

---

## Related Skills

- `04-domain-entity-generator` — use `Result` in factory methods
- `02-cqrs-command-generator` — commands return `Result`
- `03-cqrs-query-generator` — queries return `Result`
- `10-pipeline-behaviors` — the validation behavior produces `Result`/`ValidationResult`
