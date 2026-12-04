"""core/whatsapp_call.py — real-time WhatsApp call detection, loopback audio
capture, and live voice-response routing for Black Cyber AI (BCAI).

Designed around the codebase's threading and safety contracts:
  - Runs detection and WASAPI audio capture on background worker threads
    (never touches PyQt widgets directly).
  - Initializes STA COM explicitly per worker thread and frees Core Audio
    structures cleanly.
  - Supports both Copilot mode (live call transcription/assistance in the
    user's ear + HUD) and Auto-Responder / Screen-Caller modes (streaming
    caller audio directly into Gemini Live or PipelineEngine and routing voice
    replies to either main speakers or a dedicated call/virtual-cable output).
"""
from __future__ import annotations

import base64
import ctypes
from ctypes import POINTER, cast, wintypes
from dataclasses import asdict, dataclass
import os
import platform
import re
import subprocess
import sys
import tempfile
import threading
import time
from typing import Callable, Optional

import numpy as np

from memory.config_manager import (
    WHATSAPP_CALL_MODES,
    get_whatsapp_call_config,
    save_whatsapp_call_config,
)

_OS = platform.system()
_TARGET_RATE = 16_000
_CHUNK_SAMPLES = 1024  # 64 ms at 16 kHz mono int16 (2048 bytes)

# Core Audio constants (Windows)
_AUDCLNT_SHAREMODE_SHARED = 0
_AUDCLNT_STREAMFLAGS_LOOPBACK = 0x00020000
_AUDCLNT_BUFFERFLAGS_SILENT = 0x2
_WAVE_FORMAT_PCM = 1
_WAVE_FORMAT_IEEE_FLOAT = 3
_WAVE_FORMAT_EXTENSIBLE = 0xFFFE
_KSDATAFORMAT_SUBTYPE_PCM = "{00000001-0000-0010-8000-00AA00389B71}"
_KSDATAFORMAT_SUBTYPE_IEEE_FLOAT = "{00000003-0000-0010-8000-00AA00389B71}"

