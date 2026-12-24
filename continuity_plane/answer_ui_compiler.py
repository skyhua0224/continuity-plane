"""Compile the restricted Answer UI JSX subset into the closed ``answer-ui/v1`` IR.

The source is untrusted model output. It is tokenised and parsed here by hand and
never executed. Compilation is all or nothing: the result carries either a
complete IR or one error, and the source itself is not kept or written anywhere.

Contract: docs/plans/answer-ui.md and schemas/answer-ui/v1/answer-ui.schema.json.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, NoReturn

SCHEMA_VERSION = "answer-ui/v1"
COMPILER_VERSION = "answer-ui-compiler/1"

# Mirrors x-limits in the schema; tests fail when the two drift apart.
LIMITS = {
    "source_bytes": 32768,
    "ast_nodes": 1000,
    "depth": 24,
    "ir_bytes": 262144,
    "data_bytes": 262144,
    "string_bytes": 8192,
    "actions": 12,
    "drafts": 32,
    "array_items": 50,
    "object_keys": 64,
    "path_segments": 8,
    "data_depth": 8,
    "table_columns": 12,
    "chart_series": 4,
    "compile_timeout_ms": 250,
}
# Item caps that the schema states per definition instead of in x-limits.
_LAYOUT_CHILDREN = 256
_TEXT_CHILDREN = 64
_LITERAL_ITEMS = 50
_NAME_CHARS = 64
_LABEL_CHARS = 256
_INPUT_LENGTH = 500
_SAFE_INTEGER = 2**53 - 1

_RESERVED = frozenset({"__proto__", "prototype", "constructor"})
_LAYOUT = ("Card", "Stack")
_TEXTUAL = ("Text", "Badge", "ActionButton")
_PROPS = {
    "Card": ("title", "description"),
    "Stack": ("direction",),
    "Text": ("variant",),
    "Badge": ("tone",),
    "OptionCompare": ("options", "recommended"),
    "Table": ("rows", "columns"),
    "Chart": ("rows", "type", "x", "y", "title"),
    "Slider": ("bind", "label", "min", "max", "step", "value"),
    "Choice": ("bind", "options", "label", "value"),
    "Input": ("bind", "label", "type", "maxLength", "value"),
    "Progress": ("value", "max", "label"),
}
_REQUIRED = {
    "OptionCompare": ("options",),
    "Table": ("rows",),
    "Chart": ("rows",),
    "Slider": ("bind",),
    "Choice": ("bind", "options"),
    "Input": ("bind",),
    "Progress": ("value",),
}
_TASK_FIELDS = ("title", "objective", "body", "next_action", "exit_criteria", "priority")
# action -> (target field, required fields, other fields)
_ACTIONS = {
    "answer_owner_question": ("question", ("question", "answer"), ()),
    "update_task_card": ("task", ("task",), _TASK_FIELDS),
    "start_round": (None, (), ("note",)),
}
_PROPS["ActionButton"] = ("action", "question", "answer", "task", *_TASK_FIELDS, "note")
_STATIC = frozenset(
    {"direction", "variant", "tone", "type", "columns", "x", "y", "bind", "maxLength", "action"}
)
_ENUMS = {
    "direction": ("column", "row"),
    "variant": ("title", "body", "note"),
    "tone": ("neutral", "good", "warn", "bad"),
    ("Chart", "type"): ("bar", "line"),
    ("Input", "type"): ("text", "number", "textarea"),
}
_INPUT_CONSTRAINTS = ("min", "max", "step", "value", "options")

_BUILTINS = {"map": (2,), "filter": (4,), "sortBy": (2, 3), "count": (1,), "sum": (1,), "round": (2,)}
_COMPARATORS = ("===", "!==", "<", "<=", ">", ">=", "contains")
_PRECEDENCE = {
    "||": 1,
    "&&": 2,
    "===": 3,
    "!==": 3,
    "<": 4,
    "<=": 4,
    ">": 4,
    ">=": 4,
    "+": 5,
    "-": 5,
    "*": 6,
    "/": 6,
    "%": 6,
}
_FORBIDDEN_OPERATORS = frozenset(
    "= == != => ++ -- += -= *= /= %= **= <<= >>= >>>= &= |= ^= &&= ||= ??= "
    "** << >> >>> & | ^ ~ ?? ?. ...".split()
)
_FORBIDDEN_WORDS = frozenset(
    "async await break case catch class const continue debugger default delete do else enum export "
    "extends finally for function if implements import in instanceof interface let new package "
    "private protected public return static super switch this throw try typeof var void while "
    "with yield".split()
)

_IDENTIFIER = r"[A-Za-z_\u4e00-\u9fff][A-Za-z0-9_\u4e00-\u9fff]*"
_SEGMENT = re.compile(_IDENTIFIER)
_DRAFT_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,31}")
_INTEGER_KEY = re.compile(r"0|[1-9][0-9]*")
_SPACE = re.compile(r"[ \t\r\n]*")
_TAG_NAME = re.compile(r"""[^ \t\r\n/<>={}"']*""")
_ATTRIBUTE_NAME = re.compile(r"[A-Za-z_$\u4e00-\u9fff][A-Za-z0-9_$\-:.\u4e00-\u9fff]*")
_TEXT = re.compile(r"[^<{}]*")
_NAME = re.compile(r"[A-Za-z_$\u4e00-\u9fff][A-Za-z0-9_$\u4e00-\u9fff]*")
_NUMBER = re.compile(r"(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")
_STRING = {
    '"': re.compile(r'"([^"\\\r\n]*(?:\\[^\r\n][^"\\\r\n]*)*)"'),
    "'": re.compile(r"'([^'\\\r\n]*(?:\\[^\r\n][^'\\\r\n]*)*)'"),
}
_ESCAPE = re.compile(r"\\(.)")
_ESCAPES = {"\\": "\\", "'": "'", '"': '"', "n": "\n", "t": "\t", "r": "\r"}
_PUNCT = re.compile(
    r">>>=|===|!==|\*\*=|<<=|>>=|>>>|&&=|\|\|=|\?\?=|\.\.\.|=>|==|!=|<=|>=|&&|\|\||\?\?|"
    r"\?\.(?![0-9])|\+\+|--|\+=|-=|\*=|/=|%=|&=|\|=|\^=|<<|>>|\*\*|[-+*/%<>=!&|^~?:.,;()\[\]{}@#\\]"
)
_ARROW_HEAD = re.compile(
    rf"\(\s*(?:{_IDENTIFIER}\s*(?:,\s*{_IDENTIFIER}\s*)*)?\)\s*=>"
)
_ENTITY = re.compile(r"&(lt|gt|amp|quot|apos|#39|lbrace|rbrace);")
_ENTITIES = {
    "lt": "<",
    "gt": ">",
    "amp": "&",
    "quot": '"',
    "apos": "'",
    "#39": "'",
    "lbrace": "{",
    "rbrace": "}",
}
_LINE_BREAK = re.compile(r"\r\n|\n|\r")


