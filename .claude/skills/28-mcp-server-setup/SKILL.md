---
name: mcp-server-setup
description: "Model Context Protocol (MCP) server in Python with the official SDK (FastMCP) — tool definitions from type hints + docstrings, dependency injection via a lifespan context, Mediator integration to the application layer, and stdio/streamable-HTTP transports."
version: 2.0.0
language: Python
framework: Python 3.11+
dependencies: mcp (official Python SDK)
---

# MCP Server Setup (Python)

## Overview

Exposes the application layer to AI agents over the **Model Context Protocol** using the official **Python SDK** (`mcp`, with the high-level `FastMCP` API) — the equivalent of `ModelContextProtocol.AspNetCore`.

| .NET (`ModelContextProtocol.AspNetCore`) | Python (`mcp` / FastMCP) |
|------------------------------------------|--------------------------|
| `[McpServerToolType]` class | a module of `@mcp.tool()` functions |
| `[McpServerTool]` method → `Task<string>` | `@mcp.tool()` `async def` (returns str/dict) |
| `[Description("...")]` | the function/param **docstring + type hints** (schema auto-derived) |
| `WithToolsFromAssembly()` | import the tool modules (decorators self-register) |
| `app.MapMcp()` SSE | `mcp.run(transport="streamable-http")` or `"stdio"` |
| constructor-inject `IMediator` | the Mediator from the **lifespan context** |

**Install:** `pip install "mcp[cli]"`

---

## Server + DI via lifespan context

```python
# src/<package>/mcp/server.py
from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import dataclass

from mcp.server.fastmcp import FastMCP

from ..application.abstractions.messaging import Mediator
from ..infrastructure.configure import build_container


@dataclass
class AppContext:
    mediator: Mediator


@asynccontextmanager
async def lifespan(server: FastMCP):
    container = build_container()       # wires repos, UoW, mediator (composition root)
    try:
        yield AppContext(mediator=container.mediator())
    finally:
        await container.dispose()       # close the engine, scheduler, etc.


mcp = FastMCP("yourproject", lifespan=lifespan)
```

---

## Tools (the `[McpServerTool]` equivalent)

FastMCP derives the JSON schema from **type hints + docstring** — no attributes needed. Tools reach the application via the Mediator from the lifespan context.

```python
# src/<package>/mcp/tools.py
import json
from uuid import UUID

from mcp.server.fastmcp import Context

from ..application.tasks.create_task.command import CreateTaskCommand
from ..application.tasks.get_tasks.query import GetTasksQuery
from .server import mcp


@mcp.tool()
async def get_data(id: str, ctx: Context) -> str:
    """Get data by id.

    Args:
        id: The UUID to retrieve.
    """
    mediator = ctx.request_context.lifespan_context.mediator
    result = await mediator.send(GetDataQuery(UUID(id)))
    if result.is_failure:
        return f"Error: {result.error.description}"        # surface domain errors as text
    return json.dumps(result.value, default=str, indent=2)


@mcp.tool()
async def create_task(
    title: str,
    description: str,
    priority: str,
    ctx: Context,
    tags: list[str] | None = None,
) -> str:
    """Create a task with a priority and optional tags.

    Args:
        title: Task title.
        description: Detailed description.
        priority: One of "low", "medium", "high".
        tags: Optional list of tag strings.
    """
    if priority.lower() not in {"low", "medium", "high"}:
        return "Error: priority must be low, medium, or high"
    mediator = ctx.request_context.lifespan_context.mediator
    result = await mediator.send(
        CreateTaskCommand(title=title, description=description,
                          priority=priority.lower(), tags=tags or []))
    if result.is_failure:
        return f"Error: {result.error.description}"
    return json.dumps({"task_id": str(result.value), "title": title}, indent=2)


@mcp.tool()
async def get_tasks(ctx: Context, status: str | None = None,
                    priority: str | None = None) -> str:
    """List tasks, optionally filtered by status and/or priority."""
    mediator = ctx.request_context.lifespan_context.mediator
    result = await mediator.send(GetTasksQuery(status=status, priority=priority))
    if result.is_failure:
        return f"Error: {result.error.description}"
    return json.dumps([t.model_dump(mode="json") for t in result.value], indent=2)
```

> **Pythonic win:** complex parameters are real typed args (`tags: list[str] | None`) — FastMCP builds the schema and validates them, so the C# habit of passing JSON strings and hand-deserializing disappears.

---

## Resources & prompts (optional)

```python
@mcp.resource("task://{task_id}")
async def task_resource(task_id: str) -> str:
    """Expose a task as a readable MCP resource."""
    ...

@mcp.prompt()
def triage_prompt(area: str) -> str:
    """A reusable prompt template the client can invoke."""
    return f"Triage all open tasks in the {area} area and propose priorities."
```

---

## Running

```python
# src/<package>/mcp/__main__.py
from .server import mcp
from . import tools  # noqa: F401 — importing registers the @mcp.tool() functions

if __name__ == "__main__":
    mcp.run(transport="stdio")              # for local agent clients (Claude Desktop, etc.)
    # mcp.run(transport="streamable-http")  # for networked/SSE clients on an HTTP port
```

```bash
python -m <package>.mcp            # stdio
# or, during development:
mcp dev src/<package>/mcp/server.py
```

---

## Key Points

1. **Tools auto-register** by importing the module (decorators do it) — the `WithToolsFromAssembly` analog.
2. **Always go through the Mediator** — never touch repositories/domain directly from a tool.
3. **Type hints + docstrings define the schema** — no `[Description]` attributes; keep docstrings accurate (the client reads them).
4. **Handle `Result`** — check `is_failure`, return the error as text.
5. **Validate inputs** before dispatching.
6. **Typed params, not JSON strings** — let FastMCP validate complex args.
7. **Inject deps via the lifespan context** (`ctx.request_context.lifespan_context`).
8. **`stdio` for local agents, `streamable-http` for networked** clients.
9. **Return JSON-serializable data** (use `default=str` for UUID/datetime, or `.model_dump(mode="json")`).
10. **Don't expose destructive tools without guards** — MCP tools are agent-callable.

---

## Related Skills

- `02-cqrs-command-generator` / `03-cqrs-query-generator` — the commands/queries tools dispatch
- `24-logging-configuration` — structured logs for tool calls
- `17-health-checks` — server health
- `mcp-agent` (agent) — designs/extends this server
