"""actions/telegram_intelligence.py — Voice & text AI command interface for
Black Cyber AI's independent 24/7 Telegram monitoring, link extraction,
searchable message/file discovery, and user-directed authorized file download.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from core import outcome
from core.telegram.ipc import TelegramIPCClient, TelegramServiceUnavailable
from core.telegram.security import SecretStore, get_data_dir
from core.telegram.service import configure_destination_persistent
from core.telegram.startup import (
    get_startup_status,
    install_windows_startup,
    start_service_process,
    stop_service_process,
    uninstall_windows_startup,
)
from memory.config_manager import get_telegram_monitor_config, save_telegram_monitor_config


def _ipc() -> TelegramIPCClient:
    return TelegramIPCClient(get_data_dir())


def _ensure_running_if_needed() -> tuple[bool, str]:
    ipc = _ipc()
    if ipc.is_running():
        return True, ""
    res = start_service_process(get_data_dir())
    if res.get("ok"):
        return True, ""
    return False, str(res.get("error") or "Failed starting independent Telegram monitoring service.")


def _format_search_summary(res: dict[str, Any]) -> str:
    hits = res.get("results") or []
    lines: list[str] = []
    for idx, h in enumerate(hits[:12], 1):
        title = h.get("chat_title") or f"Chat {h.get('chat_id')}"
        dt = (h.get("date") or "")[:19].replace("T", " ")
        acc_tag = "ACCESSIBLE" if h.get("accessible") else "RESTRICTED"
        if h.get("has_file"):
            fname = h.get("file_name") or "attachment"
            sz = h.get("file_size_human") or "0 B"
            lines.append(
                f"{idx}. [{acc_tag}] {fname} ({sz}, {h.get('mime_type') or h.get('file_ext') or 'file'}) "
                f"| Chat: {title} | Date: {dt} | id={h.get('result_id')}"
            )
            if h.get("already_downloaded"):
                lines.append(f"   Already downloaded: {h.get('downloaded_path')}")
        else:
            links_str = ", ".join(l.get("url", "") for l in (h.get("links") or [])[:3])
            lines.append(
                f"{idx}. [{acc_tag}] Chat: {title} | Date: {dt} | id={h.get('result_id')}"
                + (f" | Links: {links_str}" if links_str else "")
            )
        if not h.get("accessible") and h.get("access_reason"):
            lines.append(f"   Restriction: {h.get('access_reason')}")
        snip = (h.get("snippet") or "").strip().replace("\n", " ")
        if snip:
            lines.append(f"   Note: {snip[:140]}")
    return "\n".join(lines)


def telegram_intelligence(
    parameters: dict | None = None,
    response=None,
    player=None,
    session_memory=None,
) -> str:
    params = dict(parameters or {})
    raw_action = str(params.get("action") or "status").strip().lower().replace("-", "_").replace(" ", "_")
    aliases = {
        "check": "status",
        "info": "status",
        "start": "service_start",
        "start_service": "service_start",
        "stop": "service_stop",
        "stop_service": "service_stop",
        "restart": "service_restart",
        "restart_service": "service_restart",
        "enable_startup": "install_startup",
        "disable_startup": "uninstall_startup",
        "set_destination": "set_txt_destination",
        "change_destination": "set_txt_destination",
        "configure_txt": "set_txt_destination",
        "set_txt": "set_txt_destination",
        "find": "search",
        "check_file": "search",
        "exists": "search",
        "get": "download",
        "save_file": "download",
        "links": "history",
        "recent_links": "history",
        "scan_all_historical_links": "scan_history_start",
        "scan_historical": "scan_history_start",
        "start_historical_scan": "scan_history_start",
        "start_scan": "scan_history_start",
        "scan_all": "scan_history_start",
        "pause_scan": "scan_history_pause",
        "scan_pause": "scan_history_pause",
        "resume_scan": "scan_history_resume",
        "scan_resume": "scan_history_resume",
        "scan_status": "scan_history_status",
        "historical_status": "scan_history_status",
    }
    action = aliases.get(raw_action, raw_action)

    try:
        data_dir = get_data_dir()
        ipc = _ipc()

        # ── Service / Startup Management ─────────────────────────────────────
        if action == "service_start":
            res = start_service_process(data_dir)
            if not res.get("ok"):
                return outcome.failed("telegram_intelligence", str(res.get("error") or "Could not start service"), wanted="service_start")
            if player and hasattr(player, "write_log"):
                player.write_log(f"SYS: Telegram monitor service active (PID {res.get('pid')}).")
            return outcome.done(
                "telegram_intelligence",
                wanted="service_start",
                running=True,
                pid=res.get("pid"),
                verified=True,
            )

        if action == "service_stop":
            res = stop_service_process(data_dir)
            if player and hasattr(player, "write_log"):
                player.write_log("SYS: Telegram monitor service stopped.")
            return outcome.done(
                "telegram_intelligence",
                wanted="service_stop",
                stopped=bool(res.get("stopped", True)),
                was_running=bool(res.get("was_running", False)),
            )

        if action == "service_restart":
            stop_service_process(data_dir)
            res = start_service_process(data_dir)
            if not res.get("ok"):
                return outcome.failed("telegram_intelligence", str(res.get("error") or "Restart failed"), wanted="service_restart")
            return outcome.done("telegram_intelligence", wanted="service_restart", running=True, pid=res.get("pid"), verified=True)

        if action == "install_startup":
            res = install_windows_startup(data_dir)
            if not res.get("ok"):
                return outcome.failed(
                    "telegram_intelligence",
                    res.get("task_scheduler_error") or res.get("registry_error") or "Windows startup setup failed",
                    wanted="install_startup",
                )
            return outcome.done(
                "telegram_intelligence",
                wanted="install_startup",
                task_scheduler=res.get("task_scheduler"),
                registry_run=res.get("registry_run"),
                verified=True,
            )

        if action == "uninstall_startup":
            res = uninstall_windows_startup()
            return outcome.done("telegram_intelligence", wanted="uninstall_startup", **res)

        # ── Status ───────────────────────────────────────────────────────────
        if action == "status":
            startup = get_startup_status()
            cfg = get_telegram_monitor_config()
            if ipc.is_running():
                h = ipc.health()
                st = h.get("status") or {}
                stats = st.get("stats") or {}
                return outcome.done(
                    "telegram_intelligence",
                    wanted="status",
                    service_running=True,
                    pid=h.get("pid"),
                    windows_startup=startup.get("installed", False),
                    auth_state=st.get("auth_state"),
                    connection_state=st.get("connection_state"),
                    txt_configured=st.get("txt_configured"),
                    txt_path=st.get("txt_path") or "not configured",
                    github_txt_path=st.get("github_txt_path") or "not configured",
                    github_saved_links=st.get("github_saved_links", 0),
                    gdrive_txt_path=st.get("gdrive_txt_path") or "not configured",
                    gdrive_saved_links=st.get("gdrive_saved_links", 0),
                    historical_scan_status=(st.get("historical_scan") or {}).get("status", "idle"),
                    monitored_chats=stats.get("monitored_chats", 0),
                    extracted_links=stats.get("extracted_links", 0),
                    discovered_files=stats.get("discovered_files", 0),
                    last_error=st.get("last_error") or "none",
                )
            creds = SecretStore(data_dir).get_credentials()
            txt_set = bool(cfg.get("txt_folder") and cfg.get("txt_filename"))
            txt_p = str(Path(cfg["txt_folder"]) / cfg["txt_filename"]) if txt_set else "not configured"
            gh_set = bool(cfg.get("github_txt_folder") and cfg.get("github_txt_filename"))
            gh_p = str(Path(cfg["github_txt_folder"]) / cfg["github_txt_filename"]) if gh_set else "not configured"
            gd_set = bool(cfg.get("gdrive_txt_folder") and cfg.get("gdrive_txt_filename"))
            gd_p = str(Path(cfg["gdrive_txt_folder"]) / cfg["gdrive_txt_filename"]) if gd_set else "not configured"
            return outcome.done(
                "telegram_intelligence",
                wanted="status",
                service_running=False,
                windows_startup=startup.get("installed", False),
                has_credentials=bool(creds["api_id"] and creds["api_hash"]),
                has_session=bool(creds["session_string"]),
                txt_configured=txt_set,
                txt_path=txt_p,
                github_txt_path=gh_p,
                gdrive_txt_path=gd_p,
            )

        # ── Configure / Change TXT Storage Destination ───────────────────────
        if action == "set_txt_destination":
            cat = str(params.get("category") or "general").strip().lower().replace("-", "_").replace(" ", "_")
            if cat in ("gdrive", "drive"):
                cat = "google_drive"
            file_path = str(params.get("file_path") or "").strip()
            folder = str(params.get("destination_folder") or params.get("folder") or "").strip()
            filename = str(params.get("destination_filename") or params.get("filename") or "").strip()

            if file_path and not (folder and filename):
                p = Path(file_path)
                if p.suffix.lower() == ".txt" or ("/" in file_path or "\\" in file_path):
                    if p.suffix.lower() == ".txt":
                        folder = folder or str(p.parent)
                        filename = filename or p.name
                    else:
                        folder = folder or file_path

            cur_cfg = get_telegram_monitor_config()
            folder_key = (
                "github_txt_folder" if cat == "github"
                else ("gdrive_txt_folder" if cat == "google_drive" else "txt_folder")
            )
            if not folder and cur_cfg.get(folder_key) and filename:
                # Allow changing filename inside already-configured folder
                folder = cur_cfg[folder_key]

            if not folder:
                return outcome.ask(
                    "telegram_intelligence",
                    f"Ask the user which destination folder they want extracted Telegram ({cat}) links saved in.",
                    wanted="set_txt_destination",
                    category=cat,
                )
            if not filename:
                return outcome.ask(
                    "telegram_intelligence",
                    f"Ask the user what .txt filename they want to use inside '{folder}' for {cat} links.",
                    wanted="set_txt_destination",
                    category=cat,
                    folder=folder,
                )

            res = configure_destination_persistent(
                data_dir,
                folder=folder,
                filename=filename,
                category=cat,
                export_pending=True,
                ipc_client=ipc,
            )
            if not res.get("ok", True):
                return outcome.failed("telegram_intelligence", str(res.get("error") or "Failed setting TXT destination"), wanted="set_txt_destination")
            txt_path = str(res.get("txt_path") or "")
            exported_pending = int(res.get("exported_pending") or 0)

            if player and hasattr(player, "write_log"):
                player.write_log(f"SYS: Telegram {cat} TXT destination set to {txt_path}")
            return outcome.done(
                "telegram_intelligence",
                wanted="set_txt_destination",
                category=cat,
                txt_path=txt_path,
                exported_pending=exported_pending,
                verified=True,
            )

        # ── Full Historical Telegram Scan Controls ───────────────────────────
        if action in ("scan_history_start", "scan_history_pause", "scan_history_resume", "scan_history_status"):
            if action == "scan_history_status" and not ipc.is_running():
                from core.telegram.storage import TelegramIntelStore
                st_hist = TelegramIntelStore(data_dir / "telegram_intel.db").get_historical_scan_state()
                return outcome.done("telegram_intelligence", wanted=action, service_running=False, **st_hist)

            ok, err = _ensure_running_if_needed()
            if not ok:
                return outcome.failed("telegram_intelligence", err, wanted=action)
            if action == "scan_history_status":
                res = ipc.scan_status()
            elif action == "scan_history_start":
                res = ipc.scan_start(force=bool(params.get("force", False)))
            elif action == "scan_history_pause":
                res = ipc.scan_pause()
            else:
                res = ipc.scan_resume()
            if not res.get("ok", True):
                return outcome.failed("telegram_intelligence", str(res.get("error") or "Scan operation failed"), wanted=action)
            scan = res.get("historical_scan") or {}
            return outcome.done("telegram_intelligence", wanted=action, **scan)

        # ── Telegram User Session Authentication ─────────────────────────────
        if action in ("auth_status", "auth_start", "auth_verify_code", "auth_verify_password", "auth_logout"):
            ok, err = _ensure_running_if_needed()
            if not ok:
                return outcome.failed("telegram_intelligence", err, wanted=action)

            if action == "auth_status":
                st = (ipc.health().get("status") or {})
                return outcome.done(
                    "telegram_intelligence",
                    wanted="auth_status",
                    auth_state=st.get("auth_state"),
                    connection_state=st.get("connection_state"),
                    user=(st.get("user") or {}).get("username") or (st.get("user") or {}).get("first_name") or "",
                )
            if action == "auth_start":
                api_id = params.get("api_id")
                api_hash = str(params.get("api_hash") or "").strip()
                phone = str(params.get("phone") or "").strip()
                if not api_id or not api_hash or not phone:
                    return outcome.ask(
                        "telegram_intelligence",
                        "To authorize your Telegram user session, ask the user for their Telegram api_id, api_hash (from my.telegram.org), and phone number with country code — or tell them they can enter it securely in Setup -> TELEGRAM MONITOR.",
                        wanted="auth_start",
                    )
                res = ipc.auth_start(api_id, api_hash, phone)
                if not res.get("ok"):
                    return outcome.failed("telegram_intelligence", str(res.get("error") or "Auth failed"), wanted="auth_start")
                return outcome.done("telegram_intelligence", wanted="auth_start", status=res.get("status"))

            if action == "auth_verify_code":
                code = str(params.get("code") or "").strip()
                if not code:
                    return outcome.ask("telegram_intelligence", "Ask the user for the Telegram login code they received.", wanted="auth_verify_code")
                res = ipc.auth_verify_code(code)
                if not res.get("ok"):
                    return outcome.failed("telegram_intelligence", str(res.get("error") or "Code verification failed"), wanted="auth_verify_code")
                return outcome.done("telegram_intelligence", wanted="auth_verify_code", status=res.get("status"))

            if action == "auth_verify_password":
                pw = str(params.get("password") or "")
                if not pw:
                    return outcome.ask("telegram_intelligence", "Ask the user for their Telegram 2FA password (or tell them to enter it securely in Setup -> TELEGRAM MONITOR).", wanted="auth_verify_password")
                res = ipc.auth_verify_2fa(pw)
                if not res.get("ok"):
                    return outcome.failed("telegram_intelligence", str(res.get("error") or "2FA verification failed"), wanted="auth_verify_password")
                return outcome.done("telegram_intelligence", wanted="auth_verify_password", status=res.get("status"))

            if action == "auth_logout":
                res = ipc.auth_logout(clear_api_creds=bool(params.get("clear_api_creds", False)))
                return outcome.done("telegram_intelligence", wanted="auth_logout", status=res.get("status", "logged_out"))

        # ── Search Accessible Telegram Messages / Files / Links ──────────────
        if action == "search":
            ok, err = _ensure_running_if_needed()
            if not ok:
                return outcome.failed("telegram_intelligence", err, wanted="search")

            query = str(params.get("query") or params.get("filename") or "").strip()
            file_type = str(params.get("file_type") or "").strip()
            chat_name = str(params.get("chat_name") or "").strip()
            check_links = bool(params.get("check_links", True))
            limit = int(params.get("limit") or 15)

            if not query and not file_type and not chat_name:
                return outcome.ask(
                    "telegram_intelligence",
                    "Ask the user what filename, keyword, link, or file type they want to search Telegram for.",
                    wanted="search",
                )

            res = ipc.search(
                query=query,
                file_type=file_type,
                chat_name=chat_name,
                check_links=check_links,
                limit=limit,
            )
            summary_status = str(res.get("summary_status") or "")
            if summary_status in ("auth_expired", "auth_required", "cannot_access", "rate_limited"):
                return outcome.failed(
                    "telegram_intelligence",
                    str(res.get("error") or summary_status),
                    wanted="search",
                    summary_status=summary_status,
                    found=bool(res.get("found", False)),
                )

            hits = res.get("results") or []
            if not hits:
                return outcome.done(
                    "telegram_intelligence",
                    wanted="search",
                    found=False,
                    summary_status="not_found",
                    accessible_count=0,
                    restricted_count=0,
                    query=query or file_type,
                )

            formatted = _format_search_summary(res)
            if player and hasattr(player, "show_content"):
                player.show_content(f"TELEGRAM SEARCH — {(query or file_type)[:30]}", formatted[:4000])

            return (
                outcome.done(
                    "telegram_intelligence",
                    wanted="search",
                    found=True,
                    summary_status=summary_status,
                    accessible_count=res.get("accessible_count", 0),
                    restricted_count=res.get("restricted_count", 0),
                    matches=len(hits),
                )
                + "\n"
                + outcome.untrusted("telegram-search", formatted)
            )

        # ── User-Directed Authorized File Download ───────────────────────────
        if action == "download":
            ok, err = _ensure_running_if_needed()
            if not ok:
                return outcome.failed("telegram_intelligence", err, wanted="download")

            query = str(params.get("query") or params.get("filename") or "").strip()
            result_id = str(params.get("result_id") or "").strip()
            chat_id = params.get("chat_id")
            message_id = params.get("message_id")
            dest_folder = str(params.get("destination_folder") or params.get("folder") or "").strip()
            dest_filename = str(params.get("destination_filename") or params.get("filename_override") or "").strip()
            overwrite = bool(params.get("overwrite", False))

            if not (query or result_id or (chat_id and message_id)):
                return outcome.ask(
                    "telegram_intelligence",
                    "Ask the user which file on Telegram they want to download.",
                    wanted="download",
                )

            res = ipc.download(
                chat_id=int(chat_id) if chat_id else None,
                message_id=int(message_id) if message_id else None,
                result_id=result_id,
                query=query,
                destination_folder=dest_folder,
                destination_filename=dest_filename,
                overwrite=overwrite,
            )
            st = str(res.get("status") or "")

            if st == "not_found":
                return outcome.done(
                    "telegram_intelligence",
                    wanted="download",
                    found=False,
                    status="not_found",
                    query=query,
                )
            if st == "restricted":
                match = res.get("match") or {}
                return outcome.failed(
                    "telegram_intelligence",
                    str(res.get("error") or "File is protected and cannot be accessed or downloaded."),
                    wanted="download",
                    found=True,
                    accessible=False,
                    file_name=match.get("file_name") or "",
                    chat_title=match.get("chat_title") or "",
                )
            if st == "no_downloadable_attachment":
                return outcome.failed(
                    "telegram_intelligence",
                    str(res.get("error") or "Matched message has no downloadable Telegram file attachment."),
                    wanted="download",
                    found=True,
                )
            if st == "needs_destination":
                match = res.get("match") or {}
                fname = match.get("file_name") or query or "file"
                fsize = match.get("file_size_human") or "unknown size"
                ctitle = match.get("chat_title") or "Telegram"
                rid = match.get("result_id") or ""
                return outcome.ask(
                    "telegram_intelligence",
                    f"Found accessible file '{fname}' ({fsize}) in '{ctitle}' (result_id={rid}). "
                    f"Ask the user which destination folder they want it saved to (and optional filename).",
                    wanted="download",
                    found=True,
                    accessible=True,
                    result_id=rid,
                    file_name=fname,
                    file_size=fsize,
                    chat_title=ctitle,
                )
            if st == "ambiguous":
                cands = res.get("candidates") or []
                desc = "; ".join(
                    f"{c.get('result_id')}: {c.get('file_name')} ({c.get('file_size_human')}, {c.get('chat_title')})"
                    for c in cands[:4]
                )
                return outcome.ask(
                    "telegram_intelligence",
                    f"Multiple matching accessible files found ({desc}). Ask the user which one to download.",
                    wanted="download",
                )
            if st in ("downloaded", "already_downloaded") and res.get("ok"):
                if player and hasattr(player, "write_log"):
                    player.write_log(f"SYS: Verified Telegram download -> {res.get('dest_path')}")
                return outcome.done(
                    "telegram_intelligence",
                    wanted="download",
                    status=st,
                    verified=bool(res.get("verified", True)),
                    file_name=res.get("file_name"),
                    dest_path=res.get("dest_path"),
                    file_size=res.get("file_size_human"),
                    sha256=res.get("sha256"),
                )

            return outcome.failed(
                "telegram_intelligence",
                str(res.get("error") or f"Download failed ({st})."),
                wanted="download",
                status=st,
            )

        # ── History & Extracted Links ────────────────────────────────────────
        if action == "history":
            ok, err = _ensure_running_if_needed()
            if not ok:
                return outcome.failed("telegram_intelligence", err, wanted="history")
            limit = int(params.get("limit") or 20)
            hist = ipc.history(limit=limit)
            links = hist.get("links") or []
            dls = hist.get("downloads") or []
            stats = hist.get("stats") or {}
            lines = [
                f"Stats: {stats.get('monitored_chats', 0)} chats · "
                f"{stats.get('extracted_links', 0)} unique links · "
                f"{stats.get('discovered_files', 0)} files · "
                f"{stats.get('verified_downloads', 0)} downloads",
                "",
                "Recent extracted links:",
            ]
            if links:
                for l in links[:limit]:
                    lines.append(f"- [{l.get('domain_type')}] {l.get('normalized_url')} ({l.get('discovered_at')})")
            else:
                lines.append("- None yet.")
            if dls:
                lines.append("\nRecent verified downloads:")
                for d in dls[:10]:
                    lines.append(f"- {d.get('file_name')} -> {d.get('dest_path')} [{d.get('status')}]")
            body = "\n".join(lines)
            if player and hasattr(player, "show_content"):
                player.show_content("TELEGRAM MONITOR — HISTORY", body[:4000])
            return outcome.done(
                "telegram_intelligence",
                wanted="history",
                extracted_links=stats.get("extracted_links", 0),
                verified_downloads=stats.get("verified_downloads", 0),
            ) + "\n" + outcome.untrusted("telegram-history", body)

        return outcome.failed(
            "telegram_intelligence",
            f"Unknown action '{raw_action}'.",
        )
    except TelegramServiceUnavailable as exc:
        return outcome.failed("telegram_intelligence", str(exc), wanted=action)
    except Exception as exc:
        return outcome.failed("telegram_intelligence", f"Telegram error: {exc}", wanted=action)


TOOL = {
    "name": "telegram_intelligence",
    "description": (
        "Independent 24/7 Telegram monitoring, link extraction, search, and user-directed file download. "
        "Use this whenever the user asks about Telegram monitoring status, starting/stopping/enabling Windows startup "
        "for the Telegram monitor, setting or changing the TXT file folder and filename where extracted Telegram links "
        "are saved, authenticating their Telegram user session, checking monitoring history/extracted links, searching "
        "Telegram for files/keywords/links/file types ('does X exist on Telegram', 'search Telegram for X'), or "
        "downloading a file from Telegram ('if this file exists on Telegram, download it'). "
        "CRITICAL RULES: NEVER invent or hardcode a TXT destination path/filename or a download folder — if the user "
        "has not specified a destination folder, call download with empty destination_folder so the tool checks existence "
        "and asks the user; NEVER execute downloaded files; NEVER use send_message for Telegram file search/download."
    ),
    "brief": (
        "24/7 Telegram monitor, TXT link storage config, Telegram file/link search, and user-directed download."
    ),
    "tier": "core",
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "action": {
                "type": "STRING",
                "description": (
                    "status | service_start | service_stop | service_restart | install_startup | "
                    "uninstall_startup | set_txt_destination | scan_history_start | scan_history_pause | "
                    "scan_history_resume | scan_history_status | auth_status | auth_start | "
                    "auth_verify_code | auth_verify_password | auth_logout | search | download | history"
                ),
            },
            "category": {
                "type": "STRING",
                "description": "TXT link category when configuring destination: 'github' | 'google_drive' | 'general'",
            },
            "force": {
                "type": "BOOLEAN",
                "description": "Force restarting historical scan from scratch even if previously completed (default false)",
            },
            "query": {
                "type": "STRING",
                "description": "Search keyword, filename, or URL to look up on Telegram",
            },
            "file_type": {
                "type": "STRING",
                "description": "Optional file type filter: pdf, zip, document, video, photo, audio, link, etc.",
            },
            "chat_name": {
                "type": "STRING",
                "description": "Optional Telegram chat, group, or channel name or t.me link",
            },
            "result_id": {
                "type": "STRING",
                "description": "Exact search result identifier ('chat_id:message_id') for downloading",
            },
            "destination_folder": {
                "type": "STRING",
                "description": "User-specified folder path or shortcut ('desktop', 'downloads', 'documents', or full path). Leave empty if the user has not specified one.",
            },
            "destination_filename": {
                "type": "STRING",
                "description": "Optional user-specified filename (e.g. 'links.txt' for TXT storage or custom filename for download)",
            },
            "file_path": {
                "type": "STRING",
                "description": "Optional full path to the TXT file when user provides folder + filename together",
            },
            "overwrite": {
                "type": "BOOLEAN",
                "description": "Overwrite existing file on download (default false)",
            },
            "check_links": {
                "type": "BOOLEAN",
                "description": "Check HTTP reachability of external URLs during search (default true)",
            },
            "limit": {
                "type": "INTEGER",
                "description": "Maximum number of results to return",
            },
            "api_id": {
                "type": "STRING",
                "description": "Telegram API ID (only for auth_start)",
            },
            "api_hash": {
                "type": "STRING",
                "description": "Telegram API Hash (only for auth_start)",
            },
            "phone": {
                "type": "STRING",
                "description": "Telegram phone number with country code (only for auth_start)",
            },
            "code": {
                "type": "STRING",
                "description": "Telegram verification code (only for auth_verify_code)",
            },
            "password": {
                "type": "STRING",
                "description": "Telegram 2FA password (only for auth_verify_password)",
            },
        },
        "required": ["action"],
    },
    "handler": telegram_intelligence,
}
