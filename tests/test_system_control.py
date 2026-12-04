import concurrent.futures
import ctypes
import subprocess
import sys
import threading
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from actions import computer_control as cc
from actions import computer_settings as cs
from actions import open_app as oa
from core import confirm as confirm_gate
from core.action_loader import discover_actions


class _FakeEndpoint:
    def __init__(self, scalar: float = 0.4, muted: int = 0):
        self.scalar = scalar
        self.muted = muted

    def GetMasterVolumeLevelScalar(self) -> float:
        return self.scalar

    def SetMasterVolumeLevelScalar(self, val: float, _ctx) -> None:
        self.scalar = val

    def GetMute(self) -> int:
        return self.muted

    def SetMute(self, val: int, _ctx) -> None:
        self.muted = val


class ComputerSettingsTests(unittest.TestCase):
    def setUp(self):
        confirm_gate.bind(show=lambda *_: None, hide=lambda: None, log=lambda *_: None)
        confirm_gate.resolve(False)

    def tearDown(self):
        confirm_gate.resolve(False)

    def test_with_win_endpoint_handles_mta_thread_and_real_worker(self):
        # Verify real read-only COM query succeeds across MTA-initialized worker thread
        if cs._OS != "Windows":
            self.skipTest("Windows-specific COM test")

        def run_in_mta():
            ole32 = ctypes.windll.ole32
            ole32.CoInitializeEx(None, 0x0)  # COINIT_MULTITHREADED
            try:
                vol = cs.volume_get()
                muted = cs.mute_get()
                return vol, muted
            finally:
                ole32.CoUninitialize()

        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as ex:
            vol, muted = ex.submit(run_in_mta).result(timeout=10)
        self.assertIsNotNone(vol)
        self.assertIn(muted, (True, False))

    def test_volume_set_unmutes_and_verifies_without_key_spam(self):
        fake = _FakeEndpoint(scalar=0.25, muted=1)
        with mock.patch.object(cs, "_OS", "Windows"), \
             mock.patch.object(cs, "_win_endpoint_volume", return_value=fake), \
             mock.patch("comtypes.CoInitialize"), \
             mock.patch("comtypes.CoUninitialize"):
            res = cs.computer_settings({"action": "volume_set", "value": "65"})
        self.assertIn("status=done", res)
        self.assertEqual(fake.muted, 0)
        self.assertAlmostEqual(fake.scalar, 0.65, places=2)

    def test_lock_screen_uses_lockworkstation_and_reports_failure(self):
        user32 = mock.MagicMock()
        user32.LockWorkStation.return_value = 1
        with mock.patch.object(cs, "_OS", "Windows"), \
             mock.patch.object(cs.ctypes, "WinDLL", return_value=user32):
            res = cs.computer_settings({"action": "lock"})
        user32.LockWorkStation.assert_called_once()
        self.assertIn("status=done", res)

        user32.LockWorkStation.return_value = 0
        with mock.patch.object(cs, "_OS", "Windows"), \
             mock.patch.object(cs.ctypes, "WinDLL", return_value=user32), \
             mock.patch.object(cs.ctypes, "get_last_error", return_value=5):
            res_fail = cs.computer_settings({"action": "lock_screen"})
        self.assertIn("status=failed", res_fail)

    def test_sleep_display_uses_nonblocking_sendnotifymessage(self):
        user32 = mock.MagicMock()
        user32.SendNotifyMessageW.return_value = 1
        with mock.patch.object(cs, "_OS", "Windows"), \
             mock.patch.object(cs.ctypes, "WinDLL", return_value=user32):
            res = cs.computer_settings({"action": "sleep_display"})
        user32.SendNotifyMessageW.assert_called_once_with(0xFFFF, 0x0112, 0xF170, 2)
        user32.SendMessageW.assert_not_called()
        self.assertIn("status=done", res)

    def test_open_task_manager_settings_and_explorer(self):
        with mock.patch.object(cs, "_OS", "Windows"), \
             mock.patch.object(cs, "_win_shell_open") as shell_open, \
             mock.patch.object(cs.os, "startfile") as startfile:
            r1 = cs.computer_settings({"action": "task_manager"})
            r2 = cs.computer_settings({"action": "open_settings"})
            r3 = cs.computer_settings({"action": "file_explorer"})
        self.assertIn("status=done", r1)
        self.assertIn("status=done", r2)
        self.assertIn("status=done", r3)
        shell_open.assert_any_call("taskmgr.exe")
        shell_open.assert_any_call("explorer.exe")
        startfile.assert_called_once_with("ms-settings:")

    def test_dark_mode_broadcasts_settingchange(self):
        fake_key = mock.MagicMock()
        user32 = mock.MagicMock()
        with mock.patch.object(cs, "_OS", "Windows"), \
             mock.patch("winreg.CreateKeyEx", return_value=fake_key), \
             mock.patch("winreg.QueryValueEx", return_value=(1, 4)), \
             mock.patch("winreg.SetValueEx") as set_val, \
             mock.patch("winreg.CloseKey") as close_key, \
             mock.patch.object(cs.ctypes, "WinDLL", return_value=user32):
            res = cs.computer_settings({"action": "dark_mode"})
        self.assertIn("status=done", res)
        set_val.assert_any_call(fake_key, "AppsUseLightTheme", 0, mock.ANY, 0)
        set_val.assert_any_call(fake_key, "SystemUsesLightTheme", 0, mock.ANY, 0)
        close_key.assert_called_once_with(fake_key)
        user32.SendMessageTimeoutW.assert_called_once_with(
            0xFFFF, 0x001A, 0, "ImmersiveColorSet", 0x0002, 2000, None
        )

    def test_brightness_set_reports_failure_when_unsupported(self):
        fail_proc = subprocess.CompletedProcess(args=[], returncode=1, stdout="", stderr="Access is denied")
        with mock.patch.object(cs, "_OS", "Windows"), \
             mock.patch.object(cs, "brightness_get", return_value=None), \
             mock.patch.object(cs, "_win_run_ps", return_value=fail_proc), \
             mock.patch.object(cs, "_dxva2_brightness_set", return_value=False):
            res = cs.computer_settings({"action": "brightness_set", "value": "55"})
        self.assertIn("status=failed", res)
        self.assertIn("Access is denied", res)

    def test_detect_action_supports_brightness_description(self):
        detected = cs._detect_action("set brightness to 70")
        self.assertEqual(detected, {"action": "brightness_set", "value": 70})

    def test_toggle_wifi_raises_on_failure_and_succeeds_with_winrt(self):
        ok_proc = subprocess.CompletedProcess(args=[], returncode=0, stdout="WIFI:Off\n", stderr="")
        with mock.patch.object(cs, "_OS", "Windows"), \
             mock.patch.object(cs, "_win_run_ps", return_value=ok_proc):
            cs.toggle_wifi()

        err_proc = subprocess.CompletedProcess(args=[], returncode=1, stdout="", stderr="PermissionDenied")
        with mock.patch.object(cs, "_OS", "Windows"), \
             mock.patch.object(cs, "_win_run_ps", return_value=err_proc):
            with self.assertRaises(RuntimeError):
                cs.toggle_wifi()

    def test_irreversible_synonyms_still_require_confirm_gate(self):
        for alias in ("reboot", "power_off", "wifi"):
            res = cs.computer_settings({"action": alias})
            self.assertIn("[CONFIRMATION_PENDING]", res)
            confirm_gate.resolve(False)

    def test_restart_and_shutdown_check_returncode(self):
        err_proc = subprocess.CompletedProcess(args=[], returncode=1190, stdout="", stderr="Already scheduled")
        with mock.patch.object(cs, "_OS", "Windows"), \
             mock.patch.object(cs.subprocess, "run", return_value=err_proc) as run_mock:
            with self.assertRaises(RuntimeError):
                cs.restart_computer()
            with self.assertRaises(RuntimeError):
                cs.shutdown_computer()
        self.assertEqual(run_mock.call_count, 2)

    def test_close_app_in_computer_settings_never_fakes_done(self):
        res = cs.computer_settings({"action": "close_app"})
        self.assertIn("status=failed", res)

    def test_minimize_uses_showwindow_on_non_self_hwnd(self):
        user32 = mock.MagicMock()
        user32.ShowWindow.return_value = 1
        with mock.patch.object(cs, "_OS", "Windows"), \
             mock.patch.object(cs, "_win_target_hwnd", return_value=12345), \
             mock.patch.object(cs.ctypes, "WinDLL", return_value=user32):
            res = cs.computer_settings({"action": "minimize"})
        user32.ShowWindow.assert_called_once_with(12345, 6)
        self.assertIn("status=done", res)

    def test_press_and_key_accepted_in_computer_settings(self):
        with mock.patch.object(cs, "press_key") as pk:
            r1 = cs.computer_settings({"action": "key", "value": "enter"})
            r2 = cs.computer_settings({"action": "press", "key": "escape"})
        self.assertIn("status=done", r1)
        self.assertIn("status=done", r2)
        pk.assert_any_call("enter")
        pk.assert_any_call("escape")


