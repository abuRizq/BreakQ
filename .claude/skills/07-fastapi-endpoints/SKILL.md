---
name: fastapi-endpoints
description: "Generates FastAPI endpoints — the Pythonic equivalent of .NET Minimal APIs. Fast, testable HTTP APIs with APIRouter, Pydantic request/response models, dependency-injected Mediator, automatic OpenAPI, and dependency-based auth. Preferred for new Python services."
version: 2.0.0
language: Python
framework: Python 3.11+
dependencies: FastAPI, Uvicorn, Pydantic, custom Mediator
source: FastAPI docs
---

# FastAPI Endpoints Generator (Python)

## Overview

**FastAPI is the Pythonic counterpart of .NET Minimal APIs** — terse, high-performance, ASGI-async, with request/response validation and OpenAPI built in. Endpoints are thin: they translate HTTP ⇄ command/query and delegate to the `Mediator`.

| .NET Minimal API | FastAPI |
|------------------|---------|
| `app.MapGet/MapPost/...` | `@router.get/post/put/delete(...)` |
| `MapGroup("/api/users")` | `APIRouter(prefix="/api/users", tags=[...])` |
| `TypedResults.Ok<T>` / `NotFound` | return a Pydantic model + `status_code` / raise `HTTPException(404)` |
| `Results<Ok<T>, NotFound, BadRequest<Error>>` | return type + `responses={404: ..., 400: ...}` (OpenAPI) |
| `ISender sender` param | `mediator: Mediator = Depends(get_mediator)` |
| `{id:guid}` route constraint | typed path param `user_id: UUID` |
| `RequireAuthorization(Permissions.X)` | `dependencies=[Depends(require_permission("X"))]` |
| Endpoint filter (validation) | automatic via Pydantic body model + dependencies |
| `WithName/WithSummary/Produces` | `name=`, `summary=`, `responses=` kwargs |
| Static handler methods (testable) | plain `async def` functions (directly callable in tests) |

---

## Endpoint Structure

```
src/<package>/api/
├── users/
│   ├── endpoints.py      # APIRouter + handlers
│   └── requests.py       # Pydantic request models
├── dependencies.py       # get_mediator, current_user, require_permission
├── result_http.py        # Result -> HTTP (to_http)
└── main.py               # app factory, routers, middleware, lifespan
```

---

## Template: Complete CRUD router

```python
# src/<package>/api/users/endpoints.py
from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status

from ...application.users.create_user.command import CreateUserCommand
from ...application.users.delete_user.command import DeleteUserCommand
from ...application.users.get_all_users.query import GetAllUsersQuery, UserListResponse
from ...application.users.get_user_by_id.query import GetUserByIdQuery, UserResponse
from ...application.users.update_user.command import UpdateUserCommand
from ..dependencies import get_mediator, require_permission
from ..result_http import to_http
from .requests import CreateUserRequest, UpdateUserRequest

router = APIRouter(
    prefix="/api/users",
    tags=["Users"],
    dependencies=[Depends(require_permission("users:read"))],  # group-level auth
)


@router.get("/{user_id}", summary="Get user by id",
            responses={404: {"description": "Not found"}})
async def get_by_id(user_id: UUID, mediator=Depends(get_mediator)) -> UserResponse:
    dto = (await mediator.send(GetUserByIdQuery(user_id))).value
    if dto is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND)
    return dto


@router.get("", summary="List users")
async def get_all(mediator=Depends(get_mediator)) -> list[UserListResponse]:
    return (await mediator.send(GetAllUsersQuery())).value


@router.post("", status_code=status.HTTP_201_CREATED, summary="Create user",
             dependencies=[Depends(require_permission("users:write"))])
async def create(request: CreateUserRequest, mediator=Depends(get_mediator)) -> dict[str, str]:
    new_id = to_http(await mediator.send(
        CreateUserCommand(request.name, request.description)))
    return {"id": str(new_id)}


@router.put("/{user_id}", status_code=status.HTTP_204_NO_CONTENT, summary="Update user",
            dependencies=[Depends(require_permission("users:write"))])
async def update(user_id: UUID, request: UpdateUserRequest, mediator=Depends(get_mediator)) -> None:
    to_http(await mediator.send(UpdateUserCommand(user_id, request.name, request.description)))


@router.delete("/{user_id}", status_code=status.HTTP_204_NO_CONTENT, summary="Delete user",
               dependencies=[Depends(require_permission("users:write"))])
async def delete(user_id: UUID, mediator=Depends(get_mediator)) -> None:
    to_http(await mediator.send(DeleteUserCommand(user_id)))
```

