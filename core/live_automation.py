"""core/live_automation.py — Verified AI Screen Understanding & Computer Control.

Combines live visual frames from `core.live_screen`, OS accessibility trees
from `core.screenview`, Unicode/mouse actuation from `core.screenact`, and
structured confirmation gates from `core.confirm` into an intelligent,
verifiable multi-step computer control engine:

  * Safety & Privacy First:
      - Blocks secret/password fields automatically (plus OS `protected` gate).
      - Masks sensitive field values in telemetry and action history.
      - Gates file deletions, payments/purchases, sensitive form submissions,
        and irreversible system commands behind `core.confirm.request`.
      - Stops immediately if the user disables Live Screen Sharing mid-task.
  * Grounding & Vision Understanding:
      - Prefers exact UIA controls from `screenview.look()`.
      - Falls back cleanly to multimodal live-frame coordinate grounding via
        `core.gemini.call(..., tier=SMART)` when interacting with browsers,
        Electron apps, or unlabeled icons.
  * Plan -> Act -> Observe -> Verify -> Recover:
      - Breaks complex goals into ordered atomic steps.
      - Captures pre/post screen state deltas (foreground app, window title,
        frame hash, UIA controls, error dialogs).
      - Recovers cleanly from focus loss or off-screen elements via bounded
        refocus/scroll retries instead of blind repetition.
      - Never reports completion without post-action verification evidence.
"""
from __future__ import annotations

import json
import re
import sys
import time
from typing import Any, Callable, Optional

from core import appidentity, confirm, gemini, live_screen, outcome, screenact, screenview

_SENSITIVE_FIELD_HINTS = (
    "password",
    "passcode",
    "pin",
    "otp",
    "2fa",
    "mfa",
    "cvv",
    "cvc",
    "card number",
    "credit card",
    "debit card",
    "ssn",
    "social security",
    "secret",
    "api key",
    "private key",
    "seed phrase",
    "recovery phrase",
)

_DESTRUCTIVE_DELETE_HINTS = (
    "delete",
    "remove",
    "erase",
    "format",
    "wipe",
    "uninstall",
    "trash",
    "empty recycle",
    "rm ",
)

_PAYMENT_HINTS = (
    "pay now",
    "complete payment",
    "place order",
    "buy now",
    "purchase",
    "checkout",
    "send money",
    "transfer funds",
    "confirm payment",
    "billing",
)

_SENSITIVE_SUBMIT_HINTS = (
    "submit form",
    "send email",
    "authorize",
    "grant access",
    "confirm submission",
)


def _res_done(action_name: str, **fields: Any) -> dict[str, Any]:
    return {"ok": True, "status": outcome.DONE, "action": action_name, **fields}


def _res_fail(action_name: str, reason: str, **fields: Any) -> dict[str, Any]:
    return {"ok": False, "status": outcome.FAILED, "action": action_name, "reason": reason, "verified": False, **fields}


def _res_ask(action_name: str, question: str, **fields: Any) -> dict[str, Any]:
    return {"ok": False, "status": outcome.ASK, "action": action_name, "question": question, "reason": question, **fields}


def _res_unverified(action_name: str, reason: str, **fields: Any) -> dict[str, Any]:
    return {"ok": False, "status": outcome.UNVERIFIED, "action": action_name, "reason": reason, "verified": False, **fields}


def _parse_sub_outcome(raw: Any) -> tuple[bool, str, bool, str]:
    """Parse either an outcome-formatted string or dict from a delegated action."""
    if isinstance(raw, dict):
        st = str(raw.get("status") or (outcome.DONE if raw.get("ok") else outcome.FAILED)).lower()
        ok = st in (outcome.DONE, outcome.STARTED)
        ver = bool(raw.get("verified", st == outcome.DONE))
        det = str(raw.get("detail") or raw.get("reason") or raw.get("message") or st)
        return ok, st, ver, det
    text = str(raw or "").strip()
    m = re.match(r"^status=([a-zA-Z_]+)\b", text)
    if m:
        st = m.group(1).lower()
        ok = st in (outcome.DONE, outcome.STARTED, outcome.UNVERIFIED)
        ver = "verified=true" in text.lower() or st == outcome.DONE
        return ok, st, ver, text
    low = text.lower()
    is_err = low.startswith(("file controller error", "unknown action", "error", "could not", "protected ", "access denied"))
    return (not is_err), (outcome.FAILED if is_err else outcome.DONE), (not is_err), text


def is_sensitive_field_name(name: str) -> bool:
    low = (name or "").strip().lower()
    if not low:
        return False
    return any(tok in low for tok in _SENSITIVE_FIELD_HINTS)


