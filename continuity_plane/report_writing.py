"""Conservative, non-blocking writing-quality checks for final worker reports."""

from __future__ import annotations

import argparse
import json
import re
import tomllib
from pathlib import Path
from typing import Any

POLICY_SECTION = "report_writing"
DEFAULT_ECHO_OVERLAP = 0.8
DEFAULT_ECHO_MIN_TOKENS = 12
MAX_POLICY_BYTES = 262_144

CHECKS = {
    "opening": "Lead with the outcome or decision, not throat-clearing or a bare topic.",
    "filler": "Replace the vague claim with a specific, verifiable result.",
    "evidence": "Add concrete evidence: a test count, exit code, commit SHA, file:line, or unit-bearing measurement.",
    "closing": "End with the last concrete fact or next action, not a recap section or pleasantry.",
    "task-echo": "Replace repeated task wording with what changed and what was verified.",
}

FILLER = (
    "显著提升",
    "全面优化",
    "至关重要",
    "赋能",
    "无缝",
    "颠覆",
    "robust",
    "seamless",
    "crucial",
    "pivotal",
)

# Literal technical compounds that contain a short Chinese filler stem without being buzzwords.
_CJK_LITERAL_EXCEPTIONS: dict[str, tuple[str, ...]] = {
    "无缝": ("无缝隙", "无缝钢管", "无缝管"),
}
_CJK_NEGATION_SUFFIXES = ("未见", "没有", "并无", "并未", "毫无", "无", "不", "未", "非", "没")

_FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})")
_HEADING_RE = re.compile(r"^\s*(#{1,6})\s+(.+?)\s*#*\s*$")
_LIST_OR_QUOTE_PREFIX_RE = re.compile(r"^\s*(?:[-*+]\s+|\d+[.)]\s+|>\s+)+")
_ASCII_WORD_EDGE_RE = re.compile(r"^[A-Za-z0-9_]")
_ASCII_WORD_END_RE = re.compile(r"[A-Za-z0-9_]$")
_URL_RE = re.compile(r"https?://\S+", re.I)

# Continuity-appended sections at the tail of stored reports; excluded when re-linting a saved file.
_MACHINE_SECTION_HEADINGS = frozenset(
    {
        "repository facts (from git, not from the worker)",
        "commits fetched to authority",
        "diagnostics",
        "behaviour",
        "writing quality warnings",
    }
)

# --- 1. Opening patterns (throat-clearing, empty completion, or bare topic) ---

_OPENING_META_EN = re.compile(
    r"^(?:"
    r"this\s+(?:report|document|summary|note|update)\s+"
    r"(?:describes|summarizes|covers|documents|outlines|presents|details|discusses|is\s+about)\b"
    r"|(?:here|below)\s+is\s+(?:a\s+|the\s+|my\s+|our\s+)?(?:summary|report|update|overview)\b"
    r"|in\s+this\s+(?:run|session|round|turn|iteration|report),?\s+(?:i|we)\s+"
    r"(?:worked\s+on|looked\s+into|investigated|addressed\s+the\s+task|completed\s+the\s+task|finished\s+the\s+work)\b"
    r"|(?:i\s+have|i've|i|we\s+have|we've|we)\s+"
    r"(?:completed|finished|done|wrapped\s+up|addressed|implemented|made)\s+"
    r"(?:the\s+|this\s+|all\s+)?(?:requested\s+|assigned\s+|above\s+|necessary\s+|relevant\s+)?"
    r"(?:task|work|card|changes|updates|fixes|modifications|items|requirements)[.!]?\s*$"
    r"|update:\s*(?:completed|done|finished|in\s+progress)[.!]?\s*$"
    r")",
    re.I,
)

