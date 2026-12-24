"""Owner notification channel: bounded summaries, buttons and replies.

The channel never runs shell commands and holds no controller authority. It
reads collaboration metadata, delivers messages addressed to the owner, and
stores what the owner sends as inbox messages for the configured recipient.
"""

from __future__ import annotations

import hashlib
import html
import json
import os
import secrets
from collections import Counter
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
import re
import shlex
import sys
import subprocess
import time
import uuid
from typing import Any, Callable, Iterator, Protocol
import urllib.error
import urllib.parse
import urllib.request
import zipfile

from .collaboration_inbox import acknowledge, list_messages, send_message
from .collaboration_registry import (
    CollaborationRegistryError,
    _atomic_write,
    _load,
    _record_change,
    add_task,
    default_data_root,
    latest_change_cursor,
    list_changes,
    list_projects,
    list_tasks,
    update_task,
)
from .execution_lifecycle import EXIT_WITHOUT_SUBMIT_NOTE
from . import owner_questions
from . import owner_sinks
from . import owner_widgets
from .project_context import _load as _load_project_context, _path as _project_context_path
from .vocabulary_memory import _SECRET_RE

CONFIG_SCHEMA_VERSION = "context.owner-channel-config/v1alpha1"
STATE_SCHEMA_VERSION = "context.owner-channel-state/v1alpha1"
OWNER_RECIPIENT = "owner"
CHANNEL_SENDER = "owner-telegram"
STATUS_LABELS = {
    "active": ("🟢", "进行中"),
    "dispatched": ("🚀", "已派发"),
    "blocked": ("⛔", "阻塞"),
    "conflict": ("⚠️", "冲突"),
    "queued": ("⏳", "排队"),
    "ready-for-review": ("👀", "待审"),
}
OPEN_STATUSES = tuple(STATUS_LABELS)
OWNER_ASSIGNEES = ("owner", "user")
OWNER_LANE = "owner-actions"
STALE_REVIEW = timedelta(days=7)
REMIND_AFTER = timedelta(hours=4)
DEFAULT_NEXT_ACTION = "Read the card body and start"
CARD_MEMORY = 500
MAX_APPROVAL_ITEMS = 6
WAKE_TIMEOUT_SECONDS = 30
ALERT_EVENTS = {
    "job.failed": "失败",
    "job.interrupted": "被中断",
    "job.lost": "进程丢失",
    "job.stalled": "长时间无输出或等待过久",
}
SESSION_EVENTS = ("session.quota-wait", "session.stop-failed")
SESSION_ERRORS = {
    "authentication_failed": "认证失败",
    "billing_error": "账单问题",
    "overloaded": "服务过载",
    "quota_auto_resume_disabled": "额度用完，已放弃等待",
    "quota_auto_resume_stale": "额度已恢复，等待手动继续",
    "rate_limit": "撞到限额",
    "server_error": "服务端错误",
}
FINISHED_STATUSES = ("completed", "merged", "ready-for-review")
ALERT_COOLDOWN = timedelta(hours=6)
DIGEST_EVERY = timedelta(hours=1)
QUIET_HOURS = (23, 8)
CHANGE_PAGES = 20
IMAGE_SUFFIXES = (".jpeg", ".jpg", ".png", ".webp")
MAX_IMAGE_BYTES = 10 * 1024 * 1024
# Attachments by suffix: photos go through sendPhoto, GIFs through sendAnimation
# and MP4 through sendVideo. Limits follow the Bot API upload limits (photos
# 10 MB, other files 50 MB).
MEDIA_KINDS = {
    **{suffix: "photo" for suffix in IMAGE_SUFFIXES},
    ".gif": "animation",
    ".mp4": "video",
}
MEDIA_LIMITS = {"photo": MAX_IMAGE_BYTES, "animation": 50 * 1024 * 1024, "video": 50 * 1024 * 1024}
MEDIA_LIMITS["document"] = 50 * 1024 * 1024
MEDIA_LABELS = {"photo": "截图", "animation": "动画", "video": "视频", "document": "文件"}
CAPTION_LABELS = {"photo": "验收截图", "animation": "动画", "video": "视频", "document": "文件"}
# Files sent as they are (sendDocument): deliverables, and media the owner wants uncompressed.
DOCUMENT_SUFFIXES = (".zip", ".pdf", ".docx", ".xlsx", ".pptx", *MEDIA_KINDS)
# Names that usually hold credentials; checked for the file itself and for every entry of a zip.
CREDENTIAL_NAME_RE = re.compile(
    r"(?:^|/)(?:\.env(?:\.(?!example$|sample$|template$)[^/]*)?|\.netrc|\.git-credentials|\.?credentials\.json"
    r"|id_(?:rsa|dsa|ecdsa|ed25519)|[^/]+\.(?:key|pem|p12|pfx|kdbx))$",
    re.IGNORECASE,
)
ZIP_SUFFIXES = (".zip", ".docx", ".xlsx", ".pptx")


def _credential_name(name: str) -> bool:
    """Trailing dots and spaces do not count: Windows drops them when it unpacks a file."""
    return bool(CREDENTIAL_NAME_RE.search(re.sub(r"[\s.]+(?=/|$)", "", name.replace("\\", "/"))))




def _human_bytes(size: int) -> str:
    for unit, scale in (("MB", 1048576), ("KB", 1024)):
        if size >= scale:
            return f"{size / scale:.1f} {unit}"
    return f"{size} B"
SUPPORTED_MEDIA = "jpg、jpeg、png、webp（≤10 MB），gif、mp4（≤50 MB）"
SUPPORTED_DOCUMENTS = "zip、pdf、docx、xlsx、pptx 和原图、原视频（≤50 MB）"


def _content_problem(path: Path, suffix: str) -> str | None:
    """Why this document's content may not be sent, or None. Archives inside a zip are not opened."""
    if suffix == ".pdf":
        with path.open("rb") as file:
            return None if b"%PDF-" in file.read(1024) else "内容不是 pdf"
    if suffix not in ZIP_SUFFIXES:
        return None
    try:
        with zipfile.ZipFile(path) as archive:
            names = archive.namelist()
    except (zipfile.BadZipFile, OSError, ValueError, NotImplementedError):
        return f"按 {suffix[1:]} 打不开，可能已损坏"
    if suffix != ".zip" and "[Content_Types].xml" not in names:
        return f"内容不是 {suffix[1:]}"
    for name in names:
        if _credential_name(name):
            return f"{suffix[1:]} 里有疑似凭据文件 {name.rsplit('/', 1)[-1]}"
    return None


MAX_ATTACHMENTS = 20
MAX_IMAGES = MAX_ATTACHMENTS
# A 429 during a burst of uploads waits what Telegram asks for, at most this long per try.
MAX_UPLOAD_WAIT_SECONDS = 60
DEFAULT_APPROVAL_HOURS = 24
MIN_INTERVAL_SECONDS = 300
BIND_TIMEOUT_SECONDS = 600
HEALTHY_POLL_AGE = timedelta(minutes=3)
RISK_LABELS = {"low": "低", "medium": "中", "high": "高"}
STATUS_WORDS = {
    "进行中": "active",
    "阻塞": "blocked",
    "排队": "queued",
    "待审": "ready-for-review",
    "旧卡": "old",
}
_PATH_RE = re.compile(r"(?<![\w.])(?:~|/)[\w.@-]+(?:/[\w.@-]+)+/?")
MAX_TEXT_CHARS = 3900
MAX_CALLBACK_BYTES = 64
PAGE_SIZE = 8
# Reactions a bot may set (Bot API ReactionTypeEmoji): forwarded, then read by the agent.
REACTION_FORWARDED = "👀"
REACTION_READ = "👌"
RECEIPT_MEMORY = 200
RECEIPT_TTL = timedelta(days=7)
PANEL_REFRESH = timedelta(minutes=5)
FOLD_AFTER_LINES = 4
FOLD_AFTER_CHARS = 600
_TIME_TAG_RE = re.compile(r"<tg-time [^>]*>.*?</tg-time>")
_TAG_TOKEN_RE = re.compile(r"<(/?)([a-z-]+)[^>]*>")
COMMANDS = (
    ("panel", "小组件面板：项目进度一屏看完"),
    ("status", "项目总览"),
    ("list", "当前任务，点标题看近况"),
    ("waiting", "等你处理的事"),
    ("report", "现在生成一次进度报告"),
    ("timers", "定时报告，例如 /every 09:00"),
    ("help", "使用说明"),
)


class OwnerChannelError(ValueError):
    """Raised for invalid channel configuration or delivery failures."""


class TelegramError(OwnerChannelError):
    def __init__(self, description: str, retry_after: int | None = None):
        super().__init__(description)
        self.retry_after = retry_after


class ChannelClient(Protocol):
    def get_updates(self, offset: int | None, timeout: int) -> list[dict[str, Any]]: ...

    def get_me(self) -> dict[str, Any]: ...

    def send_message(
        self,
        chat_id: int,
        text: str,
        keyboard: list[list[dict[str, str]]] | None = None,
        rich: bool = False,
    ) -> dict[str, Any]: ...

    def edit_message(
        self,
        chat_id: int,
        message_id: int,
        text: str,
        keyboard: list[list[dict[str, str]]] | None = None,
        rich: bool = False,
    ) -> dict[str, Any]: ...

    def edit_buttons(
        self, chat_id: int, message_id: int, keyboard: list[list[dict[str, str]]]
    ) -> dict[str, Any]: ...

    def send_photo(self, chat_id: int, path: str, caption: str = "") -> dict[str, Any]: ...

    def send_animation(self, chat_id: int, path: str, caption: str = "") -> dict[str, Any]: ...

    def send_video(self, chat_id: int, path: str, caption: str = "") -> dict[str, Any]: ...

    def send_document(self, chat_id: int, path: str, caption: str = "") -> dict[str, Any]: ...

    def answer_callback(self, callback_id: str, text: str = "") -> None: ...

    def set_commands(self, commands: tuple[tuple[str, str], ...]) -> None: ...


class TelegramClient:
    """Minimal Bot API client; errors never contain the token-bearing URL."""

    # Sends that land in a private-chat topic when one is current (Bot API 9.3).
    THREADED = frozenset({"sendMessage", "sendRichMessage", "sendWidget"})

    def __init__(self, token: str, *, base_url: str = "https://api.telegram.org"):
        self._url = f"{base_url.rstrip('/')}/bot{token}/"
        self.thread_id: int | None = None

    def _exchange(
        self, method: str, body: bytes, headers: dict[str, str], timeout: float
    ) -> Any:
        request = urllib.request.Request(self._url + method, data=body, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=timeout) as reply:
                document = json.load(reply)
        except urllib.error.HTTPError as error:
            with error:
                try:
                    document = json.load(error)
                except ValueError:
                    raise TelegramError(f"{method} failed with HTTP {error.code}") from None
        except (OSError, ValueError) as error:
            raise TelegramError(f"{method} failed: {type(error).__name__}") from None
        if not document.get("ok"):
            parameters = document.get("parameters") or {}
            raise TelegramError(
                f"{method}: {document.get('description') or 'failed'}",
                parameters.get("retry_after"),
            )
        return document.get("result")

    def _call(self, method: str, request_timeout: float = 20, **fields: Any) -> Any:
        if (
            self.thread_id
            and method in self.THREADED
            and "message_thread_id" not in fields
            and "ephemeral_message_parameters" not in fields
        ):
            fields["message_thread_id"] = self.thread_id
        body = urllib.parse.urlencode(
            {
                key: value if isinstance(value, (str, int)) else json.dumps(value)
                for key, value in fields.items()
                if value is not None
            }
        ).encode()
        return self._exchange(method, body, {}, request_timeout)

    def _send_file(self, method, field, chat_id, path, caption="", extra=(), timeout=60, filename=None):
        boundary = uuid.uuid4().hex
        parts = []
        fields = [("chat_id", str(chat_id)), ("caption", caption), *extra]
        if self.thread_id:
            fields.append(("message_thread_id", str(self.thread_id)))
        for name, value in fields:
            parts.append(
                f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n'
                f"{value}\r\n".encode()
            )
        filename = filename or f"evidence{Path(path).suffix}"
        for char, escaped in (('"', "%22"), ("\r", "%0D"), ("\n", "%0A")):
            filename = filename.replace(char, escaped)
        parts.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="{field}"; '
            f'filename="{filename}"\r\n'
            "Content-Type: application/octet-stream\r\n\r\n".encode("utf-8", "replace")
        )
        parts += [Path(path).read_bytes(), f"\r\n--{boundary}--\r\n".encode()]
        headers = {"Content-Type": f"multipart/form-data; boundary={boundary}"}
        return self._exchange(method, b"".join(parts), headers, timeout)

    def send_photo(self, chat_id, path, caption=""):
        return self._send_file("sendPhoto", "photo", chat_id, path, caption)

    def send_animation(self, chat_id, path, caption=""):
        """A GIF (or silent MP4) that loops inline (Bot API sendAnimation)."""
        return self._send_file("sendAnimation", "animation", chat_id, path, caption, timeout=300)

    def send_video(self, chat_id, path, caption=""):
        """An MP4 the app can play while it streams (Bot API sendVideo)."""
        return self._send_file(
            "sendVideo", "video", chat_id, path, caption,
            extra=(("supports_streaming", "true"),), timeout=300,
        )

    def send_document(self, chat_id, path, caption=""):
        """Any file, unchanged and under its own name (Bot API sendDocument)."""
        return self._send_file(
            "sendDocument", "document", chat_id, path, caption,
            extra=(("disable_content_type_detection", "true"),), timeout=300, filename=Path(path).name,
        )

    def get_me(self) -> dict[str, Any]:
        return self._call("getMe")

    def get_updates(self, offset: int | None, timeout: int) -> list[dict[str, Any]]:
        return (
            self._call(
                "getUpdates",
                request_timeout=timeout + 10,
                offset=offset,
                timeout=timeout,
                allowed_updates=["message", "callback_query", "widget_query"],
            )
            or []
        )

    @staticmethod
    def _format(rich: bool) -> dict[str, Any]:
        if not rich:
            return {}
        return {"parse_mode": "HTML", "link_preview_options": {"is_disabled": True}}

    def send_message(self, chat_id, text, keyboard=None, rich=False):
        return self._call(
            "sendMessage",
            chat_id=chat_id,
            text=text,
            reply_markup={"inline_keyboard": keyboard} if keyboard else None,
            **self._format(rich),
        )

    def edit_message(self, chat_id, message_id, text, keyboard=None, rich=False):
        return self._call(
            "editMessageText",
            chat_id=chat_id,
            message_id=message_id,
            text=text,
            reply_markup={"inline_keyboard": keyboard or []},
            **self._format(rich),
        )

    def edit_buttons(self, chat_id, message_id, keyboard):
        return self._call(
            "editMessageReplyMarkup",
            chat_id=chat_id,
            message_id=message_id,
            reply_markup={"inline_keyboard": keyboard},
        )

    def answer_callback(self, callback_id, text=""):
        self._call("answerCallbackQuery", callback_query_id=callback_id, text=text or None)

    def set_commands(self, commands):
        self._call(
            "setMyCommands",
            commands=[{"command": name, "description": text} for name, text in commands],
        )

    # Optional presentation calls (Bot API 9.4-10.4). OwnerChannel calls them
    # through _optional(), so clients without them keep working.
    def send_ephemeral(self, chat_id, callback_id, text, keyboard=None, *, replace=True):
        """Shown only to the user who pressed the button; may vanish, never authoritative."""
        return self._call(
            "sendMessage",
            chat_id=chat_id,
            text=text,
            reply_markup={"inline_keyboard": keyboard} if keyboard else None,
            ephemeral_message_parameters={
                "callback_query_id": callback_id,
                "replace_callback_query_message": replace,
            },
            **self._format(True),
        )

    def send_rich(self, chat_id, html_text, keyboard=None, *, fallback=""):
        """Rich message (Bot API 10.1): headings, tables, collapsible details."""
        return self._call(
            "sendRichMessage",
            chat_id=chat_id,
            rich_message={"html": html_text},
            reply_markup={"inline_keyboard": keyboard} if keyboard else None,
        )

    def send_widget(self, chat_id, html_text, chat_data, caption, *, height=None):
        """An HTML widget (Bot API 10.4); private chats only, never forwardable."""
        return self._call(
            "sendWidget",
            chat_id=chat_id,
            html=html_text,
            chat_data=chat_data,
            caption=caption,
            height=height,
            allow_queries=True,
        )

    def edit_widget_data(self, chat_id, message_id, chat_data):
        return self._call(
            "editMessageWidgetData", chat_id=chat_id, message_id=message_id, chat_data=chat_data
        )

    def answer_widget_query(self, query_id, data=None):
        return self._call("answerWidgetQuery", widget_query_id=query_id, data=data)

    def create_topic(self, chat_id, name):
        """A topic in the private chat with the bot (Bot API 9.4)."""
        return self._call("createForumTopic", chat_id=chat_id, name=name[:128])

    def delete_ephemeral(self, chat_id, receiver_id, ephemeral_id):
        self._call(
            "deleteEphemeralMessage",
            chat_id=chat_id,
            receiver_user_id=receiver_id,
            ephemeral_message_id=ephemeral_id,
        )

    def set_reaction(self, chat_id, message_id, emoji):
        return self._call(
            "setMessageReaction",
            chat_id=chat_id,
            message_id=message_id,
            reaction=[{"type": "emoji", "emoji": emoji}],
        )

    def pin(self, chat_id, message_id):
        return self._call("pinChatMessage", chat_id=chat_id, message_id=message_id, disable_notification=True)

    def unpin(self, chat_id, message_id):
        return self._call("unpinChatMessage", chat_id=chat_id, message_id=message_id)