class ComputerControlTests(unittest.TestCase):
    def test_type_unicode_uses_sendinput_on_windows(self):
        user32 = mock.MagicMock()
        user32.SendInput.return_value = 10
        with mock.patch.object(cc.platform, "system", return_value="Windows"), \
             mock.patch.object(cc.time, "sleep"), \
             mock.patch.object(cc.ctypes, "WinDLL", return_value=user32):
            res = cc.computer_control({"action": "type", "text": "café ₹\nhi"})
        self.assertTrue(res.startswith("Typed:"))
        user32.SendInput.assert_called_once()

    def test_key_hotkey_normalization_and_smart_type_alias(self):
        with mock.patch.object(cc, "pyautogui") as pgui, \
             mock.patch.object(cc, "_PYAUTOGUI", True), \
             mock.patch.object(cc, "_get_os", return_value="windows"):
            r1 = cc.computer_control({"action": "key", "key": "return"})
            r2 = cc.computer_control({"action": "hotkey", "keys": "control+escape"})
            self.assertEqual(r1, "Pressed: enter")
            self.assertEqual(r2, "Hotkey: ctrl+esc")
            pgui.press.assert_called_once_with("enter")
            pgui.hotkey.assert_called_once_with("ctrl", "esc")

        with mock.patch.object(cc, "_smart_type", return_value="Smart-typed: ok") as st:
            r3 = cc.computer_control({"action": "type,smart_type", "text": "ok"})
        self.assertEqual(r3, "Smart-typed: ok")
        st.assert_called_once_with("ok", clear_first=True)

    def test_delegates_settings_action_like_task_manager(self):
        with mock.patch.object(cs, "computer_settings", return_value="status=done wanted=task_manager") as mock_cs:
            res = cc.computer_control({"action": "task_manager"})
        self.assertIn("status=done", res)
        mock_cs.assert_called_once()


