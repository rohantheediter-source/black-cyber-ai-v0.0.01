"""actions/live_screen_control.py — Black Cyber AI Voice & Text Live Screen Control Action.

Auto-discovered by core/action_loader.py. Exposes `live_screen_control` to
Gemini Live and local engines so the user can give voice or text commands
such as:
  * "What is on my shared screen?" / "Check the error on my screen"
  * "Click Save" / "Scroll down" / "Fill out this form"
  * "Switch to Chrome and download this file"
  * "Start sharing my screen" (explicit HUD confirmation gate before capture)
  * "Stop screen sharing" (instant termination & buffer wipe)
  * Multi-step SmartTaskRunner tasks with verification & recovery
"""
from __future__ import annotations

import json
from typing import Any

from core import confirm, live_automation, live_screen, outcome


def _to_outcome(res: Any, default_action: str = "live_screen_control") -> str:
    if isinstance(res, str):
        return res
    if not isinstance(res, dict):
        return outcome.done(default_action, result=str(res))
    st = str(res.get("status") or (outcome.DONE if res.get("ok") else outcome.FAILED)).lower()
    act = str(res.get("action") or default_action)
    clean_facts = {
        k: (json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else v)
        for k, v in res.items()
        if k not in ("ok", "status", "action", "reason", "question") and v is not None
    }
    if st == outcome.DONE:
        return outcome.done(act, **clean_facts)
    if st == outcome.ASK:
        return outcome.ask(act, str(res.get("question") or res.get("reason") or "Please confirm."), **clean_facts)
    if st == outcome.UNVERIFIED:
        return outcome.unverified(act, str(res.get("reason") or "Could not verify action."), **clean_facts)
    return outcome.failed(act, str(res.get("reason") or res.get("error") or "Action failed."), **clean_facts)


def live_screen_control(parameters: dict, player=None, speak=None) -> str:
    """Handle live screen sharing, live screen understanding, and verified computer control."""
    params = dict(parameters or {})
    action = str(params.get("action") or "status").strip().lower()
    mgr = live_screen.get_manager()

    if action == "status":
        snap = mgr.snapshot()
        return outcome.done(
            "live_screen_control",
            sharing_active=snap["sharing_active"],
            permission_status=snap["permission_status"],
            vision_status=snap["vision_status"],
            control_status=snap["control_status"],
            source=snap["source"],
            active_app=snap["active_app"],
            active_window=snap["active_window_title"],
            current_task=snap["current_task"],
            recent_actions=snap["action_history"][:5],
        )

    if action == "list_sources":
        return outcome.done("live_screen_control", **live_screen.list_share_sources())

    if action in ("stop_share", "stop_sharing", "stop"):
        res = mgr.stop_sharing(reason="voice_or_tool_stop")
        return outcome.done(
            "live_screen_control",
            stopped=True,
            was_active=res.get("was_active", False),
            permission_status=res["state"]["permission_status"],
            verified=True,
        )

    if action in ("request_share", "start_share", "start_sharing"):
        source_type = str(params.get("source_type") or "screen").strip().lower()
        source_id = str(params.get("source_id") or "").strip()
        target_title = str(params.get("target") or params.get("title") or "").strip()

        if mgr.is_sharing and not source_id and not target_title and source_type == (mgr.snapshot().get("source") or {}).get("source_type"):
            return outcome.done("live_screen_control", sharing_active=True, source=mgr.snapshot().get("source"))

        desc = target_title or source_id or source_type
        # Privacy rule: voice/AI initiation MUST ask explicit permission via HUD confirm dialog
        consent = bool(params.get("explicit_consent", False))
        if not consent:
            approved = confirm.request(
                f"live_share:{source_type}:{desc[:32]}",
                "Allow Live Screen Sharing?",
                f"Black Cyber AI wants to start live screen sharing ({source_type}: {desc}). You can click Stop Sharing anytime.",
                lambda: "approved",
            )
            consent = (approved == "approved")
        if not consent:
            return outcome.failed(
                "live_screen_control",
                "Live Screen Sharing was not started because explicit user consent was not granted.",
            )
        started = mgr.start_sharing(
            source_type=source_type,
            source_id=source_id,
            title=target_title,
            consent_granted=True,
            actor="voice",
        )
        if player and hasattr(player, "log"):
            try:
                src = started.get("source") or {}
                player.log(f"SYS: Live Screen Sharing ACTIVE ({src.get('source_type')}: {src.get('title')}).")
            except Exception:
                pass
        return outcome.done(
            "live_screen_control",
            sharing_active=bool(started.get("sharing_active", True)),
            source=json.dumps(started.get("source") or {}, ensure_ascii=False),
            verified=True,
        )

    if action == "observe":
        question = str(params.get("question") or params.get("goal") or params.get("text") or "").strip()
        use_vision = bool(params.get("use_vision", True))
        return _to_outcome(live_automation.observe_screen(question=question, use_vision=use_vision), "live_screen_observe")

    if action in (
        "click",
        "double_click",
        "right_click",
        "hover",
        "move",
        "drag",
        "type",
        "hotkey",
        "press",
        "scroll",
        "focus_window",
        "switch_window",
        "open_app",
        "close_app",
        "navigate",
        "open_url",
        "go_to",
        "download",
        "download_file",
        "download_url",
        "fill_form",
        "manage_file",
    ):
        fields_raw = params.get("fields")
        fields_obj = None
        if isinstance(fields_raw, str) and fields_raw.strip():
            try:
                fields_obj = json.loads(fields_raw)
            except Exception:
                fields_obj = None
        elif isinstance(fields_raw, (list, dict)):
            fields_obj = fields_raw

        file_raw = params.get("file_params")
        file_obj = None
        if isinstance(file_raw, str) and file_raw.strip():
            try:
                file_obj = json.loads(file_raw)
            except Exception:
                file_obj = None
        elif isinstance(file_raw, dict):
            file_obj = file_raw

        res = live_automation.perform_action(
            action,
            target=params.get("target") or params.get("element") or params.get("app_name"),
            text=str(params.get("text") or ""),
            keys=str(params.get("keys") or ""),
            direction=str(params.get("direction") or "down"),
            amount=int(params.get("amount") or 3),
            role=str(params.get("role") or ""),
            clear_first=bool(params.get("clear_first", False)),
            url=str(params.get("url") or ""),
            browser=str(params.get("browser") or ""),
            fields=fields_obj,
            submit=bool(params.get("submit", False)),
            file_params=file_obj,
            start_point=params.get("start_point"),
            end_point=params.get("end_point"),
            player=player,
        )
        return _to_outcome(res, "live_computer_control")

    if action in ("execute_task", "run_task", "complete_task"):
        goal = str(params.get("goal") or params.get("task") or params.get("text") or "").strip()
        steps_raw = params.get("steps")
        steps = None
        if isinstance(steps_raw, str) and steps_raw.strip():
            try:
                parsed = json.loads(steps_raw)
                if isinstance(parsed, list):
                    steps = parsed
            except Exception:
                steps = None
        elif isinstance(steps_raw, list):
            steps = steps_raw
        runner = live_automation.SmartTaskRunner(player=player)
        res = runner.execute_task(
            goal=goal,
            steps=steps,
            max_steps=max(1, min(15, int(params.get("max_steps") or 10))),
        )
        return _to_outcome(res, "live_task_runner")

    return outcome.failed(
        "live_screen_control",
        f"Unknown live_screen_control action '{action}'.",
    )


