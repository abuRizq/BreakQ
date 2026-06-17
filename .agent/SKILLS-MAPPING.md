# Agent Skills Reference

Quick reference showing which skills each agent has access to.

## Quick Matrix

| Skill # | Skill Name | Domain | Application | Infrastructure | API | Web | MCP |
|---------|------------|--------|-------------|----------------|-----|-----|-----|
| 01 | python-clean-architecture | ✅ | ✅ | ✅ | ✅ | - | - |
| 02 | cqrs-command-generator | - | ✅ | - | - | - | - |
| 03 | cqrs-query-generator | - | ✅ | - | - | - | - |
| 04 | domain-entity-generator | ✅ | - | - | - | - | - |
| 05 | repository-pattern | ✅* | - | ✅ | - | - | - |
| 06 | sqlalchemy-configuration | - | - | ✅ | - | - | - |
| 07 | **fastapi-endpoints** | - | - | - | ✅ | - | - |
| 07 | flask-api-controllers | - | - | - | ✅† | - | - |
| 08 | result-pattern | ✅ | ✅ | ✅ | ✅ | - | - |
| 09 | domain-events-generator | ✅ | ✅ | - | - | - | - |
| 10 | pipeline-behaviors | - | ✅ | - | - | - | - |
| 11 | pydantic-validation | - | ✅ | - | - | - | - |
| 12 | jwt-authentication | - | - | ✅ | ✅ | - | - |
| 13 | permission-authorization | - | - | ✅ | ✅ | - | - |
| 14 | outbox-pattern | - | - | ✅ | - | - | - |
| 15 | apscheduler-background-jobs| - | - | ✅ | - | - | - |
| 16.1| email-service-sendgrid | - | - | ✅ | - | - | - |
| 16.2| email-service-aws-ses | - | - | ✅ | - | - | - |
| 17 | health-checks | - | - | ✅ | - | - | - |
| 18 | audit-trail | - | - | ✅ | - | - | - |
| 19 | sql-query-builder | - | - | ✅ | - | - | - |
| 20 | specification-pattern | ✅ | - | ✅ | - | - | - |
| 21 | unit-testing | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ |
| 22 | integration-testing | - | ✅ | ✅ | ✅ | - | - |
| 23 | postgresql-best-practices | - | - | ✅ | - | - | - |
| 24 | logging-configuration | - | ✅ | ✅ | - | - | - |
| 25 | options-pattern | - | ✅ | ✅ | - | - | - |
| 26 | rate-limiting | - | - | - | ✅ | - | - |
| 27 | server-sent-events | - | - | - | ✅ | - | - |
| 28 | mcp-server-setup | - | - | - | - | - | ✅ |

*Domain defines repository **interfaces**, Infrastructure implements them.
†Flask controllers available as fallback for WSGI stacks. **Prefer FastAPI (Modern Python recommendation)**.
‡CQRS skills use an **in-process Mediator** for commands/queries.

## By Agent

### Domain Agent (6 skills)
Core business logic and domain modeling.

- `04-domain-entity-generator` - Entities, value objects, aggregates
- `05-repository-pattern` - Repository interfaces (contracts only)
- `08-result-pattern` - Error handling
- `09-domain-events-generator` - Event definitions
- `20-specification-pattern` - Query specifications
- `21-unit-testing` - Domain tests

**Creates**: Entities, value objects, domain events, repository interfaces, error definitions, specifications

---

### Application Agent (9 skills)
Use case orchestration and workflows using the **Mediator** CQRS pattern.

- `02-cqrs-command-generator` - Commands (Create, Update, Delete) with Mediator
- `03-cqrs-query-generator` - Queries (Get, List, Search) with Mediator
- `09-domain-events-generator` - Event handlers
- `10-pipeline-behaviors` - Interceptors for validation, logging, performance
- `11-pydantic-validation` - Input validation with Pydantic
- `21-unit-testing` - Application tests
- `22-integration-testing` - Workflow tests
- `24-logging-configuration` - structlog usage in handlers
- `25-options-pattern` - Configuration in handlers

**Creates**: Commands, queries, handlers, validators, interceptors, event handlers, DTOs

---

### Infrastructure Agent (18 skills)
Technical implementations and external integrations.

