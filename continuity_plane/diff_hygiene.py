"""Diff hygiene lint: flag AI-style additions in a change before review.

Only lines added since the merge-base with ``--base`` are analysed (default:
the project's integration ref, else ``main``). Every finding is a warning in
the diagnostics format, so ``continuity check`` can register the command with
``format = "diagnostics"`` and the command exits 0.

Python rules read the AST of the new file and report only nodes whose line was
added. Other source languages get token heuristics for the two rules that need
no grammar (``restating-comment`` and ``magic-number``); the remaining rules
are skipped there because they cannot be decided reliably without parsing.
"""

from __future__ import annotations

import ast
import argparse
import difflib
import io
import json
import keyword
import os
import re
import subprocess
import tokenize
from collections import Counter
from pathlib import Path
from typing import Any, Callable, NamedTuple

from . import verification_gate
from .collaboration_registry import default_data_root, resolve_project
from .diagnostics import counts, diagnostic, format_diagnostic, render_summary

CHECK_PREFIX = "hygiene"

# --- thresholds -------------------------------------------------------------
# restating-comment: share of the comment's content words that must also occur
# in the attached code line. Content words are lower-cased identifier parts
# (snake_case and camelCase are split) without language keywords, English
# function words, ``self``/``cls``, digits and words shorter than two letters.
# The attached line is the code before a trailing comment, else the next line
# with code when no blank line separates it.
COMMENT_OVERLAP = 0.6
COMMENT_MIN_WORDS = 2
# magic-number: |literal| >= 100, or a duration-like count of seconds (a
# minute, an hour, a day, a week, 30 days, a year) that is used inline.
MAGIC_NUMBER = 100
DURATION_LIKE = frozenset({60, 3600, 86400, 604800, 2592000, 31536000})
# near-duplicate: difflib ratio over the two normalised node sequences; smaller
# functions match too easily (every accessor has the same shape). Test files are
# not compared: their functions share the arrange/act/assert shape by design.
DUPLICATE_SIMILARITY = 0.9
DUPLICATE_MIN_NODES = 20
# Larger source files are generated or vendored; they are not read.
MAX_FILE_BYTES = 1_000_000
# Seconds allowed for one Git command of a lint run.
GIT_TIMEOUT_SECONDS = 120

_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)
_IDENTIFIER = re.compile(r"[A-Za-z][A-Za-z0-9]*")
_CAMEL_PARTS = re.compile(r"[A-Z]+(?=[A-Z][a-z])|[A-Z]?[a-z0-9]+|[A-Z]+")
_UPPER_NAME = re.compile(r"^[A-Z][A-Z0-9_]*$")
# Comments for tools, banners and separators: judged on the text without the marker.
_DIRECTIVE = re.compile(
    r"^(?:!|noqa\b|type:\s|pragma:\s|pylint:|ruff:|fmt:|coding[:=]|-\*-|"
    r"sphinx:|nosec\b|mypy:|pyright:|flake8:|isort:|yapf:|bandit:|coverage:|"
    r"region\b|endregion\b|%%|---|===|\*\*\*)"
)
_HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")
_SKIP_PARTS = frozenset({"node_modules", "vendor", ".venv", "venv", "__pycache__", ".git"})
_TEST_NAME = re.compile(
    r"^(?:test_.*|.*_test|.*\.test|.*\.spec|conftest|.*fixture.*)\.[a-z]+$|Tests?\.(?:cs|swift)$"
)
_TEST_DIRS = frozenset({"tests", "test", "__tests__", "testdata", "spec", "fixtures", "fixture"})
_FRAMEWORK_HOOKS = frozenset(
    {
        "setUp",
        "tearDown",
        "setUpClass",
        "tearDownClass",
        "asyncSetUp",
        "asyncTearDown",
        "setUpTestData",
    }
)
# Words that say how a line works rather than what it is about: Python keywords
# (which cover most C-family keywords too), receiver names, English function
# words and the remaining C-family keywords.
_ENGLISH = "the an of to on and is are be this it its as by with at when then so does we you our your"
_C_KEYWORDS = (
    "const let var function fn func pub struct enum interface type void int string bool "
    "public private protected static new this null nil true false async await match impl "
    "use package export default case switch extends implements override virtual abstract "
    "final readonly namespace using internal extern move mut ref out go defer chan select "
    "range map err super base catch finally throw throws"
)
STOPWORDS = (
    set(keyword.kwlist)
    | set(keyword.softkwlist)
    | {"self", "cls"}
    | set(_ENGLISH.split())
    | set(_C_KEYWORDS.split())
)

