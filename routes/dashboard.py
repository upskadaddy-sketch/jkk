"""Dashboard statistics, activity logs, and Server-Sent Events (SSE) live log stream."""

from __future__ import annotations

import json
import time

from flask import Blueprint, Response, current_app, jsonify, request, stream_with_context

from routes.helpers import require_panel_auth

dashboard_bp = Blueprint("dashboard", __name__, url_prefix="/api")


@dashboard_bp.route("/dashboard", methods=["GET"])
@require_panel_auth
def dashboard_summary():
    cfg = current_app.config["SFP_CONFIG"]
    db = current_app.extensions["db"]
    tm = current_app.extensions["task_manager"]
    summary = db.get_dashboard_summary()
    summary["worker_status"] = tm.get_worker_status()
    summary["persistence"] = {
        "database_backend": db.backend,
        "ephemeral_secret": cfg.USING_EPHEMERAL_SECRET,
        "sqlite_on_render_warning": cfg.USING_LOCAL_SQLITE_ON_RENDER,
    }
    return jsonify({"ok": True, "dashboard": summary})


@dashboard_bp.route("/logs", methods=["GET"])
@require_panel_auth
def list_logs():
    db = current_app.extensions["db"]
    account_id = request.args.get("account_id", type=int)
    level = request.args.get("level", "").strip()
    category = request.args.get("category", "").strip()
    search = request.args.get("search", "").strip()
    after_id = request.args.get("after_id", type=int)
    limit = min(max(request.args.get("limit", default=120, type=int), 1), 300)
    logs = db.list_logs(
        account_id=account_id,
        level=level,
        category=category,
        search=search,
        limit=limit,
        after_id=after_id,
    )
    return jsonify({"ok": True, "logs": logs})


@dashboard_bp.route("/logs/stream", methods=["GET"])
@require_panel_auth
def stream_logs():
    """Real-time Server-Sent Events stream of actual database operation_logs.

    Bounded to ~25s per connection so Gunicorn threads recycle cleanly while
    browsers auto-reconnect transparently via EventSource with Last-Event-ID.
    Pass `?once=1` for deterministic single-shot verification/testing.
    """
    db = current_app.extensions["db"]
    account_id = request.args.get("account_id", type=int)
    level = request.args.get("level", "").strip()
    category = request.args.get("category", "").strip()
    once = request.args.get("once", "").lower() in {"1", "true", "yes"}

    raw_last = request.args.get("after_id") or request.headers.get("Last-Event-ID") or ""
    try:
        last_id = int(raw_last) if raw_last.strip() else 0
    except ValueError:
        last_id = 0

    if last_id == 0 and not once:
        latest = db.fetch_one("SELECT COALESCE(MAX(id), 0) AS max_id FROM operation_logs")
        last_id = int(latest["max_id"]) if latest else 0

    def generate():
        nonlocal last_id
        deadline = time.monotonic() + 25.0
        yield f"retry: 2000\n: connected last_id={last_id}\n\n"
        while True:
            new_rows = db.list_logs(
                account_id=account_id,
                level=level,
                category=category,
                limit=50,
                after_id=last_id,
            )
            for row in new_rows:
                last_id = max(last_id, int(row["id"]))
                yield f"id: {row['id']}\ndata: {json.dumps(row, ensure_ascii=False)}\n\n"
            if once or time.monotonic() >= deadline:
                break
            yield ": heartbeat\n\n"
            time.sleep(1.5)

    return Response(
        stream_with_context(generate()),
        mimetype="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
