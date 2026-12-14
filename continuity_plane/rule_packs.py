"""Built-in rule packs shipped as package data.

A pack is a versioned list of domain rules for one audience. Enabling it
inserts the rules through the normal rule store, so they reach prompts through
the same ``rules context`` selector as hand-written rules; disabling it retires
them without losing their history.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from .collaboration_registry import _ID_RE

_PACK_DIR = Path(__file__).with_name("rule_packs")
_LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")


def _pack_path(name):
    if not isinstance(name, str) or _ID_RE.fullmatch(name) is None:
        raise ValueError("rule pack name is invalid")
    return _PACK_DIR / (name + ".json")


def load(name):
    """Read and validate one packaged rule pack."""
    path = _pack_path(name)
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ValueError(f"unknown rule pack: {name}") from exc
    if not isinstance(document, dict) or document.get("pack") != name:
        raise ValueError(f"rule pack {name} has a mismatched manifest")
    version = document.get("version")
    if not isinstance(version, str) or not version.strip() or len(version) > 64:
        raise ValueError(f"rule pack {name} has no version")
    audience = document.get("audience")
    if audience not in {"worker", "reviewer", "collaborator"}:
        raise ValueError(f"rule pack {name} has an unsupported audience")
    domains = document.get("domains")
    if (
        not isinstance(domains, list)
        or not domains
        or any(not isinstance(item, str) or _LABEL.fullmatch(item) is None for item in domains)
    ):
        raise ValueError(f"rule pack {name} needs short domain labels")
    rules = document.get("rules")
    if not isinstance(rules, list) or not 1 <= len(rules) <= 64:
        raise ValueError(f"rule pack {name} needs 1-64 rules")
    seen = set()
    for rule in rules:
        if not isinstance(rule, dict):
            raise ValueError(f"rule pack {name} contains an invalid rule")
        rule_id = rule.get("rule_id")
        if not isinstance(rule_id, str) or _ID_RE.fullmatch(rule_id) is None:
            raise ValueError(f"rule pack {name} contains an invalid rule id")
        if rule_id in seen:
            raise ValueError(f"rule pack {name} repeats rule {rule_id}")
        seen.add(rule_id)
        text = rule.get("text")
        if not isinstance(text, str) or not text.strip() or len(text.encode("utf-8")) > 4096:
            raise ValueError(f"rule pack {name} has invalid text for {rule_id}")
        attachment = rule.get("attachment")
        if attachment is not None:
            if (
                not isinstance(attachment, str)
                or not attachment.endswith(".md")
                or "/" in attachment
                or "\\" in attachment
            ):
                raise ValueError(f"rule pack {name} has an invalid attachment for {rule_id}")
            if not (_PACK_DIR / attachment).is_file():
                raise ValueError(f"rule pack {name} is missing attachment {attachment}")
    return document


def _available():
    return sorted(path.stem for path in _PACK_DIR.glob("*.json"))


def _source(document):
    return f"pack:{document['pack']}@{document['version']}"


def _stored_rows(data_root, project_id):
    from .rules_delivery import _directory

    path = _directory(data_root, project_id) / "rules.json"
    try:
        rows = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    return rows if isinstance(rows, list) else []


def catalog(data_root=None, project_id=None):
    """All packaged packs, with the enabled rule count for a project."""
    active = {}
    if project_id:
        from .collaboration_registry import _ID_RE as project_pattern

        if project_pattern.fullmatch(project_id) is None:
            raise ValueError("project id is invalid")
        for row in _stored_rows(data_root, project_id):
            if row.get("status") == "active" and isinstance(row.get("source"), str):
                active[row["source"]] = active.get(row["source"], 0) + 1
    items = []
    for name in _available():
        document = load(name)
        source = _source(document)
        items.append(
            {
                "pack": name,
                "version": document["version"],
                "summary": document.get("summary", ""),
                "audience": document["audience"],
                "domains": document["domains"],
                "rule_count": len(document["rules"]),
                "enabled_count": active.get(source, 0) if project_id else None,
                "source": source,
            }
        )
    return {"project_id": project_id, "items": items, "count": len(items)}


def enable(data_root, *, project_id, name, domains=()):
    """Insert the pack's rules as domain rules owned by this pack."""
    document = load(name)
    extras = []
    for domain in domains or ():
        if not isinstance(domain, str) or _LABEL.fullmatch(domain) is None:
            raise ValueError("domain labels must be short identifiers")
        if domain not in extras:
            extras.append(domain)
    targets = []
    for domain in [*document["domains"], *extras]:
        if domain not in targets:
            targets.append(domain)
    stored = {row.get("rule_id"): row for row in _stored_rows(data_root, project_id)}
    from .rules_delivery import put_rule

    applied = []
    changed = 0
    for rule in document["rules"]:
        previous = stored.get(rule["rule_id"])
        source = _source(document)
        rule_class = rule.get("class", "domain")
        if previous and str(previous.get("source", "")).split("@", 1)[0] != source.split("@", 1)[0]:
            raise ValueError(
                f"rule {rule['rule_id']} already exists and is not owned by pack {name}"
            )
        value = put_rule(
            data_root,
            project_id=project_id,
            rule_id=rule["rule_id"],
            text=rule["text"],
            audience=document["audience"],
            update=True,
            rule_class=rule_class,
            domains=targets if rule_class == "domain" else [],
            kind="judgement",
            source=source,
            attachment_file=(
                _PACK_DIR / rule["attachment"]
                if rule.get("attachment")
                else None
            ),
        )
        before = (previous or {}).get("status"), (previous or {}).get("revision")
        if before != (value.get("status"), value.get("revision")):
            changed += 1
        applied.append({"rule_id": value["rule_id"], "revision": value["revision"]})
    return {
        "pack": name,
        "version": document["version"],
        "audience": document["audience"],
        "domains": targets,
        "rules": applied,
        "changed": changed,
        "enabled": True,
    }


def disable(data_root, *, project_id, name):
    """Retire every stored rule that this pack owns."""
    document = load(name)
    prefix = "pack:" + name + "@"
    stored = _stored_rows(data_root, project_id)
    owned = [row for row in stored if str(row.get("source", "")).startswith(prefix)]
    from .rules_delivery import retire_rule

    retired = []
    for row in sorted(owned, key=lambda item: item["rule_id"]):
        was_retired = row.get("status") == "retired"
        value = retire_rule(
            data_root,
            project_id=project_id,
            rule_id=row["rule_id"],
            reason=f"rule pack {document['pack']} disabled",
        )
        if not was_retired:
            retired.append({"rule_id": row["rule_id"], "revision": value["revision"]})
    known = {rule["rule_id"] for rule in document["rules"]}
    return {
        "pack": name,
        "version": document["version"],
        "retired": retired,
        "changed": len(retired),
        "missing": sorted(known - {row["rule_id"] for row in stored}),
        "enabled": False,
    }


def command(args, project_id=None):
    """Handle ``rules pack list|enable|disable``."""
    action = args.pack_action
    project_id = project_id or getattr(args, "project_id", None)
    if action == "list":
        return catalog(args.data_root, project_id)
    if not project_id:
        raise ValueError("--project-id is required to enable or disable a rule pack")
    if action == "enable":
        return enable(
            args.data_root,
            project_id=project_id,
            name=args.pack_name,
            domains=args.domain,
        )
    return disable(args.data_root, project_id=project_id, name=args.pack_name)