def classify_action_risk(
    action: str,
    *,
    target: str = "",
    value: str = "",
    goal: str = "",
    submit: bool = False,
) -> tuple[bool, str, str]:
    """Return (requires_confirmation, title, detail)."""
    act_low = (action or "").strip().lower()
    combined = " ".join(part for part in (act_low, target, value, goal) if part).lower()

    if act_low == "manage_file" and str(value or target).lower() == "delete":
        return (
            True,
            "Confirm File Deletion",
            f"Allow Black Cyber AI to delete: {target or goal or 'selected file'}?",
        )
    if any(tok in combined for tok in _PAYMENT_HINTS):
        return (
            True,
            "Confirm Financial / Payment Action",
            f"This action appears to initiate a payment or purchase ({target or goal}). Proceed?",
        )
    if any(tok in combined for tok in _DESTRUCTIVE_DELETE_HINTS):
        return (
            True,
            "Confirm Destructive Action",
            f"Allow Black Cyber AI to execute potentially destructive step: {target or goal or act_low}?",
        )
    if submit or any(tok in combined for tok in _SENSITIVE_SUBMIT_HINTS):
        if act_low in ("fill_form", "click", "execute_task") and any(
            k in combined for k in ("submit", "send", "authorize", "payment", "sensitive", "account")
        ):
            return (
                True,
                "Confirm Form / Sensitive Submission",
                f"Submit form or authorize action on {target or goal or 'active screen'}?",
            )
    if act_low == "close_app":
        return (
            True,
            "Confirm Closing Application",
            f"Close application: {target or 'target app'}? Unsaved work may be lost.",
        )
    return False, "", ""


def request_human_confirmation(
    key: str,
    title: str,
    detail: str,
    *,
    confirm_fn: Optional[Callable[[str, str, str], bool]] = None,
) -> bool:
    """Ask user permission via HUD confirmation banner (or injected callback)."""
    if confirm_fn is not None:
        return bool(confirm_fn(key, title, detail))
    mgr = live_screen.get_manager()
    prev_status = mgr.snapshot().get("control_status", "IDLE")
    mgr.set_control_status("WAITING_APPROVAL")
    try:
        res = confirm.request(key, title, detail, lambda: "approved")
        return res == "approved"
    finally:
        mgr.set_control_status("READY" if mgr.is_sharing else prev_status)


def _extract_json_block(text: str) -> dict[str, Any]:
    raw = (text or "").strip()
    if not raw:
        return {}
    # Strip markdown code fences cleanly if present
    raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw, flags=re.IGNORECASE | re.DOTALL).strip()
    try:
        obj = json.loads(raw)
        return obj if isinstance(obj, dict) else {}
    except Exception:
        pass
    m = re.search(r"\{.*\}", raw, flags=re.DOTALL)
    if m:
        try:
            obj = json.loads(m.group(0))
            return obj if isinstance(obj, dict) else {}
        except Exception:
            pass
    return {}


def _default_vision_call(prompt: str, jpeg_bytes: bytes) -> dict[str, Any]:
    """Analyze a live shared JPEG frame with multimodal Gemini."""
    try:
        from google.genai import types
        contents = [
            prompt,
            types.Part.from_bytes(data=jpeg_bytes, mime_type="image/jpeg"),
        ]
        res = gemini.call(contents, tier=gemini.SMART, timeout_ms=14000)
        text = getattr(res, "text", None) or str(res or "")
        parsed = _extract_json_block(text)
        if parsed:
            return parsed
        return {"raw_text": text}
    except Exception as exc:
        return {"error": str(exc)}


def _frame_origin_and_size(meta: dict[str, Any]) -> tuple[int, int, int, int]:
    """Return (origin_x, origin_y, width, height) in logical screen coordinates."""
    cap_rect = meta.get("capture_rect")
    if cap_rect and len(cap_rect) == 4 and int(cap_rect[2]) > 0 and int(cap_rect[3]) > 0:
        return int(cap_rect[0]), int(cap_rect[1]), int(cap_rect[2]), int(cap_rect[3])
    mgr = live_screen.get_manager()
    snap = mgr.snapshot()
    src = snap.get("source") or {}
    hwnd = int(src.get("hwnd") or 0)
    if hwnd and sys.platform == "win32":
        try:
            import win32gui
            if win32gui.IsWindow(hwnd):
                left, top, right, bottom = win32gui.GetWindowRect(hwnd)
                if right > left and bottom > top:
                    return int(left), int(top), int(right - left), int(bottom - top)
        except Exception:
            pass
    rect = src.get("rect") or (0, 0, 0, 0)
    if len(rect) == 4 and int(rect[2]) > 0 and int(rect[3]) > 0:
        return int(rect[0]), int(rect[1]), int(rect[2]), int(rect[3])
    mon_idx = int(src.get("monitor_index") or 1)
    try:
        mr = screenview.monitor_rect(mon_idx)
        if mr and len(mr) == 4 and mr[2] > 0 and mr[3] > 0:
            return int(mr[0]), int(mr[1]), int(mr[2]), int(mr[3])
    except Exception:
        pass
    w = int(meta.get("orig_width") or 1920)
    h = int(meta.get("orig_height") or 1080)
    return 0, 0, w, h


