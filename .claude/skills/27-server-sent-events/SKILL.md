---
name: server-sent-events
description: "Server-Sent Events (SSE) for real-time server→client streaming in FastAPI via sse-starlette — basic streams, asyncio.Queue fan-out broadcasts, Last-Event-ID replay/reconnection, heartbeats, disconnect handling, and progress streaming. A lightweight standards-based alternative to WebSockets."
version: 2.0.0
language: Python
framework: Python 3.11+ / FastAPI
dependencies: sse-starlette
---

# Server-Sent Events (Python / FastAPI)

## Overview

SSE streams one-way (server → client) over plain HTTP (`text/event-stream`) with native browser auto-reconnect. The FastAPI equivalent of .NET's `Results.ServerSentEvents(...)` is **`sse-starlette`**'s `EventSourceResponse`, which consumes an async generator.

| .NET 10 SSE | Python / sse-starlette |
|-------------|------------------------|
| `Results.ServerSentEvents(IAsyncEnumerable<T>)` | `EventSourceResponse(async_gen())` |
| `SseItem<T>` (id/event/data) | `ServerSentEvent(data=, event=, id=, retry=)` |
| `ChannelReader<T>` fan-out | `asyncio.Queue` per subscriber + a broadcaster |
| `Last-Event-ID` replay | read `request.headers.get("last-event-id")` + a ring buffer |
| keep-alive | `EventSourceResponse(..., ping=15)` |
| client `EventSource` | identical — native browser API |

**Use SSE for**: notifications, dashboards, log/activity tailing, progress. **Use WebSockets** for bidirectional/chat/games.

---

## Template: Basic stream

```python
# src/<package>/api/streams/orders.py
from __future__ import annotations

import asyncio
import json

from fastapi import APIRouter, Request
from sse_starlette.sse import EventSourceResponse, ServerSentEvent

router = APIRouter(prefix="/api/orders", tags=["Orders"])


@router.get("/stream")
async def stream_orders(request: Request, queue=Depends(get_order_queue)) -> EventSourceResponse:
    async def event_generator():
        while True:
            if await request.is_disconnected():      # stop when the client goes away
                break
            order = await queue.get()
            yield ServerSentEvent(data=json.dumps(order), event="orders")

    return EventSourceResponse(event_generator(), ping=15)   # 15s heartbeat comments
```

### Client (native browser `EventSource` — no library)

```javascript
const es = new EventSource('/api/orders/stream', { withCredentials: true });
es.addEventListener('orders', (e) => addOrderToTable(JSON.parse(e.data)));
es.onerror = () => { /* browser auto-reconnects, replaying Last-Event-ID */ };
// es.close();  // when done
```

---

## Template: Broadcast fan-out (the Channel equivalent)

`asyncio.Queue` per subscriber; a broadcaster pushes to all:

```python
# src/<package>/infrastructure/streaming/broadcaster.py
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager


class Broadcaster:
    """Fan-out hub. Each subscriber gets its own bounded queue."""

    def __init__(self, maxsize: int = 100) -> None:
        self._subscribers: set[asyncio.Queue] = set()
        self._maxsize = maxsize

    @asynccontextmanager
    async def subscribe(self):
        q: asyncio.Queue = asyncio.Queue(maxsize=self._maxsize)
        self._subscribers.add(q)
        try:
            yield q
        finally:
            self._subscribers.discard(q)             # always clean up on disconnect

    async def publish(self, message: dict) -> None:
        for q in list(self._subscribers):
            try:
                q.put_nowait(message)
            except asyncio.QueueFull:
                pass                                  # slow consumer → drop (don't block others)
```

```python
@router.get("/notifications")
async def notifications(request: Request, broadcaster=Depends(get_broadcaster)):
    async def gen():
        async with broadcaster.subscribe() as queue:
            while not await request.is_disconnected():
                try:
                    msg = await asyncio.wait_for(queue.get(), timeout=15)
                    yield ServerSentEvent(data=json.dumps(msg), event="notification")
                except asyncio.TimeoutError:
                    continue                          # loop; ping keeps the socket warm
    return EventSourceResponse(gen(), ping=15)

# elsewhere: await broadcaster.publish({"type": "order_shipped", "id": str(order_id)})
```

---

## Template: Reliable stream with Last-Event-ID replay

