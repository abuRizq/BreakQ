---
name: flask-api-controllers
description: "Generates class-based RESTful controllers with Flask Blueprints + MethodView — the controller-style alternative to FastAPI for WSGI stacks. Routing, versioning, decorator-based authorization, Mediator integration, and a global error handler."
version: 2.0.0
language: Python
framework: Python 3.11+ / Flask 3
dependencies: Flask, Pydantic, custom Mediator
---

# Flask API Controller Generator (Python)

## Overview

The Pythonic analogue of ASP.NET **MVC controllers** (class-based, attribute-routed) is **Flask `MethodView` inside a Blueprint**. Use this when you're on a WSGI stack, integrating with an existing Flask app, or you prefer class-grouped controllers. **For new async services, prefer `07-fastapi-endpoints`** — it's faster and async-native. Flask 3 supports `async def` views, but each runs on a fresh event loop per request (overhead).

| ASP.NET MVC | Flask |
|-------------|-------|
| `[ApiController] class XController : ControllerBase` | `class XController(MethodView)` |
| `[Route("api/v1/x")]` | `Blueprint("x", __name__, url_prefix="/api/v1/x")` |
| `[HttpGet("{id:guid}")]` method | `def get(self, id: UUID)` on the MethodView |
| `[Authorize]` / `[HasPermission(...)]` | `@require_auth` / `@require_permission(...)` decorators |
| `ISender _sender` | module-level `mediator` / app extension |
| `[FromBody] Request` | `Request.model_validate(request.get_json())` (Pydantic) |
| `CreatedAtAction(...)` | `("", 201, {"Location": url_for(...)})` |
| exception middleware | `@app.errorhandler` |

---

## Controller Structure

```
src/<package>/api/
├── controllers/
│   ├── users.py          # Blueprint + MethodView controller
│   └── requests.py       # Pydantic request models
├── security.py           # require_auth / require_permission decorators
├── errors.py             # error handlers (ProblemDetails)
└── app.py                # create_app(), blueprint registration
```

---

## Template: Class-based CRUD controller

```python
# src/<package>/api/controllers/users.py
from __future__ import annotations

from uuid import UUID

from flask import Blueprint, jsonify, request, url_for
from flask.views import MethodView

from ...application.users.create_user.command import CreateUserCommand
from ...application.users.delete_user.command import DeleteUserCommand
from ...application.users.get_all_users.query import GetAllUsersQuery
from ...application.users.get_user_by_id.query import GetUserByIdQuery
from ...application.users.update_user.command import UpdateUserCommand
from ..result_http import to_response          # Result -> (body, status)
from ..security import require_permission
from .requests import CreateUserRequest, UpdateUserRequest

bp = Blueprint("users", __name__, url_prefix="/api/v1/users")


class UsersController(MethodView):
    # injected by the app factory (see app.py); avoids global import cycles
    init_every_request = False

    def __init__(self, mediator) -> None:
        self._mediator = mediator

    # GET /api/v1/users/<id>
    @require_permission("users:read")
    async def get(self, id: UUID | None = None):
        if id is None:                                   # collection
            result = await self._mediator.send(GetAllUsersQuery())
            return jsonify([r.model_dump(mode="json") for r in result.value])
        result = await self._mediator.send(GetUserByIdQuery(id))
        if result.value is None:
            return jsonify({"code": "User.NotFound"}), 404
        return jsonify(result.value.model_dump(mode="json"))

    # POST /api/v1/users
    @require_permission("users:write")
    async def post(self):
        req = CreateUserRequest.model_validate(request.get_json())
        result = await self._mediator.send(CreateUserCommand(req.name, req.description))
        return to_response(result, success_status=201,
                           location=lambda v: url_for("users.user", id=v, _external=False))

    # PUT /api/v1/users/<id>
    @require_permission("users:write")
    async def put(self, id: UUID):
        req = UpdateUserRequest.model_validate(request.get_json())
        result = await self._mediator.send(UpdateUserCommand(id, req.name, req.description))
        return to_response(result, success_status=204)

    # DELETE /api/v1/users/<id>
    @require_permission("users:write")
    async def delete(self, id: UUID):
        result = await self._mediator.send(DeleteUserCommand(id))
        return to_response(result, success_status=204)


def register(bp: Blueprint, mediator) -> None:
    view = UsersController.as_view("user", mediator)
    bp.add_url_rule("", view_func=view, methods=["GET", "POST"])
    bp.add_url_rule("/<uuid:id>", view_func=view, methods=["GET", "PUT", "DELETE"])
```

`<uuid:id>` is Flask's built-in UUID route converter — the equivalent of `{id:guid}`.

---

## Template: `Result` → Flask response

```python
# src/<package>/api/result_http.py
from __future__ import annotations

from typing import Callable

from flask import jsonify

from ...domain.abstractions.result import Result

_STATUS_BY_CODE = {"User.NotFound": 404, "User.EmailExists": 409}


def to_response(result: Result, *, success_status: int = 200,
                location: Callable[[object], str] | None = None):
    if result.is_failure:
        status = _STATUS_BY_CODE.get(result.error.code, 400)
        return jsonify({"code": result.error.code,
                        "description": result.error.description}), status
    if success_status == 204:
        return "", 204
    body = jsonify({"id": str(result.value)} if location else result.value)
    headers = {"Location": location(result.value)} if location else {}
    return body, success_status, headers
```

