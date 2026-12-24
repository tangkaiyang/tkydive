"""Scheduler, security and control tests (acceptance items 1-7)."""

from __future__ import annotations

import asyncio
import json
import threading
import time

from tests.conftest import build_engine
from tests.mocks.tkydive_mocks import FakeEscListener, FakeVisionClient, make_config
from tkydive.desktop import (
    DryRunDesktop,
    EngineDesktop,
    EngineFrameSource,
    FakeDesktop,
    FakeFrameSource,
    make_frame,
)
from tkydive.manager import (
    STATE_COMPLETED,
    STATE_FAILED,
    STATE_PAUSED,
    STATE_RUNNING,
    STATE_STOPPED,
    TaskManager,
)
from tkydive.models import (
    WindowCondition,
    parse_action,
)
from tkydive.server import build_task_manager
from universal_computer.config import AppConfig

TERMINAL = {STATE_COMPLETED, STATE_FAILED, STATE_STOPPED}


async def wait_terminal(manager: TaskManager, task_id: str, timeout: float = 3.0) -> dict:
    deadline = time.monotonic() + timeout
    last: dict = {}
    while time.monotonic() < deadline:
        last = await manager.status(task_id)
        if last.get("ok") and last.get("state") in TERMINAL:
            return last
        await asyncio.sleep(0.01)
    raise AssertionError(f"task did not finish in time: {last}")


