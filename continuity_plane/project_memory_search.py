"""Plain search over what a project remembers: Chinese character pairs and Latin words.

Entries, stored owner messages and panel answers are read on each call and ranked
with BM25 by counting substrings; no index file, service or model. The names of a
registered alias match as one, whichever of them a text uses.
"""

from __future__ import annotations

import math
import re
import unicodedata

from . import controller_memory as memory
from . import vocabulary_memory

_LATIN = re.compile(r"[a-z][a-z0-9+.]*|\d{3,}")
_CJK = re.compile(r"[\u3400-\u9fff]+")
# Function words that only dilute a query written as a whole sentence.
_STOP_TEXT = (
    "我们 这个 那个 就是 可以 觉得 记得 之前 做过 一个 然后 还有 另外 因为 所以 但是 "
    "怎么 什么 为什么 现在 如果 没有 应该 不是 其实 已经 时候 还是 比如 一样 知道 "
    "看到 需要 自己 他们 一下 你可 以找 那时 的话 你应 过的 们的 们做 我记 得我 "
    "是我 我觉"
)


def tokens(text):
    text = unicodedata.normalize("NFKC", text).casefold()
    found = [word.rstrip(".") for word in _LATIN.findall(text)]
    for run in _CJK.findall(text):
        found += [run[i : i + 2] for i in range(len(run) - 1)] or [run]
    return found


_STOP_ENGLISH = (
    "a an and are as at be been but by can could did do does for from had has have he her "
    "his how i if in into is it its may me might must my no not of on or our shall she "
    "should so some than that the their them then there these they this those to us was "
    "we were what when where which who why will with would you your"
)
_STOP = frozenset(tokens(_STOP_TEXT) + tokens(_STOP_ENGLISH))
# A phrase that asks for something said earlier. A bare demonstrative is not one,
# and 之前 after another word means "before doing that".
_POINTER = re.compile(
    r"上次|上回|来着|照旧|老样子|说过|提过|定过|聊过|讲过|我记得|还记得|你记得|记不记得|记得(?:吗|么|吧)"
    r"|(?:还是|按|照|沿用)(?:之前|以前|原来|刚才)"
    r"|(?:(?<![\u3400-\u9fff])|(?<=[我你们就是跟和像]))(?:之前|以前|刚才|刚刚)(?=那|说|提|定|讲|聊|给|的|做|发|画|选|怎么)"
    r"|\b(?:last time|as before|like before|from before|go back to|same as (?:before|last time)"
    r"|(?:we|you|i) (?:said|discussed|agreed|mentioned|showed|decided|talked about|remember)|remember when"
    r"|(?:previous|earlier) (?:one|version|design|draft|layout|plan|idea))\b",
    re.I,
)
# A two-character Chinese name is often the tail of one word and the head of the
# next, so one side of it must be an edge, punctuation or one of these.
_JOINERS = "的了吗呢吧啊是在把和与跟给从向就都也还又个这那哪些之及或里上下张版条套"


def _places(alias, text):
    """Spans of normalized ``text`` that use the normalized name ``alias``."""
    if len(alias) < 2 or alias.split(" ")[0] not in text:
        return []
    if not _CJK.fullmatch(alias):
        text = re.sub(r"\.(?![A-Za-z0-9_-])", " ", text)  # a full stop is not part of the name before it
        return [found.span() for found in re.finditer(vocabulary_memory._alias_pattern(alias), text)]
    spans = [(at, at + len(alias)) for at in range(len(text)) if text.startswith(alias, at)]
    if len(alias) > 2:
        return spans
    return [
        span for span in spans
        if any(
            not (0 <= side < len(text) and "\u3400" <= text[side] <= "\u9fff" and text[side] not in _JOINERS)
            for side in (span[0] - 1, span[1])
        )
    ]


def _named(text, groups):
    """Group position -> where ``text`` names it; where one name covers another, the longest wins."""
    spans = [(*span, n) for n, group in enumerate(groups) for alias in group for span in _places(alias, text)]
    named = {}
    for start, end, n in spans:
        if not any(a <= start and end <= b and b - a > end - start for a, b, _ in spans):
            named.setdefault(n, []).append((start, end))
    return named


