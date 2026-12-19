"""Multi-account management, authentication, reconnection, edit, and independent settings API."""

from __future__ import annotations

import json

from flask import Blueprint, current_app, jsonify, request

from routes.helpers import api_error, get_json_body, handle_service_error, parse_positive_int, require_panel_auth

accounts_bp = Blueprint("accounts", __name__, url_prefix="/api/accounts")


@accounts_bp.route("", methods=["GET"])
@require_panel_auth
def list_accounts():
    db = current_app.extensions["db"]
    accounts = db.list_accounts()
    return jsonify({"ok": True, "accounts": accounts})


@accounts_bp.route("/stop_all", methods=["POST"])
@require_panel_auth
def stop_all_accounts():
    tm = current_app.extensions["task_manager"]
    db = current_app.extensions["db"]
    count = tm.stop_all()
    db.add_log(
        category="tasks",
        level="warning",
        action="stop_all_tasks",
        message=f"Stopped {count} active background task(s) across all accounts.",
        status="stopped",
    )
    return jsonify({"ok": True, "stopped_count": count, "message": f"Stopped {count} running task(s)."})


@accounts_bp.route("/<int:account_id>", methods=["GET"])
@require_panel_auth
def get_account(account_id: int):
    db = current_app.extensions["db"]
    account = db.get_account(account_id)
    if not account:
        return api_error("Account not found.", status=404, error_type="account_not_found")
    settings = db.get_settings(account_id)
    logs = db.list_logs(account_id=account_id, limit=40)
    return jsonify({"ok": True, "account": account, "settings": settings, "logs": logs})


@accounts_bp.route("/<int:account_id>", methods=["PUT", "PATCH"])
@require_panel_auth
def edit_account(account_id: int):
    """Edit account display name / label without altering session credentials or other accounts."""
    db = current_app.extensions["db"]
    account = db.get_account(account_id)
    if not account:
        return api_error("Account not found.", status=404, error_type="account_not_found")
    data = get_json_body()
    new_label = str(data.get("label") or "").strip()[:60]
    if not new_label:
        return api_error("Account name cannot be empty.", status=400, error_type="validation_error")
    db.update_account(account_id, label=new_label)
    db.add_log(
        category="settings",
        level="info",
        action="account_updated",
        message=f"Renamed account '{account['label']}' → '{new_label}'.",
        account_id=account_id,
        status="success",
    )
    return jsonify({"ok": True, "account": db.get_account(account_id), "message": "Account updated."})


@accounts_bp.route("/login/session", methods=["POST"])
@require_panel_auth
def login_session():
    ig = current_app.extensions["ig_service"]
    data = get_json_body()
    raw_session = str(data.get("session_input") or data.get("sessionid") or "")
    label = str(data.get("label") or "").strip()[:60]
    existing_id = data.get("account_id")
    account_id = int(existing_id) if existing_id not in (None, "") else None
    try:
        account = ig.login_with_sessionid(raw_session, label=label, existing_account_id=account_id)
        return (
            jsonify({"ok": True, "account": account, "message": f"Connected {account['label']} via isolated backend session."}),
            201 if account_id is None else 200,
        )
    except Exception as exc:
        return handle_service_error(exc)


@accounts_bp.route("/login/password", methods=["POST"])
@require_panel_auth
def login_password():
    ig = current_app.extensions["ig_service"]
    data = get_json_body()
    username = str(data.get("username") or "")
    password = str(data.get("password") or "")
    label = str(data.get("label") or "").strip()[:60]
    verification_code = str(data.get("verification_code") or "").strip()
    challenge_code = str(data.get("challenge_code") or "").strip()
    existing_id = data.get("account_id")
    account_id = int(existing_id) if existing_id not in (None, "") else None
    try:
        account = ig.login_with_credentials(
            username=username,
            password=password,
            label=label,
            verification_code=verification_code,
            challenge_code=challenge_code,
            existing_account_id=account_id,
        )
        return (
            jsonify({"ok": True, "account": account, "message": f"Connected {account['label']}. Password was not stored."}),
            201 if account_id is None else 200,
        )
    except Exception as exc:
        return handle_service_error(exc)


@accounts_bp.route("/<int:account_id>/disconnect", methods=["POST"])
@require_panel_auth
def disconnect_account(account_id: int):
    ig = current_app.extensions["ig_service"]
    tm = current_app.extensions["task_manager"]
    try:
        tm.stop_all_for_account(account_id)
        account = ig.disconnect_account(account_id)
        return jsonify({"ok": True, "account": account, "message": "Account disconnected from panel. Browser sessions untouched."})
    except Exception as exc:
        return handle_service_error(exc)


