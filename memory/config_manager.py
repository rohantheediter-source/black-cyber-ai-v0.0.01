import base64
import functools
import json
import os
import shutil
import sys
import threading
import time
from pathlib import Path

from core.paths import get_data_dir


def get_base_dir() -> Path:
    return get_data_dir()


BASE_DIR    = get_base_dir()
CONFIG_DIR  = BASE_DIR / "config"
CONFIG_FILE = CONFIG_DIR / "api_keys.json"

_DPAPI_PREFIX = "dpapi:"
_SECRET_KEYS = frozenset({
    "gemini_api_key",
    "openai_api_key",
    "groq_api_key",
    "elevenlabs_api_key",
    "anthropic_api_key",
    "openrouter_api_key",
    "deepseek_api_key",
})


def _is_secret_key(key: str) -> bool:
    low = str(key or "").strip().lower()
    return low in _SECRET_KEYS or low.endswith(("_api_key", "_token", "_secret"))


def _encrypt_secret(value: str) -> str:
    if not value:
        return value
    if value.startswith(_DPAPI_PREFIX):
        return value
    if sys.platform != "win32":
        return value
    from core.telegram.security import _dpapi_protect_win
    ct = _dpapi_protect_win(value.encode("utf-8"))
    return _DPAPI_PREFIX + base64.b64encode(ct).decode("ascii")


def _decrypt_secret(value: str) -> tuple[str | None, bool]:
    """Return (plaintext_or_None, had_error)."""
    if not isinstance(value, str):
        return None, False
    if not value.startswith(_DPAPI_PREFIX):
        return value, False
    if sys.platform != "win32":
        return None, True
    raw_b64 = value[len(_DPAPI_PREFIX):]
    try:
        from core.telegram.security import _dpapi_unprotect_win
        raw = base64.b64decode(raw_b64.encode("ascii"), validate=True)
        pt = _dpapi_unprotect_win(raw).decode("utf-8")
        return pt, False
    except Exception:
        return None, True


def _backup_config_once(tag: str) -> None:
    if not CONFIG_FILE.exists():
        return
    bak = CONFIG_FILE.with_name(f"{CONFIG_FILE.name}.{tag}.{int(time.time())}.bak")
    if not bak.exists():
        try:
            shutil.copy2(CONFIG_FILE, bak)
        except OSError:
            pass


def _decrypt_dict_inplace(data: dict) -> tuple[dict, bool, bool]:
    """Decrypt DPAPI secrets in data. Returns (data, had_corrupt, had_plaintext)."""
    had_corrupt = False
    had_plaintext = False
    for k in list(data.keys()):
        if not _is_secret_key(k):
            continue
        v = data.get(k)
        if not isinstance(v, str) or not v.strip():
            continue
        if v.startswith(_DPAPI_PREFIX):
            pt, err = _decrypt_secret(v)
            if err:
                had_corrupt = True
                data[k] = None
                print(f"[Config] Could not decrypt '{k}' (wrong Windows user or corrupt DPAPI ciphertext).")
            else:
                data[k] = pt
        elif sys.platform == "win32":
            had_plaintext = True
    return data, had_corrupt, had_plaintext

def ensure_config_dir() -> None:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)

def config_exists() -> bool:
    return CONFIG_FILE.exists()


# ── Reading and writing the file ─────────────────────────────────────────────
# Many threads use this file at once: the interface, the conversation loop,
# plugins polling a server, background tasks. Every setter read the file,
# changed one key and rewrote it IN PLACE, which failed two ways:
#
#   * a reader that arrived mid-write saw half a file, parsed nothing, and
#     treated every setting as unset — wake word off, no key, Gemini mode;
#   * a SETTER that arrived mid-write did the same, then wrote its one key into
#     an otherwise empty dict — erasing every other setting for good.
#
# Writes now go to a temporary file that replaces the real one in a single step,
# so a reader sees the old file or the new one and never half of either, and
# setters in this process take turns.
_lock = threading.RLock()


def _locked(fn):
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        with _lock:
            return fn(*args, **kwargs)
    return wrapper


