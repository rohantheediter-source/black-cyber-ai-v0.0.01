"""core/paths.py — Frozen resource resolution, persistent user data directory, and safe migration.

Separates read-only bundled assets (sys._MEIPASS in PyInstaller --onefile) from
persistent user data (%LOCALAPPDATA%\\BlackCyberAI on Windows). Never falls back to
%TEMP% for credentials, memory, logs, or databases.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


class PersistentStorageError(RuntimeError):
    """Raised when no writable permanent directory is available."""


_ENV_DATA_DIR = "BLACK_CYBER_AI_DATA_DIR"
_WIN_RESERVED_NAMES = frozenset({
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
})

_MIGRATE_FILES = (
    "config/api_keys.json",
    "memory/long_term.json",
    "memory/routines.json",
)
_MIGRATE_DIRS = (
    "config/certs",
    "config/wake_models",
    "memory/tasks",
    "reports",
    "uploads",
    "logs",
)


def is_frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


def get_resource_dir() -> Path:
    """Return read-only directory containing bundled assets (sys._MEIPASS when frozen)."""
    if is_frozen():
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            return Path(meipass)
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def validate_override_dir(raw: str) -> Path:
    """Validate BLACK_CYBER_AI_DATA_DIR override path strictly."""
    text = str(raw or "").strip()
    if not text or "\x00" in text:
        raise PersistentStorageError("Invalid BLACK_CYBER_AI_DATA_DIR: empty or contains null byte.")
    p = Path(text).expanduser()
    for part in p.parts:
        stem = part.rstrip("\\/").split(".")[0].upper()
        if stem in _WIN_RESERVED_NAMES:
            raise PersistentStorageError(
                f"Invalid BLACK_CYBER_AI_DATA_DIR: reserved device name '{part}'."
            )
    if p.exists() and not p.is_dir():
        raise PersistentStorageError(
            f"Invalid BLACK_CYBER_AI_DATA_DIR: '{p}' exists and is not a directory."
        )
    return p.resolve()


def _probe_writable_dir(path: Path) -> bool:
    """Create directory if needed and verify real write/delete access."""
    try:
        path.mkdir(parents=True, exist_ok=True)
        probe = path / f".bcai_write_probe_{os.getpid()}"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink(missing_ok=True)
        return True
    except OSError:
        return False


def _permanent_candidates() -> list[Path]:
    """Return permanent per-user directories only (never %TEMP%)."""
    if sys.platform == "win32":
        candidates: list[Path] = []
        local_app = (os.environ.get("LOCALAPPDATA") or "").strip()
        if local_app:
            candidates.append(Path(local_app) / "BlackCyberAI")
        else:
            candidates.append(Path.home() / "AppData" / "Local" / "BlackCyberAI")
        roaming = (os.environ.get("APPDATA") or "").strip()
        if roaming:
            candidates.append(Path(roaming) / "BlackCyberAI")
        candidates.append(Path.home() / ".blackcyberai")
        return candidates
    return [
        Path.home() / ".local" / "share" / "BlackCyberAI",
        Path.home() / ".blackcyberai",
    ]


def _prompt_permanent_dir_qt() -> Path | None:
    """Ask user via Qt dialog to select a writable permanent folder."""
    try:
        from PyQt6.QtWidgets import QApplication, QFileDialog, QMessageBox
        app = QApplication.instance()
        if app is None:
            return None
        QMessageBox.warning(
            None,
            "Black Cyber AI — Storage Location Required",
            "Default permanent storage (%LOCALAPPDATA%\\BlackCyberAI) is not writable.\n"
            "Please select a permanent writable folder for your Black Cyber AI settings, "
            "memory, and API keys.",
        )
        chosen = QFileDialog.getExistingDirectory(
            None, "Select Permanent Black Cyber AI Data Folder"
        )
        if not chosen:
            return None
        return validate_override_dir(chosen)
    except Exception:
        return None


def get_data_dir(interactive: bool = False) -> Path:
    """Return persistent user data directory. Never falls back to %TEMP%."""
    override_raw = (os.environ.get(_ENV_DATA_DIR) or "").strip()
    if override_raw:
        override = validate_override_dir(override_raw)
        if _probe_writable_dir(override):
            return override
        raise PersistentStorageError(
            f"Configured {_ENV_DATA_DIR} is not writable: {override}"
        )

    if not is_frozen():
        return Path(__file__).resolve().parent.parent

    for cand in _permanent_candidates():
        if _probe_writable_dir(cand):
            return cand

    if interactive:
        chosen = _prompt_permanent_dir_qt()
        if chosen is not None and _probe_writable_dir(chosen):
            os.environ[_ENV_DATA_DIR] = str(chosen)
            return chosen

    raise PersistentStorageError(
        "No writable permanent storage directory found (checked %LOCALAPPDATA%\\BlackCyberAI "
        "and user home). Set BLACK_CYBER_AI_DATA_DIR to a writable permanent folder."
    )


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _copy_if_absent(src: Path, dst: Path) -> str:
    """Copy src -> dst atomically if dst does not exist. Never overwrites or deletes src."""
    if dst.exists():
        return "skipped_exists"
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(f"{dst.name}.tmp.{os.getpid()}")
    try:
        shutil.copy2(src, tmp)
        if tmp.stat().st_size != src.stat().st_size or _sha256_file(tmp) != _sha256_file(src):
            tmp.unlink(missing_ok=True)
            raise OSError(f"Copy integrity verification failed for {src} -> {dst}")
        os.replace(tmp, dst)
        return "copied"
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def migrate_legacy_data_if_needed(
    src_root: Path | None = None,
    dst_root: Path | None = None,
) -> dict[str, Any]:
    """Non-destructively copy legacy data beside the EXE to %LOCALAPPDATA%\\BlackCyberAI.

    Never deletes, moves, or overwrites existing files at destination or source.
    """
    if src_root is None:
        if not is_frozen():
            return {"status": "skipped_unfrozen", "copied": [], "skipped": [], "errors": []}
        src_root = Path(sys.executable).resolve().parent
    if dst_root is None:
        dst_root = get_data_dir()

    try:
        if src_root.resolve() == dst_root.resolve():
            return {"status": "same_root", "copied": [], "skipped": [], "errors": []}
    except OSError:
        pass

    report_path = dst_root / ".migration_report.json"
    copied: list[str] = []
    skipped: list[str] = []
    errors: list[str] = []

    def _handle_file(rel: str) -> None:
        s = src_root / rel
        d = dst_root / rel
        if not s.is_file():
            return
        try:
            outcome = _copy_if_absent(s, d)
            if outcome == "copied":
                copied.append(rel)
            else:
                skipped.append(rel)
        except Exception as exc:
            errors.append(f"{rel}: {exc}")

    for rel in _MIGRATE_FILES:
        _handle_file(rel)

    for rel_dir in _MIGRATE_DIRS:
        s_dir = src_root / rel_dir
        if not s_dir.is_dir():
            continue
        for item in sorted(s_dir.rglob("*")):
            if item.is_file():
                rel = item.relative_to(src_root).as_posix()
                _handle_file(rel)

    summary = {
        "timestamp": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "source": str(src_root),
        "destination": str(dst_root),
        "copied": copied,
        "skipped": skipped,
        "errors": errors,
    }
    if copied or skipped or errors:
        try:
            report_path.write_text(json.dumps(summary, indent=2), encoding="utf-8")
        except OSError:
            pass
    return summary
