"""Desktop, frame-source and emergency-stop adapters for tkydive.

The engine wrapper reuses UCC's native locating, input, security policy,
verification and emergency-stop primitives. Frames for vision mode stay in
memory only; nothing is written to disk.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import os
import sys
import threading
import webbrowser
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol

from tkydive.models import ClickAction, WaitCondition
from universal_computer.core.engine import ComputerControlEngine
from universal_computer.logging import get_logger, redact_text

logger = get_logger("tkydive.desktop")


@dataclass(slots=True)
class Frame:
    """An in-memory screenshot frame. Never log or serialize ``data``."""

    digest: str
    width: int
    height: int
    data: bytes

    @property
    def key(self) -> tuple[str, int, int]:
        return (self.digest, self.width, self.height)

    def to_data_url(self) -> str:
        import base64  # noqa: PLC0415

        return "data:image/png;base64," + base64.b64encode(self.data).decode("ascii")

    def __repr__(self) -> str:
        return f"Frame(width={self.width}, height={self.height}, bytes={len(self.data)})"


def make_frame(label: str, width: int = 1280, height: int = 800) -> Frame:
    """Create a deterministic in-memory frame for offline tests/rehearsal."""
    data = f"fake-frame:{label}".encode()
    digest = hashlib.sha256(data).hexdigest()
    return Frame(digest=digest, width=width, height=height, data=data)


def frame_from_image(image: Any) -> Frame:
    """Convert a captured PIL image to an in-memory PNG frame."""
    rgb = image.convert("RGB")
    width, height = rgb.size
    raw = rgb.tobytes()
    digest = hashlib.sha256(f"{width}x{height}:".encode() + raw).hexdigest()
    buffer = io.BytesIO()
    rgb.save(buffer, format="PNG")
    return Frame(digest=digest, width=width, height=height, data=buffer.getvalue())


def _outcome(success: bool, error: str | None = None, **extra: Any) -> dict:
    payload: dict[str, Any] = {"success": bool(success), "error": error}
    payload.update(extra)
    return payload


def open_url_in_system_browser(url: str) -> bool:
    """Ask the OS default browser to open a validated URL without a shell."""
    if sys.platform == "win32":
        startfile = getattr(os, "startfile", None)
        if startfile is not None:
            startfile(url)
            return True
    return bool(webbrowser.open(url, new=2, autoraise=False))


class Desktop(Protocol):
    """Minimal side-effecting surface used by the scheduler."""

    def screen_size(self) -> tuple[int, int] | None: ...

    async def click(self, action: ClickAction) -> dict: ...

    async def type_text(self, text: str) -> dict: ...

    async def press(self, key: str) -> dict: ...

    async def wait_for(self, condition: WaitCondition, timeout_s: float) -> dict: ...

    async def open_url(self, url: str) -> dict: ...

    def emergency_stop_triggered(self) -> bool: ...

    def emergency_stop_reason(self) -> str: ...

    def trigger_emergency_stop(self, reason: str) -> None: ...


class EngineDesktop:
    """Desktop adapter backed by the existing UCC engine."""

    def __init__(self, engine: ComputerControlEngine) -> None:
        self.engine = engine

    def screen_size(self) -> tuple[int, int] | None:
        from universal_computer.backends.base import Cap  # noqa: PLC0415

        try:
            backend = self.engine.backend_manager.select(Cap.SCREENSHOT)
            info = backend.get_screen_info()
        except Exception:  # noqa: BLE001 - geometry unavailable
            return None
        if not info or not info.width or not info.height:
            return None
        return int(info.width), int(info.height)

    @staticmethod
    def _from_result(result: Any) -> dict:
        success = bool(getattr(result, "success", False))
        error = getattr(result, "error", None)
        if error is not None:
            error = redact_text(str(error))
        return _outcome(success, error)

    async def click(self, action: ClickAction) -> dict:
        target: Any = (
            {"x": action.x, "y": action.y}
            if action.x is not None and action.y is not None
            else action.text
        )
        result = await self.engine.click(target)
        return self._from_result(result)

    async def type_text(self, text: str) -> dict:
        result = await self.engine.type(text)
        return self._from_result(result)

    async def press(self, key: str) -> dict:
        result = await self.engine.press(key)
        return self._from_result(result)

    async def wait_for(self, condition: WaitCondition, timeout_s: float) -> dict:
        from tkydive.models import (  # noqa: PLC0415
            ChangeCondition,
            TextCondition,
            WindowCondition,
        )

        if isinstance(condition, TextCondition):
            expectation, value = "text", condition.text
        elif isinstance(condition, WindowCondition):
            expectation, value = "window", condition.title
        elif isinstance(condition, ChangeCondition):
            expectation, value = "any_change", None
        else:  # pragma: no cover - strict model prevents this
            return _outcome(False, "unsupported wait condition")
        result = await self.engine.wait_for(expectation, value=value, timeout_s=timeout_s)
        success = bool(result.get("success"))
        error = None if success else redact_text(str(result.get("detail") or "wait timed out"))
        return _outcome(success, error)

    async def open_url(self, url: str) -> dict:
        if self.emergency_stop_triggered():
            return _outcome(False, "emergency stop is engaged")
        try:
            opened = await asyncio.to_thread(open_url_in_system_browser, url)
        except Exception as exc:  # noqa: BLE001 - never echo the URL
            return _outcome(
                False, f"failed to open URL in default browser: {type(exc).__name__}"
            )
        if not opened:
            return _outcome(False, "default browser did not accept the URL")
        return _outcome(True)

    def emergency_stop_triggered(self) -> bool:
        return bool(self.engine.stop.triggered)

    def emergency_stop_reason(self) -> str:
        return redact_text(str(self.engine.stop.reason or ""))

    def trigger_emergency_stop(self, reason: str) -> None:
        self.engine.stop.trigger(reason)


class FakeDesktop:
    """Recording fake desktop for offline tests and rehearsals."""

    def __init__(self, screen_width: int = 1280, screen_height: int = 800) -> None:
        self.screen_width = screen_width
        self.screen_height = screen_height
        self.clicks: list[tuple[int, int] | str] = []
        self.typed: list[str] = []
        self.pressed: list[str] = []
        self.waits: list[tuple[str, str | None, float]] = []
        self.opened_urls: list[str] = []
        self.emergency = False
        self.emergency_reason = ""
        self.on_action: Callable[[str], Any] | None = None
        self.fail_actions: list[str] = []
        self.satisfied_conditions: set[str] = {"text", "window", "change"}

    async def _hook(self, name: str) -> None:
        if self.on_action is not None:
            result = self.on_action(name)
            if asyncio.iscoroutine(result):
                await result

    def _take_failure(self, name: str) -> str | None:
        if name in self.fail_actions:
            self.fail_actions.remove(name)
            return f"simulated {name} failure"
        return None

    def screen_size(self) -> tuple[int, int] | None:
        return (self.screen_width, self.screen_height)

    async def click(self, action: ClickAction) -> dict:
        await self._hook("click")
        failure = self._take_failure("click")
        if failure:
            return _outcome(False, failure)
        if action.x is not None and action.y is not None:
            self.clicks.append((action.x, action.y))
        else:
            self.clicks.append(action.text or "")
        return _outcome(True)

    async def type_text(self, text: str) -> dict:
        await self._hook("type")
        failure = self._take_failure("type")
        if failure:
            return _outcome(False, failure)
        self.typed.append(text)
        return _outcome(True)

    async def press(self, key: str) -> dict:
        await self._hook("press")
        failure = self._take_failure("press")
        if failure:
            return _outcome(False, failure)
        self.pressed.append(key)
        return _outcome(True)

    async def wait_for(self, condition: WaitCondition, timeout_s: float) -> dict:
        await self._hook("wait")
        failure = self._take_failure("wait")
        if failure:
            return _outcome(False, failure)
        kind = condition.kind
        value = getattr(condition, "text", None) or getattr(condition, "title", None)
        self.waits.append((kind, value, timeout_s))
        if kind in self.satisfied_conditions:
            return _outcome(True)
        return _outcome(False, "wait timed out")

    async def open_url(self, url: str) -> dict:
        await self._hook("open_url")
        failure = self._take_failure("open_url")
        if failure:
            return _outcome(False, failure)
        self.opened_urls.append(url)
        return _outcome(True)

    def emergency_stop_triggered(self) -> bool:
        return self.emergency

    def emergency_stop_reason(self) -> str:
        return self.emergency_reason

    def trigger_emergency_stop(self, reason: str) -> None:
        self.emergency = True
        self.emergency_reason = reason


class DryRunDesktop:
    """Screen-size-only desktop used by the default no-side-effect preview."""

    def __init__(self, screen_width: int, screen_height: int) -> None:
        self.screen_width = screen_width
        self.screen_height = screen_height

    def screen_size(self) -> tuple[int, int] | None:
        return (self.screen_width, self.screen_height)

    @staticmethod
    def _blocked() -> dict:
        return _outcome(False, "dry-run desktop cannot execute inputs")

    async def click(self, action: ClickAction) -> dict:
        return self._blocked()

    async def type_text(self, text: str) -> dict:
        return self._blocked()

    async def press(self, key: str) -> dict:
        return self._blocked()

    async def wait_for(self, condition: WaitCondition, timeout_s: float) -> dict:
        return self._blocked()

    async def open_url(self, url: str) -> dict:
        return self._blocked()

    def emergency_stop_triggered(self) -> bool:
        return False

    def emergency_stop_reason(self) -> str:
        return ""

    def trigger_emergency_stop(self, reason: str) -> None:
        return None


class FrameSource(Protocol):
    async def capture(self) -> Frame | None: ...

    async def close(self) -> None: ...


class EngineFrameSource:
    """In-memory screen capture using UCC's screenshot backend (no disk)."""

    def __init__(self, engine: ComputerControlEngine) -> None:
        self.engine = engine

    async def capture(self) -> Frame | None:
        from universal_computer.backends.base import Cap  # noqa: PLC0415

        backend = self.engine.backend_manager.select(Cap.SCREENSHOT)
        image = await asyncio.to_thread(backend.take_screenshot)
        return await asyncio.to_thread(frame_from_image, image)

    async def close(self) -> None:
        return None