---

## Template: Request models (Pydantic)

```python
# src/<package>/api/controllers/requests.py
from pydantic import BaseModel, Field


class CreateUserRequest(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    description: str | None = Field(default=None, max_length=500)


class UpdateUserRequest(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    description: str | None = Field(default=None, max_length=500)
```

A `pydantic.ValidationError` raised by `model_validate` is turned into a 400/422 by the global error handler below — the analogue of `[ApiController]`'s automatic model-state validation.

---

## Authorization decorators

```python
# src/<package>/api/security.py
from __future__ import annotations

from functools import wraps

from flask import abort, g


def require_auth(view):
    @wraps(view)
    async def wrapper(*args, **kwargs):
        if getattr(g, "current_user", None) is None:   # set by auth middleware (12)
            abort(401)
        return await view(*args, **kwargs)
    return wrapper


def require_permission(permission: str):
    def decorator(view):
        @wraps(view)
        async def wrapper(*args, **kwargs):
            user = getattr(g, "current_user", None)
            if user is None:
                abort(401)
            if permission not in user.permissions:
                abort(403)
            return await view(*args, **kwargs)
        return wrapper
    return decorator


def require_roles(*roles: str):
    def decorator(view):
        @wraps(view)
        async def wrapper(*args, **kwargs):
            user = getattr(g, "current_user", None)
            if user is None or not set(roles) & set(user.roles):
                abort(403)
            return await view(*args, **kwargs)
        return wrapper
    return decorator
```

---

## Global error handler (the exception-middleware equivalent)

```python
# src/<package>/api/errors.py
from __future__ import annotations

import structlog
from flask import Flask, jsonify
from pydantic import ValidationError

log = structlog.get_logger(__name__)


def register_error_handlers(app: Flask) -> None:
    @app.errorhandler(ValidationError)
    def _on_validation(exc: ValidationError):
        return jsonify({"title": "Validation Error", "errors": exc.errors()}), 422

    @app.errorhandler(Exception)
    def _on_unhandled(exc: Exception):
        log.error("unhandled_exception", error=str(exc))
        return jsonify({"title": "Server Error",
                        "detail": "An unexpected error occurred."}), 500
```

---

## App factory & versioning

```python
# src/<package>/api/app.py
from flask import Flask

from .controllers import users
from .errors import register_error_handlers


def create_app(mediator) -> Flask:
    app = Flask(__name__)
    register_error_handlers(app)

    # versioning = url_prefix per blueprint
    users.register(users.bp, mediator)     # /api/v1/users
    app.register_blueprint(users.bp)
    # users_v2.register(...); app.register_blueprint(users_v2.bp)  # /api/v2/users
    return app
```

---

## REST conventions

| Operation | Method | URL | Success | Failure |
|-----------|--------|-----|---------|---------|
| Get one | GET | `/<entities>/<id>` | 200 | 404 |
| List | GET | `/<entities>` | 200 | — |
| Create | POST | `/<entities>` | 201 | 400/422 |
| Update | PUT | `/<entities>/<id>` | 204 | 400/404 |
| Delete | DELETE | `/<entities>/<id>` | 204 | 404 |
| Action | POST | `/<entities>/<id>/activate` | 200 | 400/404 |

---

## Critical Rules

1. **Inject the `Mediator`** into the controller; never touch repositories directly.
2. **Thin controllers** — parse → dispatch → map; no business logic.
3. **Pydantic request models** — validate the body, let the error handler format failures.
4. **One `to_response` mapping** for `Result` → status; no per-method branching on error strings.
5. **`<uuid:id>` converters** for type-safe routes.
6. **Decorator-based auth** — `@require_permission(...)`; auth-by-default on sensitive blueprints.
7. **Versioning via `url_prefix`** per blueprint.
8. **Return DTOs**, never domain entities.
9. **Don't catch exceptions in controllers** — let `@app.errorhandler` handle them.
10. **Prefer FastAPI for new async services**; reach for Flask controllers only when the stack demands it.

---

## Anti-Patterns to Avoid

```python
# ❌ WRONG: business logic in the controller
async def post(self):
    if await self._repo.exists(req.name):
        return jsonify({"error": "exists"}), 400
    self._repo.add(...); await self._uow.save_changes()
# ✅ CORRECT: dispatch a command
async def post(self):
    return to_response(await self._mediator.send(CreateUserCommand(req.name)), success_status=201)

# ❌ WRONG: returning a domain entity
return jsonify(user.__dict__)
# ✅ CORRECT: a response DTO
return jsonify(user_response.model_dump(mode="json"))

# ❌ WRONG: try/except per view
try: ...
except Exception as e: return jsonify({"e": str(e)}), 500
# ✅ CORRECT: global @app.errorhandler(Exception)
```

---

## Related Skills

- `07-fastapi-endpoints` — the preferred async API style
- `02-cqrs-command-generator` / `03-cqrs-query-generator` — what controllers dispatch
- `08-result-pattern` — the `to_response` mapping
- `12-jwt-authentication` / `13-permission-authorization` — the auth this references
