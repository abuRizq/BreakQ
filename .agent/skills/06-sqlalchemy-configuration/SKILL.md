---
name: sqlalchemy-configuration
description: "Maps domain entities to PostgreSQL tables with SQLAlchemy 2.0 imperative (classical) mapping — keeping the domain ORM-free — plus relationships, value-object composites, enums, JSONB, soft delete, audit hooks, and Alembic migrations."
version: 2.0.0
language: Python
framework: Python 3.11+
dependencies: SQLAlchemy 2.0, asyncpg, Alembic
---

# SQLAlchemy Configuration Generator (Python)

## Overview

The EF Core "Fluent API in a separate configuration class, keep the domain clean" philosophy maps directly to SQLAlchemy **imperative (classical) mapping**: tables are declared separately and bound to the pure-Python domain entities via `registry.map_imperatively(...)`. The domain classes keep their `_private` attributes and **import nothing from SQLAlchemy**.

| EF Core Fluent API | SQLAlchemy 2.0 |
|--------------------|----------------|
| `IEntityTypeConfiguration<T>` | a `Table(...)` + `registry.map_imperatively(T, table, properties=...)` |
| `ToTable("user")` | `Table("user", metadata, ...)` |
| `HasKey` / `ValueGeneratedNever` | `Column(..., primary_key=True)` (app supplies the UUID) |
| `Property().HasMaxLength(100)` | `Column(String(100))` |
| `HasOne/HasMany` | `relationship(...)` with `ForeignKey` |
| `OwnsOne` (value object) | `composite(...)` (multi-column) |
| `HasConversion<string>()` (enum) | `Enum(MyEnum, native_enum=False)` or a `TypeDecorator` |
| `HasQueryFilter` (soft delete) | `with_loader_criteria` ORM event |
| Shadow audit props | `before_insert`/`before_update` mapper events (see `18-audit-trail`) |
| `dotnet ef migrations` | **Alembic** (`alembic revision --autogenerate`) |

> **Why imperative, not Declarative `Mapped[...]`?** Declarative columns live *on* the class, coupling the domain to SQLAlchemy. Imperative mapping puts every DB concern in infrastructure — the Clean Architecture invariant. (If you decide the domain may depend on SQLAlchemy, Declarative is fine and terser; pick one and be consistent.)

---

## Naming convention & metadata

```python
# src/<package>/infrastructure/database.py
from sqlalchemy import MetaData
from sqlalchemy.orm import registry

# snake_case constraint names (the EFCore.NamingConventions equivalent)
NAMING = {
    "ix": "ix_%(table_name)s_%(column_0_N_name)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}
metadata = MetaData(naming_convention=NAMING)
mapper_registry = registry(metadata=metadata)
Base = mapper_registry.generate_base()   # used for infra-only tables (outbox, audit)
```

---

## Template: Basic entity mapping

```python
# src/<package>/infrastructure/mappings/order.py
from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import Boolean, Column, DateTime, Index, String, Table, text
from sqlalchemy.dialects.postgresql import UUID as PgUUID

from ...domain.orders.order import Order
from ..database import mapper_registry, metadata

order_table = Table(
    "order",
    metadata,
    Column("id", PgUUID(as_uuid=True), primary_key=True),            # app-generated UUID
    Column("name", String(100), nullable=False),
    Column("description", String),                                   # TEXT (unbounded)
    Column("is_active", Boolean, nullable=False, server_default=text("true")),
    Column("organization_id", PgUUID(as_uuid=True), nullable=False, index=True),
    Column("created_at", DateTime(timezone=True), nullable=False,
           server_default=text("now() AT TIME ZONE 'UTC'")),
    Column("updated_at", DateTime(timezone=True), nullable=False,
           server_default=text("now() AT TIME ZONE 'UTC'")),
    Index("uq_order_org_name", "organization_id", "name", unique=True),
)


def map_order() -> None:
    """Bind the table to the PURE domain class. Map columns to the private
    attribute names (the entity exposes read-only properties)."""
    mapper_registry.map_imperatively(
        Order,
        order_table,
        properties={
            "_id": order_table.c.id,
            "_name": order_table.c.name,
            "_description": order_table.c.description,
            "_is_active": order_table.c.is_active,
            "_created_at": order_table.c.created_at,
            "_updated_at": order_table.c.updated_at,
        },
    )
```

---

## Template: Relationships