def _root(data_root: Path | str | None) -> Path:
    return Path(data_root) if data_root is not None else default_data_root()


def config_path(data_root: Path | str | None) -> Path:
    return _root(data_root) / "owner-channel" / "config.json"


def state_path(data_root: Path | str | None) -> Path:
    return _root(data_root) / "owner-channel" / "state.json"


def configure(
    data_root: Path | str | None,
    *,
    owner_id: int | None,
    token_file: str | None,
    projects: list[str],
    recipient: str,
    routes: dict[str, str] | None = None,
    evidence_roots: list[str] | None = None,
    default_timers: list[str] | None = None,
    wake_commands: dict[str, str] | None = None,
) -> dict[str, Any]:
    if not projects:
        raise OwnerChannelError("at least one project is required")
    # "all" follows every registered project, including ones registered later.
    projects = ["*" if p in {"all", "*"} else p for p in projects]
    projects = list(dict.fromkeys(projects))
    if (owner_id is None) != (token_file is None) or (owner_id is not None and owner_id <= 0):
        raise OwnerChannelError("Telegram needs both a positive owner ID and a token file, or neither")
    previous = _load(config_path(data_root)) or {}
    if owner_id is None and previous.get("owner_id") and previous.get("token_file"):
        owner_id, token_file = int(previous["owner_id"]), previous["token_file"]
    document = {
        "schema_version": CONFIG_SCHEMA_VERSION,
        "owner_id": owner_id,
        "token_file": str(Path(token_file).expanduser()) if token_file else None,
        "sinks": list(previous.get("sinks") or []),
        "projects": projects,
        "recipient": recipient,
        "routes": routes or {},
        "evidence_roots": [str(Path(root).expanduser()) for root in evidence_roots or []],
        "default_timers": default_timers or [],
        "wake_commands": wake_commands or {},
    }
    if owner_id is not None and previous.get("bot_username") and token_file == previous.get("token_file"):
        document["bot_username"] = previous["bot_username"]
    path = config_path(data_root)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    _atomic_write(path, document)
    return document


def load_config(data_root: Path | str | None) -> dict[str, Any]:
    document = _load(config_path(data_root))
    if document is None or document.get("schema_version") != CONFIG_SCHEMA_VERSION:
        raise OwnerChannelError("owner channel is not configured")
    return document


def read_token(token_file: str) -> str:
    try:
        return owner_sinks.read_secret(token_file, "token file")
    except owner_sinks.SinkError as error:
        raise OwnerChannelError(str(error)) from None


def _save_config(data_root: Path | str | None, document: dict[str, Any]) -> dict[str, Any]:
    path = config_path(data_root)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    _atomic_write(path, document)
    return document


def add_sink(data_root: Path | str | None, *, name: str, url_file: str) -> dict[str, Any]:
    """Register a webhook sink; the URL stays in its private file."""
    config = load_config(data_root)
    name = owner_sinks.validate_name(name)
    url_file = str(Path(url_file).expanduser().resolve())
    owner_sinks.Sinks([{"name": name, "url_file": url_file}])  # fails on bad URL or missing extra
    sinks = [sink for sink in config.get("sinks") or [] if sink["name"] != name]
    if len(sinks) >= owner_sinks.MAX_SINKS:
        raise OwnerChannelError(f"at most {owner_sinks.MAX_SINKS} webhook sinks")
    config["sinks"] = [*sinks, {"name": name, "url_file": url_file}]
    _save_config(data_root, config)
    return {"sinks": [sink["name"] for sink in config["sinks"]]}


def remove_sink(data_root: Path | str | None, *, name: str) -> dict[str, Any]:
    config = load_config(data_root)
    sinks = [sink for sink in config.get("sinks") or [] if sink["name"] != name]
    if len(sinks) == len(config.get("sinks") or []):
        raise OwnerChannelError("no webhook sink has that name")
    config["sinks"] = sinks
    _save_config(data_root, config)
    return {"sinks": [sink["name"] for sink in sinks]}


def test_sink(data_root: Path | str | None, *, name: str | None = None) -> dict[str, bool]:
    config = load_config(data_root)
    entries = [sink for sink in config.get("sinks") or [] if name in (None, sink["name"])]
    if not entries:
        raise OwnerChannelError("no webhook sink to test")
    return owner_sinks.Sinks(entries).send("Continuity 通知测试：这条消息说明 webhook 已接通。")


def unbind(data_root: Path | str | None) -> dict[str, Any]:
    """Stop using Telegram; webhook sinks and other settings stay."""
    config = load_config(data_root)
    config["owner_id"] = None
    config["token_file"] = None
    config.pop("bot_username", None)
    _save_config(data_root, config)
    _save_offset(data_root, None, None)
    return {"telegram": False, "sinks": [sink["name"] for sink in config.get("sinks") or []]}


