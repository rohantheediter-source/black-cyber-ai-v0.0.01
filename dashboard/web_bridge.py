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
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            kl = str(k).lower()
            if any(m in kl for m in _SECRET_FIELD_MARKERS) and isinstance(v, str):
                out[k] = "***CONFIGURED***" if v.strip() else ""
            else:
                out[k] = _redact_dict(v)
        return out
    if isinstance(obj, list):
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
        "ui_color": str(raw.get("ui_color") or "#00d2ff"),
        "hud_style": cm.get_hud_style(),
        "wake_word": cm.get_wake_word(),
        "wake_word_enabled": cm.get_wake_word_enabled(),
        "push_to_talk_enabled": cm.get_push_to_talk_enabled(),
        "thinking_enabled": cm.get_thinking_enabled(),
        "proactive_audio": cm.get_proactive_audio_enabled(),
        "media_resolution": cm.get_media_resolution(),
        "turn_tuning": cm.get_turn_tuning(),
        "providers": _redact_dict(cm.get_providers()),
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
        "timestamp": datetime.now().isoformat(),
    }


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
            cm.save_wake_word_enabled(bool(body["wake_word_enabled"]))
            if backend is not None and hasattr(backend, "set_wake_word_enabled"):
                try:
                    backend.set_wake_word_enabled(bool(body["wake_word_enabled"]))
                except Exception:
                    pass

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
            cm.save_hud_style(str(body["hud_style"] or "core"))

        if "ui_color" in body:
            color = str(body["ui_color"] or "").strip()
            if _HEX_COLOR_RE.fullmatch(color):
                cm.update_config(ui_color=color)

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