_WIN_HIDE: dict = (
    {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
    if _OS == "Windows" else {}
)

_CALL_TIMER_RE = re.compile(r"^\d{1,2}:\d{2}(?::\d{2})?$")
_IGNORE_CALLER_TEXTS = frozenset({
    "whatsapp", "incoming voice call", "incoming video call", "voice call",
    "video call", "ringing", "calling", "connecting", "reconnecting",
    "accept", "answer", "decline", "reject", "ignore", "end call", "hang up",
    "leave", "mute", "unmute", "video", "audio", "more", "participants",
    "add participant", "share screen", "minimize", "maximize", "close",
    "encrypted", "end-to-end encrypted",
})

_INCOMING_KEYWORDS = ("incoming voice call", "incoming video call", "is calling")
_ACTIVE_KEYWORDS = ("voice call", "video call", "end call", "hang up", "connecting", "calling...")
_ANSWER_LABELS = ("accept", "answer", "pick up")
_DECLINE_LABELS = ("decline", "reject", "ignore")
_END_CALL_LABELS = ("end call", "hang up", "leave call", "leave")


@dataclass
class CallSnapshot:
    status: str = "idle"            # "idle" | "ringing" | "active"
    caller: str = ""
    call_type: str = "unknown"      # "voice" | "video" | "unknown"
    platform: str = "none"          # "whatsapp_desktop" | "whatsapp_web" | "none"
    hwnd: int = 0
    pid: int = 0
    mode: str = "copilot"           # "copilot" | "auto_responder" | "screen_caller"
    assistant_active: bool = False
    audio_capturing: bool = False
    started_at: float = 0.0
    source: str = ""
    error: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


def _pcm_level(samples: np.ndarray) -> float:
    if samples.size == 0:
        return 0.0
    x = samples.astype(np.float32, copy=False)
    rms = float(np.sqrt(np.mean(x * x)))
    if rms <= 60.0:
        return 0.0
    return min(1.0, (rms - 60.0) / (2600.0 - 60.0))


def _resample_mono_to_16k(mono_f32: np.ndarray, src_rate: int) -> np.ndarray:
    """Resample float32 mono [-1..1] audio to 16 kHz int16 numpy array."""
    if mono_f32.size == 0:
        return np.empty(0, dtype=np.int16)
    if src_rate != _TARGET_RATE and src_rate > 0:
        out_len = max(1, int(round(mono_f32.size * (_TARGET_RATE / float(src_rate)))))
        xp = np.linspace(0.0, 1.0, num=mono_f32.size, endpoint=False)
        x_new = np.linspace(0.0, 1.0, num=out_len, endpoint=False)
        mono_f32 = np.interp(x_new, xp, mono_f32).astype(np.float32, copy=False)
    clipped = np.clip(mono_f32, -1.0, 1.0)
    return (clipped * 32767.0).astype(np.int16)


def _run_with_sta_com(fn):
    """Run fn() inside an STA COM apartment (isolating on helper thread if MTA)."""
    import comtypes

    inited = False
    try:
        comtypes.CoInitialize()
        inited = True
        return fn()
    except OSError as exc:
        if getattr(exc, "winerror", None) != -2147417850:
            raise
    finally:
        if inited:
            try:
                comtypes.CoUninitialize()
            except Exception:
                pass

    box: dict = {}

    def _worker():
        sta = False
        try:
            comtypes.CoInitialize()
            sta = True
            box["result"] = fn()
        except BaseException as exc:
            box["error"] = exc
        finally:
            if sta:
                try:
                    comtypes.CoUninitialize()
                except Exception:
                    pass

    t = threading.Thread(target=_worker, daemon=True, name="bcai-wa-com")
    t.start()
    t.join(timeout=4.0)
    if t.is_alive():
        raise TimeoutError("Windows COM operation timed out")
    if "error" in box:
        raise box["error"]
    return box.get("result")


def _get_uia():
    """Return a thread-local CUIAutomation COM interface safely."""
    import comtypes.client as cc

    if getattr(sys, "frozen", False) or not os.access(
        os.path.dirname(getattr(cc, "__file__", "") or "") or ".", os.W_OK
    ):
        cc.gen_dir = tempfile.gettempdir()
    uia_mod = cc.GetModule("UIAutomationCore.dll")
    return cc.CreateObject(uia_mod.CUIAutomation._reg_clsid_, interface=uia_mod.IUIAutomation), uia_mod


# ── Packed Core Audio Structures & IAudioCaptureClient ───────────────────────

class _WAVEFORMATEX(ctypes.Structure):
    _pack_ = 1
    _fields_ = [
        ("wFormatTag", wintypes.WORD),
        ("nChannels", wintypes.WORD),
        ("nSamplesPerSec", wintypes.DWORD),
        ("nAvgBytesPerSec", wintypes.DWORD),
        ("nBlockAlign", wintypes.WORD),
        ("wBitsPerSample", wintypes.WORD),
        ("cbSize", wintypes.WORD),
    ]


class _WAVEFORMATEXTENSIBLE(ctypes.Structure):
    _pack_ = 1
    _fields_ = [
        ("Format", _WAVEFORMATEX),
        ("wValidBitsPerSample", wintypes.WORD),
        ("dwChannelMask", wintypes.DWORD),
        ("SubFormat", ctypes.c_ubyte * 16),
    ]


def _guid_str(raw_16) -> str:
    from comtypes import GUID

    buf = (ctypes.c_ubyte * 16)(*raw_16)
    g = GUID()
    ctypes.memmove(ctypes.byref(g), buf, 16)
    return str(g).upper()


class WasapiLoopbackCapture:
    """Captures Windows speaker/render audio via WASAPI loopback (or a chosen
    virtual loopback input device via sounddevice) and streams 16 kHz mono
    int16 PCM chunks to a callback.
    """

    def __init__(
        self,
        on_pcm: Callable[[bytes, float], None],
        device_name: str = "",
        on_error: Optional[Callable[[str], None]] = None,
    ):
        self._on_pcm = on_pcm
        self._device_name = (device_name or "").strip()
        self._on_error = on_error
        self._stop_ev = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._running = False

    @property
    def running(self) -> bool:
        return self._running and self._thread is not None and self._thread.is_alive()

    def start(self) -> None:
        if self.running:
            return
        self._stop_ev.clear()
        self._thread = threading.Thread(
            target=self._run, daemon=True, name="whatsapp-loopback"
        )
        self._running = True
        self._thread.start()

    def stop(self) -> None:
        self._stop_ev.set()
        self._running = False
        t = self._thread
        if t is not None and t.is_alive() and threading.current_thread() is not t:
            t.join(timeout=2.5)
        self._thread = None

    def _emit_error(self, msg: str) -> None:
        print(f"[WhatsAppLoopback] {msg}")
        if self._on_error:
            try:
                self._on_error(msg)
            except Exception:
                pass

    def _try_virtual_input_stream(self) -> bool:
        """If loopback_device names an input endpoint (e.g. CABLE Output), use sounddevice."""
        if not self._device_name:
            return False
        try:
            import sounddevice as sd
            from core import audio_devices

            inputs = audio_devices.list_inputs()
            if not any(self._device_name.lower() in n.lower() for n in inputs):
                return False
            idx = audio_devices.resolve(self._device_name, "input")
            if idx is None:
                return False

            def _cb(indata, frames, _time_info, _status):
                if self._stop_ev.is_set():
                    return
                pcm = np.asarray(indata, dtype=np.int16).reshape(-1)
                self._on_pcm(pcm.tobytes(), _pcm_level(pcm))

            stream = sd.InputStream(
                samplerate=_TARGET_RATE,
                channels=1,
                dtype="int16",
                blocksize=_CHUNK_SAMPLES,
                device=idx,
                callback=_cb,
            )
            with stream:
                while not self._stop_ev.is_set():
                    time.sleep(0.08)
            return True
        except Exception as exc:
            self._emit_error(f"Virtual input loopback failed, trying WASAPI: {exc}")
            return False

    def _select_render_device(self):
        from pycaw.pycaw import AudioUtilities

        if self._device_name:
            target = self._device_name.lower()
            try:
                for dev in AudioUtilities.GetAllDevices():
                    fname = str(getattr(dev, "FriendlyName", "") or "").lower()
                    # Match output endpoints containing device name
                    if target in fname and getattr(dev, "_dev", None) is not None:
                        return dev
            except Exception:
                pass
        return AudioUtilities.GetSpeakers()

    def _run(self) -> None:
        try:
            if self._try_virtual_input_stream():
                return
            if _OS != "Windows":
                self._emit_error("WASAPI loopback capture is only supported on Windows.")
                return
            self._run_wasapi_loopback()
        except Exception as exc:
            if not self._stop_ev.is_set():
                self._emit_error(f"Call audio capture stopped: {exc}")
        finally:
            self._running = False

    def _run_wasapi_loopback(self) -> None:
        import comtypes
        from comtypes import COMMETHOD, GUID, HRESULT, IUnknown
        from pycaw.pycaw import IAudioClient

        IID_IAudioCaptureClient = GUID("{C8ADBD64-E71E-48a0-A4DE-185C395CD317}")

        class _IAudioCaptureClient(IUnknown):
            _iid_ = IID_IAudioCaptureClient
            _methods_ = [
                COMMETHOD([], HRESULT, "GetBuffer",
                          (["out"], POINTER(POINTER(ctypes.c_ubyte)), "ppData"),
                          (["out"], POINTER(wintypes.UINT), "pNumFramesToRead"),
                          (["out"], POINTER(wintypes.DWORD), "pdwFlags"),
                          (["out"], POINTER(ctypes.c_uint64), "pu64DevicePosition"),
                          (["out"], POINTER(ctypes.c_uint64), "pu64QPCPosition")),
                COMMETHOD([], HRESULT, "ReleaseBuffer",
                          (["in"], wintypes.UINT, "NumFramesRead")),
                COMMETHOD([], HRESULT, "GetNextPacketSize",
                          (["out"], POINTER(wintypes.UINT), "pNumFramesInNextPacket")),
            ]

        comtypes.CoInitialize()
        ac_ptr = None
        mix_ptr = None
        started = False
        try:
            speakers = self._select_render_device()
            raw_dev = getattr(speakers, "_dev", speakers)
            ac = raw_dev.Activate(IAudioClient._iid_, comtypes.CLSCTX_ALL, None)
            ac_ptr = cast(ac, POINTER(IAudioClient))
            mix_ptr = ac_ptr.GetMixFormat()

            wfx = cast(mix_ptr, POINTER(_WAVEFORMATEX)).contents
            channels = max(1, int(wfx.nChannels))
            src_rate = max(8000, int(wfx.nSamplesPerSec))
            bits = int(wfx.wBitsPerSample)
            fmt_tag = int(wfx.wFormatTag)
            is_float = fmt_tag == _WAVE_FORMAT_IEEE_FLOAT
            if fmt_tag == _WAVE_FORMAT_EXTENSIBLE:
                wfext = cast(mix_ptr, POINTER(_WAVEFORMATEXTENSIBLE)).contents
                sub = _guid_str(wfext.SubFormat)
                is_float = sub == _KSDATAFORMAT_SUBTYPE_IEEE_FLOAT
            elif fmt_tag != _WAVE_FORMAT_PCM and not is_float:
                raise RuntimeError(f"Unsupported WASAPI mix format tag: {hex(fmt_tag)}")

            # 100 ms buffer in 100-ns units
            ac_ptr.Initialize(
                _AUDCLNT_SHAREMODE_SHARED,
                _AUDCLNT_STREAMFLAGS_LOOPBACK,
                1_000_000,
                0,
                mix_ptr,
                None,
            )
            cap_unk = ac_ptr.GetService(IID_IAudioCaptureClient)
            cap = cast(cap_unk, POINTER(_IAudioCaptureClient))
            ac_ptr.Start()
            started = True

            pcm_acc = bytearray()
            bytes_per_chunk = _CHUNK_SAMPLES * 2

            while not self._stop_ev.is_set():
                pkt = int(cap.GetNextPacketSize())
                if pkt == 0:
                    self._stop_ev.wait(0.015)
                    continue

                while pkt > 0 and not self._stop_ev.is_set():
                    data_ptr, frames, flags, _pos, _qpc = cap.GetBuffer()
                    n_frames = int(frames)
                    try:
                        if n_frames > 0:
                            if flags & _AUDCLNT_BUFFERFLAGS_SILENT:
                                mono = np.zeros(n_frames, dtype=np.float32)
                            else:
                                byte_len = n_frames * channels * max(1, bits // 8)
                                raw = ctypes.string_at(data_ptr, byte_len)
                                if is_float and bits == 32:
                                    arr = np.frombuffer(raw, dtype=np.float32)
                                elif bits == 16:
                                    arr = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
                                elif bits == 32:
                                    arr = np.frombuffer(raw, dtype=np.int32).astype(np.float32) / 2147483648.0
                                else:
                                    arr = np.zeros(n_frames * channels, dtype=np.float32)
                                if channels > 1:
                                    arr = arr.reshape(-1, channels).mean(axis=1)
                                mono = arr

                            pcm16 = _resample_mono_to_16k(mono, src_rate)
                            if pcm16.size > 0:
                                pcm_acc.extend(pcm16.tobytes())
                                while len(pcm_acc) >= bytes_per_chunk:
                                    slice_b = bytes(pcm_acc[:bytes_per_chunk])
                                    del pcm_acc[:bytes_per_chunk]
                                    arr16 = np.frombuffer(slice_b, dtype=np.int16)
                                    self._on_pcm(slice_b, _pcm_level(arr16))
                    finally:
                        cap.ReleaseBuffer(n_frames)
                    pkt = int(cap.GetNextPacketSize())
        finally:
            if started and ac_ptr is not None:
                try:
                    ac_ptr.Stop()
                except Exception:
                    pass
            if mix_ptr is not None:
                try:
                    ctypes.windll.ole32.CoTaskMemFree(mix_ptr)
                except Exception:
                    pass
            try:
                comtypes.CoUninitialize()
            except Exception:
                pass


class CallOutputRouter:
    """Optional secondary 24 kHz PCM output stream (e.g. virtual audio cable)
    so AI call responses can feed directly into WhatsApp's microphone input.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._stream = None
        self._device_name = ""

    def configure(self, device_name: str) -> None:
        name = (device_name or "").strip()
        with self._lock:
            if name == self._device_name and self._stream is not None:
                return
            self._close_unlocked()
            self._device_name = name

    def write(self, pcm24_bytes: bytes) -> bool:
        if not pcm24_bytes:
            return False
        with self._lock:
            if not self._device_name:
                return False
            if self._stream is None and not self._open_unlocked():
                return False
            try:
                self._stream.write(pcm24_bytes)
                return True
            except Exception as exc:
                print(f"[WhatsAppCallOutput] Write failed on '{self._device_name}': {exc}")
                self._close_unlocked()
                return False

    def close(self) -> None:
        with self._lock:
            self._close_unlocked()

    def _open_unlocked(self) -> bool:
        try:
            import sounddevice as sd
            from core import audio_devices

            idx = audio_devices.resolve(self._device_name, "output")
            if idx is None:
                return False
            st = sd.RawOutputStream(
                samplerate=24_000,
                channels=1,
                dtype="int16",
                blocksize=1024,
                device=idx,
            )
            st.start()
            self._stream = st
            return True
        except Exception as exc:
            print(f"[WhatsAppCallOutput] Could not open '{self._device_name}': {exc}")
            self._stream = None
            return False

    def _close_unlocked(self) -> None:
        st = self._stream
        self._stream = None
        if st is not None:
            try:
                st.stop()
                st.close()
            except Exception:
                pass


# ── WhatsApp Call Detection & Window Control ─────────────────────────────────

class WhatsAppCallDetector:
    """Detects incoming/active WhatsApp calls via Windows UIA + Window scan,
    optional WinRT notification listener, and WASAPI audio session checks.
    """

    def __init__(self):
        self._notif_denied = False
        self._last_notif_poll = 0.0
        self._last_notif_hit: tuple[float, str, str, str] = (0.0, "", "", "")  # (ts, status, caller, call_type)

    def poll(self) -> tuple[str, str, str, str, int, int, str]:
        """Return (status, caller, call_type, platform, hwnd, pid, source)."""
        if _OS != "Windows":
            return ("idle", "", "unknown", "none", 0, 0, "")

        # 1. Inspect WhatsApp windows + UIAutomation controls
        win_res = self._scan_windows_and_uia()
        if win_res is not None and win_res[0] in ("ringing", "active"):
            return win_res

        # 2. Poll Windows Notification Listener occasionally for minimized tray calls
        notif_res = self._scan_notifications()
        if notif_res is not None:
            status, caller, call_type = notif_res
            return (status, caller, call_type, "whatsapp_desktop", 0, 0, "notification")

        # 3. Corroborate with active WhatsApp WASAPI session if call window exists
        if win_res is not None:
            _st, caller, call_type, plat, hwnd, pid, _src = win_res
            if pid and self._has_active_audio_session(pid):
                return ("active", caller, call_type, plat, hwnd, pid, "audio_session")

        return ("idle", "", "unknown", "none", 0, 0, "")

    def _whatsapp_windows(self) -> list[tuple[int, int, str, str]]:
        """Return [(hwnd, pid, title, platform_tag)] for visible WhatsApp windows."""
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        found: list[tuple[int, int, str, str]] = []

        proc_names: dict[int, str] = {}
        try:
            import psutil
            for proc in psutil.process_iter(["pid", "name"]):
                nm = str(proc.info.get("name") or "").lower()
                if any(k in nm for k in ("whatsapp", "applicationframehost", "chrome", "msedge", "firefox", "brave")):
                    proc_names[int(proc.info["pid"])] = nm
        except Exception:
            pass

        def _enum(hwnd, _lp):
            if not user32.IsWindowVisible(hwnd):
                return True
            length = user32.GetWindowTextLengthW(hwnd)
            title = ""
            if length > 0:
                buf = ctypes.create_unicode_buffer(length + 1)
                user32.GetWindowTextW(hwnd, buf, length + 1)
                title = buf.value.strip()
            pid = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            p_int = int(pid.value)
            pname = proc_names.get(p_int, "")
            t_low = title.lower()
            if "whatsapp" in pname:
                found.append((int(hwnd), p_int, title, "whatsapp_desktop"))
            elif "whatsapp" in t_low:
                plat = "whatsapp_web" if any(b in pname for b in ("chrome", "msedge", "firefox", "brave")) else "whatsapp_desktop"
                found.append((int(hwnd), p_int, title, plat))
            elif pname == "applicationframehost.exe" and any(k in t_low for k in ("incoming voice call", "incoming video call", "whatsapp")):
                found.append((int(hwnd), p_int, title, "whatsapp_desktop"))
            return True

        user32.EnumWindows(WNDENUMPROC(_enum), 0)
        return found

    def _scan_windows_and_uia(self) -> Optional[tuple[str, str, str, str, int, int, str]]:
        wins = self._whatsapp_windows()
        if not wins:
            return None

        # Quick title check first (fast path for pop-out call window)
        for hwnd, pid, title, plat in wins:
            tl = title.lower()
            if "incoming video call" in tl:
                return ("ringing", "", "video", plat, hwnd, pid, "window")
            if "incoming voice call" in tl:
                return ("ringing", "", "voice", plat, hwnd, pid, "window")

        # UIA inspection across candidate WhatsApp windows inside STA COM
        def _inspect():
            uia, uia_mod = _get_uia()
            cond = uia.CreateTrueCondition()
            best = None
            for hwnd, pid, title, plat in wins[:4]:
                try:
                    el = uia.ElementFromHandle(hwnd)
                    if not el:
                        continue
                    arr = el.FindAll(uia_mod.TreeScope_Descendants, cond)
                    if not arr:
                        continue
                    count = min(int(arr.Length), 120)
                    labels: list[str] = []
                    ids: list[str] = []
                    for i in range(count):
                        item = arr.GetElement(i)
                        nm = str(getattr(item, "CurrentName", "") or "").strip()
                        aid = str(getattr(item, "CurrentAutomationId", "") or "").strip()
                        if nm:
                            labels.append(nm)
                        if aid:
                            ids.append(aid)

                    parsed = self._classify_uia_elements(labels, ids, title)
                    if parsed[0] in ("ringing", "active"):
                        return (*parsed, plat, hwnd, pid, "uia")
                    if best is None:
                        best = (*parsed, plat, hwnd, pid, "window")
                except Exception:
                    continue
            return best

        try:
            return _run_with_sta_com(_inspect)
        except Exception:
            hwnd, pid, title, plat = wins[0]
            return ("idle", "", "unknown", plat, hwnd, pid, "window")

    @staticmethod
    def _classify_uia_elements(labels: list[str], ids: list[str], title: str) -> tuple[str, str, str]:
        """Determine (status, caller, call_type) from UIA labels & AutomationIds."""
        low_labels = [x.lower() for x in labels]
        low_ids = [x.lower() for x in ids]
        joined = " | ".join(low_labels + low_ids + [title.lower()])

        call_type = "video" if "video call" in joined or "videocall" in joined else (
            "voice" if "voice call" in joined or "audiocall" in joined else "unknown"
        )

        has_accept = any(k == lbl or k in lbl for lbl in low_labels for k in _ANSWER_LABELS) or any(
            k in aid for aid in low_ids for k in ("accept", "answer")
        )
        has_decline = any(k == lbl or k in lbl for lbl in low_labels for k in _DECLINE_LABELS) or any(
            k in aid for aid in low_ids for k in ("decline", "reject", "ignore")
        )
        has_end = any(k == lbl or k in lbl for lbl in low_labels for k in _END_CALL_LABELS) or any(
            k in aid for aid in low_ids for k in ("endcall", "end_call", "hangup")
        )
        has_timer = any(_CALL_TIMER_RE.match(lbl) for lbl in labels)
        has_incoming_kw = any(k in joined for k in _INCOMING_KEYWORDS)
        has_active_kw = any(k in joined for k in _ACTIVE_KEYWORDS)

        status = "idle"
        if has_incoming_kw or (has_accept and has_decline):
            status = "ringing"
        elif has_end or has_timer or (has_active_kw and not has_incoming_kw):
            status = "active"

        caller = ""
        if status != "idle":
            for raw in labels:
                rl = raw.lower().strip()
                if (
                    len(raw) < 2
                    or len(raw) > 80
                    or rl in _IGNORE_CALLER_TEXTS
                    or _CALL_TIMER_RE.match(raw)
                    or any(tok in rl for tok in ("call", "accept", "answer", "decline", "mute", "whatsapp", "camera", "speaker", "message"))
                ):
                    continue
                caller = raw
                break

        return status, caller, call_type

    def _scan_notifications(self) -> Optional[tuple[str, str, str]]:
        now = time.monotonic()
        if self._notif_denied:
            return None
        if now - self._last_notif_poll < 1.8:
            ts, st, caller, ct = self._last_notif_hit
            return (st, caller, ct) if (st == "ringing" and (now - ts) < 6.0) else None
        self._last_notif_poll = now

        ps = """
Add-Type -AssemblyName System.Runtime.WindowsRuntime
[Windows.UI.Notifications.Management.UserNotificationListener,Windows.UI.Notifications.Management,ContentType=WindowsRuntime] | Out-Null
[Windows.UI.Notifications.NotificationKinds,Windows.UI.Notifications,ContentType=WindowsRuntime] | Out-Null
[Windows.UI.Notifications.KnownNotificationBindings,Windows.UI.Notifications,ContentType=WindowsRuntime] | Out-Null
$asTask = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -like 'IAsyncOperation*'
})[0]
function Await-RT($op, $t) {
    return $asTask.MakeGenericMethod($t).Invoke($null, @($op)).GetAwaiter().GetResult()
}
$listener = [Windows.UI.Notifications.Management.UserNotificationListener]::Current
$acc = Await-RT ($listener.RequestAccessAsync()) ([Windows.UI.Notifications.Management.UserNotificationListenerAccessStatus])
if ($acc.ToString() -ne 'Allowed') {
    Write-Output ('ACCESS:' + $acc.ToString())
    exit 0
}
$list = Await-RT ($listener.GetNotificationsAsync([Windows.UI.Notifications.NotificationKinds]::Toast)) ([System.Collections.Generic.IReadOnlyList[Windows.UI.Notifications.UserNotification]])
foreach ($n in $list) {
    $app = $n.AppInfo.AppUserModelId
    $disp = $n.AppInfo.DisplayInfo.DisplayName
    if (($app -notlike '*WhatsApp*') -and ($disp -notlike '*WhatsApp*')) { continue }
    $binding = $n.Notification.Visual.GetBinding([Windows.UI.Notifications.KnownNotificationBindings]::ToastGeneric)
    if ($null -eq $binding) { continue }
    $texts = @($binding.GetTextElements() | ForEach-Object { $_.Text })
    Write-Output ('TOAST:' + ($texts -join ' | '))
}
"""
        try:
            enc = base64.b64encode(("$ProgressPreference = 'SilentlyContinue'\n" + ps).encode("utf-16le")).decode("ascii")
            r = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-EncodedCommand", enc],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=4, **_WIN_HIDE,
            )
            out = (r.stdout or "").strip()
            if "ACCESS:" in out and "Allowed" not in out:
                self._notif_denied = True
                return None
            for line in out.splitlines():
                if not line.startswith("TOAST:"):
                    continue
                payload = line[6:].strip()
                low = payload.lower()
                if any(k in low for k in _INCOMING_KEYWORDS) or ("call" in low and "missed" not in low):
                    ct = "video" if "video" in low else "voice"
                    parts = [p.strip() for p in payload.split("|") if p.strip()]
                    caller = next(
                        (p for p in parts if not any(k in p.lower() for k in ("incoming", "voice call", "video call", "whatsapp"))),
                        "",
                    )
                    self._last_notif_hit = (now, "ringing", caller, ct)
                    return ("ringing", caller, ct)
        except Exception:
            pass
        return None

    @staticmethod
    def _has_active_audio_session(pid: int) -> bool:
        def _check():
            from pycaw.pycaw import AudioUtilities

            for sess in AudioUtilities.GetAllSessions():
                proc = getattr(sess, "Process", None)
                if proc is not None and int(proc.pid) == int(pid) and int(getattr(sess, "State", 0)) == 1:
                    return True
            return False

        try:
            return bool(_run_with_sta_com(_check))
        except Exception:
            return False

    def invoke_call_button(self, action: str, target_hwnd: int = 0) -> tuple[bool, str]:
        """Click/invoke Answer, Decline, or End Call on the active WhatsApp window."""
        if _OS != "Windows":
            return False, "WhatsApp call UI control is only implemented on Windows."

        wanted = {
            "answer": _ANSWER_LABELS,
            "decline": _DECLINE_LABELS,
            "end_call": _END_CALL_LABELS,
        }.get(action)
        if not wanted:
            return False, f"Unknown call button action: {action}"

        hwnds = [target_hwnd] if target_hwnd else [w[0] for w in self._whatsapp_windows()]
        hwnds = [h for h in hwnds if h]
        if not hwnds:
            return False, "No visible WhatsApp window found."

        def _invoke():
            uia, uia_mod = _get_uia()
            cond = uia.CreateTrueCondition()
            for hwnd in hwnds[:4]:
                try:
                    root = uia.ElementFromHandle(hwnd)
                    if not root:
                        continue
                    arr = root.FindAll(uia_mod.TreeScope_Descendants, cond)
                    if not arr:
                        continue
                    count = min(int(arr.Length), 160)
                    for i in range(count):
                        el = arr.GetElement(i)
                        nm = str(getattr(el, "CurrentName", "") or "").strip()
                        aid = str(getattr(el, "CurrentAutomationId", "") or "").strip().lower()
                        nl = nm.lower()
                        if any(k == nl or k in nl or k in aid for k in wanted):
                            try:
                                pat = el.GetCurrentPattern(uia_mod.UIA_InvokePatternId)
                                if pat:
                                    inv = pat.QueryInterface(uia_mod.IUIAutomationInvokePattern)
                                    inv.Invoke()
                                    return True, f"Invoked '{nm or action}' in WhatsApp."
                            except Exception:
                                pass
                            try:
                                rect = el.CurrentBoundingRectangle
                                cx = int((rect.left + rect.right) / 2)
                                cy = int((rect.top + rect.bottom) / 2)
                                if cx > 0 and cy > 0:
                                    import pyautogui
                                    pyautogui.click(cx, cy)
                                    return True, f"Clicked '{nm or action}' at ({cx}, {cy})."
                            except Exception:
                                pass
                except Exception:
                    continue
            return False, f"Could not find a matching '{action}' control in WhatsApp."

        try:
            return _run_with_sta_com(_invoke)
        except Exception as exc:
            return False, f"Call UI control failed ({exc})."


# ── Call Assistant Coordinator ───────────────────────────────────────────────

class WhatsAppCallAssistant:
    """Coordinates call detection, live WASAPI loopback capture, output routing,
    and BlackCyberAILive real-time session prompting.
    """

    def __init__(
        self,
        detector: Optional[WhatsAppCallDetector] = None,
        on_state_change: Optional[Callable[[dict], None]] = None,
        on_call_audio: Optional[Callable[[bytes, float], None]] = None,
        on_prompt: Optional[Callable[[str], None]] = None,
        on_log: Optional[Callable[[str], None]] = None,
    ):
        self._detector = detector or WhatsAppCallDetector()
        self._on_state_change = on_state_change
        self._on_call_audio = on_call_audio
        self._on_prompt = on_prompt
        self._on_log = on_log

        self._lock = threading.RLock()
        self._cfg = get_whatsapp_call_config()
        self._snapshot = CallSnapshot(mode=self._cfg["mode"])
        self._capture: Optional[WasapiLoopbackCapture] = None
        self._output_router = CallOutputRouter()
        self._output_router.configure(self._cfg.get("call_output_device", ""))

        self._stop_ev = threading.Event()
        self._monitor_thread: Optional[threading.Thread] = None
        self._auto_answered_key: str = ""
        self._manual_override = False
        self._custom_instructions = ""

    @property
    def snapshot(self) -> CallSnapshot:
        with self._lock:
            return CallSnapshot(**self._snapshot.to_dict())

    @property
    def config(self) -> dict:
        with self._lock:
            return dict(self._cfg)

    def reload_config(self) -> dict:
        cfg = get_whatsapp_call_config()
        with self._lock:
            self._cfg = cfg
            self._snapshot.mode = cfg["mode"]
            self._output_router.configure(cfg.get("call_output_device", ""))
        self._emit_state()
        return cfg

    def update_config(self, **fields) -> dict:
        cfg = save_whatsapp_call_config(**fields)
        with self._lock:
            self._cfg = cfg
            if not self._snapshot.assistant_active:
                self._snapshot.mode = cfg["mode"]
            self._output_router.configure(cfg.get("call_output_device", ""))
        self._emit_state()
        return cfg

    def start_monitor(self) -> None:
        with self._lock:
            if self._monitor_thread is not None and self._monitor_thread.is_alive():
                return
            self._stop_ev.clear()
            self._monitor_thread = threading.Thread(
                target=self._monitor_loop, daemon=True, name="whatsapp-call-monitor"
            )
            self._monitor_thread.start()

    def stop(self) -> None:
        self._stop_ev.set()
        self.stop_assist(silent=True)
        self._output_router.close()
        t = self._monitor_thread
        if t is not None and t.is_alive() and threading.current_thread() is not t:
            t.join(timeout=2.0)
        self._monitor_thread = None

    def route_output_audio(self, pcm24_bytes: bytes) -> bool:
        """Send 24 kHz TTS/Live output audio to dedicated call output if active."""
        with self._lock:
            if not self._snapshot.assistant_active:
                return False
        return self._output_router.write(pcm24_bytes)

    def _should_suppress_local_speakers(self) -> bool:
        with self._lock:
            return bool(self._snapshot.assistant_active and self._cfg.get("call_output_device"))

    def start_assist(self, mode: str | None = None, instructions: str = "") -> dict:
        cfg = self.reload_config()
        chosen_mode = (mode or cfg.get("mode") or "copilot").strip().lower()
        if chosen_mode not in WHATSAPP_CALL_MODES:
            chosen_mode = "copilot"

        with self._lock:
            self._custom_instructions = (instructions or "").strip()
            self._manual_override = True
            if self._snapshot.status == "idle":
                self._snapshot.status = "active"
                self._snapshot.started_at = time.time()
                self._snapshot.source = self._snapshot.source or "manual"
            self._snapshot.mode = chosen_mode
            self._snapshot.assistant_active = True
            self._snapshot.error = ""
            loop_dev = cfg.get("loopback_device", "")

        self._ensure_capture(loop_dev)
        self._emit_state()
        self._log(f"SYS: WhatsApp call assistance active ({chosen_mode}).")
        self._inject_active_prompt()
        return self.snapshot.to_dict()

    def stop_assist(self, silent: bool = False) -> dict:
        cap = None
        with self._lock:
            cap = self._capture
            self._capture = None
            was_active = self._snapshot.assistant_active
            self._snapshot.assistant_active = False
            self._snapshot.audio_capturing = False
            self._manual_override = False
            if self._snapshot.source == "manual":
                self._snapshot.status = "idle"
                self._snapshot.started_at = 0.0
                self._snapshot.source = ""
        if cap is not None:
            cap.stop()
        self._emit_state()
        if was_active and not silent:
            self._log("SYS: WhatsApp call audio assistance stopped.")
        return self.snapshot.to_dict()

    def answer_call(self, mode: str | None = None, instructions: str = "") -> tuple[bool, str]:
        hwnd = self.snapshot.hwnd
        ok, detail = self._detector.invoke_call_button("answer", target_hwnd=hwnd)
        if ok:
            with self._lock:
                self._snapshot.status = "active"
                self._snapshot.started_at = self._snapshot.started_at or time.time()
            self.start_assist(mode=mode, instructions=instructions)
        else:
            with self._lock:
                self._snapshot.error = detail
            self._emit_state()
        return ok, detail

    def decline_call(self) -> tuple[bool, str]:
        hwnd = self.snapshot.hwnd
        ok, detail = self._detector.invoke_call_button("decline", target_hwnd=hwnd)
        if ok:
            self.stop_assist(silent=True)
            with self._lock:
                self._snapshot = CallSnapshot(mode=self._cfg["mode"])
            self._emit_state()
        return ok, detail

    def end_call(self) -> tuple[bool, str]:
        hwnd = self.snapshot.hwnd
        ok, detail = self._detector.invoke_call_button("end_call", target_hwnd=hwnd)
        if ok:
            self.stop_assist(silent=True)
            with self._lock:
                self._snapshot = CallSnapshot(mode=self._cfg["mode"])
            self._emit_state()
        return ok, detail

    def process_poll_result(self, res: tuple[str, str, str, str, int, int, str]) -> None:
        """Process one detector poll tuple — public so tests can drive transitions cleanly."""
        status, caller, call_type, plat, hwnd, pid, source = res
        cfg = self.config
        with self._lock:
            prev_status = self._snapshot.status
            prev_caller = self._snapshot.caller

            # Respect explicit manual audio test/assist if no live OS window is overriding
            if status == "idle" and self._manual_override and self._snapshot.source == "manual":
                return

            if status == "idle":
                if prev_status == "idle":
                    return
                was_assist = self._snapshot.assistant_active
                old_caller = self._snapshot.caller
                self._auto_answered_key = ""
                cap = self._capture
                self._capture = None
                self._snapshot = CallSnapshot(mode=cfg["mode"])
                if cap is not None:
                    cap.stop()
                self._emit_state()
                if was_assist or prev_status == "active":
                    self._log(f"SYS: WhatsApp call ended{f' ({old_caller})' if old_caller else ''}.")
                    self._prompt(
                        f"[WHATSAPP_CALL_ENDED] The WhatsApp call{f' with {old_caller}' if old_caller else ''} has ended. "
                        "Give a brief 1-sentence recap only if you assisted during the call, otherwise stay ready."
                    )
                return

            self._snapshot.status = status
            if caller:
                self._snapshot.caller = caller
            if call_type != "unknown":
                self._snapshot.call_type = call_type
            self._snapshot.platform = plat
            self._snapshot.hwnd = hwnd
            self._snapshot.pid = pid
            self._snapshot.source = source
            if not self._snapshot.started_at:
                self._snapshot.started_at = time.time()

        if status == "ringing" and prev_status != "ringing":
            snap = self.snapshot
            who = snap.caller or "an unknown caller"
            self._log(f"SYS: Incoming WhatsApp {snap.call_type} call from {who}.")
            self._emit_state()

            call_key = f"{who}:{hwnd}:{pid}"
            if cfg.get("auto_answer") and self._auto_answered_key != call_key:
                self._auto_answered_key = call_key
                ok, detail = self.answer_call(mode=cfg.get("mode"))
                if not ok:
                    self._log(f"ERR: Auto-answer failed — {detail}")
                    self._prompt(
                        f"[WHATSAPP_CALL_INCOMING] Incoming WhatsApp {snap.call_type} call from {who}, "
                        f"but auto-answer could not click Accept ({detail}). Tell the user immediately."
                    )
            else:
                self._prompt(
                    f"[WHATSAPP_CALL_INCOMING] An incoming WhatsApp {snap.call_type} call from {who} is ringing right now. "
                    "Briefly inform the user in one natural sentence and ask whether they want you to answer and assist, "
                    "screen the call, or decline it. Do not call any tool until they reply."
                )
        elif status == "active" and prev_status != "active":
            self._emit_state()
            if cfg.get("enabled") and not self.snapshot.assistant_active:
                self.start_assist(mode=cfg.get("mode"))
        elif caller and caller != prev_caller:
            self._emit_state()

    def _ensure_capture(self, loopback_device: str) -> None:
        with self._lock:
            if self._capture is not None and self._capture.running:
                self._snapshot.audio_capturing = True
                return
            cap = WasapiLoopbackCapture(
                on_pcm=self._handle_loopback_pcm,
                device_name=loopback_device,
                on_error=self._handle_capture_error,
            )
            self._capture = cap
            self._snapshot.audio_capturing = True
        cap.start()

    def _handle_loopback_pcm(self, pcm_bytes: bytes, level: float) -> None:
        if self._on_call_audio:
            try:
                self._on_call_audio(pcm_bytes, level)
            except Exception:
                pass

    def _handle_capture_error(self, msg: str) -> None:
        with self._lock:
            self._snapshot.audio_capturing = False
            self._snapshot.error = msg
        self._emit_state()
        self._log(f"ERR: WhatsApp call audio capture — {msg}")

    def _monitor_loop(self) -> None:
        while not self._stop_ev.is_set():
            cfg = self.reload_config_quiet()
            if cfg.get("enabled", True) or self.snapshot.assistant_active:
                try:
                    res = self._detector.poll()
                    self.process_poll_result(res)
                except Exception as exc:
                    print(f"[WhatsAppCall] Monitor error: {exc}")
                delay = 0.55 if self.snapshot.status != "idle" else 0.9
            else:
                if self.snapshot.status != "idle":
                    self.process_poll_result(("idle", "", "unknown", "none", 0, 0, ""))
                delay = 2.0
            self._stop_ev.wait(delay)

    def reload_config_quiet(self) -> dict:
        cfg = get_whatsapp_call_config()
        with self._lock:
            self._cfg = cfg
            self._output_router.configure(cfg.get("call_output_device", ""))
        return cfg

    def _inject_active_prompt(self) -> None:
        snap = self.snapshot
        cfg = self.config
        who = snap.caller or "the caller"
        persona = self._custom_instructions or cfg.get("persona", "")
        extra = f"\nUser call instructions: {persona}" if persona else ""

        if snap.mode == "auto_responder":
            msg = (
                f"[WHATSAPP_CALL_ACTIVE · AUTO_RESPONDER] Live call audio from WhatsApp ({who}) is now streaming to you. "
                "Speak naturally and concisely in real time as the caller talks. Stay polite, helpful, and responsive."
                f"{extra}"
            )
        elif snap.mode == "screen_caller":
            msg = (
                f"[WHATSAPP_CALL_ACTIVE · SCREEN_CALLER] You are screening an active WhatsApp call from {who}. "
                "Greet them politely, ask their purpose if unknown, answer routine questions concisely, and summarize for the user."
                f"{extra}"
            )
        else:
            msg = (
                f"[WHATSAPP_CALL_ACTIVE · COPILOT] Real-time WhatsApp call audio ({who}) is now streaming in Copilot mode. "
                "Listen carefully and only speak briefly when asked or when providing high-value real-time answers, translations, "
                "or suggested replies so you do not talk over the conversation."
                f"{extra}"
            )
        self._prompt(msg)

    def _emit_state(self) -> None:
        if self._on_state_change:
            try:
                self._on_state_change(self.snapshot.to_dict())
            except Exception:
                pass

    def _prompt(self, text: str) -> None:
        if self._on_prompt and text:
            try:
                self._on_prompt(text)
            except Exception:
                pass

    def _log(self, text: str) -> None:
        if self._on_log and text:
            try:
                self._on_log(text)
            except Exception:
                pass


_attached_lock = threading.Lock()
_attached_assistant: Optional[WhatsAppCallAssistant] = None


def attach_assistant(assistant: Optional[WhatsAppCallAssistant]) -> Optional[WhatsAppCallAssistant]:
    global _attached_assistant
    with _attached_lock:
        _attached_assistant = assistant
        return _attached_assistant


def get_assistant() -> Optional[WhatsAppCallAssistant]:
    with _attached_lock:
        return _attached_assistant

