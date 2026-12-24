"""Restricted OpenAI-compatible vision client for tkydive.

The client is only used when vision mode is explicitly enabled in local
configuration with a concrete local endpoint. Screenshots are sent from
memory; API keys are read from the named environment variable at request time
and never logged. Model replies are parsed elsewhere against the strict
action whitelist.
"""

from __future__ import annotations

import asyncio
import os
from typing import Any, Protocol

from tkydive.desktop import Frame
from universal_computer.config import TkydiveVisionConfig
from universal_computer.logging import get_logger

logger = get_logger("tkydive.vision")

_VISION_PROMPT = """You are controlling a Windows desktop step by step.
Goal: {goal}
Screen size: {width}x{height} pixels, origin at top-left.
Executed steps so far: {step_count}
Previous action kind: {last_action}
Use these only to tell apart similar screens (for example after pressing Enter);
do not repeat an action that already took effect.
Reply with ONLY one JSON object and no markdown. Choose exactly one of:
- {{"action": "click", "x": <int>, "y": <int>}}
- {{"action": "type", "text": "<short text>"}}
- {{"action": "press", "key": "<allowed key name>"}}
- {{"action": "wait", "seconds": <number>}}
- {{"action": "done"}}
Never invent other keys or actions. Use done when the goal is complete."""


def build_vision_prompt(
    *,
    goal: str,
    width: int,
    height: int,
    step_count: int = 0,
    last_action: str | None = None,
) -> str:
    """Render the prompt with safe context (never includes typed input text)."""
    previous = "".join(
        ch for ch in str(last_action or "none") if ch.isascii() and (ch.isalnum() or ch == "_")
    )[:24] or "none"
    try:
        steps = max(0, int(step_count))
    except (TypeError, ValueError):
        steps = 0
    return _VISION_PROMPT.format(
        goal=goal,
        width=width,
        height=height,
        step_count=steps,
        last_action=previous,
    )


class VisionError(RuntimeError):
    """A sanitized vision failure (never carries keys, frames or raw bodies)."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class VisionClient(Protocol):
    async def decide(
        self,
        *,
        goal: str,
        frame: Frame,
        screen_size: tuple[int, int],
        timeout_s: float,
        step_count: int = 0,
        last_action: str | None = None,
    ) -> str | dict: ...


class OpenAICompatibleVisionClient:
    """Minimal client for an explicitly configured OpenAI-compatible endpoint."""

    def __init__(self, config: TkydiveVisionConfig) -> None:
        self.config = config

    def is_configured(self) -> bool:
        base_url = self.config.base_url.strip().lower()
        return bool(
            self.config.enabled
            and base_url.startswith(("http://", "https://"))
            and self.config.model.strip()
        )

    async def decide(
        self,
        *,
        goal: str,
        frame: Frame,
        screen_size: tuple[int, int],
        timeout_s: float,
        step_count: int = 0,
        last_action: str | None = None,
    ) -> str:
        if not self.is_configured():
            raise VisionError("vision endpoint is not configured")
        try:
            import httpx  # noqa: PLC0415
        except ImportError as exc:
            raise VisionError("httpx is not installed") from exc
        prompt = build_vision_prompt(
            goal=goal,
            width=screen_size[0],
            height=screen_size[1],
            step_count=step_count,
            last_action=last_action,
        )
        data_url = await asyncio.to_thread(frame.to_data_url)
        payload: dict[str, Any] = {
            "model": self.config.model,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": prompt},
                        {"type": "image_url", "image_url": {"url": data_url}},
                    ],
                }
            ],
            "max_tokens": self.config.max_tokens,
            "temperature": 0.0,
        }
        headers: dict[str, str] = {"Content-Type": "application/json"}
        api_key = os.environ.get(self.config.api_key_env, "")
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        url = f"{self.config.base_url.rstrip('/')}/chat/completions"
        try:
            async with httpx.AsyncClient(timeout=timeout_s) as client:
                response = await client.post(url, headers=headers, json=payload)
        except Exception as exc:  # noqa: BLE001 - sanitize network failures
            raise VisionError(f"vision request failed: {type(exc).__name__}") from None
        if response.status_code >= 400:
            raise VisionError(f"vision request failed: HTTP {response.status_code}")
        try:
            body = response.json()
            content = body["choices"][0]["message"]["content"]
        except Exception:  # noqa: BLE001 - unexpected response shape
            raise VisionError("vision response had an unexpected shape") from None
        if not isinstance(content, str):
            raise VisionError("vision response content was not text")
        return content
