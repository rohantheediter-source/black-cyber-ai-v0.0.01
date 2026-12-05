"""core/runtime_setup.py — Consented first-run management for Playwright Chromium & FFmpeg.

No silent downloads: downloads run only after explicit user confirmation, verify
independent SHA-256 checksums before extraction (for FFmpeg), and use Playwright's
bundled Node CLI driver in frozen --onefile mode instead of sys.executable -m.
"""
from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import tempfile
import threading
import zipfile
from pathlib import Path
from typing import Callable

from core.paths import get_data_dir

FFMPEG_RELEASE_URL = "https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip"
FFMPEG_SHA256_URL = "https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip.sha256"
_SHA256_RE = re.compile(r"\b([0-9a-fA-F]{64})\b")


def get_ffmpeg_bin_dir() -> Path:
    return get_data_dir() / "runtime" / "ffmpeg" / "bin"


def ensure_ffmpeg_on_path() -> Path | None:
    """Prepend local runtime FFmpeg bin directory to PATH if ffmpeg.exe exists."""
    bin_dir = get_ffmpeg_bin_dir()
    exe = bin_dir / ("ffmpeg.exe" if os.name == "nt" else "ffmpeg")
    if exe.is_file():
        cur = os.environ.get("PATH", "")
        parts = cur.split(os.pathsep) if cur else []
        if str(bin_dir) not in parts:
            os.environ["PATH"] = f"{bin_dir}{os.pathsep}{cur}" if cur else str(bin_dir)
        return exe
    found = shutil.which("ffmpeg")
    return Path(found) if found else None


def is_playwright_chromium_installed() -> bool:
    if os.name == "nt":
        local_app = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        pw_dir = Path(local_app) / "ms-playwright"
    else:
        pw_dir = Path.home() / ".cache" / "ms-playwright"
    if not pw_dir.is_dir():
        return False
    return any(pw_dir.glob("chromium-*"))


def missing_runtime_dependencies() -> list[str]:
    missing: list[str] = []
    if not is_playwright_chromium_installed():
        missing.append("playwright_chromium")
    if ensure_ffmpeg_on_path() is None:
        missing.append("ffmpeg")
    return missing


