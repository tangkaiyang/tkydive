"""Bounded task scheduler and vision decision loop for tkydive.

One task is active at a time per TKydive server/desktop. ``start`` returns a
task ID immediately; the worker runs in the background. Control operations are
addressed by task ID and only affect the matching active task. Finished task
snapshots are kept in a bounded history. Pause, update, stop and Esc bump the
task version so in-flight vision decisions become stale and are discarded.
"""

from __future__ import annotations

import asyncio
import copy
import inspect
import time
from collections import OrderedDict, deque
from dataclasses import dataclass, field
from typing import Any

from tkydive.desktop import Desktop, EscListener, Frame, FrameSource, NullEscListener
from tkydive.models import (
    ActionValidationError,
    ClickAction,
    DoneDecision,
    OpenUrlAction,
    PressAction,
    TypeAction,
    VisionProtocolError,
    WaitAction,
    action_name,
    action_summary,
    parse_actions,
    parse_vision_decision,
)
from tkydive.vision import VisionClient
from universal_computer.config import AppConfig
from universal_computer.core.errors import EmergencyStopError
from universal_computer.logging import get_logger, redact_text

logger = get_logger("tkydive.manager")

STATE_RUNNING = "running"
STATE_PAUSED = "paused"
STATE_COMPLETED = "completed"
STATE_FAILED = "failed"
STATE_STOPPED = "stopped"
TERMINAL_STATES = frozenset({STATE_COMPLETED, STATE_FAILED, STATE_STOPPED})

PHASE_STARTING = "starting"
PHASE_WAITING_FRAME = "waiting_frame"
PHASE_REASONING = "reasoning"
PHASE_EXECUTING = "executing"
PHASE_PAUSED = "paused"


@dataclass
class Task:
    id: str
    kind: str
    dry_run: bool
    screen_size: tuple[int, int] | None
    actions: list[Any] | None = None
    goal: str | None = None
    state: str = STATE_RUNNING
    step_count: int = 0
    stop_reason: str | None = None
    error: str | None = None
    version: int = 0
    plan_generation: int = 0
    next_index: int = 0
    created_at: float = 0.0
    active_since: float | None = None
    elapsed_accum: float = 0.0
    stop_requested: bool = False
    stop_code: str | None = None
    history: deque[dict] = field(default_factory=deque)
    latest_frame: Frame | None = None
    last_submitted_key: tuple | None = None
    inferences: int = 0
    stale_discarded: int = 0
    stale_streak: int = 0
    phase: str = PHASE_STARTING
    last_action_kind: str | None = None
    last_progress_elapsed: float = 0.0
    worker: asyncio.Task | None = None
    vision_capture_task: asyncio.Task | None = None


def _error(kind: str, message: str, **extra: Any) -> dict:
    payload: dict[str, Any] = {
        "ok": False,
        "error": {"type": kind, "message": redact_text(str(message))[:300]},
    }
    payload.update(extra)
    return payload


def _valid_task_id(task_id: Any) -> bool:
    return (
        isinstance(task_id, str)
        and 1 <= len(task_id) <= 64
        and all(ch.isalnum() or ch in "-_" for ch in task_id)
    )


def _has_control_chars(text: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in text)


