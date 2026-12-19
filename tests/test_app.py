"""Comprehensive end-to-end tests for SINISTER FAST PANEL."""

from __future__ import annotations

import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from app import create_app
from config import Config
from database import Database
from services.instagram_service import extract_thread_info


class PleaseWaitFewMinutes(Exception):
    pass


class FakeClient:
    def __init__(self, username: str = "demo", user_id: str = "111111") -> None:
        self.user_id = user_id
        self.username = username
        self.logout_called = False
        self.settings: dict[str, Any] = {"cookies": {}}
        self.private = SimpleNamespace(cookies={})
        self.sent_messages: list[tuple[str, list[Any]]] = []
        self.renamed: list[tuple[Any, str]] = []
        self.chunk_pages: dict[tuple[str, Any], tuple[list[Any], Any]] = {}
        self.threads_by_id: dict[str, Any] = {}
        self.fail_next_with: Exception | None = None

    def set_settings(self, s: dict[str, Any]) -> None:
        self.settings = dict(s)

    def get_settings(self) -> dict[str, Any]:
        return dict(self.settings)

    def login_by_sessionid(self, sessionid: str) -> bool:
        self.settings["cookies"] = {"sessionid": sessionid}
        return True

    def login(self, username: str, password: str, verification_code: str = "") -> bool:
        self.username = username
        return True

    def account_info(self) -> Any:
        return SimpleNamespace(username=self.username, pk=self.user_id)

    def direct_threads_chunk(self, selected_filter: str = "", box: str = "primary", thread_message_limit: int = 1, cursor: Any = None):
        if self.fail_next_with:
            exc, self.fail_next_with = self.fail_next_with, None
            raise exc
        return self.chunk_pages.get((box, cursor), ([], None))

    def direct_thread(self, thread_id: str, amount: int = 1):
        return self.threads_by_id.get(str(thread_id))

    def direct_send(self, text: str, thread_ids: list[Any]):
        if self.fail_next_with:
            exc, self.fail_next_with = self.fail_next_with, None
            raise exc
        self.sent_messages.append((text, thread_ids))
        return SimpleNamespace(id=f"msg-{len(self.sent_messages)}")

    def direct_thread_update_title(self, thread_id: Any, title: str) -> bool:
        self.renamed.append((thread_id, title))
        existing = self.threads_by_id.get(str(thread_id))
        if existing is not None:
            existing.thread_title = title
        return True

    def logout(self) -> None:
        self.logout_called = True
        raise AssertionError("Must NEVER call client.logout()!")


def _make_thread(tid: str, title: str, is_group: bool, users: list[str], admins: list[str] | None = None, v2_id: str = ""):
    return SimpleNamespace(
        id=tid,
        thread_id=tid,
        thread_v2_id=v2_id,
        pk=v2_id or tid,
        thread_title=title,
        is_group=is_group,
        users=[SimpleNamespace(username=u, full_name=u) for u in users],
        admin_user_ids=admins or [],
        muted=False,
        last_activity_at=None,
    )


def _create_test_app(tmp_path: Path, admin_password: str = ""):
    cfg = Config(
        SECRET_KEY="sfp-test-secret",
        SQLITE_PATH=str(tmp_path / "sfp.db"),
        PANEL_ADMIN_PASSWORD=admin_password,
        SESSION_COOKIE_SECURE=False,
        MIN_MESSAGE_DELAY=5,
        DEFAULT_MESSAGE_DELAY=5,
        MIN_FAST_DELAY=5,
        DEFAULT_FAST_DELAY=5,
        MIN_RENAME_DELAY=10,
        DEFAULT_RENAME_DELAY=10,
        MIN_PAUSE_DURATION=15,
        DEFAULT_PAUSE_DURATION=15,
        MIN_INTER_OP_GAP_SEC=0,
    )
    c1 = FakeClient(username="alpha_user", user_id="111111")
    c2 = FakeClient(username="beta_user", user_id="222222")
    tid38 = "34028236684171030094912812345678901234"
    c1.chunk_pages = {
        ("primary", None): (
            [
                _make_thread(tid38, "Alpha Squad", True, ["u1", "u2"], admins=["111111"], v2_id="17841400112233445"),
                _make_thread("999000111", "Direct DM", False, ["u1"]),
                _make_thread("not-numeric-id", "Bad Thread", True, ["u3", "u4"]),
            ],
            "cursor_2",
        ),
        ("primary", "cursor_2"): ([_make_thread("34028236684171030094912899999999999999", "Second GC", True, ["u5", "u6"])], None),
        ("general", None): ([], None),
    }
    c1.threads_by_id[tid38] = _make_thread(tid38, "Alpha Squad", True, ["u1", "u2"], admins=["111111"])
    c1.threads_by_id["34028236684171030094912855555555555555"] = _make_thread("34028236684171030094912855555555555555", "Manual GC", True, ["a", "b"])
    clients = [c1, c2]
    idx = {"i": 0}

    def factory():
        c = clients[idx["i"]]
        idx["i"] = min(idx["i"] + 1, len(clients) - 1)
        return c

    return create_app(config=cfg, client_factory=factory), clients, cfg