class _Failure(Exception):
    def __init__(self, code: str, pos: int, message: str, hint: str) -> None:
        super().__init__(code)
        self.code = code
        self.pos = pos
        self.message = message
        self.hint = hint


@dataclass(frozen=True)
class CompileResult:
    """One compilation. ``ir`` and ``data`` are set together, or ``error`` is set."""

    ir: dict[str, Any] | None
    data: dict[str, Any] | None
    error: dict[str, Any] | None
    fallback_text: str
    source_sha256: str
    compiler_version: str
    summary: dict[str, Any]

    @property
    def ok(self) -> bool:
        return self.error is None


def _short(text: str) -> str:
    return text if len(text) <= 48 else text[:48] + "…"


def _utf8_length(text: str) -> int | None:
    try:
        return len(text.encode("utf-8"))
    except UnicodeEncodeError:
        return None


class _DataChecker:
    """Copy ``data`` while enforcing its limits, stopping at the first breach."""

    def __init__(self, check_time: Callable[[int], None]) -> None:
        self.size = 0
        self.visited = 0
        self.check_time = check_time

    def fail(self, where: str, reason: str, hint: str) -> NoReturn:
        # The end of a long path says which value is wrong.
        where = where if len(where) <= 96 else "…" + where[-96:]
        raise _Failure("E_DATA", 0, f"{where}: {reason}", hint)

    def grow(self, amount: int) -> None:
        self.size += amount
        if self.size > LIMITS["data_bytes"]:
            self.fail("data", "serialised data exceeds 256 KiB", "Pass only the rows the view shows.")

    def string(self, value: str, where: str) -> None:
        if len(value) > LIMITS["string_bytes"]:
            self.fail(where, "string exceeds 8 KiB", "Shorten the string.")
        length = _utf8_length(value)
        if length is None:
            self.fail(where, "string is not valid Unicode", "Remove unpaired surrogate characters.")
        if length > LIMITS["string_bytes"]:
            self.fail(where, "string exceeds 8 KiB", "Shorten the string.")
        self.grow(len(json.dumps(value, ensure_ascii=False).encode("utf-8")))

    def value(self, value: Any, depth: int, where: str) -> Any:
        self.visited += 1
        if not self.visited & 255:
            self.check_time(0)
        kind = type(value)
        if kind is str:
            self.string(value, where)
            return value
        if value is None or kind is bool:
            self.grow(5 if value is False else 4)
            return value
        if kind is int or kind is float:
            if kind is float and not math.isfinite(value):
                self.fail(where, "number is not finite", "Use null for a missing value.")
            if kind is int and not -_SAFE_INTEGER <= value <= _SAFE_INTEGER:
                self.fail(where, "number is outside the safe integer range", "Send it as a string.")
            self.grow(len(repr(value)))
            return value
        if kind is not dict and kind is not list:
            self.fail(where, "value is not a JSON type", "Use objects, arrays, strings, numbers, booleans or null.")
        if depth > LIMITS["data_depth"]:
            self.fail(where, "nesting is deeper than 8 levels", "Flatten the structure.")
        if kind is list:
            if len(value) > LIMITS["array_items"]:
                self.fail(where, "array has more than 50 items", "Keep at most 50 items.")
            self.grow(2 + max(len(value) - 1, 0))
            return [self.value(item, depth + 1, f"{where}[{index}]") for index, item in enumerate(value)]
        if len(value) > LIMITS["object_keys"]:
            self.fail(where, "object has more than 64 keys", "Keep at most 64 keys.")
        self.grow(2 + max(len(value) - 1, 0))
        copied = {}
        for key, item in value.items():
            if type(key) is not str:
                self.fail(where, "object key is not a string", "Use string keys.")
            if key in _RESERVED:
                self.fail(where, f"key {key} is forbidden", "Rename the key.")
            if len(key) > _NAME_CHARS:
                self.fail(where, "object key is longer than 64 characters", "Shorten the key.")
            if _INTEGER_KEY.fullmatch(key):
                self.fail(where, f"integer-like key {key}", "Prefix the key with a letter, or use an array.")
            self.string(key, where)
            self.grow(1)
            copied[key] = self.value(item, depth + 1, f"{where}.{_short(key)}")
        return copied


