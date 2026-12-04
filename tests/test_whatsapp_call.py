import asyncio
import json
import numpy as np
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from actions import whatsapp_call as wa_action
from core import whatsapp_call as wc
from core.action_loader import discover_actions
from memory import config_manager as cm


class WhatsAppCallConfigTests(unittest.TestCase):
    def test_config_roundtrip_and_sanitization(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            cfg_file = tmp_dir / "api_keys.json"
            cfg_file.write_text(json.dumps({"gemini_api_key": "x" * 30}), encoding="utf-8")
            with mock.patch.object(cm, "CONFIG_DIR", tmp_dir), \
                 mock.patch.object(cm, "CONFIG_FILE", cfg_file):
                defaults = cm.get_whatsapp_call_config()
                self.assertTrue(defaults["enabled"])
                self.assertFalse(defaults["auto_answer"])
                self.assertEqual(defaults["mode"], "copilot")

                saved = cm.save_whatsapp_call_config(
                    enabled=True,
                    auto_answer=True,
                    mode="auto_responder",
                    loopback_device="Headphones",
                    call_output_device="CABLE Input",
                    capture_mic_during_call=False,
                    persona="Be brief.",
                )
                self.assertEqual(saved["mode"], "auto_responder")
                self.assertTrue(saved["auto_answer"])
                self.assertEqual(saved["call_output_device"], "CABLE Input")
                self.assertFalse(saved["capture_mic_during_call"])

                # Invalid mode keeps existing valid mode
                kept = cm.save_whatsapp_call_config(mode="invalid_mode")
                self.assertEqual(kept["mode"], "auto_responder")


class WhatsAppDetectorAndResamplerTests(unittest.TestCase):
    def test_classify_uia_elements_detects_ringing_active_and_idle(self):
        st, caller, ctype = wc.WhatsAppCallDetector._classify_uia_elements(
            ["WhatsApp", "Incoming voice call", "Dhruva Sharma", "Accept", "Decline"],
            ["IncomingCallTitle", "AcceptButton", "DeclineButton"],
            "WhatsApp",
        )
        self.assertEqual(st, "ringing")
        self.assertEqual(ctype, "voice")
        self.assertEqual(caller, "Dhruva Sharma")

        st2, caller2, ctype2 = wc.WhatsAppCallDetector._classify_uia_elements(
            ["WhatsApp", "Dhruva Sharma", "00:14", "Mute", "End call"],
            ["EndCallButton"],
            "Voice call",
        )
        self.assertEqual(st2, "active")
        self.assertEqual(ctype2, "voice")
        self.assertEqual(caller2, "Dhruva Sharma")

        st3, caller3, _ = wc.WhatsAppCallDetector._classify_uia_elements(
            ["WhatsApp", "Search or start a new chat", "Type a message"],
            ["SearchBox"],
            "WhatsApp",
        )
        self.assertEqual(st3, "idle")
        self.assertEqual(caller3, "")

    def test_resample_mono_to_16k_exact_length(self):
        # 4800 samples at 48 kHz = 0.1s -> 1600 samples at 16 kHz
        t = np.linspace(0.0, 0.1, 4800, endpoint=False)
        tone = (0.5 * np.sin(2.0 * np.pi * 440.0 * t)).astype(np.float32)
        out = wc._resample_mono_to_16k(tone, 48_000)
        self.assertEqual(out.dtype, np.int16)
        self.assertEqual(out.size, 1600)

    def test_live_wasapi_loopback_pipeline_if_windows(self):
        if wc._OS != "Windows":
            self.skipTest("Windows-only WASAPI loopback check")
        import sounddevice as sd

        chunks = []
        errs = []
        cap = wc.WasapiLoopbackCapture(
            on_pcm=lambda data, lvl: chunks.append((len(data), lvl)),
            on_error=errs.append,
        )
        cap.start()
        time.sleep(0.05)
        try:
            sd.play(np.zeros((9600, 1), dtype=np.float32), samplerate=48_000)
            sd.wait()
            time.sleep(0.08)
        finally:
            cap.stop()
        self.assertEqual(errs, [])
        self.assertGreaterEqual(len(chunks), 1)
        self.assertEqual(chunks[0][0], wc._CHUNK_SAMPLES * 2)


class WhatsAppCallAssistantLifecycleTests(unittest.TestCase):
    def test_ringing_to_active_and_auto_answer_lifecycle(self):
        events = []
        prompts = []
        logs = []
        det = mock.MagicMock()
        det.invoke_call_button.return_value = (True, "Invoked 'Accept'")

        with mock.patch("core.whatsapp_call.get_whatsapp_call_config", return_value={
            "enabled": True,
            "auto_answer": False,
            "mode": "copilot",
            "loopback_device": "",
            "call_output_device": "",
            "capture_mic_during_call": True,
            "persona": "",
        }), mock.patch.object(wc, "WasapiLoopbackCapture") as cap_cls:
            cap_inst = mock.MagicMock()
            cap_inst.running = True
            cap_cls.return_value = cap_inst

            asst = wc.WhatsAppCallAssistant(
                detector=det,
                on_state_change=events.append,
                on_prompt=prompts.append,
                on_log=logs.append,
            )

            # 1. Incoming call triggers notification prompt & ringing state
            asst.process_poll_result(("ringing", "Alex", "voice", "whatsapp_desktop", 101, 202, "uia"))
            self.assertEqual(asst.snapshot.status, "ringing")
            self.assertEqual(asst.snapshot.caller, "Alex")
            self.assertFalse(asst.snapshot.assistant_active)
            self.assertTrue(any("[WHATSAPP_CALL_INCOMING]" in p for p in prompts))

            # 2. Answering transitions to active and starts loopback capture
            ok, detail = asst.answer_call(mode="auto_responder")
            self.assertTrue(ok)
            self.assertEqual(asst.snapshot.status, "active")
            self.assertTrue(asst.snapshot.assistant_active)
            self.assertEqual(asst.snapshot.mode, "auto_responder")
            cap_inst.start.assert_called_once()
            self.assertTrue(any("[WHATSAPP_CALL_ACTIVE" in p for p in prompts))

            # 3. Call ends -> idle stops capture cleanly
            asst.process_poll_result(("idle", "", "unknown", "none", 0, 0, ""))
            self.assertEqual(asst.snapshot.status, "idle")
            self.assertFalse(asst.snapshot.assistant_active)
            cap_inst.stop.assert_called()
            self.assertTrue(any("[WHATSAPP_CALL_ENDED]" in p for p in prompts))

    def test_tool_and_web_bridge_endpoints(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from dashboard.web_bridge import register_routes

        reg = discover_actions(ROOT / "actions", reserved_names=set(), logger=lambda *_: None)
        self.assertIn("whatsapp_call", reg.names())

        det = mock.MagicMock()
        det.invoke_call_button.return_value = (True, "Clicked 'Accept'")
        with mock.patch("core.whatsapp_call.get_whatsapp_call_config", return_value={
            "enabled": True,
            "auto_answer": False,
            "mode": "copilot",
            "loopback_device": "",
            "call_output_device": "",
            "capture_mic_during_call": True,
            "persona": "",
        }), mock.patch.object(wc, "WasapiLoopbackCapture") as cap_cls:
            cap_inst = mock.MagicMock()
            cap_inst.running = True
            cap_cls.return_value = cap_inst

            asst = wc.WhatsAppCallAssistant(detector=det)
            wc.attach_assistant(asst)
            try:
                out_start = wa_action.whatsapp_call({"action": "start_assist", "mode": "screen_caller"})
                self.assertIn("status=done", out_start)
                self.assertTrue(asst.snapshot.assistant_active)
                self.assertEqual(asst.snapshot.mode, "screen_caller")

                app = FastAPI()

                class _DummyBackend:
                    _whatsapp_call = asst
                    def plugin_say(self, _txt):
                        pass

                class _DummyServer:
                    _backend = _DummyBackend()
                    _confirm_state = None
                    _quiz_state = None
                    _media_state = {"kind": ""}
                    _whatsapp_call_state = None

                register_routes(app, _DummyServer(), lambda _req: True)
                client = TestClient(app)

                st_res = client.get("/api/whatsapp-call/status").json()
                self.assertTrue(st_res["ok"])
                self.assertTrue(st_res["state"]["assistant_active"])

                act_res = client.post("/api/whatsapp-call/action", json={"action": "stop_assist"}).json()
                self.assertTrue(act_res["ok"])
                self.assertFalse(act_res["state"]["assistant_active"])
            finally:
                wc.attach_assistant(None)
                asst.stop()


if __name__ == "__main__":
    unittest.main()
