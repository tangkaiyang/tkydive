"""tkydive: queued desktop automation with explicit dry-run defaults."""

from __future__ import annotations

from tkydive.manager import (
    STATE_COMPLETED,
    STATE_FAILED,
    STATE_PAUSED,
    STATE_RUNNING,
    STATE_STOPPED,
    TaskManager,
)
from tkydive.server import build_task_manager, create_tkydive_app

__version__ = "0.1.0"

__all__ = [
    "STATE_COMPLETED",
    "STATE_FAILED",
    "STATE_PAUSED",
    "STATE_RUNNING",
    "STATE_STOPPED",
    "TaskManager",
    "__version__",
    "build_task_manager",
    "create_tkydive_app",
]