def _write_config(data: dict) -> None:
    ensure_config_dir()
    if CONFIG_FILE.exists():
        try:
            existing = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
            if isinstance(existing, dict) and sys.platform == "win32":
                if any(
                    _is_secret_key(k) and isinstance(v, str) and v.strip() and not v.startswith(_DPAPI_PREFIX)
                    for k, v in existing.items()
                ):
                    _backup_config_once("pre_dpapi")
        except Exception:
            pass

    payload = dict(data)
    for k, v in list(payload.items()):
        if _is_secret_key(k) and isinstance(v, str) and v.strip():
            payload[k] = _encrypt_secret(v.strip())

    tmp = CONFIG_FILE.with_name(CONFIG_FILE.name + ".tmp")
    tmp.write_text(json.dumps(payload, indent=4), encoding="utf-8")
    for attempt in range(20):
        try:
            os.replace(tmp, CONFIG_FILE)
            return
        except PermissionError:
            # Windows: an antivirus scan or a reader can hold the file for a
            # moment. Worth a short wait, never a lost setting.
            if attempt == 19:
                raise
            time.sleep(0.05)


def _read_for_write() -> dict:
    """The current settings, for a setter to change one of them.

    A file that exists but cannot be parsed is set aside as
    api_keys.json.broken-<time> rather than silently replaced by one key — it
    may be a hand edit with a missing comma, and it still holds the user's key."""
    if not CONFIG_FILE.exists():
        return {}
    last = None
    for _ in range(3):
        try:
            raw = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                return {}
            data, had_corrupt, _ = _decrypt_dict_inplace(raw)
            if had_corrupt:
                _backup_config_once("corrupt")
            return data
        except (OSError, ValueError) as e:
            last = e
            time.sleep(0.05)
    backup = CONFIG_FILE.with_name(f"{CONFIG_FILE.name}.broken-{int(time.time())}")
    try:
        os.replace(CONFIG_FILE, backup)
        print(f"[Config] api_keys.json could not be read ({last}) - kept as {backup.name}")
    except Exception:
        pass
    return {}

@_locked
def save_api_keys(gemini_api_key: str) -> None:
    ensure_config_dir()

    data = _read_for_write()

    data["gemini_api_key"] = gemini_api_key.strip()
    if data["gemini_api_key"]:
        data.pop("local_only", None)     # a key given is a choice to use Gemini again
    _write_config(data)

def load_api_keys() -> dict:
    if not CONFIG_FILE.exists():
        return {}
    for attempt in range(3):
        try:
            raw = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                return {}
            data, had_corrupt, had_plaintext = _decrypt_dict_inplace(raw)
            if had_corrupt:
                _backup_config_once("corrupt")
            if had_plaintext and sys.platform == "win32":
                try:
                    with _lock:
                        _write_config(data)
                except Exception as exc:
                    print(f"[Config] Could not upgrade plaintext secret to DPAPI: {exc}")
            return data
        except Exception as e:
            if attempt == 2:
                # Plain text: an emoji here raised UnicodeEncodeError on a
                # Windows console, turning a failed read into a crash.
                print(f"[Config] Failed to load api_keys.json: {e}")
                return {}
            time.sleep(0.05)
    return {}

def get_gemini_key() -> str | None:
    return load_api_keys().get("gemini_api_key")

def is_configured() -> bool:
    key = get_gemini_key()
    return bool(key and len(key) > 15)


DEFAULT_ASSISTANT_NAME = "Black Cyber AI"
DEFAULT_WAKE_WORD = "BCAI"


def get_assistant_name() -> str:
    """Return the configured assistant name, or 'Black Cyber AI' if not set."""
    return load_api_keys().get("assistant_name", DEFAULT_ASSISTANT_NAME) or DEFAULT_ASSISTANT_NAME


def get_user_name() -> str:
    """Return the configured user name for addressing."""
    return load_api_keys().get("user_name", "")


@_locked
def save_assistant_config(assistant_name: str, user_name: str) -> None:
    """Persist assistant name and user name to config."""
    ensure_config_dir()
    data = _read_for_write()
    data["assistant_name"] = assistant_name.strip() or DEFAULT_ASSISTANT_NAME
    data["user_name"] = user_name.strip()
    _write_config(data)


