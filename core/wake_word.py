"""
Local wake-word detection for Black Cyber AI ("BCAI").

Design goals:
  • ZERO cost when the feature is off — speech/model backends are imported ONLY
    inside start()/install helpers, never at module load. If the user never
    enables wake word, none of this touches the app.
  • ZERO latency on the audio path — the microphone callback only ever does a
    cheap, non-blocking queue push (feed()); actual inference runs in this
    module's own background thread, so the real-time audio thread and the LLM
    stream are never slowed.
  • Fully local & offline — audio fed here never leaves the machine; there is no
    network call except the one-time model download the user triggers from the UI.

Supports either:
  1. A custom `bcai*.onnx` / `bcai*.tflite` model for openwakeword placed in
     `config/wake_models` (or openwakeword's models directory), or
  2. Local speech-based wake detection for "BCAI" / "Black Cyber AI" via
     `faster-whisper` (tiny CPU int8 model).
"""
from __future__ import annotations

from collections import deque
import os
import queue
import re
import subprocess
import sys
import threading
from pathlib import Path
from typing import Callable

from core.paths import get_data_dir

DEFAULT_WAKE_WORD = "BCAI"
WAKE_PHRASE = DEFAULT_WAKE_WORD
# Optional custom openwakeword model stem for "BCAI".
WAKE_MODEL = "bcai"
CUSTOM_MODELS_DIR = get_data_dir() / "config" / "wake_models"
# Score in [0,1]; above this counts as a detection. Tunable per environment.
DEFAULT_THRESHOLD = 0.5
# Mic frames arrive at 16 kHz int16; this is the detector's input rate.
SAMPLE_RATE = 16000

_HF_TINY_REPO_DIR = "models--Systran--faster-whisper-tiny"


def _configured_wake_phrase() -> str:
    try:
        from memory.config_manager import get_wake_word
        val = (get_wake_word() or DEFAULT_WAKE_WORD).strip()
        return val or DEFAULT_WAKE_WORD
    except Exception:
        return DEFAULT_WAKE_WORD


def matches_wake_phrase(text: str, wake_phrase: str | None = None) -> bool:
    """Return True if transcribed speech contains the active wake phrase ('BCAI')."""
    norm = re.sub(r"[^a-z0-9\s]", " ", (text or "").lower())
    norm = re.sub(r"\s+", " ", norm).strip()
    if not norm:
        return False

    phrase = (wake_phrase or _configured_wake_phrase() or DEFAULT_WAKE_WORD).strip()
    phrase_norm = re.sub(r"[^a-z0-9\s]", " ", phrase.lower())
    phrase_norm = re.sub(r"\s+", " ", phrase_norm).strip()

    if not phrase_norm or phrase_norm in ("bcai", "b c a i", "black cyber ai", "black cyber"):
        return bool(
            re.search(r"\bb\s*c\s*a\s*i\b", norm)
            or re.search(r"\bblack\s+cyber(?:\s+ai)?\b", norm)
        )

    compact = phrase_norm.replace(" ", "")
    if re.search(rf"\b{re.escape(phrase_norm)}\b", norm):
        return True
    if len(compact) <= 6 and phrase.isupper():
        spaced = r"\s*".join(re.escape(ch) for ch in compact)
        if re.search(rf"\b{spaced}\b", norm):
            return True
    return False


def _openwakeword_installed() -> bool:
    try:
        import importlib.util
        return importlib.util.find_spec("openwakeword") is not None
    except Exception:
        return False


def _faster_whisper_installed() -> bool:
    try:
        import importlib.util
        return importlib.util.find_spec("faster_whisper") is not None
    except Exception:
        return False