_OPENING_META_ZH = re.compile(
    r"^(?:"
    r"(?:本报告|本文|这篇报告|以下报告|现将(?:本轮|本次)?)(?:主要)?(?:介绍|说明|总结|汇报|概述|记录|围绕|阐述)"
    r"|(?:本轮|本次|目前|当前)?(?:我|我们)?(?:工作|任务|卡片|需求|开发)"
    r"(?:已经|已|全部|均已|顺利)*(?:完成|结束|收尾|处理完毕|修改完毕)[。！!.]?\s*$"
    r"|(?:本轮|本次|目前|当前)?(?:我|我们)?(?:已经|已|均已|顺利)?"
    r"(?:完成了?|做完了?|处理完(?:了|毕)?|修改完(?:了|毕)?|结束|收尾)"
    r"(?:(?:本卡|本次|本轮|上述|以上|相关|全部|所有|要求|指派|预期|必要|对应|的)\s*)*"
    r"(?:工作|任务|卡片|需求|修改|改动|修复|开发|内容|调整|事项)?[。！!.]?\s*$"
    r"|(?:本轮|本次|我|我们)(?:主要)?(?:围绕|针对|对)[^，。；,\n]{1,40}(?:进行了|做了|开展了)"
    r"(?:排查|分析|调研|研究|探讨|处理|梳理|尝试)[。！!.]?\s*$"
    r")"
)

_OPENING_TOPIC_ZH = re.compile(
    r"^(?:"
    r"(?:主题|题目|议题|事项|范围)\s*[：:]\s*[^。！？!\n]+$"
    r"|(?:关于|针对)[^，。：:；\n]{2,50}的"
    r"(?:(?:报告|说明|汇报|分析|调研|排查|总结|情况|记录|更新|实现|设计|方案|整理)(?:[与及和、/]|以及)?)+[。.]?\s*$"
    r"|(?:本轮|本次)?(?:工作|任务)?的?主题(?:是|为)[^。！？!\n]+[。.]?\s*$"
    r")"
)

_OPENING_NOMINAL_TOPIC_ZH = re.compile(
    r"^[A-Za-z0-9_\u3400-\u9fff/.-]{2,40}的"
    r"(?:(?:实现|设计|排查|分析|调研|说明|报告|方案|整理)(?:[与及和、/]|以及)?)+[。.]?\s*$"
)
_ZH_VERDICT_SIGNAL = re.compile(
    r"(?:完成|通过|失败|修复|新增|删除|移除|改为|降至|升至|提升至|缩短|减少|阻塞|原因|结论|支持|拦截|拒绝)"
)

_OPENING_TOPIC_LABEL_EN = re.compile(
    r"^(?:topic|subject|scope|regarding|re)\s*:\s*\S.*$",
    re.I,
)
_OPENING_TOPIC_PHRASE_EN = re.compile(
    r"^(?:an?\s+|the\s+)?(?:investigation|analysis|overview|report|notes|update|discussion|study|exploration)\s+"
    r"(?:of|on|into|for|about|regarding)\s+[^.!?\n]+[.!]?\s*$",
    re.I,
)
_EN_FINITE_VERDICT_VERB = re.compile(
    r"\b(?:is|are|was|were|has|have|had|fixes|fixed|adds|added|removes|removed|"
    r"reduces|reduced|passes|passed|fails|failed|blocks|blocked|causes|caused|"
    r"prevents|prevented|resolves|resolved|eliminates|eliminated|cuts|cut|drops|dropped)\b",
    re.I,
)

# --- 3. Concrete evidence patterns ---
# Restricted to: test counts, command exit codes, commit hashes, file:line refs,
# and numeric measurements carrying explicit engineering units.