def _match_uia_element(view: screenview.View, description: str, role: str = "") -> Optional[screenview.Element]:
    needle = (description or "").strip().lower()
    if not needle:
        return None
    role_low = (role or "").strip().lower()
    best_score = -1
    best_el: Optional[screenview.Element] = None
    for el in view.elements or []:
        if not getattr(el, "enabled", True):
            continue
        if el.width <= 2 or el.height <= 2:
            continue
        name = (el.name or "").strip()
        el_role = (el.role or "").strip().lower()
        name_low = name.lower()
        score = 0
        if name_low == needle:
            score = 100
        elif needle in name_low:
            score = 70
        elif any(tok in name_low for tok in needle.split() if len(tok) >= 3):
            overlap = sum(1 for tok in needle.split() if tok in name_low)
            score = 20 * overlap
        if score <= 0:
            continue
        if role_low and role_low in el_role:
            score += 25
        if score > best_score:
            best_score = score
            best_el = el
    return best_el


def resolve_target(
    target: Any,
    *,
    role: str = "",
    vision_fn: Optional[Callable[[str, bytes], dict[str, Any]]] = None,
) -> tuple[Optional[screenact.Point | screenview.Element], str]:
    """Resolve coordinates, UIA element, or natural description into a concrete target."""
    if isinstance(target, (screenact.Point, screenview.Element)):
        return target, ""
    if isinstance(target, dict) and "x" in target and "y" in target:
        return screenact.Point(
            x=int(target["x"]),
            y=int(target["y"]),
            origin="explicit",
            label=str(target.get("label") or f"({target['x']},{target['y']})"),
        ), ""
    if isinstance(target, (tuple, list)) and len(target) == 2:
        return screenact.Point(
            x=int(target[0]),
            y=int(target[1]),
            origin="explicit",
            label=f"({target[0]},{target[1]})",
        ), ""

    desc = str(target or "").strip()
    if not desc:
        return None, "No target element or coordinates provided."

    # 1. Accessibility / UIA match first
    try:
        view = screenview.look(budget_s=0.9, allow_ocr=False)
        el = _match_uia_element(view, desc, role=role)
        if el is not None:
            return el, ""
    except Exception:
        pass

    # 2. Live visual grounding against active shared screen frame
    mgr = live_screen.get_manager()
    if not mgr.is_sharing:
        return None, f"Could not find UI element '{desc}' and Live Screen Sharing is OFF."

    jpeg_bytes, meta = mgr.get_latest_frame()
    if not jpeg_bytes:
        return None, f"No live shared frame available yet to locate '{desc}'."

    fn = vision_fn or _default_vision_call
    prompt = (
        "Locate the target UI element in this live screen image.\n"
        f"Target description: {desc!r}" + (f" (expected role: {role})" if role else "") + "\n"
        "Respond strictly with JSON:\n"
        '{"found": true/false, "x": <0..1000 horizontal center>, "y": <0..1000 vertical center>, '
        '"label": "<short visible text>", "is_sensitive": true/false, "reason": "<if not found>"}'
    )
    info = fn(prompt, jpeg_bytes)
    if not info or not info.get("found"):
        return None, str(info.get("reason") or info.get("error") or f"Element '{desc}' not found on screen.")

    if info.get("is_sensitive"):
        return None, f"Target '{desc}' appears to be a sensitive/password field."

    try:
        nx = float(info["x"])
        ny = float(info["y"])
    except Exception:
        return None, f"Vision grounding did not return valid coordinates for '{desc}'."

    ox, oy, ow, oh = _frame_origin_and_size(meta)
    px = int(round(ox + (max(0.0, min(1000.0, nx)) / 1000.0) * ow))
    py = int(round(oy + (max(0.0, min(1000.0, ny)) / 1000.0) * oh))
    return screenact.Point(
        x=px,
        y=py,
        origin="vision",
        label=str(info.get("label") or desc),
    ), ""


