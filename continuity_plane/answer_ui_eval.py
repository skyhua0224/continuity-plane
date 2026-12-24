"""Server-side evaluation of ``answer-ui/v1`` IR, for checking and running a click.

It follows docs/plans/answer-ui.md ("表达式与数值语义", "draft 与状态保留") and
must give the same results as web-console/src/answer-ui/interpreter.ts and
model.ts; tests run both against tests/fixtures/answer_ui/expressions.json.
The IR has already passed ``check_answer_ui_ir``.
"""

from __future__ import annotations

import math
from collections.abc import Iterator
from decimal import Decimal
from typing import Any

_INSTRUCTIONS = 50_000
_DEPTH = 24
_STRING_BYTES = 8192
_INPUTS = ("Slider", "Choice", "Input")


class EvalError(ValueError):
    """The view is outside the evaluation limits."""


def is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def display(value: Any) -> str:
    """Text shown for a value; numbers follow ECMAScript Number::toString."""
    if value is None or isinstance(value, (bool, dict)):
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return ", ".join(text for text in map(display, value) if text)
    if value == 0:
        return "0"
    sign, digit_tuple, exponent = Decimal(repr(float(value))).as_tuple()
    digits = "".join(map(str, digit_tuple)).rstrip("0")
    point = len(digit_tuple) + exponent
    size = len(digits)
    if size <= point <= 21:
        text = digits + "0" * (point - size)
    elif 0 < point <= 21:
        text = f"{digits[:point]}.{digits[point:]}"
    elif -6 < point <= 0:
        text = "0." + "0" * -point + digits
    else:
        mantissa = digits[0] + (f".{digits[1:]}" if size > 1 else "")
        text = f"{mantissa}e{point - 1:+d}"
    return f"-{text}" if sign else text


def truthy(value: Any) -> bool:
    if value is None or value is False or value == "":
        return False
    return not (is_number(value) and value == 0)


def utf8_length(text: str) -> int | None:
    try:
        return len(text.encode("utf-8"))
    except UnicodeEncodeError:
        return None


def _finite(value: float) -> float | None:
    if not math.isfinite(value):
        return None
    return value or 0


def _field(value: Any, name: str) -> Any:
    return value.get(name) if isinstance(value, dict) else None


def _strict_equal(left: Any, right: Any) -> bool:
    if isinstance(left, (list, dict)) or isinstance(right, (list, dict)):
        return False
    if is_number(left) and is_number(right):
        return left == right
    return type(left) is type(right) and left == right


def _compare(op: str, left: Any, right: Any) -> bool:
    if op == "===":
        return _strict_equal(left, right)
    if op == "!==":
        return not _strict_equal(left, right)
    if op == "contains":
        if isinstance(left, str):
            return isinstance(right, str) and right in left
        return isinstance(left, list) and any(_strict_equal(item, right) for item in left)
    # Python compares strings by code point, which is what the contract asks for.
    if not (is_number(left) and is_number(right)) and not (isinstance(left, str) and isinstance(right, str)):
        return False
    if op == "<":
        return left < right
    if op == "<=":
        return left <= right
    if op == ">":
        return left > right
    return left >= right


def _arithmetic(op: str, left: Any, right: Any) -> Any:
    if op == "+" and (isinstance(left, str) or isinstance(right, str)):
        if not all(isinstance(item, str) or is_number(item) for item in (left, right)):
            return None
        text = display(left) + display(right)
        length = utf8_length(text)
        return text if length is not None and length <= _STRING_BYTES else None
    if not (is_number(left) and is_number(right)):
        return None
    left, right = float(left), float(right)
    if op in ("/", "%") and right == 0:
        return None
    if op == "+":
        return _finite(left + right)
    if op == "-":
        return _finite(left - right)
    if op == "*":
        return _finite(left * right)
    return _finite(left / right if op == "/" else math.fmod(left, right))


def _sorted(items: list, name: str, descending: bool) -> list:
    numbers, strings, rest = [], [], []
    for item in items:
        value = _field(item, name)
        (numbers if is_number(value) else strings if isinstance(value, str) else rest).append(item)
    # sorted() keeps the original order of ties, also with reverse=True.
    return [
        item
        for group in (numbers, strings)
        for item in sorted(group, key=lambda row: _field(row, name), reverse=descending)
    ] + rest


