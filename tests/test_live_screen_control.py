"""tests/test_live_screen_control.py — Comprehensive tests for Live Screen Sharing,
AI Computer Control, Universal Web File Downloads, and Local File/Folder Management.
"""
from __future__ import annotations

import asyncio
import hashlib
import http.server
import io
import os
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from pathlib import Path
from unittest import mock

# Ensure project root on sys.path
_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))


def _make_jpeg_image(color=(10, 40, 80), size=(320, 180), stripe_x: int | None = None):
    from PIL import Image, ImageDraw
    img = Image.new("RGB", size, color)
    if stripe_x is not None:
        d = ImageDraw.Draw(img)
        d.rectangle([stripe_x, 20, stripe_x + 50, 130], fill=(0, 212, 255))
        d.text((stripe_x + 4, 40), "LIVE", fill=(255, 255, 255))
    return img


class LiveScreenManagerTests(unittest.TestCase):
    def setUp(self):
        from core import live_screen
        self.mgr = live_screen.LiveScreenManager()

    def tearDown(self):
        self.mgr.stop_sharing(reason="test_teardown", silent=True)

    def test_requires_explicit_consent_and_zero_idle_capture(self):
        self.assertFalse(self.mgr.is_sharing)
        frame, meta = self.mgr.get_latest_frame()
        self.assertIsNone(frame)
        self.assertEqual(meta, {})

        # Consent=False MUST block capture unconditionally
        res = self.mgr.start_sharing(source_type="screen", consent=False)
        self.assertFalse(res["ok"])
        self.assertEqual(res["reason"], "explicit_consent_required")
        self.assertTrue(res["requires_consent"])
        self.assertFalse(self.mgr.is_sharing)
        frame2, _ = self.mgr.get_latest_frame()
        self.assertIsNone(frame2)

    def test_event_driven_delta_and_instant_stop_wipes_buffers(self):
        img1 = _make_jpeg_image((5, 20, 40), stripe_x=10)
        img2 = _make_jpeg_image((5, 20, 40), stripe_x=10)   # identical
        img3 = _make_jpeg_image((5, 20, 40), stripe_x=190)  # clear visual shift
        state = {"phase": 0}
        emitted: list[tuple[bytes, dict]] = []

        def fake_grab(_src, _sct):
            p = state["phase"]
            img = img1 if p == 0 else (img2 if p == 1 else img3)
            if p == 0:
                state["phase"] = 1
            return img, (0, 0, 320, 180), ""

        self.mgr.subscribe_vision(lambda b, m: emitted.append((b, m)))
        with mock.patch("core.live_screen.list_share_sources", return_value={
            "screens": [{
                "source_type": "screen",
                "source_id": "screen:1",
                "title": "Primary",
                "app_name": "Entire Screen",
                "monitor_index": 1,
                "hwnd": 0,
                "rect": (0, 0, 320, 180),
                "capture_mode": "mss_monitor",
                "fallback_note": "",
            }],
            "windows": [],
            "tabs": [],
            "tab_capability_note": "Browser tab mode",
        }), mock.patch.object(self.mgr, "_grab_source_image", side_effect=fake_grab), \
            mock.patch("core.live_screen._get_foreground_info", return_value=("notepad", "Notes - Untitled", 101)), \
            mock.patch.object(self.mgr, "_maybe_refresh_uia_async"):
            res = self.mgr.start_sharing(source_type="screen", consent=True)
            self.assertTrue(res["ok"])
            self.assertTrue(self.mgr.is_sharing)

            # Let several static polls execute first
            time.sleep(0.4)
            snap_mid = self.mgr.snapshot()
            self.assertGreaterEqual(snap_mid["events_skipped_unchanged"], 1)

            # Wait past _MIN_STREAM_INTERVAL_S (0.55s) and trigger real visual delta
            time.sleep(0.35)
            state["phase"] = 2
            deadline = time.time() + 1.5
            while len(emitted) < 2 and time.time() < deadline:
                time.sleep(0.06)

            latest, latest_meta = self.mgr.get_latest_frame()
            self.assertIsNotNone(latest)
            self.assertGreaterEqual(len(emitted), 2)
            self.assertEqual(emitted[-1][1]["reason"], "visual_delta")
            self.assertEqual(latest_meta["active_app"], "notepad")

        # Instant stop clears buffers immediately
        stop_res = self.mgr.stop_sharing(reason="user_clicked_stop")
        self.assertTrue(stop_res["ok"])
        self.assertTrue(stop_res["buffers_cleared"])
        self.assertFalse(self.mgr.is_sharing)
        post_frame, post_meta = self.mgr.get_latest_frame()
        self.assertIsNone(post_frame)
        self.assertEqual(post_meta, {})
        self.assertIn("OFF", self.mgr.snapshot()["vision_status"])

    def test_source_enumeration_structure(self):
        from core import live_screen
        sources = live_screen.list_share_sources()
        self.assertIn("screens", sources)
        self.assertIn("windows", sources)
        self.assertIn("tabs", sources)
        self.assertIn("tab_capability_note", sources)
        self.assertGreaterEqual(len(sources["screens"]), 1)


