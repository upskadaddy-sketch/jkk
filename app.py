"""SINISTER FAST PANEL — Flask application factory and production entry point.

Run locally:
    python app.py

Run on Render with Gunicorn (single worker keeps task/client isolation clean):
    gunicorn app:app --bind 0.0.0.0:$PORT --workers 1 --threads 12 --timeout 120
"""

from __future__ import annotations

import atexit
import logging
import sys
from pathlib import Path
from typing import Any, Callable

from flask import Flask, jsonify

from config import Config, load_config
from database import Database
from routes.accounts import accounts_bp
from routes.dashboard import dashboard_bp
from routes.groups import groups_bp
from routes.messages import messages_bp
from routes.rename import rename_bp
from routes.tasks import tasks_bp
from routes.views import views_bp
from services.instagram_service import InstagramService
from services.security import SessionCipher
from services.task_manager import TaskManager

BASE_DIR = Path(__file__).resolve().parent


def _configure_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        stream=sys.stdout,
    )


def create_app(
    config: Config | None = None,
    client_factory: Callable[[], Any] | None = None,
) -> Flask:
    """Create and configure the SINISTER FAST PANEL Flask application."""
    _configure_logging()
    cfg = config or load_config()
    logger = logging.getLogger("sinister_fast_panel")

    app = Flask(
        __name__,
        template_folder=str(BASE_DIR / "templates"),
        static_folder=str(BASE_DIR / "static"),
        static_url_path="/static",
    )
    app.config["SFP_CONFIG"] = cfg
    app.config["SECRET_KEY"] = cfg.SECRET_KEY
    app.config["SESSION_COOKIE_SECURE"] = cfg.SESSION_COOKIE_SECURE
    app.config["SESSION_COOKIE_HTTPONLY"] = cfg.SESSION_COOKIE_HTTPONLY
    app.config["SESSION_COOKIE_SAMESITE"] = cfg.SESSION_COOKIE_SAMESITE
    app.config["MAX_CONTENT_LENGTH"] = 2 * 1024 * 1024

    if cfg.USING_EPHEMERAL_SECRET:
        logger.warning(
            "SECRET_KEY is not set; using an ephemeral key. Set SECRET_KEY and SESSION_ENCRYPTION_KEY in Render env vars to persist encrypted sessions across restarts."
        )
    if cfg.USING_LOCAL_SQLITE_ON_RENDER:
        logger.warning(
            "Running on Render without PostgreSQL DATABASE_URL or /var/data disk path. Attach a Render PostgreSQL database or persistent disk for persistence."
        )

    db = Database(cfg)
    cipher = SessionCipher(key=cfg.SESSION_ENCRYPTION_KEY, fallback_secret=cfg.SECRET_KEY)
    ig_service = InstagramService(db=db, cipher=cipher, config=cfg, client_factory=client_factory)
    task_manager = TaskManager(db=db, ig_service=ig_service, config=cfg)

    atexit.register(task_manager.stop_all)

    app.extensions["db"] = db
    app.extensions["cipher"] = cipher
    app.extensions["ig_service"] = ig_service
    app.extensions["task_manager"] = task_manager

    app.register_blueprint(views_bp)
    app.register_blueprint(accounts_bp)
    app.register_blueprint(groups_bp)
    app.register_blueprint(messages_bp)
    app.register_blueprint(rename_bp)
    app.register_blueprint(tasks_bp)
    app.register_blueprint(dashboard_bp)

    @app.after_request
    def apply_security_headers(response):
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "same-origin")
        return response

    @app.errorhandler(404)
    def handle_404(_err):
        return jsonify({"ok": False, "error": "Resource not found.", "error_type": "not_found"}), 404

    @app.errorhandler(405)
    def handle_405(_err):
        return jsonify({"ok": False, "error": "Method not allowed.", "error_type": "method_not_allowed"}), 405

    @app.errorhandler(413)
    def handle_413(_err):
        return jsonify({"ok": False, "error": "Request payload is too large.", "error_type": "payload_too_large"}), 413

    return app


app = create_app()


if __name__ == "__main__":
    cfg = app.config["SFP_CONFIG"]
    app.run(host=cfg.HOST, port=cfg.PORT, debug=cfg.DEBUG, threaded=True)
