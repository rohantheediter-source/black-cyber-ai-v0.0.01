"""core/telegram/security.py — Secure credential/session storage (Windows DPAPI),
path sanitization, and secret redaction for the Telegram intelligence monitor.
"""
from __future__ import annotations

import base64
import ctypes
from ctypes import wintypes
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import sys
import threading
import time
from typing import Any

_ENV_DATA_DIR = "BCAI_TELEGRAM_DATA_DIR"
_DPAPI_PREFIX = b"DPAPI1:"
_FERNET_PREFIX = b"FRNT1:"
_WIN_RESERVED_NAMES = frozenset({
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
})
_INVALID_WIN_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_KNOWN_FOLDER_IDS = {
    "desktop": "{B4BFCC3A-DB2C-424C-B029-7FE99A87C641}",
    "downloads": "{374DE290-123F-4565-9164-39C4925E467B}",
    "documents": "{FDD39AD0-238F-46AF-ADB4-6C85480369C7}",
    "pictures": "{33E28130-4E1E-4676-835A-98395C3BC3BB}",
    "music": "{4BD8D571-6D19-48D3-BE97-422220080E43}",
    "videos": "{18989B1D-99B5-455B-841C-AB7C74E4DDFC}",
}


def get_base_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent
    return Path(__file__).resolve().parent.parent.parent


def get_data_dir() -> Path:
    """Return private per-user storage directory for Telegram monitor state."""
    override = (os.environ.get(_ENV_DATA_DIR) or "").strip()
    if override:
        base = Path(override).expanduser()
    elif sys.platform == "win32":
        local_app = (
            os.environ.get("LOCALAPPDATA")
            or str(Path.home() / "AppData" / "Local")
        )
        base = Path(local_app) / "BlackCyberAI" / "telegram_monitor"
    else:
        base = Path.home() / ".local" / "share" / "BlackCyberAI" / "telegram_monitor"
    base.mkdir(parents=True, exist_ok=True)
    _harden_dir_permissions(base)
    return base


def _harden_dir_permissions(path: Path) -> None:
    try:
        if sys.platform != "win32":
            os.chmod(path, 0o700)
    except OSError:
        pass


def _harden_file_permissions(path: Path) -> None:
    try:
        if sys.platform != "win32":
            os.chmod(path, 0o600)
    except OSError:
        pass


# ── Windows DPAPI Encryption ─────────────────────────────────────────────────

class _DATA_BLOB(ctypes.Structure):
    _fields_ = [
        ("cbData", wintypes.DWORD),
        ("pbData", ctypes.POINTER(ctypes.c_ubyte)),
    ]


def _dpapi_protect_win(plaintext: bytes) -> bytes:
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.LocalFree.argtypes = [wintypes.HLOCAL]
    kernel32.LocalFree.restype = wintypes.HLOCAL

    buf = (ctypes.c_ubyte * max(1, len(plaintext)))(*plaintext) if plaintext else (ctypes.c_ubyte * 1)(0)
    in_blob = _DATA_BLOB(len(plaintext), ctypes.cast(buf, ctypes.POINTER(ctypes.c_ubyte)))
    out_blob = _DATA_BLOB()
    # CRYPTPROTECT_UI_FORBIDDEN = 0x01
    ok = crypt32.CryptProtectData(
        ctypes.byref(in_blob),
        "BlackCyberAI Telegram Monitor",
        None,
        None,
        None,
        0x01,
        ctypes.byref(out_blob),
    )
    if not ok:
        err = ctypes.get_last_error()
        raise OSError(err, f"CryptProtectData failed with error {err}")
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        if out_blob.pbData:
            kernel32.LocalFree(ctypes.cast(out_blob.pbData, wintypes.HLOCAL))


def _dpapi_unprotect_win(ciphertext: bytes) -> bytes:
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.LocalFree.argtypes = [wintypes.HLOCAL]
    kernel32.LocalFree.restype = wintypes.HLOCAL

    buf = (ctypes.c_ubyte * max(1, len(ciphertext)))(*ciphertext)
    in_blob = _DATA_BLOB(len(ciphertext), ctypes.cast(buf, ctypes.POINTER(ctypes.c_ubyte)))
    out_blob = _DATA_BLOB()
    ok = crypt32.CryptUnprotectData(
        ctypes.byref(in_blob),
        None,
        None,
        None,
        None,
        0x01,
        ctypes.byref(out_blob),
    )
    if not ok:
        err = ctypes.get_last_error()
        raise OSError(err, f"CryptUnprotectData failed with error {err}")
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        if out_blob.pbData:
            kernel32.LocalFree(ctypes.cast(out_blob.pbData, wintypes.HLOCAL))