# ── Assistant voice ──────────────────────────────────────────────────────────
# Gemini Live prebuilt voices. Names are proper nouns — identical in every
# language, so this list is safe to show verbatim in any locale.
AVAILABLE_VOICES = ["Charon", "Puck", "Kore", "Fenrir", "Aoede"]
DEFAULT_VOICE    = "Aoede"


def get_voice() -> str:
    """Return the configured Live voice, falling back to the default if unset
    or if the stored value is not a voice we recognise."""
    v = load_api_keys().get("voice_name", DEFAULT_VOICE) or DEFAULT_VOICE
    return v if v in AVAILABLE_VOICES else DEFAULT_VOICE


@_locked
def save_voice(voice_name: str) -> None:
    """Persist the chosen Live voice. Unknown names collapse to the default so a
    bad value can never reach the API and break the session."""
    ensure_config_dir()
    data = _read_for_write()
    v = (voice_name or "").strip()
    data["voice_name"] = v if v in AVAILABLE_VOICES else DEFAULT_VOICE
    _write_config(data)


def get_wake_word() -> str:
    """Return the configured wake word / calling command, or 'BCAI' if not set."""
    val = (load_api_keys().get("wake_word") or DEFAULT_WAKE_WORD).strip()
    return val or DEFAULT_WAKE_WORD


@_locked
def save_wake_word(wake_word: str) -> None:
    """Persist the wake word / calling command to config."""
    ensure_config_dir()
    data = _read_for_write()
    data["wake_word"] = (wake_word or "").strip() or DEFAULT_WAKE_WORD
    _write_config(data)


def get_wake_word_enabled() -> bool:
    """Whether local wake-word gating is on (assistant sleeps until 'BCAI')."""
    return load_api_keys().get("wake_word_enabled", False)


@_locked
def save_wake_word_enabled(enabled: bool) -> None:
    ensure_config_dir()
    data = _read_for_write()
    data["wake_word_enabled"] = bool(enabled)
    _write_config(data)


def get_push_to_talk_enabled() -> bool:
    """Hold-a-key-to-speak. When on, the mic is closed unless the chord is held."""
    return load_api_keys().get("push_to_talk_enabled", False)


def save_push_to_talk_enabled(enabled: bool) -> None:
    _save_flag("push_to_talk_enabled", enabled)


HUD_STYLES = ("face", "core")


def get_hud_style() -> str:
    """Which centrepiece the HUD draws: the animated head, or the reactor core.

    Taste, not capability — both render in the same software painter and cost
    about the same. Defaults to the head because that is what Black Cyber AI shipped
    with; anyone who preferred the older look can switch back in ⚙ and the
    choice survives a restart.
    """
    v = str(load_api_keys().get("hud_style", "face")).strip().lower()
    return v if v in HUD_STYLES else "face"


def save_hud_style(style: str) -> None:
    s = str(style or "").strip().lower()
    _save_flag("hud_style", s if s in HUD_STYLES else "face")


def get_ui_scale() -> float:
    """How much larger than designed the whole interface is drawn, or 0 for
    'work it out from the screen'.

    Read once, before the window exists — Qt only takes a scale factor at
    start-up, so a change here applies on the next launch."""
    try:
        v = float(load_api_keys().get("ui_scale", 0) or 0)
    except (TypeError, ValueError):
        return 0.0
    return min(v, 3.0) if v >= 0.5 else 0.0


def save_ui_scale(scale: float) -> None:
    _save_flag("ui_scale", float(scale or 0))


# ── Live-session tuning ──────────────────────────────────────────────────────
# Everything here is optional and has a working default, so an untouched
# config behaves exactly like a configured one. Each value is also a way out:
# if a future model dislikes one of these, set it back and nothing else changes.

def get_thinking_enabled() -> bool:
    """Whether the Live model may spend tokens thinking before it answers.

    Off by default. A voice assistant is judged on how fast it starts talking,
    and the reasoning that actually needs deliberation in this app is delegated
    to the planning tools, which run on a separate non-Live model.
    """
    return bool(load_api_keys().get("thinking_enabled", False))


