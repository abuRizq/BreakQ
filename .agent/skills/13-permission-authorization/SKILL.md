---
name: permission-authorization
description: "Fine-grained permission-based authorization for FastAPI via dependencies — permission/role constants, a role→permission map, require_permission / require_roles / require_all dependency factories, role-to-permission expansion at token issue, and resource-based (ownership) checks."
version: 2.0.0
language: Python
framework: Python 3.11+ / FastAPI
dependencies: FastAPI
---

# Permission-Based Authorization (Python / FastAPI)

## Overview

Granular access control beyond simple roles. In ASP.NET this needed a custom attribute + policy provider + authorization handler + claims transformation. In FastAPI it's just **dependencies** — far less machinery.

| .NET | Python / FastAPI |
|------|------------------|
| `Permissions`/`Roles` static consts | module constants or `StrEnum` |
| `RolePermissions` map | a `dict[str, frozenset[str]]` |
| `[HasPermission(...)]` attribute | `Depends(require_permission(...))` factory |
| `PermissionAuthorizationHandler` + policy provider | the dependency *is* the handler — no provider needed |
| `RoleToPermissionClaimsTransformation` | expand roles → permissions when issuing the JWT |
| `[Authorize(Policy="AdminOnly")]` | `Depends(require_roles("admin", "super_admin"))` |
| resource handler (ownership) | a dependency that loads the resource + compares owner |

---

## Permissions, roles, and the role→permission map

```python
# src/<package>/infrastructure/auth/permissions.py
from __future__ import annotations


class Permissions:
    """Format: '{resource}:{action}'. Constants, never magic strings."""
    ORGS_READ = "organizations:read"
    ORGS_WRITE = "organizations:write"
    ORGS_DELETE = "organizations:delete"
    USERS_READ = "users:read"
    USERS_WRITE = "users:write"
    USERS_DELETE = "users:delete"
    USERS_MANAGE_ROLES = "users:manage_roles"
    REPORTS_READ = "reports:read"
    REPORTS_EXPORT = "reports:export"
    ADMIN_ACCESS = "admin:access"


class Roles:
    SUPER_ADMIN = "super_admin"
    ADMIN = "admin"
    MANAGER = "manager"
    ASSOCIATE = "associate"
    VIEWER = "viewer"


P = Permissions
# roles AGGREGATE permissions — code checks permissions, not roles
ROLE_PERMISSIONS: dict[str, frozenset[str]] = {
    Roles.SUPER_ADMIN: frozenset({
        P.ORGS_READ, P.ORGS_WRITE, P.ORGS_DELETE, P.USERS_READ, P.USERS_WRITE,
        P.USERS_DELETE, P.USERS_MANAGE_ROLES, P.REPORTS_READ, P.REPORTS_EXPORT, P.ADMIN_ACCESS,
    }),
    Roles.ADMIN: frozenset({
        P.ORGS_READ, P.ORGS_WRITE, P.USERS_READ, P.USERS_WRITE, P.USERS_MANAGE_ROLES,
        P.REPORTS_READ, P.REPORTS_EXPORT, P.ADMIN_ACCESS,
    }),
    Roles.MANAGER: frozenset({P.ORGS_READ, P.USERS_READ, P.USERS_WRITE, P.REPORTS_READ}),
    Roles.ASSOCIATE: frozenset({P.ORGS_READ, P.USERS_READ}),
    Roles.VIEWER: frozenset({P.ORGS_READ, P.REPORTS_READ}),
}


def permissions_for_roles(roles: list[str]) -> frozenset[str]:
    """Union of every role's permissions (the claims-transformation logic)."""
    out: set[str] = set()
    for role in roles:
        out |= ROLE_PERMISSIONS.get(role, frozenset())
    return frozenset(out)
```

> **Where to expand roles → permissions?** Do it once, at **token issue** (`LoginCommand` puts both `roles` and the expanded `permissions` into the JWT). The request path then reads `permissions` directly from `CurrentUser` — no per-request expansion. If roles change while a token is live, the change takes effect on the next refresh (keep access-token TTL short).

---

## Authorization dependencies (the `[HasPermission]` replacement)

```python
# src/<package>/api/authorization.py
from __future__ import annotations

import structlog
from fastapi import Depends, HTTPException, status

from .security import CurrentUser, get_current_user

log = structlog.get_logger(__name__)


def require_permission(permission: str):
    async def checker(user: CurrentUser = Depends(get_current_user)) -> CurrentUser:
        if permission not in user.permissions:
            log.warning("authz_denied", user_id=str(user.id), needed=permission,
                        has=list(user.permissions))
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Insufficient permissions")
        return user
    return checker


def require_all(*permissions: str):
    """All required (the multiple-[HasPermission] AND semantics)."""
    async def checker(user: CurrentUser = Depends(get_current_user)) -> CurrentUser:
        missing = [p for p in permissions if p not in user.permissions]
        if missing:
            log.warning("authz_denied", user_id=str(user.id), missing=missing)
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Insufficient permissions")
        return user
    return checker


def require_any(*permissions: str):
    async def checker(user: CurrentUser = Depends(get_current_user)) -> CurrentUser:
        if not set(permissions) & set(user.permissions):
            raise HTTPException(status.HTTP_403_FORBIDDEN)
        return user
    return checker


def require_roles(*roles: str):
    async def checker(user: CurrentUser = Depends(get_current_user)) -> CurrentUser:
        if not set(roles) & set(user.roles):
            raise HTTPException(status.HTTP_403_FORBIDDEN)
        return user
    return checker
```