async def wait_condition(predicate, timeout: float = 2.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition not reached in time")


class LeakyDesktop(FakeDesktop):
    async def type_text(self, text: str) -> dict:
        self.typed.append(text)
        return {"success": False, "error": f"failed typing {text}"}


class SlowWaitDesktop(FakeDesktop):
    async def wait_for(self, condition, timeout_s: float) -> dict:
        await asyncio.sleep(5)
        return {"success": True, "error": None}


class SlowScreenDesktop(FakeDesktop):
    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.screen_entered = threading.Event()
        self.screen_release = threading.Event()

    def screen_size(self) -> tuple[int, int] | None:
        self.screen_entered.set()
        if not self.screen_release.wait(5.0):
            return None
        return super().screen_size()


class ResizingDesktop(FakeDesktop):
    async def click(self, action):
        result = await super().click(action)
        if len(self.clicks) == 1:
            self.screen_width = 640
            self.screen_height = 480
        return result


class TestDryRunAndValidation:
    async def test_dry_run_has_no_side_effects_and_hides_secret(self, tmp_path):
        cfg = make_config(tmp_path, execute=False, vision_enabled=True)
        desktop = FakeDesktop()
        frames = FakeFrameSource(make_frame("initial"))
        vision = FakeVisionClient()
        manager = TaskManager(cfg, desktop=desktop, frame_source=frames, vision_client=vision)
        secret = "s3cr3t-typed-text"
        result = await manager.start(
            actions=[
                {"action": "click", "x": 10, "y": 20},
                {"action": "click", "text": "Save"},
                {"action": "type", "text": secret},
                {"action": "press", "key": "enter"},
                {"action": "wait", "seconds": 0.1},
                {
                    "action": "wait",
                    "condition": {"kind": "text", "text": "Done"},
                    "timeout_s": 1,
                },
            ]
        )
        assert result["ok"] is True
        assert result["dry_run"] is True
        final = await wait_terminal(manager, result["task_id"])
        assert final["state"] == STATE_COMPLETED
        assert final["stop_reason"] == "dry_run"
        assert final["step_count"] == 6
        assert [entry["action"] for entry in final["history"]] == [
            "click",
            "click",
            "type",
            "press",
            "wait",
            "wait",
        ]
        assert all(entry["ok"] for entry in final["history"])
        assert all(entry.get("dry_run") for entry in final["history"])
        # No input, no screen capture, no vision requests in dry-run.
        assert desktop.clicks == []
        assert desktop.typed == []
        assert desktop.pressed == []
        assert desktop.waits == []
        assert frames.capture_count == 0
        assert vision.requests == []
        # Typed body is absent from status/history.
        serialized = json.dumps(final)
        assert secret not in serialized
        assert "Save" not in serialized

    async def test_start_rejects_out_of_bounds_and_bad_plan(self, tmp_path):
        cfg = make_config(tmp_path, execute=False, max_steps=3, wait_max_s=5.0)
        desktop = FakeDesktop(1280, 800)
        manager = TaskManager(cfg, desktop=desktop)
        for action in [
            {"action": "click", "x": 1280, "y": 10},
            {"action": "click", "x": 10, "y": 800},
            {"action": "click", "x": -1, "y": 10},
            {"action": "wait", "seconds": 5.1},
            {"action": "wait", "condition": {"kind": "change"}, "timeout_s": 5.1},
            {"action": "type", "text": "hi", "extra": 1},
            {"action": "run_command", "command": "calc"},
        ]:
            result = await manager.start(actions=[action])
            assert result["ok"] is False, action
            assert result["error"]["type"] == "ValidationError"
        too_long = [{"action": "wait", "seconds": 0.1}] * 4
        assert (await manager.start(actions=too_long))["ok"] is False
        assert (await manager.start(actions=[]))["ok"] is False
        assert (await manager.start(actions="click"))["ok"] is False
        assert (await manager.start())["ok"] is False
        assert (await manager.start(actions=[], goal="do it"))["ok"] is False
        # Edge coordinates inside the screen are accepted.
        ok = await manager.start(actions=[{"action": "click", "x": 1279, "y": 799}])
        assert ok["ok"] is True
        await wait_terminal(manager, ok["task_id"])


class TestBatchScheduler:
    async def test_order_and_result_checks(self, tmp_path):
        cfg = make_config(tmp_path, execute=True)
        desktop = FakeDesktop()
        manager = TaskManager(cfg, desktop=desktop)
        started = await manager.start(
            actions=[
                {"action": "click", "x": 1, "y": 2},
                {"action": "type", "text": "hello"},
                {"action": "press", "key": "enter"},
                {"action": "wait", "seconds": 0.05},
                {
                    "action": "wait",
                    "condition": {"kind": "window", "title": "App"},
                    "timeout_s": 1,
                },
            ]
        )
        assert started["ok"] is True and started["state"] == STATE_RUNNING
        final = await wait_terminal(manager, started["task_id"])
        assert final["state"] == STATE_COMPLETED
        assert final["stop_reason"] == "completed"
        assert final["step_count"] == 5
        assert desktop.clicks == [(1, 2)]
        assert desktop.typed == ["hello"]
        assert desktop.pressed == ["enter"]
        assert desktop.waits == [("window", "App", 1.0)]
        assert [e["summary"] for e in final["history"]] == [
            "click(1,2)",
            "type(chars=5)",
            "press(enter)",
            "wait(0.05s)",
            "wait(window,timeout=1.0s)",
        ]

    async def test_first_error_stops_and_redacts(self, tmp_path):
        cfg = make_config(tmp_path, execute=True)
        desktop = LeakyDesktop()
        manager = TaskManager(cfg, desktop=desktop)
        secret = "TOPSECRET-123"
        started = await manager.start(
            actions=[
                {"action": "click", "x": 1, "y": 1},
                {"action": "type", "text": secret},
                {"action": "press", "key": "enter"},
            ]
        )
        final = await wait_terminal(manager, started["task_id"])
        assert final["state"] == STATE_FAILED
        assert final["stop_reason"] == "step_failed"
        assert final["step_count"] == 2
        assert desktop.clicks == [(1, 1)]
        assert desktop.typed == [secret]
        assert desktop.pressed == []  # no action after first failure
        assert final["history"][-1]["ok"] is False
        assert secret not in json.dumps(final)
        assert "[REDACTED]" in (final["error"] or "")

    async def test_busy_rejects_second_task_and_old_id_is_inert(self, tmp_path):
        cfg = make_config(tmp_path, execute=True)
        desktop = FakeDesktop()
        manager = TaskManager(cfg, desktop=desktop)
        first = await manager.start(
            actions=[{"action": "wait", "seconds": 5}, {"action": "click", "x": 1, "y": 1}]
        )
        first_id = first["task_id"]
        assert first["ok"] is True
        second = await manager.start(actions=[{"action": "click", "x": 2, "y": 2}])
        assert second["ok"] is False
        assert second["error"]["type"] == "BusyError"
        assert second["active_task_id"] == first_id
        paused = await manager.pause(first_id)
        assert paused["state"] == STATE_PAUSED
        assert (await manager.start(actions=[{"action": "click", "x": 2, "y": 2}]))["ok"] is False
        stopped = await manager.stop(first_id)
        assert stopped["state"] == STATE_STOPPED
        assert stopped["stop_reason"] == "user_stop"

        new_task = await manager.start(actions=[{"action": "click", "x": 7, "y": 7}])
        assert new_task["ok"] is True
        new_id = new_task["task_id"]
        assert new_id != first_id
        for call in [
            manager.pause(first_id),
            manager.resume(first_id),
            manager.update(first_id, actions=[{"action": "click", "x": 9, "y": 9}]),
            manager.stop(first_id),
        ]:
            result = await call
            assert result["ok"] is False
            assert result["error"]["type"] == "TaskNotActive"
        final_new = await wait_terminal(manager, new_id)
        assert final_new["state"] == STATE_COMPLETED
        assert desktop.clicks == [(7, 7)]
        old_status = await manager.status(first_id)
        assert old_status["ok"] is True
        assert old_status["state"] == STATE_STOPPED
        assert (await manager.status("task-999"))["error"]["type"] == "TaskNotFound"

    async def test_pause_blocks_actions_update_replaces_plan(self, tmp_path):
        cfg = make_config(tmp_path, execute=True)
        desktop = FakeDesktop()
        gate = asyncio.Event()
        entered = asyncio.Event()
        calls = 0

        def hook(name: str):
            nonlocal calls
            calls += 1
            if calls == 1:
                entered.set()
                return gate.wait()
            return None

        desktop.on_action = hook
        manager = TaskManager(cfg, desktop=desktop)
        started = await manager.start(
            actions=[
                {"action": "click", "x": 1, "y": 1},
                {"action": "click", "x": 2, "y": 2},
                {"action": "click", "x": 3, "y": 3},
            ]
        )
        task_id = started["task_id"]
        await asyncio.wait_for(entered.wait(), timeout=1)
        assert (await manager.update(task_id, actions=[{"action": "click", "x": 9, "y": 9}]))[
            "error"
        ]["type"] == "InvalidState"
        paused = await manager.pause(task_id)
        assert paused["state"] == STATE_PAUSED
        gate.set()
        await wait_condition(
            lambda: manager._active is not None and manager._active.step_count == 1
        )
        await asyncio.sleep(0.05)
        assert desktop.clicks == [(1, 1)]
        # Invalid update while paused leaves the paused task untouched.
        bad = await manager.update(
            task_id, actions=[{"action": "click", "x": 9999, "y": 1}]
        )
        assert bad["ok"] is False and bad["error"]["type"] == "ValidationError"
        good = await manager.update(
            task_id,
            actions=[
                {"action": "click", "x": 10, "y": 10},
                {"action": "click", "x": 11, "y": 11},
            ],
        )
        assert good["ok"] is True and good["state"] == STATE_PAUSED
        assert desktop.clicks == [(1, 1)]  # still paused, no new action
        resumed = await manager.resume(task_id)
        assert resumed["ok"] is True
        final = await wait_terminal(manager, task_id)
        assert final["state"] == STATE_COMPLETED
        assert desktop.clicks == [(1, 1), (10, 10), (11, 11)]
        assert (2, 2) not in desktop.clicks and (3, 3) not in desktop.clicks
        assert final["step_count"] == 3
        assert (await manager.update(task_id, actions=[{"action": "wait", "seconds": 1}]))[
            "error"
        ]["type"] == "TaskNotActive"
        assert (await manager.resume(task_id))["ok"] is False

    async def test_stop_during_waits_blocks_later_input(self, tmp_path):
        cfg = make_config(tmp_path, execute=True)
        desktop = FakeDesktop()
        manager = TaskManager(cfg, desktop=desktop)
        started = await manager.start(
            actions=[{"action": "wait", "seconds": 10}, {"action": "click", "x": 1, "y": 1}]
        )
        await asyncio.sleep(0.05)
        before = time.monotonic()
        stopped = await manager.stop(started["task_id"])
        assert time.monotonic() - before < 1.0
        assert stopped["state"] == STATE_STOPPED
        assert stopped["stop_reason"] == "user_stop"
        assert desktop.clicks == []

        slow_desktop = SlowWaitDesktop()
        manager2 = TaskManager(cfg, desktop=slow_desktop)
        started2 = await manager2.start(
            actions=[
                {
                    "action": "wait",
                    "condition": {"kind": "change"},
                    "timeout_s": 10,
                },
                {"action": "click", "x": 2, "y": 2},
            ]
        )
        await asyncio.sleep(0.05)
        before2 = time.monotonic()
        stopped2 = await manager2.stop(started2["task_id"])
        assert time.monotonic() - before2 < 1.0
        assert stopped2["state"] == STATE_STOPPED
        assert slow_desktop.clicks == []

    async def test_esc_listener_triggers_emergency_stop(self, tmp_path):
        cfg = make_config(tmp_path, execute=True)
        desktop = FakeDesktop()
        listener = FakeEscListener()
        manager = TaskManager(cfg, desktop=desktop, esc_listener=listener)
        started = await manager.start(
            actions=[
                {"action": "click", "x": 1, "y": 1},
                {"action": "wait", "seconds": 5},
                {"action": "click", "x": 2, "y": 2},
            ]
        )
        task_id = started["task_id"]
        await wait_condition(
            lambda: manager._active is not None and manager._active.step_count == 1
        )
        await asyncio.sleep(0.05)
        assert listener.started == 1
        listener.press()
        final = await wait_terminal(manager, task_id)
        assert final["state"] == STATE_STOPPED
        assert final["stop_reason"] == "esc_stop"
        assert desktop.clicks == [(1, 1)]
        assert desktop.emergency is True
        assert listener.stopped >= 1
        blocked = await manager.start(actions=[{"action": "click", "x": 3, "y": 3}])
        assert blocked["ok"] is False
        assert blocked["error"]["type"] == "EmergencyStopEngaged"
        assert desktop.clicks == [(1, 1)]
        await manager.shutdown()
        assert desktop.emergency is True  # never auto-reset

    async def test_engine_emergency_stop_blocks_following_input(self, tmp_path, config, mocks):
        cfg = config
        cfg.tkydive.execute = True
        cfg.tkydive.max_history = 10
        cfg.engine.verify_actions = False
        engine = build_engine(cfg, mocks)
        manager = TaskManager(
            cfg,
            desktop=EngineDesktop(engine),
            engine=engine,
            owns_engine=False,
        )
        started = await manager.start(
            actions=[
                {"action": "wait", "seconds": 5},
                {"action": "click", "x": 10, "y": 10},
            ]
        )
        await asyncio.sleep(0.05)
        await engine.emergency_stop("simulated engine stop")
        final = await wait_terminal(manager, started["task_id"])
        assert final["state"] == STATE_STOPPED
        assert final["stop_reason"] == "emergency_stop"
        assert mocks.input.clicks == []
        assert engine.stop.triggered is True
        blocked = await manager.start(actions=[{"action": "click", "x": 1, "y": 1}])
        assert blocked["ok"] is False
        assert mocks.input.clicks == []
        assert engine.stop.triggered is True

    async def test_engine_desktop_reuses_ucc_input_and_locating(self, config, mocks):
        from tests.conftest import save_element

        cfg = config
        cfg.tkydive.execute = True
        cfg.engine.verify_actions = False
        mocks.a11y.elements = [save_element("Save")]
        engine = build_engine(cfg, mocks)
        manager = TaskManager(cfg, desktop=EngineDesktop(engine), engine=engine)
        started = await manager.start(
            actions=[
                {"action": "click", "x": 10, "y": 20},
                {"action": "click", "text": "Save"},
                {"action": "type", "text": "hi"},
                {"action": "press", "key": "enter"},
            ]
        )
        final = await wait_terminal(manager, started["task_id"])
        assert final["state"] == STATE_COMPLETED
        assert final["step_count"] == 4
        assert mocks.input.clicks == [(10, 20, "left")]
        assert mocks.a11y.invoked == ["Save"]
        assert mocks.input.typed == ["hi"]
        assert mocks.input.pressed == ["enter"]
        await manager.shutdown()


class TestSafetyAndHistory:
    async def test_defaults_are_safe_and_vision_disabled(self, tmp_path, monkeypatch):
        monkeypatch.delenv("UCC_TKYDIVE__EXECUTE", raising=False)
        monkeypatch.delenv("UCC_TKYDIVE__FAKE_DESKTOP", raising=False)
        monkeypatch.delenv("UCC_TKYDIVE__VISION__ENABLED", raising=False)
        defaults = AppConfig()
        assert defaults.tkydive.execute is False
        assert defaults.tkydive.fake_desktop is False
        assert defaults.tkydive.vision.enabled is False
        assert defaults.tkydive.vision.base_url == ""

        cfg = make_config(tmp_path, execute=False, vision_enabled=False)
        desktop = FakeDesktop()
        frames = FakeFrameSource(make_frame("initial"))
        vision = FakeVisionClient()
        manager = TaskManager(cfg, desktop=desktop, frame_source=frames, vision_client=vision)
        secret = "hidden-input-body"
        started = await manager.start(actions=[{"action": "type", "text": secret}])
        final = await wait_terminal(manager, started["task_id"])
        assert secret not in json.dumps(final)
        assert desktop.typed == []
        assert frames.capture_count == 0
        assert vision.requests == []
        goal = await manager.start(goal="click the save button")
        assert goal["ok"] is False
        assert goal["error"]["type"] == "VisionUnavailable"
        bad = await manager.start(actions=[{"action": "type", "text": secret, "extra": 1}])
        assert bad["ok"] is False
        assert secret not in json.dumps(bad)

    async def test_history_is_bounded(self, tmp_path):
        cfg = make_config(tmp_path, execute=False, max_history=2, max_steps=5)
        manager = TaskManager(cfg, desktop=FakeDesktop())
        ids: list[str] = []
        for _ in range(4):
            started = await manager.start(
                actions=[
                    {"action": "wait", "seconds": 0.01},
                    {"action": "wait", "seconds": 0.01},
                    {"action": "wait", "seconds": 0.01},
                ]
            )
            assert started["ok"] is True
            ids.append(started["task_id"])
            await wait_terminal(manager, started["task_id"])
        newest = await manager.status(ids[-1])
        assert newest["ok"] is True
        assert len(newest["history"]) == 2
        assert (await manager.status(ids[-2]))["ok"] is True
        assert (await manager.status(ids[0]))["error"]["type"] == "TaskNotFound"
        assert (await manager.status(ids[1]))["error"]["type"] == "TaskNotFound"

    async def test_status_rejects_bad_task_ids(self, tmp_path):
        cfg = make_config(tmp_path, execute=False)
        manager = TaskManager(cfg, desktop=FakeDesktop())
        for bad_id in [123, None, "", "bad id!", "x" * 100]:
            result = await manager.status(bad_id)
            assert result["ok"] is False
            assert result["error"]["type"] == "InvalidTaskArgument"

    async def test_default_build_does_not_probe_screenshot_backends(self, monkeypatch):
        import tkydive.server as tkydive_server

        def forbidden(*args, **kwargs):
            raise AssertionError("real engine must not be built in default dry-run")

        monkeypatch.setattr(tkydive_server, "build_default_engine", forbidden)
        manager = build_task_manager(AppConfig())
        assert isinstance(manager.desktop, DryRunDesktop)
        assert manager.frame_source is None
        assert manager.vision_client is None
        await manager.shutdown()


class TestConcurrencyAndUpdateSafety:
    async def test_concurrent_start_only_one_wins(self, tmp_path):
        cfg = make_config(tmp_path, execute=True, max_steps=5)
        desktop = SlowScreenDesktop()
        manager = TaskManager(cfg, desktop=desktop)
        first = asyncio.create_task(
            manager.start(
                actions=[
                    {"action": "click", "x": 1, "y": 1},
                    {"action": "wait", "seconds": 5},
                ]
            )
        )
        await wait_condition(lambda: desktop.screen_entered.is_set())
        second = asyncio.create_task(
            manager.start(actions=[{"action": "click", "x": 2, "y": 2}])
        )
        await asyncio.sleep(0.02)
        assert not second.done()  # serialized behind the first start
        desktop.screen_release.set()
        r1, r2 = await asyncio.gather(first, second)
        results = [r1, r2]
        assert sum(1 for r in results if r.get("ok")) == 1
        busy = next(r for r in results if not r.get("ok"))
        assert busy["error"]["type"] == "BusyError"
        winner = next(r for r in results if r.get("ok"))
        await manager.stop(winner["task_id"])
        await manager.shutdown()

    async def test_update_rechecks_task_state_and_version_after_await(self, tmp_path):
        cfg = make_config(tmp_path, execute=True, max_steps=5)
        desktop = SlowScreenDesktop()
        manager = TaskManager(cfg, desktop=desktop)
        started = await manager.start(actions=[{"action": "wait", "seconds": 5}])
        task_id = started["task_id"]
        assert (await manager.pause(task_id))["state"] == STATE_PAUSED
        update_task = asyncio.create_task(
            manager.update(task_id, actions=[{"action": "click", "x": 10, "y": 10}])
        )
        await wait_condition(lambda: desktop.screen_entered.is_set())
        # Same task ends up paused again, but its version changed during await.
        assert (await manager.resume(task_id))["ok"] is True
        assert (await manager.pause(task_id))["ok"] is True
        desktop.screen_release.set()
        result = await update_task
        assert result["ok"] is False
        assert result["error"]["type"] == "InvalidState"
        status = await manager.status(task_id)
        assert status["total_steps"] == 1
        await manager.stop(task_id)
        await manager.shutdown()

    async def test_update_while_old_action_in_flight_does_not_skip_new_plan(self, tmp_path):
        cfg = make_config(tmp_path, execute=True, max_steps=5)
        desktop = FakeDesktop()
        gate = asyncio.Event()
        entered = asyncio.Event()
        calls = 0

        def hook(name: str):
            nonlocal calls
            calls += 1
            if calls == 1:
                entered.set()
                return gate.wait()
            return None

        desktop.on_action = hook
        manager = TaskManager(cfg, desktop=desktop)
        started = await manager.start(
            actions=[
                {"action": "click", "x": 1, "y": 1},
                {"action": "click", "x": 2, "y": 2},
            ]
        )
        task_id = started["task_id"]
        await asyncio.wait_for(entered.wait(), timeout=1)
        assert (await manager.pause(task_id))["state"] == STATE_PAUSED
        updated = await manager.update(
            task_id,
            actions=[
                {"action": "click", "x": 10, "y": 10},
                {"action": "click", "x": 11, "y": 11},
            ],
        )
        assert updated["ok"] is True and updated["state"] == STATE_PAUSED
        gate.set()
        await wait_condition(
            lambda: manager._active is not None and manager._active.step_count == 1
        )
        assert desktop.clicks == [(1, 1)]
        assert (await manager.resume(task_id))["ok"] is True
        final = await wait_terminal(manager, task_id)
        assert final["state"] == STATE_COMPLETED
        assert desktop.clicks == [(1, 1), (10, 10), (11, 11)]
        assert final["step_count"] == 3
        assert [e["summary"] for e in final["history"]] == [
            "click(1,1)",
            "click(10,10)",
            "click(11,11)",
        ]

    async def test_update_cannot_bypass_max_steps(self, tmp_path):
        cfg = make_config(tmp_path, execute=True, max_steps=2)
        desktop = FakeDesktop()
        manager = TaskManager(cfg, desktop=desktop)
        started = await manager.start(
            actions=[
                {"action": "click", "x": 1, "y": 1},
                {"action": "wait", "seconds": 5},
            ]
        )
        task_id = started["task_id"]
        await wait_condition(
            lambda: manager._active is not None and manager._active.step_count == 1
        )
        assert (await manager.pause(task_id))["state"] == STATE_PAUSED
        too_many = await manager.update(
            task_id,
            actions=[
                {"action": "click", "x": 10, "y": 10},
                {"action": "click", "x": 11, "y": 11},
            ],
        )
        assert too_many["ok"] is False
        assert too_many["error"]["type"] == "ValidationError"
        ok_update = await manager.update(
            task_id, actions=[{"action": "click", "x": 10, "y": 10}]
        )
        assert ok_update["ok"] is True
        assert (await manager.resume(task_id))["ok"] is True
        final = await wait_terminal(manager, task_id)
        assert final["state"] == STATE_COMPLETED
        assert final["step_count"] == 2
        assert desktop.clicks == [(1, 1), (10, 10)]

    async def test_rejects_coordinate_click_after_screen_size_change(self, tmp_path):
        cfg = make_config(tmp_path, execute=True, max_steps=5)
        desktop = ResizingDesktop(1280, 800)
        manager = TaskManager(cfg, desktop=desktop)
        started = await manager.start(
            actions=[
                {"action": "click", "x": 10, "y": 10},
                {"action": "click", "x": 20, "y": 20},
            ]
        )
        final = await wait_terminal(manager, started["task_id"])
        assert final["state"] == STATE_FAILED
        assert final["stop_reason"] == "step_failed"
        assert desktop.clicks == [(10, 10)]
        assert "screen size changed" in (final["error"] or "")


class TestEngineIntegration:
    def test_ucc_defaults_remain_unchanged(self):
        from universal_computer.config import PersistenceConfig, VLMConfig

        persistence = PersistenceConfig()
        assert persistence.save_screenshots is True
        assert persistence.save_observations is True
        assert VLMConfig().enabled is False

    async def test_real_engine_path_uses_sanitized_config_and_no_observer_files(
        self, tmp_path, monkeypatch, mocks
    ):
        import tkydive.server as tkydive_server
        from tests.conftest import save_element
        from universal_computer.vision.base import VisionServices

        cfg = make_config(tmp_path, execute=True, fake_desktop=False, vision_enabled=False)
        cfg.persistence.save_screenshots = True
        cfg.persistence.save_observations = True
        cfg.vision.vlm.enabled = True
        cfg.vision.vlm.base_url = "http://127.0.0.1:9/v1"
        cfg.vision.vlm.model = "ucc-vlm-should-not-be-used"
        captured: dict = {}

        def fake_build(config_arg):
            captured["config"] = config_arg
            return build_engine(config_arg, mocks)

        monkeypatch.setattr(tkydive_server, "build_default_engine", fake_build)
        mocks.a11y.elements = [save_element("Save")]
        manager = build_task_manager(cfg, esc_listener=FakeEscListener())
        engine_cfg = captured["config"]
        assert engine_cfg is not cfg
        assert engine_cfg.persistence.save_screenshots is False
        assert engine_cfg.persistence.save_observations is False
        assert engine_cfg.vision.vlm.enabled is False
        assert cfg.persistence.save_screenshots is True
        assert cfg.persistence.save_observations is True
        assert cfg.vision.vlm.enabled is True
        assert isinstance(manager.desktop, EngineDesktop)
        assert isinstance(manager.frame_source, EngineFrameSource)
        assert manager.config.persistence.save_screenshots is False
        assert manager.config.persistence.save_observations is False
        assert manager.config.vision.vlm.enabled is False
        engine = manager._engine
        assert engine is not None
        assert engine.vision.vlm is None
        assert VisionServices.from_config(engine_cfg.vision, engine_cfg.ocr).vlm is None
        started = await manager.start(
            actions=[
                {"action": "click", "text": "Save"},
                {"action": "type", "text": "hi"},
                {"action": "press", "key": "enter"},
            ]
        )
        final = await wait_terminal(manager, started["task_id"])
        assert final["state"] == STATE_COMPLETED
        assert mocks.a11y.invoked == ["Save"]
        assert mocks.input.typed == ["hi"]
        assert mocks.input.pressed == ["enter"]
        assert list((tmp_path / "screenshots").glob("*")) == []
        assert list((tmp_path / "observations").glob("*")) == []
        await manager.shutdown()

    async def test_engine_desktop_matches_ucc_interfaces(self, tmp_path, mocks):
        from tests.conftest import save_element

        cfg = make_config(tmp_path, execute=True, fake_desktop=False)
        mocks.a11y.elements = [save_element("Save")]
        mocks.windows.windows = [mocks.windows.make_window("Notepad", active=True)]
        engine = build_engine(cfg, mocks)
        desktop = EngineDesktop(engine)
        assert desktop.screen_size() == (1280, 800)
        click_coords = await desktop.click(parse_action({"action": "click", "x": 10, "y": 20}))
        assert click_coords == {"success": True, "error": None}
        click_text = await desktop.click(parse_action({"action": "click", "text": "Save"}))
        assert click_text == {"success": True, "error": None}
        assert mocks.input.clicks == [(10, 20, "left")]
        assert mocks.a11y.invoked == ["Save"]
        assert await desktop.type_text("hi") == {"success": True, "error": None}
        assert await desktop.press("enter") == {"success": True, "error": None}
        assert mocks.input.typed == ["hi"]
        assert mocks.input.pressed == ["enter"]
        waited = await desktop.wait_for(
            WindowCondition(kind="window", title="Notepad"), timeout_s=0.5
        )
        assert waited == {"success": True, "error": None}
        assert desktop.emergency_stop_triggered() is False

    async def test_engine_frame_source_encodes_pil_in_worker_thread(
        self, tmp_path, mocks, monkeypatch
    ):
        import tkydive.desktop as desktop_module

        cfg = make_config(tmp_path, execute=True, fake_desktop=False)
        engine = build_engine(cfg, mocks)
        source = EngineFrameSource(engine)
        main_thread = threading.get_ident()
        seen: dict = {}
        original = desktop_module.frame_from_image

        def wrapped(image):
            seen["thread"] = threading.get_ident()
            return original(image)

        monkeypatch.setattr(desktop_module, "frame_from_image", wrapped)
        frame = await source.capture()
        assert frame is not None
        assert seen["thread"] != main_thread
        assert (frame.width, frame.height) == (1280, 800)
        assert frame.data.startswith(b"\x89PNG\r\n\x1a\n")


class BoomUrlDesktop(FakeDesktop):
    async def open_url(self, url: str) -> dict:
        raise AssertionError("dry-run must not call desktop.open_url")


class LeakyUrlDesktop(FakeDesktop):
    async def open_url(self, url: str) -> dict:
        return {"success": False, "error": f"failed to open {url}"}


class TestOpenUrlAction:
    async def test_dry_run_open_url_no_desktop_call_and_hides_url(self, tmp_path):
        cfg = make_config(tmp_path, execute=False)
        desktop = BoomUrlDesktop()
        manager = TaskManager(cfg, desktop=desktop)
        url = "https://example.com/secret-dry-run"
        started = await manager.start(actions=[{"action": "open_url", "url": url}])
        assert started["ok"] is True
        assert started["dry_run"] is True
        final = await wait_terminal(manager, started["task_id"])
        assert final["state"] == STATE_COMPLETED
        assert final["stop_reason"] == "dry_run"
        assert final["step_count"] == 1
        assert final["history"][0]["action"] == "open_url"
        assert final["history"][0]["summary"] == "open_url"
        assert final["history"][0].get("dry_run") is True
        serialized = json.dumps(final)
        assert url not in serialized
        assert "secret-dry-run" not in serialized
        status = await manager.status(started["task_id"])
        assert url not in json.dumps(status)

    async def test_fake_desktop_open_url_no_os_call(self, tmp_path, monkeypatch):
        import tkydive.desktop as desktop_module

        def forbidden(url):
            raise AssertionError("fake desktop must not call the OS browser")

        monkeypatch.setattr(desktop_module, "open_url_in_system_browser", forbidden)
        cfg = make_config(tmp_path, execute=True)
        desktop = FakeDesktop()
        manager = TaskManager(cfg, desktop=desktop)
        url = "https://example.com/fake"
        started = await manager.start(actions=[{"action": "open_url", "url": url}])
        final = await wait_terminal(manager, started["task_id"])
        assert final["state"] == STATE_COMPLETED
        assert final["stop_reason"] == "completed"
        assert desktop.opened_urls == [url]
        assert final["history"][0]["summary"] == "open_url"
        assert url not in json.dumps(final)

    async def test_start_rejects_bad_open_url_without_echo(self, tmp_path):
        cfg = make_config(tmp_path, execute=False)
        manager = TaskManager(cfg, desktop=FakeDesktop())
        for url in [
            "ftp://example.com/secret",
            "https://user:pass@example.com/secret",
            "https://example.com:99999/secret",
            "https://example.com/secret path",
        ]:
            result = await manager.start(actions=[{"action": "open_url", "url": url}])
            assert result["ok"] is False
            assert result["error"]["type"] == "ValidationError"
            assert "secret" not in json.dumps(result)
            assert "example.com" not in json.dumps(result)

    async def test_open_url_respects_pause_update_stop_and_emergency(self, tmp_path):
        cfg = make_config(tmp_path, execute=True, max_steps=5)
        desktop = FakeDesktop()
        manager = TaskManager(cfg, desktop=desktop)
        started = await manager.start(
            actions=[
                {"action": "wait", "seconds": 5},
                {"action": "open_url", "url": "https://old.example.com/"},
            ]
        )
        task_id = started["task_id"]
        await asyncio.sleep(0.05)
        assert (await manager.pause(task_id))["state"] == STATE_PAUSED
        updated = await manager.update(
            task_id, actions=[{"action": "open_url", "url": "https://new.example.com/"}]
        )
        assert updated["ok"] is True and updated["state"] == STATE_PAUSED
        assert (await manager.resume(task_id))["ok"] is True
        final = await wait_terminal(manager, task_id)
        assert final["state"] == STATE_COMPLETED
        assert desktop.opened_urls == ["https://new.example.com/"]
        assert "old.example.com" not in json.dumps(final)
        assert "new.example.com" not in json.dumps(final)

        started2 = await manager.start(
            actions=[
                {"action": "wait", "seconds": 5},
                {"action": "open_url", "url": "https://blocked.example.com/"},
            ]
        )
        await asyncio.sleep(0.05)
        stopped = await manager.stop(started2["task_id"])
        assert stopped["state"] == STATE_STOPPED
        assert stopped["stop_reason"] == "user_stop"
        assert desktop.opened_urls == ["https://new.example.com/"]

        desktop.emergency = True
        blocked = await manager.start(
            actions=[{"action": "open_url", "url": "https://blocked2.example.com/"}]
        )
        assert blocked["ok"] is False
        assert blocked["error"]["type"] == "EmergencyStopEngaged"
        assert desktop.opened_urls == ["https://new.example.com/"]

    async def test_open_url_desktop_error_redacts_url(self, tmp_path):
        cfg = make_config(tmp_path, execute=True)
        desktop = LeakyUrlDesktop()
        manager = TaskManager(cfg, desktop=desktop)
        url = "https://example.com/secret-token-123"
        started = await manager.start(actions=[{"action": "open_url", "url": url}])
        final = await wait_terminal(manager, started["task_id"])
        assert final["state"] == STATE_FAILED
        assert final["stop_reason"] == "step_failed"
        assert url not in json.dumps(final)
        assert "example.com" not in json.dumps(final)
        assert "secret-token-123" not in json.dumps(final)
        assert "[REDACTED]" in (final["error"] or "")

    async def test_open_url_helper_uses_startfile_or_webbrowser_without_shell(
        self, monkeypatch
    ):
        import tkydive.desktop as desktop_module

        captured: list[tuple[str, str]] = []
        monkeypatch.setattr(desktop_module.sys, "platform", "win32")
        monkeypatch.setattr(
            desktop_module.os,
            "startfile",
            lambda url: captured.append(("startfile", url)),
            raising=False,
        )
        assert desktop_module.open_url_in_system_browser("https://example.com") is True
        assert captured == [("startfile", "https://example.com")]

        monkeypatch.setattr(desktop_module.sys, "platform", "linux")
        monkeypatch.setattr(
            desktop_module.webbrowser,
            "open",
            lambda url, new=0, autoraise=False: (captured.append(("webbrowser", url)) or True),
        )
        assert desktop_module.open_url_in_system_browser("https://example.com/b") is True
        assert captured[-1] == ("webbrowser", "https://example.com/b")
        monkeypatch.setattr(
            desktop_module.webbrowser, "open", lambda *args, **kwargs: False
        )
        assert desktop_module.open_url_in_system_browser("https://example.com/c") is False

    async def test_engine_desktop_open_url_uses_safe_api_and_reports_failure(
        self, tmp_path, monkeypatch, config, mocks
    ):
        import tkydive.desktop as desktop_module

        cfg = config
        cfg.tkydive.execute = True
        engine = build_engine(cfg, mocks)
        desktop = EngineDesktop(engine)
        manager = TaskManager(cfg, desktop=desktop, engine=engine)
        url = "https://example.com/path?token=secret-value"
        calls: list[str] = []

        def fake_open(target: str) -> bool:
            calls.append(target)
            return True

        monkeypatch.setattr(desktop_module, "open_url_in_system_browser", fake_open)
        started = await manager.start(actions=[{"action": "open_url", "url": url}])
        final = await wait_terminal(manager, started["task_id"])
        assert final["state"] == STATE_COMPLETED
        assert final["stop_reason"] == "completed"
        assert calls == [url]
        assert final["history"][0]["summary"] == "open_url"
        assert url not in json.dumps(final)

        monkeypatch.setattr(
            desktop_module, "open_url_in_system_browser", lambda target: False
        )
        started2 = await manager.start(actions=[{"action": "open_url", "url": url}])
        final2 = await wait_terminal(manager, started2["task_id"])
        assert final2["state"] == STATE_FAILED
        assert final2["stop_reason"] == "step_failed"
        assert "default browser" in (final2["error"] or "")
        assert url not in json.dumps(final2)

        def boom(target: str) -> bool:
            raise RuntimeError(f"leaked {target}")

        monkeypatch.setattr(desktop_module, "open_url_in_system_browser", boom)
        started3 = await manager.start(actions=[{"action": "open_url", "url": url}])
        final3 = await wait_terminal(manager, started3["task_id"])
        assert final3["state"] == STATE_FAILED
        assert final3["stop_reason"] == "step_failed"
        assert "RuntimeError" in (final3["error"] or "")
        assert url not in json.dumps(final3)
        assert "secret-value" not in json.dumps(final3)
        await manager.shutdown()
