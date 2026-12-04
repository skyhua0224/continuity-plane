"""Owner-channel attachments: photos, GIF animations, MP4 videos and explicit refusals."""

import unittest
from unittest import mock

from continuity_plane import owner_channel as oc
from continuity_plane.collaboration_inbox import list_messages

try:
    from tests import test_a38_owner_channel as base
except ImportError:  # run from the tests directory
    import test_a38_owner_channel as base


class OwnerMediaTest(base.OwnerChannelTest):
    def setUp(self):
        super().setUp()
        self.evidence = self.root / "evidence"
        self.evidence.mkdir()
        self.channel.evidence_roots = [self.evidence.resolve()]

    def file(self, name, size=16):
        path = self.evidence / name
        path.write_bytes(b"x" * size)
        return path

    def test_gif_and_mp4_go_out_as_animation_and_video(self):
        files = [self.file("shot.png"), self.file("loop.gif"), self.file("demo.mp4")]
        sent = self.channel.send_evidence("demo", [str(f) for f in files], "终端动画")
        self.assertEqual(sent, 3)
        self.assertEqual([kind for kind, _, _ in self.client.media], ["animation", "video"])
        self.assertIn("动画 2/3", self.client.media[0][2])
        self.assertIn("视频 3/3", self.client.media[1][2])
        self.assertIn("验收截图 1/3", self.client.photos[0][1])
        self.assertEqual(self.channel.last_evidence["rejected"], [])

    def test_each_refusal_names_the_file_and_the_reason(self):
        big = self.file("huge.gif")
        with mock.patch.dict(oc.MEDIA_LIMITS, {"animation": 8}):
            outside = self.root / "outside.png"
            outside.write_bytes(b"png")
            sent = self.channel.send_evidence(
                "demo",
                [str(self.file("ok.png")), str(self.file("notes.txt")), str(self.evidence / "gone.png"),
                 str(outside), str(big), str(self.file("empty.mp4", size=0))],
                "选动画", sender="claude-ui", task_id="card-one",
            )
        self.assertEqual(sent, 1)
        note = self.client.sent[-1][1]
        self.assertIn("5 个附件没有发送", note)
        for name, reason in (("notes.txt", "不支持的格式 .txt"), ("gone.png", "文件不存在"),
                             ("outside.png", "不在允许发送的证据目录里"), ("huge.gif", "16 B，超过动画上限 8 B"),
                             ("empty.mp4", "空文件")):
            self.assertIn(f"{name} — {reason}", note)
        self.assertNotIn(str(self.root), note, "the owner sees file names, not paths")
        inbox = list_messages(self.root, project_id="demo", recipient="claude-ui", limit=5)
        self.assertEqual(len(inbox), 1)
        self.assertIn(str(self.evidence / "notes.txt"), inbox[0]["body"])
        self.assertIn("支持 jpg", inbox[0]["body"])
        self.assertEqual(len(self.channel.last_evidence["rejected"]), 5)

    def test_more_than_the_limit_is_refused_by_name_not_truncated(self):
        files = [str(self.file(f"frame-{i:02}.gif")) for i in range(oc.MAX_ATTACHMENTS + 2)]
        sent = self.channel.send_evidence("demo", files, "15 段动画")
        self.assertEqual(sent, oc.MAX_ATTACHMENTS)
        note = self.client.sent[-1][1]
        self.assertIn("2 个附件没有发送", note)
        self.assertIn(f"frame-{oc.MAX_ATTACHMENTS:02}.gif — 超过每张卡 {oc.MAX_ATTACHMENTS} 个附件的上限", note)

    def test_a_rate_limit_waits_and_the_upload_still_arrives(self):
        calls = []

        def flaky(chat_id, path, caption=""):
            calls.append(path)
            if len(calls) == 1:
                raise oc.TelegramError("Too Many Requests: retry after 3", 3)
            return {"message_id": 77}

        self.client.send_animation = flaky
        with mock.patch.object(oc.time, "sleep") as sleep:
            sent = self.channel.send_evidence("demo", [str(self.file("loop.gif"))], "T")
        self.assertEqual(sent, 1)
        sleep.assert_called_once_with(3)
        self.assertEqual(len(calls), 2)

    def test_a_file_telegram_refuses_is_reported_with_its_reason(self):
        def refuse(chat_id, path, caption=""):
            raise oc.TelegramError("Bad Request: wrong file type")

        self.client.send_video = refuse
        sent = self.channel.send_evidence("demo", [str(self.file("demo.mp4"))], "T")
        self.assertEqual(sent, 0)
        self.assertIn("demo.mp4 — Telegram 拒收", self.client.sent[-1][1])

    def test_a_resumed_card_does_not_report_the_same_refusals_twice(self):
        progress = {}
        files = [str(self.file("ok.png")), str(self.file("notes.txt"))]
        self.channel.send_evidence("demo", files, "T", progress)
        before = len(self.client.sent)
        self.channel.send_evidence("demo", files, "T", progress)
        self.assertEqual(len(self.client.sent), before)

    def test_the_client_uses_the_matching_bot_api_method(self):
        client = oc.TelegramClient("123:abc")
        seen = []
        client._exchange = lambda method, body, headers, timeout: seen.append((method, body, timeout)) or {}
        path = self.file("demo.mp4")
        client.send_video(1, str(path), "c")
        client.send_animation(1, str(self.file("loop.gif")), "c")
        client.send_photo(1, str(self.file("shot.png")), "c")
        self.assertEqual([m for m, _, _ in seen], ["sendVideo", "sendAnimation", "sendPhoto"])
        self.assertIn(b'name="video"', seen[0][1])
        self.assertIn(b'name="supports_streaming"', seen[0][1])
        self.assertIn(b'name="animation"', seen[1][1])
        self.assertEqual(seen[0][2], 300)


# Reuse the a38 fixtures, not its tests.
for _name in dir(base.OwnerChannelTest):
    if _name.startswith("test_") and _name not in OwnerMediaTest.__dict__:
        setattr(OwnerMediaTest, _name, None)


if __name__ == "__main__":
    unittest.main()