---

## Usage on endpoints

```python
from .authorization import require_all, require_permission, require_roles
from .infrastructure.auth.permissions import Permissions

router = APIRouter(prefix="/api/v1/users", tags=["Users"])

@router.get("/{user_id}", dependencies=[Depends(require_permission(Permissions.USERS_READ))])
async def get(user_id: UUID, mediator=Depends(get_mediator)): ...

@router.post("", dependencies=[Depends(require_permission(Permissions.USERS_WRITE))])
async def create(req: CreateUserRequest, mediator=Depends(get_mediator)): ...

# multiple permissions, ALL required
@router.post("/{user_id}/roles",
             dependencies=[Depends(require_all(Permissions.USERS_WRITE, Permissions.USERS_MANAGE_ROLES))])
async def assign_role(user_id: UUID, req: AssignRoleRequest, mediator=Depends(get_mediator)): ...

# role-based ("AdminOnly")
@router.get("/admin/dashboard", dependencies=[Depends(require_roles(Roles.SUPER_ADMIN, Roles.ADMIN))])
async def dashboard(): ...
```

---

## Imperative checks in handlers (the `IAuthorizationService` equivalent)

When authorization depends on data the endpoint doesn't have, check inside the handler. Inject an `IUserContext` (the application-layer view of the current user — see `12-jwt-authentication`) so the handler stays HTTP-agnostic:

```python
class TransferFundsCommandHandler:
    def __init__(self, user_ctx: IUserContext, accounts: IAccountRepository, uow: IUnitOfWork):
        self._user, self._accounts, self._uow = user_ctx, accounts, uow

    async def handle(self, command: TransferFundsCommand) -> Result[None]:
        if Permissions.ORGS_WRITE not in self._user.permissions:
            return Result.fail(CommonErrors.FORBIDDEN)
        ...
```

---

## Resource-based (ownership) authorization

```python
# src/<package>/api/authorization.py
def require_owner_or_permission(load_resource, owner_of, permission: str):
    """Allow if the caller owns the resource OR holds the override permission."""
    async def checker(resource_id: UUID, user: CurrentUser = Depends(get_current_user),
                      mediator=Depends(get_mediator)) -> CurrentUser:
        resource = await load_resource(mediator, resource_id)
        if resource is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND)
        if owner_of(resource) == user.id or permission in user.permissions:
            return user
        raise HTTPException(status.HTTP_403_FORBIDDEN)
    return checker

# usage:
# dependencies=[Depends(require_owner_or_permission(
#     load_resource=lambda m, rid: m.send(GetDocumentQuery(rid)).value,
#     owner_of=lambda doc: doc.owner_id, permission=Permissions.ADMIN_ACCESS))]
```

---

## Critical Rules

1. **Permission constants, never magic strings** — typos become import errors.
2. **`{resource}:{action}` naming** convention.
3. **Check permissions, not roles** in business code; roles only aggregate permissions.
4. **Expand roles → permissions once at token issue**; read from `CurrentUser` per request.
5. **Multiple permissions = AND** via `require_all`; use `require_any` for OR.
6. **Log authorization denials** for audit (id + needed + held).
7. **Never trust client-supplied permissions** — derive from the verified JWT only.
8. **Authentication ≠ authorization** — `get_current_user` authenticates; these deps authorize.
9. **Resource/ownership checks** when the rule depends on the row, not just the verb.
10. **403 vs 401** — 401 unauthenticated, 403 authenticated-but-forbidden.

---

## Anti-Patterns to Avoid

```python
# ❌ WRONG: scattering role checks
if "admin" in user.roles or "manager" in user.roles: ...
# ✅ CORRECT: a permission check
dependencies=[Depends(require_permission(Permissions.USERS_WRITE))]

# ❌ WRONG: magic string
dependencies=[Depends(require_permission("users:wrte"))]   # typo, silent deny
# ✅ CORRECT: constant
dependencies=[Depends(require_permission(Permissions.USERS_WRITE))]

# ❌ WRONG: trusting the client
perms = request.json()["permissions"]                       # client can't grant itself perms
# ✅ CORRECT: from the verified token (CurrentUser.permissions)
```

---

## Related Skills

- `12-jwt-authentication` — `CurrentUser`/`IUserContext` and token issue
- `07-fastapi-endpoints` — applying `dependencies=[...]`
- `02-cqrs-command-generator` — imperative checks inside handlers