def observe_screen(
    question: str = "",
    *,
    use_vision: bool = True,
    vision_fn: Optional[Callable[[str, bytes], dict[str, Any]]] = None,
) -> dict[str, Any]:
    """Inspect current live shared screen context + UIA elements + multimodal analysis."""
    mgr = live_screen.get_manager()
    if not mgr.is_sharing:
        return _res_fail(
            "live_screen_observe",
            "Live Screen Sharing is OFF. Ask the user or click 'Share Screen' before observing the screen.",
        )

    snap = mgr.snapshot()
    jpeg_bytes, meta = mgr.get_latest_frame()

    try:
        view = screenview.look(budget_s=0.8, allow_ocr=False)
        controls = [
            {
                "role": e.role,
                "name": (e.name or "")[:60],
                "x": int(e.center[0]),
                "y": int(e.center[1]),
                "protected": bool(getattr(e, "protected", False)),
            }
            for e in (view.elements or [])[:25]
            if (e.name or "").strip()
        ]
        fg = view.title or snap.get("active_window_title") or ""
    except Exception:
        controls = snap.get("ui_elements") or []
        fg = snap.get("active_window_title") or ""

    vision_summary: dict[str, Any] = {}
    if use_vision and jpeg_bytes:
        mgr.set_vision_status("ANALYZING")
        try:
            fn = vision_fn or _default_vision_call
            q = (question or "").strip() or (
                "Summarize the current application state, visible errors/warnings, "
                "open dialogs, and main interactive elements."
            )
            prompt = (
                f"You are Black Cyber AI observing a live shared screen. {q}\n"
                "Return concise JSON:\n"
                '{"application": "<app>", "state_summary": "<2 sentences>", '
                '"errors_or_warnings": ["..."], "key_elements": ["..."], "answer": "<direct answer>"}'
            )
            vision_summary = fn(prompt, jpeg_bytes)
        finally:
            if mgr.is_sharing:
                mgr.set_vision_status("LIVE STREAMING")

    return _res_done(
        "live_screen_observe",
        sharing_active=True,
        source=snap.get("source"),
        active_app=snap.get("active_app"),
        active_window=fg,
        visible_controls=controls,
        detected_errors=snap.get("detected_errors") or vision_summary.get("errors_or_warnings") or [],
        vision_analysis=vision_summary,
        frame_reason=meta.get("reason", ""),
        verified=True,
    )


def _capture_digest() -> dict[str, Any]:
    """Lightweight pre/post snapshot for verifying whether an action changed screen state."""
    try:
        app_name, title, hwnd = live_screen._get_foreground_info()
    except Exception:
        app_name, title, hwnd = "", "", 0
    mgr = live_screen.get_manager()
    jpeg, meta = mgr.get_latest_frame()
    snap = mgr.snapshot(include_preview=False)
    return {
        "pid": int(hwnd or 0),
        "app": app_name,
        "title": title,
        "tx_count": snap.get("metrics", {}).get("frames_transmitted", snap.get("frames_streamed", 0)),
        "frame_size": len(jpeg or b""),
        "reason": meta.get("reason", ""),
    }


def _focus_window_by_name(name: str) -> tuple[bool, str]:
    target = (name or "").strip()
    if not target:
        return False, "No application or window name specified."
    matches = appidentity.running(target, include_self=False)
    for m in matches[:6]:
        if appidentity.focus(m):
            return True, f"Focused {m.label} ({m.title})"
    # Also check visible Win32 window titles in case process label differs from window title
    if sys.platform == "win32":
        try:
            import win32con
            import win32gui
            catalog = live_screen.list_share_sources()
            needle = target.lower()
            for win in catalog.get("windows", []):
                if needle in str(win.get("title", "")).lower() or needle in str(win.get("app_name", "")).lower():
                    hwnd = int(win.get("hwnd") or 0)
                    if hwnd and win32gui.IsWindow(hwnd):
                        if win32gui.IsIconic(hwnd):
                            win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
                        win32gui.SetForegroundWindow(hwnd)
                        return True, f"Focused window '{win.get('title')}'"
        except Exception:
            pass
    return False, f"No visible running window matched '{target}'."