def bind(
    data_root: Path | str | None,
    client: ChannelClient,
    *,
    token_file: str,
    confirm: Callable[[dict[str, Any]], bool],
    show: Callable[[str], None],
    code: str | None = None,
    clock: Callable[[], float] = time.monotonic,
    timeout_seconds: int = BIND_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """Bind the owner who sends the one-time code to the bot in a private chat.

    Only a private-chat /start carrying the code counts. The terminal confirms
    the Telegram account before it is saved; the code is shown only there.
    """
    config = load_config(data_root)
    code = code or secrets.token_hex(4)
    me = client.get_me()
    username = me.get("username")
    link = f"https://t.me/{username}?start=bind-{code}" if username else None
    show(
        (f"打开 {link}，或" if link else "")
        + f"在与机器人的私聊里发送 /start bind-{code}（{timeout_seconds // 60} 分钟内有效）"
    )
    state = _read_state(data_root)
    # Update IDs are per bot: an offset from another bot would hide every update.
    offset = state.get("offset") if state.get("bot_id") == me.get("id") else None
    deadline = clock() + timeout_seconds
    while clock() < deadline:
        for update in client.get_updates(offset, 20):
            offset = update["update_id"] + 1
            message = update.get("message") or {}
            chat = message.get("chat") or {}
            sender = message.get("from") or {}
            if (
                chat.get("type") != "private"
                or chat.get("id") != sender.get("id")
                or (message.get("text") or "").strip() != f"/start bind-{code}"
            ):
                continue
            account = {
                "id": sender["id"],
                "username": sender.get("username"),
                "name": " ".join(filter(None, (sender.get("first_name"), sender.get("last_name")))),
            }
            _save_offset(data_root, offset, me.get("id"))
            if not confirm(account):
                client.send_message(sender["id"], "绑定已在终端取消。")
                return {"bound": False}
            config["owner_id"] = int(sender["id"])
            config["token_file"] = str(Path(token_file).expanduser().resolve())
            if username:
                config["bot_username"] = username
            _save_config(data_root, config)
            client.send_message(sender["id"], "已绑定。之后的通知、提问和审批会发到这里。")
            return {"bound": True, "owner_id": config["owner_id"], "bot": username}
    _save_offset(data_root, offset, me.get("id"))
    raise OwnerChannelError("no matching /start arrived before the code expired")


def _save_offset(data_root: Path | str | None, offset: int | None, bot_id: int | None) -> None:
    """Read-modify-write so bind never replaces the rest of the channel state."""
    path = state_path(data_root)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    state = _read_state(data_root)
    state["offset"] = offset
    state["bot_id"] = bot_id
    _atomic_write(path, state)


def _split_command(command: str) -> list[str]:
    if os.name != "nt":
        return shlex.split(command)
    words = shlex.split(command, posix=False)
    return [word[1:-1] if len(word) > 1 and word[0] == word[-1] == '"' else word for word in words]


def _pictures_left(item: dict[str, Any]) -> bool:
    """A delivered question whose pictures did not all go out, tried fewer than 3 times."""
    return int(item.get("images_sent") or 0) < len(item.get("images") or []) and int(item.get("image_tries") or 0) < 3


def _clip(text: str) -> str:
    return text if len(text) <= MAX_TEXT_CHARS else text[: MAX_TEXT_CHARS - 1] + "…"


def _clip_html(text: str) -> str:
    """Clip Telegram HTML without cutting a tag or entity, then close open tags."""
    if len(text) <= MAX_TEXT_CHARS:
        return text
    cut = text[: MAX_TEXT_CHARS - 60]
    cut = re.sub(r"<[^>]*$", "", cut)
    cut = re.sub(r"&#?\w*$", "", cut)
    stack: list[str] = []
    for match in _TAG_TOKEN_RE.finditer(cut):
        name = match.group(2)
        if not match.group(1):
            stack.append(name)
        elif name in stack:
            del stack[len(stack) - 1 - stack[::-1].index(name)]
    return cut + "…" + "".join(f"</{name}>" for name in reversed(stack))


def _button(label: str, data: str, style: str | None = None) -> dict[str, str]:
    """style: "success" (green), "danger" (red) or "primary" (blue), Bot API 9.4."""
    if len(data.encode("utf-8")) > MAX_CALLBACK_BYTES:
        raise OwnerChannelError("button value is too long")
    button = {"text": label, "callback_data": data}
    if style:
        button["style"] = style
    return button


def _disabled(label: str) -> dict[str, Any]:
    """A greyed-out button that keeps a decision visible (Bot API 10.3)."""
    return {"text": label[:60], "disabled": {}}


def _when(moment: datetime, fmt: str = "dt") -> str:
    """A date the owner's app renders in their own time zone and language (Bot API 9.5).

    The inner text is the server-local fallback, which webhook copies keep.
    """
    if fmt == "r":
        fallback = _ago(moment.isoformat())
    else:
        local = moment.astimezone()
        fallback = local.strftime("%H:%M" if fmt == "t" else "%m-%d %H:%M")
    return f'<tg-time unix="{int(moment.timestamp())}" format="{fmt}">{fallback}</tg-time>'


def _fold(lines: list[str], keep: int = 3) -> list[str]:
    """Keep the first lines visible and collapse the rest into an expandable quote."""
    lines = [line for line in lines if line]
    if len(lines) <= FOLD_AFTER_LINES and sum(map(len, lines)) <= FOLD_AFTER_CHARS:
        return lines
    head, tail = lines[:keep], lines[keep:]
    if not tail:
        return head
    return [*head, "<blockquote expandable>" + "\n".join(tail) + "</blockquote>"]


def _safe(text: Any, limit: int = 400) -> str:
    """Prepare card text for HTML: no secrets, no local paths, bounded length."""
    value = " ".join(str(text or "").split())
    if _SECRET_RE.search(value):
        return "（内容含敏感字段，已隐藏）"
    value = _PATH_RE.sub("‹路径›", value)
    if len(value) > limit:
        value = value[: limit - 1] + "…"
    return html.escape(value, quote=False)


def _plain(text: Any, limit: int) -> str:
    """Widget text: the same redaction as cards, no HTML (the widget sets textContent)."""
    value = " ".join(str(text or "").split())
    if _SECRET_RE.search(value):
        return "（已隐藏）"
    value = _PATH_RE.sub("‹路径›", value)
    return value if len(value) <= limit else value[: limit - 1] + "…"


def _safe_lines(text: Any, limit: int = 1400) -> str:
    """Escaped lines within limit; never cuts an HTML entity in half."""
    kept: list[str] = []
    used = 0
    for line in str(text or "").splitlines():
        line = _safe(line, limit)
        if not line:
            continue
        if used + len(line) > limit:
            break
        kept.append(line)
        used += len(line) + 1
    return "\n".join(kept)


def _declared_decisions(data_root: Path | str, project: str) -> list[str]:
    context = _load_project_context(_project_context_path(data_root, project))
    return list((context.get("handoff") or {}).get("pending_decisions") or [])


def _parse_card(body: str) -> dict[str, Any] | None:
    try:
        document = json.loads(body)
    except ValueError:
        return None
    if isinstance(document, dict) and document.get("owner_card") == 1:
        return document
    return None


def _parse_schedule(word: str) -> tuple[str, str | int] | None:
    """Return ("daily", "HH:MM") or ("interval", seconds) for one schedule word."""
    clock = re.fullmatch(r"([01]?\d|2[0-3]):([0-5]\d)", word)
    if clock:
        return "daily", f"{int(clock[1]):02d}:{clock[2]}"
    span = re.fullmatch(r"(\d{1,4})(m|h)", word)
    if span:
        seconds = int(span[1]) * (60 if span[2] == "m" else 3600)
        if seconds >= MIN_INTERVAL_SECONDS:
            return "interval", seconds
    return None


def _next_daily(clock: str, now: datetime) -> datetime:
    hour, minute = (int(part) for part in clock.split(":"))
    local = now.astimezone()
    moment = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if moment <= local:
        moment += timedelta(days=1)
    return moment.astimezone(UTC)


def _schedule_label(timer: dict[str, Any]) -> str:
    if timer["kind"] == "daily":
        when = f"每天 {timer['value']}"
    elif timer["kind"] == "once":
        when = "一次性"
    else:
        seconds = int(timer["value"])
        when = f"每 {seconds // 3600} 小时" if seconds % 3600 == 0 else f"每 {seconds // 60} 分钟"
    return f"{when} · {timer.get('project') or '全部项目'}"


def _metric_line(metric: dict[str, Any]) -> str:
    label = _safe(metric["label"], 60)
    before = _safe(metric.get("before"), 40)
    after = _safe(metric.get("after"), 40)
    if not before:
        return f"• {label}：{after}"
    numbers = [re.match(r"-?\d+(?:\.\d+)?", str(metric.get(k) or "")) for k in ("before", "after")]
    change = ""
    if all(numbers) and float(numbers[0][0]):
        ratio = (float(numbers[1][0]) - float(numbers[0][0])) / float(numbers[0][0]) * 100
        change = f"（{ratio:+.1f}%）"
    return f"• {label}：{before} → {after}{change}"


def _parse_metric(text: str) -> dict[str, str]:
    label, _, values = text.partition("=")
    before, separator, after = values.partition("->")
    if not label or not values:
        raise OwnerChannelError("metric must look like label=before->after")
    if not separator:
        return {"label": label.strip(), "after": before.strip()}
    return {"label": label.strip(), "before": before.strip(), "after": after.strip()}


def _is_quiet(now: datetime) -> bool:
    hour = now.astimezone().hour
    return hour >= QUIET_HOURS[0] or hour < QUIET_HOURS[1]


def _ago_html(stamp: str | None) -> str:
    """Relative time that the owner's app keeps current."""
    try:
        moment = datetime.fromisoformat(stamp or "")
    except ValueError:
        return "时间未知"
    return _when(moment, "r")


def _ago(stamp: str | None, now: datetime | None = None) -> str:
    try:
        moment = datetime.fromisoformat(stamp or "")
    except ValueError:
        return "时间未知"
    seconds = ((now or datetime.now(UTC)) - moment).total_seconds()
    if seconds < 60:
        return "刚刚"
    if seconds < 3600:
        return f"{int(seconds // 60)} 分钟前"
    if seconds < 86400:
        return f"{int(seconds // 3600)} 小时前"
    return f"{int(seconds // 86400)} 天前"


def _card_key(project: str, task_id: str) -> str:
    return hashlib.sha256(f"{project}/{task_id}".encode()).hexdigest()[:12]


def _is_stale_review(task: dict[str, Any]) -> bool:
    if task["status"] != "ready-for-review":
        return False
    try:
        moment = datetime.fromisoformat(task["updated_at"])
    except ValueError:
        return True
    return datetime.now(UTC) - moment > STALE_REVIEW


class OwnerChannel:
    def __init__(
        self,
        client: ChannelClient,
        config: dict[str, Any],
        data_root: Path | str | None = None,
    ):
        self.client = client
        self.owner_id = int(config.get("owner_id") or 0)
        # Webhook-only channels cannot receive buttons or replies.
        self.interactive = bool(getattr(client, "interactive", True))
        self.project_patterns = list(config["projects"])
        self.follow_all = "*" in self.project_patterns
        self.data_root = data_root
        self.projects = self._resolve_projects()
        self.recipient = config["recipient"]
        self.bot_username: str | None = config.get("bot_username")
        self.routes: dict[str, str] = dict(config.get("routes") or {})
        self.reminders: dict[str, str] = {}
        self.cards: dict[str, dict[str, Any]] = {}
        # Inbox message id -> what of its card already reached Telegram, so a retry after a transient error resumes
        # instead of resending the header and the images that already went out.
        self.delivery_progress: dict[str, dict[str, int]] = {}
        self.timers: list[dict[str, Any]] = []
        self.wake_commands = {
            project: _split_command(command)
            for project, command in (config.get("wake_commands") or {}).items()
        }
        self.evidence_roots = [Path(root).resolve() for root in config.get("evidence_roots") or []]
        self.cursors: dict[str, int] = {}
        self.alerted: dict[str, str] = {}
        self.finished: dict[str, list[str]] = {}
        self.digest_at: dict[str, str] = {}
        # Owner message id -> inbox message waiting to be read; reacts 👌 once acknowledged.
        self.receipts: dict[str, dict[str, Any]] = {}
        # The pinned status panel: {"message_id", "digest", "checked_at"}.
        self.panel: dict[str, Any] = {}
        # The widget panel: {"message_id", "digest", "checked_at"}.
        self.widget: dict[str, Any] = {}
        # Project -> private-chat topic thread, when the bot has topic mode (BotFather).
        self.topics: dict[str, int] = {}
        self.topic_mode = False
        # Rich messages until the API refuses them once; then classic HTML.
        self.rich_ok = self.interactive and callable(getattr(client, "send_rich", None))
        # What the last attachment batch sent and refused, for the caller to report.
        self.last_evidence: dict[str, Any] | None = None

    def _thread_target(self) -> Any:
        return getattr(self.client, "primary", self.client)

    @contextmanager
    def _thread(self, thread_id: int | None) -> Iterator[None]:
        """Send into one topic for the duration; a no-op for clients without topics."""
        target = self._thread_target()
        if not hasattr(target, "thread_id"):
            yield
            return
        previous = target.thread_id
        target.thread_id = thread_id
        try:
            yield
        finally:
            target.thread_id = previous

    def _topic(self, project: str | None):
        return self._thread(self.topics.get(project or "") if self.topic_mode else None)

    def _topic_project(self, message: dict[str, Any] | None) -> str | None:
        thread = (message or {}).get("message_thread_id")
        if not self.topic_mode or not thread:
            return None
        return next((name for name, value in self.topics.items() if value == thread), None)

    def _resolve_projects(self) -> list[str]:
        """Configured projects first, then (with "all") every other registered project."""
        explicit = [p for p in self.project_patterns if p != "*"]
        if not self.follow_all:
            return explicit
        try:
            registered = sorted(p["project_id"] for p in list_projects(self.data_root))
        except (OSError, ValueError):
            registered = []
        return explicit + [p for p in registered if p not in explicit]

    def _create_missing_topics(self) -> bool:
        for project in self.projects:
            if project in self.topics:
                continue
            try:
                topic = self.client.create_topic(self.owner_id, project)
            except TelegramError:
                return False
            self.topics[project] = int(topic["message_thread_id"])
        return True

    def setup_topics(self, me: dict[str, Any]) -> bool:
        """One topic per project when the owner turned topic mode on in @BotFather."""
        self.topic_mode = False
        if not me.get("has_topics_enabled") or not hasattr(self.client, "create_topic"):
            return False
        if not self._create_missing_topics():
            return False
        self.topic_mode = True
        return True

    def refresh_projects(self) -> list[str]:
        """Pick up projects registered since start; in topic mode give each a topic.

        Only the running channel creates topics, so a one-shot CLI send and the
        service never both create one for the same project.
        """
        if not self.follow_all:
            return []
        current = self._resolve_projects()
        added = [p for p in current if p not in self.projects]
        self.projects = current
        if added and self.topic_mode:
            self._create_missing_topics()
        return added

    def _optional(self, name: str, *args: Any, **kwargs: Any) -> Any:
        """Call a presentation method if the client has it; failures only cost decoration."""
        method = getattr(self.client, name, None)
        if method is None:
            return None
        try:
            return method(*args, **kwargs)
        except TelegramError:
            return None

    def resolve_username(self) -> None:
        """Links are optional: a failed lookup leaves plain titles."""
        try:
            self.bot_username = self.client.get_me().get("username")
        except TelegramError:
            self.bot_username = None

    def notify(
        self,
        text: str,
        *,
        project: str | None = None,
        options: list[str] | None = None,
    ) -> dict[str, Any]:
        if _SECRET_RE.search(text):
            raise OwnerChannelError("credential assignments must not leave this host")
        project = project or self.projects[0]
        if project not in self.projects:
            self.refresh_projects()
        if project not in self.projects:
            raise OwnerChannelError("project is outside the channel scope")
        keyboard = [
            [_button(option, f"a|{project}|{index}")]
            for index, option in enumerate(options or [])
        ]
        with self._topic(project):
            return self.client.send_message(
                self.owner_id, _clip(f"[{project}] {text}"), keyboard or None
            )

    def _remember(
        self,
        sent: dict[str, Any] | None,
        project: str,
        task_id: str | None = None,
        sender: str | None = None,
        **extra: Any,
    ) -> None:
        """Tie a delivered message to its origin so replies and buttons route back."""
        if not sent or "message_id" not in sent:
            return
        self.cards[str(sent["message_id"])] = {
            "project": project,
            "task_id": task_id,
            "sender": sender,
            **extra,
        }
        while len(self.cards) > CARD_MEMORY:
            self.cards.pop(next(iter(self.cards)))

    def wake(self, project: str, text: str) -> bool:
        """Start the project's agent session; the message arrives on stdin."""
        command = self.wake_commands.get(project)
        if not command:
            return False
        try:
            subprocess.run(
                command,
                input=text.encode(),
                capture_output=True,
                timeout=WAKE_TIMEOUT_SECONDS,
                check=True,
            )
        except (OSError, subprocess.SubprocessError):
            return False
        return True

    def _context(self, message: dict[str, Any] | None) -> dict[str, Any]:
        return self.cards.get(str((message or {}).get("message_id")), {})

    def deliver_pending(self) -> int:
        """Forward inbox messages addressed to the owner, then acknowledge them."""
        delivered = 0
        for project in self.projects:
            for item in list_messages(
                self.data_root, project_id=project, recipient=OWNER_RECIPIENT, limit=20
            ):
                try:
                    card = _parse_card(item["body"])
                    with self._topic(project):
                        if card:
                            self._deliver_card(project, item, card)
                        else:
                            sent = self.notify(f"{item['sender']}：\n{item['body']}", project=project)
                            self._remember(sent, project, item.get("task_id"), item["sender"])
                except TelegramError:
                    raise
                except (CollaborationRegistryError, OwnerChannelError, KeyError, TypeError, ValueError):
                    self.client.send_message(
                        self.owner_id,
                        f"[{project}] {item['sender']} 发来一张无法显示的卡片，已跳过。",
                    )
                acknowledge(
                    self.data_root,
                    project_id=project,
                    recipient=OWNER_RECIPIENT,
                    message_id=item["message_id"],
                )
                self.delivery_progress.pop(str(item["message_id"]), None)
                delivered += 1
        return delivered

    def _custom_keyboard(
        self, buttons: list[dict[str, Any]] | None
    ) -> tuple[list[list[dict[str, str]]], list[dict[str, str]]]:
        rows: list[list[dict[str, str]]] = []
        stored: list[dict[str, str]] = []
        for button in (buttons or [])[:8]:
            label = str(button["label"])[:40]
            if button.get("url"):
                url = str(button["url"])
                if not url.startswith("https://"):
                    raise OwnerChannelError("button links must use https")
                rows.append([{"text": label, "url": url}])
            else:
                stored.append({"label": label, "value": str(button.get("value") or label)[:200]})
                rows.append([_button(label, f"b|{len(stored) - 1}")])
        return rows, stored

    def _open_questions(self, project: str) -> list[dict[str, Any]]:
        return owner_questions.list_questions(self.data_root, project_id=project)

    def deliver_questions(self) -> int:
        delivered = 0
        for project in self.projects:
            for item in self._open_questions(project):
                if item["delivered_at"] is None:
                    with self._topic(project):
                        self._send_question(project, item)
                    delivered += 1
                elif _pictures_left(item):
                    with self._topic(project):
                        self._send_pictures(project, item)
        return delivered

    def _send_question(self, project: str, item: dict[str, Any]) -> None:
        icon = "🔴" if item["urgency"] == "urgent" else "❓"
        expires = datetime.fromisoformat(item["expires_at"]).astimezone()
        lines = [f"<b>{icon} 需要你回答</b> · {_safe(project)}", ""]
        lines += [f"<b>{_safe_lines(item['question'])}</b>", ""]
        lines.append(f"<i>来自 {_safe(item['asker'], 60)} · 有效至 {_when(expires)}</i>")
        if self.interactive:
            lines.append("<i>点选项，或回复这条消息写你的答案</i>")
        else:
            lines.append(
                f"<i>回答：continuity notify answer --project {_safe(project)} "
                f"--question-id {item['question_id']} --text 你的答案</i>"
            )
        keyboard = [
            [_button(option[:40], f"q|{index}")]
            for index, option in enumerate(item["options"])
        ]
        sent = self.client.send_message(
            self.owner_id, _clip_html("\n".join(lines)), keyboard or None, rich=True
        )
        self._remember(
            sent,
            project,
            item["task_id"],
            item["asker"],
            question_id=item["question_id"],
            options=item["options"],
        )
        owner_questions.mark_delivered(
            self.data_root, project_id=project, question_id=item["question_id"]
        )
        # The pictures go right after the question: on a phone or beside a
        # terminal this is the only place the owner can see them.
        self._send_pictures(project, item)

    def _send_pictures(self, project: str, item: dict[str, Any]) -> None:
        files = owner_questions.image_files(self.data_root, project, item)
        sent = int(item.get("images_sent") or 0)
        if sent >= len(files):
            return
        for index, (path, caption) in enumerate(files[sent:], sent + 1):
            try:
                self.client.send_photo(self.owner_id, str(path), f"图 {index}：{caption}"[:1000])
            except Exception as exc:  # retried on a later run; the question text is not resent
                print(f"question image {item['question_id']}#{index} not sent: {exc}", file=sys.stderr)
                break
            sent = index
        owner_questions.mark_images_sent(
            self.data_root, project_id=project, question_id=item["question_id"], sent=sent
        )

    def _answer(self, context: dict[str, Any], text: str) -> dict[str, Any]:
        return owner_questions.answer(
            self.data_root,
            project_id=context["project"],
            question_id=context["question_id"],
            text=text,
            via=CHANNEL_SENDER,
            answered_by="owner",
        )

    def _check_attachment(self, path: str, document: bool = False) -> tuple[Path, str] | str:
        """(file, kind) when it may be sent, else the reason it may not. `document`: send it as a file.

        Only regular files under a configured evidence root may leave this host.
        """
        try:
            resolved = Path(path).resolve(strict=True)
            stat = resolved.stat()
        except FileNotFoundError:
            return "文件不存在"
        except OSError as error:
            return f"读不到文件（{type(error).__name__}）"
        if not resolved.is_file():
            return "不是普通文件"
        if not self.evidence_roots:
            return "通知通道没有配置允许发送的证据目录（continuity notify configure --evidence-root DIR）"
        if not any(resolved.is_relative_to(root) for root in self.evidence_roots):
            return "不在允许发送的证据目录里"
        suffix = resolved.suffix.lower()
        if document:
            if _credential_name(resolved.name):
                return "疑似凭据文件"
            if suffix not in DOCUMENT_SUFFIXES:
                return f"不支持的格式 {resolved.suffix or '（无扩展名）'}；支持 {SUPPORTED_DOCUMENTS}"
        kind = "document" if document else MEDIA_KINDS.get(suffix)
        if kind is None:
            return f"不支持的格式 {resolved.suffix or '（无扩展名）'}；支持 {SUPPORTED_MEDIA}"
        if stat.st_size == 0:
            return "空文件"
        if stat.st_size > MEDIA_LIMITS[kind]:
            return (
                f"{_human_bytes(stat.st_size)}，超过{MEDIA_LABELS[kind]}上限 "
                f"{_human_bytes(MEDIA_LIMITS[kind])}"
            )
        if document and (problem := _content_problem(resolved, suffix)):
            return problem
        return resolved, kind

    def _usable_image(self, path: str) -> Path | None:
        """The resolved file when it may be sent (kept for callers that only need yes/no)."""
        checked = self._check_attachment(path)
        return None if isinstance(checked, str) else checked[0]

    def _upload(self, kind: str, path: Path, caption: str) -> dict[str, Any]:
        """Send one attachment, waiting out a 429 the way Telegram asks."""
        method = f"send_{kind}"
        for attempt in range(3):
            try:
                return getattr(self.client, method)(self.owner_id, str(path), caption)
            except TelegramError as error:
                if not error.retry_after or attempt == 2:
                    raise
                time.sleep(min(int(error.retry_after), MAX_UPLOAD_WAIT_SECONDS))
        raise AssertionError("unreachable")

    def _report_rejected(
        self,
        project: str,
        title: str,
        rejected: list[tuple[str, str]],
        origin: dict[str, Any],
    ) -> None:
        """Tell the owner which attachments did not go out, and the sender why."""
        names = [f"· {Path(path).name or path} — {reason}" for path, reason in rejected]
        self.client.send_message(
            self.owner_id,
            _clip(f"[{project}] {title}：{len(rejected)} 个附件没有发送\n" + "\n".join(names)),
        )
        sender = origin.get("sender")
        if not sender:
            return
        lines = [
            f"owner 卡片“{title}”有 {len(rejected)} 个附件没有发给车主：",
            *[f"- {path}：{reason}" for path, reason in rejected],
            f"图片支持 {SUPPORTED_MEDIA}；文件（--file）支持 {SUPPORTED_DOCUMENTS}。每张卡最多 {MAX_ATTACHMENTS} 个，文件须在通知通道的证据目录里。",
        ]
        body = ""
        for line in lines:
            candidate = (body + "\n" + line).strip()
            if len(candidate.encode("utf-8")) > 1900:
                body += "\n…（其余略）"
                break
            body = candidate
        try:
            send_message(
                self.data_root,
                project_id=project,
                sender="owner-channel",
                recipient=sender,
                task_id=origin.get("task_id"),
                body=body,
            )
        except (CollaborationRegistryError, OSError, ValueError):
            pass  # The owner was told; a missing sender inbox must not fail delivery.

    def send_evidence(
        self,
        project: str,
        images: list[str] | None,
        title: str,
        progress: dict[str, int] | None = None,
        files: list[str] | None = None,
        **origin: Any,
    ) -> int:
        """Send screenshots, then `files` unchanged; `origin` (task_id, sender, card_id) routes replies like the card."""
        with self._topic(project):
            return self._send_evidence(project, images, title, progress, origin, files)

    def _send_evidence(
        self,
        project: str,
        images: list[str] | None,
        title: str,
        progress: dict[str, int] | None,
        origin: dict[str, Any] | None = None,
        files: list[str] | None = None,
    ) -> int:
        origin = dict(origin or {})
        everything = [(str(path), False) for path in images or []] + [(str(path), True) for path in files or []]
        requested = everything[:MAX_ATTACHMENTS]
        rejected = [
            (path, f"超过每张卡 {MAX_ATTACHMENTS} 个附件的上限")
            for path, _ in everything[MAX_ATTACHMENTS:]
        ]
        sent = 0
        done = (progress or {}).get("images", 0)
        for index, (path, document) in enumerate(requested, 1):
            if index <= done:
                sent += 1
                continue
            checked = self._check_attachment(path, document)
            if isinstance(checked, str):
                rejected.append((path, checked))
                continue
            usable, kind = checked
            caption = f"[{project}] {title} · {CAPTION_LABELS[kind]} {index}/{len(requested)}"[:200]
            try:
                result = self._upload(kind, usable, caption)
            except TelegramError as error:
                # A permanent rejection of one file (e.g. PHOTO_INVALID_DIMENSIONS) must not make the whole
                # card retry from its first attachment: report this one and keep going. Transient errors still raise.
                if "Bad Request" not in str(error):
                    raise
                rejected.append((path, f"Telegram 拒收：{str(error)[:160]}"))
                continue
            # A reply to a screenshot belongs to the card it illustrates.
            self._remember(
                result,
                project,
                origin.get("task_id"),
                origin.get("sender"),
                title=title,
                card_id=origin.get("card_id"),
            )
            sent += 1
            if progress is not None:
                progress["images"] = index
        self.last_evidence = {
            "sent": sent,
            "rejected": [{"path": path, "reason": reason} for path, reason in rejected],
        }
        if rejected and not (progress or {}).get("rejected_reported"):
            self._report_rejected(project, title, rejected, origin)
            if progress is not None:
                progress["rejected_reported"] = True
        return sent

    def _deliver_card(self, project: str, item: dict[str, Any], card: dict[str, Any]) -> None:
        kind = card.get("kind", "message")
        title = str(card["title"])
        text = str(card.get("text") or "")
        task_id = item.get("task_id") or card.get("task_id")
        sender = item["sender"]
        if _SECRET_RE.search(json.dumps(card, ensure_ascii=False)):
            raise OwnerChannelError("credential assignments must not leave this host")
        if kind == "question":
            owner_questions.ask(
                self.data_root,
                project_id=project,
                asker=sender,
                question=title,
                options=[str(option) for option in card.get("options") or []],
                urgency=str(card.get("urgency") or "normal"),
                expires_hours=float(card.get("expires_hours") or 24),
                resume_on_answer=bool(card.get("resume_on_answer")),
                task_id=task_id,
            )
        elif kind == "action":
            self.request_action(
                title,
                detail=text,
                steps=[str(step) for step in card.get("steps") or []],
                project=project,
                priority=str(card.get("priority") or "p1"),
            )
        elif kind == "stage":
            progress = self.delivery_progress.setdefault(str(item.get("message_id")), {})
            if not progress.get("head"):
                sent = self.send_stage_report(
                    title,
                    summary=text,
                    recommendations=[str(entry) for entry in card.get("next") or []],
                    project=project,
                    metrics=card.get("metrics"),
                )
                self._remember(sent, project, task_id, sender, title=title, card_id=item.get("message_id"))
                progress["head"] = 1
            self.send_evidence(
                project, card.get("images"), title, progress,
                task_id=task_id, sender=sender, card_id=item.get("message_id"),
            )
        elif kind == "approval":
            self._send_approval(project, title, text, task_id, sender, card)
        else:
            keyboard, stored = self._custom_keyboard(card.get("buttons"))
            lines = [f"<b>💬 {_safe(sender, 60)}</b> · {_safe(project)}", ""]
            lines += [f"<b>{_safe(title, 120)}</b>", *_fold(_safe_lines(text, 2400).splitlines())]
            if card.get("metrics"):
                lines += ["", "<b>📈 实测数据</b>", *map(_metric_line, card["metrics"][:10])]
            lines += ["", "<i>回复这条消息可以追问</i>"]
            sent = self.client.send_message(
                self.owner_id, _clip_html("\n".join(lines)), keyboard or None, rich=True
            )
            self._remember(
                sent,
                project,
                task_id,
                sender,
                title=title,
                buttons=stored,
                resume=bool(card.get("resume_on_answer")),
                card_id=item.get("message_id"),
            )
            self.send_evidence(
                project, card.get("images"), title,
                task_id=task_id, sender=sender, card_id=item.get("message_id"),
            )

    def _approval_buttons(self, approval: dict[str, Any]) -> list[list[dict[str, str]]]:
        rows = [
            [
                _button(
                    f"{'☑' if index in approval['selected'] else '☐'} {item}"[:40],
                    f"p|t|{index}",
                )
            ]
            for index, item in enumerate(approval["items"])
        ]
        label = "✅ 批准所选" if approval["items"] else "✅ 批准"
        rows.append(
            [
                _button(label, "p|yes", "success"),
                _button("❌ 全部拒绝" if approval["items"] else "❌ 拒绝", "p|no", "danger"),
            ]
        )
        return rows

    def _decided_buttons(self, approval: dict[str, Any], label: str) -> list[list[dict[str, Any]]]:
        chosen = set(approval["selected"]) if approval["state"] in ("approved", "partial") else set()
        rows = [[_disabled(label)]]
        rows += [
            [_disabled(f"{'☑' if index in chosen else '☐'} {item}")]
            for index, item in enumerate(approval["items"])
        ]
        return rows

    def _send_approval(
        self,
        project: str,
        title: str,
        text: str,
        task_id: str | None,
        sender: str,
        card: dict[str, Any],
    ) -> None:
        risk = str(card.get("risk") or "medium")
        if risk not in RISK_LABELS:
            raise OwnerChannelError("approval risk is invalid")
        subject = str(card.get("subject") or "")
        items = [str(item) for item in card.get("items") or []]
        if len(items) > MAX_APPROVAL_ITEMS:
            raise OwnerChannelError("an approval has too many items")
        digest = hashlib.sha256(
            json.dumps([project, task_id, title, text, subject, items], ensure_ascii=False).encode()
        ).hexdigest()[:16]
        hours = float(card.get("expires_hours") or DEFAULT_APPROVAL_HOURS)
        expires = datetime.now(UTC) + timedelta(hours=hours)
        local = _when(expires)
        lines = [f"<b>🔏 审批申请</b> · {_safe(project)}", ""]
        lines += [f"<b>{_safe(title, 120)}</b>", _safe_lines(text)]
        if subject:
            lines += ["", f"对象：{_safe(subject, 200)}"]
        if items:
            lines += ["", "<b>申请项</b>"]
            lines += [f"{index}. {_safe(item, 120)}" for index, item in enumerate(items, 1)]
        lines += ["", f"风险：{RISK_LABELS[risk]} · 有效至 {local}"]
        lines += [f"申请人：{_safe(sender, 60)} · 编号 {digest}"]
        if not self.interactive:
            lines += ["", "<i>这个通道只能通知，不能在这里批准；申请人已收到说明。</i>"]
            send_message(
                self.data_root,
                project_id=project,
                message_id=f"approval-{digest}-not-interactive",
                sender=CHANNEL_SENDER,
                recipient=sender,
                body=f"审批 {digest} 已通知所有者，但通知通道没有 Telegram，无法在通道内批准；"
                "请改用 continuity_ask_owner 提问，所有者用 notify answer 回答。",
                task_id=task_id,
            )
        elif risk == "high":
            lines += ["", "<i>高风险审批要动态码，现在还不能在这里批准，请回电脑处理。</i>"]
        else:
            hint = "点申请项取消勾选，可以只批准其中几项。" if items else ""
            lines += ["", f"<i>{hint}批准只记录决定，由申请人执行。回复这条消息可以追问。</i>"]
        approval = {
            "id": digest,
            "risk": risk,
            "expires_at": expires.isoformat(),
            "state": "pending",
            "items": items,
            "selected": list(range(len(items))),
        }
        sent = self.client.send_message(
            self.owner_id,
            _clip_html("\n".join(lines)),
            None if risk == "high" or not self.interactive else self._approval_buttons(approval),
            rich=True,
        )
        self._remember(
            sent,
            project,
            task_id,
            sender,
            title=title,
            approval=approval,
            resume=bool(card.get("resume_on_answer")),
        )

    def _open_tasks(self, project: str) -> list[dict[str, Any]]:
        return [
            task
            for task in list_tasks(self.data_root, project_id=project)
            if task["status"] in OPEN_STATUSES
        ]

    def _rows(self) -> list[tuple[str, dict[str, Any]]]:
        rows = [(p, t) for p in self.projects for t in self._open_tasks(p)]
        order = {status: index for index, status in enumerate(OPEN_STATUSES)}
        rows.sort(key=lambda row: row[1]["updated_at"], reverse=True)
        rows.sort(key=lambda row: order[row[1]["status"]])
        return rows

    def _owner_rows(self) -> list[tuple[str, dict[str, Any]]]:
        return [
            row
            for row in self._rows()
            if row[1]["assignee"] in OWNER_ASSIGNEES
            and row[1]["status"] in ("active", "dispatched", "queued")
        ]

    def _owner_decisions(self, project: str) -> list[str]:
        """Decisions a controller declared for the owner in its handoff."""
        try:
            pending = _declared_decisions(self.data_root or default_data_root(), project)
        except (CollaborationRegistryError, OSError, ValueError):
            return []
        return [
            entry.split(":", 1)[-1].strip()
            for entry in pending
            if entry.casefold().startswith("owner")
        ]

    def _resolve_project(self, word: str) -> str | None:
        matches = [project for project in self.projects if word.casefold() in project]
        return matches[0] if len(matches) == 1 else None

    def _link(self, project: str, task: dict[str, Any]) -> str:
        title = _safe(task["title"], 70)
        if not self.bot_username:
            return title
        key = _card_key(project, task["task_id"])
        return f'<a href="https://t.me/{self.bot_username}?start=c_{key}">{title}</a>'

    def _find(self, key: str) -> tuple[str, dict[str, Any]] | None:
        for project in self.projects:
            for task in list_tasks(self.data_root, project_id=project):
                if _card_key(project, task["task_id"]) == key:
                    return project, task
        return None

    def _section(self, rows: list[tuple[str, dict[str, Any]]], limit: int = 5) -> list[str]:
        lines = [f"• {self._link(project, task)}" for project, task in rows[:limit]]
        if len(rows) > limit:
            lines.append(f"  还有 {len(rows) - limit} 项，发 /list 查看")
        return lines

    def render_status(self, pinned: bool = False) -> tuple[str, list[list[dict[str, str]]]]:
        now = _when(datetime.now(UTC), "t")
        heading = "📌 Continuity 总览（自动刷新）" if pinned else "📊 Continuity 总览"
        lines = [f"<b>{heading}</b> · {now}", ""]
        for project in self.projects:
            tasks = self._open_tasks(project)
            counts = Counter(task["status"] for task in tasks)
            stale = sum(_is_stale_review(task) for task in tasks)
            lines.append(f"<b>{_safe(project)}</b>")
            lines.append(
                f"🟢 进行中 {counts['active'] + counts['dispatched']}　"
                f"⏳ 排队 {counts['queued']}　⛔ 阻塞 {counts['blocked']}"
            )
            lines.append(f"👀 待审 {counts['ready-for-review'] - stale}（另有 {stale} 张旧卡）")
            lines.append("")
        waiting = len(self._owner_rows()) + sum(
            len(self._owner_decisions(project)) + len(self._open_questions(project))
            for project in self.projects
        )
        lines.append(f"🧑‍💻 等你处理：<b>{waiting}</b> 件" if waiting else "🧑‍💻 没有等你处理的事")
        keyboard = [
            [_button("🧑‍💻 等你处理", "v|waiting"), _button("📋 任务", "v|list|recent|0")],
            [_button("🔄 刷新", "v|status")],
        ]
        if self.interactive:
            keyboard[1].append(
                _button("取消置顶", "v|unpin") if pinned else _button("📌 置顶并自动刷新", "v|pin")
            )
            if callable(getattr(self.client, "send_widget", None)):
                keyboard.append([_button("🧩 小组件面板", "v|widget", "primary")])
        return "\n".join(lines), keyboard

    # --- widget panel (Bot API 10.4) -------------------------------------------------
    def panel_state(self) -> str:
        """Compact JSON for the widget: counts and the tasks worth a glance."""
        rank = {code: index for index, code in enumerate(owner_widgets.TASK_ORDER)}
        projects = []
        waiting = len(self._owner_rows())
        for project in self.projects:
            tasks = self._open_tasks(project)
            counts = Counter(task["status"] for task in tasks)
            rows = []
            for task in tasks:
                if task["assignee"] in OWNER_ASSIGNEES:
                    code = "o"
                elif task["status"] in ("blocked", "conflict"):
                    code = "b"
                elif task["status"] in ("active", "dispatched"):
                    code = "a"
                elif task["status"] == "ready-for-review" and not _is_stale_review(task):
                    code = "r"
                elif task["status"] == "queued":
                    code = "q"
                else:
                    continue
                rows.append((rank[code], task["updated_at"], code, task))
            rows.sort(key=lambda row: (row[0], -datetime.fromisoformat(row[1]).timestamp()))
            stale = sum(_is_stale_review(task) for task in tasks)
            waiting += len(self._owner_decisions(project)) + len(self._open_questions(project))
            projects.append(
                [
                    project,
                    counts["active"] + counts["dispatched"],
                    counts["queued"],
                    counts["blocked"] + counts["conflict"],
                    counts["ready-for-review"] - stale,
                    [
                        [
                            code,
                            _plain(
                                (
                                    "Controller action · "
                                    if task.get("next_action")
                                    == EXIT_WITHOUT_SUBMIT_NOTE
                                    else ""
                                )
                                + task["title"],
                                owner_widgets.TITLE_CHARS,
                            ),
                            _card_key(project, task["task_id"]),
                        ]
                        for _, _, code, task in rows[: owner_widgets.TASKS_PER_PROJECT]
                    ],
                ]
            )
        state = {"t": int(time.time()), "u": self.bot_username or "", "w": waiting, "p": projects}
        return owner_widgets.fit(state)

    def _status_caption(self) -> str:
        """What chat lists, notifications and widget-less apps show."""
        parts = []
        for project in self.projects:
            counts = Counter(task["status"] for task in self._open_tasks(project))
            parts.append(
                f"{project}：进行中 {counts['active'] + counts['dispatched']}，"
                f"排队 {counts['queued']}，阻塞 {counts['blocked']}"
            )
        return ("📊 Continuity 面板\n" + "\n".join(parts))[:1000]

    def send_widget_panel(self) -> bool:
        method = getattr(self.client, "send_widget", None)
        if method is None:
            return False
        data = self.panel_state()
        try:
            sent = method(self.owner_id, owner_widgets.PANEL_HTML, data, self._status_caption())
        except TelegramError as error:
            if "Bad Request" not in str(error):
                raise
            return False
        if self.widget.get("message_id"):
            self._optional("unpin", self.owner_id, self.widget["message_id"])
        self.widget.clear()
        self.widget.update(
            {
                "message_id": sent["message_id"],
                "digest": owner_widgets.digest_view(data),
                "checked_at": datetime.now(UTC).isoformat(),
            }
        )
        self._optional("pin", self.owner_id, sent["message_id"])
        return True

    def refresh_widget(self, now: datetime | None = None) -> bool:
        message_id = self.widget.get("message_id")
        now = now or datetime.now(UTC)
        if not message_id:
            return False
        checked = self.widget.get("checked_at")
        if checked and now - datetime.fromisoformat(checked) < PANEL_REFRESH:
            return False
        self.widget["checked_at"] = now.isoformat()
        data = self.panel_state()
        digest = owner_widgets.digest_view(data)
        if digest == self.widget.get("digest"):
            return False
        try:
            self.client.edit_widget_data(self.owner_id, message_id, data)
        except TelegramError as error:
            if "not found" in str(error) or "can't be edited" in str(error):
                self.widget.clear()
                return False
            if "not modified" not in str(error):
                raise
        self.widget["digest"] = digest
        return True

    def _handle_widget_query(self, query: dict[str, Any]) -> None:
        """Only the owner's own widget gets data; the answer is fresh panel state."""
        # Production widgets live only in private chats; chat may be omitted.
        chat = query.get("chat") or {"id": self.owner_id, "type": "private"}
        if not self._is_owner(query.get("from") or {}, chat):
            self._optional("answer_widget_query", query.get("id"), None)
            return
        if query.get("data") != "refresh":
            self.client.answer_widget_query(query["id"], None)
            return
        data = self.panel_state()
        self.client.answer_widget_query(query["id"], data)
        if query.get("message_id") == self.widget.get("message_id"):
            self._optional("edit_widget_data", self.owner_id, query["message_id"], data)
            self.widget["digest"] = owner_widgets.digest_view(data)

    def render_list(
        self, status: str = "recent", page: int = 0, project: str | None = None
    ) -> tuple[str, list[list[dict[str, str]]]]:
        rows = [row for row in self._rows() if project in (None, row[0])]
        stale = [row for row in rows if _is_stale_review(row[1])]
        if status == "recent":
            rows = [row for row in rows if not _is_stale_review(row[1])]
            heading = "当前任务"
        elif status == "old":
            rows = stale
            heading = "超过 7 天没动的待审卡"
        else:
            rows = [row for row in rows if row[1]["status"] == status]
            heading = STATUS_LABELS.get(status, ("", status))[1]
        pages = max(1, -(-len(rows) // PAGE_SIZE))
        page = min(max(page, 0), pages - 1)
        lines = [f"<b>📋 {_safe(heading)}</b> · {len(rows)} 项"]
        if pages > 1:
            lines[0] += f"（第 {page + 1}/{pages} 页）"
        current = None
        for project, task in rows[page * PAGE_SIZE : (page + 1) * PAGE_SIZE]:
            if task["status"] != current:
                current = task["status"]
                icon, label = STATUS_LABELS[current]
                lines += ["", f"<b>{icon} {label}</b>"]
            where = f"{_safe(project)} · " if len(self.projects) > 1 else ""
            who = _safe(task["assignee"] or "未分配", 40)
            lines.append(f"• {self._link(project, task)}")
            lines.append(f"   <i>{where}{who} · {_ago_html(task['updated_at'])}</i>")
        if not rows:
            lines += ["", "这里没有卡片。"]
        lines += ["", "<i>点标题查看近况</i>"] if rows and self.bot_username else []
        navigation = []
        scope = project or ""
        if page > 0:
            navigation.append(_button("‹ 上一页", f"v|list|{status}|{page - 1}|{scope}"))
        if page + 1 < pages:
            navigation.append(_button("下一页 ›", f"v|list|{status}|{page + 1}|{scope}"))
        keyboard = [navigation] if navigation else []
        if status == "recent" and stale:
            keyboard.append([_button(f"🗂 旧卡（{len(stale)}）", f"v|list|old|0|{scope}")])
        keyboard.append([_button("‹ 返回总览", "v|status")])
        return "\n".join(lines), keyboard

    def render_waiting(self) -> tuple[str, list[list[dict[str, str]]]]:
        rows = self._owner_rows()
        decisions = [
            (project, entry)
            for project in self.projects
            for entry in self._owner_decisions(project)
        ]
        questions = [
            (project, item) for project in self.projects for item in self._open_questions(project)
        ]
        back = [[_button("‹ 返回总览", "v|status")]]
        if not rows and not decisions and not questions:
            return "🧑‍💻 现在没有等你处理的事。", back
        total = len(rows) + len(decisions) + len(questions)
        lines = [f"<b>🧑‍💻 等你处理</b> · {total} 件", ""]
        for project, item in questions[:PAGE_SIZE]:
            lines.append(f"• ❓ {_safe(item['question'], 90)}")
            lines.append(f"   <i>{_safe(project)} · {_safe(item['asker'], 40)}</i>")
            back.insert(
                0,
                [
                    _button(
                        f"回答：{item['question']}"[:40],
                        f"w|{project}|{item['question_id']}",
                    )
                ],
            )
        for project, task in rows[:PAGE_SIZE]:
            lines.append(f"• {self._link(project, task)}")
            lines.append(f"   <i>{_safe(project)} · {_ago_html(task['created_at'])}</i>")
        if decisions:
            lines += ["", "<b>主控交接里待你决定</b>"]
            for project, entry in decisions:
                lines.append(f"• {_safe(entry, 120)}")
                lines.append(f"   <i>{_safe(project)} · 可能已过时，回复主控确认</i>")
        return "\n".join(lines), back

    def _report_data(self, project: str | None, since: str | None) -> dict[str, Any]:
        now = datetime.now(UTC)
        start = since or (now - timedelta(hours=24)).isoformat()
        hours = max(1, round((now - datetime.fromisoformat(start)).total_seconds() / 3600))
        sections = []
        for name in [project] if project else self.projects:
            tasks = list_tasks(self.data_root, project_id=name)
            changed = Counter(t["status"] for t in tasks if t["updated_at"] >= start)
            open_rows = [row for row in self._rows() if row[0] == name]
            sections.append(
                {
                    "name": name,
                    "finished": changed["completed"] + changed["merged"],
                    "review": changed["ready-for-review"],
                    "active": [r for r in open_rows if r[1]["status"] in ("active", "dispatched")],
                    "blocked": [
                        r
                        for r in open_rows
                        if r[1]["status"] in ("blocked", "conflict") and r[1]["updated_at"] >= start
                    ],
                    "waiting": sum(row[0] == name for row in self._owner_rows())
                    + len(self._owner_decisions(name)),
                    "questions": self._open_questions(name),
                }
            )
        return {"now": now, "hours": hours, "sections": sections}

    def render_report(
        self, project: str | None = None, since: str | None = None
    ) -> tuple[str, list[list[dict[str, str]]]]:
        data = self._report_data(project, since)
        lines = [f"<b>🕘 进度报告</b> · {_when(data['now'], 't')}（过去 {data['hours']} 小时）"]
        for section in data["sections"]:
            active, blocked, questions = section["active"], section["blocked"], section["questions"]
            lines += ["", f"<b>{_safe(section['name'])}</b>"]
            lines.append(
                f"✅ 完成 {section['finished']}　👀 提交待审 {section['review']}　"
                f"⛔ 新阻塞 {len(blocked)}"
            )
            if active:
                lines += [f"🟢 进行中（{len(active)}）", *self._section(active, 4)]
            if blocked:
                lines.append("⛔ 新阻塞")
                for row_project, task in blocked[:3]:
                    reason = _safe(task.get("blocked_reason") or "未写原因", 60)
                    lines.append(f"• {self._link(row_project, task)}\n   <i>{reason}</i>")
            waiting = section["waiting"] + len(questions)
            if waiting:
                lines.append(f"🧑‍💻 等你处理 {waiting} 件")
            for item in questions[:3]:
                lines.append(f"❓ {_safe(item['question'], 80)}")
        keyboard = [[_button("🧑‍💻 等你处理", "v|waiting"), _button("📋 任务", "v|list|recent|0")]]
        return _clip_html("\n".join(lines)), keyboard

    def render_report_rich(self, project: str | None = None, since: str | None = None) -> str:
        """The progress report as a rich message: a count table, then collapsible detail."""
        data = self._report_data(project, since)
        parts = [f"<h2>🕘 进度报告</h2><p>过去 {data['hours']} 小时 · {_when(data['now'], 't')}</p>"]
        rows = ["<tr><th>项目</th><th>完成</th><th>待审</th><th>进行中</th><th>新阻塞</th><th>等你</th></tr>"]
        for section in data["sections"]:
            waiting = section["waiting"] + len(section["questions"])
            rows.append(
                f"<tr><td>{_safe(section['name'], 40)}</td>"
                + "".join(
                    f'<td align="center">{value}</td>'
                    for value in (
                        section["finished"],
                        section["review"],
                        len(section["active"]),
                        len(section["blocked"]),
                        waiting,
                    )
                )
                + "</tr>"
            )
        parts.append("<table compact bordered striped>" + "".join(rows) + "</table>")
        for section in data["sections"]:
            blocks = []
            if section["blocked"]:
                items = "".join(
                    f"<li><p>{self._link(row_project, task)}</p>"
                    f"<p><i>{_safe(task.get('blocked_reason') or '未写原因', 120)}</i></p></li>"
                    for row_project, task in section["blocked"][:5]
                )
                blocks.append(f"<h4>⛔ 新阻塞</h4><ul>{items}</ul>")
            if section["questions"]:
                items = "".join(f"<li>{_safe(item['question'], 160)}</li>" for item in section["questions"][:5])
                blocks.append(f"<h4>❓ 等你回答</h4><ul>{items}</ul>")
            if section["active"]:
                items = "".join(f"<li>{self._link(row[0], row[1])}</li>" for row in section["active"][:8])
                more = f"<li>还有 {len(section['active']) - 8} 项</li>" if len(section["active"]) > 8 else ""
                blocks.append(f"<h4>🟢 进行中（{len(section['active'])}）</h4><ul>{items}{more}</ul>")
            if blocks:
                # What needs the owner stays open; the rest is one tap away.
                is_open = " open" if section["blocked"] or section["questions"] else ""
                parts.append(
                    f"<details{is_open}><summary>{_safe(section['name'])}</summary>{''.join(blocks)}</details>"
                )
        parts.append(self._rich_footer())
        return "".join(parts)

    def _read_new_changes(self, project: str) -> tuple[list[dict[str, Any]], int]:
        cursor = self.cursors.get(project)
        latest = latest_change_cursor(self.data_root, project_id=project)
        if cursor is None:
            return [], latest  # Start from now: history is not news.
        changes: list[dict[str, Any]] = []
        for _ in range(CHANGE_PAGES):
            if cursor >= latest:
                break
            page = list_changes(
                self.data_root, project_id=project, since=cursor, max_results=500
            )["changes"]
            if not page:
                break
            changes += page
            cursor = int(page[-1]["cursor"])
        return changes, cursor

    def _alert_rows(
        self, project: str, changes: list[dict[str, Any]], now: datetime
    ) -> dict[str, str]:
        rows: dict[str, str] = {}
        for change in changes:
            task_id = change.get("task_id")
            reason = ALERT_EVENTS.get(change["event"])
            if change["event"] == "task.updated" and change.get("status") in ("blocked", "conflict"):
                reason = "阻塞"
            if not task_id or reason is None:
                continue
            key = f"{project}/{task_id}"
            previous = self.alerted.get(key)
            if previous and now - datetime.fromisoformat(previous) < ALERT_COOLDOWN:
                continue
            rows[task_id] = reason
        return rows

    def _send_session_alerts(
        self, project: str, changes: list[dict[str, Any]], now: datetime
    ) -> int:
        """A stopped session has no card, so it gets its own notice."""
        seen: dict[str, dict[str, Any]] = {}
        for change in changes:
            if change["event"] not in SESSION_EVENTS:
                continue
            key = f"{project}/session/{change.get('session_id')}/{change.get('error')}"
            previous = self.alerted.get(key)
            if previous and now - datetime.fromisoformat(previous) < ALERT_COOLDOWN:
                continue
            seen[key] = change
        if not seen:
            return 0
        lines = [f"<b>🛑 会话中断</b> · {_safe(project)}（{len(seen)} 个）", ""]
        items = []
        for change in list(seen.values())[:6]:
            error = str(change.get("error") or "unknown")
            label = SESSION_ERRORS.get(error, _safe(error, 40))
            lines.append(f"• {label}")
            detail = f"<p><i>{_safe(change['detail'], 160)}</i></p>" if change.get("detail") else ""
            if change.get("detail"):
                lines.append(f"   <i>{_safe(change['detail'], 100)}</i>")
            items.append(f"<li><p><b>{label}</b></p>{detail}</li>")
        rich_html = (
            f"<p>🛑 会话中断 · {_safe(project)}</p><h3>{len(seen)} 个会话停下了</h3>"
            f"<ul>{''.join(items)}</ul>{self._rich_footer()}"
        )
        sent = self._deliver(_clip_html("\n".join(lines)), None, rich_html)
        self._remember(sent, project)
        for key in seen:
            self.alerted[key] = now.isoformat()
        return 1

    def _send_alerts(self, project: str, rows: dict[str, str], now: datetime) -> None:
        tasks = {t["task_id"]: t for t in list_tasks(self.data_root, project_id=project)}
        lines = [f"<b>🚨 任务出问题</b> · {_safe(project)}（{len(rows)} 项）", ""]
        items = []
        for task_id, reason in list(rows.items())[:8]:
            task = tasks.get(task_id)
            name = self._link(project, task) if task else _safe(task_id, 70)
            who = _safe((task or {}).get("assignee") or "未分配", 40)
            detail = _safe((task or {}).get("blocked_reason"), 80)
            lines.append(f"• {name}\n   <i>{reason} · {who}</i>")
            extra = ""
            if detail and detail != reason:
                lines.append(f"   <i>{detail}</i>")
                extra = f"<p>{detail}</p>"
            items.append(f"<li><p><b>{name}</b></p><p><i>{reason} · {who}</i></p>{extra}</li>")
        more = ""
        if len(rows) > 8:
            lines.append(f"还有 {len(rows) - 8} 项")
            more = f"<p>还有 {len(rows) - 8} 项</p>"
        rich_html = (
            f"<p>🚨 任务出问题 · {_safe(project)}</p><h3>{len(rows)} 项需要看一眼</h3>"
            f"<ul>{''.join(items)}</ul>{more}{self._rich_footer()}"
        )
        sent = self._deliver(
            _clip_html("\n".join(lines)),
            [[_button("📋 任务", "v|list|blocked|0", "danger"), _button("📊 总览", "v|status")]],
            rich_html,
        )
        self._remember(sent, project)
        for task_id in rows:
            self.alerted[f"{project}/{task_id}"] = now.isoformat()

    def _send_digest(self, project: str, task_ids: list[str]) -> None:
        tasks = {t["task_id"]: t for t in list_tasks(self.data_root, project_id=project)}
        rows = [tasks[task_id] for task_id in task_ids if task_id in tasks]
        counts = Counter(task["status"] for task in rows)
        lines = [f"<b>✅ 任务完成总结</b> · {_safe(project)}（{len(rows)} 项）"]
        lines.append(
            f"完成 {counts['completed'] + counts['merged']}　待审 {counts['ready-for-review']}"
        )
        lines.append("")
        for task in rows[:PAGE_SIZE]:
            lines.append(f"• {self._link(project, task)}")
            outcome = _safe(task.get("result") or task.get("verification"), 110)
            if outcome:
                lines.append(f"   <i>{outcome}</i>")
        if len(rows) > PAGE_SIZE:
            lines.append(f"还有 {len(rows) - PAGE_SIZE} 项，发 /list {project} 查看")
        items = []
        for task in rows[:PAGE_SIZE]:
            outcome = _safe(task.get("result") or task.get("verification"), 300)
            icon = "👀" if task["status"] == "ready-for-review" else "✅"
            who = _safe(task.get("assignee") or "未分配", 40)
            body = f"<p><i>{outcome}</i></p>" if outcome else ""
            items.append(
                f"<li><p><b>{icon} {self._link(project, task)}</b></p>{body}"
                f"<p>{who} · {_ago_html(task.get('updated_at'))}</p></li>"
            )
        more = (
            f"<p>还有 {len(rows) - PAGE_SIZE} 项，发 /list {_safe(project)} 查看</p>"
            if len(rows) > PAGE_SIZE
            else ""
        )
        rich_html = (
            f"<p>✅ 任务完成总结 · {_safe(project)}</p>"
            f"<h3>{len(rows)} 项有了结果</h3>"
            "<table compact bordered><tr><th>完成</th><th>待审</th></tr>"
            f'<tr><td align="center">{counts["completed"] + counts["merged"]}</td>'
            f'<td align="center">{counts["ready-for-review"]}</td></tr></table>'
            f"<ul>{''.join(items)}</ul>{more}{self._rich_footer()}"
        )
        sent = self._deliver(
            _clip_html("\n".join(lines)),
            [[_button("📋 任务", "v|list|recent|0"), _button("📊 总览", "v|status")]],
            rich_html,
        )
        self._remember(sent, project)

    def _rich_footer(self) -> str:
        return f"<footer>Continuity · {_when(datetime.now(UTC), 'dt')}</footer>"

    def watch_events(self, now: datetime | None = None) -> int:
        """Push failures at once; fold finished cards into an hourly digest."""
        now = now or datetime.now(UTC)
        pushed = 0
        for project in self.projects:
            with self._topic(project):
                changes, cursor = self._read_new_changes(project)
                rows = self._alert_rows(project, changes, now)
                pushed += self._send_session_alerts(project, changes, now)
                if rows:
                    self._send_alerts(project, rows, now)
                    pushed += 1
                waiting = self.finished.setdefault(project, [])
                for change in changes:
                    if (
                        change["event"] == "owner.question.answered"
                        and change.get("resume_requested")
                        and change.get("answered_by", "owner") == "owner"
                        and change.get("via") not in owner_questions.SESSION_VIAS
                        and not change.get("wake_relayed")
                    ):
                        self.wake(
                            project,
                            f"Owner 回答了你的问题 {change.get('question_id')}，答案在你的 inbox 里，请继续。",
                        )
                    if (
                        change["event"] == "task.updated"
                        and change.get("status") in FINISHED_STATUSES
                        and change.get("assignee") not in OWNER_ASSIGNEES
                        and change.get("task_id") not in waiting
                    ):
                        waiting.append(change["task_id"])
                self.cursors[project] = cursor
                last = self.digest_at.setdefault(project, now.isoformat())
                if (
                    waiting
                    and not _is_quiet(now)
                    and now - datetime.fromisoformat(last) >= DIGEST_EVERY
                ):
                    self._send_digest(project, waiting)
                    self.finished[project] = []
                    self.digest_at[project] = now.isoformat()
                    pushed += 1
        return pushed

    def render_timers(self) -> tuple[str, list[list[dict[str, str]]]]:
        lines = ["<b>⏰ 定时报告</b>", ""]
        keyboard = []
        for timer in self.timers:
            lines.append(f"• {_schedule_label(timer)}")
            keyboard.append([_button(f"取消：{_schedule_label(timer)}"[:40], f"t|del|{timer['id']}")])
        if not self.timers:
            lines.append("还没有定时报告。")
        lines += ["", "<i>也可以发 /every 09:00、/every 2h platform、/in 30m</i>"]
        keyboard.append(
            [
                _button("+ 早 9 点", "t|add|09:00"),
                _button("+ 晚 10 点", "t|add|22:00"),
                _button("+ 每 2 小时", "t|add|2h"),
            ]
        )
        return "\n".join(lines), keyboard

    def add_timer(self, word: str, project: str | None = None, *, once: bool = False) -> dict[str, Any]:
        schedule = _parse_schedule(word)
        if schedule is None or (once and schedule[0] != "interval"):
            raise OwnerChannelError("时间格式不对：用 09:00、30m 或 2h，最短 5 分钟")
        kind, value = schedule
        now = datetime.now(UTC)
        moment = _next_daily(value, now) if kind == "daily" else now + timedelta(seconds=int(value))
        timer = {
            "id": hashlib.sha256(f"{kind}{value}{project}{once}".encode()).hexdigest()[:8],
            "kind": "once" if once else kind,
            "value": value,
            "project": project,
            "next_at": moment.isoformat(),
            "last_run": None,
        }
        self.timers[:] = [item for item in self.timers if item["id"] != timer["id"]]
        self.timers.append(timer)
        return timer

    def run_timers(self, now: datetime | None = None) -> int:
        """Send due reports; time missed while stopped collapses into one report."""
        now = now or datetime.now(UTC)
        due = [timer for timer in self.timers if timer["next_at"] <= now.isoformat()]
        for timer in due:
            text, keyboard = self.render_report(timer.get("project"), timer.get("last_run"))
            rich_html = self.render_report_rich(timer.get("project"), timer.get("last_run")) if self.rich_ok else None
            with self._topic(timer.get("project")):
                self._deliver(text, keyboard, rich_html)
            timer["last_run"] = now.isoformat()
            if timer["kind"] == "once":
                self.timers.remove(timer)
            elif timer["kind"] == "daily":
                timer["next_at"] = _next_daily(timer["value"], now).isoformat()
            else:
                timer["next_at"] = (now + timedelta(seconds=int(timer["value"]))).isoformat()
        return len(due)

    def _recent_events(self, project: str, task_id: str) -> list[str]:
        latest = latest_change_cursor(self.data_root, project_id=project)
        page = list_changes(
            self.data_root,
            project_id=project,
            since=max(0, latest - 300),
            max_results=300,
        )
        lines: list[str] = []
        previous = None
        for change in page["changes"]:
            if change.get("task_id") != task_id:
                continue
            if change["event"] == "task.added":
                text = "创建"
            elif change["event"] == "task.claimed":
                text = f"{_safe(change.get('assignee'), 40)} 接手"
            elif change["event"] == "message.sent":
                text = "收到消息"
            elif change["event"] == "task.updated" and change.get("status"):
                text = "状态变为" + STATUS_LABELS.get(change["status"], ("", change["status"]))[1]
            else:
                continue
            if text != previous:
                lines.append(f"• {_ago_html(change.get('observed_at'))}：{_safe(text, 60)}")
            previous = text
        if not lines:
            return [] if not page["changes"] else self._card_times(project, task_id)
        return lines[-5:]

    def _card_times(self, project: str, task_id: str) -> list[str]:
        """Busy journals age out of the window; the card's own times still hold."""
        found = self._find(_card_key(project, task_id))
        if found is None:
            return []
        task = found[1]
        return [f"• {_ago_html(task['created_at'])}：创建", f"• {_ago_html(task['updated_at'])}：最近更新"]

    def _action_buttons(self, key: str) -> list[list[dict[str, str]]]:
        return [
            [_button("✅ 已完成", f"o|done|{key}", "success"), _button("⏰ 稍后提醒", f"o|later|{key}")],
            [_button("💬 有问题", f"o|ask|{key}")],
        ]

    def render_card(self, key: str) -> tuple[str, list[list[dict[str, str]]]]:
        found = self._find(key)
        if found is None:
            return "这张卡找不到了。", [[_button("‹ 返回总览", "v|status")]]
        project, task = found
        icon, label = STATUS_LABELS.get(task["status"], ("✅", "已结束"))
        lines = [f"{icon} {label} · {_safe(task['priority']).upper()} · {_safe(project)}"]
        lines += [f"<b>{_safe(task['title'], 120)}</b>", ""]
        lines += ["<b>目标</b>", _safe(task["objective"]), ""]
        if task["next_action"] and task["next_action"] != DEFAULT_NEXT_ACTION:
            lines += ["<b>最新进展</b>", _safe(task["next_action"]), ""]
        if task.get("blocked_reason"):
            lines += ["<b>卡住原因</b>", _safe(task["blocked_reason"]), ""]
        if task.get("result"):
            lines += ["<b>结果</b>", _safe(task["result"]), ""]
        events = self._recent_events(project, task["task_id"])
        if events:
            lines += ["<b>近况</b>", *events, ""]
        who = _safe(task["assignee"] or "未分配", 40)
        lines.append(f"<i>{who} · 更新于 {_ago_html(task['updated_at'])}</i>")
        keyboard = []
        if task["assignee"] in OWNER_ASSIGNEES and task["status"] in ("active", "queued"):
            keyboard = self._action_buttons(key)
        keyboard.append([_button("🔄 刷新", f"v|card|{key}"), _button("‹ 任务", "v|list|recent|0")])
        return "\n".join(lines), keyboard

    def _view(self, data: str, message_id: int | None = None) -> tuple[str, list[list[dict[str, str]]]]:
        parts = data.split("|")
        if parts[1:2] == ["waiting"]:
            return self.render_waiting()
        if parts[1:2] == ["list"] and len(parts) >= 4:
            scope = parts[4] if len(parts) > 4 and parts[4] else None
            return self.render_list(parts[2], int(parts[3]), scope)
        if parts[1:2] == ["timers"]:
            return self.render_timers()
        if parts[1:2] == ["card"] and len(parts) == 3:
            return self.render_card(parts[2])
        return self.render_status(pinned=message_id is not None and message_id == self.panel.get("message_id"))

    def _pin_panel(self, message_id: int) -> bool:
        previous = self.panel.get("message_id")
        if not self._optional("pin", self.owner_id, message_id):
            return False
        if previous and previous != message_id:
            self._optional("unpin", self.owner_id, previous)
        self.panel.clear()
        self.panel.update({"message_id": message_id, "digest": "", "checked_at": ""})
        return True

    def _unpin_panel(self) -> None:
        if self.panel.get("message_id"):
            self._optional("unpin", self.owner_id, self.panel["message_id"])
        self.panel.clear()

    def refresh_panel(self, now: datetime | None = None) -> bool:
        """Edit the pinned overview in place when its content changed."""
        message_id = self.panel.get("message_id")
        now = now or datetime.now(UTC)
        if not message_id:
            return False
        checked = self.panel.get("checked_at")
        if checked and now - datetime.fromisoformat(checked) < PANEL_REFRESH:
            return False
        self.panel["checked_at"] = now.isoformat()
        text, keyboard = self.render_status(pinned=True)
        digest = hashlib.sha256(_TIME_TAG_RE.sub("", text).encode()).hexdigest()[:16]
        if digest == self.panel.get("digest"):
            return False
        try:
            self.client.edit_message(self.owner_id, message_id, text, keyboard, rich=True)
        except TelegramError as error:
            if "not modified" in str(error):
                self.panel["digest"] = digest
                return False
            if "not found" in str(error) or "can't be edited" in str(error):
                self.panel.clear()
                return False
            raise
        self.panel["digest"] = digest
        return True

    def request_action(
        self,
        title: str,
        *,
        detail: str,
        steps: list[str] | None = None,
        project: str | None = None,
        priority: str = "p1",
    ) -> dict[str, Any]:
        """File a task card assigned to the owner, then deliver it as a card."""
        project = project or self.projects[0]
        if project not in self.projects:
            self.refresh_projects()
        if project not in self.projects:
            raise OwnerChannelError("project is outside the channel scope")
        if _SECRET_RE.search(f"{title} {detail} {' '.join(steps or [])}"):
            raise OwnerChannelError("credential assignments must not leave this host")
        digest = hashlib.sha256(f"{title}\n{detail}".encode()).hexdigest()[:10]
        task_id = f"owner-{digest}"
        task = add_task(
            self.data_root,
            project_id=project,
            task_id=task_id,
            lane_id=OWNER_LANE,
            mode="decision",
            priority=priority,
            title=title,
            objective=detail,
            next_action="；".join(steps or []) or "等待 owner 处理",
            exit_criteria=["The owner confirms this is done"],
            assignee=OWNER_RECIPIENT,
        )
        with self._topic(project):
            sent = self._send_action(project, task, steps)
        self._remember(sent, project, task_id)
        return task

    def _send_action(
        self, project: str, task: dict[str, Any], steps: list[str] | None = None
    ) -> dict[str, Any]:
        lines = [f"<b>🧑‍💻 需要你处理</b> · {_safe(project)}", ""]
        lines += [f"<b>{_safe(task['title'], 120)}</b>", _safe(task["objective"], 800)]
        if steps:
            lines += ["", "<b>怎么做</b>"]
            lines += [
                f"{index}. {html.escape(step, quote=False)}"
                for index, step in enumerate(steps, 1)
            ]
        key = _card_key(project, task["task_id"])
        return self.client.send_message(
            self.owner_id, _clip_html("\n".join(lines)), self._action_buttons(key), rich=True
        )

    def send_stage_report(
        self,
        title: str,
        *,
        summary: str,
        recommendations: list[str] | None = None,
        project: str | None = None,
        metrics: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Deliver an agent-written stage summary with the live card picture."""
        project = project or self.projects[0]
        if project not in self.projects:
            self.refresh_projects()
        if project not in self.projects:
            raise OwnerChannelError("project is outside the channel scope")
        if _SECRET_RE.search(f"{title} {summary} {' '.join(recommendations or [])}"):
            raise OwnerChannelError("credential assignments must not leave this host")
        lines = [f"<b>🏁 阶段完成</b> · {_safe(project)}", ""]
        lines += [f"<b>{_safe(title, 120)}</b>", *_fold(_safe_lines(summary, 2400).splitlines())]
        if metrics:
            lines += ["", "<b>📈 实测数据</b>", *map(_metric_line, metrics[:10])]
        keyboard = []
        if recommendations:
            lines += ["", "<b>🧭 下一阶段建议</b>"]
            for index, item in enumerate(recommendations):
                lines.append(f"{index + 1}. {_safe(item, 200)}")
            keyboard.append(
                [
                    _button(f"做 {index + 1}", f"a|{project}|{index}", "primary")
                    for index in range(min(len(recommendations), 4))
                ]
            )
        rows = [row for row in self._rows() if row[0] == project]
        groups = (
            ("🧑‍💻 等你处理", [r for r in rows if r[1]["assignee"] in OWNER_ASSIGNEES]),
            ("🟢 进行中", [r for r in rows if r[1]["status"] in ("active", "dispatched") and r[1]["assignee"] not in OWNER_ASSIGNEES]),
            ("⛔ 阻塞", [r for r in rows if r[1]["status"] in ("blocked", "conflict") and r[1]["assignee"] not in OWNER_ASSIGNEES]),
            ("⏳ 排队", [r for r in rows if r[1]["status"] == "queued" and r[1]["assignee"] not in OWNER_ASSIGNEES]),
        )
        picture: list[str] = []
        for label, group in groups:
            if group:
                picture += [f"<b>{label}（{len(group)}）</b>", *self._section(group)]
        if picture:
            # The task picture is context, not the news: collapsed by default.
            lines += ["", "<b>📋 项目任务</b>", "<blockquote expandable>" + "\n".join(picture) + "</blockquote>"]
        keyboard.append([_button("📋 全部任务", "v|list|recent|0"), _button("📊 总览", "v|status")])
        classic = _clip_html("\n".join(lines))
        document = self._stage_rich(project, title, summary, metrics, recommendations, groups) if self.rich_ok else None
        with self._topic(project):
            return self._deliver(classic, keyboard, document)

    def _deliver(
        self, classic: str, keyboard: list[list[dict[str, Any]]] | None, rich_html: str | None
    ) -> dict[str, Any]:
        """Rich message when the API accepts it; classic HTML otherwise (and for webhooks)."""
        if rich_html is not None and self.rich_ok:
            try:
                return self.client.send_rich(self.owner_id, rich_html, keyboard, fallback=classic)
            except TelegramError as error:
                if "Bad Request" not in str(error):
                    raise
                self.rich_ok = False
        return self.client.send_message(self.owner_id, classic, keyboard, rich=True)

    def _stage_rich(
        self,
        project: str,
        title: str,
        summary: str,
        metrics: list[dict[str, Any]] | None,
        recommendations: list[str] | None,
        groups: tuple[tuple[str, list[tuple[str, dict[str, Any]]]], ...],
    ) -> str:
        """The stage card as a rich message: heading, table, collapsible detail."""
        parts = [f"<p>🏁 阶段完成 · {_safe(project)}</p>", f"<h2>{_safe(title, 120)}</h2>"]
        lines = _safe_lines(summary, 6000).splitlines()
        parts += [f"<p>{line}</p>" for line in lines[:3]]
        if len(lines) > 3:
            body = "".join(f"<p>{line}</p>" for line in lines[3:])
            parts.append(f"<details><summary>展开详细结论（{len(lines) - 3} 段）</summary>{body}</details>")
        if metrics:
            rows = ["<tr><th>指标</th><th>之前</th><th>之后</th><th>变化</th></tr>"]
            for metric in metrics[:20]:
                line = _metric_line(metric)
                change = line.rsplit("（", 1)[1].rstrip("）") if line.endswith("）") else ""
                rows.append(
                    f"<tr><td>{_safe(metric['label'], 60)}</td>"
                    f'<td align="right">{_safe(metric.get("before"), 40) or "—"}</td>'
                    f'<td align="right">{_safe(metric.get("after"), 40)}</td>'
                    f'<td align="right">{change or "—"}</td></tr>'
                )
            parts.append("<h4>📈 实测数据</h4><table bordered striped>" + "".join(rows) + "</table>")
        if recommendations:
            items = "".join(f"<li>{_safe(item, 300)}</li>" for item in recommendations)
            parts.append(f"<h4>🧭 下一阶段建议</h4><ol>{items}</ol>")
        picture = []
        total = 0
        for label, group in groups:
            if group:
                total += len(group)
                links = "".join(f"<li>{self._link(row[0], row[1])}</li>" for row in group[:8])
                more = f"<li>还有 {len(group) - 8} 项</li>" if len(group) > 8 else ""
                picture.append(f"<h4>{label}（{len(group)}）</h4><ul>{links}{more}</ul>")
        if picture:
            parts.append(f"<details><summary>📋 项目任务（{total}）</summary>{''.join(picture)}</details>")
        parts.append(f"<footer>Continuity · {_when(datetime.now(UTC), 'dt')}</footer>")
        return "".join(parts)

    def _is_owner(self, sender: dict[str, Any], chat: dict[str, Any]) -> bool:
        return (
            sender.get("id") == self.owner_id
            and chat.get("id") == self.owner_id
            and chat.get("type") == "private"
        )

    def _project_of(self, message: dict[str, Any] | None) -> str:
        first_line = ((message or {}).get("text") or "").split("\n", 1)[0]
        for project in self.projects:
            if project in first_line:
                return project
        return self.projects[0]

    def _recipient(self, project: str) -> str:
        return self.routes.get(project, self.recipient)

    def _store(
        self,
        update_id: int,
        project: str,
        body: str,
        *,
        task_id: str | None = None,
        recipient: str | None = None,
    ) -> str:
        target = recipient or self._recipient(project)
        send_message(
            self.data_root,
            project_id=project,
            message_id=f"tg-{update_id}",
            sender=CHANNEL_SENDER,
            recipient=target,
            body=body,
            task_id=task_id,
        )
        return target

    def _handle_timer_command(self, command: str, words: list[str]) -> None:
        project = None
        if len(words) > 2:
            project = self._resolve_project(words[2])
            if project is None:
                self.client.send_message(self.owner_id, "没找到这个项目。")
                return
        try:
            timer = self.add_timer(words[1] if len(words) > 1 else "", project, once=command == "in")
        except OwnerChannelError as error:
            self.client.send_message(self.owner_id, str(error))
            return
        view = self.render_timers()
        self.client.send_message(
            self.owner_id, f"已添加：{_schedule_label(timer)}\n\n{view[0]}", view[1], rich=True
        )

    def _handle_command(self, text: str) -> None:
        words = text.split()
        command = words[0].split("@")[0][1:]
        if command in ("every", "in"):
            self._handle_timer_command(command, words)
            return
        argument = words[1] if len(words) > 1 else None
        project = self._resolve_project(argument) if argument else None
        if command == "start" and argument and argument.startswith("c_"):
            view = self.render_card(argument[2:])
            found = self._find(argument[2:])
            sent = self.client.send_message(self.owner_id, view[0], view[1], rich=True)
            if found:
                self._remember(sent, found[0], found[1]["task_id"])
            return
        if command == "panel":
            if self.send_widget_panel():
                return
            view = self.render_status()
            view = ("<i>这个客户端暂时用不了小组件，先看文字总览。</i>\n\n" + view[0], view[1])
        elif command == "status":
            view = self.render_status()
        elif command == "list":
            status = STATUS_WORDS.get(argument or "", argument)
            if project or status is None:
                view = self.render_list("recent", 0, project)
            else:
                view = self.render_list(status)
        elif command == "waiting":
            view = self.render_waiting()
        elif command == "report":
            view = self.render_report(project)
            if self.rich_ok:
                self._deliver(view[0], view[1], self.render_report_rich(project))
                return
        elif command == "timers":
            view = self.render_timers()
        else:
            view = (
                "<b>Continuity 通知</b>\n\n"
                "/status 项目总览\n/list 当前任务，点标题看近况\n/waiting 等你处理的事\n"
                "/report 现在生成报告\n/timers 定时报告\n\n"
                "任务失败会马上提醒；任务完成每小时汇总一次，23 点到 8 点只推失败。\n"
                "回复任意消息就是追问，内容会带上下文转给发这条消息的 agent。",
                None,
            )
        self.client.send_message(self.owner_id, view[0], view[1], rich=True)

    def _handle_text(self, update_id: int, message: dict[str, Any], text: str) -> None:
        reply = message.get("reply_to_message")
        if reply and reply.get("forum_topic_created"):
            reply = None  # a message in a topic quotes the topic header, not a card
        topic_project = self._topic_project(message)
        if reply is None and len(self.projects) > 1 and topic_project is None:
            self.client.send_message(
                self.owner_id,
                f"发给哪个项目？\n\n{text}"[:MAX_TEXT_CHARS],
                [[_button(project, f"s|{project}")] for project in self.projects],
            )
            return
        context = self._context(reply)
        if context.get("question_id"):
            result = self._answer(context, text)
            if not (result["accepted"] and self._react(message, REACTION_READ)):
                self.client.send_message(
                    self.owner_id, "已回答。" if result["accepted"] else "这个问题已经结束了。"
                )
            return
        project = context.get("project") or topic_project or self._project_of(reply)
        body = text
        if reply:
            # Photos and album items carry their text in the caption.
            quoted = " ".join((reply.get("text") or reply.get("caption") or "").split())[:300]
            refs = [f"卡片 {context['card_id']}"] if context.get("card_id") else []
            refs.append(f"消息 {reply.get('message_id')}")
            ref = " ".join(refs)
            if context.get("title"):
                ref += f"「{' '.join(str(context['title']).split())[:120]}」"
            body = f"{text}\n\n（这是对{ref}的追问" + (f"：{quoted}" if quoted else "") + "）"
        try:
            target = self._store(
                update_id,
                project,
                body,
                task_id=context.get("task_id"),
                recipient=context.get("sender"),
            )
        except CollaborationRegistryError as error:
            self.client.send_message(self.owner_id, f"没有写入：{error}")
            return
        reacted = self._react(message, REACTION_FORWARDED)
        if reacted:
            self._track_receipt(message, project, target, f"tg-{update_id}")
        if project not in self.wake_commands:
            if not reacted:
                self.client.send_message(self.owner_id, f"已转给 {target}。")
            return
        keyboard = [[_button("🔔 叫醒它", "k|go", "primary")]]
        sent = self.client.send_message(self.owner_id, f"已转给 {target}。", keyboard)
        self._remember(sent, project, wake_text=text[:1500])

    def _react(self, message: dict[str, Any], emoji: str) -> bool:
        if "message_id" not in message:
            return False
        method = getattr(self.client, "set_reaction", None)
        if method is None:
            return False
        try:
            method(self.owner_id, message["message_id"], emoji)
        except TelegramError:
            return False
        return True

    def _track_receipt(self, message: dict[str, Any], project: str, recipient: str, inbox_id: str) -> None:
        self.receipts[str(message["message_id"])] = {
            "project": project,
            "recipient": recipient,
            "inbox_id": inbox_id,
            "at": datetime.now(UTC).isoformat(),
        }
        while len(self.receipts) > RECEIPT_MEMORY:
            self.receipts.pop(next(iter(self.receipts)))

    def check_receipts(self, now: datetime | None = None) -> int:
        """React 👌 on the owner's message once the agent acknowledged it."""
        if not self.receipts:
            return 0
        now = now or datetime.now(UTC)
        unread: dict[tuple[str, str], set[str]] = {}
        done = 0
        for message_id, receipt in list(self.receipts.items()):
            if now - datetime.fromisoformat(receipt["at"]) > RECEIPT_TTL:
                self.receipts.pop(message_id)
                continue
            key = (receipt["project"], receipt["recipient"])
            if key not in unread:
                try:
                    unread[key] = {
                        item["message_id"]
                        for item in list_messages(
                            self.data_root, project_id=key[0], recipient=key[1], limit=1000
                        )
                    }
                except CollaborationRegistryError:
                    unread[key] = {receipt["inbox_id"]}
            if receipt["inbox_id"] not in unread[key]:
                self.receipts.pop(message_id)
                self._react({"message_id": int(message_id)}, REACTION_READ)
                done += 1
        return done

    def handle_update(self, update: dict[str, Any]) -> None:
        source = update.get("message") or (update.get("callback_query") or {}).get("message") or {}
        with self._thread(source.get("message_thread_id") if self.topic_mode else None):
            self._handle_update(update)

    def _handle_update(self, update: dict[str, Any]) -> None:
        callback = update.get("callback_query")
        if callback:
            message = callback.get("message") or {}
            chat = message.get("chat") or {}
            if not chat and message.get("ephemeral_message_id"):
                # Ephemeral messages are shown only to the presser; the sender check still applies.
                chat = {"id": self.owner_id, "type": "private"}
            if not self._is_owner(callback.get("from") or {}, chat):
                return
            self._handle_callback(update["update_id"], callback, message)
            return
        query = update.get("widget_query")
        if query:
            self._handle_widget_query(query)
            return
        message = update.get("message")
        if not message or not self._is_owner(message.get("from") or {}, message.get("chat") or {}):
            return
        text = (message.get("text") or "").strip()
        if text.startswith("/"):
            self._handle_command(text)
        elif text:
            self._handle_text(update["update_id"], message, text)

    def _handle_callback(
        self, update_id: int, callback: dict[str, Any], message: dict[str, Any]
    ) -> None:
        data = callback.get("data") or ""
        if data == "v|widget":
            sent = self.send_widget_panel()
            self.client.answer_callback(callback["id"], "已发送并置顶" if sent else "小组件发不出去")
            return
        if data in ("v|pin", "v|unpin"):
            if data == "v|pin" and not self._pin_panel(message["message_id"]):
                self.client.answer_callback(callback["id"], "置顶失败")
                return
            if data == "v|unpin":
                self._unpin_panel()
            text, keyboard = self.render_status(pinned=data == "v|pin")
            try:
                self.client.edit_message(self.owner_id, message["message_id"], text, keyboard, rich=True)
            except TelegramError as error:
                if "not modified" not in str(error):
                    raise
            self.client.answer_callback(callback["id"], "已置顶，每 5 分钟刷新" if data == "v|pin" else "已取消置顶")
            return
        if data.startswith("v|"):
            text, keyboard = self._view(data, message.get("message_id"))
            try:
                self.client.edit_message(
                    self.owner_id, message["message_id"], text, keyboard, rich=True
                )
            except TelegramError as error:
                if "not modified" not in str(error):
                    raise
            self.client.answer_callback(callback["id"])
            return
        if data.startswith("o|"):
            self._handle_action(update_id, callback, message, data)
            return
        if data.startswith("p|"):
            self._handle_approval(update_id, callback, message, data)
            return
        if data.startswith("t|"):
            self._handle_timer_button(callback, message, data)
            return
        if data.startswith("b|"):
            self._handle_custom_button(update_id, callback, message, data)
            return
        if data.startswith("s|"):
            self._handle_project_choice(update_id, callback, message, data)
            return
        if data.startswith("q|"):
            self._handle_question_button(callback, message, data)
            return
        if data.startswith("k|"):
            self._handle_wake(callback, message)
            return
        if data.startswith("w|"):
            _, project, question_id = data.split("|")
            owner_questions.mark_delivered(
                self.data_root, project_id=project, question_id=question_id, delivered=False
            )
            self.client.answer_callback(callback["id"], "问题马上发给你")
            return
        parts = data.split("|")
        if len(parts) != 3 or parts[0] != "a" or parts[1] not in self.projects:
            self.client.answer_callback(callback["id"], "已处理过")
            return
        rows = (message.get("reply_markup") or {}).get("inline_keyboard") or []
        label = next(
            (b["text"] for row in rows for b in row if b.get("callback_data") == data),
            None,
        )
        if label is None:
            self.client.answer_callback(callback["id"], "已处理过")
            return
        question = message.get("text") or ""
        context = self._context(message)
        self._store(
            update_id,
            parts[1],
            f"按钮回答：{label}\n问题：{question}"[:900],
            task_id=context.get("task_id"),
            recipient=context.get("sender"),
        )
        self._mark_handled(message, f"✅ 已回答：{label}")
        self.client.answer_callback(callback["id"], "已记录")

    def _handle_custom_button(
        self,
        update_id: int,
        callback: dict[str, Any],
        message: dict[str, Any],
        data: str,
    ) -> None:
        context = self._context(message)
        buttons = context.get("buttons") or []
        index = int(data.split("|")[1])
        if context.get("answered") or index >= len(buttons):
            self.client.answer_callback(callback["id"], "已处理过")
            return
        choice = buttons[index]
        context["answered"] = True
        self._store(
            update_id,
            context["project"],
            f"按钮回答：{choice['label']}（{choice['value']}）\n卡片：{context.get('title')}"[:900],
            task_id=context.get("task_id"),
            recipient=context.get("sender"),
        )
        if context.get("resume"):
            self.wake(context["project"], f"Owner 选了：{choice['label']}，详情在你的 inbox 里。")
        self._mark_handled(message, f"✅ 已选：{choice['label']}")
        self.client.answer_callback(callback["id"], "已记录")

    def _handle_wake(self, callback: dict[str, Any], message: dict[str, Any]) -> None:
        context = self._context(message)
        text = context.pop("wake_text", None)
        if text is None:
            self.client.answer_callback(callback["id"], "已处理过")
            return
        woke = self.wake(
            context["project"],
            f"Owner 通过 Telegram 发来消息（已在 inbox，发送方 {CHANNEL_SENDER}）：\n{text}",
        )
        self._mark_handled(message, "🔔 已叫醒" if woke else "叫醒失败，消息还在 inbox 里")
        self.client.answer_callback(callback["id"], "已叫醒" if woke else "叫醒失败")

    def _handle_question_button(
        self, callback: dict[str, Any], message: dict[str, Any], data: str
    ) -> None:
        context = self._context(message)
        options = context.get("options") or []
        index = int(data.split("|")[1])
        if not context.get("question_id") or index >= len(options):
            self.client.answer_callback(callback["id"], "已处理过")
            return
        result = self._answer(context, options[index])
        if result["accepted"]:
            self._mark_handled(message, f"✅ 已回答：{options[index]}"[:60])
            self.client.answer_callback(callback["id"], "已记录")
        else:
            self._mark_handled(message, "这个问题已经结束了")
            self.client.answer_callback(callback["id"], "已处理过")

    def _handle_project_choice(
        self,
        update_id: int,
        callback: dict[str, Any],
        message: dict[str, Any],
        data: str,
    ) -> None:
        project = data.split("|", 1)[1]
        body = (message.get("text") or "").partition("\n\n")[2]
        if project not in self.projects or not body:
            self.client.answer_callback(callback["id"], "已处理过")
            return
        target = self._store(update_id, project, body)
        self._mark_handled(message, f"✅ 已转给 {target}")
        self.client.answer_callback(callback["id"], "已转发")

    def _handle_timer_button(
        self, callback: dict[str, Any], message: dict[str, Any], data: str
    ) -> None:
        _, action, value = data.split("|", 2)
        if action == "del":
            self.timers[:] = [timer for timer in self.timers if timer["id"] != value]
        else:
            self.add_timer(value)
        text, keyboard = self.render_timers()
        self.client.edit_message(self.owner_id, message["message_id"], text, keyboard, rich=True)
        self.client.answer_callback(callback["id"], "已更新")

    def _handle_approval(
        self,
        update_id: int,
        callback: dict[str, Any],
        message: dict[str, Any],
        data: str,
    ) -> None:
        parts = data.split("|")
        action = parts[1]
        ephemeral_id = None
        if action in ("confirm", "cancel") and len(parts) == 3:
            # Pressed on the ephemeral confirmation: act on the original card.
            ephemeral_id = message.get("ephemeral_message_id")
            message = {"message_id": int(parts[2])}
            self._drop_ephemeral(ephemeral_id)
        context = self._context(message)
        approval = context.get("approval")
        if not approval or approval["state"] != "pending":
            self.client.answer_callback(callback["id"], "已处理过")
            return
        if action == "t" and approval["risk"] != "high":
            index = int(parts[2])
            selected = set(approval["selected"]) ^ {index}
            approval["selected"] = sorted(selected)
            self.client.edit_buttons(
                self.owner_id, message["message_id"], self._approval_buttons(approval)
            )
            self.client.answer_callback(callback["id"])
        elif datetime.now(UTC).isoformat() >= approval["expires_at"]:
            self._decide(update_id, context, message, "expired", "⌛ 已过期")
            self.client.answer_callback(callback["id"], "这个申请已过期")
        elif action == "no":
            self._decide(update_id, context, message, "rejected", "❌ 已拒绝")
            self.client.answer_callback(callback["id"], "已拒绝")
        elif action == "cancel":
            if ephemeral_id is None:
                self.client.edit_buttons(
                    self.owner_id, message["message_id"], self._approval_buttons(approval)
                )
            self.client.answer_callback(callback["id"], "已取消")
        elif approval["risk"] == "high":
            self.client.answer_callback(callback["id"], "高风险审批请回电脑处理")
        elif approval["items"] and not approval["selected"]:
            self.client.answer_callback(callback["id"], "至少选一项，或者点全部拒绝")
        elif action == "yes" and approval["risk"] == "medium":
            if not self._confirm_ephemeral(callback, message, context, approval):
                self.client.edit_buttons(
                    self.owner_id,
                    message["message_id"],
                    [[_button("⚠️ 确认批准", "p|confirm", "success"), _button("取消", "p|cancel")]],
                )
            self.client.answer_callback(callback["id"], "再点一次确认")
        else:
            partial = len(approval["selected"]) < len(approval["items"])
            decision, label = ("partial", "✅ 部分批准") if partial else ("approved", "✅ 已批准")
            self._decide(update_id, context, message, decision, label)
            self.client.answer_callback(callback["id"], label[2:])

    def _confirm_ephemeral(
        self,
        callback: dict[str, Any],
        message: dict[str, Any],
        context: dict[str, Any],
        approval: dict[str, Any],
    ) -> bool:
        """Ask again in a message only the owner sees, in place of the card (Bot API 10.4).

        It decides nothing: if it never arrives or disappears, the card is unchanged
        and pressing approve again asks again.
        """
        if not hasattr(self.client, "send_ephemeral"):
            return False
        message_id = message["message_id"]
        names = [approval["items"][i] for i in approval["selected"]] if approval["items"] else []
        lines = ["<b>⚠️ 确认批准这个中风险申请？</b>", "", f"<b>{_safe(context.get('title'), 120)}</b>"]
        if names:
            lines += ["", "将批准：", *[f"• {_safe(name, 120)}" for name in names]]
        lines += ["", "<i>只有你能看到这条确认；它消失也不会改变任何决定。</i>"]
        keyboard = [[
            _button("⚠️ 确认批准", f"p|confirm|{message_id}", "success"),
            _button("取消", f"p|cancel|{message_id}"),
        ]]
        try:
            self.client.send_ephemeral(self.owner_id, callback["id"], "\n".join(lines), keyboard)
        except TelegramError:
            return False
        return True

    def _drop_ephemeral(self, ephemeral_id: int | None) -> None:
        if ephemeral_id:
            self._optional("delete_ephemeral", self.owner_id, self.owner_id, ephemeral_id)

    def _decide(
        self,
        update_id: int,
        context: dict[str, Any],
        message: dict[str, Any],
        decision: str,
        label: str,
    ) -> None:
        approval = context["approval"]
        approval["state"] = decision
        project = context["project"]
        body = f"审批结果：{decision}\n事项：{context.get('title')}\n编号：{approval['id']}"
        chosen = approval["selected"] if decision in ("approved", "partial") else []
        if approval["items"]:
            names = approval["items"]
            body += "\n批准：" + ("；".join(names[i] for i in chosen) or "无")
            body += "\n未批准：" + (
                "；".join(n for i, n in enumerate(names) if i not in chosen) or "无"
            )
        self._store(
            update_id,
            project,
            body[:1800],
            task_id=context.get("task_id"),
            recipient=context.get("sender"),
        )
        if context.get("resume"):
            self.wake(project, f"Owner 处理了审批 {approval['id']}：{decision}，详情在你的 inbox 里。")
        _record_change(
            _root(self.data_root),
            project,
            "owner.approval",
            context.get("task_id"),
            approval_id=approval["id"],
            decision=decision,
            approved_items=chosen,
            actor=CHANNEL_SENDER,
        )
        self.client.edit_buttons(
            self.owner_id, message["message_id"], self._decided_buttons(approval, label)
        )

    def _mark_handled(self, message: dict[str, Any], label: str) -> None:
        """Replace the buttons with a greyed-out record of what was chosen."""
        self.client.edit_buttons(self.owner_id, message["message_id"], [[_disabled(label)]])

    def _handle_action(
        self,
        update_id: int,
        callback: dict[str, Any],
        message: dict[str, Any],
        data: str,
    ) -> None:
        _, action, key = data.split("|")
        found = self._find(key)
        if found is None or found[1]["status"] not in OPEN_STATUSES:
            self.client.answer_callback(callback["id"], "已处理过")
            return
        project, task = found
        if action == "ask":
            self.client.answer_callback(callback["id"], "直接回复这张卡写下问题")
        elif action == "later":
            self.reminders[key] = (datetime.now(UTC) + REMIND_AFTER).isoformat()
            self._mark_handled(message, "⏰ 4 小时后提醒")
            self.client.answer_callback(callback["id"], "4 小时后再提醒你")
        else:
            update_task(
                self.data_root,
                project_id=project,
                task_id=task["task_id"],
                status="completed",
                result="The owner confirmed this from the channel",
                actor=CHANNEL_SENDER,
            )
            self.reminders.pop(key, None)
            self._store(update_id, project, f"已完成：{task['title']}"[:600])
            self._mark_handled(message, "✅ 已完成")
            self.client.answer_callback(callback["id"], "已记录")

    def resend_due(self) -> int:
        """Send owner action cards again once their reminder time has passed."""
        now = datetime.now(UTC).isoformat()
        due = [key for key, moment in self.reminders.items() if moment <= now]
        for key in due:
            self.reminders.pop(key)
            found = self._find(key)
            if found and found[1]["status"] in OPEN_STATUSES:
                with self._topic(found[0]):
                    self._send_action(*found)
        return len(due)


def _read_state(data_root: Path | str | None) -> dict[str, Any]:
    document = _load(state_path(data_root))
    if document is None or document.get("schema_version") != STATE_SCHEMA_VERSION:
        return {"schema_version": STATE_SCHEMA_VERSION, "offset": None, "last_poll_at": None}
    return document


def channel_status(data_root: Path | str | None) -> dict[str, Any]:
    config = load_config(data_root)
    state = _read_state(data_root)
    polled = state.get("last_poll_at")
    try:
        age = datetime.now(UTC) - datetime.fromisoformat(polled) if polled else None
    except ValueError:
        age = None
    return {
        "owner_configured": True,
        "telegram": bool(config.get("owner_id") and config.get("token_file")),
        "sinks": [sink["name"] for sink in config.get("sinks") or []],
        "serving": age is not None and age <= HEALTHY_POLL_AGE,
        "projects": config["projects"],
        "recipient": config["recipient"],
        "routes": config.get("routes") or {},
        "timers": [_schedule_label(timer) for timer in state.get("timers") or []],
        "last_poll_at": state.get("last_poll_at"),
    }


def serve(
    channel: OwnerChannel,
    *,
    default_timers: list[str] | None = None,
    poll_seconds: int = 10,
    should_stop: Callable[[], bool] = lambda: False,
    sleep: Callable[[float], None] = time.sleep,
    log: Callable[[str], None] = lambda line: None,
) -> None:
    """Run the single poller for this token; only this loop writes channel state."""
    state = _read_state(channel.data_root)
    state_path(channel.data_root).parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    channel.reminders = state.setdefault("reminders", {})
    channel.cards = state.setdefault("cards", {})
    channel.timers = state.setdefault("timers", [])
    channel.cursors = state.setdefault("cursors", {})
    channel.alerted = state.setdefault("alerted", {})
    channel.finished = state.setdefault("finished", {})
    channel.digest_at = state.setdefault("digest_at", {})
    channel.receipts = state.setdefault("receipts", {})
    channel.panel = state.setdefault("panel", {})
    channel.widget = state.setdefault("widget", {})
    channel.topics = state.setdefault("topics", {})
    if not state.get("timers_seeded"):
        for word in default_timers or []:
            channel.add_timer(word)
        state["timers_seeded"] = True
    ready = False
    failures = 0
    while not should_stop():
        try:
            if not ready:
                channel.client.set_commands(COMMANDS)
                me = channel.client.get_me()
                channel.bot_username = me.get("username")
                if me.get("id") is not None and state.get("bot_id") != me["id"]:
                    state["offset"] = None if state.get("bot_id") else state.get("offset")
                    state["bot_id"] = me["id"]
                    channel.topics.clear()  # topics belong to the previous bot's chat
                # Persisted so one-shot CLI sends (notify send/stage/action) use the topics too.
                state["topic_mode"] = channel.setup_topics(me)
                if state["topic_mode"]:
                    log(f"topic mode: {len(channel.topics)} project topics")
                ready = True
            added = channel.refresh_projects()
            if added:
                log(f"following new projects: {', '.join(added)}")
            channel.deliver_pending()
            channel.deliver_questions()
            channel.resend_due()
            channel.run_timers()
            _sweep_if_due(channel.data_root, state, log)
            channel.watch_events()
            channel.check_receipts()
            channel.refresh_panel()
            channel.refresh_widget()
            _atomic_write(state_path(channel.data_root), state)
            updates = channel.client.get_updates(state.get("offset"), poll_seconds)
            for update in updates:
                try:
                    with owner_sinks.quiet(channel.client):
                        channel.handle_update(update)
                except (OwnerChannelError, CollaborationRegistryError, KeyError, ValueError) as error:
                    # Telegram descriptions name the method and reason, never the token.
                    reason = f": {error}" if isinstance(error, TelegramError) else ""
                    log(f"update {update.get('update_id')} failed: {type(error).__name__}{reason}")
                state["offset"] = update["update_id"] + 1
                _atomic_write(state_path(channel.data_root), state)
            state["last_poll_at"] = datetime.now(UTC).isoformat()
            _atomic_write(state_path(channel.data_root), state)
            failures = 0
        except TelegramError as error:
            failures += 1
            log(f"poll failed: {error}")
            sleep(error.retry_after or min(60, 2**failures))
        except (CollaborationRegistryError, OSError, ValueError, KeyError) as error:
            failures += 1
            log(f"tick failed: {type(error).__name__}")
            sleep(min(60, 2**failures))


def _sweep_if_due(data_root, state, log) -> None:
    """End lost jobs and flag stalled ones about once a minute (stall_monitor)."""
    from . import stall_monitor

    now = datetime.now(UTC)
    last = state.get("stall_sweep_at")
    try:
        if last and (now - datetime.fromisoformat(last)).total_seconds() < stall_monitor.SWEEP_EVERY_SECONDS:
            return
    except ValueError:
        pass
    state["stall_sweep_at"] = now.isoformat()
    try:
        result = stall_monitor.sweep(data_root, now=now)
    except (CollaborationRegistryError, OSError, ValueError, KeyError) as error:
        log(f"stall sweep failed: {type(error).__name__}")
        return
    if result["lost"] or result["stalled"]:
        log(f"stall sweep: {len(result['lost'])} lost, {len(result['stalled'])} stalled")


def build_channel(
    data_root: Path | str | None, *, log: Callable[[str], None] = lambda line: None
) -> OwnerChannel:
    """Telegram when bound, plus a one-way copy to every webhook sink."""
    config = load_config(data_root)
    telegram = bool(config.get("owner_id") and config.get("token_file"))
    entries = config.get("sinks") or []
    if not telegram and not entries:
        raise OwnerChannelError("bind Telegram or add a webhook sink first")
    client: Any = TelegramClient(read_token(config["token_file"])) if telegram else owner_sinks.NullClient()
    if entries:
        try:
            sinks = owner_sinks.Sinks(entries, log=log)
        except owner_sinks.SinkError as error:
            raise OwnerChannelError(str(error)) from None
        client = owner_sinks.MirroredClient(client, sinks, interactive=telegram)
    channel = OwnerChannel(client, config, data_root)
    # Topics are created by `serve`; a one-shot send reuses what it recorded.
    state = _read_state(data_root)
    if telegram and state.get("topic_mode") and state.get("topics"):
        channel.topics = {str(k): int(v) for k, v in state["topics"].items()}
        channel.topic_mode = True
    return channel


__all__ = [
    "OwnerChannel",
    "OwnerChannelError",
    "add_sink",
    "bind",
    "remove_sink",
    "test_sink",
    "unbind",
    "TelegramClient",
    "TelegramError",
    "build_channel",
    "channel_status",
    "configure",
    "load_config",
    "read_token",
    "serve",
]