def test_extract_thread_info_prefers_full_38_digit_id():
    tid38 = "34028236684171030094912812345678901234"
    info = extract_thread_info(
        {"thread_title": "Squad", "thread_id": tid38, "thread_v2_id": "17841400112233445", "is_group": True, "users": [{"username": "bob"}]}
    )
    assert info["thread_id"] == tid38

    bad = extract_thread_info({"thread_title": "No ID Group", "is_group": True, "users": [{"username": "bob", "pk": "12345678"}]})
    assert bad["thread_id"] == ""


def test_html_branding_and_sections(tmp_path: Path):
    app, _, _ = _create_test_app(tmp_path)
    client = app.test_client()

    res = client.get("/")
    assert res.status_code == 200
    html = res.get_data(as_text=True)
    for label in [
        "SINISTER FAST PANEL",
        "Fleet Overview",
        "Managed Instagram Accounts",
        "Single GC Messaging",
        "Multi-GC Settings",
        "Fast Messaging Engine",
        "Group Name Changer",
        "Instagram Session Creator",
        "GLOBAL LIVE ACTIVITY CONSOLE",
    ]:
        assert label in html


def test_full_multi_account_workflow_and_isolation(tmp_path: Path):
    app, clients, cfg = _create_test_app(tmp_path)
    client = app.test_client()
    tid38 = "34028236684171030094912812345678901234"

    # 1. Add Account 1 (session) & Account 2 (password)
    r1 = client.post("/api/accounts/login/session", json={"label": "Alpha", "session_input": "111111:secret_tok_alpha_123:1"})
    assert r1.status_code == 201
    a1 = r1.get_json()["account"]["id"]

    r2 = client.post("/api/accounts/login/password", json={"label": "Beta", "username": "beta_user", "password": "SuperPassword123!"})
    assert r2.status_code == 201
    a2 = r2.get_json()["account"]["id"]

    # Ensure no secrets leaked in logs or account payloads
    assert "secret_tok_alpha_123" not in str(client.get("/api/accounts").get_json())
    logs_str = str(client.get("/api/logs").get_json())
    assert "SuperPassword123!" not in logs_str
    assert "secret_tok_alpha_123" not in logs_str

    # 2. Edit account label independently
    ed = client.put(f"/api/accounts/{a1}", json={"label": "Alpha Prime"})
    assert ed.status_code == 200
    assert ed.get_json()["account"]["label"] == "Alpha Prime"
    assert client.get(f"/api/accounts/{a2}").get_json()["account"]["label"] == "Beta"

    # 3. Fetch groups: pagination, DM excluded, bad non-numeric skipped, 38-digit ID preserved
    fg = client.post(f"/api/accounts/{a1}/groups/fetch", json={})
    assert fg.status_code == 200
    body = fg.get_json()
    assert body["fetched_count"] == 2
    assert body["skipped_invalid"] == 1
    assert any(g["thread_id"] == tid38 for g in body["groups"])

    # 4. Manual Direct GC URL resolution
    manual_url = "https://www.instagram.com/direct/t/34028236684171030094912855555555555555/"
    mg = client.post(f"/api/accounts/{a1}/groups/manual", json={"thread_id": manual_url, "resolve_live": True})
    assert mg.status_code == 201
    assert mg.get_json()["group"]["title"] == "Manual GC"

    # 5. Select all / deselect all
    sel = client.post(f"/api/accounts/{a1}/groups/selection", json={"action": "select_all"})
    assert sel.status_code == 200
    assert sel.get_json()["selected_count"] == 3

    # 6. Independent settings (saving a1 must not alter a2)
    client.put(
        f"/api/accounts/{a1}/settings",
        json={
            "single_gc_thread_id": tid38,
            "single_gc_message": "Hello {target} line 1",
            "message_prefix": "[SFP]",
            "target_name": "Team",
            "single_gc_cycles": 3,
            "fast_messaging_enabled": True,
            "fast_message_delay_sec": 5,
            "rename_enabled": True,
        },
    )
    client.put(
        f"/api/accounts/{a2}/settings",
        json={"fast_messaging_enabled": False, "message_delay_sec": 99, "rename_enabled": False},
    )
    s1 = client.get(f"/api/accounts/{a1}/settings").get_json()["settings"]
    s2 = client.get(f"/api/accounts/{a2}/settings").get_json()["settings"]
    assert s1["fast_messaging_enabled"] is True
    assert s1["single_gc_cycles"] == 3
    assert s2["fast_messaging_enabled"] is False
    assert s2["message_delay_sec"] == 99
    assert s2["rename_enabled"] is False

    # 7. Group Rename + History
    ren = client.post("/api/rename/apply", json={"account_id": a1, "thread_id": tid38, "new_title": "Alpha Renamed", "confirmed": True})
    assert ren.status_code == 200
    assert ren.get_json()["result"]["old_title"] == "Alpha Squad"
    assert ren.get_json()["result"]["new_title"] == "Alpha Renamed"
    hist = client.get(f"/api/rename/history?account_id={a1}").get_json()["history"]
    assert len(hist) == 1
    assert hist[0]["old_title"] == "Alpha Squad"
    assert hist[0]["new_title"] == "Alpha Renamed"

    # 8. Invalid Thread ID rejected before task_started is logged
    bad = client.post(
        f"/api/accounts/{a1}/single_messaging/start",
        json={"thread_id": "bad-name", "message": "hi", "confirmed": True},
    )
    assert bad.status_code == 400

    # 9. Scheduled multi-cycle task starts, runs first send, stays active in cooldown, and stops cleanly
    start = client.post(
        f"/api/accounts/{a1}/single_messaging/start",
        json={"thread_id": tid38, "message": "Msg {target}", "prefix": "[SFP]", "target_name": "Crew", "delay_sec": 5, "cooldown_sec": 15, "cycles": 3, "confirmed": True},
    )
    assert start.status_code == 201
    task_id = start.get_json()["task"]["id"]
    time.sleep(0.35)
    t_mid = client.get(f"/api/tasks/{task_id}").get_json()["task"]
    assert t_mid["status"] == "running"  # Does NOT immediately stop after 1 message!
    assert t_mid["success_count"] == 1
    assert t_mid["total_cycles"] == 3
    assert clients[0].sent_messages[-1][0] == "[SFP] Msg Crew"

    # Duplicate start rejected
    dup = client.post(
        f"/api/accounts/{a1}/single_messaging/start",
        json={"thread_id": tid38, "message": "Dup", "cycles": 2, "confirmed": True},
    )
    assert dup.status_code == 409

    # Stop task reliably
    stopped = client.post(f"/api/accounts/{a1}/single_messaging/stop", json={})
    assert stopped.status_code == 200
    assert stopped.get_json()["task"]["status"] == "stopped"

    # 10. Fast Messaging task start & stop
    fm = client.post(
        f"/api/accounts/{a1}/fast_messaging/start",
        json={"thread_ids": [tid38], "message": "Fast ping", "delay_sec": 5, "cooldown_sec": 15, "cycles": 2, "confirmed": True},
    )
    assert fm.status_code == 201
    time.sleep(0.25)
    fm_stop = client.post(f"/api/accounts/{a1}/fast_messaging/stop", json={})
    assert fm_stop.status_code == 200
    assert fm_stop.get_json()["task"]["status"] == "stopped"

    # 11. Disconnect never calls logout()
    disc = client.post(f"/api/accounts/{a1}/disconnect", json={})
    assert disc.status_code == 200
    assert clients[0].logout_called is False

    # 12. Global SSE log stream works & includes actual events
    sse = client.get("/api/logs/stream?once=1&after_id=0")
    assert sse.status_code == 200
    assert sse.mimetype == "text/event-stream"
    sse_text = sse.get_data(as_text=True)
    assert "Alpha Renamed" in sse_text
    assert "fast_task_started" in sse_text

    # 13. Database persistence across re-init
    db2 = Database(cfg)
    assert len(db2.list_accounts()) == 2

    # 14. Delete account
    d_res = client.delete(f"/api/accounts/{a2}")
    assert d_res.status_code == 200
    assert len(client.get("/api/accounts").get_json()["accounts"]) == 1