`to_http` (from `08-result-pattern`) maps a failed `Result` to the right HTTP status using a domain-code → status table — the single, consistent edge translation that replaces the per-endpoint `result.Error.Code.Contains("NotFound")` branching.

---

## Template: Request models (Pydantic = validation built in)

```python
# src/<package>/api/users/requests.py
from pydantic import BaseModel, Field


class CreateUserRequest(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    description: str | None = Field(default=None, max_length=500)


class UpdateUserRequest(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    description: str | None = Field(default=None, max_length=500)
```

FastAPI validates the body against these models **before** the handler runs and emits a `422` with a structured error list — this is the FastAPI equivalent of the .NET `ValidationFilter<T>` endpoint filter, with zero boilerplate. (Deeper business validation still lives in the Mediator validation behavior — see `11-pydantic-validation`.)

---

## Template: App factory & router registration (the `Program.cs` equivalent)

```python
# src/<package>/api/main.py
from contextlib import asynccontextmanager

from fastapi import FastAPI

from .users.endpoints import router as users_router
from .middleware import register_middleware


@asynccontextmanager
async def lifespan(app: FastAPI):
    configure_mappings()            # SQLAlchemy imperative mapping (06)
    # build the composition root, start the scheduler (15), etc.
    yield
    # graceful shutdown: dispose engine, stop scheduler


def create_app() -> FastAPI:
    app = FastAPI(title="MyApp", version="1.0.0", lifespan=lifespan)
    register_middleware(app)        # exception handler, CORS, request logging (24)
    app.include_router(users_router)
    # app.include_router(products_router) ...
    return app


app = create_app()
# run: uvicorn <package>.api.main:app --reload
```

---

## Template: Custom operations & sub-resources (the `MapGroup` nesting equivalent)

```python
@router.post("/{user_id}/activate", status_code=status.HTTP_200_OK,
             dependencies=[Depends(require_permission("users:write"))])
async def activate(user_id: UUID, mediator=Depends(get_mediator)) -> None:
    to_http(await mediator.send(ActivateUserCommand(user_id)))


# search with query params validated at the boundary
@router.get("/search")
async def search(
    term: str | None = None,
    page_number: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    mediator=Depends(get_mediator),
) -> list[UserResponse]:
    return (await mediator.send(SearchUsersQuery(term, page_number, page_size))).value


# nested sub-resource router
children = APIRouter(prefix="/api/users/{user_id}/children", tags=["Users · Children"])

@children.get("")
async def list_children(user_id: UUID, mediator=Depends(get_mediator)) -> list[ChildResponse]:
    return (await mediator.send(GetUserChildrenQuery(user_id))).value
```

---

## Authorization (dependency-based)

```python
# src/<package>/api/dependencies.py
from fastapi import Depends, HTTPException, status

from .security import CurrentUser, get_current_user   # see 12-jwt-authentication


def require_permission(permission: str):
    """Returns a dependency that 403s unless the caller holds the permission."""
    async def checker(user: CurrentUser = Depends(get_current_user)) -> CurrentUser:
        if permission not in user.permissions:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Insufficient permissions")
        return user
    return checker


def require_roles(*roles: str):
    async def checker(user: CurrentUser = Depends(get_current_user)) -> CurrentUser:
        if not set(roles) & set(user.roles):
            raise HTTPException(status.HTTP_403_FORBIDDEN)
        return user
    return checker
```