_EVIDENCE_TEST_COUNT = re.compile(
    r"(?:"
    r"\b\d+\s+(?:unit\s+|integration\s+|regression\s+)?(?:tests?|specs?|assertions?|cases?)\s+"
    r"(?:pass(?:ed|ing)?|fail(?:ed|ing)?|ran|run|ok|succeeded|skipped)\b"
    r"|\b(?:tests?\s+pass(?:ed)?|tests?\s+failed|tests?\s+skipped|ran|passed|failed)\s*[:=]\s*\d+\b"
    r"|\bRan\s+\d+\s+tests?\b"
    r"|\b\d+\s+(?:passed|failed|skipped)\b"
    r"|\b\d+\s*/\s*\d+\s*(?:项|个|条)?\s*(?:tests?\s*)?(?:pass(?:ed)?|ok|通过)\b"
    r"|\d+\s*(?:项|个|条|组|例)?\s*(?:单测|单元测试|集成测试|回归测试|全量测试|测试|用例)"
    r"\s*(?:全部|均|已)?\s*(?:通过|失败|跳过|跑通)"
    r"|(?:单测|单元测试|集成测试|回归测试|全量测试|测试|用例)\s*(?:通过|失败|跳过|共跑|运行)\s*[:：=]?\s*\d+"
    r"|\d+\s*通过[\s,，、/]+\d+\s*(?:失败|跳过)"
    r")",
    re.I,
)

_EVIDENCE_EXIT_CODE = re.compile(
    r"(?:"
    r"\b(?:exit(?:ed)?(?:\s+with)?(?:\s+(?:code|status))?|return\s*code|returncode|status\s+code|rc)"
    r"\s*[=:]?\s*\d+\b"
    r"|(?:退出码|返回码|状态码|进程返回|测试返回|命令返回)\s*(?:为|是|[=:：])?\s*\d+\b"
    r")",
    re.I,
)

# Lowercase hex SHA containing at least one digit (avoids English a-f words such as "defaced"
# and hyphenated UUID segments), or an explicit "commit <hex>" / "提交 <hex>" reference.
_EVIDENCE_COMMIT_SHA = re.compile(
    r"(?:"
    r"(?<![0-9A-Za-z_-])(?=[0-9a-f]*\d)[0-9a-f]{7,40}(?![0-9A-Za-z_-])"
    r"|(?:\bcommit|提交)\s*[`'\"]?[0-9a-f]{7,40}[`'\"]?(?![0-9A-Za-z_-])"
    r")"
)

_EVIDENCE_FILE_LINE = re.compile(
    r"(?<![A-Za-z0-9_])[\w./-]+\.[A-Za-z][A-Za-z0-9]{0,9}(?::\d+(?::\d+)?|#L\d+)\b"
)

_EVIDENCE_MEASUREMENT_CI = re.compile(
    r"(?<![A-Za-z0-9_])\d+(?:\.\d+)?\s*"
    r"(?:ns|us|µs|μs|ms|secs?|seconds?|mins?|minutes?|hours?|hrs?|"
    r"kib|mib|gib|tib|kb|mb|gb|tb|bytes?|"
    r"fps|qps|rps|ops/s|req/s|mb/s|mib/s|kb/s|kib/s|gbps|mbps|kbps|"
    r"khz|mhz|ghz|hz|pct|ppm)(?![A-Za-z0-9_])",
    re.I,
)
_EVIDENCE_MEASUREMENT_CS = re.compile(
    r"(?:"
    r"(?<![A-Za-z0-9_])\d+(?:\.\d+)?\s*(?:s|B)(?![A-Za-z0-9_/])"
    r"|(?<![A-Za-z0-9_])\d+(?:\.\d+)?(?:%|x\b)"
    r"|\d+(?:\.\d+)?\s*(?:毫秒|微秒|纳秒|秒|分钟|小时|字节|千字节|兆字节|帧/秒|帧/s|次/秒|次/s|百分点|倍)"
    r")"
)

# --- 4. Closing patterns (recap headings, recap openers, pleasantries) ---

_CLOSING_HEADING_PREFIX = re.compile(
    r"^(?:\d+(?:\.\d+)*[.、)\s]+|[一二三四五六七八九十]+[、.\s]+)"
)
_CLOSING_HEADING_ALWAYS = re.compile(
    r"^(?:总结|小结|结语|总结与展望|结论与总结|汇总总结|"
    r"conclusions?|in\s+conclusion|to\s+summarize|wrap[- ]?up|"
    r"closing(?:\s+remarks|\s+thoughts)?|final\s+thoughts)[：:。.!！]?$",
    re.I,
)
_CLOSING_HEADING_TRAILING = re.compile(r"^summary[：:。.!！]?$", re.I)