```python
# one-to-many: order -> items ; with cascade delete
from sqlalchemy import ForeignKey
from sqlalchemy.orm import relationship

order_item_table = Table(
    "order_item",
    metadata,
    Column("id", PgUUID(as_uuid=True), primary_key=True),
    Column("order_id", PgUUID(as_uuid=True),
           ForeignKey("order.id", ondelete="CASCADE"), nullable=False),
    Column("name", String(100), nullable=False),
    Column("sort_order", Integer, nullable=False, server_default=text("0")),
    Index("uq_order_item_order_name", "order_id", "name", unique=True),
)

def map_order_with_items() -> None:
    mapper_registry.map_imperatively(OrderItem, order_item_table, properties={
        "_id": order_item_table.c.id,
        "_parent_id": order_item_table.c.order_id,
        "_name": order_item_table.c.name,
        "_sort_order": order_item_table.c.sort_order,
    })
    mapper_registry.map_imperatively(Order, order_table, properties={
        # ... scalar columns as above ...
        "_children": relationship(
            OrderItem,
            cascade="all, delete-orphan",   # aggregate owns its children
            order_by=order_item_table.c.sort_order,
            lazy="selectin",                # avoid N+1 / lazy-load-in-async pitfalls
        ),
    })

# many-to-one with RESTRICT: use ForeignKey("organization.id", ondelete="RESTRICT")
# self-reference: Column("parent_id", ForeignKey("order.id"), nullable=True)
#                 + relationship(Order, remote_side=[order_table.c.id])
# many-to-many: a join Table with two FKs + relationship(secondary=join_table)
```

> In async SQLAlchemy, **lazy loading raises** outside a sync context — always set `lazy="selectin"`/`"joined"` on relationships or eager-load explicitly with `selectinload` (see `05-repository-pattern`).

---

## Template: Value objects (the `OwnsOne` equivalent → `composite`)

```python
from sqlalchemy import Numeric
from sqlalchemy.orm import composite

# Money(amount: Decimal, currency: str) value object → two columns
price_amount = Column("price_amount", Numeric(18, 2), nullable=False)
price_currency = Column("price_currency", String(3), nullable=False)
product_table = Table("product", metadata,
    Column("id", PgUUID(as_uuid=True), primary_key=True),
    price_amount, price_currency,
    Column("email", String(255), nullable=False, unique=True),   # Email single-column VO
)

def map_product() -> None:
    mapper_registry.map_imperatively(Product, product_table, properties={
        "_id": product_table.c.id,
        # composite rebuilds Money(amount, currency) from the two columns
        "_price": composite(Money, product_table.c.price_amount, product_table.c.price_currency),
        # single-column VO: composite with a one-arg factory, or a TypeDecorator
        "_email": composite(lambda v: Email(v), product_table.c.email),
    })
```

(`Address` with 5 columns works the same way — one `composite(Address, street, city, state, zip, country)`.)

---

## Enums, JSONB, arrays, full-text

```python
import enum
from sqlalchemy import Enum
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, TSVECTOR

class Status(enum.StrEnum):
    PENDING = "pending"
    SHIPPED = "shipped"

Column("status", Enum(Status, native_enum=False, length=50), nullable=False)  # stored as text
Column("metadata", JSONB)                       # arbitrary dict
Column("tags", ARRAY(String))                   # text[]
# generated tsvector + GIN index → add via Alembic op.execute (see below)
```

For a **typed** JSONB value object, use a `TypeDecorator` backed by Pydantic:

```python
from sqlalchemy import TypeDecorator
from sqlalchemy.dialects.postgresql import JSONB
from pydantic import TypeAdapter

class PydanticJSONB(TypeDecorator):
    impl, cache_ok = JSONB, True
    def __init__(self, model: type):
        super().__init__(); self._adapter = TypeAdapter(model)
    def process_bind_param(self, value, dialect):
        return self._adapter.dump_python(value, mode="json") if value is not None else None
    def process_result_value(self, value, dialect):
        return self._adapter.validate_python(value) if value is not None else None
```

---

## Soft delete (the `HasQueryFilter` equivalent)

```python
from sqlalchemy import event
from sqlalchemy.orm import Session, with_loader_criteria

class SoftDeleteMixinMarker: ...   # tag mapped classes that have is_deleted

@event.listens_for(Session, "do_orm_execute")
def _filter_soft_deleted(state) -> None:
    if state.is_select and not state.execution_options.get("include_deleted", False):
        state.statement = state.statement.options(
            with_loader_criteria(SoftDeleteMixinMarker,
                                 lambda cls: cls.is_deleted.is_(False),
                                 include_aliases=True)
        )
# escape hatch: session.execute(stmt, execution_options={"include_deleted": True})
```

---

## Audit fields (mapper events — see `18-audit-trail`)

```python
from datetime import datetime, timezone
from sqlalchemy import event

@event.listens_for(Order, "before_insert", propagate=True)
def _set_created(mapper, conn, target) -> None:
    now = datetime.now(timezone.utc)
    target._created_at = target._updated_at = now

@event.listens_for(Order, "before_update", propagate=True)
def _set_updated(mapper, conn, target) -> None:
    target._updated_at = datetime.now(timezone.utc)
```

---

## Column type reference

| Python | PostgreSQL | SQLAlchemy |
|--------|-----------|------------|
| `str` (unbounded) | `text` | `String` (no length) |
| `str` (bounded) | `varchar(n)` | `String(n)` |
| `Decimal` | `numeric(p,s)` | `Numeric(18, 2)` |
| `datetime` (UTC) | `timestamptz` | `DateTime(timezone=True)` |
| `uuid.UUID` | `uuid` | `postgresql.UUID(as_uuid=True)` |
| `bool` | `boolean` | `Boolean` |
| `bytes` | `bytea` | `LargeBinary` |
| `dict` | `jsonb` | `postgresql.JSONB` |
| `list[str]` | `text[]` | `postgresql.ARRAY(String)` |