_C_FAMILY = frozenset(
    {
        ".c",
        ".cc",
        ".cpp",
        ".cxx",
        ".h",
        ".hh",
        ".hpp",
        ".cs",
        ".go",
        ".js",
        ".jsx",
        ".mjs",
        ".cjs",
        ".ts",
        ".tsx",
        ".rs",
    }
)
_C_TOKEN = re.compile(
    r'(?P<text>"(?:\\.|[^"\\\n])*"|\'(?:\\.|[^\'\\\n])*\'|`(?:\\.|[^`\\])*`)'
    r"|(?P<line>//[^\n]*)"
    r"|(?P<block>/\*.*?\*/)",
    re.S,
)
_C_DIRECTIVE = re.compile(
    r"^(?:eslint|prettier|@ts-|ts-ignore|ts-expect-error|ts-nocheck|"
    r"nolint|go:|clang-format|biome|istanbul|v8 ignore|cspell|swiftlint|swift-format|"
    r"MARK:|region|endregion|copyright|license|licensed under|SPDX|-\*-|---|===|\*\*\*)",
    re.I,
)
_C_NUMBER = re.compile(
    r"(?<![\w.])(?P<value>0[xX][0-9a-fA-F_]+|0[bB][01_]+|0[oO][0-7_]+|\d[\d_]*(?:\.\d[\d_]*)?"
    r"(?:[eE][+-]?\d+)?)(?:[uUlLfFmMnDd]+|[iu](?:8|16|32|64|128|size))?(?![\w.])"
)
_C_NAMED = re.compile(
    r"^\s*(?:(?:export|public|private|protected|internal|static|final|pub|readonly|"
    r"unsafe|constexpr|inline|override|virtual|async|extern)\s+)*(const\s+\w+|#define\s+\w+)"
)
_C_ASSIGNED = re.compile(r"^\s*(?:[\w$]+\s+)*(?:[\w$]*\.)*([A-Za-z_$][\w$]*)\s*(?::[^=]*)?=(?!=)")
_C_KEYWORD_DEFAULT = re.compile(r"[\w>\]]\s*=\s*$")
_C_PARAMETER_LIST = re.compile(r"[,)]\s*(?::\s*[^={}]+)?\{?\s*$")
_GIT_ENV_EXCLUDE = frozenset(
    {"GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY", "GIT_COMMON_DIR"}
)

_ADVICE = {
    "restating-comment": (
        "delete the comment, or say what the code cannot (the reason, a constraint, a consequence)",
        "a comment that repeats the code drifts as soon as the code changes",
    ),
    "forwarding-wrapper": (
        "call the inner function at the use sites, or give the wrapper a reason to exist "
        "(a default, a check, a different signature)",
        "a wrapper that only forwards adds a hop to read and a place for the two to diverge",
    ),
    "swallowed-exception": (
        "catch the specific exception, or log it, or write why ignoring it is safe",
        "a silent except hides the failure that a later reader will have to reproduce",
    ),
    "magic-number": (
        "name it (an UPPER_CASE constant or a keyword default) or state its unit next to it",
        "an unexplained number makes the reader guess its unit and where else it is repeated",
    ),
    "unused-helper": (
        "delete it, or use it",
        "an unreferenced helper is dead code that still has to be read and maintained",
    ),
    "near-duplicate": (
        "extract the shared part, or delete the copy",
        "a copy-pasted function gets fixed in one place and not the other",
    ),
}


def _warning(code: str, path: str, line: int, message: str) -> dict[str, Any]:
    fix, why = _ADVICE[code]
    return diagnostic(
        message=message,
        severity="warning",
        check_id=f"{CHECK_PREFIX}/{code}",
        path=path,
        line=line,
        fix=fix,
        why=why,
    )


# ---------------------------------------------------------------- classification


def _language(path: str) -> str | None:
    """``python``, ``c`` (JS/TS, Go, Rust, C/C++, C#) or ``None`` for other files."""
    suffix = Path(path).suffix.lower()
    if suffix in {".py", ".pyi"}:
        return "python"
    return "c" if suffix in _C_FAMILY else None


def _skip(path: str) -> bool:
    return any(part in _SKIP_PARTS for part in path.split("/")[:-1])


def _is_test(path: str) -> bool:
    """Test modules and fixture data: numbers and duplicate shapes are expected there."""
    directory, _, name = path.rpartition("/")
    return bool(_TEST_NAME.match(name)) or any(part in _TEST_DIRS for part in directory.split("/"))


def _convention_called(name: str) -> bool:
    """Names a framework calls without the repository naming them."""
    return (
        (name.startswith("__") and name.endswith("__"))
        or name.startswith("test_")
        or name.startswith("visit_")
        or name in _FRAMEWORK_HOOKS
    )


def _is_added(files: dict[str, set[int] | None], path: str, line: int) -> bool:
    if path not in files:
        return False
    added = files[path]
    return added is None or line in added


