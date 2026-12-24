"""One bounded streaming read of a worker job's output: usage, tool calls, behaviour.

A job directory holds one output.jsonl to which every attempt of the job
appends (in-place retries, automatic resumes, background resumes), so one
file can hold several provider sessions. Rows are newline-delimited JSON in
three shapes, recognised per row:

- Codex exec --json (also Codex-compatible gateways): thread.started, turn.*
  and item.* rows. turn.completed.usage is one turn's usage and the job's
  usage is the sum over its turns.
- Claude stream-json: system/init, assistant rows that carry message.usage
  per API call, and one result row per run whose usage covers that run. The
  per-message sum stands in only for a run that ended without a result usage.
- agy stream-json: init, step_update and result rows. A result's usage is
  cumulative for its conversation, so the last report per conversation is
  taken, never the sum of them.

Anything else on a line (provider stderr, wrapper banners) is counted and
skipped. read_output streams a file line by line and never holds it whole;
worker_dispatch.Capture feeds the same Trace while the job runs.

Tokens are kept as each adapter reports them and named by what they count.
Codex includes cached input in input_tokens; Claude and agy report it beside
input_tokens. prompt_tokens is everything sent to the model, cached or not;
total_tokens is prompt_tokens plus the output (reasoning is normally part of
output_tokens, and an adapter that reports more reasoning than output counts
it separately, so the larger of the two is used); cache_hit_ratio is
cached_input_tokens / prompt_tokens. A failed turn reports no usage and is
never counted as zero.

Rows the trace never reads (item.started, reasoning) are not parsed, which
removes more than half of a Codex log's rows, and the state kept is bounded
at any size.

The same rows also record what the job read (Trace.reads): the files its
commands and the adapter's editor opened, the Continuity MCP calls it made,
the skills it loaded and the rule ids its packet delivered. reads_summary
keeps a bounded form of it beside the usage.
"""

from __future__ import annotations

import hashlib
import json
import posixpath
import re
import statistics
from collections import deque
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import diagnostics

SCHEMA = "context.job-trace/v1alpha1"
USAGE_SCHEMA = "context.job-usage/v1alpha1"
AGGREGATE_SCHEMA = "context.worker-usage/v1alpha1"
OUTPUT_FILE = "output.jsonl"
OUTPUT_GLOB = "output*.jsonl"
# Capture stops writing the job log at this size; a larger read means it was cut.
LOG_CAP_BYTES = 16 * 1024 * 1024
MAX_LINE_BYTES = 2 * 1024 * 1024
MAX_TEXT = 240
MAX_IDENTITY = 2000
MAX_CALLS = 200
MAX_FILES = 400
MAX_ERRORS = 40
MAX_TURNS = 64
MAX_TRACKED = 4096
MAX_DIAGNOSTICS = 20
REPEATED_FAILURES = 3
TOOL_LOOP = 5
ENDED = ("completed", "failed", "interrupted", "blocked", "lost")
MAX_ANSWER_MODELS = 8
# Claude stop reasons that leave the work undone, whatever is_error says:
# the failure class and what the controller is told. Other reasons, unknown
# ones included, are only recorded.
STOP_FAILURES = {
    "refusal": (
        "model-refusal",
        "模型拒绝回答，任务没有完成；不会自动重试，请调整任务内容或改派其他模型。",
    ),
    "model_context_window_exceeded": (
        "context-window-exceeded",
        "模型上下文窗口已用完，回答被截断，任务没有完成；请拆小任务或换新会话继续。",
    ),
}

# A row's type is read from its first bytes, before anything is parsed.
HEAD_BYTES = 256
_KIND = re.compile(r'"(?:type|event)":\s*"([a-z_.]+)"')
TOKEN_KINDS = (
    "input_tokens",
    "cached_input_tokens",
    "cache_write_input_tokens",
    "output_tokens",
    "reasoning_output_tokens",
)
# Adapter field -> normalised kind. Codex reports reasoning inside output.
_FIELDS = {
    "codex": {kind: kind for kind in TOKEN_KINDS},
    "claude": {
        "input_tokens": "input_tokens",
        "cached_input_tokens": "cache_read_input_tokens",
        "cache_write_input_tokens": "cache_creation_input_tokens",
        "output_tokens": "output_tokens",
    },
    "agy": {
        "input_tokens": "input_tokens",
        "cached_input_tokens": "cache_read_tokens",
        "cache_write_input_tokens": "cache_write_tokens",
        "output_tokens": "output_tokens",
        "reasoning_output_tokens": "thinking_tokens",
    },
}
# Whether an adapter's input_tokens already contains its cached input.
_CACHED_IN_INPUT = {"codex": True, "claude": False, "agy": False}
_AGY_EVENTS = {"init", "step_update", "result"}
_AGY_EDITORS = {"write_file", "edit_file", "replace_file_content", "multi_replace_file_content"}
_CODEX_ITEMS = {
    "command_execution",
    "file_change",
    "mcp_tool_call",
    "web_search",
    "collab_tool_call",
    "error",
}
_CLAUDE_EDITORS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}
# A shell wrapper: its program, options, a -c flag and the command string.
_SHELL_PREFIX = re.compile(r"^\s*(?P<shell>\S+)\s+(?:-\w+\s+)*-\w*c\w*\s*", re.S)
_SHELLS = {"sh", "bash", "zsh", "dash", "ksh", "fish"}
# One shell word: quoted strings, escapes and plain characters joined; ; & and
# | stand alone, so a command can be cut where the shell would cut it.
_WORD = re.compile(r"""(?:'[^']*'|"(?:[^"\\]|\\.)*"|\\.|[^\s' "\\|&;])+|[|&;]""")
_OPERATORS = {
    ";", "&", "|",
    # A control keyword starts the command it guards (if nice node x.test.ts).
    "if", "then", "else", "elif", "fi", "do", "done", "while", "until", "for",
    "case", "esac", "{", "}", "(", ")", "!",
}
_OPERATOR_CHAR = re.compile(r"[;&|]")
_COMMAND_CHARS = 2000
_COMMAND_WORDS = 256
_READ_CHARS = 4000
_SLEEP = re.compile(r"(?i)(?:^|[\s;&|(])(?:sleep\s+[.0-9]|start-sleep\b|timeout\s+/t\s)")
_SEGMENT_COUNT = 40
_PATCH_FILES = re.compile(r"^\*\*\* (?:Add|Update|Delete) File: (.+)$", re.M)
_AGY_EXIT = re.compile(r"Command exited with code (-?\d+)\.")
_AGY_STAMP = re.compile(r"(?:(?:Created|Completed) At: [^\n]*\n)+")
_RESULT_EXIT = re.compile(r"(?:Exit code|exited with code)\s*(-?\d+)")
_ENV_ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_NUMERIC = re.compile(r"^\d+(?:\.\d+)*[smhd]?$")
_EXTENSION = re.compile(r"\.[A-Za-z0-9]{1,6}$")
_RETRY = re.compile(r".+-retry-(\d+)")
_PYTHON = re.compile(r"(?:python[\d.]*|pypy3?)")
_DOC_SUFFIX = (".md", ".markdown", ".rst", ".txt", ".adoc")
_DOC_NAMES = ("readme", "changelog", "license", "licence", "notice", "copying")
# What a worker writes about a run rather than as the change itself.
_EVIDENCE_NAMES = ("verification", "report", "evidence", "result", "results", "summary")
_DATA_SUFFIX = (".json", ".txt", ".log", ".jsonl", ".csv", ".tsv")
# Files without an extension that are code or configuration; any other is
# a marker, a note or a licence (STOP, README, LICENSE).
_CODE_NAMES = {
    "makefile", "dockerfile", "jenkinsfile", "vagrantfile", "procfile", "justfile",
    "rakefile", "gemfile", "build", "pkgbuild", "workspace", "owners",
}
_SCRIPT = re.compile(r"\.(?:sh|bash|py|js|mjs|cjs|ts|tsx|jsx|rb|pl|php|ps1|cmd|bat)$")
_TEST_FILE = re.compile(
    r"(?:^|/)(?:test_[^/]*\.(?:py|cpp|cc|c|hpp|rs|go|rb|java|kt|swift|m|mm)|"
    r"[^/]*_test\.(?:py|go|rs|rb)|[^/]*\.(?:test|spec)\.[tj]sx?|"
    r"test-[^/]*\.mjs)$"
)
_TEST_DIR = re.compile(r"(?:^|/)(?:tests?|e2e|__tests__|specs?)/")
_CHECK_DIR = re.compile(r"(?:^|/)(?:compliance|checks?|guards?|linters?|verification)/")
# A program or script is known by the first telling word of its name.
_NAME_TEST = {"test", "tests", "smoke", "spec", "specs", "e2e"}
_NAME_CHECK = {"check", "checks", "verify", "lint", "validate", "ci", "guard", "guards"}
# A package script is named freely (test:flow, typecheck, ci:full): looked for inside.
_SCRIPT_TEST = re.compile(r"test|spec|e2e")
_SCRIPT_CHECK = re.compile(r"check|lint|verif|ci")
# What a package manager does itself; a script follows these or replaces them.
_PACKAGE_VERBS = {
    "install", "i", "ci", "add", "remove", "rm", "uninstall", "update", "upgrade",
    "outdated", "audit", "fix", "publish", "init", "link", "unlink", "pack", "prune",
    "dedupe", "clean", "cache", "config", "login", "logout", "create", "patch", "fetch",
    "import", "help", "setup", "rebuild",
}
_CHECK_SUBCOMMAND = {"test", "check", "verify", "lint", "validate"}
_TEST_GOALS = {"test", "nextest", "integration-test", "surefire:test", "failsafe:integration-test"}
_BUILD_SUBCOMMAND = {"build", "assemble", "package", "compile", "install"}
# What a build system's goal does, wherever it follows the program's options.
_GOALS = {
    **dict.fromkeys(_BUILD_SUBCOMMAND, "build"),
    **dict.fromkeys(_CHECK_SUBCOMMAND | {"vet", "clippy"}, "check"),
    **dict.fromkeys(_TEST_GOALS, "test"),
}
_BUILD_SYSTEMS = {"mvn", "mvnw", "gradle", "gradlew", "dotnet", "deno", "make", "swift", "bazel", "cargo", "go"}
_BUILD_PROGRAMS = {"xcodebuild", "msbuild", "ninja", "scons"}
# A redirection and the word after it name a file, not a command.
_REDIRECT = re.compile(r"^\d*[<>]&?&?$|^\d*[<>]&?&?\S+$")
_WRAPPERS = {
    "env", "time", "nohup", "exec", "nice", "ionice", "command", "sudo", "npx", "bunx",
    "export", "set", "unset", "local", "declare", "readonly", "shift", "umask",
}
# Programs whose own arguments come before the command they run: how many
# leading non-option arguments are theirs, and the options that take a value.
_LEAD_ARGUMENTS = {"flock": 1, "timeout": 1, "ssh": 1, "sudo": 0}
_VALUE_OPTIONS = {
    "flock": {"-w", "--timeout", "-E", "--conflict-exit-code", "-s", "--sleep"},
    "timeout": {"-k", "--kill-after-duration", "-s", "--signal", "-o", "--output"},
    "ssh": {"-b", "-c", "-D", "-e", "-F", "-I", "-i", "-J", "-L", "-l", "-m", "-o", "-p", "-R"},
    "sudo": {"-C", "-D", "-g", "-h", "-p", "-r", "-T", "-t", "-U", "-u"},
}
_RUN_LEADS = {"uv", "poetry", "pipenv", "pipx", "bundle"}
_INTERPRETERS = {"python", "python3", "node", "ruby", "perl", "php", "sh", "bash", "zsh"}
# Programs that may be followed by a test file on the command line.
_LAUNCHERS = _INTERPRETERS | {
    "ts-node", "tsx", "deno", "bun", "pytest", "vitest", "jest",
    "g++", "gcc", "clang", "clang++", "cc", "c++", "zig", "rustc", "javac",
}
# Programs that run the file named right after them.
_EXECUTORS = _INTERPRETERS | _SHELLS | _WRAPPERS | {
    "java", "dotnet", "source", ".", "systemd-run",
    "powershell", "pwsh", "cmd", "wsl", "docker", "podman", "wine", "mono",
}
# Programs that take a file, a pattern or prose as an argument: they never run
# what follows them, and a quoted argument of theirs is not a command.
_READERS = {
    "cat", "less", "more", "head", "tail", "wc", "ls", "stat", "file", "diff", "patch",
    "grep", "egrep", "fgrep", "rg", "ag", "ack", "sed", "awk", "gawk", "sort", "uniq",
    "cut", "tr", "xargs", "find", "jq", "yq", "echo", "printf", "tee", "curl", "wget",
    "git", "scp", "cp", "mv", "rm", "ln", "mkdir", "chmod", "touch", "install", "tar",
    "zip", "unzip", "gzip", "md5sum", "sha256sum", "codex", "code", "vim", "vi", "nano",
    "emacs", "open", "xdg-open", "clang-format", "clang-tidy", "prettier", "black",
    "isort", "autopep8", "rustfmt", "gofmt",
}
_BUILTINS = {
    "cd", "export", "set", "unset", "source", ".", "pushd", "popd", "eval", "exec",
    "if", "for", "while", "until", "test", "[",
}
_STDIN_RUNNERS = {"ssh", "sudo", "su", "doas"}
# Options that only a test or a check passes; _parts leaves a word for them.
_TEST_FLAGS = ("--gtest_filter", "--run-tests", "--smoke")
_TEST_FLAG = "\0test"
_SYNTAX_FLAG = "\0syntax"
_CONFIG_FLAG = "\0config"
_FLAG_WORDS = {"--check": "check", "--verify": "verify", "--lint": "lint", "--self-check": "check"}
_DRY_FLAGS = ("--dry-run", "--Werror")
_CONFIG_FLAGS = {"-S", "-B", "-D", "-G", "-P"}
# Formatters check only when asked to; otherwise they rewrite the files.
_FORMATTERS = {"rustfmt", "gofmt", "black", "prettier", "shfmt", "stylua", "taplo"}
_SINGLE_RUNNERS = {
    "pytest": "test",
    "py.test": "test",
    "jest": "test",
    "vitest": "test",
    "tox": "test",
    "ctest": "test",
    "unittest": "test",
    "py_compile": "check",
    "compileall": "check",
    "ruff": "check",
    "mypy": "check",
    "pyright": "check",
    "pylint": "check",
    "eslint": "check",
    "shellcheck": "check",
    "flake8": "check",
    "tsc": "check",
    "clippy-driver": "check",
    "pre-commit": "check",
}


