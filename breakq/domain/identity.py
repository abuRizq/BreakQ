"""Domain identity helpers."""
from __future__ import annotations

import uuid


def generate_signal_id() -> str:
    """Generate a new UUID v4 signal identifier."""
    return str(uuid.uuid4())