def _fallback_fernet_key(salt_dir: Path) -> bytes:
    from cryptography.fernet import Fernet
    key_file = salt_dir / ".local_key"
    if key_file.exists():
        raw = key_file.read_bytes().strip()
        if raw:
            return raw
    raw = Fernet.generate_key()
    key_file.write_bytes(raw)
    _harden_file_permissions(key_file)
    return raw


def protect_bytes(plaintext: bytes, data_dir: Path | None = None) -> bytes:
    """Encrypt secret bytes using Windows DPAPI (or Fernet on non-Windows)."""
    if sys.platform == "win32":
        return _DPAPI_PREFIX + _dpapi_protect_win(plaintext)
    from cryptography.fernet import Fernet
    d = data_dir or get_data_dir()
    token = Fernet(_fallback_fernet_key(d)).encrypt(plaintext)
    return _FERNET_PREFIX + token


def unprotect_bytes(blob: bytes, data_dir: Path | None = None) -> bytes:
    """Decrypt secret bytes previously written by protect_bytes()."""
    if blob.startswith(_DPAPI_PREFIX):
        if sys.platform != "win32":
            raise RuntimeError("DPAPI-protected blob cannot be decrypted on non-Windows host")
        return _dpapi_unprotect_win(blob[len(_DPAPI_PREFIX):])
    if blob.startswith(_FERNET_PREFIX):
        from cryptography.fernet import Fernet
        d = data_dir or get_data_dir()
        return Fernet(_fallback_fernet_key(d)).decrypt(blob[len(_FERNET_PREFIX):])
    raise ValueError("Unsupported secret envelope format")


class SecretStore:
    """Encrypted local store for Telegram API credentials, session string, and IPC token."""

    def __init__(self, data_dir: Path | None = None):
        self._dir = data_dir or get_data_dir()
        self._dir.mkdir(parents=True, exist_ok=True)
        self._path = self._dir / "secrets.dat"
        self._lock = threading.RLock()

    @property
    def path(self) -> Path:
        return self._path

    def load(self) -> dict[str, Any]:
        with self._lock:
            if not self._path.exists():
                return {}
            raw = self._path.read_bytes()
            if not raw:
                return {}
            plain = unprotect_bytes(raw, self._dir)
            data = json.loads(plain.decode("utf-8"))
            return data if isinstance(data, dict) else {}

    def save(self, data: dict[str, Any]) -> None:
        with self._lock:
            self._dir.mkdir(parents=True, exist_ok=True)
            encoded = json.dumps(data, ensure_ascii=False).encode("utf-8")
            protected = protect_bytes(encoded, self._dir)
            tmp = self._path.with_name(f"{self._path.name}.{os.getpid()}.tmp")
            tmp.write_bytes(protected)
            _harden_file_permissions(tmp)
            for attempt in range(20):
                try:
                    os.replace(tmp, self._path)
                    _harden_file_permissions(self._path)
                    return
                except PermissionError:
                    if attempt == 19:
                        raise
                    time.sleep(0.05)

    def update(self, **fields: Any) -> dict[str, Any]:
        with self._lock:
            cur = self.load()
            for k, v in fields.items():
                if v is None:
                    cur.pop(k, None)
                else:
                    cur[k] = v
            self.save(cur)
            return cur

    def get_ipc_token(self) -> str:
        with self._lock:
            cur = self.load()
            tok = str(cur.get("ipc_token") or "").strip()
            if len(tok) >= 24:
                return tok
            tok = secrets.token_urlsafe(32)
            cur["ipc_token"] = tok
            self.save(cur)
            return tok

    def get_credentials(self) -> dict[str, Any]:
        cur = self.load()
        api_id = cur.get("api_id")
        try:
            api_id_int = int(api_id) if api_id else 0
        except (TypeError, ValueError):
            api_id_int = 0
        return {
            "api_id": api_id_int,
            "api_hash": str(cur.get("api_hash") or "").strip(),
            "phone": str(cur.get("phone") or "").strip(),
            "session_string": str(cur.get("session_string") or "").strip(),
        }

    def clear_session(self, clear_api_creds: bool = False) -> None:
        with self._lock:
            cur = self.load()
            cur.pop("session_string", None)
            if clear_api_creds:
                cur.pop("api_id", None)
                cur.pop("api_hash", None)
                cur.pop("phone", None)
            self.save(cur)