TOOL = {
    "name": "live_screen_control",
    "description": (
        "Live Screen Sharing, Live Screen Vision, and Verified AI Computer Control. "
        "Use when the user wants to share/stop sharing their screen, inspect what is "
        "currently happening on the live shared screen, fill forms, fix visible errors, "
        "click buttons or type text seen on screen, manage files/folders, navigate websites, "
        "or execute multi-step tasks on the computer with verification. Never claim a task "
        "succeeded unless verified=True in the tool output. Never bypass explicit consent or "
        "destructive confirmations."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "action": {
                "type": "STRING",
                "description": (
                    "status | list_sources | request_share | stop_share | observe | "
                    "execute_task | click | double_click | right_click | move | drag | "
                    "type | hotkey | press | scroll | focus_window | open_app | close_app | "
                    "navigate | download | fill_form | manage_file"
                ),
            },
            "source_type": {
                "type": "STRING",
                "description": "screen | window | tab (for request_share)",
            },
            "source_id": {
                "type": "STRING",
                "description": "Exact source_id returned by list_sources",
            },
            "target": {
                "type": "STRING",
                "description": "Target UI label, button text, window title, app name, URL, or path",
            },
            "goal": {
                "type": "STRING",
                "description": "High-level multi-step task goal for execute_task",
            },
            "question": {
                "type": "STRING",
                "description": "Specific visual question for observe action",
            },
            "text": {
                "type": "STRING",
                "description": "Text to type, file sub-action, or command value",
            },
            "keys": {
                "type": "STRING",
                "description": "Key or hotkey chord e.g. 'ctrl+s', 'alt+tab', 'enter'",
            },
            "direction": {
                "type": "STRING",
                "description": "Scroll direction: up | down | left | right",
            },
            "amount": {
                "type": "INTEGER",
                "description": "Scroll notches or key repeat count",
            },
            "url": {
                "type": "STRING",
                "description": "URL for navigate action",
            },
            "browser": {
                "type": "STRING",
                "description": "Browser name for navigate action",
            },
            "role": {
                "type": "STRING",
                "description": "Optional UIA role hint e.g. Button, Edit, MenuItem",
            },
            "clear_first": {
                "type": "BOOLEAN",
                "description": "Whether to clear field before typing",
            },
            "submit": {
                "type": "BOOLEAN",
                "description": "Submit form after filling fields (requires confirmation if sensitive)",
            },
            "fields": {
                "type": "STRING",
                "description": "JSON list of {field, value} objects or JSON object mapping field->value for fill_form",
            },
            "steps": {
                "type": "STRING",
                "description": "Optional JSON array of atomic step dicts for execute_task",
            },
            "file_params": {
                "type": "STRING",
                "description": "Optional JSON object matching file_controller parameters for manage_file",
            },
            "max_steps": {
                "type": "INTEGER",
                "description": "Maximum planned steps for execute_task (default 10)",
            },
        },
        "required": ["action"],
    },
    "handler": live_screen_control,
}
