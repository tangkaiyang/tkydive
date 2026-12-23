"""Vision-mode tests (acceptance items 8 and 9)."""

from __future__ import annotations

import asyncio
import json
import time

from tests.mocks.tkydive_mocks import (
    FakeEscListener,
    FakeVisionClient,
    VisionScriptItem,
    make_config,
)
from tkydive.desktop import FakeDesktop, FakeFrameSource, make_frame
from tkydive.manager import (
    STATE_COMPLETED,
    STATE_FAILED,
    STATE_PAUSED,
    STATE_STOPPED,
    TaskManager,
)
from tkydive.vision import OpenAICompatibleVisionClient, VisionError
from universal_computer.config import TkydiveVisionConfig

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


class GatedFrameSource:
    def __init__(self, first, rest) -> None:
        self.first = first
        self.rest = rest
        self.calls = 0
        self.entered = asyncio.Event()
        self.gate = asyncio.Event()
        self.closed = False

    async def capture(self):
        self.calls += 1
        if self.calls == 1:
            self.entered.set()
            await self.gate.wait()
            return self.first
        return self.rest

    async def close(self) -> None:
        self.closed = True


class TestVisionLoop:
    async def test_same_frame_dedupe_and_done(self, tmp_path):
        cfg = make_config(
            tmp_path, execute=True, vision_enabled=True, poll_interval_s=0.01
        )
        frame_a = make_frame("A")
        frame_b = make_frame("B")
        source = FakeFrameSource(frame_a)
        vision = FakeVisionClient(
            [
                VisionScriptItem(reply={"action": "click", "x": 1, "y": 1}),
                VisionScriptItem(reply={"action": "done"}),
            ]
        )
        desktop = FakeDesktop()
        manager = TaskManager(
            cfg, desktop=desktop, frame_source=source, vision_client=vision
        )
        started = await manager.start(goal="click then finish")
        task_id = started["task_id"]
        await wait_condition(lambda: desktop.clicks == [(1, 1)])
        await asyncio.sleep(0.15)  # many capture cycles with the same frame
        status = await manager.status(task_id)
        assert status["state"] == "running"
        assert status["step_count"] == 1
        assert status["inferences"] == 1
        assert len(vision.requests) == 1
        assert source.capture_count > 3
        source.set_frame(frame_b)
        final = await wait_terminal(manager, task_id)
        await wait_condition(lambda: source.closed)
        assert final["state"] == STATE_COMPLETED
        assert final["stop_reason"] == "done"
        assert final["step_count"] == 1
        assert final["stale_discarded"] == 0
        assert len(vision.requests) == 2
        assert vision.requests[0]["frame_key"] == frame_a.key
        assert vision.requests[1]["frame_key"] == frame_b.key
        assert vision.max_active == 1
        assert vision.requests[0]["timeout_s"] == cfg.tkydive.vision.request_timeout_s
        serialized = json.dumps(final)
        assert "fake-frame" not in serialized
        assert "data:image" not in serialized

    async def test_stale_result_discarded_after_frame_change(self, tmp_path):
        cfg = make_config(
            tmp_path, execute=True, vision_enabled=True, poll_interval_s=0.01
        )
        frame_a = make_frame("A")
        frame_b = make_frame("B")
        started_event = asyncio.Event()
        gate = asyncio.Event()
        source = FakeFrameSource(frame_a)
        vision = FakeVisionClient(
            [
                VisionScriptItem(
                    reply={"action": "click", "x": 2, "y": 2},
                    started=started_event,
                    gate=gate,
                ),
                VisionScriptItem(reply={"action": "done"}),
            ]
        )
        desktop = FakeDesktop()
        manager = TaskManager(
            cfg, desktop=desktop, frame_source=source, vision_client=vision
        )
        started = await manager.start(goal="stale test")
        task_id = started["task_id"]
        await asyncio.wait_for(started_event.wait(), timeout=1)
        source.set_frame(frame_b)
        await wait_condition(
            lambda: manager._active is not None
            and manager._active.latest_frame is not None
            and manager._active.latest_frame.key == frame_b.key
        )
        gate.set()
        final = await wait_terminal(manager, task_id)
        await wait_condition(lambda: source.closed)
        assert final["state"] == STATE_COMPLETED
        assert final["stop_reason"] == "done"
        assert final["step_count"] == 0
        assert final["stale_discarded"] == 1
        assert desktop.clicks == []
        assert len(vision.requests) == 2
        assert [r["frame_key"] for r in vision.requests] == [frame_a.key, frame_b.key]
        assert vision.max_active == 1

    async def test_pause_and_update_invalidate_in_flight_result(self, tmp_path):
        cfg = make_config(
            tmp_path, execute=True, vision_enabled=True, poll_interval_s=0.01
        )
        frame_a = make_frame("A")
        started_event = asyncio.Event()
        gate = asyncio.Event()
        source = FakeFrameSource(frame_a)
        vision = FakeVisionClient(
            [
                VisionScriptItem(
                    reply={"action": "click", "x": 3, "y": 3},
                    started=started_event,
                    gate=gate,
                ),
                VisionScriptItem(reply={"action": "done"}),
            ]
        )
        desktop = FakeDesktop()
        manager = TaskManager(
            cfg, desktop=desktop, frame_source=source, vision_client=vision
        )
        started = await manager.start(goal="old goal")
        task_id = started["task_id"]
        await asyncio.wait_for(started_event.wait(), timeout=1)
        paused = await manager.pause(task_id)
        assert paused["state"] == STATE_PAUSED
        gate.set()
        await wait_condition(
            lambda: (manager._finished.get(task_id) is None)
            and manager._active is not None
            and manager._active.stale_discarded >= 1
        )
        assert desktop.clicks == []
        updated = await manager.update(task_id, goal="new goal")
        assert updated["ok"] is True and updated["state"] == STATE_PAUSED
        assert (await manager.update(task_id, actions=[{"action": "wait", "seconds": 1}]))[
            "ok"
        ] is False
        resumed = await manager.resume(task_id)
        assert resumed["ok"] is True
        final = await wait_terminal(manager, task_id)
        await wait_condition(lambda: source.closed)
        assert final["state"] == STATE_COMPLETED
        assert final["step_count"] == 0
        assert final["stale_discarded"] >= 1
        assert desktop.clicks == []
        assert len(vision.requests) == 2
        assert vision.requests[0]["goal"] == "old goal"
        assert vision.requests[1]["goal"] == "new goal"
        assert vision.requests[0]["frame_key"] == vision.requests[1]["frame_key"]

    async def test_late_inference_error_does_not_fail_new_plan(self, tmp_path):
        cfg = make_config(
            tmp_path, execute=True, vision_enabled=True, poll_interval_s=0.01
        )
        started_event = asyncio.Event()
        gate = asyncio.Event()
        source = FakeFrameSource(make_frame("A"))
        vision = FakeVisionClient(
            [
                VisionScriptItem(
                    exception=RuntimeError("stale failure"),
                    started=started_event,
                    gate=gate,
                ),
                VisionScriptItem(reply={"action": "done"}),
            ]
        )
        desktop = FakeDesktop()
        manager = TaskManager(
            cfg, desktop=desktop, frame_source=source, vision_client=vision
        )
        started = await manager.start(goal="old goal")
        task_id = started["task_id"]
        await asyncio.wait_for(started_event.wait(), timeout=1)
        assert (await manager.pause(task_id))["state"] == STATE_PAUSED
        assert (await manager.update(task_id, goal="new goal"))["ok"] is True
        assert (await manager.resume(task_id))["ok"] is True
        gate.set()
        final = await wait_terminal(manager, task_id)
        await wait_condition(lambda: source.closed)
        assert final["state"] == STATE_COMPLETED
        assert final["stop_reason"] == "done"
        assert final["stale_discarded"] >= 1
        assert vision.requests[0]["goal"] == "old goal"
        assert vision.requests[1]["goal"] == "new goal"
        assert desktop.clicks == []

    async def test_late_inference_timeout_does_not_fail_new_plan(self, tmp_path):
        cfg = make_config(
            tmp_path,
            execute=True,
            vision_enabled=True,
            request_timeout_s=0.05,
            poll_interval_s=0.01,
        )
        started_event = asyncio.Event()
        source = FakeFrameSource(make_frame("A"))
        vision = FakeVisionClient(
            [
                VisionScriptItem(
                    reply={"action": "done"}, started=started_event, delay=0.2
                ),
                VisionScriptItem(reply={"action": "done"}),
            ]
        )
        desktop = FakeDesktop()
        manager = TaskManager(
            cfg, desktop=desktop, frame_source=source, vision_client=vision
        )
        started = await manager.start(goal="old goal")
        task_id = started["task_id"]
        await asyncio.wait_for(started_event.wait(), timeout=1)
        assert (await manager.pause(task_id))["state"] == STATE_PAUSED
        assert (await manager.update(task_id, goal="new goal"))["ok"] is True
        await wait_condition(
            lambda: manager._active is not None and manager._active.stale_discarded >= 1
        )
        status = await manager.status(task_id)
        assert status["state"] == STATE_PAUSED
        assert (await manager.resume(task_id))["ok"] is True
        final = await wait_terminal(manager, task_id)
        await wait_condition(lambda: source.closed)
        assert final["state"] == STATE_COMPLETED
        assert final["stop_reason"] == "done"
        assert final["stale_discarded"] >= 1
        assert vision.requests[0]["goal"] == "old goal"
        assert vision.requests[1]["goal"] == "new goal"

    async def test_pause_update_discards_in_flight_capture_frame(self, tmp_path):
        cfg = make_config(
            tmp_path, execute=True, vision_enabled=True, poll_interval_s=0.01
        )
        frame_old = make_frame("OLD")
        frame_new = make_frame("NEW")
        source = GatedFrameSource(frame_old, frame_new)
        vision = FakeVisionClient([VisionScriptItem(reply={"action": "done"})])
        desktop = FakeDesktop()
        manager = TaskManager(
            cfg, desktop=desktop, frame_source=source, vision_client=vision
        )
        started = await manager.start(goal="old goal")
        task_id = started["task_id"]
        task_obj = manager._active
        assert task_obj is not None
        await asyncio.wait_for(source.entered.wait(), timeout=1)
        assert (await manager.pause(task_id))["state"] == STATE_PAUSED
        assert task_obj.latest_frame is None
        assert (await manager.update(task_id, goal="new goal"))["ok"] is True
        source.gate.set()
        await asyncio.sleep(0.05)
        assert task_obj.latest_frame is None
        assert vision.requests == []
        assert (await manager.resume(task_id))["ok"] is True
        final = await wait_terminal(manager, task_id)
        await wait_condition(lambda: source.closed)
        assert final["state"] == STATE_COMPLETED
        assert final["stop_reason"] == "done"
        assert len(vision.requests) == 1
        assert vision.requests[0]["goal"] == "new goal"
        assert vision.requests[0]["frame_key"] == frame_new.key

    async def test_frame_size_change_fails_safely(self, tmp_path):
        cfg = make_config(
            tmp_path, execute=True, vision_enabled=True, poll_interval_s=0.01
        )
        source = FakeFrameSource(make_frame("wrong-size", 800, 600))
        vision = FakeVisionClient(
            [VisionScriptItem(reply={"action": "click", "x": 1, "y": 1})]
        )
        desktop = FakeDesktop(1280, 800)
        manager = TaskManager(
            cfg, desktop=desktop, frame_source=source, vision_client=vision
        )
        started = await manager.start(goal="size check")
        final = await wait_terminal(manager, started["task_id"])
        await wait_condition(lambda: source.closed)
        assert final["state"] == STATE_FAILED
        assert final["stop_reason"] == "frame_size_changed"
        assert desktop.clicks == []
        assert vision.requests == []

    async def test_frame_size_change_mid_run_blocks_next_action(self, tmp_path):
        cfg = make_config(
            tmp_path, execute=True, vision_enabled=True, poll_interval_s=0.01
        )
        source = FakeFrameSource(make_frame("A"))
        desktop = FakeDesktop()
        desktop.on_action = lambda name: source.set_frame(make_frame("SMALL", 640, 480))
        vision = FakeVisionClient(
            [
                VisionScriptItem(reply={"action": "click", "x": 2, "y": 2}),
                VisionScriptItem(reply={"action": "click", "x": 3, "y": 3}),
            ]
        )
        manager = TaskManager(
            cfg, desktop=desktop, frame_source=source, vision_client=vision
        )
        started = await manager.start(goal="resize mid run")
        final = await wait_terminal(manager, started["task_id"])
        await wait_condition(lambda: source.closed)
        assert final["state"] == STATE_FAILED
        assert final["stop_reason"] == "frame_size_changed"
        assert desktop.clicks == [(2, 2)]
        assert len(vision.requests) == 1

    async def test_model_exception(self, tmp_path):
        cfg = make_config(tmp_path, execute=True, vision_enabled=True)
        source = FakeFrameSource(make_frame("A"))
        vision = FakeVisionClient(
            [
                VisionScriptItem(
                    exception=RuntimeError("leaked sk-1234567890abcdef")
                )
            ]
        )
        desktop = FakeDesktop()
        manager = TaskManager(
            cfg, desktop=desktop, frame_source=source, vision_client=vision
        )
        started = await manager.start(goal="fail")
        final = await wait_terminal(manager, started["task_id"])
        await wait_condition(lambda: source.closed)
        assert final["state"] == STATE_FAILED
        assert final["stop_reason"] == "vision_error"
        assert "RuntimeError" in (final["error"] or "")
        assert "1234567890abcdef" not in json.dumps(final)
        assert desktop.clicks == []
        assert vision.active == 0

    async def test_model_timeout(self, tmp_path):
        cfg = make_config(
            tmp_path,
            execute=True,
            vision_enabled=True,
            request_timeout_s=0.05,
            poll_interval_s=0.01,
        )
        source = FakeFrameSource(make_frame("A"))
        vision = FakeVisionClient([VisionScriptItem(reply={"action": "done"}, delay=1.0)])
        desktop = FakeDesktop()
        manager = TaskManager(
            cfg, desktop=desktop, frame_source=source, vision_client=vision
        )
        started = await manager.start(goal="slow")
        before = time.monotonic()
        final = await wait_terminal(manager, started["task_id"])
        assert time.monotonic() - before < 1.0
        await wait_condition(lambda: source.closed)
        assert final["state"] == STATE_FAILED
        assert final["stop_reason"] == "vision_timeout"
        assert desktop.clicks == []
        assert vision.active == 0

    async def test_step_exhaustion(self, tmp_path):
        cfg = make_config(
            tmp_path,
            execute=True,
            vision_enabled=True,
            max_steps=2,
            poll_interval_s=0.01,
        )
        source = FakeFrameSource(make_frame("frame-0"))
        desktop = FakeDesktop()
        counter = {"n": 0}

        def hook(name: str):
            counter["n"] += 1
            source.set_frame(make_frame(f"frame-{counter['n']}"))

        desktop.on_action = hook
        vision = FakeVisionClient(
            default_reply={"action": "click", "x": 5, "y": 5}
        )
        manager = TaskManager(
            cfg, desktop=desktop, frame_source=source, vision_client=vision
        )
        started = await manager.start(goal="keep clicking")
        final = await wait_terminal(manager, started["task_id"])
        await wait_condition(lambda: source.closed)
        assert final["state"] == STATE_FAILED
        assert final["stop_reason"] == "max_steps"
        assert final["step_count"] == 2
        assert desktop.clicks == [(5, 5), (5, 5)]
        assert len(vision.requests) >= 3
        assert vision.max_active == 1

    async def test_invalid_model_actions_are_rejected(self, tmp_path):
        cases = [
            ({"action": "run_command", "command": "calc"}, "vision_invalid_action"),
            ({"action": "click", "x": 5, "y": 5, "extra": 1}, "vision_invalid_action"),
            ({"action": "click", "x": 9999, "y": 5}, "vision_invalid_action"),
            ({"action": "press", "key": "ctrl+r"}, "vision_invalid_action"),
        ]
        for reply, reason in cases:
            cfg = make_config(tmp_path, execute=True, vision_enabled=True)
            source = FakeFrameSource(make_frame("A"))
            vision = FakeVisionClient([VisionScriptItem(reply=reply)])
            desktop = FakeDesktop()
            manager = TaskManager(
                cfg, desktop=desktop, frame_source=source, vision_client=vision
            )
            started = await manager.start(goal="invalid")
            final = await wait_terminal(manager, started["task_id"])
            await wait_condition(lambda s=source: s.closed)
            assert final["state"] == STATE_FAILED, reply
            assert final["stop_reason"] == reason
            assert desktop.clicks == [] and desktop.pressed == []
            assert "calc" not in json.dumps(final)

    async def test_stop_cancels_in_flight_inference(self, tmp_path):
        cfg = make_config(
            tmp_path, execute=True, vision_enabled=True, request_timeout_s=5.0
        )
        started_event = asyncio.Event()
        gate = asyncio.Event()
        source = FakeFrameSource(make_frame("A"))
        vision = FakeVisionClient(
            [
                VisionScriptItem(
                    reply={"action": "click", "x": 1, "y": 1},
                    started=started_event,
                    gate=gate,
                )
            ]
        )
        desktop = FakeDesktop()
        manager = TaskManager(
            cfg, desktop=desktop, frame_source=source, vision_client=vision
        )
        started = await manager.start(goal="blocked")
        task_id = started["task_id"]
        task_obj = manager._active
        assert task_obj is not None
        await asyncio.wait_for(started_event.wait(), timeout=1)
        before = time.monotonic()
        stopped = await manager.stop(task_id)
        assert time.monotonic() - before < 1.0
        await wait_condition(lambda: source.closed)
        assert stopped["state"] == STATE_STOPPED
        assert stopped["stop_reason"] == "user_stop"
        assert desktop.clicks == []
        assert vision.active == 0
        assert task_obj.worker is not None and task_obj.worker.done()
        assert task_obj.vision_capture_task is None
        assert manager._active is None

    async def test_shutdown_cleans_background_work(self, tmp_path):
        cfg = make_config(
            tmp_path, execute=True, vision_enabled=True, request_timeout_s=5.0
        )
        started_event = asyncio.Event()
        gate = asyncio.Event()
        source = FakeFrameSource(make_frame("A"))
        vision = FakeVisionClient(
            [
                VisionScriptItem(
                    reply={"action": "click", "x": 1, "y": 1},
                    started=started_event,
                    gate=gate,
                )
            ]
        )
        desktop = FakeDesktop()
        listener = FakeEscListener()
        manager = TaskManager(
            cfg,
            desktop=desktop,
            frame_source=source,
            vision_client=vision,
            esc_listener=listener,
        )
        started = await manager.start(goal="shutdown test")
        task_obj = manager._active
        assert task_obj is not None
        await asyncio.wait_for(started_event.wait(), timeout=1)
        await manager.shutdown()
        await wait_condition(lambda: source.closed)
        final = await manager.status(started["task_id"])
        assert final["state"] == STATE_STOPPED
        assert final["stop_reason"] == "shutdown"
        assert vision.active == 0
        assert listener.started == 1 and listener.stopped >= 1
        assert task_obj.worker is not None and task_obj.worker.done()
        assert manager._active is None
        await manager.shutdown()  # idempotent

    async def test_esc_cancels_vision_and_latches_stop(self, tmp_path):
        cfg = make_config(
            tmp_path, execute=True, vision_enabled=True, request_timeout_s=5.0
        )
        started_event = asyncio.Event()
        gate = asyncio.Event()
        source = FakeFrameSource(make_frame("A"))
        vision = FakeVisionClient(
            [
                VisionScriptItem(
                    reply={"action": "click", "x": 1, "y": 1},
                    started=started_event,
                    gate=gate,
                )
            ]
        )
        desktop = FakeDesktop()
        listener = FakeEscListener()
        manager = TaskManager(
            cfg,
            desktop=desktop,
            frame_source=source,
            vision_client=vision,
            esc_listener=listener,
        )
        started = await manager.start(goal="esc test")
        task_id = started["task_id"]
        await asyncio.wait_for(started_event.wait(), timeout=1)
        listener.press()
        final = await wait_terminal(manager, task_id)
        await wait_condition(lambda: source.closed)
        assert final["state"] == STATE_STOPPED
        assert final["stop_reason"] == "esc_stop"
        assert desktop.clicks == []
        assert desktop.emergency is True
        assert vision.active == 0
        blocked = await manager.start(goal="another")
        assert blocked["ok"] is False
        assert blocked["error"]["type"] == "EmergencyStopEngaged"