```python
# src/<package>/infrastructure/streaming/event_buffer.py
from collections import deque
from itertools import count


class EventBuffer:
    """Ring buffer of recent events for reconnection replay."""

    def __init__(self, maxlen: int = 1000) -> None:
        self._events: deque[tuple[int, dict]] = deque(maxlen=maxlen)
        self._ids = count(1)

    def add(self, payload: dict) -> tuple[int, dict]:
        eid = next(self._ids)
        self._events.append((eid, payload))
        return eid, payload

    def after(self, last_id: int):
        return [(eid, p) for eid, p in self._events if eid > last_id]
```

```python
@router.get("/stream/reliable")
async def reliable_stream(request: Request, queue=Depends(get_order_queue),
                          buffer=Depends(get_event_buffer)) -> EventSourceResponse:
    last_event_id = request.headers.get("last-event-id")   # browser resends on reconnect

    async def gen():
        # 1) replay anything missed since the client's last id
        if last_event_id and last_event_id.isdigit():
            for eid, payload in buffer.after(int(last_event_id)):
                yield ServerSentEvent(id=str(eid), data=json.dumps(payload), event="orders")
        # 2) stream live, recording each into the buffer with a monotonic id
        while not await request.is_disconnected():
            order = await queue.get()
            eid, payload = buffer.add(order)
            yield ServerSentEvent(id=str(eid), data=json.dumps(payload), event="orders")

    return EventSourceResponse(gen(), ping=15)
```

---

## Template: Progress streaming for a long task

```python
@router.get("/jobs/{job_id}/progress")
async def job_progress(request: Request, job_id: UUID, jobs=Depends(get_job_tracker)):
    async def gen():
        async for pct in jobs.progress(job_id):     # async generator yielding 0..100
            if await request.is_disconnected():
                break
            yield ServerSentEvent(data=json.dumps({"progress": pct}), event="progress")
            if pct >= 100:
                yield ServerSentEvent(data='{"status":"done"}', event="complete")
                break
    return EventSourceResponse(gen())
```

---

## Auth & filtering

SSE uses ordinary HTTP, so JWT/cookies and the `get_current_user` dependency work unchanged. Filter per-user by checking `current_user` inside the generator (e.g., only forward broadcast messages addressed to that user).

> The browser `EventSource` API can't set an `Authorization` header. Either authenticate via an HttpOnly cookie (`withCredentials: true`) or pass the token as a query param over HTTPS and validate it in a dependency.

---

## Critical Rules

1. **`EventSourceResponse` over an async generator** — yield `ServerSentEvent(...)`.
2. **Always check `request.is_disconnected()`** and exit the loop, freeing resources.
3. **Send heartbeats** (`ping=15`) so proxies/load balancers don't drop idle connections.
4. **Bounded per-subscriber queues**; drop for slow consumers — never let one stall others.
5. **Clean up subscriptions** in `finally` (the `subscribe` context manager does this).
6. **Set event `id`** and honor `Last-Event-ID` for gap-free reconnection.
7. **JSON-encode `data`**; set a meaningful `event` type.
8. **Cookie/dependency auth** — `EventSource` can't set headers.
9. **Use SSE for one-way**; reach for WebSockets only when the client must push.
10. **Mind connection limits** — browsers cap ~6 SSE connections per origin (HTTP/1.1); share one stream or use HTTP/2.

---

## Anti-Patterns to Avoid

```python
# ❌ WRONG: never checking for disconnect → leaked task + queue forever
async def gen():
    while True:
        yield ServerSentEvent(data=await queue.get())
# ✅ CORRECT
async def gen():
    while not await request.is_disconnected():
        yield ServerSentEvent(data=await queue.get())

# ❌ WRONG: unbounded fan-out queue, blocking on a slow client
q = asyncio.Queue(); await q.put(msg)            # backs up memory
# ✅ CORRECT: bounded + non-blocking drop
q = asyncio.Queue(maxsize=100)
try: q.put_nowait(msg)
except asyncio.QueueFull: pass

# ❌ WRONG: no heartbeat → idle connection killed by a proxy
EventSourceResponse(gen())
# ✅ CORRECT
EventSourceResponse(gen(), ping=15)
```

---

## Related Skills

- `07-fastapi-endpoints` — mounting stream routers
- `12-jwt-authentication` — cookie/dependency auth for streams
- `09-domain-events-generator` — domain events that feed broadcasts
