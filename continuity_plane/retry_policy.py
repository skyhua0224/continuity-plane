"""Conservative transient classification and explicit, shell-free resume argv."""

import json
import math
import re
from datetime import UTC, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

_STRONG_POLICY_REFUSAL = re.compile(
    r"cyber[_ -]?policy|content[_ -]?(?:filter|policy)|safety[_ -]?refusal|可能有网络安全风险",
    re.I,
)
_GENERIC_POLICY_REFUSAL = re.compile(r"policy[_ -]?(?:refusal|violation)", re.I)
_TRANSPORT_OR_AUTH = re.compile(
    r"\b(?:401|403)\b|unauthorized|invalid.api.key|permission denied|"
    r"cloudflare|cf-ray|attention.required|forbidden|"
    r"(?:https?[_ -]?)?proxy(?:[_ -](?:error|failure|blocked))?|"
    r"upstream[_ -]?(?:reset|blocked|denied)|bad gateway|gateway error|"
    r"intercept(?:ed|ion)",
    re.I,
)
_QUOTA_EXHAUSTED = re.compile(
    r"quota.{0,25}(?:exhausted|exceeded)|usage.{0,12}limit|(?:daily|weekly|monthly)[/ \w]{0,24}limit\s+(?:exhausted|exceeded|reached)|(?:token|message|request).{0,20}(?:quota|limit).{0,20}(?:exhausted|exceeded|reached)|you(?:'|’)ve hit your limit|额度.{0,10}(?:耗尽|用完)",
    re.I,
)
_BILLING = re.compile(r"oauth_org_not_allowed|payment.{0,30}past due|billing", re.I)
# The provider rejected the request shape or the model the adapter names: the
# wire API (Responses vs Chat Completions), the provider model or a parameter.
# Retrying unchanged repeats the error; the adapter or the model must change.
_PROVIDER_CONFIG = re.compile(
    r"invalid_request_error|requires (?:the )?responses\b|only supports? chat[ _-]?completions|"
    r"wire[_ ]api|model_not_found|not_found_error|unsupported_(?:parameter|value|model)|"
    r"\b(?:model|engine|deployment)\b[^\n]{0,80}?\b(?:is )?(?:not supported|unsupported|"
    r"does not exist|doesn't exist|not found|not available|unknown|invalid)\b|"
    r"\b(?:unknown|unsupported|invalid) (?:model|parameter|argument)\b|"
    r"unsupported (?:value|argument)|unrecognized (?:request )?(?:argument|parameter)|"
    r"(?:provider error|status|http)[: ]+400\b",
    re.I,
)
# Request errors that are not adapter configuration: the input, not the route.
_NOT_PROVIDER_CONFIG = re.compile(
    r"context[_ ]length|maximum context|context window|too many tokens|prompt is too long",
    re.I,
)
_RESET_IN = re.compile(
    r"(?:resets?|available|try again)\s+in\s+((?:\d+(?:\.\d+)?\s*(?:ms|d|h|m|s)(?![a-z])\s*){1,4})",
    re.I,
)
_DURATION_PART = re.compile(r"(\d+(?:\.\d+)?)\s*(ms|d|h|m|s)(?![a-z])", re.I)
_UNIT_SECONDS = {"ms": 0.001, "s": 1, "m": 60, "h": 3600, "d": 86400}
ERROR_EXCERPT_BYTES = 600
# A plain (non-JSON) output line that reads like a diagnostic, not progress.
_PLAIN_ERROR = re.compile(
    r"error|fail|denied|refused|forbidden|unauthori[sz]ed|limit|quota|capacity|"
    r"overloaded|unavailable|exceeded|exhausted|invalid|not (?:found|supported|available)|"
    r"\b[45]\d\d\b",
    re.I,
)


_RESET_AT = re.compile(
    r"(?:reset|available|retry|重置|恢复)[^\r\n]{0,30}?"
    r"(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2}(?::\d{2})?)(?:\.\d+)?"
    r"[\s\[(]*(Z\b|(?:UTC|GMT)\s*[+-]\d{1,2}(?::?\d{2})?|(?:UTC|GMT)\b|[+-]\d{2}:?\d{2})?",
    re.I,
)