def verify_sha256(file_path: Path, expected_sha256: str) -> bool:
    expected = (expected_sha256 or "").strip().lower()
    if not re.fullmatch(r"[0-9a-f]{64}", expected):
        return False
    h = hashlib.sha256()
    with open(file_path, "rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest().lower() == expected


def safe_extract_ffmpeg(zip_path: Path, target_bin_dir: Path) -> Path:
    """Safely extract only ffmpeg.exe & ffprobe.exe with Zip-Slip protection."""
    target_bin_dir.mkdir(parents=True, exist_ok=True)
    resolved_target = target_bin_dir.resolve()
    wanted = {"ffmpeg.exe", "ffprobe.exe"} if os.name == "nt" else {"ffmpeg", "ffprobe"}
    extracted_ffmpeg: Path | None = None

    with zipfile.ZipFile(zip_path, "r") as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            member_name = info.filename.replace("\\", "/")
            if member_name.startswith("/") or ".." in Path(member_name).parts or ":" in member_name:
                raise ValueError(f"Unsafe zip member path rejected: {info.filename}")
            base = Path(member_name).name.lower()
            if base not in wanted:
                continue
            dest = (resolved_target / base).resolve()
            if dest.parent != resolved_target:
                raise ValueError(f"Zip-Slip traversal rejected for {info.filename}")
            tmp = dest.with_name(f"{dest.name}.tmp")
            with zf.open(info, "r") as src_f, open(tmp, "wb") as out_f:
                shutil.copyfileobj(src_f, out_f)
            os.replace(tmp, dest)
            if base.startswith("ffmpeg"):
                extracted_ffmpeg = dest

    if extracted_ffmpeg is None or not extracted_ffmpeg.is_file():
        raise FileNotFoundError("ffmpeg binary was not found inside the downloaded archive.")
    return extracted_ffmpeg


def _fetch_expected_sha256(sha_url: str = FFMPEG_SHA256_URL) -> str:
    import requests
    resp = requests.get(sha_url, timeout=20)
    resp.raise_for_status()
    m = _SHA256_RE.search(resp.text)
    if not m:
        raise ValueError("Could not parse a valid 64-char SHA-256 checksum from official hash source.")
    return m.group(1).lower()


def install_ffmpeg(
    log_fn: Callable[[str], None] | None = None,
    expected_sha256: str | None = None,
    zip_url: str = FFMPEG_RELEASE_URL,
    sha_url: str = FFMPEG_SHA256_URL,
) -> tuple[bool, str]:
    """Download FFmpeg over HTTPS, strictly verify SHA-256 before extraction, and install."""
    import requests

    def _log(msg: str) -> None:
        if log_fn:
            log_fn(msg)

    tmp_zip: Path | None = None
    try:
        expected = expected_sha256.strip().lower() if expected_sha256 else _fetch_expected_sha256(sha_url)
        if not re.fullmatch(r"[0-9a-f]{64}", expected):
            return False, "Invalid expected SHA-256 checksum."

        _log("SYS: Downloading official FFmpeg release (Gyan.dev)…")
        with tempfile.NamedTemporaryFile(prefix="bcai_ffmpeg_", suffix=".zip", delete=False) as tf:
            tmp_zip = Path(tf.name)
        with requests.get(zip_url, stream=True, timeout=60) as resp:
            resp.raise_for_status()
            with open(tmp_zip, "wb") as out_f:
                for chunk in resp.iter_content(chunk_size=65536):
                    if chunk:
                        out_f.write(chunk)

        if not verify_sha256(tmp_zip, expected):
            tmp_zip.unlink(missing_ok=True)
            return False, "FFmpeg SHA-256 verification failed; archive deleted without extraction."

        exe_path = safe_extract_ffmpeg(tmp_zip, get_ffmpeg_bin_dir())
        ensure_ffmpeg_on_path()
        _log(f"SYS: FFmpeg verified (SHA-256 OK) and installed at {exe_path.parent}")
        return True, str(exe_path)
    except Exception as exc:
        return False, f"FFmpeg setup failed: {exc}"
    finally:
        if tmp_zip is not None:
            tmp_zip.unlink(missing_ok=True)


def install_playwright_chromium(log_fn: Callable[[str], None] | None = None) -> tuple[bool, str]:
    """Install Playwright Chromium using Playwright's bundled Node CLI driver."""
    try:
        from playwright._impl._driver import compute_driver_executable
        node_exe, cli_js = compute_driver_executable()
        if log_fn:
            log_fn("SYS: Installing Playwright Chromium browser (official Microsoft CDN)…")
        proc = subprocess.run(
            [str(node_exe), str(cli_js), "install", "chromium"],
            capture_output=True,
            text=True,
            timeout=600,
        )
        if proc.returncode == 0:
            if log_fn:
                log_fn("SYS: Playwright Chromium browser ready.")
            return True, "Playwright Chromium installed."
        err = (proc.stderr or proc.stdout or "").strip()
        return False, f"Playwright install failed (exit {proc.returncode}): {err[-300:]}"
    except Exception as exc:
        return False, f"Playwright install error: {exc}"


def prompt_and_install_runtime_dependencies_async(
    confirm_fn: Callable[[str, str], bool],
    log_fn: Callable[[str], None] | None = None,
) -> None:
    """Prompt the user first; only install missing Playwright/FFmpeg if explicitly approved."""
    missing = missing_runtime_dependencies()
    if not missing:
        return

    parts: list[str] = []
    if "playwright_chromium" in missing:
        parts.append("• Playwright Chromium browser (~160 MB, official Playwright CDN)")
    if "ffmpeg" in missing:
        parts.append("• FFmpeg essentials (~80 MB, Gyan.dev HTTPS + SHA-256 verified)")

    approved = confirm_fn(
        "Optional Runtime Setup",
        "Some features (browser automation / media conversion) need external open-source runtimes:\n\n"
        + "\n".join(parts)
        + "\n\nDownload and install them now?",
    )
    if not approved:
        if log_fn:
            log_fn("SYS: Optional Playwright/FFmpeg setup skipped by user.")
        return

    def _worker() -> None:
        if "playwright_chromium" in missing:
            ok, msg = install_playwright_chromium(log_fn)
            if not ok and log_fn:
                log_fn(f"SYS: {msg}")
        if "ffmpeg" in missing:
            ok, msg = install_ffmpeg(log_fn)
            if not ok and log_fn:
                log_fn(f"SYS: {msg}")

    threading.Thread(target=_worker, name="bcai-runtime-setup", daemon=True).start()
