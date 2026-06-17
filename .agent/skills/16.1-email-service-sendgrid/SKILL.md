---
name: email-service-sendgrid
description: "Email service abstraction with a SendGrid provider for Python — IEmailService Protocol, dynamic-template & raw HTML sends, localization, a kill switch, Result-based error handling, and domain-event integration for transactional emails."
version: 2.0.0
language: Python
framework: Python 3.11+
dependencies: sendgrid, pydantic-settings
---

# Email Service — SendGrid (Python)

## Overview

An `IEmailService` abstraction (in the application layer) with a SendGrid implementation (infrastructure). Same shape as the .NET version: dynamic templates, localization, a send kill switch, structured logging.

| .NET | Python |
|------|--------|
| `IEmailService` interface | `IEmailService` `Protocol` |
| `SendGridClient` | `sendgrid.SendGridAPIClient` (sync SDK → run off-loop) |
| `EmailOptions` (IOptions) | `EmailSettings` (pydantic-settings) |
| `SetTemplateData(...)` | `Mail.dynamic_template_data` |
| throws `EmailSendException` | returns `Result` (don't crash the caller) |

> The official `sendgrid` SDK is **synchronous**. Don't call it directly in an async handler — wrap it in `asyncio.to_thread(...)` so it doesn't block the event loop. (Alternatively call the SendGrid REST API with `httpx.AsyncClient`.)

---

## Interface (application layer)

```python
# src/<package>/application/abstractions/email.py
from __future__ import annotations

from typing import Protocol

from ...domain.abstractions.result import Result


class IEmailService(Protocol):
    async def send(self, to: str, subject: str, html_body: str) -> Result[None]: ...
    async def send_template(self, to: str, template_id: str, data: dict) -> Result[None]: ...
    async def send_welcome(self, to: str, user_name: str, language: str = "en") -> Result[None]: ...
    async def send_password_reset(self, to: str, reset_code: str, language: str = "en") -> Result[None]: ...
```

---

## Settings

```python
# src/<package>/infrastructure/email/settings.py
from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class EmailSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="EMAIL_")

    api_key: str                                      # EMAIL_API_KEY (secret)
    from_email: str
    from_name: str = "My Application"
    enable_sending: bool = True                       # kill switch (off in dev/test)
    app_base_url: str = "https://app.example.com"
    # template ids keyed by "name:lang"
    templates: dict[str, str] = Field(default_factory=dict)
```

---

## SendGrid implementation

```python
# src/<package>/infrastructure/email/sendgrid_service.py
from __future__ import annotations

import asyncio

import structlog
from sendgrid import SendGridAPIClient
from sendgrid.helpers.mail import Mail

from ...application.abstractions.email import IEmailService
from ...domain.abstractions.error import Error
from ...domain.abstractions.result import Result
from .settings import EmailSettings

log = structlog.get_logger("email")


class SendGridEmailService(IEmailService):
    def __init__(self, settings: EmailSettings) -> None:
        self._s = settings
        self._client = SendGridAPIClient(settings.api_key)

    async def send(self, to: str, subject: str, html_body: str) -> Result[None]:
        if not self._s.enable_sending:
            log.info("email_suppressed", to=to, subject=subject)   # dev/test: log, don't send
            return Result.ok(None)
        message = Mail(from_email=(self._s.from_email, self._s.from_name),
                       to_emails=to, subject=subject, html_content=html_body)
        return await self._dispatch(message, to)

    async def send_template(self, to: str, template_id: str, data: dict) -> Result[None]:
        if not self._s.enable_sending:
            log.info("email_suppressed", to=to, template=template_id)
            return Result.ok(None)
        message = Mail(from_email=(self._s.from_email, self._s.from_name), to_emails=to)
        message.template_id = template_id
        message.dynamic_template_data = data
        return await self._dispatch(message, to)

    async def send_welcome(self, to: str, user_name: str, language: str = "en") -> Result[None]:
        return await self.send_template(to, self._template("welcome", language),
                                        {"user_name": user_name,
                                         "login_url": f"{self._s.app_base_url}/login"})

    async def send_password_reset(self, to: str, reset_code: str, language: str = "en") -> Result[None]:
        return await self.send_template(to, self._template("password_reset", language),
                                        {"reset_code": reset_code,
                                         "reset_url": f"{self._s.app_base_url}/reset?code={reset_code}",
                                         "expiration_hours": 24})

    # ── internals ────────────────────────────────────────────────────────
    def _template(self, name: str, language: str) -> str:
        return (self._s.templates.get(f"{name}:{language}")
                or self._s.templates.get(f"{name}:en", ""))

    async def _dispatch(self, message: Mail, to: str) -> Result[None]:
        try:
            # sync SDK → run in a worker thread so the event loop isn't blocked
            resp = await asyncio.to_thread(self._client.send, message)
        except Exception as exc:  # noqa: BLE001
            log.error("email_send_error", to=to, error=str(exc))
            return Result.fail(Error("Email.SendFailed", "Failed to send email"))
        if resp.status_code >= 300:
            log.error("email_send_failed", to=to, status=resp.status_code)
            return Result.fail(Error("Email.SendFailed", f"SendGrid returned {resp.status_code}"))
        log.info("email_sent", to=to, status=resp.status_code)
        return Result.ok(None)
```

---

## Domain-event integration

```python
# src/<package>/application/users/event_handlers.py
import structlog

from ...domain.users.events import UserRegisteredDomainEvent

log = structlog.get_logger(__name__)


class SendWelcomeEmailHandler:
    def __init__(self, email: IEmailService) -> None:
        self._email = email

    async def handle(self, event: UserRegisteredDomainEvent) -> None:
        result = await self._email.send_welcome(event.email, event.name)
        if result.is_failure:
            log.warning("welcome_email_failed", user_id=str(event.user_id), error=result.error.code)
            # don't raise — the outbox will retry; transactional email shouldn't fail registration
```

> For guaranteed delivery, send via the **outbox** (`14-outbox-pattern`): the handler runs from the outbox processor and is retried on failure.

---

## Registration

```python
# composition root
settings = EmailSettings()
container.email_service = SendGridEmailService(settings)
mediator.subscribe(UserRegisteredDomainEvent, lambda: SendWelcomeEmailHandler(container.email_service))
```

```bash
# env / secrets
EMAIL_API_KEY=SG.xxxxx
EMAIL_FROM_EMAIL=noreply@example.com
EMAIL_ENABLE_SENDING=true
```

---

## Critical Rules

1. **Abstraction in application, implementation in infrastructure** — handlers depend on `IEmailService`.
2. **Run the sync SDK off the event loop** (`asyncio.to_thread`) — never block.
3. **Kill switch** (`enable_sending=False`) for dev/test — log instead of sending.
4. **Return `Result`, don't raise** — a failed email must not crash the calling workflow.
5. **API key from env/secret store**, never in code.
6. **Send transactional email via the outbox** for retry/guaranteed delivery.
7. **Templates keyed by name+language** with an `en` fallback.
8. **Never log full email bodies/PII**; log recipient + outcome only.

---

## Related Skills

- `16.2-email-service-aws-ses` — AWS SES provider (same interface)
- `09-domain-events-generator` — events that trigger emails
- `14-outbox-pattern` — reliable delivery
- `25-options-pattern` — `EmailSettings`
