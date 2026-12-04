"""dashboard/web_bridge.py — Safe Phase 2 REST & telemetry bridge for Black Cyber AI Web GUI.

All endpoints preserve DashboardServer's Bearer token authentication (`_auth`),
reuse existing config/memory/task/routine/plugin/system_monitor modules cleanly,
and never expose raw API keys, passwords, or auth tokens.
"""
from __future__ import annotations

import asyncio
import json
import re
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

import psutil
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

_HEX_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")
_SAFE_KEY_RE = re.compile(r"^[a-zA-Z0-9_\-\s]{1,64}$")
_SECRET_FIELD_MARKERS = ("key", "token", "secret", "password", "pass", "auth", "cred")

_last_net = {"t": 0.0, "rx": 0, "tx": 0}


def _redact_dict(obj: Any) -> Any:
    if callable(obj):
        return None
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if callable(v):
                if str(k).lower() == "action":
                    out[k] = {"label": "Run"}
                continue
            kl = str(k).lower()
            if any(m in kl for m in _SECRET_FIELD_MARKERS) and isinstance(v, str):
                out[k] = "***CONFIGURED***" if v.strip() else ""
            else:
                out[k] = _redact_dict(v)
        return out
    if isinstance(obj, (list, tuple)):
        return [_redact_dict(item) for item in obj]
    return obj


def _net_rates_mbps() -> tuple[float, float]:
    now = time.monotonic()
    counters = psutil.net_io_counters()
    prev_t = _last_net["t"]
    if prev_t <= 0 or now <= prev_t:
        _last_net.update({"t": now, "rx": counters.bytes_recv, "tx": counters.bytes_sent})
        return 0.0, 0.0
    dt = max(0.1, now - prev_t)
    down_mbps = round(((counters.bytes_recv - _last_net["rx"]) * 8.0) / (dt * 1_000_000.0), 2)
    up_mbps = round(((counters.bytes_sent - _last_net["tx"]) * 8.0) / (dt * 1_000_000.0), 2)
    _last_net.update({"t": now, "rx": counters.bytes_recv, "tx": counters.bytes_sent})
    return max(0.0, down_mbps), max(0.0, up_mbps)


def _disk_percent() -> float:
    try:
        root = Path(__file__).resolve().anchor or "/"
        return round(float(psutil.disk_usage(root).percent), 1)
    except Exception:
        return 0.0


def build_safe_config_snapshot(backend: Any = None) -> dict:
    from core import audio_devices, gemini
    from memory import config_manager as cm

    raw = cm.load_api_keys()
    provider_mode = cm.get_provider_mode()
    live_model = getattr(backend, "_active_live_model", None) or gemini.LIVE_MODELS[0]
    in_dev = cm.get_input_device()
    out_dev = cm.get_output_device()

    try:
        in_list = audio_devices.list_inputs()
    except Exception:
        in_list = []
    try:
        out_list = audio_devices.list_outputs()
    except Exception:
        out_list = []

    def _read_vol_com() -> int | None:
        co_inited = False
        try:
            import sys
            if sys.platform == "win32":
                import comtypes
                comtypes.CoInitialize()
                co_inited = True
        except Exception:
            pass
        try:
            return audio_devices.get_output_volume(out_dev)
        except Exception:
            return None
        finally:
            if co_inited:
                try:
                    import comtypes
                    comtypes.CoUninitialize()
                except Exception:
                    pass

    out_vol = _read_vol_com()
    try:
        from core.wake_word import is_ready as wake_is_ready
        wake_ready = bool(wake_is_ready())
    except Exception:
        wake_ready = False

    return {
        "assistant_name": cm.get_assistant_name(),
        "user_name": cm.get_user_name(),
        "voice_name": cm.get_voice(),
        "available_voices": list(cm.AVAILABLE_VOICES),
        "default_voice": cm.DEFAULT_VOICE,
        "provider_mode": provider_mode,
        "live_model": live_model,
        "live_models": list(gemini.LIVE_MODELS),
        "gemini_configured": cm.is_configured(),
        "input_device": in_dev,
        "output_device": out_dev,
        "available_input_devices": in_list,
        "available_output_devices": out_list,
        "input_device_active": audio_devices.resolve(in_dev, "input") is not None if in_dev else True,
        "output_device_active": audio_devices.resolve(out_dev, "output") is not None if out_dev else True,
        "output_volume": out_vol,
        "ui_color": str(raw.get("ui_color") or "#00d2ff"),
        "hud_style": cm.get_hud_style(),
        "wake_word": cm.get_wake_word(),
        "wake_word_enabled": cm.get_wake_word_enabled(),
        "wake_ready": wake_ready,
        "wake_awake": bool(getattr(backend, "_awake", True)),
        "push_to_talk_enabled": cm.get_push_to_talk_enabled(),
        "brief_enabled": cm.get_brief_enabled(),
        "thinking_enabled": cm.get_thinking_enabled(),
        "proactive_audio": cm.get_proactive_audio_enabled(),
        "media_resolution": cm.get_media_resolution(),
        "turn_tuning": cm.get_turn_tuning(),
        "providers": _redact_dict(cm.get_providers()),
        "whatsapp_call": cm.get_whatsapp_call_config(),
        "telegram_monitor": cm.get_telegram_monitor_config(),
        "sample_rate_in": 16000,
        "sample_rate_out": 24000,
    }


def build_telemetry_snapshot(backend: Any = None) -> dict:
    from actions.system_monitor import get_system_status
    from core import gemini
    from memory import config_manager as cm

    sys_stat = get_system_status()
    down_mbps, up_mbps = _net_rates_mbps()
    disk_pct = _disk_percent()

    live_connected = bool(backend is not None and getattr(backend, "session", None) is not None)
    hud_state = getattr(backend, "_last_hud_state", "IDLE") if backend is not None else "IDLE"
    muted = bool(getattr(getattr(backend, "ui", None), "muted", False))
    awake = bool(getattr(backend, "_awake", True)) if backend is not None else True

    return {
        "cpu_percent": sys_stat.get("cpu_percent", 0.0),
        "memory_percent": sys_stat.get("ram_percent", 0.0),
        "memory_used_gb": sys_stat.get("ram_used_gb", 0.0),
        "memory_total_gb": sys_stat.get("ram_total_gb", 0.0),
        "disk_percent": disk_pct,
        "gpu_percent": sys_stat.get("gpu_percent"),  # None if unavailable (never fabricated)
        "cpu_temp_c": sys_stat.get("cpu_temp_c"),
        "network_down_mbps": down_mbps,
        "network_up_mbps": up_mbps,
        "uptime": sys_stat.get("uptime", ""),
        "process_count": sys_stat.get("process_count", 0),
        "backend_attached": backend is not None,
        "live_connected": live_connected,
        "hud_state": hud_state,
        "muted": muted,
        "awake": awake,
        "voice_name": cm.get_voice(),
        "provider_mode": cm.get_provider_mode(),
        "live_model": getattr(backend, "_active_live_model", None) or gemini.LIVE_MODELS[0],
        "live_screen": _safe_live_screen_brief(),
        "timestamp": datetime.now().isoformat(),
    }


def _safe_live_screen_brief() -> dict:
    try:
        from core import live_screen
        snap = live_screen.get_manager().snapshot()
        return {
            "sharing_active": snap["sharing_active"],
            "vision_status": snap["vision_status"],
            "control_status": snap["control_status"],
            "permission_status": snap["permission_status"],
            "active_app": snap["active_app"],
            "active_window_title": snap["active_window_title"],
            "source": snap["source"],
            "current_task": snap.get("current_task", ""),
            "task_status": snap.get("task_status", "IDLE"),
            "task_progress": snap.get("task_progress", 0),
        }
    except Exception:
        return {"sharing_active": False, "vision_status": "OFF", "control_status": "IDLE"}


def _load_routines_list(backend: Any = None) -> list[dict]:
    from core.routines import desktop as r_desktop

    eng = r_desktop.engine()
    if eng is not None:
        return eng.list()
    p = r_desktop.routines_path()
    if not p.exists():
        return []
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return list(data.get("routines") or [])
    except Exception:
        return []