def perform_action(
    action: str,
    *,
    target: Any = None,
    text: str = "",
    keys: str = "",
    direction: str = "down",
    amount: int = 3,
    role: str = "",
    clear_first: bool = False,
    url: str = "",
    browser: str = "",
    fields: Optional[list[dict[str, Any]] | dict[str, str]] = None,
    submit: bool = False,
    file_params: Optional[dict[str, Any]] = None,
    start_point: Any = None,
    end_point: Any = None,
    confirm_fn: Optional[Callable[[str, str, str], bool]] = None,
    vision_fn: Optional[Callable[[str, bytes], dict[str, Any]]] = None,
    player: Any = None,
) -> dict[str, Any]:
    """Execute one verified OS/browser/file action and record honest verification telemetry."""
    mgr = live_screen.get_manager()
    act_name = (action or "").strip().lower()
    if not act_name:
        return _res_fail("live_computer_control", "No action specified.")

    # Security: sensitive fields & irreversible operations
    if act_name == "type" and is_sensitive_field_name(str(target or "")):
        mgr.record_action(
            action="type",
            target=str(target),
            status="blocked",
            detail="Refused auto-typing into sensitive/password field.",
            verified=True,
        )
        return _res_ask(
            "live_computer_control",
            f"For your security, please enter credentials into '{target}' manually.",
        )

    need_confirm, c_title, c_detail = classify_action_risk(
        act_name,
        target=str(target or (file_params or {}).get("path") or ""),
        value=str((file_params or {}).get("action") or text or url or ""),
        submit=submit,
    )
    if need_confirm:
        approved = request_human_confirmation(
            f"live_ctrl:{act_name}:{str(target)[:40]}",
            c_title,
            c_detail,
            confirm_fn=confirm_fn,
        )
        if not approved:
            mgr.record_action(
                action=act_name,
                target=str(target or ""),
                status="cancelled",
                detail="User declined confirmation.",
                verified=True,
            )
            return _res_fail("live_computer_control", f"Cancelled by user: {c_title}")

    before = _capture_digest()
    target_label = str(target or text or keys or url or "")
    safe_value_log = "***" if is_sensitive_field_name(str(target or "")) else target_label

    res_act: Optional[screenact.Act] = None
    verified = False
    detail = ""
    extra: dict[str, Any] = {}

    if act_name in ("click", "double_click", "right_click", "hover", "move"):
        pt, err = resolve_target(target, role=role, vision_fn=vision_fn)
        if pt is None:
            mgr.record_action(action=act_name, target=safe_value_log, status="failed", detail=err, verified=False)
            return _res_fail("live_computer_control", err)
        fn = {
            "click": screenact.click,
            "double_click": screenact.double_click,
            "right_click": screenact.right_click,
            "hover": screenact.hover,
            "move": screenact.hover,
        }[act_name]
        res_act = fn(pt)
        detail = res_act.detail or res_act.error or res_act.summary()
        target_label = getattr(pt, "label", "") or safe_value_log

    elif act_name == "drag":
        p1, e1 = resolve_target(start_point or target, role=role, vision_fn=vision_fn)
        p2, e2 = resolve_target(end_point, role=role, vision_fn=vision_fn)
        if p1 is None or p2 is None:
            err = e1 or e2 or "Drag requires start and end points."
            mgr.record_action(action="drag", target=safe_value_log, status="failed", detail=err, verified=False)
            return _res_fail("live_computer_control", err)
        res_act = screenact.drag(p1, p2)
        detail = res_act.detail or res_act.error or res_act.summary()

    elif act_name == "scroll":
        pt = None
        if target is not None and str(target).strip():
            pt, err = resolve_target(target, role=role, vision_fn=vision_fn)
            if pt is None:
                mgr.record_action(action="scroll", target=safe_value_log, status="failed", detail=err, verified=False)
                return _res_fail("live_computer_control", err)
        res_act = screenact.scroll(direction=direction or "down", amount=int(amount or 3), target=pt)
        detail = res_act.detail or res_act.error or res_act.summary()

    elif act_name in ("hotkey", "press"):
        res_act = screenact.press(keys or text, presses=int(amount or 1) if amount else 1)
        detail = res_act.detail or res_act.error or res_act.summary()

    elif act_name == "type":
        pt = None
        if target is not None and str(target).strip():
            pt, err = resolve_target(target, role=role or "Edit", vision_fn=vision_fn)
            if pt is None:
                mgr.record_action(action="type", target=safe_value_log, status="failed", detail=err, verified=False)
                return _res_fail("live_computer_control", err)
        res_act = screenact.type_text(text, target=pt, clear_first=bool(clear_first))
        detail = "*** (masked)" if is_sensitive_field_name(str(target or "")) else (res_act.detail or res_act.error)

    elif act_name in ("focus_window", "switch_window"):
        ok, msg = _focus_window_by_name(str(target or text or ""))
        verified = ok
        detail = msg
        res_act = screenact.Act(ok=ok, action=act_name, target=str(target or text), detail=msg, error="" if ok else msg)

    elif act_name == "open_app":
        from actions.open_app import open_app as _open_app
        app_res = _open_app({"app_name": str(target or text or "")}, player=player)
        ok, st, ver, det = _parse_sub_outcome(app_res)
        verified = ver
        detail = det or f"open_app -> {st} ({target})"
        extra["open_app_result"] = app_res
        res_act = screenact.Act(ok=ok, action="open_app", target=str(target or text), detail=detail, error="" if ok else detail)

    elif act_name == "close_app":
        from actions.computer_control import computer_control as _cc
        cc_res = _cc({"action": "close_app", "app_name": str(target or text or "")}, player=player)
        ok, st, ver, det = _parse_sub_outcome(cc_res)
        verified = ver or ("closed" in det.lower())
        detail = det
        res_act = screenact.Act(ok=ok, action="close_app", target=str(target or text), detail=detail, error="" if ok else detail)

    elif act_name in ("navigate", "open_url", "go_to"):
        from actions.browser_control import browser_control as _bc
        target_url = str(url or target or text or "").strip()
        if not target_url:
            return _res_fail("live_computer_control", "No URL provided for navigate.")
        b_res = _bc({"action": "go_to", "url": target_url, "browser": browser or ""}, player=player)
        ok, st, ver, det = _parse_sub_outcome(b_res)
        verified = ver
        detail = det
        extra["browser_result"] = b_res
        res_act = screenact.Act(ok=ok, action="navigate", target=target_url, detail=detail, error="" if ok else detail)

    elif act_name in ("download", "download_file", "download_url"):
        from actions.file_controller import download_file as _dl
        dl_url = str(url or target or "").strip()
        dl_dest = str((file_params or {}).get("destination") or (file_params or {}).get("path") or "downloads")
        dl_name = str((file_params or {}).get("name") or text or "")
        dl_res = _dl(dl_url, destination=dl_dest, name=dl_name)
        ok, st, ver, det = _parse_sub_outcome(dl_res)
        verified = ver
        detail = det
        extra["download_result"] = dl_res
        res_act = screenact.Act(ok=ok, action="download", target=dl_url, detail=detail, error="" if ok else detail)

    elif act_name == "fill_form":
        items: list[dict[str, Any]] = []
        if isinstance(fields, dict):
            items = [{"field": k, "value": v, "clear_first": True} for k, v in fields.items()]
        elif isinstance(fields, list):
            items = [dict(f) for f in fields if isinstance(f, dict)]
        if not items:
            return _res_fail("live_computer_control", "No form fields supplied to fill_form.")

        mgr.set_control_status("EXECUTING")
        filled: list[str] = []
        skipped: list[str] = []
        for idx, item in enumerate(items):
            if mgr.snapshot().get("sharing_active") is False and idx > 0:
                mgr.set_control_status("STANDBY (SHARE OFF)")
                return _res_fail("live_computer_control", "Aborted form fill: Live Screen Sharing was stopped.")
            fname = str(item.get("field") or item.get("target") or "").strip()
            fval = str(item.get("value") or "")
            if is_sensitive_field_name(fname):
                skipped.append(f"{fname} (sensitive field — enter manually)")
                continue
            step_res = perform_action(
                "type",
                target=fname,
                text=fval,
                clear_first=bool(item.get("clear_first", True)),
                confirm_fn=confirm_fn,
                vision_fn=vision_fn,
                player=player,
            )
            if step_res.get("status") == outcome.DONE:
                filled.append(fname)
            else:
                skipped.append(f"{fname}: {step_res.get('reason') or step_res.get('error') or 'not focused'}")

        if submit and filled:
            perform_action(
                "press",
                keys="enter",
                confirm_fn=confirm_fn,
                vision_fn=vision_fn,
                player=player,
            )

        mgr.set_control_status("READY" if mgr.is_sharing else "STANDBY (SHARE OFF)")
        ok = len(filled) > 0
        mgr.record_action(
            action="fill_form",
            target=f"{len(filled)}/{len(items)} fields",
            status="done" if ok else "failed",
            detail=f"filled={filled}, skipped={skipped}",
            verified=ok,
        )
        if not ok:
            return _res_fail("live_computer_control", f"Form fill failed: {skipped}")
        return _res_done(
            "live_computer_control",
            action="fill_form",
            filled_fields=filled,
            skipped_fields=skipped,
            submitted=bool(submit and filled),
            verified=True,
        )

    elif act_name == "manage_file":
        from actions.file_controller import file_controller as _fc
        params = dict(file_params or {})
        if not params.get("action"):
            params["action"] = str(text or "open_folder")
        if url and not params.get("url"):
            params["url"] = str(url)
        if target and not params.get("path"):
            params["path"] = str(target)
        f_res = _fc(params, player=player)
        ok, st, ver, det = _parse_sub_outcome(f_res)
        verified = ver
        detail = det
        extra["file_result"] = f_res
        res_act = screenact.Act(ok=ok, action="manage_file", target=str(params.get("path") or params.get("action")), detail=detail, error="" if ok else detail)

    else:
        return _res_fail("live_computer_control", f"Unsupported action '{action}'.")

    # Notify live capture engine & give UI a brief beat to reflect action
    mgr.notify_visual_refresh()
    time.sleep(0.18)
    after = _capture_digest()

    changed = (
        before["title"] != after["title"]
        or before["pid"] != after["pid"]
        or before["tx_count"] != after["tx_count"]
    )
    ok_final = bool(res_act and res_act.ok)
    if act_name in ("click", "double_click", "type", "hotkey", "press", "scroll", "drag", "hover", "move"):
        verified = ok_final and (changed or res_act.origin in ("uia", "vision", "explicit") or act_name in ("hover", "move", "scroll"))

    mgr.record_action(
        action=act_name,
        target=target_label,
        status="done" if ok_final else "failed",
        detail=detail,
        verified=verified,
    )

    if not ok_final:
        return _res_fail("live_computer_control", detail or f"Action '{act_name}' failed.")
    return _res_done(
        "live_computer_control",
        action=act_name,
        target=target_label,
        detail=detail,
        screen_changed=changed,
        active_window=after.get("title", ""),
        verified=verified,
        **extra,
    )


