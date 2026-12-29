"""Exercise the Persona Messages interface over a private socket without accessing Feishu."""
import http.client
import json
import os
import socket
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(__file__)), "src"))

from larkx_persona.connector import Connector
from larkx_persona.fixture import FixtureBackend, ME, _message
from larkx_persona.messaging import PREFIX, start
from larkx_persona.store import Store


@unittest.skipUnless(hasattr(socket, "AF_UNIX"), "Unix socket")
class MessagingTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, "api")
        backend = self.backend = FixtureBackend()
        backend.outbound_chat = lambda chat: {"scope": "owner_dm" if chat == "c_dm" else "group"}
        c = self.c = Connector(backend, Store(os.path.join(self.tmp.name, "db")), Mock())
        self.addCleanup(c.close)
        c.messaging = True
        c._begin({"id": ME, "name": "Test"})
        server = start(SimpleNamespace(connector=c), self.path)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

    def api(self, path, body=None, status=200, role="full"):
        res = self.request(path, body, role)
        self.assertEqual(res.status, status, path)
        return json.loads(res.body)

    def request(self, path, body=None, role="full"):
        conn = http.client.HTTPConnection("local")
        conn.sock = socket.socket(socket.AF_UNIX)
        conn.sock.connect(self.path)
        with conn.sock:
            data = json.dumps(body).encode() if isinstance(body, dict) else body
            conn.request("POST" if data else "GET", PREFIX + path, data,
                         {"X-Persona-Role": role, "X-Persona-Device": "test"})
            res = conn.getresponse()
            res.body = res.read()
            return res

    def test_messages(self):
        self.assertTrue(self.api("status")["signed_in"])
        self.assertEqual(self.api("me")["user_id"], ME)
        self.assertTrue(self.api("conversations?limit=1")["next_cursor"])
        self.assertIn("OK", self.api("emojis")["emojis"])
        self.assertIn("OK", self.api("reactions/quick")["keys"])
        page = self.api("conversations/c_dm/messages?limit=2")
        self.assertEqual([m["id"] for m in page["messages"]], ["m3", "m4"])
        self.assertEqual(page["messages"][0]["parts"][-1]["media"], "messages/m3/media/0")
        older = self.api("conversations/c_dm/messages?before=" + page["older_cursor"])
        self.assertFalse(older["has_older"])
        self.assertEqual([m["id"] for m in older["messages"]], ["m1", "m2"])
        self.assertTrue(self.api("messages/m2")["message"]["mine"])
        self.api("messages/m2/media/0", status=404)
        self.api("conversations/c_dm/messages?account=other", status=409)
        self.c._signed_in = False
        self.api("conversations", status=401)

    def test_inbound_file_voice_and_video_parts_and_media(self):
        payloads = {
            "file_key": ("application/octet-stream", b"%PDF-1.7 synthetic"),
            "voice_key": ("application/octet-stream", b"OggS synthetic"),
            "video_key": ("application/octet-stream", b"\x00\x00\x00\x18ftypmp42 synthetic"),
            "cover_key": ("image/png", b"\x89PNG\r\n\x1a\n\x00\x00"),
        }
        self.backend.download = lambda msg_id, chat, key, most: payloads[key]
        self.c.on_message(_message("m_file", "c_dm", "dm", 5, "u_a", "[文件]", msg_type="FILE", media=[
            {"kind": "file", "key": "file_key", "name": "report.pdf", "size": 2048, "mime": "application/pdf"}]))
        self.c.on_message(_message("m_voice", "c_dm", "dm", 6, "u_a", "[语音]", msg_type="AUDIO", media=[
            {"kind": "voice", "key": "voice_key", "size": 512, "duration_ms": 3200}]))
        self.c.on_message(_message("m_video", "c_dm", "dm", 7, "u_a", "[视频]", msg_type="MEDIA", media=[
            {"kind": "video", "key": "video_key", "name": "clip.mp4", "size": 4096, "mime": "video/mp4",
             "duration_ms": 12000, "cover": "cover_key", "cover_width": 640, "cover_height": 360}]))
        file_message = self.api("messages/m_file")["message"]
        self.assertEqual(file_message["parts"][-1], {
            "kind": "file", "name": "report.pdf", "media": "messages/m_file/media/0", "size": 2048, "ext": "pdf"})
        voice_message = self.api("messages/m_voice")["message"]
        self.assertEqual(voice_message["parts"][-1], {
            "kind": "audio", "media": "messages/m_voice/media/0", "duration_ms": 3200})
        video_message = self.api("messages/m_video")["message"]
        self.assertEqual(video_message["parts"][-1], {
            "kind": "video", "media": "messages/m_video/media/0", "duration_ms": 12000,
            "poster": {"media": "messages/m_video/media/0?cover=1", "width": 640, "height": 360}})
        res = self.request("messages/m_file/media/0")
        self.assertEqual((res.status, res.getheader("Content-Type"), res.body),
                         (200, "application/pdf", b"%PDF-1.7 synthetic"))
        res = self.request("messages/m_voice/media/0")
        self.assertEqual((res.status, res.getheader("Content-Type"), res.body),
                         (200, "audio/ogg", b"OggS synthetic"))
        res = self.request("messages/m_video/media/0")
        self.assertEqual((res.status, res.getheader("Content-Type"), res.body),
                         (200, "video/mp4", b"\x00\x00\x00\x18ftypmp42 synthetic"))
        res = self.request("messages/m_video/media/0?cover=1")
        self.assertEqual((res.status, res.getheader("Content-Type")),
                         (200, "image/png"))
        for query in ("cover=0", "cover=yes"):
            res = self.request("messages/m_video/media/0?" + query)
            self.assertEqual((res.status, res.getheader("Content-Type"), res.body),
                             (200, "video/mp4", b"\x00\x00\x00\x18ftypmp42 synthetic"))
        self.api("messages/m_file/media/0?cover=1", status=404)
        self.api("messages/m_file/media/1", status=404)

    def test_media_content_types_prefer_specific_hints_and_sanitize_headers(self):
        docx = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
        payloads = {
            "docx_key": ("application/octet-stream", b"PK\x03\x04 synthetic docx"),
            "m4a_key": ("application/octet-stream", b"\x00\x00\x00\x18ftypM4A  synthetic"),
            "unsafe_key": ("text/html\r\nX-Evil: 1", b"unknown bytes"),
        }
        self.backend.download = lambda msg_id, chat, key, most: payloads[key]
        self.c.on_message(_message("m_docx", "c_dm", "dm", 5, "u_a", "[文件]", msg_type="FILE", media=[
            {"kind": "file", "key": "docx_key", "name": "a.docx", "mime": docx}]))
        self.c.on_message(_message("m_m4a", "c_dm", "dm", 6, "u_a", "[语音]", msg_type="AUDIO", media=[
            {"kind": "voice", "key": "m4a_key", "name": "a.m4a", "mime": "audio/mp4"}]))
        self.c.on_message(_message("m_unsafe", "c_dm", "dm", 7, "u_a", "[文件]", msg_type="FILE", media=[
            {"kind": "file", "key": "unsafe_key", "name": "a.bin"}]))
        res = self.request("messages/m_docx/media/0")
        self.assertEqual((res.status, res.getheader("Content-Type"), res.body),
                         (200, docx, b"PK\x03\x04 synthetic docx"))
        res = self.request("messages/m_m4a/media/0")
        self.assertEqual((res.status, res.getheader("Content-Type"), res.body),
                         (200, "audio/mp4", b"\x00\x00\x00\x18ftypM4A  synthetic"))
        res = self.request("messages/m_unsafe/media/0")
        self.assertEqual((res.status, res.getheader("Content-Type"), res.body),
                         (200, "application/octet-stream", b"unknown bytes"))

    def test_writes(self):
        route = "conversations/c_dm/messages"
        args = {"client_id": "test-id", "text": "reply", "reply_to": "m1"}
        self.api(route, args, 403, "read_only")
        self.api(route, dict(args, expect_user="other"), 409)
        self.api(route, dict(args, reply_to="missing"), 400)
        self.assertFalse(self.backend.sent)
        self.assertEqual(self.api(route, args), self.api(route, args))
        self.api(route, dict(args, text="changed"), 409)
        self.assertEqual(self.backend.sent, [("c_dm", "reply", "m1")])
        upload = "conversations/c_dm/attachments?kind=file&client_id=attach&name="
        self.api(upload + "../no", b"bytes", 400)
        self.api(upload + "test.txt", b"bytes")
        self.api(upload + "test.txt", b"bytes")
        self.assertEqual(len(self.backend.sent), 2)
        self.backend.owner_reacted["m1"] = ["OK"]
        self.api("messages/m1/reactions", {"key": "OK"})
        self.backend.owner_reacted["m1"] = []
        self.api("messages/m1/reactions", {"key": "OK", "remove": True})
        self.assertEqual(self.backend.reactions, [("+", "m1", "OK"), ("-", "m1", "OK")])
        self.backend.send = Mock(return_value=None)
        for _ in range(2):
            self.api(route, dict(args, client_id="unknown"), 502 if not self.backend.send.called else 409)
        self.backend.send.assert_called_once()
