"""Group Name Changer API: preview, single rename, background rename task, history."""

from __future__ import annotations

from flask import Blueprint, current_app, jsonify, request

from routes.helpers import api_error, get_json_body, handle_service_error, require_panel_auth
from services.security import validate_group_title, validate_thread_id

rename_bp = Blueprint("rename", __name__, url_prefix="/api/rename")


@rename_bp.route("/preview", methods=["POST"])
@require_panel_auth
def preview_rename():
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
        thread_id = validate_thread_id(data.get("thread_id"))
        new_title = validate_group_title(str(data.get("new_title") or ""), max_length=cfg.MAX_GROUP_TITLE_LENGTH)
    except ValueError as exc:
        return api_error(str(exc), status=400)

    group = db.get_group(account_id, thread_id)
    return jsonify(
        {
            "ok": True,
            "preview": {
                "account_id": account_id,
                "account_label": account["label"],
                "thread_id": thread_id,
                "old_title": group["title"] if group else "(not cached)",
                "new_title": new_title,
                "is_admin": group["is_admin"] if group else None,
            },
        }
    )


@rename_bp.route("/apply", methods=["POST"])
@require_panel_auth
def apply_rename():
    ig = current_app.extensions["ig_service"]
    db = current_app.extensions["db"]
    data = get_json_body()
    if not bool(data.get("confirmed")):
        return api_error("Confirmation is required before changing the group name.", status=400, error_type="confirmation_required")
    try:
        account_id = int(data.get("account_id"))
    except (TypeError, ValueError):
        return api_error("Valid account_id is required.", status=400)
    if not db.get_account(account_id):
        return api_error("Account not found.", status=404, error_type="account_not_found")
    if not db.get_settings(account_id).get("rename_enabled", True):
        return api_error("Group Name Changer is disabled in this account's settings.", status=403, error_type="rename_disabled")
    thread_id = str(data.get("thread_id") or "")
    new_title = str(data.get("new_title") or "")
    try:
        result = ig.rename_group(account_id, thread_id, new_title)
        return jsonify({"ok": True, "result": result, "message": f"Group renamed to '{result['new_title']}'."})
    except Exception as exc:
        return handle_service_error(exc)


@rename_bp.route("/task", methods=["POST"])
@require_panel_auth
def start_rename_task():
    tm = current_app.extensions["task_manager"]
    data = get_json_body()
    if not bool(data.get("confirmed")):
        return api_error("Confirmation is required before starting a rename task.", status=400, error_type="confirmation_required")
    try:
        account_id = int(data.get("account_id"))
    except (TypeError, ValueError):
        return api_error("Valid account_id is required.", status=400)
    thread_ids = data.get("thread_ids")
    if not isinstance(thread_ids, list):
        return api_error("thread_ids must be an array.", status=400)
    new_title = str(data.get("new_title") or "")
    try:
        delay_val = int(data["delay_sec"]) if data.get("delay_sec") not in (None, "") else None
        cooldown_val = int(data["cooldown_sec"]) if data.get("cooldown_sec") not in (None, "") else None
        cooldown_after_val = int(data["cooldown_after"]) if data.get("cooldown_after") not in (None, "") else None
        cycles_val = int(data["cycles"]) if data.get("cycles") not in (None, "") else 1
        task = tm.start_rename_task(
            account_id=account_id,
            thread_ids=[str(t) for t in thread_ids],
            new_title=new_title,
            confirmed=True,
            delay_override=delay_val,
            cooldown_override=cooldown_val,
            cooldown_after_override=cooldown_after_val,
            cycles=cycles_val,
        )
        return jsonify({"ok": True, "task": task, "message": f"Started rename task #{task['id']}."}), 201
    except Exception as exc:
        return handle_service_error(exc)


@rename_bp.route("/history", methods=["GET"])
@require_panel_auth
def rename_history():
    db = current_app.extensions["db"]
    account_id = request.args.get("account_id", type=int)
    limit = min(max(request.args.get("limit", default=50, type=int), 1), 200)
    history = db.list_rename_history(account_id=account_id, limit=limit)
    return jsonify({"ok": True, "history": history})