# ---------------------------------------------------------------- git


def _git(root: Path, *args: str, stdin: bytes | None = None) -> bytes | None:
    env = {key: value for key, value in os.environ.items() if key not in _GIT_ENV_EXCLUDE}
    try:
        done = subprocess.run(
            ["git", "-C", str(root), "-c", "core.quotePath=false", *args],
            input=stdin,
            capture_output=True,
            timeout=GIT_TIMEOUT_SECONDS,
            check=False,
            env=env,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout if done.returncode == 0 else None


def _decode(raw: bytes) -> str:
    return raw.decode("utf-8", "replace")


def _base_ref(base: str | None, data_root, project_id: str | None) -> tuple[str, Path | None]:
    """(ref, integration root): ``--base``, the project's integration ref, else ``main``."""
    if base:
        return base, None
    if project_id:
        integration_root, ref = verification_gate.integration_source(data_root, project_id)
        if ref:
            return ref, Path(integration_root) if integration_root else None
    return "main", None


def _merge_base(root: Path, base: str, head: str, integration_root: Path | None) -> str | None:
    found = _git(root, "merge-base", head, base)
    if found is None and integration_root is not None:
        # A ref that only the integration repository knows (for example a clone
        # without the local branch) still has a merge-base with our commit.
        commit = _git(root, "rev-parse", head)
        if commit is not None:
            found = _git(integration_root, "merge-base", _decode(commit).strip(), base)
    if found is None:
        return None
    return _decode(found).strip() or None


def _unquote(name: str) -> str:
    if len(name) >= 2 and name[0] == name[-1] == '"':
        return name[1:-1].replace('\\"', '"').replace("\\\\", "\\")
    return name


def _parse_unified(text: str) -> dict[str, set[int]]:
    """Added new-file line numbers per path from a ``--unified=0`` diff."""
    files: dict[str, set[int]] = {}
    path = None
    new_line = None
    for line in text.split("\n"):
        if line.startswith("+++ "):
            name = line[4:].rstrip("\t")
            path = (
                _unquote(name[2:] if name[:2] in {"a/", "b/"} else name) if name != "/dev/null" else None
            )
            continue
        hunk = _HUNK.match(line)
        if hunk:
            new_line = int(hunk.group(1))
            continue
        if path is None or new_line is None:
            continue
        if line.startswith("+"):
            files.setdefault(path, set()).add(new_line)
            new_line += 1
        elif line.startswith(" "):
            new_line += 1
    return files


def added_lines(
    root, base: str, *, head: str | None = None, integration_root=None
) -> tuple[dict[str, set[int] | None], str]:
    """(added lines per path, merge-base) from ``base`` to ``head`` or the working tree.

    Untracked files of the working tree are wholly new and get ``None``.
    """
    root = Path(root)
    merge_base = _merge_base(root, base, head or "HEAD", integration_root)
    if merge_base is None:
        raise ValueError(f"--base {base} and HEAD share no history in {root}")
    diff = [
        "diff",
        "--unified=0",
        "--no-color",
        "--no-ext-diff",
        "--find-renames",
        "--relative",
        merge_base,
    ]
    if head:
        diff.append(head)
    output = _git(root, *diff)
    if output is None:
        raise ValueError(f"git diff {merge_base} failed in {root}")
    files: dict[str, set[int] | None] = _parse_unified(_decode(output))
    if head is None:
        untracked = _git(root, "ls-files", "--others", "--exclude-standard", "-z") or b""
        for raw in untracked.split(b"\0"):
            if raw:
                files.setdefault(_decode(raw), None)
    return files, merge_base


def _read_blobs(root: Path, paths: list[str], revision: str) -> dict[str, str]:
    """Read ``revision:path`` for each path in one ``git cat-file --batch`` call."""
    if not paths:
        return {}
    request = "".join(f"{revision}:{path}\n" for path in paths).encode("utf-8")
    output = _git(root, "cat-file", "--batch", stdin=request)
    blobs: dict[str, str] = {}
    if output is None:
        return blobs
    position = 0
    for path in paths:
        end = output.find(b"\n", position)
        if end < 0:
            break
        header = output[position:end].split(b" ")
        if len(header) == 3 and header[1] == b"blob":
            size = int(header[2])
            start = end + 1
            blobs[path] = _decode(output[start : start + size])
            position = start + size + 1
        else:
            position = end + 1
    return blobs


def _sources(root: Path, files: dict[str, set[int] | None], head: str | None) -> dict[str, str]:
    """Source texts of the changed files, from the working tree or ``head``."""
    paths = [
        path
        for path in sorted(files)
        if _language(path) is not None and not _skip(path)
    ]
    if head:
        blobs = _read_blobs(root, paths, head)
        return {path: text for path, text in blobs.items() if len(text) <= MAX_FILE_BYTES}
    texts: dict[str, str] = {}
    for path in paths:
        try:
            raw = (root / path).read_bytes()
        except OSError:
            continue
        if len(raw) <= MAX_FILE_BYTES:
            texts[path] = _decode(raw)
    return texts


def _referenced(
    root: Path, names: list[str], *, head: str | None, extra: list[str]
) -> set[str]:
    """Names that occur outside their own ``def`` line in tracked files and ``extra``."""
    if not names:
        return set()
    patterns = {name: re.compile(rf"\b{re.escape(name)}\b") for name in names}
    definitions = {name: re.compile(rf"\b(?:async\s+)?def\s+{re.escape(name)}\b") for name in names}
    args = ["grep", "-n", "-z", "-w"]
    for name in names:
        args += ["-e", name]
    args += ([head] if head else []) + ["--", "."]
    # A record is path NUL lineno NUL content; the content ends the record.
    records = (_git(root, *args) or b"").split(b"\n")
    found: set[str] = set()
    for record in records:
        fields = record.split(b"\0", 2)
        if len(fields) != 3:
            continue
        content = _decode(fields[2])
        _mark(content, patterns, definitions, found)
    for text in extra:
        for line in text.splitlines():
            _mark(line, patterns, definitions, found)
    return found


def _mark(content: str, patterns: dict, definitions: dict, found: set[str]) -> None:
    for name, pattern in patterns.items():
        if name not in found and pattern.search(content) and not definitions[name].search(content):
            found.add(name)


# ---------------------------------------------------------------- shared words


def _content_words(text: str) -> set[str]:
    """Lower-cased identifier parts of ``text`` that carry meaning."""
    words: set[str] = set()
    for identifier in _IDENTIFIER.findall(text):
        for part in _CAMEL_PARTS.findall(identifier):
            word = part.lower()
            if len(word) >= 2 and word not in STOPWORDS:
                words.add(word)
    return words


def _attached_line(number: int, has_code: list[bool], comment_lines: set[int]) -> int | None:
    """The code line a comment on ``number`` talks about, if one follows.

    Trailing comments describe their own line. A standalone comment describes
    the next line with code, unless a blank line separates the two.
    """
    if number <= len(has_code) and has_code[number - 1]:
        return number
    for candidate in range(number + 1, len(has_code) + 1):
        if has_code[candidate - 1]:
            return candidate
        if candidate not in comment_lines:
            return None
    return None


def _is_magic(value: object) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and (abs(value) >= MAGIC_NUMBER or value in DURATION_LIKE)
    )