Apply at router level (`APIRouter(dependencies=[...])`), per-endpoint (`@router.post(..., dependencies=[...])`), or omit for public endpoints (the FastAPI equivalent of `AllowAnonymous` is simply not adding the dependency).

---

## API versioning

```python
# mount versioned routers under distinct prefixes
v1 = APIRouter(prefix="/api/v1/users", tags=["Users v1"])
v2 = APIRouter(prefix="/api/v2/users", tags=["Users v2"])
# ...define endpoints...
app.include_router(v1)
app.include_router(v2)
```

---

## Testing endpoints

```python
# tests/api/test_users.py — full HTTP round-trip with ASGITransport (no live server)
import httpx
import pytest

from <package>.api.main import create_app


@pytest.mark.anyio
async def test_get_by_id_not_found():
    app = create_app()
    # override DI to inject a fake mediator (see 22-integration-testing)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.get(f"/api/users/{uuid4()}")
    assert resp.status_code == 404


# Or unit-test the handler function directly (it's just async def)
@pytest.mark.anyio
async def test_create_returns_id():
    fake = FakeMediator(send_returns=Result.ok(uuid4()))
    body = await create(CreateUserRequest(name="Ada"), mediator=fake)
    assert "id" in body
```

---

## Critical Rules

1. **Thin endpoints** — translate HTTP ⇄ command/query; never embed business logic.
2. **Inject the `Mediator`** via `Depends(get_mediator)`; don't call repositories from endpoints.
3. **Pydantic models** for request bodies → automatic 422 validation at the boundary.
4. **Typed path/query params** (`user_id: UUID`, `Query(ge=, le=)`) → automatic coercion + validation.
5. **One `to_http`/`HTTPException` mapping** for `Result` → status; no ad-hoc string sniffing.
6. **`APIRouter` per feature**, group-level `dependencies=[...]` for auth-by-default.
7. **Set `status_code=`/`responses=`** so OpenAPI is accurate.
8. **`async def` everywhere** — never block the event loop (offload sync/CPU work to a threadpool).
9. **Organize by feature**, not HTTP verb.
10. **App factory (`create_app`)** so tests build isolated apps.

---

## Anti-Patterns to Avoid

```python
# ❌ WRONG: business logic in the endpoint
@router.post("/users")
async def create(req: CreateUserRequest, repo=Depends(get_repo)):
    if await repo.exists_by_email(req.email):
        raise HTTPException(400, "exists")
    repo.add(User(email=req.email)); await repo.save()
    return {"id": ...}
# ✅ CORRECT: delegate to a command
@router.post("/users", status_code=201)
async def create(req: CreateUserRequest, mediator=Depends(get_mediator)):
    return {"id": str(to_http(await mediator.send(CreateUserCommand(req.email))))}

# ❌ WRONG: a sync def that blocks the event loop
@router.get("/report")
def report():
    return heavy_blocking_call()
# ✅ CORRECT: async, offload CPU/sync work
@router.get("/report")
async def report():
    return await asyncio.to_thread(heavy_blocking_call)

# ❌ WRONG: untyped dict body (no validation, no docs)
@router.post("/users")
async def create(body: dict): ...
# ✅ CORRECT: Pydantic model
async def create(request: CreateUserRequest): ...
```

---

## Related Skills

- `02-cqrs-command-generator` / `03-cqrs-query-generator` — what endpoints dispatch
- `08-result-pattern` — the `to_http` Result→HTTP helper
- `11-pydantic-validation` — request & business validation
- `12-jwt-authentication` / `13-permission-authorization` — securing endpoints
- `07-flask-api-controllers` — class/blueprint-based alternative for non-async stacks
