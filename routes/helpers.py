"""Shared Flask route helpers: authentication check, JSON errors, validation."""

from __future__ import annotations

from functools import wraps
from typing import Any, Callable

from flask import current_app, jsonify, request, session

from services.instagram_service import InstagramServiceError
from services.task_manager import TaskManagerError


def require_panel_auth(fn: Callable[..., Any]) -> Callable[..., Any]:
    """Protect sensitive API endpoints when PANEL_ADMIN_PASSWORD is configured."""

    @wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        cfg = current_app.config["SFP_CONFIG"]
        if cfg.PANEL_ADMIN_PASSWORD and not session.get("sfp_authenticated"):
            return jsonify({"ok": False, "error": "Authentication required. Please sign in to the panel.", "error_type": "panel_auth_required"}), 401
        return fn(*args, **kwargs)

    return wrapper


def get_json_body() -> dict[str, Any]:
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


def api_error(message: str, status: int = 400, error_type: str = "error", extra: dict[str, Any] | None = None):
    payload: dict[str, Any] = {"ok": False, "error": message, "error_type": error_type}
    if extra:
        payload.update(extra)
    return jsonify(payload), status


def handle_service_error(exc: Exception):
    if isinstance(exc, InstagramServiceError):
        return api_error(exc.message, status=exc.http_status, error_type=exc.error_type, extra=exc.to_dict())
    if isinstance(exc, TaskManagerError):
        return api_error(exc.message, status=exc.http_status, error_type="task_error")
    if isinstance(exc, ValueError):
        return api_error(str(exc), status=400, error_type="validation_error")
    return api_error(f"Unexpected server error ({type(exc).__name__}).", status=500, error_type="server_error")


def parse_positive_int(raw: Any, default: int, minimum: int, maximum: int, field_name: str) -> int:
    if raw is None or raw == "":
        return default
    try:
        val = int(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field_name} must be a whole number.") from exc
    if val < minimum or val > maximum:
        raise ValueError(f"{field_name} must be between {minimum} and {maximum}.")
    return val