def _find_custom_oww_models() -> list[Path]:
    """Return custom bcai*.onnx/.tflite files if present on disk."""
    if not _openwakeword_installed():
        return []
    candidates: list[Path] = []
    search_dirs: list[Path] = []
    if CUSTOM_MODELS_DIR.is_dir():
        search_dirs.append(CUSTOM_MODELS_DIR)
    try:
        import openwakeword
        oww_dir = Path(openwakeword.__file__).resolve().parent / "resources" / "models"
        if oww_dir.is_dir():
            search_dirs.append(oww_dir)
        has_base = (
            (any(oww_dir.glob("melspectrogram*.onnx")) or any(oww_dir.glob("melspectrogram*.tflite")))
            and (any(oww_dir.glob("embedding_model*.onnx")) or any(oww_dir.glob("embedding_model*.tflite")))
        )
        if not has_base:
            return []
    except Exception:
        return []

    for d in search_dirs:
        candidates.extend(sorted(d.glob(f"{WAKE_MODEL}*.onnx")))
        candidates.extend(sorted(d.glob(f"{WAKE_MODEL}*.tflite")))
    return candidates


def _whisper_tiny_cached() -> Path | None:
    """Return path to cached faster-whisper tiny model directory if present."""
    search_roots = [CUSTOM_MODELS_DIR]
    hf_home = os.environ.get("HF_HOME")
    if hf_home:
        search_roots.append(Path(hf_home) / "hub")
    search_roots.append(Path.home() / ".cache" / "huggingface" / "hub")

    for root in search_roots:
        if not root.is_dir():
            continue
        direct = root / "faster-whisper-tiny"
        if (direct / "model.bin").is_file():
            return direct
        for match in root.glob(f"**/{_HF_TINY_REPO_DIR}/snapshots/*/model.bin"):
            return match.parent
        for match in root.glob("**/faster-whisper-tiny*/model.bin"):
            return match.parent
    return None


def is_installed() -> bool:
    """True if either faster-whisper or openwakeword is importable (no model check)."""
    return _faster_whisper_installed() or _openwakeword_installed()


def is_ready() -> bool:
    """True if a local BCAI wake backend is installed AND its model files exist on disk.

    This is a cheap, DETERMINISTIC file-existence check. It deliberately does NOT
    construct a Model to probe readiness — doing that is slow and, worse, can clash
    with the detector's own Model when it's already running. Never raises.
    """
    try:
        if _find_custom_oww_models():
            return True
        if _faster_whisper_installed() and _whisper_tiny_cached() is not None:
            return True
        return False
    except Exception:
        return False


def install_and_download(logger: Callable[[str], None] = print,
                         notify: Callable[[str], None] | None = None) -> tuple[bool, str]:
    """
    One-click setup for the UI button: install the local wake engine if missing,
    then download the tiny model for "BCAI". Returns (ok, message). Never raises.
    """
    _tell = notify or (lambda _msg: None)
    try:
        if is_ready():
            logger("Wake word: ready ('BCAI').")
            return True, "Wake word ('BCAI') installed and ready."

        if not _faster_whisper_installed():
            logger("Wake word: installing faster-whisper for 'BCAI' (one-time)…")
            _tell("Wake word: installing faster-whisper (one-time)…")
            r = subprocess.run(
                [sys.executable, "-m", "pip", "install", "faster-whisper"],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
            )
            if r.returncode != 0:
                tail = (r.stderr or r.stdout or "").strip().splitlines()[-1:] or [""]
                return False, f"pip install failed: {tail[0][:160]}"

        logger("Wake word: downloading 'BCAI' wake model…")
        _tell("Wake word: downloading 'BCAI' wake model…")
        try:
            from faster_whisper import WhisperModel
            CUSTOM_MODELS_DIR.mkdir(parents=True, exist_ok=True)
            WhisperModel(
                "tiny",
                device="cpu",
                compute_type="int8",
                download_root=str(CUSTOM_MODELS_DIR),
            )
        except Exception as e:
            return False, f"model download failed: {e}"

        if not is_ready():
            return False, "installed, but the 'BCAI' wake model could not be verified."
        logger("Wake word: ready ('BCAI').")
        return True, "Wake word ('BCAI') installed and ready."
    except Exception as e:
        return False, f"setup error: {e}"