def save_thinking_enabled(enabled: bool) -> None:
    _save_flag("thinking_enabled", enabled)


def get_turn_tuning() -> dict:
    """How eagerly the server decides you have stopped speaking.

    OFF by default, and that default was earned. Cutting turns shorter looks
    like a free speed win and is not: proactive audio has to judge whether an
    utterance was even addressed to the assistant, and a turn clipped early
    gives it less to judge, so it stays quiet — and the reply to your first
    sentence only arrives once your second one has given it enough context.
    That reads as the assistant being a turn behind, which is far worse than
    the fraction of a second the tuning saves.

    Turn it on with "turn_tuning": {"enabled": true} if your own microphone and
    speaking pace suit it. `silence_ms` is the one that is felt: the pause the
    server sits through before accepting your turn is over.
    """
    cfg = load_api_keys().get("turn_tuning")
    cfg = cfg if isinstance(cfg, dict) else {}

    def _int(key, default, lo, hi):
        try:
            return max(lo, min(hi, int(cfg.get(key, default))))
        except (TypeError, ValueError):
            return default

    return {
        "enabled":    bool(cfg.get("enabled", False)),
        "silence_ms": _int("silence_ms", 550, 200, 3000),
        "prefix_ms":  _int("prefix_ms", 150, 0, 1000),
        # "high" = quicker to decide speech has ended.
        "end_sensitivity":   str(cfg.get("end_sensitivity", "high")).lower(),
        "start_sensitivity": str(cfg.get("start_sensitivity", "default")).lower(),
    }


@_locked
def save_turn_tuning(values: dict) -> None:
    ensure_config_dir()
    data = _read_for_write()
    cur = data.get("turn_tuning")
    cur = dict(cur) if isinstance(cur, dict) else {}
    cur.update(values or {})
    data["turn_tuning"] = cur
    _write_config(data)


def get_proactive_audio_enabled() -> bool:
    """Whether the model gets to decide an utterance was not aimed at it and
    stay quiet.

    On by default — it is what stops the assistant answering the room. But it
    is also the first thing to switch off if replies ever seem to arrive a turn
    late: what looks like lag is usually the model having judged your previous
    sentence as not addressed to it, and only changing its mind once the next
    one arrives.
    """
    return bool(load_api_keys().get("proactive_audio", True))


def save_proactive_audio_enabled(enabled: bool) -> None:
    _save_flag("proactive_audio", enabled)


MEDIA_RESOLUTIONS = ("default", "low", "medium", "high")


def get_media_resolution() -> str:
    """How finely the model tokenises the screenshots and camera frames it is
    sent. 'medium' keeps on-screen text readable at a fraction of the tokens a
    full-resolution frame costs; 'low' is cheaper still but starts losing small
    text, which is most of what screen captures are for."""
    v = str(load_api_keys().get("media_resolution", "medium")).strip().lower()
    return v if v in MEDIA_RESOLUTIONS else "medium"


def save_media_resolution(value: str) -> None:
    v = str(value or "").strip().lower()
    _save_flag("media_resolution", v if v in MEDIA_RESOLUTIONS else "medium")


@_locked
def _save_flag(key: str, value) -> None:
    """Read-modify-write one key without disturbing the rest of the config."""
    ensure_config_dir()
    data = _read_for_write()
    data[key] = bool(value) if isinstance(value, bool) else value
    _write_config(data)


def get_brief_enabled() -> bool:
    return load_api_keys().get("morning_brief_enabled", True)


@_locked
def save_brief_enabled(enabled: bool) -> None:
    ensure_config_dir()
    data = _read_for_write()
    data["morning_brief_enabled"] = enabled
    _write_config(data)


# ── Audio devices ────────────────────────────────────────────────────────────
# Stored as device NAMES, not sounddevice indices. Indices shift every time a
# USB device is plugged in or removed, so a saved index silently starts pointing
# at a different microphone. The empty string means "system default", which is
# both the factory setting and what an unresolvable saved device falls back to —
# so unplugging a headset degrades to the built-in speakers instead of crashing.