_CLOSING_PARA_ZH = re.compile(
    r"(?:"
    r"(?:^|[\n。！？；])\s*(?:[-*+>]+\s+|\*{1,2}|_{1,2})*(?:"
    r"总之|综上(?:所述)?|总而言之|总的来(?:看|说)|总体(?:而言|来说)|整体(?:而言|来说)|归纳起来|简言之|概括(?:来说|而言)"
    r"|(?:最后|以上)?(?:做个|简单)?(?:总结|小结)(?:一下|如下|来说|而言)?(?:\*{1,2}|_{1,2})?\s*[：:,，。]"
    r"|(?:总结|小结)(?:\*{1,2}|_{1,2})?\s*(?:[：:,，]|本次|本轮|上述|以上)"
    r")"
    r"|希望对(?:你|您|大家)有(?:所)?帮助|希望有所帮助"
    r"|如有(?:任何)?(?:需要|疑问|问题|不妥)"
    r"|欢迎随时(?:联系|指出|沟通|反馈|交流)"
    r"|请随时(?:告诉我|联系|指正|告知)"
    r"|敬请指正|请多指教"
    r")"
)

_CLOSING_PARA_EN = re.compile(
    r"(?:"
    r"\b(?:in\s+summary|to\s+summarize|to\s+sum\s+up|in\s+conclusion|to\s+conclude|"
    r"all\s+in\s+all|wrapping\s+up|to\s+recap)\b"
    r"|(?:^|[\n.!?]\s*)overall,\s+(?:this|the|we|i)\b"
    r"|\b(?:hope\s+this\s+helps|let\s+me\s+know\s+if\s+you\s+(?:need|have|want)|"
    r"feel\s+free\s+to\s+(?:ask|reach\s+out|contact)|please\s+let\s+me\s+know|"
    r"happy\s+to\s+help|if\s+you\s+have\s+any\s+questions)\b"
    r")",
    re.I,
)


def extract_author_text(text: str) -> str:
    """Drop Continuity-appended trailer sections while preserving original top line numbers."""
    lines = text.splitlines()
    is_generated_envelope = bool(
        lines
        and lines[0].startswith("# Report: ")
        and any(
            line.strip()
            in {
                "## Repository facts (from git, not from the worker)",
                "## Writing quality warnings",
                "## Not verified",
            }
            or re.match(r"^- (?:pass|fail|not-run|passed|failed): .+ — `.+` → ", line.strip())
            for line in lines
        )
    )
    trailer_headings = (
        _MACHINE_SECTION_HEADINGS | {"checks", "not verified"}
        if is_generated_envelope
        else _MACHINE_SECTION_HEADINGS
    )
    in_fence = False
    fence_marker = ""
    cut = len(lines)
    for index, raw in enumerate(lines):
        fence = _FENCE_RE.match(raw)
        if fence:
            token = fence.group(1)[0]
            if not in_fence:
                in_fence = True
                fence_marker = token
            elif token == fence_marker:
                in_fence = False
            continue
        if in_fence:
            continue
        heading = _HEADING_RE.match(raw)
        if heading and heading.group(2).strip().casefold() in trailer_headings:
            cut = index
            break
    return "\n".join(lines[:cut])


