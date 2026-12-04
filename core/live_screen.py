"""core/live_screen.py — Continuous event-driven Live Screen Sharing manager for Black Cyber AI.

ARCHITECTURE & PRIVACY GUARANTEES
    * Screen sharing is strictly opt-in: capture never starts without explicit
      user consent (`consent_granted=True`), and `stop_sharing()` halts frame
      acquisition and purges in-memory image buffers immediately.
    * Rather than taking slow ad-hoc screenshots per turn, `LiveScreenManager`
      maintains an event-driven visual stream backed by native OS capture
      APIs (`mss` display capture on monitor sources; Win32 `PrintWindow` /
      `BitBlt` on specific window/browser-tab surfaces), computing lightweight
      perceptual deltas (downscaled pixel diff + dHash) and foreground-window
      events so frames only stream to Gemini Live when visual state changes
      (plus sparse keepalives).
    * Holds continuous session context (`active_app`, `active_window_title`,
      tracked UI/error digest, current task steps/progress, and an action
      history ring buffer) consumed by both Live Vision, `SmartTaskRunner`,
      the PyQt6 HUD, and the Web Bridge.
"""
from __future__ import annotations

import base64
import ctypes
import io
import platform
import queue
import re
import sys
import threading
import time
from collections import deque
from dataclasses import asdict, dataclass, field
from typing import Any, Callable, Optional

from PIL import Image

_IS_WINDOWS = sys.platform == "win32" or platform.system() == "Windows"

try:
    import mss  # type: ignore
    _HAVE_MSS = True
except Exception:
    mss = None
    _HAVE_MSS = False

try:
    import numpy as np  # type: ignore
    _HAVE_NUMPY = True
except Exception:
    np = None
    _HAVE_NUMPY = False

if _IS_WINDOWS:
    try:
        import win32con  # type: ignore
        import win32gui  # type: ignore
        import win32process  # type: ignore
        import win32ui  # type: ignore
        _HAVE_WIN32 = True
    except Exception:
        win32con = win32gui = win32process = win32ui = None
        _HAVE_WIN32 = False
else:
    win32con = win32gui = win32process = win32ui = None
    _HAVE_WIN32 = False


_BROWSER_PROCESSES = {
    "chrome.exe", "msedge.exe", "firefox.exe", "brave.exe",
    "opera.exe", "vivaldi.exe", "arc.exe", "comet.exe",
    "chromium.exe",
}

_IGNORED_WINDOW_TITLES = {
    "Program Manager", "Settings", "Windows Input Experience",
    "MSCTFIME UI", "Default IME", "",
}

_SECRET_TEXT_PATTERNS = (
    re.compile(r"AIza[0-9A-Za-z_\-]{20,}"),
    re.compile(r"sk-[0-9A-Za-z_\-]{20,}"),
    re.compile(r"(?i)(password|passcode|api[_-]?key|secret|token|otp)\s*[:=]\s*\S+"),
)


def sanitize_log_text(text: str) -> str:
    """Redact accidental secret/token patterns before logging or broadcasting."""
    s = str(text or "")
    for pat in _SECRET_TEXT_PATTERNS:
        s = pat.sub("[REDACTED]", s)
    return s


@dataclass
class LiveScreenSource:
    source_type: str               # "screen" | "window" | "tab"
    source_id: str                 # e.g. "screen:1", "window:12345", "tab:12345"
    title: str
    app_name: str = ""
    monitor_index: int = 1
    hwnd: int = 0
    rect: tuple[int, int, int, int] = (0, 0, 0, 0)  # (left, top, width, height)
    capture_mode: str = "mss_monitor"
    fallback_note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _own_pids() -> set[int]:
    try:
        from core import appidentity
        return set(appidentity.own_pids())
    except Exception:
        import os
        return {os.getpid()}


def _process_name_for_pid(pid: int) -> str:
    if not pid:
        return ""
    try:
        import psutil
        return psutil.Process(int(pid)).name()
    except Exception:
        return ""


def _clean_tab_title(raw_title: str, app_name: str) -> str:
    title = str(raw_title or "").strip()
    suffixes = (
        " - Google Chrome", " - Microsoft​ Edge", " - Microsoft Edge",
        " - Mozilla Firefox", " - Brave", " - Opera", " - Vivaldi",
        " - Arc", " - Chromium", " — Mozilla Firefox",
    )
    for suf in suffixes:
        if title.endswith(suf):
            title = title[:-len(suf)].strip()
            break
    return title or raw_title or app_name