def _score(query, texts, groups):
    """Ids of the texts that share something with ``query``, best first."""
    asked = vocabulary_memory._normalize(query)
    keys = list(texts)
    texts = [unicodedata.normalize("NFKC", text).casefold() for text in texts.values()]
    wanted = _named(asked, groups)
    named = [_named(text, groups) for text in texts] if wanted else []
    users = {n: {at for at, here in enumerate(named) if n in here} for n in sorted(wanted)}
    outside = list(asked)
    for spans in wanted.values():
        for start, end in spans:
            outside[start:end] = " " * (end - start)
    outside = set(tokens("".join(outside)))
    owners = {}  # a piece found only inside asked names -> the texts that use such a name
    for n, spans in wanted.items():
        for start, end in spans if users[n] else ():
            for term in set(tokens(asked[start:end])) - outside:
                owners.setdefault(term, set()).update(users[n])
    found = []  # {position: times seen} of each word or name asked about
    for term in set(tokens(asked)) - _STOP:
        if term.isascii():
            word = re.compile(rf"(?<![a-z]){re.escape(term)}(?![a-z0-9+])")
            seen = {at: n for at, text in enumerate(texts) if term in text and (n := len(word.findall(text)))}
        else:
            seen = {at: n for at, text in enumerate(texts) if (n := text.count(term))}
        if term in owners:  # a piece of a name says nothing about a text without that name
            seen = {at: n for at, n in seen.items() if at in owners[term]}
        found.append(seen)
    found += [dict.fromkeys(here, 2) for here in users.values()]
    average = sum(map(len, texts)) / max(1, len(texts)) or 1
    damped = [1.2 * (0.25 + 0.75 * len(text) / average) for text in texts]
    scores = [0.0] * len(texts)
    for hits in found:
        rarity = 2.2 * math.log(1 + (len(texts) - len(hits) + 0.5) / (len(hits) + 0.5))
        for at, seen in hits.items():
            scores[at] += rarity * seen / (seen + damped[at])
    # Equal scores: the higher (later) id first.
    return [key for _, key in sorted(((score, keys[at]) for at, score in enumerate(scores) if score), reverse=True)]


def searchable(entry):
    """The words an entry can be found by; the topic of an import counts twice."""
    parts = [entry.get(name) or "" for name in ("topic", "topic", "text", "quote", "replaces_note", "screen", "subject", "value", "trigger")]
    parts += entry.get("aliases", []) + entry.get("scope", [])
    return " ".join(str(part) for part in parts)


def alias_groups(data_root, project_id, entries=()):
    """Registered vocabulary names, and the names an entry was given."""
    try:
        entities = vocabulary_memory.list_entities(
            data_root or memory.default_data_root(), project_id=project_id
        )
        groups = [e["aliases"] for e in entities if e.get("superseded_by") is None]
    except (OSError, ValueError, KeyError, TypeError):
        groups = []  # a broken vocabulary must not break the search
    groups += [e["aliases"] for e in entries if len(e.get("aliases", [])) > 1]
    return [[vocabulary_memory._normalize(str(alias)) for alias in group] for group in groups]


def _corpus(data_root, project_id):
    """id -> row and id -> searchable text of everything this process may read.

    Workers and reviewers get the entries only, never the owner's words.
    """
    entries, skipped = memory.list_entries(data_root, project_id, include_inactive=True)
    rows = {row["id"]: row for row in entries}
    texts = {key: searchable(row) for key, row in rows.items()}
    if memory.is_worker_process(data_root, project_id):
        return rows, texts, skipped
    citing = {}
    for entry in entries:
        citing.setdefault(str(entry.get("message")), []).append(entry)
    for message in memory.load_messages(data_root, project_id):
        text, spans = message["text"], message.get("typed_ranges")
        words = " ".join(text[a:b] for a, b in spans) if spans is not None else memory._typed_text(text)
        words = words.replace("\0", " ").strip()
        if not words:
            continue
        by = citing.get(message["id"], [])
        origin = str(message.get("origin"))
        row = {
            "id": message["id"],
            "kind": "message",
            "at": message.get("at"),
            "said_by": "owner" if origin in ("typed", "panel") else origin,
            # One message can hold several decisions: it never takes the state of one.
            "state": "recorded" if by else "unrecorded",
        }
        if by:
            row["recorded_as"] = [e["id"] for e in reversed(by)]
        rows[row["id"]], texts[row["id"]] = row, words
    try:
        from .owner_questions import list_questions_readonly
        from .project_memory_capture import answer_words

        recorded = {entry.get("text") for entry in entries}
        for item in list_questions_readonly(data_root, project_id=project_id, status="answered"):
            try:
                said_by, line = answer_words(item)
            except ValueError:
                continue  # it may hold a credential: not shown, and it costs only itself
            if line in recorded:
                continue  # its entry stands for it
            key = item["question_id"]
            rows[key] = {
                "id": key, "kind": "answer", "at": item.get("answered_at"),
                "said_by": said_by, "state": "unrecorded",
            }
            texts[key] = memory.redact_lines(item["question"] + " → " + item["answer"])
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        pass  # unreadable questions cost the answers only
    return rows, texts, skipped


