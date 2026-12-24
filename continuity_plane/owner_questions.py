"""Durable questions from agents to the owner; the first answer wins."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
import base64
import os
import hashlib
import shutil
import socket
import re
import struct
from pathlib import Path
from typing import Any

from .collaboration_inbox import send_message
from .collaboration_registry import (
    CollaborationRegistryError,
    _ASSIGNEE_RE,
    _atomic_write,
    _load,
    _locked,
    _record_change,
    default_data_root,
    list_projects,
    project_data_dir,
)
from .vocabulary_memory import _SECRET_RE

SCHEMA_VERSION = "context.owner-questions/v1alpha1"
DEFAULT_EXPIRY_HOURS = 24
URGENCIES = ("normal", "urgent")
MAX_OPTIONS = 6
MAX_QUESTION_CHARS = 1000
MAX_OPTION_CHARS = 60
MAX_CLOSED = 200
_NOTICE_BYTES = 1900
MAX_IMAGE_BYTES = 8 * 1024 * 1024
MAX_IMAGE_SIDE = 8192
MAX_IMAGE_PIXELS = 40_000_000
MAX_IMAGES = 16
IMAGE_TYPES = {"image/png", "image/jpeg", "image/webp", "image/gif"}
# A button in a model-written view: the label is the model's, the clicker unverified.
CLICK_CAVEAT = "来自交互界面的按钮点击，不能单独作为合并 main、外部推送、部署、数据库迁移或删除数据的授权"
ANSWERED_BY = ("owner", "controller")
# Answers a session recorded itself, so it needs no wake about them.
SESSION_VIAS = frozenset({"cli", "chat"})


def _image_size_allowed(width: int, height: int) -> bool:
    return (
        0 < width <= MAX_IMAGE_SIDE
        and 0 < height <= MAX_IMAGE_SIDE
        and width * height <= MAX_IMAGE_PIXELS
    )


def _image_details(path: Path) -> tuple[str, int, int]:
    raw = path.read_bytes()
    if raw.startswith(b"\x89PNG\r\n\x1a\n") and len(raw) >= 24:
        return "image/png", *struct.unpack(">II", raw[16:24])
    if raw[:3] == b"GIF" and len(raw) >= 10:
        return "image/gif", *struct.unpack("<HH", raw[6:10])
    if raw.startswith(b"RIFF") and raw[8:12] == b"WEBP" and len(raw) >= 30:
        kind = raw[12:16]
        if kind == b"VP8X":
            return "image/webp", 1 + int.from_bytes(raw[24:27], "little"), 1 + int.from_bytes(raw[27:30], "little")
        if kind == b"VP8 " and len(raw) >= 30:
            return "image/webp", int.from_bytes(raw[26:28], "little") & 0x3FFF, int.from_bytes(raw[28:30], "little") & 0x3FFF
        if kind == b"VP8L" and len(raw) >= 25:
            bits = int.from_bytes(raw[21:25], "little")
            return "image/webp", (bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1
    if raw.startswith(b"\xff\xd8"):
        offset = 2
        while offset + 4 <= len(raw):
            if raw[offset] != 0xFF:
                offset += 1
                continue
            marker = raw[offset + 1]
            offset += 2
            if marker in {0xD8, 0xD9} or 0xD0 <= marker <= 0xD7:
                continue
            size = int.from_bytes(raw[offset:offset + 2], "big")
            if size < 2 or offset + size > len(raw):
                break
            if marker in {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF}:
                height, width = struct.unpack(">HH", raw[offset + 3:offset + 7])
                return "image/jpeg", width, height
            offset += size
    raise CollaborationRegistryError("image file is invalid")


def _root(data_root: Path | str | None) -> Path:
    return Path(data_root) if data_root is not None else default_data_root()


def _path(data_root: Path | str | None, project_id: str) -> Path:
    directory = project_data_dir(_root(data_root), project_id)
    if not (directory / "project.json").is_file():
        raise CollaborationRegistryError("project is not registered")
    return directory / "owner-questions.json"


def _questions(path: Path) -> list[dict[str, Any]]:
    document = _load(path)
    if document is None:
        return []
    if document.get("schema_version") != SCHEMA_VERSION:
        raise CollaborationRegistryError("owner questions file is invalid")
    return document["questions"]


def _save(path: Path, questions: list[dict[str, Any]]) -> None:
    closed = [q for q in questions if q["status"] != "open"]
    dropped = {q["question_id"] for q in closed[:-MAX_CLOSED]}
    _atomic_write(
        path,
        {
            "schema_version": SCHEMA_VERSION,
            "questions": [q for q in questions if q["question_id"] not in dropped],
        },
    )


# A question that points at a picture needs that picture attached (12-18: none
# of 33 questions had one, while several said "see picture 1").
PICTURE_RE = re.compile(
    r"图\s*[0-9０-９一二三四五六七八九十A-Da-d]|[上下如见]图(?![标表层])|[一两二三四五几多每]张图"
    r"|看图|附图|配图|截图|截屏|画稿|示意图|对比图|效果图|设计稿|原型图"
    r"|\b(?:mockups?|screenshots?|see (?:image|picture|figure))\b",
    re.IGNORECASE,
)
# Choices that are usually made by looking at a screen.
LOOK_RE = re.compile(r"界面|页面|布局|样式|配色|图标|版式|视觉|封面|定稿|设计|方向|\b(?:layout|design|style)\b", re.IGNORECASE)


def ask(
    data_root: Path | str | None,
    *,
    project_id: str,
    asker: str,
    question: str,
    options: list[str] | None = None,
    recommended: str | None = None,
    urgency: str = "normal",
    expires_hours: float = DEFAULT_EXPIRY_HOURS,
    resume_on_answer: bool = False,
    task_id: str | None = None,
    images: list[dict[str, str]] | None = None,
    supersedes: list[str] | None = None,
) -> dict[str, Any]:
    """File a question. Repeating an open question returns the existing one."""
    text = question.strip() if isinstance(question, str) else ""
    choices = [str(option).strip() for option in options or []]
    if not _ASSIGNEE_RE.fullmatch(asker or ""):
        raise CollaborationRegistryError("asker is invalid")
    if not text or len(text) > MAX_QUESTION_CHARS:
        raise CollaborationRegistryError(f"question must be 1..{MAX_QUESTION_CHARS} characters")
    if len(choices) > MAX_OPTIONS or any(
        not choice or len(choice) > MAX_OPTION_CHARS for choice in choices
    ):
        raise CollaborationRegistryError(
            f"use up to {MAX_OPTIONS} options of 1..{MAX_OPTION_CHARS} characters"
        )
    recommendation = str(recommended).strip() if recommended is not None else None
    if recommendation is not None and recommendation not in choices:
        raise CollaborationRegistryError("recommended option must match one of the options")
    if urgency not in URGENCIES or expires_hours <= 0:
        raise CollaborationRegistryError("urgency or expiry is invalid")
    if _SECRET_RE.search(" ".join([text, *choices])):
        raise CollaborationRegistryError("credential assignments must not be stored in questions")
    if not images and PICTURE_RE.search(" ".join([text, *choices])):
        raise CollaborationRegistryError(
            "the question refers to a picture but has no images: pass each one as images "
            "[{path, caption, option}] so the owner sees it next to the question"
        )
    if len(images or []) > MAX_IMAGES:
        raise CollaborationRegistryError(f"use up to {MAX_IMAGES} images")
    image_inputs = []
    for item in images or []:
        if not isinstance(item, dict) or not isinstance(item.get("path"), str):
            raise CollaborationRegistryError("each image requires a path and caption")
        source = Path(item["path"]).expanduser().resolve()
        if not source.is_file() or source.stat().st_size > MAX_IMAGE_BYTES:
            raise CollaborationRegistryError(
                f"image must be a regular file up to 8 MiB on {socket.gethostname()}, "
                "where Continuity runs; copy it there first"
            )
        mime, width, height = _image_details(source)
        if mime not in IMAGE_TYPES or not _image_size_allowed(width, height):
            raise CollaborationRegistryError("image dimensions or format are not allowed")
        caption = str(item.get("caption") or "").strip()
        if len(caption) > 120 or _SECRET_RE.search(caption):
            raise CollaborationRegistryError("image caption is invalid")
        option = str(item.get("option") or "").strip()
        if option and option not in choices:
            raise CollaborationRegistryError("image option must match one suggested answer")
        image_inputs.append((source, mime, caption, option or None))
    replaced_ids = list(dict.fromkeys(str(value) for value in supersedes or []))
    question_id = "q-" + hashlib.sha256(f"{asker}\n{task_id}\n{text}".encode()).hexdigest()[:10]
    now = datetime.now(UTC)
    path = _path(data_root, project_id)
    with _locked(path):
        questions = _questions(path)
        existing = next(
            (q for q in questions if q["question_id"] == question_id and q["status"] == "open"),
            None,
        )
        if existing:
            return existing
        questions = [q for q in questions if q["question_id"] != question_id]
        item = {
            "question_id": question_id,
            "asker": asker,
            "question": text,
            "options": choices,
            "recommended": recommendation,
            "urgency": urgency,
            "task_id": task_id,
            "resume_on_answer": bool(resume_on_answer),
            "status": "open",
            "created_at": now.isoformat(),
            "expires_at": (now + timedelta(hours=expires_hours)).isoformat(),
            "delivered_at": None,
            "answer": None,
            "answered_at": None,
            "answered_via": None,
            "images": [],
        }
        image_dir = _image_dir(data_root, project_id, question_id)
        if image_inputs:
            image_dir.mkdir(parents=True, exist_ok=True)
        for index, (source, mime, caption, option) in enumerate(image_inputs):
            suffix = {"image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp", "image/gif": ".gif"}[mime]
            filename = f"{index}{suffix}"
            shutil.copyfile(source, image_dir / filename)
            item["images"].append({"filename": filename, "mime_type": mime, "caption": caption, "option": option, "bytes": (image_dir / filename).stat().st_size})
        questions.append(item)
        replaced = [
            previous
            for previous in questions
            if previous["question_id"] in replaced_ids
            and previous["question_id"] != question_id
            and previous["status"] == "open"
        ]
        for previous in replaced:
            previous.update(status="superseded", superseded_by=question_id, superseded_at=now.isoformat())
        _save(path, questions)
    _record_change(
        _root(data_root),
        project_id,
        "owner.question.asked",
        task_id,
        question_id=question_id,
        asker=asker,
        urgency=urgency,
    )
    for previous in replaced:
        if previous["asker"] != asker:
            _tell_asker(
                data_root,
                project_id,
                previous,
                f"问题已被新问题 {question_id} 替代：{previous['question']}\n编号：{previous['question_id']}",
            )
    return item


def _send_notice(data_root, project_id: str, item: dict[str, Any], body: str, message_id: str, recipient: str) -> None:
    by_controller = item.get("answered_by") == "controller"
    sender = "owner"
    if by_controller:
        # A controller's answer must never arrive under the owner's name.
        from .controller_lease import active_owner

        sender = active_owner(data_root, project_id) or "controller"
    label = "主控代答（不是车主的回答）：" if by_controller else ""

    def send(text: str) -> None:
        send_message(
            data_root,
            project_id=project_id,
            message_id=message_id,
            sender=sender,
            recipient=recipient,
            body=text,
            task_id=item["task_id"],
        )

    try:
        # The inbox limit counts bytes, and a Chinese character takes three.
        send(body.encode("utf-8")[:_NOTICE_BYTES].decode("utf-8", "ignore"))
    except CollaborationRegistryError:
        # The inbox refuses credential-shaped text. The result is already stored,
        # so say that there is one instead of losing the notice.
        send(
            f"{label}问题 {item['question_id']} 的状态是 {item['status']}，正文不能放进收件箱；"
            f"请用 continuity_owner_questions(question_id={item['question_id']!r}) 查看。"
        )


def _tell_asker(data_root, project_id: str, item: dict[str, Any], body: str) -> None:
    """Tell the asker and, when another controller took over since, that one too.

    The result is already stored, so a notice that cannot be written must not
    make the owner's action look failed or stop the other notices.
    """
    from .controller_lease import active_owner

    asker = item["asker"]
    message_id = f"answer-{item['question_id']}-{item['status']}"
    notices = [(asker, message_id, body)]
    controller = active_owner(data_root, project_id)
    if controller and controller != asker and _ASSIGNEE_RE.fullmatch(controller):
        notices.append(
            (controller, f"{message_id}-controller", f"（提问的是 {asker}，现在由你主控）\n{body}")
        )
    for recipient, notice_id, text in notices:
        try:
            _send_notice(data_root, project_id, item, text, notice_id, recipient)
        except (CollaborationRegistryError, OSError):
            continue


def _wake_controller(data_root, project_id: str, item: dict[str, Any], text: str) -> bool:
    """Start the controller's thread when the owner settled a question outside it.

    A result recorded with the CLI comes from a session that already knows it.
    True when the wake relay has the answer to deliver.
    """
    if item["answered_via"] in SESSION_VIAS:
        return False
    from .controller_wake import request_owner_answer_wake

    return (
        request_owner_answer_wake(
            data_root,
            project_id,
            item["task_id"],
            question_id=item["question_id"],
            text=text,
            question=item["question"],
            status=item["status"],
            finished_at=item["answered_at"],
        )
        is not None
    )


def list_questions(
    data_root: Path | str | None, *, project_id: str, status: str | None = "open"
) -> list[dict[str, Any]]:
    """List questions; questions past their expiry close here and tell the asker."""
    path = _path(data_root, project_id)
    now = datetime.now(UTC).isoformat()
    expired: list[dict[str, Any]] = []
    with _locked(path):
        questions = _questions(path)
        for item in questions:
            if item["status"] == "open" and item["expires_at"] <= now:
                item["status"] = "expired"
                expired.append(item)
        if expired:
            _save(path, questions)
    for item in expired:
        _tell_asker(
            data_root,
            project_id,
            item,
            f"问题已过期，owner 没有回答：{item['question']}\n编号：{item['question_id']}",
        )
    return [q for q in questions if status is None or q["status"] == status]


def list_questions_readonly(
    data_root: Path | str | None, *, project_id: str, status: str | None = "open"
) -> list[dict[str, Any]]:
    """Read questions without expiring records, sending messages, or writing."""
    path = _path(data_root, project_id)
    with _locked(path):
        questions = _questions(path)
    now = datetime.now(UTC).isoformat()
    return [
        item for item in questions
        if (status is None or item.get("status") == status)
        and (item.get("status") != "open" or item.get("expires_at", "") > now)
    ]


def chat_hint(payload: dict[str, Any], *, data_root=None, max_bytes: int = 600, host="") -> str | None:
    """Remind a controller of open questions when the owner writes in chat.

    The owner often answers in the conversation instead of the panel; without
    this the question stayed open and expired (16 of 36 from 12-10 to 12-18).
    """
    if payload.get("hook_event_name") != "UserPromptSubmit" or max_bytes < 120:
        return None
    if os.environ.get("CONTINUITY_ROLE") in {"worker", "reviewer"} or os.environ.get("CONTINUITY_TASK_ID"):
        return None
    from .collaboration_registry import resolve_project

    try:
        registration = payload.get("cwd") and resolve_project(payload["cwd"], _root(data_root))
        if not registration:
            return None
        project_id = registration["project_id"]
        rows = sorted(
            list_questions_readonly(data_root, project_id=project_id),
            key=lambda item: str(item.get("expires_at") or ""),
        )[:3]
    except Exception:  # a reminder must never cost the owner's message its context
        return None
    try:
        hint = _fit_hint(rows, project_id, max_bytes) if rows else None
    except Exception:
        return None
    try:
        if (project_data_dir(data_root, project_id) / "memory-settings.json").is_file():
            from .project_memory_capture import reminder

            line = reminder(data_root, project_id, payload.get("session_id"), host)
            combined = "\n".join(filter(None, (hint, line)))
            if line and len(combined.encode()) <= max_bytes:
                return combined
    except (ValueError, OSError, TypeError, KeyError, AttributeError):
        pass
    return hint


def _fit_hint(rows: list[dict[str, Any]], project_id: str, max_bytes: int) -> str | None:
    while rows:
        named = "; ".join(
            f"{item['question_id']}「{item['question'][:40]}」"
            + (f"（{' / '.join(str(option)[:16] for option in item['options'][:3])}）" if item.get("options") else "")
            for item in rows
        )
        text = (
            f"continuity: 等车主回答（{project_id}）{named}。车主这条消息若回答或否决了其中一个，"
            f"先用 continuity_ask_owner(project_id={project_id}, question_id=…, answer=车主原话要点, answered_by=owner) 记下。"
        )
        if len(text.encode()) <= max_bytes:
            return text
        rows = rows[:-1]
    return None


def _image_dir(data_root: Path | str | None, project_id: str, question_id: str) -> Path:
    return project_data_dir(_root(data_root), project_id) / "owner-question-images" / question_id


def image_files(data_root: Path | str | None, project_id: str, item: dict[str, Any]) -> list[tuple[Path, str]]:
    """The stored pictures of a question with their captions, in order."""
    folder = _image_dir(data_root, project_id, item["question_id"])
    return [
        (folder / image["filename"], str(image.get("caption") or ""))
        for image in item.get("images") or []
        if isinstance(image, dict) and image.get("filename") and (folder / image["filename"]).is_file()
    ]


def read_image(
    data_root: Path | str | None, *, project_id: str, question_id: str, index: Any
) -> dict[str, Any]:
    """Return one image registered on a question. Callers name an index, never a path."""
    known = {project["project_id"] for project in list_projects(_root(data_root))}
    item = project_id in known and get_question(
        data_root, project_id=project_id, question_id=question_id
    )
    images = (item or {}).get("images") or []
    if type(index) is not int or not 0 <= index < len(images):
        raise CollaborationRegistryError("image is not registered on this question")
    directory = _image_dir(data_root, project_id, item["question_id"])
    path = directory / str(images[index].get("filename") or "")
    if path.is_symlink() or path.resolve().parent != directory.resolve() or not path.is_file():
        raise CollaborationRegistryError("registered image is unavailable")
    if path.stat().st_size > MAX_IMAGE_BYTES:
        raise CollaborationRegistryError("registered image is too large")
    mime, width, height = _image_details(path)
    if not _image_size_allowed(width, height):
        raise CollaborationRegistryError("registered image is too large")
    return {
        "mime_type": mime,
        "width": width,
        "height": height,
        "data_uri": f"data:{mime};base64," + base64.b64encode(path.read_bytes()).decode("ascii"),
    }


def get_question(
    data_root: Path | str | None, *, project_id: str, question_id: str
) -> dict[str, Any] | None:
    """Read one question without expiring or otherwise mutating it."""
    return next(
        (item for item in _questions(_path(data_root, project_id)) if item["question_id"] == question_id),
        None,
    )


def mark_delivered(
    data_root: Path | str | None,
    *,
    project_id: str,
    question_id: str,
    delivered: bool = True,
) -> None:
    path = _path(data_root, project_id)
    with _locked(path):
        questions = _questions(path)
        for item in questions:
            if item["question_id"] == question_id:
                item["delivered_at"] = datetime.now(UTC).isoformat() if delivered else None
        _save(path, questions)


def mark_images_sent(data_root: Path | str | None, *, project_id: str, question_id: str, sent: int) -> None:
    """Count the pictures the owner channel has delivered, and the tries."""
    path = _path(data_root, project_id)
    with _locked(path):
        questions = _questions(path)
        for item in questions:
            if item["question_id"] == question_id:
                item["images_sent"] = sent
                item["image_tries"] = int(item.get("image_tries") or 0) + 1
        _save(path, questions)


def answer(
    data_root: Path | str | None,
    *,
    project_id: str,
    question_id: str,
    text: str,
    via: str,
    answered_by: str = "owner",
) -> dict[str, Any]:
    """Record the first answer and return it to the asker; later answers change nothing."""
    value = text.strip() if isinstance(text, str) else ""
    if not value:
        raise CollaborationRegistryError("answer must not be empty")
    if answered_by not in ANSWERED_BY:
        raise CollaborationRegistryError("answered_by must be owner or controller")
    list_questions(data_root, project_id=project_id, status=None)
    path = _path(data_root, project_id)
    with _locked(path):
        questions = _questions(path)
        item = next((q for q in questions if q["question_id"] == question_id), None)
        if item is None:
            raise CollaborationRegistryError("question not found")
        if item["status"] != "open" and not (
            answered_by == "owner" and via == "chat" and item["status"] == "expired"
        ):
            return {**item, "accepted": False}
        item.update(
            status="answered",
            answer=value,
            answered_at=datetime.now(UTC).isoformat(),
            answered_via=via,
            answered_by=answered_by,
            answer_label="主控代答" if answered_by == "controller" else "车主回答",
        )
        _save(path, questions)
    try:
        if (path.parent / "memory-settings.json").is_file():
            from .project_memory_capture import from_answer

            from_answer(data_root, project_id, item)
    except (ValueError, OSError, KeyError, TypeError, AttributeError):
        pass
    click_note = f"（{CLICK_CAVEAT}）" if via.startswith("mcp-app:") else ""
    _tell_asker(
        data_root,
        project_id,
        item,
        (
            f"主控代答（不是车主的回答）：{value}"
            if answered_by == "controller"
            else f"owner 的回答{click_note}：{value}"
        )
        + f"\n问题：{item['question']}\n编号：{question_id}",
    )
    # Before the event, which tells the owner channel whether the relay already
    # has this answer; the channel must not wake the same thread a second time.
    relayed = answered_by == "owner" and _wake_controller(
        data_root, project_id, item, f"owner 的回答{click_note}：{value}"
    )
    _record_change(
        _root(data_root),
        project_id,
        "owner.question.answered",
        item["task_id"],
        question_id=question_id,
        asker=item["asker"],
        via=via,
        answered_by=answered_by,
        resume_requested=item["resume_on_answer"],
        wake_relayed=relayed,
    )
    return {**item, "accepted": True}


def skip(
    data_root: Path | str | None,
    *,
    project_id: str,
    question_id: str,
    via: str,
) -> dict[str, Any]:
    """Close an open question without supplying an answer."""
    list_questions(data_root, project_id=project_id, status=None)
    path = _path(data_root, project_id)
    with _locked(path):
        questions = _questions(path)
        item = next((q for q in questions if q["question_id"] == question_id), None)
        if item is None:
            raise CollaborationRegistryError("question not found")
        if item["status"] != "open":
            return {**item, "accepted": False}
        item.update(
            status="skipped",
            answer=None,
            answered_at=datetime.now(UTC).isoformat(),
            answered_via=via,
        )
        _save(path, questions)
    _tell_asker(
        data_root,
        project_id,
        item,
        f"owner 跳过了问题：{item['question']}\n编号：{question_id}",
    )
    _record_change(
        _root(data_root),
        project_id,
        "owner.question.skipped",
        item["task_id"],
        question_id=question_id,
        asker=item["asker"],
        via=via,
    )
    if item["resume_on_answer"]:
        _wake_controller(data_root, project_id, item, "owner 跳过了这个问题，没有回答。")
    return {**item, "accepted": True}


__all__ = ["answer", "ask", "get_question", "list_questions",
           "list_questions_readonly", "mark_delivered", "read_image", "skip"]
