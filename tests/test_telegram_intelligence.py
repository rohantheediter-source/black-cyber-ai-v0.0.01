"""tests/test_telegram_intelligence.py — End-to-end verification suite for
Black Cyber AI's independent 24/7 Telegram Intelligence Monitor.

Tests cover:
- Windows DPAPI credential & session encryption, path sanitization, secret redaction
- URL/entity/attachment extraction and provider classification
- Append-only TXT storage without sender info, duplicate prevention, pre-existing preservation
- Async MTProto engine: live monitoring, checkpoint restart catch-up, network disconnect recovery,
  FloodWait handling, auth expiration alerts, search (accessible vs restricted vs not found),
  and user-directed verified downloads (never executed, never bypasses restrictions)
- Real detached subprocess background service (`core.telegram.service`), Windows Mutex
  single-instance guard, Bearer-authenticated localhost IPC, restart recovery, independence
- Black Cyber AI config manager, action tool discovery/execution, and FastAPI web bridge endpoints
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import requests

APP_ROOT = Path(__file__).resolve().parent.parent
if str(APP_ROOT) not in sys.path:
    sys.path.insert(0, str(APP_ROOT))


# ── Lightweight Fakes for Telethon Messages/Entities/Client ──────────────────

class MessageEntityUrl:
    def __init__(self, offset: int, length: int):
        self.offset = offset
        self.length = length


class MessageEntityTextUrl:
    def __init__(self, offset: int, length: int, url: str):
        self.offset = offset
        self.length = length
        self.url = url


class WebPage:
    def __init__(self, url: str, display_url: str = ""):
        self.url = url
        self.display_url = display_url


class MessageMediaWebPage:
    def __init__(self, webpage: WebPage):
        self.webpage = webpage


class MessageMediaDocument:
    pass


class KeyboardButtonUrl:
    def __init__(self, text: str, url: str):
        self.text = text
        self.url = url


class KeyboardButtonRow:
    def __init__(self, buttons):
        self.buttons = buttons


class ReplyInlineMarkup:
    def __init__(self, rows):
        self.rows = rows


class FakeFileProxy:
    def __init__(self, name: str, size: int, mime_type: str = "application/octet-stream", ext: str = ""):
        self.name = name
        self.size = size
        self.mime_type = mime_type
        self.ext = ext or (Path(name).suffix if name else "")


class FakeDocument:
    def __init__(self, doc_id: int, size: int, mime_type: str = "application/pdf"):
        self.id = doc_id
        self.size = size
        self.mime_type = mime_type


class FakeChat:
    def __init__(self, chat_id: int, title: str, noforwards: bool = False, megagroup: bool = True):
        self.id = chat_id
        self.title = title
        self.noforwards = noforwards
        self.megagroup = megagroup
        self.broadcast = not megagroup


class FakeSender:
    def __init__(self, username: str = "secret_sender_name", first_name: str = "Alice Private"):
        self.username = username
        self.first_name = first_name


class FakeMessage:
    def __init__(
        self,
        msg_id: int,
        chat_id: int,
        text: str = "",
        *,
        chat: FakeChat | None = None,
        entities=None,
        media=None,
        file: FakeFileProxy | None = None,
        document: FakeDocument | None = None,
        reply_markup=None,
        noforwards: bool = False,
        payload_bytes: bytes | None = None,
        sender: FakeSender | None = None,
        date: datetime | None = None,
    ):
        self.id = msg_id
        self.chat_id = chat_id
        self.raw_text = text
        self.message = text
        self.text = text
        self._chat = chat
        self.entities = entities or []
        self.media = media
        self.file = file
        self.document = document
        self.reply_markup = reply_markup
        self.noforwards = noforwards
        self.payload_bytes = payload_bytes or b""
        self.sender = sender or FakeSender()
        self.date = date or datetime.now(timezone.utc)

    async def get_chat(self):
        return self._chat


class FakeDialog:
    def __init__(self, entity: FakeChat, top_msg: FakeMessage | None = None):
        self.entity = entity
        self.id = entity.id
        self.name = entity.title
        self.message = top_msg


class FakeTelethonUser:
    def __init__(self, uid: int = 999, first_name: str = "RoTest", username: str = "ro_test"):
        self.id = uid
        self.first_name = first_name
        self.username = username


class AuthKeyUnregisteredError(Exception):
    pass


class FloodWaitError(Exception):
    def __init__(self, seconds: int = 0):
        super().__init__(f"FloodWait {seconds}s")
        self.seconds = seconds


class FakeTelethonClient:
    """In-memory async Telethon substitute faithfully modeling dialogs, events,
    global search, file downloads, disconnect failures, and auth expiration.
    """

    def __init__(self, scenario: dict):
        self.scenario = scenario
        self.connected = False
        self.handlers: list[tuple[object, object]] = []
        self.session = type("_Sess", (), {"save": lambda _s: scenario.get("session_str", "fake_sess_token_123")})()
        self.connect_calls = 0
        self.download_calls = 0
        self._disc_event: asyncio.Event | None = None

    def on(self, event_builder):
        def _dec(fn):
            self.handlers.append((event_builder, fn))
            return fn
        return _dec

    def is_connected(self) -> bool:
        return self.connected

    async def connect(self) -> None:
        attempts = int(self.scenario.get("_connect_attempts", 0)) + 1
        self.scenario["_connect_attempts"] = attempts
        self.connect_calls = attempts
        fail_until = self.scenario.get("fail_connect_count", 0)
        if attempts <= fail_until:
            raise ConnectionError("Simulated temporary internet outage")
        self.connected = True
        self._disc_event = asyncio.Event()

    async def disconnect(self) -> None:
        self.connected = False
        if self._disc_event is not None:
            self._disc_event.set()

    async def run_until_disconnected(self) -> None:
        if self._disc_event is None:
            self._disc_event = asyncio.Event()
        await self._disc_event.wait()

    async def is_user_authorized(self) -> bool:
        if self.scenario.get("raise_auth_error"):
            raise AuthKeyUnregisteredError("Simulated revoked session")
        return bool(self.scenario.get("authorized", True))

    async def get_me(self):
        return FakeTelethonUser()

    async def iter_dialogs(self):
        for dlg in list(self.scenario.get("dialogs", [])):
            yield dlg

    async def iter_messages(self, entity, min_id: int = 0, offset_id: int = 0, reverse: bool = False, search: str | None = None, filter=None, limit: int = 50):
        if entity is not None and self.scenario.get("flood_once"):
            self.scenario["flood_once"] = False
            raise FloodWaitError(seconds=0)
        if entity is not None and entity.id in (self.scenario.get("flood_chat_ids_once") or set()):
            self.scenario["flood_chat_ids_once"].discard(entity.id)
            raise FloodWaitError(seconds=0)
        msgs = list(self.scenario.get("messages", []))
        if entity is not None:
            msgs = [m for m in msgs if m.chat_id == entity.id]
        if min_id:
            msgs = [m for m in msgs if m.id > min_id]
        if offset_id:
            msgs = [m for m in msgs if m.id < offset_id]
        if search:
            sl = search.lower()
            msgs = [
                m for m in msgs
                if sl in (m.raw_text or "").lower()
                or (m.file and sl in (m.file.name or "").lower())
            ]
        msgs.sort(key=lambda m: m.id, reverse=not reverse)
        for m in msgs[:limit]:
            yield m

    async def get_entity(self, chat_id: int):
        for dlg in self.scenario.get("dialogs", []):
            if dlg.id == chat_id:
                return dlg.entity
        raise ValueError(f"Unknown chat {chat_id}")

    async def get_messages(self, chat, ids: int):
        for m in self.scenario.get("messages", []):
            if m.chat_id == chat.id and m.id == ids:
                return m
        return None

    async def download_media(self, msg: FakeMessage, file: str):
        self.download_calls += 1
        p = Path(file)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(msg.payload_bytes or b"verified-telegram-payload")
        return str(p)

    async def emit_new_message(self, msg: FakeMessage):
        from telethon import events
        evt = type("_NewMsgEvt", (), {
            "message": msg,
            "get_chat": lambda _s: msg.get_chat(),
        })()
        for builder, fn in list(self.handlers):
            if isinstance(builder, events.NewMessage):
                await fn(evt)


# ── Test Cases ───────────────────────────────────────────────────────────────

class TestTelegramSecurityAndExtractor(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="bcai_tg_sec_"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_dpapi_secret_store_encrypts_and_roundtrips(self):
        from core.telegram.security import SecretStore, redact_secrets

        store = SecretStore(self.tmp)
        store.update(api_id=123456, api_hash="secret_hash_abcdef1234", phone="+15550101", session_string="sess_xyz_987")
        raw = store.path.read_bytes()
        self.assertNotIn(b"secret_hash_abcdef1234", raw)
        self.assertNotIn(b"sess_xyz_987", raw)
        if sys.platform == "win32":
            self.assertTrue(raw.startswith(b"DPAPI1:"))

        store2 = SecretStore(self.tmp)
        creds = store2.get_credentials()
        self.assertEqual(creds["api_id"], 123456)
        self.assertEqual(creds["api_hash"], "secret_hash_abcdef1234")
        self.assertEqual(creds["session_string"], "sess_xyz_987")

        redacted = redact_secrets("Auth fail for secret_hash_abcdef1234 / +15550101", ["secret_hash_abcdef1234", "+15550101"])
        self.assertNotIn("secret_hash_abcdef1234", redacted)
        self.assertNotIn("+15550101", redacted)

    def test_filename_and_path_sanitization(self):
        from core.telegram.security import sanitize_filename, sanitize_txt_filename

        self.assertEqual(sanitize_filename("../../evil/payload.zip"), "payload.zip")
        self.assertNotEqual(sanitize_filename("CON.txt").upper(), "CON.TXT")
        self.assertEqual(sanitize_txt_filename("my_links"), "my_links.txt")
        self.assertEqual(sanitize_txt_filename("sub/links.TXT"), "links.TXT")

    def test_extractor_links_entities_providers_and_attachments(self):
        from core.telegram.extractor import classify_url, extract_file_metadata, extract_links_from_message

        text = (
            "🔥 Docs: https://drive.google.com/file/d/abc123/view, "
            "Repo: github.com/octocat/Hello-World. "
            "Mirror: https://mega.nz/file/xyz#k and https://1drv.ms/u/s!test and "
            "https://www.dropbox.com/s/item/file.pdf?dl=0 and https://t.me/somechannel/42 "
            "plus https://example.org/manual.pdf! Hidden link here."
        )
        # UTF-16 offset after emoji surrogate pair: compute dynamically for MessageEntityTextUrl
        hidden_word = "Hidden link"
        utf16_off = len(text[:text.index(hidden_word)].encode("utf-16-le")) // 2
        msg = FakeMessage(
            10,
            100,
            text,
            entities=[
                MessageEntityTextUrl(utf16_off, len(hidden_word), "https://custom.example.com/resource?id=7"),
            ],
            media=MessageMediaWebPage(WebPage("https://blog.example.com/post")),
            reply_markup=ReplyInlineMarkup([KeyboardButtonRow([KeyboardButtonUrl("Mirror", "https://gist.github.com/a/1")])]),
        )
        links = extract_links_from_message(msg)
        by_url = {item["url"]: item["category"] for item in links}
        self.assertEqual(by_url.get("https://drive.google.com/file/d/abc123/view"), "google_drive")
        self.assertEqual(by_url.get("https://github.com/octocat/Hello-World"), "github")
        self.assertEqual(by_url.get("https://mega.nz/file/xyz#k"), "mega")
        self.assertEqual(by_url.get("https://1drv.ms/u/s!test"), "onedrive")
        self.assertEqual(by_url.get("https://www.dropbox.com/s/item/file.pdf?dl=0"), "dropbox")
        self.assertEqual(by_url.get("https://t.me/somechannel/42"), "telegram")
        self.assertEqual(by_url.get("https://example.org/manual.pdf"), "other")
        self.assertEqual(by_url.get("https://custom.example.com/resource?id=7"), "other")
        self.assertEqual(by_url.get("https://blog.example.com/post"), "other")
        self.assertEqual(by_url.get("https://gist.github.com/a/1"), "github")
        self.assertEqual(classify_url("https://acme.sharepoint.com/sites/eng"), "onedrive")

        # Webpage-only preview should NOT be misclassified as downloadable Telegram file
        fmeta_web = extract_file_metadata(msg)
        self.assertFalse(fmeta_web["has_file"])

        # Real attachment + noforwards propagation
        chat_prot = FakeChat(200, "Protected Chat", noforwards=True)
        doc_msg = FakeMessage(
            11,
            200,
            "Report attached",
            chat=chat_prot,
            media=MessageMediaDocument(),
            file=FakeFileProxy("q4_report.pdf", 2048, "application/pdf"),
            document=FakeDocument(77, 2048, "application/pdf"),
        )
        fmeta_doc = extract_file_metadata(doc_msg, chat=chat_prot)
        self.assertTrue(fmeta_doc["has_file"])
        self.assertEqual(fmeta_doc["file_name"], "q4_report.pdf")
        self.assertEqual(fmeta_doc["file_ext"], "pdf")
        self.assertTrue(fmeta_doc["protected_content"])


class TestTxtLinkStore(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="bcai_tg_txt_"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_unconfigured_refuses_and_preserves_existing_file_without_sender_info(self):
        from core.telegram.storage import TxtLinkStore

        txt = TxtLinkStore()
        res_unconf = txt.append_links(["https://github.com/a/b"])
        self.assertFalse(res_unconf["configured"])

        target = self.tmp / "custom_intel.txt"
        # No trailing newline and contains pre-existing custom header + link
        target.write_text("# My Saved Header\nhttps://github.com/existing/repo", encoding="utf-8")

        txt.configure(str(self.tmp), "custom_intel.txt")
        res1 = txt.append_links([
            "https://github.com/existing/repo",
            "https://drive.google.com/file/d/newone/view",
            "https://drive.google.com/file/d/newone/view",
        ])
        self.assertTrue(res1["configured"])
        self.assertEqual(res1["written"], ["https://drive.google.com/file/d/newone/view"])
        self.assertEqual(res1["skipped_duplicate"], 2)

        content = target.read_text(encoding="utf-8")
        self.assertTrue(content.startswith("# My Saved Header\nhttps://github.com/existing/repo\n"))
        self.assertEqual(content.count("https://github.com/existing/repo"), 1)
        self.assertEqual(content.count("https://drive.google.com/file/d/newone/view"), 1)

        # Fresh instance reload must keep duplicate protection and never touch old file when switched
        txt2 = TxtLinkStore()
        txt2.configure(str(self.tmp), "custom_intel.txt")
        res2 = txt2.append_links(["https://drive.google.com/file/d/newone/view"])
        self.assertEqual(res2["written"], [])

        second_file = self.tmp / "second_target.txt"
        txt2.configure(str(self.tmp), "second_target.txt")
        txt2.append_links(["https://mega.nz/file/fresh"])
        self.assertIn("https://mega.nz/file/fresh", second_file.read_text(encoding="utf-8"))
        self.assertNotIn("https://mega.nz/file/fresh", target.read_text(encoding="utf-8"))


class TestTelegramEngineFlows(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="bcai_tg_eng_"))
        self.data_dir = self.tmp / "data"
        self.txt_dir = self.tmp / "txt_out"
        self.dl_dir = self.tmp / "downloads"
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.txt_dir.mkdir(parents=True, exist_ok=True)
        self.dl_dir.mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _build_engine(self, scenario: dict, txt_configured: bool = True, reconnect_delay: float = 0.05):
        from core.telegram.client import TelegramMonitorEngine
        from core.telegram.security import SecretStore
        from core.telegram.storage import TelegramIntelStore, TxtLinkStore

        secrets = SecretStore(self.data_dir)
        secrets.update(api_id=10101, api_hash="test_hash_000111", phone="+15551234", session_string="sess_abc")
        intel = TelegramIntelStore(self.data_dir / "telegram_intel.db")
        txt = TxtLinkStore()
        if txt_configured:
            txt.configure(str(self.txt_dir), "intel_links.txt")

        holders: list[FakeTelethonClient] = []

        def _factory(_aid, _ahash, _sess):
            c = FakeTelethonClient(scenario)
            holders.append(c)
            return c

        eng = TelegramMonitorEngine(
            secrets,
            intel,
            txt,
            client_factory=_factory,
            reconnect_initial_delay=reconnect_delay,
        )
        return eng, intel, txt, holders

    def test_live_monitoring_restart_catchup_and_no_sender_leak(self):
        async def _run():
            chat_pub = FakeChat(1001, "Dev Releases", noforwards=False)
            m1 = FakeMessage(
                10,
                1001,
                "Initial release: https://github.com/org/proj1",
                chat=chat_pub,
                sender=FakeSender(username="alice_secret_sender", first_name="AliceHidden"),
            )
            scenario = {
                "dialogs": [FakeDialog(chat_pub, m1)],
                "messages": [m1],
            }
            eng, intel, txt, holders = self._build_engine(scenario)
            client = FakeTelethonClient(scenario)
            await client.connect()
            eng._client = client
            eng._register_event_handlers(client)
            eng._auth_state = "authorized"

            # First baseline catch-up sets checkpoint at msg 10
            await eng.catch_up_dialogs(client)
            self.assertEqual(intel.get_checkpoint(1001), 10)

            # Live incoming event msg 11
            m2 = FakeMessage(
                11,
                1001,
                "Mirror at https://drive.google.com/file/d/xyz999/view",
                chat=chat_pub,
                sender=FakeSender(username="bob_hidden_sender", first_name="BobHidden"),
            )
            scenario["messages"].append(m2)
            scenario["dialogs"][0].message = m2
            await client.emit_new_message(m2)

            txt_content = (self.txt_dir / "intel_links.txt").read_text(encoding="utf-8")
            self.assertIn("https://drive.google.com/file/d/xyz999/view", txt_content)
            # Zero sender info anywhere in TXT or DB
            self.assertNotIn("bob_hidden_sender", txt_content)
            self.assertNotIn("BobHidden", txt_content)
            self.assertEqual(intel.get_checkpoint(1001), 11)

            # Duplicate replay of msg 11 must not duplicate link
            await client.emit_new_message(m2)
            self.assertEqual(
                (self.txt_dir / "intel_links.txt").read_text(encoding="utf-8").count("https://drive.google.com/file/d/xyz999/view"),
                1,
            )

            # Simulate restart after offline gap where msg 12 arrived
            await client.disconnect()
            intel.close()
            m3 = FakeMessage(12, 1001, "Offline archive: https://mega.nz/file/offline123", chat=chat_pub)
            scenario["messages"].append(m3)
            scenario["dialogs"][0].message = m3

            eng2, intel2, _txt2, _h2 = self._build_engine(scenario)
            try:
                client2 = FakeTelethonClient(scenario)
                await client2.connect()
                res_catch = await eng2.catch_up_dialogs(client2)
                self.assertGreaterEqual(res_catch["synced_messages"], 1)
                self.assertEqual(intel2.get_checkpoint(1001), 12)
                final_txt = (self.txt_dir / "intel_links.txt").read_text(encoding="utf-8")
                self.assertIn("https://mega.nz/file/offline123", final_txt)
                self.assertEqual(final_txt.count("https://drive.google.com/file/d/xyz999/view"), 1)
            finally:
                intel2.close()

        asyncio.run(_run())

    def test_network_disconnect_recovery_and_auth_expiry_alert(self):
        async def _run():
            chat_a = FakeChat(55, "Channel A")
            m1 = FakeMessage(5, 55, "Seed message", chat=chat_a)
            m2 = FakeMessage(6, 55, "Recovered link https://github.com/test/recovery", chat=chat_a)
            scenario = {
                "fail_connect_count": 1,  # first connect raises ConnectionError, second succeeds
                "dialogs": [FakeDialog(chat_a, m2)],
                "messages": [m1, m2],
            }
            eng, intel, _txt, _holders = self._build_engine(scenario)
            # Pre-seed checkpoint at 5 so m2 is caught after reconnect!
            intel.update_checkpoint(55, 5, "Channel A", "channel")

            alerts_captured = []
            eng._on_alert = lambda lvl, code, msg: alerts_captured.append((lvl, code, msg))

            with patch("core.telegram.client.notify_desktop") as mock_notify:
                try:
                    task = asyncio.create_task(eng.run_forever())
                    # Wait until checkpoint advances past 5 after automatic reconnect!
                    for _ in range(150):
                        if intel.get_checkpoint(55) >= 6:
                            break
                        await asyncio.sleep(0.03)
                    eng.stop()
                    await asyncio.wait_for(task, timeout=4.0)

                    self.assertGreaterEqual(intel.get_checkpoint(55), 6)
                    self.assertIn("https://github.com/test/recovery", (self.txt_dir / "intel_links.txt").read_text(encoding="utf-8"))
                finally:
                    intel.close()

                # Now simulate AuthKeyUnregisteredError -> AUTH_EXPIRED alert emitted
                scenario2 = {"raise_auth_error": True, "dialogs": [], "messages": []}
                eng_auth, intel_auth, _txt2, _ = self._build_engine(scenario2)
                try:
                    task2 = asyncio.create_task(eng_auth.run_forever())
                    for _ in range(100):
                        if eng_auth._auth_state == "auth_expired":
                            break
                        await asyncio.sleep(0.03)
                    eng_auth.stop()
                    await asyncio.wait_for(task2, timeout=4.0)

                    self.assertEqual(eng_auth._auth_state, "auth_expired")
                    unacked = intel_auth.get_unacknowledged_alerts()
                    self.assertTrue(any(a["code"] == "AUTH_EXPIRED" for a in unacked))
                    self.assertTrue(mock_notify.called)
                finally:
                    intel_auth.close()

        asyncio.run(_run())

    def test_search_distinguishes_accessible_restricted_not_found_and_http_links(self):
        # Start tiny local HTTP server returning 200 vs 403
        class _ProbeHandler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass
            def do_HEAD(self):
                self.send_response(200 if "/ok" in self.path else 403)
                self.end_headers()
            def do_GET(self):
                self.do_HEAD()

        srv = ThreadingHTTPServer(("127.0.0.1", 0), _ProbeHandler)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()

        try:
            async def _run():
                chat_ok = FakeChat(201, "Open Files", noforwards=False)
                chat_locked = FakeChat(202, "Protected VIP", noforwards=True)
                m_file = FakeMessage(
                    1, 201, "Monthly build", chat=chat_ok,
                    media=MessageMediaDocument(),
                    file=FakeFileProxy("firmware_v2.zip", 16, "application/zip"),
                    document=FakeDocument(11, 16, "application/zip"),
                    payload_bytes=b"0123456789abcdef",
                )
                m_prot = FakeMessage(
                    2, 202, "Confidential plan", chat=chat_locked,
                    media=MessageMediaDocument(),
                    file=FakeFileProxy("secret_blueprint.pdf", 12, "application/pdf"),
                    document=FakeDocument(12, 12, "application/pdf"),
                    noforwards=True,
                )
                m_link_ok = FakeMessage(3, 201, f"Mirror OK http://127.0.0.1:{port}/ok", chat=chat_ok)
                m_link_403 = FakeMessage(4, 201, f"Blocked mirror http://127.0.0.1:{port}/blocked", chat=chat_ok)

                scenario = {
                    "dialogs": [FakeDialog(chat_ok, m_file), FakeDialog(chat_locked, m_prot)],
                    "messages": [m_file, m_prot, m_link_ok, m_link_403],
                }
                eng, _intel, _txt, _ = self._build_engine(scenario)
                client = FakeTelethonClient(scenario)
                await client.connect()
                eng._client = client
                eng._auth_state = "authorized"

                r_acc = await eng.search(query="firmware_v2.zip")
                self.assertEqual(r_acc["summary_status"], "found_accessible")
                self.assertEqual(r_acc["accessible_count"], 1)
                self.assertTrue(r_acc["results"][0]["accessible"])

                r_res = await eng.search(query="secret_blueprint.pdf")
                self.assertEqual(r_res["summary_status"], "found_restricted")
                self.assertEqual(r_res["restricted_count"], 1)
                self.assertFalse(r_res["results"][0]["accessible"])

                r_miss = await eng.search(query="nonexistent_file_999.iso")
                self.assertEqual(r_miss["summary_status"], "not_found")
                self.assertFalse(r_miss["found"])

                r_lnk_ok = await eng.search(query="Mirror OK", check_links=True)
                self.assertEqual(r_lnk_ok["summary_status"], "found_accessible")
                self.assertTrue(r_lnk_ok["results"][0]["accessible"])

                r_lnk_blk = await eng.search(query="Blocked mirror", check_links=True)
                self.assertEqual(r_lnk_blk["summary_status"], "found_restricted")
                self.assertFalse(r_lnk_blk["results"][0]["accessible"])

            asyncio.run(_run())
        finally:
            srv.shutdown()
            srv.server_close()

    def test_download_asks_folder_refuses_restricted_verifies_hash_and_never_executes(self):
        async def _run():
            chat_ok = FakeChat(301, "Public Builds", noforwards=False)
            chat_locked = FakeChat(302, "Locked Channel", noforwards=True)
            payload = b"BlackCyberAI_Verified_Archive_Payload"
            m_ok = FakeMessage(
                10, 301, "Here is tool package", chat=chat_ok,
                media=MessageMediaDocument(),
                file=FakeFileProxy("setup_tool.exe", len(payload), "application/octet-stream"),
                document=FakeDocument(501, len(payload), "application/octet-stream"),
                payload_bytes=payload,
            )
            m_locked = FakeMessage(
                11, 302, "Protected PDF", chat=chat_locked,
                media=MessageMediaDocument(),
                file=FakeFileProxy("locked.pdf", 8, "application/pdf"),
                document=FakeDocument(502, 8, "application/pdf"),
                noforwards=True,
                payload_bytes=b"12345678",
            )
            scenario = {
                "dialogs": [FakeDialog(chat_ok, m_ok), FakeDialog(chat_locked, m_locked)],
                "messages": [m_ok, m_locked],
            }
            eng, _intel, _txt, _ = self._build_engine(scenario)
            client = FakeTelethonClient(scenario)
            await client.connect()
            eng._client = client
            eng._auth_state = "authorized"

            # 1. Missing destination folder -> must ask user instead of guessing Desktop/Downloads
            need_dest = await eng.download_file(query="setup_tool.exe", destination_folder="")
            self.assertEqual(need_dest["status"], "needs_destination")
            self.assertFalse(need_dest["ok"])

            # 2. Protected content -> must refuse
            denied = await eng.download_file(query="locked.pdf", destination_folder=str(self.dl_dir))
            self.assertEqual(denied["status"], "restricted")
            self.assertFalse(denied["ok"])
            self.assertFalse((self.dl_dir / "locked.pdf").exists())

            # 3. Authorized download with custom path traversal attempt stripped safely + never executes
            with patch("os.startfile", create=True) as mock_startfile, \
                 patch("subprocess.Popen") as mock_popen, \
                 patch("subprocess.run") as mock_run:
                dl_ok = await eng.download_file(
                    query="setup_tool.exe",
                    destination_folder=str(self.dl_dir),
                    destination_filename="../../safe_package",
                )
                self.assertTrue(dl_ok["ok"])
                self.assertEqual(dl_ok["status"], "downloaded")
                self.assertTrue(dl_ok["verified"])
                dest_path = Path(dl_ok["dest_path"])
                self.assertEqual(dest_path.parent.resolve(), self.dl_dir.resolve())
                self.assertEqual(dest_path.name, "safe_package.exe")
                self.assertEqual(dest_path.read_bytes(), payload)
                self.assertEqual(dl_ok["sha256"], hashlib.sha256(payload).hexdigest())
                self.assertFalse(mock_startfile.called)
                self.assertFalse(mock_popen.called)
                self.assertFalse(mock_run.called)

                # 4. Repeat request -> deduplicated verified result
                dl_dup = await eng.download_file(
                    query="setup_tool.exe",
                    destination_folder=str(self.dl_dir),
                )
                self.assertTrue(dl_dup["ok"])
                self.assertEqual(dl_dup["status"], "already_downloaded")

        asyncio.run(_run())


class TestIndependentSubprocessServiceAndIntegration(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="bcai_tg_svc_"))
        self.data_dir = self.tmp / "svc_data"
        self.txt_dir = self.tmp / "txt_dest"
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.txt_dir.mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        try:
            from core.telegram.startup import stop_service_process
            stop_service_process(self.data_dir)
        except Exception:
            pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_real_detached_service_mutex_ipc_auth_and_restart_recovery(self):
        from core.telegram.ipc import TelegramIPCClient
        from core.telegram.security import SecretStore
        from core.telegram.startup import start_service_process, stop_service_process

        # Launch via a short-lived parent launcher script that exits immediately, proving
        # the independent service continues running after its parent process closes
        launcher_code = (
            "import sys; from pathlib import Path; "
            "from core.telegram.startup import start_service_process; "
            "r = start_service_process(Path(sys.argv[1]), wait_seconds=12.0); "
            "assert r.get('ok'), r; "
            "print(r.get('pid'))"
        )
        parent_proc = subprocess.run(
            [sys.executable, "-c", launcher_code, str(self.data_dir)],
            cwd=str(APP_ROOT),
            capture_output=True,
            text=True,
            timeout=18,
        )
        self.assertEqual(parent_proc.returncode, 0, f"Launcher failed: {parent_proc.stderr} {parent_proc.stdout}")

        ipc = TelegramIPCClient(self.data_dir)
        self.assertTrue(ipc.is_running())
        health1 = ipc.health()
        pid1 = int(health1["pid"])
        rt = ipc.read_runtime()
        self.assertIsNotNone(rt)

        # Unauthenticated IPC call must be rejected with 401 (bypass env HTTP_PROXY)
        with requests.Session() as sess:
            sess.trust_env = False
            r_unauth = sess.get(
                f"http://127.0.0.1:{rt['port']}/health",
                headers={"Authorization": "Bearer wrong_token"},
                proxies={"http": None, "https": None},
                timeout=3.0,
            )
        self.assertEqual(r_unauth.status_code, 401)

        # Duplicate instance launch against same data_dir must exit immediately via Mutex
        env = os.environ.copy()
        env["BCAI_TELEGRAM_DATA_DIR"] = str(self.data_dir)
        dup_proc = subprocess.run(
            [sys.executable, "-m", "core.telegram.service"],
            cwd=str(APP_ROOT),
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(dup_proc.returncode, 0)
        self.assertEqual(int(ipc.health()["pid"]), pid1)

        # Configure user TXT destination over live authenticated IPC
        cfg_res = ipc.configure_txt_destination(folder=str(self.txt_dir), filename="persisted_links.txt")
        self.assertTrue(cfg_res.get("ok"))
        # Persist service_config as tool/overlay does
        from core.telegram.service import _read_service_config, write_service_config
        scfg = _read_service_config(self.data_dir)
        scfg["txt_folder"] = str(self.txt_dir)
        scfg["txt_filename"] = "persisted_links.txt"
        write_service_config(self.data_dir, scfg)

        # Spawn a separate short-lived parent launcher script to prove service survives parent exit
        import psutil
        self.assertTrue(psutil.pid_exists(pid1))

        # Stop service and restart it; verify configured TXT destination is restored on boot
        stop_res = stop_service_process(self.data_dir)
        self.assertTrue(stop_res.get("ok"))
        time.sleep(0.3)
        self.assertFalse(ipc.is_running())

        res2 = start_service_process(self.data_dir, wait_seconds=12.0)
        self.assertTrue(res2.get("ok"))
        h2 = ipc.health()
        self.assertTrue(h2["status"]["txt_configured"])
        self.assertEqual(Path(h2["status"]["txt_path"]).name, "persisted_links.txt")
        # Ensure Secrets token remained stable across restart
        self.assertTrue(len(SecretStore(self.data_dir).get_ipc_token()) >= 24)

    def test_config_manager_action_discovery_and_web_bridge_routes(self):
        from core.action_loader import discover_actions
        from memory.config_manager import get_telegram_monitor_config, save_telegram_monitor_config
        from actions import telegram_intelligence as tg_action
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from dashboard.web_bridge import build_safe_config_snapshot, register_routes

        # 1. Config manager persistence & restore
        orig_cfg = get_telegram_monitor_config()
        try:
            save_telegram_monitor_config(txt_folder=str(self.txt_dir), txt_filename="roundtrip.txt", auto_start=True)
            cur = get_telegram_monitor_config()
            self.assertEqual(cur["txt_filename"], "roundtrip.txt")
            self.assertEqual(cur["txt_folder"], str(self.txt_dir))
            snap = build_safe_config_snapshot()
            self.assertIn("telegram_monitor", snap)
        finally:
            save_telegram_monitor_config(**orig_cfg)

        # 2. Core action auto-discovery
        discovered = discover_actions(APP_ROOT / "actions")
        self.assertTrue(discovered.has("telegram_intelligence"))
        self.assertIn("telegram_intelligence", discovered.names())

        # 3. Action handler dispatch via mock IPC + data dir
        mock_txt_dir = self.txt_dir

        class _MockIPC:
            def is_running(self): return True
            def health(self):
                return {
                    "ok": True,
                    "pid": 4321,
                    "status": {
                        "auth_state": "authorized",
                        "connection_state": "monitoring",
                        "txt_configured": True,
                        "txt_path": str(mock_txt_dir / "links.txt"),
                        "stats": {"indexed_messages": 10, "exported_links": 4, "completed_downloads": 1},
                    },
                }
            def get_alerts(self, ack=False, limit=5): return []
            def search(self, **_kw):
                return {
                    "ok": True,
                    "summary_status": "found_accessible",
                    "found": True,
                    "accessible_count": 1,
                    "restricted_count": 0,
                    "results": [{
                        "result_id": "10:1",
                        "chat_id": 10,
                        "message_id": 1,
                        "chat_title": "Releases",
                        "date": "2026-12-03T12:00:00",
                        "has_file": True,
                        "file_name": "manual.pdf",
                        "file_size_human": "1.20 MB",
                        "mime_type": "application/pdf",
                        "accessible": True,
                    }],
                }
            def download(self, **kw):
                if not kw.get("destination_folder"):
                    return {"ok": False, "status": "needs_destination", "match": {"file_name": "manual.pdf"}, "error": "Ask destination"}
                return {
                    "ok": True,
                    "status": "downloaded",
                    "file_name": "manual.pdf",
                    "dest_path": str(Path(kw["destination_folder"]) / "manual.pdf"),
                    "file_size_human": "1.20 MB",
                    "sha256": "deadbeef",
                }

        with patch.dict(os.environ, {"BCAI_TELEGRAM_DATA_DIR": str(self.data_dir)}):
            with patch.object(tg_action, "_ipc", return_value=_MockIPC()):
                st_out = tg_action.telegram_intelligence({"action": "status"})
                self.assertIn("running", st_out.lower())

                s_out = tg_action.telegram_intelligence({"action": "search", "query": "manual.pdf"})
                self.assertIn("manual.pdf", s_out)
                self.assertIn("ACCESSIBLE", s_out)

                ask_out = tg_action.telegram_intelligence({"action": "download", "query": "manual.pdf"})
                self.assertIn("destination folder", ask_out.lower())

                dl_out = tg_action.telegram_intelligence({
                    "action": "download",
                    "query": "manual.pdf",
                    "destination_folder": str(self.txt_dir),
                })
                self.assertIn("status=downloaded", dl_out)
                self.assertIn("verified=true", dl_out)

            # 4. FastAPI Web Bridge endpoints & auth gate
            app = FastAPI()
            dummy_server = type("_Srv", (), {"_tokens": {"valid_tok": True}})()
            allow = [False]
            register_routes(app, dummy_server, lambda _req: allow[0])
            client = TestClient(app)

            self.assertEqual(client.get("/api/telegram/status").status_code, 401)
            allow[0] = True
            r_stat = client.get("/api/telegram/status")
            self.assertEqual(r_stat.status_code, 200)
            self.assertTrue(r_stat.json()["ok"])
            r_hist = client.get("/api/telegram/history")
            self.assertEqual(r_hist.status_code, 200)
            self.assertTrue(r_hist.json()["ok"])

            # 5. PyQt6 overlay smoke check & main entry importability
            from PyQt6.QtWidgets import QApplication
            from gui.overlays import TelegramMonitorOverlay
            import main as bcai_main

            self.assertTrue(callable(bcai_main._telegram_monitor_watcher))
            with patch("memory.config_manager.get_telegram_monitor_config", return_value={
                "auto_start": False,
                "txt_folder": "",
                "txt_filename": "",
                "github_txt_folder": "",
                "github_txt_filename": "",
                "gdrive_txt_folder": "",
                "gdrive_txt_filename": "",
            }):
                app_qt = QApplication.instance() or QApplication([])
                ov = TelegramMonitorOverlay()
                self.assertEqual(ov._github_folder.text(), "")
                self.assertEqual(ov._github_filename.text(), "")
                self.assertEqual(ov._gdrive_folder.text(), "")
                self.assertEqual(ov._gdrive_filename.text(), "")
                self.assertEqual(ov._btn_scan_all.text(), "SCAN ALL HISTORICAL LINKS")
                self.assertTrue(hasattr(ov, "_btn_scan_pause"))
                self.assertTrue(hasattr(ov, "_btn_scan_resume"))
                app_qt.processEvents()
                ov.close()
                ov.deleteLater()
                app_qt.processEvents()


class TestTelegramCategorySeparationAndHistoricalScan(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="bcai_tg_hist_"))
        self.data_dir = self.tmp / "data"
        self.gh_dir = self.tmp / "gh_txt"
        self.gd_dir = self.tmp / "gd_txt"
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.gh_dir.mkdir(parents=True, exist_ok=True)
        self.gd_dir.mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        try:
            from core.telegram.startup import stop_service_process
            stop_service_process(self.data_dir)
        except Exception:
            pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_category_classification_and_instagram_exclusion(self):
        from core.telegram.extractor import classify_url, extract_links_from_message

        # GitHub links (repos, gist, subdomains)
        for u in (
            "https://github.com/octocat/Hello-World",
            "https://gist.github.com/octocat/6cad326836d385477fd2",
            "https://docs.github.com/en/get-started",
            "https://api.github.com/repos/octocat/Hello-World",
            "https://raw.githubusercontent.com/octocat/Hello-World/main/README",
            "https://octocat.github.io/site",
        ):
            self.assertEqual(classify_url(u), "github", f"Expected github for {u}")

        # Google Drive links (files, folders, Docs, Sheets, Slides)
        for u in (
            "https://drive.google.com/file/d/1AbCdEf/view",
            "https://drive.google.com/drive/folders/1FolderXYZ",
            "https://docs.google.com/document/d/doc123/edit",
            "https://docs.google.com/spreadsheets/d/sheet123/edit",
            "https://sheets.google.com/u/0/create",
            "https://docs.google.com/presentation/d/slide123/edit",
            "https://slides.google.com/u/0/create",
        ):
            self.assertEqual(classify_url(u), "google_drive", f"Expected google_drive for {u}")

        # Instagram & lookalike / spoofed hostnames must NEVER classify as github or google_drive
        for u in (
            "https://www.instagram.com/p/C12345/",
            "https://instagram.com/github.com/fake",
            "https://instagram.com/drive.google.com/file",
            "https://github.com@instagram.com/evil",
            "https://fakegithub.com/org/repo",
            "https://drive.google.com.evil.org/file/d/1",
        ):
            cat = classify_url(u)
            self.assertNotIn(cat, ("github", "google_drive"), f"Misclassified {u} as {cat}")

        # Mixed message extraction keeps instagram.com distinct & extracts scheme-less subdomains cleanly
        msg = FakeMessage(
            1,
            50,
            "Mixed links: github.com/org/repo1 docs.github.com/en/actions "
            "drive.google.com/drive/folders/f99 docs.google.com/spreadsheets/d/s1/edit "
            "https://www.instagram.com/reel/abc123/ https://instagram.com/github.com/u",
        )
        extracted = {x["url"]: x["category"] for x in extract_links_from_message(msg)}
        self.assertEqual(extracted.get("https://github.com/org/repo1"), "github")
        self.assertEqual(extracted.get("https://docs.github.com/en/actions"), "github")
        self.assertEqual(extracted.get("https://drive.google.com/drive/folders/f99"), "google_drive")
        self.assertEqual(extracted.get("https://docs.google.com/spreadsheets/d/s1/edit"), "google_drive")
        self.assertNotIn("https://instagram.com/github.com/u", [k for k, v in extracted.items() if v in ("github", "google_drive")])

    def test_separate_txt_destinations_validation_mixed_messages_and_live_plus_backfill(self):
        from core.telegram.client import TelegramMonitorEngine
        from core.telegram.security import SecretStore
        from core.telegram.storage import TelegramIntelStore, TxtLinkStore

        async def _run():
            secrets = SecretStore(self.data_dir)
            secrets.update(api_id=1111, api_hash="hash_000111222333", phone="+15550001", session_string="sess_hist_1")
            intel = TelegramIntelStore(self.data_dir / "telegram_intel.db")
            txt = TxtLinkStore()
            gh_txt = TxtLinkStore()
            gd_txt = TxtLinkStore()

            try:
                eng = TelegramMonitorEngine(
                    secrets,
                    intel,
                    txt,
                    github_txt_store=gh_txt,
                    gdrive_txt_store=gd_txt,
                    historical_batch_size=2,  # force multi-page pagination
                )

                # Invalid / empty destination checks
                with self.assertRaises(ValueError):
                    eng.configure_txt_destination("", "gh.txt", category="github")
                with self.assertRaises(ValueError):
                    eng.configure_txt_destination(str(self.gh_dir), "", category="github")
                file_not_dir = self.tmp / "not_a_dir.txt"
                file_not_dir.write_text("x", encoding="utf-8")
                with self.assertRaises(ValueError):
                    eng.configure_txt_destination(str(file_not_dir), "gh.txt", category="github")

                # Pre-existing TXT content must be preserved
                gh_file = self.gh_dir / "github_links.txt"
                gd_file = self.gd_dir / "gdrive_links.txt"
                gh_file.write_text("# My Saved GitHub Repos\nhttps://github.com/preexisting/repo", encoding="utf-8")
                gd_file.write_text("# My Saved Google Drive Links\nhttps://drive.google.com/file/d/pre1/view", encoding="utf-8")

                eng.configure_txt_destination(str(self.gh_dir), "github_links.txt", category="github")
                eng.configure_txt_destination(str(self.gd_dir), "gdrive_links.txt", category="google_drive")

                # Reject assigning exact same path to Google Drive as GitHub
                with self.assertRaises(ValueError):
                    eng.configure_txt_destination(str(self.gh_dir), "github_links.txt", category="google_drive")

                chat1 = FakeChat(701, "Alpha Devs")
                chat2 = FakeChat(702, "Beta Resources")

                # 5 historical messages per chat (oldest id=1..5) testing pagination + duplicates + Instagram + attachments
                c1_msgs = [
                    FakeMessage(1, 701, "Very old repo https://github.com/old/project-1 and https://www.instagram.com/p/old1/", chat=chat1),
                    FakeMessage(2, 701, "Old Gist https://gist.github.com/dev/aaa111 plus sheet https://docs.google.com/spreadsheets/d/s1/edit", chat=chat1),
                    FakeMessage(
                        3, 701,
                        "Attachment too",
                        chat=chat1,
                        entities=[MessageEntityTextUrl(0, 10, "https://docs.google.com/presentation/d/slide99/edit")],
                        media=MessageMediaDocument(),
                        file=FakeFileProxy("archive.zip", 1024, "application/zip"),
                        document=FakeDocument(81, 1024, "application/zip"),
                    ),
                    FakeMessage(4, 701, "Subdomain https://raw.githubusercontent.com/org/app/main/a.py and https://instagram.com/reel/bad/", chat=chat1),
                    FakeMessage(5, 701, "Dup pre-existing https://github.com/preexisting/repo and https://drive.google.com/file/d/pre1/view", chat=chat1),
                ]
                c2_msgs = [
                    FakeMessage(1, 702, "Folder https://drive.google.com/drive/folders/folderA and cross-chat dup https://github.com/old/project-1", chat=chat2),
                    FakeMessage(2, 702, "Google Doc https://docs.google.com/document/d/doc777 and https://docs.github.com/en/rest", chat=chat2),
                    FakeMessage(3, 702, "Slides app https://slides.google.com/u/0/d/abc and Insta https://instagram.com/github.com/spoof", chat=chat2),
                    FakeMessage(4, 702, "Webpage preview + button", chat=chat2,
                                media=MessageMediaWebPage(WebPage("https://drive.google.com/file/d/webpage_id/view")),
                                reply_markup=ReplyInlineMarkup([KeyboardButtonRow([KeyboardButtonUrl("Repo", "https://github.com/button/repo")])])),
                ]
                scenario = {
                    "dialogs": [FakeDialog(chat1, c1_msgs[-1]), FakeDialog(chat2, c2_msgs[-1])],
                    "messages": c1_msgs + c2_msgs,
                }
                client = FakeTelethonClient(scenario)
                await client.connect()
                eng._client = client
                eng._register_event_handlers(client)
                eng._auth_state = "authorized"

                # Scan requires authorized client; trigger SCAN ALL HISTORICAL LINKS
                res_start = await eng.start_historical_scan()
                self.assertTrue(res_start["ok"])
                if eng._hist_task is not None:
                    await eng._hist_task

                snap = eng.historical_scan_snapshot()
                self.assertEqual(snap["status"], "completed")
                self.assertEqual(snap["total_chats"], 2)
                self.assertEqual(snap["chats_scanned"], 2)
                self.assertEqual(snap["messages_scanned"], 9)
                self.assertGreaterEqual(snap["duplicate_links_skipped"], 3)

                # Never auto-download attachments during scan
                self.assertEqual(client.download_calls, 0)

                # Live incoming message after historical backfill must still work and avoid duplicates
                live_dup = FakeMessage(6, 701, "Live duplicate https://github.com/old/project-1 and new https://github.com/live/newrepo", chat=chat1)
                scenario["messages"].append(live_dup)
                await client.emit_new_message(live_dup)

                gh_content = gh_file.read_text(encoding="utf-8")
                gd_content = gd_file.read_text(encoding="utf-8")

                # Preserved headers + exact category isolation + no Instagram + no duplicates + no sender names
                self.assertTrue(gh_content.startswith("# My Saved GitHub Repos\n"))
                self.assertIn("https://github.com/preexisting/repo", gh_content)
                self.assertIn("https://github.com/old/project-1", gh_content)
                self.assertIn("https://gist.github.com/dev/aaa111", gh_content)
                self.assertIn("https://raw.githubusercontent.com/org/app/main/a.py", gh_content)
                self.assertIn("https://docs.github.com/en/rest", gh_content)
                self.assertIn("https://github.com/button/repo", gh_content)
                self.assertIn("https://github.com/live/newrepo", gh_content)
                self.assertEqual(gh_content.count("https://github.com/old/project-1"), 1)
                self.assertNotIn("google.com", gh_content)
                self.assertNotIn("instagram.com", gh_content)
                self.assertNotIn("secret_sender_name", gh_content)

                self.assertTrue(gd_content.startswith("# My Saved Google Drive Links\n"))
                self.assertIn("https://drive.google.com/file/d/pre1/view", gd_content)
                self.assertIn("https://docs.google.com/spreadsheets/d/s1/edit", gd_content)
                self.assertIn("https://docs.google.com/presentation/d/slide99/edit", gd_content)
                self.assertIn("https://drive.google.com/drive/folders/folderA", gd_content)
                self.assertIn("https://docs.google.com/document/d/doc777", gd_content)
                self.assertIn("https://slides.google.com/u/0/d/abc", gd_content)
                self.assertIn("https://drive.google.com/file/d/webpage_id/view", gd_content)
                self.assertEqual(gd_content.count("https://drive.google.com/file/d/pre1/view"), 1)
                self.assertNotIn("github", gd_content)
                self.assertNotIn("instagram.com", gd_content)
                self.assertNotIn("secret_sender_name", gd_content)

                st = eng.status_snapshot()
                self.assertGreaterEqual(st["github_saved_links"], 7)
                self.assertGreaterEqual(st["gdrive_saved_links"], 7)

                # Calling start_historical_scan again does NOT unnecessarily restart completed scan
                res_repeat = await eng.start_historical_scan(force=False)
                self.assertTrue(res_repeat.get("already_completed"))
            finally:
                intel.close()

        asyncio.run(_run())

    def test_historical_scan_pause_resume_floodwait_and_restart_recovery(self):
        from core.telegram.client import TelegramMonitorEngine
        from core.telegram.security import SecretStore
        from core.telegram.storage import TelegramIntelStore, TxtLinkStore

        async def _run():
            chat1 = FakeChat(801, "Backfill Chat 1")
            chat2 = FakeChat(802, "Backfill Chat 2")
            c1_msgs = [
                FakeMessage(i, 801, f"Old GH {i}: https://github.com/org/p{i}", chat=chat1)
                for i in range(1, 7)
            ]
            c2_msgs = [
                FakeMessage(i, 802, f"Old GD {i}: https://drive.google.com/file/d/f{i}/view", chat=chat2)
                for i in range(1, 7)
            ]
            scenario = {
                "dialogs": [FakeDialog(chat1, c1_msgs[-1]), FakeDialog(chat2, c2_msgs[-1])],
                "messages": c1_msgs + c2_msgs,
                "flood_chat_ids_once": {802},
            }

            secrets1 = SecretStore(self.data_dir)
            secrets1.update(api_id=2222, api_hash="hash_restart_999888", phone="+15550002", session_string="sess_r_1")
            intel1 = TelegramIntelStore(self.data_dir / "telegram_intel.db")
            gh1 = TxtLinkStore()
            gd1 = TxtLinkStore()
            eng1 = TelegramMonitorEngine(
                secrets1,
                intel1,
                TxtLinkStore(),
                github_txt_store=gh1,
                gdrive_txt_store=gd1,
                client_factory=lambda *_: FakeTelethonClient(scenario),
                reconnect_initial_delay=0.05,
                historical_batch_size=2,
            )
            eng1.configure_txt_destination(str(self.gh_dir), "gh_r.txt", category="github")
            eng1.configure_txt_destination(str(self.gd_dir), "gd_r.txt", category="google_drive")

            # Seed partial scan state: chat1 completed first 2 batches (cursor=3 -> msg 2,1 still pending!), scan active ('running')
            intel1.upsert_historical_chat(801, "Backfill Chat 1", "group", status="scanning", highest_msg_id=6, cursor_msg_id=3)
            intel1.upsert_historical_chat(802, "Backfill Chat 2", "group", status="pending", highest_msg_id=6, cursor_msg_id=0)
            intel1.update_historical_scan_state(status="running", total_chats=2, chats_scanned=0, messages_scanned=4)

            # Pause & Resume check on eng1
            c_eng1 = FakeTelethonClient(scenario)
            await c_eng1.connect()
            eng1._client = c_eng1
            eng1._auth_state = "authorized"
            p_res = await eng1.pause_historical_scan()
            self.assertEqual(p_res["historical_scan"]["status"], "paused")

            # Re-open service as eng2 ("service restarted"): paused scan must stay paused until explicitly resumed!
            intel1.close()
            secrets2 = SecretStore(self.data_dir)
            intel2 = TelegramIntelStore(self.data_dir / "telegram_intel.db")
            gh2 = TxtLinkStore()
            gd2 = TxtLinkStore()
            try:
                eng2 = TelegramMonitorEngine(
                    secrets2,
                    intel2,
                    TxtLinkStore(),
                    github_txt_store=gh2,
                    gdrive_txt_store=gd2,
                    client_factory=lambda *_: FakeTelethonClient(scenario),
                    reconnect_initial_delay=0.05,
                    historical_batch_size=2,
                )
                eng2.configure_txt_destination(str(self.gh_dir), "gh_r.txt", category="github")
                eng2.configure_txt_destination(str(self.gd_dir), "gd_r.txt", category="google_drive")
                # Set live forward checkpoints to 6 so catch_up skips baseline, isolating historical resume
                intel2.update_checkpoint(801, 6, "Backfill Chat 1", "group")
                intel2.update_checkpoint(802, 6, "Backfill Chat 2", "group")

                t2 = asyncio.create_task(eng2.run_forever())
                await asyncio.sleep(0.15)
                # While paused, status must remain paused on startup!
                self.assertEqual(eng2.historical_scan_snapshot()["status"], "paused")

                # Explicitly resume -> handles FloodWait on 802 and finishes remaining messages cleanly
                await eng2.resume_historical_scan()
                for _ in range(150):
                    if eng2.historical_scan_snapshot()["status"] == "completed":
                        break
                    await asyncio.sleep(0.03)
                eng2.stop()
                await asyncio.wait_for(t2, timeout=4.0)

                snap2 = eng2.historical_scan_snapshot()
                self.assertEqual(snap2["status"], "completed")
                self.assertEqual(snap2["chats_scanned"], 2)
                gh_text = (self.gh_dir / "gh_r.txt").read_text(encoding="utf-8")
                gd_text = (self.gd_dir / "gd_r.txt").read_text(encoding="utf-8")
                # Chat 1 had cursor=3 -> oldest messages 2 and 1 MUST be rescued cleanly!
                self.assertIn("https://github.com/org/p1", gh_text)
                self.assertIn("https://github.com/org/p2", gh_text)
                # Chat 2 must have all 6 after recovering from FloodWaitError!
                for i in range(1, 7):
                    self.assertIn(f"https://drive.google.com/file/d/f{i}/view", gd_text)
                    self.assertEqual(gd_text.count(f"https://drive.google.com/file/d/f{i}/view"), 1)
            finally:
                intel2.close()

            # Simulate restart while scan WAS running -> auto-resumes on run_forever!
            intel3 = TelegramIntelStore(self.data_dir / "telegram_intel.db")
            try:
                intel3.reset_historical_scan()
                intel3.upsert_historical_chat(801, "Backfill Chat 1", "group", status="scanning", highest_msg_id=6, cursor_msg_id=3)
                intel3.update_historical_scan_state(status="running", total_chats=2, chats_scanned=0)
                eng3 = TelegramMonitorEngine(
                    SecretStore(self.data_dir),
                    intel3,
                    TxtLinkStore(),
                    github_txt_store=TxtLinkStore(),
                    gdrive_txt_store=TxtLinkStore(),
                    client_factory=lambda *_: FakeTelethonClient(scenario),
                    reconnect_initial_delay=0.05,
                    historical_batch_size=2,
                )
                eng3.configure_txt_destination(str(self.gh_dir), "gh_r.txt", category="github")
                eng3.configure_txt_destination(str(self.gd_dir), "gd_r.txt", category="google_drive")
                t3 = asyncio.create_task(eng3.run_forever())
                for _ in range(150):
                    if eng3.historical_scan_snapshot()["status"] == "completed":
                        break
                    await asyncio.sleep(0.03)
                eng3.stop()
                await asyncio.wait_for(t3, timeout=4.0)
                self.assertEqual(eng3.historical_scan_snapshot()["status"], "completed")
                # No duplicate lines appended to existing files across restarted scan
                gh_lines = [l for l in (self.gh_dir / "gh_r.txt").read_text(encoding="utf-8").splitlines() if l.strip()]
                self.assertEqual(len(gh_lines), len(set(gh_lines)))
            finally:
                intel3.close()

        asyncio.run(_run())

    def test_web_bridge_and_action_tool_category_and_scan_routes(self):
        from actions import telegram_intelligence as tg_action
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from dashboard.web_bridge import register_routes

        with patch.dict(os.environ, {"BCAI_TELEGRAM_DATA_DIR": str(self.data_dir)}):
            app = FastAPI()
            dummy_srv = type("_Srv", (), {"_tokens": {"tok": True}})()
            register_routes(app, dummy_srv, lambda _req: True)
            client = TestClient(app)

            r_gh = client.post(
                "/api/telegram/config/txt",
                json={"category": "github", "folder": str(self.gh_dir), "filename": "gh_api.txt"},
            )
            self.assertEqual(r_gh.status_code, 200)
            self.assertEqual(r_gh.json()["category"], "github")

            r_gd = client.post(
                "/api/telegram/config/txt",
                json={"category": "google_drive", "folder": str(self.gd_dir), "filename": "gd_api.txt"},
            )
            self.assertEqual(r_gd.status_code, 200)
            self.assertEqual(r_gd.json()["category"], "google_drive")

            # Same path conflict rejected cleanly
            r_dup = client.post(
                "/api/telegram/config/txt",
                json={"category": "google_drive", "folder": str(self.gh_dir), "filename": "gh_api.txt"},
            )
            self.assertEqual(r_dup.status_code, 400)

            r_scan = client.get("/api/telegram/scan")
            self.assertEqual(r_scan.status_code, 200)
            self.assertEqual(r_scan.json()["historical_scan"]["status"], "idle")

            # Action tool category & scan actions
            out_set = tg_action.telegram_intelligence({
                "action": "set_txt_destination",
                "category": "github",
                "destination_folder": str(self.gh_dir),
                "destination_filename": "gh_tool.txt",
            })
            self.assertIn("category=github", out_set)

            out_st = tg_action.telegram_intelligence({"action": "scan_history_status"})
            self.assertIn("status=idle", out_st)


if __name__ == "__main__":
    unittest.main()