def _chain(rows, key):
    """``key`` behind everything that replaced it, newest first."""
    chain = [key]
    while rows[chain[0]]["state"] == "superseded":
        newer = rows[chain[0]].get("superseded_by")
        if newer not in rows or newer in chain:
            break
        chain.insert(0, newer)
    return chain


def _links(data_root, project_id, rows):
    """Entry -> those recorded from the same message, what replaced it and what it replaced."""
    said, links = {}, {}
    stored = memory.load_entries(data_root, project_id)[0]
    # The stored entries: a worker's rows do not name the message, and need not.
    for key, entry in stored.items():
        if entry.get("message"):
            said.setdefault(str(entry["message"]), []).append(key)
    for together in said.values():
        for key in together:
            links[key] = list(together)
    # An entry names one successor only; each successor names all it replaced.
    pairs = [(key, row.get("superseded_by")) for key, row in rows.items()]
    pairs += [(older, key) for key, entry in stored.items() for older in memory._links(entry)]
    for older, newer in pairs:
        if older in rows and newer in rows:
            links.setdefault(older, []).append(newer)
            links.setdefault(newer, []).append(older)
    return links


def _recorded(rows, key):
    state = rows[key]["state"]
    newer = state == "superseded" and rows[key].get("superseded_by")
    return f"{key} ({'superseded by ' + newer if newer else state})"


def _shown(rows, key, text, query, groups):
    """A row as answered; of a long message, the line that matches best."""
    row = rows[key]
    if row["kind"] in ("message", "answer"):
        lines = text.split("\n")
        # Picked the way the texts are ranked, names included; ties go to the earlier line.
        ranked = _score(query, {-n: line for n, line in enumerate(lines)}, groups)
        line = lines[-ranked[0]] if ranked else lines[0]
        row = {**row, "text": memory._clip_line(memory.redact_lines(line))}
        if row.get("recorded_as"):
            row["note"] = "recorded as " + ", ".join(_recorded(rows, k) for k in row["recorded_as"])
    if row["state"] == "unclear":
        row["note"] = "not settled, do not implement"
    return row


def search(data_root, project_id, query, *, limit=8):
    """Best matches first; in a group, entries that hold come before closed ones."""
    if not isinstance(query, str) or not query.strip() or len(query.encode()) > 16384:
        raise ValueError("query must be nonempty text")
    rows, texts, skipped = _corpus(data_root, project_id)
    limit = max(1, min(limit, 50))
    found = []
    groups = alias_groups(data_root, project_id, rows.values())
    links = _links(data_root, project_id, rows)
    ranked = _score(query, texts, groups)

    def closed(key):
        return rows[key]["state"] in ("superseded", "expired", "done")

    for key in ranked:
        # The entries that match stand in their message's place, with what else matches from it.
        members = set(rows[key].get("recorded_as") or links.get(key) or ())
        group = [k for each in ranked if each in members for k in _chain(rows, each)]
        group = group or _chain(rows, key)
        if any(map(closed, group)):
            # No closed entry is shown while one that holds, anywhere in its group, is not.
            whole = list(dict.fromkeys(group))
            seen = set(whole)
            for each in whole:  # grows while it is read
                new = [k for k in links.get(each, ()) if k in rows and k not in seen]
                seen.update(new)
                whole += dict.fromkeys(new)
            group += [k for k in whole if not closed(k)]
        found += sorted((k for k in dict.fromkeys(group) if k not in found), key=closed)
        if len(found) >= limit:
            break
    return [_shown(rows, key, texts[key], query, groups) for key in found[:limit]], skipped


def reminder(data_root, project_id, prompt):
    """One fixed line for a typed owner message that points back; "" otherwise.

    Nothing of the memory is read: a memory file that is not empty is enough.
    """
    if memory.is_worker_process(data_root, project_id) or memory.message_origin(prompt) != "typed":
        return ""
    if not _POINTER.search(memory._typed_text(prompt)):
        return ""
    path = memory.memory_path(data_root, project_id)
    if not path.is_file() or not path.stat().st_size:
        return ""
    line = (
        "continuity: this message points back at something earlier. First run: continuity memory "
        "project search --project-id {} --query '<thing meant>'; ask the owner if two answers fit."
    )
    text = line.format(project_id)
    return text if len(text.encode()) <= 250 else line.format("<project>")