# ------------------------------------------------------------------- reads
# What a job's calls read, kept on the same pass as usage. A shell command
# names a file by its program (cat, sed -n, head, tail, rg, git show ...);
# any other program may name a path in a commit message, a redirection or a
# test run, which is not a read. An adapter's own reader (agy read_file,
# Claude Read) reports the path directly. Continuity MCP calls are counted by
# tool, a skill by the SKILL.md it reads or by the adapter's skill event.

READS_SCHEMA = "context.job-reads/v1alpha1"
# A job's stored summary keeps this many distinct paths, tools, skills and
# rule ids; what does not fit is counted, never silently dropped.
MAX_READ_PATHS = 60
MAX_READ_TRACKED = 2000
MAX_READ_TOOLS = 64
MAX_SKILLS = 32
MAX_RULES = 128
MAX_ATTACHMENTS = 16
MAX_VARIABLES = 64
READ_CHARS = 20000
READ_WORDS = 2000
# The project rulebook files, named at any depth (.continuity/MASTER.md).
RULEBOOK = ("agents.md", "claude.md", "master.md", "status.md")
# Text a worker can open under docs/; a font or an image there is not a document.
DOCUMENT_SUFFIXES = (
    ".md", ".markdown", ".rst", ".txt", ".adoc", ".html", ".htm",
    ".csv", ".tsv", ".json", ".yaml", ".yml", ".toml",
)
_READ_PROGRAMS = {
    **dict.fromkeys(("cat", "bat", "batcat", "less", "more", "nl"), "read"),
    **dict.fromkeys(("head", "tail", "sed", "awk", "gawk"), "read"),
    **dict.fromkeys(("rg", "grep", "egrep", "fgrep", "ag", "ack"), "search"),
}
# Options whose value is the next word, so that the value is never a file.
_SEARCH_VALUES = {
    "-e", "-f", "-g", "-t", "-T", "-m", "-A", "-B", "-C", "-j", "-r", "-M",
    "--regexp", "--file", "--glob", "--type", "--type-not", "--max-count",
    "--after-context", "--before-context", "--context", "--threads",
    "--replace", "--encoding", "--max-columns", "--max-depth",
    "--ignore-file", "--pre", "--pre-glob", "--path-separator",
    "--field-context-separator", "--field-match-separator", "--type-add",
    "--include", "--exclude", "--exclude-dir", "--label", "--binary-files",
    "--devices", "--directories", "--tab", "--ignore-dir", "--ignore",
    "--match", "--file-search-regex", "--workers", "--output",
}
_READ_VALUES = {
    **dict.fromkeys(("rg", "grep", "egrep", "fgrep", "ag", "ack"), _SEARCH_VALUES),
    **dict.fromkeys(
        ("bat", "batcat"),
        {
            "-n", "-r", "-H", "-l", "-m", "-d", "-P", "--line-range", "--header",
            "--language", "--tabs", "--theme", "--terminal-width", "--map-syntax",
            "--markers", "--pointer",
        },
    ),
    **dict.fromkeys(
        ("awk", "gawk"),
        {"-F", "-f", "-v", "--assign", "--field-separator", "--file", "--profile"},
    ),
    "head": {"-n", "-c", "--lines", "--bytes"},
    "tail": {"-n", "-c", "-s", "--lines", "--bytes", "--sleep-interval", "--pid"},
    "less": {"-h", "-j", "-o", "-p", "-t", "-x", "-y", "-z"},
    "nl": {"-b", "-d", "-f", "-i", "-l", "-n", "-s", "-v", "-w"},
    "sed": {"-e", "-f", "-l", "--expression", "--file", "--line-length"},
    "git": {"-C", "-c", "-e", "-f", "--regexp", "--file"},
}
# env, time or sudo change how a command runs, not which file it names.
_TRANSPARENT = {"env", "time", "nohup", "exec", "nice", "ionice", "command"}
_SKILL_FILE = re.compile(r"(?:^|/)skills/([^/]+)/SKILL\.md$", re.I)
# A path whose last component has an extension; a directory has none.
_FILE_PATH = re.compile(r"^/?(?:[^/]+/)*[^/.]+\.[A-Za-z0-9]{1,12}$")
# A shell's -c, alone or behind its other flags (-lc, -ec).
_SHELL_C = re.compile(r"-[a-z]{0,3}c")
# $PWD names the directory cd led to, in either spelling.
_PWD = ("$PWD", "${PWD}")
_NUMBER = re.compile(r"^[-+]?\d+(?:\.\d+)*$")
_WINDOWS_DRIVE = re.compile(r"^[A-Za-z]:[\\/]")
_VARIABLE = re.compile(r"\$(?:\{([A-Za-z_][A-Za-z0-9_]*)\}|([A-Za-z_][A-Za-z0-9_]*))")
_SHA256 = re.compile(r"^[0-9a-fA-F]{64}$")
_REDIRECT_BASE = re.compile(r"\d*[<>]&?&?")
_RULE_SECTIONS = ("Project rules:", "Lane rules:", "Domain rules:")
_RULE_LINE = re.compile(
    r"^\[(?:all|worker|reviewer|collaborator|controller|lane:[A-Za-z0-9][A-Za-z0-9_.-]{0,63})\]"
    r" (?P<rule_id>[a-z0-9][a-z0-9._-]{0,127}): "
)


def output_files(job_dir: str | Path) -> list[Path]:
    """A job directory's output files, oldest rotation first (see OUTPUT_GLOB)."""
    return sorted(Path(job_dir).glob(OUTPUT_GLOB))


def _flat(value: Any) -> str:
    """One line: a string with runs of whitespace folded, anything else as JSON."""
    if not isinstance(value, str):
        try:
            value = json.dumps(value, ensure_ascii=False, sort_keys=True)
        except (TypeError, ValueError):
            value = str(value)
    return " ".join(value.split())


def _text(value: Any, limit: int = MAX_TEXT) -> str | None:
    """A bounded single-line string, or None when there is nothing to show."""
    return _flat(value)[:limit] or None if value is not None else None


def _digest(value: Any) -> str:
    """A short digest of a tool call's output, to tell a stuck loop from a poll.

    Only strings are compared byte for byte; anything else is flattened first.
    """
    text = value if isinstance(value, str) else _flat(value)[:65536]
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:16]


def _decode(line: bytes) -> tuple[str | None, Any]:
    """(adapter, row) for one JSON line; a row the trace never reads is not parsed.

    Such a row is named by its adapter only. item.started, turn.started and
    reasoning rows are more than half of a Codex log's rows and hold nothing
    the trace reads.
    """
    kinds = _KIND.findall(line[:HEAD_BYTES].decode("ascii", "replace"))
    outer = kinds[0] if kinds else None
    inner = kinds[1] if len(kinds) > 1 else None
    if outer in ("turn.started", "item.started") or (outer, inner) == (
        "item.completed",
        "reasoning",
    ):
        return "codex", None
    return None, json.loads(line)


def _closing(text: str, start: int, quote: str) -> int:
    """Index of the quote closing the shell string that opens at start, or -1."""
    if quote == "'":
        return text.find(quote, start)
    position = start
    while True:
        end = text.find(quote, position)
        if end < 0:
            return -1
        back = end - 1
        while back >= start and text[back] == "\\":
            back -= 1
        if (end - back) % 2 == 1:
            return end
        position = end + 1


def _sleeps(command: str) -> bool:
    """Whether a command waits on purpose: sleep 30, Start-Sleep 5, timeout /t 30."""
    return ("leep" in command or "timeout" in command) and bool(_SLEEP.search(command))


def _shell_value(text: str) -> str:
    """The value of the shell string that opens at text[0]; a cut quote runs to the end.

    The shell glues a string back together after a quote it could not write
    inside it ('it'\''s', 'it'"'"'s'), so those read as one string.
    """
    value: list[str] = []
    quote = text[0]
    position = 1
    while position < len(text):
        end = _closing(text, position, quote)
        if end < 0:
            value.append(text[position:])
            break
        value.append(text[position:end])
        position = end + 1
        if quote == "'":
            if text[position : position + 2] == "\\'":
                value.append("'")
                position += 3
                continue
            if text[position : position + 3] == '"\'"':
                value.append("'")
                position += 4
                continue
        following = text[position : position + 1]
        if following in ("'", '"'):
            quote = following
            position += 1
        elif following == "\\" and position + 1 < len(text):
            value.append(text[position + 1])
            position += 2
        else:
            break  # a space, an operator or the end closes the word
    return "".join(value)


def unwrap_command(text: str) -> str:
    """The command a shell wrapper runs: zsh -lc 'pytest' becomes pytest."""
    for _ in range(3):
        match = _SHELL_PREFIX.match(text)
        if not match or match["shell"].rsplit("/", 1)[-1] not in _SHELLS:
            break
        rest = text[match.end() :]
        if rest[:1] in ("'", '"'):
            text = _shell_value(rest)
        else:
            text = rest.split(None, 1)[0] if rest.strip() else ""
    return text
def _words(
    text: str, chars: int = _COMMAND_CHARS, limit: int = _COMMAND_WORDS
) -> list[str]:
    """A command's shell words: ; & and | stand alone, quotes are kept."""
    words = []
    for found in _WORD.finditer(text, 0, chars):
        words.append(found.group())
        if len(words) >= limit:
            break
    return words


def _reading(arguments: Any) -> str:
    """The text a command is classified from, its own lines kept apart."""
    if isinstance(arguments, str):
        return arguments[:_READ_CHARS].replace("\n", ";")
    return _flat(arguments)[:_READ_CHARS]


