"""Group Chat Management API: fetch with pagination, manual Thread ID / GC URL resolution, selection."""

from __future__ import annotations

from flask import Blueprint, current_app, jsonify, request

from routes.helpers import api_error, get_json_body, handle_service_error, require_panel_auth
from services.security import validate_thread_id

groups_bp = Blueprint("groups", __name__, url_prefix="/api/accounts/<int:account_id>/groups")


@groups_bp.route("", methods=["GET"])
@require_panel_auth
def list_groups(account_id: int):
    db = current_app.extensions["db"]
    if not db.get_account(account_id):
        return api_error("Account not found.", status=404, error_type="account_not_found")
    search = request.args.get("search", "").strip()
    selected_only = request.args.get("selected_only", "").lower() in {"1", "true", "yes"}
    groups = db.list_groups(account_id, search=search, selected_only=selected_only)
    all_groups = db.list_groups(account_id)
    selected_count = sum(1 for g in all_groups if g["is_selected"])
    return jsonify(
        {
            "ok": True,
            "groups": groups,
            "total_count": len(all_groups),
            "filtered_count": len(groups),
            "selected_count": selected_count,
        }
    )


@groups_bp.route("/fetch", methods=["POST"])
@require_panel_auth
def fetch_groups(account_id: int):
    db = current_app.extensions["db"]
    ig = current_app.extensions["ig_service"]
    if not db.get_account(account_id):
        return api_error("Account not found.", status=404, error_type="account_not_found")
    data = get_json_body()
    max_pages = data.get("max_pages")
    try:
        max_pages_int = int(max_pages) if max_pages not in (None, "") else None
        result = ig.fetch_groups(account_id, max_pages=max_pages_int)
        return jsonify({"ok": True, **result})
    except Exception as exc:
        return handle_service_error(exc)


@groups_bp.route("/manual", methods=["POST"])
@require_panel_auth
def add_manual_group(account_id: int):
    db = current_app.extensions["db"]
    ig = current_app.extensions["ig_service"]
    if not db.get_account(account_id):
        return api_error("Account not found.", status=404, error_type="account_not_found")
    data = get_json_body()
    raw_thread_id = str(data.get("thread_id") or "").strip()
    resolve_live = bool(data.get("resolve_live", True))
    custom_title = str(data.get("title") or "").strip()[:100]

    try:
        thread_id = validate_thread_id(raw_thread_id)
    except ValueError as exc:
        db.add_log(
            category="groups",
            level="error",
            action="invalid_thread_id",
            message=str(exc),
            account_id=account_id,
            thread_id=raw_thread_id,
            status="validation_error",
        )
        return api_error(str(exc), status=400, error_type="validation_error")

    if resolve_live:
        try:
            group = ig.resolve_and_save_group(account_id, thread_id, save=True)
            return jsonify({"ok": True, "group": group, "resolved_live": True, "message": f"Resolved and saved '{group['title']}'."}), 201
        except Exception as exc:
            return handle_service_error(exc)

    group = db.upsert_group(
        account_id,
        {
            "thread_id": thread_id,
            "thread_pk": thread_id,
            "title": custom_title or f"Manual Group {thread_id[-6:]}",
            "is_group": True,
            "participant_count": 0,
            "participants": [],
            "box": "manual",
            "is_selected": True,
            "source": "manual",
        },
        preserve_selection=False,
    )
    total = len(db.list_groups(account_id))
    db.set_stat(account_id, "groups_fetched", total)
    db.add_log(
        category="groups",
        level="success",
        action="manual_group_saved",
        message=f"Saved manual Thread ID {thread_id} without live lookup.",
        account_id=account_id,
        thread_id=thread_id,
        thread_title=group["title"],
        status="success",
    )
    return jsonify({"ok": True, "group": group, "resolved_live": False, "message": "Saved manual Thread ID."}), 201


@groups_bp.route("/selection", methods=["POST"])
@require_panel_auth
def update_selection(account_id: int):
    db = current_app.extensions["db"]
    if not db.get_account(account_id):
        return api_error("Account not found.", status=404, error_type="account_not_found")
    data = get_json_body()
    action = str(data.get("action") or "").strip().lower()
    if action == "select_all":
        changed = db.set_all_group_selection(account_id, True)
    elif action == "deselect_all":
        changed = db.set_all_group_selection(account_id, False)
    else:
        thread_ids = data.get("thread_ids")
        if not isinstance(thread_ids, list):
            return api_error("Provide 'thread_ids' array or action='select_all'/'deselect_all'.", status=400)
        selected = bool(data.get("selected", True))
        changed = db.set_group_selection(account_id, [str(t) for t in thread_ids], selected)

    groups = db.list_groups(account_id)
    selected_count = sum(1 for g in groups if g["is_selected"])
    return jsonify({"ok": True, "updated": changed, "selected_count": selected_count, "total_count": len(groups)})


@groups_bp.route("/<string:thread_id>", methods=["DELETE"])
@require_panel_auth
def delete_group(account_id: int, thread_id: str):
    db = current_app.extensions["db"]
    if not db.get_account(account_id):
        return api_error("Account not found.", status=404, error_type="account_not_found")
    removed = db.delete_group(account_id, thread_id)
    if not removed:
        return api_error("Group not found for this account.", status=404, error_type="group_not_found")
    db.set_stat(account_id, "groups_fetched", len(db.list_groups(account_id)))
    return jsonify({"ok": True, "message": "Removed group from saved list."})
