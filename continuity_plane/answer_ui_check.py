"""Linear-time check of an ``answer-ui/v1`` IR and its data, for use at run time.

Validating a whole IR against the JSON schema takes exponential time in its depth
(every ``oneOf`` branch descends into the children). This walks the tree once.
It deliberately shares no code with the compiler, so that each can catch the
other, and it reads no files: the schema is not part of the installed package.

    reason = check_answer_ui_ir(ir, data)   # None means acceptable
"""

from __future__ import annotations

import json
import math
import re
from typing import Any, NoReturn

_DEPTH = 24
_NODES = 1000
_ACTION_BUTTONS = 12
_DRAFTS = 32
_STRING_BYTES = 8192
_TREE_BYTES = 262144
_LITERAL_ITEMS = 50
_DATA_ITEMS = 50
_DATA_KEYS = 64
_DATA_DEPTH = 8
_PATH_SEGMENTS = 8
_SAFE_INTEGER = 2**53 - 1

_RESERVED = ("__proto__", "prototype", "constructor")
_SEGMENT = re.compile(r"[A-Za-z_\u4e00-\u9fff][A-Za-z0-9_\u4e00-\u9fff]{0,63}")
_DRAFT_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,31}")
_INTEGER_KEY = re.compile(r"0|[1-9][0-9]*")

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
    "ActionButton": ("action",),
}
_REQUIRED = {
    "OptionCompare": ("options",),
    "Table": ("rows",),
    "Chart": ("rows",),
    "Slider": ("bind",),
    "Choice": ("bind", "options"),
    "Input": ("bind",),
    "Progress": ("value",),
    "ActionButton": ("action",),
}
_TASK_FIELDS = ("title", "objective", "body", "next_action", "exit_criteria", "priority")
# action -> (fields it needs, fields it may also take)
_ACTIONS = {
    "answer_owner_question": (("question", "answer"), ()),
    "update_task_card": (("task",), _TASK_FIELDS),
    "start_round": ((), ("note",)),
}
_ENUMS = {
    ("Stack", "direction"): ("column", "row"),
    ("Text", "variant"): ("title", "body", "note"),
    ("Badge", "tone"): ("neutral", "good", "warn", "bad"),
    ("Chart", "type"): ("bar", "line"),
    ("Input", "type"): ("text", "number", "textarea"),
}
# operator -> (number of args, other fields)
_OPERATORS = {
    "!": (1, ()),
    "neg": (1, ()),
    **{name: (2, ()) for name in ("+", "-", "*", "/", "%", "===", "!==", "<", "<=", ">", ">=", "&&", "||")},
    "?:": (3, ()),
    "map": (1, ("field",)),
    "filter": (2, ("field", "cmp")),
    "sortBy": (1, ("field", "dir")),
    "count": (1, ()),
    "sum": (1, ()),
    "round": (1, ("digits",)),
}
_COMPARATORS = ("===", "!==", "<", "<=", ">", ">=", "contains")
_ABSENT = object()


class _Invalid(Exception):
    pass


def check_answer_ui_ir(ir: Any, data: Any = _ABSENT) -> str | None:
    """Return None if ``ir`` (and ``data``, when given) are acceptable, else why not.

    Never raises. The reason names a location and may quote a key, never a value.
    """
    try:
        _Tree().document(ir)
        if data is not _ABSENT:
            _Data().document(data)
    except _Invalid as invalid:
        return str(invalid)
    except Exception as error:  # fail closed
        return f"check failed ({type(error).__name__})"
    return None


def _label(key: Any) -> str:
    return str(key)[:40].encode("utf-8", "backslashreplace").decode("utf-8")


def _fail(where: str, reason: str) -> NoReturn:
    raise _Invalid(f"{where[-160:]}: {reason}")


def _string(value: Any, where: str) -> int:
    if type(value) is not str:
        _fail(where, "not a string")
    if len(value) <= _STRING_BYTES:
        try:
            length = len(value.encode("utf-8"))
        except UnicodeEncodeError:
            _fail(where, "not valid Unicode")
        if length <= _STRING_BYTES:
            return length
    _fail(where, "string exceeds 8 KiB")