def list_share_sources(include_windows: bool = True) -> dict[str, list[dict[str, Any]]]:
    """Enumerate available Entire Screen, Application Window, and Browser Tab targets."""
    screens: list[LiveScreenSource] = []
    windows: list[LiveScreenSource] = []
    tabs: list[LiveScreenSource] = []

    if _HAVE_MSS:
        try:
            with mss.mss() as sct:
                mons = list(getattr(sct, "monitors", []) or [])
                if len(mons) > 1:
                    for idx in range(1, len(mons)):
                        m = mons[idx]
                        w, h = int(m.get("width", 0)), int(m.get("height", 0))
                        left, top = int(m.get("left", 0)), int(m.get("top", 0))
                        label = f"Display {idx} ({w}x{h})" + (" [Primary]" if idx == 1 else "")
                        screens.append(LiveScreenSource(
                            source_type="screen",
                            source_id=f"screen:{idx}",
                            title=label,
                            app_name="Entire Screen",
                            monitor_index=idx,
                            rect=(left, top, w, h),
                            capture_mode="mss_monitor",
                        ))
                    if len(mons) > 2:
                        m0 = mons[0]
                        screens.append(LiveScreenSource(
                            source_type="screen",
                            source_id="screen:0",
                            title=f"All Displays Combined ({m0.get('width', 0)}x{m0.get('height', 0)})",
                            app_name="Desktop Virtual Screen",
                            monitor_index=0,
                            rect=(int(m0.get("left", 0)), int(m0.get("top", 0)),
                                  int(m0.get("width", 0)), int(m0.get("height", 0))),
                            capture_mode="mss_monitor",
                        ))
                elif len(mons) == 1:
                    m = mons[0]
                    screens.append(LiveScreenSource(
                        source_type="screen",
                        source_id="screen:0",
                        title=f"Primary Screen ({m.get('width', 0)}x{m.get('height', 0)})",
                        app_name="Entire Screen",
                        monitor_index=0,
                        rect=(int(m.get("left", 0)), int(m.get("top", 0)),
                              int(m.get("width", 0)), int(m.get("height", 0))),
                        capture_mode="mss_monitor",
                    ))
        except Exception:
            pass

    if not screens:
        screens.append(LiveScreenSource(
            source_type="screen",
            source_id="screen:1",
            title="Primary Display",
            app_name="Entire Screen",
            monitor_index=1,
            capture_mode="mss_monitor",
        ))

    if include_windows and _IS_WINDOWS and _HAVE_WIN32:
        own = _own_pids()
        collected: list[tuple[int, str, str, tuple[int, int, int, int]]] = []

        def _enum_cb(hwnd, _extra):
            try:
                if not win32gui.IsWindowVisible(hwnd):
                    return True
                if win32gui.IsIconic(hwnd):
                    return True
                title = (win32gui.GetWindowText(hwnd) or "").strip()
                if not title or title in _IGNORED_WINDOW_TITLES:
                    return True
                ex_style = win32gui.GetWindowLong(hwnd, win32con.GWL_EXSTYLE)
                if ex_style & win32con.WS_EX_TOOLWINDOW:
                    return True
                left, top, right, bottom = win32gui.GetWindowRect(hwnd)
                w, h = right - left, bottom - top
                if w < 120 or h < 80:
                    return True
                _, pid = win32process.GetWindowThreadProcessId(hwnd)
                if pid in own:
                    return True
                proc_name = _process_name_for_pid(pid)
                collected.append((hwnd, title, proc_name, (left, top, w, h)))
            except Exception:
                pass
            return True

        try:
            win32gui.EnumWindows(_enum_cb, None)
        except Exception:
            pass

        for hwnd, title, proc_name, rect in collected:
            app_label = proc_name.replace(".exe", "") if proc_name else "Application"
            windows.append(LiveScreenSource(
                source_type="window",
                source_id=f"window:{hwnd}",
                title=title,
                app_name=app_label,
                hwnd=hwnd,
                rect=rect,
                capture_mode="win32_window",
            ))
            if proc_name.lower() in _BROWSER_PROCESSES:
                tabs.append(LiveScreenSource(
                    source_type="tab",
                    source_id=f"tab:{hwnd}",
                    title=f"{_clean_tab_title(title, app_label)} [{app_label}]",
                    app_name=app_label,
                    hwnd=hwnd,
                    rect=rect,
                    capture_mode="browser_window",
                    fallback_note=(
                        "Captures this browser window's active tab directly via Win32 surface."
                    ),
                ))

    # Include any active Playwright browser tabs if already open (non-intrusive check)
    try:
        from actions import browser_control as _bc
        reg = getattr(_bc, "_registry", None)
        sessions = getattr(reg, "_sessions", None) or {}
        for bname, sess in list(sessions.items()):
            async def _read_pages(_sess=sess):
                ctx = getattr(_sess, "_context", None)
                if ctx is None:
                    return []
                out = []
                for idx, page in enumerate(list(ctx.pages)):
                    try:
                        if page.is_closed():
                            continue
                        ptitle = str(await page.title() or "").strip() or str(page.url or "Browser Tab")
                        out.append((idx, ptitle))
                    except Exception:
                        continue
                return out

            try:
                page_list = sess.run(_read_pages(), timeout=2)
            except Exception:
                page_list = []
            for idx, ptitle in page_list:
                tabs.insert(0, LiveScreenSource(
                    source_type="tab",
                    source_id=f"pwtab:{bname}:{idx}",
                    title=f"{ptitle} [{bname} Tab]",
                    app_name=f"{bname} Tab",
                    hwnd=0,
                    capture_mode="playwright_tab",
                ))
    except Exception:
        pass

    return {
        "screens": [s.to_dict() for s in screens],
        "windows": [w.to_dict() for w in windows],
        "tabs": [t.to_dict() for t in tabs],
        "tab_capability_note": (
            "Browser Tab mode captures live Playwright tabs directly and tracks "
            "open browser windows' active tabs continuously via native Win32/mss."
        ),
    }


def _resolve_source(source: LiveScreenSource | dict | str | None) -> LiveScreenSource:
    if isinstance(source, LiveScreenSource):
        return source
    if isinstance(source, dict) and source.get("source_id"):
        rect_raw = source.get("rect") or (0, 0, 0, 0)
        rect = tuple(int(v) for v in rect_raw[:4]) if len(rect_raw) >= 4 else (0, 0, 0, 0)
        return LiveScreenSource(
            source_type=str(source.get("source_type") or "screen"),
            source_id=str(source.get("source_id")),
            title=str(source.get("title") or source.get("source_id")),
            app_name=str(source.get("app_name") or ""),
            monitor_index=int(source.get("monitor_index") or 1),
            hwnd=int(source.get("hwnd") or 0),
            rect=rect,  # type: ignore[arg-type]
            capture_mode=str(source.get("capture_mode") or "mss_monitor"),
            fallback_note=str(source.get("fallback_note") or ""),
        )
    sources = list_share_sources(include_windows=True)
    if isinstance(source, str) and source.strip():
        target = source.strip()
        for cat in ("screens", "windows", "tabs"):
            for item in sources[cat]:
                if item["source_id"] == target or item["title"].lower() == target.lower():
                    return _resolve_source(item)
        if target.startswith("window:"):
            try:
                hwnd = int(target.split(":", 1)[1])
                return LiveScreenSource(
                    source_type="window", source_id=target,
                    title=f"Window {hwnd}", app_name="Window",
                    hwnd=hwnd, capture_mode="win32_window",
                )
            except Exception:
                pass
    return _resolve_source(sources["screens"][0])


