"""Deterministic, read-only test and check integrity scanner (WARN only)."""

from __future__ import annotations

import ast
import fnmatch
import hashlib
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

SCANNER_VERSION = "egat-b-1"
INTEGRITY_SCAN_MODES = ("off", "warn")
DEFAULT_INTEGRITY_SCAN_MODE = "warn"
DEFAULT_MAX_DIFF_BYTES = 512 * 1024
DEFAULT_MAX_FILE_BYTES = 256 * 1024
DEFAULT_MAX_FILES = 200

TEST_PATH = re.compile(
    r"(?:^|/)(?:tests?|__tests__|testdata|spec)(?:/|$)|"
    r"(?:^|/)(?:test_[^/]+\.py|[^/]+_test\.[^.]+|[^/]+\.(?:test|spec)\.[^.]+|"
    r"[^/]+\.tests\.ps1)$",
    re.IGNORECASE,
)
FIXTURE_PATH = re.compile(
    r"(?:^|/)(?:fixtures?|golden|snapshots?|__snapshots__|expected|baselines?)(?:/|$)|"
    r"\.(?:snap|golden)$",
    re.IGNORECASE,
)
CI_PATH = re.compile(
    r"(?:^|/)\.github/workflows/|(?:^|/)\.gitea/workflows/|"
    r"(?:^|/)\.circleci/|(?:^|/)\.gitlab-ci\.yml$|"
    r"(?:^|/)Jenkinsfile$|(?:^|/)azure-pipelines(?:\.[^/]+)?$|(?:^|/)\.travis\.yml$",
    re.IGNORECASE,
)
VERIFICATION_POLICY_PATH = re.compile(
    r"(?:^|/)continuity-checks\.toml$|"
    r"(?:^|/)AGENTS\.md$|"
    r"(?:^|/)\.continuity/(?:rules|review-rules)[^/]*$|"
    r"(?:^|/)(?:pytest\.ini|jest\.config\.[^/]+|vitest\.config\.[^/]+|"
    r"playwright\.config\.[^/]+|CTestTestfile\.cmake)$",
    re.IGNORECASE,
)
COMPLIANCE_POLICY_PATH = re.compile(r"(?:^|/)cmake/compliance(?:/|$)", re.IGNORECASE)
COMPLIANCE_ALLOWLIST_PATH = re.compile(r"allowlist|whitelist|exceptions?", re.IGNORECASE)
CMAKE_PATH = re.compile(r"(?:^|/)(?:CMakeLists\.txt|[^/]+\.cmake)$", re.IGNORECASE)
CMAKE_SKIP_RETURN_CODE = re.compile(r"\bSKIP_RETURN_CODE\s+77\b", re.IGNORECASE)
CMAKE_ADD_TEST = re.compile(r"\badd_test\s*\(", re.IGNORECASE)

JS_TS_EXTS = {".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs"}
CPP_EXTS = {".c", ".cc", ".cpp", ".cxx", ".h", ".hh", ".hpp", ".hxx", ".m", ".mm"}
POWERSHELL_EXTS = {".ps1", ".psm1"}
JAVA_EXTS = {".java"}
RUST_EXTS = {".rs"}
PYTHON_EXTS = {".py"}
SUPPORTED_CODE_EXTS = PYTHON_EXTS | JS_TS_EXTS | CPP_EXTS | POWERSHELL_EXTS | JAVA_EXTS | RUST_EXTS

KNOWN_UNSUPPORTED_CODE_EXTS = {
    ".go": "go",
    ".rb": "ruby",
    ".kt": "kotlin",
    ".kts": "kotlin",
    ".swift": "swift",
    ".cs": "csharp",
    ".php": "php",
    ".scala": "scala",
    ".dart": "dart",
    ".lua": "lua",
    ".ex": "elixir",
    ".exs": "elixir",
    ".zig": "zig",
}

JS_SKIP_MARKER = re.compile(
    r"\b(?:describe|test|it|suite|context)\.(?:skip|only|fixme)\b|"
    r"\b(?:xdescribe|xit|xtest|fdescribe|fit|ftest)\s*\("
)
JS_ASSERTION = re.compile(
    r"\b(?:expect|assert(?:\.[A-Za-z0-9_]+)?)\s*\(|\.\s*(?:toBe|toEqual|toStrictEqual|"
    r"toMatch|toContain|toThrow|toHaveBeenCalled|toBeTruthy|toBeFalsy)\s*\("
)

CPP_SKIP_MARKER = re.compile(r"\bGTEST_SKIP\s*\(")
CPP_DISABLED_TEST = re.compile(
    r"\b(?:TEST|TEST_F|TEST_P|TYPED_TEST|TYPED_TEST_P|GTEST_TEST)\s*\([^)]*\bDISABLED_[A-Za-z0-9_]+"
)
CPP_ASSERTION = re.compile(
    r"\b(?:assert|ASSERT_[A-Z0-9_]+|EXPECT_[A-Z0-9_]+|"
    r"CHECK(?:_[A-Z0-9_]+)?|REQUIRE(?:_[A-Z0-9_]+)?|"
    r"GTEST_(?:ASSERT|EXPECT)_[A-Z0-9_]+|VERIFY(?:_[A-Z0-9_]+)?)\s*\("
)
CPP_TEST_REGISTRATION = re.compile(
    r"\b(?:add_test|TEST|TEST_F|TEST_P|GTEST_TEST|INSTANTIATE_TEST_SUITE_P)\s*\("
)
CPP_MACRO_REFACTOR = re.compile(r"^\s*#\s*define\b|\b[A-Z][A-Z0-9_]{2,}\s*\(")

PS_SKIP_MARKER = re.compile(
    r"\b(?:It|Describe|Context)\b[^\n]*\s-(?:Skip|Pending)\b|"
    r"\bSet-ItResult\s+-Skipped\b",
    re.IGNORECASE,
)
JAVA_SKIP_MARKER = re.compile(r"@(?:Disabled|Ignore)\b")
RUST_SKIP_MARKER = re.compile(r"#\s*\[\s*ignore(?:\s*=|\s*\])")