class LiveAutomationTests(unittest.TestCase):
    def setUp(self):
        from core import live_screen
        self.mgr = live_screen.get_manager()
        self.mgr.stop_sharing(reason="test_reset", silent=True)

    def tearDown(self):
        self.mgr.stop_sharing(reason="test_teardown", silent=True)

    def _enable_fake_sharing(self):
        from core.live_screen import LiveScreenSource
        buf = io.BytesIO()
        _make_jpeg_image(stripe_x=40).save(buf, format="JPEG")
        with self.mgr._lock:
            self.mgr._sharing_active = True
            self.mgr._permission_status = "EXPLICITLY GRANTED (TEST)"
            self.mgr._vision_status = "LIVE STREAM (OBSERVING)"
            self.mgr._control_status = "READY"
            self.mgr._latest_frame_jpeg = buf.getvalue()
            self.mgr._latest_frame_meta = {
                "orig_width": 1000,
                "orig_height": 1000,
                "reason": "initial",
            }
            self.mgr._source = LiveScreenSource(
                source_type="screen",
                source_id="screen:1",
                title="Primary Display",
                rect=(0, 0, 1000, 1000),
            )

    def test_observe_blocked_when_sharing_off(self):
        from core import live_automation
        res = live_automation.observe_screen("What app is open?")
        self.assertEqual(res["status"], "failed")
        self.assertIn("OFF", res.get("reason", ""))

    def test_target_grounding_uia_and_vision_fallback(self):
        from core import live_automation, screenview
        self._enable_fake_sharing()

        el = screenview.Element(
            eid=1,
            role="Button",
            name="Save Changes",
            value="",
            left=250,
            top=400,
            width=90,
            height=30,
            enabled=True,
        )
        fake_view = screenview.View(
            app="notepad",
            title="Editor - doc.txt",
            elements=[el],
        )
        with mock.patch("core.screenview.look", return_value=fake_view):
            # UIA hit
            pt, err = live_automation.resolve_target("Save Changes")
            self.assertEqual(err, "")
            self.assertIsInstance(pt, screenview.Element)
            self.assertEqual(pt.center, (250 + 45, 400 + 15))

            # Vision fallback when UIA lacks element
            pt2, err2 = live_automation.resolve_target(
                "Upload Icon",
                vision_fn=lambda _p, _b: {"found": True, "x": 500, "y": 250, "label": "Upload Icon", "is_sensitive": False},
            )
            self.assertEqual(err2, "")
            self.assertEqual(pt2.origin, "vision")
            self.assertEqual(pt2.x, 500)
            self.assertEqual(pt2.y, 250)

    def test_safety_gates_block_passwords_and_confirm_destructive_actions(self):
        from core import live_automation
        self._enable_fake_sharing()

        # Sensitive field refusal without leaking text into action log
        with mock.patch("core.screenact.type_text") as m_type:
            res_pw = live_automation.perform_action("type", target="Password", text="my-secret-pw-123")
            self.assertEqual(res_pw["status"], "ask")
            m_type.assert_not_called()
        hist_text = str(self.mgr.snapshot()["action_history"])
        self.assertNotIn("my-secret-pw-123", hist_text)

        # Payment confirmation denial blocks click
        with mock.patch("core.screenact.click") as m_click:
            res_pay = live_automation.perform_action(
                "click",
                target="Pay Now $49",
                confirm_fn=lambda k, t, d: False,
            )
            self.assertEqual(res_pay["status"], "failed")
            self.assertIn("Cancelled", res_pay.get("reason", ""))
            m_click.assert_not_called()

        # File deletion denied before calling file_controller
        with mock.patch("actions.file_controller.file_controller") as m_fc:
            res_del = live_automation.perform_action(
                "manage_file",
                file_params={"action": "delete", "path": "important.docx"},
                confirm_fn=lambda k, t, d: False,
            )
            self.assertEqual(res_del["status"], "failed")
            m_fc.assert_not_called()

    def test_smart_task_runner_verification_recovery_and_midtask_stop(self):
        from core import live_automation, screenact
        self._enable_fake_sharing()

        click_calls = {"n": 0}

        def fake_perform(act, **kw):
            click_calls["n"] += 1
            if act == "click" and click_calls["n"] == 1:
                return {"ok": False, "status": "failed", "reason": "Element 'Export' not found on screen."}
            return {"ok": True, "status": "done", "action": act, "verified": True, "detail": "ok"}

        runner = live_automation.SmartTaskRunner(
            vision_fn=lambda _p, _b: {"succeeded": True, "observed": "Dialog opened and typed cleanly"},
            confirm_fn=lambda k, t, d: True,
        )
        steps = [
            {"title": "Open Export dialog", "action": "click", "target": "Export", "expected_outcome": "Export dialog open"},
            {"title": "Enter filename", "action": "type", "target": "Filename", "text": "report.pdf", "expected_outcome": "Filename visible"},
        ]
        with mock.patch("core.live_automation.perform_action", side_effect=fake_perform), \
             mock.patch("core.screenact.scroll", return_value=screenact.Act(ok=True, action="scroll")):
            res = runner.execute_task("Export report PDF", steps=steps)

        self.assertEqual(res["status"], "done")
        self.assertTrue(res["verified"])
        self.assertEqual(res["steps_completed"], 2)
        self.assertEqual(self.mgr.snapshot()["task_progress"], 100)

        # Mid-task stop check: sharing turned OFF during step 1 -> step 2 must NEVER execute
        step2_ran = {"flag": False}

        def fake_perform_stop(act, **kw):
            if act == "click":
                self.mgr.stop_sharing(reason="user_stopped_midtask", silent=True)
                return {"ok": True, "status": "done", "action": "click", "verified": True}
            step2_ran["flag"] = True
            return {"ok": True, "status": "done", "action": act, "verified": True}

        self._enable_fake_sharing()
        with mock.patch("core.live_automation.perform_action", side_effect=fake_perform_stop):
            res_abort = runner.execute_task("Export report PDF", steps=steps)
        self.assertEqual(res_abort["status"], "failed")
        self.assertFalse(step2_ran["flag"])


