"""Message management API with validation, confirmation, and task lifecycle."""

from __future__ import annotations

import threading

from flask import Blueprint, current_app, jsonify

from routes.helpers import api_error, get_json_body, handle_service_error, require_panel_auth
from services.security import validate_message_text, validate_thread_id

messages_bp = Blueprint("messages", __name__, url_prefix="/api/messages")
_send_inflight_lock = threading.Lock()
_send_inflight: set[tuple[int, str]] = set()


@messages_bp.route("/preview", methods=["POST"])
@require_panel_auth
def preview_message():
    cfg = current_app.config["SFP_CONFIG"]
    db = current_app.extensions["db"]
    data = get_json_body()
    try:
        account_id = int(data.get("account_id"))
    except (TypeError, ValueError):
        return api_error("Valid account_id is required.", status=400)
    account = db.get_account(account_id)
    if not account:
        return api_error("Account not found.", status=404)
    try:
        text = validate_message_text(str(data.get("message") or ""), max_length=cfg.MAX_MESSAGE_LENGTH)
    except ValueError as exc:
        return api_error(str(exc), status=400)

    raw_ids = data.get("thread_ids") or []
    if not isinstance(raw_ids, list) or not raw_ids:
        return api_error("Select at least one group thread.", status=400)

    targets = []
    for raw_id in dict.fromkeys(str(t).strip() for t in raw_ids if str(t).strip()):
        try:
            tid = validate_thread_id(raw_id)
        except ValueError as exc:
            return api_error(str(exc), status=400)
        group = db.get_group(account_id, tid)
        targets.append(
            {
                "thread_id": tid,
                "title": group["title"] if group else f"Thread {tid[-6:]}",
                "participant_count": group["participant_count"] if group else 0,
            }
        )

    settings = db.get_settings(account_id)
    return jsonify(
        {
            "ok": True,
            "preview": {
                "account_label": account["label"],
                "account_username": account["username"],
                "message": text,
                "character_count": len(text),
                "targets": targets,
                "delay_sec": settings["message_delay_sec"],
                "pause_after_ops": settings["pause_after_ops"],
                "pause_duration_sec": settings["pause_duration_sec"],
            },
        }
    )


@messages_bp.route("/send", methods=["POST"])
@require_panel_auth
def send_single_message():
    ig = current_app.extensions["ig_service"]
    data = get_json_body()
    if not bool(data.get("confirmed")):
        return api_error("Manual send confirmation is required.", status=400, error_type="confirmation_required")
    if not bool(data.get("consent_confirmed", True)):
        return api_error("Confirm that this group and its recipients are authorized and consenting.", status=400, error_type="consent_required")
    try:
        account_id = int(data.get("account_id"))
    except (TypeError, ValueError):
        return api_error("Valid account_id is required.", status=400)

    thread_id = str(data.get("thread_id") or "")
    message = str(data.get("message") or "")
    key = (account_id, thread_id.strip())
    with _send_inflight_lock:
        if key in _send_inflight:
            return api_error("A message send is already in progress for this group. Please wait.", status=409, error_type="duplicate_send")
        _send_inflight.add(key)
    try:
        result = ig.send_message(account_id, thread_id, message)
        return jsonify({"ok": True, "result": result, "message": f"Message delivered to '{result['thread_title']}'."})
    except Exception as exc:
        return handle_service_error(exc)
    finally:
        with _send_inflight_lock:
            _send_inflight.discard(key)


@messages_bp.route("/test", methods=["POST"])
@require_panel_auth
def send_test_message():
    ig = current_app.extensions["ig_service"]
    db = current_app.extensions["db"]
    data = get_json_body()
    if not bool(data.get("confirmed")):
        return api_error("Manual confirmation is required before sending a test message.", status=400, error_type="confirmation_required")
    try:
        account_id = int(data.get("account_id"))
    except (TypeError, ValueError):
        return api_error("Valid account_id is required.", status=400)

    account = db.get_account(account_id)
    if not account:
        return api_error("Account not found.", status=404)

    thread_id = str(data.get("thread_id") or "").strip()
    if not thread_id:
        selected = db.list_groups(account_id, selected_only=True)
        if selected:
            thread_id = selected[0]["thread_id"]
        else:
            return api_error("Select a group chat first to send a test message.", status=400)

    settings = db.get_settings(account_id)
    raw_msg = str(data.get("message") or settings.get("message_template") or "").strip()
    test_text = raw_msg or "Test message from SINISTER FAST PANEL"
    if not test_text.startswith("[TEST]") and bool(data.get("prefix_test", True)):
        test_text = f"[TEST] {test_text}"

    key = (account_id, thread_id)
    with _send_inflight_lock:
        if key in _send_inflight:
            return api_error("A test message is already in progress for this group.", status=409, error_type="duplicate_send")
        _send_inflight.add(key)
    try:
        result = ig.send_message(account_id, thread_id, test_text)
        return jsonify(
            {
                "ok": True,
                "result": result,
                "test_message": test_text,
                "message": f"Test message delivered to '{result['thread_title']}'.",
            }
        )
    except Exception as exc:
        return handle_service_error(exc)
    finally:
        with _send_inflight_lock:
            _send_inflight.discard(key)