class TestVisionValidation:
    async def test_vision_disabled_rejected(self, tmp_path):
        cfg = make_config(tmp_path, execute=True, vision_enabled=False)
        manager = TaskManager(
            cfg,
            desktop=FakeDesktop(),
            frame_source=FakeFrameSource(make_frame("A")),
            vision_client=FakeVisionClient(),
        )
        result = await manager.start(goal="click save")
        assert result["ok"] is False
        assert result["error"]["type"] == "VisionUnavailable"

    async def test_vision_dry_run_no_capture_or_inference(self, tmp_path):
        cfg = make_config(tmp_path, execute=False, vision_enabled=True)
        source = FakeFrameSource(make_frame("A"))
        vision = FakeVisionClient()
        manager = TaskManager(
            cfg,
            desktop=FakeDesktop(),
            frame_source=source,
            vision_client=vision,
        )
        result = await manager.start(goal="preview only")
        assert result["ok"] is True
        assert result["dry_run"] is True
        final = await wait_terminal(manager, result["task_id"])
        assert final["state"] == STATE_COMPLETED
        assert final["stop_reason"] == "dry_run"
        assert final["step_count"] == 0
        assert source.capture_count == 0
        assert vision.requests == []
        assert "preview only" not in json.dumps(final)

    async def test_total_duration_limit(self, tmp_path):
        cfg = make_config(
            tmp_path,
            execute=True,
            vision_enabled=True,
            max_duration_s=0.05,
            request_timeout_s=5.0,
            poll_interval_s=0.01,
        )
        source = FakeFrameSource(make_frame("A"))
        vision = FakeVisionClient([VisionScriptItem(reply={"action": "done"}, delay=2.0)])
        desktop = FakeDesktop()
        manager = TaskManager(
            cfg, desktop=desktop, frame_source=source, vision_client=vision
        )
        started = await manager.start(goal="bounded")
        before = time.monotonic()
        final = await wait_terminal(manager, started["task_id"])
        assert time.monotonic() - before < 1.0
        await wait_condition(lambda: source.closed)
        assert final["state"] == STATE_FAILED
        assert final["stop_reason"] == "max_duration"
        assert vision.requests
        assert vision.requests[0]["timeout_s"] <= cfg.tkydive.max_duration_s
        assert vision.active == 0

    async def test_goal_validation(self, tmp_path):
        cfg = make_config(tmp_path, execute=True, vision_enabled=True)
        manager = TaskManager(
            cfg,
            desktop=FakeDesktop(),
            frame_source=FakeFrameSource(make_frame("A")),
            vision_client=FakeVisionClient(),
        )
        for bad in [123, "", "   ", "bad\x00goal", "x" * 2001]:
            result = await manager.start(goal=bad)
            assert result["ok"] is False, bad
            assert result["error"]["type"] == "ValidationError"

    async def test_openai_client_requires_explicit_config(self):
        disabled = OpenAICompatibleVisionClient(TkydiveVisionConfig())
        assert disabled.is_configured() is False
        enabled_empty = OpenAICompatibleVisionClient(
            TkydiveVisionConfig(enabled=True, base_url="", model="m")
        )
        assert enabled_empty.is_configured() is False
        bad_scheme = OpenAICompatibleVisionClient(
            TkydiveVisionConfig(enabled=True, base_url="ftp://local", model="m")
        )
        assert bad_scheme.is_configured() is False
        configured = OpenAICompatibleVisionClient(
            TkydiveVisionConfig(
                enabled=True, base_url="http://127.0.0.1:9/v1", model="fake"
            )
        )
        assert configured.is_configured() is True
        import pytest

        with pytest.raises(VisionError) as info:
            await disabled.decide(
                goal="g",
                frame=make_frame("A"),
                screen_size=(100, 100),
                timeout_s=1.0,
            )
        assert "not configured" in str(info.value)
