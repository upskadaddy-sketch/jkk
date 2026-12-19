"""Security helpers: encryption, cookie parsing, redaction, and validation."""

from __future__ import annotations

import base64
import hashlib
import json
import re
from typing import Any
from urllib.parse import unquote

from cryptography.fernet import Fernet, InvalidToken


_THREAD_ID_RE = re.compile(r"^\d{5,64}$")
_IG_DIRECT_URL_RE = re.compile(r"instagram\.com/direct/t/(\d{5,64})(?:[/?#]|$)", re.IGNORECASE)
_USERNAME_RE = re.compile(r"^[A-Za-z0-9._]{1,30}$")
_SESSIONID_COOKIE_RE = re.compile(r"(?:^|[;\s])sessionid\s*=\s*([^;\s]+)", re.IGNORECASE)
_SECRET_VALUE_PATTERNS = [
    re.compile(r"(sessionid\s*=\s*)([^;\s&\"']+)", re.IGNORECASE),
    re.compile(r"(csrftoken\s*=\s*)([^;\s&\"']+)", re.IGNORECASE),
    re.compile(r"(authorization['\"]?\s*[:=]\s*['\"]?)([^'\"\s,;]+)", re.IGNORECASE),
    re.compile(r"(password['\"]?\s*[:=]\s*['\"]?)([^'\"\s,;]+)", re.IGNORECASE),
    re.compile(r"(Bearer\s+)([A-Za-z0-9\-._~+/=]+)", re.IGNORECASE),
    re.compile(r"(IGT:2:)([A-Za-z0-9\-._~+/=]+)", re.IGNORECASE),
    re.compile(r"(ds_user_id\s*=\s*)([^;\s&\"']+)", re.IGNORECASE),
]


class SecurityError(Exception):
    """Raised when encryption/decryption or credential validation fails."""


class SessionCipher:
    """Fernet-based encryption for persisted account session blobs."""

    def __init__(self, key: str = "", fallback_secret: str = "") -> None:
        raw_key = (key or "").strip()
        if raw_key:
            self._fernet = self._build_fernet_from_env(raw_key)
            self.key_source = "SESSION_ENCRYPTION_KEY"
        elif fallback_secret:
            digest = hashlib.sha256(fallback_secret.encode("utf-8")).digest()
            derived = base64.urlsafe_b64encode(digest)
            self._fernet = Fernet(derived)
            self.key_source = "SECRET_KEY_DERIVED"
        else:
            raise SecurityError("Either SESSION_ENCRYPTION_KEY or SECRET_KEY must be set.")

    @staticmethod
    def _build_fernet_from_env(raw_key: str) -> Fernet:
        key_bytes = raw_key.encode("utf-8")
        try:
            return Fernet(key_bytes)
        except Exception:
            if len(raw_key) < 16:
                raise SecurityError(
                    "SESSION_ENCRYPTION_KEY must be a valid Fernet key or a passphrase of at least 16 characters."
                )
            digest = hashlib.sha256(key_bytes).digest()
            return Fernet(base64.urlsafe_b64encode(digest))

    def encrypt_json(self, payload: dict[str, Any]) -> str:
        serialized = json.dumps(payload, separators=(",", ":"), ensure_ascii=True)
        token = self._fernet.encrypt(serialized.encode("utf-8"))
        return token.decode("utf-8")

    def decrypt_json(self, token: str) -> dict[str, Any]:
        if not token:
            return {}
        try:
            raw = self._fernet.decrypt(token.encode("utf-8"))
            parsed = json.loads(raw.decode("utf-8"))
            return parsed if isinstance(parsed, dict) else {}
        except InvalidToken as exc:
            raise SecurityError(
                "Stored session could not be decrypted. Verify SESSION_ENCRYPTION_KEY / SECRET_KEY."
            ) from exc
        except json.JSONDecodeError as exc:
            raise SecurityError("Stored session payload is corrupted.") from exc