def _load_tasks_list() -> list[dict]:
    from core.tasks import desktop as t_desktop

    eng = t_desktop.engine()
    if eng is not None:
        return eng.list(limit=30)
    from core.tasks.store import TaskStore

    store = TaskStore(t_desktop.tasks_dir())
    return list(reversed(store.all()))[:30]


def register_routes(app: FastAPI, server: Any, auth_fn: Callable[[Request], bool]) -> None:
    """Register Phase 2 REST endpoints on the existing DashboardServer FastAPI app."""

    @app.get("/api/health")
    async def health():
        return JSONResponse({
            "status": "ok",
            "service": "bcai-backend",
            "version": "1.0.0",
            "backend_attached": getattr(server, "_backend", None) is not None,
        })

    @app.get("/api/config")
    async def get_config(req: Request):
        if not auth_fn(req):
            return JSONResponse({"error": "Unauthorized"}, status_code=401)
        backend = getattr(server, "_backend", None)
        data = await asyncio.to_thread(build_safe_config_snapshot, backend)
        return JSONResponse({"ok": True, "config": data})

    @app.put("/api/config")
    async def put_config(req: Request):
        if not auth_fn(req):
            return JSONResponse({"error": "Unauthorized"}, status_code=401)
        try:
            body = await req.json()
        except Exception:
            return JSONResponse({"error": "Invalid JSON body"}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"error": "Body must be JSON object"}, status_code=400)

        from memory import config_manager as cm

        backend = getattr(server, "_backend", None)
        voice_changed = False
        audio_changed = False

        # Never accept secrets over HTTP config update
        if "voice_name" in body:
            requested_voice = str(body["voice_name"] or "").strip()
            if requested_voice not in cm.AVAILABLE_VOICES:
                return JSONResponse(
                    {
                        "error": f"Unsupported voice '{requested_voice}'. Allowed: {cm.AVAILABLE_VOICES}"
                    },
                    status_code=400,
                )
            if requested_voice != cm.get_voice():
                cm.save_voice(requested_voice)
                voice_changed = True

        if "assistant_name" in body or "user_name" in body:
            aname = str(body.get("assistant_name", cm.get_assistant_name()))[:60]
            uname = str(body.get("user_name", cm.get_user_name()))[:60]
            cm.save_assistant_config(aname, uname)

        if "input_device" in body:
            val = str(body["input_device"] or "").strip()[:160]
            if val != cm.get_input_device():
                cm.save_input_device(val)
                audio_changed = True

        if "output_device" in body:
            val = str(body["output_device"] or "").strip()[:160]
            if val != cm.get_output_device():
                cm.save_output_device(val)
                audio_changed = True

        if "wake_word" in body:
            cm.save_wake_word(str(body["wake_word"] or "BCAI")[:40])

        if "wake_word_enabled" in body:
            want_wake = bool(body["wake_word_enabled"])
            if backend is not None and hasattr(backend, "_ui_wake_toggle"):
                try:
                    backend._ui_wake_toggle(want_wake)
                except Exception:
                    cm.save_wake_word_enabled(want_wake)
            else:
                cm.save_wake_word_enabled(want_wake)

        if "brief_enabled" in body:
            cm.save_brief_enabled(bool(body["brief_enabled"]))

        if "push_to_talk_enabled" in body:
            cm.save_push_to_talk_enabled(bool(body["push_to_talk_enabled"]))
            if backend is not None and hasattr(backend, "set_push_to_talk"):
                try:
                    backend.set_push_to_talk(bool(body["push_to_talk_enabled"]))
                except Exception:
                    pass

        if "thinking_enabled" in body:
            cm.save_thinking_enabled(bool(body["thinking_enabled"]))

        if "proactive_audio" in body:
            cm.save_proactive_audio_enabled(bool(body["proactive_audio"]))

        if "media_resolution" in body:
            cm.save_media_resolution(str(body["media_resolution"] or "medium"))

        if "hud_style" in body:
            style = str(body["hud_style"] or "core")
            cm.save_hud_style(style)
            win = getattr(getattr(backend, "ui", None), "_win", None)
            if win is not None and hasattr(win, "set_hud_style"):
                try:
                    win.set_hud_style(style)
                except Exception:
                    pass

        if "whatsapp_call" in body and isinstance(body["whatsapp_call"], dict):
            wc_patch = body["whatsapp_call"]
            cm.save_whatsapp_call_config(**{
                k: wc_patch[k]
                for k in (
                    "enabled",
                    "auto_answer",
                    "mode",
                    "loopback_device",
                    "call_output_device",
                    "capture_mic_during_call",
                    "persona",
                )
                if k in wc_patch
            })
            wc_inst = getattr(backend, "_whatsapp_call", None)
            if wc_inst is not None:
                try:
                    wc_inst.reload_config()
                except Exception:
                    pass

        if "ui_color" in body:
            color = str(body["ui_color"] or "").strip()
            if _HEX_COLOR_RE.fullmatch(color):
                cm.update_config(ui_color=color)
                win = getattr(getattr(backend, "ui", None), "_win", None)
                if win is not None and hasattr(win, "set_accent_color"):
                    try:
                        win.set_accent_color(color)
                    except Exception:
                        pass

        if backend is not None:
            if voice_changed and hasattr(backend, "_on_voice_change"):
                backend._on_voice_change()
            elif audio_changed and hasattr(backend, "_on_audio_device_change"):
                backend._on_audio_device_change()

        updated = await asyncio.to_thread(build_safe_config_snapshot, backend)
        await server.broadcast({"type": "config_updated", "config": updated})
        return JSONResponse({"ok": True, "config": updated})

    @app.get("/api/telemetry")
    async def get_telemetry(req: Request):
        if not auth_fn(req):
            return JSONResponse({"error": "Unauthorized"}, status_code=401)
        backend = getattr(server, "_backend", None)
        snap = await asyncio.to_thread(build_telemetry_snapshot, backend)
        return JSONResponse({"ok": True, "telemetry": snap})

    @app.post("/api/voice/action")
    async def voice_action(req: Request):
        if not auth_fn(req):
            return JSONResponse({"error": "Unauthorized"}, status_code=401)
        try:
            body = await req.json()
        except Exception:
            return JSONResponse({"error": "Invalid JSON"}, status_code=400)

        action = str(body.get("action") or "").strip().lower()
        backend = getattr(server, "_backend", None)
        if backend is None:
            return JSONResponse({"error": "Live voice engine not attached"}, status_code=503)

        if action == "interrupt":
            backend.interrupt(from_voice=False)
            return JSONResponse({"ok": True, "action": "interrupt"})
        if action == "wake":
            if hasattr(backend, "wake"):
                backend.wake(reason="web")
            return JSONResponse({"ok": True, "action": "wake"})
        if action == "sleep":
            if hasattr(backend, "sleep"):
                backend.sleep(reason="web")
            return JSONResponse({"ok": True, "action": "sleep"})
        if action == "mute":
            muted = bool(body.get("muted", True))
            backend.ui.muted = muted
            backend.ui.set_state("IDLE" if muted else "LISTENING")
            return JSONResponse({"ok": True, "muted": muted})
        if action == "reconnect":
            backend.request_reconnect(keep_context=bool(body.get("keep_context", True)), reason="web request")
            return JSONResponse({"ok": True, "action": "reconnect"})
        if action == "ptt_hold":
            held = bool(body.get("held", False))
            if hasattr(backend, "_on_ptt"):
                backend._on_ptt(held)
            return JSONResponse({"ok": True, "held": held})

        return JSONResponse({"error": f"Unknown voice action: {action}"}, status_code=400)

    @app.post("/api/chat")
    async def chat_endpoint(req: Request):
        if not auth_fn(req):
            return JSONResponse({"error": "Unauthorized"}, status_code=401)
        try:
            body = await req.json()
        except Exception:
            return JSONResponse({"error": "Invalid JSON"}, status_code=400)

        message = str(body.get("message") or "").strip()
        if not message:
            return JSONResponse({"error": "Message is required"}, status_code=400)
        mode = str(body.get("mode") or "auto").strip().lower()
        backend = getattr(server, "_backend", None)

        # If live mode requested and active Gemini Live session exists, route to Live session
        # so the assistant speaks using original Charon voice & streams transcript via WS.
        if mode in ("live", "auto") and backend is not None and getattr(backend, "session", None) is not None:
            await server._command_queue.put(message)
            return JSONResponse({
                "ok": True,
                "mode": "live",
                "voice": getattr(backend, "_active_voice", "Charon"),
                "model": getattr(backend, "_active_live_model", "models/gemini-3.1-flash-live-preview"),
                "queued": True,
            })

        # Fallback: direct real Gemini one-shot call via core.gemini (never fake fallback)
        from core import gemini

        def _ask():
            return gemini.text(message, tier=gemini.SMART, timeout_ms=25_000, default="")

        reply = await asyncio.to_thread(_ask)
        if not reply:
            return JSONResponse(
                {
                    "ok": False,
                    "error": "No Gemini response received (check API key, quota, or internet connection).",
                },
                status_code=502,
            )
        return JSONResponse({
            "ok": True,
            "mode": "text",
            "reply": reply,
            "model": "core.gemini (SMART ladder)",
            "simulated": False,
        })

    @app.get("/api/memory")
    async def get_memory(req: Request):
        if not auth_fn(req):
            return JSONResponse({"error": "Unauthorized"}, status_code=401)
        from memory.memory_manager import load_memory

        raw = await asyncio.to_thread(load_memory)
        entries = []
        for cat, items in raw.items():
            if not isinstance(items, dict):
                continue
            for key, entry in items.items():
                if isinstance(entry, dict):
                    val = str(entry.get("value", "") or "")
                    upd = str(entry.get("updated", "") or "")
                else:
                    val = str(entry or "")
                    upd = ""
                if val:
                    entries.append({
                        "id": f"{cat}:{key}",
                        "category": cat,
                        "key": key,
                        "value": val,
                        "updated": upd,
                    })
        return JSONResponse({"ok": True, "entries": entries, "categories": list(raw.keys())})

    @app.post("/api/memory")
    async def upsert_memory(req: Request):
        if not auth_fn(req):
            return JSONResponse({"error": "Unauthorized"}, status_code=401)
        try:
            body = await req.json()
        except Exception:
            return JSONResponse({"error": "Invalid JSON"}, status_code=400)
        cat = str(body.get("category") or "notes").strip().lower()
        key = str(body.get("key") or "").strip()
        val = str(body.get("value") or "").strip()
        if not key or not val or not _SAFE_KEY_RE.fullmatch(key):
            return JSONResponse({"error": "Valid key and non-empty value required"}, status_code=400)
        if cat not in ("identity", "preferences", "projects", "relationships", "wishes", "notes"):
            cat = "notes"

        from memory.memory_manager import update_memory

        await asyncio.to_thread(update_memory, {cat: {key: {"value": val}}})
        return JSONResponse({"ok": True, "id": f"{cat}:{key}"})

    @app.delete("/api/memory/{category}/{key}")
    async def remove_memory(category: str, key: str, req: Request):
        if not auth_fn(req):
            return JSONResponse({"error": "Unauthorized"}, status_code=401)
        from memory.memory_manager import load_memory, save_memory

        def _delete():
            mem = load_memory()
            bucket = mem.get(category)
            if not isinstance(bucket, dict) or key not in bucket:
                return False
            del bucket[key]
            save_memory(mem)
            return True

        deleted = await asyncio.to_thread(_delete)
        if not deleted:
            return JSONResponse({"error": "Memory entry not found"}, status_code=404)
        return JSONResponse({"ok": True})

    @app.get("/api/automation")
    async def get_automation(req: Request):
        if not auth_fn(req):
            return JSONResponse({"error": "Unauthorized"}, status_code=401)
        backend = getattr(server, "_backend", None)
        routines = await asyncio.to_thread(_load_routines_list, backend)
        tasks = await asyncio.to_thread(_load_tasks_list)
        return JSONResponse({"ok": True, "routines": routines, "tasks": tasks})

    @app.post("/api/automation/routines")
    async def create_routine(req: Request):
        if not auth_fn(req):
            return JSONResponse({"error": "Unauthorized"}, status_code=401)
        from core.routines import desktop as r_desktop

        eng = r_desktop.engine()
        if eng is None:
            return JSONResponse({"error": "RoutineEngine not running yet"}, status_code=503)
        try:
            body = await req.json()
        except Exception:
            return JSONResponse({"error": "Invalid JSON"}, status_code=400)
        try:
            rec = await asyncio.to_thread(
                eng.add,
                str(body.get("name") or "Web Routine")[:80],
                str(body.get("kind") or "say"),
                str(body.get("text") or "").strip(),
                body.get("trigger") or {"type": "manual"},
                None,
                str(body.get("deliver") or "voice"),
            )
            return JSONResponse({"ok": True, "routine": rec})
        except Exception as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    @app.post("/api/automation/routines/{rid}/toggle")
    async def toggle_routine(rid: str, req: Request):
        if not auth_fn(req):
            return JSONResponse({"error": "Unauthorized"}, status_code=401)
        from core.routines import desktop as r_desktop

        eng = r_desktop.engine()
        if eng is None:
            return JSONResponse({"error": "RoutineEngine not running yet"}, status_code=503)
        cur = eng.get(rid)
        if not cur:
            return JSONResponse({"error": "Routine not found"}, status_code=404)
        updated = await asyncio.to_thread(eng.update, rid, enabled=not bool(cur.get("enabled")))
        return JSONResponse({"ok": True, "routine": updated})

    @app.post("/api/automation/routines/{rid}/run")
    async def run_routine_now(rid: str, req: Request):
        if not auth_fn(req):
            return JSONResponse({"error": "Unauthorized"}, status_code=401)
        from core.routines import desktop as r_desktop

        eng = r_desktop.engine()
        if eng is None:
            return JSONResponse({"error": "RoutineEngine not running yet"}, status_code=503)
        try:
            msg = await asyncio.to_thread(eng.run_now, rid)
            return JSONResponse({"ok": True, "message": msg})
        except Exception as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    @app.delete("/api/automation/routines/{rid}")
    async def delete_routine(rid: str, req: Request):
        if not auth_fn(req):
            return JSONResponse({"error": "Unauthorized"}, status_code=401)
        from core.routines import desktop as r_desktop

        eng = r_desktop.engine()
        if eng is None:
            return JSONResponse({"error": "RoutineEngine not running yet"}, status_code=503)
        try:
            removed = await asyncio.to_thread(eng.remove, rid)
            if not removed:
                return JSONResponse({"error": "Routine not found"}, status_code=404)
            return JSONResponse({"ok": True})
        except Exception as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    @app.post("/api/research")
    async def web_research(req: Request):
        if not auth_fn(req):
            return JSONResponse({"error": "Unauthorized"}, status_code=401)
        try:
            body = await req.json()
        except Exception:
            return JSONResponse({"error": "Invalid JSON"}, status_code=400)
        query = str(body.get("query") or "").strip()
        if not query:
            return JSONResponse({"error": "Query is required"}, status_code=400)

        from actions import web_search as ws_mod

        def _search():
            # Try Gemini grounding first if configured/available, then DuckDuckGo (ddgs)
            try:
                ans = ws_mod._gemini_search(query)
                return {"engine": "gemini_search", "summary": ans}
            except Exception as gem_err:
                try:
                    ddgs_cls = ws_mod._get_ddgs()
                    with ddgs_cls() as ddg:
                        items = list(ddg.text(query, max_results=5))
                    return {"engine": "duckduckgo", "items": items}
                except Exception as ddg_err:
                    raise RuntimeError(f"Gemini search failed ({gem_err}); DDG failed ({ddg_err})")

        try:
            res = await asyncio.to_thread(_search)
            return JSONResponse({"ok": True, "query": query, **res})
        except Exception as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=502)

    @app.get("/api/plugins")
    async def list_plugins(req: Request):
        if not auth_fn(req):
            return JSONResponse({"error": "Unauthorized"}, status_code=401)
        backend = getattr(server, "_backend", None)
        reg = getattr(backend, "_plugin_registry", None)
        if reg is None:
            return JSONResponse({"ok": True, "plugins": [], "schemas": []})
        return JSONResponse({
            "ok": True,
            "plugins": reg.list_for_ui(),
            "schemas": _redact_dict(reg.settings_schemas()),
        })

    @app.post("/api/plugins/{plugin_name}/toggle")
    async def toggle_plugin_ep(plugin_name: str, req: Request):
        if not auth_fn(req):
            return JSONResponse({"error": "Unauthorized"}, status_code=401)
        from memory.config_manager import get_plugin_enabled, save_plugin_enabled

        next_val = not get_plugin_enabled(plugin_name)
        save_plugin_enabled(plugin_name, next_val)
        return JSONResponse({"ok": True, "name": plugin_name, "enabled": next_val})

    @app.get("/api/storage")
    async def storage_overview(req: Request):
        if not auth_fn(req):
            return JSONResponse({"error": "Unauthorized"}, status_code=401)
        from core.routines import desktop as r_desktop
        from core.tasks import desktop as t_desktop
        from memory.memory_manager import MEMORY_PATH, load_memory

        mem = await asyncio.to_thread(load_memory)
        routines = await asyncio.to_thread(_load_routines_list, getattr(server, "_backend", None))
        tasks = await asyncio.to_thread(_load_tasks_list)
        return JSONResponse({
            "ok": True,
            "sql_database_configured": False,
            "note": "Mark-LVII persists data atomically via local JSON stores rather than SQL tables.",
            "stores": [
                {
                    "id": "json-memory",
                    "name": "memory/long_term.json",
                    "path": str(MEMORY_PATH),
                    "records": sum(len(v) for v in mem.values() if isinstance(v, dict)),
                    "categories": list(mem.keys()),
                },
                {
                    "id": "json-routines",
                    "name": "memory/routines.json",
                    "path": str(r_desktop.routines_path()),
                    "records": len(routines),
                },
                {
                    "id": "json-tasks",
                    "name": "memory/tasks/*.json",
                    "path": str(t_desktop.tasks_dir()),
                    "records": len(tasks),
                },
            ],
        })

    @app.post("/api/actions/open-app")
    async def open_app_ep(req: Request):
        if not auth_fn(req):
            return JSONResponse({"error": "Unauthorized"}, status_code=401)
        try:
            body = await req.json()
        except Exception:
            return JSONResponse({"error": "Invalid JSON"}, status_code=400)
        app_name = str(body.get("app_name") or "").strip()[:64]
        if not app_name or re.search(r"[&|;`><\n\r]", app_name):
            return JSONResponse({"error": "Invalid application name"}, status_code=400)
        from actions.open_app import open_app

        backend = getattr(server, "_backend", None)
        player = getattr(backend, "ui", None) if backend else None
        res = await asyncio.to_thread(open_app, {"app_name": app_name}, player)
        return JSONResponse({"ok": True, "result": res})

    # ── Phase 3 Desktop Parity Endpoints ───────────────────────────────────────

    @app.get("/api/state/active")
    async def get_active_hud_overlays(req: Request):
        if not auth_fn(req):
            return JSONResponse({"error": "Unauthorized"}, status_code=401)
        quiz = getattr(server, "_quiz_state", None)
        safe_quiz = None
        if isinstance(quiz, dict):
            safe_quiz = {
                "topic": quiz.get("topic", ""),
                "questions": quiz.get("questions", []),
            }
        wc_state = getattr(server, "_whatsapp_call_state", None)
        backend = getattr(server, "_backend", None)
        if wc_state is None and backend is not None and getattr(backend, "_whatsapp_call", None) is not None:
            wc_state = backend._whatsapp_call.snapshot.to_dict()
        return JSONResponse({
            "ok": True,
            "confirm": getattr(server, "_confirm_state", None),
            "quiz": safe_quiz,
            "media": getattr(server, "_media_state", {"kind": ""}),
            "whatsapp_call": wc_state,
        })

    @app.get("/api/whatsapp-call/status")
    async def get_whatsapp_call_status_ep(req: Request):
        if not auth_fn(req):
            return JSONResponse({"error": "Unauthorized"}, status_code=401)
        from core.whatsapp_call import get_assistant

        backend = getattr(server, "_backend", None)
        wc = getattr(backend, "_whatsapp_call", None) or get_assistant()
        if wc is None:
            return JSONResponse({
                "ok": True,
                "state": getattr(server, "_whatsapp_call_state", None) or {"status": "idle", "assistant_active": False},
                "config": cm.get_whatsapp_call_config() if 'cm' in globals() else __import__('memory.config_manager', fromlist=['get_whatsapp_call_config']).get_whatsapp_call_config(),
            })
        return JSONResponse({"ok": True, "state": wc.snapshot.to_dict(), "config": wc.config})

    @app.post("/api/whatsapp-call/action")
    async def whatsapp_call_action_ep(req: Request):
        if not auth_fn(req):
            return JSONResponse({"error": "Unauthorized"}, status_code=401)
        try:
            body = await req.json()
        except Exception:
            return JSONResponse({"error": "Invalid JSON"}, status_code=400)
        action = str(body.get("action") or "").strip().lower()
        mode = body.get("mode")
        instructions = str(body.get("instructions") or "").strip()

        from core.whatsapp_call import get_assistant
        backend = getattr(server, "_backend", None)
        wc = getattr(backend, "_whatsapp_call", None) or get_assistant()
        if wc is None:
            return JSONResponse({"ok": False, "error": "WhatsApp call assistant unavailable"}, status_code=503)

        if action == "answer":
            ok, detail = await asyncio.to_thread(wc.answer_call, mode, instructions)
            return JSONResponse({"ok": ok, "detail": detail, "state": wc.snapshot.to_dict()}, status_code=200 if ok else 409)
        if action == "decline":
            ok, detail = await asyncio.to_thread(wc.decline_call)
            return JSONResponse({"ok": ok, "detail": detail, "state": wc.snapshot.to_dict()}, status_code=200 if ok else 409)
        if action in ("end_call", "end", "hang_up"):
            ok, detail = await asyncio.to_thread(wc.end_call)
            return JSONResponse({"ok": ok, "detail": detail, "state": wc.snapshot.to_dict()}, status_code=200 if ok else 409)
        if action == "start_assist":
            st = await asyncio.to_thread(wc.start_assist, mode, instructions)
            return JSONResponse({"ok": True, "state": st})
        if action == "stop_assist":
            st = await asyncio.to_thread(wc.stop_assist)
            return JSONResponse({"ok": True, "state": st})
        if action == "set_mode" and mode:
            cfg = await asyncio.to_thread(wc.update_config, mode=mode)
            if wc.snapshot.assistant_active:
                st = await asyncio.to_thread(wc.start_assist, mode, instructions)
            else:
                st = wc.snapshot.to_dict()
            return JSONResponse({"ok": True, "state": st, "config": cfg})
        if action == "say":
            text = str(body.get("text") or "").strip()
            if not text:
                return JSONResponse({"ok": False, "error": "Missing text"}, status_code=400)
            if not wc.snapshot.assistant_active:
                await asyncio.to_thread(wc.start_assist, mode or "auto_responder", instructions)
            if backend is not None and hasattr(backend, "plugin_say"):
                backend.plugin_say(
                    f"[WHATSAPP_CALL_SPEAK] Say this naturally and concisely right now on the WhatsApp call: {text}"
                )
            return JSONResponse({"ok": True, "state": wc.snapshot.to_dict()})
        return JSONResponse({"ok": False, "error": f"Unknown call action: {action}"}, status_code=400)

    @app.post("/api/confirm")
    async def resolve_confirm(req: Request):
        if not auth_fn(req):
            return JSONResponse({"error": "Unauthorized"}, status_code=401)
        try:
            body = await req.json()
        except Exception:
            return JSONResponse({"error": "Invalid JSON"}, status_code=400)
        accepted = bool(body.get("accepted", False))
        from core import confirm as confirm_gate

        server._confirm_state = None
        confirm_gate.resolve(accepted)
        await server.broadcast({"type": "confirm_hide"})
        return JSONResponse({"ok": True, "accepted": accepted})

    @app.post("/api/wake/install")
    async def install_wake_word_ep(req: Request):
        if not auth_fn(req):
            return JSONResponse({"error": "Unauthorized"}, status_code=401)
        backend = getattr(server, "_backend", None)

        def _install():
            if backend is not None and hasattr(backend, "_ui_wake_install"):
                ok, msg = backend._ui_wake_install()
                if ok and hasattr(backend, "_ui_wake_toggle"):
                    backend._ui_wake_toggle(True)
                return ok, msg
            from core.wake_word import install_and_download
            return install_and_download()

        ok, msg = await asyncio.to_thread(_install)
        updated = await asyncio.to_thread(build_safe_config_snapshot, backend)
        await server.broadcast({"type": "config_updated", "config": updated})
        return JSONResponse({"ok": bool(ok), "message": str(msg or ""), "config": updated})

    @app.post("/api/remote-key")
    async def create_remote_pairing_key(req: Request):
        if not auth_fn(req):
            return JSONResponse({"error": "Unauthorized"}, status_code=401)
        backend = getattr(server, "_backend", None)
        if backend is not None and hasattr(backend, "_make_remote_key"):
            info = backend._make_remote_key()
            if not info:
                return JSONResponse({"ok": False, "error": "Dashboard unavailable"}, status_code=503)
            url, key, auto_url, manual_url, bind_err = info
        else:
            key = server.new_key()
            url = server.get_url()
            auto_url = f"{url}/auto-login?key={key}"
            manual_url = server.get_manual_url()
            bind_err = getattr(server, "_bind_error", "") or ""

        def _qr_and_fw():
            import base64
            import io
            qr_data = None
            try:
                import qrcode
                img = qrcode.make(auto_url)
                buf = io.BytesIO()
                img.save(buf, format="PNG")
                qr_data = "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")
            except Exception:
                pass
            fw = []
            try:
                from dashboard.server import blocking_firewall_rules
                fw = [str(r[0]) for r in blocking_firewall_rules()]
            except Exception:
                pass
            return qr_data, fw

        qr_data, fw_blocks = await asyncio.to_thread(_qr_and_fw)
        return JSONResponse({
            "ok": True,
            "url": url,
            "key": key,
            "auto_login_url": auto_url,
            "manual_url": manual_url,
            "bind_error": bind_err,
            "qr_data_url": qr_data,
            "firewall_blocked": fw_blocks,
            "expires_in": 600,
        })

    @app.get("/api/audio/volume")
    async def get_audio_volume_ep(req: Request, device: str = ""):
        if not auth_fn(req):
            return JSONResponse({"error": "Unauthorized"}, status_code=401)
        from core import audio_devices
        from memory import config_manager as cm

        target = device.strip() or cm.get_output_device()

        def _get():
            co = False
            try:
                import sys
                if sys.platform == "win32":
                    import comtypes
                    comtypes.CoInitialize()
                    co = True
            except Exception:
                pass
            try:
                return audio_devices.get_output_volume(target)
            finally:
                if co:
                    try:
                        import comtypes
                        comtypes.CoUninitialize()
                    except Exception:
                        pass

        vol = await asyncio.to_thread(_get)
        return JSONResponse({"ok": True, "device": target, "volume": vol})

    @app.post("/api/audio/volume")
    async def set_audio_volume_ep(req: Request):
        if not auth_fn(req):
            return JSONResponse({"error": "Unauthorized"}, status_code=401)
        try:
            body = await req.json()
        except Exception:
            return JSONResponse({"error": "Invalid JSON"}, status_code=400)
        from core import audio_devices
        from memory import config_manager as cm

        pct = max(0, min(100, int(body.get("percent", 50))))
        target = str(body.get("device") or "").strip() or cm.get_output_device()

        def _set():
            co = False
            try:
                import sys
                if sys.platform == "win32":
                    import comtypes
                    comtypes.CoInitialize()
                    co = True
            except Exception:
                pass
            try:
                return audio_devices.set_output_volume(pct, target)
            finally:
                if co:
                    try:
                        import comtypes
                        comtypes.CoUninitialize()
                    except Exception:
                        pass

        ok = await asyncio.to_thread(_set)
        return JSONResponse({"ok": bool(ok), "volume": pct, "device": target})

    @app.post("/api/audio/test-speaker")
    async def test_speaker_ep(req: Request):
        if not auth_fn(req):
            return JSONResponse({"error": "Unauthorized"}, status_code=401)
        body = await req.json() if req.headers.get("content-type", "").startswith("application/json") else {}
        from core import audio_devices
        from memory import config_manager as cm

        target = str((body or {}).get("device") or "").strip() or cm.get_output_device()
        res = await asyncio.to_thread(audio_devices.play_tone, target, 0.6)
        return JSONResponse({"ok": bool(res.get("ok")), **res})

    @app.post("/api/audio/test-mic")
    async def test_mic_ep(req: Request):
        if not auth_fn(req):
            return JSONResponse({"error": "Unauthorized"}, status_code=401)
        body = await req.json() if req.headers.get("content-type", "").startswith("application/json") else {}
        from core import audio_devices
        from memory import config_manager as cm

        target = str((body or {}).get("device") or "").strip() or cm.get_input_device()
        res = await asyncio.to_thread(audio_devices.measure_input, target, 2.0)
        return JSONResponse({"ok": bool(res.get("ok")), **res})

    @app.get("/api/providers")
    async def get_providers_ep(req: Request):
        if not auth_fn(req):
            return JSONResponse({"error": "Unauthorized"}, status_code=401)
        from memory import config_manager as cm

        def _load():
            from providers import registry
            decls = []
            for d in registry.discover():
                fields = []
                for f in d.get("needs") or ():
                    fields.append({
                        "key": getattr(f, "key", ""),
                        "label": getattr(f, "label", ""),
                        "kind": getattr(f, "kind", "text"),
                        "default": getattr(f, "default", ""),
                        "choices": list(getattr(f, "choices", ()) or ()),
                        "required": bool(getattr(f, "required", True)),
                        "hint": getattr(f, "hint", ""),
                        "advanced": bool(getattr(f, "advanced", False)),
                    })
                decls.append({
                    "id": d.get("id"),
                    "kind": d.get("kind"),
                    "label": d.get("label"),
                    "available": bool(d.get("_available", True)),
                    "requires": list(d.get("requires", ()) or ()),
                    "fields": fields,
                    "catalog": _redact_dict(list(d.get("catalog") or ())),
                })
            raw = cm.get_providers()
            return {
                "ok": True,
                "mode": cm.get_provider_mode(),
                "pipeline": cm.get_pipeline(),
                "sidecar": raw.get("sidecar", ""),
                "sidecar_first": bool(raw.get("sidecar_first", False)),
                "coding": raw.get("coding", ""),
                "creds": _redact_dict(raw.get("creds", {})),
                "declarations": decls,
                "failures": registry.failures(),
            }

        payload = await asyncio.to_thread(_load)
        return JSONResponse(payload)

    @app.post("/api/providers")
    async def save_providers_ep(req: Request):
        if not auth_fn(req):
            return JSONResponse({"error": "Unauthorized"}, status_code=401)
        try:
            body = await req.json()
        except Exception:
            return JSONResponse({"error": "Invalid JSON"}, status_code=400)
        from memory import config_manager as cm

        backend = getattr(server, "_backend", None)
        mode = body.get("mode")
        pipeline = body.get("pipeline")
        creds_in = body.get("creds")
        sidecar = body.get("sidecar")
        sidecar_first = body.get("sidecar_first")
        coding = body.get("coding")

        def _apply():
            before_mode = cm.get_provider_mode()
            before_pipe = dict(cm.get_pipeline())
            merged_creds = None
            if isinstance(creds_in, dict):
                existing_all = (cm.get_providers().get("creds") or {})
                merged_creds = {}
                for pid, vals in creds_in.items():
                    if not isinstance(vals, dict):
                        continue
                    cur = dict(existing_all.get(pid) or {})
                    for fk, fv in vals.items():
                        if str(fv) == "***CONFIGURED***":
                            continue
                        cur[fk] = fv
                    merged_creds[pid] = cur
            cm.save_providers(
                mode=mode,
                pipeline=pipeline if isinstance(pipeline, dict) else None,
                creds=merged_creds,
                sidecar=sidecar,
                sidecar_first=sidecar_first,
                coding=coding,
            )
            try:
                from providers import registry
                registry.reset()
            except Exception:
                pass
            return (cm.get_provider_mode() != before_mode) or (dict(cm.get_pipeline()) != before_pipe)

        engine_changed = await asyncio.to_thread(_apply)
        if backend is not None and engine_changed and hasattr(backend, "request_reconnect"):
            backend.request_reconnect(keep_context=True, reason="providers updated")
        updated = await asyncio.to_thread(build_safe_config_snapshot, backend)
        await server.broadcast({"type": "config_updated", "config": updated})
        return JSONResponse({"ok": True, "reconnecting": bool(engine_changed), "config": updated})

    @app.put("/api/plugins/{plugin_name}/settings")
    async def update_plugin_settings_ep(plugin_name: str, req: Request):
        if not auth_fn(req):
            return JSONResponse({"error": "Unauthorized"}, status_code=401)
        try:
            body = await req.json()
        except Exception:
            return JSONResponse({"error": "Invalid JSON"}, status_code=400)
        from memory import config_manager as cm

        ns = str(body.get("namespace") or plugin_name).strip()
        vals = body.get("values") or {}
        if not isinstance(vals, dict):
            return JSONResponse({"error": "values must be a JSON object"}, status_code=400)
        existing = cm.get_plugin_config(ns)
        cleaned = dict(existing)
        for k, v in vals.items():
            if str(v) == "***CONFIGURED***":
                continue
            cleaned[k] = v
        await asyncio.to_thread(cm.save_plugin_config, ns, cleaned)
        return JSONResponse({"ok": True, "namespace": ns})

    @app.post("/api/plugins/{plugin_name}/test")
    async def test_plugin_ep(plugin_name: str, req: Request):
        if not auth_fn(req):
            return JSONResponse({"error": "Unauthorized"}, status_code=401)
        backend = getattr(server, "_backend", None)
        reg = getattr(backend, "_plugin_registry", None)
        if reg is None:
            return JSONResponse({"ok": False, "error": "Plugin registry unavailable"}, status_code=503)
        for s in reg.settings_schemas():
            if s.get("plugin") == plugin_name or s.get("namespace") == plugin_name:
                act = s.get("action")
                cb = act.get("callback") if isinstance(act, dict) else act
                if callable(cb):
                    try:
                        res = await asyncio.to_thread(cb)
                        return JSONResponse({"ok": True, "result": str(res or "OK")})
                    except Exception as exc:
                        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)
        return JSONResponse({"ok": True, "result": f"Plugin '{plugin_name}' registered and ready."})

    @app.post("/api/quiz/grade")
    async def grade_quiz_question(req: Request):
        if not auth_fn(req):
            return JSONResponse({"error": "Unauthorized"}, status_code=401)
        body = await req.json()
        idx = int(body.get("index", 0))
        given = str(body.get("given") or "")
        qstate = getattr(server, "_quiz_state", None)
        if not isinstance(qstate, dict):
            return JSONResponse({"error": "No active quiz"}, status_code=404)
        qs = qstate.get("questions") or []
        if not (0 <= idx < len(qs)):
            return JSONResponse({"error": "Question index out of range"}, status_code=400)
        q = qs[idx]
        grader = qstate.get("grader")
        verdict = None
        if callable(grader):
            try:
                verdict = grader(q, given)
            except Exception:
                verdict = None
        return JSONResponse({
            "ok": True,
            "verdict": verdict,
            "answer": q.get("answer", ""),
            "note": q.get("note", ""),
        })

    @app.post("/api/quiz/submit")
    async def submit_quiz_ep(req: Request):
        if not auth_fn(req):
            return JSONResponse({"error": "Unauthorized"}, status_code=401)
        body = await req.json()
        topic = str(body.get("topic") or "quiz")
        results = list(body.get("results") or [])
        right = sum(1 for r in results if r.get("correct") is True)
        unsure = sum(1 for r in results if r.get("correct") is None)
        total = len(results)
        lines = [
            f"[QUIZ_DONE] topic={topic} | auto-marked {right}/{total} correct"
            + (f", {unsure} still need your marking" if unsure else "")
        ]
        for i, r in enumerate(results, 1):
            st = (
                "correct" if r.get("correct") is True
                else "wrong" if r.get("correct") is False else "NEEDS MARKING"
            )
            lines.append(
                f"{i}. [{r.get('type', '')}] {r.get('question', '')} | they answered: "
                f"{r.get('given') or '(blank)'} | expected: {r.get('answer', '')} | {st}"
            )
        lines.append(
            "Mark every question flagged NEEDS MARKING yourself — accept an answer "
            "that means the same thing. Then tell them how they did in their own "
            "language: the score, what they got wrong and why, in a couple of sentences."
        )
        msg = "\n".join(lines)
        server._quiz_state = None
        await server.broadcast({"type": "quiz_hide"})
        backend = getattr(server, "_backend", None)
        if backend is not None and hasattr(backend, "_on_text_command"):
            await asyncio.to_thread(backend._on_text_command, msg)
        return JSONResponse({"ok": True, "score": f"{right}/{total}"})

    @app.post("/api/clipboard")
    async def clipboard_prompt_ep(req: Request):
        if not auth_fn(req):
            return JSONResponse({"error": "Unauthorized"}, status_code=401)
        body = await req.json()
        action = str(body.get("action") or "ask").strip().lower()
        text = str(body.get("text") or "").strip()
        if not text:
            return JSONResponse({"error": "Clipboard text is empty"}, status_code=400)
        prompt_map = {
            "translate": f"Translate the following text clearly:\n\n{text}",
            "summarise": f"Summarise the following text concisely:\n\n{text}",
            "explain": f"Explain what this means clearly:\n\n{text}",
            "fix": f"Fix grammar, spelling, or code issues in this text:\n\n{text}",
        }
        prompt = prompt_map.get(action, text)
        await server._command_queue.put(prompt)
        if server._wake_callback:
            server._wake_callback()
        return JSONResponse({"ok": True})

    @app.post("/api/files/select")
    async def select_uploaded_file_ep(req: Request):
        if not auth_fn(req):
            return JSONResponse({"error": "Unauthorized"}, status_code=401)
        body = await req.json()
        name = str(body.get("name") or "").strip()
        raw_path = str(body.get("path") or "").strip()
        target: Path | None = None
        if raw_path:
            p = Path(raw_path).expanduser().resolve()
            if p.exists():
                target = p
        elif name:
            safe = re.sub(r'[/\\]', '', name)
            p = (server._uploads_dir / safe).resolve()
            if p.exists():
                target = p
        if target is None:
            return JSONResponse({"error": "File or folder not found"}, status_code=404)

        backend = getattr(server, "_backend", None)
        win = getattr(getattr(backend, "ui", None), "_win", None)
        if win is not None:
            win._current_file = str(target)
        if body.get("notify", True) and backend is not None and hasattr(backend, "_on_text_command"):
            if target.is_dir():
                count = sum(1 for _ in target.rglob("*") if _.is_file())
                msg = (
                    f"[FOLDER_UPLOADED] path={target} | name={target.name} | files={count} | "
                    f"Briefly tell the user the project folder '{target.name}' is loaded "
                    f"and ask what they want changed."
                )
            else:
                sz = target.stat().st_size
                size_str = f"{sz} B" if sz < 1024 else f"{sz / 1024:.1f} KB"
                msg = (
                    f"[FILE_UPLOADED] path={target} | name={target.name} | "
                    f"type={target.suffix.lstrip('.')} | size={size_str} | "
                    f"Briefly tell the user you can see '{target.name}' and ask what they want to do with it."
                )
            await asyncio.to_thread(backend._on_text_command, msg)
        return JSONResponse({"ok": True, "path": str(target), "name": target.name})

    @app.post("/api/media/state")
    async def update_media_state_ep(req: Request):
        if not auth_fn(req):
            return JSONResponse({"error": "Unauthorized"}, status_code=401)
        body = await req.json()
        st = {
            "kind": str(body.get("kind") or ""),
            "position": float(body.get("position") or 0.0),
            "duration": float(body.get("duration") or 0.0),
            "paused": bool(body.get("paused", False)),
        }
        server._media_state = st
        backend = getattr(server, "_backend", None)
        win = getattr(getattr(backend, "ui", None), "_win", None)
        if win is not None and hasattr(win, "update_external_media_state"):
            win.update_external_media_state(st)
        return JSONResponse({"ok": True})

    @app.post("/api/media/control")
    async def control_media_ep(req: Request):
        if not auth_fn(req):
            return JSONResponse({"error": "Unauthorized"}, status_code=401)
        body = await req.json()
        cmd = str(body.get("command") or "").strip().lower()
        backend = getattr(server, "_backend", None)
        ui = getattr(backend, "ui", None) if backend else None
        if ui is not None:
            if cmd == "stop":
                ui.stop_video()
            elif cmd == "pause":
                ui.pause_video(True)
            elif cmd == "resume":
                ui.pause_video(False)
            elif cmd == "mute":
                ui.set_video_muted(bool(body.get("muted", True)))
            elif cmd == "seek":
                ui.seek_video(float(body.get("seconds", 0.0)), bool(body.get("relative", True)))
        return JSONResponse({"ok": True})

    @app.get("/api/media/local/{media_id}")
    async def get_local_media_ep(media_id: str, req: Request, token: str = ""):
        if not (auth_fn(req) or server._tokens.get(token.strip())):
            return JSONResponse({"error": "Unauthorized"}, status_code=401)
        from fastapi.responses import FileResponse

        p_str = getattr(server, "_media_files", {}).get(media_id)
        if not p_str:
            return JSONResponse({"error": "Not found"}, status_code=404)
        p = Path(p_str)
        if not p.is_file():
            return JSONResponse({"error": "Missing file"}, status_code=404)
        return FileResponse(str(p))

    # ── Telegram 24/7 Intelligence Monitor endpoints ────────────────────────

    def _tg_status_sync() -> dict:
        from core.telegram.ipc import TelegramIPCClient
        from core.telegram.security import SecretStore, get_data_dir
        from core.telegram.startup import get_startup_status
        from memory.config_manager import get_telegram_monitor_config

        d = get_data_dir()
        ipc = TelegramIPCClient(d)
        startup = get_startup_status()
        cfg = get_telegram_monitor_config()
        creds = SecretStore(d).get_credentials()
        running = False
        health: dict = {}
        alerts: list = []
        if ipc.is_running():
            running = True
            health = ipc.health()
            alerts = ipc.get_alerts(ack=False, limit=10)
        return {
            "ok": True,
            "running": running,
            "pid": health.get("pid"),
            "uptime_s": health.get("uptime_s"),
            "status": health.get("status") or {},
            "alerts": alerts,
            "startup": startup,
            "config": cfg,
            "has_credentials": bool(creds.get("api_id") and creds.get("api_hash")),
            "has_session": bool(creds.get("session_string")),
        }

    @app.get("/api/telegram/status")
    async def telegram_status_ep(req: Request):
        if not auth_fn(req):
            return JSONResponse({"error": "Unauthorized"}, status_code=401)
        import asyncio as _asyncio
        try:
            return JSONResponse(await _asyncio.to_thread(_tg_status_sync))
        except Exception as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)

    @app.post("/api/telegram/service")
    async def telegram_service_ep(req: Request):
        if not auth_fn(req):
            return JSONResponse({"error": "Unauthorized"}, status_code=401)
        import asyncio as _asyncio
        try:
            body = await req.json()
        except Exception:
            body = {}
        act = str((body or {}).get("action") or "").strip().lower()

        def _do():
            from core.telegram.security import get_data_dir
            from core.telegram.startup import (
                install_windows_startup,
                start_service_process,
                stop_service_process,
                uninstall_windows_startup,
            )
            d = get_data_dir()
            if act == "start":
                return start_service_process(d)
            if act == "stop":
                return stop_service_process(d)
            if act == "restart":
                stop_service_process(d)
                return start_service_process(d)
            if act == "install_startup":
                return install_windows_startup(d)
            if act == "uninstall_startup":
                return uninstall_windows_startup()
            return {"ok": False, "error": f"Unknown service action: {act}"}

        res = await _asyncio.to_thread(_do)
        code = 200 if res.get("ok") else 400
        return JSONResponse(res, status_code=code)

    @app.post("/api/telegram/config/txt")
    async def telegram_txt_config_ep(req: Request):
        if not auth_fn(req):
            return JSONResponse({"error": "Unauthorized"}, status_code=401)
        import asyncio as _asyncio
        try:
            body = await req.json()
        except Exception:
            return JSONResponse({"ok": False, "error": "Invalid JSON body"}, status_code=400)
        body = body if isinstance(body, dict) else {}

        def _do():
            from core.telegram.security import get_data_dir
            from core.telegram.service import configure_destination_persistent

            category = str(body.get("category") or "general").strip().lower()
            folder = str(body.get("folder") or body.get("txt_folder") or "").strip()
            filename = str(body.get("filename") or body.get("txt_filename") or "").strip()
            file_path = str(body.get("file_path") or "").strip()
            export_pending = bool(body.get("export_pending", True))

            if file_path and not (folder and filename):
                p = Path(file_path)
                folder = str(p.parent)
                filename = p.name

            d = get_data_dir()
            return configure_destination_persistent(
                d,
                folder=folder,
                filename=filename,
                category=category,
                export_pending=export_pending,
            )

        try:
            res = await _asyncio.to_thread(_do)
            return JSONResponse(res, status_code=200 if res.get("ok", True) else 400)
        except Exception as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)

    @app.post("/api/telegram/auth")
    async def telegram_auth_ep(req: Request):
        if not auth_fn(req):
            return JSONResponse({"error": "Unauthorized"}, status_code=401)
        import asyncio as _asyncio
        try:
            body = await req.json()
        except Exception:
            return JSONResponse({"ok": False, "error": "Invalid JSON body"}, status_code=400)
        body = body if isinstance(body, dict) else {}
        act = str(body.get("action") or "").strip().lower()

        def _do():
            from core.telegram.ipc import TelegramIPCClient
            from core.telegram.security import SecretStore, get_data_dir
            from core.telegram.startup import start_service_process

            d = get_data_dir()
            ipc = TelegramIPCClient(d)
            if act == "logout":
                clear_creds = bool(body.get("clear_api_creds", False))
                if ipc.is_running():
                    return ipc.auth_logout(clear_api_creds=clear_creds)
                SecretStore(d).clear_session(clear_api_creds=clear_creds)
                return {"ok": True, "auth_state": "unconfigured"}

            if not ipc.is_running():
                sr = start_service_process(d)
                if not sr.get("ok"):
                    return sr

            if act == "start":
                return ipc.auth_start(
                    body.get("api_id") or "",
                    str(body.get("api_hash") or ""),
                    str(body.get("phone") or ""),
                )
            if act == "code":
                return ipc.auth_verify_code(str(body.get("code") or ""))
            if act == "2fa":
                return ipc.auth_verify_2fa(str(body.get("password") or ""))
            return {"ok": False, "error": f"Unknown auth action: {act}"}

        try:
            res = await _asyncio.to_thread(_do)
            return JSONResponse(res, status_code=200 if res.get("ok") else 400)
        except Exception as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)

    @app.post("/api/telegram/search")
    async def telegram_search_ep(req: Request):
        if not auth_fn(req):
            return JSONResponse({"error": "Unauthorized"}, status_code=401)
        import asyncio as _asyncio
        try:
            body = await req.json()
        except Exception:
            return JSONResponse({"ok": False, "error": "Invalid JSON body"}, status_code=400)
        body = body if isinstance(body, dict) else {}

        def _do():
            from core.telegram.ipc import TelegramIPCClient
            from core.telegram.security import get_data_dir
            from core.telegram.startup import start_service_process

            d = get_data_dir()
            ipc = TelegramIPCClient(d)
            if not ipc.is_running():
                sr = start_service_process(d)
                if not sr.get("ok"):
                    return sr
            return ipc.search(
                query=str(body.get("query") or ""),
                file_type=str(body.get("file_type") or ""),
                chat_name=str(body.get("chat_name") or ""),
                check_links=bool(body.get("check_links", True)),
                limit=int(body.get("limit") or 20),
            )

        try:
            res = await _asyncio.to_thread(_do)
            return JSONResponse(res, status_code=200 if res.get("ok") else 400)
        except Exception as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)

    @app.post("/api/telegram/download")
    async def telegram_download_ep(req: Request):
        if not auth_fn(req):
            return JSONResponse({"error": "Unauthorized"}, status_code=401)
        import asyncio as _asyncio
        try:
            body = await req.json()
        except Exception:
            return JSONResponse({"ok": False, "error": "Invalid JSON body"}, status_code=400)
        body = body if isinstance(body, dict) else {}

        def _do():
            from core.telegram.ipc import TelegramIPCClient
            from core.telegram.security import get_data_dir
            from core.telegram.startup import start_service_process

            d = get_data_dir()
            ipc = TelegramIPCClient(d)
            if not ipc.is_running():
                sr = start_service_process(d)
                if not sr.get("ok"):
                    return sr
            return ipc.download(
                chat_id=body.get("chat_id"),
                message_id=body.get("message_id"),
                result_id=str(body.get("result_id") or ""),
                query=str(body.get("query") or ""),
                destination_folder=str(body.get("destination_folder") or ""),
                destination_filename=str(body.get("destination_filename") or ""),
                overwrite=bool(body.get("overwrite", False)),
            )

        try:
            res = await _asyncio.to_thread(_do)
            return JSONResponse(res, status_code=200 if res.get("ok") or res.get("needs_destination") else 400)
        except Exception as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)

    @app.get("/api/telegram/history")
    async def telegram_history_ep(req: Request, limit: int = 30):
        if not auth_fn(req):
            return JSONResponse({"error": "Unauthorized"}, status_code=401)
        import asyncio as _asyncio

        def _do():
            from core.telegram.ipc import TelegramIPCClient
            from core.telegram.security import get_data_dir
            from core.telegram.storage import TelegramIntelStore

            d = get_data_dir()
            ipc = TelegramIPCClient(d)
            if ipc.is_running():
                return ipc.history(limit=limit)
            store = TelegramIntelStore(d / "telegram_intel.db")
            return {
                "ok": True,
                "stats": store.get_stats(),
                "links": store.list_recent_links(limit=limit),
                "downloads": store.list_downloads(limit=limit),
                "messages": store.search_indexed(limit=limit),
            }

        try:
            return JSONResponse(await _asyncio.to_thread(_do))
        except Exception as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)

    @app.get("/api/telegram/scan")
    async def telegram_scan_status_ep(req: Request):
        if not auth_fn(req):
            return JSONResponse({"error": "Unauthorized"}, status_code=401)
        import asyncio as _asyncio

        def _do():
            from core.telegram.ipc import TelegramIPCClient
            from core.telegram.security import get_data_dir
            from core.telegram.storage import TelegramIntelStore

            d = get_data_dir()
            ipc = TelegramIPCClient(d)
            if ipc.is_running():
                return ipc.scan_status()
            store = TelegramIntelStore(d / "telegram_intel.db")
            return {
                "ok": True,
                "historical_scan": store.get_historical_scan_state(),
                "chats": store.list_historical_chats(),
            }

        try:
            return JSONResponse(await _asyncio.to_thread(_do))
        except Exception as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)

    @app.post("/api/telegram/scan")
    async def telegram_scan_action_ep(req: Request):
        if not auth_fn(req):
            return JSONResponse({"error": "Unauthorized"}, status_code=401)
        import asyncio as _asyncio
        try:
            body = await req.json()
        except Exception:
            body = {}
        body = body if isinstance(body, dict) else {}
        act = str(body.get("action") or "start").strip().lower()

        def _do():
            from core.telegram.ipc import TelegramIPCClient
            from core.telegram.security import get_data_dir
            from core.telegram.startup import start_service_process

            d = get_data_dir()
            ipc = TelegramIPCClient(d)
            if not ipc.is_running():
                sr = start_service_process(d)
                if not sr.get("ok"):
                    return sr
            if act == "start":
                return ipc.scan_start(force=bool(body.get("force", False)))
            if act == "pause":
                return ipc.scan_pause()
            if act == "resume":
                return ipc.scan_resume()
            return {"ok": False, "error": f"Unknown scan action: {act}"}

        try:
            res = await _asyncio.to_thread(_do)
            return JSONResponse(res, status_code=200 if res.get("ok") else 400)
        except Exception as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)

    # ── Live Screen Sharing & AI Computer Control ─────────────────────────────

    @app.get("/api/live-screen")
    async def live_screen_status_ep(req: Request, preview: int = 0):
        if not auth_fn(req):
            return JSONResponse({"error": "Unauthorized"}, status_code=401)
        from core import live_screen

        def _do():
            mgr = live_screen.get_manager()
            snap = mgr.snapshot()
            payload = {"ok": True, **snap}
            if preview and snap.get("sharing_active"):
                payload["preview_jpeg_b64"] = mgr.get_latest_preview_b64()
            return payload

        try:
            return JSONResponse(await asyncio.to_thread(_do))
        except Exception as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)

    @app.get("/api/live-screen/sources")
    async def live_screen_sources_ep(req: Request):
        if not auth_fn(req):
            return JSONResponse({"error": "Unauthorized"}, status_code=401)
        from core import live_screen
        try:
            return JSONResponse({"ok": True, **await asyncio.to_thread(live_screen.list_share_sources)})
        except Exception as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)

    @app.post("/api/live-screen/start")
    async def live_screen_start_ep(req: Request):
        if not auth_fn(req):
            return JSONResponse({"error": "Unauthorized"}, status_code=401)
        try:
            body = await req.json()
        except Exception:
            body = {}
        body = body if isinstance(body, dict) else {}
        from core import live_screen

        def _do():
            return live_screen.get_manager().start_sharing(
                source_type=str(body.get("source_type") or "screen"),
                source_id=str(body.get("source_id") or ""),
                title=str(body.get("title") or ""),
                hwnd=int(body.get("hwnd") or 0),
                monitor_index=int(body.get("monitor_index") or 1),
                consent=bool(body.get("consent", False)),
            )

        res = await asyncio.to_thread(_do)
        return JSONResponse(res, status_code=200 if res.get("ok") else 400)

    @app.post("/api/live-screen/stop")
    async def live_screen_stop_ep(req: Request):
        if not auth_fn(req):
            return JSONResponse({"error": "Unauthorized"}, status_code=401)
        from core import live_screen
        res = await asyncio.to_thread(live_screen.get_manager().stop_sharing, "dashboard_stop")
        return JSONResponse(res)

    @app.post("/api/live-screen/task")
    async def live_screen_task_ep(req: Request):
        if not auth_fn(req):
            return JSONResponse({"error": "Unauthorized"}, status_code=401)
        try:
            body = await req.json()
        except Exception:
            body = {}
        body = body if isinstance(body, dict) else {}
        from core import live_automation
        backend = getattr(server, "_backend", None)
        player = getattr(backend, "ui", None) if backend else None

        def _do():
            if body.get("action") and str(body.get("action")).lower() != "execute_task":
                return live_automation.perform_action(
                    str(body.get("action")),
                    target=body.get("target"),
                    text=str(body.get("text") or ""),
                    keys=str(body.get("keys") or ""),
                    direction=str(body.get("direction") or "down"),
                    amount=int(body.get("amount") or 3),
                    url=str(body.get("url") or ""),
                    player=player,
                )
            runner = live_automation.SmartTaskRunner(player=player)
            return runner.execute_task(
                goal=str(body.get("goal") or body.get("text") or ""),
                steps=body.get("steps"),
                max_steps=int(body.get("max_steps") or 10),
            )

        try:
            res = await asyncio.to_thread(_do)
            return JSONResponse(res)
        except Exception as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