@messages_bp.route("/task", methods=["POST"])
@require_panel_auth
def start_message_task():
    tm = current_app.extensions["task_manager"]
    data = get_json_body()
    if not bool(data.get("confirmed")):
        return api_error("Manual confirmation is required before starting a message task.", status=400, error_type="confirmation_required")
    if not bool(data.get("consent_confirmed", True)):
        return api_error("Confirm that selected groups and recipients are authorized and consenting.", status=400, error_type="consent_required")
    try:
        account_id = int(data.get("account_id"))
    except (TypeError, ValueError):
        return api_error("Valid account_id is required.", status=400)
    thread_ids = data.get("thread_ids")
    if not isinstance(thread_ids, list):
        return api_error("thread_ids must be an array.", status=400)
    message = str(data.get("message") or "")
    try:
        delay_val = int(data["delay_sec"]) if data.get("delay_sec") not in (None, "") else None
        cooldown_val = int(data["cooldown_sec"]) if data.get("cooldown_sec") not in (None, "") else None
        cooldown_after_val = int(data["cooldown_after"]) if data.get("cooldown_after") not in (None, "") else None
        cycles_val = int(data["cycles"]) if data.get("cycles") not in (None, "") else 1
        task = tm.start_message_task(
            account_id=account_id,
            thread_ids=[str(t) for t in thread_ids],
            message_text=message,
            confirmed=True,
            delay_override=delay_val,
            cooldown_override=cooldown_val,
            cooldown_after_override=cooldown_after_val,
            cycles=cycles_val,
            prefix=str(data.get("prefix") or ""),
            target_name=str(data.get("target_name") or ""),
            rotation_mode=str(data.get("rotation_mode") or "sequential"),
            single_mode=bool(data.get("single_mode", False)),
        )
        return jsonify({"ok": True, "task": task, "message": f"Started message task #{task['id']}."}), 201
    except Exception as exc:
        return handle_service_error(exc)


@messages_bp.route("/fast", methods=["POST"])
@require_panel_auth
def start_fast_message_task():
    tm = current_app.extensions["task_manager"]
    data = get_json_body()
    if not bool(data.get("confirmed")):
        return api_error("Manual confirmation is required before starting Fast Messaging.", status=400, error_type="confirmation_required")
    try:
        account_id = int(data.get("account_id"))
    except (TypeError, ValueError):
        return api_error("Valid account_id is required.", status=400)
    thread_ids = data.get("thread_ids")
    if not isinstance(thread_ids, list):
        return api_error("thread_ids must be an array.", status=400)
    message = str(data.get("message") or "")
    try:
        delay_val = int(data["delay_sec"]) if data.get("delay_sec") not in (None, "") else None
        cooldown_val = int(data["cooldown_sec"]) if data.get("cooldown_sec") not in (None, "") else None
        cooldown_after_val = int(data["cooldown_after"]) if data.get("cooldown_after") not in (None, "") else None
        cycles_val = int(data["cycles"]) if data.get("cycles") not in (None, "") else 1
        task = tm.start_fast_message_task(
            account_id=account_id,
            thread_ids=[str(t) for t in thread_ids],
            message_text=message,
            confirmed=True,
            delay_override=delay_val,
            cooldown_override=cooldown_val,
            cooldown_after_override=cooldown_after_val,
            cycles=cycles_val,
            prefix=str(data.get("prefix") or ""),
            target_name=str(data.get("target_name") or ""),
            rotation_mode=str(data.get("rotation_mode") or "sequential"),
        )
        return jsonify({"ok": True, "task": task, "message": f"Started Fast Messaging task #{task['id']}."}), 201
    except Exception as exc:
        return handle_service_error(exc)
