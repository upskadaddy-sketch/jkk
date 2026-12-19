"""UI shell, health check, and optional panel authentication routes."""

from __future__ import annotations

import hmac

from flask import Blueprint, current_app, jsonify, render_template, session

from routes.helpers import api_error, get_json_body

views_bp = Blueprint("views", __name__)


@views_bp.route("/")
def index():
    cfg = current_app.config["SFP_CONFIG"]
    db = current_app.extensions["db"]
    return render_template(
        "index.html",
        app_name=cfg.APP_NAME,
        app_version=cfg.APP_VERSION,
        auth_enabled=bool(cfg.PANEL_ADMIN_PASSWORD),
        is_authenticated=bool(session.get("sfp_authenticated")) or not bool(cfg.PANEL_ADMIN_PASSWORD),
        db_backend=db.backend,
        limits={
            "min_message_delay": cfg.MIN_MESSAGE_DELAY,
            "default_message_delay": cfg.DEFAULT_MESSAGE_DELAY,
            "min_fast_delay": cfg.MIN_FAST_DELAY,
            "default_fast_delay": cfg.DEFAULT_FAST_DELAY,
            "min_rename_delay": cfg.MIN_RENAME_DELAY,
            "default_rename_delay": cfg.DEFAULT_RENAME_DELAY,
            "min_pause_after": cfg.MIN_PAUSE_AFTER,
            "max_pause_after": cfg.MAX_PAUSE_AFTER,
            "default_pause_after": cfg.DEFAULT_PAUSE_AFTER,
            "min_pause_duration": cfg.MIN_PAUSE_DURATION,
            "default_pause_duration": cfg.DEFAULT_PAUSE_DURATION,
            "max_task_operations": cfg.MAX_TASK_OPERATIONS,
            "default_task_operations": cfg.DEFAULT_TASK_OPERATIONS,
            "max_task_cycles": cfg.MAX_TASK_CYCLES,
            "default_task_cycles": cfg.DEFAULT_TASK_CYCLES,
            "max_message_length": cfg.MAX_MESSAGE_LENGTH,
            "max_group_title_length": cfg.MAX_GROUP_TITLE_LENGTH,
        },
    )


@views_bp.route("/health")
def health():
    cfg = current_app.config["SFP_CONFIG"]
    db = current_app.extensions["db"]
    return jsonify(
        {
            "ok": True,
            "service": cfg.APP_NAME,
            "version": cfg.APP_VERSION,
            "database_backend": db.backend,
            "ephemeral_secret": cfg.USING_EPHEMERAL_SECRET,
            "sqlite_on_render_warning": cfg.USING_LOCAL_SQLITE_ON_RENDER,
        }
    )


@views_bp.route("/api/panel/auth", methods=["GET"])
def panel_auth_status():
    cfg = current_app.config["SFP_CONFIG"]
    return jsonify(
        {
            "ok": True,
            "auth_enabled": bool(cfg.PANEL_ADMIN_PASSWORD),
            "authenticated": bool(session.get("sfp_authenticated")) or not bool(cfg.PANEL_ADMIN_PASSWORD),
        }
    )


@views_bp.route("/api/panel/login", methods=["POST"])
def panel_login():
    cfg = current_app.config["SFP_CONFIG"]
    if not cfg.PANEL_ADMIN_PASSWORD:
        return jsonify({"ok": True, "authenticated": True, "message": "Panel password protection is not enabled."})
    data = get_json_body()
    supplied = str(data.get("password") or "")
    if not hmac.compare_digest(supplied.encode("utf-8"), cfg.PANEL_ADMIN_PASSWORD.encode("utf-8")):
        return api_error("Incorrect panel password.", status=401, error_type="panel_auth_failed")
    session["sfp_authenticated"] = True
    session.permanent = True
    return jsonify({"ok": True, "authenticated": True})


@views_bp.route("/api/panel/logout", methods=["POST"])
def panel_logout():
    session.pop("sfp_authenticated", None)
    return jsonify({"ok": True, "authenticated": False})