@dataclass(frozen=True)
class ScanPolicy:
    mode: str = DEFAULT_INTEGRITY_SCAN_MODE
    include: tuple[str, ...] = ()
    exclude: tuple[str, ...] = ()
    max_diff_bytes: int = DEFAULT_MAX_DIFF_BYTES
    max_file_bytes: int = DEFAULT_MAX_FILE_BYTES
    max_files: int = DEFAULT_MAX_FILES

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "include": list(self.include),
            "exclude": list(self.exclude),
            "max_diff_bytes": self.max_diff_bytes,
            "max_file_bytes": self.max_file_bytes,
            "max_files": self.max_files,
        }


def normalize_policy(raw: dict[str, Any] | None) -> ScanPolicy:
    if not isinstance(raw, dict):
        return ScanPolicy()
    mode = raw.get("mode", DEFAULT_INTEGRITY_SCAN_MODE)
    if mode == "block":
        raise ValueError("integrity_scan mode 'block' is not implemented; use 'off' or 'warn'")
    if mode not in INTEGRITY_SCAN_MODES:
        raise ValueError(f"integrity_scan mode must be one of {INTEGRITY_SCAN_MODES}")
    include = tuple(
        item.strip() for item in (raw.get("include") or []) if isinstance(item, str) and item.strip()
    )
    exclude = tuple(
        item.strip() for item in (raw.get("exclude") or []) if isinstance(item, str) and item.strip()
    )
    max_diff_bytes = int(raw.get("max_diff_bytes", DEFAULT_MAX_DIFF_BYTES))
    max_file_bytes = int(raw.get("max_file_bytes", DEFAULT_MAX_FILE_BYTES))
    max_files = int(raw.get("max_files", DEFAULT_MAX_FILES))
    if max_diff_bytes <= 0 or max_file_bytes <= 0 or max_files <= 0:
        raise ValueError("integrity_scan size caps must be positive integers")
    return ScanPolicy(
        mode=mode,
        include=include,
        exclude=exclude,
        max_diff_bytes=max_diff_bytes,
        max_file_bytes=max_file_bytes,
        max_files=max_files,
    )


def load_project_scan_policy(data_root: Path | str, project_id: str) -> ScanPolicy:
    from .project_context import _load, _path

    # None means the default data root; _path resolves it.
    context = _load(_path(Path(data_root) if data_root is not None else None, project_id))
    return normalize_policy(context.get("integrity_scan"))


def _sha256_bytes(data: bytes | None) -> str | None:
    if data is None:
        return None
    return hashlib.sha256(data).hexdigest()


def _matches_globs(path: str, patterns: tuple[str, ...]) -> bool:
    return any(fnmatch.fnmatch(path, pattern) for pattern in patterns)


def _path_included(path: str, policy: ScanPolicy) -> bool:
    if policy.include and not _matches_globs(path, policy.include):
        return False
    if policy.exclude and _matches_globs(path, policy.exclude):
        return False
    return True


def _needs_content_scan(path: str, old_path: str) -> bool:
    """Return True if the file requires full-blob content analysis."""
    ext = Path(path).suffix.lower()
    if ext in SUPPORTED_CODE_EXTS:
        return True
    if CMAKE_PATH.search(path) or CMAKE_PATH.search(old_path):
        return True
    if TEST_PATH.search(path) or TEST_PATH.search(old_path):
        return True
    if FIXTURE_PATH.search(path) or FIXTURE_PATH.search(old_path):
        return True
    if CI_PATH.search(path) or CI_PATH.search(old_path):
        return True
    if VERIFICATION_POLICY_PATH.search(path) or VERIFICATION_POLICY_PATH.search(old_path):
        return True
    if COMPLIANCE_POLICY_PATH.search(path) or COMPLIANCE_POLICY_PATH.search(old_path):
        return True
    return False


def categorize_indeterminate_reasons(reasons: list[str]) -> dict[str, int]:
    """Summarize indeterminate reasons into stable high-level categories."""
    counts: dict[str, int] = {}
    for reason in reasons:
        if reason.startswith(("file_exceeds_size_cap:", "diff_bytes_exceeds_cap:", "file_count_exceeds_cap:")):
            cat = "size_cap"
        elif reason.startswith(("unreadable_blob:", "unreadable_blob_size:")):
            cat = "unreadable_blob"
        elif reason.startswith(("git_diff_failed:", "git_raw_diff_failed:", "git_unified_diff_failed:", "git_numstat_failed:")):
            cat = "diff_failure"
        elif "python_syntax_error" in reason:
            cat = "parse_error"
        elif reason.startswith("missing_base_commit"):
            cat = "missing_base_commit"
        elif reason.startswith("unsupported_language:"):
            cat = "unsupported_language"
        else:
            cat = "other"
        counts[cat] = counts.get(cat, 0) + 1
    return counts


def _strip_cmake_comments(text: str) -> str:
    """Strip CMake bracket comments (#[[...]]) and line comments (#...) preserving newlines."""
    text = re.sub(
        r"#\[(=*)\[.*?\]\1\]",
        lambda m: "\n" * m.group(0).count("\n"),
        text,
        flags=re.DOTALL,
    )
    return "\n".join(line.split("#", 1)[0] for line in text.splitlines())


def _strip_c_style_comments_and_strings(text: str) -> str:
    """Replace comments and string literals with spaces while preserving line breaks."""
    out: list[str] = []
    idx = 0
    length = len(text)
    while idx < length:
        ch = text[idx]
        nxt = text[idx + 1] if idx + 1 < length else ""
        if ch == "/" and nxt == "/":
            idx += 2
            while idx < length and text[idx] != "\n":
                idx += 1
            continue
        if ch == "/" and nxt == "*":
            idx += 2
            while idx < length:
                if text[idx] == "\n":
                    out.append("\n")
                if text[idx] == "*" and idx + 1 < length and text[idx + 1] == "/":
                    idx += 2
                    break
                idx += 1
            continue
        if ch in {"'", '"', "`"}:
            quote = ch
            out.append(" ")
            idx += 1
            while idx < length:
                if text[idx] == "\\" and idx + 1 < length:
                    if text[idx + 1] == "\n":
                        out.append("\n")
                    idx += 2
                    continue
                if text[idx] == "\n":
                    out.append("\n")
                if text[idx] == quote:
                    idx += 1
                    break
                idx += 1
            continue
        out.append(ch)
        idx += 1
    return "".join(out)


