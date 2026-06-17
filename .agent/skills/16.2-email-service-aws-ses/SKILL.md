---
name: email-service-aws-ses
description: "Email service using AWS SES for Python — async sends via aioboto3, file-based HTML templates with placeholder replacement, the shared IEmailService abstraction, a send kill switch, and Result-based error handling."
version: 2.0.0
language: Python
framework: Python 3.11+
dependencies: aioboto3 (or boto3), pydantic-settings, Jinja2 (optional)
---

# Email Service — AWS SES (Python)

## Overview

A drop-in alternative to the SendGrid provider (`16.1-email-service-sendgrid`) implementing the **same `IEmailService`** against **Amazon SES**. Swap providers by changing one composition-root line — handlers are unchanged.

| .NET / SES | Python |
|------------|--------|
| `AmazonSimpleEmailServiceV2Client` | `aioboto3.Session().client("sesv2")` (async) |
| `SendEmailRequest` (Simple) | `send_email(Content={"Simple": {...}})` |
| file template + placeholder replace | Jinja2 / `str.format` render → raw HTML send |
| `Result<T>` + `EmailErrors` | returns `Result` + `Error` (don't raise into the workflow) |
| `IOptions<EmailOptions>` | `SesEmailSettings` (pydantic-settings) |
| Enable/Disable toggle | `enable_sending` kill switch |

> Prefer **aioboto3** (async) so SES calls don't block the event loop. With sync `boto3`, wrap calls in `asyncio.to_thread(...)` (as the SendGrid skill does).

---

## Settings

```python
# src/<package>/infrastructure/email/ses_settings.py
from pydantic_settings import BaseSettings, SettingsConfigDict


class SesEmailSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="SES_")

    region: str = "us-east-1"
    from_email: str                                   # must be a verified SES identity
    from_name: str = "My Application"
    enable_sending: bool = True
    app_base_url: str = "https://app.example.com"
    configuration_set: str | None = None              # for bounce/complaint tracking
    # AWS creds via the default chain (env / IAM role / profile) — never hardcode
```

---

## HTML templates + placeholder replacement

Render templates locally with Jinja2 (autoescape ON), then send raw HTML — templates stay in version control:

```python
# src/<package>/infrastructure/email/templates.py
from jinja2 import Environment, PackageLoader, select_autoescape

_env = Environment(
    loader=PackageLoader("<package>.infrastructure.email", "templates"),
    autoescape=select_autoescape(["html"]),           # XSS-safe substitution
)


def render(name: str, language: str, **context) -> tuple[str, str]:
    """Return (subject, html) from templates/<name>.<lang>.html.
    Define the subject in a {% block subject %}…{% endblock %}."""
    tmpl = _env.get_template(f"{name}.{language}.html")
    html = tmpl.render(**context)
    subject = "".join(tmpl.blocks["subject"](tmpl.new_context(context))).strip() \
        if "subject" in tmpl.blocks else name
    return subject, html
```

---

## SES implementation

```python
# src/<package>/infrastructure/email/ses_service.py
from __future__ import annotations

import aioboto3
import structlog
from botocore.exceptions import ClientError

from ...application.abstractions.email import IEmailService
from ...domain.abstractions.error import Error
from ...domain.abstractions.result import Result
from .ses_settings import SesEmailSettings
from .templates import render

log = structlog.get_logger("email")


class SesEmailService(IEmailService):
    def __init__(self, settings: SesEmailSettings) -> None:
        self._s = settings
        self._session = aioboto3.Session()

    async def send(self, to: str, subject: str, html_body: str) -> Result[None]:
        if not self._s.enable_sending:
            log.info("email_suppressed", to=to, subject=subject)   # dev/test: log, don't send
            return Result.ok(None)
        request = {
            "FromEmailAddress": f"{self._s.from_name} <{self._s.from_email}>",
            "Destination": {"ToAddresses": [to]},
            "Content": {"Simple": {
                "Subject": {"Data": subject, "Charset": "UTF-8"},
                "Body": {"Html": {"Data": html_body, "Charset": "UTF-8"}},
            }},
        }
        if self._s.configuration_set:
            request["ConfigurationSetName"] = self._s.configuration_set
        try:
            async with self._session.client("sesv2", region_name=self._s.region) as ses:
                resp = await ses.send_email(**request)
            log.info("email_sent", to=to, message_id=resp.get("MessageId"))
            return Result.ok(None)
        except ClientError as exc:
            log.error("email_send_failed", to=to, error=str(exc))
            return Result.fail(Error("Email.SendFailed", "Failed to send email via SES"))

    async def send_template(self, to: str, template_id: str, data: dict) -> Result[None]:
        subject, html = render(template_id, data.pop("language", "en"), **data)
        return await self.send(to, subject, html)

    async def send_welcome(self, to: str, user_name: str, language: str = "en") -> Result[None]:
        return await self.send_template(to, "welcome",
                                        {"language": language, "user_name": user_name,
                                         "login_url": f"{self._s.app_base_url}/login"})

    async def send_password_reset(self, to: str, reset_code: str, language: str = "en") -> Result[None]:
        return await self.send_template(to, "password_reset",
                                        {"language": language, "reset_code": reset_code,
                                         "reset_url": f"{self._s.app_base_url}/reset?code={reset_code}"})
```

---

## Registration (swap providers in one line)

```python
# composition root — same IEmailService, different impl
container.email_service = SesEmailService(SesEmailSettings())
# was: SendGridEmailService(EmailSettings())
```

```bash
SES_REGION=us-east-1
SES_FROM_EMAIL=noreply@example.com         # verified SES identity
# AWS creds via IAM role / env (AWS_ACCESS_KEY_ID, ...) — never hardcode
```

---

## Critical Rules

1. **Same `IEmailService`** — providers are interchangeable; handlers don't change.
2. **Async client (aioboto3)** or `asyncio.to_thread` for sync boto3 — never block the loop.
3. **AWS creds from the default chain** (IAM role preferred) — never hardcode keys.
4. **`from_email` must be a verified SES identity**; mind the sandbox (verified recipients only) until production access is granted.
5. **Autoescape templates** (Jinja2) — placeholder substitution must be XSS-safe.
6. **Return `Result`, don't raise**; send transactional mail via the outbox for retries.
7. **Kill switch** for dev/test.
8. **Use a configuration set** for bounce/complaint tracking; honor SES suppression lists.

---

## Related Skills

- `16.1-email-service-sendgrid` — the SendGrid provider (same interface)
- `09-domain-events-generator` — events that trigger email
- `14-outbox-pattern` — reliable delivery
- `25-options-pattern` — `SesEmailSettings`
