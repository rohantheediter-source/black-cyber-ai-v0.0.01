"""core/telegram/client.py — Official Telegram MTProto user-session monitor,
catch-up checkpoint synchronization, user-directed search, and verified download.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import logging
import os
from pathlib import Path
import re
import time
from typing import Any, Callable
from urllib.parse import urlsplit

from core.telegram.extractor import (
    chat_title_and_type,
    extract_file_metadata,
    extract_links_from_message,
    human_size,
)
from core.telegram.notifications import notify_desktop
from core.telegram.security import (
    SecretStore,
    compute_sha256,
    redact_secrets,
    resolve_user_folder,
    sanitize_filename,
)
from core.telegram.storage import TelegramIntelStore, TxtLinkStore

LOG = logging.getLogger("bcai.telegram.client")

_TG_LINK_RE = re.compile(r"https?://(?:t\.me|telegram\.me)/([A-Za-z0-9_+/]+)(?:/(\d+))?", re.I)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _check_external_url_accessibility(url: str, timeout: float = 5.0) -> dict[str, Any]:
    """Perform a conservative non-downloading HEAD/lightweight check on an external URL.

    Never bypasses authentication, paywalls, or access controls.
    """
    import requests

    try:
        host = (urlsplit(url).hostname or "").lower()
        is_local = host in ("127.0.0.1", "localhost", "::1")
        with requests.Session() as sess:
            if is_local:
                sess.trust_env = False
            req_kw: dict[str, Any] = {
                "allow_redirects": True,
                "timeout": timeout,
                "headers": {"User-Agent": "BlackCyberAI-LinkChecker/1.0"},
            }
            if is_local:
                req_kw["proxies"] = {"http": None, "https": None}
            resp = sess.head(url, **req_kw)
            code = int(resp.status_code)
            if code in (405, 501):
                resp.close()
                resp = sess.get(url, stream=True, **req_kw)
                code = int(resp.status_code)
                resp.close()
        if 200 <= code < 400:
            return {"accessible": True, "status_code": code, "reason": "reachable"}
        if code in (401, 403):
            return {"accessible": False, "status_code": code, "reason": f"access restricted (HTTP {code})"}
        if code in (404, 410):
            return {"accessible": False, "status_code": code, "reason": f"not found or removed (HTTP {code})"}
        return {"accessible": False, "status_code": code, "reason": f"returned HTTP {code}"}
    except Exception as exc:
        return {"accessible": False, "status_code": 0, "reason": f"unreachable ({type(exc).__name__})"}


class TelegramMonitorEngine:
    """Owns the single Telethon user-session client, continuous monitoring loop,
    checkpoint recovery, link TXT export, search, and authorized downloads.
    """

    def __init__(
        self,
        secrets_store: SecretStore,
        intel_store: TelegramIntelStore,
        txt_store: TxtLinkStore,
        *,
        github_txt_store: TxtLinkStore | None = None,
        gdrive_txt_store: TxtLinkStore | None = None,
        client_factory: Callable[..., Any] | None = None,
        on_alert: Callable[[str, str, str], None] | None = None,
        reconnect_initial_delay: float = 2.0,
        historical_batch_size: int = 100,
    ):
        self.secrets = secrets_store
        self.store = intel_store
        self.txt = txt_store
        self.github_txt = github_txt_store or TxtLinkStore()
        self.gdrive_txt = gdrive_txt_store or TxtLinkStore()
        self._client_factory = client_factory
        self._on_alert = on_alert
        self._reconnect_initial_delay = max(0.01, float(reconnect_initial_delay))
        self._hist_batch_size = max(1, int(historical_batch_size))

        self._client: Any = None
        self._stop_event = asyncio.Event()
        self._wake_event = asyncio.Event()
        self._client_lock = asyncio.Lock()
        self._hist_task: asyncio.Task | None = None
        self._hist_paused = False

        # Auth state machine
        self._auth_state = "unconfigured"  # unconfigured | code_sent | needs_2fa | authorized | auth_expired | error
        self._connection_state = "disconnected"  # disconnected | connecting | connected | monitoring | reconnecting | rate_limited | stopped
        self._pending_phone_code_hash = ""
        self._pending_phone = ""
        self._pending_api_id = 0
        self._pending_api_hash = ""

        self._user_info: dict[str, Any] = {}
        self._last_error = ""
        self._last_connected_at = ""
        self._last_event_at = ""
        self._disconnect_since: float | None = None
        self._outage_alerted = False
        self._reconnect_attempt = 0

        # Restore initial auth state from DPAPI store
        creds = self.secrets.get_credentials()
        if creds["api_id"] and creds["api_hash"] and creds["session_string"]:
            self._auth_state = "authorized"

    def _emit_alert(self, level: str, code: str, message: str, desktop_notify: bool = True) -> None:
        safe_msg = redact_secrets(message, [
            self.secrets.get_credentials().get("api_hash", ""),
            self.secrets.get_credentials().get("phone", ""),
        ])
        LOG.warning("[%s] %s: %s", level.upper(), code, safe_msg)
        self.store.add_alert(level, code, safe_msg)
        if desktop_notify:
            notify_desktop(
                "Black Cyber AI — Telegram Monitor",
                safe_msg,
                alert_key=code,
            )
        if self._on_alert is not None:
            try:
                self._on_alert(level, code, safe_msg)
            except Exception:
                pass

    def _build_client(self, api_id: int, api_hash: str, session_string: str) -> Any:
        if self._client_factory is not None:
            return self._client_factory(api_id, api_hash, session_string)
        from telethon import TelegramClient
        from telethon.sessions import StringSession

        return TelegramClient(
            StringSession(session_string or ""),
            int(api_id),
            str(api_hash),
            auto_reconnect=True,
            retry_delay=5,
            connection_retries=5,
            request_retries=5,
            timeout=20,
        )

    def _save_session_string(self) -> None:
        if self._client is None:
            return
        try:
            sess = self._client.session.save()
            if sess:
                self.secrets.update(session_string=sess)
        except Exception as exc:
            LOG.debug("Failed saving Telegram session string: %s", exc)

    def historical_scan_snapshot(self) -> dict[str, Any]:
        raw = self.store.get_historical_scan_state()
        total = int(raw.get("total_chats") or 0)
        done = int(raw.get("chats_scanned") or 0)
        pct = round((done / total) * 100.0, 1) if total > 0 else (100.0 if raw.get("status") == "completed" else 0.0)
        return {
            "status": str(raw.get("status") or "idle"),
            "total_chats": total,
            "chats_scanned": done,
            "messages_scanned": int(raw.get("messages_scanned") or 0),
            "github_links_found": int(raw.get("github_links_found") or 0),
            "gdrive_links_found": int(raw.get("gdrive_links_found") or 0),
            "duplicate_links_skipped": int(raw.get("duplicate_links_skipped") or 0),
            "github_saved_links": self.github_txt.count_links(),
            "gdrive_saved_links": self.gdrive_txt.count_links(),
            "current_chat_id": int(raw.get("current_chat_id") or 0),
            "current_chat_title": str(raw.get("current_chat_title") or ""),
            "progress_pct": pct,
            "started_at": str(raw.get("started_at") or ""),
            "updated_at": str(raw.get("updated_at") or ""),
            "completed_at": str(raw.get("completed_at") or ""),
            "last_error": str(raw.get("last_error") or ""),
        }

    def status_snapshot(self) -> dict[str, Any]:
        creds = self.secrets.get_credentials()
        stats = self.store.get_stats(
            github_txt_path=self.github_txt.destination,
            gdrive_txt_path=self.gdrive_txt.destination,
        )
        txt_path = self.txt.destination
        gh_path = self.github_txt.destination
        gd_path = self.gdrive_txt.destination
        gh_saved = self.github_txt.count_links()
        gd_saved = self.gdrive_txt.count_links()
        stats["github_saved_links"] = gh_saved
        stats["gdrive_saved_links"] = gd_saved
        return {
            "auth_state": self._auth_state,
            "connection_state": self._connection_state,
            "has_credentials": bool(creds["api_id"] and creds["api_hash"]),
            "has_session": bool(creds["session_string"]),
            "user": dict(self._user_info),
            "txt_configured": self.txt.is_configured,
            "txt_path": str(txt_path) if txt_path else "",
            "github_txt_configured": self.github_txt.is_configured,
            "github_txt_path": str(gh_path) if gh_path else "",
            "github_saved_links": gh_saved,
            "gdrive_txt_configured": self.gdrive_txt.is_configured,
            "gdrive_txt_path": str(gd_path) if gd_path else "",
            "gdrive_saved_links": gd_saved,
            "historical_scan": self.historical_scan_snapshot(),
            "last_error": self._last_error,
            "last_connected_at": self._last_connected_at,
            "last_event_at": self._last_event_at,
            "stats": stats,
        }

    # ── Authentication Flow (Official User Session) ──────────────────────────

    async def start_auth(self, api_id: int | str, api_hash: str, phone: str) -> dict[str, Any]:
        try:
            api_id_int = int(str(api_id).strip())
        except (TypeError, ValueError):
            raise ValueError("api_id must be a valid integer from my.telegram.org.")
        api_hash_clean = str(api_hash or "").strip()
        phone_clean = str(phone or "").strip()
        if api_id_int <= 0 or len(api_hash_clean) < 10:
            raise ValueError("Valid Telegram api_id and api_hash are required.")
        if not phone_clean:
            raise ValueError("Telegram phone number (with country code, e.g. +1...) is required.")

        async with self._client_lock:
            await self._disconnect_client_locked()
            creds = self.secrets.get_credentials()
            reuse_session = (
                creds["session_string"]
                if (creds["api_id"] == api_id_int and creds["api_hash"] == api_hash_clean and creds["phone"] == phone_clean)
                else ""
            )
            self.secrets.update(api_id=api_id_int, api_hash=api_hash_clean, phone=phone_clean)
            client = self._build_client(api_id_int, api_hash_clean, reuse_session)
            await client.connect()
            self._client = client

            if await client.is_user_authorized():
                me = await client.get_me()
                self._user_info = self._safe_user_info(me)
                self._auth_state = "authorized"
                self._connection_state = "connected"
                self._last_error = ""
                self._last_connected_at = _utc_now_iso()
                self._save_session_string()
                self._wake_event.set()
                return {"status": "authorized", "user": self._user_info}

            sent = await client.send_code_request(phone_clean)
            self._pending_api_id = api_id_int
            self._pending_api_hash = api_hash_clean
            self._pending_phone = phone_clean
            self._pending_phone_code_hash = str(getattr(sent, "phone_code_hash", "") or "")
            self._auth_state = "code_sent"
            self._last_error = ""
            return {"status": "code_sent", "message": "Verification code sent to your Telegram account."}

    async def verify_code(self, code: str) -> dict[str, Any]:
        code_clean = re.sub(r"\s+", "", str(code or "").strip())
        if not code_clean:
            raise ValueError("Verification code is required.")

        async with self._client_lock:
            if self._client is None:
                raise RuntimeError("No active login session. Start authentication first.")
            from telethon.errors import SessionPasswordNeededError

            try:
                await self._client.sign_in(
                    phone=self._pending_phone or self.secrets.get_credentials()["phone"],
                    code=code_clean,
                    phone_code_hash=self._pending_phone_code_hash,
                )
            except SessionPasswordNeededError:
                self._auth_state = "needs_2fa"
                return {
                    "status": "needs_2fa",
                    "message": "Two-step verification password is enabled on this Telegram account.",
                }

            me = await self._client.get_me()
            self._user_info = self._safe_user_info(me)
            self._auth_state = "authorized"
            self._connection_state = "connected"
            self._last_error = ""
            self._last_connected_at = _utc_now_iso()
            self._save_session_string()
            self._wake_event.set()
            return {"status": "authorized", "user": self._user_info}

    async def verify_2fa(self, password: str) -> dict[str, Any]:
        pw = str(password or "")
        if not pw:
            raise ValueError("Two-step verification password is required.")
        async with self._client_lock:
            if self._client is None:
                raise RuntimeError("No active login session. Start authentication first.")
            await self._client.sign_in(password=pw)
            me = await self._client.get_me()
            self._user_info = self._safe_user_info(me)
            self._auth_state = "authorized"
            self._connection_state = "connected"
            self._last_error = ""
            self._last_connected_at = _utc_now_iso()
            self._save_session_string()
            self._wake_event.set()
            return {"status": "authorized", "user": self._user_info}

    async def logout(self, clear_api_creds: bool = False) -> dict[str, Any]:
        async with self._client_lock:
            if self._client is not None:
                try:
                    await self._client.log_out()
                except Exception:
                    pass
                await self._disconnect_client_locked()
            self.secrets.clear_session(clear_api_creds=clear_api_creds)
            self._user_info = {}
            self._auth_state = "unconfigured"
            self._connection_state = "disconnected"
            self._last_error = ""
            return {"status": "logged_out"}

    @staticmethod
    def _safe_user_info(me: Any) -> dict[str, Any]:
        if me is None:
            return {}
        return {
            "id": int(getattr(me, "id", 0) or 0),
            "first_name": str(getattr(me, "first_name", "") or ""),
            "username": str(getattr(me, "username", "") or ""),
        }

    # ── TXT Destination Configuration ────────────────────────────────────────

    def configure_txt_destination(
        self,
        folder: str,
        filename: str,
        export_pending: bool = True,
        category: str = "general",
    ) -> dict[str, Any]:
        cat = str(category or "general").strip().lower().replace("-", "_").replace(" ", "_")
        if cat in ("gdrive", "drive"):
            cat = "google_drive"
        if cat not in ("general", "github", "google_drive"):
            raise ValueError(f"Unsupported TXT destination category: {category}")

        if cat == "github":
            store = self.github_txt
            domain_filter: tuple[str, ...] | None = ("github",)
            other_dest = self.gdrive_txt.destination
        elif cat == "google_drive":
            store = self.gdrive_txt
            domain_filter = ("google_drive",)
            other_dest = self.github_txt.destination
        else:
            store = self.txt
            domain_filter = None
            other_dest = None

        prev_path = store.destination
        # Validate target before mutating stored reference
        probe = TxtLinkStore()
        candidate = probe.configure(folder, filename)
        if other_dest is not None and candidate.resolve() == other_dest.resolve():
            raise ValueError("GitHub and Google Drive must use separate TXT destination files so categories never mix.")

        target = store.configure(folder, filename)
        exported_pending = 0
        # Only flush pre-existing unexported links of matching category on initial configuration
        if export_pending and prev_path is None:
            pending = self.store.get_unexported_links(target, domain_types=domain_filter)
            if pending:
                res = store.append_links(pending)
                if res.get("error"):
                    self._emit_alert("error", "TXT_WRITE_ERROR", f"Failed writing TXT file '{target}': {res['error']}")
                    raise OSError(res["error"])
                written = res.get("written") or []
                self.store.mark_exported(target, written)
                exported_pending = len(written)
        return {
            "category": cat,
            "txt_path": str(target),
            "exported_pending": exported_pending,
            "saved_links": store.count_links(),
        }

    # ── Message Processing & Link Extraction ─────────────────────────────────

    def _route_links_to_stores(
        self,
        links: list[dict[str, str]],
        newly_seen: list[dict[str, str]],
    ) -> dict[str, Any]:
        """Write extracted URLs strictly to matching category TXT files with dedup."""
        newly_urls = {item["url"] for item in newly_seen}
        written_urls: list[str] = []
        gh_new = 0
        gd_new = 0
        dups = 0

        github_urls = [item["url"] for item in links if item.get("category") == "github"]
        gdrive_urls = [item["url"] for item in links if item.get("category") == "google_drive"]
        all_urls = [item["url"] for item in links]

        if github_urls:
            if self.github_txt.is_configured:
                res_gh = self.github_txt.append_links(github_urls)
                if res_gh.get("error"):
                    self._emit_alert(
                        "error",
                        "GITHUB_TXT_WRITE_ERROR",
                        f"Could not write GitHub links to '{self.github_txt.destination}': {res_gh['error']}",
                    )
                else:
                    w_gh = list(res_gh.get("written") or [])
                    if w_gh and self.github_txt.destination is not None:
                        self.store.mark_exported(self.github_txt.destination, w_gh)
                    gh_new = len(w_gh)
                    dups += int(res_gh.get("skipped_duplicate") or 0)
                    written_urls.extend(w_gh)
            else:
                for u in github_urls:
                    if u in newly_urls:
                        gh_new += 1
                    else:
                        dups += 1

        if gdrive_urls:
            if self.gdrive_txt.is_configured:
                res_gd = self.gdrive_txt.append_links(gdrive_urls)
                if res_gd.get("error"):
                    self._emit_alert(
                        "error",
                        "GDRIVE_TXT_WRITE_ERROR",
                        f"Could not write Google Drive links to '{self.gdrive_txt.destination}': {res_gd['error']}",
                    )
                else:
                    w_gd = list(res_gd.get("written") or [])
                    if w_gd and self.gdrive_txt.destination is not None:
                        self.store.mark_exported(self.gdrive_txt.destination, w_gd)
                    gd_new = len(w_gd)
                    dups += int(res_gd.get("skipped_duplicate") or 0)
                    written_urls.extend(w_gd)
            else:
                for u in gdrive_urls:
                    if u in newly_urls:
                        gd_new += 1
                    else:
                        dups += 1

        # Count duplicates among other URLs when neither legacy nor category files handled them
        for item in links:
            if item.get("category") not in ("github", "google_drive") and item["url"] not in newly_urls:
                dups += 1

        if all_urls and self.txt.is_configured:
            res = self.txt.append_links(all_urls)
            if res.get("error"):
                self._emit_alert(
                    "error",
                    "TXT_WRITE_ERROR",
                    f"Could not write extracted links to '{self.txt.destination}': {res['error']}",
                )
            else:
                w_all = list(res.get("written") or [])
                if w_all and self.txt.destination is not None:
                    self.store.mark_exported(self.txt.destination, w_all)
                for u in w_all:
                    if u not in written_urls:
                        written_urls.append(u)

        return {
            "written_urls": written_urls,
            "github_new": gh_new,
            "gdrive_new": gd_new,
            "duplicates_skipped": dups,
        }

    async def _process_message(self, message: Any, chat: Any = None, update_checkpoint: bool = True) -> dict[str, Any]:
        chat_id = int(getattr(message, "chat_id", None) or getattr(chat, "id", 0) or 0)
        msg_id = int(getattr(message, "id", 0) or 0)
        if not chat_id or not msg_id:
            return {"processed": False, "new_links": [], "github_new": 0, "gdrive_new": 0, "duplicates_skipped": 0}

        if chat is None:
            try:
                chat = await message.get_chat()
            except Exception:
                chat = None

        chat_title, chat_type = chat_title_and_type(chat, chat_id)
        links = extract_links_from_message(message)
        file_meta = extract_file_metadata(message, chat=chat)

        msg_date = getattr(message, "date", None)
        date_iso = msg_date.isoformat() if hasattr(msg_date, "isoformat") else str(msg_date or _utc_now_iso())
        snippet = str(getattr(message, "raw_text", None) or getattr(message, "message", None) or getattr(message, "text", None) or "").strip()

        entry = {
            "chat_id": chat_id,
            "message_id": msg_id,
            "chat_title": chat_title,
            "chat_type": chat_type,
            "message_date": date_iso,
            "text_snippet": snippet[:1500],
            "has_file": file_meta["has_file"],
            "file_name": file_meta["file_name"],
            "file_ext": file_meta["file_ext"],
            "mime_type": file_meta["mime_type"],
            "file_size": file_meta["file_size"],
            "file_unique_id": file_meta["file_unique_id"],
            "links": [item["url"] for item in links],
            "protected_content": file_meta["protected_content"],
        }
        self.store.record_message(entry)

        newly_seen = self.store.record_links(links, chat_id=chat_id, message_id=msg_id)
        new_urls = [item["url"] for item in newly_seen]
        routed = self._route_links_to_stores(links, newly_seen)

        if update_checkpoint:
            self.store.update_checkpoint(chat_id, msg_id, chat_title=chat_title, chat_type=chat_type)

        self._last_event_at = _utc_now_iso()
        return {
            "processed": True,
            "new_links": new_urls,
            "written_links": routed["written_urls"],
            "github_new": routed["github_new"],
            "gdrive_new": routed["gdrive_new"],
            "duplicates_skipped": routed["duplicates_skipped"],
            "has_file": file_meta["has_file"],
        }

    # ── Continuous Monitoring & Catch-Up Loop ────────────────────────────────

    async def _disconnect_client_locked(self) -> None:
        if self._client is not None:
            try:
                await self._client.disconnect()
            except Exception:
                pass
            self._client = None

    def _register_event_handlers(self, client: Any) -> None:
        from telethon import events

        @client.on(events.NewMessage())
        async def _on_new_message(event):
            try:
                msg = getattr(event, "message", event)
                chat = None
                try:
                    chat = await event.get_chat()
                except Exception:
                    pass
                await self._process_message(msg, chat=chat, update_checkpoint=True)
            except Exception as exc:
                LOG.exception("Error processing NewMessage event: %s", exc)

        @client.on(events.MessageEdited())
        async def _on_edited_message(event):
            try:
                msg = getattr(event, "message", event)
                chat = None
                try:
                    chat = await event.get_chat()
                except Exception:
                    pass
                await self._process_message(msg, chat=chat, update_checkpoint=False)
            except Exception as exc:
                LOG.exception("Error processing MessageEdited event: %s", exc)

    async def catch_up_dialogs(self, client: Any, max_per_dialog: int = 200) -> dict[str, int]:
        """Synchronize missed messages since the last checkpoint per accessible dialog."""
        from telethon.errors import FloodWaitError

        synced_chats = 0
        synced_messages = 0
        extracted_links = 0

        async for dialog in client.iter_dialogs():
            if self._stop_event.is_set():
                break
            entity = getattr(dialog, "entity", None)
            chat_id = int(getattr(dialog, "id", 0) or getattr(entity, "id", 0) or 0)
            if not chat_id:
                continue
            chat_title, chat_type = chat_title_and_type(entity, chat_id)
            top_msg = getattr(dialog, "message", None)
            top_id = int(getattr(top_msg, "id", 0) or 0)

            ckpt = self.store.get_checkpoint(chat_id)
            if ckpt <= 0:
                # First-time baseline: record current latest message ID without flooding TXT with historical links
                if top_id > 0:
                    self.store.update_checkpoint(chat_id, top_id, chat_title=chat_title, chat_type=chat_type)
                    synced_chats += 1
                continue

            if top_id > 0 and top_id <= ckpt:
                continue

            try:
                async for msg in client.iter_messages(
                    entity,
                    min_id=ckpt,
                    reverse=True,
                    limit=max_per_dialog,
                ):
                    if self._stop_event.is_set():
                        break
                    res = await self._process_message(msg, chat=entity, update_checkpoint=True)
                    if res.get("processed"):
                        synced_messages += 1
                        extracted_links += len(res.get("written_links") or res.get("new_links") or [])
                synced_chats += 1
            except FloodWaitError as fw:
                wait_s = max(1, int(getattr(fw, "seconds", 5))) + 1
                LOG.warning("Telegram rate limit (FloodWait) during catch-up: waiting %ss", wait_s)
                self._connection_state = "rate_limited"
                await asyncio.sleep(min(wait_s, 120))
                self._connection_state = "monitoring"
            except Exception as exc:
                LOG.debug("Catch-up skipped for chat %s: %s", chat_id, exc)

        return {
            "synced_chats": synced_chats,
            "synced_messages": synced_messages,
            "extracted_links": extracted_links,
        }

    def _is_auth_error(self, exc: BaseException) -> bool:
        names = (
            "AuthKeyUnregisteredError",
            "AuthKeyInvalidError",
            "SessionRevokedError",
            "SessionExpiredError",
            "UserDeactivatedBanError",
            "UserDeactivatedError",
            "UnauthorizedError",
        )
        return type(exc).__name__ in names

    async def run_forever(self) -> None:
        """Main continuous monitoring loop with automatic reconnection & checkpoint catch-up."""
        self._stop_event.clear()
        backoff = self._reconnect_initial_delay

        while not self._stop_event.is_set():
            creds = self.secrets.get_credentials()
            if not (creds["api_id"] and creds["api_hash"] and creds["session_string"]):
                if self._auth_state not in ("code_sent", "needs_2fa", "auth_expired"):
                    self._auth_state = "unconfigured"
                self._connection_state = "disconnected"
                self._wake_event.clear()
                try:
                    await asyncio.wait_for(self._wake_event.wait(), timeout=5.0)
                except asyncio.TimeoutError:
                    pass
                continue

            if self._auth_state == "auth_expired":
                self._connection_state = "disconnected"
                self._wake_event.clear()
                try:
                    await asyncio.wait_for(self._wake_event.wait(), timeout=10.0)
                except asyncio.TimeoutError:
                    pass
                continue

            try:
                async with self._client_lock:
                    if self._client is None:
                        self._connection_state = "connecting"
                        client = self._build_client(creds["api_id"], creds["api_hash"], creds["session_string"])
                        self._register_event_handlers(client)
                        await client.connect()
                        self._client = client
                    else:
                        client = self._client
                        if not client.is_connected():
                            self._connection_state = "connecting"
                            await client.connect()

                    if not await client.is_user_authorized():
                        self._auth_state = "auth_expired"
                        self._connection_state = "disconnected"
                        self._last_error = "Telegram session authorization expired or was revoked."
                        self._emit_alert(
                            "error",
                            "AUTH_EXPIRED",
                            "Telegram monitoring session expired. Please re-authenticate in Black Cyber AI.",
                        )
                        await self._disconnect_client_locked()
                        continue

                    me = await client.get_me()
                    self._user_info = self._safe_user_info(me)
                    self._auth_state = "authorized"
                    self._connection_state = "monitoring"
                    self._last_connected_at = _utc_now_iso()
                    self._last_error = ""
                    self._disconnect_since = None
                    self._outage_alerted = False
                    self._reconnect_attempt = 0
                    backoff = self._reconnect_initial_delay
                    self._save_session_string()

                # Catch up any messages received while PC was off or internet was down
                await self.catch_up_dialogs(client)

                # Resume an interrupted historical backfill ONLY if it was actively running
                hist_state = self.store.get_historical_scan_state()
                if (
                    hist_state.get("status") == "running"
                    and not self._hist_paused
                    and (self._hist_task is None or self._hist_task.done())
                ):
                    self._hist_task = asyncio.create_task(self._run_historical_scan_loop())

                # Run until disconnected or periodic catch-up tick / stop requested
                await self._monitor_until_disconnect(client)

            except asyncio.CancelledError:
                break
            except Exception as exc:
                if self._is_auth_error(exc):
                    self._auth_state = "auth_expired"
                    self._connection_state = "disconnected"
                    self._last_error = f"Telegram authentication expired: {type(exc).__name__}"
                    self._emit_alert(
                        "error",
                        "AUTH_EXPIRED",
                        f"Telegram authentication expired ({type(exc).__name__}). Re-authentication required.",
                    )
                    async with self._client_lock:
                        await self._disconnect_client_locked()
                    continue

                err_text = f"{type(exc).__name__}: {exc}"
                self._last_error = err_text
                self._connection_state = "reconnecting"
                self._reconnect_attempt += 1
                if self._disconnect_since is None:
                    self._disconnect_since = time.monotonic()
                elif not self._outage_alerted and (time.monotonic() - self._disconnect_since) >= 300.0:
                    self._outage_alerted = True
                    self._emit_alert(
                        "warning",
                        "CONNECTION_OUTAGE",
                        f"Telegram monitor has been unable to reconnect for >5 minutes: {err_text}",
                    )
                LOG.warning("Telegram connection interrupted (%s). Reconnecting in %.1fs...", err_text, backoff)
                async with self._client_lock:
                    await self._disconnect_client_locked()
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=backoff)
                except asyncio.TimeoutError:
                    pass
                backoff = min(60.0, backoff * 1.8)

        self._connection_state = "stopped"
        async with self._client_lock:
            await self._disconnect_client_locked()

    async def _monitor_until_disconnect(self, client: Any) -> None:
        """Keep client active, run periodic catch-up sweeps, and wake on stop/logout."""
        run_task = asyncio.create_task(client.run_until_disconnected())
        stop_task = asyncio.create_task(self._stop_event.wait())
        last_sweep = time.monotonic()

        try:
            while not self._stop_event.is_set():
                if run_task.done():
                    exc = run_task.exception()
                    if exc is not None:
                        raise exc
                    raise ConnectionError("Telegram client disconnected")

                if (time.monotonic() - last_sweep) >= 300.0:
                    last_sweep = time.monotonic()
                    if client.is_connected():
                        await self.catch_up_dialogs(client, max_per_dialog=100)

                done, _ = await asyncio.wait(
                    {run_task, stop_task},
                    timeout=5.0,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if stop_task in done:
                    break
                if run_task in done:
                    exc = run_task.exception()
                    if exc is not None:
                        raise exc
                    raise ConnectionError("Telegram client disconnected")
        finally:
            for t in (run_task, stop_task):
                if not t.done():
                    t.cancel()
                    try:
                        await t
                    except BaseException:
                        pass

    def stop(self) -> None:
        self._stop_event.set()
        self._wake_event.set()

    # ── Full Historical Telegram Scan (Paginated + Pause/Resume + Restart-Safe) ──

    async def start_historical_scan(self, force: bool = False) -> dict[str, Any]:
        if self._auth_state != "authorized" or self._client is None:
            return {
                "ok": False,
                "error": "Telegram user session must be authorized before starting historical scan.",
                "historical_scan": self.historical_scan_snapshot(),
            }
        if not (self.github_txt.is_configured or self.gdrive_txt.is_configured or self.txt.is_configured):
            return {
                "ok": False,
                "error": "Configure at least one valid TXT destination (GitHub and/or Google Drive) before scanning.",
                "historical_scan": self.historical_scan_snapshot(),
            }

        cur = self.store.get_historical_scan_state()
        cur_status = str(cur.get("status") or "idle")

        if cur_status == "completed" and not force:
            return {
                "ok": True,
                "already_completed": True,
                "historical_scan": self.historical_scan_snapshot(),
                "message": "Historical scan already completed across accessible chats.",
            }

        if cur_status == "running" and self._hist_task is not None and not self._hist_task.done():
            self._hist_paused = False
            return {
                "ok": True,
                "already_running": True,
                "historical_scan": self.historical_scan_snapshot(),
            }

        if force:
            self.store.reset_historical_scan()
            cur = self.store.get_historical_scan_state()

        self._hist_paused = False
        update_fields: dict[str, Any] = {"status": "running", "last_error": "", "completed_at": ""}
        if not cur.get("started_at"):
            update_fields["started_at"] = _utc_now_iso()
        self.store.update_historical_scan_state(**update_fields)
        self._hist_task = asyncio.create_task(self._run_historical_scan_loop())
        return {
            "ok": True,
            "started": True,
            "historical_scan": self.historical_scan_snapshot(),
        }

    async def pause_historical_scan(self) -> dict[str, Any]:
        cur = self.store.get_historical_scan_state()
        if cur.get("status") in ("completed", "idle"):
            return {
                "ok": True,
                "historical_scan": self.historical_scan_snapshot(),
                "message": f"Historical scan is already {cur.get('status')}.",
            }
        self._hist_paused = True
        self.store.update_historical_scan_state(status="paused")
        task = self._hist_task
        if task is not None and not task.done():
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=2.0)
            except Exception:
                pass
        return {
            "ok": True,
            "paused": True,
            "historical_scan": self.historical_scan_snapshot(),
        }

    async def resume_historical_scan(self) -> dict[str, Any]:
        if self._auth_state != "authorized" or self._client is None:
            return {
                "ok": False,
                "error": "Telegram user session is not authorized.",
                "historical_scan": self.historical_scan_snapshot(),
            }
        if not (self.github_txt.is_configured or self.gdrive_txt.is_configured or self.txt.is_configured):
            return {
                "ok": False,
                "error": "Configure GitHub and/or Google Drive TXT destination before resuming scan.",
                "historical_scan": self.historical_scan_snapshot(),
            }
        cur = self.store.get_historical_scan_state()
        if cur.get("status") == "completed":
            return {
                "ok": True,
                "already_completed": True,
                "historical_scan": self.historical_scan_snapshot(),
            }
        return await self.start_historical_scan(force=False)

    async def _run_historical_scan_loop(self) -> None:
        from telethon.errors import FloodWaitError

        client = self._client
        if client is None or self._auth_state != "authorized":
            return

        try:
            dialogs: list[tuple[int, str, str, Any, int]] = []
            async for dlg in client.iter_dialogs():
                if self._stop_event.is_set() or self._hist_paused:
                    break
                entity = getattr(dlg, "entity", None)
                cid = int(getattr(dlg, "id", 0) or getattr(entity, "id", 0) or 0)
                if not cid:
                    continue
                ctitle, ctype = chat_title_and_type(entity, cid)
                top_msg = getattr(dlg, "message", None)
                top_id = int(getattr(top_msg, "id", 0) or 0)
                dialogs.append((cid, ctitle, ctype, entity, top_id))
                existing_chat = self.store.get_historical_chat(cid)
                if existing_chat is None:
                    self.store.upsert_historical_chat(
                        cid,
                        ctitle,
                        ctype,
                        status="pending",
                        highest_msg_id=top_id,
                        cursor_msg_id=0,
                    )
                else:
                    self.store.upsert_historical_chat(cid, ctitle, ctype)

            if self._stop_event.is_set() or self._hist_paused:
                return

            all_chats = self.store.list_historical_chats()
            total_chats = max(len(dialogs), len(all_chats))
            chats_done = sum(1 for c in all_chats if c.get("status") in ("completed", "restricted"))
            self.store.update_historical_scan_state(total_chats=total_chats, chats_scanned=chats_done)

            for cid, ctitle, ctype, entity, _top_id in dialogs:
                if self._stop_event.is_set() or self._hist_paused:
                    break

                prog = self.store.get_historical_chat(cid) or {}
                if prog.get("status") in ("completed", "restricted"):
                    continue

                self.store.upsert_historical_chat(cid, ctitle, ctype, status="scanning", last_error="")
                self.store.update_historical_scan_state(current_chat_id=cid, current_chat_title=ctitle)
                cursor = int(prog.get("cursor_msg_id") or 0)

                while not (self._stop_event.is_set() or self._hist_paused):
                    if client is None or not client.is_connected() or self._auth_state != "authorized":
                        return

                    batch: list[Any] = []
                    try:
                        async for msg in client.iter_messages(
                            entity,
                            offset_id=cursor,
                            limit=self._hist_batch_size,
                        ):
                            batch.append(msg)
                    except Exception as exc:
                        ename = type(exc).__name__
                        if ename == "FloodWaitError":
                            raw_sec = int(getattr(exc, "seconds", 5))
                            wait_s = max(1, raw_sec) + 1 if raw_sec > 0 else 0
                            LOG.warning("Historical scan FloodWait (%ss) on chat %s", raw_sec, ctitle)
                            self.store.update_historical_scan_state(last_error=f"Rate-limited (FloodWait {raw_sec}s)")
                            if wait_s == 0:
                                await asyncio.sleep(0.02)
                            else:
                                for _ in range(min(wait_s, 120)):
                                    if self._stop_event.is_set() or self._hist_paused:
                                        return
                                    await asyncio.sleep(1.0)
                            self.store.update_historical_scan_state(last_error="")
                            continue
                        if ename in ("ChannelPrivateError", "ChatAdminRequiredError", "UserBannedInChannelError"):
                            self.store.upsert_historical_chat(cid, ctitle, ctype, status="restricted", last_error=ename)
                            chats_done += 1
                            self.store.update_historical_scan_state(chats_scanned=chats_done)
                            break
                        if self._is_auth_error(exc) or isinstance(exc, (ConnectionError, OSError, asyncio.TimeoutError)):
                            self.store.update_historical_scan_state(last_error=f"{ename}: {exc}")
                            return
                        LOG.warning("Historical scan chat %s (%s) error: %s", ctitle, cid, exc)
                        self.store.upsert_historical_chat(cid, ctitle, ctype, status="error", last_error=f"{ename}: {exc}")
                        chats_done += 1
                        self.store.update_historical_scan_state(chats_scanned=chats_done)
                        break

                    if not batch:
                        self.store.upsert_historical_chat(cid, ctitle, ctype, status="completed")
                        chats_done += 1
                        self.store.update_historical_scan_state(chats_scanned=chats_done)
                        break

                    batch_msgs = 0
                    batch_gh = 0
                    batch_gd = 0
                    batch_dups = 0
                    last_seen_id = cursor

                    for msg in batch:
                        if self._stop_event.is_set() or self._hist_paused:
                            break
                        mid = int(getattr(msg, "id", 0) or 0)
                        if mid > 0:
                            last_seen_id = mid if last_seen_id == 0 else min(last_seen_id, mid)
                        res = await self._process_message(msg, chat=entity, update_checkpoint=False)
                        if res.get("processed"):
                            batch_msgs += 1
                            batch_gh += int(res.get("github_new") or 0)
                            batch_gd += int(res.get("gdrive_new") or 0)
                            batch_dups += int(res.get("duplicates_skipped") or 0)

                    if last_seen_id > 0:
                        cursor = last_seen_id

                    is_done_chat = (
                        not (self._stop_event.is_set() or self._hist_paused)
                        and len(batch) < self._hist_batch_size
                    )
                    self.store.upsert_historical_chat(
                        cid,
                        ctitle,
                        ctype,
                        status="completed" if is_done_chat else "scanning",
                        cursor_msg_id=cursor,
                        delta_msgs=batch_msgs,
                        delta_github=batch_gh,
                        delta_gdrive=batch_gd,
                        delta_dups=batch_dups,
                    )
                    cur_totals = self.store.get_historical_scan_state()
                    if is_done_chat:
                        chats_done += 1
                    self.store.update_historical_scan_state(
                        chats_scanned=chats_done,
                        messages_scanned=int(cur_totals.get("messages_scanned") or 0) + batch_msgs,
                        github_links_found=int(cur_totals.get("github_links_found") or 0) + batch_gh,
                        gdrive_links_found=int(cur_totals.get("gdrive_links_found") or 0) + batch_gd,
                        duplicate_links_skipped=int(cur_totals.get("duplicate_links_skipped") or 0) + batch_dups,
                    )

                    if is_done_chat or cursor <= 1:
                        if not is_done_chat:
                            self.store.upsert_historical_chat(cid, ctitle, ctype, status="completed")
                            chats_done += 1
                            self.store.update_historical_scan_state(chats_scanned=chats_done)
                        break

                    await asyncio.sleep(0.01)

            if self._hist_paused:
                self.store.update_historical_scan_state(status="paused")
            elif not self._stop_event.is_set():
                all_now = self.store.list_historical_chats()
                done_now = sum(1 for c in all_now if c.get("status") in ("completed", "restricted", "error"))
                total_now = max(len(all_now), int(self.store.get_historical_scan_state().get("total_chats") or 0))
                if done_now >= total_now:
                    self.store.update_historical_scan_state(
                        status="completed",
                        total_chats=total_now,
                        chats_scanned=done_now,
                        current_chat_id=0,
                        current_chat_title="",
                        completed_at=_utc_now_iso(),
                    )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            LOG.exception("Historical scan error: %s", exc)
            if not self._stop_event.is_set() and not self._hist_paused:
                self.store.update_historical_scan_state(
                    status="error",
                    last_error=f"{type(exc).__name__}: {exc}",
                )

    # ── User-Directed Search ─────────────────────────────────────────────────

    def _build_search_filter(self, file_type: str):
        ft = str(file_type or "").strip().lower().lstrip(".")
        if not ft:
            return None
        from telethon.tl.types import (
            InputMessagesFilterDocument,
            InputMessagesFilterMusic,
            InputMessagesFilterPhotoVideo,
            InputMessagesFilterPhotos,
            InputMessagesFilterUrl,
            InputMessagesFilterVideo,
            InputMessagesFilterVoice,
        )
        mapping = {
            "document": InputMessagesFilterDocument,
            "doc": InputMessagesFilterDocument,
            "pdf": InputMessagesFilterDocument,
            "zip": InputMessagesFilterDocument,
            "rar": InputMessagesFilterDocument,
            "7z": InputMessagesFilterDocument,
            "apk": InputMessagesFilterDocument,
            "exe": InputMessagesFilterDocument,
            "video": InputMessagesFilterVideo,
            "mp4": InputMessagesFilterVideo,
            "mkv": InputMessagesFilterVideo,
            "photo": InputMessagesFilterPhotos,
            "image": InputMessagesFilterPhotos,
            "jpg": InputMessagesFilterPhotos,
            "png": InputMessagesFilterPhotos,
            "media": InputMessagesFilterPhotoVideo,
            "audio": InputMessagesFilterMusic,
            "mp3": InputMessagesFilterMusic,
            "voice": InputMessagesFilterVoice,
            "link": InputMessagesFilterUrl,
            "url": InputMessagesFilterUrl,
        }
        cls = mapping.get(ft)
        return cls() if cls is not None else InputMessagesFilterDocument()

    def _format_search_hit(self, message: Any, chat: Any = None) -> dict[str, Any]:
        chat_id = int(getattr(message, "chat_id", None) or getattr(chat, "id", 0) or 0)
        msg_id = int(getattr(message, "id", 0) or 0)
        chat_title, chat_type = chat_title_and_type(chat, chat_id)
        fmeta = extract_file_metadata(message, chat=chat)
        links = extract_links_from_message(message)
        msg_date = getattr(message, "date", None)
        date_iso = msg_date.isoformat() if hasattr(msg_date, "isoformat") else str(msg_date or "")
        snippet = str(getattr(message, "raw_text", None) or getattr(message, "message", None) or getattr(message, "text", None) or "").strip()

        existing_dl = None
        if fmeta["has_file"]:
            existing_dl = self.store.find_verified_download(
                chat_id, msg_id, file_unique_id=fmeta["file_unique_id"]
            )

        protected = bool(fmeta["protected_content"])
        if fmeta["has_file"]:
            accessible = not protected
            access_reason = (
                "Protected-content restriction (noforwards) prevents saving or downloading this file."
                if protected
                else "Accessible Telegram attachment ready for download."
            )
        elif links:
            accessible = not protected
            access_reason = (
                "Message has protected-content restriction (noforwards)."
                if protected
                else "External/shared link present in accessible message."
            )
        else:
            accessible = not protected
            access_reason = "Accessible Telegram message."

        return {
            "result_id": f"{chat_id}:{msg_id}",
            "chat_id": chat_id,
            "message_id": msg_id,
            "chat_title": chat_title,
            "chat_type": chat_type,
            "date": date_iso,
            "snippet": snippet[:400],
            "has_file": fmeta["has_file"],
            "file_name": fmeta["file_name"],
            "file_ext": fmeta["file_ext"],
            "mime_type": fmeta["mime_type"],
            "file_size": fmeta["file_size"],
            "file_size_human": fmeta["file_size_human"],
            "media_type": fmeta["media_type"],
            "file_unique_id": fmeta["file_unique_id"],
            "links": links,
            "protected_content": protected,
            "accessible": accessible,
            "access_reason": access_reason,
            "already_downloaded": existing_dl is not None,
            "downloaded_path": existing_dl["dest_path"] if existing_dl else "",
        }

    @staticmethod
    def _matches_query_and_type(hit: dict[str, Any], query: str, file_type: str) -> bool:
        q = str(query or "").strip().lower()
        ft = str(file_type or "").strip().lower().lstrip(".")
        if ft:
            if ft in ("link", "url"):
                if not hit.get("links"):
                    return False
            elif ft == "archive":
                if hit.get("file_ext") not in ("zip", "rar", "7z", "tar", "gz", "bz2", "xz"):
                    return False
            else:
                ext = (hit.get("file_ext") or "").lower()
                mime = (hit.get("mime_type") or "").lower()
                mtype = (hit.get("media_type") or "").lower()
                if ext != ft and ft not in mime and mtype != ft:
                    return False
        if not q:
            return True
        hay = " ".join([
            str(hit.get("file_name") or ""),
            str(hit.get("snippet") or ""),
            str(hit.get("chat_title") or ""),
            " ".join(l.get("url", "") for l in (hit.get("links") or [])),
        ]).lower()
        tokens = [t for t in re.split(r"\s+", q) if t]
        return all(tok in hay for tok in tokens)

    async def search(
        self,
        query: str = "",
        file_type: str = "",
        chat_name: str = "",
        check_links: bool = False,
        limit: int = 20,
    ) -> dict[str, Any]:
        """Search accessible Telegram messages & monitored history, verifying accessibility."""
        q = str(query or "").strip()
        ft = str(file_type or "").strip()
        cn = str(chat_name or "").strip()
        lim = max(1, min(50, int(limit or 20)))

        if self._auth_state == "auth_expired":
            return {
                "summary_status": "auth_expired",
                "found": False,
                "accessible_count": 0,
                "restricted_count": 0,
                "results": [],
                "error": "Telegram authentication has expired. Please re-authenticate.",
            }

        results_by_key: dict[tuple[int, int], dict[str, Any]] = {}

        # 1. Local monitored history matches (fast, always available)
        for row in self.store.search_indexed(query=q, file_type=ft, chat_filter=cn, limit=lim):
            existing_dl = None
            if row.get("has_file"):
                existing_dl = self.store.find_verified_download(
                    int(row["chat_id"]), int(row["message_id"]), file_unique_id=row.get("file_unique_id", "")
                )
            links_structured = [
                {"url": u, "category": classify}
                for u, classify in ((u, _classify_safe(u)) for u in (row.get("links") or []))
            ]
            protected = bool(row.get("protected_content"))
            hit = {
                "result_id": f"{row['chat_id']}:{row['message_id']}",
                "chat_id": int(row["chat_id"]),
                "message_id": int(row["message_id"]),
                "chat_title": row.get("chat_title", ""),
                "chat_type": row.get("chat_type", "chat"),
                "date": row.get("message_date", ""),
                "snippet": (row.get("text_snippet") or "")[:400],
                "has_file": bool(row.get("has_file")),
                "file_name": row.get("file_name", ""),
                "file_ext": row.get("file_ext", ""),
                "mime_type": row.get("mime_type", ""),
                "file_size": int(row.get("file_size") or 0),
                "file_size_human": human_size(int(row.get("file_size") or 0)),
                "media_type": row.get("file_ext", ""),
                "file_unique_id": row.get("file_unique_id", ""),
                "links": links_structured,
                "protected_content": protected,
                "accessible": not protected,
                "access_reason": (
                    "Protected-content restriction (noforwards) prevents saving or downloading this item."
                    if protected
                    else "Accessible from monitored history."
                ),
                "already_downloaded": existing_dl is not None,
                "downloaded_path": existing_dl["dest_path"] if existing_dl else "",
            }
            if self._matches_query_and_type(hit, q, ft):
                results_by_key[(hit["chat_id"], hit["message_id"])] = hit

        # 2. Live Telegram API search if connected and authorized
        client = self._client
        if client is not None and self._auth_state == "authorized":
            try:
                if not client.is_connected():
                    await client.connect()
                if not await client.is_user_authorized():
                    self._auth_state = "auth_expired"
                    return {
                        "summary_status": "auth_expired",
                        "found": False,
                        "accessible_count": 0,
                        "restricted_count": 0,
                        "results": [],
                        "error": "Telegram authentication has expired. Please re-authenticate.",
                    }

                target_entity = None
                # Handle direct t.me/chat or chat_name filter
                if cn:
                    try:
                        m = _TG_LINK_RE.search(cn)
                        lookup = m.group(1) if m else cn
                        if lookup.startswith("+") or "joinchat" in cn.lower():
                            return {
                                "summary_status": "cannot_access",
                                "found": True,
                                "accessible_count": 0,
                                "restricted_count": 1,
                                "results": [],
                                "error": "Cannot access private invite link without joining it via Telegram.",
                            }
                        target_entity = await client.get_entity(lookup)
                    except Exception as exc:
                        ename = type(exc).__name__
                        if ename in ("ChannelPrivateError", "ChatAdminRequiredError", "UserBannedInChannelError"):
                            return {
                                "summary_status": "cannot_access",
                                "found": True,
                                "accessible_count": 0,
                                "restricted_count": 1,
                                "results": [],
                                "error": f"Chat/channel '{cn}' exists or was specified, but cannot be accessed ({ename}).",
                            }
                        # Fallback to matching dialog title
                        async for dlg in client.iter_dialogs():
                            title, _ = chat_title_and_type(getattr(dlg, "entity", None), int(getattr(dlg, "id", 0) or 0))
                            if cn.lower() in title.lower():
                                target_entity = getattr(dlg, "entity", None)
                                break

                tg_filter = self._build_search_filter(ft)
                search_kw = q or None
                try:
                    async for msg in client.iter_messages(
                        target_entity,
                        search=search_kw,
                        filter=tg_filter,
                        limit=lim * 2,
                    ):
                        chat = None
                        try:
                            chat = await msg.get_chat()
                        except Exception:
                            chat = target_entity
                        hit = self._format_search_hit(msg, chat=chat)
                        if cn and target_entity is None and cn.lower() not in hit["chat_title"].lower():
                            continue
                        if self._matches_query_and_type(hit, q, ft):
                            results_by_key[(hit["chat_id"], hit["message_id"])] = hit
                            if len(results_by_key) >= lim:
                                break
                except Exception as exc:
                    ename = type(exc).__name__
                    if ename in ("ChannelPrivateError", "ChatAdminRequiredError", "UserBannedInChannelError"):
                        return {
                            "summary_status": "cannot_access",
                            "found": True,
                            "accessible_count": 0,
                            "restricted_count": 1,
                            "results": [],
                            "error": f"Target chat cannot be accessed ({ename}).",
                        }
                    if ename == "FloodWaitError":
                        wait_s = int(getattr(exc, "seconds", 5))
                        return {
                            "summary_status": "rate_limited",
                            "found": bool(results_by_key),
                            "accessible_count": sum(1 for r in results_by_key.values() if r["accessible"]),
                            "restricted_count": sum(1 for r in results_by_key.values() if not r["accessible"]),
                            "results": list(results_by_key.values())[:lim],
                            "error": f"Telegram API rate limit reached; try again in {wait_s} seconds.",
                        }
                    LOG.warning("Live Telegram search error: %s", exc)

                # If user searched for a filename/extension and global search returned sparse results,
                # inspect recent messages across top accessible dialogs for local filename/link match.
                if len(results_by_key) < lim and (q or ft):
                    dialogs_checked = 0
                    async for dlg in client.iter_dialogs():
                        if dialogs_checked >= 12 or len(results_by_key) >= lim:
                            break
                        ent = getattr(dlg, "entity", None)
                        if ent is None:
                            continue
                        if cn:
                            t, _ = chat_title_and_type(ent, int(getattr(dlg, "id", 0) or 0))
                            if cn.lower() not in t.lower():
                                continue
                        dialogs_checked += 1
                        try:
                            async for msg in client.iter_messages(ent, filter=tg_filter, limit=30):
                                hit = self._format_search_hit(msg, chat=ent)
                                if self._matches_query_and_type(hit, q, ft):
                                    results_by_key[(hit["chat_id"], hit["message_id"])] = hit
                                    if len(results_by_key) >= lim:
                                        break
                        except Exception:
                            continue
            except Exception as exc:
                LOG.warning("Telegram search fallback to local index: %s", exc)

        results = list(results_by_key.values())
        results.sort(key=lambda r: (bool(r.get("has_file")), r.get("date") or ""), reverse=True)
        results = results[:lim]

        # Optional conservative external URL check
        if check_links and results:
            loop = asyncio.get_running_loop()
            for r in results:
                if not r.get("has_file") and r.get("links"):
                    first_url = r["links"][0]["url"]
                    chk = await loop.run_in_executor(None, _check_external_url_accessibility, first_url)
                    r["link_check"] = chk
                    if not chk.get("accessible", True):
                        r["accessible"] = False
                        r["access_reason"] = f"External link check: {chk.get('reason', 'inaccessible')}"

        acc_count = sum(1 for r in results if r.get("accessible"))
        res_count = sum(1 for r in results if not r.get("accessible"))

        if not results:
            summary_status = "not_found"
        elif acc_count > 0:
            summary_status = "found_accessible"
        else:
            summary_status = "found_restricted"

        return {
            "summary_status": summary_status,
            "found": bool(results),
            "accessible_count": acc_count,
            "restricted_count": res_count,
            "results": results,
            "error": "",
        }

    # ── User-Directed Authorized File Download ───────────────────────────────

    async def download_file(
        self,
        *,
        chat_id: int | None = None,
        message_id: int | None = None,
        query: str = "",
        destination_folder: str = "",
        destination_filename: str = "",
        overwrite: bool = False,
    ) -> dict[str, Any]:
        """Verify availability & accessibility and download an authorized Telegram file."""
        if self._auth_state != "authorized" or self._client is None:
            return {
                "status": "auth_required" if self._auth_state != "auth_expired" else "auth_expired",
                "ok": False,
                "error": "Telegram user session is not authorized or has expired.",
            }

        client = self._client
        if not client.is_connected():
            await client.connect()
        if not await client.is_user_authorized():
            self._auth_state = "auth_expired"
            self._emit_alert("error", "AUTH_EXPIRED", "Telegram session expired during download request.")
            return {"status": "auth_expired", "ok": False, "error": "Telegram authentication has expired."}

        target_chat_id = int(chat_id or 0)
        target_msg_id = int(message_id or 0)
        matched_hit: dict[str, Any] | None = None

        if not (target_chat_id and target_msg_id):
            if not str(query or "").strip():
                return {"status": "invalid_request", "ok": False, "error": "Specify a filename, query, or result_id."}
            sr = await self.search(query=query, limit=15)
            if sr.get("summary_status") in ("auth_expired", "cannot_access", "rate_limited"):
                return {"status": sr["summary_status"], "ok": False, "error": sr.get("error", "")}

            file_hits = [r for r in (sr.get("results") or []) if r.get("has_file")]
            if not file_hits:
                all_hits = sr.get("results") or []
                if all_hits:
                    return {
                        "status": "no_downloadable_attachment",
                        "ok": False,
                        "matches": all_hits[:5],
                        "error": "Found matching Telegram message(s), but they contain links/text rather than a downloadable Telegram file attachment.",
                    }
                return {"status": "not_found", "ok": False, "error": f"No file matching '{query}' was found on Telegram."}

            accessible_files = [r for r in file_hits if r.get("accessible")]
            if not accessible_files:
                return {
                    "status": "restricted",
                    "ok": False,
                    "match": file_hits[0],
                    "error": file_hits[0].get("access_reason") or "File is protected by Telegram restrictions and cannot be downloaded.",
                }
            if len(accessible_files) > 1:
                # Prefer exact filename match if unique
                ql = str(query).strip().lower()
                exact = [r for r in accessible_files if (r.get("file_name") or "").lower() == ql]
                if len(exact) == 1:
                    accessible_files = exact
                else:
                    # Wait: if destination_folder wasn't supplied yet, still check!
                    if not str(destination_folder or "").strip():
                        return {
                            "status": "needs_destination",
                            "ok": False,
                            "match": accessible_files[0],
                            "candidates": accessible_files[:5],
                            "error": "Matching file(s) found and accessible. Ask the user which destination folder to save into.",
                        }
                    return {
                        "status": "ambiguous",
                        "ok": False,
                        "candidates": accessible_files[:5],
                        "error": f"Multiple accessible files matched '{query}'. Ask the user which one to download.",
                    }

            matched_hit = accessible_files[0]
            target_chat_id = int(matched_hit["chat_id"])
            target_msg_id = int(matched_hit["message_id"])

        # Fetch fresh message + entity to verify real-time accessibility & fresh file_reference
        try:
            chat = await client.get_entity(target_chat_id)
            fresh_msg = await client.get_messages(chat, ids=target_msg_id)
        except Exception as exc:
            ename = type(exc).__name__
            if ename in ("ChannelPrivateError", "ChatAdminRequiredError", "UserBannedInChannelError"):
                return {
                    "status": "restricted",
                    "ok": False,
                    "error": f"Cannot access chat/channel ({ename}).",
                }
            return {"status": "not_found", "ok": False, "error": f"Could not retrieve message ({ename}): {exc}"}

        if fresh_msg is None:
            return {"status": "not_found", "ok": False, "error": "The requested message no longer exists on Telegram."}

        hit = self._format_search_hit(fresh_msg, chat=chat)
        if not hit["has_file"]:
            return {
                "status": "no_downloadable_attachment",
                "ok": False,
                "match": hit,
                "error": "The requested Telegram message does not contain a downloadable file attachment.",
            }
        if not hit["accessible"] or hit["protected_content"]:
            return {
                "status": "restricted",
                "ok": False,
                "match": hit,
                "error": "Protected-content restriction (noforwards) is active; Black Cyber AI will not bypass Telegram restrictions.",
            }

        # Ask user for destination folder if omitted
        dest_folder_raw = str(destination_folder or "").strip()
        if not dest_folder_raw:
            return {
                "status": "needs_destination",
                "ok": False,
                "match": hit,
                "error": "Destination folder was not specified. Ask the user where to save the file.",
            }

        dest_dir = resolve_user_folder(dest_folder_raw)
        dest_dir.mkdir(parents=True, exist_ok=True)

        orig_name = hit["file_name"] or f"telegram_{target_chat_id}_{target_msg_id}"
        orig_ext = Path(orig_name).suffix
        if str(destination_filename or "").strip():
            chosen_name = sanitize_filename(destination_filename)
            if orig_ext and not Path(chosen_name).suffix:
                chosen_name = f"{chosen_name}{orig_ext}"
        else:
            chosen_name = sanitize_filename(orig_name)

        # Avoid duplicate download if already verified in same destination folder
        if not overwrite:
            existing = self.store.find_verified_download(
                target_chat_id,
                target_msg_id,
                file_unique_id=hit["file_unique_id"],
                dest_folder=dest_dir,
            )
            if existing is not None:
                ep = Path(existing["dest_path"])
                return {
                    "status": "already_downloaded",
                    "ok": True,
                    "verified": True,
                    "file_name": ep.name,
                    "dest_path": str(ep),
                    "file_size": ep.stat().st_size,
                    "file_size_human": human_size(ep.stat().st_size),
                    "sha256": existing.get("sha256", ""),
                    "match": hit,
                }

        final_path = (dest_dir / chosen_name).resolve()
        if not final_path.is_relative_to(dest_dir.resolve()):
            raise ValueError("Invalid destination filename path traversal rejected.")

        if final_path.exists() and not overwrite:
            stem = final_path.stem
            suffix = final_path.suffix
            idx = 1
            while final_path.exists():
                final_path = (dest_dir / f"{stem} ({idx}){suffix}").resolve()
                idx += 1

        part_path = final_path.with_name(f".{final_path.name}.bcai_part")
        try:
            part_path.unlink(missing_ok=True)
        except OSError:
            pass

        try:
            dl_out = await client.download_media(fresh_msg, file=str(part_path))
            if not dl_out:
                raise RuntimeError("Telegram client returned no file output.")
            actual_part = Path(dl_out)
            if not actual_part.is_file():
                raise RuntimeError("Downloaded temporary file is missing on disk.")
            actual_size = actual_part.stat().st_size
            if actual_size <= 0:
                raise RuntimeError("Downloaded file is empty (0 bytes).")
            expected_size = int(hit.get("file_size") or 0)
            if expected_size > 0 and actual_size != expected_size:
                raise RuntimeError(
                    f"Download size mismatch: expected {expected_size} bytes, got {actual_size} bytes."
                )

            sha256 = compute_sha256(actual_part)
            os.replace(actual_part, final_path)
            if not final_path.is_file():
                raise RuntimeError("Failed finalizing downloaded file on disk.")

            self.store.record_download(
                chat_id=target_chat_id,
                message_id=target_msg_id,
                file_unique_id=hit["file_unique_id"],
                file_name=final_path.name,
                dest_path=str(final_path),
                file_size=actual_size,
                sha256=sha256,
                status="verified",
            )
            return {
                "status": "downloaded",
                "ok": True,
                "verified": True,
                "file_name": final_path.name,
                "dest_path": str(final_path),
                "file_size": actual_size,
                "file_size_human": human_size(actual_size),
                "sha256": sha256,
                "match": hit,
            }
        except Exception as exc:
            try:
                part_path.unlink(missing_ok=True)
            except OSError:
                pass
            self.store.record_download(
                chat_id=target_chat_id,
                message_id=target_msg_id,
                file_unique_id=hit["file_unique_id"],
                file_name=final_path.name,
                dest_path=str(final_path),
                file_size=0,
                sha256="",
                status=f"failed: {exc}",
            )
            return {
                "status": "failed",
                "ok": False,
                "verified": False,
                "error": str(exc),
                "match": hit,
            }


def _classify_safe(url: str) -> str:
    from core.telegram.extractor import classify_url
    return classify_url(url)
