"""core/telegram/ipc.py — Authenticated localhost IPC client used by Black Cyber AI
(actions, main loop watcher, GUI overlay, and web bridge) to communicate with the
independent Telegram background monitoring service.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import psutil
import requests

from core.telegram.security import SecretStore, get_data_dir


class TelegramServiceUnavailable(RuntimeError):
    """Raised when the independent Telegram background service is not running."""


class TelegramIPCClient:
    def __init__(self, data_dir: Path | None = None):
        self._dir = data_dir or get_data_dir()
        self._secrets = SecretStore(self._dir)
        self._runtime_path = self._dir / "service_runtime.json"

    def read_runtime(self) -> dict[str, Any] | None:
        if not self._runtime_path.exists():
            return None
        try:
            data = json.loads(self._runtime_path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                return None
            pid = int(data.get("pid") or 0)
            port = int(data.get("port") or 0)
            if pid <= 0 or port <= 0 or not psutil.pid_exists(pid):
                return None
            return data
        except Exception:
            return None

    def is_running(self) -> bool:
        try:
            res = self.health(timeout=1.5)
            return bool(res.get("ok"))
        except Exception:
            return False

    def _request(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        timeout: float = 10.0,
    ) -> dict[str, Any]:
        rt = self.read_runtime()
        if not rt:
            raise TelegramServiceUnavailable("Telegram background monitoring service is not running.")
        port = int(rt["port"])
        token = self._secrets.get_ipc_token()
        url = f"http://127.0.0.1:{port}{path}"
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        }
        try:
            with requests.Session() as sess:
                # Never route localhost 127.0.0.1 IPC through HTTP_PROXY/HTTPS_PROXY
                sess.trust_env = False
                resp = sess.request(
                    method,
                    url,
                    json=payload if method != "GET" else None,
                    headers=headers,
                    proxies={"http": None, "https": None},
                    timeout=timeout,
                )
        except requests.RequestException as exc:
            raise TelegramServiceUnavailable(f"Telegram background service unreachable: {exc}") from exc

        try:
            data = resp.json()
        except Exception:
            data = {"ok": False, "error": f"Invalid response (HTTP {resp.status_code})"}

        if resp.status_code >= 500:
            raise RuntimeError(data.get("error") or f"Service error HTTP {resp.status_code}")
        if resp.status_code == 401:
            raise PermissionError("Telegram service IPC authentication failed.")
        if resp.status_code >= 400 and isinstance(data, dict):
            return {"ok": False, **data}
        return data if isinstance(data, dict) else {"ok": False, "error": "Unexpected IPC payload"}

    def health(self, timeout: float = 2.5) -> dict[str, Any]:
        return self._request("GET", "/health", timeout=timeout)

    def get_alerts(self, ack: bool = False, limit: int = 20) -> list[dict[str, Any]]:
        q = urlencode({"ack": "1" if ack else "0", "limit": int(limit)})
        res = self._request("GET", f"/alerts?{q}", timeout=4.0)
        return list(res.get("alerts") or [])

    def acknowledge_alerts(self, ids: list[int] | None = None) -> dict[str, Any]:
        return self._request("POST", "/alerts/ack", {"ids": ids}, timeout=4.0)

    def history(self, limit: int = 30) -> dict[str, Any]:
        return self._request("GET", f"/history?limit={int(limit)}", timeout=5.0)

    def configure_txt_destination(
        self,
        *,
        folder: str = "",
        filename: str = "",
        file_path: str = "",
        export_pending: bool = True,
        category: str = "general",
    ) -> dict[str, Any]:
        return self._request(
            "POST",
            "/config/txt",
            {
                "folder": folder,
                "filename": filename,
                "file_path": file_path,
                "export_pending": export_pending,
                "category": category,
            },
            timeout=15.0,
        )

    def scan_status(self) -> dict[str, Any]:
        return self._request("GET", "/scan/status", timeout=5.0)

    def scan_start(self, force: bool = False) -> dict[str, Any]:
        return self._request("POST", "/scan/start", {"force": bool(force)}, timeout=20.0)

    def scan_pause(self) -> dict[str, Any]:
        return self._request("POST", "/scan/pause", {}, timeout=15.0)

    def scan_resume(self) -> dict[str, Any]:
        return self._request("POST", "/scan/resume", {}, timeout=20.0)

    def auth_start(self, api_id: int | str, api_hash: str, phone: str) -> dict[str, Any]:
        return self._request(
            "POST",
            "/auth/start",
            {"api_id": api_id, "api_hash": api_hash, "phone": phone},
            timeout=45.0,
        )

    def auth_verify_code(self, code: str) -> dict[str, Any]:
        return self._request("POST", "/auth/code", {"code": code}, timeout=45.0)

    def auth_verify_2fa(self, password: str) -> dict[str, Any]:
        return self._request("POST", "/auth/2fa", {"password": password}, timeout=45.0)

    def auth_logout(self, clear_api_creds: bool = False) -> dict[str, Any]:
        return self._request(
            "POST",
            "/auth/logout",
            {"clear_api_creds": clear_api_creds},
            timeout=20.0,
        )

    def search(
        self,
        *,
        query: str = "",
        file_type: str = "",
        chat_name: str = "",
        check_links: bool = False,
        limit: int = 20,
    ) -> dict[str, Any]:
        return self._request(
            "POST",
            "/search",
            {
                "query": query,
                "file_type": file_type,
                "chat_name": chat_name,
                "check_links": check_links,
                "limit": limit,
            },
            timeout=65.0,
        )

    def download(
        self,
        *,
        chat_id: int | None = None,
        message_id: int | None = None,
        result_id: str = "",
        query: str = "",
        destination_folder: str = "",
        destination_filename: str = "",
        overwrite: bool = False,
    ) -> dict[str, Any]:
        return self._request(
            "POST",
            "/download",
            {
                "chat_id": chat_id,
                "message_id": message_id,
                "result_id": result_id,
                "query": query,
                "destination_folder": destination_folder,
                "destination_filename": destination_filename,
                "overwrite": overwrite,
            },
            timeout=610.0,
        )

    def shutdown(self) -> dict[str, Any]:
        return self._request("POST", "/shutdown", {}, timeout=5.0)