def _prose_structure(
    author_text: str,
) -> tuple[list[tuple[int, str]], list[tuple[int, int, str]], list[tuple[int, str]]]:
    """Parse non-code lines, headings, and prose paragraphs with 1-based starting lines.

    Returns ``(non_code_lines, headings, paragraphs)`` where:
    - ``non_code_lines`` is ``[(line_no, text), ...]`` outside fenced code blocks
    - ``headings`` is ``[(line_no, level, title), ...]`` outside fenced code blocks
    - ``paragraphs`` is ``[(start_line_no, paragraph_text), ...]`` of non-heading prose
    """
    non_code_lines: list[tuple[int, str]] = []
    headings: list[tuple[int, int, str]] = []
    paragraphs: list[tuple[int, str]] = []
    current_lines: list[str] = []
    current_start = 1
    in_fence = False
    fence_marker = ""

    def flush() -> None:
        if current_lines:
            joined = "\n".join(current_lines).strip()
            if joined:
                paragraphs.append((current_start, joined))
            current_lines.clear()

    for line_no, raw in enumerate(author_text.splitlines(), 1):
        fence = _FENCE_RE.match(raw)
        if fence:
            flush()
            token = fence.group(1)[0]
            if not in_fence:
                in_fence = True
                fence_marker = token
            elif token == fence_marker:
                in_fence = False
            continue
        if in_fence:
            continue
        non_code_lines.append((line_no, raw))
        heading = _HEADING_RE.match(raw)
        if heading:
            flush()
            headings.append((line_no, len(heading.group(1)), heading.group(2).strip()))
            continue
        if not raw.strip():
            flush()
            continue
        if not current_lines:
            current_start = line_no
        current_lines.append(raw)
    flush()
    return non_code_lines, headings, paragraphs


def _first_sentence(paragraph: str) -> str:
    first_line = _LIST_OR_QUOTE_PREFIX_RE.sub("", paragraph.splitlines()[0].strip()).strip()
    if not first_line:
        return ""
    match = re.search(r"[。！？!?]|(?<!\d)\.(?=\s|$)", first_line)
    if match:
        return first_line[: match.end()].strip()
    return first_line


def _is_weak_opening(sentence: str) -> bool:
    if not sentence:
        return False
    if _OPENING_META_EN.search(sentence) or _OPENING_META_ZH.search(sentence):
        return True
    if _OPENING_TOPIC_ZH.search(sentence) or _OPENING_TOPIC_LABEL_EN.search(sentence):
        return True
    if _OPENING_NOMINAL_TOPIC_ZH.search(sentence) and not _ZH_VERDICT_SIGNAL.search(sentence):
        return True
    if _OPENING_TOPIC_PHRASE_EN.search(sentence) and not _EN_FINITE_VERDICT_VERB.search(sentence):
        return True
    return False


def _filler_pattern(word: str) -> re.Pattern[str]:
    escaped = re.escape(word)
    prefix = r"(?<![A-Za-z0-9_])" if _ASCII_WORD_EDGE_RE.search(word) else ""
    suffix = r"(?![A-Za-z0-9_])" if _ASCII_WORD_END_RE.search(word) else ""
    flags = re.I if word.isascii() else 0
    return re.compile(f"{prefix}{escaped}{suffix}", flags)


def _find_filler_line(non_code_lines: list[tuple[int, str]], word: str) -> int | None:
    pattern = _filler_pattern(word)
    is_cjk = any("\u3400" <= ch <= "\u9fff" for ch in word)
    exceptions = _CJK_LITERAL_EXCEPTIONS.get(word, ())
    for line_no, line in non_code_lines:
        for match in pattern.finditer(line):
            if exceptions and line[match.start() :].startswith(exceptions):
                continue
            if is_cjk:
                before = line[max(0, match.start() - 2) : match.start()]
                if any(before.endswith(neg) for neg in _CJK_NEGATION_SUFFIXES):
                    continue
            return line_no
    return None


def _has_concrete_evidence(author_text: str) -> bool:
    without_urls = _URL_RE.sub("", author_text)
    return bool(
        _EVIDENCE_TEST_COUNT.search(author_text)
        or _EVIDENCE_EXIT_CODE.search(author_text)
        or _EVIDENCE_COMMIT_SHA.search(without_urls)
        or _EVIDENCE_FILE_LINE.search(without_urls)
        or _EVIDENCE_MEASUREMENT_CI.search(author_text)
        or _EVIDENCE_MEASUREMENT_CS.search(author_text)
    )


