"""core/telegram/startup.py — Windows startup registration (Task Scheduler +
HKCU Run fallback) and independent detached process lifecycle management.
"""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
import time
from typing import Any
from xml.sax.saxutils import escape as _xml_escape

import psutil

from core.telegram.ipc import TelegramIPCClient
from core.telegram.security import get_base_dir, get_data_dir

TASK_NAME = "BlackCyberAI_TelegramMonitor"
REG_RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
REG_VALUE_NAME = "BlackCyberAI_TelegramMonitor"

_WIN_HIDE: dict[str, Any] = (
    {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
    if sys.platform == "win32"
    else {}
)


def service_command() -> tuple[str, list[str], Path]:
    """Return (executable, args, working_dir) to launch the Telegram service cleanly."""
    base = get_base_dir()
    if getattr(sys, "frozen", False):
        exe = sys.executable
        return exe, ["--telegram-service"], Path(exe).parent
    py = Path(sys.executable)
    pythonw = py.parent / "pythonw.exe"
    exe = str(pythonw if pythonw.exists() else py)
    return exe, ["-m", "core.telegram.service"], base


def _task_xml(exe: str, args: list[str], work_dir: Path, data_dir: Path | None = None) -> str:
    arg_str = " ".join(args)
    user_id = ""
    domain = os.environ.get("USERDOMAIN", "")
    user = os.environ.get("USERNAME", "")
    if user:
        user_id = f"{domain}\\{user}" if domain else user

    user_line = f"      <UserId>{_xml_escape(user_id)}</UserId>\n" if user_id else ""
    # WorkingDirectory holds base dir; data_dir stays standard %LOCALAPPDATA% unless overridden
    return (
        '<?xml version="1.0" encoding="UTF-16"?>\n'
        '<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">\n'
        '  <RegistrationInfo>\n'
        '    <Description>Black Cyber AI Independent 24/7 Telegram Intelligence Monitor</Description>\n'
        '  </RegistrationInfo>\n'
        '  <Triggers>\n'
        '    <LogonTrigger>\n'
        '      <Enabled>true</Enabled>\n'
        f'{user_line}'
        '    </LogonTrigger>\n'
        '  </Triggers>\n'
        '  <Principals>\n'
        '    <Principal id="Author">\n'
        '      <LogonType>InteractiveToken</LogonType>\n'
        '      <RunLevel>LeastPrivilege</RunLevel>\n'
        '    </Principal>\n'
        '  </Principals>\n'
        '  <Settings>\n'
        '    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>\n'
        '    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>\n'
        '    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>\n'
        '    <AllowHardTerminate>false</AllowHardTerminate>\n'
        '    <StartWhenAvailable>true</StartWhenAvailable>\n'
        '    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>\n'
        '    <IdleSettings>\n'
        '      <StopOnIdleEnd>false</StopOnIdleEnd>\n'
        '      <RestartOnIdle>false</RestartOnIdle>\n'
        '    </IdleSettings>\n'
        '    <AllowStartOnDemand>true</AllowStartOnDemand>\n'
        '    <Enabled>true</Enabled>\n'
        '    <Hidden>true</Hidden>\n'
        '    <RunOnlyIfIdle>false</RunOnlyIfIdle>\n'
        '    <WakeToRun>false</WakeToRun>\n'
        '    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>\n'
        '    <Priority>7</Priority>\n'
        '    <RestartOnFailure>\n'
        '      <Interval>PT1M</Interval>\n'
        '      <Count>999</Count>\n'
        '    </RestartOnFailure>\n'
        '  </Settings>\n'
        '  <Actions Context="Author">\n'
        '    <Exec>\n'
        f'      <Command>{_xml_escape(exe)}</Command>\n'
        f'      <Arguments>{_xml_escape(arg_str)}</Arguments>\n'
        f'      <WorkingDirectory>{_xml_escape(str(work_dir))}</WorkingDirectory>\n'
        '    </Exec>\n'
        '  </Actions>\n'
        '</Task>\n'
    )


def _check_schtasks() -> bool:
    if sys.platform != "win32":
        return False
    try:
        r = subprocess.run(
            ["schtasks", "/Query", "/TN", TASK_NAME],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=6,
            **_WIN_HIDE,
        )
        return r.returncode == 0
    except Exception:
        return False


def _check_registry_run() -> str:
    if sys.platform != "win32":
        return ""
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, REG_RUN_KEY, 0, winreg.KEY_READ) as key:
            val, _ = winreg.QueryValueEx(key, REG_VALUE_NAME)
            return str(val or "")
    except Exception:
        return ""


def get_startup_status() -> dict[str, Any]:
    exe, args, work_dir = service_command()
    cmd_str = f'"{exe}" {" ".join(args)}'
    if sys.platform == "win32":
        ts_ok = _check_schtasks()
        reg_val = _check_registry_run()
        return {
            "installed": bool(ts_ok or reg_val),
            "task_scheduler": ts_ok,
            "registry_run": bool(reg_val),
            "registered_command": reg_val or cmd_str,
            "expected_command": cmd_str,
            "working_dir": str(work_dir),
            "task_name": TASK_NAME,
        }
    if sys.platform == "darwin":
        plist = Path.home() / "Library" / "LaunchAgents" / "com.blackcyberai.telegram_monitor.plist"
        return {"installed": plist.exists(), "expected_command": cmd_str, "working_dir": str(work_dir)}
    desktop = Path.home() / ".config" / "autostart" / "bcai-telegram-monitor.desktop"
    return {"installed": desktop.exists(), "expected_command": cmd_str, "working_dir": str(work_dir)}