def _foreground_info() -> tuple[int, str, str]:
    """Return `(pid, app_name, window_title)` safely."""
    pid = 0
    app_name = ""
    title = ""
    if _IS_WINDOWS and _HAVE_WIN32:
        try:
            hwnd = int(win32gui.GetForegroundWindow() or 0)
            if hwnd:
                title = (win32gui.GetWindowText(hwnd) or "").strip()
                _, pid = win32process.GetWindowThreadProcessId(hwnd)
                app_name = _process_name_for_pid(pid).replace(".exe", "")
        except Exception:
            pass
    if not app_name:
        try:
            from core import appidentity
            fg = appidentity.foreground_app()
            if fg is not None:
                pid = int(getattr(fg, "pid", 0) or pid)
                app_name = fg.label or fg.name
                title = title or fg.title
        except Exception:
            pass
    return int(pid or 0), app_name, title


def _get_foreground_info() -> tuple[str, str, int]:
    """Return `(app_name, window_title, hwnd)` safely."""
    app_name = ""
    title = ""
    hwnd = 0
    if _IS_WINDOWS and _HAVE_WIN32:
        try:
            hwnd = int(win32gui.GetForegroundWindow() or 0)
            if hwnd:
                title = (win32gui.GetWindowText(hwnd) or "").strip()
                _, pid = win32process.GetWindowThreadProcessId(hwnd)
                app_name = _process_name_for_pid(pid).replace(".exe", "")
        except Exception:
            pass
    if not app_name:
        try:
            from core import appidentity
            fg = appidentity.foreground_app()
            if fg is not None:
                app_name = fg.label or fg.name
                title = title or fg.title
        except Exception:
            pass
    return app_name, title, hwnd


def _capture_win32_hwnd(hwnd: int) -> tuple[Optional[Image.Image], tuple[int, int, int, int], str]:
    """Capture a specific Win32 window natively using PrintWindow / BitBlt."""
    if not (_IS_WINDOWS and _HAVE_WIN32 and hwnd):
        return None, (0, 0, 0, 0), "Win32 window capture unavailable"
    try:
        if not win32gui.IsWindow(hwnd):
            return None, (0, 0, 0, 0), "Target window was closed"
        if win32gui.IsIconic(hwnd):
            return None, (0, 0, 0, 0), "Target window is minimized"
        left, top, right, bottom = win32gui.GetWindowRect(hwnd)
        width, height = right - left, bottom - top
        if width <= 4 or height <= 4:
            return None, (left, top, width, height), "Target window has empty bounds"

        hwnd_dc = win32gui.GetWindowDC(hwnd)
        mfc_dc = None
        save_dc = None
        bmp = None
        try:
            mfc_dc = win32ui.CreateDCFromHandle(hwnd_dc)
            save_dc = mfc_dc.CreateCompatibleDC()
            bmp = win32ui.CreateBitmap()
            bmp.CreateCompatibleBitmap(mfc_dc, width, height)
            save_dc.SelectObject(bmp)
            # PW_RENDERFULLCONTENT = 2 ensures GPU/DWM-composited Chrome/Edge/Electron capture
            PW_RENDERFULLCONTENT = 2
            res = ctypes.windll.user32.PrintWindow(hwnd, save_dc.GetSafeHdc(), PW_RENDERFULLCONTENT)
            if not res:
                save_dc.BitBlt((0, 0), (width, height), mfc_dc, (0, 0), win32con.SRCCOPY)
            bmpinfo = bmp.GetInfo()
            bmpstr = bmp.GetBitmapBits(True)
            img = Image.frombuffer(
                "RGB",
                (bmpinfo["bmWidth"], bmpinfo["bmHeight"]),
                bmpstr, "raw", "BGRX", 0, 1,
            )
            return img, (left, top, width, height), ""
        finally:
            try:
                if bmp is not None:
                    win32gui.DeleteObject(bmp.GetHandle())
            except Exception:
                pass
            try:
                if save_dc is not None:
                    save_dc.DeleteDC()
            except Exception:
                pass
            try:
                if mfc_dc is not None:
                    mfc_dc.DeleteDC()
            except Exception:
                pass
            try:
                win32gui.ReleaseDC(hwnd, hwnd_dc)
            except Exception:
                pass
    except Exception as exc:
        return None, (0, 0, 0, 0), str(exc)


def _compute_signature_and_diff(
    img: Image.Image,
    prev_thumb_arr: Any,
    prev_dhash: Optional[int],
) -> tuple[Any, int, float, int]:
    """Compute tiny 32x18 gray thumb array + 64-bit dHash and diff vs prior frame."""
    small = img.convert("L").resize((32, 18), Image.Resampling.BILINEAR)
    # 9x8 slice for dHash
    d9 = img.convert("L").resize((9, 8), Image.Resampling.BILINEAR)
    px = list(d9.getdata())
    dhash = 0
    bit = 0
    for row in range(8):
        base = row * 9
        for col in range(8):
            if px[base + col] > px[base + col + 1]:
                dhash |= (1 << bit)
            bit += 1

    if _HAVE_NUMPY and np is not None:
        arr = np.asarray(small, dtype=np.int16)
        if prev_thumb_arr is not None and getattr(prev_thumb_arr, "shape", None) == arr.shape:
            mad = float(np.mean(np.abs(arr - prev_thumb_arr)))
        else:
            mad = 255.0
    else:
        arr = list(small.getdata())
        if isinstance(prev_thumb_arr, list) and len(prev_thumb_arr) == len(arr):
            mad = sum(abs(a - b) for a, b in zip(arr, prev_thumb_arr)) / max(1, len(arr))
        else:
            mad = 255.0

    hamming = (dhash ^ prev_dhash).bit_count() if prev_dhash is not None else 64
    return arr, dhash, round(mad, 3), hamming