def _reset_seconds(text, now):
    """Seconds until a stated reset instant; a timezone-less one is host-local time."""
    match = _RESET_AT.search(text)
    if not match:
        return None
    date, clock, zone = match.groups()
    try:
        moment = datetime.fromisoformat(f"{date}T{clock}")
        if zone is None:
            moment = moment.astimezone()
        else:
            zone = re.sub(r"(?i)utc|gmt|\s", "", zone)
            if zone in {"", "Z", "z"}:
                offset = timezone.utc
            else:
                sign = -1 if zone[0] == "-" else 1
                digits = zone[1:].replace(":", "")
                hours, minutes = (
                    (int(digits[:2]), int(digits[2:] or 0))
                    if len(digits) > 2
                    else (int(digits), 0)
                )
                offset = timezone(sign * timedelta(hours=hours, minutes=minutes))
            moment = moment.replace(tzinfo=offset)
    except (ValueError, OverflowError):
        return None
    # A reset that has already passed means the limit is available again.
    return max(0.0, (moment - now).total_seconds())


def _reset_in_seconds(text):
    """Seconds of the last relative reset ("resets in 2h5m", "try again in 20s")."""
    found = None
    for match in _RESET_IN.finditer(text):
        found = match
    if found is None:
        return None
    return sum(
        float(value) * _UNIT_SECONDS[unit.lower()]
        for value, unit in _DURATION_PART.findall(found[1])
    )


def _innermost_message(value, depth=0):
    """The human message nested inside provider error envelopes.

    Gateways wrap the upstream error as a JSON string inside another error
    (``{"error":{"message":"Provider error 400: {\\"error\\":{...}}"}}``); the
    prefix and suffix around each embedded document are kept.
    """
    if depth > 8:
        return str(value)
    if isinstance(value, list):
        return _innermost_message(value[-1], depth + 1) if value else ""
    if isinstance(value, dict):
        error = value.get("error")
        if isinstance(error, (dict, list)) and error:
            return _innermost_message(error, depth + 1)
        for key in ("message", "short_error", "error", "detail", "msg", "result"):
            inner = value.get(key)
            if isinstance(inner, (str, dict, list)) and inner:
                return _innermost_message(inner, depth + 1)
        return json.dumps(value, ensure_ascii=False)
    text = str(value).strip()
    start = text.find("{")
    if start < 0:
        return text
    try:
        inner, end = json.JSONDecoder().raw_decode(text, start)
    except ValueError:
        return text
    if not isinstance(inner, (dict, list)):
        return text
    prefix = text[:start].rstrip()
    suffix = text[end:].strip()
    joined = " ".join(part for part in (prefix, _innermost_message(inner, depth + 1)) if part)
    if suffix:
        joined += suffix if suffix[0] in ",.;:)]" else " " + suffix
    return joined


def bound_excerpt(text, limit=ERROR_EXCERPT_BYTES):
    """One line of at most `limit` UTF-8 bytes."""
    line = " ".join(str(text).split())
    data = line.encode("utf-8")
    if len(data) <= limit:
        return line
    return data[: limit - 3].decode("utf-8", "ignore").rstrip() + "…"


def error_line_excerpt(line):
    """`(rank, excerpt, raw)` when one output line carries a provider error.

    Rank 3 is a terminal structured error (Codex ``error``/``turn.failed``, a
    Claude error result, an agy ERROR result), 2 another structured event
    flagged with an error, 1 a plain diagnostic line (wrappers and adapters
    that print to stderr) and 0 an item-level notice such as a Codex
    configuration warning. The best rank seen last describes the failure.
    """
    stripped = line.strip()
    if not stripped:
        return None
    if stripped.startswith("{"):
        try:
            row = json.loads(stripped)
        except ValueError:
            row = None
        if isinstance(row, dict):
            text = _event_error_text(row)
            if not text:
                return None
            kind = row.get("type")
            if (
                kind in {"error", "turn.failed"}
                or (kind == "result" and row.get("is_error"))
                or row.get("event") == "result"
            ):
                rank = 3
            elif kind == "item.completed":
                rank = 0
            else:
                rank = 2
            excerpt = bound_excerpt(_innermost_message(text))
            return (rank, excerpt, text[-8192:]) if excerpt else None
    if not _PLAIN_ERROR.search(stripped):
        return None
    excerpt = bound_excerpt(_innermost_message(stripped))
    return (1, excerpt, stripped[-8192:]) if excerpt else None


def provider_config_error(text):
    """The provider refused the adapter's request shape or model, not the content."""
    text = text[-8192:]
    return bool(_PROVIDER_CONFIG.search(text)) and not _NOT_PROVIDER_CONFIG.search(text)