@_locked
def _patch_config(**fields) -> None:
    """Read-modify-write one or more keys in api_keys.json.

    Every setter in this file open-coded this. Collapsing it here means a new
    setting is one line, and there is one place where a corrupt config file is
    handled instead of nine."""
    ensure_config_dir()
    data = _read_for_write()
    data.update(fields)
    _write_config(data)


def update_config(**fields) -> None:
    """Set one or more top-level settings, leaving every other one as it is.
    For code outside this file that used to rewrite api_keys.json itself."""
    _patch_config(**fields)


def get_input_device() -> str:
    """Microphone device name, or '' for the system default."""
    return (load_api_keys().get("input_device", "") or "").strip()


def save_input_device(name: str) -> None:
    _patch_config(input_device=(name or "").strip())


def get_output_device() -> str:
    """Speaker device name, or '' for the system default."""
    return (load_api_keys().get("output_device", "") or "").strip()


def save_output_device(name: str) -> None:
    _patch_config(output_device=(name or "").strip())


def get_plugin_enabled(plugin_name: str) -> bool:
    """Plugins are enabled by default the moment they're discovered (opt-out model)."""
    return load_api_keys().get("plugins_enabled", {}).get(plugin_name, True)


# ── Per-plugin settings ("tokens" / connection details) ───────────────────────
# Generic store so a plugin can declare its own config fields (PLUGIN_SETTINGS)
# and the settings UI renders + persists them WITHOUT any core edit — keeping the
# drop-in model intact. Values live under plugin_config[<namespace>][<key>].
# A namespace defaults to the plugin name, but a suite of plugins (e.g. the
# several printer plugins) can share ONE namespace.
def get_plugin_config(namespace: str) -> dict:
    """All stored values for a namespace (empty dict if none set yet)."""
    cfg = load_api_keys().get("plugin_config")
    val = cfg.get(namespace) if isinstance(cfg, dict) else None
    return dict(val) if isinstance(val, dict) else {}


def get_plugin_setting(namespace: str, key: str, default=None):
    """A single value from a namespace, or `default` if unset."""
    return get_plugin_config(namespace).get(key, default)


@_locked
def save_plugin_config(namespace: str, values: dict) -> None:
    """Merge `values` into a namespace's stored config (read-modify-write, like
    every other helper here). Only the provided keys are touched."""
    ensure_config_dir()
    data = _read_for_write()
    pc = data.get("plugin_config")
    if not isinstance(pc, dict):
        pc = {}
    cur = pc.get(namespace)
    if not isinstance(cur, dict):
        cur = {}
    cur.update(values)
    pc[namespace] = cur
    data["plugin_config"] = pc
    _write_config(data)


@_locked
def save_plugin_enabled(plugin_name: str, enabled: bool) -> None:
    ensure_config_dir()
    data = _read_for_write()
    plugins_cfg = data.get("plugins_enabled")
    if not isinstance(plugins_cfg, dict):
        plugins_cfg = {}
    plugins_cfg[plugin_name] = enabled
    data["plugins_enabled"] = plugins_cfg
    _write_config(data)

# ── Providers: local STT/LLM/TTS and non-Gemini APIs ─────────────────────────
# Stored here rather than in a file of their own, for the same reason plugin
# settings are: one config to back up, one already in .gitignore, one place a
# user knows to look.
#
# The important property is what happens when nobody has configured anything.
# `get_provider_mode()` returns "gemini" on a config that has never heard of
# providers, and every caller checks that BEFORE importing the providers
# package — so an ordinary install never executes a line of it. This is the
# whole basis of the claim that the folder costs nothing when unused.
PROVIDER_MODE_GEMINI = "gemini"      # the conversation runs on the Live API
PROVIDER_MODE_PIPELINE = "pipeline"  # STT -> LLM -> TTS, assembled from providers