class PackagingAndConfirmTests(unittest.TestCase):
    def test_action_discovery_loads_all_core_system_actions(self):
        reg = discover_actions(ROOT / "actions", reserved_names=set(), logger=lambda *_: None)
        names = reg.names()
        for expected in ("computer_settings", "computer_control", "desktop_control", "open_app", "file_controller"):
            self.assertIn(expected, names)

    def test_confirm_gate_integrates_with_web_bridge_routes(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from dashboard.web_bridge import register_routes

        app = FastAPI()

        class _DummyServer:
            _confirm_state = None
            _quiz_state = None
            _media_state = {"kind": ""}
            _backend = None
            broadcasts = []

            async def broadcast(self, msg):
                self.broadcasts.append(msg)

            def broadcast_threadsafe(self, msg):
                self.broadcasts.append(msg)

        srv = _DummyServer()

        def _show(title, detail):
            srv._confirm_state = {"id": "cfm-test", "title": title, "detail": detail}

        def _hide():
            srv._confirm_state = None

        confirm_gate.bind(show=_show, hide=_hide, log=lambda *_: None)
        register_routes(app, srv, lambda _req: True)
        client = TestClient(app)

        out = cs.computer_settings({"action": "restart"})
        self.assertIn("[CONFIRMATION_PENDING]", out)

        active = client.get("/api/state/active").json()
        self.assertIsNotNone(active["confirm"])
        self.assertEqual(active["confirm"]["title"], "Restart this computer")

        resp = client.post("/api/confirm", json={"accepted": False}).json()
        self.assertTrue(resp["ok"])
        self.assertFalse(resp["accepted"])
        self.assertEqual(confirm_gate.pending_title(), "")
        self.assertIn({"type": "confirm_hide"}, srv.broadcasts)

    def test_popen_patch_preserves_create_new_console(self):
        import main
        if cs._OS != "Windows":
            self.skipTest("Windows Popen patch test")
        captured = {}

        def _fake_init(_self, args, **kw):
            captured.update(kw)

        with mock.patch.object(main._OrigPopen, "__init__", _fake_init):
            p1 = object.__new__(main._Popen)
            p1.__init__(["echo"], creationflags=subprocess.CREATE_NEW_CONSOLE)
            self.assertEqual(captured.get("creationflags"), subprocess.CREATE_NEW_CONSOLE)
            captured.clear()
            p2 = object.__new__(main._Popen)
            p2.__init__(["echo"])
            self.assertTrue(captured.get("creationflags", 0) & subprocess.CREATE_NO_WINDOW)

    def test_open_app_console_tool_uses_create_new_console(self):
        with mock.patch.object(oa.shutil, "which", return_value=r"C:\Windows\System32\cmd.exe"), \
             mock.patch.object(oa.subprocess, "Popen") as popen_mock:
            ok = oa._launch_windows("cmd")
        self.assertTrue(ok)
        popen_mock.assert_called_once()
        kwargs = popen_mock.call_args.kwargs
        self.assertEqual(kwargs.get("creationflags"), getattr(subprocess, "CREATE_NEW_CONSOLE", 0))


if __name__ == "__main__":
    unittest.main()