# ── Path & Filename Sanitization ─────────────────────────────────────────────

def _win_known_folder(name: str) -> Path | None:
    if sys.platform != "win32":
        return None
    guid_str = _KNOWN_FOLDER_IDS.get(name.lower())
    if not guid_str:
        return None
    try:
        import uuid

        class _GUID(ctypes.Structure):
            _fields_ = [
                ("Data1", wintypes.DWORD),
                ("Data2", wintypes.WORD),
                ("Data3", wintypes.WORD),
                ("Data4", ctypes.c_ubyte * 8),
            ]

        u = uuid.UUID(guid_str)
        fid = _GUID(
            u.time_low,
            u.time_mid,
            u.time_hi_version,
            (ctypes.c_ubyte * 8)(*u.bytes[8:]),
        )
        buf = ctypes.c_wchar_p()
        if ctypes.windll.shell32.SHGetKnownFolderPath(ctypes.byref(fid), 0, None, ctypes.byref(buf)) == 0:
            p = Path(buf.value)
            ctypes.windll.ole32.CoTaskMemFree(buf)
            if p.exists():
                return p
    except Exception:
        pass
    return None


def resolve_user_folder(raw: str) -> Path:
    """Resolve a user-supplied folder path or shortcut ('desktop', 'downloads', etc.)."""
    text = str(raw or "").strip().strip('"').strip("'")
    if not text:
        raise ValueError("Destination folder path is required.")

    shortcuts = {
        "desktop": _win_known_folder("desktop") or (Path.home() / "Desktop"),
        "downloads": _win_known_folder("downloads") or (Path.home() / "Downloads"),
        "documents": _win_known_folder("documents") or (Path.home() / "Documents"),
        "pictures": _win_known_folder("pictures") or (Path.home() / "Pictures"),
        "music": _win_known_folder("music") or (Path.home() / "Music"),
        "videos": _win_known_folder("videos") or (Path.home() / "Videos"),
        "home": Path.home(),
    }

    norm = text.replace("\\", "/")
    head, sep, rest = norm.partition("/")
    head_l = head.lower().strip()
    if head_l in shortcuts:
        base = shortcuts[head_l]
        if sep and rest.strip("/"):
            return (base / rest.strip("/")).resolve()
        return base.resolve()

    p = Path(os.path.expandvars(text)).expanduser()
    return p.resolve()


def sanitize_filename(raw_name: str, default_name: str = "telegram_file") -> str:
    """Sanitize a filename against path traversal and invalid Windows characters."""
    raw = str(raw_name or "").replace("\\", "/").strip()
    base = raw.rsplit("/", 1)[-1].strip()
    cleaned = _INVALID_WIN_CHARS.sub("_", base).strip(" .")
    if not cleaned or cleaned in (".", ".."):
        cleaned = default_name
    stem, dot, ext = cleaned.partition(".")
    if stem.upper() in _WIN_RESERVED_NAMES:
        stem = f"_{stem}"
        cleaned = f"{stem}{dot}{ext}" if dot else stem
    if len(cleaned) > 180:
        p = Path(cleaned)
        ext_s = p.suffix[:20]
        cleaned = p.stem[: 180 - len(ext_s)] + ext_s
    return cleaned


def sanitize_txt_filename(raw_name: str) -> str:
    """Sanitize a user-provided TXT filename, ensuring a .txt extension."""
    cleaned = sanitize_filename(raw_name, default_name="")
    if not cleaned:
        raise ValueError("TXT filename is required.")
    if not cleaned.lower().endswith(".txt"):
        cleaned = f"{cleaned}.txt"
    return cleaned


def redact_secrets(text: str, extra_secrets: list[str] | None = None) -> str:
    """Mask sensitive values before writing logs or returning diagnostics."""
    out = str(text or "")
    for sec in extra_secrets or ():
        s = str(sec or "").strip()
        if len(s) >= 6 and s in out:
            out = out.replace(s, "***REDACTED***")
    return out


def compute_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def safe_b64_token_hash(value: str) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(value.encode("utf-8")).digest()).decode("ascii")
