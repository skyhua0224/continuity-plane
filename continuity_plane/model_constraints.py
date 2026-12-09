"""Per-card model constraints: a minimum tier, denied models, allowed families.

A family is read from the model an adapter actually calls (`provider_model`),
not from the adapter's name, so `psol` and `xsol` are both `gpt`.
`only_families` is a hard limit. A card in the `ui` domain *prefers* the UI
families: automatic choices and automatic fallbacks keep to them when one is
available, and an explicitly named model from another family is allowed with a
warning.

Tiers are an operator label on a configured adapter (``worker configure
--tier``). Adapters without one use a small built-in mapping by model family;
unknown families are ``standard``. Dispatch, the queue and fallback all refuse a
model that the card does not allow, and say which models would be accepted.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from .executor_routing import _model_alias

TIERS = ("light", "standard", "strong")
DEFAULT_TIER = "standard"
_DEFAULT_TIERS = {
    "opus": "strong",
    "sol": "strong",
    "grok": "strong",
    "sonnet": "standard",
    "astra": "standard",
    "glm": "standard",
    "luna": "light",
    "haiku": "light",
}
_MODEL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/-]{0,127}")
FAMILIES = ("gpt", "glm", "gemini", "claude", "deepseek", "grok", "other")
# Interface work prefers these families (owner preference, 2026-12-09).
UI_DOMAINS = frozenset({"ui"})
UI_FAMILIES = ("gemini", "claude")
_FAMILY_WORDS = (
    ("glm", ("glm", "zai/", "zhipu")),
    ("gemini", ("gemini",)),
    ("claude", ("claude", "sonnet", "opus", "haiku")),
    ("deepseek", ("deepseek",)),
    ("grok", ("grok", "xai/")),
    ("gpt", ("gpt", "openai/", "codex", "o3", "o4")),
)
_GPT_ALIASES = {"sol", "terra", "astra", "luna"}


def family_of(profiles, model):
    """gpt, glm, gemini, claude, deepseek, grok or other, from the called model."""
    profile = profiles.get(model) or {}
    text = " ".join(
        str(profile.get(key) or "") for key in ("provider_model", "profile_provider")
    ).lower() or str(model).lower()
    for family, words in _FAMILY_WORDS:
        if any(word in text for word in words):
            return family
    called = str(profile.get("provider_model") or "").lower().rsplit("/", 1)[-1]
    for name in (called, str(_model_alias(model)).lower()):
        if name and (name in _GPT_ALIASES or any(name.endswith(alias) for alias in _GPT_ALIASES)):
            return "gpt"
    provider = profile.get("provider")
    if provider == "claude":
        return "claude"
    if provider == "codex":
        return "gpt"
    return "other"


def effective(details):
    """The card's constraints, with the UI-domain family default applied."""
    details = details or {}
    constraints = dict(details.get("model_constraints") or {})
    if not constraints.get("only_families") and set(details.get("domains") or ()) & UI_DOMAINS:
        constraints.setdefault("min_tier", None)
        constraints.setdefault("deny_models", [])
        constraints["prefer_families"] = list(UI_FAMILIES)
    return constraints or None


def preferred(constraints, profiles, names):
    """The names in a preferred family, when there are any; otherwise all of them."""
    families = (constraints or {}).get("prefer_families")
    if not families:
        return list(names)
    keep = [name for name in names if family_of(profiles, name) in families]
    return keep or list(names)


def preference_warning(constraints, profiles, model, task_id="this card"):
    families = (constraints or {}).get("prefer_families")
    if not families or family_of(profiles, model) in families:
        return None
    return (
        f"{task_id} is interface work; {', '.join(families)} models are preferred over "
        f"{model} ({family_of(profiles, model)}). It was named explicitly, so it runs."
    )


def validate(min_tier, deny_models, only_families=None):
    """Return a normalized constraint dict, or None when nothing is constrained."""
    if min_tier is not None and min_tier not in TIERS:
        raise ValueError(
            f"min_tier {min_tier!r} is invalid; valid tiers: {', '.join(reversed(TIERS))}"
        )
    deny = list(dict.fromkeys(deny_models or []))
    if len(deny) > 16 or any(
        not isinstance(m, str) or _MODEL_RE.fullmatch(m) is None for m in deny
    ):
        raise ValueError("deny_models needs up to 16 adapter or model names")
    families = list(dict.fromkeys(only_families or []))
    unknown = [f for f in families if f not in FAMILIES]
    if unknown:
        raise ValueError(f"unknown model families {unknown}; known: {', '.join(FAMILIES)}")
    if min_tier is None and not deny and not families:
        return None
    value = {"min_tier": min_tier, "deny_models": deny}
    if families:
        value["only_families"] = families
    return value


def tier_of(profiles, model):
    configured = (profiles.get(model) or {}).get("tier")
    if configured in TIERS:
        return configured
    return _DEFAULT_TIERS.get(_model_alias(model), DEFAULT_TIER)


def _denied(constraints, model):
    alias = _model_alias(model)
    return any(d == model or _model_alias(d) == alias for d in constraints["deny_models"])


def _below(constraints, profiles, model):
    minimum = constraints.get("min_tier")
    return bool(minimum) and TIERS.index(tier_of(profiles, model)) < TIERS.index(minimum)


def _wrong_family(constraints, profiles, model):
    families = constraints.get("only_families")
    return bool(families) and family_of(profiles, model) not in families


def allowed(constraints, profiles, model):
    if not constraints:
        return True
    return (
        not _denied(constraints, model)
        and not _below(constraints, profiles, model)
        and not _wrong_family(constraints, profiles, model)
    )


def load_profiles(data_root):
    path = Path(data_root) / "executor-adapters.json"
    try:
        value = json.loads(path.read_text()) if path.exists() else {}
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def require(constraints, profiles, model, task_id="this card"):
    """Raise a ValueError naming the violated constraint and the allowed models."""
    if allowed(constraints, profiles, model):
        return
    if _wrong_family(constraints, profiles, model):
        why = (
            f"model {model} is a {family_of(profiles, model)} model; {task_id} allows only "
            f"{', '.join(constraints['only_families'])}"
        )
    elif _denied(constraints, model):
        why = f"model {model} is denied for {task_id} (deny_models: {', '.join(constraints['deny_models'])})"
    else:
        why = (
            f"model {model} ({tier_of(profiles, model)}) is below the min_tier "
            f"{constraints['min_tier']} required by {task_id}"
        )
    permitted = [
        f"{name} ({tier_of(profiles, name)})"
        for name in sorted(profiles)
        if allowed(constraints, profiles, name)
    ]
    raise ValueError(
        why + "; allowed models: " + (", ".join(permitted) or "none configured")
    )