def _fields(value: Any, where: str, required: tuple, optional: tuple = ()) -> None:
    if type(value) is not dict:
        _fail(where, "not an object")
    for key in value:
        if key not in required and key not in optional:
            _fail(f"{where}.{_label(key)}", "unknown field")
    for key in required:
        if key not in value:
            _fail(f"{where}.{key}", "missing field")


def _serialised(value: Any, where: str) -> None:
    text = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    if len(text.encode("utf-8")) > _TREE_BYTES:
        _fail(where, "exceeds 256 KiB")


def _field_name(value: Any, where: str) -> None:
    if type(value) is not str or not _SEGMENT.fullmatch(value) or value in _RESERVED:
        _fail(where, "not a field name")


class _Tree:
    def __init__(self) -> None:
        self.nodes = 0
        self.actions = 0
        self.drafts: dict = {}
        self.bound: set[str] = set()
        self.reads: set[str] = set()

    def document(self, ir: Any) -> None:
        _fields(ir, "ir", ("schema", "drafts", "root"))
        if ir["schema"] != "answer-ui/v1":
            _fail("ir.schema", "unknown schema")
        drafts = ir["drafts"]
        if type(drafts) is not dict or len(drafts) > _DRAFTS:
            _fail("ir.drafts", "not an object of at most 32 drafts")
        for name, spec in drafts.items():
            where = f"ir.drafts.{_label(name)}"
            if type(name) is not str or not _DRAFT_NAME.fullmatch(name) or name in _RESERVED:
                _fail(where, "invalid draft name")
            _fields(spec, where, ("type", "input"))
            if spec["type"] not in ("number", "string") or spec["input"] not in ("Slider", "Choice", "Input"):
                _fail(where, "invalid draft declaration")
        self.drafts = drafts
        self.element(ir["root"], "ir.root", 1)
        for name in drafts:
            if name not in self.bound:
                _fail(f"ir.drafts.{name}", "no input binds it")
        for name in self.reads:
            if name not in drafts:
                _fail(f"draft.{_label(name)}", "not declared")
        _serialised(ir, "ir")

    def count(self, where: str) -> None:
        self.nodes += 1
        if self.nodes > _NODES:
            _fail(where, "more than 1000 nodes")

    def element(self, node: Any, where: str, depth: int) -> None:
        self.count(where)
        if depth > _DEPTH:
            _fail(where, "deeper than 24 levels")
        _fields(node, where, ("type", "props", "children"))
        kind, props, children = node["type"], node["props"], node["children"]
        if type(kind) is not str or kind not in _PROPS:
            _fail(f"{where}.type", "unknown component")

        allowed, required = _PROPS[kind], _REQUIRED.get(kind, ())
        action = None
        if kind == "ActionButton":
            action = props.get("action") if type(props) is dict else None
            if type(action) is not str or action not in _ACTIONS:
                _fail(f"{where}.props.action", "unknown action")
            needed, extra = _ACTIONS[action]
            required = ("action", *needed)
            allowed = ("action", *needed, *extra)
        _fields(props, f"{where}.props", required, (*allowed, "when"))

        uses_draft: set[str] = set()
        for name, value in props.items():
            spot = f"{where}.props.{name}"
            if name == "action":
                continue
            if (kind, name) in _ENUMS:
                if type(value) is not str or value not in _ENUMS[kind, name]:
                    _fail(spot, "not one of the allowed values")
            elif name == "bind":
                if type(value) is not str or not _DRAFT_NAME.fullmatch(value) or value in _RESERVED:
                    _fail(spot, "invalid draft name")
            elif name == "maxLength":
                if type(value) is not int or not 1 <= value <= 4096:
                    _fail(spot, "not an integer from 1 to 4096")
            elif name == "columns":
                self.columns(value, spot)
            elif name == "x":
                _field_name(value, spot)
            elif name == "y":
                if type(value) is list:
                    if not 1 <= len(value) <= 4:
                        _fail(spot, "not 1 to 4 field names")
                    for item in value:
                        _field_name(item, spot)
                else:
                    _field_name(value, spot)
            elif self.expression(value, spot, depth + 1):
                uses_draft.add(name)

        if kind in ("Slider", "Choice", "Input"):
            self.input(kind, props, uses_draft, where)
        if action:
            self.button(action, props, uses_draft, where)

        if type(children) is not list:
            _fail(f"{where}.children", "not a list")
        layout = kind in ("Card", "Stack")
        textual = kind in ("Text", "Badge", "ActionButton")
        cap = 256 if layout else 64 if textual else 0
        if len(children) > cap:
            _fail(f"{where}.children", f"more than {cap} children")
        for index, child in enumerate(children):
            spot = f"{where}.children[{index}]"
            if type(child) is str:  # a text run, or an expression that is a string
                self.count(spot)
                _string(child, spot)
            elif type(child) is dict and "op" not in child:
                if not layout:
                    _fail(spot, "an element is not allowed here")
                self.element(child, spot, depth + 1)
            else:
                self.expression(child, spot, depth + 1)

    def columns(self, value: Any, where: str) -> None:
        if type(value) is not list or not 1 <= len(value) <= 12:
            _fail(where, "not 1 to 12 columns")
        for item in value:
            if type(item) is dict:
                _fields(item, where, ("key", "label"))
                _field_name(item["key"], f"{where}.key")
                _string(item["label"], f"{where}.label")
                if len(item["label"]) > 256:
                    _fail(f"{where}.label", "longer than 256 characters")
            else:
                _field_name(item, where)

    def input(self, kind: str, props: dict, uses_draft: set[str], where: str) -> None:
        for name in ("min", "max", "step", "value", "options"):
            if name in uses_draft:
                _fail(f"{where}.props.{name}", "an input constraint reads draft")
        bind = props["bind"]
        if bind in self.bound:
            _fail(f"{where}.props.bind", "bound twice")
        self.bound.add(bind)
        numeric = kind == "Slider" or (kind == "Input" and props.get("type") == "number")
        if self.drafts.get(bind) != {"type": "number" if numeric else "string", "input": kind}:
            _fail(f"{where}.props.bind", "does not match its draft declaration")
        value = props.get("value")
        if kind == "Input" and not numeric and type(value) is str and len(value) > props.get("maxLength", 500):
            _fail(f"{where}.props.value", "longer than maxLength")

    def button(self, action: str, props: dict, uses_draft: set[str], where: str) -> None:
        if action == "update_task_card" and not any(name in props for name in _TASK_FIELDS):
            _fail(f"{where}.props", "changes nothing")
        target = {"answer_owner_question": "question", "update_task_card": "task"}.get(action)
        if target in uses_draft:
            _fail(f"{where}.props.{target}", "the target reads draft")
        self.actions += 1
        if self.actions > _ACTION_BUTTONS:
            _fail(where, "more than 12 action buttons")

    def expression(self, node: Any, where: str, depth: int) -> bool:
        """Check one expression and say whether it reads any draft."""
        self.count(where)
        if depth > _DEPTH:
            _fail(where, "deeper than 24 levels")
        kind = type(node)
        if node is None or kind is bool:
            return False
        if kind is str:
            _string(node, where)
            return False
        if kind is int or kind is float:
            if kind is float and not math.isfinite(node) or kind is int and not -_SAFE_INTEGER <= node <= _SAFE_INTEGER:
                _fail(where, "number out of range")
            return False
        if kind is not dict or type(node.get("op")) is not str:
            _fail(where, "not an expression")
        operator = node["op"]
        if operator == "get":
            return self.get(node, where)
        if operator == "array":
            _fields(node, where, ("op", "items"))
            return self.operands(node["items"], None, f"{where}.items", depth)
        if operator == "object":
            return self.entries(node, where, depth)
        if operator not in _OPERATORS:
            _fail(f"{where}.op", "unknown operator")
        arity, extra = _OPERATORS[operator]
        _fields(node, where, ("op", "args", *extra))
        if "field" in extra:
            _field_name(node["field"], f"{where}.field")
        if "cmp" in extra and node["cmp"] not in _COMPARATORS:
            _fail(f"{where}.cmp", "unknown comparison")
        if "dir" in extra and node["dir"] not in ("asc", "desc"):
            _fail(f"{where}.dir", "unknown direction")
        if "digits" in extra and (type(node["digits"]) is not int or not 0 <= node["digits"] <= 6):
            _fail(f"{where}.digits", "not 0 to 6")
        return self.operands(node["args"], arity, f"{where}.args", depth)

    def operands(self, items: Any, arity: int | None, where: str, depth: int) -> bool:
        if type(items) is not list or (len(items) != arity if arity else len(items) > _LITERAL_ITEMS):
            _fail(where, "wrong number of items")
        # A list, not a generator: every operand must be checked.
        return any([self.expression(item, f"{where}[{i}]", depth + 1) for i, item in enumerate(items)])

    def get(self, node: dict, where: str) -> bool:
        _fields(node, where, ("op", "root", "path"))
        if node["root"] not in ("data", "draft"):
            _fail(f"{where}.root", "not data or draft")
        path = node["path"]
        if type(path) is not list or not 1 <= len(path) <= _PATH_SEGMENTS:
            _fail(f"{where}.path", "not 1 to 8 segments")
        for segment in path:
            _field_name(segment, f"{where}.path")
        if node["root"] == "data":
            return False
        self.reads.add(path[0])
        return True

    def entries(self, node: dict, where: str, depth: int) -> bool:
        _fields(node, where, ("op", "entries"))
        entries = node["entries"]
        if type(entries) is not list or len(entries) > _LITERAL_ITEMS:
            _fail(f"{where}.entries", "not a list of at most 50 entries")
        keys: set[str] = set()
        found = False
        for entry in entries:
            if type(entry) is not list or len(entry) != 2:
                _fail(f"{where}.entries", "an entry is not a [key, value] pair")
            key, value = entry
            spot = f"{where}.entries.{_label(key)}"
            _string(key, spot)
            if len(key) > 64 or key in _RESERVED or _INTEGER_KEY.fullmatch(key):
                _fail(spot, "key is not allowed")
            if key in keys:
                _fail(spot, "key is written twice")
            keys.add(key)
            found = self.expression(value, spot, depth + 1) or found
        return found


