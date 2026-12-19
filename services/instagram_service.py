"""Account-isolated Instagrapi service layer for SINISTER FAST PANEL.

Design principles:
- One independent Instagrapi Client instance per account ID.
- Zero browser automation and zero interference with browser cookies/sessions.
- Never calls client.logout() on disconnect/remove so user browser sessions are safe.
- Never stores or logs raw passwords, cookies, CSRF tokens, or session IDs.
- Never overwrites or clears valid saved sessions on temporary network/rate-limit errors.
- Immediately classifies and surfaces challenge, restriction, rate-limit, auth, and network errors.
- Accurately extracts genuine Instagram numeric thread IDs (5-64 digits, incl. 38-digit 128-bit IDs).
"""

from __future__ import annotations

import hashlib
import inspect
import re
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable

from config import Config
from database import Database, utc_now_iso
from services.security import (
    SecurityError,
    SessionCipher,
    parse_session_input,
    redact_secrets,
    validate_group_title,
    validate_message_text,
    validate_thread_id,
    validate_username,
)

_NUMERIC_TID_RE = re.compile(r"^\d{5,64}$")


@dataclass
class ClassifiedError:
    error_type: str
    message: str
    http_status: int = 400
    should_stop_task: bool = True
    is_temporary: bool = False
    session_invalid: bool = False
    requires_challenge: bool = False
    requires_two_factor: bool = False


class InstagramServiceError(Exception):
    """Structured error carrying accurate Instagram failure classification."""

    def __init__(self, classified: ClassifiedError) -> None:
        super().__init__(classified.message)
        self.error_type = classified.error_type
        self.message = classified.message
        self.http_status = classified.http_status
        self.should_stop_task = classified.should_stop_task
        self.is_temporary = classified.is_temporary
        self.session_invalid = classified.session_invalid
        self.requires_challenge = classified.requires_challenge
        self.requires_two_factor = classified.requires_two_factor

    def to_dict(self) -> dict[str, Any]:
        return {
            "error_type": self.error_type,
            "message": self.message,
            "is_temporary": self.is_temporary,
            "session_invalid": self.session_invalid,
            "should_stop_task": self.should_stop_task,
            "requires_challenge": self.requires_challenge,
            "requires_two_factor": self.requires_two_factor,
        }


def classify_exception(exc: Exception, secrets_to_redact: list[str] | None = None) -> ClassifiedError:
    """Classify Instagrapi, requests, and runtime exceptions cleanly without leaking secrets."""
    if isinstance(exc, InstagramServiceError):
        return ClassifiedError(
            error_type=exc.error_type,
            message=exc.message,
            http_status=exc.http_status,
            should_stop_task=exc.should_stop_task,
            is_temporary=exc.is_temporary,
            session_invalid=exc.session_invalid,
            requires_challenge=exc.requires_challenge,
            requires_two_factor=exc.requires_two_factor,
        )

    cls_name = type(exc).__name__
    raw_msg = redact_secrets(str(exc), secrets_to_redact).strip()
    lower = raw_msg.lower()

    if cls_name == "TwoFactorRequired" or "two_factor" in lower or "two-factor" in lower:
        return ClassifiedError(
            error_type="two_factor_required",
            message="Two-factor authentication code is required to complete login.",
            http_status=401,
            requires_two_factor=True,
        )
    if cls_name in {"ChallengeRequired", "ChallengeError", "SelectContactPointRecoveryForm", "RecaptchaChallengeForm"} or "challenge_required" in lower:
        return ClassifiedError(
            error_type="challenge_required",
            message="Instagram requires a security verification challenge. Complete it in the Instagram app before resuming.",
            http_status=403,
            requires_challenge=True,
        )
    if "checkpoint_required" in lower or "checkpoint" in lower or "suspicious" in lower or "unusual login" in lower or "compromised" in lower:
        return ClassifiedError(
            error_type="checkpoint_required",
            message="Instagram flagged a security checkpoint or suspicious login. All operations halted immediately — review security activity in the official Instagram app.",
            http_status=403,
            requires_challenge=True,
        )
    if cls_name in {"AccountDisabled", "InactiveUser"} or "account_disabled" in lower or "disabled" in lower or "suspended" in lower or "consent_required" in lower:
        return ClassifiedError(
            error_type="account_disabled",
            message="Instagram indicated this account is disabled, suspended, or requires consent review. All operations stopped permanently until resolved manually.",
            http_status=403,
            session_invalid=True,
        )

    if cls_name in {"FeedbackRequired", "SentryBlock", "SpamError"} or "feedback_required" in lower or "action blocked" in lower or "sentry_block" in lower or "we limit how often" in lower or "spam" in lower:
        return ClassifiedError(
            error_type="action_restricted",
            message=f"Instagram restricted this action ({cls_name}). Operations stopped immediately to protect the account.",
            http_status=429,
            should_stop_task=True,
            is_temporary=True,
        )
    if (
        cls_name in {"PleaseWaitFewMinutes", "ClientThrottledError", "RateLimitError"}
        or "please wait a few minutes" in lower
        or "429" in lower
        or "rate limit" in lower
        or "too many requests" in lower
    ):
        return ClassifiedError(
            error_type="rate_limited",
            message="Instagram rate limit reached (Please wait a few minutes). Operations stopped automatically.",
            http_status=429,
            should_stop_task=True,
            is_temporary=True,
        )

    if cls_name in {"LoginRequired", "ClientLoginRequired"} or "login_required" in lower:
        return ClassifiedError(
            error_type="session_expired",
            message="Instagram session has expired or is no longer accepted. Please reconnect manually with a fresh session or login.",
            http_status=401,
            session_invalid=True,
        )
    if cls_name in {"BadPassword", "BadCredentials"} or "bad_password" in lower or "incorrect password" in lower:
        return ClassifiedError(
            error_type="auth_rejected",
            message="Instagram rejected the username or password. Double-check credentials and try again.",
            http_status=401,
            session_invalid=True,
        )
    if cls_name == "ReloginAttemptExceeded":
        return ClassifiedError(
            error_type="auth_rejected",
            message="Instagram rejected authentication attempts. Wait before manually reconnecting.",
            http_status=401,
            session_invalid=True,
        )
    if cls_name in {"UserNotFound", "InvalidUser"}:
        return ClassifiedError(
            error_type="not_found",
            message=f"Instagram could not find the requested user or account. ({raw_msg or cls_name})",
            http_status=404,
            should_stop_task=False,
        )
    if cls_name == "ClientNotFoundError" or "not found" in lower:
        return ClassifiedError(
            error_type="group_not_found",
            message=f"The requested group thread was not found or is inaccessible. ({raw_msg or cls_name})",
            http_status=404,
            should_stop_task=False,
        )
    if cls_name == "ClientForbiddenError" or "forbidden" in lower or "permission" in lower or "not allowed" in lower:
        return ClassifiedError(
            error_type="permission_denied",
            message=f"Permission denied by Instagram for this operation. ({raw_msg or cls_name})",
            http_status=403,
            should_stop_task=True,
        )

    if (
        cls_name in {"ConnectionError", "ConnectTimeout", "ReadTimeout", "Timeout", "ClientConnectionError", "ProxyError", "SSLError"}
        or "timed out" in lower
        or "connection reset" in lower
        or "name resolution" in lower
        or "temporarily unavailable" in lower
        or "network" in lower
        or "502" in lower
        or "503" in lower
        or "504" in lower
    ):
        return ClassifiedError(
            error_type="network_error",
            message=f"Temporary network error contacting Instagram ({cls_name}). Saved session was preserved.",
            http_status=503,
            should_stop_task=True,
            is_temporary=True,
            session_invalid=False,
        )

    if isinstance(exc, (ValueError, SecurityError)):
        return ClassifiedError(
            error_type="validation_error",
            message=raw_msg or "Invalid input.",
            http_status=400,
            should_stop_task=True,
        )

    detail = raw_msg or cls_name
    return ClassifiedError(
        error_type="instagram_error",
        message=f"Instagram API error ({cls_name}): {detail}",
        http_status=502,
        should_stop_task=True,
        is_temporary=False,
    )


