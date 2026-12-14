"""Remove a known secret from any JSON-shaped value before it leaves a tool."""

from __future__ import annotations

REDACTED = "[redacted]"


def redact_secret(value, secret):
    """Return value with every occurrence of secret replaced in its strings."""
    if not secret:
        return value
    if isinstance(value, str):
        return value.replace(secret, REDACTED)
    if isinstance(value, list):
        return [redact_secret(item, secret) for item in value]
    if isinstance(value, dict):
        return {key: redact_secret(item, secret) for key, item in value.items()}
    return value