def _encode_jpeg(img: Image.Image, max_dim: int = 1280, quality: int = 72) -> tuple[bytes, tuple[int, int]]:
    w, h = img.size
    out = img
    if max(w, h) > max_dim:
        scale = max_dim / float(max(w, h))
        out = img.resize((max(1, int(w * scale)), max(1, int(h * scale))), Image.Resampling.LANCZOS)
    if out.mode != "RGB":
        out = out.convert("RGB")
    buf = io.BytesIO()
    out.save(buf, format="JPEG", quality=quality, optimize=True)
    return buf.getvalue(), out.size


class LiveScreenManager:
    """Thread-safe controller for explicit opt-in continuous Live Screen Sharing."""

    _POLL_INTERVAL_S = 0.12         # Light event-driven poll (~8 Hz when sharing ON)
    _MIN_STREAM_INTERVAL_S = 0.55   # Throttle bursts during rapid scrolling/typing
    _KEEPALIVE_INTERVAL_S = 4.5     # Sparse visual keepalive while static
    _DELTA_MAD_THRESHOLD = 2.0      # Pixel delta threshold for frame emission
    _DELTA_DHASH_THRESHOLD = 3      # Perceptual hash bit flips threshold

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._sharing_active: bool = False
        self._permission_status: str = "OFF (EXPLICIT CONSENT REQUIRED)"
        self._source: Optional[LiveScreenSource] = None

        self._vision_status: str = "IDLE (OFF)"
        self._control_status: str = "STANDBY (SHARE OFF)"
        self._active_app: str = ""
        self._active_window_title: str = ""
        self._active_hwnd: int = 0

        self._current_task: str = ""
        self._task_status: str = "IDLE"
        self._task_progress: int = 0
        self._task_steps: list[dict[str, Any]] = []
        self._action_history: deque[dict[str, Any]] = deque(maxlen=40)

        self._visible_errors: list[str] = []
        self._ui_elements: list[dict[str, Any]] = []
        self._visible_elements_count: int = 0
        self._last_screen_digest: str = ""
        self._latest_frame_meta: dict[str, Any] = {}
        self._last_uia_scan_ts: float = 0.0

        self._frames_captured: int = 0
        self._frames_streamed: int = 0
        self._events_skipped_unchanged: int = 0
        self._last_change_reason: str = ""
        self._last_delta_score: float = 0.0
        self._capture_error: str = ""

        # Buffered visual state — strictly cleared on stop_sharing()
        self._latest_frame_jpeg: Optional[bytes] = None
        self._latest_frame_size: tuple[int, int] = (0, 0)
        self._latest_capture_rect: tuple[int, int, int, int] = (0, 0, 0, 0)
        self._latest_preview_jpeg: Optional[bytes] = None
        self._latest_frame_ts: float = 0.0

        self._worker_stop = threading.Event()
        self._worker_thread: Optional[threading.Thread] = None
        self._force_keyframe = threading.Event()

        self._vision_subscribers: list[Callable[[bytes, dict[str, Any]], None]] = []
        self._state_subscribers: list[Callable[[dict[str, Any]], None]] = []
        self._frame_cond = threading.Condition(self._lock)

    # ── Subscriptions ───────────────────────────────────────────────────────

    def subscribe_state(self, fn: Callable[[dict[str, Any]], None]) -> Callable[[], None]:
        with self._lock:
            self._state_subscribers.append(fn)
        def _unsub() -> None:
            with self._lock:
                if fn in self._state_subscribers:
                    self._state_subscribers.remove(fn)
        return _unsub

    def subscribe_vision(self, fn: Callable[[bytes, dict[str, Any]], None]) -> Callable[[], None]:
        with self._lock:
            self._vision_subscribers.append(fn)
        def _unsub() -> None:
            with self._lock:
                if fn in self._vision_subscribers:
                    self._vision_subscribers.remove(fn)
        return _unsub

    subscribe_frames = subscribe_vision

    def _emit_state(self) -> None:
        snap = self.snapshot(include_preview=False)
        with self._lock:
            subs = list(self._state_subscribers)
        for fn in subs:
            try:
                fn(snap)
            except Exception:
                pass

    # ── Explicit Start / Instant Stop ───────────────────────────────────────

    @property
    def is_sharing(self) -> bool:
        with self._lock:
            return self._sharing_active

    def start_sharing(
        self,
        source: LiveScreenSource | dict | str | None = None,
        *,
        source_type: str = "",
        source_id: str = "",
        title: str = "",
        hwnd: int = 0,
        monitor_index: int = 1,
        consent_granted: Optional[bool] = None,
        consent: Optional[bool] = None,
        actor: str = "user",
    ) -> dict[str, Any]:
        """Enable live screen sharing ONLY when explicit consent is granted."""
        allowed = bool(consent_granted) if consent_granted is not None else bool(consent)
        if not allowed:
            self.record_action(
                kind="privacy",
                action="start_sharing_blocked",
                detail="Screen sharing requires explicit user consent.",
                status="blocked",
                verified=True,
            )
            return {
                "ok": False,
                "reason": "explicit_consent_required",
                "error": "Explicit user consent is required to start Live Screen Sharing.",
                "requires_consent": True,
                "state": self.snapshot(include_preview=False),
            }

        if source is None and (source_id or hwnd or title or source_type):
            st = (source_type or "screen").strip().lower()
            if st not in ("screen", "window", "tab"):
                st = "screen"
            catalog = list_share_sources(include_windows=True)
            bucket = catalog.get({"screen": "screens", "window": "windows", "tab": "tabs"}[st], [])
            matched = None
            if source_id:
                matched = next((x for x in bucket if x.get("source_id") == source_id), None)
            if matched is None and hwnd:
                matched = next((x for x in bucket if int(x.get("hwnd") or 0) == int(hwnd)), None)
            if matched is None and title:
                t_low = title.lower()
                matched = next(
                    (x for x in bucket if t_low in str(x.get("title", "")).lower()
                     or t_low in str(x.get("app_name", "")).lower()),
                    None,
                )
            if matched is not None:
                source = matched
            elif st == "screen":
                idx = max(0, int(monitor_index or 1))
                source = f"screen:{idx}"
            else:
                source = bucket[0] if bucket else None

        resolved = _resolve_source(source)
        # Focus target browser tab if Playwright tab was chosen
        if resolved.capture_mode == "playwright_tab" and resolved.source_id.startswith("pwtab:"):
            try:
                parts = resolved.source_id.split(":")
                if len(parts) == 3:
                    bname, idx = parts[1], int(parts[2])
                    from actions import browser_control as _bc
                    reg = getattr(_bc, "_registry", None)
                    sess = (getattr(reg, "_sessions", None) or {}).get(bname)
                    if sess is not None:
                        async def _focus_pw(_sess=sess, _idx=idx):
                            ctx = getattr(_sess, "_context", None)
                            if ctx and 0 <= _idx < len(ctx.pages):
                                await ctx.pages[_idx].bring_to_front()
                        sess.run(_focus_pw(), timeout=2)
            except Exception:
                pass
        elif resolved.hwnd and _IS_WINDOWS and _HAVE_WIN32:
            try:
                import win32con
                import win32gui
                if win32gui.IsIconic(resolved.hwnd):
                    win32gui.ShowWindow(resolved.hwnd, win32con.SW_RESTORE)
                win32gui.SetForegroundWindow(resolved.hwnd)
            except Exception:
                pass

        with self._lock:
            prev_thread = self._worker_thread
            self._worker_stop.set()
            self._sharing_active = False
        if prev_thread is not None and prev_thread.is_alive() and prev_thread is not threading.current_thread():
            prev_thread.join(timeout=1.5)

        with self._lock:
            self._source = resolved
            self._permission_status = f"EXPLICITLY GRANTED ({actor.upper()})"
            self._sharing_active = True
            self._vision_status = "CONNECTING LIVE STREAM"
            if self._control_status.startswith("STANDBY") or self._control_status.startswith("DISABLED"):
                self._control_status = "READY"
            self._capture_error = ""
            self._frames_captured = 0
            self._frames_streamed = 0
            self._events_skipped_unchanged = 0
            self._last_change_reason = "stream_started"
            self._latest_frame_jpeg = None
            self._latest_preview_jpeg = None
            self._worker_stop.clear()
            self._force_keyframe.set()

            self._worker_thread = threading.Thread(
                target=self._capture_loop,
                name="bcai-live-screen",
                daemon=True,
            )
            self._worker_thread.start()

        self.record_action(
            kind="share",
            action="start_sharing",
            detail=f"{resolved.source_type}: {resolved.title}",
            status="active",
            verified=True,
        )
        self._emit_state()
        return {
            "ok": True,
            "source": resolved.to_dict(),
            "sharing_active": True,
            "state": self.snapshot(include_preview=False),
        }

    def stop_sharing(self, reason: str = "user_stopped", silent: bool = False) -> dict[str, Any]:
        """Stop all capture & transmission immediately and purge frame buffers."""
        with self._lock:
            was_active = self._sharing_active
            self._sharing_active = False
            self._worker_stop.set()
            self._force_keyframe.clear()
            self._vision_status = "IDLE (OFF)"
            self._permission_status = f"STOPPED ({reason.upper()})"
            self._control_status = "STANDBY (SHARE OFF)"
            self._capture_error = ""
            # Zero out buffered frames right away for strict privacy
            self._latest_frame_jpeg = None
            self._latest_preview_jpeg = None
            self._latest_frame_meta = {}
            self._ui_elements = []
            self._visible_elements_count = 0
            self._visible_errors = []
            self._latest_frame_size = (0, 0)
            self._latest_capture_rect = (0, 0, 0, 0)
            self._latest_frame_ts = 0.0
            worker = self._worker_thread
            self._worker_thread = None
            self._frame_cond.notify_all()

        if worker is not None and worker.is_alive() and worker is not threading.current_thread():
            worker.join(timeout=1.5)

        if was_active and not silent:
            self.record_action(
                kind="share",
                action="stop_sharing",
                detail=f"Stopped immediately ({reason}); frame buffers cleared.",
                status="stopped",
                verified=True,
            )
        if not silent:
            self._emit_state()
        return {
            "ok": True,
            "stopped": True,
            "was_active": was_active,
            "sharing_active": False,
            "buffers_cleared": True,
            "state": self.snapshot(include_preview=False),
        }

    def select_source(self, source: LiveScreenSource | dict | str) -> dict[str, Any]:
        """Switch share source cleanly while preserving active consent if already sharing."""
        resolved = _resolve_source(source)
        with self._lock:
            active = self._sharing_active
            self._source = resolved
            self._force_keyframe.set()
        if active:
            self.record_action(
                kind="share",
                action="switch_source",
                detail=f"Switched to {resolved.source_type}: {resolved.title}",
                status="active",
                verified=True,
            )
            self._emit_state()
            return {"ok": True, "source": resolved.to_dict(), "sharing_active": True}
        self._emit_state()
        return {"ok": True, "source": resolved.to_dict(), "sharing_active": False}

    def request_vision_refresh(self) -> None:
        """Ask the event-driven loop to push a fresh keyframe immediately if sharing is ON."""
        with self._lock:
            if self._sharing_active:
                self._force_keyframe.set()

    def notify_visual_refresh(self) -> None:
        """Alias used by Live Automation right after actions."""
        self.request_vision_refresh()

    # ── Frame Acquisition + Perceptual Delta Engine ─────────────────────────

    def _grab_source_image(
        self,
        source: LiveScreenSource,
        sct: Any,
    ) -> tuple[Optional[Image.Image], tuple[int, int, int, int], str]:
        if source.source_type in ("window", "tab") and source.hwnd:
            img, rect, err = _capture_win32_hwnd(source.hwnd)
            if img is not None:
                return img, rect, ""
            return None, rect, err

        if source.capture_mode == "playwright_tab":
            # Playwright tab with no explicit HWND: try active browser foreground window or primary display
            if source.hwnd:
                return _capture_win32_hwnd(source.hwnd)

        if sct is not None:
            try:
                mons = list(getattr(sct, "monitors", []) or [])
                idx = int(source.monitor_index)
                if idx < 0 or idx >= len(mons):
                    idx = 1 if len(mons) > 1 else 0
                mon = mons[idx]
                raw = sct.grab(mon)
                img = Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")
                rect = (int(mon.get("left", 0)), int(mon.get("top", 0)),
                        int(mon.get("width", raw.size[0])), int(mon.get("height", raw.size[1])))
                return img, rect, ""
            except Exception as exc:
                return None, (0, 0, 0, 0), str(exc)

        return None, (0, 0, 0, 0), "No native screen capture backend available"

    def _capture_loop(self) -> None:
        sct = None
        if _HAVE_MSS:
            try:
                sct = mss.mss()
            except Exception:
                sct = None

        prev_thumb: Any = None
        prev_dhash: Optional[int] = None
        last_stream_ts = 0.0
        last_preview_ts = 0.0
        last_fg_sig = ("", "", 0)

        try:
            while not self._worker_stop.is_set():
                with self._lock:
                    if not self._sharing_active or self._source is None:
                        break
                    src = self._source

                img, rect, err = self._grab_source_image(src, sct)
                now = time.monotonic()
                fg_app, fg_title, fg_hwnd = _get_foreground_info()
                fg_sig = (fg_app, fg_title, fg_hwnd)
                fg_changed = fg_sig != last_fg_sig
                if fg_changed:
                    last_fg_sig = fg_sig

                if img is None:
                    with self._lock:
                        if not self._sharing_active:
                            break
                        self._capture_error = err or "Capture paused"
                        self._vision_status = f"PAUSED ({err})" if err else "PAUSED"
                        if fg_app:
                            self._active_app = fg_app
                        if fg_title:
                            self._active_window_title = fg_title
                        self._active_hwnd = fg_hwnd
                    if fg_changed or err:
                        self._emit_state()
                    self._worker_stop.wait(0.25)
                    continue

                # Compute fast delta vs prior captured frame
                thumb, dhash, mad, hamming = _compute_signature_and_diff(img, prev_thumb, prev_dhash)
                visual_changed = (
                    prev_thumb is None
                    or mad >= self._DELTA_MAD_THRESHOLD
                    or hamming >= self._DELTA_DHASH_THRESHOLD
                )
                forced = self._force_keyframe.is_set()
                due_keepalive = (now - last_stream_ts) >= self._KEEPALIVE_INTERVAL_S
                min_gap_ok = (now - last_stream_ts) >= self._MIN_STREAM_INTERVAL_S
                should_stream = bool(
                    forced
                    or due_keepalive
                    or (fg_changed and min_gap_ok)
                    or (visual_changed and min_gap_ok)
                )

                preview_bytes: Optional[bytes] = None
                if forced or visual_changed or (now - last_preview_ts) >= 1.5 or self._latest_preview_jpeg is None:
                    try:
                        preview_bytes, _ = _encode_jpeg(img, max_dim=720, quality=62)
                        last_preview_ts = now
                    except Exception:
                        preview_bytes = None

                stream_bytes: Optional[bytes] = None
                stream_size = (0, 0)
                reason = ""
                if should_stream:
                    try:
                        stream_bytes, stream_size = _encode_jpeg(img, max_dim=1280, quality=72)
                        self._force_keyframe.clear()
                        last_stream_ts = now
                        reason = (
                            "keyframe_refresh" if forced
                            else ("window_focus_changed" if fg_changed
                                  else ("visual_delta" if visual_changed else "keepalive"))
                        )
                    except Exception:
                        stream_bytes = None

                prev_thumb = thumb
                prev_dhash = dhash

                subs: list[Callable[[bytes, dict[str, Any]], None]] = []
                meta: dict[str, Any] = {}
                with self._lock:
                    if not self._sharing_active:
                        break
                    self._frames_captured += 1
                    self._capture_error = ""
                    self._latest_capture_rect = rect
                    if preview_bytes is not None:
                        self._latest_preview_jpeg = preview_bytes
                    if src.source_type in ("window", "tab") and src.app_name and src.hwnd:
                        self._active_app = fg_app if fg_hwnd == src.hwnd and fg_app else src.app_name
                        self._active_window_title = src.title if fg_hwnd != src.hwnd else (fg_title or src.title)
                    else:
                        if fg_app:
                            self._active_app = fg_app
                        if fg_title:
                            self._active_window_title = fg_title
                    self._active_hwnd = fg_hwnd

                    if stream_bytes is not None:
                        self._latest_frame_jpeg = stream_bytes
                        self._latest_frame_size = stream_size
                        self._latest_frame_ts = time.time()
                        self._frames_streamed += 1
                        self._last_change_reason = reason
                        self._last_delta_score = mad
                        self._vision_status = f"LIVE STREAM ({reason.replace('_', ' ').upper()})"
                        subs = list(self._vision_subscribers)
                        meta = {
                            "source_id": src.source_id,
                            "source_type": src.source_type,
                            "title": src.title,
                            "active_app": self._active_app,
                            "active_window_title": self._active_window_title,
                            "reason": reason,
                            "mad": mad,
                            "hamming": hamming,
                            "frame_size": stream_size,
                            "orig_width": img.size[0],
                            "orig_height": img.size[1],
                            "capture_rect": rect,
                            "ts": self._latest_frame_ts,
                        }
                        self._latest_frame_meta = dict(meta)
                        self._frame_cond.notify_all()
                    else:
                        if not visual_changed:
                            self._events_skipped_unchanged += 1
                        self._vision_status = "LIVE STREAM (OBSERVING)"

                if stream_bytes is not None and subs:
                    for fn in subs:
                        try:
                            fn(stream_bytes, meta)
                        except Exception:
                            pass

                if (stream_bytes is not None or fg_changed) and (now - self._last_uia_scan_ts) >= 2.0:
                    self._maybe_refresh_uia_async(now)

                if stream_bytes is not None or fg_changed:
                    self._emit_state()

                self._worker_stop.wait(self._POLL_INTERVAL_S)
        finally:
            if sct is not None:
                try:
                    sct.close()
                except Exception:
                    pass

    def _maybe_refresh_uia_async(self, now: float) -> None:
        with self._lock:
            if not self._sharing_active or (now - self._last_uia_scan_ts) < 1.5:
                return
            self._last_uia_scan_ts = now

        def _worker():
            try:
                from core import screenview
                view = screenview.look(budget_s=0.45, allow_ocr=False)
                elems = []
                errs = []
                for el in (view.elements or [])[:24]:
                    nm = (el.name or "").strip()
                    if not nm:
                        continue
                    cx, cy = el.center
                    elems.append({
                        "role": el.role,
                        "name": sanitize_log_text(nm)[:60],
                        "x": int(cx),
                        "y": int(cy),
                        "protected": bool(getattr(el, "protected", False)),
                    })
                    low = nm.lower()
                    if any(tok in low for tok in ("error", "failed", "warning", "exception", "invalid", "denied")):
                        errs.append(sanitize_log_text(nm)[:100])
                with self._lock:
                    if not self._sharing_active:
                        return
                    self._ui_elements = elems
                    self._visible_elements_count = len(elems)
                    self._visible_errors = errs[:5]
            except Exception:
                pass

        threading.Thread(target=_worker, daemon=True, name="bcai-live-uia").start()

    # ── Frame Retrieval (for Live Stream & Grounding) ───────────────────────

    def get_latest_frame(
        self,
        *,
        preview: bool = False,
        wait_s: float = 0.0,
    ) -> tuple[Optional[bytes], dict[str, Any]]:
        """Return `(jpeg_bytes, meta)` ONLY if sharing is currently active."""
        with self._lock:
            if not self._sharing_active:
                return None, {}
            buf = self._latest_preview_jpeg if preview else self._latest_frame_jpeg
            if buf is None and wait_s > 0:
                self._frame_cond.wait(timeout=wait_s)
                buf = self._latest_preview_jpeg if preview else self._latest_frame_jpeg
            if not self._sharing_active or buf is None:
                return None, {}
            return buf, dict(self._latest_frame_meta)

    def get_latest_preview_b64(self) -> str:
        buf, _ = self.get_latest_frame(preview=True)
        return base64.b64encode(buf).decode("ascii") if buf else ""

    # ── Context, Task & History Updates ─────────────────────────────────────

    def set_vision_status(self, status: str) -> None:
        with self._lock:
            if self._sharing_active or str(status).upper().startswith(("OFF", "IDLE")):
                self._vision_status = str(status or "IDLE (OFF)")
        self._emit_state()

    def set_context_observation(
        self,
        *,
        active_app: str | None = None,
        active_window_title: str | None = None,
        visible_elements_count: int | None = None,
        visible_errors: list[str] | None = None,
        digest: str | None = None,
        vision_status: str | None = None,
    ) -> None:
        with self._lock:
            if active_app is not None:
                self._active_app = active_app
            if active_window_title is not None:
                self._active_window_title = active_window_title
            if visible_elements_count is not None:
                self._visible_elements_count = int(visible_elements_count)
            if visible_errors is not None:
                self._visible_errors = [sanitize_log_text(e) for e in visible_errors[:8]]
            if digest is not None:
                self._last_screen_digest = sanitize_log_text(digest)[:800]
            if vision_status is not None and self._sharing_active:
                self._vision_status = vision_status
        self._emit_state()

    def set_control_status(self, status: str) -> None:
        with self._lock:
            self._control_status = str(status or "READY")
        self._emit_state()

    def update_task(
        self,
        *,
        task: str,
        status: str,
        progress: int,
        steps: Optional[list[dict[str, Any]]] = None,
    ) -> None:
        with self._lock:
            self._current_task = sanitize_log_text(task)
            self._task_status = str(status or "IDLE")
            self._task_progress = max(0, min(100, int(progress)))
            if steps is not None:
                self._task_steps = [dict(s) for s in steps[:20]]
        self._emit_state()

    def begin_task(self, goal: str, steps: list[str]) -> None:
        step_objs = [{"title": s, "status": "pending"} for s in steps]
        if step_objs:
            step_objs[0]["status"] = "running"
        self.set_control_status("EXECUTING")
        self.update_task(task=goal, status="RUNNING", progress=0, steps=step_objs)

    def update_task_step(
        self,
        step_index: int,
        *,
        step_status: str = "running",
        detail: str = "",
        total_steps: Optional[int] = None,
    ) -> None:
        with self._lock:
            steps = list(self._task_steps)
            if 0 <= step_index < len(steps):
                steps[step_index]["status"] = step_status
                if detail:
                    steps[step_index]["detail"] = sanitize_log_text(detail)[:160]
            done_n = sum(1 for s in steps if s.get("status") in ("done", "verified"))
            total = max(1, len(steps) or int(total_steps or 1))
            pct = int(round((done_n / total) * 100))
            goal = self._current_task
            self._task_steps = steps
            self._task_progress = pct
            self._task_status = "RUNNING"
        self._emit_state()

    def finish_task(self, status: str, summary: str = "") -> None:
        with self._lock:
            self._task_status = str(status or "DONE").upper()
            if self._task_status in ("DONE", "VERIFIED"):
                self._task_progress = 100
                for s in self._task_steps:
                    if s.get("status") in ("pending", "running"):
                        s["status"] = "done"
            self._control_status = "READY" if self._sharing_active else "STANDBY (SHARE OFF)"
            if summary:
                self._last_screen_digest = sanitize_log_text(summary)[:800]
        self._emit_state()

    def record_action(
        self,
        *,
        action: str,
        target: str = "",
        detail: str = "",
        status: str = "ok",
        verified: bool = False,
        kind: str = "control",
    ) -> dict[str, Any]:
        entry = {
            "ts": time.strftime("%H:%M:%S"),
            "timestamp": time.strftime("%H:%M:%S"),
            "kind": str(kind),
            "action": str(action),
            "target": sanitize_log_text(target)[:90],
            "detail": sanitize_log_text(detail)[:220],
            "status": str(status),
            "verified": bool(verified),
        }
        with self._lock:
            self._action_history.append(entry)
        self._emit_state()
        return entry

    def context_prompt_block(self) -> str:
        """Compact live screen context block for AI turns ('' when sharing OFF)."""
        snap = self.snapshot(include_preview=False)
        if not snap.get("sharing_active"):
            return ""
        src = snap.get("source") or {}
        elems = snap.get("ui_elements") or []
        elem_desc = ", ".join(
            f"{e.get('role', 'ctrl')}:'{e.get('name', '')}'@({e.get('x', 0)},{e.get('y', 0)})"
            for e in elems[:12]
        )
        errs = snap.get("visible_errors") or []
        hist = snap.get("action_history") or []
        last_actions = "; ".join(
            f"{a['action']}({a.get('target') or a.get('detail', '')})->{a['status']}"
            for a in hist[-5:]
        )
        lines = [
            "[LIVE SCREEN SHARE ACTIVE]",
            f"Shared Source: {src.get('source_type', 'screen')} — {src.get('title', 'Screen')}",
            f"Active App / Window: {snap.get('active_app') or 'Unknown'} | {snap.get('active_window_title') or 'Unknown'}",
            f"Controls Count: {snap.get('visible_elements_count', len(elems))}"
            + (f" ({elem_desc})" if elem_desc else ""),
        ]
        if errs:
            lines.append(f"Visible Errors/Warnings: {', '.join(errs)}")
        if last_actions:
            lines.append(f"Recent Computer Control Actions: {last_actions}")
        if snap.get("current_task"):
            lines.append(
                f"Active Task ({snap.get('task_status')}, {snap.get('task_progress')}%): {snap.get('current_task')}"
            )
        return "\n".join(lines)

    def snapshot(self, *, include_preview: bool = False) -> dict[str, Any]:
        with self._lock:
            preview_b64 = ""
            if include_preview and self._sharing_active and self._latest_preview_jpeg:
                preview_b64 = base64.b64encode(self._latest_preview_jpeg).decode("ascii")
            return {
                "sharing_active": self._sharing_active,
                "permission_status": self._permission_status,
                "vision_status": self._vision_status,
                "control_status": self._control_status,
                "source": self._source.to_dict() if self._source else None,
                "active_app": self._active_app,
                "active_window_title": self._active_window_title,
                "active_hwnd": self._active_hwnd,
                "current_task": self._current_task,
                "task_status": self._task_status,
                "task_progress": self._task_progress,
                "task_steps": [dict(s) for s in self._task_steps],
                "action_history": list(self._action_history),
                "ui_elements": list(self._ui_elements),
                "visible_elements_count": self._visible_elements_count,
                "visible_errors": list(self._visible_errors),
                "detected_errors": list(self._visible_errors),
                "last_screen_digest": self._last_screen_digest,
                "frames_captured": self._frames_captured,
                "frames_streamed": self._frames_streamed,
                "events_skipped_unchanged": self._events_skipped_unchanged,
                "last_change_reason": self._last_change_reason,
                "last_delta_score": self._last_delta_score,
                "latest_frame_size": list(self._latest_frame_size),
                "resolution": list(self._latest_frame_size),
                "capture_error": self._capture_error,
                "metrics": {
                    "frames_captured": self._frames_captured,
                    "frames_transmitted": self._frames_streamed,
                    "frames_skipped_static": self._events_skipped_unchanged,
                },
                "preview_b64": preview_b64,
                "preview_jpeg_b64": preview_b64,
            }


_MANAGER: Optional[LiveScreenManager] = None
_MANAGER_LOCK = threading.Lock()


def get_manager() -> LiveScreenManager:
    global _MANAGER
    with _MANAGER_LOCK:
        if _MANAGER is None:
            _MANAGER = LiveScreenManager()
        return _MANAGER