def _restating(
    path: str,
    number: int,
    comment: str,
    attached: int | None,
    code_words: Callable[[int], set[str]],
) -> dict[str, Any] | None:
    if attached is None:
        return None
    words = _content_words(comment)
    if len(words) < COMMENT_MIN_WORDS:
        return None
    shared = words & code_words(attached)
    if len(shared) >= COMMENT_MIN_WORDS and len(shared) / len(words) >= COMMENT_OVERLAP:
        return _warning(
            "restating-comment",
            path,
            number,
            f"comment repeats {len(shared)} of {len(words)} content words of line {attached}",
        )
    return None


# ---------------------------------------------------------------- python


_SKIPPED_TOKENS = frozenset(
    {tokenize.NL, tokenize.NEWLINE, tokenize.INDENT, tokenize.DEDENT, tokenize.ENCODING, tokenize.ENDMARKER}
)


def _python_tokens(
    text: str,
) -> tuple[list[tuple[int, int, str]], list[bool], dict[int, list[str]]]:
    """(comment line, column, text), per-line has-code flags and the NAME tokens per line."""
    comments: list[tuple[int, int, str]] = []
    code: set[int] = set()
    names: dict[int, list[str]] = {}
    try:
        for token in tokenize.generate_tokens(io.StringIO(text).readline):
            if token.type == tokenize.COMMENT:
                comments.append((token.start[0], token.start[1], token.string.lstrip("#").strip()))
            elif token.type == tokenize.NAME:
                code.add(token.start[0])
                names.setdefault(token.start[0], []).append(token.string)
            elif token.type not in _SKIPPED_TOKENS:
                code.add(token.start[0])
    except (tokenize.TokenError, SyntaxError, IndentationError):
        pass
    line_count = max(
        [len(text.splitlines()), *(number for number, _, _ in comments), *code], default=0
    )
    return comments, [number in code for number in range(1, line_count + 1)], names