def _event_error_text(row):
    """Error text of one structured provider event; empty for tool/message events."""
    kind = row.get("type")
    item = row.get("item") if isinstance(row.get("item"), dict) else {}
    if row.get("event") == "result":
        # agy-headless, Structured output: only an ERROR result is diagnostic.
        result = row.get("result")
        if not isinstance(result, dict) or result.get("status") != "ERROR":
            return ""
        parts = (result.get("error"),)
    elif kind in {"error", "turn.failed"} or (kind == "result" and row.get("is_error")):
        parts = (row.get("error"), row.get("message"), row.get("result"))
    elif kind == "item.completed" and item.get("type") == "error":
        parts = (item.get("message"),)
    elif kind == "rate_limit_event":
        info = row.get("rate_limit_info")
        if not isinstance(info, dict) or info.get("status") != "rejected":
            return ""
        parts = (json.dumps(row, ensure_ascii=False),)
    elif kind == "api_error":
        parts = (row.get("error"), row.get("message"), row.get("content"), row)
    elif row.get("error") and not str(kind).startswith("item."):
        # e.g. Claude assistant/system events flagged with an API error code
        parts = (row.get("error"),)
    else:
        return ""
    return "\n".join(
        v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)
        for v in parts
        if v
    )


def provider_error_text(text):
    """Keep what the provider reported, never what a tool printed.

    Structured JSONL events are reduced to their terminal error payloads, so
    source code or logs a worker just read (``command_execution`` output, file
    contents, assistant messages) cannot be mistaken for the failure cause.
    Non-JSON lines are kept: plain adapters print their diagnostics that way.
    """
    kept = []
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("{"):
            try:
                row = json.loads(stripped)
            except ValueError:
                row = None
            if isinstance(row, dict):
                error = _event_error_text(row)
                if error:
                    kept.append(error)
                continue
        kept.append(line)
    return "\n".join(kept)


def quota_exhausted(text):
    """Recognise an account/usage limit before generic policy wording."""
    return bool(_QUOTA_EXHAUSTED.search(text[-8192:]))


def policy_refusal(text):
    """Policy outcomes must not disappear when diagnostic tails are shortened."""
    text = text[-8192:]
    if _STRONG_POLICY_REFUSAL.search(text):
        return True
    # HTTP authentication failures, Cloudflare/proxy interception pages and
    # gateway diagnostics frequently contain generic words such as "policy"
    # or "violation". Only the strong, model-specific markers above are
    # sufficient to treat those responses as content refusals.
    if _TRANSPORT_OR_AUTH.search(text):
        return False
    # Provider quota errors sometimes say "usage policy" or "policy violation".
    # A clear quota signal is a temporary availability condition, not a safety
    # refusal, unless one of the strong safety patterns above is also present.
    return bool(_GENERIC_POLICY_REFUSAL.search(text)) and not quota_exhausted(text)


_POLICY_GUIDANCE = (
    "Clarify legitimate defensive scope and authorization or request an independent "
    "review; do not evade provider safeguards."
)


def _http_status(text, codes):
    """True when the text names an HTTP status, not any number (line 402, 402 tests)."""
    return bool(
        re.search(
            rf"\b(?:http(?:/\d(?:\.\d)?)?|(?:http )?status(?:[ _-]?code)?|error[ _-]code|api error)"
            rf"[\"']?\s*[:=]?\s*[\"']?(?:{codes})\b"
            rf"|\b(?:{codes})\s+(?:payment required|client closed request)",
            text,
            re.I,
        )
    )