def _is_command_string(text: str, program: str) -> bool:
    """Whether a quoted argument is a command some program is handed to run.

    It has to read like one (a shell builtin, an assignment or a runner comes
    first), and the program must not be one that takes patterns or prose.
    """
    if not _OPERATOR_CHAR.search(text) or program in _READERS or program in _INTERPRETERS:
        return False
    found = _WORD.match(text)
    if not found:
        return False
    first = found.group().strip("'\"")
    return (
        first in _BUILTINS
        or bool(_ENV_ASSIGN.match(first))
        or _stem(first) in _SINGLE_RUNNERS
        or _stem(first) in _BUILD_SYSTEMS
        or _stem(first) in _INTERPRETERS
        or _stem(first) in {"cmake", "ninja", "java"}
    )


def _runs_stdin(program: str) -> bool:
    """Whether a here-document fed to this program is a shell script it runs.

    Only shells (and what opens one elsewhere) count: a here-document read
    by cat, git or python is data or code in another language, whose lines
    are not commands.
    """
    name = _stem(program.rsplit("/", 1)[-1])
    return name in _SHELLS or name in _STDIN_RUNNERS


def _parts(raw: list[str], depth: int = 0) -> list[list[str]]:
    """The words of each part of a command, cut where the shell would cut it.

    Options, environment assignments, redirections and wrappers such as env,
    timeout or flock are dropped, and paths keep only their last component.
    What a shell, ssh or a wrapper script is handed to run (bash -c 'cd x &&
    pytest', ssh host 'ctest', flock lock -c '...') is read as that command
    and cut the same way, and so is a shell script fed on a here-document.
    Python's -c code is not a command.
    """
    parts: list[list[str]] = []
    words: list[str] = []
    feeder = ""  # the program a here-document feeds
    heredoc = ""  # the tag of the here-document being read
    script = False  # ... and whether that program runs what it reads
    awaiting = ""  # a program whose own arguments come before the command
    values = 0  # how many of them are left
    pending = False  # the next word is the value of the previous option
    remote = False  # the next word is what ssh runs
    redirected = False  # the next word is the file a redirection names
    valued = False  # ... or the value of the previous option
    inline = False
    previous = ""

    def cut() -> None:
        nonlocal words, feeder
        if words:
            parts.append(words)
            feeder = words[0]
        words = []

    for token in raw:
        if token.startswith("<<<") or (
            not token.startswith("<<") and not heredoc and _REDIRECT.fullmatch(token)
        ):
            redirected = True
            continue
        if redirected:
            redirected = False
            continue
        if not heredoc and token.startswith("<<"):
            cut()
            heredoc = token[2:].lstrip("-").strip("'\"")
            script = _runs_stdin(feeder)
            continue
        if heredoc:
            if token == heredoc:
                heredoc = ""
                cut()
                continue
            if not script:
                continue
        if token in _OPERATORS:
            cut()
            inline = remote = False
            previous = ""
            continue
        token = token.strip("'\"")
        if token in _LEAD_ARGUMENTS:
            awaiting, values = token, _LEAD_ARGUMENTS[token]
            pending = remote = inline = False
            previous = token
            feeder = token
            if token == "ssh":
                words = []  # what ssh runs is judged on its own
            continue
        if awaiting:
            if pending:
                pending = False
                continue
            if token.startswith("-"):
                pending = token in _VALUE_OPTIONS[awaiting]
                continue
            if values > 0:
                values -= 1
                if values == 0:
                    remote, awaiting = awaiting == "ssh", ""
                continue
            awaiting = ""
        if remote:
            remote = False
            if " " in token and depth < 2:
                cut()
                parts.extend(_parts(_words(token), depth + 1))
                continue
        if token == "-c":
            if words and _PYTHON.fullmatch(words[-1]):
                break
            # bash -c 'pytest', flock lock -c 'pytest' and bash -o pipefail -c '...'.
            inline = (
                previous in _SHELLS
                or previous in {"flock", "su", "sudo", "doas"}
                or bool(words[-1:] and words[-1] in _SHELLS)
                or (len(words) > 1 and words[-2] in _SHELLS)
            )
            continue
        if depth < 2 and " " in token and (
            inline
            or (not valued and _is_command_string(token, words[:1] and words[0] or ""))
        ):
            cut()
            parts.extend(_parts(_words(token), depth + 1))
            inline = False
            previous = ""
            valued = False
            continue
        if token in _WRAPPERS or _ENV_ASSIGN.match(token) or token.startswith("-"):
            valued = token.startswith("-")  # its value is not a command
            for flag, name in _FLAG_WORDS.items():
                if token.startswith(flag):
                    words.append(name)
            if token.startswith(_DRY_FLAGS):
                words.append("dry-run")
            if token.startswith(_TEST_FLAGS):
                words.append(_TEST_FLAG)
            if token == "-n" and words[-1:] and words[-1] in _SHELLS:
                words.append(_SYNTAX_FLAG)
            if words[-1:] == ["cmake"] and token[:2] in _CONFIG_FLAGS:
                words.append(_CONFIG_FLAG)
            if token == "--test" and words[-1:] and words[-1] in {"node", "bun", "deno"}:
                words.append("test")
            if token == "--build" and words[-1:] and words[-1] == "cmake":
                words.append("build")
            continue
        if not words and _NUMERIC.match(token):
            continue  # the priority of nice or the count of a tool that is not the command
        valued = False
        path = token.replace("\\", "/")
        name = path.rsplit("/", 1)[-1] or token
        words.append(name)
        if words[0] not in _READERS and "." in name:
            if _TEST_DIR.search(path):
                words.append(_TEST_FLAG)
            elif _CHECK_DIR.search(path):
                words.append("check")
        inline = False
        previous = name
    cut()
    # uv run pytest and poetry run pytest name pytest.
    return [
        part[2:] if len(part) >= 2 and part[0] in _RUN_LEADS and part[1] in {"run", "exec"} else part
        for part in parts
    ]


def _stem(word: str) -> str:
    """tsc.js and pytest.py name the runners tsc and pytest."""
    return word.rsplit(".", 1)[0] if _SCRIPT.search(word) else word


def _script_class(names: list[str]) -> str | None:
    """What a JavaScript package manager's script does, by its name.

    The script may follow run, exec or a workspace (yarn workspace web test);
    what the manager does itself (install, ci, publish) runs no script.
    """
    for index, name in enumerate(names[:4]):
        if name in _PACKAGE_VERBS:
            return None
        if name in _SINGLE_RUNNERS:
            return _SINGLE_RUNNERS[name]
        if name in {"biome", "prettier", "oxlint", "playwright"}:
            following = names[index + 1 : index + 2]
            if following in (["check"], ["lint"]):
                return "check"
            return "test" if following == ["test"] else None
        if name.startswith("build"):
            return "build"
        if _SCRIPT_TEST.search(name):
            return "test"
        if _SCRIPT_CHECK.search(name):
            return "check"
    return None


def _named_class(word: str) -> str | None:
    """What a program or script does, from the first telling word of its name."""
    for part in word.lower().replace("_", ".").replace("-", ".").split("."):
        if part in _NAME_TEST:
            return "test"
        if part in _NAME_CHECK:
            return "check"
        if part in _BUILD_SUBCOMMAND:
            return "build"
    return None


def _runner(words: list[str]) -> str | None:
    """test, check or build when a part starts with a known runner, else None.

    A runner counts when it is the part's program or follows its interpreter
    or a wrapper script (buildslot.sh ctest), so grep pytest, pip install
    pytest and the shell's own test builtin are not test runs. A test file
    that an interpreter or compiler runs
    counts too (ts-node x.test.ts, g++ tests/unit/x.cpp), as does a program
    or script named for testing (run_tests.py, usbip_smoke.exe) or checking
    (check_links.py, product_ci.py, source_guard.py). A build system's goal
    may follow its options (mvn -Dtest=X test), a package script is known by
    its name (pnpm test:flow, npm run ci), and sh -n, --check and
    clang-format --dry-run are checks.
    """
    if not words:
        return None
    if _TEST_FLAG in words:
        return "test"
    program = words[0]
    for index, raw in enumerate(words[:3]):
        if raw in {"test", "[", "[["}:
            continue  # the shell's conditionals
        word = _stem(raw)
        if index and words[index - 1] not in _INTERPRETERS and not _SCRIPT.search(words[index - 1]):
            continue
        following = words[index + 1 :]
        if word in _SINGLE_RUNNERS:
            # ruff formats too; only ruff check checks.
            if word != "ruff" or following[:1] == ["check"]:
                return _SINGLE_RUNNERS[word]
            continue
        if word in _FORMATTERS:
            return "check" if "check" in following[:6] else None
        if word == "java" and any(
            "junit" in name or "testng" in name for name in following[:10]
        ):
            return "test"  # a test runner launched on the class path
        if word in _BUILD_SYSTEMS:
            goals = {_GOALS[name] for name in following[:8] if name in _GOALS}
            # make -C build test names a directory and a goal: the goal wins.
            for kind in ("test", "check", "build"):
                if kind in goals:
                    return kind
            if word == "make":
                return "build"  # the default target
            continue
        if word in _BUILD_PROGRAMS:
            return "build"
        if word in {"npm", "pnpm", "yarn", "bun"}:
            return _script_class(following)
        if word in _SHELLS and _SYNTAX_FLAG in following[:2]:
            return "check"
        if word == "cmake" and (following[:1] == ["build"] or _CONFIG_FLAG in following[:8]):
            return "build"
        if word == "clang-format" and "dry-run" in following[:4]:
            return "check"
        named = _named_class(word)
        if named:
            return named
    if program in _LAUNCHERS or _SCRIPT.search(program):
        if words[1:2] and _named_class(_stem(words[1])):
            return _named_class(_stem(words[1]))  # sh tools/ci/build.sh
        if any(_TEST_FILE.search(word) for word in words[1:6]):
            return "test"
        names = words[1:4]
        if "test" in names:
            return "test"
        if "build" in names:
            return "build"
        if any(word in _CHECK_SUBCOMMAND for word in names):
            return "check"
    return None


def _signature(command: str) -> list[str] | None:
    """The runner part of a registered command: its program and subcommands.

    Options are dropped, so .venv/bin/python -m ruff check src and
    ruff check src share the signature python ruff check. A bare interpreter
    (python -c ...) names no check and yields None.
    """
    signature: list[str] = []
    parts = _parts(_words(command))
    for word in parts[0] if parts else []:
        script_follows_interpreter = len(signature) == 1 and signature[0] in _INTERPRETERS
        if signature and not script_follows_interpreter and (
            _NUMERIC.match(word) or _EXTENSION.search(word)
        ):
            break
        signature.append(word)
        if len(signature) == 3:
            break
    if not signature or (len(signature) == 1 and signature[0] in _INTERPRETERS):
        return None
    return signature


def _signatures(commands) -> list[list[str]]:
    """The runner part of each registered verify/check command."""
    return [
        signature
        for signature in (
            _signature(command)
            for command in commands or ()
            if isinstance(command, str) and command.strip()
        )
        if signature
    ]


def _in_order(part: list[str], words: list[str]) -> bool:
    """Whether the part's words appear in order among the leading words."""
    position = 0
    for word in words[:8]:
        if position < len(part) and word == part[position]:
            position += 1
    return position == len(part)