def _comment_blocks(
    comments: list[tuple[int, ...]], lines: list[str], directive
) -> list[tuple[list[int], str]]:
    """(lines, text) per comment; consecutive standalone lines form one block.

    A sentence written over two or three comment lines is judged as a whole,
    so its last line is not mistaken for a comment of its own. Each comment is
    ``(line, column, text[, last line])``.
    """
    blocks: list[dict[str, Any]] = []
    for number, column, text, *span in comments:
        line = lines[number - 1] if number <= len(lines) else ""
        standalone = not line[:column].strip()
        state = {
            "column": column,
            "last": span[0] if span else number,
            "joinable": standalone and not directive(text),
        }
        previous = blocks[-1] if blocks else None
        if (
            standalone
            and previous
            and previous["joinable"]
            and previous["column"] == column
            and previous["last"] == number - 1
        ):
            previous["lines"].append(number)
            previous["text"] += " " + text
            previous.update(state)
        else:
            blocks.append({"lines": [number], "text": text, **state})
    return [(block["lines"], block["text"]) for block in blocks]


def _parse(text: str, path: str) -> ast.AST | None:
    try:
        return ast.parse(text, filename=path)
    except (SyntaxError, ValueError):
        return None


def _has_docstring(node: ast.AST) -> bool:
    body = getattr(node, "body", None)
    return bool(
        isinstance(body, list)
        and body
        and isinstance(body[0], ast.Expr)
        and isinstance(body[0].value, ast.Constant)
        and isinstance(body[0].value.value, str)
    )


def _upper_target(target: ast.expr) -> bool:
    if isinstance(target, ast.Name):
        return bool(_UPPER_NAME.match(target.id.lstrip("_")))
    if isinstance(target, ast.Attribute):
        return bool(_UPPER_NAME.match(target.attr.lstrip("_")))
    if isinstance(target, (ast.Tuple, ast.List)):
        return all(_upper_target(item) for item in target.elts)
    return False


def _excluded_constants(tree: ast.AST) -> set[int]:
    """Numeric literals that already have a name or convert units.

    UPPER_CASE assignments and keyword defaults name the literal. A literal
    that another value is divided by (``seconds / 86400``) is a unit factor.
    """
    excluded: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Div, ast.FloorDiv)):
            if isinstance(node.right, ast.Constant):
                excluded.add(id(node.right))
            continue
        if isinstance(node, ast.Assign) and all(_upper_target(item) for item in node.targets):
            value = node.value
        elif isinstance(node, ast.AnnAssign) and _upper_target(node.target):
            value = node.value
        elif isinstance(node, (*_FUNCTIONS, ast.Lambda)):
            for default in [
                *node.args.defaults,
                *(item for item in node.args.kw_defaults if item is not None),
            ]:
                excluded.update(id(child) for child in ast.walk(default))
            continue
        else:
            continue
        if value is not None:
            excluded.update(id(child) for child in ast.walk(value))
    return excluded


def _callee_name(func: ast.expr) -> str:
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return f"{_callee_name(func.value)}.{func.attr}"
    return type(func).__name__


def _forwarded_callee(node: ast.FunctionDef | ast.AsyncFunctionDef) -> str | None:
    """The callee when the body only passes the function's own parameters through."""
    body = node.body[1:] if _has_docstring(node) else node.body
    if len(body) != 1:
        return None
    statement = body[0]
    value = statement.value if isinstance(statement, (ast.Return, ast.Expr)) else None
    if not isinstance(value, ast.Call):
        return None
    arguments = node.args
    parameters = {item.arg for item in (*arguments.posonlyargs, *arguments.args, *arguments.kwonlyargs)}
    for extra in (arguments.vararg, arguments.kwarg):
        if extra is not None:
            parameters.add(extra.arg)
    if not value.args and not value.keywords:
        # No parameter is forwarded: the body names or transforms an expression
        # (``value.isoformat()``, ``subprocess.run(...).stdout.strip()``).
        return None

    def passes(item: ast.expr) -> bool:
        if isinstance(item, ast.Starred):
            item = item.value
        return isinstance(item, ast.Name) and item.id in parameters

    if not all(passes(item) for item in value.args):
        return None
    if not all(passes(item.value) for item in value.keywords):
        return None
    return _callee_name(value.func)


_BROAD_EXCEPTIONS = frozenset({"Exception", "BaseException"})


def _swallows_everything(handler: ast.ExceptHandler, explained: set[int]) -> bool:
    """A broad handler whose body only passes, continues or is ``...``, without a comment."""
    caught = handler.type.elts if isinstance(handler.type, ast.Tuple) else [handler.type]
    broad = any(
        item is None
        or (isinstance(item, ast.Name) and item.id in _BROAD_EXCEPTIONS)
        or (isinstance(item, ast.Attribute) and item.attr in _BROAD_EXCEPTIONS)
        for item in caught
    )
    if not broad:
        return False
    for statement in handler.body:
        is_ellipsis = (
            isinstance(statement, ast.Expr)
            and isinstance(statement.value, ast.Constant)
            and statement.value.value is Ellipsis
        )
        if not isinstance(statement, (ast.Pass, ast.Continue)) and not is_ellipsis:
            return False
    end = handler.end_lineno or handler.lineno
    return not any(handler.lineno <= number <= end for number in explained)