def test_ten_consecutive_tasks_and_cooldown_lifecycle(tmp_path: Path):
    """Regression test: messaging must NEVER stop unexpectedly after ~6 tasks."""
    app, clients, cfg = _create_test_app(tmp_path)
    client = app.test_client()
    tid38 = "34028236684171030094912812345678901234"

    a1 = client.post("/api/accounts/login/session", json={"label": "Runner", "session_input": "111111:runner_tok_12345:1"}).get_json()["account"]["id"]
    client.post(f"/api/accounts/{a1}/groups/manual", json={"thread_id": tid38, "resolve_live": True})

    # Run 10 consecutive single-cycle tasks back to back
    completed_ids = []
    for i in range(1, 11):
        res = client.post(
            f"/api/accounts/{a1}/single_messaging/start",
            json={
                "thread_id": tid38,
                "message": f"Consecutive #{i}",
                "delay_sec": 5,
                "cooldown_sec": 15,
                "cooldown_after": 3,
                "cycles": 1,
                "confirmed": True,
            },
        )
        assert res.status_code == 201, f"Task {i} failed to start: {res.get_json()}"
        tid = res.get_json()["task"]["id"]
        for _ in range(40):
            t = client.get(f"/api/tasks/{tid}").get_json()["task"]
            if t["status"] == "completed":
                break
            time.sleep(0.05)
        assert t["status"] == "completed", f"Task {i} ended in {t['status']}"
        assert t["success_count"] == 1
        completed_ids.append(tid)
    assert len(completed_ids) == 10
    assert len(clients[0].sent_messages) == 10

    # Verify cooldown triggers after `cooldown_after=1` on a 2-cycle Single GC task (NOT silent)
    cd_start = client.post(
        f"/api/accounts/{a1}/single_messaging/start",
        json={
            "thread_id": tid38,
            "message": "Cooldown check",
            "delay_sec": 5,
            "cooldown_sec": 15,
            "cooldown_after": 1,
            "cycles": 2,
            "confirmed": True,
        },
    )
    assert cd_start.status_code == 201
    cd_tid = cd_start.get_json()["task"]["id"]
    time.sleep(0.35)
    t_cd = client.get(f"/api/tasks/{cd_tid}").get_json()["task"]
    assert t_cd["status"] == "cooldown"
    assert t_cd["cooldown_until"] != ""
    assert t_cd["cooldown_remaining_sec"] > 0

    # Live worker status endpoint reports active worker & cooldown count
    ws = client.get("/api/tasks/status").get_json()["status"]
    assert ws["active_worker_count"] == 1
    assert ws["cooldown_tasks"] == 1

    # Logs include cooldown_started
    logs = client.get(f"/api/logs?account_id={a1}&limit=50").get_json()["logs"]
    assert any(l["action"] == "cooldown_started" for l in logs)

    # Stop cleanly during cooldown
    st = client.post(f"/api/accounts/{a1}/single_messaging/stop", json={})
    assert st.status_code == 200
    assert st.get_json()["task"]["status"] == "stopped"
    assert "cooldown" in st.get_json()["task"]["stop_reason"].lower()

    # Restart reconciliation handles 'cooldown' tasks left in DB
    db_raw = Database(cfg)
    orphan_id = db_raw.create_task(a1, "message", {}, total_items=5, total_cycles=2)
    db_raw.update_task(orphan_id, status="cooldown", cooldown_until="2099-01-01T00:00:00+00:00")
    db_reinit = Database(cfg)
    reconciled = db_reinit.get_task(orphan_id)
    assert reconciled is not None
    assert reconciled["status"] == "stopped"
    assert reconciled["cooldown_until"] == ""
    assert "restarted" in reconciled["stop_reason"].lower()