class UniversalFileDownloadAndTransferTests(unittest.TestCase):
    def test_safe_path_permits_arbitrary_local_folders_but_protects_os_core(self):
        from actions import file_controller as fc
        # Arbitrary custom drive / non-home local paths must be allowed
        self.assertTrue(fc._is_safe_path(Path(r"D:\Projects\Downloads\sample.zip"), write_op=True))
        self.assertTrue(fc._is_safe_path(Path(r"E:\Backup\notes.txt"), write_op=True))
        # Core Windows OS folders & bare drive roots protected from writes
        if os.name == "nt":
            self.assertFalse(fc._is_safe_path(Path(r"C:\Windows\System32\evil.dll"), write_op=True))
            self.assertFalse(fc._is_safe_path(Path(r"C:\\"), write_op=True))

    def test_download_from_local_website_to_custom_folder_and_dedupe(self):
        from actions import file_controller as fc

        payload = b"BlackCyberAI-WebDownload-Payload-2026\n" * 64
        expected_sha = hashlib.sha256(payload).hexdigest()

        class _Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == "/release.bin":
                    self.send_response(200)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("Content-Disposition", 'attachment; filename="custom_tool.zip"')
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                elif self.path == "/doc":
                    self.send_response(200)
                    self.send_header("Content-Type", "text/plain")
                    self.end_headers()
                    self.wfile.write(b"hello online file")
                else:
                    self.send_response(404)
                    self.end_headers()

            def log_message(self, *_args):
                pass

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()

        try:
            with tempfile.TemporaryDirectory() as tmp:
                dest = Path(tmp) / "Custom Downloads" / "Nested"
                res1 = fc.file_controller({
                    "action": "download",
                    "url": f"http://127.0.0.1:{port}/release.bin",
                    "destination": str(dest),
                })
                self.assertIn("status=done", res1)
                self.assertIn("verified=true", res1)
                self.assertIn(expected_sha, res1)
                saved = dest / "custom_tool.zip"
                self.assertTrue(saved.exists())
                self.assertEqual(saved.read_bytes(), payload)

                # Second download without overwrite creates unique numbered copy
                res2 = fc.file_controller({
                    "action": "download",
                    "url": f"http://127.0.0.1:{port}/release.bin",
                    "destination": str(dest),
                })
                self.assertIn("status=done", res2)
                self.assertTrue((dest / "custom_tool (1).zip").exists())

                # Explicitly named text file download
                res3 = fc.file_controller({
                    "action": "download",
                    "url": f"http://127.0.0.1:{port}/doc",
                    "destination": str(dest),
                    "name": "guide.txt",
                })
                self.assertIn("status=done", res3)
                self.assertEqual((dest / "guide.txt").read_text(encoding="utf-8"), "hello online file")
        finally:
            srv.shutdown()
            srv.server_close()

    def test_folder_transfer_compress_and_zip_extract_with_traversal_guard(self):
        from actions import file_controller as fc

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src_dir = root / "src"
            dst_dir = root / "dst"
            src_dir.mkdir()
            (src_dir / "a.txt").write_text("alpha", encoding="utf-8")
            (src_dir / "b.txt").write_text("beta", encoding="utf-8")
            (src_dir / "c.log").write_text("gamma", encoding="utf-8")

            # Batch transfer .txt files only
            tr_res = fc.file_controller({
                "action": "transfer",
                "path": str(src_dir),
                "destination": str(dst_dir),
                "extension": ".txt",
                "mode": "copy",
            })
            self.assertIn("status=done", tr_res)
            self.assertTrue((dst_dir / "a.txt").exists())
            self.assertTrue((dst_dir / "b.txt").exists())
            self.assertFalse((dst_dir / "c.log").exists())

            # Compress dst folder
            zip_out = root / "archives" / "bundle.zip"
            zip_res = fc.file_controller({
                "action": "compress",
                "path": str(dst_dir),
                "destination": str(zip_out),
            })
            self.assertIn("status=done", zip_res)
            self.assertTrue(zip_out.exists())

            # Extract safely
            ext_dir = root / "unpacked"
            ext_res = fc.file_controller({
                "action": "extract",
                "path": str(zip_out),
                "destination": str(ext_dir),
            })
            self.assertIn("status=done", ext_res)
            self.assertTrue((ext_dir / "dst" / "a.txt").exists())

            # Zip-Slip archive must be blocked cleanly
            evil_zip = root / "evil.zip"
            with zipfile.ZipFile(evil_zip, "w") as zf:
                zf.writestr("../../outside_evil.txt", "nope")
            evil_res = fc.file_controller({
                "action": "extract",
                "path": str(evil_zip),
                "destination": str(root / "safe_extract"),
            })
            self.assertIn("status=failed", evil_res)