_Sequence = list[tuple[str, str | None]]


class _Function(NamedTuple):
    path: str
    name: str
    line: int
    sequence: _Sequence
    bag: Counter


def _sequence(node: ast.AST, out: _Sequence) -> None:
    """Normalised pre-order node sequence: identifiers are dropped, literals stay."""
    kind = node.__class__
    out.append((kind.__name__, repr(node.value) if kind is ast.Constant else None))
    for field in node._fields:
        value = getattr(node, field, None)
        if type(value) is list:
            # A docstring says what the function is for; it is not its shape.
            if field == "body" and _has_docstring(node):
                value = value[1:]
            for item in value:
                if isinstance(item, ast.AST):
                    _sequence(item, out)
        elif isinstance(value, ast.AST):
            _sequence(value, out)


def _sequence_of(node: ast.AST) -> _Sequence:
    sequence: _Sequence = []
    _sequence(node, sequence)
    return sequence


def _compares(tree: ast.AST | None, files: dict[str, set[int] | None], path: str) -> bool:
    """True when the file adds a function large enough to look for duplicates."""
    if tree is None:
        return False
    return any(
        isinstance(node, _FUNCTIONS)
        and _is_added(files, path, node.lineno)
        and len(_sequence_of(node)) >= DUPLICATE_MIN_NODES
        for node in ast.walk(tree)
    )


def _duplicates(
    path: str,
    tree: ast.AST,
    files: dict[str, set[int] | None],
    siblings: list[_Function],
) -> list[dict[str, Any]]:
    """New functions whose normalised AST is close to another function of the package."""
    found: list[dict[str, Any]] = []
    seen: set[frozenset[tuple[str, int]]] = set()
    for node in ast.walk(tree):
        if (
            not isinstance(node, _FUNCTIONS)
            or not _is_added(files, path, node.lineno)
            or (node.name.startswith("__") and node.name.endswith("__"))
        ):
            continue
        sequence = _sequence_of(node)
        if len(sequence) < DUPLICATE_MIN_NODES:
            continue
        bag = Counter(sequence)
        length = len(sequence)
        best: tuple[float, _Function] | None = None
        for other in siblings:
            other_length = len(other.sequence)
            if (other.path, other.line) == (path, node.lineno):
                continue
            # ratio() <= 2 * min / (a + b): too different in size to reach the threshold.
            if 2 * min(length, other_length) < DUPLICATE_SIMILARITY * (length + other_length):
                continue
            bound = 2 * sum((bag & other.bag).values()) / (length + other_length)
            if bound < DUPLICATE_SIMILARITY:
                continue
            ratio = difflib.SequenceMatcher(None, sequence, other.sequence, autojunk=False).ratio()
            if ratio >= DUPLICATE_SIMILARITY and (best is None or ratio > best[0]):
                best = (ratio, other)
        if best is None:
            continue
        other = best[1]
        both_new = _is_added(files, other.path, other.line)
        if both_new and (other.path, other.line) > (path, node.lineno):
            # The later copy is reported when its own turn comes.
            continue
        pair = frozenset({(path, node.lineno), (other.path, other.line)})
        if pair in seen:
            continue
        seen.add(pair)
        found.append(
            _warning(
                "near-duplicate",
                path,
                node.lineno,
                f"function is {best[0]:.0%} similar to {other.name} ({other.path}:{other.line})",
            )
        )
    return found