def classify(text, *, now=None, config_text=None, opencodex_evidence=None):
    """Failure class of provider diagnostics.

    config_text, when given, is the provider's own terminal error; the
    provider-config check reads only it, so adapter warnings elsewhere in the
    output cannot turn a failure into a configuration error. Transient classes
    (rate-limit, capacity, gateway, quota) always take precedence over it.
    """
    now = now or datetime.now(UTC)
    text = text[-8192:]
    # A content refusal comes first: it must stop replays whatever else was logged.
    policy = policy_refusal(text)
    if opencodex_evidence is not None and not policy:
        from .opencodex_failure import classify_evidence

        evidence = classify_evidence(opencodex_evidence)
        if evidence is not None:
            result = {
                "failure_class": evidence["failure_class"],
                "retryable": evidence["retryable"],
                "retry_after_seconds": evidence.get("retry_after_seconds"),
                "available_at": evidence.get("available_at"),
                "scope": evidence["scope"],
                "guidance": "Classified from opencodex request telemetry; no message content or account identifier is retained.",
            }
            if evidence["failure_class"] == "upstream-reset":
                result.update(requires_new_session=True, resume_same_session=False)
            elif evidence["failure_class"] == "billing":
                result.update(resume_same_session=True, requires_new_session=False)
            elif evidence["failure_class"] == "rate-limit":
                # The log does not always carry a reset that the output names.
                named = classify(text, now=now, config_text=config_text)
                if (named["available_at"] or "") > result["available_at"]:
                    result["available_at"] = named["available_at"]
                    result["retry_after_seconds"] = named["retry_after_seconds"]
            elif evidence["failure_class"] == "policy-review":
                result["guidance"] = _POLICY_GUIDANCE
            return result
    lower = text.casefold()
    quota = quota_exhausted(text)
    result = {
        "failure_class": "permanent",
        "retryable": False,
        "retry_after_seconds": None,
        "available_at": None,
    }
    if policy:
        return {
            **result,
            "failure_class": "policy-review",
            "guidance": _POLICY_GUIDANCE,
        }
    # Billing pauses an account until someone clears it, so a status that the
    # worker merely printed is not enough without the words that go with it.
    if re.search(r"\b402\b[\s:,-]{1,4}payment required", lower) or (
        config_text is not None and _http_status(config_text, "402")
    ):
        return {
            **result,
            "failure_class": "billing",
            "scope": "account",
            "resume_same_session": True,
            "requires_new_session": False,
            "guidance": "HTTP 402 indicates billing/payment required; pause the provider account until an operator clears it.",
        }
    if _BILLING.search(text):
        return {
            **result,
            "failure_class": "billing",
            "retryable": False,
            "resume_same_session": True,
            "requires_new_session": False,
            "guidance": "Provider billing or organization access is blocked; pause this account until an operator reconciles and resumes it.",
        }
    # A 524 page names Cloudflare without refusing the account. Only these page
    # words give way to 524; an explicit 401/403 or credential refusal does not.
    if re.search(
        r"\b(?:401|403)\b|unauthorized|invalid.api.key|permission denied|forbidden",
        lower,
    ) or (
        re.search(r"cloudflare|cf-ray|attention.required|proxy|intercept", lower)
        and not re.search(r"\b524\b", lower)
    ):
        return {
            **result,
            "failure_class": "authentication",
            "resume_same_session": True,
            "requires_new_session": False,
            "guidance": "HTTP 401/403, Cloudflare/proxy interception and authentication failures are not content-policy refusals. Correct the route or credentials before explicitly resuming the recorded session; do not start from zero.",
        }
    if re.search(r"(?:会话被屏蔽|conversation.{0,40}(?:blocked|restricted).{0,40}(?:network|security)|blocked by (?:a )?network security policy)", lower, re.I):
        return {
            **result,
            "failure_class": "session-blocked",
            "requires_new_session": True,
            "resume_same_session": False,
            "guidance": "The conversation is blocked by a network security policy; preserve work and start a new authorized session instead of retrying this conversation.",
        }
    if _http_status(lower, "499") or re.search(r"client[-_ ]cancel(?:led|ed)", lower):
        return {**result, "failure_class": "client-cancelled", "scope": "request"}
    if re.search(
        r"upstream_reset_replay_refused|replay[_ -]refused|upstream[_ -]reset", lower
    ):
        return {
            **result,
            "failure_class": "upstream-reset",
            "requires_new_session": True,
            "guidance": "Upstream reset/replay refusal is not a quota reset. Stop same-thread retries; preserve work and explicitly review a new session or an authorized model handoff.",
        }
    if quota:
        result.update(
            failure_class="quota-exhausted",
            retryable=True,
            scope="account",
            resume_same_session=True,
            requires_new_session=False,
            guidance="Pause this origin/model until the provider reset, then resume the recorded session; do not invent a reset time or start from zero.",
        )
    # Provider stream events carry an exact reset and distinguish quota
    # windows. Preserve the structured fact rather than parsing display text.
    for line in text.splitlines():
        try:
            event = json.loads(line)
        except (TypeError, ValueError):
            continue
        if not isinstance(event, dict):
            continue
        kind = event.get("type")
        info = event.get("rate_limit_info")
        if kind == "rate_limit_event" and isinstance(info, dict) and info.get("status") == "rejected":
            result.update(
                failure_class="quota-exhausted",
                retryable=True,
                scope="account",
                resume_same_session=True,
                requires_new_session=False,
                guidance="Provider rejected the request at its account quota; pause this account until the exact reset.",
            )
            resets_at = info.get("resetsAt") or info.get("resets_at")
            if isinstance(resets_at, (str, int, float)):
                try:
                    moment = datetime.fromtimestamp(resets_at, UTC) if isinstance(resets_at, (int, float)) else datetime.fromisoformat(str(resets_at).replace("Z", "+00:00"))
                    if moment.tzinfo is None:
                        moment = moment.replace(tzinfo=UTC)
                    result["available_at"] = moment.astimezone(UTC).isoformat()
                    result["retry_after_seconds"] = max(0.0, (moment - now).total_seconds())
                except (ValueError, OverflowError, OSError):
                    pass
            result["window_type"] = info.get("rateLimitType") or info.get("rate_limit_type")
        elif kind in {"api_error", "error", "turn.failed"}:
            payload = event.get("error") or event.get("message") or event
            encoded = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
            if re.search(r"usage[_ ]?limit(?:_exceeded|_reached)?|rate[_ ]?limit(?:_exceeded|_reached)?", encoded, re.I):
                result.update(
                    failure_class="quota-exhausted",
                    retryable=True,
                    scope="account",
                    resume_same_session=True,
                    requires_new_session=False,
                    guidance="Provider usage limit reached; pause this account until the exact reset.",
                )
                try:
                    payload_obj = payload if isinstance(payload, dict) else json.loads(encoded)
                    limit_info = payload_obj.get("rate_limit_info") or payload_obj.get("rateLimitInfo") or {}
                    resets_at = limit_info.get("resetsAt") or limit_info.get("resets_at") or payload_obj.get("resets_at")
                    if resets_at:
                        moment = datetime.fromisoformat(str(resets_at).replace("Z", "+00:00"))
                        if moment.tzinfo is None:
                            moment = moment.replace(tzinfo=UTC)
                        result["available_at"] = moment.astimezone(UTC).isoformat()
                        result["retry_after_seconds"] = max(0.0, (moment - now).total_seconds())
                    result["window_type"] = limit_info.get("rateLimitType") or limit_info.get("rate_limit_type")
                except (ValueError, AttributeError, TypeError, OverflowError):
                    pass
    for pattern, kind in (
        ()
        if quota or result["failure_class"] == "quota-exhausted"
        else (
            (r"\b429\b|rate.limit|too many requests", "rate-limit"),
            (r"\b(?:502|503|504|524)\b|bad gateway|temporarily unavailable", "gateway"),
            (r"model.{0,40}(?:capacity|overloaded)|at capacity|满载", "capacity"),
        )
    ):
        if re.search(pattern, lower):
            result.update(failure_class=kind, retryable=True)
            if kind == "rate-limit":
                result.update(scope="channel", retry_after_seconds=60,
                              available_at=(now + timedelta(seconds=60)).isoformat())
            elif kind in {"capacity", "gateway"}:
                result["scope"] = "channel"
            break
    if not result["retryable"] and not quota:
        if provider_config_error(text if config_text is None else config_text):
            return {
                **result,
                "failure_class": "provider-config",
                "requires_new_session": False,
                "guidance": "The provider rejected the adapter's request shape or model (wire API, provider model or an unsupported parameter). Retrying unchanged repeats the error: fix the adapter with `continuity worker configure`, or hand the card to another model with `continuity worker handoff`.",
            }
        return result
    delay = None
    header = re.search(r"retry-after\s*[:=]\s*([^\r\n]+)", text, re.I)
    if header:
        value = header[1].strip()
        try:
            delay = float(value)
        except ValueError:
            try:
                date = parsedate_to_datetime(value)
                if date.tzinfo:
                    delay = (date - now).total_seconds()
            except (TypeError, ValueError, OverflowError):
                pass
    if delay is None:
        delay = _reset_seconds(text, now)
    if delay is None:
        delay = _reset_in_seconds(text)
    if delay is not None and math.isfinite(delay) and delay >= 0:
        delay = min(delay, 30 * 86400)
        result.update(
            retry_after_seconds=delay,
            available_at=(now + timedelta(seconds=delay)).isoformat(),
        )
    return result


def resume_argv(template, thread_file):
    if (
        not isinstance(template, list)
        or not template
        or not all(isinstance(v, str) and v for v in template)
    ):
        raise ValueError("resume argv must be a nonempty JSON string array")
    if not any("{thread_id}" in v for v in template):
        raise ValueError("resume argv must contain {thread_id}")
    if not thread_file:
        raise ValueError("resume requires --thread-file")
    path = Path(thread_file)
    with path.open("rb") as stream:
        value = stream.read(257)
    if len(value) > 256:
        raise ValueError("thread file exceeds 256 bytes")
    thread = value.decode("utf-8").strip()
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}", thread):
        raise ValueError("thread file must contain one session identifier")
    return [v.replace("{thread_id}", thread) for v in template]
