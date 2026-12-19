"""Safe, resilient per-account background task lifecycle manager for SINISTER FAST PANEL.

Fixes:
- Single GC & Multi GC now apply `delay_sec` consistently between EVERY message,
  and trigger `cooldown_sec` ONLY after `cooldown_after_ops` successful sends
  (instead of wrongly sleeping `cooldown_sec` on every Single GC message or
  silently freezing without status/countdown after the 5th message).
- Dead worker handles are automatically pruned before duplicate checks so
  consecutive tasks (6, 7, 8, 10+) never stall with false "already running" errors.
- Explicit lifecycle states: running, cooldown, paused, completed, failed, stopped.
- Accurate `cooldown_until`, `next_run_at`, and `stop_reason` persisted to DB.
- Emits live logs for task_started, cooldown_started, cooldown_completed,
  task_paused, task_resumed, task_completed, task_failed, task_stopped.
- Completely isolated per-account settings and workers; never touches another account.
"""

from __future__ import annotations

import logging
import random
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from config import Config
from database import Database, utc_now_iso
from services.instagram_service import InstagramService, InstagramServiceError
from services.security import validate_thread_id

logger = logging.getLogger("sinister_fast_panel.tasks")


def _future_iso(seconds: float) -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=max(0.0, seconds))).isoformat(timespec="seconds")


@dataclass
class _TaskHandle:
    task_id: int
    account_id: int
    task_type: str
    stop_event: threading.Event = field(default_factory=threading.Event)
    pause_event: threading.Event = field(default_factory=threading.Event)
    thread: threading.Thread | None = None
    state: str = "running"

    def __post_init__(self) -> None:
        self.pause_event.set()


