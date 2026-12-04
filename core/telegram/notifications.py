"""core/telegram/notifications.py — Non-blocking, rate-limited Windows desktop
notifications for independent background service alerts (auth expiry, errors).
"""
from __future__ import annotations

import base64
import html
import subprocess
import sys
import threading
import time

_LOCK = threading.Lock()
_LAST_SENT: dict[str, float] = {}
_COOLDOWN_SECS = 900.0  # 15 minutes per alert key to avoid desktop toast spam


def notify_desktop(title: str, message: str, alert_key: str = "general", force: bool = False) -> bool:
    """Best-effort desktop notification when the main Black Cyber AI window is closed.

    Runs asynchronously on a daemon thread without console flash. Never raises.
    """
    now = time.monotonic()
    with _LOCK:
        prev = _LAST_SENT.get(alert_key, 0.0)
        if not force and (now - prev) < _COOLDOWN_SECS:
            return False
        _LAST_SENT[alert_key] = now

    if sys.platform != "win32":
        return False

    t_safe = html.escape(str(title or "Black Cyber AI")[:80])
    m_safe = html.escape(str(message or "")[:240])

    def _worker():
        ps_script = f"""
$ErrorActionPreference = 'SilentlyContinue'
[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null
[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null
$xml = New-Object Windows.Data.Xml.Dom.XmlDocument
$xml.LoadXml("<toast><visual><binding template='ToastText02'><text id='1'>{t_safe}</text><text id='2'>{m_safe}</text></binding></visual></toast>")
$toast = [Windows.UI.Notifications.ToastNotification]::new($xml)
[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('BlackCyberAI.TelegramMonitor').Show($toast)
"""
        encoded = base64.b64encode(ps_script.encode("utf-16le")).decode("ascii")
        try:
            subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
                capture_output=True,
                timeout=8,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except Exception:
            pass

    threading.Thread(target=_worker, daemon=True, name="tg-desktop-toast").start()
    return True