class TestCommands:
    """Which shell commands count as a test or check run, and which run a changed file.

    Common test runners, static checkers and builds are recognised by name;
    the project's registered verify/check commands (verification_gate policy)
    by the program and subcommands they start with. A build is its own
    category: it exercises code without testing it. A command that executes
    a file the job changed is kept apart as well: it ran the change.
    """

    def __init__(self, commands=()):
        # The registered commands may be given as a function that reads them,
        # so that a job refused before it starts loads no policy.
        self._source = commands if callable(commands) else None
        self.signatures = [] if self._source else _signatures(commands)
        # Basenames of the code and config files changed so far in the job.
        self.changed: set[str] = set()
        # A job repeats a command many times (status polls): it is read once.
        self._read_cache: dict[str, list[list[str]]] = {}
        self._classes: dict[str, str | None] = {}

    def _read(self, command: str) -> list[list[str]]:
        """A command's parts, read once per distinct command text."""
        parts = self._read_cache.get(command)
        if parts is None:
            parts = _parts(_words(unwrap_command(command)))[:_SEGMENT_COUNT]
            if len(self._read_cache) < MAX_TRACKED:
                self._read_cache[command] = parts
        return parts

    def classify(self, command: str | None) -> str | None:
        """test, check, build, registered or None for one command text."""
        if not command:
            return None
        if self._source is not None:
            source, self._source = self._source, None
            try:
                self.signatures = _signatures(source())
            except Exception:  # an unreadable policy leaves the common runners
                self.signatures = []
        if command in self._classes:
            return self._classes[command]
        found = None
        for words in self._read(command):
            runner = _runner(words)
            if runner == "test":
                found = "test"
                break
            if runner in {"check", "build"} and found != "check":
                found = runner
            if any(
                _in_order(part, words)
                for signature in self.signatures
                for part in (
                    (signature, signature[1:])
                    if signature[0] in _INTERPRETERS
                    else (signature,)
                )
            ):
                found = "registered"
                break
        if len(self._classes) < MAX_TRACKED:
            self._classes[command] = found
        return found

    def runs_changed(self, command: str) -> bool:
        """Whether a command executes a file this job changed.

        Only the program and what directly follows an interpreter or a
        launcher count: a changed file named by cat, git or a search is read,
        not run.
        """
        if not self.changed:
            return False
        for words in self._read(command):
            if not words or words[0] in _READERS or words[0].startswith("\0"):
                continue
            if words[0] in self.changed:
                return True
            if (words[0] in _EXECUTORS or _SCRIPT.search(words[0])) and any(
                word in self.changed for word in words[1:4]
            ):
                return True
        return False


# --------------------------------------------------------------- reads

_UNRESOLVED = re.compile(r"[*?[[$\x7b}\x60]")


def _unquote(token: str) -> str:
    """A shell word as its program receives it: quotes and escapes removed."""
    if token[:1] in ("'", '"'):
        return _shell_value(token)
    if _WINDOWS_DRIVE.match(token):
        return token.replace("\\", "/")
    return re.sub(r"\\(.)", r"\1", token)


def _expand(word: str, variables: dict[str, str], cwd: str) -> str:
    """The variables an earlier assignment set in the same command, and $PWD, expanded."""

    def replace(match: re.Match) -> str:
        name = match.group(1) or match.group(2)
        return cwd if name == "PWD" else variables.get(name, match.group(0))

    return _VARIABLE.sub(replace, word)


def _joined(directory: str, path: str) -> str:
    """A path as the shell hands it over, placed under the directory cd named."""
    if not directory or path.startswith(("/", "~")):
        return path
    return posixpath.normpath(posixpath.join(directory, path))


def _is_file(word: str) -> bool:
    """Whether a shell word names a file: its last component has an extension or a known name.

    A pattern, a variable that stayed unresolved, a number (an option's count,
    a revision) and a directory are not files.
    """
    if not word or word in ("-", "--") or _UNRESOLVED.search(word):
        return False
    if "://" in word or _NUMBER.fullmatch(word):
        return False
    flat = word.replace("\\", "/")
    name = flat.rsplit("/", 1)[-1].lower()
    return bool(_FILE_PATH.fullmatch(flat)) or name in _CODE_NAMES or name in _DOC_NAMES


def _cut_grouping(word: str) -> list[str]:
    """A word with a subshell's parenthesis or brace stuck to it, cut apart.

    The shell's word characters include ( ) { }, so (cat a.md) arrives as
    "(cat" and "a.md)". A quoted word is left as it is.
    """
    if word[:1] in ("'", '"'):
        return [word]
    parts: list[str] = []
    while word and word[0] in "({":
        parts.append(word[0])
        word = word[1:]
    end = ""
    while word and word[-1] in ")}" and "(" not in word and "{" not in word:
        end = word[-1] + end
        word = word[:-1]
    if word:
        parts.append(word)
    parts.extend(end)
    return parts


def has_extension(word: str) -> bool:
    """Whether a word ends in a file extension, as a file name does and a directory does not."""
    return bool(_FILE_PATH.fullmatch(word.replace("\\", "/")))


def skill_name(path: str) -> str | None:
    """The skill a SKILL.md belongs to, by the directory that holds it."""
    match = _SKILL_FILE.search(path.replace("\\", "/"))
    return match.group(1) if match else None


def is_governance(path: str) -> bool:
    """Whether a path is a document the rule usage report lists by itself.

    A rulebook file (AGENTS.md, CLAUDE.md, MASTER.md, STATUS.md) at any depth,
    a skill's SKILL.md, or a text document under a docs/ directory.
    """
    lowered = path.replace("\\", "/").lower()
    name = lowered.rsplit("/", 1)[-1]
    if name in RULEBOOK or name == "skill.md":
        return True
    return lowered.endswith(DOCUMENT_SUFFIXES) and any(
        part == "docs" for part in lowered.split("/")[:-1]
    )


def _pattern_given(options: list[str]) -> bool:
    """Whether a search program got its pattern from an option, not as its first argument."""
    return any(
        option in ("-e", "-f", "--regexp", "--file")
        or (option[:2] in ("-e", "-f") and len(option) > 2)
        or option.startswith(("--regexp=", "--file="))
        for option in options
    )


def _git_reads(
    arguments: list[str], options: list[str], cwd: str
) -> list[tuple[str, str]]:
    """git show REF:path, git cat-file -p REF:path and git grep name files.

    Everything else git does with a path (add, commit -m, diff, log, checkout,
    ls-files) changes or describes it; its content is not shown. A path after
    a revision is the repository's own; ./path is relative to the directory.
    """
    subcommand = arguments[0] if arguments else ""
    rest = arguments[1:]
    reads: list[tuple[str, str]] = []
    if subcommand == "show" or (
        subcommand == "cat-file"
        and ({"-p", "--textconv", "--batch"} & set(options) or rest[:1] == ["blob"])
    ):
        blob = rest[:1] == ["blob"]
        for word in rest[1:] if blob else rest:
            _revision, separator, path = word.partition(":")
            if separator and _is_file(path):
                reads.append(
                    (
                        _joined(cwd, path[2:]) if path.startswith("./") else path,
                        "read",
                    )
                )
    elif subcommand == "grep":
        if not _pattern_given(options) and rest:
            rest = rest[1:]
        reads.extend((_joined(cwd, word), "search") for word in rest if _is_file(word))
    return reads


def _attachment_reads(tokens: list[str]) -> list[tuple[str, str]]:
    """The policy attachment that continuity rules attachment --sha256 reads."""
    words = [_unquote(token) for token in tokens]
    if "attachment" not in words or "rules" not in words:
        return []
    for index, word in enumerate(words):
        if word.startswith("--sha256="):
            digest = word.partition("=")[2]
        elif word == "--sha256" and index + 1 < len(words):
            digest = words[index + 1]
        else:
            continue
        if _SHA256.fullmatch(digest):
            return [(digest.lower(), "attachment")]
    return []


def _simple_command(
    tokens: list[str],
    inputs: list[str],
    cwd: str,
    variables: dict[str, str],
    depth: int,
) -> tuple[list[tuple[str, str]], str]:
    """The files one simple command reads, and the directory a cd names.

    A wrapper (env, time, nice, timeout, sudo ...) and its options are passed
    over to find the program, an option's value is never taken for a file, and
    a command that a shell, ssh or a wrapper is handed is read as its own.
    """
    reads: list[tuple[str, str]] = []
    position = 0
    while position < len(tokens) and _ENV_ASSIGN.match(tokens[position]):
        position += 1
    if position == len(tokens):
        if tokens and len(variables) < MAX_VARIABLES:
            # NAME=value on its own is a shell variable for the commands after it.
            name, _, value = tokens[-1].partition("=")
            variables[name] = _expand(_unquote(value), variables, cwd)
        return reads, cwd
    tokens = tokens[position:]
    program = wrapper = ""
    values = 0  # the wrapper's own arguments still expected before the command
    pending = option = ""  # an option whose value is the next word
    inline = remote = ended = False
    options: list[str] = []
    arguments: list[str] = []
    expressions: list[str] = []  # sed scripts given with -e
    for token in tokens:
        plain = _unquote(token)
        if token.startswith("-") and not ended:
            if token == "--":
                ended = True
            else:
                options.append(token)
                if token in _READ_VALUES.get(program, ()) or (
                    wrapper and token in _VALUE_OPTIONS.get(wrapper, ())
                ):
                    pending = option = token
                inline = inline or (
                    (program in _SHELLS and _SHELL_C.fullmatch(token))
                    or (
                        token == "-c"
                        and (program in {"su", "doas"} or (not program and wrapper))
                    )
                )
            continue
        if pending:
            if program == "sed" and option in ("-e", "--expression"):
                expressions.append(plain)
            pending = ""
            continue
        if wrapper and values:
            values -= 1
            remote = wrapper == "ssh" and not values
            continue
        if inline and " " in plain and depth < 2:
            reads.extend(shell_reads(plain, depth + 1, variables, cwd))
            inline = False
            continue
        if remote:
            remote = False
            if " " in plain and depth < 2:
                reads.extend(shell_reads(plain, depth + 1, variables, cwd))
                continue
        if program and " " in plain and depth < 2 and _is_command_string(plain, program):
            reads.extend(shell_reads(plain, depth + 1, variables, cwd))
            continue
        if (not program or program in _TRANSPARENT) and _ENV_ASSIGN.match(token):
            continue  # an assignment before the command belongs to its environment
        if not program or program in _TRANSPARENT:
            if program in {"nice", "ionice"} and _NUMERIC.match(plain):
                continue  # the priority, not the command
            program = plain.rsplit("/", 1)[-1].lower()
            if program in _LEAD_ARGUMENTS:
                program, wrapper, values = "", program, _LEAD_ARGUMENTS[program]
            continue
        arguments.append(plain)
    if not program:
        return reads, cwd
    if program == "cd":
        if arguments and not arguments[0].startswith(("-", "$")):
            return reads, _joined(cwd, _expand(arguments[0], variables, cwd))
        return reads, cwd
    if program == "git":
        return reads + _git_reads(arguments, options, cwd), cwd
    if program == "continuity":
        return reads + _attachment_reads(tokens), cwd
    how = _READ_PROGRAMS.get(program)
    if not how:
        return reads, cwd
    positionals = list(arguments)
    if program in {"sed", "awk", "gawk"}:
        from_file = bool({"-f", "--file"} & set(options))
        script = "".join(expressions)
        if not expressions and not from_file and positionals:
            script = positionals.pop(0)
        if program == "sed":
            if any(option.startswith(("-i", "--in-place")) for option in options):
                return reads, cwd  # an in-place edit writes the file
            if (
                not from_file
                and {"-n", "-s", "-q", "--quiet", "--silent"} & set(options)
                and "p" not in script
            ):
                return reads, cwd  # -n without a print command shows nothing
    if (
        how == "search"
        and "--files" not in options
        and not _pattern_given(options)
        and positionals
    ):
        positionals.pop(0)  # the first argument is the pattern
    for word in positionals:
        placed = word.startswith(_PWD)  # already where cd led
        word = _expand(word, variables, cwd)
        if _is_file(word) or skill_name(word):
            reads.append((word if placed else _joined(cwd, word), how))
    reads.extend((path, how) for path in inputs)
    return reads, cwd


