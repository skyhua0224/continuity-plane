"""Bounded, privacy-preserving lookup of opencodex request outcomes."""

from __future__ import annotations

import hashlib
import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

MAX_TAIL_BYTES = 8 * 1024 * 1024
MAX_RESET_WAIT = timedelta(days=8)


def conversation_id(thread_id: str) -> str:
    return hashlib.sha256(thread_id.encode("utf-8")).hexdigest()[:32]


def read_thread_id(path):
    try:
        with Path(path).open("rb") as stream:
            value = stream.read(257)
        if len(value) > 256:
            return None
        value = value.decode("utf-8").strip()
        return value or None
    except (OSError, UnicodeError, TypeError, ValueError):
        return None


def lookup(thread_id, start_ms=None, end_ms=None, *, home=None):
    """Return how the attempt's last request failed, or None without such evidence.

    A failure that a later request recovered from did not end the attempt.
    """
    try:
        if not isinstance(thread_id, str) or not thread_id:
            return None
        root = Path(home or os.environ.get("OPENCODEX_HOME") or (Path.home() / ".opencodex"))
        path = root / "usage.jsonl"
        with path.open("rb") as stream:
            stream.seek(0, os.SEEK_END)
            size = stream.tell()
            stream.seek(max(0, size - MAX_TAIL_BYTES))
            data = stream.read(MAX_TAIL_BYTES)
    except Exception:
        return None
    rows = []
    wanted = conversation_id(thread_id)
    needle = wanted.encode()
    for line in data.splitlines()[1:] if size > MAX_TAIL_BYTES else data.splitlines():
        if needle not in line:
            continue
        try:
            row = json.loads(line)
            timestamp = int(row.get("timestamp"))
            status = int(row.get("status", 0))
            if (
                row.get("conversationId") == wanted
                and (start_ms is None or timestamp >= start_ms)
                and (end_ms is None or timestamp <= end_ms)
            ):
                rows.append((timestamp, status, row))
        except (ValueError, TypeError, AttributeError):
            continue
    if not rows:
        return None
    _, status, row = max(rows, key=lambda item: item[0])
    if status < 400:
        return None
    # Keep only enum-like contract fields. Never expose ids, labels, or message text.
    return {
        key: row.get(key)
        for key in (
            "timestamp", "provider", "model", "requestedModel", "status",
            "durationMs", "errorCode", "failureCause", "failureStage",
            "closeReason", "upstreamCondition", "terminalStatus", "rateLimitResetAt",
        )
        if isinstance(row.get(key), (str, int, float))
    }


def _rate_limit(row):
    """Wait for the reset the provider named, else one minute."""
    now = datetime.now(UTC)
    until = None
    reset = row.get("rateLimitResetAt")
    try:
        if isinstance(reset, str) and not reset.strip().isdigit():
            until = datetime.fromisoformat(reset.strip().replace("Z", "+00:00"))
            until = until if until.tzinfo else until.replace(tzinfo=UTC)
        elif reset is not None:
            seconds = float(reset)
            until = datetime.fromtimestamp(seconds / 1000 if seconds > 1e11 else seconds, UTC)
    except (ValueError, TypeError, OverflowError, OSError):
        until = None
    if until is None or not now < until <= now + MAX_RESET_WAIT:
        until = now + timedelta(seconds=60)
    return {
        "failure_class": "rate-limit",
        "scope": "channel",
        "retryable": True,
        "available_at": until.isoformat(),
        "retry_after_seconds": round((until - now).total_seconds(), 3),
    }


def classify_evidence(row):
    """Map one safe opencodex record to retry class and bounded failure scope."""
    if not isinstance(row, dict):
        return None
    cause = row.get("failureCause")
    condition = row.get("upstreamCondition")
    status = row.get("status")
    code = row.get("errorCode")
    if status in (499, "499") or code in {"client_cancelled", "client_canceled"}:
        return {"failure_class": "client-cancelled", "scope": "request", "retryable": False}
    if cause == "transport-ambiguous" and code == "upstream_reset_replay_refused":
        return {"failure_class": "upstream-reset", "scope": "session", "retryable": False}
    if code == "cyber_policy" or cause == "policy-refusal":
        return {"failure_class": "policy-review", "scope": "request", "retryable": False}
    if cause == "rate-limit":
        return _rate_limit(row)
    if cause == "quota-exhausted":
        return {"failure_class": "quota-exhausted", "scope": "account", "retryable": True}
    mapping = {
        "auth_failed": ("authentication", "session"),
        "access_denied": ("authentication", "session"),
        "context_overflow": ("context-overflow", "request"),
        "location_unsupported": ("permanent", "request"),
        "account_verification_required": ("authentication", "account"),
        "billing_exhausted": ("billing", "account"),
        "model_unavailable": ("provider-config", "request"),
        "rate_limited": ("rate-limit", "channel"),
        "upstream_unavailable": ("gateway", "request"),
        "upstream_failed": ("gateway", "request"),
        "request_rejected": ("permanent", "request"),
    }
    if condition in mapping:
        failure_class, scope = mapping[condition]
        if failure_class == "rate-limit":
            return _rate_limit(row)
        return {
            "failure_class": failure_class,
            "scope": scope,
            "retryable": failure_class == "gateway",
        }
    if status in (502, 503, 504, 524, "502", "503", "504", "524"):
        return {"failure_class": "gateway", "scope": "request", "retryable": True}
    return None
