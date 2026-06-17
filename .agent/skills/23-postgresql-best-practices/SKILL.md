---
name: postgresql-best-practices
description: "PostgreSQL design, naming, indexing, JSONB/full-text, connection pooling, and query optimization for Python apps using asyncpg + SQLAlchemy 2.0 + Alembic."
version: 2.0.0
language: Python / SQL
framework: PostgreSQL 14+, Python 3.11+
dependencies: asyncpg, SQLAlchemy 2.0, Alembic
---

# PostgreSQL Best Practices (Python)

## Overview

PostgreSQL design and performance guidance for a Python stack: **asyncpg** driver + **SQLAlchemy 2.0** async + **Alembic** migrations.

| Category | Best practice |
|----------|---------------|
| Naming | `snake_case` everywhere |
| Primary keys | `uuid` (app-generated) or `bigint` identity |
| Timestamps | `timestamptz`, stored UTC |
| Text | `text` unless a real length cap is needed |
| JSON | `jsonb`, never `json` |
| Indexes | FKs, unique constraints, partial/GIN/trigram as needed |
| Driver | `asyncpg` (fastest async PG driver) |

---

## Naming conventions

`snake_case` for tables/columns; constraint names via a SQLAlchemy `MetaData` naming convention (the EFCore.NamingConventions analog):

```python
NAMING = {
    "ix": "ix_%(table_name)s_%(column_0_N_name)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}
metadata = MetaData(naming_convention=NAMING)   # deterministic, Alembic-stable names
```

---

## Types

```sql
-- ✅ UTC timestamps, jsonb, text, uuid
CREATE TABLE "order" (
    id          uuid PRIMARY KEY,                          -- app-generated (uuid4)
    name        text NOT NULL,
    metadata    jsonb,                                     -- jsonb, not json
    created_at  timestamptz NOT NULL DEFAULT now(),        -- timestamptz, store UTC
    updated_at  timestamptz NOT NULL DEFAULT now()
);
```

- **UUID PKs**: generate in the app (`uuid4`). If insert ordering/locality matters, consider **UUIDv7** (time-ordered) to reduce index fragmentation vs random v4.
- **Money** → `numeric(p,s)`, mapped to Python `Decimal` (never float).
- **`timestamptz`** + `DateTime(timezone=True)`; always work in UTC (`datetime.now(timezone.utc)`).
- **`text`** by default; use `varchar(n)` only when a cap is a real domain rule.

---

## Indexing

```python
# SQLAlchemy / Alembic
from sqlalchemy import Index, text

# FKs are NOT auto-indexed — add them
Index("ix_order_customer_id", "customer_id")

# composite (order matters: most selective / equality columns first)
Index("ix_order_org_created", "organization_id", "created_at")

# partial index — only the rows you query (smaller, faster)
Index("ix_order_pending", "created_at", postgresql_where=text("status = 'pending'"))

# GIN for jsonb containment / arrays
Index("ix_order_meta", "metadata", postgresql_using="gin")

# trigram for ILIKE '%term%' (CREATE EXTENSION pg_trgm first)
Index("ix_order_name_trgm", "name", postgresql_using="gin",
      postgresql_ops={"name": "gin_trgm_ops"})

# covering index (INCLUDE) to enable index-only scans
Index("ix_order_lookup", "organization_id", postgresql_include=["name", "status"])
```

Build indexes online in production migrations with `CREATE INDEX CONCURRENTLY` (`op.create_index(..., postgresql_concurrently=True)` in a non-transactional Alembic step).

---

## JSONB

```sql
-- containment query backed by a GIN index
SELECT * FROM "order" WHERE metadata @> '{"channel": "web"}';
-- extract a field
SELECT metadata->>'channel' AS channel FROM "order";
```

Map a typed JSONB value object with a Pydantic-backed `TypeDecorator` (see `06-sqlalchemy-configuration`). Keep JSONB for genuinely schemaless data — don't model relational data as JSON.

---

## Full-text search

```sql
ALTER TABLE product ADD COLUMN search_vector tsvector
  GENERATED ALWAYS AS (to_tsvector('english', coalesce(name,'') || ' ' || coalesce(description,''))) STORED;
CREATE INDEX ix_product_search ON product USING gin (search_vector);
-- query:
SELECT * FROM product WHERE search_vector @@ plainto_tsquery('english', :q);
```

---

## Connection pooling

```python
from sqlalchemy.ext.asyncio import create_async_engine

engine = create_async_engine(
    "postgresql+asyncpg://user:pass@host/db",
    pool_size=10,            # steady-state connections
    max_overflow=20,         # burst headroom
    pool_pre_ping=True,      # detect dead connections (recycled by PG/proxies)
    pool_recycle=1800,       # recycle every 30 min
)
```

- Size the pool to the DB's `max_connections` budget across **all** app instances — pools multiply.
- Behind **PgBouncer (transaction mode)**, disable client-side pooling (`poolclass=NullPool`) and **turn off prepared-statement caching** for asyncpg (`connect_args={"statement_cache_size": 0}`), since pooled connections rotate.
- Reuse one engine per process; never create an engine per request.

---

## Query optimization

```sql
-- always profile with real data
EXPLAIN (ANALYZE, BUFFERS) SELECT ...;
```

- **Keyset (seek) pagination** for large offsets instead of `OFFSET n` (which scans+discards):

```sql
SELECT * FROM "order" WHERE created_at < :cursor ORDER BY created_at DESC LIMIT 20;
```

- Select only needed columns (helps index-only scans); avoid `SELECT *` in hot paths.
- Avoid N+1 — `selectinload`/`joinedload` (ORM) or one JOIN (Core); see `05`/`19`.
- Batch inserts (`session.add_all` / `executemany`) instead of row-by-row.
- `ANALYZE` after bulk loads so the planner has fresh statistics.

---

## Critical Rules

1. **`snake_case`** identifiers + a `MetaData` naming convention for constraints.
2. **`timestamptz`, store UTC**; `Decimal`/`numeric` for money.
3. **`jsonb` not `json`**; GIN-index containment queries.
4. **Index foreign keys** (not automatic) and high-selectivity filter columns.
5. **Partial / trigram / covering indexes** for soft-delete, ILIKE search, and index-only scans.
6. **`asyncpg` + one engine per process**; size pools against `max_connections`.
7. **PgBouncer transaction mode** → `NullPool` + `statement_cache_size=0`.
8. **Keyset pagination** for deep pages; never huge `OFFSET`.
9. **`EXPLAIN (ANALYZE, BUFFERS)`** before optimizing; `ANALYZE` after bulk loads.
10. **`CREATE INDEX CONCURRENTLY`** for production index builds.

---

## Anti-Patterns to Avoid

```python
# ❌ WRONG: an engine per request (exhausts connections)
def handler(): engine = create_async_engine(url)
# ✅ CORRECT: one shared engine

# ❌ WRONG: float for money
amount = 19.99
# ✅ CORRECT
from decimal import Decimal; amount = Decimal("19.99")

# ❌ WRONG: OFFSET 100000 LIMIT 20 (scans 100020 rows)
# ✅ CORRECT: keyset — WHERE created_at < :cursor ORDER BY created_at DESC LIMIT 20

# ❌ WRONG: unindexed ILIKE '%x%' (sequential scan)
# ✅ CORRECT: pg_trgm GIN index on the column
```

---

## Related Skills

- `06-sqlalchemy-configuration` — mapping, JSONB TypeDecorator, indexes in Alembic
- `19-sql-query-builder` — tuned read queries
- `05-repository-pattern` — eager-loading strategies
- `17-health-checks` — DB connectivity checks