def shell_reads(
    command: str,
    depth: int = 0,
    variables: dict[str, str] | None = None,
    cwd: str = "",
) -> list[tuple[str, str]]:
    """(path, how) for each file a shell command opens or searches.

    how is read, search or attachment. The command is cut where the shell
    cuts it (; & | and subshells); a comment, a here-document's body and a
    redirection's target are not arguments; an earlier cd says where a
    relative path starts and a variable assigned earlier in the same command
    is expanded.
    """
    found: list[tuple[str, str]] = []
    variables = {} if variables is None else variables
    command = unwrap_command(command)
    words: list[str] = []  # the simple command being collected
    scopes: list[str] = []  # the directory before each open subshell
    pipeline = cwd  # where the pipeline being read began
    heredoc = target = comment = ""
    inputs: list[str] = []  # the files a redirection feeds to the command

    def flush() -> None:
        nonlocal cwd
        reads, cwd = _simple_command(list(words), inputs, cwd, variables, depth)
        found.extend(reads)
        words.clear()
        inputs.clear()

    # A newline ends a command as ; does, so a comment runs to the next one.
    for token in (
        part
        for word in _words(command.replace("\n", ";"), READ_CHARS, READ_WORDS)
        for part in _cut_grouping(word)
    ):
        if heredoc:
            if token.strip("'\"") == heredoc:
                heredoc = ""
            continue
        if comment:
            if token != ";":
                continue
            comment = ""  # the line ends where the next command starts
        elif token[0] == "#":
            comment = token
            continue
        if token.startswith("<<<"):
            target = "string"  # what follows is text, not a file
            continue
        if token.startswith("<<"):
            heredoc = token[2:].lstrip("-").strip("'\"")
            flush()  # what follows the marker is the here-document
            continue
        if _REDIRECT.fullmatch(token):
            target = token if _REDIRECT_BASE.fullmatch(token) else ""
            continue
        if target:
            plain = _expand(_unquote(token), variables, cwd)
            if target.startswith("<") and _is_file(plain):
                inputs.append(_joined(cwd, plain))
            target = ""
            continue
        if token in _OPERATORS:
            flush()
            if token == "|":
                cwd = pipeline
            elif token == "(":
                scopes.append(cwd)
            elif token == ")":
                cwd = scopes.pop() if scopes else cwd
            pipeline = cwd
            continue
        words.append(token)
    flush()
    return found


class Reads:
    """What a job's calls read: files, Continuity MCP calls, skills and attachments.

    Paths are kept as written while the job runs, bounded; reads_summary
    names them relative to the repository.
    """

    def __init__(self) -> None:
        self.reads = 0  # files opened or searched, counted each time
        self.searches = 0  # ... by rg, grep or git grep
        self.editor = 0  # ... reported by the adapter's own reader
        self.commands = 0  # shell commands that opened or searched a file
        self.mcp_calls = 0
        self.paths: dict[str, int] = {}
        self.tools: dict[str, int] = {}  # Continuity MCP tool -> calls
        self.skills: dict[str, int] = {}
        self.attachments: list[str] = []

    def read(self, path: str, how: str = "read") -> None:
        self.reads += 1
        self.searches += int(how == "search")
        self.editor += int(how == "editor")
        if path in self.paths or len(self.paths) < MAX_READ_TRACKED:
            self.paths[path] = self.paths.get(path, 0) + 1
        skill = skill_name(path)
        if skill and (skill in self.skills or len(self.skills) < MAX_SKILLS):
            self.skills[skill] = self.skills.get(skill, 0) + 1

    def command(self, command: str) -> None:
        """A shell command: each file it opens or searches.

        Reads are evidence about a job, never a reason for one to fail, so a
        command the reader cannot handle is only dropped.
        """
        try:
            found = shell_reads(command)
        except (ValueError, IndexError, TypeError, RecursionError):
            return
        self.commands += int(any(how != "attachment" for _path, how in found))
        for path, how in found:
            if how == "attachment":
                self.attachment(path)
            else:
                self.read(path, how)

    def attachment(self, digest: Any) -> None:
        """A policy attachment read by its digest."""
        digest = digest.lower() if isinstance(digest, str) else ""
        if _SHA256.fullmatch(digest) and digest not in self.attachments and len(self.attachments) < MAX_ATTACHMENTS:
            self.attachments.append(digest)

    def mcp(self, server: Any, tool: Any, arguments: Any = None) -> None:
        """A Continuity MCP call by tool name; a plan action or help topic is kept apart."""
        server, tool = str(server or "").lower(), str(tool or "").lower()
        if tool.startswith("mcp_"):
            # agy: mcp_<server>_<tool> cannot be cut at the server's name; a
            # Continuity tool is known by the last continuity in it.
            tool = tool[4:]
            if "continuity" in tool:
                tool = tool[tool.rfind("continuity") :]
        if not tool or not ("continuity" in server or "continuity" in tool):
            return  # another server's tool
        name = tool if tool.startswith("continuity") else "continuity_" + tool
        parameters = arguments if isinstance(arguments, dict) else {}
        key = name
        detail = {"continuity_plan": "action", "continuity_help": "topic"}.get(name)
        value = parameters.get(detail)
        if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", value):
            key += ":" + value
        if key in self.tools or len(self.tools) < MAX_READ_TOOLS:
            self.tools[key] = self.tools.get(key, 0) + 1
        self.mcp_calls += 1
        if name == "continuity_plan" and parameters.get("action") == "rules.attachment":
            self.attachment(parameters.get("sha256"))


def repository_path(path: str, roots) -> str | None:
    """A read path as the repository names it; None when it is outside every root.

    A path under the home directory is expanded: the jobs of a data root ran
    as the user who reads it.
    """
    if path.startswith("~"):
        path = str(Path.home()) + path[1:]
    windows = bool(_WINDOWS_DRIVE.match(path))
    flat = posixpath.normpath(path.replace("\\", "/") if windows else path)
    if not flat.startswith("/") and not windows:
        return None if flat.startswith("../") else flat
    for root in sorted(
        (posixpath.normpath(str(root).replace("\\", "/")) for root in roots if root),
        key=len,
        reverse=True,
    ):
        if flat == root or flat.startswith(root + "/"):
            return flat[len(root) + 1 :] or "."
    return None


def _usage_report(adapter: str, raw: Any) -> dict[str, int] | None:
    """One usage report in the normalised kinds, or None without a usable count."""
    if not isinstance(raw, dict):
        return None
    report: dict[str, int] = {}
    seen = False
    for kind in TOKEN_KINDS:
        # An adapter that does not report a kind (Claude: reasoning) counts 0.
        value = raw.get(_FIELDS[adapter].get(kind))
        if value is None:
            report[kind] = 0
            continue
        if type(value) is not int or value < 0:
            value = 0
        else:
            seen = True
        report[kind] = value
    if not seen:
        return None
    # Prompt tokens are everything sent to the model as input, cached or not.
    if _CACHED_IN_INPUT[adapter]:
        report["prompt_tokens"] = report["input_tokens"]
    else:
        report["prompt_tokens"] = (
            report["input_tokens"]
            + report["cached_input_tokens"]
            + report["cache_write_input_tokens"]
        )
    return report


def _total(reports: list[dict[str, int]]) -> dict[str, Any]:
    """Sums over the reports that count; a ratio needs a prompt to divide by."""
    total: dict[str, Any] = {kind: sum(r[kind] for r in reports) for kind in TOKEN_KINDS}
    prompt = sum(r["prompt_tokens"] for r in reports)
    total["prompt_tokens"] = prompt
    # Reasoning is normally part of the output; an adapter that reports more
    # reasoning than output counts it separately, so the larger figure is used.
    total["total_tokens"] = prompt + max(
        total["output_tokens"], total["reasoning_output_tokens"]
    )
    total["cache_hit_ratio"] = (
        round(total["cached_input_tokens"] / prompt, 4) if prompt else None
    )
    return total


def _launches(attempt_id: str | None) -> int | None:
    """How many process launches an attempt id implies (-retry-N is the Nth)."""
    match = _RETRY.fullmatch(str(attempt_id or ""))
    if match:
        return int(match.group(1)) + 1
    return 1 if attempt_id else None


