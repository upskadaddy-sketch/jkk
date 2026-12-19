"""Task management API: list, status, stop, pause, resume isolated by account."""

from __future__ import annotations

from flask import Blueprint, current_app, jsonify, request

from routes.helpers import api_error, get_json_body, handle_service_error, require_panel_auth

tasks_bp = Blueprint("tasks", __name__, url_prefix="/api/tasks")


@tasks_bp.route("", methods=["GET"])
@require_panel_auth
def list_tasks():
    db = current_app.extensions["db"]
    account_id = request.args.get("account_id", type=int)
    limit = min(max(request.args.get("limit", default=50, type=int), 1), 200)
    tasks = db.list_tasks(account_id=account_id, limit=limit)
    return jsonify({"ok": True, "tasks": tasks})


@tasks_bp.route("/status", methods=["GET"])
@require_panel_auth
def worker_status():
    tm = current_app.extensions["task_manager"]
    db = current_app.extensions["db"]
    summary = db.get_dashboard_summary()
    status = tm.get_worker_status()
    status.update({
        "running_tasks": summary["running_tasks"],
        "cooldown_tasks": summary["cooldown_tasks"],
        "paused_tasks": summary["paused_tasks"],
        "failed_tasks": summary["failed_tasks"],
    })
    return jsonify({"ok": True, "status": status})


@tasks_bp.route("/<int:task_id>", methods=["GET"])
@require_panel_auth
def get_task(task_id: int):
    db = current_app.extensions["db"]
    task = db.get_task(task_id)
    if not task:
        return api_error("Task not found.", status=404, error_type="task_not_found")
    return jsonify({"ok": True, "task": task})


@tasks_bp.route("/<int:task_id>/stop", methods=["POST"])
@require_panel_auth
def stop_task(task_id: int):
    tm = current_app.extensions["task_manager"]
    data = get_json_body()
    account_id = int(data["account_id"]) if data.get("account_id") not in (None, "") else None
    try:
        task = tm.stop_task(task_id, account_id=account_id)
        return jsonify({"ok": True, "task": task, "message": f"Stopped task #{task_id}."})
    except Exception as exc:
        return handle_service_error(exc)


@tasks_bp.route("/<int:task_id>/pause", methods=["POST"])
@require_panel_auth
def pause_task(task_id: int):
    tm = current_app.extensions["task_manager"]
    data = get_json_body()
    account_id = int(data["account_id"]) if data.get("account_id") not in (None, "") else None
    try:
        task = tm.pause_task(task_id, account_id=account_id)
        return jsonify({"ok": True, "task": task, "message": f"Paused task #{task_id}."})
    except Exception as exc:
        return handle_service_error(exc)


@tasks_bp.route("/<int:task_id>/resume", methods=["POST"])
@require_panel_auth
def resume_task(task_id: int):
    tm = current_app.extensions["task_manager"]
    data = get_json_body()
    account_id = int(data["account_id"]) if data.get("account_id") not in (None, "") else None
    try:
        task = tm.resume_task(task_id, account_id=account_id)
        return jsonify({"ok": True, "task": task, "message": f"Resumed task #{task_id}."})
    except Exception as exc:
        return handle_service_error(exc)