def test_independent_delay_rename_cooldown_and_fast_settings(tmp_path: Path):
    """Fast Messaging settings must NEVER overwrite normal Message Delay or Rename Delay."""
    app, clients, _ = _create_test_app(tmp_path)
    client = app.test_client()
    a1 = client.post("/api/accounts/login/session", json={"label": "Acct1", "session_input": "111111:acct1_tok_99999:1"}).get_json()["account"]["id"]
    a2 = client.post("/api/accounts/login/session", json={"label": "Acct2", "session_input": "222222:acct2_tok_99999:1"}).get_json()["account"]["id"]

    # Configure Account 1 normal message, rename, and cooldown
    client.put(
        f"/api/accounts/{a1}/settings",
        json={
            "message_delay_sec": 22,
            "rename_delay_sec": 44,
            "pause_after_ops": 7,
            "pause_duration_sec": 90,
            "single_gc_delay_sec": 18,
            "single_gc_cooldown_after": 6,
            "multi_gc_delay_sec": 25,
            "multi_gc_cooldown_after": 8,
            "fast_messaging_enabled": False,
        },
    )
    # Now enable and configure Fast Messaging independently on Account 1
    client.put(
        f"/api/accounts/{a1}/settings",
        json={
            "fast_messaging_enabled": True,
            "fast_message_delay_sec": 6,
            "fast_message_cooldown_sec": 35,
            "fast_cooldown_after_msgs": 4,
            "fast_message_text": "Fast independent text",
        },
    )
    # Configure Account 2 differently
    client.put(
        f"/api/accounts/{a2}/settings",
        json={
            "message_delay_sec": 60,
            "rename_delay_sec": 120,
            "fast_messaging_enabled": False,
        },
    )

    s1 = client.get(f"/api/accounts/{a1}/settings").get_json()["settings"]
    s2 = client.get(f"/api/accounts/{a2}/settings").get_json()["settings"]
    assert s1["message_delay_sec"] == 22
    assert s1["rename_delay_sec"] == 44
    assert s1["pause_after_ops"] == 7
    assert s1["pause_duration_sec"] == 90
    assert s1["single_gc_delay_sec"] == 18
    assert s1["single_gc_cooldown_after"] == 6
    assert s1["multi_gc_delay_sec"] == 25
    assert s1["multi_gc_cooldown_after"] == 8
    assert s1["fast_messaging_enabled"] is True
    assert s1["fast_message_delay_sec"] == 6
    assert s1["fast_message_cooldown_sec"] == 35
    assert s1["fast_cooldown_after_msgs"] == 4
    assert s2["message_delay_sec"] == 60
    assert s2["rename_delay_sec"] == 120
    assert s2["fast_messaging_enabled"] is False

    # Failed task records status='failed' and stop_reason (NOT overwritten by stop_task)
    tid38 = "34028236684171030094912812345678901234"
    clients[0].fail_next_with = PleaseWaitFewMinutes("rate limited")
    f_res = client.post(
        f"/api/accounts/{a1}/single_messaging/start",
        json={"thread_id": tid38, "message": "Should fail safely", "cycles": 2, "confirmed": True},
    )
    ftid = f_res.get_json()["task"]["id"]
    for _ in range(30):
        ft = client.get(f"/api/tasks/{ftid}").get_json()["task"]
        if ft["status"] == "failed":
            break
        time.sleep(0.05)
    assert ft["status"] == "failed"
    assert "rate_limited" in ft["stop_reason"]
    after_stop = client.post(f"/api/tasks/{ftid}/stop", json={}).get_json()["task"]
    assert after_stop["status"] == "failed"  # Must NOT be overwritten to 'stopped'


def test_panel_password_and_rate_limit_halt(tmp_path: Path):
    app, clients, _ = _create_test_app(tmp_path, admin_password="topsecret")
    client = app.test_client()

    assert client.get("/api/dashboard").status_code == 401
    assert client.post("/api/panel/login", json={"password": "wrong"}).status_code == 401
    assert client.post("/api/panel/login", json={"password": "topsecret"}).status_code == 200

    a1 = client.post("/api/accounts/login/session", json={"label": "One", "session_input": "111111:sess_ok_token_123:1"}).get_json()["account"]["id"]
    clients[0].fail_next_with = PleaseWaitFewMinutes("rate limit")
    r = client.post("/api/messages/send", json={"account_id": a1, "thread_id": "34028236684171030094912812345678901234", "message": "hi", "confirmed": True})
    assert r.status_code == 429
    assert r.get_json()["error_type"] == "rate_limited"