class _Parser:
    """Recursive descent over one source string.

    Element nesting and expression nesting are both capped at the depth limit
    before recursing, so the Python stack stays shallow for any input.
    """

    def __init__(self, source: str, check_time: Callable[[int], None]) -> None:
        self.src = source
        self.end = len(source)
        self.pos = 0
        self.check_time = check_time
        self.nodes = 0
        self.elements = 0
        self.max_depth = 0
        self.actions = 0
        self.drafts: dict[str, dict[str, str]] = {}
        self.draft_refs: list[tuple[str, int]] = []
        self._token: tuple[int, tuple[str, str, int, int]] | None = None

    # -- shared helpers -------------------------------------------------

    def fail(self, code: str, message: str, hint: str, pos: int | None = None) -> NoReturn:
        raise _Failure(code, self.pos if pos is None else pos, message, hint)

    def skip_space(self) -> None:
        self.pos = _SPACE.match(self.src, self.pos).end()

    def at(self, text: str) -> bool:
        return self.src.startswith(text, self.pos)

    def count_node(self, pos: int) -> None:
        self.nodes += 1
        if self.nodes > LIMITS["ast_nodes"]:
            self.fail("E_LIMIT", "more than 1000 nodes", "Show less; move repeated rows into data and use Table.", pos)
        if not self.nodes & 63:
            self.check_time(pos)

    def check_depth(self, depth: int, pos: int) -> None:
        if depth > LIMITS["depth"]:
            self.fail("E_LIMIT", "nesting is deeper than 24 levels", "Flatten the elements or the expression.", pos)
        if depth > self.max_depth:
            self.max_depth = depth

    def check_string(self, value: str, pos: int) -> str:
        length = _utf8_length(value)
        if length is None or length > LIMITS["string_bytes"]:
            self.fail("E_LIMIT", "string exceeds 8 KiB", "Split or shorten the string.", pos)
        return value

    def check_name(self, name: str, pos: int) -> None:
        if name in _RESERVED:
            self.fail("E_NAME", f"the name {name} is forbidden", "Use a different name.", pos)

    # -- elements -------------------------------------------------------

    def document(self) -> dict[str, Any]:
        self.skip_space()
        if not self.at("<"):
            self.fail(
                "E_SYNTAX",
                "the source must start with a component or <>",
                "Send only one JSX root: no imports, exports, statements or Markdown fences.",
            )
        root = self.element(1, None)
        self.skip_space()
        if self.pos < self.end:
            self.fail(
                "E_SYNTAX",
                "content after the root element",
                "Keep exactly one root; wrap siblings in <Stack> or <>.",
            )
        for name, pos in self.draft_refs:
            if name not in self.drafts:
                self.fail(
                    "E_DRAFT",
                    f"draft.{_short(name)} is not declared",
                    f'Add an input with bind="{_short(name)}", or read the value from data.',
                    pos,
                )
        return root

    def element(self, depth: int, parent: str | None) -> dict[str, Any]:
        start = self.pos
        self.pos += 1
        self.check_time(start)
        if self.at(">"):
            if parent is not None:
                self.fail("E_SYNTAX", "a fragment is only allowed as the root", "Use <Stack> here.", start)
            self.pos += 1
            self.check_depth(depth, start)
            self.count_node(start)
            self.elements += 1
            return {"type": "Stack", "props": {}, "children": self.children("", depth)}
        name = _TAG_NAME.match(self.src, self.pos).group()
        if not name:
            self.fail("E_SYNTAX", "expected a component name after <", "Write &lt; for a literal < in text.", start)
        self.check_name(name, start)
        if name not in _PROPS:
            self.fail(
                "E_COMPONENT",
                f"{_short(name)} is not a component",
                "Use Card, Stack, Text, Badge, OptionCompare, Table, Chart, Slider, Choice, Input, "
                "Progress or ActionButton; HTML tags are not available.",
                start,
            )
        if parent in _TEXTUAL:
            self.fail(
                "E_PROP",
                f"{parent} accepts only text and {{expressions}}",
                f"Move <{name}> outside {parent}.",
                start,
            )
        if parent is not None and parent not in _LAYOUT:
            self.fail("E_PROP", f"{parent} takes no children", f"Close it with <{parent} … />.", start)
        self.check_depth(depth, start)
        self.count_node(start)
        self.elements += 1
        self.pos += len(name)

        attributes: dict[str, tuple[Any, int, bool]] = {}
        closed = False
        while True:
            self.skip_space()
            if self.pos >= self.end:
                self.fail("E_SYNTAX", f"the <{name}> start tag is not finished", "End it with > or />.", start)
            if self.at("/>"):
                self.pos += 2
                closed = True
                break
            if self.at(">"):
                self.pos += 1
                break
            if self.at("{"):
                self.pos += 1
                self.skip_space()
                if self.at("..."):
                    self.fail("E_FORBIDDEN", "spread attributes are not allowed", "Write each attribute by name.")
                self.fail("E_SYNTAX", "expected an attribute name", "Write name={expression}.")
            self.attribute(name, depth, attributes)
        props = self.finish_start_tag(name, attributes, start)
        children = [] if closed else self.children(name, depth)
        return {"type": name, "props": props, "children": children}

    def attribute(self, component: str, depth: int, attributes: dict[str, tuple[Any, int, bool]]) -> None:
        start = self.pos
        match = _ATTRIBUTE_NAME.match(self.src, self.pos)
        if match is None:
            self.fail("E_SYNTAX", "expected an attribute name, > or />", "Remove the unexpected character.")
        name = match.group()
        self.check_name(name, start)
        if name != "when" and name not in _PROPS[component]:
            if component == "ActionButton":
                self.fail(
                    "E_ACTION",
                    f"ActionButton has no {_short(name)} attribute",
                    "Use action plus only that action's fields; button text goes between the tags.",
                )
            allowed = ", ".join((*_PROPS[component], "when"))
            self.fail(
                "E_PROP",
                f"{component} has no {_short(name)} attribute",
                f"Remove it. Allowed: {allowed}. Styling and events are built in.",
            )
        if name in attributes:
            self.fail("E_SYNTAX", f"{name} is written twice", "Keep one of them.")
        self.pos = match.end()
        self.skip_space()
        if not self.at("="):
            self.fail("E_SYNTAX", f"{name} has no value", f'Write {name}="text" or {name}={{expression}}.', start)
        self.pos += 1
        self.skip_space()

        static = name in _STATIC
        refs_before = len(self.draft_refs)
        nodes_before = self.nodes
        value_pos = self.pos
        base = 0 if static else depth
        quote = self.src[self.pos : self.pos + 1]
        if quote in ('"', "'"):
            close = self.src.find(quote, self.pos + 1)
            if close < 0:
                self.fail("E_SYNTAX", "the string is not closed", f"Add the closing {quote}.")
            text = self.src[self.pos + 1 : close]
            node: Any = self.check_string(_ENTITY.sub(lambda m: _ENTITIES[m.group(1)], text), value_pos)
            self.check_depth(base + 1, value_pos)
            self.count_node(value_pos)
            self.pos = close + 1
        elif quote == "{":
            self.pos += 1
            node, _ = self.expression(base + 1)
            self.expect("}")
        else:
            self.fail("E_SYNTAX", f"{name} needs a quoted string or {{expression}}", f'Write {name}="…".')
        if static:
            # Static values are stored as plain JSON, not as expression nodes.
            self.nodes = nodes_before
        attributes[name] = (node, value_pos, len(self.draft_refs) > refs_before)

    def literal(self, node: Any) -> tuple[bool, Any]:
        if not isinstance(node, dict):
            return True, node
        if node["op"] == "array":
            items = [self.literal(item) for item in node["items"]]
            return all(ok for ok, _ in items), [value for _, value in items]
        if node["op"] == "object":
            entries = [(key, self.literal(value)) for key, value in node["entries"]]
            return all(ok for _, (ok, _) in entries), {key: value for key, (_, value) in entries}
        return False, None

    def finish_start_tag(
        self, component: str, attributes: dict[str, tuple[Any, int, bool]], start: int
    ) -> dict[str, Any]:
        props: dict[str, Any] = {}
        for name, (node, pos, _) in attributes.items():
            if name not in _STATIC:
                props[name] = node
                continue
            is_literal, value = self.literal(node)
            code = "E_ACTION" if name == "action" else "E_PROP"
            if not is_literal:
                self.fail(code, f"{name} must be a literal", f"Write the value of {name} directly, not an expression.", pos)
            props[name] = self.static_value(component, name, value, pos)
        for name in _REQUIRED.get(component, ()):
            if name not in props:
                self.fail("E_PROP", f"{component} requires {name}", f"Add {name}.", start)
        if component == "Input" and props.get("type") != "number":
            text, limit = props.get("value"), props.get("maxLength", _INPUT_LENGTH)
            if isinstance(text, str) and len(text) > limit:
                self.fail(
                    "E_PROP",
                    f"value is longer than maxLength {limit}",
                    "Shorten value or raise maxLength (at most 4096).",
                    attributes["value"][1],
                )
        if component in ("Slider", "Choice", "Input"):
            self.declare_draft(component, props, attributes, start)
        if component == "ActionButton":
            self.check_action(props, attributes, start)
        return props

    def static_value(self, component: str, name: str, value: Any, pos: int) -> Any:
        if name == "action":
            if not isinstance(value, str) or value not in _ACTIONS:
                self.fail("E_ACTION", "unknown action", f"Use one of: {', '.join(_ACTIONS)}.", pos)
            return value
        if name in _ENUMS or (component, name) in _ENUMS:
            allowed = _ENUMS.get((component, name)) or _ENUMS[name]
            if not isinstance(value, str) or value not in allowed:
                self.fail("E_PROP", f"invalid {name}", f"Use one of: {', '.join(allowed)}; or omit it.", pos)
            return value
        if name == "bind":
            if isinstance(value, str):
                self.check_name(value, pos)
            if not isinstance(value, str) or not _DRAFT_NAME.fullmatch(value):
                self.fail("E_PROP", "bind must be a short ASCII name", 'Write bind="x" (letters, digits, _; max 32).', pos)
            return value
        if name == "maxLength":
            if type(value) not in (int, float) or value != int(value) or not 1 <= value <= 4096:
                self.fail("E_PROP", "maxLength must be an integer from 1 to 4096", "Write maxLength={500}.", pos)
            return int(value)
        if name == "x":
            return self.field_name(value, "x", pos)
        if name == "y":
            if not isinstance(value, list):
                return self.field_name(value, "y", pos)
            if not 1 <= len(value) <= LIMITS["chart_series"]:
                self.fail("E_PROP", "y takes 1 to 4 field names", 'Write y={["a","b"]}.', pos)
            return [self.field_name(item, "y", pos) for item in value]
        hint = 'Write columns={["name", {key: "cost", label: "Cost"}]}.'
        if not isinstance(value, list) or not 1 <= len(value) <= LIMITS["table_columns"]:
            self.fail("E_PROP", "columns must be a list of 1 to 12 columns", hint, pos)
        columns = []
        for item in value:
            if isinstance(item, dict):
                label = item.get("label")
                if set(item) != {"key", "label"} or not isinstance(label, str) or len(label) > _LABEL_CHARS:
                    self.fail("E_PROP", "a column object needs exactly key and label", hint, pos)
                columns.append({"key": self.field_name(item["key"], "columns", pos), "label": label})
            else:
                columns.append(self.field_name(item, "columns", pos))
        return columns

    def field_name(self, value: Any, name: str, pos: int) -> str:
        if isinstance(value, str):
            self.check_name(value, pos)
            if len(value) <= _NAME_CHARS and _SEGMENT.fullmatch(value):
                return value
        self.fail("E_PROP", f"{name} takes field names", "Use a row key that is a plain identifier.", pos)

    def declare_draft(
        self,
        component: str,
        props: dict[str, Any],
        attributes: dict[str, tuple[Any, int, bool]],
        start: int,
    ) -> None:
        for name in _INPUT_CONSTRAINTS:
            if name in attributes and attributes[name][2]:
                self.fail(
                    "E_DRAFT",
                    f"{component} {name} cannot read draft",
                    f"Compute {name} from data or a literal.",
                    attributes[name][1],
                )
        name = props["bind"]
        if name in self.drafts:
            self.fail("E_DRAFT", f"bind {name} is used twice", "Give each input its own bind name.", start)
        if len(self.drafts) >= LIMITS["drafts"]:
            self.fail("E_LIMIT", "more than 32 inputs", "Use fewer inputs.", start)
        numeric = component == "Slider" or (component == "Input" and props.get("type") == "number")
        self.drafts[name] = {"type": "number" if numeric else "string", "input": component}

    def check_action(
        self, props: dict[str, Any], attributes: dict[str, tuple[Any, int, bool]], start: int
    ) -> None:
        action = props.get("action")
        if action is None:
            self.fail("E_ACTION", "ActionButton requires action", f"Use one of: {', '.join(_ACTIONS)}.", start)
        target, required, optional = _ACTIONS[action]
        for name in props:
            if name not in ("action", "when", *required, *optional):
                self.fail(
                    "E_ACTION",
                    f"{action} does not take {name}",
                    f"Allowed fields: {', '.join((*required, *optional))}.",
                    attributes[name][1],
                )
        for name in required:
            if name not in props:
                self.fail("E_ACTION", f"{action} requires {name}", f"Add {name}.", start)
        if action == "update_task_card" and not any(name in props for name in _TASK_FIELDS):
            self.fail("E_ACTION", "update_task_card changes nothing", f"Add one of: {', '.join(_TASK_FIELDS)}.", start)
        if target and attributes[target][2]:
            self.fail(
                "E_ACTION",
                f"{target} cannot read draft",
                f"The user must not choose the target; take {target} from data or a literal.",
                attributes[target][1],
            )
        self.actions += 1
        if self.actions > LIMITS["actions"]:
            self.fail("E_LIMIT", "more than 12 action buttons", "Use fewer buttons.", start)

    def children(self, component: str, depth: int) -> list[Any]:
        """Parse up to the matching closing tag; ``""`` is the root fragment."""
        layout = not component or component in _LAYOUT
        cap = _LAYOUT_CHILDREN if layout else _TEXT_CHILDREN
        textual = component in _TEXTUAL
        children: list[Any] = []

        def add(child: Any, pos: int) -> None:
            if len(children) >= cap:
                self.fail("E_LIMIT", f"more than {cap} children in one element", "Group them or use Table.", pos)
            children.append(child)

        def no_children(pos: int) -> None:
            if not layout and not textual:
                self.fail("E_PROP", f"{component} takes no children", f"Close it with <{component} … />.", pos)

        while True:
            start = self.pos
            raw = _TEXT.match(self.src, start).group()
            self.pos += len(raw)
            if raw and (textual or raw.strip(" \t\r\n")):
                text = _jsx_text(raw)
                if text:
                    no_children(start)
                    self.count_node(start)
                    add(self.check_string(text, start), start)
            if self.pos >= self.end:
                return children  # Missing closing tags at the end of input are added.
            character = self.src[self.pos]
            if character == "}":
                self.fail("E_SYNTAX", "unmatched }", "Remove it, or write &rbrace; for a literal brace.")
            if character == "{":
                start = self.pos
                self.pos += 1
                self.check_time(start)
                self.skip_space()
                if self.at("/*"):
                    self.comments()
                    continue
                node, _ = self.expression(depth + 1)
                self.expect("}")
                no_children(start)
                add(node, start)
            elif self.at("</"):
                self.closing_tag(component)
                return children
            else:
                start = self.pos
                add(self.element(depth + 1, component or "Stack"), start)

    def closing_tag(self, component: str) -> None:
        start = self.pos
        self.pos += 2
        name = _TAG_NAME.match(self.src, self.pos).group()
        self.pos += len(name)
        self.skip_space()
        if self.at(">") and name == component:
            self.pos += 1
            return
        if self.pos >= self.end and component.startswith(name):
            return  # A half written final closing tag.
        self.fail(
            "E_SYNTAX",
            f"closing tag does not match <{component}>",
            f"Close the open element with </{component}> first.",
            start,
        )

    def comments(self) -> None:
        while self.at("/*"):
            close = self.src.find("*/", self.pos + 2)
            if close < 0:
                self.fail("E_SYNTAX", "the comment is not closed", "Add */}.")
            self.pos = close + 2
            self.skip_space()
        if not self.at("}"):
            self.fail("E_SYNTAX", "a comment must fill its braces", "Write {/* note */} with nothing else inside.")
        self.pos += 1

    # -- expression tokens ----------------------------------------------

    def peek(self) -> tuple[str, str, int, int]:
        """Return (kind, text, start, end) for the next expression token."""
        self.skip_space()
        start = self.pos
        if self._token is not None and self._token[0] == start:
            return self._token[1]
        token = self.lex(start)
        self._token = (start, token)
        return token

    def lex(self, start: int) -> tuple[str, str, int, int]:
        if start >= self.end:
            return "end", "", start, start
        character = self.src[start]
        if character in "\"'":
            match = _STRING[character].match(self.src, start)
            if match is None:
                self.fail("E_SYNTAX", "the string is not closed", f"Add the closing {character} on the same line.", start)
            return "string", self.unescape(match.group(1), start), start, match.end()
        if character == "`":
            self.fail("E_FORBIDDEN", "template strings are not allowed", 'Join with +, for example "n=" + data.n.', start)
        number = _NUMBER.match(self.src, start)
        if number is not None:
            after = self.src[number.end() : number.end() + 1]
            if _NAME.match(after) or after.isdigit():
                if after in ("n", "_") or number.group() == "0" and after in "xXbBoO":
                    self.fail("E_FORBIDDEN", "BigInt, hex, binary and _ numbers are not allowed", "Write a plain decimal.", start)
                self.fail("E_SYNTAX", "invalid number", "Separate the number from what follows.", start)
            if re.match(r"0[0-9]", number.group()):
                self.fail("E_SYNTAX", "numbers cannot start with 0", "Remove the leading zero.", start)
            return "number", number.group(), start, number.end()
        name = _NAME.match(self.src, start)
        if name is not None:
            return "name", name.group(), start, name.end()
        pair = self.src[start : start + 2]
        if pair == "</":
            self.fail("E_SYNTAX", "</ inside an expression", "Close the expression with } before the closing tag.", start)
        if pair in ("/*", "//"):
            self.fail("E_SYNTAX", "comments are only allowed alone, as {/* note */}", "Remove the comment.", start)
        punct = _PUNCT.match(self.src, start)
        if punct is None:
            self.fail("E_SYNTAX", "unexpected character in expression", "Remove it.", start)
        return "punct", punct.group(), start, punct.end()

    def unescape(self, body: str, pos: int) -> str:
        def replace(match: re.Match[str]) -> str:
            if match.group(1) not in _ESCAPES:
                self.fail("E_SYNTAX", "unsupported escape", "Only \\\\ \\' \\\" \\n \\t \\r are allowed.", pos)
            return _ESCAPES[match.group(1)]

        return self.check_string(_ESCAPE.sub(replace, body), pos)

    def take(self, text: str) -> bool:
        kind, value, _, end = self.peek()
        if kind == "punct" and value == text:
            self.pos = end
            return True
        return False

    def next_is(self, *texts: str) -> bool:
        kind, value, _, _ = self.peek()
        return kind == "punct" and value in texts

    def expect(self, text: str) -> None:
        if self.take(text):
            return
        kind, value, start, _ = self.peek()
        if kind == "end":
            self.fail("E_SYNTAX", f"missing {text}", f"Add the closing {text}.", start)
        if value == ",":
            self.fail("E_SYNTAX", "comma expressions are not allowed", "Use one expression per {}.", start)
        self.fail("E_SYNTAX", f"expected {text}", "Check the operators and brackets before this point.", start)

    # -- expressions ----------------------------------------------------
    # Each method takes ``level``, the depth its result would have, and returns
    # (node, height). Parentheses count towards height without creating a node.

    def make(self, node: Any, height: int, level: int, pos: int) -> tuple[Any, int]:
        self.check_depth(level + height - 1, pos)
        self.count_node(pos)
        return node, height

    def expression(self, level: int) -> tuple[Any, int]:
        self.check_depth(level, self.pos)
        condition, height = self.binary(level, 1)
        start = self.peek()[2]
        if not self.take("?"):
            return condition, height
        first, first_height = self.expression(level + 1)
        self.expect(":")
        second, second_height = self.expression(level + 1)
        return self.make(
            {"op": "?:", "args": [condition, first, second]},
            1 + max(height, first_height, second_height),
            level,
            start,
        )

    def binary(self, level: int, minimum: int) -> tuple[Any, int]:
        left, height = self.unary(level)
        while True:
            kind, value, start, end = self.peek()
            if (kind == "punct" and value in _FORBIDDEN_OPERATORS) or (
                kind == "name" and value in ("in", "instanceof")
            ):
                if value in ("==", "!="):
                    self.fail("E_FORBIDDEN", f"{value} is not allowed", f"Use {value}= instead.", start)
                self.fail(
                    "E_FORBIDDEN",
                    f"the {value} operator is not allowed",
                    "Only + - * / % === !== < <= > >= && || ! ?: are available.",
                    start,
                )
            precedence = _PRECEDENCE.get(value) if kind == "punct" else None
            if precedence is None or precedence < minimum:
                return left, height
            self.pos = end
            right, right_height = self.binary(level + 1, precedence + 1)
            left, height = self.make(
                {"op": value, "args": [left, right]}, 1 + max(height, right_height), level, start
            )

    def unary(self, level: int) -> tuple[Any, int]:
        prefixes: list[tuple[str, int]] = []
        while self.next_is("!", "-"):
            _, value, start, end = self.peek()
            prefixes.append((value, start))
            if len(prefixes) > LIMITS["depth"]:
                self.check_depth(len(prefixes), start)
            self.pos = end
        node, height = self.primary(level)
        for value, start in reversed(prefixes):
            if value == "-" and type(node) in (int, float):
                node = -node if node else 0
                continue
            operator = "!" if value == "!" else "neg"
            node, height = self.make({"op": operator, "args": [node]}, height + 1, level, start)
        return node, height

    def primary(self, level: int) -> tuple[Any, int]:
        kind, value, start, end = self.peek()
        self.check_depth(level, start)
        if kind == "number":
            self.pos = end
            number: float | int = float(value)
            if not math.isfinite(number):
                self.fail("E_LIMIT", "number literal is too large", "Use a smaller number.", start)
            if value.isdigit() and number <= _SAFE_INTEGER:
                number = int(value)
            result = self.make(number, 1, level, start)
        elif kind == "string":
            self.pos = end
            result = self.make(value, 1, level, start)
        elif kind == "name":
            self.pos = end
            result = self.named(value, level, start)
        elif value == "(" and kind == "punct":
            if _ARROW_HEAD.match(self.src, start):
                self.fail("E_FORBIDDEN", "functions are not allowed", "Use map, filter, sortBy, count or sum.", start)
            self.pos = end
            node, height = self.expression(level + 1)
            self.expect(")")
            self.check_depth(level + height, start)
            result = node, height + 1
        elif value == "[" and kind == "punct":
            self.pos = end
            result = self.array(level, start)
        elif value == "{" and kind == "punct":
            self.pos = end
            result = self.object(level, start)
        else:
            self.bad_operand(kind, value, start)
        self.no_postfix()
        return result

    def bad_operand(self, kind: str, value: str, start: int) -> NoReturn:
        if kind == "end":
            self.fail("E_SYNTAX", "the expression is not finished", "Complete it and add }.", start)
        if value == "<":
            self.fail("E_FORBIDDEN", "elements cannot appear inside an expression", "Use when={condition} on the element.", start)
        if value in ("/", "/="):
            self.fail("E_FORBIDDEN", "regular expressions are not allowed", 'Use filter(list, "field", "contains", "text").', start)
        if value == "...":
            self.fail("E_FORBIDDEN", "spread is not allowed", "List the values explicitly.", start)
        if value in ("+", "++", "--", "~"):
            self.fail("E_FORBIDDEN", f"unary {value} is not allowed", "Only ! and - are available.", start)
        self.fail("E_SYNTAX", f"unexpected {value}", "A value is expected here.", start)

    def no_postfix(self) -> None:
        kind, value, start, _ = self.peek()
        if kind != "punct":
            return
        if value == "(":
            self.fail("E_FORBIDDEN", "calls are not allowed", "Only map, filter, sortBy, count, sum and round can be called.", start)
        if value == "[":
            self.fail("E_FORBIDDEN", "[index] access is not allowed", "Use a dotted path, or map/filter over the list.", start)
        if value == ".":
            self.fail("E_FORBIDDEN", "property access on a value is not allowed", "Only data.x and draft.x paths can be read.", start)

    def named(self, name: str, level: int, start: int) -> tuple[Any, int]:
        if name in _FORBIDDEN_WORDS:
            self.fail("E_FORBIDDEN", f"{name} is not allowed", "Only data, draft, literals and the built-in functions exist.", start)
        if name in ("true", "false", "null"):
            return self.make({"true": True, "false": False, "null": None}[name], 1, level, start)
        self.check_name(name, start)
        if name in ("data", "draft"):
            return self.path(name, level, start)
        if self.next_is("=>"):
            self.fail("E_FORBIDDEN", "functions are not allowed", "Use map, filter, sortBy, count or sum.", start)
        if self.next_is("("):
            if name in _BUILTINS:
                return self.call(name, level, start)
            self.fail("E_FORBIDDEN", f"{_short(name)}() is not allowed", "Only map, filter, sortBy, count, sum and round can be called.", start)
        if self.next_is("["):
            self.no_postfix()
        self.fail("E_NAME", f"{_short(name)} is not defined", "Read values as data.x or draft.x.", start)

    def path(self, root: str, level: int, start: int) -> tuple[Any, int]:
        segments: list[str] = []
        while self.take("."):
            kind, value, segment_start, end = self.peek()
            if kind != "name" or not _SEGMENT.fullmatch(value):
                self.fail("E_SYNTAX", "expected a property name after .", "Write data.name.", segment_start)
            self.check_name(value, segment_start)
            if len(value) > _NAME_CHARS:
                self.fail("E_LIMIT", "property name is longer than 64 characters", "Shorten the key.", segment_start)
            segments.append(value)
            if len(segments) > LIMITS["path_segments"]:
                self.fail("E_LIMIT", "path is longer than 8 segments", "Flatten data.", segment_start)
            self.pos = end
        if not segments:
            if self.next_is("[", "(", "?."):
                self.fail("E_FORBIDDEN", f"{root} can only be read with a dotted path", f"Write {root}.name.")
            self.fail("E_NAME", f"bare {root} cannot be used", f"Name a field: {root}.name.", start)
        if root == "draft":
            self.draft_refs.append((segments[0], start))
        return self.make({"op": "get", "root": root, "path": segments}, 1, level, start)

    def array(self, level: int, start: int) -> tuple[Any, int]:
        items: list[Any] = []
        tallest = 0
        while not self.next_is("]"):
            item, height = self.expression(level + 1)
            items.append(item)
            if len(items) > _LITERAL_ITEMS:
                self.fail("E_LIMIT", "array literal has more than 50 items", "Move the list into data.", start)
            tallest = max(tallest, height)
            if not self.take(","):
                break
        self.expect("]")
        return self.make({"op": "array", "items": items}, 1 + tallest, level, start)

    def object(self, level: int, start: int) -> tuple[Any, int]:
        entries: list[list[Any]] = []
        keys: set[str] = set()
        tallest = 0
        while not self.next_is("}"):
            kind, key, key_start, end = self.peek()
            if key == "..." and kind == "punct":
                self.fail("E_FORBIDDEN", "spread is not allowed", "List the keys explicitly.", key_start)
            if key == "[" and kind == "punct":
                self.fail("E_FORBIDDEN", "computed keys are not allowed", "Write the key name directly.", key_start)
            if kind == "number":
                self.fail("E_NAME", "integer-like keys are not allowed", "Use a name that starts with a letter.", key_start)
            if kind not in ("name", "string"):
                self.fail("E_SYNTAX", "expected an object key", "Write {key: value}.", key_start)
            self.check_name(key, key_start)
            if kind == "string" and _INTEGER_KEY.fullmatch(key):
                self.fail("E_NAME", "integer-like keys are not allowed", "Use a name that starts with a letter.", key_start)
            if len(key) > _NAME_CHARS:
                self.fail("E_LIMIT", "object key is longer than 64 characters", "Shorten the key.", key_start)
            # Compared after unescaping, so "a" and a are the same key.
            if key in keys:
                self.fail("E_SYNTAX", "object key is written twice", "Keep one of them.", key_start)
            keys.add(key)
            self.pos = end
            if self.next_is("("):
                self.fail("E_FORBIDDEN", "methods are not allowed", "Write {key: value}.")
            self.expect(":")
            value, height = self.expression(level + 1)
            entries.append([key, value])
            if len(entries) > _LITERAL_ITEMS:
                self.fail("E_LIMIT", "object literal has more than 50 keys", "Move it into data.", start)
            tallest = max(tallest, height)
            if not self.take(","):
                break
        self.expect("}")
        return self.make({"op": "object", "entries": entries}, 1 + tallest, level, start)

    def call(self, name: str, level: int, start: int) -> tuple[Any, int]:
        self.expect("(")
        arguments: list[tuple[Any, int, int, int]] = []
        while not self.next_is(")"):
            position = self.peek()[2]
            before = self.nodes
            node, height = self.expression(level + 1)
            arguments.append((node, height, position, self.nodes - before))
            if len(arguments) > 4:
                break
            if not self.take(","):
                break
        if len(arguments) not in _BUILTINS[name]:
            counts = " or ".join(map(str, _BUILTINS[name]))
            self.fail("E_SYNTAX", f"{name} takes {counts} arguments", _USAGE[name], start)
        self.expect(")")

        def literal(index: int) -> Any:
            # Literal arguments become plain fields of the node, not child nodes.
            node, _, position, counted = arguments[index]
            if isinstance(node, dict):
                self.fail("E_SYNTAX", f"{name} argument {index + 1} must be a literal", _USAGE[name], position)
            self.nodes -= counted
            return node

        def field() -> str:
            position = arguments[1][2]
            value = literal(1)
            if isinstance(value, str):
                self.check_name(value, position)
                if len(value) <= _NAME_CHARS and _SEGMENT.fullmatch(value):
                    return value
            self.fail("E_SYNTAX", f"{name} needs a field name string", _USAGE[name], position)

        operands = [arguments[0]]
        node: dict[str, Any] = {"op": name, "args": [arguments[0][0]]}
        if name == "map":
            node["field"] = field()
        elif name == "filter":
            node["field"] = field()
            comparator = literal(2)
            if not isinstance(comparator, str) or comparator not in _COMPARATORS:
                self.fail("E_SYNTAX", "unknown filter comparison", _USAGE[name], arguments[2][2])
            node["cmp"] = comparator
            node["args"].append(arguments[3][0])
            operands.append(arguments[3])
        elif name == "sortBy":
            node["field"] = field()
            direction = literal(2) if len(arguments) == 3 else "asc"
            if direction not in ("asc", "desc"):
                self.fail("E_SYNTAX", "unknown sort direction", _USAGE[name], arguments[2][2])
            node["dir"] = direction
        elif name == "round":
            digits = literal(1)
            if type(digits) not in (int, float) or digits != int(digits) or not 0 <= digits <= 6:
                self.fail("E_SYNTAX", "round digits must be 0 to 6", _USAGE[name], arguments[1][2])
            node["digits"] = int(digits)
        return self.make(node, 1 + max(height for _, height, _, _ in operands), level, start)