def parse_session_input(raw_input: str) -> dict[str, str]:
    """Parse a raw Instagram sessionid, cookie header, or JSON session payload."""
    text = (raw_input or "").strip()
    if not text:
        raise ValueError("Session ID is required.")

    if len(text) >= 2 and text[0] == text[-1] and text[0] in {"'", '"'}:
        text = text[1:-1].strip()

    cookies: dict[str, str] = {}

    if text.startswith("{") and text.endswith("}"):
        try:
            data = json.loads(text)
            if not isinstance(data, dict):
                raise ValueError("JSON session input must be an object.")
            for k, v in data.items():
                if v is not None:
                    cookies[str(k).strip().lower()] = str(v).strip()
        except json.JSONDecodeError as exc:
            raise ValueError(f"Invalid JSON session data: {exc.msg}") from exc
    elif "=" in text and (";" in text or _SESSIONID_COOKIE_RE.search(text)):
        for part in text.split(";"):
            part = part.strip()
            if not part or "=" not in part:
                continue
            name, value = part.split("=", 1)
            cookies[name.strip().lower()] = value.strip()
    else:
        cookies["sessionid"] = text

    sessionid = cookies.get("sessionid", "").strip()
    if not sessionid:
        raise ValueError("No valid 'sessionid' value found in the provided input.")

    decoded = unquote(sessionid).strip()
    if any(ch.isspace() for ch in decoded):
        raise ValueError("Session ID must not contain whitespace.")
    if len(decoded) < 12:
        raise ValueError("Session ID appears too short or malformed.")

    ds_user_id = cookies.get("ds_user_id", "").strip()
    if not ds_user_id:
        parts = decoded.split(":")
        if parts and parts[0].isdigit():
            ds_user_id = parts[0]

    result: dict[str, str] = {"sessionid": decoded}
    if ds_user_id and ds_user_id.isdigit():
        result["ds_user_id"] = ds_user_id
    csrftoken = cookies.get("csrftoken", "").strip()
    if csrftoken:
        result["csrftoken"] = csrftoken
    mid = cookies.get("mid", "").strip()
    if mid:
        result["mid"] = mid
    ig_did = cookies.get("ig_did", "").strip()
    if ig_did:
        result["ig_did"] = ig_did
    return result


def mask_secret(value: str, visible_prefix: int = 4, visible_suffix: int = 3) -> str:
    text = (value or "").strip()
    if not text:
        return ""
    if len(text) <= visible_prefix + visible_suffix + 2:
        return "*" * len(text)
    return f"{text[:visible_prefix]}...{text[-visible_suffix:]}"


def redact_secrets(message: str, extra_secrets: list[str] | None = None) -> str:
    """Redact passwords, cookies, session IDs, and bearer tokens from log strings."""
    sanitized = str(message or "")
    if extra_secrets:
        for secret in extra_secrets:
            s = (secret or "").strip()
            if len(s) >= 4:
                sanitized = sanitized.replace(s, "[REDACTED]")
                decoded = unquote(s)
                if decoded != s and len(decoded) >= 4:
                    sanitized = sanitized.replace(decoded, "[REDACTED]")
    for pattern in _SECRET_VALUE_PATTERNS:
        sanitized = pattern.sub(r"\1[REDACTED]", sanitized)
    return sanitized


def validate_username(username: str) -> str:
    cleaned = (username or "").strip().lstrip("@").lower()
    if not cleaned:
        raise ValueError("Username is required.")
    if not _USERNAME_RE.match(cleaned):
        raise ValueError("Username may only contain letters, numbers, dots, and underscores (max 30 chars).")
    return cleaned


def extract_thread_id_from_input(raw_input: Any) -> str:
    """Extract a numeric Instagram Direct thread ID from raw text or a Direct GC URL."""
    cleaned = str(raw_input if raw_input is not None else "").strip()
    if not cleaned:
        return ""
    url_match = _IG_DIRECT_URL_RE.search(cleaned)
    if url_match:
        return url_match.group(1)
    return cleaned


def validate_thread_id(thread_id: Any) -> str:
    """Validate Instagram Direct thread ID as a numeric string (5 to 64 digits).

    Real Instagram Direct thread IDs are commonly 38-40 digit 128-bit numeric strings
    (e.g. 340282366841710300949128...), while thread_v2_id values are ~17 digits.
    Also accepts Instagram Direct URLs (https://www.instagram.com/direct/t/<id>/).
    Always preserved as strings to prevent JavaScript 64-bit integer precision loss.
    """
    extracted = extract_thread_id_from_input(thread_id)
    if not extracted:
        raise ValueError("Group Thread ID is required.")
    if not _THREAD_ID_RE.match(extracted):
        raise ValueError(
            f"Invalid Group Thread ID '{extracted}': expected a numeric string (5 to 64 digits) or Instagram Direct URL."
        )
    return extracted


def validate_group_title(title: str, max_length: int = 100) -> str:
    cleaned = (title or "").strip()
    if not cleaned:
        raise ValueError("New group name is required.")
    if len(cleaned) > max_length:
        raise ValueError(f"Group name must be {max_length} characters or fewer.")
    if any(ord(ch) < 32 for ch in cleaned):
        raise ValueError("Group name cannot contain control characters.")
    return cleaned


def validate_message_text(text: str, max_length: int = 1000) -> str:
    cleaned = (text or "").strip()
    if not cleaned:
        raise ValueError("Message text cannot be empty.")
    if len(cleaned) > max_length:
        raise ValueError(f"Message text must be {max_length} characters or fewer.")
    return cleaned