def _closing_location(
    headings: list[tuple[int, int, str]],
    paragraphs: list[tuple[int, str]],
) -> str | None:
    first_content_line = min(
        (*(line_no for line_no, _, _ in headings), *(line_no for line_no, _ in paragraphs)),
        default=1,
    )
    if headings:
        candidates = [headings[-1]]
        later_levels = [lvl for ln, lvl, _ in headings if ln > first_content_line]
        if later_levels:
            top_level = min(later_levels)
            last_top = next(
                (h for h in reversed(headings) if h[0] > first_content_line and h[1] <= top_level),
                None,
            )
            if last_top and last_top not in candidates:
                candidates.append(last_top)
        for cand_line, _, raw_title in candidates:
            cleaned = _CLOSING_HEADING_PREFIX.sub("", raw_title).strip()
            if _CLOSING_HEADING_ALWAYS.match(cleaned):
                return f"{cand_line}:1"
            if _CLOSING_HEADING_TRAILING.match(cleaned) and cand_line > first_content_line:
                return f"{cand_line}:1"
    if paragraphs:
        start_line, last_para = paragraphs[-1]
        match = _CLOSING_PARA_ZH.search(last_para) or _CLOSING_PARA_EN.search(last_para)
        if match:
            offset_lines = last_para[: match.start()].count("\n")
            if last_para[match.start() : match.start() + 1] == "\n":
                offset_lines += 1
            return f"{start_line + offset_lines}:1"
    return None


def _normalized_tokens(value: str) -> set[str]:
    tokens = set(re.findall(r"[a-z0-9_]{2,}", value.casefold()))
    for run in re.findall(r"[\u3400-\u9fff]+", value):
        tokens.update(run[index : index + 2] for index in range(len(run) - 1))
    return tokens


def lint(text: str, *, task_body: str = "", rules: dict[str, Any] | None = None) -> list[dict[str, str]]:
    """Return structured writing warnings without modifying or rejecting ``text``."""
    cfg = rules if isinstance(rules, dict) else {}
    if cfg.get("enabled") is False:
        return []
    disabled = {str(item) for item in (cfg.get("disabled") or ())}
    base_fillers = cfg.get("filler_words")
    fillers = list(base_fillers) if isinstance(base_fillers, (list, tuple)) else list(FILLER)
    extra_fillers = cfg.get("extra_filler_words")
    if isinstance(extra_fillers, (list, tuple)):
        for item in extra_fillers:
            if item not in fillers:
                fillers.append(item)

    author_text = extract_author_text(text)
    if not author_text.strip():
        return []

    non_code_lines, headings, paragraphs = _prose_structure(author_text)
    warnings: list[dict[str, str]] = []

    def add(code: str, location: str, match: str = "") -> None:
        if code not in disabled:
            entry = {"code": code, "location": location, "suggestion": CHECKS[code]}
            if match:
                entry["match"] = match
            warnings.append(entry)

    if paragraphs:
        first_line, first_para = paragraphs[0]
        if _is_weak_opening(_first_sentence(first_para)):
            add("opening", f"{first_line}:1")

    for raw_word in fillers:
        word = str(raw_word).strip()
        if not word:
            continue
        found_line = _find_filler_line(non_code_lines, word)
        if found_line is not None:
            add("filler", f"{found_line}:1", word)

    if not _has_concrete_evidence(author_text):
        add("evidence", "document")

    closing_loc = _closing_location(headings, paragraphs)
    if closing_loc is not None:
        add("closing", closing_loc)

    if task_body and task_body.strip() and paragraphs:
        try:
            overlap_threshold = float(cfg.get("task_echo_overlap", DEFAULT_ECHO_OVERLAP))
        except (TypeError, ValueError):
            overlap_threshold = DEFAULT_ECHO_OVERLAP
        try:
            min_tokens = max(1, int(cfg.get("task_echo_min_tokens", DEFAULT_ECHO_MIN_TOKENS)))
        except (TypeError, ValueError):
            min_tokens = DEFAULT_ECHO_MIN_TOKENS
        source = _normalized_tokens(task_body)
        if source:
            for index, (_, paragraph) in enumerate(paragraphs, 1):
                words = _normalized_tokens(paragraph)
                if len(words) >= min_tokens and len(words & source) / len(words) >= overlap_threshold:
                    add("task-echo", f"paragraph:{index}")
                    break
    return warnings


