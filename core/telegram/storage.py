"""core/telegram/storage.py — Persistent checkpoints, monitoring history,
download ledger, alert queue, and duplicate-safe append-only TXT link storage.
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import sys
import threading
import time
from typing import Any

from core.telegram.extractor import extract_urls_from_text, normalize_url
from core.telegram.security import get_data_dir, sanitize_txt_filename


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def url_hash(normalized_url: str) -> str:
    return hashlib.sha256(normalized_url.encode("utf-8")).hexdigest()


class _FileLock:
    """Best-effort inter-process file lock using a companion .lock file."""

    def __init__(self, target_path: Path):
        self._lock_path = target_path.with_name(f"{target_path.name}.lock")
        self._fh = None

    def __enter__(self):
        self._lock_path.parent.mkdir(parents=True, exist_ok=True)
        self._fh = open(self._lock_path, "a+b")
        if sys.platform == "win32":
            import msvcrt
            self._fh.seek(0)
            for _ in range(100):
                try:
                    msvcrt.locking(self._fh.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    time.sleep(0.02)
        else:
            import fcntl
            fcntl.flock(self._fh.fileno(), fcntl.LOCK_EX)
        return self

    def __exit__(self, exc_type, exc, tb):
        if self._fh is not None:
            try:
                if sys.platform == "win32":
                    import msvcrt
                    self._fh.seek(0)
                    msvcrt.locking(self._fh.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                self._fh.close()
            except OSError:
                pass
            self._fh = None


class TxtLinkStore:
    """Append-only, duplicate-free TXT storage for extracted Telegram links.

    Never writes sender names or sender metadata. Preserves any pre-existing
    content in the user-selected TXT file permanently.
    """

    def __init__(self):
        self._lock = threading.RLock()
        self._path: Path | None = None
        self._known_urls: set[str] = set()
        self._last_stat: tuple[int, int] | None = None

    @property
    def destination(self) -> Path | None:
        with self._lock:
            return self._path

    @property
    def is_configured(self) -> bool:
        with self._lock:
            return self._path is not None

    def configure(self, folder: str, filename: str) -> Path:
        from core.telegram.security import resolve_user_folder

        folder_str = str(folder or "").strip()
        file_str = str(filename or "").strip()
        if not folder_str:
            raise ValueError("Destination folder is required.")
        if not file_str:
            raise ValueError("Destination TXT filename is required.")

        dir_path = resolve_user_folder(folder_str)
        if dir_path.exists() and not dir_path.is_dir():
            raise ValueError(f"Destination folder '{dir_path}' is not a directory.")
        safe_name = sanitize_txt_filename(file_str)
        target = (dir_path / safe_name).resolve()
        if target.exists() and target.is_dir():
            raise ValueError(f"Destination path '{target}' is a directory, not a TXT file.")

        with self._lock:
            dir_path.mkdir(parents=True, exist_ok=True)
            self._path = target
            self._known_urls = set()
            self._last_stat = None
            self._sync_existing_file_locked()
            return target

    def count_links(self) -> int:
        """Return count of unique valid links currently present in this TXT destination."""
        with self._lock:
            if self._path is None:
                return 0
            try:
                self._sync_existing_file_locked()
            except Exception:
                pass
            return len(self._known_urls)

    def configure_path(self, full_path: str | Path) -> Path:
        raw = str(full_path or "").strip()
        if not raw:
            raise ValueError("Destination TXT file path is required.")
        p = Path(os.path.expandvars(raw)).expanduser()
        if not p.name:
            raise ValueError("Destination TXT filename is required.")
        return self.configure(str(p.parent), p.name)

    def clear_configuration(self) -> None:
        with self._lock:
            self._path = None
            self._known_urls = set()
            self._last_stat = None

    def _sync_existing_file_locked(self) -> None:
        target = self._path
        if target is None or not target.exists():
            self._last_stat = None
            return
        st = target.stat()
        sig = (int(st.st_mtime_ns), int(st.st_size))
        if self._last_stat == sig:
            return
        text = target.read_text(encoding="utf-8", errors="replace")
        urls: set[str] = set()
        for line in text.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            n = normalize_url(stripped)
            if n:
                urls.add(n)
            for extracted in extract_urls_from_text(stripped):
                urls.add(extracted)
        self._known_urls |= urls
        self._last_stat = sig

    def append_links(self, urls: list[str]) -> dict[str, Any]:
        """Append unique normalized URLs to the configured TXT file.

        Returns dict with keys: configured, written, skipped_duplicate, error, path.
        """
        with self._lock:
            if self._path is None:
                return {
                    "configured": False,
                    "written": [],
                    "skipped_duplicate": 0,
                    "error": "",
                    "path": "",
                }

            target = self._path
            written: list[str] = []
            skipped = 0

            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                with _FileLock(target):
                    self._sync_existing_file_locked()
                    to_write: list[str] = []
                    for raw in urls:
                        norm = normalize_url(raw)
                        if not norm:
                            continue
                        if norm in self._known_urls:
                            skipped += 1
                            continue
                        self._known_urls.add(norm)
                        to_write.append(norm)

                    if to_write:
                        needs_leading_newline = False
                        if target.exists() and target.stat().st_size > 0:
                            with open(target, "rb") as rf:
                                rf.seek(-1, os.SEEK_END)
                                last_byte = rf.read(1)
                                needs_leading_newline = last_byte not in (b"\n", b"\r")

                        with open(target, "a", encoding="utf-8", newline="\n") as wf:
                            if needs_leading_newline:
                                wf.write("\n")
                            for u in to_write:
                                wf.write(f"{u}\n")
                            wf.flush()
                            os.fsync(wf.fileno())
                        written = to_write
                        st = target.stat()
                        self._last_stat = (int(st.st_mtime_ns), int(st.st_size))
                    elif not target.exists():
                        # Touch empty file only when explicitly configured; here no new links yet
                        pass

                return {
                    "configured": True,
                    "written": written,
                    "skipped_duplicate": skipped,
                    "error": "",
                    "path": str(target),
                }
            except Exception as exc:
                return {
                    "configured": True,
                    "written": [],
                    "skipped_duplicate": skipped,
                    "error": str(exc),
                    "path": str(target),
                }


class TelegramIntelStore:
    """SQLite WAL store for checkpoints, extracted links, searchable message history,
    authorized download records, and service alerts.
    """

    def __init__(self, db_path: Path | None = None):
        self._db_path = db_path or (get_data_dir() / "telegram_intel.db")
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(
            str(self._db_path),
            timeout=30.0,
            check_same_thread=False,
        )
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA busy_timeout=15000;")
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA synchronous=NORMAL;")
            self._init_schema()

    @property
    def db_path(self) -> Path:
        return self._db_path

    def close(self) -> None:
        with self._lock:
            try:
                self._conn.close()
            except Exception:
                pass

    def _init_schema(self) -> None:
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS checkpoints (
                chat_id INTEGER PRIMARY KEY,
                chat_title TEXT NOT NULL DEFAULT '',
                chat_type TEXT NOT NULL DEFAULT '',
                last_msg_id INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS seen_links (
                url_hash TEXT PRIMARY KEY,
                normalized_url TEXT NOT NULL UNIQUE,
                domain_type TEXT NOT NULL DEFAULT 'other',
                chat_id INTEGER,
                message_id INTEGER,
                discovered_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS txt_exports (
                txt_path TEXT NOT NULL,
                url_hash TEXT NOT NULL,
                exported_at TEXT NOT NULL,
                PRIMARY KEY (txt_path, url_hash)
            );

            CREATE TABLE IF NOT EXISTS messages_index (
                chat_id INTEGER NOT NULL,
                message_id INTEGER NOT NULL,
                chat_title TEXT NOT NULL DEFAULT '',
                chat_type TEXT NOT NULL DEFAULT '',
                message_date TEXT NOT NULL DEFAULT '',
                text_snippet TEXT NOT NULL DEFAULT '',
                has_file INTEGER NOT NULL DEFAULT 0,
                file_name TEXT NOT NULL DEFAULT '',
                file_ext TEXT NOT NULL DEFAULT '',
                mime_type TEXT NOT NULL DEFAULT '',
                file_size INTEGER NOT NULL DEFAULT 0,
                file_unique_id TEXT NOT NULL DEFAULT '',
                links_json TEXT NOT NULL DEFAULT '[]',
                protected_content INTEGER NOT NULL DEFAULT 0,
                indexed_at TEXT NOT NULL,
                PRIMARY KEY (chat_id, message_id)
            );

            CREATE INDEX IF NOT EXISTS idx_messages_filename ON messages_index(file_name);
            CREATE INDEX IF NOT EXISTS idx_messages_ext ON messages_index(file_ext);
            CREATE INDEX IF NOT EXISTS idx_seen_links_time ON seen_links(discovered_at DESC);

            CREATE TABLE IF NOT EXISTS downloads (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id INTEGER NOT NULL,
                message_id INTEGER NOT NULL,
                file_unique_id TEXT NOT NULL DEFAULT '',
                file_name TEXT NOT NULL,
                dest_path TEXT NOT NULL,
                file_size INTEGER NOT NULL DEFAULT 0,
                sha256 TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL,
                downloaded_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_downloads_msg ON downloads(chat_id, message_id);

            CREATE TABLE IF NOT EXISTS service_alerts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                level TEXT NOT NULL,
                code TEXT NOT NULL,
                message TEXT NOT NULL,
                created_at TEXT NOT NULL,
                acknowledged INTEGER NOT NULL DEFAULT 0
            );

            CREATE TABLE IF NOT EXISTS historical_scan_state (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                status TEXT NOT NULL DEFAULT 'idle',
                total_chats INTEGER NOT NULL DEFAULT 0,
                chats_scanned INTEGER NOT NULL DEFAULT 0,
                messages_scanned INTEGER NOT NULL DEFAULT 0,
                github_links_found INTEGER NOT NULL DEFAULT 0,
                gdrive_links_found INTEGER NOT NULL DEFAULT 0,
                duplicate_links_skipped INTEGER NOT NULL DEFAULT 0,
                current_chat_id INTEGER NOT NULL DEFAULT 0,
                current_chat_title TEXT NOT NULL DEFAULT '',
                started_at TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL DEFAULT '',
                completed_at TEXT NOT NULL DEFAULT '',
                last_error TEXT NOT NULL DEFAULT ''
            );

            INSERT OR IGNORE INTO historical_scan_state(id, status, updated_at)
            VALUES (1, 'idle', '');

            CREATE TABLE IF NOT EXISTS historical_chat_progress (
                chat_id INTEGER PRIMARY KEY,
                chat_title TEXT NOT NULL DEFAULT '',
                chat_type TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'pending',
                highest_msg_id INTEGER NOT NULL DEFAULT 0,
                cursor_msg_id INTEGER NOT NULL DEFAULT 0,
                messages_scanned INTEGER NOT NULL DEFAULT 0,
                github_links INTEGER NOT NULL DEFAULT 0,
                gdrive_links INTEGER NOT NULL DEFAULT 0,
                duplicates_skipped INTEGER NOT NULL DEFAULT 0,
                last_error TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL DEFAULT ''
            );
            """
        )
        self._conn.commit()

    # ── Checkpoints ──────────────────────────────────────────────────────────

    def get_checkpoint(self, chat_id: int) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT last_msg_id FROM checkpoints WHERE chat_id = ?",
                (int(chat_id),),
            ).fetchone()
            return int(row["last_msg_id"]) if row else 0

    def get_all_checkpoints(self) -> dict[int, int]:
        with self._lock:
            rows = self._conn.execute("SELECT chat_id, last_msg_id FROM checkpoints").fetchall()
            return {int(r["chat_id"]): int(r["last_msg_id"]) for r in rows}

    def update_checkpoint(self, chat_id: int, last_msg_id: int, chat_title: str = "", chat_type: str = "") -> None:
        now = _utc_now_iso()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO checkpoints(chat_id, chat_title, chat_type, last_msg_id, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(chat_id) DO UPDATE SET
                    chat_title = COALESCE(NULLIF(excluded.chat_title, ''), checkpoints.chat_title),
                    chat_type = COALESCE(NULLIF(excluded.chat_type, ''), checkpoints.chat_type),
                    last_msg_id = MAX(checkpoints.last_msg_id, excluded.last_msg_id),
                    updated_at = excluded.updated_at
                """,
                (int(chat_id), str(chat_title or ""), str(chat_type or ""), int(last_msg_id), now),
            )
            self._conn.commit()

    # ── Links & TXT export tracking ──────────────────────────────────────────

    def record_links(
        self,
        links: list[dict[str, str]],
        chat_id: int | None = None,
        message_id: int | None = None,
    ) -> list[dict[str, str]]:
        """Persist unique discovered links. Returns newly inserted link entries."""
        now = _utc_now_iso()
        inserted: list[dict[str, str]] = []
        with self._lock:
            for item in links:
                norm = normalize_url(item.get("url", ""))
                if not norm:
                    continue
                uh = url_hash(norm)
                dtype = str(item.get("category") or "other")
                cur = self._conn.execute(
                    """
                    INSERT OR IGNORE INTO seen_links(url_hash, normalized_url, domain_type, chat_id, message_id, discovered_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (uh, norm, dtype, chat_id, message_id, now),
                )
                if cur.rowcount > 0:
                    inserted.append({"url": norm, "category": dtype, "url_hash": uh})
            self._conn.commit()
        return inserted

    def mark_exported(self, txt_path: Path, urls: list[str]) -> None:
        if not urls:
            return
        now = _utc_now_iso()
        p_str = str(txt_path.resolve())
        with self._lock:
            for u in urls:
                norm = normalize_url(u)
                if not norm:
                    continue
                self._conn.execute(
                    """
                    INSERT OR IGNORE INTO txt_exports(txt_path, url_hash, exported_at)
                    VALUES (?, ?, ?)
                    """,
                    (p_str, url_hash(norm), now),
                )
            self._conn.commit()

    def get_unexported_links(
        self,
        txt_path: Path,
        limit: int = 5000,
        domain_types: tuple[str, ...] | None = None,
    ) -> list[str]:
        p_str = str(txt_path.resolve())
        with self._lock:
            if domain_types:
                placeholders = ",".join("?" for _ in domain_types)
                rows = self._conn.execute(
                    f"""
                    SELECT s.normalized_url
                    FROM seen_links s
                    LEFT JOIN txt_exports e
                      ON s.url_hash = e.url_hash AND e.txt_path = ?
                    WHERE e.url_hash IS NULL
                      AND s.domain_type IN ({placeholders})
                    ORDER BY s.discovered_at ASC
                    LIMIT ?
                    """,
                    (p_str, *domain_types, int(limit)),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT s.normalized_url
                    FROM seen_links s
                    LEFT JOIN txt_exports e
                      ON s.url_hash = e.url_hash AND e.txt_path = ?
                    WHERE e.url_hash IS NULL
                    ORDER BY s.discovered_at ASC
                    LIMIT ?
                    """,
                    (p_str, int(limit)),
                ).fetchall()
            return [str(r["normalized_url"]) for r in rows]

    def list_recent_links(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT normalized_url, domain_type, chat_id, message_id, discovered_at
                FROM seen_links
                ORDER BY discovered_at DESC
                LIMIT ?
                """,
                (int(limit),),
            ).fetchall()
            return [dict(r) for r in rows]

    # ── Message / File History Index ─────────────────────────────────────────

    def record_message(self, entry: dict[str, Any]) -> bool:
        """Store or update indexed message metadata (without sender info). Returns True if newly seen."""
        chat_id = int(entry["chat_id"])
        msg_id = int(entry["message_id"])
        now = _utc_now_iso()
        with self._lock:
            existing = self._conn.execute(
                "SELECT 1 FROM messages_index WHERE chat_id = ? AND message_id = ?",
                (chat_id, msg_id),
            ).fetchone()
            self._conn.execute(
                """
                INSERT INTO messages_index(
                    chat_id, message_id, chat_title, chat_type, message_date,
                    text_snippet, has_file, file_name, file_ext, mime_type,
                    file_size, file_unique_id, links_json, protected_content, indexed_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(chat_id, message_id) DO UPDATE SET
                    text_snippet = excluded.text_snippet,
                    links_json = excluded.links_json,
                    file_name = COALESCE(NULLIF(excluded.file_name, ''), messages_index.file_name),
                    protected_content = excluded.protected_content,
                    indexed_at = excluded.indexed_at
                """,
                (
                    chat_id,
                    msg_id,
                    str(entry.get("chat_title") or ""),
                    str(entry.get("chat_type") or ""),
                    str(entry.get("message_date") or ""),
                    str(entry.get("text_snippet") or "")[:1500],
                    1 if entry.get("has_file") else 0,
                    str(entry.get("file_name") or ""),
                    str(entry.get("file_ext") or "").lower(),
                    str(entry.get("mime_type") or ""),
                    int(entry.get("file_size") or 0),
                    str(entry.get("file_unique_id") or ""),
                    json.dumps(entry.get("links") or [], ensure_ascii=False),
                    1 if entry.get("protected_content") else 0,
                    now,
                ),
            )
            self._conn.commit()
            return existing is None

    def search_indexed(
        self,
        query: str = "",
        file_type: str = "",
        chat_filter: str = "",
        limit: int = 25,
    ) -> list[dict[str, Any]]:
        q = str(query or "").strip().lower()
        ft = str(file_type or "").strip().lower().lstrip(".")
        cf = str(chat_filter or "").strip().lower()

        clauses = []
        args: list[Any] = []
        if q:
            like = f"%{q}%"
            clauses.append(
                "(LOWER(file_name) LIKE ? OR LOWER(text_snippet) LIKE ? OR LOWER(links_json) LIKE ? OR LOWER(chat_title) LIKE ?)"
            )
            args.extend([like, like, like, like])
        if ft:
            if ft in ("document", "video", "photo", "audio", "voice", "archive"):
                if ft == "archive":
                    clauses.append("file_ext IN ('zip','rar','7z','tar','gz','bz2','xz')")
                else:
                    clauses.append("(LOWER(mime_type) LIKE ? OR LOWER(file_ext) = ?)")
                    args.extend([f"{ft}/%", ft])
            elif ft in ("link", "url"):
                clauses.append("links_json != '[]'")
            else:
                clauses.append("(LOWER(file_ext) = ? OR LOWER(mime_type) LIKE ?)")
                args.extend([ft, f"%{ft}%"])
        if cf:
            clauses.append("LOWER(chat_title) LIKE ?")
            args.append(f"%{cf}%")

        where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        sql = f"""
            SELECT * FROM messages_index
            {where_sql}
            ORDER BY message_date DESC, message_id DESC
            LIMIT ?
        """
        args.append(int(limit))
        with self._lock:
            rows = self._conn.execute(sql, args).fetchall()
            out = []
            for r in rows:
                d = dict(r)
                try:
                    d["links"] = json.loads(d.pop("links_json", "[]"))
                except Exception:
                    d["links"] = []
                d["has_file"] = bool(d.get("has_file"))
                d["protected_content"] = bool(d.get("protected_content"))
                out.append(d)
            return out

    # ── Downloads Ledger ─────────────────────────────────────────────────────

    def find_verified_download(
        self,
        chat_id: int,
        message_id: int,
        file_unique_id: str = "",
        dest_folder: Path | None = None,
    ) -> dict[str, Any] | None:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM downloads
                WHERE ((chat_id = ? AND message_id = ?)
                       OR (file_unique_id != '' AND file_unique_id = ?))
                  AND status = 'verified'
                ORDER BY id DESC
                """,
                (int(chat_id), int(message_id), str(file_unique_id or "")),
            ).fetchall()
            for r in rows:
                d = dict(r)
                p = Path(d["dest_path"])
                if not p.is_file():
                    continue
                if dest_folder is not None and p.parent.resolve() != dest_folder.resolve():
                    continue
                return d
            return None

    def record_download(
        self,
        chat_id: int,
        message_id: int,
        file_unique_id: str,
        file_name: str,
        dest_path: str,
        file_size: int,
        sha256: str,
        status: str,
    ) -> None:
        now = _utc_now_iso()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO downloads(
                    chat_id, message_id, file_unique_id, file_name,
                    dest_path, file_size, sha256, status, downloaded_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    int(chat_id),
                    int(message_id),
                    str(file_unique_id or ""),
                    str(file_name),
                    str(dest_path),
                    int(file_size),
                    str(sha256),
                    str(status),
                    now,
                ),
            )
            self._conn.commit()

    def list_downloads(self, limit: int = 25) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM downloads ORDER BY id DESC LIMIT ?",
                (int(limit),),
            ).fetchall()
            return [dict(r) for r in rows]

    # ── Alerts & Stats ───────────────────────────────────────────────────────

    def add_alert(self, level: str, code: str, message: str) -> int:
        now = _utc_now_iso()
        with self._lock:
            # Deduplicate consecutive identical unacknowledged alerts
            prev = self._conn.execute(
                "SELECT id FROM service_alerts WHERE acknowledged = 0 AND code = ? AND message = ? ORDER BY id DESC LIMIT 1",
                (str(code), str(message)),
            ).fetchone()
            if prev:
                return int(prev["id"])
            cur = self._conn.execute(
                "INSERT INTO service_alerts(level, code, message, created_at, acknowledged) VALUES (?, ?, ?, ?, 0)",
                (str(level), str(code), str(message), now),
            )
            self._conn.commit()
            return int(cur.lastrowid)

    def get_unacknowledged_alerts(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM service_alerts WHERE acknowledged = 0 ORDER BY id ASC LIMIT ?",
                (int(limit),),
            ).fetchall()
            return [dict(r) for r in rows]

    def acknowledge_alerts(self, alert_ids: list[int] | None = None) -> None:
        with self._lock:
            if alert_ids:
                placeholders = ",".join("?" for _ in alert_ids)
                self._conn.execute(
                    f"UPDATE service_alerts SET acknowledged = 1 WHERE id IN ({placeholders})",
                    [int(x) for x in alert_ids],
                )
            else:
                self._conn.execute("UPDATE service_alerts SET acknowledged = 1 WHERE acknowledged = 0")
            self._conn.commit()

    # ── Historical Scan State & Per-Chat Checkpoints ─────────────────────────

    def get_historical_scan_state(self) -> dict[str, Any]:
        with self._lock:
            row = self._conn.execute("SELECT * FROM historical_scan_state WHERE id = 1").fetchone()
            if row is None:
                return {
                    "status": "idle",
                    "total_chats": 0,
                    "chats_scanned": 0,
                    "messages_scanned": 0,
                    "github_links_found": 0,
                    "gdrive_links_found": 0,
                    "duplicate_links_skipped": 0,
                    "current_chat_id": 0,
                    "current_chat_title": "",
                    "started_at": "",
                    "updated_at": "",
                    "completed_at": "",
                    "last_error": "",
                }
            return dict(row)

    def update_historical_scan_state(self, **fields: Any) -> dict[str, Any]:
        allowed = {
            "status", "total_chats", "chats_scanned", "messages_scanned",
            "github_links_found", "gdrive_links_found", "duplicate_links_skipped",
            "current_chat_id", "current_chat_title", "started_at", "completed_at", "last_error",
        }
        updates = {k: v for k, v in fields.items() if k in allowed}
        updates["updated_at"] = _utc_now_iso()
        with self._lock:
            set_sql = ", ".join(f"{k} = ?" for k in updates)
            vals = list(updates.values())
            self._conn.execute(f"UPDATE historical_scan_state SET {set_sql} WHERE id = 1", vals)
            self._conn.commit()
            return self.get_historical_scan_state()

    def reset_historical_scan(self) -> dict[str, Any]:
        now = _utc_now_iso()
        with self._lock:
            self._conn.execute("DELETE FROM historical_chat_progress")
            self._conn.execute(
                """
                UPDATE historical_scan_state SET
                    status = 'idle',
                    total_chats = 0,
                    chats_scanned = 0,
                    messages_scanned = 0,
                    github_links_found = 0,
                    gdrive_links_found = 0,
                    duplicate_links_skipped = 0,
                    current_chat_id = 0,
                    current_chat_title = '',
                    started_at = '',
                    updated_at = ?,
                    completed_at = '',
                    last_error = ''
                WHERE id = 1
                """,
                (now,),
            )
            self._conn.commit()
            return self.get_historical_scan_state()

    def get_historical_chat(self, chat_id: int) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM historical_chat_progress WHERE chat_id = ?",
                (int(chat_id),),
            ).fetchone()
            return dict(row) if row else None

    def upsert_historical_chat(
        self,
        chat_id: int,
        chat_title: str = "",
        chat_type: str = "",
        *,
        status: str | None = None,
        highest_msg_id: int | None = None,
        cursor_msg_id: int | None = None,
        delta_msgs: int = 0,
        delta_github: int = 0,
        delta_gdrive: int = 0,
        delta_dups: int = 0,
        last_error: str | None = None,
    ) -> dict[str, Any]:
        now = _utc_now_iso()
        cid = int(chat_id)
        with self._lock:
            cur = self.get_historical_chat(cid)
            if cur is None:
                self._conn.execute(
                    """
                    INSERT INTO historical_chat_progress(
                        chat_id, chat_title, chat_type, status, highest_msg_id, cursor_msg_id,
                        messages_scanned, github_links, gdrive_links, duplicates_skipped,
                        last_error, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        cid,
                        str(chat_title or ""),
                        str(chat_type or ""),
                        str(status or "pending"),
                        int(highest_msg_id or 0),
                        int(cursor_msg_id or 0),
                        max(0, int(delta_msgs)),
                        max(0, int(delta_github)),
                        max(0, int(delta_gdrive)),
                        max(0, int(delta_dups)),
                        str(last_error or ""),
                        now,
                    ),
                )
            else:
                self._conn.execute(
                    """
                    UPDATE historical_chat_progress SET
                        chat_title = COALESCE(NULLIF(?, ''), chat_title),
                        chat_type = COALESCE(NULLIF(?, ''), chat_type),
                        status = COALESCE(?, status),
                        highest_msg_id = COALESCE(?, highest_msg_id),
                        cursor_msg_id = COALESCE(?, cursor_msg_id),
                        messages_scanned = messages_scanned + ?,
                        github_links = github_links + ?,
                        gdrive_links = gdrive_links + ?,
                        duplicates_skipped = duplicates_skipped + ?,
                        last_error = COALESCE(?, last_error),
                        updated_at = ?
                    WHERE chat_id = ?
                    """,
                    (
                        str(chat_title or ""),
                        str(chat_type or ""),
                        status,
                        int(highest_msg_id) if highest_msg_id is not None else None,
                        int(cursor_msg_id) if cursor_msg_id is not None else None,
                        int(delta_msgs),
                        int(delta_github),
                        int(delta_gdrive),
                        int(delta_dups),
                        last_error,
                        now,
                        cid,
                    ),
                )
            self._conn.commit()
            return self.get_historical_chat(cid) or {}

    def list_historical_chats(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM historical_chat_progress ORDER BY updated_at DESC"
            ).fetchall()
            return [dict(r) for r in rows]

    def get_stats(
        self,
        github_txt_path: Path | None = None,
        gdrive_txt_path: Path | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            chats = self._conn.execute("SELECT COUNT(*) FROM checkpoints").fetchone()[0]
            msgs = self._conn.execute("SELECT COUNT(*) FROM messages_index").fetchone()[0]
            links = self._conn.execute("SELECT COUNT(*) FROM seen_links").fetchone()[0]
            files = self._conn.execute("SELECT COUNT(*) FROM messages_index WHERE has_file = 1").fetchone()[0]
            dls = self._conn.execute("SELECT COUNT(*) FROM downloads WHERE status = 'verified'").fetchone()[0]
            alerts = self._conn.execute("SELECT COUNT(*) FROM service_alerts WHERE acknowledged = 0").fetchone()[0]
            gh_links = self._conn.execute(
                "SELECT COUNT(*) FROM seen_links WHERE domain_type = 'github'"
            ).fetchone()[0]
            gd_links = self._conn.execute(
                "SELECT COUNT(*) FROM seen_links WHERE domain_type = 'google_drive'"
            ).fetchone()[0]

            gh_exported = 0
            if github_txt_path is not None:
                gh_exported = self._conn.execute(
                    "SELECT COUNT(*) FROM txt_exports WHERE txt_path = ?",
                    (str(github_txt_path.resolve()),),
                ).fetchone()[0]
            gd_exported = 0
            if gdrive_txt_path is not None:
                gd_exported = self._conn.execute(
                    "SELECT COUNT(*) FROM txt_exports WHERE txt_path = ?",
                    (str(gdrive_txt_path.resolve()),),
                ).fetchone()[0]

            return {
                "monitored_chats": int(chats),
                "indexed_messages": int(msgs),
                "extracted_links": int(links),
                "github_links_found": int(gh_links),
                "gdrive_links_found": int(gd_links),
                "github_exported_links": int(gh_exported),
                "gdrive_exported_links": int(gd_exported),
                "discovered_files": int(files),
                "verified_downloads": int(dls),
                "unacknowledged_alerts": int(alerts),
            }