@accounts_bp.route("/<int:account_id>/reconnect", methods=["POST"])
@require_panel_auth
def reconnect_account(account_id: int):
    ig = current_app.extensions["ig_service"]
    try:
        account = ig.reconnect_account(account_id)
        return jsonify({"ok": True, "account": account, "message": f"Reconnected {account['label']} successfully."})
    except Exception as exc:
        return handle_service_error(exc)


@accounts_bp.route("/<int:account_id>/switch", methods=["POST"])
@require_panel_auth
def switch_account(account_id: int):
    db = current_app.extensions["db"]
    if not db.set_active_account(account_id):
        return api_error("Account not found.", status=404, error_type="account_not_found")
    account = db.get_account(account_id)
    return jsonify({"ok": True, "account": account})


@accounts_bp.route("/<int:account_id>", methods=["DELETE"])
@require_panel_auth
def remove_account(account_id: int):
    db = current_app.extensions["db"]
    ig = current_app.extensions["ig_service"]
    tm = current_app.extensions["task_manager"]
    account = db.get_account(account_id)
    if not account:
        return api_error("Account not found.", status=404, error_type="account_not_found")
    tm.stop_all_for_account(account_id)
    ig.remove_account_runtime(account_id)
    db.delete_account(account_id)
    db.add_log(
        category="auth",
        level="info",
        action="account_removed",
        message=f"Removed account '{account['label']}' from panel (browser session untouched).",
        status="removed",
    )
    return jsonify({"ok": True, "message": f"Removed {account['label']} from SINISTER FAST PANEL."})


@accounts_bp.route("/<int:account_id>/settings", methods=["GET"])
@require_panel_auth
def get_settings(account_id: int):
    db = current_app.extensions["db"]
    if not db.get_account(account_id):
        return api_error("Account not found.", status=404, error_type="account_not_found")
    return jsonify({"ok": True, "settings": db.get_settings(account_id)})


