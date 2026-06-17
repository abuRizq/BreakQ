---
name: pydantic-validation
description: "Declarative input validation with Pydantic v2 — Field constraints, field/model validators, reusable Annotated validators, nested & collection validation, and integration with the Mediator validation behavior (the FluentValidation + MediatR pipeline equivalent)."
version: 2.0.0
language: Python
framework: Python 3.11+
dependencies: Pydantic v2
---

# Pydantic Validation Generator (Python)

## Overview

Pydantic v2 is the Pythonic replacement for FluentValidation: declarative, strongly-typed, and validated automatically at the API boundary by FastAPI. Validation lives in **two complementary layers**:

1. **Boundary** — Pydantic request models with `Field(...)` constraints. FastAPI runs them before the handler and returns a structured `422`.
2. **Application** — a per-command validator run by the Mediator **validation behavior**, returning a `ValidationResult`. This is the analogue of FluentValidation `AbstractValidator<T>` + the MediatR `ValidationBehavior`.

| FluentValidation | Pydantic v2 |
|------------------|-------------|
| `RuleFor(x => x.Name).NotEmpty().MaximumLength(100)` | `name: str = Field(min_length=1, max_length=100)` |
| `.EmailAddress()` | `EmailStr` (from `pydantic[email]`) |
| `.Matches(regex)` | `Field(pattern=r"...")` |
| `.GreaterThan(0).LessThanOrEqualTo(1e6)` | `Field(gt=0, le=1_000_000)` |
| `.InclusiveBetween(1,12)` | `Field(ge=1, le=12)` |
| `RuleForEach` + `ChildRules` | `list[ItemModel]` (nested model validates each) |
| `.Must(cross_field_check)` | `@model_validator(mode="after")` |
| `When/Unless` | `@model_validator` branching on a discriminator |
| custom `PropertyValidator` | `Annotated[T, AfterValidator(fn)]` reusable type |
| `AbstractValidator<T>` + `ValidationBehavior` | command validator + Mediator validation behavior |

---

## The application validation contract

```python
# src/<package>/application/abstractions/validation.py
from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence


@dataclass(frozen=True, slots=True)
class ValidationError:
    field: str
    message: str
    code: str = "INVALID"


@dataclass(frozen=True, slots=True)
class ValidationResult:
    errors: tuple[ValidationError, ...] = ()

    @property
    def is_valid(self) -> bool:
        return not self.errors

    @classmethod
    def success(cls) -> "ValidationResult":
        return cls(())

    @classmethod
    def failure(cls, errors: Sequence[ValidationError]) -> "ValidationResult":
        return cls(tuple(errors))
```

---

## Template: Boundary validation (Pydantic request model)

```python
# src/<package>/api/orders/requests.py
from __future__ import annotations

from decimal import Decimal

from pydantic import BaseModel, EmailStr, Field, field_validator, model_validator


class CreateItemRequest(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    quantity: int = Field(gt=0, le=10_000)
    unit_price: Decimal = Field(gt=0)


class CreateOrderRequest(BaseModel):
    name: str = Field(min_length=2, max_length=100)
    description: str | None = Field(default=None, max_length=500)
    email: EmailStr
    amount: Decimal = Field(gt=0, le=1_000_000)
    # collection bounds: 1..50 items — each CreateItemRequest is validated automatically
    items: list[CreateItemRequest] = Field(min_length=1, max_length=50)

    @field_validator("name")
    @classmethod
    def _strip_name(cls, v: str) -> str:
        return v.strip()

    @model_validator(mode="after")
    def _no_duplicate_items(self) -> "CreateOrderRequest":
        names = [i.name for i in self.items]
        if len(set(names)) != len(names):
            raise ValueError("Order cannot contain duplicate items")
        # cross-item total cap
        total = sum(i.quantity * i.unit_price for i in self.items)
        if total > Decimal("100000"):
            raise ValueError("Order total cannot exceed 100,000")
        return self
```

FastAPI maps a `pydantic.ValidationError` to a `422` with a per-field error list — no manual `ValidationFilter` needed.

---

## Template: Reusable validators (`Annotated` types)

```python
# src/<package>/application/validation/types.py
from __future__ import annotations

import re
from typing import Annotated

from pydantic import AfterValidator

_EMAIL = re.compile(r"^[^@\s.][^@\s]*@[^@\s]+\.[^@\s.]+$")


def _strict_email(v: str) -> str:
    v = v.strip().lower()
    if len(v) > 254 or not _EMAIL.match(v) or ".." in v:
        raise ValueError("must be a valid email address")
    return v


def _zip_code(v: str) -> str:
    if not re.match(r"^\d{5}(-\d{4})?$", v):
        raise ValueError("invalid ZIP code format")
    return v


# Reuse anywhere: `email: StrictEmail`
StrictEmail = Annotated[str, AfterValidator(_strict_email)]
ZipCode = Annotated[str, AfterValidator(_zip_code)]
NonEmptyStr = Annotated[str, Field(min_length=1)]
```

---

## Template: Nested & conditional validation