class Evaluator:
    """One evaluation budget over one set of data and drafts."""

    def __init__(self, data: dict, draft: dict | None = None) -> None:
        self.data = data
        self.draft = draft if draft is not None else {}
        self.left = _INSTRUCTIONS

    def spend(self, amount: int) -> None:
        self.left -= amount
        if self.left < 0:
            raise EvalError("instruction limit")

    def __call__(self, node: Any, depth: int = 1) -> Any:
        if depth > _DEPTH:
            raise EvalError("depth limit")
        self.spend(1)
        if not isinstance(node, dict):
            return node

        def run(child: Any) -> Any:
            return self(child, depth + 1)

        op = node["op"]
        if op == "get":
            value: Any = self.data if node["root"] == "data" else self.draft
            for segment in node["path"]:
                value = _field(value, segment)
            return value
        if op == "array":
            return [run(item) for item in node["items"]]
        if op == "object":
            return {key: run(value) for key, value in node["entries"]}
        args = node["args"]
        first = run(args[0])
        if op == "&&":
            return run(args[1]) if truthy(first) else first
        if op == "||":
            return first if truthy(first) else run(args[1])
        if op == "?:":
            return run(args[1 if truthy(first) else 2])
        if op == "!":
            return not truthy(first)
        if op == "neg":
            return _finite(-first) if is_number(first) else None
        if op == "round":
            if not is_number(first):
                return None
            scale = float(10 ** node["digits"])
            scaled = abs(float(first)) * scale + 0.5
            if not math.isfinite(scaled):
                return None
            return _finite(math.copysign(math.floor(scaled) / scale, first))
        if op in ("map", "filter", "sortBy", "count", "sum"):
            items = first if isinstance(first, list) else []
            wanted = run(args[1]) if op == "filter" else None
            self.spend(len(items))
            if op == "count":
                return len(items)
            if op == "sum":
                total: float | None = 0
                for item in filter(is_number, items):
                    total = None if total is None else _finite(total + float(item))
                return total
            if op == "map":
                return [_field(item, node["field"]) for item in items]
            if op == "sortBy":
                return _sorted(items, node["field"], node["dir"] == "desc")
            return [item for item in items if _compare(node["cmp"], _field(item, node["field"]), wanted)]
        second = run(args[1])
        if op in ("+", "-", "*", "/", "%"):
            return _arithmetic(op, first, second)
        return _compare(op, first, second)


def elements(ir: dict) -> Iterator[tuple[dict, tuple[dict, ...]]]:
    """Every element in source order, with its ancestors. Expressions have ``op``."""

    def visit(node: dict, above: tuple[dict, ...]) -> Iterator[tuple[dict, tuple[dict, ...]]]:
        yield node, above
        for child in node["children"]:
            if isinstance(child, dict) and "op" not in child:
                yield from visit(child, (*above, node))

    yield from visit(ir["root"], ())


def buttons(ir: dict) -> list[tuple[dict, tuple[dict, ...]]]:
    """Action buttons numbered in source order, hidden ones included."""
    return [(node, above) for node, above in elements(ir) if node["type"] == "ActionButton"]


def _number_or(value: Any, fallback: float) -> float:
    return value if is_number(value) else fallback


class _Input:
    """The initial value of one input and the values the owner may send for it."""

    def __init__(self, node: dict, data: dict) -> None:
        props = node["props"]
        self.kind = node["type"]
        run = Evaluator(data)

        def read(name: str) -> Any:
            return run(props[name]) if name in props else None

        if self.kind == "Slider":
            self.minimum = _number_or(read("min"), 0)
            self.maximum = max(self.minimum, _number_or(read("max"), 100))
            self.initial = min(self.maximum, max(self.minimum, _number_or(read("value"), self.minimum)))
        elif self.kind == "Choice":
            items = read("options")
            values: list[str] = []
            for item in items if isinstance(items, list) else []:
                value = item if isinstance(item, str) else _field(item, "value")
                if isinstance(value, str) and value not in values:
                    values.append(value)
            self.values = values
            wanted = read("value")
            text = display(wanted)
            self.initial = text if wanted is not None and text in values else (values[0] if values else None)
        else:
            self.input_type = props.get("type", "text")
            self.limit = min(props.get("maxLength", 500), 4096)
            value = read("value")
            if self.input_type == "number":
                self.initial = value if is_number(value) else None
            else:
                self.initial = display(value)

    def accepts(self, value: Any) -> bool:
        if self.kind == "Choice":
            return value in self.values if isinstance(value, str) else value is None and not self.values
        numeric = self.kind == "Slider" or self.input_type == "number"
        if numeric:
            if value is None:
                return self.kind == "Input"
            if not is_number(value):
                return False
            try:
                if not math.isfinite(value):
                    return False
            except OverflowError:  # an integer outside the double range
                return False
            return self.kind == "Input" or self.minimum <= value <= self.maximum
        if not isinstance(value, str) or len(value) > self.limit:
            return False
        length = utf8_length(value)
        return length is not None and length <= _STRING_BYTES


def drafts(ir: dict, data: dict, submitted: Any) -> dict | None:
    """Initial values overridden by the submitted ones, or None when those are not allowed.

    Text from data that is longer than the field allows also refuses the click:
    the page keeps it uncut and disables the buttons until it is shortened.
    """
    if not isinstance(submitted, dict):
        return None
    inputs = {node["props"]["bind"]: _Input(node, data) for node, _ in elements(ir) if node["type"] in _INPUTS}
    if any(name not in inputs for name in submitted):
        return None
    values = {}
    for name, field in inputs.items():
        value = submitted[name] if name in submitted else field.initial
        if name in submitted or (field.kind == "Input" and isinstance(value, str)):
            if not field.accepts(value):
                return None
        values[name] = value
    return values


def visible(node: dict, above: tuple[dict, ...], run: Evaluator) -> bool:
    """False when the element or one of its ancestors has a false ``when``."""
    return all(truthy(run(item["props"]["when"])) for item in (*above, node) if "when" in item["props"])


__all__ = [
    "EvalError",
    "Evaluator",
    "buttons",
    "display",
    "drafts",
    "elements",
    "is_number",
    "truthy",
    "utf8_length",
    "visible",
]