def _seconds_between(started_at: Any, finished_at: Any) -> float | None:
    try:
        start = datetime.fromisoformat(str(started_at).replace("Z", "+00:00"))
        end = datetime.fromisoformat(str(finished_at).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if start.tzinfo is None:
        start = start.replace(tzinfo=UTC)
    if end.tzinfo is None:
        end = end.replace(tzinfo=UTC)
    return round(max(0.0, (end - start).total_seconds()), 1)


class Trace:
    """What one job's output holds, accumulated row by row and bounded throughout."""

    def __init__(self, test_commands=()):
        self.matcher = TestCommands(test_commands)
        self.adapters: set[str] = set()
        self.rows = 0
        self.skipped_rows = 0
        self.other_rows = 0
        self.non_json_rows = 0
        self.malformed_rows = 0
        self.oversized_rows = 0
        self.unreadable_files = 0
        self.sessions = 0
        self.turns = 0
        self.turns_failed = 0
        self.calls = 0
        self.calls_failed = 0
        self.by_kind: dict[str, int] = {}
        self.commands = 0
        self.commands_failed = 0
        self.test_runs = 0
        self.check_runs = 0
        self.build_runs = 0
        self.ran_runs = 0
        self.recent_calls: deque[dict[str, Any]] = deque(maxlen=MAX_CALLS)
        self.files: dict[str, int] = {}
        self.changes = 0
        # A change to code or configuration; notes and documents are not.
        self.code_files: dict[str, int] = {}
        self.last_change = -1
        self.last_code_change = -1
        self.last_check = -1
        self.last_build = -1
        self.last_ran = -1
        self.errors: deque[dict[str, Any]] = deque(maxlen=MAX_ERRORS)
        self.error_count = 0
        self.reports: list[dict[str, int]] = []
        # agy reports are cumulative per conversation: keep the latest only.
        self.cumulative: dict[str, dict[str, int]] = {}
        self.turn_usage: deque[dict[str, Any]] = deque(maxlen=MAX_TURNS)
        # Behaviour state, kept as counters so it costs the same at any size.
        self.failure_totals: dict[str, int] = {}
        self.failure_longest = 0
        self.repeated: dict[str, int] = {}
        self.loops: deque[dict[str, Any]] = deque(maxlen=MAX_DIAGNOSTICS)
        self.loop_longest = 0
        self.loop_longest_same_output = 0
        self._session = 0
        self._conversation: str | None = None
        # Claude: the latest usage of each API call of the run in progress.
        self._messages: dict[str, dict[str, int] | None] = {}
        self._messages_overrun = False
        self._tool_uses: dict[str, tuple[str, Any]] = {}
        # Claude: why the last turn stopped, and the models that answered the
        # job's own turns (a resumed session's modelUsage also names earlier ones).
        self.stop_reason: str | None = None
        self.answer_models: list[str] = []
        # A run of identical calls: key, count, same output, digest, sleeps.
        self._run: list[Any] | None = None
        # A command's run of failures: count, same output, digest, last call.
        self._failing: dict[str, tuple[int, bool, str, int]] = {}
        # What the job's calls read, from the same rows as everything else.
        self.reads = Reads()

    # ------------------------------------------------------------ reading

    def feed_bytes(self, line: bytes) -> dict[str, Any] | None:
        """One raw line, accumulated; the decoded row is returned for the caller.

        Lines that are not JSON objects and rows the trace never reads are
        counted and return None.
        """
        stripped = line.strip()
        if not stripped or stripped[0] != 123:  # the byte '{'
            self.non_json_rows += 1
            return None
        try:
            adapter, row = _decode(stripped)
        except (ValueError, UnicodeError):
            self.malformed_rows += 1
            return None
        if adapter:
            self.adapters.add(adapter)
            self.skipped_rows += 1
            return None
        if not isinstance(row, dict):
            self.non_json_rows += 1
            return None
        self.feed(row)
        return row

    def feed(self, row: Any) -> None:
        """One decoded row of any supported shape."""
        if not isinstance(row, dict):
            return
        self.rows += 1
        event = row.get("event")
        if isinstance(event, str) and event in _AGY_EVENTS:
            self.adapters.add("agy")
            self._agy(row, event)
            return
        kind = row.get("type")
        if kind == "system":
            if row.get("subtype") in (None, "init"):
                self.adapters.add("claude")
                self._start_session()
        elif kind == "assistant":
            self.adapters.add("claude")
            self._claude_assistant(row)
        elif kind == "user":
            self.adapters.add("claude")
            self._claude_tool_result(row)
        elif kind == "result":
            self.adapters.add("claude")
            self._claude_result(row)
        elif kind == "thread.started":
            self.adapters.add("codex")
            thread = row.get("thread_id")
            self._start_session(str(thread) if isinstance(thread, str) else None)
        elif kind == "turn.completed":
            self.adapters.add("codex")
            self._turn_end("codex", row.get("usage"), failed=False)
        elif kind == "turn.failed":
            self.adapters.add("codex")
            self._turn_end("codex", None, failed=True)
            error = row.get("error")
            self._error(
                "codex", error.get("message") if isinstance(error, dict) else error
            )
        elif kind == "item.completed":
            self.adapters.add("codex")
            item = row.get("item")
            if isinstance(item, dict) and item.get("type") in _CODEX_ITEMS:
                self._codex_item(item)
        elif kind == "error":
            self.adapters.add("codex")
            self._error("codex", row.get("message"))
        elif kind in {"turn.started", "item.started"}:
            self.adapters.add("codex")
        else:
            self.other_rows += 1

    def finish(self) -> None:
        """Close what the last rows left open (a run without its result row)."""
        self._flush_pending()
        self._close_run()

    # ------------------------------------------------------------ adapters

    def _flush_pending(self) -> None:
        """A Claude run that ended without its result row keeps its API calls' usage."""
        report = self._message_sum()
        if report is not None:
            # Cut before its result row, the run still used what it used.
            self.turns += 1
            self.turns_failed += 1
        self._add_report(report, "claude", cumulative=None)
        self._messages = {}
        self._messages_overrun = False

    def _message_sum(self) -> dict[str, int] | None:
        """The usage of the API calls seen so far, or None when any of them is unknown."""
        if self._messages_overrun:
            return None
        reports = [report for report in self._messages.values() if report]
        if not reports:
            return None
        return {key: sum(report[key] for report in reports) for key in reports[0]}

    def _start_session(self, conversation: str | None = None) -> None:
        self._flush_pending()
        self.sessions += 1
        self._session = self.sessions
        self._conversation = conversation
        self._tool_uses.clear()

    def _add_report(
        self, report: dict[str, int] | None, adapter: str, *, cumulative: str | None
    ) -> None:
        if report is None:
            return
        self.turn_usage.append(
            {**report, "adapter": adapter, "turn": self.turns, "session": self._session}
        )
        if cumulative is None:
            self.reports.append(report)
        else:
            self.cumulative[cumulative] = report

    def _turn_end(
        self, adapter: str, usage: Any, *, failed: bool, cumulative: str | None = None
    ) -> None:
        self.turns += 1
        self.turns_failed += int(failed)
        self._add_report(_usage_report(adapter, usage), adapter, cumulative=cumulative)

    def usage_reports(self, *, pending: bool = False) -> list[dict[str, int]]:
        """The reports whose sum is the job's usage.

        pending adds the API calls of a Claude run still in progress, for a
        job that has not finished; a finished job's open run is settled by
        finish() instead.
        """
        reports = [*self.reports, *self.cumulative.values()]
        if pending:
            current = self._message_sum()
            if current is not None:
                reports.append(current)
        return reports

    def _codex_item(self, item: dict[str, Any]) -> None:
        kind = item.get("type")
        status = item.get("status")
        if kind == "command_execution":
            code = item.get("exit_code")
            self._command(
                str(item.get("command") or ""),
                exit_code=code if type(code) is int else None,
                failed=status == "failed",
                output=item.get("aggregated_output"),
            )
        elif kind == "file_change":
            files = [
                change["path"]
                for change in item.get("changes") or []
                if isinstance(change, dict) and isinstance(change.get("path"), str)
            ]
            self._call(
                "file_change", "file_change", ", ".join(files),
                failed=status == "failed", files=files,
            )
        elif kind == "mcp_tool_call":
            self.reads.mcp(item.get("server"), item.get("tool"), item.get("arguments"))
            self._call(
                "mcp_tool",
                f"{item.get('server')}.{item.get('tool')}",
                item.get("arguments"),
                failed=status == "failed",
                output=item.get("result") if status != "failed" else item.get("error"),
            )
        elif kind == "web_search":
            self._call("web", "web_search", item.get("query"), failed=False)
        elif kind == "collab_tool_call":
            self._call(
                "tool", str(item.get("tool") or "collab_tool_call"), item.get("prompt"),
                failed=status == "failed",
            )
        elif kind == "error":
            self._error("codex", item.get("message"))

    def _agy(self, row: dict[str, Any], event: str) -> None:
        if event == "init":
            conversation = row.get("conversation_id")
            self._start_session(str(conversation) if isinstance(conversation, str) else None)
            return
        payload = row.get("result" if event == "result" else "step_update")
        if not isinstance(payload, dict):
            return
        if event == "result":
            conversation = payload.get("conversation_id")
            self._conversation = (
                str(conversation) if isinstance(conversation, str) else self._conversation
            ) or "agy"
            failed = payload.get("status") not in (None, "SUCCESS")
            if failed:
                self._error("agy", payload.get("error"))
            self._turn_end(
                "agy", payload.get("usage"), failed=failed, cumulative=self._conversation
            )
            return
        if payload.get("state") == "ACTIVE":
            return  # the DONE or ERROR row carries the parameters and the output
        if payload.get("step_type") == "tool":
            self._agy_tool(payload)
        elif payload.get("step_type") == "error_message":
            self._error("agy", row.get("text_delta") or payload.get("text_delta") or "error")

    def _agy_tool(self, step: dict[str, Any]) -> None:
        info = step.get("tool_info") if isinstance(step.get("tool_info"), dict) else {}
        params = info.get("parameters") if isinstance(info.get("parameters"), dict) else {}
        name = str(step.get("tool_name") or info.get("name") or "tool")[:64]
        failed = step.get("state") == "ERROR"
        output = info.get("output")
        stamp = _AGY_STAMP.match(output) if isinstance(output, str) else None
        if stamp:
            # agy stamps an output with the time it ran; the rest is the result.
            output = output[stamp.end() :]
        if name == "run_command":
            match = _AGY_EXIT.search(str(output or ""))
            code = int(match.group(1)) if match else None
            self._command(
                str(params.get("CommandLine") or ""),
                exit_code=code,
                failed=failed or code not in (None, 0),
                output=output,
            )
            return
        if name == "read_file":
            # The editor's own read: the path is reported, not named by a command.
            path = params.get("Path")
            self._call("tool", name, params, failed=failed, output=output)
            if isinstance(path, str) and path:
                self.reads.read(path, "editor")
        elif name in _AGY_EDITORS:
            path = params.get("Path") or params.get("TargetFile")
            files = [path] if isinstance(path, str) and path else []
            self._call("file_change", name, path, failed=failed, files=files)
        elif name == "call_mcp_tool" or name.startswith("mcp_"):
            # A server's tools also arrive under their own names, mcp_<server>_<tool>.
            if name == "call_mcp_tool":
                self.reads.mcp(params.get("ServerName"), params.get("ToolName"), params.get("Arguments"))
                label = f"{params.get('ServerName')}.{params.get('ToolName')}"
            else:
                self.reads.mcp("", name)
                label = name
            self._call(
                "mcp_tool",
                label,
                params.get("Arguments", params),
                failed=failed,
                output=output if not failed else info.get("error"),
            )
        elif name == "search_web":
            self._call("web", name, params.get("query"), failed=failed)
        else:
            self._call("tool", name, params, failed=failed, output=output)

    def _claude_assistant(self, row: dict[str, Any]) -> None:
        message = row.get("message")
        if not isinstance(message, dict):
            return
        # One API call arrives as one row per content block that repeats its
        # id; the last usage among them is the one that covers the whole call.
        identity = message.get("id")
        report = _usage_report("claude", message.get("usage"))
        model = _text(message.get("model"), 128)
        # A subagent's rows name its own model; <synthetic> rows are the CLI's.
        if (
            model
            and not row.get("parent_tool_use_id")
            and not model.startswith("<")
            and model not in self.answer_models
            and len(self.answer_models) < MAX_ANSWER_MODELS
        ):
            self.answer_models.append(model)
        if isinstance(identity, str):
            if identity in self._messages:
                if report is not None:
                    self._messages[identity] = report
            elif len(self._messages) < MAX_TRACKED:
                self._messages[identity] = report
            else:
                self._messages_overrun = True
        for block in message.get("content") or []:
            if isinstance(block, dict) and block.get("type") == "tool_use":
                tool = str(block.get("id"))
                if tool in self._tool_uses or len(self._tool_uses) < MAX_TRACKED:
                    self._tool_uses[tool] = (
                        str(block.get("name") or "tool"),
                        block.get("input"),
                    )

    def _claude_tool_result(self, row: dict[str, Any]) -> None:
        message = row.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, list):
            return
        for block in content:
            if not isinstance(block, dict) or block.get("type") != "tool_result":
                continue
            name, arguments = self._tool_uses.pop(str(block.get("tool_use_id")), ("", None))
            if not name:
                continue
            body = block.get("content")
            if isinstance(body, list):
                body = "\n".join(
                    str(part.get("text") or "") for part in body if isinstance(part, dict)
                )
            text = body if isinstance(body, str) else None
            failed = bool(block.get("is_error"))
            arguments = arguments if isinstance(arguments, dict) else {}
            if name == "Bash":
                match = _RESULT_EXIT.search(text or "")
                code = int(match.group(1)) if match else None
                self._command(
                    str(arguments.get("command") or ""),
                    exit_code=code,
                    failed=failed or code not in (None, 0),
                    output=text,
                )
            elif name in _CLAUDE_EDITORS:
                path = arguments.get("file_path") or arguments.get("notebook_path")
                files = [path] if isinstance(path, str) and path else []
                self._call("file_change", name, path, failed=failed, files=files)
            elif name in {"WebSearch", "WebFetch"}:
                self._call(
                    "web", name, arguments.get("query") or arguments.get("url"), failed=failed
                )
            else:
                self._read_tool(name, arguments)
                self._call(
                    "mcp_tool" if name.startswith("mcp__") else "tool",
                    name,
                    arguments,
                    failed=failed,
                    output=text,
                )

    def _read_tool(self, name: str, arguments: Any) -> None:
        """Claude's reader tools and MCP names: Read, Grep, Skill, mcp__<server>__<tool>.

        Read reports the file it opens; Grep names a file or a directory; the
        Skill tool names the skill it loads.
        """
        arguments = arguments if isinstance(arguments, dict) else {}
        path = arguments.get("file_path")
        if name == "Read" and isinstance(path, str) and path:
            self.reads.read(path, "editor")
        elif name == "Grep":
            path = arguments.get("path")
            if isinstance(path, str) and _is_file(path):
                self.reads.read(path, "search")
        elif name == "Skill":
            skill = arguments.get("skill")
            if isinstance(skill, str) and skill and (
                skill in self.reads.skills or len(self.reads.skills) < MAX_SKILLS
            ):
                self.reads.skills[skill] = self.reads.skills.get(skill, 0) + 1
        elif name.startswith("mcp__"):
            parts = name.split("__", 2)
            if len(parts) == 3:
                self.reads.mcp(parts[1], parts[2], arguments)

    def _claude_result(self, row: dict[str, Any]) -> None:
        failed = bool(row.get("is_error"))
        report = _usage_report("claude", row.get("usage")) or self._message_sum()
        self._messages = {}
        self._messages_overrun = False
        self.turns += 1
        self.turns_failed += int(failed)
        # A background notification can report a result without running a turn
        # (num_turns 0, no reason); it does not replace the last turn's reason.
        reason = _text(row.get("stop_reason"), 64)
        if reason or row.get("num_turns") != 0:
            self.stop_reason = reason
        if failed:
            self._error("claude", row.get("errors") or row.get("result") or row.get("subtype"))
        self._add_report(report, "claude", cumulative=None)

    # ------------------------------------------------------------ tool calls

    def _command(self, raw: str, *, exit_code: int | None, failed: bool, output: Any = None) -> None:
        """A shell command: unwrapped, classified, and a file change when it applies a patch."""
        command = unwrap_command(raw)
        files = (
            _PATCH_FILES.findall(command)[:50]
            if "*** Begin Patch" in command[:4000]
            else []
        )
        self.reads.command(command)
        self._call(
            "command", "command", command,
            exit_code=exit_code, failed=failed or exit_code not in (None, 0),
            output=output, files=files,
        )

    def _call(
        self,
        kind: str,
        name: str,
        arguments: Any,
        *,
        failed: bool,
        exit_code: int | None = None,
        output: Any = None,
        files: list[str] = (),
    ) -> None:
        self.calls += 1
        ordinal = self.calls
        self.by_kind[kind] = self.by_kind.get(kind, 0) + 1
        self.calls_failed += int(failed)
        flat = _flat(arguments) if arguments is not None else ""
        identity = flat[:MAX_IDENTITY]
        digest = _digest(output)
        sleeping = False
        if kind == "command":
            self.commands += 1
            self.commands_failed += int(failed)
            sleeping = _sleeps(identity)
            self._failure(identity, failed, digest, ordinal, sleeping)
            reading = _reading(arguments)
            category = self.matcher.classify(reading)
            if category == "build":
                self.build_runs += 1
                self.last_build = ordinal
            elif category:
                self.check_runs += 1
                self.last_check = ordinal
                self.test_runs += int(category == "test")
            elif self.matcher.runs_changed(reading):
                # The change itself was run: a script or program the job changed.
                self.ran_runs += 1
                self.last_ran = ordinal
        self._loop(kind, name, identity, digest, sleeping)
        if files:
            self._changed(files, ordinal)
        self.recent_calls.append(
            {
                "i": ordinal,
                "kind": kind,
                "name": name[:80],
                "text": flat[:MAX_TEXT] or None,
                "exit_code": exit_code,
                "status": "failed" if failed else "completed",
                "turn": self.turns + 1,
            }
        )

    def _failure(self, command: str, failed: bool, digest: str, ordinal: int, sleeping: bool) -> None:
        """Count a command's failures, and its runs of them, back to back.

        A run lasts while the same command fails again as the very next call
        and gives the same output. Any other call in between (work, a file
        change, a sleep) ends it, a failing poll whose output moves is waiting
        for something that moves, and a command that sleeps waits on purpose.
        """
        if not failed:
            self._failing.pop(command, None)
            return
        if command in self.failure_totals:
            self.failure_totals[command] += 1
        elif len(self.failure_totals) < MAX_TRACKED:
            self.failure_totals[command] = 1
        run, same, previous, last = self._failing.get(command, (0, True, digest, -2))
        if last != ordinal - 1:
            run, same = 0, True
        run += 1
        same = same and previous == digest
        if command in self._failing or len(self._failing) < MAX_TRACKED:
            self._failing[command] = (run, same, digest, ordinal)
        self.failure_longest = max(self.failure_longest, run)
        if (
            run >= REPEATED_FAILURES
            and same
            and not sleeping
            and (command in self.repeated or len(self.repeated) < MAX_DIAGNOSTICS)
        ):
            self.repeated[command] = max(run, self.repeated.get(command, 0))

    def _loop(self, kind: str, name: str, identity: str, digest: str, sleeping: bool) -> None:
        """Track runs of consecutive identical tool calls and whether their output repeats.

        File edits are not compared: adapters report a change's path but not
        its content, so successive edits of one file are never known to be
        the same call.
        """
        if kind == "file_change":
            self._close_run()
            return
        key = (kind, name, identity)
        if self._run and self._run[0] == key:
            self._run[1] += 1
            self._run[2] = self._run[2] and digest == self._run[3]
            return
        self._close_run()
        self._run = [key, 1, True, digest, sleeping]

    def _close_run(self) -> None:
        """Keep a run that is a loop: long, asleep nowhere, answered the same each time."""
        if not self._run:
            return
        (kind, name, identity), count, same_output, _, sleeping = self._run
        self._run = None
        self.loop_longest = max(self.loop_longest, count)
        if same_output:
            self.loop_longest_same_output = max(self.loop_longest_same_output, count)
        if count < TOOL_LOOP or not same_output or sleeping:
            return
        shown = identity[:MAX_TEXT]
        for loop in self.loops:
            if loop["key"] == (kind, name, shown):
                loop["count"] = max(loop["count"], count)
                return
        if len(self.loops) < MAX_DIAGNOSTICS:
            self.loops.append(
                {"key": (kind, name, shown), "name": name, "text": shown, "count": count}
            )

    def _changed(self, files: list[str], ordinal: int) -> None:
        self.last_change = ordinal
        self.changes += len(files)
        for path in files:
            if path not in self.files and len(self.files) < MAX_TRACKED:
                self.files[path] = ordinal
            if _is_document(path.replace("\\", "/").lower()):
                continue
            self.last_code_change = ordinal
            if path not in self.code_files and len(self.code_files) < MAX_TRACKED:
                self.code_files[path] = ordinal
            if len(self.matcher.changed) < MAX_TRACKED:
                self.matcher.changed.add(path.replace("\\", "/").rsplit("/", 1)[-1])

    def _error(self, adapter: str, message: Any) -> None:
        text = _text(message, 300)
        if not text:
            return
        self.error_count += 1
        self.errors.append({"adapter": adapter, "turn": self.turns + 1, "message": text})

    # ------------------------------------------------------------ views

    def as_dict(self) -> dict[str, Any]:
        """The compact trace: counts, the latest calls, files, errors and usage."""
        self._close_run()
        reports = self.usage_reports()
        return {
            "schema_version": SCHEMA,
            "adapters": sorted(self.adapters),
            "rows": self.rows,
            "rows_not_read": self.skipped_rows,
            "other_rows": self.other_rows,
            "non_json_rows": self.non_json_rows,
            "malformed_rows": self.malformed_rows,
            "oversized_rows": self.oversized_rows,
            "sessions": self.sessions,
            "turns": self.turns,
            "turns_failed": self.turns_failed,
            "usage": {**_total(reports), "reports": len(reports)},
            "turn_usage": list(self.turn_usage),
            "tool_calls": self.calls,
            "tool_calls_failed": self.calls_failed,
            "by_kind": dict(sorted(self.by_kind.items())),
            "commands": self.commands,
            "commands_failed": self.commands_failed,
            "test_commands": self.test_runs,
            "check_commands": self.check_runs,
            "build_commands": self.build_runs,
            "ran_commands": self.ran_runs,
            "calls": list(self.recent_calls),
            "files_changed": len(self.files),
            "files": sorted(self.files)[:MAX_FILES],
            "code_files": sorted(self.code_files)[:MAX_FILES],
            "error_count": self.error_count,
            "errors": list(self.errors),
            "repeated_failures": dict(
                sorted(self.repeated.items(), key=lambda item: (-item[1], item[0]))
            ),
            "loops": [dict(loop, key=list(loop["key"])) for loop in self.loops],
        }