def parse_rules_toml(text: str) -> dict[str, Any]:
    """Extract and sanitize ``[report_writing]`` settings from ``continuity-checks.toml`` text."""
    if not text or len(text.encode("utf-8")) > MAX_POLICY_BYTES:
        return {}
    try:
        raw = tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        return {}
    section = raw.get(POLICY_SECTION)
    return sanitize_rules(section) if isinstance(section, dict) else {}


def sanitize_rules(raw: Any) -> dict[str, Any]:
    """Normalize a project ``report_writing`` config dict; invalid fields fall back safely."""
    if not isinstance(raw, dict):
        return {}
    out: dict[str, Any] = {}
    if isinstance(raw.get("enabled"), bool):
        out["enabled"] = raw["enabled"]
    for list_key in ("disabled", "filler_words", "extra_filler_words"):
        val = raw.get(list_key)
        if isinstance(val, (list, tuple)):
            out[list_key] = [str(v).strip() for v in val if isinstance(v, str) and v.strip()]
    if "task_echo_overlap" in raw and not isinstance(raw["task_echo_overlap"], bool):
        try:
            overlap = float(raw["task_echo_overlap"])
            if 0.0 < overlap <= 1.0:
                out["task_echo_overlap"] = overlap
        except (TypeError, ValueError):
            pass
    if "task_echo_min_tokens" in raw and not isinstance(raw["task_echo_min_tokens"], bool):
        try:
            min_tokens = int(raw["task_echo_min_tokens"])
            if min_tokens >= 1:
                out["task_echo_min_tokens"] = min_tokens
        except (TypeError, ValueError):
            pass
    return out


def load_rules(
    data_root: Path | str | None = None,
    project_id: str | None = None,
    root: Path | str | None = None,
) -> dict[str, Any]:
    """Load per-project ``report_writing`` rules from integration policy, checkout, and project context.

    Never raises: missing or malformed configuration yields defaults.
    """
    from . import verification_gate

    merged: dict[str, Any] = {}
    loaded_from_integration = False
    if project_id:
        try:
            integration_root, ref = verification_gate.integration_source(data_root, project_id)
            if integration_root and ref:
                commit = (
                    verification_gate._git(integration_root, "rev-parse", "--verify", f"{ref}^{{commit}}")
                    or ""
                ).strip()
                if commit:
                    blob = verification_gate._git(
                        integration_root, "show", f"{commit}:{verification_gate.POLICY_FILE}"
                    )
                    if blob is not None:
                        merged.update(parse_rules_toml(blob))
                        loaded_from_integration = True
                if not loaded_from_integration:
                    candidate = Path(integration_root) / verification_gate.POLICY_FILE
                    if candidate.is_file():
                        merged.update(parse_rules_toml(candidate.read_text(encoding="utf-8")))
                        loaded_from_integration = True
        except Exception:
            # Advisory policy lookup must never interrupt report saving or CLI execution.
            pass
    if not loaded_from_integration and root:
        try:
            candidate = Path(root) / verification_gate.POLICY_FILE
            if candidate.is_file():
                merged.update(parse_rules_toml(candidate.read_text(encoding="utf-8")))
        except OSError:
            pass
    if project_id:
        try:
            from .project_context import _load as load_context, _path as context_path

            ctx = load_context(context_path(data_root, project_id))
            if isinstance(ctx, dict) and isinstance(ctx.get(POLICY_SECTION), dict):
                merged.update(sanitize_rules(ctx[POLICY_SECTION]))
        except Exception:
            # Corrupt or absent project-context.json falls back to TOML/default rules.
            pass
    return merged


