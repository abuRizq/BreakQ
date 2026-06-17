"""Signal alert sinks: rich console, JSONL append, generic webhook."""
from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timezone

import requests
from rich.console import Console
from rich.panel import Panel

from breakq.domain.models import Signal

log = logging.getLogger(__name__)


def format_signal_text(sig: Signal) -> str:
    targets = " | ".join(f"{t:,.6g}" for t in sig.targets)
    return (
        f"[BreakQ] {sig.direction.upper()} {sig.symbol} {sig.timeframe} "
        f"{sig.strategy} score={sig.score:.0f} ({sig.grade})\n"
        f"entry {sig.entry:,.6g}  stop {sig.stop:,.6g}  targets {targets}  "
        f"ATR {sig.atr:,.6g}  @ {sig.ts}"
    )


class ConsoleNotifier:
    def __init__(self, console: Console | None = None):
        self.console = console or Console()

    def notify(self, sig: Signal) -> None:
        color = "green" if sig.direction == "long" else "red"
        comps = "  ".join(f"{k}={float(v):.2f}" for k, v in sig.components.items())
        body = (
            f"[bold]entry[/bold] {sig.entry:,.6g}   [bold]stop[/bold] {sig.stop:,.6g}   "
            f"[bold]targets[/bold] {' | '.join(f'{t:,.6g}' for t in sig.targets)}\n"
            f"[bold]ATR[/bold] {sig.atr:,.6g}   [bold]bar close[/bold] {sig.ts}\n"
            f"[dim]{comps}[/dim]"
        )
        title = (
            f"[{color}]{sig.direction.upper()}[/{color}] {sig.symbol} {sig.timeframe} "
            f"- {sig.strategy} - score {sig.score:.0f} ({sig.grade})"
        )
        self.console.print(Panel(body, title=title, border_style=color))


class JsonlNotifier:
    def __init__(self, path: str):
        self.path = path
        directory = os.path.dirname(path)
        if directory:
            os.makedirs(directory, exist_ok=True)

    def notify(self, sig: Signal) -> None:
        record = sig.to_dict()
        record["emitted_at"] = datetime.now(timezone.utc).isoformat()
        with open(self.path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(record) + "\n")


class WebhookNotifier:
    """POSTs a Discord/Slack-compatible JSON payload; failures are logged,
    never raised."""

    def __init__(self, url: str, timeout: float = 5.0):
        self.url = url
        self.timeout = timeout

    def notify(self, sig: Signal) -> None:
        payload = {
            "username": "BreakQ",
            "content": format_signal_text(sig),
            "text": format_signal_text(sig),  # slack compatibility
            "signal": sig.to_dict(),
        }
        try:
            requests.post(self.url, json=payload, timeout=self.timeout)
        except Exception as exc:  # noqa: BLE001 - alerting must never kill the engine
            log.warning("webhook notify failed: %s", exc)


class MultiNotifier:
    def __init__(self, sinks: list):
        self.sinks = sinks

    def notify(self, sig: Signal) -> None:
        for sink in self.sinks:
            try:
                sink.notify(sig)
            except Exception as exc:  # noqa: BLE001
                log.warning("notifier %s failed: %s", type(sink).__name__, exc)


def build_notifier(alerts_cfg, paths_cfg, console: Console | None = None) -> MultiNotifier:
    sinks: list = []
    if alerts_cfg.console:
        sinks.append(ConsoleNotifier(console))
    if alerts_cfg.jsonl:
        sinks.append(JsonlNotifier(paths_cfg.jsonl_path))
    if alerts_cfg.webhook_url:
        sinks.append(WebhookNotifier(alerts_cfg.webhook_url))
    return MultiNotifier(sinks)