def _unreferenced_candidate(node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """A function whose use the repository has to name: not decorated, not framework-called."""
    return not node.decorator_list and not _convention_called(node.name)


def _function_findings(
    node: ast.FunctionDef | ast.AsyncFunctionDef, path: str, referenced: set[str]
) -> list[dict[str, Any]]:
    """A thin forwarding wrapper, or a helper that nothing in the repository references."""
    findings: list[dict[str, Any]] = []
    callee = _forwarded_callee(node)
    if callee is not None:
        findings.append(
            _warning(
                "forwarding-wrapper", path, node.lineno, f"function only forwards its parameters to {callee}"
            )
        )
    if _unreferenced_candidate(node) and node.name not in referenced:
        findings.append(
            _warning("unused-helper", path, node.lineno, f"function {node.name} is not referenced in the repository")
        )
    return findings


def _python_findings(
    path: str,
    text: str,
    tree: ast.AST | None,
    files: dict[str, set[int] | None],
    *,
    is_test: bool,
    referenced: set[str],
    siblings: list[_Function],
) -> list[dict[str, Any]]:
    lines = text.splitlines()
    comments, has_code, names = _python_tokens(text)
    explained = {number for number, _, text in comments if not _DIRECTIVE.match(text)}
    comment_lines = {number for number, _, _ in comments}
    findings: list[dict[str, Any]] = []

    def code_words(line: int) -> set[str]:
        return _content_words(" ".join(names.get(line, [])))

    for numbers, comment in _comment_blocks(comments, lines, _DIRECTIVE.match):
        added = [number for number in numbers if _is_added(files, path, number)]
        if added:
            found = _restating(
                path,
                added[0],
                comment,
                _attached_line(numbers[0], has_code, comment_lines),
                code_words,
            )
            if found:
                findings.append(found)
    if tree is None:
        return findings
    excluded = _excluded_constants(tree)
    for node in ast.walk(tree):
        if isinstance(node, _FUNCTIONS):
            if _is_added(files, path, node.lineno):
                findings.extend(_function_findings(node, path, referenced))
        elif isinstance(node, ast.ExceptHandler):
            if _is_added(files, path, node.lineno) and _swallows_everything(node, explained):
                findings.append(
                    _warning(
                        "swallowed-exception", path, node.lineno, "broad except block only passes or continues"
                    )
                )
        elif isinstance(node, ast.Constant):
            if (
                not is_test
                and id(node) not in excluded
                and _is_magic(node.value)
                and _is_added(files, path, node.lineno)
            ):
                findings.append(
                    _warning("magic-number", path, node.lineno, f"literal {node.value!r} is used inline")
                )
    findings.extend(_duplicates(path, tree, files, siblings))
    return findings


def _package_functions(
    root: Path, directory: str, head: str | None, cache: dict[str, list]
) -> list[_Function]:
    """(path, name, line, normalised sequence, bag) for every function in ``directory``."""
    if directory in cache:
        return cache[directory]
    if head:
        listing = _git(root, "ls-tree", "-r", "--name-only", "-z", head, "--", directory or ".") or b""
        names = [
            _decode(raw)
            for raw in listing.split(b"\0")
            if raw and _decode(raw).rpartition("/")[0] == directory and _language(_decode(raw)) == "python"
        ]
        texts = _read_blobs(root, names, head)
    else:
        texts = {}
        for location in sorted((root / directory).iterdir()):
            if location.is_file() and _language(location.name) == "python":
                try:
                    raw = location.read_bytes()
                except OSError:
                    continue
                if len(raw) <= MAX_FILE_BYTES:
                    texts[f"{directory}/{location.name}" if directory else location.name] = _decode(raw)
    index: list[_Function] = []
    for path in sorted(texts):
        tree = _parse(texts[path], path)
        if tree is None:
            continue
        for node in ast.walk(tree):
            if not isinstance(node, _FUNCTIONS):
                continue
            sequence = _sequence_of(node)
            if len(sequence) >= DUPLICATE_MIN_NODES:
                index.append(_Function(path, node.name, node.lineno, sequence, Counter(sequence)))
    cache[directory] = index
    return index


# ---------------------------------------------------------------- c family


def _c_comment_text(token: str) -> str:
    """Comment text without its markers and the ``*`` of continuation lines."""
    if token.startswith("/*"):
        inner = token[2:-2]
        return " ".join(" ".join(part.lstrip("*").split()) for part in inner.splitlines())
    return token[2:].strip()


def _c_comments(text: str) -> tuple[list[tuple[int, int, int, str]], str]:
    """(line, column, text, last line) of each comment, and ``text`` without strings and comments."""
    comments: list[tuple[int, int, int, str]] = []
    pieces: list[str] = []
    position = 0
    line = 1
    for match in _C_TOKEN.finditer(text):
        line += text.count("\n", position, match.start())
        token = match.group(0)
        if match.lastgroup in {"line", "block"}:
            column = match.start() - (text.rfind("\n", 0, match.start()) + 1)
            comments.append((line, column, _c_comment_text(token), line + token.count("\n")))
        pieces.append(text[position : match.start()])
        pieces.append(re.sub(r"[^\n]", " ", token))
        line += token.count("\n")
        position = match.end()
    pieces.append(text[position:])
    return comments, "".join(pieces)


def _c_number_value(literal: str) -> int | float:
    digits = literal.replace("_", "")
    if digits[:2].lower() in {"0x", "0b", "0o"}:
        return int(digits, 0)
    return float(digits) if any(mark in digits for mark in ".eE") else int(digits)


def _token_findings(
    path: str, text: str, files: dict[str, set[int] | None], *, is_test: bool
) -> list[dict[str, Any]]:
    comments, code = _c_comments(text)
    lines = text.splitlines()
    code_lines = code.splitlines()
    has_code = [bool(line.strip()) for line in code_lines]
    comment_lines = {number for start, _, _, end in comments for number in range(start, end + 1)}
    code_words = {number: _content_words(line) for number, line in enumerate(code_lines, 1)}
    findings: list[dict[str, Any]] = []
    for numbers, body in _comment_blocks(comments, lines, _C_DIRECTIVE.match):
        added = [number for number in numbers if _is_added(files, path, number)]
        if added:
            found = _restating(
                path,
                added[0],
                body,
                _attached_line(numbers[0], has_code, comment_lines),
                lambda line: code_words.get(line, set()),
            )
            if found:
                findings.append(found)
    if is_test:
        return findings
    for number, line in enumerate(code_lines, 1):
        if not _is_added(files, path, number):
            continue
        assigned = _C_ASSIGNED.match(line)
        if _C_NAMED.match(line) or (
            assigned and _UPPER_NAME.match(assigned.group(1).lstrip("_"))
        ):
            continue
        for match in _C_NUMBER.finditer(line):
            value = _c_number_value(match.group("value"))
            if not _is_magic(value):
                continue
            before = line[: match.start()]
            if _C_KEYWORD_DEFAULT.search(before) and _C_PARAMETER_LIST.search(line):
                continue
            findings.append(
                _warning("magic-number", path, number, f"literal {value!r} is used inline")
            )
    return findings


# ---------------------------------------------------------------- command


def lint(
    root,
    *,
    base: str | None = None,
    head: str | None = None,
    data_root=None,
    project_id: str | None = None,
) -> dict[str, Any]:
    """Analyse the lines added since ``base`` and return diagnostics in the check shape."""
    root = Path(root).expanduser().resolve()
    if _git(root, "rev-parse", "--is-inside-work-tree") is None:
        raise ValueError(f"not a Git checkout: {root}")
    ref, integration_root = _base_ref(base, data_root, project_id)
    files, merge_base = added_lines(root, ref, head=head, integration_root=integration_root)
    texts = _sources(root, files, head)
    trees = {path: _parse(text, path) if _language(path) == "python" else None for path, text in texts.items()}
    new_functions = [
        node
        for path, tree in trees.items()
        if tree is not None
        for node in ast.walk(tree)
        if isinstance(node, _FUNCTIONS)
        and _is_added(files, path, node.lineno)
        and _unreferenced_candidate(node)
    ]
    referenced = _referenced(
        root,
        sorted({node.name for node in new_functions}),
        head=head,
        extra=[text for path, text in texts.items() if files[path] is None and _language(path) == "python"],
    )
    index: dict[str, list] = {}
    findings: list[dict[str, Any]] = []
    for path in sorted(texts):
        if _language(path) == "python":
            directory = path.rpartition("/")[0]
            siblings = (
                _package_functions(root, directory, head, index)
                if not _is_test(path) and _compares(trees[path], files, path)
                else []
            )
            findings.extend(
                _python_findings(
                    path,
                    texts[path],
                    trees[path],
                    files,
                    is_test=_is_test(path),
                    referenced=referenced,
                    siblings=siblings,
                )
            )
        else:
            findings.extend(_token_findings(path, texts[path], files, is_test=_is_test(path)))
    findings.sort(key=lambda item: (item.get("path", ""), item.get("line", 0), item.get("check_id", "")))
    new_source_lines = sum(
        len(text.splitlines()) for path, text in texts.items() if files[path] is None
    )
    return {
        "root": str(root),
        "base": ref,
        "merge_base": merge_base,
        "head": head or "worktree",
        "files": len(files),
        "source_files": len(texts),
        "added_lines": sum(len(lines) for lines in files.values() if lines is not None)
        + new_source_lines,
        "diagnostics": findings,
        "counts": counts(findings),
        "summary": render_summary(findings),
    }


def command(args: argparse.Namespace) -> int:
    data_root = args.data_root or default_data_root()
    project_id = args.project_id
    if project_id is None:
        project_id = (resolve_project(args.root, data_root) or {}).get("project_id")
    result = lint(args.root, base=args.base, data_root=data_root, project_id=project_id)
    if args.format == "json":
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    else:
        for item in result["diagnostics"]:
            print(format_diagnostic(item))
    return 1 if result["counts"]["errors"] else 0


def register_cli(commands) -> None:
    parser = commands.add_parser(
        "lint-diff", help="warn about hygiene patterns in the lines a change adds"
    )
    parser.add_argument("--root", default=".")
    parser.add_argument(
        "--base",
        default=None,
        help="ref to diff against (default: the project's integration ref, else main)",
    )
    parser.add_argument("--data-root", default=None)
    parser.add_argument("--project-id", default=None)
    parser.add_argument("--format", choices=("text", "json"), default="text")
    parser.set_defaults(handler=command)