def read_output(paths, *, test_commands=()) -> Trace:
    """Stream job output files into a Trace; an unreadable file is only counted."""
    trace = Trace(test_commands)
    for path in paths or ():
        try:
            stream = Path(path).open("rb")
        except OSError:
            trace.unreadable_files += 1
            continue
        with stream:
            for line in stream:
                if len(line) > MAX_LINE_BYTES:
                    trace.oversized_rows += 1
                    continue
                trace.feed_bytes(line)
    trace.finish()
    return trace


def summarize(
    trace: Trace,
    *,
    attempt_id: str | None = None,
    auto_resumes: Any = None,
    background_resumes: Any = None,
    started_at: Any = None,
    finished_at: Any = None,
    wall_seconds: Any = None,
    active_seconds: Any = None,
    partial: bool = False,
    pending: bool = False,
) -> dict[str, Any]:
    """The usage stored with a job: tokens by kind, work counts and time.

    attempts counts process launches (the first, in-place retries, automatic
    and background resumes); retries is the in-place share. wall_seconds is
    measured by the caller, or taken from the two timestamps. partial marks
    a summary read from an output that was cut, so its tokens are a lower bound.
    """
    reports = trace.usage_reports(pending=pending)
    auto = len(auto_resumes) if isinstance(auto_resumes, list) else 0
    background = len(background_resumes) if isinstance(background_resumes, list) else 0
    attempts = _launches(attempt_id) or trace.sessions or None
    adapters = sorted(trace.adapters)
    active = _seconds_known(active_seconds)
    wall = _seconds_known(wall_seconds)
    # Tokens are what the adapter reported; without a report they are unknown,
    # never zero (a cut log keeps its lower bound and says partial).
    tokens = (
        _total(reports)
        if reports
        else dict.fromkeys((*TOKEN_KINDS, "prompt_tokens", "total_tokens", "cache_hit_ratio"))
    )
    return {
        "schema_version": USAGE_SCHEMA,
        "adapter": adapters[0] if len(adapters) == 1 else "+".join(adapters) or None,
        **tokens,
        "usage_reported": bool(reports),
        "turns": trace.turns,
        "sessions": trace.sessions,
        "attempts": attempts,
        "retries": max(0, attempts - 1 - auto - background) if attempts is not None else None,
        "auto_resumes": auto,
        "tool_calls": trace.calls,
        "tool_calls_failed": trace.calls_failed,
        "commands": trace.commands,
        "commands_failed": trace.commands_failed,
        "check_commands": trace.check_runs,
        "files_changed": len(trace.files),
        # Claude only; absent when the output does not say.
        **({"stop_reason": trace.stop_reason} if trace.stop_reason else {}),
        **({"answer_models": list(trace.answer_models)} if trace.answer_models else {}),
        "wall_seconds": wall if wall is not None else _seconds_between(started_at, finished_at),
        "active_seconds": active,
        "partial": bool(partial),
    }