class TaskManager:
    """Owns the single active task, bounded history and background work."""

    def __init__(
        self,
        config: AppConfig,
        *,
        desktop: Desktop,
        frame_source: FrameSource | None = None,
        vision_client: VisionClient | None = None,
        esc_listener: EscListener | None = None,
        engine: Any | None = None,
        owns_engine: bool = False,
    ) -> None:
        self.config = config
        self.tk = config.tkydive
        self.desktop = desktop
        self.frame_source = frame_source
        self.vision_client = vision_client
        self.esc_listener: EscListener = esc_listener or NullEscListener()
        self._engine = engine
        self._owns_engine = owns_engine
        self._counter = 0
        self._active: Task | None = None
        self._finished: OrderedDict[str, dict] = OrderedDict()
        self._shutdown = False
        self._esc_started = False
        self._browser_ops = 0
        self._tick_s = 0.02
        self._now = time.monotonic
        self._start_lock = asyncio.Lock()

    # ------------------------------------------------------------------
    # Public task API (returns MCP-shaped envelopes)
    # ------------------------------------------------------------------
    async def start(self, actions: Any = None, goal: Any = None) -> dict:
        async with self._start_lock:
            return await self._start_locked(actions=actions, goal=goal)

    async def _start_locked(self, *, actions: Any = None, goal: Any = None) -> dict:
        if self._shutdown:
            return _error("ShutdownError", "tkydive is shutting down")
        if self._active is not None and self._active.state not in TERMINAL_STATES:
            return _error(
                "BusyError",
                f"task {self._active.id} is still {self._active.state}",
                active_task_id=self._active.id,
            )
        if self._browser_ops > 0:
            return _error("BusyError", "browser operation is in progress")
        if self.desktop.emergency_stop_triggered():
            return _error(
                "EmergencyStopEngaged",
                "emergency stop is engaged; reset it manually before starting",
            )
        if (actions is None) == (goal is None):
            return _error("InvalidTask", "provide exactly one of actions or goal")

        dry_run = not self.tk.execute
        screen_size: tuple[int, int] | None = None
        plan: list[Any] | None = None
        kind: str
        if actions is not None:
            kind = "batch"
            try:
                plan = parse_actions(actions, max_steps=self.tk.max_steps)
            except ActionValidationError as exc:
                return _error("ValidationError", exc.message)
            if _needs_screen_size(plan):
                screen_size = await self._query_screen_size()
            invalid = self._validate_plan(plan, screen_size)
            if invalid is not None:
                return _error("ValidationError", invalid)
        else:
            kind = "vision"
            goal_error = self._validate_goal(goal)
            if goal_error is not None:
                return _error("ValidationError", goal_error)
            vision_error = self._validate_vision_available(dry_run)
            if vision_error is not None:
                return vision_error
            screen_size = await self._query_screen_size()
            if not dry_run and screen_size is None:
                return _error("VisionUnavailable", "screen size is unavailable for vision mode")

        self._counter += 1
        task_id = f"task-{self._counter}"
        now = self._now()
        task = Task(
            id=task_id,
            kind=kind,
            dry_run=dry_run,
            screen_size=screen_size,
            actions=plan,
            goal=str(goal) if goal is not None else None,
            created_at=now,
            active_since=now,
            history=deque(maxlen=self.tk.max_history),
        )
        self._active = task
        if not dry_run:
            self._start_esc_listener()
        task.worker = asyncio.create_task(self._run_task(task))
        return {"ok": True, **self._status_payload(task)}

    async def status(self, task_id: Any) -> dict:
        if not _valid_task_id(task_id):
            return _error("InvalidTaskArgument", "task_id must be a short identifier")
        task = self._active if self._active is not None and self._active.id == task_id else None
        if task is not None and task.state not in TERMINAL_STATES:
            return {"ok": True, **self._status_payload(task)}
        snapshot = self._finished.get(task_id)
        if snapshot is not None:
            return {"ok": True, **copy.deepcopy(snapshot)}
        if task is not None:
            return {"ok": True, **self._status_payload(task)}
        return _error("TaskNotFound", "unknown task id")

    async def pause(self, task_id: Any) -> dict:
        task, error = self._require_active(task_id)
        if error is not None:
            return error
        if task.state == STATE_PAUSED:
            return {"ok": True, **self._status_payload(task)}
        if task.state != STATE_RUNNING:
            return _error("InvalidState", f"task is {task.state}, not running")
        self._accumulate_elapsed(task)
        task.active_since = None
        task.state = STATE_PAUSED
        task.phase = PHASE_PAUSED
        task.version += 1  # invalidate in-flight capturing/planning results
        task.stale_streak = 0
        task.latest_frame = None
        return {"ok": True, **self._status_payload(task)}

    async def resume(self, task_id: Any) -> dict:
        task, error = self._require_active(task_id)
        if error is not None:
            return error
        if task.state != STATE_PAUSED:
            return _error("InvalidState", f"task is {task.state}, not paused")
        task.state = STATE_RUNNING
        task.active_since = self._now()
        task.phase = PHASE_WAITING_FRAME if task.kind == "vision" else PHASE_EXECUTING
        task.stale_streak = 0
        self._mark_progress(task)
        return {"ok": True, **self._status_payload(task)}

    async def update(self, task_id: Any, actions: Any = None, goal: Any = None) -> dict:
        task, error = self._require_active(task_id)
        if error is not None:
            return error
        if task.state != STATE_PAUSED:
            return _error("InvalidState", "update is only allowed while paused")
        if (actions is None) == (goal is None):
            return _error("InvalidTask", "provide exactly one of actions or goal")
        version = task.version
        if task.kind == "batch":
            if actions is None:
                return _error("InvalidTask", "batch task requires an actions update")
            try:
                plan = parse_actions(actions, max_steps=self.tk.max_steps)
            except ActionValidationError as exc:
                return _error("ValidationError", exc.message)
            if task.step_count + len(plan) > self.tk.max_steps:
                return _error(
                    "ValidationError",
                    f"updated plan exceeds remaining max_steps ({self.tk.max_steps})",
                )
            screen_size = task.screen_size
            if _needs_screen_size(plan) and screen_size is None:
                screen_size = await self._query_screen_size()
                if (
                    self._active is not task
                    or task.state != STATE_PAUSED
                    or task.version != version
                ):
                    return _error("InvalidState", "task changed while updating")
            invalid = self._validate_plan(plan, screen_size)
            if invalid is not None:
                return _error("ValidationError", invalid)
            task.actions = plan
            task.screen_size = screen_size
            task.next_index = 0
        else:
            if goal is None:
                return _error("InvalidTask", "vision task requires a goal update")
            goal_error = self._validate_goal(goal)
            if goal_error is not None:
                return _error("ValidationError", goal_error)
            task.goal = str(goal)
        if (
            self._active is not task
            or task.state != STATE_PAUSED
            or task.version != version
        ):
            return _error("InvalidState", "task changed while updating")
        task.plan_generation += 1
        task.version += 1
        task.stale_streak = 0
        task.latest_frame = None
        return {"ok": True, **self._status_payload(task)}

    async def stop(self, task_id: Any) -> dict:
        task, error = self._require_active(task_id)
        if error is not None:
            return error
        task.stop_requested = True
        task.stop_code = task.stop_code or "user_stop"
        task.version += 1
        worker = task.worker
        if worker is not None and not worker.done():
            worker.cancel()
            try:
                await asyncio.wait_for(asyncio.shield(worker), timeout=5.0)
            except (TimeoutError, asyncio.CancelledError):
                pass
            except Exception:  # noqa: BLE001 - worker records its own failure
                pass
        if task.state not in TERMINAL_STATES:
            self._finalize(task, STATE_STOPPED, task.stop_code or "user_stop")
        return {"ok": True, **self._status_payload(task)}

    # ------------------------------------------------------------------
    # Browser tool mutual exclusion (browser ops never overlap desktop tasks)
    # ------------------------------------------------------------------
    def has_active_task(self) -> bool:
        return self._active is not None and self._active.state not in TERMINAL_STATES

    def emergency_stop_engaged(self) -> bool:
        return bool(self.desktop.emergency_stop_triggered())

    async def begin_browser_operation(self) -> dict | None:
        """Reserve the shared execution slot for one browser operation."""
        async with self._start_lock:
            if self._shutdown:
                return _error("ShutdownError", "tkydive is shutting down")
            if self.has_active_task():
                assert self._active is not None
                return _error(
                    "BusyError",
                    f"task {self._active.id} is still {self._active.state}",
                    active_task_id=self._active.id,
                )
            if self._browser_ops > 0:
                return _error("BusyError", "browser operation is already in progress")
            if self.desktop.emergency_stop_triggered():
                return _error(
                    "EmergencyStopEngaged",
                    "emergency stop is engaged; reset it manually before browser actions",
                )
            self._browser_ops += 1
            return None

    async def end_browser_operation(self) -> None:
        async with self._start_lock:
            if self._browser_ops > 0:
                self._browser_ops -= 1

    def notify_esc(self) -> None:
        """Engage the UCC emergency stop and abort the active task (Esc)."""
        self.desktop.trigger_emergency_stop("Esc pressed")
        task = self._active
        if task is not None and task.state not in TERMINAL_STATES:
            task.stop_requested = True
            task.stop_code = "esc_stop"
            task.version += 1
            self._cancel_worker(task)

    async def shutdown(self) -> None:
        """Stop background work, listener and owned engine resources."""
        if self._shutdown and self._active is None:
            return
        self._shutdown = True
        task = self._active
        if task is not None and task.state not in TERMINAL_STATES:
            task.stop_requested = True
            task.stop_code = task.stop_code or "shutdown"
            task.version += 1
            worker = task.worker
            if worker is not None and not worker.done():
                worker.cancel()
                try:
                    await asyncio.wait_for(asyncio.shield(worker), timeout=5.0)
                except (TimeoutError, asyncio.CancelledError):
                    pass
                except Exception:  # noqa: BLE001
                    pass
            if task.state not in TERMINAL_STATES:
                self._finalize(task, STATE_STOPPED, task.stop_code or "shutdown")
        if self._esc_started:
            try:
                self.esc_listener.stop()
            finally:
                self._esc_started = False
        if self.frame_source is not None:
            try:
                await self.frame_source.close()
            except Exception:  # noqa: BLE001
                pass
        if self._owns_engine and self._engine is not None:
            try:
                self._engine.shutdown()
            except Exception:  # noqa: BLE001
                pass

    # ------------------------------------------------------------------
    # Validation helpers
    # ------------------------------------------------------------------
    def _validate_goal(self, goal: Any) -> str | None:
        if not isinstance(goal, str):
            return "goal must be a string"
        stripped = goal.strip()
        if not stripped:
            return "goal must not be empty"
        if len(stripped) > 2000:
            return "goal exceeds 2000 characters"
        if _has_control_chars(stripped):
            return "goal must not contain control characters"
        return None

    def _validate_vision_available(self, dry_run: bool) -> dict | None:
        if not self.tk.vision.enabled:
            return _error("VisionUnavailable", "vision mode is disabled in configuration")
        if self.vision_client is None:
            return _error("VisionUnavailable", "no vision client is configured")
        configured = getattr(self.vision_client, "is_configured", None)
        if callable(configured) and not configured():
            return _error("VisionUnavailable", "vision endpoint is not configured")
        if not dry_run and self.frame_source is None:
            return _error("VisionUnavailable", "no frame source is configured")
        return None

    def _validate_plan(
        self, plan: list[Any], screen_size: tuple[int, int] | None
    ) -> str | None:
        for action in plan:
            invalid = self._validate_action(action, screen_size)
            if invalid is not None:
                return invalid
        return None

    def _validate_action(
        self, action: Any, screen_size: tuple[int, int] | None
    ) -> str | None:
        if isinstance(action, ClickAction) and action.x is not None and action.y is not None:
            if screen_size is None:
                return "screen size is unavailable for coordinate validation"
            width, height = screen_size
            if not (0 <= action.x < width and 0 <= action.y < height):
                return f"click coordinates are outside screen bounds {width}x{height}"
        if isinstance(action, WaitAction):
            if action.seconds is not None and action.seconds > self.tk.wait_max_s:
                return f"wait seconds exceeds wait_max_s ({self.tk.wait_max_s})"
            if action.timeout_s is not None and action.timeout_s > self.tk.wait_max_s:
                return f"wait timeout_s exceeds wait_max_s ({self.tk.wait_max_s})"
        return None

    async def _query_screen_size(self) -> tuple[int, int] | None:
        try:
            size = await asyncio.to_thread(self.desktop.screen_size)
        except Exception:  # noqa: BLE001 - defensive
            return None
        if not size:
            return None
        try:
            width, height = int(size[0]), int(size[1])
        except (TypeError, ValueError, IndexError):
            return None
        if width <= 0 or height <= 0:
            return None
        return width, height

    # ------------------------------------------------------------------
    # Worker lifecycle
    # ------------------------------------------------------------------
    async def _run_task(self, task: Task) -> None:
        try:
            if task.kind == "batch":
                await self._run_batch(task)
            else:
                await self._run_vision(task)
        except asyncio.CancelledError:
            if task.state not in TERMINAL_STATES:
                code = task.stop_code or "cancelled"
                if code not in {"user_stop", "esc_stop", "shutdown", "emergency_stop"} and self.desktop.emergency_stop_triggered():
                    code = "esc_stop" if task.stop_code == "esc_stop" else "emergency_stop"
                self._finalize(task, STATE_STOPPED, code)
        except Exception as exc:  # noqa: BLE001 - never crash the server
            logger.error("Task %s failed internally: %s", task.id, type(exc).__name__)
            if task.state not in TERMINAL_STATES:
                self._finalize(task, STATE_FAILED, "internal_error", type(exc).__name__)
        finally:
            self._cleanup_task(task)

    def _cleanup_task(self, task: Task) -> None:
        if task.vision_capture_task is not None and not task.vision_capture_task.done():
            task.vision_capture_task.cancel()
        if task.state not in TERMINAL_STATES:
            self._finalize(task, STATE_STOPPED, task.stop_code or "cancelled")

    def _cancel_worker(self, task: Task) -> None:
        worker = task.worker
        if worker is None or worker.done():
            return
        try:
            current = asyncio.current_task()
        except RuntimeError:
            current = None
        if worker is not current:
            worker.cancel()

    def _start_esc_listener(self) -> None:
        if self._esc_started:
            return
        loop = asyncio.get_running_loop()

        def callback() -> None:
            try:
                loop.call_soon_threadsafe(self.notify_esc)
            except RuntimeError:  # loop closed
                pass

        self.esc_listener.start(callback)
        self._esc_started = True

    # ------------------------------------------------------------------
    # Batch scheduler
    # ------------------------------------------------------------------
    async def _run_batch(self, task: Task) -> None:
        while True:
            if not await self._wait_until_runnable(task):
                return
            task.phase = PHASE_EXECUTING
            actions = task.actions or []
            if task.next_index >= len(actions):
                reason = "dry_run" if task.dry_run else "completed"
                self._finalize(task, STATE_COMPLETED, reason)
                return
            if task.step_count >= self.tk.max_steps:
                self._finalize(
                    task, STATE_FAILED, "max_steps", f"step limit reached ({self.tk.max_steps})"
                )
                return
            action = actions[task.next_index]
            version = task.version
            plan_gen = task.plan_generation
            started = self._now()
            result = await self._execute_action(task, action, version, plan_gen)
            duration_ms = round((self._now() - started) * 1000.0, 1)
            outcome = result.get("outcome")
            if outcome == "aborted":
                return
            if outcome in {"superseded", "paused"}:
                continue
            if self._check_and_finalize(task):
                return
            plan_changed = task.plan_generation != plan_gen
            if not plan_changed:
                task.next_index += 1
            task.step_count += 1
            self._record_step(task, action, result, duration_ms)
            if outcome != "ok" or not result.get("success"):
                self._finalize(
                    task, STATE_FAILED, "step_failed", result.get("error") or "action failed"
                )
                return

    # ------------------------------------------------------------------
    # Vision capture + decision loop
    # ------------------------------------------------------------------
    async def _run_vision(self, task: Task) -> None:
        if task.dry_run:
            self._finalize(task, STATE_COMPLETED, "dry_run")
            return
        if self.frame_source is None or self.vision_client is None:
            self._finalize(task, STATE_FAILED, "vision_unavailable", "vision dependencies missing")
            return
        capture_task = asyncio.create_task(self._capture_loop(task))
        task.vision_capture_task = capture_task
        try:
            await self._vision_decision_loop(task)
        finally:
            capture_task.cancel()
            try:
                await capture_task
            except (asyncio.CancelledError, Exception):  # noqa: B014
                pass
            task.vision_capture_task = None
            try:
                await self.frame_source.close()
            except Exception:  # noqa: BLE001
                pass

    async def _capture_loop(self, task: Task) -> None:
        interval = max(0.01, float(self.tk.vision.poll_interval_s))
        while task.state not in TERMINAL_STATES and not self._shutdown:
            if task.state == STATE_PAUSED:
                await asyncio.sleep(self._tick_s)
                continue
            if self.desktop.emergency_stop_triggered():
                code = "esc_stop" if task.stop_code == "esc_stop" else "emergency_stop"
                detail = None if code == "esc_stop" else (self.desktop.emergency_stop_reason() or None)
                self._finalize(task, STATE_STOPPED, code, detail)
                self._cancel_worker(task)
                return
            assert self.frame_source is not None
            capture_version = task.version
            try:
                frame = await self.frame_source.capture()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - sanitize capture failure
                if task.state not in TERMINAL_STATES:
                    self._finalize(
                        task, STATE_FAILED, "frame_error", f"frame capture failed: {type(exc).__name__}"
                    )
                return
            if (
                frame is not None
                and task.state == STATE_RUNNING
                and task.version == capture_version
            ):
                task.latest_frame = frame
            await asyncio.sleep(interval)

    async def _vision_decision_loop(self, task: Task) -> None:
        assert self.vision_client is not None
        while True:
            if task.state == STATE_PAUSED:
                task.phase = PHASE_PAUSED
            elif task.state == STATE_RUNNING:
                task.phase = PHASE_WAITING_FRAME
            if not await self._wait_until_runnable(task):
                return
            task.phase = PHASE_WAITING_FRAME
            frame = await self._wait_for_new_frame(task)
            if frame is None:
                return
            if task.screen_size is not None and (frame.width, frame.height) != task.screen_size:
                self._finalize(
                    task,
                    STATE_FAILED,
                    "frame_size_changed",
                    "frame dimensions changed; old coordinates are invalid",
                )
                return
            version = task.version
            plan_gen = task.plan_generation
            task.last_submitted_key = (version, frame.key)
            task.inferences += 1
            task.phase = PHASE_REASONING
            timeout_s = float(self.tk.vision.request_timeout_s)
            remaining = self.tk.max_duration_s - self._elapsed(task)
            if remaining <= 0:
                self._finalize(
                    task,
                    STATE_FAILED,
                    "max_duration",
                    f"task exceeded max_duration_s ({self.tk.max_duration_s})",
                )
                return
            effective_timeout = min(timeout_s, remaining)
            duration_limited = remaining <= timeout_s
            decide_kwargs: dict[str, Any] = {
                "goal": task.goal or "",
                "frame": frame,
                "screen_size": task.screen_size or (0, 0),
                "timeout_s": effective_timeout,
            }
            if _client_accepts_prompt_context(self.vision_client):
                decide_kwargs["step_count"] = task.step_count
                decide_kwargs["last_action"] = task.last_action_kind
            try:
                raw = await asyncio.wait_for(
                    self.vision_client.decide(**decide_kwargs),
                    timeout=effective_timeout,
                )
            except TimeoutError:
                if self._check_and_finalize(task):
                    return
                if (
                    task.version != version
                    or task.plan_generation != plan_gen
                    or task.state != STATE_RUNNING
                ):
                    task.stale_discarded += 1
                    continue
                if duration_limited:
                    self._finalize(
                        task,
                        STATE_FAILED,
                        "max_duration",
                        f"task exceeded max_duration_s ({self.tk.max_duration_s})",
                    )
                    return
                self._finalize(
                    task,
                    STATE_FAILED,
                    "vision_timeout",
                    f"vision request timed out after {effective_timeout}s",
                )
                return
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - sanitize model errors
                if self._check_and_finalize(task):
                    return
                if (
                    task.version != version
                    or task.plan_generation != plan_gen
                    or task.state != STATE_RUNNING
                ):
                    task.stale_discarded += 1
                    continue
                detail = getattr(exc, "message", None) or type(exc).__name__
                self._finalize(task, STATE_FAILED, "vision_error", redact_text(str(detail))[:200])
                return
            if self._check_and_finalize(task):
                return
            if task.version != version or task.plan_generation != plan_gen or task.state != STATE_RUNNING:
                task.stale_discarded += 1
                continue
            latest = task.latest_frame
            if latest is None or latest.key != frame.key:
                task.stale_discarded += 1
                task.stale_streak += 1
                if task.stale_streak >= self.tk.vision.max_consecutive_stale:
                    self._finalize(
                        task,
                        STATE_FAILED,
                        "stale_limit",
                        f"vision results became stale {task.stale_streak} times in a row",
                    )
                    return
                continue
            if task.screen_size is not None and (latest.width, latest.height) != task.screen_size:
                self._finalize(
                    task,
                    STATE_FAILED,
                    "frame_size_changed",
                    "frame dimensions changed; old coordinates are invalid",
                )
                return
            try:
                decision = parse_vision_decision(raw)
            except VisionProtocolError as exc:
                self._finalize(task, STATE_FAILED, "vision_invalid_action", exc.message)
                return
            task.stale_streak = 0
            if isinstance(decision, DoneDecision):
                self._mark_progress(task)
                self._finalize(task, STATE_COMPLETED, "done")
                return
            invalid = self._validate_action(decision, task.screen_size)
            if invalid is not None:
                self._finalize(task, STATE_FAILED, "vision_invalid_action", invalid)
                return
            if task.step_count >= self.tk.max_steps:
                self._finalize(
                    task, STATE_FAILED, "max_steps", f"step limit reached ({self.tk.max_steps})"
                )
                return
            if not await self._wait_until_runnable(task):
                return
            if task.version != version or task.plan_generation != plan_gen:
                task.stale_discarded += 1
                continue
            task.phase = PHASE_EXECUTING
            started = self._now()
            result = await self._execute_action(task, decision, version, plan_gen)
            duration_ms = round((self._now() - started) * 1000.0, 1)
            outcome = result.get("outcome")
            if outcome == "aborted":
                return
            if outcome in {"superseded", "paused"}:
                continue
            if self._check_and_finalize(task):
                return
            task.step_count += 1
            self._record_step(task, decision, result, duration_ms)
            if outcome != "ok" or not result.get("success"):
                self._finalize(
                    task, STATE_FAILED, "step_failed", result.get("error") or "action failed"
                )
                return

    async def _wait_for_new_frame(self, task: Task) -> Frame | None:
        wait_started = self._elapsed(task)
        while True:
            if not await self._wait_until_runnable(task):
                return None
            frame = task.latest_frame
            if frame is not None:
                key = (task.version, frame.key)
                if key != task.last_submitted_key:
                    self._mark_progress(task)
                    return frame
            if self._elapsed(task) - wait_started >= self.tk.vision.max_frame_wait_s:
                self._finalize(
                    task,
                    STATE_FAILED,
                    "no_new_frame_timeout",
                    f"no new frame arrived within {self.tk.vision.max_frame_wait_s}s",
                )
                return None
            await asyncio.sleep(self._tick_s)

    # ------------------------------------------------------------------
    # Action execution
    # ------------------------------------------------------------------
    async def _execute_action(
        self, task: Task, action: Any, version: int, plan_gen: int
    ) -> dict:
        if self._check_and_finalize(task):
            return {"outcome": "aborted", "success": False}
        if task.state == STATE_PAUSED:
            return {"outcome": "paused", "success": False}
        if task.version != version or task.plan_generation != plan_gen:
            return {"outcome": "superseded", "success": False}
        if task.dry_run:
            return {"outcome": "ok", "success": True, "dry_run": True}
        if (
            isinstance(action, ClickAction)
            and action.x is not None
            and action.y is not None
            and task.screen_size is not None
        ):
            current_size = await self._query_screen_size()
            if current_size is not None and current_size != task.screen_size:
                return {
                    "outcome": "failed",
                    "success": False,
                    "error": "screen size changed; coordinate target is no longer valid",
                }
        if isinstance(action, WaitAction):
            if action.seconds is not None:
                return await self._sleep_interruptible(task, action.seconds, plan_gen)
            assert action.condition is not None
            return await self._wait_condition_interruptible(
                task, action, plan_gen, float(action.timeout_s or 0.0)
            )
        try:
            if isinstance(action, ClickAction):
                result = await self.desktop.click(action)
            elif isinstance(action, TypeAction):
                result = await self.desktop.type_text(action.text)
            elif isinstance(action, PressAction):
                result = await self.desktop.press(action.key)
            elif isinstance(action, OpenUrlAction):
                result = await self.desktop.open_url(action.url)
            else:
                result = {"success": False, "error": "unsupported action"}
        except asyncio.CancelledError:
            raise
        except EmergencyStopError:
            code = "esc_stop" if task.stop_code == "esc_stop" else "emergency_stop"
            self._finalize(task, STATE_STOPPED, code)
            return {"outcome": "aborted", "success": False}
        except Exception as exc:  # noqa: BLE001 - sanitize action failures
            result = {"success": False, "error": f"{type(exc).__name__}: {exc}"}
        if not isinstance(result, dict):
            result = {"success": False, "error": "invalid desktop result"}
        success = bool(result.get("success"))
        error = result.get("error")
        if not success:
            error = self._sanitize_error(error or "action failed", action)
        return {
            "outcome": "ok" if success else "failed",
            "success": success,
            "error": error if not success else None,
        }

    async def _sleep_interruptible(self, task: Task, seconds: float, plan_gen: int) -> dict:
        remaining = float(seconds)
        while remaining > 0:
            if self._check_and_finalize(task):
                return {"outcome": "aborted", "success": False}
            if task.plan_generation != plan_gen:
                return {"outcome": "superseded", "success": False}
            if task.state in TERMINAL_STATES:
                return {"outcome": "aborted", "success": False}
            if task.state == STATE_PAUSED:
                await asyncio.sleep(self._tick_s)
                continue
            slice_s = min(self._tick_s, remaining)
            await asyncio.sleep(slice_s)
            if task.state == STATE_RUNNING and not task.stop_requested:
                remaining -= slice_s
        return {"outcome": "ok", "success": True}

    async def _wait_condition_interruptible(
        self, task: Task, action: WaitAction, plan_gen: int, timeout_s: float
    ) -> dict:
        assert action.condition is not None
        wait_task = asyncio.create_task(self.desktop.wait_for(action.condition, timeout_s))
        started = self._now()
        try:
            while True:
                if self._check_and_finalize(task):
                    return {"outcome": "aborted", "success": False}
                if task.plan_generation != plan_gen:
                    return {"outcome": "superseded", "success": False}
                if task.state == STATE_PAUSED:
                    return {"outcome": "paused", "success": False}
                if wait_task.done():
                    break
                if self._now() - started >= timeout_s + 0.2:
                    return {
                        "outcome": "failed",
                        "success": False,
                        "error": self._sanitize_error("wait condition timed out", action),
                    }
                await asyncio.sleep(self._tick_s)
            try:
                result = wait_task.result()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                result = {"success": False, "error": f"{type(exc).__name__}: {exc}"}
            if not isinstance(result, dict):
                result = {"success": False, "error": "invalid wait result"}
            success = bool(result.get("success"))
            error = None
            if not success:
                error = self._sanitize_error(result.get("error") or "wait condition failed", action)
            return {
                "outcome": "ok" if success else "failed",
                "success": success,
                "error": error,
            }
        finally:
            if not wait_task.done():
                wait_task.cancel()
            try:
                await wait_task
            except (asyncio.CancelledError, Exception):  # noqa: B014
                pass

    # ------------------------------------------------------------------
    # Guard/finalize/status helpers
    # ------------------------------------------------------------------
    async def _wait_until_runnable(self, task: Task) -> bool:
        while True:
            if task.state in TERMINAL_STATES:
                return False
            if self._check_and_finalize(task):
                return False
            if task.state == STATE_PAUSED:
                await asyncio.sleep(self._tick_s)
                continue
            if task.state != STATE_RUNNING:
                return False
            return True

    def _abort_reason(self, task: Task) -> tuple[str, str, str | None] | None:
        if task.stop_requested:
            code = task.stop_code or "user_stop"
            state = STATE_STOPPED if code in {"user_stop", "esc_stop", "shutdown", "emergency_stop"} else STATE_FAILED
            return state, code, None
        if self.desktop.emergency_stop_triggered():
            if task.stop_code == "esc_stop":
                return STATE_STOPPED, "esc_stop", None
            reason = self.desktop.emergency_stop_reason() or None
            return STATE_STOPPED, "emergency_stop", self._sanitize_error(reason) if reason else None
        if self._elapsed(task) >= self.tk.max_duration_s:
            return (
                STATE_FAILED,
                "max_duration",
                f"task exceeded max_duration_s ({self.tk.max_duration_s})",
            )
        return None

    def _check_and_finalize(self, task: Task) -> bool:
        if task.state in TERMINAL_STATES:
            return True
        reason = self._abort_reason(task)
        if reason is None:
            return False
        state, code, error = reason
        self._finalize(task, state, code, error)
        return True

    def _finalize(
        self, task: Task, state: str, stop_reason: str, error: str | None = None
    ) -> None:
        if task.state in TERMINAL_STATES:
            return
        self._accumulate_elapsed(task)
        task.active_since = None
        task.state = state
        task.phase = state
        task.stop_reason = stop_reason
        task.error = self._sanitize_error(error) if error else None
        if self._active is task:
            self._active = None
        if self._esc_started:
            try:
                self.esc_listener.stop()
            finally:
                self._esc_started = False
        snapshot = self._status_payload(task)
        self._finished[task.id] = copy.deepcopy(snapshot)
        while len(self._finished) > self.tk.max_history:
            self._finished.popitem(last=False)

    def _accumulate_elapsed(self, task: Task) -> None:
        if task.active_since is not None:
            task.elapsed_accum += max(0.0, self._now() - task.active_since)
            task.active_since = None

    def _elapsed(self, task: Task) -> float:
        total = task.elapsed_accum
        if task.active_since is not None:
            total += max(0.0, self._now() - task.active_since)
        return max(0.0, total)

    def _mark_progress(self, task: Task) -> None:
        task.last_progress_elapsed = self._elapsed(task)

    def _require_active(self, task_id: Any) -> tuple[Task | None, dict | None]:
        if not _valid_task_id(task_id):
            return None, _error("InvalidTaskArgument", "task_id must be a short identifier")
        task = self._active
        if task is None or task.id != task_id or task.state in TERMINAL_STATES:
            if isinstance(task_id, str) and task_id in self._finished:
                state = self._finished[task_id].get("state", "finished")
                return None, _error(
                    "TaskNotActive", f"task {task_id} is not active ({state})"
                )
            return None, _error("TaskNotFound", "unknown task id")
        return task, None

    def _record_step(
        self, task: Task, action: Any, result: dict, duration_ms: float
    ) -> None:
        entry: dict[str, Any] = {
            "step": task.step_count,
            "action": action_name(action),
            "summary": action_summary(action),
            "ok": bool(result.get("success")),
            "duration_ms": duration_ms,
        }
        if result.get("dry_run"):
            entry["dry_run"] = True
        if result.get("error"):
            entry["error"] = self._sanitize_error(result.get("error"), action)
        task.history.append(entry)
        task.last_action_kind = action_name(action)
        self._mark_progress(task)

    def _status_payload(self, task: Task) -> dict:
        return {
            "task_id": task.id,
            "kind": task.kind,
            "state": task.state,
            "step_count": task.step_count,
            "total_steps": (
                len(task.actions)
                if task.kind == "batch" and task.actions is not None
                else None
            ),
            "max_steps": self.tk.max_steps,
            "elapsed_s": round(self._elapsed(task), 3),
            "stop_reason": task.stop_reason,
            "error": task.error,
            "dry_run": task.dry_run,
            "phase": task.phase,
            "no_progress_s": round(
                max(0.0, self._elapsed(task) - task.last_progress_elapsed), 3
            ),
            "inferences": task.inferences,
            "stale_discarded": task.stale_discarded,
            "stale_streak": task.stale_streak,
            "history": [dict(entry) for entry in task.history],
        }

    def _sanitize_error(self, error: Any, action: Any = None) -> str:
        text = redact_text(str(error if error is not None else "action failed"))
        for payload in _action_payloads(action):
            if payload and payload in text:
                text = text.replace(payload, "[REDACTED]")
        text = " ".join(text.split())
        return text[:200] or "action failed"


def _client_accepts_prompt_context(client: Any) -> bool:
    decide = getattr(client, "decide", None)
    if decide is None:
        return False
    try:
        params = inspect.signature(decide).parameters
    except (TypeError, ValueError):
        return False
    if "step_count" in params and "last_action" in params:
        return True
    return any(param.kind == inspect.Parameter.VAR_KEYWORD for param in params.values())


def _needs_screen_size(plan: list[Any]) -> bool:
    return any(
        isinstance(action, ClickAction) and action.x is not None and action.y is not None
        for action in plan
    )


def _action_payloads(action: Any) -> list[str]:
    values: list[str] = []
    if isinstance(action, TypeAction) and action.text:
        values.append(action.text)
    if isinstance(action, ClickAction) and action.text:
        values.append(action.text)
    if isinstance(action, OpenUrlAction) and action.url:
        values.append(action.url)
    if isinstance(action, WaitAction) and action.condition is not None:
        for attr in ("text", "title"):
            value = getattr(action.condition, attr, None)
            if isinstance(value, str) and value:
                values.append(value)
    return values