```python
from typing import Literal

from pydantic import BaseModel, Field, model_validator


class AddressRequest(BaseModel):
    street: str = Field(min_length=1, max_length=200)
    city: str = Field(min_length=1, max_length=100)
    state: str = Field(min_length=1, max_length=50)
    zip_code: ZipCode
    country: str = Field(min_length=1, max_length=100)


class CreateCustomerRequest(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    billing_address: AddressRequest                      # required nested
    shipping_address: AddressRequest | None = None       # optional nested


class UpdatePaymentRequest(BaseModel):
    # discriminated conditional validation (the When/Unless equivalent)
    payment_method: Literal["credit_card", "bank_transfer"]
    card_number: str | None = None
    cvv: str | None = None
    account_number: str | None = None

    @model_validator(mode="after")
    def _conditional(self) -> "UpdatePaymentRequest":
        if self.payment_method == "credit_card":
            if not self.card_number:
                raise ValueError("card_number is required for credit card")
            if not (self.cvv and self.cvv.isdigit() and len(self.cvv) in (3, 4)):
                raise ValueError("cvv must be 3–4 digits")
        elif self.payment_method == "bank_transfer":
            if not (self.account_number and self.account_number.isdigit()):
                raise ValueError("account_number is required for bank transfer")
        return self
```

---

## Template: Application validator + Mediator behavior

The command validator (FluentValidation `AbstractValidator<T>` equivalent) collects all errors and never fail-fasts:

```python
# src/<package>/application/orders/create_order/validator.py
from ...abstractions.validation import ValidationError, ValidationResult
from .command import CreateOrderCommand


class CreateOrderCommandValidator:
    async def validate(self, command: CreateOrderCommand) -> ValidationResult:
        errors: list[ValidationError] = []
        if not command.name.strip():
            errors.append(ValidationError("name", "Name is required", "REQUIRED"))
        elif len(command.name) > 100:
            errors.append(ValidationError("name", "Max 100 chars", "MAX_LENGTH"))
        if not command.items:
            errors.append(ValidationError("items", "At least one item required", "REQUIRED"))
        return ValidationResult.failure(errors) if errors else ValidationResult.success()
```

The Mediator **validation behavior** (the `ValidationBehavior<,>` pipeline equivalent) runs it and short-circuits with a failed `Result`:

```python
# src/<package>/application/behaviors/validation.py
from __future__ import annotations

from typing import Callable

from ..abstractions.messaging import Next
from ..abstractions.validation import ValidationResult
from ...domain.abstractions.error import Error
from ...domain.abstractions.result import Result


def make_validation_behavior(validators: dict[type, object]):
    async def behavior(request: object, next: Next) -> Result:
        validator = validators.get(type(request))
        if validator is not None:
            res: ValidationResult = await validator.validate(request)
            if not res.is_valid:
                detail = "; ".join(f"{e.field}: {e.message}" for e in res.errors)
                return Result.fail(Error("Validation.Failed", detail))
        return await next()
    return behavior

# register: mediator.add_behavior(make_validation_behavior({CreateOrderCommand: CreateOrderCommandValidator()}))
```

---

## Built-in validator reference

```python
# strings
Field(min_length=2, max_length=100)        # Length / Min / Max
Field(pattern=r"^[a-zA-Z]+$")              # Matches
EmailStr                                    # EmailAddress

# numbers
Field(gt=0)        # GreaterThan          Field(ge=1)   # GreaterThanOrEqualTo
Field(lt=100)      # LessThan             Field(le=99)  # LessThanOrEqualTo
Field(ge=1, le=100)                        # InclusiveBetween
Decimal + Field(max_digits=10, decimal_places=2)   # PrecisionScale

# collections
Field(min_length=1, max_length=10)         # NotEmpty + size cap

# comparison / cross-field
@model_validator(mode="after")             # EndDate > StartDate, password == confirm

# enums: just annotate with the Enum type — Pydantic validates membership
status: Status
```

---

## Critical Rules

1. **Two layers** — Pydantic at the boundary (422), command validator in the Mediator behavior (Result.fail).
2. **Validators only validate** — no DB writes, no mutation, no business decisions.
3. **Sync/cheap checks first**; reserve DB existence checks for the handler.
4. **One validator per command** — focused and testable.
5. **Reuse with `Annotated` types** (`StrictEmail`, `ZipCode`) — the `SetValidator` equivalent.
6. **Use proper types** (`UUID`, `Decimal`, `Enum`) so half the rules vanish.
7. **Always bound collections** (`Field(max_length=...)`).
8. **Clear, machine-friendly errors** — `(field, message, code)`.
9. **Don't duplicate domain invariants** — the entity factory still validates itself.
10. **Cross-field rules → `@model_validator(mode="after")`**, not ad-hoc `Must`.

---

## Anti-Patterns to Avoid

```python
# ❌ WRONG: business logic in a validator (needs services/DB state)
@model_validator(mode="after")
def check_balance(self):
    if account_service.balance() < self.amount:   # belongs in the handler
        raise ValueError("insufficient funds")
# ✅ CORRECT: only shape/format here; the handler asks the domain

# ❌ WRONG: mutating in a validator (side effects)
@field_validator("email")
def lower(cls, v):
    some_global.last_email = v        # no side effects
    return v.lower()
# ✅ CORRECT: pure normalization only
@field_validator("email")
def lower(cls, v): return v.strip().lower()

# ❌ WRONG: stringly-typed id you then parse
class Cmd(BaseModel):
    id: str
# ✅ CORRECT: let the type validate
class Cmd(BaseModel):
    id: UUID
```

---

## Related Skills

- `02-cqrs-command-generator` — commands the validators guard
- `10-pipeline-behaviors` — where the validation behavior plugs into the Mediator
- `08-result-pattern` — `Result`/`ValidationResult`
- `07-fastapi-endpoints` — boundary validation via request models