def _seconds_known(value: Any) -> float | None:
    """A duration the caller measured, in seconds; None for anything else."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return round(float(value), 1)
    return None


def reads_summary(
    trace: Trace, *, rules=None, rules_source=None, roots=()
) -> dict[str, Any]:
    """The reads stored with a job: what it opened, called and loaded, bounded.

    paths are named as the repository names them: an absolute path against the
    job's worktree and the project's registered roots, a relative one as it is.
    A file outside every root is kept as written, so that a rule which names
    it can be matched; a read outside that is not a file is only counted
    (outside), and so is a skill, which is known by its name. Documents are
    kept first when a job read more paths than MAX_READ_PATHS.
    rules are the ids the job's packet delivered and rules_source says where
    they were known (the dispatch record or the prompt file); None is unknown.
    """
    reads = trace.reads
    merged: dict[str, int] = {}
    outside = 0
    for path, count in reads.paths.items():
        relative = repository_path(path, roots)
        if relative is None:
            outside += count
            if skill_name(path) or not (is_governance(path) or has_extension(path)):
                continue  # a skill is known by its name; a path without a file is only counted
            relative = posixpath.normpath(path)
        merged[relative] = merged.get(relative, 0) + count
    ordered = sorted(
        merged.items(), key=lambda item: (not is_governance(item[0]), -item[1], item[0])
    )
    tools = sorted(reads.tools.items(), key=lambda item: (-item[1], item[0]))
    ids = list(dict.fromkeys(rule for rule in (rules or []) if isinstance(rule, str)))
    return {
        "schema_version": READS_SCHEMA,
        "commands": reads.commands,
        "reads": reads.reads,
        "searches": reads.searches,
        "editor_reads": reads.editor,
        "distinct": len(merged),
        "paths": dict(ordered[:MAX_READ_PATHS]),
        "paths_omitted": max(0, len(merged) - MAX_READ_PATHS),
        "outside": outside,
        "mcp_calls": reads.mcp_calls,
        "mcp": dict(tools[:MAX_READ_TOOLS]),
        "skills": sorted(reads.skills)[:MAX_SKILLS],
        "rules": ids[:MAX_RULES],
        "rules_source": rules_source,
        "attachments": list(reads.attachments),
    }


def delivered_rules(prompt: str) -> list[str] | None:
    """The rule ids a worker prompt delivered, or None when it carries no rules section.

    A prompt lists each rule it delivers as "[audience] rule_id: text" under
    Project rules, Lane rules or Domain rules. A resumed job's continuation
    text has none: its session holds the rules of the job it continues.
    """
    ids: list[str] = []
    section = found = False
    for line in prompt.splitlines():
        stripped = line.strip()
        if stripped in _RULE_SECTIONS:
            section = found = True
        elif not stripped:
            section = False
        elif section:
            match = _RULE_LINE.match(line)
            if match:
                ids.append(match["rule_id"])
    return list(dict.fromkeys(ids))[:MAX_RULES] if found else None


def is_reads(reads: Any) -> bool:
    return isinstance(reads, dict) and reads.get("schema_version") == READS_SCHEMA


def _is_usage(usage: Any) -> bool:
    return isinstance(usage, dict) and usage.get("schema_version") == USAGE_SCHEMA


def _percent(value: Any) -> str:
    return f"{100 * value:.1f}" if isinstance(value, (int, float)) else "-"


def _seconds(value: Any) -> str:
    return f"{value:.0f}" if isinstance(value, (int, float)) else "-"


def _stop_fields(usage: dict[str, Any]) -> str:
    """" stop=... answered=..." for the usage lines, or '' when neither is known."""
    text = f" stop={usage['stop_reason']}" if usage.get("stop_reason") else ""
    if usage.get("answer_models"):
        text += f" answered={','.join(usage['answer_models'])}"
    return text


def usage_short(usage: Any) -> str:
    """The wake message and job rows: token counts, turns, tool calls and wall time."""
    if not _is_usage(usage):
        return ""
    head = (
        f"in={usage.get('input_tokens', 0)} cached={usage.get('cached_input_tokens', 0)} "
        f"out={usage.get('output_tokens', 0)}"
        if usage.get("usage_reported")
        else "tokens=unreported"
    )
    line = (
        f"{head} turns={usage.get('turns', 0)} "
        f"tools={usage.get('tool_calls', 0)}/{usage.get('tool_calls_failed', 0)}"
    )
    if isinstance(usage.get("wall_seconds"), (int, float)):
        line += f" wall={usage['wall_seconds']:.0f}s"
    if usage.get("partial"):
        line += " partial=true"
    return line + _stop_fields(usage)


def usage_line(usage: Any) -> str:
    """One line for worker report with everything the stored usage holds."""
    if not _is_usage(usage):
        return ""
    if usage.get("usage_reported"):
        tokens = (
            f"in={usage.get('input_tokens', 0)} cached={usage.get('cached_input_tokens', 0)} "
            f"cache_write={usage.get('cache_write_input_tokens', 0)} "
            f"out={usage.get('output_tokens', 0)}"
            + (
                f" reasoning={usage['reasoning_output_tokens']}"
                if usage.get("reasoning_output_tokens")
                else ""
            )
            + f" cache_hit={_percent(usage.get('cache_hit_ratio'))}%"
        )
    else:
        tokens = "tokens=unreported"
    active = usage.get("active_seconds")
    line = (
        f"{tokens} | turns={usage.get('turns', 0)} attempts={usage.get('attempts')} "
        f"retries={usage.get('retries')} auto_resumes={usage.get('auto_resumes', 0)} | "
        f"tools={usage.get('tool_calls', 0)} failed={usage.get('tool_calls_failed', 0)} | "
        f"commands={usage.get('commands', 0)} failed={usage.get('commands_failed', 0)} "
        f"checks={usage.get('check_commands', 0)} | files_changed={usage.get('files_changed', 0)} | "
        f"wall={usage.get('wall_seconds')}s"
        + (f" active={active}s" if isinstance(active, (int, float)) else "")
        + (" | partial=true" if usage.get("partial") else "")
    )
    if usage.get("adapter"):
        line += f" | adapter={usage['adapter']}"
    if stop := _stop_fields(usage):
        line += " |" + stop
    return "usage: " + line


# ---------------------------------------------------------------- behaviour


def behaviour_report(trace: Trace, *, completed: bool = True) -> dict[str, Any]:
    """Diagnostics for what the job's tool calls look like; warnings only.

    Shaped like diagnostics.run_checks so diagnostics.record_event can journal
    it, and never a reason to fail the job. untested-change is reported for
    completed jobs only: an interrupted job is unfinished by definition.

    On real jobs nearly every long run of identical calls is a status poll
    (tail, ps, gh run view) while the agent waits for work it started, and a
    failing poll (test -f, a busy gate) fails until what it waits for is
    ready. Both loop checks therefore need the result to be the same each
    time and the command not to sleep: what is left is a call that cannot
    produce anything new, run again and again.
    """
    trace._close_run()
    values: list[dict[str, Any]] = []
    for command, count in sorted(
        trace.repeated.items(), key=lambda item: (-item[1], item[0])
    ):
        values.append(
            diagnostics.diagnostic(
                message=(
                    f"the same command failed {count} times in a row with the same "
                    f"output and nothing else in between: {command[:160]}"
                ),
                severity="warning",
                check_id="behaviour/repeated-failure",
                fix=(
                    "Change something before running it again, wait with a sleep, "
                    "or stop and report what blocks it"
                ),
                why="A command that keeps failing the same way is a loop",
            )
        )
    failing = {command[:MAX_TEXT] for command in trace.repeated}
    for loop in sorted(trace.loops, key=lambda item: (-item["count"], item["name"])):
        if loop["key"][0] == "command" and loop["text"] in failing:
            continue  # the same run, already reported as a repeated failure
        values.append(
            diagnostics.diagnostic(
                message=(
                    f"the same tool call ran {loop['count']} times in a row and "
                    f"returned the same result each time: "
                    f"{loop['name']} {loop['text'] or ''}".rstrip()
                ),
                severity="warning",
                check_id="behaviour/tool-loop",
                fix=(
                    "Wait with a sleep or a blocking wait, change the request, "
                    "or stop; do not repeat the call"
                ),
                why="Repeating an identical call cannot produce a different answer",
            )
        )
    if (
        completed
        and trace.code_files
        and trace.last_check < trace.last_code_change
        and trace.last_ran < trace.last_code_change
    ):
        names = sorted(trace.code_files)
        values.append(
            diagnostics.diagnostic(
                message=(
                    f"{len(names)} code or config file(s) changed and no test or check "
                    f"command ran after the last change: {', '.join(names[:3])}"
                ),
                severity="warning",
                check_id="behaviour/untested-change",
                path=names[0],
                fix="Run the project's test or check command after the last code change and read its result",
                why=(
                    "A change that was never exercised cannot be described as verified; "
                    "project-specific commands count only when registered in continuity-checks.toml"
                ),
            )
        )
    values = values[:MAX_DIAGNOSTICS]
    return {
        "checks": [
            {
                "id": "behaviour",
                "command": f"job_trace: {OUTPUT_FILE}",
                "status": "pass",  # warnings only: behaviour never fails a job
                "seconds": 0.0,
                "diagnostics": values,
                "output_tail": "",
            }
        ],
        "diagnostics": values,
        "counts": diagnostics.counts(values),
        "summary": diagnostics.render_summary(values),
        "changed_files": sorted(trace.code_files)[:20],
    }


def _is_document(lowered_path: str) -> bool:
    """A change that is not the code or configuration a test would exercise.

    Notes, reports and documentation are that, and so is what a worker writes
    about a run (verification.json) and a file without an extension that
    names no build file (a STOP marker).
    """
    name = lowered_path.rsplit("/", 1)[-1]
    if name == "cmakelists.txt":
        return False  # a build description, whatever its suffix says
    stem, dot, suffix = name.rpartition(".")
    if not dot:
        return name not in _CODE_NAMES
    if "." + suffix in _DOC_SUFFIX or stem in _DOC_NAMES:
        return True
    if any(name in stem for name in _EVIDENCE_NAMES) and "." + suffix in _DATA_SUFFIX:
        return True
    return (
        lowered_path.startswith("docs/")
        or "/docs/" in lowered_path
    )


def behaviour_section(report: dict[str, Any]) -> str:
    """The Behaviour section for a job report, or '' without diagnostics."""
    if not report.get("diagnostics"):
        return ""
    return "## Behaviour\n\n" + report["summary"] + "\n"


# ---------------------------------------------------------------- aggregate


def _median(values: list[float]) -> float | None:
    return round(statistics.median(values), 1) if values else None


def _sum(usage: list[dict[str, Any]], key: str) -> int:
    return sum(int(u.get(key) or 0) for u in usage)


def figures(records: list[dict[str, Any]]) -> dict[str, Any]:
    """Usage and outcome figures for ended jobs; unreported usage is never a zero."""
    status = [(r.get("job_status") or r.get("status")) for r in records]
    usage = [r["usage"] for r in records if isinstance(r.get("usage"), dict)]
    reported = [u for u in usage if u.get("usage_reported")]
    tokens = {kind: _sum(reported, kind) for kind in TOKEN_KINDS}
    tokens["total"] = _sum(reported, "total_tokens")
    prompt = _sum(reported, "prompt_tokens")
    tools = _sum(usage, "tool_calls")
    tools_failed = _sum(usage, "tool_calls_failed")
    return {
        "jobs": len(records),
        "completed": status.count("completed"),
        "failed": sum(value in ENDED[1:] for value in status),
        "jobs_with_usage": len(reported),
        "jobs_without_usage": len(records) - len(reported),
        "tokens": tokens,
        "median_tokens": {
            "input": _median([int(u.get("input_tokens") or 0) for u in reported]),
            "output": _median([int(u.get("output_tokens") or 0) for u in reported]),
            "total": _median([int(u.get("total_tokens") or 0) for u in reported]),
        },
        "cache_hit_ratio": round(tokens["cached_input_tokens"] / prompt, 4) if prompt else None,
        "median_wall_seconds": _median(
            [
                float(u["wall_seconds"])
                for u in usage
                if isinstance(u.get("wall_seconds"), (int, float))
            ]
        ),
        "turns": _sum(usage, "turns"),
        "retries": _sum(usage, "retries"),
        "auto_resumes": _sum(usage, "auto_resumes"),
        "tool_calls": tools,
        "tool_calls_failed": tools_failed,
        "failed_tool_call_ratio": round(tools_failed / tools, 4) if tools else None,
        "commands": _sum(usage, "commands"),
        "files_changed": _sum(usage, "files_changed"),
    }


def aggregate(records: list[dict[str, Any]], *, by: str = "model") -> list[dict[str, Any]]:
    """Ended jobs that carry usage, grouped by model, card (task) or assignee."""
    if by not in {"model", "card", "assignee"}:
        raise ValueError("by must be model, card or assignee")
    field = "task_id" if by == "card" else by
    groups: dict[str, list[dict[str, Any]]] = {}
    for record in records:
        if not isinstance(record.get("usage"), dict):
            continue
        groups.setdefault(str(record.get(field) or "unknown"), []).append(record)
    rows = [{"key": key, **figures(items)} for key, items in groups.items()]
    return sorted(rows, key=lambda row: (-row["tokens"]["total"], row["key"]))


def usage_table(report: dict[str, Any]) -> str:
    """Text for worker usage: a header and one line per group, totals last."""
    rows = [{**report.get("totals", {}), "key": "total"}, *report.get("groups", [])]
    lines = [
        f"usage by {report.get('by')} project={report.get('project_id') or 'all'} "
        f"since={report.get('since') or 'all'}: jobs={report.get('jobs')} "
        f"with_usage={report.get('jobs_with_usage')} "
        f"without_usage={report.get('jobs_without_usage')}"
        + (f" rescanned={report['rescanned']}" if report.get("rescanned") else "")
    ]
    lines.append(
        f"{'group':28} {'jobs':>4} {'done':>4} {'fail':>4} {'usage':>5} "
        f"{'input':>12} {'cache%':>6} {'output':>10} {'med_in':>10} "
        f"{'med_wall_s':>10} {'tools':>6} {'fail%':>5}"
    )
    for row in rows:
        tokens = row.get("tokens") or {}
        median = row.get("median_tokens") or {}
        lines.append(
            f"{str(row.get('key'))[:28]:28} {row.get('jobs', 0):>4} "
            f"{row.get('completed', 0):>4} {row.get('failed', 0):>4} "
            f"{row.get('jobs_with_usage', 0):>5} {tokens.get('input_tokens', 0):>12} "
            f"{_percent(row.get('cache_hit_ratio')):>6} {tokens.get('output_tokens', 0):>10} "
            f"{median.get('input') or 0:>10} "
            f"{_seconds(row.get('median_wall_seconds')):>10} "
            f"{row.get('tool_calls', 0):>6} {_percent(row.get('failed_tool_call_ratio')):>5}"
        )
    if report.get("jobs_without_usage"):
        lines.append(
            "jobs without usage ended without a usage report or predate this record; "
            "continuity worker usage --rescan reads their output"
        )
    return "\n".join(lines)