_USAGE = {
    "map": 'Write map(list, "field").',
    "filter": 'Write filter(list, "field", ">=", value); comparisons: === !== < <= > >= contains.',
    "sortBy": 'Write sortBy(list, "field", "asc" or "desc").',
    "count": "Write count(list).",
    "sum": "Write sum(list).",
    "round": "Write round(number, digits) with digits 0 to 6.",
}


def _jsx_text(raw: str) -> str:
    """JSX text rules: trim indentation and blank lines, join the rest with a space."""
    lines = _LINE_BREAK.split(raw)
    kept = []
    for index, line in enumerate(lines):
        line = line.replace("\t", " ")
        if index:
            line = line.lstrip(" ")
        if index < len(lines) - 1:
            line = line.rstrip(" ")
        if line:
            kept.append(line)
    return _ENTITY.sub(lambda m: _ENTITIES[m.group(1)], " ".join(kept))


def _position(text: str, pos: int) -> tuple[int, int]:
    """1-based line and column of ``pos``; CR, LF and CRLF each end one line."""
    line, begin = 1, 0
    for match in _LINE_BREAK.finditer(text, 0, pos):
        line, begin = line + 1, match.end()
    return line, pos - begin + 1


def compile_answer_ui(
    source: str,
    data: Any = None,
    *,
    fallback_text: str = "",
    clock: Callable[[], float] = time.perf_counter,
) -> CompileResult:
    """Compile ``source`` against ``data``. No input and no defect in here raises."""
    try:
        return _compile(source, data, fallback_text, clock)
    except Exception as error:  # fail closed: the caller still gets the text fallback
        return _internal_failure(source, fallback_text, type(error).__name__)


