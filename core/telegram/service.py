"""core/telegram/service.py — Independent 24/7 Windows background service process
for Black Cyber AI Telegram intelligence monitoring.

Run standalone:
    pythonw -m core.telegram.service
or:
    BlackCyberAI.exe --telegram-service
"""
from __future__ import annotations

import asyncio
import ctypes
from datetime import datetime, timezone
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import signal
import sys
import threading
import time
from typing import Any
from urllib.parse import parse_qs, urlsplit

_APP_ROOT = Path(__file__).resolve().parent.parent.parent
if str(_APP_ROOT) not in sys.path:
    sys.path.insert(0, str(_APP_ROOT))

try:
    from core import tls as _tls
    _tls.install()
except Exception:
    pass

from core.telegram.client import TelegramMonitorEngine
from core.telegram.security import SecretStore, get_data_dir
from core.telegram.storage import TelegramIntelStore, TxtLinkStore

LOG = logging.getLogger("bcai.telegram.service")


def _configure_logging(data_dir: Path) -> None:
    log_path = data_dir / "telegram_service.log"
    root = logging.getLogger("bcai.telegram")
    root.setLevel(logging.INFO)
    if not any(isinstance(h, RotatingFileHandler) for h in root.handlers):
        handler = RotatingFileHandler(
            str(log_path),
            maxBytes=5 * 1024 * 1024,
            backupCount=3,
            encoding="utf-8",
        )
        handler.setFormatter(
            logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
        )
        root.addHandler(handler)


class _SingleInstanceMutex:
    """Process-lifetime single-instance guard scoped to data_dir."""

    def __init__(self, data_dir: Path):
        self._data_dir = data_dir
        self._handle = None
        self._lock_fh = None

    def acquire(self) -> bool:
        tag = hashlib.sha256(str(self._data_dir.resolve()).lower().encode("utf-8")).hexdigest()[:16]
        if sys.platform == "win32":
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            name = f"Local\\BCAI_TelegramMonitor_{tag}"
            handle = kernel32.CreateMutexW(None, False, name)
            err = ctypes.get_last_error()
            if not handle:
                return False
            if err == 183:  # ERROR_ALREADY_EXISTS
                kernel32.CloseHandle(handle)
                return False
            self._handle = handle
            return True

        lock_path = self._data_dir / "service.lock"
        fh = open(lock_path, "a+b")
        try:
            import fcntl
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            self._lock_fh = fh
            return True
        except OSError:
            fh.close()
            return False

    def release(self) -> None:
        if sys.platform == "win32" and self._handle:
            try:
                ctypes.WinDLL("kernel32").CloseHandle(self._handle)
            except Exception:
                pass
            self._handle = None
        if self._lock_fh is not None:
            try:
                self._lock_fh.close()
            except Exception:
                pass
            self._lock_fh = None


