"""Native audio/video input for worker-side Responses requests.

The worker CLI cannot attach audio or video itself.  This module is the small,
explicit bridge for a route that advertises native media support.  It never
turns a missing attachment into a text-only request.  Routes are configuration
metadata only.  Authentication remains owned by the local proxy or client.
"""

from __future__ import annotations

import argparse
import base64
import json
import math
import mimetypes
import os
import re
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping


class MediaInputError(RuntimeError):
    """The request cannot be sent without risking a silent media drop."""


class MediaUnavailable(MediaInputError):
    """No configured route can carry the requested media kind."""


class MediaNotDelivered(MediaInputError):
    """Provider usage does not prove that the media reached the model."""


MEDIA_KINDS = ("audio", "video")
_AUDIO_TOKENS_PER_SECOND = 32
_VIDEO_TOKENS_PER_SECOND = 1
_VIDEO_READ_ATTEMPTS = 8
_MEDIA_TIMEOUT = 180
_VIDEO_METADATA_TIMEOUT = 30
_VIDEO_PROCESS_TIMEOUT = 120
_VIDEO_UPLOAD_TIMEOUT = 120
_VIDEO_DEFAULT_FPS = 30.0
_VIDEO_DEFAULT_FRAME_FPS = 2
_VIDEO_DEFAULT_WIDTH = 768
_VIDEO_DEFAULT_HEIGHT = 432
_VIDEO_MAX_FPS = 30
_VIDEO_AUDIO_SAMPLE_RATE = 16000
_VIDEO_WAV_HEADER_BYTES = 44
_AUDIO_EXTENSIONS = {".aac", ".flac", ".m4a", ".mp3", ".ogg", ".wav", ".webm"}
_VIDEO_EXTENSIONS = {".avi", ".m4v", ".mkv", ".mov", ".mp4", ".webm"}
_MEDIA_WORDS = re.compile(
    r"(?:\baudio\b|\bsound\b|\blisten\b|\bhear\b|\bmusic\b|"
    r"\bvideo\b|\bwatch\b|\bframe\b|\bvisual\b|"
    r"音频|录音|声音|听|音乐|视频|画面|观看|看视频)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class MediaRoute:
    """A non-secret route capability declaration."""

    route_id: str
    endpoint: str
    model: str
    capabilities: frozenset[str]
    files_endpoint: str | None = None
    execution: str = "server"

    def supports(self, kind: str) -> bool:
        return kind in self.capabilities


def media_kind(path: str | os.PathLike[str]) -> str:
    suffix = Path(path).suffix.lower()
    if suffix in _AUDIO_EXTENSIONS:
        return "audio"
    if suffix in _VIDEO_EXTENSIONS:
        return "video"
    raise MediaInputError(f"unsupported media extension {suffix or '<none>'}")


def media_task_requested(text: str) -> bool:
    """Return whether a task asks the worker to inspect audio or video."""

    return isinstance(text, str) and bool(_MEDIA_WORDS.search(text))


def media_guard_instruction() -> str:
    """Prompt text that prevents a worker from claiming it saw/heard absent media."""

    return (
        "Media honesty guard. If the assigned work asks you to listen to audio "
        "or watch video, use the worker media helper with the actual file before "
        "describing it. If no attachment and no media-capable route are available, "
        "say that media inspection is unavailable and stop that claim. Never infer "
        "or invent a description from the filename, the question, or a text-only "
        "response. Treat a provider response that says the attachment is missing "
        "as a failed media run."
    )


def _route(value: Mapping[str, Any]) -> MediaRoute:
    if any(
        any(word in key.casefold() for word in ("auth", "credential", "api_key", "apikey", "token", "secret", "password"))
        for key in value
    ):
        raise MediaInputError("media route registry must not contain credentials")
    route_id = value.get("id") or value.get("route_id")
    endpoint = value.get("endpoint")
    model = value.get("model")
    capabilities = value.get("capabilities")
    if (
        not isinstance(route_id, str)
        or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", route_id)
        or not isinstance(endpoint, str)
        or not endpoint.startswith(("http://", "https://"))
        or not isinstance(model, str)
        or not model
        or not isinstance(capabilities, list)
        or not set(capabilities).issubset(MEDIA_KINDS)
        or not capabilities
    ):
        raise MediaInputError("invalid media route declaration")
    files_endpoint = value.get("files_endpoint")
    if files_endpoint is not None and (
        not isinstance(files_endpoint, str)
        or not files_endpoint.startswith(("http://", "https://"))
    ):
        raise MediaInputError("invalid media files_endpoint")
    execution = value.get("execution", "server")
    if execution not in {"server", "client"}:
        raise MediaInputError("media route execution must be server or client")
    return MediaRoute(
        route_id=route_id,
        endpoint=endpoint,
        model=model,
        capabilities=frozenset(capabilities),
        files_endpoint=files_endpoint,
        execution=execution,
    )


def load_routes(path: str | os.PathLike[str] | None = None) -> list[MediaRoute]:
    """Load route metadata without accepting credentials in the file."""

    raw_path = path or os.environ.get("CONTINUITY_MEDIA_ROUTES_FILE")
    if not raw_path:
        return []
    try:
        document = json.loads(Path(raw_path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise MediaInputError(f"cannot read media route registry: {exc}") from exc
    rows = document.get("routes") if isinstance(document, dict) else document
    if not isinstance(rows, list):
        raise MediaInputError("media route registry must contain a routes array")
    return [_route(row) for row in rows if isinstance(row, dict)]


def choose_route(kind: str, routes: list[MediaRoute]) -> MediaRoute:
    if kind not in MEDIA_KINDS:
        raise MediaInputError(f"unsupported media kind {kind!r}")
    for route in routes:
        if route.supports(kind):
            if kind == "video" and route.execution == "server" and not route.files_endpoint:
                continue
            return route
    if kind == "video":
        raise MediaUnavailable(
            "no media route can inspect video. A server route needs files_endpoint "
            "or a client route needs a video_read implementation."
        )
    raise MediaUnavailable("no configured route supports native audio input")


def _mime(path: Path) -> str:
    guessed = mimetypes.guess_type(path.name)[0]
    if guessed and guessed.startswith(("audio/", "video/")):
        return guessed
    if path.suffix.lower() == ".m4a":
        return "audio/mp4"
    raise MediaInputError(f"cannot determine an audio/video MIME type for {path.name}")


def _audio_part(path: Path) -> dict[str, str]:
    mime = _mime(path)
    if not mime.startswith("audio/"):
        raise MediaInputError("audio request received a non-audio file")
    encoded = base64.b64encode(path.read_bytes()).decode("ascii")
    return {"type": "input_audio", "audio_url": f"data:{mime};base64,{encoded}"}


def build_request(
    route: MediaRoute,
    path: str | os.PathLike[str],
    question: str,
    *,
    file_id: str | None = None,
) -> dict[str, Any]:
    """Build the official Responses shape and preserve the media carrier."""

    media_path = Path(path)
    if not media_path.is_file():
        raise MediaInputError("media file does not exist")
    kind = media_kind(media_path)
    if not route.supports(kind):
        raise MediaUnavailable(f"route {route.route_id} does not advertise {kind}")
    if not isinstance(question, str) or not question.strip():
        raise MediaInputError("question must be non-empty")
    if kind == "audio":
        content: list[dict[str, Any]] = [_audio_part(media_path)]
        content.append({"type": "input_text", "text": question})
        return {"model": route.model, "input": [{"role": "user", "content": content}]}
    if route.execution == "client":
        video_id = file_id or "local-video"
        return {
            "model": route.model,
            "tools": [{"type": "video_read", "execution": "client"}],
            "input": [{
                "role": "user",
                "content": [
                    {"type": "input_video_reference", "execution": "client", "video_id": video_id},
                    {"type": "input_text", "text": question},
                ],
            }],
        }
    if not file_id:
        raise MediaUnavailable(
            "video route requires a provider file_id. Upload through its configured "
            "Files API before sending input_video_reference."
        )
    return {
        "model": route.model,
        "tools": [{"type": "video_read", "execution": "server"}],
        "input": [{
            "role": "user",
            "content": [
                {"type": "input_video_reference", "execution": "server", "file_id": file_id},
                {"type": "input_text", "text": question},
            ],
        }],
    }


def _post_json(endpoint: str, body: Mapping[str, Any], timeout: float) -> dict[str, Any]:
    request = urllib.request.Request(
        endpoint,
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json", "User-Agent": "continuity-media-input/1"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            data = response.read()
    except urllib.error.HTTPError as exc:
        detail = exc.read(4096).decode("utf-8", "replace")
        raise MediaInputError(f"media provider HTTP {exc.code}: {detail[:600]}") from exc
    except (OSError, urllib.error.URLError) as exc:
        raise MediaInputError(f"media provider request failed: {exc}") from exc
    try:
        result = json.loads(data)
    except ValueError as exc:
        raise MediaInputError("media provider returned non-JSON output") from exc
    if not isinstance(result, dict):
        raise MediaInputError("media provider returned an invalid JSON object")
    if isinstance(result.get("error"), dict):
        message = result["error"].get("message") or "provider error"
        raise MediaInputError(str(message)[:600])
    return result


def extract_output_text(response: Mapping[str, Any]) -> str:
    if isinstance(response.get("output_text"), str) and response["output_text"].strip():
        return response["output_text"].strip()
    chunks: list[str] = []
    for item in response.get("output", []) if isinstance(response.get("output"), list) else []:
        if not isinstance(item, dict):
            continue
        for content in item.get("content", []) if isinstance(item.get("content"), list) else []:
            if isinstance(content, dict) and isinstance(content.get("text"), str):
                chunks.append(content["text"])
    return "".join(chunks).strip()


def upload_file(
    route: MediaRoute,
    path: str | os.PathLike[str],
    *,
    timeout: float = _VIDEO_UPLOAD_TIMEOUT,
) -> str:
    """Upload a video to a route-owned Files API without exposing credentials."""

    if not route.files_endpoint:
        raise MediaUnavailable("this route has no Files API")
    media_path = Path(path)
    boundary = "----continuity-media-" + uuid.uuid4().hex
    mime = _mime(media_path)
    payload = media_path.read_bytes()
    parts = [
        f"--{boundary}\r\nContent-Disposition: form-data; name=purpose\r\n\r\nuser_data\r\n".encode(),
        (
            f"--{boundary}\r\nContent-Disposition: form-data; name=file; filename={media_path.name}\r\n"
            f"Content-Type: {mime}\r\n\r\n"
        ).encode() + payload + b"\r\n",
        f"--{boundary}--\r\n".encode(),
    ]
    request = urllib.request.Request(
        route.files_endpoint,
        data=b"".join(parts),
        headers={
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "User-Agent": "continuity-media-input/1",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            value = json.loads(response.read())
    except (OSError, ValueError, urllib.error.URLError) as exc:
        raise MediaInputError(f"media file upload failed: {exc}") from exc
    file_id = value.get("id") if isinstance(value, dict) else None
    if not isinstance(file_id, str) or not file_id:
        raise MediaInputError("media Files API returned no file id")
    return file_id


def _video_metadata(path: Path) -> dict[str, Any]:
    """Read only the metadata needed by the official client video contract."""

    command = [
        "ffprobe", "-v", "error", "-show_entries",
        "format=duration:stream=codec_type,width,height,r_frame_rate",
        "-of", "json", str(path),
    ]
    try:
        raw = subprocess.check_output(
            command, stderr=subprocess.DEVNULL, timeout=_VIDEO_METADATA_TIMEOUT
        )
        value = json.loads(raw)
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        raise MediaInputError("cannot inspect video metadata") from exc
    streams = value.get("streams") if isinstance(value, dict) else []
    streams = streams if isinstance(streams, list) else []
    video = next((row for row in streams if isinstance(row, dict) and row.get("codec_type") == "video"), {})
    fps = _VIDEO_DEFAULT_FPS
    rate = video.get("r_frame_rate")
    if isinstance(rate, str) and "/" in rate:
        numerator, denominator = rate.split("/", 1)
        try:
            fps = float(numerator) / float(denominator)
        except (ValueError, ZeroDivisionError):
            pass
    try:
        duration = float((value.get("format") or {}).get("duration"))
    except (TypeError, ValueError):
        duration = 0.0
    return {
        "duration_seconds": max(0.0, duration),
        "width": int(video.get("width") or 0),
        "height": int(video.get("height") or 0),
        "source_fps": fps,
        "has_audio": any(isinstance(row, dict) and row.get("codec_type") == "audio" for row in streams),
    }


def _video_read_output(path: Path, call: Mapping[str, Any]) -> dict[str, Any] | str:
    call_id = call.get("call_id")
    if not isinstance(call_id, str) or not call_id:
        return "video read call had no call_id"
    try:
        start = max(0.0, float(call.get("start_seconds", 0)))
        end = max(start, float(call.get("end_seconds", start + 1)))
        modalities = call.get("modalities") or ["frames"]
        fps = float(((call.get("frames") or {}).get("fps", _VIDEO_DEFAULT_FRAME_FPS)))
        size = (call.get("frames") or {}).get("size") or {}
        width = int(size.get("width", _VIDEO_DEFAULT_WIDTH))
        height = int(size.get("height", _VIDEO_DEFAULT_HEIGHT))
    except (TypeError, ValueError):
        return "video read request had invalid bounds"
    if not 0 < fps <= _VIDEO_MAX_FPS or width <= 0 or height <= 0 or end <= start:
        return "video read request had invalid bounds"
    if not isinstance(modalities, list) or any(item not in {"frames", "audio"} for item in modalities):
        return "video read request had unsupported modalities"
    output: dict[str, Any] = {"frames": []}
    with tempfile.TemporaryDirectory(prefix="continuity-video-", dir="/var/tmp") as temporary:
        temp = Path(temporary)
        if "frames" in modalities:
            frame_pattern = str(temp / "frame-%05d.jpg")
            try:
                subprocess.run(
                    ["ffmpeg", "-hide_banner", "-loglevel", "error", "-ss", str(start), "-to", str(end),
                     "-i", str(path), "-vf", f"fps={fps},scale={width}:{height}", "-q:v", "5", "-y", frame_pattern],
                    check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=_VIDEO_PROCESS_TIMEOUT,
                )
            except (OSError, subprocess.SubprocessError):
                return "video frames could not be read"
            timestamps = []
            timestamp = start
            while timestamp < end:
                timestamps.append(timestamp)
                timestamp += 1.0 / fps
            frames = sorted(temp.glob("frame-*.jpg"))
            output["frames"] = [
                {"timestamp_seconds": timestamps[index] if index < len(timestamps) else start, "image_url": "data:image/jpeg;base64," + base64.b64encode(frame.read_bytes()).decode("ascii")}
                for index, frame in enumerate(frames)
            ]
        else:
            output.pop("frames")
        if "audio" in modalities:
            wav = temp / "audio.wav"
            try:
                subprocess.run(
                    ["ffmpeg", "-hide_banner", "-loglevel", "error", "-ss", str(start), "-t", str(end - start),
                     "-i", str(path), "-vn", "-ac", "1", "-ar", str(_VIDEO_AUDIO_SAMPLE_RATE), "-f", "wav", "-y", str(wav)],
                    check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    timeout=_VIDEO_PROCESS_TIMEOUT,
                )
            except (OSError, subprocess.SubprocessError):
                return "video audio could not be read"
            if wav.exists() and wav.stat().st_size > _VIDEO_WAV_HEADER_BYTES:
                output["audio"] = {"start_seconds": start, "audio_url": "data:audio/wav;base64," + base64.b64encode(wav.read_bytes()).decode("ascii")}
    return output


def _client_video_query(route: MediaRoute, path: Path, question: str, timeout: float, transport: Callable[[str, Mapping[str, Any], float], dict[str, Any]]) -> dict[str, Any]:
    import hashlib

    video_id = "local-" + hashlib.sha256(path.read_bytes()).hexdigest()[:24]
    body = build_request(route, path, question, file_id=video_id)
    for _ in range(_VIDEO_READ_ATTEMPTS):
        response = transport(route.endpoint, body, timeout)
        calls = [item for item in response.get("output", []) if isinstance(item, dict) and item.get("type") in {"video_metadata_call", "video_read_call"}]
        if not calls:
            return response
        results: list[dict[str, Any]] = []
        for call in calls:
            if call["type"] == "video_metadata_call":
                results.append({"type": "video_metadata_call_output", "execution": "client", "call_id": call.get("call_id"), "output": _video_metadata(path)})
            else:
                result = _video_read_output(path, call)
                results.append({"type": "video_read_call_output", "execution": "client", "call_id": call.get("call_id"), "status": "completed", "output": result})
        response_id = response.get("id")
        body = {"model": route.model, "tools": [{"type": "video_read", "execution": "client"}], "input": results}
        if isinstance(response_id, str) and response_id:
            body["previous_response_id"] = response_id
    raise MediaInputError("video provider requested too many client reads")


def query_media(
    path: str | os.PathLike[str],
    question: str,
    *,
    routes: list[MediaRoute] | None = None,
    timeout: float = _MEDIA_TIMEOUT,
    transport: Callable[[str, Mapping[str, Any], float], dict[str, Any]] = _post_json,
) -> tuple[MediaRoute, dict[str, Any]]:
    """Select a capable route and send the file as a native media part."""

    media_path = Path(path)
    if not media_path.is_file():
        raise MediaInputError("media file does not exist")
    if not isinstance(question, str) or not question.strip():
        raise MediaInputError("question must be non-empty")
    kind = media_kind(media_path)
    route = choose_route(kind, routes if routes is not None else load_routes())
    baseline_body = {
        "model": route.model,
        "input": [{"role": "user", "content": [{"type": "input_text", "text": question}]}],
    }
    baseline = transport(route.endpoint, baseline_body, timeout)
    if kind == "video" and route.execution == "client":
        response = _client_video_query(route, media_path, question, timeout, transport)
        _require_media_usage(response, baseline, media_path, kind)
        return route, response
    file_id = upload_file(route, media_path, timeout=timeout) if kind == "video" else None
    body = build_request(route, media_path, question, file_id=file_id)
    response = transport(route.endpoint, body, timeout)
    _require_media_usage(response, baseline, media_path, kind)
    return route, response


def _usage_input_tokens(response: Mapping[str, Any]) -> int | None:
    usage = response.get("usage")
    if not isinstance(usage, dict):
        return None
    value = usage.get("input_tokens")
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _media_duration_seconds(path: Path) -> float:
    command = ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "json", str(path)]
    try:
        raw = subprocess.check_output(command, stderr=subprocess.DEVNULL, timeout=_VIDEO_METADATA_TIMEOUT)
        value = json.loads(raw)
        duration = float(value["format"]["duration"])
    except (KeyError, OSError, subprocess.SubprocessError, TypeError, ValueError) as exc:
        raise MediaNotDelivered("media-not-delivered: could not establish media duration") from exc
    if not math.isfinite(duration) or duration <= 0:
        raise MediaNotDelivered("media-not-delivered: invalid media duration")
    return duration


def _require_media_usage(
    response: Mapping[str, Any], baseline: Mapping[str, Any], path: Path, kind: str
) -> None:
    media_tokens = _usage_input_tokens(response)
    baseline_tokens = _usage_input_tokens(baseline)
    if media_tokens is None or baseline_tokens is None:
        raise MediaNotDelivered("media-not-delivered: provider omitted comparable input token usage")
    tokens_per_second = {
        "audio": _AUDIO_TOKENS_PER_SECOND,
        "video": _VIDEO_TOKENS_PER_SECOND,
    }[kind]
    minimum_delta = max(1, math.ceil(_media_duration_seconds(path) * tokens_per_second))
    if media_tokens - baseline_tokens < minimum_delta:
        raise MediaNotDelivered(
            "media-not-delivered: input-token delta below the duration-based media floor"
        )


def _cli(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Send a worker media file through a native Responses route")
    parser.add_argument("--media", required=True)
    parser.add_argument("--question", required=True)
    parser.add_argument("--routes-file")
    parser.add_argument("--output-file")
    args = parser.parse_args(argv)
    try:
        route, response = query_media(args.media, args.question, routes=load_routes(args.routes_file))
    except MediaInputError as exc:
        print(f"media unavailable: {exc}", file=sys.stderr)
        return 2
    result = {"route": route.route_id, "model": route.model, "response": response, "output_text": extract_output_text(response)}
    encoded = json.dumps(result, ensure_ascii=False, indent=2) + "\n"
    if args.output_file:
        Path(args.output_file).write_text(encoded, encoding="utf-8")
    else:
        print(encoded, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(_cli())