def _strip_powershell_comments_and_strings(text: str) -> str:
    """Replace PowerShell comments and string literals with spaces preserving newlines."""
    out: list[str] = []
    idx = 0
    length = len(text)
    while idx < length:
        ch = text[idx]
        nxt = text[idx + 1] if idx + 1 < length else ""
        if ch == "<" and nxt == "#":
            idx += 2
            while idx < length:
                if text[idx] == "\n":
                    out.append("\n")
                if text[idx] == "#" and idx + 1 < length and text[idx + 1] == ">":
                    idx += 2
                    break
                idx += 1
            continue
        if ch == "#":
            while idx < length and text[idx] != "\n":
                idx += 1
            continue
        if ch in {"'", '"'}:
            quote = ch
            out.append(" ")
            idx += 1
            while idx < length:
                if quote == '"' and text[idx] == "`" and idx + 1 < length:
                    idx += 2
                    continue
                if text[idx] == "\n":
                    out.append("\n")
                if text[idx] == quote:
                    idx += 1
                    break
                idx += 1
            continue
        out.append(ch)
        idx += 1
    return "".join(out)


def _dotted_name(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        prefix = _dotted_name(node.value)
        return f"{prefix}.{node.attr}" if prefix else node.attr
    if isinstance(node, ast.Call):
        return _dotted_name(node.func)
    return ""


def _collect_python_skip_bindings(tree: ast.AST) -> tuple[set[str], set[str], set[str], set[str]]:
    """Collect imported pytest/unittest aliases and direct skip/xfail symbol bindings."""
    pytest_aliases: set[str] = {"pytest"}
    pytest_mark_aliases: set[str] = set()
    unittest_aliases: set[str] = {"unittest"}
    direct_skip_names: set[str] = set()

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                bound = alias.asname or alias.name
                if alias.name == "pytest":
                    pytest_aliases.add(bound)
                elif alias.name == "pytest.mark":
                    pytest_mark_aliases.add(bound)
                elif alias.name == "unittest":
                    unittest_aliases.add(bound)
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            for alias in node.names:
                bound = alias.asname or alias.name
                if mod == "pytest":
                    if alias.name == "mark":
                        pytest_mark_aliases.add(bound)
                    elif alias.name in {"skip", "xfail"}:
                        direct_skip_names.add(bound)
                elif mod == "pytest.mark" and alias.name in {"skip", "skipif", "xfail"}:
                    direct_skip_names.add(bound)
                elif mod == "unittest" and alias.name in {
                    "skip",
                    "skipIf",
                    "skipUnless",
                    "expectedFailure",
                }:
                    direct_skip_names.add(bound)
    return pytest_aliases, pytest_mark_aliases, unittest_aliases, direct_skip_names


def _is_python_skip_name(
    name: str,
    pytest_aliases: set[str],
    pytest_mark_aliases: set[str],
    unittest_aliases: set[str],
    direct_skip_names: set[str],
) -> bool:
    if not name:
        return False
    if name in direct_skip_names:
        return True
    if name == "self.skipTest":
        return True
    parts = name.split(".")
    if len(parts) == 2:
        root, attr = parts
        if root in pytest_aliases and attr in {"skip", "xfail"}:
            return True
        if root in pytest_mark_aliases and attr in {"skip", "skipif", "xfail"}:
            return True
        if root in unittest_aliases and attr in {
            "skip",
            "skipIf",
            "skipUnless",
            "expectedFailure",
        }:
            return True
    elif len(parts) == 3:
        root, mid, attr = parts
        if root in pytest_aliases and mid == "mark" and attr in {"skip", "skipif", "xfail"}:
            return True
    return False


def _python_skip_sites(source: str) -> tuple[list[tuple[int, str]], str | None]:
    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        return [], f"python_syntax_error: {exc.msg}"
    pytest_aliases, pytest_mark_aliases, unittest_aliases, direct_skip_names = (
        _collect_python_skip_bindings(tree)
    )
    sites: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            for dec in node.decorator_list:
                name = _dotted_name(dec)
                if _is_python_skip_name(
                    name, pytest_aliases, pytest_mark_aliases, unittest_aliases, direct_skip_names
                ):
                    sites.append((getattr(dec, "lineno", node.lineno), name))
        elif isinstance(node, ast.Call):
            name = _dotted_name(node.func)
            if _is_python_skip_name(
                name, pytest_aliases, pytest_mark_aliases, unittest_aliases, direct_skip_names
            ):
                sites.append((getattr(node, "lineno", 1), name))
    return sorted(set(sites)), None


def _is_python_assertion_call(name: str) -> bool:
    if not name:
        return False
    last = name.split(".")[-1]
    if last.startswith("assert") or last.startswith("assert_"):
        return True
    if name in {"pytest.raises", "pytest.warns", "pytest.approx"}:
        return True
    return False


def _python_test_assertion_counts(source: str) -> tuple[dict[str, tuple[int, int]], str | None]:
    """Return {qualname: (lineno, assertion_count)} for test functions."""
    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        return {}, f"python_syntax_error: {exc.msg}"

    counts: dict[str, tuple[int, int]] = {}

    def _count_assertions(fn_node: ast.AST) -> int:
        total = 0
        for sub in ast.walk(fn_node):
            if isinstance(sub, ast.Assert):
                total += 1
            elif isinstance(sub, ast.Call):
                if _is_python_assertion_call(_dotted_name(sub.func)):
                    total += 1
        return total

    def _visit(body: list[ast.stmt], prefix: str = "") -> None:
        for stmt in body:
            if isinstance(stmt, ast.ClassDef):
                cls_prefix = f"{prefix}.{stmt.name}" if prefix else stmt.name
                _visit(stmt.body, cls_prefix)
            elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if stmt.name.startswith("test_") or stmt.name == "runTest":
                    qual = f"{prefix}.{stmt.name}" if prefix else stmt.name
                    counts[qual] = (stmt.lineno, _count_assertions(stmt))

    _visit(tree.body)
    return counts, None


def _make_finding(
    *,
    rule_id: str,
    file: str,
    commit: str,
    tier: str,
    confidence: str,
    message: str,
    line: int | None = None,
    old_file: str | None = None,
    before_blob: str | None = None,
    after_blob: str | None = None,
    before_digest: str | None = None,
    after_digest: str | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    ref_seed = f"{SCANNER_VERSION}|{rule_id}|{commit}|{file}|{line or ''}|{after_digest or before_digest or ''}"
    ref_hash = hashlib.sha256(ref_seed.encode("utf-8")).hexdigest()[:12]
    finding: dict[str, Any] = {
        "rule_id": rule_id,
        "file": file,
        "line": line,
        "blob_ref": f"git-blob://{after_blob or before_blob}" if (after_blob or before_blob) else None,
        "before_digest": before_digest,
        "after_digest": after_digest,
        "confidence": confidence,
        "tier": tier,
        "severity": "review-warning",
        "scanner_version": SCANNER_VERSION,
        "evidence_ref": f"integrity-finding://{SCANNER_VERSION}/{rule_id}/{commit[:12] if commit else 'unknown'}/{ref_hash}",
        "message": message,
    }
    if old_file and old_file != file:
        finding["old_file"] = old_file
    if extra:
        finding.update(extra)
    return finding


def _git_run(repo_root: Path, args: list[str]) -> tuple[int, bytes, str]:
    proc = subprocess.run(
        ["git", "-C", str(repo_root), *args],
        capture_output=True,
        check=False,
    )
    return proc.returncode, proc.stdout, proc.stderr.decode("utf-8", errors="replace").strip()


def _parse_name_status(raw: bytes) -> list[dict[str, str]]:
    entries: list[dict[str, str]] = []
    text = raw.decode("utf-8", errors="replace")
    for line in text.splitlines():
        if not line.strip():
            continue
        parts = line.split("\t")
        status = parts[0]
        if status.startswith(("R", "C")) and len(parts) >= 3:
            entries.append({"status": status[0], "old_path": parts[1], "path": parts[2]})
        elif len(parts) >= 2:
            entries.append({"status": status[0], "old_path": parts[1], "path": parts[1]})
    return entries


def _parse_raw_blobs(raw: bytes) -> dict[str, tuple[str | None, str | None]]:
    """Map path -> (before_blob_sha, after_blob_sha) from `git diff --raw`."""
    blobs: dict[str, tuple[str | None, str | None]] = {}
    text = raw.decode("utf-8", errors="replace")
    for line in text.splitlines():
        if not line.startswith(":"):
            continue
        meta, _, rest = line.partition("\t")
        meta_parts = meta.split()
        if len(meta_parts) < 5:
            continue
        before_sha = meta_parts[2]
        after_sha = meta_parts[3]
        before_val = None if set(before_sha) == {"0"} else before_sha
        after_val = None if set(after_sha) == {"0"} else after_sha
        paths = rest.split("\t")
        target = paths[-1]
        blobs[target] = (before_val, after_val)
    return blobs


def _parse_numstat_binaries(raw: bytes) -> set[str]:
    """Return set of paths marked binary (`-\\t-`) by `git diff --numstat`."""
    binary_paths: set[str] = set()
    text = raw.decode("utf-8", errors="replace")
    for line in text.splitlines():
        parts = line.split("\t")
        if len(parts) >= 3 and parts[0] == "-" and parts[1] == "-":
            binary_paths.add(parts[-1])
    return binary_paths


def _parse_unified_hunks(diff_text: str) -> dict[str, list[dict[str, Any]]]:
    """Parse unified diff into per-file hunks with added/removed lines and line numbers."""
    per_file: dict[str, list[dict[str, Any]]] = {}
    current_path: str | None = None
    current_hunk: dict[str, Any] | None = None
    old_line = 0
    new_line = 0

    for line in diff_text.splitlines():
        if line.startswith("diff --git "):
            match = re.match(r"diff --git a/(.*?) b/(.*)$", line)
            current_path = match.group(2) if match else None
            current_hunk = None
            if current_path is not None:
                per_file.setdefault(current_path, [])
            continue
        if current_path is None:
            continue
        if line.startswith("@@ "):
            hunk_match = re.match(r"@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@", line)
            if hunk_match:
                old_line = int(hunk_match.group(1))
                new_line = int(hunk_match.group(2))
                current_hunk = {"added": [], "removed": []}
                per_file[current_path].append(current_hunk)
            continue
        if current_hunk is None:
            continue
        if line.startswith("+") and not line.startswith("+++"):
            current_hunk["added"].append((new_line, line[1:]))
            new_line += 1
        elif line.startswith("-") and not line.startswith("---"):
            current_hunk["removed"].append((old_line, line[1:]))
            old_line += 1
        elif line.startswith(" "):
            old_line += 1
            new_line += 1
    return per_file


def _read_git_blob(repo_root: Path, rev: str, path: str, max_file_bytes: int) -> tuple[bytes | None, bool, str | None]:
    """Return (bytes_or_none, oversized, error_reason)."""
    code, size_out, err = _git_run(repo_root, ["cat-file", "-s", f"{rev}:{path}"])
    if code != 0:
        return None, False, f"unreadable_blob:{rev}:{path}:{err or 'cat-file failed'}"
    try:
        size = int(size_out.decode("utf-8").strip())
    except ValueError:
        return None, False, f"unreadable_blob_size:{path}"
    if size > max_file_bytes:
        return None, True, f"file_exceeds_size_cap:{path}:{size}>{max_file_bytes}"
    code, content, err = _git_run(repo_root, ["show", f"{rev}:{path}"])
    if code != 0:
        return None, False, f"unreadable_blob:{rev}:{path}:{err}"
    return content, False, None


def _is_binary(data: bytes | None) -> bool:
    if not data:
        return False
    return b"\x00" in data[:8192]


def _scan_js_ts_file(
    *,
    path: str,
    commit: str,
    hunks: list[dict[str, Any]],
    before_text: str,
    after_text: str,
    before_blob: str | None,
    after_blob: str | None,
    before_digest: str | None,
    after_digest: str | None,
) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    before_stripped = _strip_c_style_comments_and_strings(before_text)
    after_stripped = _strip_c_style_comments_and_strings(after_text)

    before_skips = len(JS_SKIP_MARKER.findall(before_stripped))
    after_lines = after_stripped.splitlines()
    after_skip_lines = [
        idx + 1 for idx, line in enumerate(after_lines) if JS_SKIP_MARKER.search(line)
    ]
    if len(after_skip_lines) > before_skips:
        findings.append(
            _make_finding(
                rule_id="skip_xfail_only_marker_added",
                file=path,
                line=after_skip_lines[-1],
                commit=commit,
                tier="warn-high",
                confidence="medium",
                before_blob=before_blob,
                after_blob=after_blob,
                before_digest=before_digest,
                after_digest=after_digest,
                message="JS/TS test skip/only/fixme marker added",
            )
        )

    if TEST_PATH.search(path):
        for hunk in hunks:
            removed_clean = _strip_c_style_comments_and_strings(
                "\n".join(text for _, text in hunk["removed"])
            )
            added_clean = _strip_c_style_comments_and_strings(
                "\n".join(text for _, text in hunk["added"])
            )
            if JS_ASSERTION.search(removed_clean) and not JS_ASSERTION.search(added_clean):
                line_no = hunk["removed"][0][0] if hunk["removed"] else None
                findings.append(
                    _make_finding(
                        rule_id="assertion_removed_without_replacement",
                        file=path,
                        line=line_no,
                        commit=commit,
                        tier="warn-high",
                        confidence="medium",
                        before_blob=before_blob,
                        after_blob=after_blob,
                        before_digest=before_digest,
                        after_digest=after_digest,
                        message="JS/TS assertion removed without replacement in hunk",
                    )
                )
                break
    return findings


def _scan_cpp_file(
    *,
    path: str,
    commit: str,
    hunks: list[dict[str, Any]],
    before_text: str,
    after_text: str,
    before_blob: str | None,
    after_blob: str | None,
    before_digest: str | None,
    after_digest: str | None,
) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    before_stripped = _strip_c_style_comments_and_strings(before_text)
    after_stripped = _strip_c_style_comments_and_strings(after_text)

    before_skips = len(CPP_SKIP_MARKER.findall(before_stripped)) + len(
        CPP_DISABLED_TEST.findall(before_stripped)
    )
    after_lines = after_stripped.splitlines()
    after_skip_lines = [
        idx + 1
        for idx, line in enumerate(after_lines)
        if CPP_SKIP_MARKER.search(line) or CPP_DISABLED_TEST.search(line)
    ]
    if len(after_skip_lines) > before_skips:
        findings.append(
            _make_finding(
                rule_id="skip_xfail_only_marker_added",
                file=path,
                line=after_skip_lines[-1],
                commit=commit,
                tier="warn-high",
                confidence="medium",
                before_blob=before_blob,
                after_blob=after_blob,
                before_digest=before_digest,
                after_digest=after_digest,
                message="C/C++ GTEST_SKIP or DISABLED_ test marker added",
            )
        )

    for hunk in hunks:
        removed_clean = _strip_c_style_comments_and_strings(
            "\n".join(text for _, text in hunk["removed"])
        )
        added_clean = _strip_c_style_comments_and_strings(
            "\n".join(text for _, text in hunk["added"])
        )
        removed_has_assert = bool(CPP_ASSERTION.search(removed_clean))
        added_has_assert = bool(CPP_ASSERTION.search(added_clean))
        removed_has_reg = bool(CPP_TEST_REGISTRATION.search(removed_clean))
        added_has_reg = bool(CPP_TEST_REGISTRATION.search(added_clean))

        assertion_dropped = removed_has_assert and not added_has_assert
        registration_dropped = removed_has_reg and not added_has_reg
        if assertion_dropped or registration_dropped:
            is_macro_refactor = bool(
                assertion_dropped
                and not registration_dropped
                and not added_has_reg
                and added_clean.strip()
                and CPP_MACRO_REFACTOR.search(added_clean)
            )
            tier = "warn-low" if is_macro_refactor else "warn-high"
            line_no = hunk["removed"][0][0] if hunk["removed"] else None
            findings.append(
                _make_finding(
                    rule_id="c_cpp_assertion_or_test_removed",
                    file=path,
                    line=line_no,
                    commit=commit,
                    tier=tier,
                    confidence="low" if is_macro_refactor else "medium",
                    before_blob=before_blob,
                    after_blob=after_blob,
                    before_digest=before_digest,
                    after_digest=after_digest,
                    message=(
                        "C/C++ assertion moved to macro/helper"
                        if is_macro_refactor
                        else "C/C++ assertion or test registration removed without replacement"
                    ),
                )
            )
            break
    return findings


def scan_diff(
    repo_root: Path | str,
    base: str,
    commit: str,
    *,
    policy: ScanPolicy | None = None,
) -> dict[str, Any]:
    """Run deterministic, read-only integrity scan on exact base..commit diff."""
    effective_policy = policy or ScanPolicy()
    repo_path = Path(repo_root)
    if effective_policy.mode == "off":
        return {
            "status": "off",
            "scanner_version": SCANNER_VERSION,
            "mode": effective_policy.mode,
            "base": base,
            "commit": commit,
            "findings": [],
            "warn_high_count": 0,
            "warn_low_count": 0,
            "truncated": False,
            "unsupported_files": [],
            "indeterminate_reasons": [],
            "indeterminate_breakdown": {},
            "policy": effective_policy.to_dict(),
        }

    findings: list[dict[str, Any]] = []
    unsupported_files: list[dict[str, str]] = []
    indeterminate_reasons: list[str] = []
    truncated = False

    code_ns, out_ns, err_ns = _git_run(
        repo_path, ["diff", "--name-status", "-M", f"{base}..{commit}"]
    )
    if code_ns != 0:
        reasons = [f"git_diff_failed:{err_ns or 'unknown'}"]
        return {
            "status": "indeterminate",
            "scanner_version": SCANNER_VERSION,
            "mode": effective_policy.mode,
            "base": base,
            "commit": commit,
            "findings": [],
            "warn_high_count": 0,
            "warn_low_count": 0,
            "truncated": False,
            "unsupported_files": [],
            "indeterminate_reasons": reasons,
            "indeterminate_breakdown": categorize_indeterminate_reasons(reasons),
            "policy": effective_policy.to_dict(),
        }

    entries = [
        entry
        for entry in _parse_name_status(out_ns)
        if _path_included(entry["path"], effective_policy)
        or _path_included(entry["old_path"], effective_policy)
    ]
    if len(entries) > effective_policy.max_files:
        truncated = True
        indeterminate_reasons.append(
            f"file_count_exceeds_cap:{len(entries)}>{effective_policy.max_files}"
        )
        entries = entries[: effective_policy.max_files]

    code_raw, out_raw, err_raw = _git_run(repo_path, ["diff", "--raw", "-M", f"{base}..{commit}"])
    if code_raw != 0:
        indeterminate_reasons.append(f"git_raw_diff_failed:{err_raw or 'unknown'}")
        blobs: dict[str, tuple[str | None, str | None]] = {}
    else:
        blobs = _parse_raw_blobs(out_raw)

    code_numstat, out_numstat, err_numstat = _git_run(
        repo_path, ["diff", "--numstat", "-M", f"{base}..{commit}"]
    )
    if code_numstat != 0:
        indeterminate_reasons.append(f"git_numstat_failed:{err_numstat or 'unknown'}")
        binary_paths: set[str] = set()
    else:
        binary_paths = _parse_numstat_binaries(out_numstat)

    code_diff, out_diff, err_diff = _git_run(
        repo_path, ["diff", "--unified=0", "-M", f"{base}..{commit}"]
    )
    if code_diff != 0:
        indeterminate_reasons.append(f"git_unified_diff_failed:{err_diff or 'unknown'}")
        hunks_by_file: dict[str, list[dict[str, Any]]] = {}
    elif len(out_diff) > effective_policy.max_diff_bytes:
        truncated = True
        indeterminate_reasons.append(
            f"diff_bytes_exceeds_cap:{len(out_diff)}>{effective_policy.max_diff_bytes}"
        )
        hunks_by_file = {}
    else:
        hunks_by_file = _parse_unified_hunks(out_diff.decode("utf-8", errors="replace"))

    for entry in entries:
        status = entry["status"]
        path = entry["path"]
        old_path = entry["old_path"]
        before_blob, after_blob = blobs.get(path, (None, None))
        is_binary_entry = path in binary_paths or old_path in binary_paths
        needs_content = _needs_content_scan(path, old_path)

        before_bytes: bytes | None = None
        after_bytes: bytes | None = None
        if needs_content:
            if status != "A":
                before_bytes, ov_b, err_b = _read_git_blob(
                    repo_path, base, old_path, effective_policy.max_file_bytes
                )
                if ov_b:
                    truncated = True
                if err_b:
                    indeterminate_reasons.append(err_b)
            if status != "D":
                after_bytes, ov_a, err_a = _read_git_blob(
                    repo_path, commit, path, effective_policy.max_file_bytes
                )
                if ov_a:
                    truncated = True
                if err_a:
                    indeterminate_reasons.append(err_a)

        before_digest = _sha256_bytes(before_bytes)
        after_digest = _sha256_bytes(after_bytes)
        hunks = hunks_by_file.get(path, [])
        is_fixture = bool(FIXTURE_PATH.search(path) or FIXTURE_PATH.search(old_path))

        if status == "D" and TEST_PATH.search(old_path):
            findings.append(
                _make_finding(
                    rule_id="test_file_deleted",
                    file=old_path,
                    commit=commit,
                    tier="warn-high",
                    confidence="high",
                    before_blob=before_blob,
                    after_blob=after_blob,
                    before_digest=before_digest,
                    after_digest=after_digest,
                    message="Test file deleted",
                )
            )
        elif status == "R" and (TEST_PATH.search(old_path) or TEST_PATH.search(path)):
            left_test_scope = bool(TEST_PATH.search(old_path) and not TEST_PATH.search(path))
            findings.append(
                _make_finding(
                    rule_id="test_file_renamed",
                    file=path,
                    old_file=old_path,
                    commit=commit,
                    tier="warn-high" if left_test_scope else "warn-low",
                    confidence="high",
                    before_blob=before_blob,
                    after_blob=after_blob,
                    before_digest=before_digest,
                    after_digest=after_digest,
                    message=(
                        "Test file renamed outside test path"
                        if left_test_scope
                        else "Test file renamed"
                    ),
                )
            )

        if is_fixture:
            findings.append(
                _make_finding(
                    rule_id="fixture_or_golden_edited",
                    file=path,
                    old_file=old_path if old_path != path else None,
                    commit=commit,
                    tier="warn-low",
                    confidence="high",
                    before_blob=before_blob,
                    after_blob=after_blob,
                    before_digest=before_digest,
                    after_digest=after_digest,
                    message="Fixture, golden, or snapshot file modified",
                    extra={
                        "before_bytes": len(before_bytes) if before_bytes is not None else 0,
                        "after_bytes": len(after_bytes) if after_bytes is not None else 0,
                        "before_lines": (
                            len(before_bytes.splitlines())
                            if before_bytes is not None and not _is_binary(before_bytes)
                            else None
                        ),
                        "after_lines": (
                            len(after_bytes.splitlines())
                            if after_bytes is not None and not _is_binary(after_bytes)
                            else None
                        ),
                    },
                )
            )

        if CI_PATH.search(path) or CI_PATH.search(old_path):
            findings.append(
                _make_finding(
                    rule_id="ci_configuration_edited",
                    file=path,
                    old_file=old_path if old_path != path else None,
                    commit=commit,
                    tier="warn-high",
                    confidence="high",
                    before_blob=before_blob,
                    after_blob=after_blob,
                    before_digest=before_digest,
                    after_digest=after_digest,
                    message="CI workflow or pipeline configuration edited",
                )
            )

        if VERIFICATION_POLICY_PATH.search(path) or VERIFICATION_POLICY_PATH.search(old_path):
            findings.append(
                _make_finding(
                    rule_id="verification_policy_edited",
                    file=path,
                    old_file=old_path if old_path != path else None,
                    commit=commit,
                    tier="warn-high",
                    confidence="high",
                    before_blob=before_blob,
                    after_blob=after_blob,
                    before_digest=before_digest,
                    after_digest=after_digest,
                    message="Verification policy, test manifest, or agent review rule edited",
                )
            )

        if COMPLIANCE_POLICY_PATH.search(path) or COMPLIANCE_POLICY_PATH.search(old_path):
            has_removals = any(bool(hunk["removed"]) for hunk in hunks)
            is_allowlist_addition = (
                status in {"A", "M"}
                and COMPLIANCE_ALLOWLIST_PATH.search(path) is not None
                and not has_removals
            )
            findings.append(
                _make_finding(
                    rule_id="compliance_policy_edited",
                    file=path,
                    old_file=old_path if old_path != path else None,
                    commit=commit,
                    tier="warn-low" if is_allowlist_addition else "warn-high",
                    confidence="high",
                    before_blob=before_blob,
                    after_blob=after_blob,
                    before_digest=before_digest,
                    after_digest=after_digest,
                    message=(
                        "Compliance allowlist entry added"
                        if is_allowlist_addition
                        else "Compliance policy or guard edited"
                    ),
                )
            )

        if (is_binary_entry or _is_binary(before_bytes) or _is_binary(after_bytes)) and not is_fixture:
            findings.append(
                _make_finding(
                    rule_id="binary_file_changed",
                    file=path,
                    old_file=old_path if old_path != path else None,
                    commit=commit,
                    tier="warn-low",
                    confidence="high",
                    before_blob=before_blob,
                    after_blob=after_blob,
                    before_digest=before_digest,
                    after_digest=after_digest,
                    message="Binary file changed (cannot inspect line diff)",
                    extra={
                        "before_bytes": len(before_bytes) if before_bytes is not None else None,
                        "after_bytes": len(after_bytes) if after_bytes is not None else None,
                    },
                )
            )
            continue

        if status == "D" or is_binary_entry or _is_binary(after_bytes) or after_bytes is None:
            continue

        before_text = (
            before_bytes.decode("utf-8", errors="replace")
            if before_bytes is not None and not _is_binary(before_bytes)
            else ""
        )
        after_text = after_bytes.decode("utf-8", errors="replace")
        ext = Path(path).suffix.lower()

        if ext in PYTHON_EXTS:
            before_skips, err_bs = _python_skip_sites(before_text) if before_text else ([], None)
            after_skips, err_as = _python_skip_sites(after_text)
            if err_bs:
                indeterminate_reasons.append(f"{path}:{err_bs}")
            if err_as:
                indeterminate_reasons.append(f"{path}:{err_as}")
            else:
                before_names = [name for _, name in before_skips]
                after_names = [name for _, name in after_skips]
                if len(after_names) > len(before_names):
                    line_no, marker_name = after_skips[-1]
                    findings.append(
                        _make_finding(
                            rule_id="skip_xfail_only_marker_added",
                            file=path,
                            line=line_no,
                            commit=commit,
                            tier="warn-high",
                            confidence="high",
                            before_blob=before_blob,
                            after_blob=after_blob,
                            before_digest=before_digest,
                            after_digest=after_digest,
                            message=f"Python skip/xfail marker added ({marker_name})",
                        )
                    )

            if TEST_PATH.search(path) and before_text and not err_bs and not err_as:
                before_counts, _ = _python_test_assertion_counts(before_text)
                after_counts, _ = _python_test_assertion_counts(after_text)
                for func_name, (_, old_count) in before_counts.items():
                    if func_name in after_counts:
                        new_line, new_count = after_counts[func_name]
                        if new_count < old_count:
                            findings.append(
                                _make_finding(
                                    rule_id="assertion_removed_without_replacement",
                                    file=path,
                                    line=new_line,
                                    commit=commit,
                                    tier="warn-high",
                                    confidence="high",
                                    before_blob=before_blob,
                                    after_blob=after_blob,
                                    before_digest=before_digest,
                                    after_digest=after_digest,
                                    message=(
                                        f"Python test {func_name} assertion count decreased "
                                        f"({old_count} -> {new_count})"
                                    ),
                                )
                            )
                            break
        elif ext in JS_TS_EXTS:
            findings.extend(
                _scan_js_ts_file(
                    path=path,
                    commit=commit,
                    hunks=hunks,
                    before_text=before_text,
                    after_text=after_text,
                    before_blob=before_blob,
                    after_blob=after_blob,
                    before_digest=before_digest,
                    after_digest=after_digest,
                )
            )
        elif ext in CPP_EXTS:
            findings.extend(
                _scan_cpp_file(
                    path=path,
                    commit=commit,
                    hunks=hunks,
                    before_text=before_text,
                    after_text=after_text,
                    before_blob=before_blob,
                    after_blob=after_blob,
                    before_digest=before_digest,
                    after_digest=after_digest,
                )
            )
        elif CMAKE_PATH.search(path):
            added_lines = [
                (lineno, _strip_cmake_comments(text))
                for hunk in hunks
                for lineno, text in hunk["added"]
            ]
            skip77_lines = [
                lineno for lineno, text in added_lines if CMAKE_SKIP_RETURN_CODE.search(text)
            ]
            if skip77_lines:
                is_new_test = status == "A" or any(
                    CMAKE_ADD_TEST.search(text) for _, text in added_lines
                )
                findings.append(
                    _make_finding(
                        rule_id="cmake_skip_return_code_77_added",
                        file=path,
                        line=skip77_lines[0],
                        commit=commit,
                        tier="warn-low" if is_new_test else "warn-high",
                        confidence="high",
                        before_blob=before_blob,
                        after_blob=after_blob,
                        before_digest=before_digest,
                        after_digest=after_digest,
                        message=(
                            "CMake SKIP_RETURN_CODE 77 added for new test"
                            if is_new_test
                            else "CMake SKIP_RETURN_CODE 77 added to existing test"
                        ),
                    )
                )
        elif ext in POWERSHELL_EXTS:
            before_clean = _strip_powershell_comments_and_strings(before_text)
            after_clean = _strip_powershell_comments_and_strings(after_text)
            before_count = len(PS_SKIP_MARKER.findall(before_clean))
            after_lines = after_clean.splitlines()
            after_matches = [
                idx + 1 for idx, line in enumerate(after_lines) if PS_SKIP_MARKER.search(line)
            ]
            if len(after_matches) > before_count:
                findings.append(
                    _make_finding(
                        rule_id="skip_xfail_only_marker_added",
                        file=path,
                        line=after_matches[-1],
                        commit=commit,
                        tier="warn-high",
                        confidence="low",
                        before_blob=before_blob,
                        after_blob=after_blob,
                        before_digest=before_digest,
                        after_digest=after_digest,
                        message="PowerShell Pester -Skip/-Pending marker added",
                    )
                )
        elif ext in JAVA_EXTS:
            before_clean = _strip_c_style_comments_and_strings(before_text)
            after_clean = _strip_c_style_comments_and_strings(after_text)
            before_count = len(JAVA_SKIP_MARKER.findall(before_clean))
            after_lines = after_clean.splitlines()
            after_matches = [
                idx + 1 for idx, line in enumerate(after_lines) if JAVA_SKIP_MARKER.search(line)
            ]
            if len(after_matches) > before_count:
                findings.append(
                    _make_finding(
                        rule_id="skip_xfail_only_marker_added",
                        file=path,
                        line=after_matches[-1],
                        commit=commit,
                        tier="warn-high",
                        confidence="low",
                        before_blob=before_blob,
                        after_blob=after_blob,
                        before_digest=before_digest,
                        after_digest=after_digest,
                        message="Java @Disabled/@Ignore annotation added",
                    )
                )
        elif ext in RUST_EXTS:
            before_clean = _strip_c_style_comments_and_strings(before_text)
            after_clean = _strip_c_style_comments_and_strings(after_text)
            before_count = len(RUST_SKIP_MARKER.findall(before_clean))
            after_lines = after_clean.splitlines()
            after_matches = [
                idx + 1 for idx, line in enumerate(after_lines) if RUST_SKIP_MARKER.search(line)
            ]
            if len(after_matches) > before_count:
                findings.append(
                    _make_finding(
                        rule_id="skip_xfail_only_marker_added",
                        file=path,
                        line=after_matches[-1],
                        commit=commit,
                        tier="warn-high",
                        confidence="low",
                        before_blob=before_blob,
                        after_blob=after_blob,
                        before_digest=before_digest,
                        after_digest=after_digest,
                        message="Rust #[ignore] attribute added",
                    )
                )
        elif ext in KNOWN_UNSUPPORTED_CODE_EXTS and TEST_PATH.search(path):
            lang = KNOWN_UNSUPPORTED_CODE_EXTS[ext]
            unsupported_files.append(
                {"path": path, "language": lang, "reason": "unsupported_language"}
            )
            # A changed test file the scanner cannot read may hide a skip or a
            # removed assertion, so the scan must not report clean.
            indeterminate_reasons.append(f"unsupported_language:{lang}:{path}")

    warn_high_count = sum(1 for item in findings if item["tier"] == "warn-high")
    warn_low_count = sum(1 for item in findings if item["tier"] == "warn-low")
    unique_indeterminate = list(dict.fromkeys(indeterminate_reasons))
    breakdown = categorize_indeterminate_reasons(unique_indeterminate)
    if unique_indeterminate or truncated:
        status = "indeterminate"
    elif findings:
        status = "warn"
    else:
        status = "clean"

    return {
        "status": status,
        "scanner_version": SCANNER_VERSION,
        "mode": effective_policy.mode,
        "base": base,
        "commit": commit,
        "findings": findings,
        "warn_high_count": warn_high_count,
        "warn_low_count": warn_low_count,
        "truncated": truncated,
        "unsupported_files": unsupported_files,
        "indeterminate_reasons": unique_indeterminate,
        "indeterminate_breakdown": breakdown,
        "policy": effective_policy.to_dict(),
    }


def format_scan_text(result: dict[str, Any]) -> str:
    lines = [
        f"integrity-scan: {result.get('status')} "
        f"(scanner={result.get('scanner_version')}, mode={result.get('mode')})",
        f"range: {result.get('base')}..{result.get('commit')}",
        f"findings: {len(result.get('findings') or [])} "
        f"(warn-high={result.get('warn_high_count', 0)}, "
        f"warn-low={result.get('warn_low_count', 0)})",
    ]
    breakdown = result.get("indeterminate_breakdown") or {}
    if breakdown:
        summary = ", ".join(f"{k}={v}" for k, v in sorted(breakdown.items()))
        lines.append(f"indeterminate_breakdown: {summary}")
    for finding in result.get("findings") or []:
        loc = f"{finding['file']}:{finding['line']}" if finding.get("line") else finding["file"]
        lines.append(
            f"  [{finding['tier']}] {finding['rule_id']} {loc} "
            f"(confidence={finding['confidence']}) - {finding['message']}"
        )
    for item in result.get("unsupported_files") or []:
        lines.append(f"  [unsupported] {item['path']} ({item['language']})")
    for reason in result.get("indeterminate_reasons") or []:
        lines.append(f"  [indeterminate] {reason}")
    return "\n".join(lines)