def _upgrade_ids(block: dict) -> dict:
    """Give every catalog service its own id and its own stored settings.

    One provider serves Ollama, OpenAI, MiniMax and a dozen more, and they used
    to share ONE block of settings under "openai_compat" — so the fallback and
    ② THINKING could not be two different services, picking one overwrote the
    other's address, and an API key typed for MiniMax was sent to OpenAI after
    a switch. Each service is now "<provider>@<entry>", e.g.
    "openai_compat@minimax", with settings of its own.

    An older config is converted as it is read, not by a migration step: the
    shared block moves to the service its "catalog" key names (its key belonged
    to that service and nothing else), and every reference to it follows.
    Writing the providers block back persists it; until then nothing on disk
    changes."""
    creds = block.get("creds")
    if not isinstance(creds, dict):
        return block
    creds = dict(creds)
    moved: dict = {}
    for pid, cfg in list(creds.items()):
        if "@" in pid or not isinstance(cfg, dict):
            continue
        eid = str(cfg.get("catalog") or "").strip()
        if not eid:
            continue
        new = f"{pid}@{eid}"
        creds.setdefault(new, dict(cfg))
        del creds[pid]
        moved[pid] = new
    if not moved:
        return block
    block = dict(block)
    block["creds"] = creds
    pipe = block.get("pipeline")
    if isinstance(pipe, dict):
        block["pipeline"] = {k: moved.get(v, v) for k, v in pipe.items()}
    for key in ("sidecar", "coding"):
        if block.get(key) in moved:
            block[key] = moved[block[key]]
    return block


def get_providers() -> dict:
    """The whole providers block, or an empty dict."""
    val = load_api_keys().get("providers")
    return _upgrade_ids(dict(val)) if isinstance(val, dict) else {}


def get_provider_mode() -> str:
    """Which engine holds the conversation. Defaults to Gemini Live."""
    mode = str(get_providers().get("mode", "") or "").strip().lower()
    return mode if mode in (PROVIDER_MODE_GEMINI, PROVIDER_MODE_PIPELINE) \
        else PROVIDER_MODE_GEMINI


def get_provider_config(provider_id: str) -> dict:
    """Stored settings for one provider — address, model, key, limits."""
    creds = get_providers().get("creds")
    val = creds.get(provider_id) if isinstance(creds, dict) else None
    return dict(val) if isinstance(val, dict) else {}


def get_pipeline() -> dict:
    """Which provider fills each slot of the pipeline engine."""
    val = get_providers().get("pipeline")
    return dict(val) if isinstance(val, dict) else {}


def get_sidecar_provider() -> str:
    """The provider id used for one-shot calls when Gemini cannot answer them,
    or '' for none.

    Separate from the conversation on purpose: these are different jobs with
    different failure modes. Gemini's Live quota and its text quota are separate
    pools, and on the free tier it is the text pool that runs out first — which
    kills document reading, screen reasoning and code generation while the
    conversation carries on. Being able to point only those at another model,
    without changing the voice at all, is the cheapest useful thing this whole
    folder does.
    """
    return str(get_providers().get("sidecar", "") or "").strip()


@_locked
def _patch_providers(**fields) -> None:
    p = get_providers()
    p.update(fields)
    _patch_config(providers=p)


def save_provider_mode(mode: str) -> None:
    mode = (mode or "").strip().lower()
    _patch_providers(mode=mode if mode in (PROVIDER_MODE_GEMINI,
                                           PROVIDER_MODE_PIPELINE)
                     else PROVIDER_MODE_GEMINI)


@_locked
def save_provider_config(provider_id: str, values: dict) -> None:
    """Merge settings for one provider. Only the given keys are touched, so the
    panel can save one field without reading and rewriting the rest."""
    p = get_providers()
    creds = p.get("creds")
    if not isinstance(creds, dict):
        creds = {}
    cur = creds.get(provider_id)
    cur = dict(cur) if isinstance(cur, dict) else {}
    cur.update(values or {})
    creds[provider_id] = cur
    p["creds"] = creds
    _patch_config(providers=p)


@_locked
def save_pipeline(stt: str = None, llm: str = None, tts: str = None) -> None:
    """Set one or more pipeline slots. `None` leaves a slot alone; '' clears it."""
    p = get_providers()
    pipe = p.get("pipeline")
    pipe = dict(pipe) if isinstance(pipe, dict) else {}
    for slot, value in (("stt", stt), ("llm", llm), ("tts", tts)):
        if value is not None:
            pipe[slot] = str(value).strip()
    p["pipeline"] = pipe
    _patch_config(providers=p)