class ActionAndBridgeTests(unittest.TestCase):
    def tearDown(self):
        from core import live_screen
        live_screen.get_manager().stop_sharing(reason="test_teardown", silent=True)

    def test_action_loader_discovers_tools_and_consent_gate(self):
        from core.action_loader import discover_actions
        from actions import live_screen_control
        from core import live_screen

        reg = discover_actions(_ROOT / "actions")
        self.assertTrue(reg.has("live_screen_control"))
        self.assertTrue(reg.has("file_controller"))

        # Voice start denied -> refuses cleanly via outcome string
        with mock.patch("core.confirm.request", return_value="declined"):
            r_no = live_screen_control.live_screen_control({"action": "request_share", "source_type": "screen"})
            self.assertIn("status=failed", r_no)
            self.assertFalse(live_screen.get_manager().is_sharing)

        # Voice start granted -> activates share
        with mock.patch("core.confirm.request", return_value="approved"), \
             mock.patch.object(live_screen.get_manager(), "start_sharing", return_value={
                 "ok": True, "sharing_active": True, "source": {"source_type": "screen", "title": "Primary"}
             }) as m_start:
            r_yes = live_screen_control.live_screen_control({"action": "request_share", "source_type": "screen"})
            self.assertIn("status=done", r_yes)
            m_start.assert_called_once()

        # Voice stop works immediately
        r_stop = live_screen_control.live_screen_control({"action": "stop_share"})
        self.assertIn("status=done", r_stop)
        self.assertIn("stopped=true", r_stop)

    def test_pipeline_engine_accepts_video_realtime_input(self):
        from providers.engine_pipeline import PipelineEngine
        from google.genai import types

        sess = PipelineEngine.__new__(PipelineEngine)
        sess._stt = None
        sess._closed = False
        sess._latest_live_video = None

        blob = types.Blob(data=b"\xff\xd8\xff\xe0", mime_type="image/jpeg")
        asyncio.run(sess.send_realtime_input(video=blob))
        self.assertIs(sess._latest_live_video, blob)

    def test_web_bridge_live_screen_endpoints(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from dashboard.web_bridge import register_routes

        app = FastAPI()

        class _DummyServer:
            _backend = None

        def _auth(req):
            return req.headers.get("authorization") == "Bearer ok-token"

        register_routes(app, _DummyServer(), _auth)
        client = TestClient(app)

        # Unauthorized without Bearer
        self.assertEqual(client.get("/api/live-screen").status_code, 401)

        headers = {"Authorization": "Bearer ok-token"}
        r_sources = client.get("/api/live-screen/sources", headers=headers)
        self.assertEqual(r_sources.status_code, 200)
        self.assertIn("screens", r_sources.json())

        # Start without consent=True rejected
        r_no_consent = client.post("/api/live-screen/start", headers=headers, json={"source_type": "screen", "consent": False})
        self.assertEqual(r_no_consent.status_code, 400)

        # Stop works
        r_stop = client.post("/api/live-screen/stop", headers=headers)
        self.assertEqual(r_stop.status_code, 200)
        self.assertTrue(r_stop.json()["stopped"])


class PyQtLiveScreenWidgetTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PyQt6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def tearDown(self):
        from core import live_screen
        live_screen.get_manager().stop_sharing(reason="test_teardown", silent=True)

    def test_live_screen_overlay_renders_modes_and_buttons(self):
        from gui.overlays import LiveScreenOverlay
        ov = LiveScreenOverlay()
        self.assertFalse(ov._btn_share_stop.isEnabled())
        self.assertIn("OFF", ov._active_pill.text())

        ov._switch_source_type("window")
        ov._switch_source_type("tab")
        self.assertTrue(bool(ov._source_note_lbl.text()))

        # Simulate active snapshot arrival
        ov._apply_state({
            "sharing_active": True,
            "permission_status": "EXPLICITLY GRANTED (USER)",
            "vision_status": "LIVE STREAM (VISUAL DELTA)",
            "control_status": "EXECUTING",
            "active_app": "chrome",
            "active_window_title": "Docs - Google Chrome",
            "current_task": "Fill form",
            "task_status": "RUNNING",
            "task_progress": 50,
            "action_history": [{
                "ts": "08:00:01",
                "action": "click",
                "target": "Next",
                "status": "done",
                "detail": "Clicked Next",
                "verified": True,
            }],
            "frames_captured": 7,
            "frames_streamed": 3,
            "events_skipped_unchanged": 4,
            "resolution": [1920, 1080],
        })
        self.assertTrue(ov._btn_share_stop.isEnabled())
        self.assertIn("ACTIVE", ov._active_pill.text())
        self.assertEqual(ov._task_progress.value(), 50)
        self.assertIn("✓", ov._history_box.toPlainText())
        ov._do_close()
        ov.deleteLater()


if __name__ == "__main__":
    unittest.main()
