"""actions/whatsapp_call.py — voice/tool interface for real-time WhatsApp call
detection, audio stream capture, and live voice assistance.
"""
from __future__ import annotations

from core import outcome
from core.whatsapp_call import WhatsAppCallAssistant, get_assistant
from memory.config_manager import WHATSAPP_CALL_MODES

_STANDALONE_ASSISTANT: WhatsAppCallAssistant | None = None


def _assistant(player=None) -> WhatsAppCallAssistant:
    global _STANDALONE_ASSISTANT
    inst = get_assistant()
    if inst is not None:
        return inst
    if _STANDALONE_ASSISTANT is None:
        def _log(msg: str) -> None:
            if player and hasattr(player, "write_log"):
                try:
                    player.write_log(msg)
                except Exception:
                    pass

        def _say(prompt: str) -> None:
            if player and hasattr(player, "request_say"):
                try:
                    player.request_say(prompt)
                except Exception:
                    pass

        _STANDALONE_ASSISTANT = WhatsAppCallAssistant(on_prompt=_say, on_log=_log)
    return _STANDALONE_ASSISTANT


def whatsapp_call(
    parameters: dict | None = None,
    response=None,
    player=None,
    session_memory=None,
) -> str:
    params = dict(parameters or {})
    raw_action = str(params.get("action") or "status").strip().lower().replace("-", "_").replace(" ", "_")
    action_aliases = {
        "hang_up": "end_call",
        "hangup": "end_call",
        "end": "end_call",
        "accept": "answer",
        "pick_up": "answer",
        "reject": "decline",
        "ignore": "decline",
        "assist": "start_assist",
        "start": "start_assist",
        "copilot": "start_assist",
        "auto_responder": "start_assist",
        "screen_caller": "start_assist",
        "stop": "stop_assist",
        "settings": "configure",
        "set_mode": "configure",
        "speak": "say",
        "speak_to_call": "say",
    }
    mode_hint = raw_action if raw_action in WHATSAPP_CALL_MODES else params.get("mode")
    action = action_aliases.get(raw_action, raw_action)

    asst = _assistant(player)
    instructions = str(params.get("instructions") or params.get("persona") or "").strip()

    try:
        if action == "status":
            snap = asst.snapshot.to_dict()
            cfg = asst.config
            return outcome.done(
                "whatsapp_call",
                call_status=snap["status"],
                caller=snap["caller"] or "none",
                assistant_active=snap["assistant_active"],
                audio_capturing=snap["audio_capturing"],
                mode=snap["mode"],
                enabled=cfg["enabled"],
                auto_answer=cfg["auto_answer"],
            )

        if action == "answer":
            ok, detail = asst.answer_call(mode=mode_hint, instructions=instructions)
            if ok:
                snap = asst.snapshot
                return outcome.done(
                    "whatsapp_call",
                    wanted="answer",
                    caller=snap.caller or "unknown",
                    mode=snap.mode,
                    audio_capturing=snap.audio_capturing,
                    verified=True,
                )
            return outcome.failed("whatsapp_call", detail, wanted="answer")

        if action == "decline":
            ok, detail = asst.decline_call()
            if ok:
                return outcome.done("whatsapp_call", wanted="decline", verified=True)
            return outcome.failed("whatsapp_call", detail, wanted="decline")

        if action == "end_call":
            ok, detail = asst.end_call()
            if ok:
                return outcome.done("whatsapp_call", wanted="end_call", verified=True)
            return outcome.failed("whatsapp_call", detail, wanted="end_call")

        if action == "start_assist":
            snap = asst.start_assist(mode=mode_hint, instructions=instructions)
            return outcome.done(
                "whatsapp_call",
                wanted="start_assist",
                mode=snap["mode"],
                audio_capturing=snap["audio_capturing"],
                caller=snap["caller"] or "active call",
            )

        if action == "stop_assist":
            snap = asst.stop_assist()
            return outcome.done(
                "whatsapp_call",
                wanted="stop_assist",
                call_status=snap["status"],
            )

        if action == "configure":
            updates = {}
            for key in (
                "enabled",
                "auto_answer",
                "mode",
                "loopback_device",
                "call_output_device",
                "capture_mic_during_call",
                "persona",
            ):
                if key in params and params[key] is not None:
                    updates[key] = params[key]
            if mode_hint and "mode" not in updates:
                updates["mode"] = mode_hint
            if instructions and "persona" not in updates:
                updates["persona"] = instructions
            cfg = asst.update_config(**updates)
            return outcome.done(
                "whatsapp_call",
                wanted="configure",
                enabled=cfg["enabled"],
                auto_answer=cfg["auto_answer"],
                mode=cfg["mode"],
            )

        if action == "say":
            text = str(params.get("text") or params.get("instructions") or "").strip()
            if not text:
                return outcome.failed("whatsapp_call", "no text provided to speak on the call", wanted="say")
            snap = asst.snapshot
            if not snap.assistant_active:
                asst.start_assist(mode=mode_hint or "auto_responder")
            if player and hasattr(player, "request_say"):
                player.request_say(
                    f"[WHATSAPP_CALL_SPEAK] Say this naturally and concisely right now on the WhatsApp call: {text}"
                )
            return outcome.done("whatsapp_call", wanted="say", spoken=text[:80])

        return outcome.failed(
            "whatsapp_call",
            f"unknown action '{raw_action}' - expected status, answer, decline, end_call, start_assist, stop_assist, configure, or say",
        )
    except Exception as exc:
        return outcome.failed("whatsapp_call", f"call assistant error: {exc}", wanted=action)


TOOL = {
    "name": "whatsapp_call",
    "description": (
        "Real-time WhatsApp call assistant: check incoming/active WhatsApp call status, "
        "answer/decline/end calls, capture live call audio via WASAPI loopback, switch modes "
        "('copilot' = listen and whisper/suggest answers to the user; 'auto_responder' = speak "
        "real-time voice replies directly to the caller; 'screen_caller' = greet and screen the caller), "
        "or enable/disable automatic call detection and auto-answer. Use this for any live WhatsApp call "
        "handling; use send_message for text messages."
    ),
    "brief": (
        "Manage real-time WhatsApp calls: status, answer, decline, end_call, start_assist, stop_assist, configure, or say."
    ),
    "tier": "core",
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "action": {
                "type": "STRING",
                "description": "status | answer | decline | end_call | start_assist | stop_assist | configure | say",
            },
            "mode": {
                "type": "STRING",
                "description": "Call assistant mode: copilot | auto_responder | screen_caller",
            },
            "instructions": {
                "type": "STRING",
                "description": "Optional instructions/context for how to handle or answer the caller",
            },
            "text": {
                "type": "STRING",
                "description": "What to say aloud when action='say'",
            },
            "enabled": {
                "type": "BOOLEAN",
                "description": "Enable/disable incoming WhatsApp call monitoring (when action='configure')",
            },
            "auto_answer": {
                "type": "BOOLEAN",
                "description": "Enable/disable auto-answering incoming calls (when action='configure')",
            },
            "loopback_device": {
                "type": "STRING",
                "description": "Optional audio render/loopback device name to capture caller audio from",
            },
            "call_output_device": {
                "type": "STRING",
                "description": "Optional dedicated output/virtual cable device name for call voice responses",
            },
            "capture_mic_during_call": {
                "type": "BOOLEAN",
                "description": "Keep local microphone active during call assistance (default true)",
            },
        },
        "required": ["action"],
    },
    "handler": whatsapp_call,
}
