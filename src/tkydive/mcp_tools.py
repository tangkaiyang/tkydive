"""MCP tool surface for tkydive: task-only operations.

Only six task operations are exposed. UCC's raw input tools are intentionally
not registered here so callers cannot bypass the scheduler queue.
"""

from __future__ import annotations

from typing import Any

from tkydive.manager import TaskManager
from universal_computer.logging import redact_text

TASK_TOOL_NAMES = [
    "tkydive.start",
    "tkydive.status",
    "tkydive.pause",
    "tkydive.resume",
    "tkydive.stop",
    "tkydive.update",
]

_ALLOWED_ARGUMENT_KEYS = {
    "tkydive.start": {"actions", "goal"},
    "tkydive.update": {"task_id", "actions", "goal"},
    "tkydive.status": {"task_id"},
    "tkydive.pause": {"task_id"},
    "tkydive.resume": {"task_id"},
    "tkydive.stop": {"task_id"},
}


def _raw_validation_error(name: str, arguments: Any) -> dict | None:
    """Validate raw MCP arguments strictly before FastMCP coerces/drops them."""
    if not isinstance(arguments, dict):
        return {
            "ok": False,
            "error": {"type": "ValidationError", "message": "arguments must be an object"},
        }
    allowed = _ALLOWED_ARGUMENT_KEYS.get(name)
    if allowed is None:
        return {"ok": False, "error": {"type": "TaskNotFound", "message": "unknown tool"}}
    extra = sorted(str(key)[:40] for key in arguments if key not in allowed)
    if extra:
        return {
            "ok": False,
            "error": {
                "type": "ValidationError",
                "message": "unexpected argument(s): " + ", ".join(extra),
            },
        }
    if name != "tkydive.start" and "task_id" not in arguments:
        return {
            "ok": False,
            "error": {"type": "ValidationError", "message": "missing required argument: task_id"},
        }
    if "task_id" in arguments and not isinstance(arguments["task_id"], str):
        return {
            "ok": False,
            "error": {"type": "ValidationError", "message": "task_id must be a string"},
        }
    if "goal" in arguments and arguments["goal"] is not None and not isinstance(arguments["goal"], str):
        return {
            "ok": False,
            "error": {"type": "ValidationError", "message": "goal must be a string"},
        }
    if "actions" in arguments and arguments["actions"] is not None:
        actions = arguments["actions"]
        if not isinstance(actions, list):
            return {
                "ok": False,
                "error": {"type": "ValidationError", "message": "actions must be a list"},
            }
        if any(not isinstance(item, dict) for item in actions):
            return {
                "ok": False,
                "error": {
                    "type": "ValidationError",
                    "message": "each action must be an object",
                },
            }
    return None


def install_argument_guard(app: Any) -> None:
    """Reject unknown top-level MCP arguments instead of silently dropping them."""
    original_call_tool = app.call_tool

    async def guarded_call_tool(
        name: str, arguments: dict[str, Any], context: Any = None
    ) -> Any:
        error = _raw_validation_error(name, arguments)
        if error is not None:
            tool = app._tool_manager.get_tool(name) if hasattr(app, "_tool_manager") else None
            if tool is not None:
                return tool.fn_metadata.convert_result(error)
            return error
        if context is None:
            return await original_call_tool(name, arguments)
        return await original_call_tool(name, arguments, context)

    app.call_tool = guarded_call_tool  # type: ignore[method-assign]


def _unexpected_error(exc: Exception) -> dict:
    return {
        "ok": False,
        "error": {
            "type": type(exc).__name__,
            "message": redact_text(str(exc))[:300] or "unexpected error",
        },
    }


def register_task_tools(app: Any, manager: TaskManager) -> None:
    @app.tool(
        name="tkydive.start",
        description=(
            "Start a desktop task asynchronously and immediately return its task ID. "
            "Provide either a bounded structured actions list (click/type/press/wait) "
            "or a text goal for explicit vision mode. Default mode is side-effect-free "
            "dry-run; real input requires local configuration opt-in."
        ),
    )
    async def start(
        actions: list[dict[str, Any]] | None = None,
        goal: str | None = None,
    ) -> dict:
        try:
            return await manager.start(actions=actions, goal=goal)
        except Exception as exc:  # noqa: BLE001
            return _unexpected_error(exc)

    @app.tool(
        name="tkydive.status",
        description=(
            "Report a task's state, executed step count, active elapsed time, bounded "
            "history and a diagnosable stop reason. IDs of finished tasks remain "
            "readable only from bounded history and cannot affect newer tasks."
        ),
    )
    async def status(task_id: str) -> dict:
        try:
            return await manager.status(task_id)
        except Exception as exc:  # noqa: BLE001
            return _unexpected_error(exc)

    @app.tool(
        name="tkydive.pause",
        description=(
            "Pause the identified task before its next action and invalidate any "
            "in-flight planning result. Already-sent input cannot be undone."
        ),
    )
    async def pause(task_id: str) -> dict:
        try:
            return await manager.pause(task_id)
        except Exception as exc:  # noqa: BLE001
            return _unexpected_error(exc)

    @app.tool(
        name="tkydive.resume",
        description="Resume a paused task from its current pending plan or goal.",
    )
    async def resume(task_id: str) -> dict:
        try:
            return await manager.resume(task_id)
        except Exception as exc:  # noqa: BLE001
            return _unexpected_error(exc)

    @app.tool(
        name="tkydive.stop",
        description=(
            "Stop the identified task, cancel background/waiting work and return its "
            "final status. Emergency stops are never reset automatically."
        ),
    )
    async def stop(task_id: str) -> dict:
        try:
            return await manager.stop(task_id)
        except Exception as exc:  # noqa: BLE001
            return _unexpected_error(exc)

    @app.tool(
        name="tkydive.update",
        description=(
            "While the identified task is paused, replace its unexecuted action plan "
            "or vision goal. The previous pending plan/goal is discarded and stale "
            "in-flight results are invalidated."
        ),
    )
    async def update(
        task_id: str,
        actions: list[dict[str, Any]] | None = None,
        goal: str | None = None,
    ) -> dict:
        try:
            return await manager.update(task_id, actions=actions, goal=goal)
        except Exception as exc:  # noqa: BLE001
            return _unexpected_error(exc)