def save_sidecar_provider(provider_id: str) -> None:
    _patch_providers(sidecar=(provider_id or "").strip())


def get_coding_provider() -> str:
    """The service dev_agent writes code with, or '' to use whatever answers
    background requests.

    Its own setting because coding is the one background job where the model
    matters most and the request is longest — somebody may well want a strong
    coding model there and something cheap and fast for reading the screen."""
    return str(get_providers().get("coding", "") or "").strip()


def save_coding_provider(provider_id: str) -> None:
    _patch_providers(coding=(provider_id or "").strip())


def get_sidecar_first() -> bool:
    """Whether the side-call provider is tried BEFORE Gemini rather than after.

    Off by default: measured in core/gemini.py, the Gemini rungs answer a short
    request in well under a second, and a local model on ordinary hardware does
    not. On means something specific — 'I would rather this stayed on my
    machine, and I accept it being slower' — so it is a choice someone makes,
    never a default they inherit.
    """
    return bool(get_providers().get("sidecar_first", False))


def save_sidecar_first(enabled: bool) -> None:
    _patch_providers(sidecar_first=bool(enabled))


@_locked
def save_providers(mode: str = None, pipeline: dict = None, creds: dict = None,
                   sidecar: str = None, sidecar_first: bool = None,
                   coding: str = None) -> None:
    """Write the whole providers block in ONE file write.

    The settings panel used to call five setters in a row — one per provider's
    credentials, then the mode, then the pipeline, then the two side-call
    keys — and every one of them was a separate read-modify-write of
    api_keys.json. Five reads and five writes of the same file, in sequence,
    while the panel's own APPLY was already triggering a reconnect that makes
    main.py write to it too. Any interleaving loses whichever key was written
    first, and the one people noticed was the mode: set MY OWN SETUP, save,
    reopen, and it says Gemini again.

    `None` leaves a section alone; `creds` is merged per provider so a panel
    that only edited one does not have to send the others.
    """
    ensure_config_dir()
    data = _read_for_write()

    block = data.get("providers")
    block = _upgrade_ids(dict(block)) if isinstance(block, dict) else {}

    if mode is not None:
        m = str(mode).strip().lower()
        block["mode"] = m if m in (PROVIDER_MODE_GEMINI,
                                   PROVIDER_MODE_PIPELINE) else PROVIDER_MODE_GEMINI
    if pipeline is not None:
        current = block.get("pipeline")
        current = dict(current) if isinstance(current, dict) else {}
        current.update({k: str(v or "").strip() for k, v in pipeline.items()})
        block["pipeline"] = current
    if creds is not None:
        store = block.get("creds")
        store = dict(store) if isinstance(store, dict) else {}
        for pid, values in (creds or {}).items():
            one = store.get(pid)
            one = dict(one) if isinstance(one, dict) else {}
            one.update(values or {})
            store[pid] = one
        block["creds"] = store
    if sidecar is not None:
        block["sidecar"] = str(sidecar or "").strip()
    if sidecar_first is not None:
        block["sidecar_first"] = bool(sidecar_first)
    if coding is not None:
        block["coding"] = str(coding or "").strip()

    data["providers"] = block
    _write_config(data)


# ── Real-time WhatsApp Call Assistance ───────────────────────────────────────
WHATSAPP_CALL_MODES = ("copilot", "auto_responder", "screen_caller")


def get_whatsapp_call_config() -> dict:
    """Return sanitized WhatsApp real-time call assistance settings."""
    raw = load_api_keys().get("whatsapp_call")
    cfg = dict(raw) if isinstance(raw, dict) else {}
    mode = str(cfg.get("mode") or "copilot").strip().lower()
    if mode not in WHATSAPP_CALL_MODES:
        mode = "copilot"
    return {
        "enabled": bool(cfg.get("enabled", True)),
        "auto_answer": bool(cfg.get("auto_answer", False)),
        "mode": mode,
        "loopback_device": str(cfg.get("loopback_device") or "").strip()[:160],
        "call_output_device": str(cfg.get("call_output_device") or "").strip()[:160],
        "capture_mic_during_call": bool(cfg.get("capture_mic_during_call", True)),
        "persona": str(cfg.get("persona") or "").strip()[:400],
    }