---

## Wiring all mappings

```python
# src/<package>/infrastructure/mappings/__init__.py
def configure_mappings() -> None:
    """Call ONCE at startup, before any query, AFTER importing every mapping module."""
    map_order_with_items()
    map_product()
    # ... all aggregates
```

---

## Migrations (Alembic — the `dotnet ef` equivalent)

```bash
pip install alembic
alembic init -t async migrations          # async template (SQLAlchemy async engine)
```

| Task | `dotnet ef` | Alembic |
|------|-------------|---------|
| New migration (autogenerate) | `migrations add X` | `alembic revision --autogenerate -m "X"` |
| Apply latest | `database update` | `alembic upgrade head` |
| Apply to a target | `database update X` | `alembic upgrade <rev>` |
| Roll back one | — | `alembic downgrade -1` |
| Roll back all | `database update 0` | `alembic downgrade base` |
| Emit SQL (offline) | `migrations script --idempotent` | `alembic upgrade head --sql` |
| List / status | `migrations list` | `alembic history` / `alembic current` |

Point `migrations/env.py` at the metadata so autogenerate works:

```python
# migrations/env.py
from <package>.infrastructure.database import metadata
from <package>.infrastructure.mappings import configure_mappings
configure_mappings()                 # imperative mapping registers Tables on metadata
target_metadata = metadata
```

> **Always review autogenerated migrations** — Alembic detects table/column adds/drops but misses server-side defaults, CHECK constraints, enum value changes, and data moves. Edit the revision before committing.

### Custom SQL, data, partial/GIN indexes in a revision

```python
def upgrade() -> None:
    # trigger / function
    op.execute("""
        CREATE FUNCTION set_updated_at() RETURNS trigger AS $$
        BEGIN NEW.updated_at = now(); RETURN NEW; END; $$ LANGUAGE plpgsql;
    """)
    op.execute("CREATE TRIGGER trg_order_updated BEFORE UPDATE ON \"order\" "
               "FOR EACH ROW EXECUTE FUNCTION set_updated_at();")
    # data seed
    op.bulk_insert(role_table, [{"id": str(uuid.uuid4()), "name": "Admin"},
                                {"id": str(uuid.uuid4()), "name": "User"}])
    # partial index
    op.create_index("ix_orders_pending", "order", ["created_at"],
                    postgresql_where=sa.text("status = 'pending'"))
    # full-text GIN
    op.execute("ALTER TABLE product ADD COLUMN search_vector tsvector "
               "GENERATED ALWAYS AS (to_tsvector('english', coalesce(name,''))) STORED;")
    op.create_index("ix_product_search", "product", ["search_vector"],
                    postgresql_using="gin")

def downgrade() -> None:
    op.drop_index("ix_product_search", table_name="product")
    # ... reverse every step ...
```

### Production application

- **Run migrations as a separate CI/CD step** (`alembic upgrade head`), never auto-migrate inside the app at request time.
- For zero-downtime, follow the **expand → migrate → contract** pattern (add nullable column → backfill → enforce/drop) across releases.

---

## Critical Rules

1. **Imperative mapping** — domain stays free of SQLAlchemy imports.
2. **One mapping module per aggregate** — mirrors one config-per-entity.
3. **`snake_case`** tables/columns + a `MetaData` naming convention for constraints.
4. **App-generated UUID PKs** — `primary_key=True`, no autoincrement.
5. **Always bound string lengths** (`String(100)`), explicit numeric precision (`Numeric(18,2)`).
6. **Set relationship cascade + `ondelete` explicitly** (`delete-orphan` for owned children).
7. **Never lazy-load in async** — `lazy="selectin"` or eager-load.
8. **Index foreign keys** — not automatic.
9. **Value objects via `composite`** — not flattened ad-hoc.
10. **Review every autogenerated Alembic revision** before applying.

---

## Anti-Patterns to Avoid

```python
# ❌ WRONG: Declarative columns ON the domain class (couples domain to ORM)
class User(Base):
    name: Mapped[str] = mapped_column(String(100))
# ✅ CORRECT: pure domain + imperative mapping in infrastructure
mapper_registry.map_imperatively(User, user_table, properties={"_name": user_table.c.name})

# ❌ WRONG: unbounded varchar by omission
Column("name", String)          # fine for TEXT, but be deliberate
# ✅ CORRECT: bound it when it should be bounded
Column("name", String(100), nullable=False)

# ❌ WRONG: lazy relationship in async (raises MissingGreenlet at access)
relationship(OrderItem)
# ✅ CORRECT
relationship(OrderItem, lazy="selectin", cascade="all, delete-orphan")

# ❌ WRONG: auto-migrate at app startup in prod
async with engine.begin() as conn:
    await conn.run_sync(metadata.create_all)
# ✅ CORRECT: alembic upgrade head as a deploy step
```

---

## Related Skills

- `04-domain-entity-generator` — the pure entities being mapped
- `05-repository-pattern` — queries over the mapped models
- `18-audit-trail` — audit columns via mapper events
- `23-postgresql-best-practices` — indexing, JSONB, full-text tuning
