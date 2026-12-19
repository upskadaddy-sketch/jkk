"""Persistent database layer for SINISTER FAST PANEL.

Supports PostgreSQL (Render production) and SQLite (local / persistent disk).
Maintains strict per-account isolation for all settings, sessions, groups, tasks, and logs.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from config import Config
from services.security import redact_secrets


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Database:
    """Thread-safe SQL database wrapper with automatic PostgreSQL/SQLite dialect handling."""

    def __init__(self, config: Config) -> None:
        self.config = config
        self._lock = threading.RLock()
        self.backend: str
        self._pg_driver: Any = None
        self._pg_url: str = ""
        self._sqlite_path: Path | None = None

        db_url = config.DATABASE_URL
        if db_url.startswith("postgresql://"):
            self.backend = "postgres"
            self._pg_url = db_url
            self._pg_driver = self._import_pg_driver()
        else:
            self.backend = "sqlite"
            if db_url.startswith("sqlite:///"):
                raw_path = db_url[len("sqlite:///") :]
                self._sqlite_path = Path(raw_path)
            else:
                self._sqlite_path = Path(config.SQLITE_PATH)
            self._sqlite_path.parent.mkdir(parents=True, exist_ok=True)

        self.init_schema()

    @staticmethod
    def _import_pg_driver() -> tuple[str, Any]:
        try:
            import psycopg

            return ("psycopg", psycopg)
        except ImportError:
            pass
        try:
            import psycopg2
            import psycopg2.extras

            return ("psycopg2", psycopg2)
        except ImportError as exc:
            raise RuntimeError(
                "DATABASE_URL points to PostgreSQL, but neither 'psycopg' nor 'psycopg2-binary' is installed."
            ) from exc

    def _adapt_sql(self, sql: str) -> str:
        if self.backend == "postgres":
            return sql.replace("?", "%s")
        return sql

    def _sqlite_connect(self) -> sqlite3.Connection:
        assert self._sqlite_path is not None
        conn = sqlite3.connect(str(self._sqlite_path), timeout=30, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute("PRAGMA busy_timeout=15000;")
        return conn

    def _init_sqlite_wal(self) -> None:
        if self.backend != "sqlite":
            return
        with self._lock:
            conn = self._sqlite_connect()
            try:
                conn.execute("PRAGMA journal_mode=WAL;")
                conn.execute("PRAGMA synchronous=NORMAL;")
                conn.commit()
            finally:
                conn.close()

    @contextmanager
    def connection(self) -> Iterator[Any]:
        if self.backend == "postgres":
            driver_name, driver = self._pg_driver
            if driver_name == "psycopg":
                from psycopg.rows import dict_row

                conn = driver.connect(self._pg_url, row_factory=dict_row)
            else:
                conn = driver.connect(self._pg_url)
            try:
                yield conn
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()
        else:
            with self._lock:
                conn = self._sqlite_connect()
                try:
                    yield conn
                    conn.commit()
                except Exception:
                    conn.rollback()
                    raise
                finally:
                    conn.close()

    def _with_retry(self, fn):
        import time

        last_exc = None
        for attempt in range(4):
            try:
                return fn()
            except sqlite3.OperationalError as exc:
                last_exc = exc
                if "locked" not in str(exc).lower() and "busy" not in str(exc).lower():
                    raise
                time.sleep(0.08 * (attempt + 1))
        assert last_exc is not None
        raise last_exc

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> int:
        adapted = self._adapt_sql(sql)

        def _do():
            with self.connection() as conn:
                cur = conn.cursor()
                cur.execute(adapted, params)
                rowcount = cur.rowcount if cur.rowcount is not None else 0
                cur.close()
                return rowcount

        return self._with_retry(_do) if self.backend == "sqlite" else _do()

    def execute_insert(self, sql: str, params: tuple[Any, ...] = ()) -> int:
        def _do():
            if self.backend == "postgres":
                adapted = self._adapt_sql(sql)
                if "RETURNING" not in adapted.upper():
                    adapted = adapted.rstrip().rstrip(";") + " RETURNING id"
                with self.connection() as conn:
                    cur = conn.cursor()
                    cur.execute(adapted, params)
                    row = cur.fetchone()
                    cur.close()
                    if isinstance(row, dict):
                        return int(row["id"])
                    return int(row[0])
            else:
                adapted = self._adapt_sql(sql)
                with self.connection() as conn:
                    cur = conn.execute(adapted, params)
                    return int(cur.lastrowid)

        return self._with_retry(_do) if self.backend == "sqlite" else _do()

    def fetch_one(self, sql: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
        adapted = self._adapt_sql(sql)
        with self.connection() as conn:
            if self.backend == "postgres" and self._pg_driver[0] == "psycopg2":
                import psycopg2.extras

                cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
            else:
                cur = conn.cursor()
            cur.execute(adapted, params)
            row = cur.fetchone()
            cur.close()
            return dict(row) if row is not None else None

    def fetch_all(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        adapted = self._adapt_sql(sql)
        with self.connection() as conn:
            if self.backend == "postgres" and self._pg_driver[0] == "psycopg2":
                import psycopg2.extras

                cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
            else:
                cur = conn.cursor()
            cur.execute(adapted, params)
            rows = cur.fetchall()
            cur.close()
            return [dict(r) for r in rows]

    def init_schema(self) -> None:
        self._init_sqlite_wal()
        pk = "SERIAL PRIMARY KEY" if self.backend == "postgres" else "INTEGER PRIMARY KEY AUTOINCREMENT"
        statements = [
            f"""
            CREATE TABLE IF NOT EXISTS accounts (
                id {pk},
                label TEXT NOT NULL,
                username TEXT NOT NULL DEFAULT '',
                ig_user_id TEXT NOT NULL DEFAULT '',
                login_method TEXT NOT NULL DEFAULT 'sessionid',
                encrypted_session TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'disconnected',
                status_detail TEXT NOT NULL DEFAULT '',
                last_error_type TEXT NOT NULL DEFAULT '',
                last_connected_at TEXT NOT NULL DEFAULT '',
                last_checked_at TEXT NOT NULL DEFAULT '',
                is_active INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """,
            f"""
            CREATE TABLE IF NOT EXISTS account_settings (
                account_id INTEGER PRIMARY KEY REFERENCES accounts(id) ON DELETE CASCADE,
                message_delay_sec INTEGER NOT NULL DEFAULT {self.config.DEFAULT_MESSAGE_DELAY},
                rename_delay_sec INTEGER NOT NULL DEFAULT {self.config.DEFAULT_RENAME_DELAY},
                pause_after_ops INTEGER NOT NULL DEFAULT {self.config.DEFAULT_PAUSE_AFTER},
                pause_duration_sec INTEGER NOT NULL DEFAULT {self.config.DEFAULT_PAUSE_DURATION},
                max_ops_per_task INTEGER NOT NULL DEFAULT {self.config.DEFAULT_TASK_OPERATIONS},
                message_template TEXT NOT NULL DEFAULT '',
                message_prefix TEXT NOT NULL DEFAULT '',
                target_name TEXT NOT NULL DEFAULT '',
                rotation_mode TEXT NOT NULL DEFAULT 'sequential',
                rename_template TEXT NOT NULL DEFAULT '',
                gc_mode TEXT NOT NULL DEFAULT 'single',
                single_gc_thread_id TEXT NOT NULL DEFAULT '',
                single_gc_message TEXT NOT NULL DEFAULT '',
                single_gc_delay_sec INTEGER NOT NULL DEFAULT {self.config.DEFAULT_MESSAGE_DELAY},
                single_gc_cooldown_sec INTEGER NOT NULL DEFAULT {self.config.DEFAULT_PAUSE_DURATION},
                single_gc_cycles INTEGER NOT NULL DEFAULT {self.config.DEFAULT_TASK_CYCLES},
                multi_gc_message TEXT NOT NULL DEFAULT '',
                multi_gc_delay_sec INTEGER NOT NULL DEFAULT {self.config.DEFAULT_MESSAGE_DELAY},
                multi_gc_cooldown_sec INTEGER NOT NULL DEFAULT {self.config.DEFAULT_PAUSE_DURATION},
                multi_gc_cycles INTEGER NOT NULL DEFAULT 3,
                fast_messaging_enabled INTEGER NOT NULL DEFAULT 0,
                fast_message_text TEXT NOT NULL DEFAULT '',
                fast_message_delay_sec INTEGER NOT NULL DEFAULT {self.config.DEFAULT_FAST_DELAY},
                fast_message_cooldown_sec INTEGER NOT NULL DEFAULT {self.config.DEFAULT_PAUSE_DURATION},
                fast_message_cycles INTEGER NOT NULL DEFAULT {self.config.DEFAULT_TASK_CYCLES},
                fast_thread_ids_json TEXT NOT NULL DEFAULT '[]',
                rename_enabled INTEGER NOT NULL DEFAULT 1,
                rename_cooldown_sec INTEGER NOT NULL DEFAULT {self.config.DEFAULT_PAUSE_DURATION},
                tasks_enabled INTEGER NOT NULL DEFAULT 1,
                updated_at TEXT NOT NULL
            )
            """,
            f"""
            CREATE TABLE IF NOT EXISTS account_groups (
                id {pk},
                account_id INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
                thread_id TEXT NOT NULL,
                thread_pk TEXT NOT NULL DEFAULT '',
                title TEXT NOT NULL DEFAULT '',
                is_group INTEGER NOT NULL DEFAULT 1,
                participant_count INTEGER NOT NULL DEFAULT 0,
                participants_json TEXT NOT NULL DEFAULT '[]',
                box TEXT NOT NULL DEFAULT 'primary',
                is_admin INTEGER NOT NULL DEFAULT 0,
                is_muted INTEGER NOT NULL DEFAULT 0,
                is_selected INTEGER NOT NULL DEFAULT 0,
                source TEXT NOT NULL DEFAULT 'fetched',
                last_activity_at TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                UNIQUE (account_id, thread_id)
            )
            """,
            f"""
            CREATE TABLE IF NOT EXISTS tasks (
                id {pk},
                account_id INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
                task_type TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                payload_json TEXT NOT NULL DEFAULT '{{}}',
                total_items INTEGER NOT NULL DEFAULT 0,
                completed_items INTEGER NOT NULL DEFAULT 0,
                success_count INTEGER NOT NULL DEFAULT 0,
                failure_count INTEGER NOT NULL DEFAULT 0,
                current_cycle INTEGER NOT NULL DEFAULT 0,
                total_cycles INTEGER NOT NULL DEFAULT 1,
                last_error TEXT NOT NULL DEFAULT '',
                started_at TEXT NOT NULL DEFAULT '',
                finished_at TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """,
            f"""
            CREATE TABLE IF NOT EXISTS operation_logs (
                id {pk},
                account_id INTEGER REFERENCES accounts(id) ON DELETE CASCADE,
                task_id INTEGER REFERENCES tasks(id) ON DELETE SET NULL,
                category TEXT NOT NULL DEFAULT 'system',
                level TEXT NOT NULL DEFAULT 'info',
                action TEXT NOT NULL DEFAULT '',
                thread_id TEXT NOT NULL DEFAULT '',
                thread_title TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'info',
                message TEXT NOT NULL DEFAULT '',
                meta_json TEXT NOT NULL DEFAULT '{{}}',
                created_at TEXT NOT NULL
            )
            """,
            f"""
            CREATE TABLE IF NOT EXISTS rename_history (
                id {pk},
                account_id INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
                thread_id TEXT NOT NULL,
                old_title TEXT NOT NULL DEFAULT '',
                new_title TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'success',
                error_message TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            )
            """,
            f"""
            CREATE TABLE IF NOT EXISTS account_stats (
                account_id INTEGER PRIMARY KEY REFERENCES accounts(id) ON DELETE CASCADE,
                messages_sent INTEGER NOT NULL DEFAULT 0,
                messages_failed INTEGER NOT NULL DEFAULT 0,
                groups_renamed INTEGER NOT NULL DEFAULT 0,
                renames_failed INTEGER NOT NULL DEFAULT 0,
                groups_fetched INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_groups_account ON account_groups(account_id)",
            "CREATE INDEX IF NOT EXISTS idx_tasks_account ON tasks(account_id, status)",
            "CREATE INDEX IF NOT EXISTS idx_logs_account ON operation_logs(account_id, id)",
            "CREATE INDEX IF NOT EXISTS idx_logs_id ON operation_logs(id)",
            "CREATE INDEX IF NOT EXISTS idx_rename_account ON rename_history(account_id, id)",
        ]
        for stmt in statements:
            self.execute(stmt)

        # Safe column migrations for pre-existing DBs
        migrations = [
            ("account_settings", "message_prefix", "TEXT NOT NULL DEFAULT ''"),
            ("account_settings", "target_name", "TEXT NOT NULL DEFAULT ''"),
            ("account_settings", "rotation_mode", "TEXT NOT NULL DEFAULT 'sequential'"),
            ("account_settings", "single_gc_thread_id", "TEXT NOT NULL DEFAULT ''"),
            ("account_settings", "single_gc_message", "TEXT NOT NULL DEFAULT ''"),
            ("account_settings", "single_gc_delay_sec", f"INTEGER NOT NULL DEFAULT {self.config.DEFAULT_MESSAGE_DELAY}"),
            ("account_settings", "single_gc_cooldown_sec", f"INTEGER NOT NULL DEFAULT {self.config.DEFAULT_PAUSE_DURATION}"),
            ("account_settings", "single_gc_cycles", f"INTEGER NOT NULL DEFAULT {self.config.DEFAULT_TASK_CYCLES}"),
            ("account_settings", "multi_gc_message", "TEXT NOT NULL DEFAULT ''"),
            ("account_settings", "multi_gc_delay_sec", f"INTEGER NOT NULL DEFAULT {self.config.DEFAULT_MESSAGE_DELAY}"),
            ("account_settings", "multi_gc_cooldown_sec", f"INTEGER NOT NULL DEFAULT {self.config.DEFAULT_PAUSE_DURATION}"),
            ("account_settings", "multi_gc_cycles", "INTEGER NOT NULL DEFAULT 3"),
            ("account_settings", "fast_messaging_enabled", "INTEGER NOT NULL DEFAULT 0"),
            ("account_settings", "fast_message_text", "TEXT NOT NULL DEFAULT ''"),
            ("account_settings", "fast_message_delay_sec", f"INTEGER NOT NULL DEFAULT {self.config.DEFAULT_FAST_DELAY}"),
            ("account_settings", "fast_message_cooldown_sec", f"INTEGER NOT NULL DEFAULT {self.config.DEFAULT_PAUSE_DURATION}"),
            ("account_settings", "fast_message_cycles", f"INTEGER NOT NULL DEFAULT {self.config.DEFAULT_TASK_CYCLES}"),
            ("account_settings", "fast_thread_ids_json", "TEXT NOT NULL DEFAULT '[]'"),
            ("account_settings", "rename_enabled", "INTEGER NOT NULL DEFAULT 1"),
            ("account_settings", "rename_cooldown_sec", f"INTEGER NOT NULL DEFAULT {self.config.DEFAULT_PAUSE_DURATION}"),
            ("account_settings", "single_gc_cooldown_after", f"INTEGER NOT NULL DEFAULT {self.config.DEFAULT_PAUSE_AFTER}"),
            ("account_settings", "multi_gc_cooldown_after", f"INTEGER NOT NULL DEFAULT {self.config.DEFAULT_PAUSE_AFTER}"),
            ("account_settings", "fast_cooldown_after_msgs", f"INTEGER NOT NULL DEFAULT {self.config.DEFAULT_PAUSE_AFTER}"),
            ("account_settings", "rename_cooldown_after", f"INTEGER NOT NULL DEFAULT {self.config.DEFAULT_PAUSE_AFTER}"),
            ("account_settings", "single_gc_prefix", "TEXT NOT NULL DEFAULT ''"),
            ("account_settings", "single_gc_target_name", "TEXT NOT NULL DEFAULT ''"),
            ("account_settings", "multi_gc_prefix", "TEXT NOT NULL DEFAULT ''"),
            ("account_settings", "multi_gc_target_name", "TEXT NOT NULL DEFAULT ''"),
            ("account_settings", "fast_prefix", "TEXT NOT NULL DEFAULT ''"),
            ("account_settings", "fast_target_name", "TEXT NOT NULL DEFAULT ''"),
            ("account_settings", "fast_rotation_mode", "TEXT NOT NULL DEFAULT 'sequential'"),
            ("tasks", "current_cycle", "INTEGER NOT NULL DEFAULT 0"),
            ("tasks", "total_cycles", "INTEGER NOT NULL DEFAULT 1"),
            ("tasks", "cooldown_until", "TEXT NOT NULL DEFAULT ''"),
            ("tasks", "next_run_at", "TEXT NOT NULL DEFAULT ''"),
            ("tasks", "stop_reason", "TEXT NOT NULL DEFAULT ''"),
        ]
        for tbl, col, defn in migrations:
            self._ensure_column(tbl, col, defn)

        # Reconcile tasks orphaned by a previous server restart (including cooldown!)
        now = utc_now_iso()
        self.execute(
            """
            UPDATE tasks
            SET status = 'stopped',
                cooldown_until = '',
                next_run_at = '',
                stop_reason = 'Application restarted; task paused/stopped safely.',
                last_error = 'Application restarted; task stopped safely. Restart manually if needed.',
                finished_at = ?,
                updated_at = ?
            WHERE status IN ('running', 'paused', 'cooldown')
            """,
            (now, now),
        )

    def _ensure_column(self, table: str, column: str, definition: str) -> None:
        if self.backend == "postgres":
            row = self.fetch_one(
                """
                SELECT column_name FROM information_schema.columns
                WHERE table_name = ? AND column_name = ?
                """,
                (table, column),
            )
            if not row:
                self.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
        else:
            rows = self.fetch_all(f"PRAGMA table_info({table})")
            existing_cols = {str(r.get("name", "")) for r in rows}
            if column not in existing_cols:
                self.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")

    # ── Accounts ─────────────────────────────────────────────────────────────

    def create_account(
        self,
        label: str,
        username: str = "",
        ig_user_id: str = "",
        login_method: str = "sessionid",
        encrypted_session: str = "",
        status: str = "disconnected",
        status_detail: str = "",
        last_error_type: str = "",
        last_connected_at: str = "",
        make_active: bool = False,
    ) -> int:
        now = utc_now_iso()
        if make_active:
            self.execute("UPDATE accounts SET is_active = 0")
        else:
            existing = self.fetch_one("SELECT COUNT(*) AS cnt FROM accounts")
            if existing and int(existing["cnt"]) == 0:
                make_active = True

        account_id = self.execute_insert(
            """
            INSERT INTO accounts (
                label, username, ig_user_id, login_method, encrypted_session,
                status, status_detail, last_error_type, last_connected_at,
                last_checked_at, is_active, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                label.strip(),
                username.strip(),
                ig_user_id.strip(),
                login_method,
                encrypted_session,
                status,
                status_detail,
                last_error_type,
                last_connected_at,
                now if last_connected_at else "",
                1 if make_active else 0,
                now,
                now,
            ),
        )
        self.ensure_account_records(account_id)
        return account_id

    def ensure_account_records(self, account_id: int) -> None:
        now = utc_now_iso()
        if not self.fetch_one("SELECT account_id FROM account_settings WHERE account_id = ?", (account_id,)):
            self.execute(
                """
                INSERT INTO account_settings (
                    account_id, message_delay_sec, rename_delay_sec,
                    pause_after_ops, pause_duration_sec, max_ops_per_task,
                    single_gc_delay_sec, single_gc_cooldown_sec, single_gc_cycles,
                    multi_gc_delay_sec, multi_gc_cooldown_sec, multi_gc_cycles,
                    fast_messaging_enabled, fast_message_delay_sec,
                    fast_message_cooldown_sec, fast_message_cycles,
                    rename_enabled, rename_cooldown_sec, tasks_enabled, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 3, 0, ?, ?, ?, 1, ?, 1, ?)
                """,
                (
                    account_id,
                    self.config.DEFAULT_MESSAGE_DELAY,
                    self.config.DEFAULT_RENAME_DELAY,
                    self.config.DEFAULT_PAUSE_AFTER,
                    self.config.DEFAULT_PAUSE_DURATION,
                    self.config.DEFAULT_TASK_OPERATIONS,
                    self.config.DEFAULT_MESSAGE_DELAY,
                    self.config.DEFAULT_PAUSE_DURATION,
                    self.config.DEFAULT_TASK_CYCLES,
                    self.config.DEFAULT_MESSAGE_DELAY,
                    self.config.DEFAULT_PAUSE_DURATION,
                    self.config.DEFAULT_FAST_DELAY,
                    self.config.DEFAULT_PAUSE_DURATION,
                    self.config.DEFAULT_TASK_CYCLES,
                    self.config.DEFAULT_PAUSE_DURATION,
                    now,
                ),
            )
        if not self.fetch_one("SELECT account_id FROM account_stats WHERE account_id = ?", (account_id,)):
            self.execute(
                """
                INSERT INTO account_stats (
                    account_id, messages_sent, messages_failed,
                    groups_renamed, renames_failed, groups_fetched, updated_at
                ) VALUES (?, 0, 0, 0, 0, 0, ?)
                """,
                (account_id, now),
            )

    def get_account(self, account_id: int, include_session: bool = False) -> dict[str, Any] | None:
        row = self.fetch_one("SELECT * FROM accounts WHERE id = ?", (account_id,))
        if not row:
            return None
        return self._format_account_row(row, include_session=include_session)

    def list_accounts(self) -> list[dict[str, Any]]:
        rows = self.fetch_all("SELECT * FROM accounts ORDER BY is_active DESC, id ASC")
        return [self._format_account_row(r, include_session=False) for r in rows]

    def _latest_task_summary(self, account_id: int, task_type: str) -> dict[str, Any]:
        row = self.fetch_one(
            """
            SELECT id, status, total_items, completed_items, success_count, failure_count,
                   current_cycle, total_cycles, cooldown_until, next_run_at, stop_reason,
                   last_error, started_at, updated_at
            FROM tasks
            WHERE account_id = ? AND task_type = ?
            ORDER BY CASE WHEN status IN ('running', 'cooldown', 'paused') THEN 0 ELSE 1 END, id DESC
            LIMIT 1
            """,
            (account_id, task_type),
        )
        if not row:
            return {
                "task_id": None,
                "status": "idle",
                "total_items": 0,
                "completed_items": 0,
                "success_count": 0,
                "failure_count": 0,
                "current_cycle": 0,
                "total_cycles": 0,
                "cooldown_until": "",
                "cooldown_remaining_sec": 0,
                "next_run_at": "",
                "stop_reason": "",
                "last_error": "",
                "started_at": "",
                "updated_at": "",
            }
        cd_until = str(row.get("cooldown_until") or "")
        return {
            "task_id": int(row["id"]),
            "status": str(row["status"]),
            "total_items": int(row["total_items"]),
            "completed_items": int(row["completed_items"]),
            "success_count": int(row["success_count"]),
            "failure_count": int(row["failure_count"]),
            "current_cycle": int(row.get("current_cycle") or 0),
            "total_cycles": int(row.get("total_cycles") or 0),
            "cooldown_until": cd_until,
            "cooldown_remaining_sec": self._calc_remaining_sec(cd_until),
            "next_run_at": str(row.get("next_run_at") or ""),
            "stop_reason": str(row.get("stop_reason") or ""),
            "last_error": str(row["last_error"] or ""),
            "started_at": str(row.get("started_at") or ""),
            "updated_at": str(row["updated_at"] or ""),
        }

    @staticmethod
    def _calc_remaining_sec(iso_ts: str) -> int:
        if not iso_ts:
            return 0
        try:
            dt = datetime.fromisoformat(iso_ts.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            rem = int((dt - datetime.now(timezone.utc)).total_seconds())
            return max(0, rem)
        except ValueError:
            return 0

    def _derive_session_status(self, row: dict[str, Any]) -> str:
        has_session = bool(row.get("encrypted_session"))
        status = str(row.get("status") or "disconnected")
        if not has_session:
            return "none"
        if status == "connected":
            return "valid"
        if status in {"expired", "challenge_required", "checkpoint_required", "disabled", "rate_limited", "restricted"}:
            return status
        return "saved"

    def _format_account_row(self, row: dict[str, Any], include_session: bool = False) -> dict[str, Any]:
        account_id = int(row["id"])
        stats = self.get_stats(account_id)
        settings = self.get_settings(account_id)
        group_cnt_row = self.fetch_one(
            "SELECT COUNT(*) AS cnt, COALESCE(SUM(is_selected), 0) AS sel FROM account_groups WHERE account_id = ?",
            (account_id,),
        )
        active_task_row = self.fetch_one(
            "SELECT COUNT(*) AS cnt FROM tasks WHERE account_id = ? AND status IN ('running', 'cooldown', 'paused')",
            (account_id,),
        )
        msg_state = self._latest_task_summary(account_id, "message")
        single_state = self._latest_task_summary(account_id, "single_message")
        fast_state = self._latest_task_summary(account_id, "fast_message")
        ren_state = self._latest_task_summary(account_id, "rename")
        last_log_row = self.fetch_one(
            "SELECT action, level, status, message, created_at FROM operation_logs WHERE account_id = ? ORDER BY id DESC LIMIT 1",
            (account_id,),
        )
        last_activity = (
            {
                "action": str(last_log_row["action"]),
                "level": str(last_log_row["level"]),
                "status": str(last_log_row["status"]),
                "message": str(last_log_row["message"]),
                "created_at": str(last_log_row["created_at"]),
            }
            if last_log_row
            else None
        )
        out = {
            "id": account_id,
            "label": row["label"],
            "username": row["username"],
            "ig_user_id": row["ig_user_id"],
            "login_method": row["login_method"],
            "has_saved_session": bool(row.get("encrypted_session")),
            "session_status": self._derive_session_status(row),
            "status": row["status"],
            "status_detail": row["status_detail"],
            "last_error_type": row["last_error_type"],
            "last_connected_at": row["last_connected_at"],
            "last_checked_at": row["last_checked_at"],
            "last_activity": last_activity,
            "is_active": bool(row["is_active"]),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "groups_count": int(group_cnt_row["cnt"]) if group_cnt_row else 0,
            "selected_groups_count": int(group_cnt_row["sel"] or 0) if group_cnt_row else 0,
            "active_tasks_count": int(active_task_row["cnt"]) if active_task_row else 0,
            "messaging_status": msg_state["status"],
            "messaging_task_id": msg_state["task_id"],
            "messaging_state": msg_state,
            "single_messaging_status": single_state["status"],
            "single_messaging_task_id": single_state["task_id"],
            "single_messaging_state": single_state,
            "fast_messaging_status": fast_state["status"],
            "fast_messaging_task_id": fast_state["task_id"],
            "fast_messaging_state": fast_state,
            "rename_status": ren_state["status"],
            "rename_task_id": ren_state["task_id"],
            "rename_state": ren_state,
            "settings": settings,
            "stats": stats,
        }
        if include_session:
            out["encrypted_session"] = row.get("encrypted_session", "")
        return out

    def update_account(self, account_id: int, **fields: Any) -> None:
        allowed = {
            "label",
            "username",
            "ig_user_id",
            "login_method",
            "encrypted_session",
            "status",
            "status_detail",
            "last_error_type",
            "last_connected_at",
            "last_checked_at",
            "is_active",
        }
        updates = {k: v for k, v in fields.items() if k in allowed}
        if not updates:
            return
        updates["updated_at"] = utc_now_iso()
        set_clause = ", ".join(f"{k} = ?" for k in updates.keys())
        params = tuple(updates.values()) + (account_id,)
        self.execute(f"UPDATE accounts SET {set_clause} WHERE id = ?", params)

    def set_active_account(self, account_id: int) -> bool:
        exists = self.fetch_one("SELECT id FROM accounts WHERE id = ?", (account_id,))
        if not exists:
            return False
        self.execute("UPDATE accounts SET is_active = 0")
        self.execute(
            "UPDATE accounts SET is_active = 1, updated_at = ? WHERE id = ?",
            (utc_now_iso(), account_id),
        )
        return True

    def delete_account(self, account_id: int) -> bool:
        was_active = self.fetch_one("SELECT is_active FROM accounts WHERE id = ?", (account_id,))
        if not was_active:
            return False
        self.execute("DELETE FROM accounts WHERE id = ?", (account_id,))
        if was_active["is_active"]:
            nxt = self.fetch_one("SELECT id FROM accounts ORDER BY id ASC LIMIT 1")
            if nxt:
                self.set_active_account(int(nxt["id"]))
        return True

    # ── Settings ─────────────────────────────────────────────────────────────

    def get_settings(self, account_id: int) -> dict[str, Any]:
        self.ensure_account_records(account_id)
        row = self.fetch_one("SELECT * FROM account_settings WHERE account_id = ?", (account_id,))
        assert row is not None
        try:
            fast_ids = json.loads(row.get("fast_thread_ids_json") or "[]")
            if not isinstance(fast_ids, list):
                fast_ids = []
        except json.JSONDecodeError:
            fast_ids = []
        return {
            "account_id": int(row["account_id"]),
            "message_delay_sec": int(row["message_delay_sec"]),
            "rename_delay_sec": int(row["rename_delay_sec"]),
            "pause_after_ops": int(row["pause_after_ops"]),
            "pause_duration_sec": int(row["pause_duration_sec"]),
            "max_ops_per_task": int(row["max_ops_per_task"]),
            "message_template": row.get("message_template") or "",
            "message_prefix": row.get("message_prefix") or "",
            "target_name": row.get("target_name") or "",
            "rotation_mode": row.get("rotation_mode") or "sequential",
            "rename_template": row.get("rename_template") or "",
            "gc_mode": row.get("gc_mode") or "single",
            "single_gc_thread_id": row.get("single_gc_thread_id") or "",
            "single_gc_message": row.get("single_gc_message") or "",
            "single_gc_prefix": row.get("single_gc_prefix") or "",
            "single_gc_target_name": row.get("single_gc_target_name") or "",
            "single_gc_delay_sec": int(row.get("single_gc_delay_sec", self.config.DEFAULT_MESSAGE_DELAY)),
            "single_gc_cooldown_sec": int(row.get("single_gc_cooldown_sec", self.config.DEFAULT_PAUSE_DURATION)),
            "single_gc_cooldown_after": int(row.get("single_gc_cooldown_after", row.get("pause_after_ops", self.config.DEFAULT_PAUSE_AFTER))),
            "single_gc_cycles": int(row.get("single_gc_cycles", self.config.DEFAULT_TASK_CYCLES)),
            "multi_gc_message": row.get("multi_gc_message") or "",
            "multi_gc_prefix": row.get("multi_gc_prefix") or "",
            "multi_gc_target_name": row.get("multi_gc_target_name") or "",
            "multi_gc_delay_sec": int(row.get("multi_gc_delay_sec", self.config.DEFAULT_MESSAGE_DELAY)),
            "multi_gc_cooldown_sec": int(row.get("multi_gc_cooldown_sec", self.config.DEFAULT_PAUSE_DURATION)),
            "multi_gc_cooldown_after": int(row.get("multi_gc_cooldown_after", row.get("pause_after_ops", self.config.DEFAULT_PAUSE_AFTER))),
            "multi_gc_cycles": int(row.get("multi_gc_cycles", 3)),
            "fast_messaging_enabled": bool(row.get("fast_messaging_enabled", 0)),
            "fast_message_text": row.get("fast_message_text") or "",
            "fast_prefix": row.get("fast_prefix") or "",
            "fast_target_name": row.get("fast_target_name") or "",
            "fast_rotation_mode": row.get("fast_rotation_mode") or "sequential",
            "fast_message_delay_sec": int(row.get("fast_message_delay_sec", self.config.DEFAULT_FAST_DELAY)),
            "fast_message_cooldown_sec": int(row.get("fast_message_cooldown_sec", self.config.DEFAULT_PAUSE_DURATION)),
            "fast_cooldown_after_msgs": int(row.get("fast_cooldown_after_msgs", row.get("pause_after_ops", self.config.DEFAULT_PAUSE_AFTER))),
            "fast_message_cycles": int(row.get("fast_message_cycles", self.config.DEFAULT_TASK_CYCLES)),
            "fast_thread_ids": [str(x) for x in fast_ids if str(x).strip()],
            "rename_enabled": bool(row.get("rename_enabled", 1)),
            "rename_cooldown_sec": int(row.get("rename_cooldown_sec", self.config.DEFAULT_PAUSE_DURATION)),
            "rename_cooldown_after": int(row.get("rename_cooldown_after", row.get("pause_after_ops", self.config.DEFAULT_PAUSE_AFTER))),
            "tasks_enabled": bool(row.get("tasks_enabled", 1)),
            "updated_at": row["updated_at"],
        }

    def update_settings(self, account_id: int, updates: dict[str, Any]) -> dict[str, Any]:
        self.ensure_account_records(account_id)
        allowed = {
            "message_delay_sec",
            "rename_delay_sec",
            "pause_after_ops",
            "pause_duration_sec",
            "max_ops_per_task",
            "message_template",
            "message_prefix",
            "target_name",
            "rotation_mode",
            "rename_template",
            "gc_mode",
            "single_gc_thread_id",
            "single_gc_message",
            "single_gc_prefix",
            "single_gc_target_name",
            "single_gc_delay_sec",
            "single_gc_cooldown_sec",
            "single_gc_cooldown_after",
            "single_gc_cycles",
            "multi_gc_message",
            "multi_gc_prefix",
            "multi_gc_target_name",
            "multi_gc_delay_sec",
            "multi_gc_cooldown_sec",
            "multi_gc_cooldown_after",
            "multi_gc_cycles",
            "fast_messaging_enabled",
            "fast_message_text",
            "fast_prefix",
            "fast_target_name",
            "fast_rotation_mode",
            "fast_message_delay_sec",
            "fast_message_cooldown_sec",
            "fast_cooldown_after_msgs",
            "fast_message_cycles",
            "fast_thread_ids_json",
            "rename_enabled",
            "rename_cooldown_sec",
            "rename_cooldown_after",
            "tasks_enabled",
        }
        clean = {k: v for k, v in updates.items() if k in allowed}
        if clean:
            clean["updated_at"] = utc_now_iso()
            set_clause = ", ".join(f"{k} = ?" for k in clean.keys())
            params = tuple(clean.values()) + (account_id,)
            self.execute(f"UPDATE account_settings SET {set_clause} WHERE account_id = ?", params)
        return self.get_settings(account_id)

    # ── Stats ────────────────────────────────────────────────────────────────

    def get_stats(self, account_id: int) -> dict[str, int]:
        self.ensure_account_records(account_id)
        row = self.fetch_one("SELECT * FROM account_stats WHERE account_id = ?", (account_id,))
        assert row is not None
        return {
            "messages_sent": int(row["messages_sent"]),
            "messages_failed": int(row["messages_failed"]),
            "groups_renamed": int(row["groups_renamed"]),
            "renames_failed": int(row["renames_failed"]),
            "groups_fetched": int(row["groups_fetched"]),
        }

    def increment_stat(self, account_id: int, field: str, delta: int = 1) -> None:
        allowed = {"messages_sent", "messages_failed", "groups_renamed", "renames_failed", "groups_fetched"}
        if field not in allowed:
            return
        self.ensure_account_records(account_id)
        self.execute(
            f"UPDATE account_stats SET {field} = {field} + ?, updated_at = ? WHERE account_id = ?",
            (int(delta), utc_now_iso(), account_id),
        )

    def set_stat(self, account_id: int, field: str, value: int) -> None:
        allowed = {"messages_sent", "messages_failed", "groups_renamed", "renames_failed", "groups_fetched"}
        if field not in allowed:
            return
        self.ensure_account_records(account_id)
        self.execute(
            f"UPDATE account_stats SET {field} = ?, updated_at = ? WHERE account_id = ?",
            (int(value), utc_now_iso(), account_id),
        )

    # ── Groups ───────────────────────────────────────────────────────────────

    def upsert_group(self, account_id: int, group: dict[str, Any], preserve_selection: bool = True) -> dict[str, Any]:
        now = utc_now_iso()
        thread_id = str(group["thread_id"]).strip()
        existing = self.fetch_one(
            "SELECT * FROM account_groups WHERE account_id = ? AND thread_id = ?",
            (account_id, thread_id),
        )
        participants_json = json.dumps(group.get("participants", []), ensure_ascii=False)
        if existing:
            is_selected = int(existing["is_selected"]) if preserve_selection else int(bool(group.get("is_selected", False)))
            source = existing["source"] if existing["source"] == "manual" and group.get("source") == "fetched" else group.get("source", existing["source"])
            self.execute(
                """
                UPDATE account_groups
                SET thread_pk = ?, title = ?, is_group = ?, participant_count = ?,
                    participants_json = ?, box = ?, is_admin = ?, is_muted = ?,
                    is_selected = ?, source = ?, last_activity_at = ?, updated_at = ?
                WHERE account_id = ? AND thread_id = ?
                """,
                (
                    str(group.get("thread_pk", existing["thread_pk"])),
                    str(group.get("title", existing["title"])),
                    1 if group.get("is_group", bool(existing["is_group"])) else 0,
                    int(group.get("participant_count", existing["participant_count"])),
                    participants_json,
                    str(group.get("box", existing["box"])),
                    1 if group.get("is_admin", bool(existing["is_admin"])) else 0,
                    1 if group.get("is_muted", bool(existing["is_muted"])) else 0,
                    is_selected,
                    source,
                    str(group.get("last_activity_at", existing["last_activity_at"])),
                    now,
                    account_id,
                    thread_id,
                ),
            )
        else:
            self.execute(
                """
                INSERT INTO account_groups (
                    account_id, thread_id, thread_pk, title, is_group,
                    participant_count, participants_json, box, is_admin, is_muted,
                    is_selected, source, last_activity_at, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    account_id,
                    thread_id,
                    str(group.get("thread_pk", "")),
                    str(group.get("title", "")),
                    1 if group.get("is_group", True) else 0,
                    int(group.get("participant_count", 0)),
                    participants_json,
                    str(group.get("box", "primary")),
                    1 if group.get("is_admin", False) else 0,
                    1 if group.get("is_muted", False) else 0,
                    1 if group.get("is_selected", False) else 0,
                    str(group.get("source", "fetched")),
                    str(group.get("last_activity_at", "")),
                    now,
                    now,
                ),
            )
        saved = self.get_group(account_id, thread_id)
        assert saved is not None
        return saved

    def get_group(self, account_id: int, thread_id: str) -> dict[str, Any] | None:
        row = self.fetch_one(
            "SELECT * FROM account_groups WHERE account_id = ? AND thread_id = ?",
            (account_id, str(thread_id).strip()),
        )
        return self._format_group_row(row) if row else None

    def list_groups(self, account_id: int, search: str = "", selected_only: bool = False) -> list[dict[str, Any]]:
        sql = "SELECT * FROM account_groups WHERE account_id = ?"
        params: list[Any] = [account_id]
        if selected_only:
            sql += " AND is_selected = 1"
        sql += " ORDER BY is_selected DESC, last_activity_at DESC, id ASC"
        rows = self.fetch_all(sql, tuple(params))
        groups = [self._format_group_row(r) for r in rows]
        query = (search or "").strip().lower()
        if query:
            groups = [
                g
                for g in groups
                if query in g["title"].lower()
                or query in g["thread_id"].lower()
                or any(query in str(p).lower() for p in g["participants"])
            ]
        return groups

    @staticmethod
    def _format_group_row(row: dict[str, Any]) -> dict[str, Any]:
        try:
            participants = json.loads(row.get("participants_json") or "[]")
            if not isinstance(participants, list):
                participants = []
        except json.JSONDecodeError:
            participants = []
        return {
            "id": int(row["id"]),
            "account_id": int(row["account_id"]),
            "thread_id": str(row["thread_id"]),
            "thread_pk": str(row["thread_pk"]),
            "title": row["title"],
            "is_group": bool(row["is_group"]),
            "participant_count": int(row["participant_count"]),
            "participants": participants,
            "box": row["box"],
            "is_admin": bool(row["is_admin"]),
            "is_muted": bool(row["is_muted"]),
            "is_selected": bool(row["is_selected"]),
            "source": row["source"],
            "last_activity_at": row["last_activity_at"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def set_group_selection(self, account_id: int, thread_ids: list[str], selected: bool) -> int:
        if not thread_ids:
            return 0
        now = utc_now_iso()
        val = 1 if selected else 0
        placeholders = ",".join("?" for _ in thread_ids)
        params = tuple([val, now, account_id] + [str(t).strip() for t in thread_ids])
        return self.execute(
            f"UPDATE account_groups SET is_selected = ?, updated_at = ? WHERE account_id = ? AND thread_id IN ({placeholders})",
            params,
        )

    def set_all_group_selection(self, account_id: int, selected: bool) -> int:
        now = utc_now_iso()
        return self.execute(
            "UPDATE account_groups SET is_selected = ?, updated_at = ? WHERE account_id = ?",
            (1 if selected else 0, now, account_id),
        )

    def delete_group(self, account_id: int, thread_id: str) -> bool:
        count = self.execute(
            "DELETE FROM account_groups WHERE account_id = ? AND thread_id = ?",
            (account_id, str(thread_id).strip()),
        )
        return count > 0

    def update_group_title(self, account_id: int, thread_id: str, new_title: str) -> None:
        self.execute(
            "UPDATE account_groups SET title = ?, updated_at = ? WHERE account_id = ? AND thread_id = ?",
            (new_title, utc_now_iso(), account_id, str(thread_id).strip()),
        )

    # ── Tasks ────────────────────────────────────────────────────────────────

    def create_task(
        self,
        account_id: int,
        task_type: str,
        payload: dict[str, Any],
        total_items: int,
        total_cycles: int = 1,
    ) -> int:
        now = utc_now_iso()
        return self.execute_insert(
            """
            INSERT INTO tasks (
                account_id, task_type, status, payload_json,
                total_items, completed_items, success_count, failure_count,
                current_cycle, total_cycles,
                last_error, started_at, finished_at, created_at, updated_at
            ) VALUES (?, ?, 'running', ?, ?, 0, 0, 0, 0, ?, '', ?, '', ?, ?)
            """,
            (
                account_id,
                task_type,
                json.dumps(payload, ensure_ascii=False),
                int(total_items),
                int(total_cycles),
                now,
                now,
                now,
            ),
        )

    def get_task(self, task_id: int) -> dict[str, Any] | None:
        row = self.fetch_one(
            """
            SELECT t.*, a.label AS account_label, a.username AS account_username
            FROM tasks t
            LEFT JOIN accounts a ON a.id = t.account_id
            WHERE t.id = ?
            """,
            (task_id,),
        )
        return self._format_task_row(row) if row else None

    def list_tasks(self, account_id: int | None = None, limit: int = 50) -> list[dict[str, Any]]:
        if account_id is not None:
            rows = self.fetch_all(
                """
                SELECT t.*, a.label AS account_label, a.username AS account_username
                FROM tasks t
                JOIN accounts a ON a.id = t.account_id
                WHERE t.account_id = ?
                ORDER BY t.id DESC
                LIMIT ?
                """,
                (account_id, int(limit)),
            )
        else:
            rows = self.fetch_all(
                """
                SELECT t.*, a.label AS account_label, a.username AS account_username
                FROM tasks t
                JOIN accounts a ON a.id = t.account_id
                ORDER BY t.id DESC
                LIMIT ?
                """,
                (int(limit),),
            )
        return [self._format_task_row(r) for r in rows]

    def update_task(self, task_id: int, **fields: Any) -> None:
        allowed = {
            "status",
            "completed_items",
            "success_count",
            "failure_count",
            "current_cycle",
            "total_cycles",
            "cooldown_until",
            "next_run_at",
            "stop_reason",
            "last_error",
            "finished_at",
        }
        updates = {k: v for k, v in fields.items() if k in allowed}
        if not updates:
            return
        updates["updated_at"] = utc_now_iso()
        set_clause = ", ".join(f"{k} = ?" for k in updates.keys())
        params = tuple(updates.values()) + (task_id,)
        self.execute(f"UPDATE tasks SET {set_clause} WHERE id = ?", params)

    @staticmethod
    def _format_task_row(row: dict[str, Any]) -> dict[str, Any]:
        try:
            payload = json.loads(row.get("payload_json") or "{}")
            if not isinstance(payload, dict):
                payload = {}
        except json.JSONDecodeError:
            payload = {}
        cd_until = str(row.get("cooldown_until") or "")
        return {
            "id": int(row["id"]),
            "account_id": int(row["account_id"]),
            "account_label": row.get("account_label") or "",
            "account_username": row.get("account_username") or "",
            "task_type": row["task_type"],
            "status": row["status"],
            "payload": payload,
            "total_items": int(row["total_items"]),
            "completed_items": int(row["completed_items"]),
            "success_count": int(row["success_count"]),
            "failure_count": int(row["failure_count"]),
            "current_cycle": int(row.get("current_cycle") or 0),
            "total_cycles": int(row.get("total_cycles") or 0),
            "cooldown_until": cd_until,
            "cooldown_remaining_sec": Database._calc_remaining_sec(cd_until),
            "next_run_at": str(row.get("next_run_at") or ""),
            "stop_reason": str(row.get("stop_reason") or ""),
            "last_error": row["last_error"],
            "started_at": row["started_at"],
            "finished_at": row["finished_at"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    # ── Logs & Rename History ────────────────────────────────────────────────

    def add_log(
        self,
        category: str,
        level: str,
        action: str,
        message: str,
        account_id: int | None = None,
        task_id: int | None = None,
        thread_id: str = "",
        thread_title: str = "",
        status: str = "info",
        meta: dict[str, Any] | None = None,
    ) -> int:
        safe_message = redact_secrets(message)
        safe_meta = json.dumps(meta or {}, ensure_ascii=False)
        safe_meta = redact_secrets(safe_meta)
        return self.execute_insert(
            """
            INSERT INTO operation_logs (
                account_id, task_id, category, level, action,
                thread_id, thread_title, status, message, meta_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                account_id,
                task_id,
                category,
                level,
                action,
                str(thread_id or ""),
                str(thread_title or ""),
                status,
                safe_message,
                safe_meta,
                utc_now_iso(),
            ),
        )

    def list_logs(
        self,
        account_id: int | None = None,
        level: str = "",
        category: str = "",
        search: str = "",
        limit: int = 100,
        after_id: int | None = None,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if account_id is not None:
            clauses.append("l.account_id = ?")
            params.append(account_id)
        if level:
            clauses.append("LOWER(l.level) = ?")
            params.append(level.lower())
        if category:
            clauses.append("LOWER(l.category) = ?")
            params.append(category.lower())
        if after_id is not None:
            clauses.append("l.id > ?")
            params.append(int(after_id))
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        order = "ASC" if after_id is not None else "DESC"
        params.append(int(limit))
        rows = self.fetch_all(
            f"""
            SELECT l.*, a.label AS account_label, a.username AS account_username
            FROM operation_logs l
            LEFT JOIN accounts a ON a.id = l.account_id
            {where}
            ORDER BY l.id {order}
            LIMIT ?
            """,
            tuple(params),
        )
        out: list[dict[str, Any]] = []
        q = (search or "").strip().lower()
        for r in rows:
            try:
                meta = json.loads(r.get("meta_json") or "{}")
            except json.JSONDecodeError:
                meta = {}
            item = {
                "id": int(r["id"]),
                "account_id": r["account_id"],
                "account_label": r.get("account_label") or "",
                "account_username": r.get("account_username") or "",
                "task_id": r["task_id"],
                "category": r["category"],
                "level": r["level"],
                "action": r["action"],
                "thread_id": r["thread_id"],
                "thread_title": r["thread_title"],
                "status": r["status"],
                "message": r["message"],
                "meta": meta,
                "created_at": r["created_at"],
            }
            if q:
                haystack = " ".join([
                    item["account_label"],
                    item["account_username"],
                    item["category"],
                    item["level"],
                    item["action"],
                    item["thread_id"],
                    item["thread_title"],
                    item["status"],
                    item["message"],
                ]).lower()
                if q not in haystack:
                    continue
            out.append(item)
        return out

    def add_rename_history(
        self,
        account_id: int,
        thread_id: str,
        old_title: str,
        new_title: str,
        status: str,
        error_message: str = "",
    ) -> int:
        return self.execute_insert(
            """
            INSERT INTO rename_history (
                account_id, thread_id, old_title, new_title, status, error_message, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (account_id, str(thread_id), old_title, new_title, status, redact_secrets(error_message), utc_now_iso()),
        )

    def list_rename_history(self, account_id: int | None = None, limit: int = 50) -> list[dict[str, Any]]:
        if account_id is not None:
            rows = self.fetch_all(
                """
                SELECT r.*, a.label AS account_label, a.username AS account_username
                FROM rename_history r
                JOIN accounts a ON a.id = r.account_id
                WHERE r.account_id = ?
                ORDER BY r.id DESC
                LIMIT ?
                """,
                (account_id, int(limit)),
            )
        else:
            rows = self.fetch_all(
                """
                SELECT r.*, a.label AS account_label, a.username AS account_username
                FROM rename_history r
                JOIN accounts a ON a.id = r.account_id
                ORDER BY r.id DESC
                LIMIT ?
                """,
                (int(limit),),
            )
        return [dict(r) for r in rows]

    # ── Dashboard Summary ────────────────────────────────────────────────────

    def get_dashboard_summary(self) -> dict[str, Any]:
        accounts = self.list_accounts()
        total_accounts = len(accounts)
        connected_accounts = sum(1 for a in accounts if a["status"] == "connected")
        disconnected_accounts = total_accounts - connected_accounts
        total_loaded_groups = sum(a["groups_count"] for a in accounts)
        total_messages_sent = sum(a["stats"]["messages_sent"] for a in accounts)
        total_messages_failed = sum(a["stats"]["messages_failed"] for a in accounts)
        total_groups_renamed = sum(a["stats"]["groups_renamed"] for a in accounts)

        active_rows = self.fetch_all(
            "SELECT task_type, status, COUNT(*) AS cnt FROM tasks WHERE status IN ('running', 'cooldown', 'paused') GROUP BY task_type, status"
        )
        counts_by_type: dict[str, int] = {}
        cooldown_tasks = 0
        paused_tasks = 0
        running_tasks = 0
        for r in active_rows:
            tt = str(r["task_type"])
            st = str(r["status"])
            cnt = int(r["cnt"])
            counts_by_type[tt] = counts_by_type.get(tt, 0) + cnt
            if st == "cooldown":
                cooldown_tasks += cnt
            elif st == "paused":
                paused_tasks += cnt
            else:
                running_tasks += cnt

        failed_row = self.fetch_one("SELECT COUNT(*) AS cnt FROM tasks WHERE status IN ('failed', 'stopped_error')")
        failed_tasks = int(failed_row["cnt"]) if failed_row else 0

        active_messaging_tasks = counts_by_type.get("message", 0) + counts_by_type.get("single_message", 0)
        active_fast_tasks = counts_by_type.get("fast_message", 0)
        active_rename_tasks = counts_by_type.get("rename", 0)
        active_tasks = sum(counts_by_type.values())
        fast_enabled_accounts = sum(1 for a in accounts if a["settings"].get("fast_messaging_enabled"))

        return {
            "total_accounts": total_accounts,
            "connected_accounts": connected_accounts,
            "active_accounts": connected_accounts,
            "disconnected_accounts": disconnected_accounts,
            "total_loaded_groups": total_loaded_groups,
            "messages_sent": total_messages_sent,
            "messages_failed": total_messages_failed,
            "groups_renamed": total_groups_renamed,
            "active_tasks": active_tasks,
            "running_tasks": running_tasks,
            "cooldown_tasks": cooldown_tasks,
            "paused_tasks": paused_tasks,
            "failed_tasks": failed_tasks,
            "active_messaging_tasks": active_messaging_tasks + active_fast_tasks,
            "active_fast_tasks": active_fast_tasks,
            "active_rename_tasks": active_rename_tasks,
            "fast_messaging_enabled_count": fast_enabled_accounts,
            "fast_messaging_status": "ACTIVE" if active_fast_tasks > 0 else ("READY" if fast_enabled_accounts > 0 else "IDLE"),
            "accounts": accounts,
            "recent_activity": self.list_logs(limit=30),
            "recent_errors": self.list_logs(level="error", limit=20),
        }