- `05-repository-pattern` - Repository implementations (SQLAlchemy async)
- `06-sqlalchemy-configuration` - Entity mappings and migrations (Alembic)
- `08-result-pattern` - Infrastructure error handling
- `12-jwt-authentication` - JWT generation/validation (PyJWT)
- `13-permission-authorization` - Permissions and roles
- `14-outbox-pattern` - Reliable event publishing
- `15-apscheduler-background-jobs` - Job scheduling
- `16.1-email-service-sendgrid` - SendGrid integration
- `16.2-email-service-aws-ses` - AWS SES integration (aioboto3)
- `17-health-checks` - Service health monitoring
- `18-audit-trail` - Change tracking (SQLAlchemy)
- `19-sql-query-builder` - Performance queries (SQLAlchemy Core)
- `20-specification-pattern` - Specification implementation
- `21-unit-testing` - Infrastructure tests
- `22-integration-testing` - Database tests (Testcontainers)
- `23-postgresql-best-practices` - PostgreSQL optimization + asyncpg
- `24-logging-configuration` - structlog setup
- `25-options-pattern` - pydantic-settings configuration

**Creates**: Repository implementations, SQLAlchemy configurations, Alembic migrations, background jobs, email services, auth setup, health checks, optimized PostgreSQL schemas, logging infrastructure, options configuration

---

### API Agent (9 skills)
HTTP concerns and RESTful endpoints using **FastAPI**.

- **`07-fastapi-endpoints`** - FastAPI endpoints (Primary, modern Python recommended)
- `07-flask-api-controllers` - Controllers (Fallback for WSGI stacks)
- `08-result-pattern` - Error responses
- `12-jwt-authentication` - Auth dependencies
- `13-permission-authorization` - Authorization dependencies
- `21-unit-testing` - API tests
- `22-integration-testing` - Endpoint tests (httpx.AsyncClient)
- `26-rate-limiting` - API rate limiting (SlowAPI/limits)
- `27-server-sent-events` - Real-time server-to-client streaming (sse-starlette)

**Creates**: FastAPI endpoint routers, request/response models, dependencies, authorization handlers, rate limiting policies, SSE streaming endpoints

**Note**: Prefers FastAPI over Flask. Flask available only for specific WSGI integration scenarios.

---

### Web Agent
Frontend and user interface.

- Modern frameworks (React, Vue, Angular)
- CSS frameworks (Tailwind, Bootstrap)
- State management
- Form libraries
- `21-unit-testing` - Component tests

**Creates**: UI components, forms, state management, API integration, authentication flows

---

### MCP Agent (2 skills)
External integrations via Model Context Protocol.

- `28-mcp-server-setup` - FastMCP server setup
- `21-unit-testing` - Tool tests

**Creates**: MCP servers, tools, resources, integration code

---

## Shared Skills

**All Technical Agents** (Domain, Application, Infrastructure, API)
- `01-python-clean-architecture` - Foundation
- `08-result-pattern` - Consistent error handling
- `21-unit-testing` - Testing

**Write-Side Agents** (Domain, Application, Infrastructure, API)
- `22-integration-testing` - Integration tests

**Auth Agents** (Infrastructure, API)
- `12-jwt-authentication`
- `13-permission-authorization`

**Data Agents** (Domain, Infrastructure)
- `05-repository-pattern` - Interface/Implementation split
- `20-specification-pattern` - Query specifications

**Event Agents** (Domain, Application)
- `09-domain-events-generator` - Raise/Handle split

---

## Common Skill Flows

### CRUD Feature (with FastAPI)
1. Domain: `04-domain-entity-generator` → Entity
2. Application: `02-cqrs-command-generator`, `03-cqrs-query-generator` → Commands/Queries
3. Infrastructure: `05-repository-pattern`, `06-sqlalchemy-configuration` → Persistence
4. API: **`07-fastapi-endpoints`** → FastAPI endpoints

### Outbox Pattern
1. Domain: `09-domain-events-generator` → Events
2. Infrastructure: `14-outbox-pattern`, `15-apscheduler-background-jobs` → Reliable publishing

### Authentication
1. Infrastructure: `12-jwt-authentication` → JWT service
2. API: `12-jwt-authentication`, `13-permission-authorization` → Dependencies + authorization

### Complex Query
1. Domain: `20-specification-pattern` → Specification
2. Infrastructure: `19-sql-query-builder` → Optimized query