class FakeFrameSource:
    """Programmable in-memory frame source for offline vision tests."""

    def __init__(self, initial: Frame | None = None) -> None:
        self.current = initial
        self.capture_count = 0
        self.closed = False

    def set_frame(self, frame: Frame | None) -> None:
        self.current = frame

    async def capture(self) -> Frame | None:
        self.capture_count += 1
        return self.current

    async def close(self) -> None:
        self.closed = True


class EscListener(Protocol):
    def start(self, callback: Callable[[], None]) -> None: ...

    def stop(self) -> None: ...


class NullEscListener:
    def start(self, callback: Callable[[], None]) -> None:
        return None

    def stop(self) -> None:
        return None


class WindowsEscListener:
    """Poll the physical Esc key on Windows and invoke ``callback`` once per press.

    It only reads key state with ``GetAsyncKeyState`` and never injects input.
    The callback is expected to engage UCC's emergency stop; the stop is never
    reset automatically.
    """

    VK_ESCAPE = 0x1B

    def __init__(self, interval_s: float = 0.05) -> None:
        self.interval_s = interval_s
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self, callback: Callable[[], None]) -> None:
        if sys.platform != "win32":  # pragma: no cover - platform guard
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run, args=(callback,), daemon=True, name="tkydive-esc"
        )
        self._thread.start()

    def _run(self, callback: Callable[[], None]) -> None:
        try:
            import ctypes  # noqa: PLC0415

            user32 = ctypes.windll.user32
        except Exception:  # pragma: no cover - non-Windows / import failure
            return
        was_down = False
        while not self._stop.wait(self.interval_s):
            try:
                pressed = bool(user32.GetAsyncKeyState(self.VK_ESCAPE) & 0x8000)
            except Exception:  # pragma: no cover - defensive
                return
            if pressed and not was_down:
                try:
                    callback()
                except Exception:  # noqa: BLE001 - listener must never crash
                    logger.error("Esc callback failed")
            was_down = pressed

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=1.0)
            self._thread = None

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()


def detect_screen_size(fallback_width: int, fallback_height: int) -> tuple[int, int]:
    """Query virtual-desktop bounds without capturing a screenshot."""
    try:
        from universal_computer.backends.screenshot import get_virtual_screen_bounds  # noqa: PLC0415

        _x, _y, width, height = get_virtual_screen_bounds()
        if width > 0 and height > 0:
            return int(width), int(height)
    except Exception:  # noqa: BLE001 - headless fallback
        pass
    return fallback_width, fallback_height
