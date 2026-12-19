"""Regression tests for Instagram session stability, security, and isolation."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from config import Config
from database import Database
from services.instagram_service import InstagramService, InstagramServiceError
from services.security import SessionCipher


class ChallengeRequired(Exception):
    pass


class LoginRequired(Exception):
    pass


class CountingFakeClient:
    def __init__(self, username: str = "acct", user_id: str = "1001") -> None:
        self.user_id = user_id
        self.username = username
        self.settings: dict[str, Any] = {"uuids": {"phone_id": "keep-this-device"}, "cookies": {}}
        self.private = SimpleNamespace(cookies=SimpleNamespace(set=lambda *a, **kw: None))
        self.login_calls = 0
        self.account_info_calls = 0
        self.send_calls = 0
        self.logout_called = False
        self.fail_next_with: Exception | None = None
        self.return_empty_settings = False

    def set_settings(self, s: dict[str, Any]) -> None:
        self.settings = dict(s)

    def get_settings(self) -> dict[str, Any]:
        if self.return_empty_settings:
            return {}
        return dict(self.settings)

    def login_by_sessionid(self, sessionid: str) -> bool:
        self.login_calls += 1
        if self.fail_next_with:
            exc, self.fail_next_with = self.fail_next_with, None
            raise exc
        self.settings.setdefault("cookies", {})["sessionid"] = sessionid
        return True

    def account_info(self) -> Any:
        self.account_info_calls += 1
        if self.fail_next_with:
            exc, self.fail_next_with = self.fail_next_with, None
            raise exc
        return SimpleNamespace(username=self.username, pk=self.user_id)

    def direct_send(self, text: str, thread_ids: list[Any]):
        self.send_calls += 1
        if self.fail_next_with:
            exc, self.fail_next_with = self.fail_next_with, None
            raise exc
        return SimpleNamespace(id="msg-1")

    def logout(self) -> None:
        self.logout_called = True
        raise AssertionError("logout() must NEVER be called!")


def _make_svc(tmp_path: Path, clients: list[CountingFakeClient]):
    cfg = Config(SECRET_KEY="sess-stability-secret", SQLITE_PATH=str(tmp_path / "sess.db"))
    db = Database(cfg)
    cipher = SessionCipher(fallback_secret=cfg.SECRET_KEY)
    idx = {"i": 0}

    def factory():
        c = clients[idx["i"]]
        idx["i"] = min(idx["i"] + 1, len(clients) - 1)
        return c

    return db, cipher, cfg, InstagramService(db=db, cipher=cipher, config=cfg, client_factory=factory)


def test_no_duplicate_auth_calls_and_reconnect_cooldown(tmp_path: Path):
    c1 = CountingFakeClient(username="alpha", user_id="111")
    db, _, _, svc = _make_svc(tmp_path, [c1])

    acc = svc.login_with_sessionid("111:valid_sess_token_1234:1", label="Alpha")
    # login_by_sessionid populated username & user_id -> ZERO redundant account_info() call!
    assert c1.login_calls == 1
    assert c1.account_info_calls == 0

    # Reconnect reuses cached client and calls account_info() EXACTLY ONCE
    svc.reconnect_account(acc["id"])
    assert c1.account_info_calls == 1
    assert c1.login_calls == 1

    # Immediate second reconnect is blocked by per-account cooldown
    with pytest.raises(InstagramServiceError) as exc:
        svc.reconnect_account(acc["id"])
    assert exc.value.error_type == "reconnect_cooldown"
    assert c1.account_info_calls == 1


def test_restore_from_db_reuses_session_without_relogin_and_preserves_device(tmp_path: Path):
    c_initial = CountingFakeClient(username="persist", user_id="222")
    db, cipher, cfg, svc1 = _make_svc(tmp_path, [c_initial])
    acc = svc1.login_with_sessionid("222:persist_tok_abcdef:1", label="Persist")
    assert c_initial.login_calls == 1

    # Simulate app restart with a fresh InstagramService pointing at the SAME database
    c_restarted = CountingFakeClient(username="persist", user_id="222")
    c_restarted.settings = {}
    c_restarted.user_id = ""
    svc2 = InstagramService(db=db, cipher=cipher, config=cfg, client_factory=lambda: c_restarted)

    svc2.send_message(acc["id"], "34028236684171030094912812345678901234", "Hello after restart")
    # Saved cookie restored from DB -> ZERO new login_by_sessionid() call!
    assert c_restarted.login_calls == 0
    assert c_restarted.settings["uuids"]["phone_id"] == "keep-this-device"
    logs = db.list_logs(account_id=acc["id"], limit=20)
    assert any(l["action"] == "session_restored" for l in logs)

    # Empty get_settings() during reconnect MUST NOT wipe saved device fingerprint
    c_restarted.return_empty_settings = True
    svc2.reconnect_account(acc["id"])
    stored = db.get_account(acc["id"], include_session=True)
    decrypted = cipher.decrypt_json(stored["encrypted_session"])
    assert decrypted["uuids"]["phone_id"] == "keep-this-device"


def test_challenge_and_expired_block_retries_and_isolate_accounts(tmp_path: Path):
    c1 = CountingFakeClient(username="one", user_id="101")
    c2 = CountingFakeClient(username="two", user_id="202")
    db, _, _, svc = _make_svc(tmp_path, [c1, c2])

    a1 = svc.login_with_sessionid("101:token_one_abcdef:1", label="One")
    a2 = svc.login_with_sessionid("202:token_two_abcdef:1", label="Two")

    # Account 1 hits challenge_required
    c1.fail_next_with = ChallengeRequired("challenge_required")
    with pytest.raises(InstagramServiceError) as exc1:
        svc.send_message(a1["id"], "34028236684171030094912812345678901234", "msg1")
    assert exc1.value.error_type == "challenge_required"
    assert c1.send_calls == 1

    # Subsequent call on Account 1 is blocked locally (ZERO extra Instagram requests!)
    with pytest.raises(InstagramServiceError) as exc2:
        svc.send_message(a1["id"], "34028236684171030094912812345678901234", "msg2")
    assert exc2.value.error_type == "challenge_required"
    assert c1.send_calls == 1

    # Account 2 remains completely healthy and unaffected!
    assert svc.send_message(a2["id"], "34028236684171030094912812345678901234", "ok on two")["success"] is True
    assert db.get_account(a2["id"])["status"] == "connected"

    # Temporary network error on Account 2 preserves connected session
    c2.fail_next_with = ConnectionError("timed out")
    with pytest.raises(InstagramServiceError) as exc_net:
        svc.send_message(a2["id"], "34028236684171030094912812345678901234", "net fail")
    assert exc_net.value.error_type == "network_error"
    assert db.get_account(a2["id"])["status"] == "connected"
    assert any(l["action"] == "session_preserved_on_network_error" for l in db.list_logs(account_id=a2["id"], limit=20))

    # Disconnect never calls logout()
    svc.disconnect_account(a2["id"])
    assert c2.logout_called is False
    assert c1.logout_called is False


def test_duplicate_message_block_without_hourly_daily_caps(tmp_path: Path):
    c = CountingFakeClient(username="guarded", user_id="303")
    cfg = Config(
        SECRET_KEY="safety-cap-secret",
        SQLITE_PATH=str(tmp_path / "cap.db"),
        DUPLICATE_MESSAGE_WINDOW_SEC=60,
        MIN_INTER_OP_GAP_SEC=0,
    )
    db = Database(cfg)
    cipher = SessionCipher(fallback_secret=cfg.SECRET_KEY)
    svc = InstagramService(db=db, cipher=cipher, config=cfg, client_factory=lambda: c)
    acc = svc.login_with_sessionid("303:guarded_tok_9876:1", label="Guarded")
    tid = "34028236684171030094912812345678901234"

    # First message succeeds
    assert svc.send_message(acc["id"], tid, "Hello world 1")["success"] is True
    assert c.send_calls == 1

    # Exact duplicate within window is blocked (ZERO extra Instagram request!)
    with pytest.raises(InstagramServiceError) as dup_exc:
        svc.send_message(acc["id"], tid, "  hello   WORLD 1 ")
    assert dup_exc.value.error_type == "duplicate_message"
    assert c.send_calls == 1

    # Many unique messages continue without hitting any arbitrary hourly/daily cap
    for n in range(2, 40):
        assert svc.send_message(acc["id"], tid, f"Unique message #{n}")["success"] is True
    assert c.send_calls == 39


def test_checkpoint_and_disabled_classifications_block_all_ops(tmp_path: Path):
    from services.instagram_service import classify_exception

    cp = classify_exception(RuntimeError("checkpoint_required: suspicious login attempt"))
    assert cp.error_type == "checkpoint_required"
    assert cp.requires_challenge is True

    dis = classify_exception(RuntimeError("AccountDisabled: account has been disabled"))
    assert dis.error_type == "account_disabled"
    assert dis.session_invalid is True

    c1 = CountingFakeClient(username="cp_user", user_id="404")
    db, _, _, svc = _make_svc(tmp_path, [c1])
    acc = svc.login_with_sessionid("404:cp_tok_abcdef:1", label="CPUser")

    c1.fail_next_with = RuntimeError("checkpoint_required: unusual login")
    with pytest.raises(InstagramServiceError) as e1:
        svc.send_message(acc["id"], "34028236684171030094912812345678901234", "hi")
    assert e1.value.error_type == "checkpoint_required"
    assert db.get_account(acc["id"])["status"] == "checkpoint_required"
    assert c1.send_calls == 1

    # Blocked locally with ZERO extra network calls
    with pytest.raises(InstagramServiceError) as e2:
        svc.send_message(acc["id"], "34028236684171030094912812345678901234", "retry")
    assert e2.value.error_type == "checkpoint_required"
    assert c1.send_calls == 1


def test_account_pacing_enforces_minimum_gap(tmp_path: Path):
    import time

    c = CountingFakeClient(username="paced", user_id="505")
    cfg = Config(SECRET_KEY="pace-secret", SQLITE_PATH=str(tmp_path / "pace.db"), MIN_INTER_OP_GAP_SEC=1)
    db = Database(cfg)
    cipher = SessionCipher(fallback_secret=cfg.SECRET_KEY)
    svc = InstagramService(db=db, cipher=cipher, config=cfg, client_factory=lambda: c)
    acc = svc.login_with_sessionid("505:paced_tok_abcdef:1", label="Paced")
    tid = "34028236684171030094912812345678901234"
    t0 = time.monotonic()
    svc.send_message(acc["id"], tid, "First paced msg")
    svc.send_message(acc["id"], tid, "Second paced msg")
    elapsed = time.monotonic() - t0
    assert elapsed >= 0.9