def install_windows_startup(data_dir: Path | None = None) -> dict[str, Any]:
    """Configure the independent Telegram monitor to auto-start on Windows logon."""
    exe, args, work_dir = service_command()
    cmd_str = f'"{exe}" {" ".join(args)}'
    d = data_dir or get_data_dir()

    if sys.platform != "win32":
        return {"ok": False, "error": "Windows startup registration is only supported on Windows."}

    ts_ok = False
    ts_err = ""
    xml_path = d / f"{TASK_NAME}.xml"
    try:
        xml_path.write_text(_task_xml(exe, args, work_dir, d), encoding="utf-16")
        res = subprocess.run(
            ["schtasks", "/Create", "/TN", TASK_NAME, "/XML", str(xml_path), "/F"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            **_WIN_HIDE,
        )
        ts_ok = res.returncode == 0
        if not ts_ok:
            ts_err = (res.stderr or res.stdout or "").strip()
    except Exception as exc:
        ts_err = str(exc)
    finally:
        try:
            xml_path.unlink(missing_ok=True)
        except OSError:
            pass

    reg_ok = False
    reg_err = ""
    try:
        import winreg
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, REG_RUN_KEY, 0, winreg.KEY_ALL_ACCESS) as key:
            winreg.SetValueEx(key, REG_VALUE_NAME, 0, winreg.REG_SZ, cmd_str)
        reg_ok = True
    except Exception as exc:
        reg_err = str(exc)

    try:
        from memory.config_manager import save_telegram_monitor_config
        save_telegram_monitor_config(auto_start=bool(ts_ok or reg_ok))
    except Exception:
        pass

    return {
        "ok": bool(ts_ok or reg_ok),
        "task_scheduler": ts_ok,
        "task_scheduler_error": ts_err,
        "registry_run": reg_ok,
        "registry_error": reg_err,
        "command": cmd_str,
        "task_name": TASK_NAME,
    }


def uninstall_windows_startup() -> dict[str, Any]:
    if sys.platform != "win32":
        return {"ok": False, "error": "Windows only"}
    ts_removed = False
    reg_removed = False
    try:
        r = subprocess.run(
            ["schtasks", "/Delete", "/TN", TASK_NAME, "/F"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=8,
            **_WIN_HIDE,
        )
        ts_removed = r.returncode == 0
    except Exception:
        pass

    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, REG_RUN_KEY, 0, winreg.KEY_ALL_ACCESS) as key:
            try:
                winreg.DeleteValue(key, REG_VALUE_NAME)
                reg_removed = True
            except FileNotFoundError:
                reg_removed = True
    except Exception:
        pass

    try:
        from memory.config_manager import save_telegram_monitor_config
        save_telegram_monitor_config(auto_start=False)
    except Exception:
        pass

    return {"ok": True, "task_scheduler_removed": ts_removed, "registry_removed": reg_removed}


def start_service_process(
    data_dir: Path | None = None,
    wait_seconds: float = 8.0,
) -> dict[str, Any]:
    """Ensure the independent Telegram background service is running as a detached process."""
    d = data_dir or get_data_dir()
    ipc = TelegramIPCClient(d)
    if ipc.is_running():
        st = ipc.health()
        return {"ok": True, "already_running": True, "pid": st.get("pid"), "status": st.get("status")}

    exe, args, work_dir = service_command()
    boot_log = d / "telegram_service_boot.log"
    d.mkdir(parents=True, exist_ok=True)
    log_fh = open(boot_log, "a", encoding="utf-8", errors="replace")

    env = os.environ.copy()
    env["BCAI_TELEGRAM_DATA_DIR"] = str(d)

    kwargs: dict[str, Any] = {
        "cwd": str(work_dir),
        "stdin": subprocess.DEVNULL,
        "stdout": log_fh,
        "stderr": log_fh,
        "env": env,
        "close_fds": True,
    }
    if sys.platform == "win32":
        flags = (
            getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
            | getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        )
        kwargs["creationflags"] = flags
    else:
        kwargs["start_new_session"] = True

    try:
        proc = subprocess.Popen([exe, *args], **kwargs)
    finally:
        try:
            log_fh.close()
        except Exception:
            pass

    deadline = time.monotonic() + max(1.0, wait_seconds)
    while time.monotonic() < deadline:
        if ipc.is_running():
            st = ipc.health()
            return {
                "ok": True,
                "already_running": False,
                "pid": st.get("pid") or proc.pid,
                "status": st.get("status"),
            }
        if proc.poll() is not None:
            # Either another instance already owned the mutex or process exited early
            if ipc.is_running():
                st = ipc.health()
                return {"ok": True, "already_running": True, "pid": st.get("pid"), "status": st.get("status")}
            return {
                "ok": False,
                "error": f"Background service exited early with code {proc.returncode}. Check {boot_log}",
            }
        time.sleep(0.15)

    return {"ok": False, "error": f"Timed out waiting for Telegram service IPC startup (pid={proc.pid})."}


def stop_service_process(data_dir: Path | None = None, timeout: float = 8.0) -> dict[str, Any]:
    """Gracefully stop the independent Telegram background service."""
    d = data_dir or get_data_dir()
    ipc = TelegramIPCClient(d)
    rt = ipc.read_runtime()
    if not rt:
        return {"ok": True, "was_running": False}
    pid = int(rt.get("pid") or 0)
    try:
        ipc.shutdown()
    except Exception:
        pass

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not pid or not psutil.pid_exists(pid):
            return {"ok": True, "was_running": True, "stopped": True}
        time.sleep(0.15)

    # Terminate if graceful shutdown timed out
    if pid and psutil.pid_exists(pid):
        try:
            psutil.Process(pid).terminate()
            psutil.Process(pid).wait(timeout=3.0)
        except Exception:
            pass
    return {"ok": True, "was_running": True, "stopped": not (pid and psutil.pid_exists(pid))}