class TaskManagerError(Exception):
    def __init__(self, message: str, http_status: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.http_status = http_status


def _split_lines(raw_text: str) -> list[str]:
    return [line.strip() for line in (raw_text or "").splitlines() if line.strip()]


def _format_message_line(line: str, prefix: str = "", target_name: str = "") -> str:
    msg = line
    if target_name:
        msg = msg.replace("{target}", target_name).replace("{name}", target_name)
    if prefix:
        msg = f"{prefix.strip()} {msg}".strip()
    return msg


class TaskManager:
    """Thread-safe manager for isolated per-account messaging, fast messaging, and rename tasks."""

    def __init__(self, db: Database, ig_service: InstagramService, config: Config) -> None:
        self.db = db
        self.ig = ig_service
        self.config = config
        self._lock = threading.RLock()
        self._handles: dict[int, _TaskHandle] = {}

    def _safe_update_task(self, task_id: int, **fields: Any) -> None:
        try:
            self.db.update_task(task_id, **fields)
        except Exception as exc:
            logger.error("Failed to update task #%s state (%s): %s", task_id, fields, type(exc).__name__)

    def _safe_log(self, **kwargs: Any) -> None:
        try:
            self.db.add_log(**kwargs)
        except Exception as exc:
            logger.error("Failed to persist task log (%s): %s", kwargs.get("action"), type(exc).__name__)

    def _prune_dead_handles(self) -> None:
        with self._lock:
            dead_ids = [
                tid
                for tid, h in self._handles.items()
                if h.thread is None or not h.thread.is_alive()
            ]
            for tid in dead_ids:
                self._handles.pop(tid, None)

    def _sleep_interruptible(self, handle: _TaskHandle, seconds: float) -> bool:
        end = time.monotonic() + max(0.0, seconds)
        while not handle.stop_event.is_set():
            remaining = end - time.monotonic()
            if remaining <= 0:
                return True
            if not handle.pause_event.is_set():
                handle.stop_event.wait(timeout=0.2)
                continue
            handle.stop_event.wait(timeout=min(remaining, 0.2))
        return False

    def _wait_if_paused(self, handle: _TaskHandle) -> bool:
        while not handle.pause_event.is_set():
            if handle.stop_event.is_set():
                return False
            handle.stop_event.wait(timeout=0.2)
        return not handle.stop_event.is_set()

    def _check_duplicate(self, account_id: int, task_type: str) -> None:
        self._prune_dead_handles()
        msg_types = {"single_message", "message", "fast_message"}
        for h in self._handles.values():
            if h.account_id != account_id or not h.thread or not h.thread.is_alive():
                continue
            if h.task_type == task_type:
                raise TaskManagerError(
                    f"A '{task_type}' task (#{h.task_id}) is already running for this account. Stop it before starting a new one.",
                    http_status=409,
                )
            if task_type in msg_types and h.task_type in msg_types:
                raise TaskManagerError(
                    f"Account safety guard: cannot run '{task_type}' while '{h.task_type}' (#{h.task_id}) is already active on this account.",
                    http_status=409,
                )

    def _validate_thread_ids(self, account_id: int, thread_ids: list[str]) -> list[str]:
        clean_ids = list(dict.fromkeys(str(t).strip() for t in thread_ids if str(t).strip()))
        if not clean_ids:
            raise TaskManagerError("Select at least one group thread.", 400)
        validated: list[str] = []
        for raw_tid in clean_ids:
            group = self.db.get_group(account_id, raw_tid)
            group_label = group["title"] if group else raw_tid
            try:
                validated.append(validate_thread_id(raw_tid))
            except ValueError as exc:
                self._safe_log(
                    category="groups",
                    level="error",
                    action="invalid_thread_id",
                    message=f"Cannot start task — invalid Thread ID for group '{group_label}': {exc}",
                    account_id=account_id,
                    thread_id=raw_tid,
                    thread_title=group_label,
                    status="validation_error",
                )
                raise TaskManagerError(
                    f"Cannot start task — invalid Thread ID for group '{group_label}': {exc}",
                    http_status=400,
                ) from exc
        return list(dict.fromkeys(validated))

    def _normalize_cycles(self, raw_cycles: int | None, default: int = 1) -> int:
        if raw_cycles is None:
            return max(0, min(self.config.MAX_TASK_CYCLES, default))
        val = int(raw_cycles)
        if val <= 0:
            return 0  # Continuous scheduled loop until manually stopped or safety halt
        return min(self.config.MAX_TASK_CYCLES, val)

    def _prepare_message_task(
        self,
        account_id: int,
        task_type: str,
        thread_ids: list[str],
        message_text: str,
        confirmed: bool,
        delay_override: int | None,
        cooldown_override: int | None,
        cooldown_after_override: int | None,
        cycles: int | None,
        prefix: str = "",
        target_name: str = "",
        rotation_mode: str = "sequential",
        require_fast_enabled: bool = False,
        min_delay: int | None = None,
    ) -> dict[str, Any]:
        if not confirmed:
            raise TaskManagerError("Manual confirmation is required before starting this task.", 400)
        account = self.db.get_account(account_id)
        if not account:
            raise TaskManagerError("Account not found.", 404)
        settings = self.db.get_settings(account_id)
        if not settings["tasks_enabled"]:
            raise TaskManagerError("Tasks are disabled in this account's settings.", 403)
        if require_fast_enabled and not settings.get("fast_messaging_enabled", False):
            raise TaskManagerError("Fast Messaging is disabled for this account. Enable it first.", 403)
        if account["status"] != "connected":
            raise TaskManagerError(
                f"Account must be connected to start a task (current status: {account['status']}).",
                400,
            )

        clean_ids = self._validate_thread_ids(account_id, thread_ids)
        max_ops = min(int(settings["max_ops_per_task"]), self.config.MAX_TASK_OPERATIONS)
        if len(clean_ids) > max_ops:
            raise TaskManagerError(
                f"This task exceeds the account's safety cap of {max_ops} groups per run (max {self.config.MAX_TASK_OPERATIONS}).",
                400,
            )

        lines = _split_lines(message_text)
        if not lines:
            raise TaskManagerError("Message text cannot be empty.", 400)
        for line in lines:
            formatted = _format_message_line(line, prefix=prefix, target_name=target_name)
            if len(formatted) > self.config.MAX_MESSAGE_LENGTH:
                raise TaskManagerError(
                    f"Formatted message must be {self.config.MAX_MESSAGE_LENGTH} characters or fewer.", 400
                )

        # Pick strictly mode-isolated settings (zero overlap between normal, fast, single, multi)
        if task_type == "fast_message":
            default_delay = settings.get("fast_message_delay_sec", self.config.DEFAULT_FAST_DELAY)
            default_cooldown = settings.get("fast_message_cooldown_sec", self.config.DEFAULT_PAUSE_DURATION)
            default_after = settings.get("fast_cooldown_after_msgs", settings["pause_after_ops"])
        elif task_type == "single_message":
            default_delay = settings.get("single_gc_delay_sec", settings["message_delay_sec"])
            default_cooldown = settings.get("single_gc_cooldown_sec", settings["pause_duration_sec"])
            default_after = settings.get("single_gc_cooldown_after", settings["pause_after_ops"])
        else:
            default_delay = settings.get("multi_gc_delay_sec", settings["message_delay_sec"])
            default_cooldown = settings.get("multi_gc_cooldown_sec", settings["pause_duration_sec"])
            default_after = settings.get("multi_gc_cooldown_after", settings["pause_after_ops"])

        floor_delay = min_delay if min_delay is not None else self.config.MIN_MESSAGE_DELAY
        raw_delay = delay_override if delay_override is not None else default_delay
        delay_sec = max(floor_delay, min(self.config.MAX_MESSAGE_DELAY, int(raw_delay)))

        raw_cooldown = cooldown_override if cooldown_override is not None else default_cooldown
        cooldown_sec = max(self.config.MIN_PAUSE_DURATION, min(self.config.MAX_PAUSE_DURATION, int(raw_cooldown)))

        raw_after = cooldown_after_override if cooldown_after_override is not None else default_after
        cooldown_after = max(self.config.MIN_PAUSE_AFTER, min(self.config.MAX_PAUSE_AFTER, int(raw_after)))

        total_cycles = self._normalize_cycles(cycles, default=1)
        rot_mode = "random" if str(rotation_mode).lower() == "random" else "sequential"

        total_items = len(clean_ids) * total_cycles if total_cycles > 0 else 0
        category = "fast_messaging" if task_type == "fast_message" else "messages"

        payload = {
            "mode": task_type,
            "thread_ids": clean_ids,
            "message_lines": len(lines),
            "message_preview": lines[0][:120],
            "prefix": prefix,
            "target_name": target_name,
            "rotation_mode": rot_mode,
            "delay_sec": delay_sec,
            "cooldown_sec": cooldown_sec,
            "cooldown_after_ops": cooldown_after,
            "cycles": total_cycles,
        }

        with self._lock:
            self._check_duplicate(account_id, task_type)
            task_id = self.db.create_task(
                account_id,
                task_type,
                payload,
                total_items=total_items,
                total_cycles=total_cycles,
            )
            handle = _TaskHandle(task_id=task_id, account_id=account_id, task_type=task_type)
            seq_idx = {"i": 0}

            def pick_msg() -> str:
                if rot_mode == "random":
                    line = random.choice(lines)
                else:
                    line = lines[seq_idx["i"] % len(lines)]
                    seq_idx["i"] += 1
                return _format_message_line(line, prefix=prefix, target_name=target_name)

            thread = threading.Thread(
                target=self._execute_scheduled_loop,
                kwargs={
                    "handle": handle,
                    "thread_ids": clean_ids,
                    "op_fn": lambda tid: self.ig.send_message(
                        handle.account_id,
                        tid,
                        pick_msg(),
                        task_id=handle.task_id,
                        category=category,
                    ),
                    "delay_sec": delay_sec,
                    "cooldown_sec": cooldown_sec,
                    "cooldown_after": cooldown_after,
                    "total_cycles": total_cycles,
                    "log_category": category,
                },
                daemon=True,
                name=f"sfp-{task_type}-{account_id}-{task_id}",
            )
            handle.thread = thread
            self._handles[task_id] = handle
            thread.start()

        cycle_desc = "continuous until stopped" if total_cycles == 0 else f"{total_cycles} cycle(s)"
        label = {"fast_message": "Fast Messaging", "single_message": "Single GC", "message": "Multi GC"}.get(task_type, task_type)
        self._safe_log(
            category=category,
            level="info",
            action="fast_task_started" if task_type == "fast_message" else "task_started",
            message=f"Started {label} task #{task_id}: {len(clean_ids)} group(s), {cycle_desc}, delay {delay_sec}s, cooldown {cooldown_sec}s after every {cooldown_after} send(s).",
            account_id=account_id,
            task_id=task_id,
            status="running",
        )
        task = self.db.get_task(task_id)
        assert task is not None
        return task

    def start_message_task(
        self,
        account_id: int,
        thread_ids: list[str],
        message_text: str,
        confirmed: bool = False,
        delay_override: int | None = None,
        cooldown_override: int | None = None,
        cooldown_after_override: int | None = None,
        cycles: int | None = 1,
        prefix: str = "",
        target_name: str = "",
        rotation_mode: str = "sequential",
        single_mode: bool = False,
    ) -> dict[str, Any]:
        return self._prepare_message_task(
            account_id=account_id,
            task_type="single_message" if single_mode else "message",
            thread_ids=thread_ids,
            message_text=message_text,
            confirmed=confirmed,
            delay_override=delay_override,
            cooldown_override=cooldown_override,
            cooldown_after_override=cooldown_after_override,
            cycles=cycles,
            prefix=prefix,
            target_name=target_name,
            rotation_mode=rotation_mode,
            require_fast_enabled=False,
            min_delay=self.config.MIN_MESSAGE_DELAY,
        )

    def start_fast_message_task(
        self,
        account_id: int,
        thread_ids: list[str],
        message_text: str,
        confirmed: bool = False,
        delay_override: int | None = None,
        cooldown_override: int | None = None,
        cooldown_after_override: int | None = None,
        cycles: int | None = 1,
        prefix: str = "",
        target_name: str = "",
        rotation_mode: str = "sequential",
    ) -> dict[str, Any]:
        return self._prepare_message_task(
            account_id=account_id,
            task_type="fast_message",
            thread_ids=thread_ids,
            message_text=message_text,
            confirmed=confirmed,
            delay_override=delay_override,
            cooldown_override=cooldown_override,
            cooldown_after_override=cooldown_after_override,
            cycles=cycles,
            prefix=prefix,
            target_name=target_name,
            rotation_mode=rotation_mode,
            require_fast_enabled=True,
            min_delay=self.config.MIN_FAST_DELAY,
        )

    def start_rename_task(
        self,
        account_id: int,
        thread_ids: list[str],
        new_title: str,
        confirmed: bool = False,
        delay_override: int | None = None,
        cooldown_override: int | None = None,
        cooldown_after_override: int | None = None,
        cycles: int | None = 1,
    ) -> dict[str, Any]:
        if not confirmed:
            raise TaskManagerError("Manual confirmation is required before starting a rename task.", 400)
        account = self.db.get_account(account_id)
        if not account:
            raise TaskManagerError("Account not found.", 404)
        settings = self.db.get_settings(account_id)
        if not settings["tasks_enabled"]:
            raise TaskManagerError("Tasks are disabled in this account's settings.", 403)
        if not settings.get("rename_enabled", True):
            raise TaskManagerError("Group Name Changer is disabled in this account's settings.", 403)
        if account["status"] != "connected":
            raise TaskManagerError(
                f"Account must be connected to start a rename task (current status: {account['status']}).",
                400,
            )

        clean_ids = self._validate_thread_ids(account_id, thread_ids)
        max_ops = min(int(settings["max_ops_per_task"]), self.config.MAX_TASK_OPERATIONS)
        if len(clean_ids) > max_ops:
            raise TaskManagerError(f"This task exceeds the account's safety cap of {max_ops} groups per run.", 400)

        titles = _split_lines(new_title)
        if not titles:
            raise TaskManagerError("New group name is required.", 400)
        for t in titles:
            if len(t) > self.config.MAX_GROUP_TITLE_LENGTH:
                raise TaskManagerError(f"Group name must be {self.config.MAX_GROUP_TITLE_LENGTH} characters or fewer.", 400)

        delay_sec = max(
            self.config.MIN_RENAME_DELAY,
            min(
                self.config.MAX_RENAME_DELAY,
                int(delay_override if delay_override is not None else settings["rename_delay_sec"]),
            ),
        )
        cooldown_sec = max(
            self.config.MIN_PAUSE_DURATION,
            min(
                self.config.MAX_PAUSE_DURATION,
                int(cooldown_override if cooldown_override is not None else settings.get("rename_cooldown_sec", settings["pause_duration_sec"])),
            ),
        )
        cooldown_after = max(
            self.config.MIN_PAUSE_AFTER,
            min(
                self.config.MAX_PAUSE_AFTER,
                int(cooldown_after_override if cooldown_after_override is not None else settings.get("rename_cooldown_after", settings["pause_after_ops"])),
            ),
        )
        total_cycles = self._normalize_cycles(cycles, default=1)
        total_items = len(clean_ids) * total_cycles if total_cycles > 0 else 0

        payload = {
            "mode": "rename",
            "thread_ids": clean_ids,
            "new_title": titles[0],
            "title_variants": len(titles),
            "delay_sec": delay_sec,
            "cooldown_sec": cooldown_sec,
            "cooldown_after_ops": cooldown_after,
            "cycles": total_cycles,
        }

        with self._lock:
            self._check_duplicate(account_id, "rename")
            task_id = self.db.create_task(
                account_id,
                "rename",
                payload,
                total_items=total_items,
                total_cycles=total_cycles,
            )
            handle = _TaskHandle(task_id=task_id, account_id=account_id, task_type="rename")
            t_idx = {"i": 0}

            def pick_title() -> str:
                title = titles[t_idx["i"] % len(titles)]
                t_idx["i"] += 1
                return title

            thread = threading.Thread(
                target=self._execute_scheduled_loop,
                kwargs={
                    "handle": handle,
                    "thread_ids": clean_ids,
                    "op_fn": lambda tid: self.ig.rename_group(
                        handle.account_id,
                        tid,
                        pick_title(),
                        task_id=handle.task_id,
                    ),
                    "delay_sec": delay_sec,
                    "cooldown_sec": cooldown_sec,
                    "cooldown_after": cooldown_after,
                    "total_cycles": total_cycles,
                    "log_category": "rename",
                },
                daemon=True,
                name=f"sfp-rename-{account_id}-{task_id}",
            )
            handle.thread = thread
            self._handles[task_id] = handle
            thread.start()

        self._safe_log(
            category="rename",
            level="info",
            action="task_started",
            message=f"Started rename task #{task_id} for {len(clean_ids)} group(s) → '{titles[0]}' (delay {delay_sec}s, cooldown {cooldown_sec}s after {cooldown_after}).",
            account_id=account_id,
            task_id=task_id,
            status="running",
        )
        task = self.db.get_task(task_id)
        assert task is not None
        return task

    def _execute_scheduled_loop(
        self,
        handle: _TaskHandle,
        thread_ids: list[str],
        op_fn: Callable[[str], Any],
        delay_sec: int,
        cooldown_sec: int,
        cooldown_after: int,
        total_cycles: int,
        log_category: str = "tasks",
    ) -> None:
        completed = 0
        success = 0
        failed = 0
        cycle = 0
        final_status = "completed"
        stop_reason = "All scheduled cycles completed."
        last_error = ""

        try:
            while True:
                if handle.stop_event.is_set():
                    final_status = "stopped"
                    stop_reason = "Stopped manually by user."
                    break
                if total_cycles > 0 and cycle >= total_cycles:
                    break
                cycle += 1
                self._safe_update_task(handle.task_id, current_cycle=cycle)

                stop_all = False
                for idx, tid in enumerate(thread_ids):
                    if not self._wait_if_paused(handle):
                        final_status = "stopped"
                        stop_reason = "Stopped manually by user."
                        stop_all = True
                        break

                    try:
                        op_fn(tid)
                        success += 1
                    except InstagramServiceError as exc:
                        failed += 1
                        last_error = exc.message
                        if exc.should_stop_task:
                            final_status = "failed"
                            stop_reason = f"{exc.error_type}: {exc.message}"
                            completed += 1
                            self._safe_update_task(
                                handle.task_id,
                                completed_items=completed,
                                success_count=success,
                                failure_count=failed,
                                current_cycle=cycle,
                                last_error=last_error,
                                stop_reason=stop_reason,
                            )
                            self._safe_log(
                                category=log_category,
                                level="error",
                                action="task_failed",
                                message=f"Task #{handle.task_id} halted ({exc.error_type}): {exc.message}",
                                account_id=handle.account_id,
                                task_id=handle.task_id,
                                thread_id=tid,
                                status="failed",
                            )
                            # On security restriction / challenge / checkpoint / disabled / expired,
                            # signal all other tasks on THIS account to stop (never affecting other accounts).
                            if exc.error_type in {"challenge_required", "checkpoint_required", "account_disabled", "action_restricted", "session_expired", "rate_limited"}:
                                self._signal_stop_other_tasks(handle.account_id, exclude_task_id=handle.task_id)
                            stop_all = True
                            break
                        else:
                            self._safe_log(
                                category=log_category,
                                level="warning",
                                action="item_failed_continuing",
                                message=f"Task #{handle.task_id} skipped thread {tid} after recoverable error: {exc.message}",
                                account_id=handle.account_id,
                                task_id=handle.task_id,
                                thread_id=tid,
                                status=exc.error_type,
                            )
                    except Exception as exc:
                        failed += 1
                        last_error = f"Unexpected backend error ({type(exc).__name__}): {exc}"
                        final_status = "failed"
                        stop_reason = last_error
                        completed += 1
                        self._safe_update_task(
                            handle.task_id,
                            completed_items=completed,
                            success_count=success,
                            failure_count=failed,
                            current_cycle=cycle,
                            last_error=last_error,
                            stop_reason=stop_reason,
                        )
                        self._safe_log(
                            category=log_category,
                            level="error",
                            action="task_exception",
                            message=f"Task #{handle.task_id} failed: {last_error}",
                            account_id=handle.account_id,
                            task_id=handle.task_id,
                            thread_id=tid,
                            status="failed",
                        )
                        stop_all = True
                        break

                    completed += 1
                    more_in_cycle = idx + 1 < len(thread_ids)
                    more_cycles = total_cycles == 0 or cycle < total_cycles
                    has_next = more_in_cycle or more_cycles

                    self._safe_update_task(
                        handle.task_id,
                        completed_items=completed,
                        success_count=success,
                        failure_count=failed,
                        current_cycle=cycle,
                        last_error=last_error,
                    )

                    if not has_next:
                        continue

                    # FIXED: Trigger cooldown ONLY after every `cooldown_after` successful operations,
                    # whether inside a multi-group cycle OR across Single GC cycles!
                    if success > 0 and success % cooldown_after == 0:
                        cd_until = _future_iso(cooldown_sec)
                        handle.state = "cooldown"
                        self._safe_update_task(
                            handle.task_id,
                            status="cooldown",
                            cooldown_until=cd_until,
                            next_run_at=cd_until,
                        )
                        self._safe_log(
                            category=log_category,
                            level="warning",
                            action="cooldown_started",
                            message=f"Task #{handle.task_id} entered {cooldown_sec}s cooldown after {success} sent message(s) (resumes at {cd_until[11:19]} UTC).",
                            account_id=handle.account_id,
                            task_id=handle.task_id,
                            status="cooldown",
                            meta={"cooldown_sec": cooldown_sec, "cooldown_until": cd_until, "after_success": success},
                        )
                        if not self._sleep_interruptible(handle, cooldown_sec):
                            final_status = "stopped"
                            stop_reason = "Stopped manually during cooldown."
                            stop_all = True
                            break
                        handle.state = "running"
                        self._safe_update_task(
                            handle.task_id,
                            status="running",
                            cooldown_until="",
                            next_run_at="",
                        )
                        self._safe_log(
                            category=log_category,
                            level="info",
                            action="cooldown_completed",
                            message=f"Task #{handle.task_id} cooldown completed — resuming schedule.",
                            account_id=handle.account_id,
                            task_id=handle.task_id,
                            status="running",
                        )
                    else:
                        next_at = _future_iso(delay_sec)
                        self._safe_update_task(handle.task_id, next_run_at=next_at, cooldown_until="")
                        if not self._sleep_interruptible(handle, delay_sec):
                            final_status = "stopped"
                            stop_reason = "Stopped manually by user."
                            stop_all = True
                            break

                if stop_all:
                    break
        except Exception as outer_exc:
            final_status = "failed"
            last_error = f"Worker crashed ({type(outer_exc).__name__}): {outer_exc}"
            stop_reason = last_error
            logger.exception("Unhandled exception in task worker #%s", handle.task_id)
        finally:
            handle.state = final_status
            now = utc_now_iso()
            self._safe_update_task(
                handle.task_id,
                status=final_status,
                completed_items=completed,
                success_count=success,
                failure_count=failed,
                current_cycle=cycle,
                cooldown_until="",
                next_run_at="",
                stop_reason=stop_reason,
                last_error=last_error,
                finished_at=now,
            )
            with self._lock:
                self._handles.pop(handle.task_id, None)
            self._safe_log(
                category=log_category,
                level="success" if final_status == "completed" else ("error" if final_status == "failed" else "warning"),
                action="task_completed" if final_status == "completed" else ("task_failed" if final_status == "failed" else "task_stopped"),
                message=f"Task #{handle.task_id} {final_status} ({success} ok, {failed} failed, {cycle} cycle(s)) — {stop_reason}",
                account_id=handle.account_id,
                task_id=handle.task_id,
                status=final_status,
                meta={"stop_reason": stop_reason},
            )

    def stop_task(self, task_id: int, account_id: int | None = None) -> dict[str, Any]:
        task = self.db.get_task(task_id)
        if not task:
            raise TaskManagerError("Task not found.", 404)
        if account_id is not None and int(task["account_id"]) != int(account_id):
            raise TaskManagerError("Task does not belong to the specified account.", 403)

        with self._lock:
            handle = self._handles.get(task_id)
        if handle:
            handle.stop_event.set()
            handle.pause_event.set()
            if handle.thread and handle.thread.is_alive():
                handle.thread.join(timeout=2.5)

        current = self.db.get_task(task_id) or task
        # Do NOT overwrite already completed/failed tasks!
        if current["status"] in {"running", "cooldown", "paused", "pending"}:
            self._safe_update_task(
                task_id,
                status="stopped",
                cooldown_until="",
                next_run_at="",
                stop_reason="Stopped manually by user.",
                finished_at=utc_now_iso(),
            )
        updated = self.db.get_task(task_id)
        assert updated is not None
        return updated

    def pause_task(self, task_id: int, account_id: int | None = None) -> dict[str, Any]:
        task = self.db.get_task(task_id)
        if not task:
            raise TaskManagerError("Task not found.", 404)
        if account_id is not None and int(task["account_id"]) != int(account_id):
            raise TaskManagerError("Task does not belong to the specified account.", 403)

        with self._lock:
            handle = self._handles.get(task_id)
        if not handle or not handle.thread or not handle.thread.is_alive():
            raise TaskManagerError("Task is not currently running.", 400)

        handle.pause_event.clear()
        handle.state = "paused"
        self._safe_update_task(task_id, status="paused")
        self._safe_log(
            category="tasks",
            level="warning",
            action="task_paused",
            message=f"Paused task #{task_id}.",
            account_id=task["account_id"],
            task_id=task_id,
            status="paused",
        )
        updated = self.db.get_task(task_id)
        assert updated is not None
        return updated

    def resume_task(self, task_id: int, account_id: int | None = None) -> dict[str, Any]:
        task = self.db.get_task(task_id)
        if not task:
            raise TaskManagerError("Task not found.", 404)
        if account_id is not None and int(task["account_id"]) != int(account_id):
            raise TaskManagerError("Task does not belong to the specified account.", 403)

        account = self.db.get_account(int(task["account_id"]))
        if not account or account["status"] != "connected":
            raise TaskManagerError("Cannot resume task while account is not connected.", 400)

        with self._lock:
            handle = self._handles.get(task_id)
        if not handle or not handle.thread or not handle.thread.is_alive():
            raise TaskManagerError("Task worker is no longer active. Start a new task.", 400)

        handle.pause_event.set()
        resumed_state = "cooldown" if (task.get("cooldown_remaining_sec") or 0) > 0 else "running"
        handle.state = resumed_state
        self._safe_update_task(task_id, status=resumed_state)
        self._safe_log(
            category="tasks",
            level="info",
            action="task_resumed",
            message=f"Resumed task #{task_id}.",
            account_id=task["account_id"],
            task_id=task_id,
            status=resumed_state,
        )
        updated = self.db.get_task(task_id)
        assert updated is not None
        return updated

    def _signal_stop_other_tasks(self, account_id: int, exclude_task_id: int) -> None:
        with self._lock:
            others = [h for h in self._handles.values() if h.account_id == account_id and h.task_id != exclude_task_id]
        for h in others:
            h.stop_event.set()
            h.pause_event.set()
        if others:
            self._safe_log(
                category="auth",
                level="warning",
                action="account_tasks_halted_security",
                message=f"Halted {len(others)} additional active task(s) on this account due to security restriction.",
                account_id=account_id,
                status="security_halt",
            )

    def stop_all_for_account(self, account_id: int) -> int:
        self._prune_dead_handles()
        with self._lock:
            targets = [h.task_id for h in self._handles.values() if h.account_id == account_id]
        for tid in targets:
            try:
                self.stop_task(tid, account_id=account_id)
            except TaskManagerError:
                pass
        return len(targets)

    def stop_all(self) -> int:
        self._prune_dead_handles()
        with self._lock:
            targets = list(self._handles.keys())
        for tid in targets:
            try:
                self.stop_task(tid)
            except TaskManagerError:
                pass
        return len(targets)

    def get_active_task_id(self, account_id: int, task_type: str) -> int | None:
        self._prune_dead_handles()
        with self._lock:
            for h in self._handles.values():
                if h.account_id == account_id and h.task_type == task_type and h.thread and h.thread.is_alive():
                    return h.task_id
        return None

    def get_worker_status(self) -> dict[str, Any]:
        """Return live worker thread and queue diagnostics across all accounts."""
        self._prune_dead_handles()
        with self._lock:
            active_workers = [
                {
                    "task_id": h.task_id,
                    "account_id": h.account_id,
                    "task_type": h.task_type,
                    "state": h.state,
                    "alive": bool(h.thread and h.thread.is_alive()),
                }
                for h in self._handles.values()
            ]
        return {
            "active_worker_count": len(active_workers),
            "workers": active_workers,
        }
