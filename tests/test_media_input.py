from __future__ import annotations

import base64
import contextlib
import io
import json
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path

import continuity_plane.media_input as media_input
from continuity_plane.media_input import (
    MediaInputError,
    MediaNotDelivered,
    MediaRoute,
    MediaUnavailable,
    _media_duration_seconds,
    build_request,
    choose_route,
    extract_output_text,
    load_routes,
    media_guard_instruction,
    media_kind,
    media_task_requested,
    query_media,
)


class MediaInputTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.audio = self.root / "tone.mp3"
        self.audio.write_bytes(b"synthetic-audio")
        self.video = self.root / "clip.mp4"
        self.video.write_bytes(b"synthetic-video")

    def route(self, *, capabilities=("audio",), execution="server", files_endpoint=None):
        return MediaRoute(
            "route-a",
            "http://127.0.0.1:10102/v1/responses",
            "gpt-6.3-astra",
            frozenset(capabilities),
            files_endpoint,
            execution,
        )

    def test_audio_request_uses_official_inline_input_audio_shape(self):
        body = build_request(self.route(), self.audio, "What is the pitch?")
        part = body["input"][0]["content"][0]
        self.assertEqual(part["type"], "input_audio")
        self.assertTrue(part["audio_url"].startswith("data:audio/mpeg;base64,"))
        self.assertEqual(
            base64.b64decode(part["audio_url"].split(",", 1)[1]),
            self.audio.read_bytes(),
        )
        self.assertEqual(body["input"][0]["content"][1]["type"], "input_text")

    def test_video_request_uses_matching_server_execution_and_file_id(self):
        body = build_request(
            self.route(capabilities=("video",), files_endpoint="http://127.0.0.1/files"),
            self.video,
            "What is visible?",
            file_id="file-test",
        )
        self.assertEqual(body["tools"], [{"type": "video_read", "execution": "server"}])
        reference = body["input"][0]["content"][0]
        self.assertEqual(reference, {
            "type": "input_video_reference",
            "execution": "server",
            "file_id": "file-test",
        })

    def test_video_without_upload_path_is_refused(self):
        with self.assertRaises(MediaUnavailable):
            choose_route("video", [self.route(capabilities=("video",))])

    def test_audio_without_capable_route_is_refused(self):
        with self.assertRaises(MediaUnavailable):
            choose_route("audio", [self.route(capabilities=("video",), files_endpoint="http://x")])

    def test_query_selects_capable_route_and_preserves_response(self):
        calls = []

        def transport(endpoint, body, timeout):
            calls.append((endpoint, body, timeout))
            tokens = 101 if len(calls) == 1 else 200
            return {"status": "completed", "usage": {"input_tokens": tokens}, "output": [{"type": "message", "content": [{"type": "output_text", "text": "440 Hz"}]}]}

        with patch("continuity_plane.media_input._media_duration_seconds", return_value=2):
            route, response = query_media(self.audio, "What is the pitch?", routes=[self.route()], transport=transport)
        self.assertEqual(route.route_id, "route-a")
        self.assertEqual(extract_output_text(response), "440 Hz")
        self.assertEqual(len(calls), 2)

    def test_equal_101_token_usage_fails_closed_and_withholds_text(self):
        calls = []

        def transport(endpoint, body, timeout):
            calls.append(body)
            return {"usage": {"input_tokens": 101}, "output_text": "invented audio description"}

        with patch("continuity_plane.media_input._media_duration_seconds", return_value=2):
            with self.assertRaisesRegex(MediaNotDelivered, "media-not-delivered"):
                query_media(self.audio, "Describe the audio", routes=[self.route()], transport=transport)
        self.assertEqual(len(calls), 2)

    def test_missing_usage_or_input_tokens_fails_closed(self):
        for usage in (None, {}, {"prompt_tokens": 500}):
            with self.subTest(usage=usage):
                calls = []

                def transport(endpoint, body, timeout):
                    calls.append(body)
                    result = {"output_text": "unverified response"}
                    if usage is not None:
                        result["usage"] = usage
                    return result

                with patch("continuity_plane.media_input._media_duration_seconds", return_value=2):
                    with self.assertRaisesRegex(MediaNotDelivered, "comparable input token usage"):
                        query_media(
                            self.audio,
                            "Describe the audio",
                            routes=[self.route()],
                            transport=transport,
                        )
                self.assertEqual(len(calls), 2)

    def test_duration_must_exist_be_positive_and_finite(self):
        for payload in (b'{"format":{}}', b'{"format":{"duration":"0"}}',
                        b'{"format":{"duration":"Infinity"}}'):
            with self.subTest(payload=payload):
                with patch("continuity_plane.media_input.subprocess.check_output", return_value=payload):
                    with self.assertRaisesRegex(MediaNotDelivered, "duration"):
                        _media_duration_seconds(self.audio)

    def test_below_floor_delta_fails_even_with_large_text_prompt(self):
        calls = []
        long_question = "Describe the audio in detail. " * 500

        def transport(endpoint, body, timeout):
            calls.append(body)
            tokens = 1000 if len(calls) == 1 else 1050
            return {"usage": {"input_tokens": tokens}, "output_text": "not delivered"}

        with patch("continuity_plane.media_input._media_duration_seconds", return_value=2):
            with self.assertRaisesRegex(MediaNotDelivered, "below the duration-based"):
                query_media(
                    self.audio, long_question, routes=[self.route()], transport=transport
                )
        self.assertEqual(len(calls), 2)

    def test_cli_hides_response_when_media_delivery_is_unproven(self):
        stdout = io.StringIO()
        stderr = io.StringIO()
        output = self.root / "result.json"
        with patch.object(
            media_input,
            "query_media",
            side_effect=MediaNotDelivered("media-not-delivered: below floor"),
        ), contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            result = media_input._cli([
                "--media", str(self.audio), "--question", "Describe this audio",
                "--output-file", str(output),
            ])
        self.assertEqual(result, 2)
        self.assertEqual(stdout.getvalue(), "")
        self.assertIn("media-not-delivered", stderr.getvalue())
        self.assertNotIn("unverified", stderr.getvalue())
        self.assertNotIn("data:audio/", stderr.getvalue())
        self.assertFalse(output.exists())

    def test_query_validates_media_and_question_before_baseline(self):
        calls = []

        def transport(endpoint, body, timeout):
            calls.append(body)
            return {"usage": {"input_tokens": 200}}

        with self.assertRaisesRegex(MediaInputError, "does not exist"):
            query_media(self.root / "missing.mp3", "valid question", routes=[self.route()], transport=transport)
        with self.assertRaisesRegex(MediaInputError, "question must be non-empty"):
            query_media(self.audio, "  ", routes=[self.route()], transport=transport)
        self.assertEqual(calls, [])

    def test_client_video_route_sends_video_id_without_text_fallback(self):
        calls = []

        def transport(endpoint, body, timeout):
            calls.append(body)
            if len(calls) == 1:
                return {"usage": {"input_tokens": 101}}
            return {"id": "resp-1", "status": "completed", "usage": {"input_tokens": 300}, "output": [{
                "type": "message", "content": [{"type": "output_text", "text": "A bird appears."}]
            }]}

        route = self.route(capabilities=("video",), execution="client")
        with patch("continuity_plane.media_input._media_duration_seconds", return_value=3):
            selected, response = query_media(self.video, "What is visible?", routes=[route], transport=transport)
        self.assertEqual(selected.route_id, "route-a")
        reference = calls[1]["input"][0]["content"][0]
        self.assertEqual(reference["type"], "input_video_reference")
        self.assertEqual(reference["execution"], "client")
        self.assertTrue(reference["video_id"].startswith("local-"))
        self.assertEqual(extract_output_text(response), "A bird appears.")

    def test_video_uses_video_specific_token_floor(self):
        calls = []

        def transport(endpoint, body, timeout):
            calls.append(body)
            tokens = 101 if len(calls) == 1 else 105
            return {"usage": {"input_tokens": tokens}, "output_text": "number 42"}

        route = self.route(capabilities=("video",), execution="client")
        with patch("continuity_plane.media_input._media_duration_seconds", return_value=3):
            _, response = query_media(
                self.video, "Read the number", routes=[route], transport=transport
            )
        self.assertEqual(extract_output_text(response), "number 42")

    def test_route_registry_rejects_credentials(self):
        path = self.root / "routes.json"
        path.write_text(json.dumps({"routes": [{
            "id": "route-a", "endpoint": "http://127.0.0.1:10102/v1/responses",
            "model": "gpt-6.3-astra", "capabilities": ["audio"], "token": "secret"
        }]}))
        with self.assertRaisesRegex(MediaInputError, "credentials"):
            load_routes(path)

    def test_media_task_detection_and_honesty_guard(self):
        self.assertTrue(media_task_requested("Listen to the attached audio"))
        self.assertTrue(media_task_requested("观看视频关键帧"))
        self.assertFalse(media_task_requested("Refactor the JSON parser"))
        guard = media_guard_instruction()
        self.assertIn("Never infer", guard)
        self.assertIn("text-only", guard)

    def test_media_kind_is_extension_based_and_unknown_is_rejected(self):
        self.assertEqual(media_kind(self.audio), "audio")
        self.assertEqual(media_kind(self.video), "video")
        with self.assertRaises(MediaInputError):
            media_kind(self.root / "clip.bin")


if __name__ == "__main__":
    unittest.main()
