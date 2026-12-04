import asyncio
import datetime
import sys
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import main as bcai_main


class SleepModeHelperTests(unittest.TestCase):
    def test_parse_go_away_seconds_variants(self):
        self.assertIsNone(bcai_main._parse_go_away_seconds(None))
        self.assertIsNone(bcai_main._parse_go_away_seconds(""))
        self.assertAlmostEqual(bcai_main._parse_go_away_seconds("50s"), 50.0)
        self.assertAlmostEqual(bcai_main._parse_go_away_seconds("12.5s"), 12.5)
        self.assertAlmostEqual(bcai_main._parse_go_away_seconds("1m10s"), 70.0)
        self.assertAlmostEqual(bcai_main._parse_go_away_seconds("500ms"), 0.5)
        self.assertAlmostEqual(
            bcai_main._parse_go_away_seconds(datetime.timedelta(seconds=42)), 42.0
        )
        self.assertAlmostEqual(
            bcai_main._parse_go_away_seconds(SimpleNamespace(seconds=3, nanos=500_000_000)),
            3.5,
        )

    def test_disconnect_ui_state_stays_awake_unless_shutting_down_or_wake_asleep(self):
        # Normal awake session rotating or retrying must NOT show SLEEPING
        self.assertEqual(
            bcai_main._disconnect_ui_state(shutting_down=False, wake_enabled=False, awake=True),
            ("THINKING", "thinking"),
        )
        self.assertEqual(
            bcai_main._disconnect_ui_state(shutting_down=False, wake_enabled=True, awake=True),
            ("THINKING", "thinking"),
        )
        # Wake-word asleep OR shutdown keeps SLEEPING
        self.assertEqual(
            bcai_main._disconnect_ui_state(shutting_down=False, wake_enabled=True, awake=False),
            ("SLEEPING", "sleeping"),
        )
        self.assertEqual(
            bcai_main._disconnect_ui_state(shutting_down=True, wake_enabled=False, awake=True),
            ("SLEEPING", "sleeping"),
        )


def _make_stub_live():
    app = bcai_main.BlackCyberAILive.__new__(bcai_main.BlackCyberAILive)
    app.ui = SimpleNamespace(
        muted=False,
        write_log=lambda *a, **k: None,
        set_state=lambda *a, **k: None,
        stop_camera_stream=lambda: None,
    )
    app._asst_name = "Black Cyber AI"
    app._last_out_logged = ""
    app._session_log = []
    app._dashboard = None
    app._whatsapp_call = None
    app._call_exclusive = False
    app._interrupt_seq = 0
    app._interrupted = False
    app._turn_active = False
    app._tool_active = False
    app._go_away_pending = False
    app._go_away_task = None
    app._turn_done_event = asyncio.Event()
    app._resume_handle = "handle-1"
    app._vision_close_pending = False
    app._vision_busy = False
    app._speaking_lock = threading.Lock()
    app._is_speaking = False
    app._wake_enabled = False
    app._awake = True
    app._wake_detector = None
    app._wake_sleep_timeout = 120.0
    app._last_user_speech = time.monotonic()
    app._shutting_down = False
    app._visemes = SimpleNamespace(reset=lambda: None, feed_text=lambda t: None)
    app.audio_in_queue = asyncio.Queue()
    app._clear_stall = lambda: None
    app._keep_task = lambda t: t
    app._bg_tasks = set()
    return app


class GoAwayAndSleepWatchTests(unittest.IsolatedAsyncioTestCase):
    async def test_go_away_idle_triggers_immediate_reconnect_with_context(self):
        app = _make_stub_live()
        app._loop = asyncio.get_running_loop()
        reconnect_calls = []
        app.request_reconnect = lambda keep_context=True, reason="": reconnect_calls.append(
            (keep_context, reason)
        )

        msg = SimpleNamespace(
            session_resumption_update=SimpleNamespace(resumable=True, new_handle="h2"),
            go_away=SimpleNamespace(time_left="45s"),
            data=None,
            server_content=None,
            tool_call=None,
        )

        class _FakeSession:
            def __init__(self):
                self._sent = False

            async def receive(self):
                if not self._sent:
                    self._sent = True
                    yield msg
                else:
                    await asyncio.sleep(5)

        app.session = _FakeSession()
        task = asyncio.create_task(app._receive_audio())
        await asyncio.sleep(0.05)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

        self.assertEqual(app._resume_handle, "h2")
        self.assertTrue(app._go_away_pending)
        self.assertEqual(reconnect_calls, [(True, "session refresh")])

    async def test_go_away_mid_turn_waits_for_turn_complete(self):
        app = _make_stub_live()
        app._loop = asyncio.get_running_loop()
        app._turn_active = True
        reconnect_calls = []
        app.request_reconnect = lambda keep_context=True, reason="": reconnect_calls.append(
            (keep_context, reason)
        )

        go_msg = SimpleNamespace(
            session_resumption_update=None,
            go_away=SimpleNamespace(time_left="30s"),
            data=None,
            server_content=None,
            tool_call=None,
        )
        done_msg = SimpleNamespace(
            session_resumption_update=None,
            go_away=None,
            data=None,
            server_content=SimpleNamespace(
                input_transcription=None,
                interrupted=False,
                output_transcription=None,
                turn_complete=True,
            ),
            tool_call=None,
        )

        gate = asyncio.Event()

        class _FakeSession:
            async def receive(self):
                yield go_msg
                await gate.wait()
                yield done_msg
                await asyncio.sleep(5)

        app.session = _FakeSession()
        task = asyncio.create_task(app._receive_audio())
        await asyncio.sleep(0.05)
        # While turn is active, must NOT reconnect immediately
        self.assertEqual(reconnect_calls, [])

        # Completing the turn triggers immediate clean reconnect
        gate.set()
        await asyncio.sleep(0.05)
        task.cancel()
        if app._go_away_task is not None and not app._go_away_task.done():
            app._go_away_task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

        self.assertEqual(reconnect_calls, [(True, "session refresh")])

    async def test_sleep_watch_skips_auto_sleep_during_active_whatsapp_call(self):
        app = _make_stub_live()
        app._wake_enabled = True
        app._awake = True
        app._wake_detector = SimpleNamespace(ready=True)
        app._wake_sleep_timeout = 1.0
        app._last_user_speech = time.monotonic() - 200.0
        app._whatsapp_call = SimpleNamespace(snapshot=SimpleNamespace(assistant_active=True))
        slept = []
        app.sleep = lambda reason="timeout": slept.append(reason)

        async def _fast_sleep(_):
            if slept or getattr(app, "_ticks", 0) >= 2:
                raise asyncio.CancelledError
            app._ticks = getattr(app, "_ticks", 0) + 1
            await orig_sleep(0)

        orig_sleep = asyncio.sleep
        with mock.patch.object(bcai_main.asyncio, "sleep", side_effect=_fast_sleep):
            with self.assertRaises(asyncio.CancelledError):
                await app._run_sleep_watch()

        self.assertEqual(slept, [])
        self.assertLess(time.monotonic() - app._last_user_speech, 5.0)


if __name__ == "__main__":
    unittest.main()
