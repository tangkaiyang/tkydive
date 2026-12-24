"""Offline mocks for tkydive tests: fake vision, Esc listener, config helper."""

from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from universal_computer.config import AppConfig, load_config


def make_config(
    home: Path,
    *,
    execute: bool = False,
    fake_desktop: bool = True,
    vision_enabled: bool = False,
    max_steps: int = 20,
    max_duration_s: float = 120.0,
    wait_max_s: float = 60.0,
    max_history: int = 20,
    request_timeout_s: float = 5.0,
    poll_interval_s: float = 0.01,
    max_tokens: int | None = None,
    max_consecutive_stale: int | None = None,
    max_frame_wait_s: float | None = None,
    screen_width: int = 1280,
    screen_height: int = 800,
) -> AppConfig:
    cfg = load_config()
    cfg.persistence.home = str(home)
    cfg.logging.console = False
    cfg.engine.duplicate_window_ms = 0
    cfg.engine.observation_cache_ms = 0
    cfg.engine.verify_actions = False
    cfg.security.mode = "permissive"
    cfg.tkydive.execute = execute
    cfg.tkydive.fake_desktop = fake_desktop
    cfg.tkydive.max_steps = max_steps
    cfg.tkydive.max_duration_s = max_duration_s
    cfg.tkydive.wait_max_s = wait_max_s
    cfg.tkydive.max_history = max_history
    cfg.tkydive.screen_width = screen_width
    cfg.tkydive.screen_height = screen_height
    cfg.tkydive.vision.enabled = vision_enabled
    if vision_enabled:
        cfg.tkydive.vision.base_url = "http://127.0.0.1:9/v1"
        cfg.tkydive.vision.model = "fake-vision"
    cfg.tkydive.vision.request_timeout_s = request_timeout_s
    cfg.tkydive.vision.poll_interval_s = poll_interval_s
    if max_tokens is not None:
        cfg.tkydive.vision.max_tokens = max_tokens
    if max_consecutive_stale is not None:
        cfg.tkydive.vision.max_consecutive_stale = max_consecutive_stale
    if max_frame_wait_s is not None:
        cfg.tkydive.vision.max_frame_wait_s = max_frame_wait_s
    return cfg


@dataclass
class VisionScriptItem:
    reply: Any = None
    delay: float = 0.0
    started: asyncio.Event | None = None
    gate: asyncio.Event | None = None
    exception: BaseException | None = None


class FakeVisionClient:
    """Scripted vision client; never touches the network or reads keys."""

    def __init__(
        self,
        script: list[VisionScriptItem] | None = None,
        *,
        default_reply: Any = None,
        configured: bool = True,
    ) -> None:
        self.script: deque[VisionScriptItem] = deque(script or [])
        self.default_reply = default_reply if default_reply is not None else {"action": "done"}
        self.configured = configured
        self.requests: list[dict[str, Any]] = []
        self.active = 0
        self.max_active = 0

    def is_configured(self) -> bool:
        return self.configured

    async def decide(
        self,
        *,
        goal: str,
        frame: Any,
        screen_size: tuple[int, int],
        timeout_s: float,
        step_count: int = 0,
        last_action: str | None = None,
    ) -> Any:
        self.requests.append(
            {
                "goal": goal,
                "frame_key": frame.key,
                "screen_size": screen_size,
                "timeout_s": timeout_s,
                "step_count": step_count,
                "last_action": last_action,
            }
        )
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        item = self.script.popleft() if self.script else VisionScriptItem(reply=self.default_reply)
        try:
            if item.started is not None:
                item.started.set()
            if item.gate is not None:
                await item.gate.wait()
            if item.delay:
                await asyncio.sleep(item.delay)
            if item.exception is not None:
                raise item.exception
            reply = item.reply if item.reply is not None else self.default_reply
            if isinstance(reply, Exception):
                raise reply
            return reply
        finally:
            self.active -= 1


class FakeEscListener:
    """Programmable Esc listener; ``press()`` invokes the registered callback."""

    def __init__(self) -> None:
        self.callback: Any = None
        self.started = 0
        self.stopped = 0

    def start(self, callback: Any) -> None:
        self.callback = callback
        self.started += 1

    def stop(self) -> None:
        self.stopped += 1
        self.callback = None

    def press(self) -> None:
        if self.callback is not None:
            self.callback()