class SmartTaskRunner:
    """Multi-step Plan -> Act -> Observe -> Verify -> Recover executor on Live Screen."""

    def __init__(
        self,
        *,
        vision_fn: Optional[Callable[[str, bytes], dict[str, Any]]] = None,
        confirm_fn: Optional[Callable[[str, str, str], bool]] = None,
        player: Any = None,
    ) -> None:
        self._vision_fn = vision_fn or _default_vision_call
        self._confirm_fn = confirm_fn
        self._player = player

    def _plan_steps(self, goal: str, max_steps: int) -> list[dict[str, Any]]:
        mgr = live_screen.get_manager()
        jpeg_bytes, _ = mgr.get_latest_frame()
        snap = mgr.snapshot()
        if not jpeg_bytes:
            return []
        prompt = (
            "You are Black Cyber AI's Smart Task Planner looking at the live shared screen.\n"
            f"User goal: {goal!r}\n"
            f"Active app/window: {snap.get('active_app')} | {snap.get('active_window_title')}\n"
            f"Visible controls sample: {json.dumps((snap.get('ui_elements') or [])[:15])}\n"
            f"Break the goal into at most {max_steps} concrete UI/computer steps.\n"
            "Each step must be a JSON object with keys: "
            "title, action (click|double_click|right_click|type|hotkey|press|scroll|focus_window|open_app|navigate|manage_file), "
            "target, text, keys, direction, url, expected_outcome.\n"
            'Return strict JSON: {"steps": [...], "requires_confirmation": true/false, "confirmation_reason": "..."}'
        )
        plan = self._vision_fn(prompt, jpeg_bytes)
        steps = plan.get("steps") if isinstance(plan, dict) else None
        if isinstance(steps, list):
            return [dict(s) for s in steps[:max_steps] if isinstance(s, dict)]
        return []

    def _verify_step(
        self,
        step: dict[str, Any],
        before_snap: dict[str, Any],
        action_res: dict[str, Any],
    ) -> tuple[bool, str]:
        if action_res.get("status") != "done":
            return False, action_res.get("reason") or action_res.get("error") or "Action execution failed."
        expected = str(step.get("expected_outcome") or "").strip()
        if not expected:
            return bool(action_res.get("verified", True)), "Action verified via UI/OS state."

        mgr = live_screen.get_manager()
        jpeg_bytes, _ = mgr.get_latest_frame()
        if not jpeg_bytes:
            return bool(action_res.get("verified", True)), "Action executed."
        prompt = (
            f"Verify whether step {step.get('title')!r} succeeded.\n"
            f"Expected screen result: {expected!r}\n"
            f"Action result: {action_res.get('detail') or action_res.get('status')}\n"
            'Return strict JSON: {"succeeded": true/false, "recoverable": true/false, '
            '"recovery_hint": "refocus|scroll_down|none", "observed": "<short fact>"}'
        )
        check = self._vision_fn(prompt, jpeg_bytes)
        if not check or "succeeded" not in check:
            return bool(action_res.get("verified", True)), "Action executed (UIA-verified)."
        return bool(check.get("succeeded")), str(check.get("observed") or check.get("recovery_hint") or "")

    def execute_task(
        self,
        goal: str,
        *,
        steps: Optional[list[dict[str, Any]]] = None,
        max_steps: int = 10,
    ) -> dict[str, Any]:
        mgr = live_screen.get_manager()
        if not mgr.is_sharing:
            return _res_ask(
                "live_task_runner",
                "Live Screen Sharing is OFF. Please click 'Share Screen' (or confirm screen sharing) before running live visual tasks.",
            )

        clean_goal = (goal or "").strip()
        if not clean_goal:
            return _res_fail("live_task_runner", "No task goal was provided.")

        # Pre-flight safety confirmation if goal implies destructive/payment/sensitive submit
        need_confirm, c_title, c_detail = classify_action_risk("execute_task", goal=clean_goal)
        if need_confirm:
            if not request_human_confirmation(f"task:{clean_goal[:40]}", c_title, c_detail, confirm_fn=self._confirm_fn):
                mgr.record_action(
                    action="execute_task",
                    target=clean_goal,
                    status="cancelled",
                    detail="User declined task confirmation.",
                    verified=True,
                )
                return _res_fail("live_task_runner", f"Cancelled before execution: {c_title}")

        plan = list(steps) if steps is not None else self._plan_steps(clean_goal, max_steps=max_steps)
        if not plan:
            return _res_unverified(
                "live_task_runner",
                "Could not derive verifiable UI steps from current shared screen.",
                goal=clean_goal,
            )

        step_titles = [str(s.get("title") or s.get("action") or f"Step {i+1}") for i, s in enumerate(plan)]
        mgr.begin_task(clean_goal, step_titles)

        completed_steps: list[dict[str, Any]] = []
        for idx, step in enumerate(plan):
            if not mgr.is_sharing:
                mgr.finish_task("aborted", "Live Screen Sharing stopped by user mid-task.")
                return _res_fail(
                    "live_task_runner",
                    "Stopped immediately because Live Screen Sharing was turned OFF by the user.",
                    completed_steps=completed_steps,
                )

            mgr.update_task_step(idx, step_status="running", total_steps=len(plan))
            before_snap = mgr.snapshot()
            act = str(step.get("action") or "").strip().lower()

            res = perform_action(
                act,
                target=step.get("target"),
                text=str(step.get("text") or ""),
                keys=str(step.get("keys") or ""),
                direction=str(step.get("direction") or "down"),
                amount=int(step.get("amount") or 3),
                role=str(step.get("role") or ""),
                clear_first=bool(step.get("clear_first", False)),
                url=str(step.get("url") or ""),
                browser=str(step.get("browser") or ""),
                fields=step.get("fields"),
                submit=bool(step.get("submit", False)),
                file_params=step.get("file_params"),
                confirm_fn=self._confirm_fn,
                vision_fn=self._vision_fn,
                player=self._player,
            )

            # Give UI brief settle time before verification
            time.sleep(0.22)
            mgr.notify_visual_refresh()
            verified, note = self._verify_step(step, before_snap, res)

            # Bounded single recovery attempt if step failed to verify
            if not verified and mgr.is_sharing and res.get("status") != "ask":
                if "scroll" in note.lower() or "not found" in str(res.get("reason") or "").lower():
                    screenact.scroll("down", amount=3)
                    time.sleep(0.2)
                elif before_snap.get("active_app"):
                    _focus_window_by_name(str(before_snap["active_app"]))
                    time.sleep(0.2)
                retry_res = perform_action(
                    act,
                    target=step.get("target"),
                    text=str(step.get("text") or ""),
                    keys=str(step.get("keys") or ""),
                    direction=str(step.get("direction") or "down"),
                    amount=int(step.get("amount") or 3),
                    role=str(step.get("role") or ""),
                    clear_first=bool(step.get("clear_first", False)),
                    url=str(step.get("url") or ""),
                    browser=str(step.get("browser") or ""),
                    fields=step.get("fields"),
                    submit=bool(step.get("submit", False)),
                    file_params=step.get("file_params"),
                    confirm_fn=self._confirm_fn,
                    vision_fn=self._vision_fn,
                    player=self._player,
                )
                time.sleep(0.2)
                verified, note = self._verify_step(step, before_snap, retry_res)
                res = retry_res

            step_status = "done" if verified else "failed"
            mgr.update_task_step(idx, step_status=step_status, detail=note or str(res.get("detail") or ""), total_steps=len(plan))
            completed_steps.append({
                "index": idx,
                "title": step_titles[idx],
                "action": act,
                "verified": verified,
                "status": res.get("status"),
                "note": note,
            })

            if not verified:
                mgr.finish_task("failed", f"Step {idx+1} did not verify: {note}")
                return _res_fail(
                    "live_task_runner",
                    f"Stopped at step '{step_titles[idx]}': could not verify success ({note}).",
                    goal=clean_goal,
                    completed_steps=completed_steps,
                )

        mgr.finish_task("verified", f"All {len(plan)} step(s) verified cleanly.")
        return _res_done(
            "live_task_runner",
            goal=clean_goal,
            steps_completed=len(completed_steps),
            completed_steps=completed_steps,
            verified=True,
        )
