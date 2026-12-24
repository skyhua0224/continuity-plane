"""Owner-channel attachments: photos, GIF animations, MP4 videos and explicit refusals."""

import contextlib
import io
import json
import unittest
import zipfile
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

    def zip(self, name, *entries):
        path = self.evidence / name
        with zipfile.ZipFile(path, "w") as archive:
            for entry in entries or ("封面/a.txt",):
                archive.writestr(entry, "x")
        return path

    def test_files_go_out_as_documents_after_the_images(self):
        sent = self.channel.send_evidence(
            "demo", [str(self.file("shot.png"))], "交付",
            files=[str(self.zip("第一批 成品.zip")), str(self.file("shot.png"))],
        )
        self.assertEqual(sent, 3)
        self.assertEqual([kind for kind, _, _ in self.client.media], ["document", "document"])
        self.assertTrue(self.client.media[0][1].endswith("第一批 成品.zip"))
        self.assertIn("文件 2/3", self.client.media[0][2])
        self.assertEqual(len(self.client.photos), 1)

    def test_files_follow_the_same_limits_and_never_carry_credentials(self):
        outside = self.root / "outside.zip"
        outside.write_bytes(b"x")
        big = self.zip("big.zip", *(f"{i}.txt" for i in range(40)))
        files = [self.file("run.sh"), self.file("broken.zip"), outside, big, self.evidence / "gone.zip",
                 self.zip("a.zip", "x/.env"), self.zip("b.zip", "keys/ID_RSA"), self.zip("c.zip", "tls\\site.pem"),
                 self.file("server.key"), self.zip("ok.zip", ".env.example", "environment.txt")]
        with mock.patch.dict(oc.MEDIA_LIMITS, {"document": 1000}):
            sent = self.channel.send_evidence("demo", None, "T", files=[str(f) for f in files])
        self.assertEqual(sent, 1)
        self.assertTrue(self.client.media[0][1].endswith("ok.zip"))
        note = self.client.sent[-1][1]
        for name, reason in (("run.sh", "不支持的格式 .sh"), ("broken.zip", "按 zip 打不开"), ("outside.zip", "不在允许发送的证据目录里"),
                             ("big.zip", "超过文件上限 1000 B"), ("gone.zip", "文件不存在"), ("a.zip", "zip 里有疑似凭据文件 .env"),
                             ("b.zip", "zip 里有疑似凭据文件 ID_RSA"), ("c.zip", "zip 里有疑似凭据文件"), ("server.key", "疑似凭据文件")):
            self.assertRegex(note, rf"(?m)^· {name} — .*{reason}")

    def test_disguised_credentials_and_fake_documents_are_refused(self):
        refused = [self.zip(f"{i}.zip", name) for i, name in enumerate(
            ("x/.env ", "x/id_rsa.", "x/server.pem. .", "x/.env\t", "x./.netrc", "x\\ID_RSA. "))]
        refused += [self.file("fake.docx"), self.file("fake.pdf"), self.zip("plain.xlsx", "a.txt"),
                    self.zip("leak.pptx", "[Content_Types].xml", "ppt/embeddings/site.key")]
        real = self.evidence / "real.pdf"
        real.write_bytes(b"%PDF-1.7 x")
        good = [self.zip("real.docx", "[Content_Types].xml", "word/document.xml"), real, self.zip("dots.zip", "notes...", "a.b. c/readme.txt")]
        for path in refused:
            with self.subTest(path.name):
                self.assertEqual(self.channel.send_evidence("demo", None, "T", files=[str(path)]), 0)
        self.assertEqual(self.client.media, [])
        self.assertEqual(self.channel.send_evidence("demo", None, "T", files=[str(p) for p in good]), 3)

    def test_images_and_files_share_one_limit(self):
        images = [str(self.file(f"{i:02}.png")) for i in range(oc.MAX_ATTACHMENTS)]
        self.assertEqual(self.channel.send_evidence("demo", images, "T", files=[str(self.zip("late.zip"))]), oc.MAX_ATTACHMENTS)
        self.assertIn("late.zip — 超过每张卡", self.client.sent[-1][1])

    def test_a_document_keeps_its_name_and_a_quote_cannot_break_the_header(self):
        client = oc.TelegramClient("123:abc")
        client.thread_id = 7
        seen = []
        client._exchange = lambda method, body, headers, timeout: seen.append((method, body, timeout)) or {}
        client.send_document(1, str(self.zip("成品 v2.zip")), "c")
        client.send_document(1, str(self.zip('a"; x="\r\nY: 1.zip')), "c")
        self.assertEqual((seen[0][0], seen[0][2]), ("sendDocument", 300))
        self.assertIn('name="document"; filename="成品 v2.zip"\r\n'.encode(), seen[0][1])
        self.assertIn(b'name="message_thread_id"\r\n\r\n7', seen[0][1])
        self.assertIn(b'filename="a%22; x=%22%0D%0AY: 1.zip"\r\n', seen[1][1])

    def test_the_stage_command_sends_files_and_reports_them(self):
        from continuity_plane import cli

        out = io.StringIO()
        with mock.patch.object(oc, "build_channel", return_value=self.channel), \
             mock.patch.object(self.channel, "resolve_username", create=True), contextlib.redirect_stdout(out):
            code = cli.main(["notify", "stage", "--title", "T", "--summary", "S", "--project", "demo",
                             "--file", str(self.zip("a.zip")), "--file", str(self.file("run.sh"))])
        self.assertEqual(code or 0, 0)
        value = json.loads(out.getvalue())
        self.assertEqual(value["attachments"]["sent"], 1)
        self.assertEqual(len(value["attachments"]["rejected"]), 1)


# Reuse the a38 fixtures, not its tests.
for _name in dir(base.OwnerChannelTest):
    if _name.startswith("test_") and _name not in OwnerMediaTest.__dict__:
        setattr(OwnerMediaTest, _name, None)


if __name__ == "__main__":
    unittest.main()