def _internal_failure(source: Any, fallback_text: str, kind: str) -> CompileResult:
    # Only the exception type is reported: its message or traceback could quote the source.
    encoded = str.encode(source, "utf-8", "surrogatepass") if isinstance(source, str) else b""
    error = {
        "code": "E_INTERNAL",
        "line": 1,
        "column": 1,
        "message": f"internal compiler error ({kind})",
        "hint": "Do not rewrite the source; answer in plain text instead.",
    }
    return CompileResult(
        ir=None,
        data=None,
        error=error,
        fallback_text=fallback_text,
        source_sha256=hashlib.sha256(encoded).hexdigest(),
        compiler_version=COMPILER_VERSION,
        summary={"source_bytes": len(encoded), "error_code": "E_INTERNAL", "internal_error": kind[:64], "ok": False},
    )


def _compile(source: str, data: Any, fallback_text: str, clock: Callable[[], float]) -> CompileResult:
    started = clock()
    deadline = started + LIMITS["compile_timeout_ms"] / 1000

    def check_time(pos: int) -> None:
        if clock() > deadline:
            raise _Failure("E_LIMIT", pos, "compilation exceeded 250 ms", "Send a smaller view and less data.")

    text = source if isinstance(source, str) else ""
    encoded = text.encode("utf-8", "surrogatepass")
    summary: dict[str, Any] = {"source_bytes": len(encoded)}
    ir: dict[str, Any] | None = None
    copied: dict[str, Any] | None = None
    error: dict[str, Any] | None = None
    try:
        # Order fixed by the contract: data, then source size, then the source.
        checker = _DataChecker(check_time)
        data = {} if data is None else data
        if type(data) is not dict:
            checker.fail("data", "must be an object", "Pass data as a JSON object.")
        copied = checker.value(data, 1, "data")
        summary["data_bytes"] = checker.size
        if not isinstance(source, str):
            raise _Failure("E_SYNTAX", 0, "source must be a string", "Pass the JSX as text.")
        if len(encoded) > LIMITS["source_bytes"]:
            raise _Failure("E_LIMIT", 0, "source exceeds 32 KiB", "Shorten the view and move values into data.")
        if _utf8_length(text) is None:
            raise _Failure("E_SYNTAX", 0, "source is not valid Unicode", "Remove unpaired surrogate characters.")
        parser = _Parser(text, check_time)
        root = parser.document()
        ir = {"schema": SCHEMA_VERSION, "drafts": parser.drafts, "root": root}
        ir_bytes = len(json.dumps(ir, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8"))
        if ir_bytes > LIMITS["ir_bytes"]:
            raise _Failure("E_LIMIT", 0, "compiled view exceeds 256 KiB", "Show less.")
        check_time(parser.end)
        summary.update(
            nodes=parser.nodes,
            elements=parser.elements,
            depth=parser.max_depth,
            actions=parser.actions,
            drafts=len(parser.drafts),
            ir_bytes=ir_bytes,
        )
    except _Failure as failure:
        line, column = _position(text, failure.pos)
        error = {
            "code": failure.code,
            "line": line,
            "column": column,
            "message": failure.message[:512],
            "hint": failure.hint[:512],
        }
        ir = copied = None
        # The summary is what gets stored, so it carries no source or data text.
        summary.update(error_code=failure.code, line=error["line"], column=error["column"])
    summary["ok"] = error is None
    summary["elapsed_ms"] = round((clock() - started) * 1000, 3)
    return CompileResult(
        ir=ir,
        data=copied,
        error=error,
        fallback_text=fallback_text,
        source_sha256=hashlib.sha256(encoded).hexdigest(),
        compiler_version=COMPILER_VERSION,
        summary=summary,
    )