@accounts_bp.route("/<int:account_id>/settings", methods=["PUT", "POST"])
@require_panel_auth
def update_settings(account_id: int):
    db = current_app.extensions["db"]
    cfg = current_app.config["SFP_CONFIG"]
    if not db.get_account(account_id):
        return api_error("Account not found.", status=404, error_type="account_not_found")
    data = get_json_body()
    try:
        updates = {}
        int_fields = [
            ("message_delay_sec", cfg.DEFAULT_MESSAGE_DELAY, cfg.MIN_MESSAGE_DELAY, cfg.MAX_MESSAGE_DELAY, "Message delay (seconds)"),
            ("rename_delay_sec", cfg.DEFAULT_RENAME_DELAY, cfg.MIN_RENAME_DELAY, cfg.MAX_RENAME_DELAY, "Rename delay (seconds)"),
            ("pause_after_ops", cfg.DEFAULT_PAUSE_AFTER, cfg.MIN_PAUSE_AFTER, cfg.MAX_PAUSE_AFTER, "Pause after operations"),
            ("pause_duration_sec", cfg.DEFAULT_PAUSE_DURATION, cfg.MIN_PAUSE_DURATION, cfg.MAX_PAUSE_DURATION, "Cooldown duration (seconds)"),
            ("max_ops_per_task", cfg.DEFAULT_TASK_OPERATIONS, 1, cfg.MAX_TASK_OPERATIONS, "Max operations per task"),
            ("single_gc_delay_sec", cfg.DEFAULT_MESSAGE_DELAY, cfg.MIN_MESSAGE_DELAY, cfg.MAX_MESSAGE_DELAY, "Single GC delay (seconds)"),
            ("single_gc_cooldown_sec", cfg.DEFAULT_PAUSE_DURATION, cfg.MIN_PAUSE_DURATION, cfg.MAX_PAUSE_DURATION, "Single GC cooldown (seconds)"),
            ("single_gc_cooldown_after", cfg.DEFAULT_PAUSE_AFTER, cfg.MIN_PAUSE_AFTER, cfg.MAX_PAUSE_AFTER, "Single GC cooldown after messages"),
            ("single_gc_cycles", cfg.DEFAULT_TASK_CYCLES, 0, cfg.MAX_TASK_CYCLES, "Single GC cycles (0 = continuous)"),
            ("multi_gc_delay_sec", cfg.DEFAULT_MESSAGE_DELAY, cfg.MIN_MESSAGE_DELAY, cfg.MAX_MESSAGE_DELAY, "Multi GC delay (seconds)"),
            ("multi_gc_cooldown_sec", cfg.DEFAULT_PAUSE_DURATION, cfg.MIN_PAUSE_DURATION, cfg.MAX_PAUSE_DURATION, "Multi GC cooldown (seconds)"),
            ("multi_gc_cooldown_after", cfg.DEFAULT_PAUSE_AFTER, cfg.MIN_PAUSE_AFTER, cfg.MAX_PAUSE_AFTER, "Multi GC cooldown after messages"),
            ("multi_gc_cycles", 3, 0, cfg.MAX_TASK_CYCLES, "Multi GC cycles (0 = continuous)"),
            ("fast_message_delay_sec", cfg.DEFAULT_FAST_DELAY, cfg.MIN_FAST_DELAY, cfg.MAX_MESSAGE_DELAY, "Fast message delay (seconds)"),
            ("fast_message_cooldown_sec", cfg.DEFAULT_PAUSE_DURATION, cfg.MIN_PAUSE_DURATION, cfg.MAX_PAUSE_DURATION, "Fast message cooldown (seconds)"),
            ("fast_cooldown_after_msgs", cfg.DEFAULT_PAUSE_AFTER, cfg.MIN_PAUSE_AFTER, cfg.MAX_PAUSE_AFTER, "Fast cooldown after messages"),
            ("fast_message_cycles", cfg.DEFAULT_TASK_CYCLES, 0, cfg.MAX_TASK_CYCLES, "Fast message cycles (0 = continuous)"),
            ("rename_cooldown_sec", cfg.DEFAULT_PAUSE_DURATION, cfg.MIN_PAUSE_DURATION, cfg.MAX_PAUSE_DURATION, "Rename cooldown (seconds)"),
            ("rename_cooldown_after", cfg.DEFAULT_PAUSE_AFTER, cfg.MIN_PAUSE_AFTER, cfg.MAX_PAUSE_AFTER, "Rename cooldown after operations"),
        ]
        for key, default, lo, hi, label in int_fields:
            if key in data:
                updates[key] = parse_positive_int(data.get(key), default, lo, hi, label)

        str_fields = [
            ("message_template", cfg.MAX_MESSAGE_LENGTH),
            ("message_prefix", 80),
            ("target_name", 80),
            ("rename_template", cfg.MAX_GROUP_TITLE_LENGTH),
            ("single_gc_thread_id", 120),
            ("single_gc_message", cfg.MAX_MESSAGE_LENGTH),
            ("single_gc_prefix", 80),
            ("single_gc_target_name", 80),
            ("multi_gc_message", cfg.MAX_MESSAGE_LENGTH),
            ("multi_gc_prefix", 80),
            ("multi_gc_target_name", 80),
            ("fast_message_text", cfg.MAX_MESSAGE_LENGTH),
            ("fast_prefix", 80),
            ("fast_target_name", 80),
        ]
        for key, max_len in str_fields:
            if key in data:
                updates[key] = str(data.get(key) or "")[:max_len]

        if "rotation_mode" in data:
            rot = str(data.get("rotation_mode") or "sequential").strip().lower()
            updates["rotation_mode"] = "random" if rot == "random" else "sequential"

        if "fast_rotation_mode" in data:
            frot = str(data.get("fast_rotation_mode") or "sequential").strip().lower()
            updates["fast_rotation_mode"] = "random" if frot == "random" else "sequential"

        if "gc_mode" in data:
            mode = str(data.get("gc_mode") or "single").strip().lower()
            if mode not in {"single", "multi"}:
                raise ValueError("gc_mode must be 'single' or 'multi'.")
            updates["gc_mode"] = mode

        if "fast_thread_ids" in data and isinstance(data.get("fast_thread_ids"), list):
            clean_fast = list(dict.fromkeys(str(t).strip() for t in data["fast_thread_ids"] if str(t).strip()))
            updates["fast_thread_ids_json"] = json.dumps(clean_fast)

        for bkey in ("fast_messaging_enabled", "rename_enabled", "tasks_enabled"):
            if bkey in data:
                updates[bkey] = 1 if bool(data.get(bkey)) else 0

        if "label" in data:
            new_label = str(data.get("label") or "").strip()[:60]
            if new_label:
                db.update_account(account_id, label=new_label)

        saved = db.update_settings(account_id, updates)
        db.add_log(
            category="settings",
            level="info",
            action="settings_updated",
            message="Updated independent account configuration.",
            account_id=account_id,
            status="success",
        )
        return jsonify({"ok": True, "settings": saved, "account": db.get_account(account_id), "message": "Account settings saved."})
    except Exception as exc:
        return handle_service_error(exc)