@_locked
def save_whatsapp_call_config(**fields) -> dict:
    """Persist WhatsApp call assistance settings cleanly using atomic write."""
    ensure_config_dir()
    data = _read_for_write()
    cur = get_whatsapp_call_config()

    if "enabled" in fields and fields["enabled"] is not None:
        cur["enabled"] = bool(fields["enabled"])
    if "auto_answer" in fields and fields["auto_answer"] is not None:
        cur["auto_answer"] = bool(fields["auto_answer"])
    if "mode" in fields and fields["mode"] is not None:
        mode = str(fields["mode"]).strip().lower()
        if mode in WHATSAPP_CALL_MODES:
            cur["mode"] = mode
    if "loopback_device" in fields and fields["loopback_device"] is not None:
        cur["loopback_device"] = str(fields["loopback_device"]).strip()[:160]
    if "call_output_device" in fields and fields["call_output_device"] is not None:
        cur["call_output_device"] = str(fields["call_output_device"]).strip()[:160]
    if "capture_mic_during_call" in fields and fields["capture_mic_during_call"] is not None:
        cur["capture_mic_during_call"] = bool(fields["capture_mic_during_call"])
    if "persona" in fields and fields["persona"] is not None:
        cur["persona"] = str(fields["persona"]).strip()[:400]

    data["whatsapp_call"] = cur
    _write_config(data)
    return cur


# ── Independent 24/7 Telegram Intelligence Monitor (non-secret preferences) ───
# Secrets (api_id, api_hash, phone, session_string, IPC token) are stored
# separately via Windows DPAPI in core/telegram/security.py — never here.

def get_telegram_monitor_config() -> dict:
    """Return non-secret Telegram monitor preferences (never hardcodes TXT paths)."""
    raw = load_api_keys().get("telegram_monitor")
    cfg = dict(raw) if isinstance(raw, dict) else {}
    return {
        "enabled": bool(cfg.get("enabled", True)),
        "auto_start": bool(cfg.get("auto_start", True)),
        "txt_folder": str(cfg.get("txt_folder") or "").strip(),
        "txt_filename": str(cfg.get("txt_filename") or "").strip(),
        "github_txt_folder": str(cfg.get("github_txt_folder") or "").strip(),
        "github_txt_filename": str(cfg.get("github_txt_filename") or "").strip(),
        "gdrive_txt_folder": str(cfg.get("gdrive_txt_folder") or "").strip(),
        "gdrive_txt_filename": str(cfg.get("gdrive_txt_filename") or "").strip(),
    }


@_locked
def save_telegram_monitor_config(**fields) -> dict:
    """Persist non-secret Telegram monitor settings atomically."""
    ensure_config_dir()
    data = _read_for_write()
    cur = get_telegram_monitor_config()

    if "enabled" in fields and fields["enabled"] is not None:
        cur["enabled"] = bool(fields["enabled"])
    if "auto_start" in fields and fields["auto_start"] is not None:
        cur["auto_start"] = bool(fields["auto_start"])
    if "txt_folder" in fields and fields["txt_folder"] is not None:
        cur["txt_folder"] = str(fields["txt_folder"]).strip()
    if "txt_filename" in fields and fields["txt_filename"] is not None:
        cur["txt_filename"] = str(fields["txt_filename"]).strip()
    if "github_txt_folder" in fields and fields["github_txt_folder"] is not None:
        cur["github_txt_folder"] = str(fields["github_txt_folder"]).strip()
    if "github_txt_filename" in fields and fields["github_txt_filename"] is not None:
        cur["github_txt_filename"] = str(fields["github_txt_filename"]).strip()
    if "gdrive_txt_folder" in fields and fields["gdrive_txt_folder"] is not None:
        cur["gdrive_txt_folder"] = str(fields["gdrive_txt_folder"]).strip()
    if "gdrive_txt_filename" in fields and fields["gdrive_txt_filename"] is not None:
        cur["gdrive_txt_filename"] = str(fields["gdrive_txt_filename"]).strip()

    data["telegram_monitor"] = cur
    _write_config(data)
    return cur