def _read_service_config(data_dir: Path) -> dict[str, Any]:
    cfg_path = data_dir / "service_config.json"
    if cfg_path.exists():
        try:
            data = json.loads(cfg_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    # Fallback read from main app non-secret config only when using default data dir
    if not (os.environ.get("BCAI_TELEGRAM_DATA_DIR") or "").strip():
        try:
            from memory.config_manager import get_telegram_monitor_config
            return get_telegram_monitor_config()
        except Exception:
            return {}
    return {}


def write_service_config(data_dir: Path, cfg: dict[str, Any]) -> None:
    cfg_path = data_dir / "service_config.json"
    tmp = cfg_path.with_name(f"{cfg_path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(cfg, indent=2, ensure_ascii=False), encoding="utf-8")
    for attempt in range(15):
        try:
            os.replace(tmp, cfg_path)
            return
        except PermissionError:
            if attempt == 14:
                raise
            time.sleep(0.05)


def configure_destination_persistent(
    data_dir: Path,
    *,
    folder: str,
    filename: str,
    category: str = "general",
    export_pending: bool = True,
    ipc_client: Any = None,
) -> dict[str, Any]:
    """Validate, persist, and push a TXT destination (general, github, or google_drive)."""
    from core.telegram.ipc import TelegramIPCClient

    cat = str(category or "general").strip().lower().replace("-", "_").replace(" ", "_")
    if cat in ("gdrive", "drive"):
        cat = "google_drive"
    if cat not in ("general", "github", "google_drive"):
        raise ValueError(f"Unsupported TXT destination category: {category}")

    probe = TxtLinkStore()
    dest = probe.configure(folder, filename)

    scfg = _read_service_config(data_dir)
    if cat == "github":
        other_f, other_n = scfg.get("gdrive_txt_folder"), scfg.get("gdrive_txt_filename")
        if other_f and other_n:
            other_dest = (Path(other_f) / str(other_n)).resolve()
            if other_dest == dest.resolve():
                raise ValueError("GitHub links and Google Drive links must use separate TXT files.")
        f_key, n_key = "github_txt_folder", "github_txt_filename"
    elif cat == "google_drive":
        other_f, other_n = scfg.get("github_txt_folder"), scfg.get("github_txt_filename")
        if other_f and other_n:
            other_dest = (Path(other_f) / str(other_n)).resolve()
            if other_dest == dest.resolve():
                raise ValueError("Google Drive links and GitHub links must use separate TXT files.")
        f_key, n_key = "gdrive_txt_folder", "gdrive_txt_filename"
    else:
        f_key, n_key = "txt_folder", "txt_filename"

    scfg[f_key] = str(dest.parent)
    scfg[n_key] = dest.name
    write_service_config(data_dir, scfg)

    if not (os.environ.get("BCAI_TELEGRAM_DATA_DIR") or "").strip():
        try:
            from memory.config_manager import save_telegram_monitor_config
            save_telegram_monitor_config(**{f_key: str(dest.parent), n_key: dest.name})
        except Exception:
            pass

    ipc = ipc_client or TelegramIPCClient(data_dir)
    if ipc.is_running():
        return ipc.configure_txt_destination(
            folder=str(dest.parent),
            filename=dest.name,
            export_pending=export_pending,
            category=cat,
        )
    return {
        "ok": True,
        "category": cat,
        "txt_path": str(dest),
        "exported_pending": 0,
        "saved_links": probe.count_links(),
    }


class TelegramBackgroundService:
    """Hosts the independent Telethon monitor loop and authenticated localhost IPC server."""

    def __init__(
        self,
        data_dir: Path | None = None,
        *,
        preferred_port: int = 0,
        client_factory=None,
    ):
        self.data_dir = (data_dir or get_data_dir()).resolve()
        self.data_dir.mkdir(parents=True, exist_ok=True)
        _configure_logging(self.data_dir)

        self.secrets = SecretStore(self.data_dir)
        self.intel = TelegramIntelStore(self.data_dir / "telegram_intel.db")
        self.txt = TxtLinkStore()
        self.github_txt = TxtLinkStore()
        self.gdrive_txt = TxtLinkStore()
        self._ipc_token = self.secrets.get_ipc_token()
        self._preferred_port = int(preferred_port or 0)
        self._started_at = time.monotonic()
        self._started_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")

        self.engine = TelegramMonitorEngine(
            self.secrets,
            self.intel,
            self.txt,
            github_txt_store=self.github_txt,
            gdrive_txt_store=self.gdrive_txt,
            client_factory=client_factory,
        )

        # Load persisted TXT destinations without any hardcoded fallbacks
        scfg = _read_service_config(self.data_dir)
        txt_folder = str(scfg.get("txt_folder") or "").strip()
        txt_filename = str(scfg.get("txt_filename") or "").strip()
        if txt_folder and txt_filename:
            try:
                self.txt.configure(txt_folder, txt_filename)
                LOG.info("Configured TXT destination: %s", self.txt.destination)
            except Exception as exc:
                LOG.error("Failed loading saved TXT destination: %s", exc)
                self.intel.add_alert("error", "TXT_CONFIG_ERROR", f"Saved TXT destination error: {exc}")

        gh_folder = str(scfg.get("github_txt_folder") or "").strip()
        gh_filename = str(scfg.get("github_txt_filename") or "").strip()
        if gh_folder and gh_filename:
            try:
                self.engine.configure_txt_destination(gh_folder, gh_filename, export_pending=False, category="github")
                LOG.info("Configured GitHub TXT destination: %s", self.github_txt.destination)
            except Exception as exc:
                LOG.error("Failed loading saved GitHub TXT destination: %s", exc)
                self.intel.add_alert("error", "GITHUB_TXT_CONFIG_ERROR", f"Saved GitHub TXT destination error: {exc}")

        gd_folder = str(scfg.get("gdrive_txt_folder") or "").strip()
        gd_filename = str(scfg.get("gdrive_txt_filename") or "").strip()
        if gd_folder and gd_filename:
            try:
                self.engine.configure_txt_destination(gd_folder, gd_filename, export_pending=False, category="google_drive")
                LOG.info("Configured Google Drive TXT destination: %s", self.gdrive_txt.destination)
            except Exception as exc:
                LOG.error("Failed loading saved Google Drive TXT destination: %s", exc)
                self.intel.add_alert("error", "GDRIVE_TXT_CONFIG_ERROR", f"Saved Google Drive TXT destination error: {exc}")

        self._loop: asyncio.AbstractEventLoop | None = None
        self._http_server: ThreadingHTTPServer | None = None
        self._http_thread: threading.Thread | None = None
        self._port: int = 0
        self._runtime_path = self.data_dir / "service_runtime.json"
        self._shutdown_requested = threading.Event()

    def _run_coro(self, coro, timeout: float = 45.0) -> Any:
        loop = self._loop
        if loop is None or not loop.is_running():
            raise RuntimeError("Service event loop is not running.")
        fut = asyncio.run_coroutine_threadsafe(coro, loop)
        return fut.result(timeout=timeout)

    def _write_runtime(self) -> None:
        payload = {
            "pid": os.getpid(),
            "host": "127.0.0.1",
            "port": self._port,
            "started_at": self._started_iso,
            "data_dir": str(self.data_dir),
        }
        tmp = self._runtime_path.with_name(f"{self._runtime_path.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        for attempt in range(15):
            try:
                os.replace(tmp, self._runtime_path)
                return
            except PermissionError:
                if attempt == 14:
                    raise
                time.sleep(0.05)

    def _remove_runtime(self) -> None:
        try:
            if self._runtime_path.exists():
                cur = json.loads(self._runtime_path.read_text(encoding="utf-8"))
                if int(cur.get("pid", 0)) == os.getpid():
                    self._runtime_path.unlink(missing_ok=True)
        except Exception:
            pass

    def _start_ipc_server(self) -> None:
        svc = self
        token = self._ipc_token

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format, *args):  # noqa: A002
                pass

            def _authorized(self) -> bool:
                auth = str(self.headers.get("Authorization") or "")
                if not auth.startswith("Bearer "):
                    return False
                sent = auth[7:].strip()
                return hmac.compare_digest(sent.encode("utf-8"), token.encode("utf-8"))

            def _send_json(self, code: int, payload: dict[str, Any]) -> None:
                raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(raw)

            def _read_json(self) -> dict[str, Any]:
                try:
                    length = int(self.headers.get("Content-Length") or 0)
                except ValueError:
                    length = 0
                if length <= 0:
                    return {}
                raw = self.rfile.read(min(length, 2 * 1024 * 1024))
                data = json.loads(raw.decode("utf-8"))
                return data if isinstance(data, dict) else {}

            def do_GET(self):  # noqa: N802
                if not self._authorized():
                    self._send_json(401, {"ok": False, "error": "Unauthorized"})
                    return
                parsed = urlsplit(self.path)
                qs = parse_qs(parsed.query)

                try:
                    if parsed.path == "/health":
                        snap = svc.engine.status_snapshot()
                        self._send_json(200, {
                            "ok": True,
                            "pid": os.getpid(),
                            "port": svc._port,
                            "uptime_s": round(time.monotonic() - svc._started_at, 1),
                            "started_at": svc._started_iso,
                            "data_dir": str(svc.data_dir),
                            "status": snap,
                        })
                        return

                    if parsed.path == "/alerts":
                        limit = int((qs.get("limit") or ["20"])[0])
                        alerts = svc.intel.get_unacknowledged_alerts(limit=limit)
                        if (qs.get("ack") or ["0"])[0] == "1" and alerts:
                            svc.intel.acknowledge_alerts([int(a["id"]) for a in alerts])
                        self._send_json(200, {"ok": True, "alerts": alerts})
                        return

                    if parsed.path == "/history":
                        limit = int((qs.get("limit") or ["30"])[0])
                        self._send_json(200, {
                            "ok": True,
                            "stats": svc.intel.get_stats(
                                github_txt_path=svc.github_txt.destination,
                                gdrive_txt_path=svc.gdrive_txt.destination,
                            ),
                            "links": svc.intel.list_recent_links(limit=limit),
                            "downloads": svc.intel.list_downloads(limit=limit),
                            "messages": svc.intel.search_indexed(limit=limit),
                        })
                        return

                    if parsed.path == "/scan/status":
                        self._send_json(200, {
                            "ok": True,
                            "historical_scan": svc.engine.historical_scan_snapshot(),
                            "chats": svc.intel.list_historical_chats(),
                        })
                        return

                    self._send_json(404, {"ok": False, "error": "Not found"})
                except Exception as exc:
                    self._send_json(500, {"ok": False, "error": str(exc)})

            def do_POST(self):  # noqa: N802
                if not self._authorized():
                    self._send_json(401, {"ok": False, "error": "Unauthorized"})
                    return
                parsed = urlsplit(self.path)
                try:
                    body = self._read_json()
                except Exception:
                    self._send_json(400, {"ok": False, "error": "Invalid JSON"})
                    return

                try:
                    if parsed.path == "/alerts/ack":
                        ids = body.get("ids")
                        svc.intel.acknowledge_alerts(ids if isinstance(ids, list) else None)
                        self._send_json(200, {"ok": True})
                        return

                    if parsed.path == "/config/txt":
                        category = str(body.get("category") or "general").strip().lower()
                        file_path = str(body.get("file_path") or "").strip()
                        folder = str(body.get("folder") or "").strip()
                        filename = str(body.get("filename") or "").strip()
                        if file_path and not (folder and filename):
                            p = Path(os.path.expandvars(file_path)).expanduser()
                            folder = str(p.parent)
                            filename = p.name
                        export_pending = bool(body.get("export_pending", True))
                        res = svc.engine.configure_txt_destination(
                            folder, filename, export_pending=export_pending, category=category
                        )
                        resolved_p = Path(res["txt_path"])
                        cat_key = str(res.get("category") or "general")
                        cfg = _read_service_config(svc.data_dir)
                        if cat_key == "github":
                            cfg["github_txt_folder"] = str(resolved_p.parent)
                            cfg["github_txt_filename"] = resolved_p.name
                            cm_fields = {
                                "github_txt_folder": str(resolved_p.parent),
                                "github_txt_filename": resolved_p.name,
                            }
                        elif cat_key == "google_drive":
                            cfg["gdrive_txt_folder"] = str(resolved_p.parent)
                            cfg["gdrive_txt_filename"] = resolved_p.name
                            cm_fields = {
                                "gdrive_txt_folder": str(resolved_p.parent),
                                "gdrive_txt_filename": resolved_p.name,
                            }
                        else:
                            cfg["txt_folder"] = str(resolved_p.parent)
                            cfg["txt_filename"] = resolved_p.name
                            cm_fields = {
                                "txt_folder": str(resolved_p.parent),
                                "txt_filename": resolved_p.name,
                            }
                        write_service_config(svc.data_dir, cfg)
                        if not (os.environ.get("BCAI_TELEGRAM_DATA_DIR") or "").strip():
                            try:
                                from memory.config_manager import save_telegram_monitor_config
                                save_telegram_monitor_config(**cm_fields)
                            except Exception:
                                pass
                        self._send_json(200, {"ok": True, **res})
                        return

                    if parsed.path == "/scan/start":
                        res = svc._run_coro(
                            svc.engine.start_historical_scan(force=bool(body.get("force", False))),
                            timeout=15.0,
                        )
                        self._send_json(200 if res.get("ok") else 400, res)
                        return

                    if parsed.path == "/scan/pause":
                        res = svc._run_coro(svc.engine.pause_historical_scan(), timeout=15.0)
                        self._send_json(200 if res.get("ok") else 400, res)
                        return

                    if parsed.path == "/scan/resume":
                        res = svc._run_coro(svc.engine.resume_historical_scan(), timeout=15.0)
                        self._send_json(200 if res.get("ok") else 400, res)
                        return

                    if parsed.path == "/auth/start":
                        res = svc._run_coro(
                            svc.engine.start_auth(
                                body.get("api_id", 0),
                                str(body.get("api_hash") or ""),
                                str(body.get("phone") or ""),
                            ),
                            timeout=45.0,
                        )
                        self._send_json(200, {"ok": True, **res})
                        return

                    if parsed.path == "/auth/code":
                        res = svc._run_coro(
                            svc.engine.verify_code(str(body.get("code") or "")),
                            timeout=45.0,
                        )
                        self._send_json(200, {"ok": True, **res})
                        return

                    if parsed.path == "/auth/2fa":
                        res = svc._run_coro(
                            svc.engine.verify_2fa(str(body.get("password") or "")),
                            timeout=45.0,
                        )
                        self._send_json(200, {"ok": True, **res})
                        return

                    if parsed.path == "/auth/logout":
                        res = svc._run_coro(
                            svc.engine.logout(clear_api_creds=bool(body.get("clear_api_creds", False))),
                            timeout=20.0,
                        )
                        self._send_json(200, {"ok": True, **res})
                        return

                    if parsed.path == "/search":
                        res = svc._run_coro(
                            svc.engine.search(
                                query=str(body.get("query") or ""),
                                file_type=str(body.get("file_type") or ""),
                                chat_name=str(body.get("chat_name") or ""),
                                check_links=bool(body.get("check_links", False)),
                                limit=int(body.get("limit") or 20),
                            ),
                            timeout=60.0,
                        )
                        self._send_json(200, {"ok": True, **res})
                        return

                    if parsed.path == "/download":
                        chat_id = body.get("chat_id")
                        msg_id = body.get("message_id")
                        result_id = str(body.get("result_id") or "").strip()
                        if result_id and ":" in result_id and not (chat_id and msg_id):
                            c_s, m_s = result_id.split(":", 1)
                            chat_id = int(c_s)
                            msg_id = int(m_s)
                        res = svc._run_coro(
                            svc.engine.download_file(
                                chat_id=int(chat_id) if chat_id else None,
                                message_id=int(msg_id) if msg_id else None,
                                query=str(body.get("query") or ""),
                                destination_folder=str(body.get("destination_folder") or ""),
                                destination_filename=str(body.get("destination_filename") or ""),
                                overwrite=bool(body.get("overwrite", False)),
                            ),
                            timeout=600.0,
                        )
                        self._send_json(200, res)
                        return

                    if parsed.path == "/shutdown":
                        self._send_json(200, {"ok": True, "stopping": True})
                        svc.request_stop()
                        return

                    self._send_json(404, {"ok": False, "error": "Not found"})
                except ValueError as exc:
                    self._send_json(400, {"ok": False, "error": str(exc)})
                except Exception as exc:
                    self._send_json(500, {"ok": False, "error": str(exc)})

        class _ReuseServer(ThreadingHTTPServer):
            allow_reuse_address = False
            daemon_threads = True

        try:
            srv = _ReuseServer(("127.0.0.1", self._preferred_port), _Handler)
        except OSError:
            srv = _ReuseServer(("127.0.0.1", 0), _Handler)

        self._http_server = srv
        self._port = int(srv.server_address[1])
        self._http_thread = threading.Thread(
            target=srv.serve_forever,
            name="tg-ipc-http",
            daemon=True,
        )
        self._http_thread.start()
        self._write_runtime()
        LOG.info("Telegram IPC server listening on 127.0.0.1:%d (PID %d)", self._port, os.getpid())

    def request_stop(self) -> None:
        self._shutdown_requested.set()
        loop = self._loop
        if loop is not None and loop.is_running():
            try:
                loop.call_soon_threadsafe(self.engine.stop)
            except Exception:
                pass

    async def _run_async(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._start_ipc_server()
        try:
            await self.engine.run_forever()
        finally:
            self._remove_runtime()
            if self._http_server is not None:
                try:
                    self._http_server.shutdown()
                    self._http_server.server_close()
                except Exception:
                    pass
                self._http_server = None
            self.intel.close()

    def run_blocking(self) -> None:
        LOG.info("Starting Black Cyber AI independent Telegram service (data_dir=%s)", self.data_dir)
        try:
            asyncio.run(self._run_async())
        except KeyboardInterrupt:
            pass
        finally:
            self._remove_runtime()
            self.intel.close()
            LOG.info("Black Cyber AI Telegram service stopped.")


def run_service_main() -> int:
    data_dir = get_data_dir()
    _configure_logging(data_dir)
    mutex = _SingleInstanceMutex(data_dir)
    if not mutex.acquire():
        LOG.info("Another Telegram monitor service instance is already active for %s; exiting.", data_dir)
        return 0

    svc = TelegramBackgroundService(data_dir=data_dir)

    def _on_signal(_signum, _frame):
        svc.request_stop()

    for sig_name in ("SIGINT", "SIGTERM", "SIGBREAK"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                signal.signal(sig, _on_signal)
            except Exception:
                pass

    try:
        svc.run_blocking()
        return 0
    finally:
        mutex.release()


if __name__ == "__main__":
    raise SystemExit(run_service_main())