@accounts_bp.route("/<int:account_id>/logs", methods=["GET"])
@require_panel_auth
def get_account_logs(account_id: int):
    db = current_app.extensions["db"]
    if not db.get_account(account_id):
        return api_error("Account not found.", status=404, error_type="account_not_found")
    level = request.args.get("level", "").strip()
    category = request.args.get("category", "").strip()
    search = request.args.get("search", "").strip()
    limit = min(max(request.args.get("limit", default=60, type=int), 1), 250)
    logs = db.list_logs(account_id=account_id, level=level, category=category, search=search, limit=limit)
    return jsonify({"ok": True, "logs": logs})


# ── Per-Account Independent Task Controls ─────────────────────────────────────

@accounts_bp.route("/<int:account_id>/<string:task_type>/<string:action>", methods=["POST"])
@require_panel_auth
def control_account_task(account_id: int, task_type: str, action: str):
    """Start, pause, resume, or stop single_messaging/messaging/fast_messaging/rename strictly for one account."""
    mapping = {
        "single_messaging": "single_message",
        "messaging": "message",
        "fast_messaging": "fast_message",
        "rename": "rename",
    }
    if task_type not in mapping:
        return api_error("Invalid task type.", status=404, error_type="not_found")
    if action not in {"start", "pause", "resume", "stop"}:
        return api_error("Invalid action.", status=404, error_type="not_found")

    db = current_app.extensions["db"]
    tm = current_app.extensions["task_manager"]
    account = db.get_account(account_id)
    if not account:
        return api_error("Account not found.", status=404, error_type="account_not_found")

    internal_type = mapping[task_type]
    data = get_json_body()

    try:
        if action == "start":
            if not bool(data.get("confirmed", True)):
                return api_error("Manual confirmation is required before starting this task.", status=400, error_type="confirmation_required")
            settings = db.get_settings(account_id)
            selected_groups = db.list_groups(account_id, selected_only=True)
            if "thread_ids" in data and isinstance(data.get("thread_ids"), list):
                clean_ids = [str(t).strip() for t in data["thread_ids"] if str(t).strip()]
            elif task_type == "single_messaging" and data.get("thread_id"):
                clean_ids = [str(data["thread_id"]).strip()]
            elif task_type == "single_messaging" and settings.get("single_gc_thread_id"):
                clean_ids = [settings["single_gc_thread_id"]]
            elif task_type == "fast_messaging" and settings.get("fast_thread_ids"):
                clean_ids = list(settings["fast_thread_ids"])
            else:
                clean_ids = [g["thread_id"] for g in selected_groups]

            def _opt_int(key: str, fallback: int) -> int:
                raw = data.get(key)
                if raw in (None, ""):
                    return fallback
                return int(raw)

            if task_type == "single_messaging":
                message_text = str(
                    data.get("message") if data.get("message") is not None else (settings.get("single_gc_message") or settings["message_template"])
                ).strip()
                delay_val = _opt_int("delay_sec", settings.get("single_gc_delay_sec", settings["message_delay_sec"]))
                cooldown_val = _opt_int("cooldown_sec", settings.get("single_gc_cooldown_sec", settings["pause_duration_sec"]))
                cooldown_after_val = _opt_int("cooldown_after", settings.get("single_gc_cooldown_after", settings["pause_after_ops"]))
                cycles_val = _opt_int("cycles", settings.get("single_gc_cycles", 5))
                task = tm.start_message_task(
                    account_id=account_id,
                    thread_ids=clean_ids[:1] if len(clean_ids) > 1 else clean_ids,
                    message_text=message_text,
                    confirmed=True,
                    delay_override=delay_val,
                    cooldown_override=cooldown_val,
                    cooldown_after_override=cooldown_after_val,
                    cycles=cycles_val,
                    prefix=str(data.get("prefix") if data.get("prefix") is not None else settings.get("single_gc_prefix") or settings.get("message_prefix", "")),
                    target_name=str(data.get("target_name") if data.get("target_name") is not None else settings.get("single_gc_target_name") or settings.get("target_name", "")),
                    rotation_mode=str(data.get("rotation_mode") or settings.get("rotation_mode", "sequential")),
                    single_mode=True,
                )
            elif task_type == "messaging":
                message_text = str(
                    data.get("message") if data.get("message") is not None else (settings.get("multi_gc_message") or settings["message_template"])
                ).strip()
                delay_val = _opt_int("delay_sec", settings.get("multi_gc_delay_sec", settings["message_delay_sec"]))
                cooldown_val = _opt_int("cooldown_sec", settings.get("multi_gc_cooldown_sec", settings["pause_duration_sec"]))
                cooldown_after_val = _opt_int("cooldown_after", settings.get("multi_gc_cooldown_after", settings["pause_after_ops"]))
                cycles_val = _opt_int("cycles", settings.get("multi_gc_cycles", 1))
                task = tm.start_message_task(
                    account_id=account_id,
                    thread_ids=clean_ids,
                    message_text=message_text,
                    confirmed=True,
                    delay_override=delay_val,
                    cooldown_override=cooldown_val,
                    cooldown_after_override=cooldown_after_val,
                    cycles=cycles_val,
                    prefix=str(data.get("prefix") if data.get("prefix") is not None else settings.get("multi_gc_prefix") or settings.get("message_prefix", "")),
                    target_name=str(data.get("target_name") if data.get("target_name") is not None else settings.get("multi_gc_target_name") or settings.get("target_name", "")),
                    rotation_mode=str(data.get("rotation_mode") or settings.get("rotation_mode", "sequential")),
                    single_mode=False,
                )
            elif task_type == "fast_messaging":
                message_text = str(
                    data.get("message") if data.get("message") is not None else (settings.get("fast_message_text") or settings["message_template"])
                ).strip()
                delay_val = _opt_int("delay_sec", settings.get("fast_message_delay_sec", 8))
                cooldown_val = _opt_int("cooldown_sec", settings.get("fast_message_cooldown_sec", settings["pause_duration_sec"]))
                cooldown_after_val = _opt_int("cooldown_after", settings.get("fast_cooldown_after_msgs", settings["pause_after_ops"]))
                cycles_val = _opt_int("cycles", settings.get("fast_message_cycles", 5))
                task = tm.start_fast_message_task(
                    account_id=account_id,
                    thread_ids=clean_ids,
                    message_text=message_text,
                    confirmed=True,
                    delay_override=delay_val,
                    cooldown_override=cooldown_val,
                    cooldown_after_override=cooldown_after_val,
                    cycles=cycles_val,
                    prefix=str(data.get("prefix") if data.get("prefix") is not None else settings.get("fast_prefix", "")),
                    target_name=str(data.get("target_name") if data.get("target_name") is not None else settings.get("fast_target_name", "")),
                    rotation_mode=str(data.get("rotation_mode") or settings.get("fast_rotation_mode", "sequential")),
                )
            else:
                new_title = str(data.get("new_title") if data.get("new_title") is not None else settings["rename_template"]).strip()
                delay_val = _opt_int("delay_sec", settings["rename_delay_sec"])
                cooldown_val = _opt_int("cooldown_sec", settings.get("rename_cooldown_sec", settings["pause_duration_sec"]))
                cooldown_after_val = _opt_int("cooldown_after", settings.get("rename_cooldown_after", settings["pause_after_ops"]))
                cycles_val = _opt_int("cycles", 1)
                task = tm.start_rename_task(
                    account_id=account_id,
                    thread_ids=clean_ids,
                    new_title=new_title,
                    confirmed=True,
                    delay_override=delay_val,
                    cooldown_override=cooldown_val,
                    cooldown_after_override=cooldown_after_val,
                    cycles=cycles_val,
                )
            return jsonify({"ok": True, "task": task, "account": db.get_account(account_id), "message": f"Started {task_type.replace('_', ' ')} task #{task['id']} for {account['label']}."}), 201

        task_id = tm.get_active_task_id(account_id, internal_type)
        if task_id is None:
            return api_error(f"No active {task_type.replace('_', ' ')} task is running for {account['label']}.", status=400, error_type="no_active_task")

        if action == "pause":
            task = tm.pause_task(task_id, account_id=account_id)
        elif action == "resume":
            task = tm.resume_task(task_id, account_id=account_id)
        else:
            task = tm.stop_task(task_id, account_id=account_id)

        return jsonify({"ok": True, "task": task, "account": db.get_account(account_id), "message": f"{action.capitalize()}d {task_type.replace('_', ' ')} task #{task_id} for {account['label']}."})
    except Exception as exc:
        return handle_service_error(exc)