class _Data:
    def __init__(self) -> None:
        self.size = 0

    def document(self, data: Any) -> None:
        if type(data) is not dict:
            _fail("data", "not an object")
        self.value(data, "data", 1)
        _serialised(data, "data")

    def add(self, amount: int) -> None:
        # A lower bound of the serialised size, so shared objects cannot blow up the walk.
        self.size += amount
        if self.size > _TREE_BYTES:
            _fail("data", "exceeds 256 KiB")

    def value(self, value: Any, where: str, depth: int) -> None:
        self.add(1)
        kind = type(value)
        if value is None or kind is bool:
            return
        if kind is str:
            self.add(_string(value, where))
            return
        if kind is int or kind is float:
            if kind is float and not math.isfinite(value) or kind is int and not -_SAFE_INTEGER <= value <= _SAFE_INTEGER:
                _fail(where, "number out of range")
            return
        if kind is not dict and kind is not list:
            _fail(where, "not a JSON value")
        if depth > _DATA_DEPTH:
            _fail(where, "nested deeper than 8 levels")
        if kind is list:
            if len(value) > _DATA_ITEMS:
                _fail(where, "more than 50 items")
            for index, item in enumerate(value):
                self.value(item, f"{where}[{index}]", depth + 1)
            return
        if len(value) > _DATA_KEYS:
            _fail(where, "more than 64 keys")
        for key, item in value.items():
            spot = f"{where}.{_label(key)}"
            self.add(_string(key, spot))
            if len(key) > 64 or key in _RESERVED or _INTEGER_KEY.fullmatch(key):
                _fail(spot, "key is not allowed")
            self.value(item, spot, depth + 1)