def load_task_body(
    data_root: Path | str | None,
    project_id: str | None,
    task_id: str | None,
) -> str:
    """Return the stored body of ``task_id``, or ``""`` when unavailable."""
    if not project_id or not task_id:
        return ""
    try:
        from .collaboration_registry import default_data_root, load_task_record

        base = Path(data_root) if data_root is not None else default_data_root()
        record = load_task_record(base, project_id=project_id, task_id=task_id)
        body = (record["details"] if record else {}).get("body")
        return body if isinstance(body, str) else ""
    except Exception:
        # Missing ledger or task must not block advisory linting.
        return ""


def lint_for_card(
    text: str,
    *,
    data_root: Path | str | None = None,
    project_id: str | None = None,
    task: dict[str, Any] | None = None,
    details: dict[str, Any] | None = None,
    body_override: str | None = None,
    root: Path | str | None = None,
) -> list[dict[str, str]]:
    """Lint a card report using the card's body and the project's ``report_writing`` rules."""
    try:
        card_body = (
            body_override
            if isinstance(body_override, str) and body_override
            else ((details or {}).get("body") if isinstance(details, dict) else "")
        ) or ""
        checkout = root or ((task or {}).get("worktree") if isinstance(task, dict) else None)
        rules = load_rules(data_root=data_root, project_id=project_id, root=checkout)
        return lint(text, task_body=str(card_body), rules=rules)
    except Exception:
        # Never block card updates or job completion on writing-quality checks.
        return []


def format_warning(item: dict[str, Any]) -> str:
    match_part = f" (match: {item['match']})" if item.get("match") else ""
    return f"warning [{item.get('code', 'writing')}] {item.get('location', 'document')}: {item.get('suggestion', '')}{match_part}"


def markdown_section(warnings: list[dict[str, Any]]) -> list[str]:
    if not warnings:
        return []
    return [
        "## Writing quality warnings",
        "",
        *[f"- {format_warning(item)}" for item in warnings],
        "",
    ]


def report_header_lines(warnings: list[dict[str, Any]]) -> str:
    """Header lines surfaced on the ``continuity report`` / MCP ``worker.report`` summary view."""
    if not warnings:
        return ""
    return "".join(f"writing_{format_warning(item)}\n" for item in warnings)


def _resolve_cli_project_id(args: argparse.Namespace) -> str | None:
    if getattr(args, "project_id", None):
        return args.project_id
    try:
        from .collaboration_registry import resolve_project

        project = resolve_project(getattr(args, "root", None) or ".", getattr(args, "data_root", None))
        return (project or {}).get("project_id")
    except Exception:
        # Standalone `continuity report lint --file ...` works outside registered projects.
        return None


def command(args: argparse.Namespace) -> int:
    text = Path(args.file).read_text(encoding="utf-8")
    project_id = _resolve_cli_project_id(args)
    rules = load_rules(
        data_root=getattr(args, "data_root", None),
        project_id=project_id,
        root=getattr(args, "root", None),
    )
    task_body = ""
    if getattr(args, "task_body_file", None):
        task_body = Path(args.task_body_file).read_text(encoding="utf-8")
    elif getattr(args, "task_id", None):
        task_body = load_task_body(
            getattr(args, "data_root", None),
            project_id,
            args.task_id,
        )
    warnings = lint(text, task_body=task_body, rules=rules)
    result = {"warnings": warnings, "counts": {"warnings": len(warnings)}}
    if args.format == "json":
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    else:
        for item in warnings:
            print(format_warning(item))
        if not warnings:
            print("no writing warnings")
    return 0


def register_cli(commands: Any) -> None:
    parser = commands.add_parser("lint", help="Check final report writing quality")
    parser.add_argument("--file", required=True, help="Markdown report file to check")
    parser.add_argument("--format", choices=("text", "json"), default="text")
    parser.add_argument("--task-id", help="Card ID to load task body for restatement check")
    parser.add_argument("--task-body-file", help="Task body file for standalone restatement check")
    parser.add_argument("--project-id", help="Project ID for project writing rules and card body")
    parser.add_argument("--root", default=".", help="Repository or checkout root")
    parser.add_argument("--data-root", help="Continuity collaboration data root")
    parser.set_defaults(handler=command, report_command="lint")