def _format_iso_timestamp(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.isoformat(timespec="seconds")
    return str(value)


def _pick_valid_thread_id(*candidates: Any) -> str:
    """Return the genuine numeric Instagram Direct thread ID from candidate fields.

    Instagram Direct `thread_id` / `id` values are 128-bit numeric strings (commonly
    38-40 digits like 340282366841710300949128...), whereas `thread_v2_id` / `pk`
    may be shorter (~17 digits). We prioritize strictly numeric strings and never
    use titles, usernames, or participant IDs as a fallback.
    """
    valid: list[str] = []
    for raw in candidates:
        if raw is None:
            continue
        s = str(raw).strip()
        if _NUMERIC_TID_RE.match(s):
            valid.append(s)
    if not valid:
        return ""
    # Prefer the first explicit candidate if it is already full-length (thread_id/id);
    # otherwise pick the longest valid numeric thread ID.
    return max(valid, key=len)


def extract_thread_info(thread: Any, current_user_id: str = "", box: str = "primary") -> dict[str, Any]:
    """Normalize an Instagrapi DirectThread object (or dict) into a clean dict.

    Preserves thread_id and thread_pk as strings to avoid JS 64-bit integer precision loss.
    """
    if isinstance(thread, dict):
        cand_thread_id = thread.get("thread_id")
        cand_id = thread.get("id")
        cand_v2 = thread.get("thread_v2_id")
        cand_pk = thread.get("pk")
        title = str(thread.get("thread_title") or thread.get("title") or "").strip()
        is_group_flag = bool(thread.get("is_group", False))
        thread_type = str(thread.get("thread_type") or "").lower()
        users = thread.get("users") or []
        admin_ids = [str(a) for a in (thread.get("admin_user_ids") or [])]
        is_muted = bool(thread.get("muted", False))
        last_activity = thread.get("last_activity_at")
    else:
        cand_thread_id = getattr(thread, "thread_id", None)
        cand_id = getattr(thread, "id", None)
        cand_v2 = getattr(thread, "thread_v2_id", None)
        cand_pk = getattr(thread, "pk", None)
        title = str(getattr(thread, "thread_title", "") or getattr(thread, "title", "") or "").strip()
        is_group_flag = bool(getattr(thread, "is_group", False))
        thread_type = str(getattr(thread, "thread_type", "") or "").lower()
        users = getattr(thread, "users", None) or []
        admin_ids = [str(a) for a in (getattr(thread, "admin_user_ids", None) or [])]
        is_muted = bool(getattr(thread, "muted", False))
        last_activity = getattr(thread, "last_activity_at", None)

    thread_id = _pick_valid_thread_id(cand_thread_id, cand_id, cand_pk, cand_v2)
    thread_pk = _pick_valid_thread_id(cand_pk, cand_v2, thread_id) or thread_id

    participants: list[str] = []
    for u in users:
        if isinstance(u, dict):
            uname = u.get("username") or u.get("full_name") or ""
        else:
            uname = getattr(u, "username", "") or getattr(u, "full_name", "") or ""
        if uname:
            participants.append(str(uname))

    is_group = is_group_flag or thread_type == "group" or len(participants) >= 2
    if not title:
        if participants:
            preview = ", ".join(participants[:3])
            if len(participants) > 3:
                preview += f" +{len(participants) - 3}"
            title = preview
        else:
            title = f"Group {thread_id[-6:]}" if thread_id else "Untitled Group"

    is_admin = bool(current_user_id and str(current_user_id) in admin_ids)
    participant_count = len(participants)

    return {
        "thread_id": thread_id,
        "thread_pk": thread_pk,
        "title": title,
        "is_group": is_group,
        "participant_count": participant_count,
        "participants": participants,
        "box": box,
        "is_admin": is_admin,
        "is_muted": is_muted,
        "last_activity_at": _format_iso_timestamp(last_activity),
    }


def _default_client_factory() -> Any:
    """Create a fresh isolated Instagrapi Client instance."""
    try:
        from instagrapi import Client
    except ImportError as exc:
        raise InstagramServiceError(
            ClassifiedError(
                error_type="dependency_missing",
                message="The 'instagrapi' package is not installed in this environment. Install dependencies with 'pip install -r requirements.txt'.",
                http_status=500,
                should_stop_task=True,
            )
        ) from exc
    return Client()


class InstagramService:
    """Manages isolated per-account Instagrapi clients and operations."""

    def __init__(
        self,
        db: Database,
        cipher: SessionCipher,
        config: Config,
        client_factory: Callable[[], Any] | None = None,
    ) -> None:
        self.db = db
        self.cipher = cipher
        self.config = config
        self._client_factory = client_factory or _default_client_factory
        self._clients: dict[int, Any] = {}
        self._account_locks: dict[int, threading.RLock] = {}
        self._last_reconnect_attempt: dict[int, float] = {}
        self._last_op_time: dict[int, float] = {}
        self._recent_msg_hashes: dict[tuple[int, str, str], float] = {}
        self._reconnect_cooldown_sec: float = 15.0
        self._global_lock = threading.RLock()

    def _get_lock(self, account_id: int) -> threading.RLock:
        with self._global_lock:
            lock = self._account_locks.get(account_id)
            if lock is None:
                lock = threading.RLock()
                self._account_locks[account_id] = lock
            return lock

    def _new_client(self, account_id: int | None = None) -> Any:
        client = self._client_factory()
        if hasattr(client, "request_timeout"):
            try:
                client.request_timeout = self.config.REQUEST_TIMEOUT
            except Exception:
                pass
        return client

    def _serialize_client_settings(
        self,
        client: Any,
        extra: dict[str, Any] | None = None,
        fallback_settings: dict[str, Any] | None = None,
    ) -> str:
        """Encrypt client settings safely without ever wiping valid device/session data with {}."""
        settings: dict[str, Any] = {}
        try:
            raw = client.get_settings()
            if isinstance(raw, dict) and raw:
                settings = dict(raw)
        except Exception:
            settings = {}

        if fallback_settings:
            # Preserve device fingerprint / uuids / cookies if missing in fresh snapshot
            for k, v in fallback_settings.items():
                if k in {"_sfp_meta", "_scar8_meta"}:
                    continue
                if k not in settings or not settings[k]:
                    settings[k] = v

        if extra:
            settings["_sfp_meta"] = extra
        return self.cipher.encrypt_json(settings)

    def _decrypt_settings_safe(self, encrypted_session: str) -> tuple[dict[str, Any], dict[str, Any]]:
        if not encrypted_session:
            return {}, {}
        payload = self.cipher.decrypt_json(encrypted_session)
        if not isinstance(payload, dict):
            return {}, {}
        meta = payload.pop("_sfp_meta", None)
        if meta is None:
            meta = payload.pop("_scar8_meta", {})
        return payload, (meta if isinstance(meta, dict) else {})

    def _restore_client_settings(self, client: Any, encrypted_session: str) -> dict[str, Any]:
        payload, meta = self._decrypt_settings_safe(encrypted_session)
        if payload:
            client.set_settings(payload)
        return meta

    def _extract_identity(
        self,
        client: Any,
        fallback_username: str = "",
        fallback_uid: str = "",
        force_verify: bool = False,
    ) -> tuple[str, str]:
        """Read identity from client attributes first to avoid unnecessary auth API calls."""
        username = str(getattr(client, "username", "") or fallback_username or "").strip()
        user_id = str(getattr(client, "user_id", "") or fallback_uid or "").strip()
        if not force_verify and username and user_id:
            return username, user_id
        info = client.account_info() if force_verify else None
        if info is None and not force_verify:
            try:
                info = client.account_info()
            except Exception:
                info = None
        if info is not None:
            username = str(getattr(info, "username", "") or username).strip()
            pk = getattr(info, "pk", "") or getattr(info, "id", "")
            if pk:
                user_id = str(pk).strip()
        return username, user_id

    def _get_or_restore_client(self, account_id: int) -> Any:
        account = self.db.get_account(account_id, include_session=True)
        if not account:
            raise InstagramServiceError(
                ClassifiedError("account_not_found", "Account not found.", http_status=404)
            )
        status = str(account.get("status") or "")
        # Never fire repeated network/login calls against a flagged, restricted, disabled, or expired account.
        if status == "challenge_required":
            raise InstagramServiceError(
                ClassifiedError(
                    "challenge_required",
                    "Account requires manual security verification in the Instagram app. Automatic requests are paused to protect the account.",
                    http_status=403,
                    requires_challenge=True,
                )
            )
        if status == "checkpoint_required":
            raise InstagramServiceError(
                ClassifiedError(
                    "checkpoint_required",
                    "Account hit an Instagram checkpoint or suspicious-login warning. Resolve it manually in the Instagram app before reconnecting.",
                    http_status=403,
                    requires_challenge=True,
                )
            )
        if status == "disabled":
            raise InstagramServiceError(
                ClassifiedError(
                    "account_disabled",
                    "Account is marked disabled/suspended by Instagram. All backend operations are blocked.",
                    http_status=403,
                    session_invalid=True,
                )
            )
        if status == "restricted":
            raise InstagramServiceError(
                ClassifiedError(
                    "action_restricted",
                    "Account is currently restricted by Instagram (action block). Pause activity and reconnect manually only after the restriction lifts.",
                    http_status=429,
                    should_stop_task=True,
                    is_temporary=True,
                )
            )
        if status == "expired":
            raise InstagramServiceError(
                ClassifiedError(
                    "session_expired",
                    "Saved session has expired. Update the session manually in Sessions instead of retrying login.",
                    http_status=401,
                    session_invalid=True,
                )
            )
        if status == "disconnected" and not account["encrypted_session"]:
            raise InstagramServiceError(
                ClassifiedError("not_connected", "Account is disconnected. Connect it before performing Instagram operations.", http_status=400)
            )

        with self._get_lock(account_id):
            cached = self._clients.get(account_id)
            if cached is not None:
                return cached

            encrypted = account.get("encrypted_session") or ""
            if not encrypted:
                raise InstagramServiceError(
                    ClassifiedError("not_connected", "No saved session exists for this account. Please log in first.", http_status=401, session_invalid=True)
                )

            client = self._new_client(account_id)
            payload, meta = self._decrypt_settings_safe(encrypted)
            if payload:
                client.set_settings(payload)
            raw_sessionid = meta.get("raw_sessionid", "")
            has_auth_state = bool(getattr(client, "user_id", None)) or bool(
                isinstance(payload.get("cookies"), dict) and payload["cookies"].get("sessionid")
            )
            if raw_sessionid and not has_auth_state:
                try:
                    client.login_by_sessionid(raw_sessionid)
                except Exception as exc:
                    classified = classify_exception(exc, [raw_sessionid])
                    self._record_error_without_destroying_session(
                        account_id, classified, action="session_restore_failed", category="auth"
                    )
                    raise InstagramServiceError(classified) from exc

            self._clients[account_id] = client
            self.db.add_log(
                category="auth",
                level="info",
                action="session_restored",
                message=f"Loaded persisted encrypted session for {account['label']} without creating a new login.",
                account_id=account_id,
                status="valid",
            )
            return client

    def _record_error_without_destroying_session(
        self,
        account_id: int | None,
        classified: ClassifiedError,
        action: str,
        category: str = "instagram",
        thread_id: str = "",
        thread_title: str = "",
    ) -> None:
        if account_id is None:
            return
        now = utc_now_iso()
        if classified.error_type == "checkpoint_required":
            self.db.update_account(
                account_id,
                status="checkpoint_required",
                status_detail=classified.message,
                last_error_type=classified.error_type,
                last_checked_at=now,
            )
            self.db.add_log(
                category="auth",
                level="error",
                action="session_checkpoint_required",
                message="Security checkpoint / suspicious login detected. All operations halted for this account.",
                account_id=account_id,
                status="checkpoint_required",
            )
        elif classified.error_type == "account_disabled":
            self.db.update_account(
                account_id,
                status="disabled",
                status_detail=classified.message,
                last_error_type=classified.error_type,
                last_checked_at=now,
            )
            self.db.add_log(
                category="auth",
                level="error",
                action="account_disabled",
                message="Instagram reported this account is disabled/suspended. All operations halted.",
                account_id=account_id,
                status="account_disabled",
            )
        elif classified.requires_challenge:
            self.db.update_account(
                account_id,
                status="challenge_required",
                status_detail=classified.message,
                last_error_type=classified.error_type,
                last_checked_at=now,
            )
            self.db.add_log(
                category="auth",
                level="warning",
                action="session_challenge_required",
                message="Session paused: Instagram requested manual security verification. Do not retry login repeatedly; verify in the Instagram app first.",
                account_id=account_id,
                status="challenge_required",
            )
        elif classified.session_invalid:
            self.db.update_account(
                account_id,
                status="expired",
                status_detail=classified.message,
                last_error_type=classified.error_type,
                last_checked_at=now,
            )
            self.db.add_log(
                category="auth",
                level="error",
                action="session_expired",
                message="Session expired or invalidated by Instagram. Automatic retries stopped; update session manually.",
                account_id=account_id,
                status="expired",
            )
        elif classified.error_type == "rate_limited":
            self.db.update_account(
                account_id,
                status="rate_limited",
                status_detail=classified.message,
                last_error_type=classified.error_type,
                last_checked_at=now,
            )
            self.db.add_log(
                category="auth",
                level="warning",
                action="session_rate_limited",
                message="Saved session preserved; Instagram rate limit reached. Wait before resuming operations.",
                account_id=account_id,
                status="rate_limited",
            )
        elif classified.error_type == "action_restricted":
            self.db.update_account(
                account_id,
                status="restricted",
                status_detail=classified.message,
                last_error_type=classified.error_type,
                last_checked_at=now,
            )
            self.db.add_log(
                category="auth",
                level="error",
                action="session_restricted",
                message="Saved session preserved; Instagram restricted this action. Operations stopped.",
                account_id=account_id,
                status="restricted",
            )
        elif classified.is_temporary:
            self.db.update_account(
                account_id,
                status_detail=classified.message,
                last_error_type=classified.error_type,
                last_checked_at=now,
            )
            self.db.add_log(
                category="auth",
                level="warning",
                action="session_preserved_on_network_error",
                message="Temporary network error — existing saved session was preserved and NOT cleared.",
                account_id=account_id,
                status="network_error",
            )

        self.db.add_log(
            category=category,
            level="warning" if classified.is_temporary and classified.error_type == "network_error" else "error",
            action=action,
            message=classified.message,
            account_id=account_id,
            thread_id=thread_id,
            thread_title=thread_title,
            status=classified.error_type,
        )

    # ── Authentication ───────────────────────────────────────────────────────

    def login_with_sessionid(
        self,
        raw_session_input: str,
        label: str = "",
        existing_account_id: int | None = None,
    ) -> dict[str, Any]:
        """Validate a session ID/cookie string and store an isolated encrypted Instagrapi session."""
        try:
            parsed = parse_session_input(raw_session_input)
        except ValueError as exc:
            raise InstagramServiceError(ClassifiedError("validation_error", str(exc), http_status=400)) from exc

        sessionid = parsed["sessionid"]
        secrets_list = [sessionid] + [v for k, v in parsed.items() if k in {"csrftoken", "ig_did", "mid"}]

        client = self._new_client(existing_account_id)
        prior_settings: dict[str, Any] = {}
        try:
            # Preserve existing device fingerprint / uuids when updating an account session
            if existing_account_id is not None:
                existing = self.db.get_account(existing_account_id, include_session=True)
                if existing and existing.get("encrypted_session"):
                    try:
                        prior_settings, _ = self._decrypt_settings_safe(existing["encrypted_session"])
                        if prior_settings:
                            client.set_settings(prior_settings)
                    except SecurityError:
                        prior_settings = {}

            if hasattr(client, "private") and hasattr(client.private, "cookies"):
                for cname in ("csrftoken", "ds_user_id", "mid", "ig_did"):
                    cval = parsed.get(cname)
                    if cval:
                        try:
                            client.private.cookies.set(cname, cval, domain=".instagram.com")
                        except Exception:
                            pass

            ok = client.login_by_sessionid(sessionid)
            if ok is False:
                raise InstagramServiceError(
                    ClassifiedError(
                        "auth_rejected",
                        "Instagram rejected the provided session ID. Ensure it is active and copied accurately.",
                        http_status=401,
                        session_invalid=True,
                    )
                )

            username, user_id = self._extract_identity(client, fallback_uid=parsed.get("ds_user_id", ""), force_verify=False)
            if not user_id and not username:
                raise InstagramServiceError(
                    ClassifiedError(
                        "session_expired",
                        "Session ID could not be verified against Instagram. It may be expired or revoked.",
                        http_status=401,
                        session_invalid=True,
                    )
                )
        except InstagramServiceError:
            raise
        except Exception as exc:
            classified = classify_exception(exc, secrets_list)
            if existing_account_id is not None:
                self.db.add_log(
                    category="auth",
                    level="error",
                    action="session_login_failed",
                    message=classified.message,
                    account_id=existing_account_id,
                    status=classified.error_type,
                )
            raise InstagramServiceError(classified) from exc

        encrypted = self._serialize_client_settings(
            client,
            extra={
                "login_method": "sessionid",
                "raw_sessionid": sessionid,
                "saved_at": utc_now_iso(),
            },
            fallback_settings=prior_settings,
        )
        now = utc_now_iso()
        display_label = (label or "").strip() or (f"@{username}" if username else f"Account {user_id[-4:]}")

        if existing_account_id is not None:
            with self._get_lock(existing_account_id):
                self._clients[existing_account_id] = client
            self.db.update_account(
                existing_account_id,
                label=display_label,
                username=username,
                ig_user_id=user_id,
                login_method="sessionid",
                encrypted_session=encrypted,
                status="connected",
                status_detail="Connected via isolated session ID.",
                last_error_type="",
                last_connected_at=now,
                last_checked_at=now,
            )
            account_id = existing_account_id
        else:
            account_id = self.db.create_account(
                label=display_label,
                username=username,
                ig_user_id=user_id,
                login_method="sessionid",
                encrypted_session=encrypted,
                status="connected",
                status_detail="Connected via isolated session ID.",
                last_connected_at=now,
            )
            with self._get_lock(account_id):
                self._clients[account_id] = client

        self.db.add_log(
            category="auth",
            level="success",
            action="session_login_success",
            message=f"Connected account {display_label} via isolated backend session.",
            account_id=account_id,
            status="success",
        )
        result = self.db.get_account(account_id)
        assert result is not None
        return result

    def login_with_credentials(
        self,
        username: str,
        password: str,
        label: str = "",
        verification_code: str = "",
        challenge_code: str = "",
        existing_account_id: int | None = None,
    ) -> dict[str, Any]:
        """Authenticate using username & password. Password is NEVER saved or logged."""
        try:
            clean_username = validate_username(username)
        except ValueError as exc:
            raise InstagramServiceError(ClassifiedError("validation_error", str(exc), http_status=400)) from exc

        if not password:
            raise InstagramServiceError(ClassifiedError("validation_error", "Password is required.", http_status=400))

        secrets_list = [password]
        if verification_code:
            secrets_list.append(verification_code)
        if challenge_code:
            secrets_list.append(challenge_code)

        client = self._new_client(existing_account_id)
        if challenge_code and hasattr(client, "challenge_code_handler"):
            client.challenge_code_handler = lambda _u, _choice: challenge_code.strip()

        try:
            if existing_account_id is not None:
                existing = self.db.get_account(existing_account_id, include_session=True)
                if existing and existing.get("encrypted_session"):
                    try:
                        self._restore_client_settings(client, existing["encrypted_session"])
                    except SecurityError:
                        pass

            kwargs: dict[str, Any] = {}
            if verification_code.strip():
                kwargs["verification_code"] = verification_code.strip()

            client.login(clean_username, password, **kwargs)
            resolved_username, user_id = self._extract_identity(client, fallback_username=clean_username)
        except InstagramServiceError:
            raise
        except Exception as exc:
            classified = classify_exception(exc, secrets_list)
            if existing_account_id is not None:
                self.db.add_log(
                    category="auth",
                    level="error",
                    action="password_login_failed",
                    message=classified.message,
                    account_id=existing_account_id,
                    status=classified.error_type,
                )
            raise InstagramServiceError(classified) from exc

        encrypted = self._serialize_client_settings(
            client,
            extra={
                "login_method": "password",
                "saved_at": utc_now_iso(),
            },
        )
        now = utc_now_iso()
        display_label = (label or "").strip() or f"@{resolved_username or clean_username}"

        if existing_account_id is not None:
            with self._get_lock(existing_account_id):
                self._clients[existing_account_id] = client
            self.db.update_account(
                existing_account_id,
                label=display_label,
                username=resolved_username or clean_username,
                ig_user_id=user_id,
                login_method="password",
                encrypted_session=encrypted,
                status="connected",
                status_detail="Connected via username and password (password not stored).",
                last_error_type="",
                last_connected_at=now,
                last_checked_at=now,
            )
            account_id = existing_account_id
        else:
            account_id = self.db.create_account(
                label=display_label,
                username=resolved_username or clean_username,
                ig_user_id=user_id,
                login_method="password",
                encrypted_session=encrypted,
                status="connected",
                status_detail="Connected via username and password (password not stored).",
                last_connected_at=now,
            )
            with self._get_lock(account_id):
                self._clients[account_id] = client

        self.db.add_log(
            category="auth",
            level="success",
            action="password_login_success",
            message=f"Connected account {display_label} (password discarded after authentication).",
            account_id=account_id,
            status="success",
        )
        result = self.db.get_account(account_id)
        assert result is not None
        return result

    def disconnect_account(self, account_id: int) -> dict[str, Any]:
        """Disconnect account locally inside the panel WITHOUT logging out browser sessions."""
        account = self.db.get_account(account_id)
        if not account:
            raise InstagramServiceError(ClassifiedError("account_not_found", "Account not found.", http_status=404))
        with self._get_lock(account_id):
            self._clients.pop(account_id, None)
        self.db.update_account(
            account_id,
            status="disconnected",
            status_detail="Disconnected from panel (saved encrypted session retained for reconnect).",
            last_error_type="",
            last_checked_at=utc_now_iso(),
        )
        self.db.add_log(
            category="auth",
            level="info",
            action="account_disconnected",
            message=f"Disconnected {account['label']} from panel without touching browser sessions.",
            account_id=account_id,
            status="disconnected",
        )
        updated = self.db.get_account(account_id)
        assert updated is not None
        return updated

    def reconnect_account(self, account_id: int) -> dict[str, Any]:
        """Safely verify and restore a saved session without duplicate auth calls or wiping device settings."""
        import time

        account = self.db.get_account(account_id, include_session=True)
        if not account:
            raise InstagramServiceError(ClassifiedError("account_not_found", "Account not found.", http_status=404))
        encrypted = account.get("encrypted_session") or ""
        if not encrypted:
            raise InstagramServiceError(
                ClassifiedError(
                    "no_saved_session",
                    "No saved session found for this account. Please reconnect manually with a Session ID or Username & Password.",
                    http_status=400,
                )
            )

        with self._get_lock(account_id):
            now_mono = time.monotonic()
            last_try = self._last_reconnect_attempt.get(account_id, 0.0)
            wait_left = int(self._reconnect_cooldown_sec - (now_mono - last_try))
            if last_try > 0 and wait_left > 0:
                raise InstagramServiceError(
                    ClassifiedError(
                        "reconnect_cooldown",
                        f"Reconnect cooldown active ({wait_left}s remaining) to avoid repeated Instagram authentication requests.",
                        http_status=429,
                        should_stop_task=False,
                        is_temporary=True,
                    )
                )
            self._last_reconnect_attempt[account_id] = now_mono

            cached = self._clients.get(account_id)
            prior_settings, meta = self._decrypt_settings_safe(encrypted)
            raw_sessionid = meta.get("raw_sessionid", "")
            client = cached if cached is not None else self._new_client(account_id)
            try:
                if cached is None and prior_settings:
                    client.set_settings(prior_settings)
                has_auth = bool(getattr(client, "user_id", None)) or bool(
                    isinstance(prior_settings.get("cookies"), dict) and prior_settings["cookies"].get("sessionid")
                )
                if raw_sessionid and not has_auth:
                    client.login_by_sessionid(raw_sessionid)
                # Single verification call only (no duplicate account_info()!)
                username, user_id = self._extract_identity(
                    client,
                    fallback_username=account["username"],
                    fallback_uid=account["ig_user_id"],
                    force_verify=True,
                )
            except Exception as exc:
                classified = classify_exception(exc, [raw_sessionid] if raw_sessionid else None)
                self._record_error_without_destroying_session(
                    account_id, classified, action="reconnect_failed", category="auth"
                )
                raise InstagramServiceError(classified) from exc

            self._clients[account_id] = client
            now = utc_now_iso()
            refreshed = self._serialize_client_settings(client, extra=meta, fallback_settings=prior_settings)
            self.db.update_account(
                account_id,
                username=username or account["username"],
                ig_user_id=user_id or account["ig_user_id"],
                encrypted_session=refreshed,
                status="connected",
                status_detail="Existing session verified and reused.",
                last_error_type="",
                last_connected_at=now,
                last_checked_at=now,
            )
            self.db.add_log(
                category="auth",
                level="success",
                action="reconnect_success",
                message=f"Verified and reused saved session for {account['label']}.",
                account_id=account_id,
                status="success",
            )
        updated = self.db.get_account(account_id)
        assert updated is not None
        return updated

    def remove_account_runtime(self, account_id: int) -> None:
        with self._get_lock(account_id):
            self._clients.pop(account_id, None)
            self._last_reconnect_attempt.pop(account_id, None)
            self._last_op_time.pop(account_id, None)
            stale = [k for k in self._recent_msg_hashes if k[0] == account_id]
            for k in stale:
                self._recent_msg_hashes.pop(k, None)
        with self._global_lock:
            self._account_locks.pop(account_id, None)

    def _enforce_account_pacing(self, account_id: int) -> None:
        """Ensure minimum gap between consecutive Instagram API calls on the same account."""
        gap = float(getattr(self.config, "MIN_INTER_OP_GAP_SEC", 0) or 0)
        if gap <= 0:
            return
        with self._get_lock(account_id):
            last = self._last_op_time.get(account_id, 0.0)
            elapsed = time.monotonic() - last
            if last > 0 and elapsed < gap:
                time.sleep(gap - elapsed)
            self._last_op_time[account_id] = time.monotonic()

    def _check_duplicate_message(self, account_id: int, thread_id: str, text: str, group_title: str) -> None:
        """Prevent identical duplicate messages sent to the same thread inside DUPLICATE_MESSAGE_WINDOW_SEC."""
        window = float(getattr(self.config, "DUPLICATE_MESSAGE_WINDOW_SEC", 0) or 0)
        if window <= 0:
            return
        norm = " ".join(text.lower().split())
        digest = hashlib.sha256(norm.encode("utf-8")).hexdigest()[:16]
        key = (account_id, thread_id, digest)
        now = time.monotonic()
        with self._global_lock:
            expired = [k for k, ts in self._recent_msg_hashes.items() if now - ts >= window]
            for k in expired:
                self._recent_msg_hashes.pop(k, None)
            last_sent = self._recent_msg_hashes.get(key)
            if last_sent is not None and (now - last_sent) < window:
                wait_s = int(window - (now - last_sent))
                msg = f"Blocked duplicate message to '{group_title}' (identical text sent within {int(window)}s; retry after {wait_s}s)."
                self.db.add_log(category="messages", level="warning", action="duplicate_message_blocked", message=msg, account_id=account_id, thread_id=thread_id, thread_title=group_title, status="duplicate_blocked")
                raise InstagramServiceError(ClassifiedError("duplicate_message", msg, http_status=409, should_stop_task=False, is_temporary=True))

    def _record_sent_message_hash(self, account_id: int, thread_id: str, text: str) -> None:
        window = float(getattr(self.config, "DUPLICATE_MESSAGE_WINDOW_SEC", 0) or 0)
        if window <= 0:
            return
        norm = " ".join(text.lower().split())
        digest = hashlib.sha256(norm.encode("utf-8")).hexdigest()[:16]
        with self._global_lock:
            self._recent_msg_hashes[(account_id, thread_id, digest)] = time.monotonic()

    # ── Group Fetching & Manual Thread ID Resolution ─────────────────────────

    def fetch_groups(self, account_id: int, max_pages: int | None = None) -> dict[str, Any]:
        """Fetch all accessible group chats with cursor pagination and genuine thread ID validation."""
        pages_limit = min(max_pages or self.config.MAX_FETCH_PAGES, self.config.MAX_FETCH_PAGES)
        client = self._get_or_restore_client(account_id)
        account = self.db.get_account(account_id)
        current_user_id = str(getattr(client, "user_id", "") or (account["ig_user_id"] if account else ""))

        seen_thread_ids: set[str] = set()
        groups_found: list[dict[str, Any]] = []
        skipped_invalid = 0
        pages_fetched = 0
        total_threads_scanned = 0
        truncated = False
        box_breakdown: dict[str, int] = {}
        box_warnings: list[str] = []

        with self._get_lock(account_id):
            has_chunk = hasattr(client, "direct_threads_chunk") and callable(getattr(client, "direct_threads_chunk"))
            if has_chunk:
                sig = inspect.signature(client.direct_threads_chunk)
                supports_box = "box" in sig.parameters
                supports_filter = "selected_filter" in sig.parameters
                supports_limit = "thread_message_limit" in sig.parameters
                boxes = ["primary", "general"] if supports_box else ["primary"]

                primary_error: InstagramServiceError | None = None
                for box in boxes:
                    cursor: Any = None
                    seen_cursors: set[str] = set()
                    box_groups = 0
                    for _ in range(pages_limit):
                        if len(groups_found) >= self.config.MAX_FETCH_GROUPS_PER_RUN:
                            truncated = True
                            break
                        kwargs: dict[str, Any] = {}
                        if supports_filter:
                            kwargs["selected_filter"] = ""
                        if supports_box:
                            kwargs["box"] = box
                        if supports_limit:
                            kwargs["thread_message_limit"] = 1
                        if cursor is not None:
                            kwargs["cursor"] = cursor

                        try:
                            chunk_result = client.direct_threads_chunk(**kwargs)
                        except Exception as exc:
                            classified = classify_exception(exc)
                            if box == "primary" and pages_fetched == 0:
                                self._record_error_without_destroying_session(
                                    account_id, classified, action="fetch_groups_failed", category="groups"
                                )
                                primary_error = InstagramServiceError(classified)
                                break
                            if classified.should_stop_task and (
                                classified.session_invalid
                                or classified.requires_challenge
                                or classified.error_type in {"rate_limited", "action_restricted"}
                            ):
                                self._record_error_without_destroying_session(
                                    account_id, classified, action="fetch_groups_failed", category="groups"
                                )
                                if box == "primary":
                                    primary_error = InstagramServiceError(classified)
                                else:
                                    box_warnings.append(f"Box '{box}': {classified.message}")
                                break
                            box_warnings.append(f"Box '{box}' skipped: {classified.message}")
                            break

                        if isinstance(chunk_result, tuple) and len(chunk_result) == 2:
                            threads, next_cursor = chunk_result
                        else:
                            threads, next_cursor = chunk_result, None

                        pages_fetched += 1
                        threads_list = list(threads or [])
                        total_threads_scanned += len(threads_list)

                        for thread in threads_list:
                            info = extract_thread_info(thread, current_user_id=current_user_id, box=box)
                            tid = info["thread_id"]
                            if not tid:
                                if info["is_group"]:
                                    skipped_invalid += 1
                                continue
                            if tid in seen_thread_ids:
                                continue
                            seen_thread_ids.add(tid)
                            if info["is_group"]:
                                info["source"] = "fetched"
                                groups_found.append(info)
                                box_groups += 1

                        if not next_cursor:
                            break
                        cursor_key = str(next_cursor)
                        if cursor_key in seen_cursors:
                            break
                        seen_cursors.add(cursor_key)
                        cursor = next_cursor
                    else:
                        truncated = True

                    box_breakdown[box] = box_groups
                    if primary_error is not None:
                        raise primary_error
            else:
                try:
                    threads = client.direct_threads(amount=self.config.MAX_FETCH_GROUPS_PER_RUN)
                except Exception as exc:
                    classified = classify_exception(exc)
                    self._record_error_without_destroying_session(
                        account_id, classified, action="fetch_groups_failed", category="groups"
                    )
                    raise InstagramServiceError(classified) from exc

                pages_fetched = 1
                threads_list = list(threads or [])
                total_threads_scanned = len(threads_list)
                for thread in threads_list:
                    info = extract_thread_info(thread, current_user_id=current_user_id, box="primary")
                    tid = info["thread_id"]
                    if not tid:
                        if info["is_group"]:
                            skipped_invalid += 1
                        continue
                    if tid in seen_thread_ids:
                        continue
                    seen_thread_ids.add(tid)
                    if info["is_group"]:
                        info["source"] = "fetched"
                        groups_found.append(info)
                box_breakdown["primary"] = len(groups_found)

        saved_groups = [self.db.upsert_group(account_id, g, preserve_selection=True) for g in groups_found]
        all_account_groups = self.db.list_groups(account_id)
        self.db.set_stat(account_id, "groups_fetched", len(all_account_groups))
        self.db.update_account(
            account_id,
            status="connected",
            status_detail=f"Fetched {len(saved_groups)} group(s) across {pages_fetched} page(s).",
            last_error_type="",
            last_checked_at=utc_now_iso(),
        )
        if skipped_invalid > 0:
            box_warnings.append(f"Skipped {skipped_invalid} group(s) missing a valid numeric thread ID.")
        self.db.add_log(
            category="groups",
            level="success" if saved_groups or not box_warnings else "warning",
            action="fetch_groups_success",
            message=f"Fetched {len(saved_groups)} group chat(s) (scanned {total_threads_scanned} thread(s) across {pages_fetched} page(s)).",
            account_id=account_id,
            status="success",
            meta={
                "pages_fetched": pages_fetched,
                "total_scanned": total_threads_scanned,
                "skipped_invalid": skipped_invalid,
                "warnings": box_warnings,
            },
        )
        return {
            "groups": all_account_groups,
            "fetched_count": len(saved_groups),
            "total_saved_count": len(all_account_groups),
            "pages_fetched": pages_fetched,
            "total_threads_scanned": total_threads_scanned,
            "skipped_invalid": skipped_invalid,
            "box_breakdown": box_breakdown,
            "truncated": truncated,
            "warnings": box_warnings,
        }

    def resolve_and_save_group(self, account_id: int, raw_thread_id: str, save: bool = True) -> dict[str, Any]:
        """Validate a manual Thread ID (or Direct GC URL) and resolve live group metadata."""
        try:
            thread_id = validate_thread_id(raw_thread_id)
        except ValueError as exc:
            self.db.add_log(
                category="groups",
                level="error",
                action="invalid_thread_id",
                message=str(exc),
                account_id=account_id,
                thread_id=str(raw_thread_id or ""),
                status="validation_error",
            )
            raise InstagramServiceError(ClassifiedError("validation_error", str(exc), http_status=400)) from exc

        client = self._get_or_restore_client(account_id)
        account = self.db.get_account(account_id)
        current_user_id = str(getattr(client, "user_id", "") or (account["ig_user_id"] if account else ""))

        with self._get_lock(account_id):
            try:
                thread = client.direct_thread(thread_id, amount=1)
            except TypeError:
                thread = client.direct_thread(thread_id)
            except Exception as exc:
                classified = classify_exception(exc)
                self._record_error_without_destroying_session(
                    account_id, classified, action="resolve_group_failed", category="groups", thread_id=thread_id
                )
                raise InstagramServiceError(classified) from exc

        if thread is None:
            raise InstagramServiceError(
                ClassifiedError("group_not_found", f"Group thread '{thread_id}' was not found or is inaccessible.", http_status=404)
            )

        info = extract_thread_info(thread, current_user_id=current_user_id, box="manual")
        if not info["thread_id"]:
            info["thread_id"] = thread_id
        info["source"] = "manual"
        info["is_selected"] = True

        if save:
            saved = self.db.upsert_group(account_id, info, preserve_selection=False)
            total = len(self.db.list_groups(account_id))
            self.db.set_stat(account_id, "groups_fetched", total)
            self.db.add_log(
                category="groups",
                level="success",
                action="manual_group_saved",
                message=f"Validated and saved manual thread '{saved['title']}' ({saved['thread_id']}).",
                account_id=account_id,
                thread_id=saved["thread_id"],
                thread_title=saved["title"],
                status="success",
            )
            return saved
        return info

    # ── Messaging & Group Renaming ───────────────────────────────────────────

    def send_message(
        self,
        account_id: int,
        raw_thread_id: str,
        raw_text: str,
        task_id: int | None = None,
        category: str = "messages",
    ) -> dict[str, Any]:
        """Send a single authorized text message to a specified group thread."""
        raw_tid = str(raw_thread_id if raw_thread_id is not None else "").strip()
        group = self.db.get_group(account_id, raw_tid) if raw_tid else None
        group_title = group["title"] if group else f"Thread {raw_tid or 'unknown'}"
        try:
            thread_id = validate_thread_id(raw_tid)
            text = validate_message_text(raw_text, max_length=self.config.MAX_MESSAGE_LENGTH)
        except ValueError as exc:
            self.db.add_log(
                category=category,
                level="error",
                action="invalid_thread_id",
                message=f"Group '{group_title}': {exc}",
                account_id=account_id,
                task_id=task_id,
                thread_id=raw_tid,
                thread_title=group_title,
                status="validation_error",
            )
            raise InstagramServiceError(
                ClassifiedError("validation_error", f"Group '{group_title}': {exc}", http_status=400)
            ) from exc

        group = self.db.get_group(account_id, thread_id) or group
        group_title = group["title"] if group else f"Thread {thread_id[-6:]}"

        client = self._get_or_restore_client(account_id)
        self._check_duplicate_message(account_id, thread_id, text, group_title)
        self._enforce_account_pacing(account_id)

        with self._get_lock(account_id):
            try:
                tid_int = int(thread_id)
                try:
                    response = client.direct_send(text, thread_ids=[tid_int])
                except TypeError:
                    response = client.direct_send(text, thread_ids=[thread_id])
            except Exception as exc:
                classified = classify_exception(exc)
                self.db.increment_stat(account_id, "messages_failed", 1)
                self._record_error_without_destroying_session(
                    account_id,
                    classified,
                    action="message_send_failed",
                    category=category,
                    thread_id=thread_id,
                    thread_title=group_title,
                )
                raise InstagramServiceError(classified) from exc

        if response is None or response is False:
            msg = f"Instagram did not confirm message delivery to '{group_title}' ({thread_id})."
            self.db.increment_stat(account_id, "messages_failed", 1)
            classified = ClassifiedError("delivery_unconfirmed", msg, http_status=502, should_stop_task=True)
            self._record_error_without_destroying_session(
                account_id,
                classified,
                action="message_send_failed",
                category=category,
                thread_id=thread_id,
                thread_title=group_title,
            )
            raise InstagramServiceError(classified)

        message_id = str(getattr(response, "id", "") or (response.get("id", "") if isinstance(response, dict) else ""))
        self._record_sent_message_hash(account_id, thread_id, text)
        self.db.increment_stat(account_id, "messages_sent", 1)
        self.db.update_account(account_id, last_checked_at=utc_now_iso(), last_error_type="")
        self.db.add_log(
            category=category,
            level="success",
            action="message_sent",
            message=f"Delivered message to '{group_title}' ({thread_id}): {text[:80]}" + ("…" if len(text) > 80 else ""),
            account_id=account_id,
            task_id=task_id,
            thread_id=thread_id,
            thread_title=group_title,
            status="delivered",
            meta={"message_id": message_id, "length": len(text)},
        )
        return {
            "success": True,
            "account_id": account_id,
            "thread_id": thread_id,
            "thread_title": group_title,
            "message_id": message_id,
        }

    def rename_group(
        self,
        account_id: int,
        raw_thread_id: str,
        raw_new_title: str,
        task_id: int | None = None,
    ) -> dict[str, Any]:
        """Update the title of an authorized group chat and verify the result when supported."""
        raw_tid = str(raw_thread_id if raw_thread_id is not None else "").strip()
        group = self.db.get_group(account_id, raw_tid) if raw_tid else None
        old_title = group["title"] if group else ""
        try:
            thread_id = validate_thread_id(raw_tid)
            new_title = validate_group_title(raw_new_title, max_length=self.config.MAX_GROUP_TITLE_LENGTH)
        except ValueError as exc:
            label = old_title or raw_tid or "unknown"
            self.db.add_log(
                category="rename",
                level="error",
                action="group_rename_failed",
                message=f"Group '{label}': {exc}",
                account_id=account_id,
                task_id=task_id,
                thread_id=raw_tid,
                thread_title=label,
                status="validation_error",
            )
            raise InstagramServiceError(
                ClassifiedError("validation_error", f"Group '{label}': {exc}", http_status=400)
            ) from exc

        group = self.db.get_group(account_id, thread_id) or group
        old_title = group["title"] if group else (old_title or f"Thread {thread_id[-6:]}")

        client = self._get_or_restore_client(account_id)
        self._enforce_account_pacing(account_id)
        verified = False
        confirmed_title = new_title

        with self._get_lock(account_id):
            try:
                tid_int = int(thread_id)
                try:
                    ok = client.direct_thread_update_title(tid_int, new_title)
                except TypeError:
                    ok = client.direct_thread_update_title(thread_id, new_title)
                if ok is False or ok is None:
                    raise InstagramServiceError(
                        ClassifiedError(
                            "permission_denied",
                            f"Instagram did not update the title for '{old_title}'. Verify admin permissions.",
                            http_status=403,
                            should_stop_task=True,
                        )
                    )
                if hasattr(client, "direct_thread"):
                    try:
                        try:
                            live_thread = client.direct_thread(tid_int, amount=1)
                        except TypeError:
                            live_thread = client.direct_thread(thread_id)
                        if live_thread is not None:
                            live_title = str(
                                (live_thread.get("thread_title") if isinstance(live_thread, dict) else getattr(live_thread, "thread_title", ""))
                                or ""
                            ).strip()
                            if live_title:
                                confirmed_title = live_title
                                if live_title != new_title:
                                    raise InstagramServiceError(
                                        ClassifiedError(
                                            "rename_not_applied",
                                            f"Group title remained '{live_title}' after rename request. Instagram may have blocked or rejected the change.",
                                            http_status=502,
                                            should_stop_task=True,
                                        )
                                    )
                                verified = True
                    except InstagramServiceError:
                        raise
                    except Exception:
                        verified = False
            except InstagramServiceError as exc:
                self.db.increment_stat(account_id, "renames_failed", 1)
                self.db.add_rename_history(account_id, thread_id, old_title, new_title, "failed", exc.message)
                self._record_error_without_destroying_session(
                    account_id,
                    ClassifiedError(exc.error_type, exc.message, exc.http_status, exc.should_stop_task),
                    action="group_rename_failed",
                    category="rename",
                    thread_id=thread_id,
                    thread_title=old_title,
                )
                raise
            except Exception as exc:
                classified = classify_exception(exc)
                self.db.increment_stat(account_id, "renames_failed", 1)
                self.db.add_rename_history(account_id, thread_id, old_title, new_title, "failed", classified.message)
                self._record_error_without_destroying_session(
                    account_id,
                    classified,
                    action="group_rename_failed",
                    category="rename",
                    thread_id=thread_id,
                    thread_title=old_title,
                )
                raise InstagramServiceError(classified) from exc

        if group:
            self.db.update_group_title(account_id, thread_id, confirmed_title)
        self.db.increment_stat(account_id, "groups_renamed", 1)
        self.db.add_rename_history(account_id, thread_id, old_title, confirmed_title, "success", "")
        self.db.update_account(account_id, last_checked_at=utc_now_iso(), last_error_type="")
        self.db.add_log(
            category="rename",
            level="success",
            action="group_renamed",
            message=f"Renamed group '{old_title}' → '{confirmed_title}'" + (" (verified)." if verified else "."),
            account_id=account_id,
            task_id=task_id,
            thread_id=thread_id,
            thread_title=confirmed_title,
            status="success",
            meta={"previous_name": old_title, "new_name": confirmed_title, "verified": verified},
        )
        return {
            "success": True,
            "verified": verified,
            "account_id": account_id,
            "thread_id": thread_id,
            "old_title": old_title,
            "new_title": confirmed_title,
        }