class WakeWordDetector:
    """
    Runs the wake model in a dedicated thread. The mic thread calls feed() with
    raw int16 frames; detections invoke on_detect() (called from this thread —
    the callback must marshal to whatever loop/UI it needs).
    """

    def __init__(self, on_detect: Callable[[], None],
                 threshold: float = DEFAULT_THRESHOLD,
                 logger: Callable[[str], None] = print,
                 notify: Callable[[str], None] | None = None,
                 wake_phrase: str | None = None):
        self._on_detect   = on_detect
        self._threshold   = threshold
        self._logger      = logger
        self._wake_phrase = (wake_phrase or _configured_wake_phrase() or DEFAULT_WAKE_WORD).strip()
        # See PluginRegistry: `logger` is the console and gets everything,
        # `notify` is the activity log and gets only what the user must act on.
        self._notify      = notify or (lambda _msg: None)
        self._queue: queue.Queue = queue.Queue(maxsize=80)
        self._thread: threading.Thread | None = None
        self._running = False
        self._backend = ""      # "openwakeword" or "faster_whisper"
        self._model   = None
        self._ready   = False
        self._reset_pending = False

    def start(self) -> bool:
        """Load the model and spawn the inference thread. Returns True on success.
        Safe to call again — a no-op if already running. Never raises."""
        if self._running:
            return True

        custom_models = _find_custom_oww_models()
        if custom_models:
            try:
                from openwakeword.model import Model
                self._model = Model(
                    wakeword_models=[str(custom_models[0])],
                    inference_framework="onnx" if custom_models[0].suffix == ".onnx" else "tflite",
                )
                self._backend = "openwakeword"
            except Exception as e:
                self._logger(f"Wake word: openwakeword load failed — {e}")
                self._model = None

        if self._model is None and _faster_whisper_installed():
            try:
                from faster_whisper import WhisperModel
                cached = _whisper_tiny_cached()
                if cached is not None:
                    self._model = WhisperModel(str(cached), device="cpu", compute_type="int8", local_files_only=True)
                else:
                    CUSTOM_MODELS_DIR.mkdir(parents=True, exist_ok=True)
                    self._model = WhisperModel(
                        "tiny",
                        device="cpu",
                        compute_type="int8",
                        download_root=str(CUSTOM_MODELS_DIR),
                        local_files_only=True,
                    )
                self._backend = "faster_whisper"
            except Exception as e:
                self._logger(f"Wake word: could not load model — {e}")
                self._notify("Wake word unavailable — use the WAKE NOW button.")
                self._model = None
                return False

        if self._model is None:
            self._logger("Wake word: could not load model — no 'BCAI' wake backend ready.")
            self._notify("Wake word unavailable — use the WAKE NOW button.")
            return False

        self._running = True
        self._ready = True
        self._thread = threading.Thread(target=self._loop, daemon=True, name="WakeWordThread")
        self._thread.start()
        self._logger(f"Wake word: listening for '{self._wake_phrase}'.")
        return True

    def stop(self) -> None:
        self._running = False
        # unblock the thread if it's waiting on the queue
        try:
            self._queue.put_nowait(None)
        except Exception:
            pass
        self._model = None
        self._backend = ""
        self._ready = False

    @property
    def ready(self) -> bool:
        return self._ready

    @property
    def wake_phrase(self) -> str:
        return self._wake_phrase

    def reset(self) -> None:
        """Forget what was heard so far — call it when the assistant goes to sleep.
        Done on the detector's own thread, which is the only one that touches
        the model."""
        self._reset_pending = True

    def _reset_model(self) -> None:
        # The model keeps recent audio features/buffers. Left alone, one wake
        # phrase can fire repeatedly or re-trigger after returning to sleep.
        try:
            if hasattr(self._model, "reset"):
                self._model.reset()
        except Exception:
            pass

    def feed(self, frame_int16) -> None:
        """Called from the mic callback (real-time thread). Must stay cheap and
        never block — the frame is copied and dropped if the queue is backed up."""
        if not self._running:
            return
        try:
            # frame_int16 is a numpy int16 array (possibly 2-D mono) — flatten to 1-D
            data = frame_int16[:, 0].copy() if getattr(frame_int16, "ndim", 1) > 1 else frame_int16.copy()
            self._queue.put_nowait(data)
        except queue.Full:
            pass
        except Exception:
            pass

    def _loop(self) -> None:
        if self._backend == "openwakeword":
            self._loop_openwakeword()
        elif self._backend == "faster_whisper":
            self._loop_whisper()

    def _fire_detect(self) -> None:
        self._drain()
        self._reset_model()
        try:
            self._on_detect()
        except Exception as e:
            self._logger(f"Wake word: on_detect error — {e}")

    def _loop_openwakeword(self) -> None:
        import numpy as np
        while self._running:
            try:
                frame = self._queue.get()
                if frame is None or not self._running:
                    break
                if self._reset_pending:
                    self._reset_pending = False
                    self._reset_model()
                scores = self._model.predict(np.asarray(frame, dtype=np.int16))
                score = 0.0
                if isinstance(scores, dict):
                    for k, v in scores.items():
                        kl = k.lower()
                        if "bcai" in kl or "black_cyber" in kl or "black cyber" in kl:
                            score = max(score, float(v))
                    if score == 0.0 and scores:
                        score = max(float(v) for v in scores.values())
                if score >= self._threshold:
                    self._fire_detect()
            except Exception as e:
                self._logger(f"Wake word: inference error — {e}")

    def _loop_whisper(self) -> None:
        import numpy as np

        pre_roll: deque = deque(maxlen=6)
        speech_chunks: list = []
        speech_samples = 0
        silence_samples = 0
        in_speech = False

        # Derive energy threshold smoothly from configured sensitivity [0,1].
        rms_thresh = max(0.008, min(0.04, 0.015 * (0.5 + self._threshold)))
        min_samples = int(0.25 * SAMPLE_RATE)
        max_samples = int(2.20 * SAMPLE_RATE)
        end_silence = int(0.35 * SAMPLE_RATE)
        hint = f"{self._wake_phrase}, Hey {self._wake_phrase}, Black Cyber AI."

        while self._running:
            try:
                frame = self._queue.get()
                if frame is None or not self._running:
                    break
                if self._reset_pending:
                    self._reset_pending = False
                    self._reset_model()
                    pre_roll.clear()
                    speech_chunks.clear()
                    speech_samples = 0
                    silence_samples = 0
                    in_speech = False
                    continue

                f32 = np.asarray(frame, dtype=np.float32) / 32768.0
                if f32.size == 0:
                    continue
                rms = float(np.sqrt(np.mean(f32 * f32)))

                if rms >= rms_thresh:
                    if not in_speech:
                        in_speech = True
                        speech_chunks = list(pre_roll)
                        speech_samples = sum(c.size for c in speech_chunks)
                        silence_samples = 0
                    speech_chunks.append(f32)
                    speech_samples += f32.size
                    silence_samples = 0
                elif in_speech:
                    speech_chunks.append(f32)
                    speech_samples += f32.size
                    silence_samples += f32.size
                else:
                    pre_roll.append(f32)
                    continue

                if in_speech and (silence_samples >= end_silence or speech_samples >= max_samples):
                    audio = np.concatenate(speech_chunks) if speech_chunks else None
                    pre_roll.clear()
                    speech_chunks.clear()
                    speech_samples = 0
                    silence_samples = 0
                    in_speech = False

                    if audio is None or audio.size < min_samples:
                        continue
                    segments, _ = self._model.transcribe(
                        audio,
                        beam_size=1,
                        best_of=1,
                        vad_filter=False,
                        initial_prompt=hint,
                    )
                    text = " ".join(seg.text for seg in segments).strip()
                    if text and matches_wake_phrase(text, self._wake_phrase):
                        self._fire_detect()
            except Exception as e:
                self._logger(f"Wake word: inference error — {e}")

    def _drain(self) -> None:
        try:
            while True:
                self._queue.get_nowait()
        except Exception:
            pass
