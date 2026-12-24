"""Integration tests: real tkydive MCP server over stdio with fake desktop.

No real screen capture, input injection or network access occurs because the
server is launched with ``UCC_TKYDIVE__FAKE_DESKTOP=true`` and dry-run defaults.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

PROJECT_ROOT = Path(__file__).resolve().parents[2]
SRC = PROJECT_ROOT / "src"
EXPECTED_TOOLS = {
    "tkydive.start",
    "tkydive.status",
    "tkydive.pause",
    "tkydive.resume",
    "tkydive.stop",
    "tkydive.update",
}

pytestmark = pytest.mark.timeout(90)


def _server_env(tmp_path: Path, **overrides: str) -> dict:
    env = {k: v for k, v in os.environ.items() if not k.startswith("UCC_")}
    env["UCC_HOME"] = str(tmp_path / "tkydive-it-home")
    env["UCC_LOGGING__CONSOLE"] = "false"
    env["UCC_TKYDIVE__EXECUTE"] = "false"
    env["UCC_TKYDIVE__FAKE_DESKTOP"] = "true"
    env["PYTHONPATH"] = str(SRC) + os.pathsep + env.get("PYTHONPATH", "")
    env.update(overrides)
    return env


async def _with_session(tmp_path: Path, body, **env_overrides: str):
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "tkydive"],
        env=_server_env(tmp_path, **env_overrides),
        cwd=str(PROJECT_ROOT),
    )
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            await body(session)


def _payload(result) -> dict:
    return json.loads(result.content[0].text)


def _input_schema(tool) -> dict:
    schema = getattr(tool, "input_schema", None)
    if schema is None:
        schema = getattr(tool, "inputSchema", None)
    assert schema is not None, f"{tool.name} has no input schema"
    return schema


async def _poll_terminal(session: ClientSession, task_id: str, timeout: float = 5.0) -> dict:
    deadline = asyncio.get_event_loop().time() + timeout
    last: dict = {}
    while asyncio.get_event_loop().time() < deadline:
        raw = await session.call_tool("tkydive.status", {"task_id": task_id})
        last = _payload(raw)
        if last.get("ok") and last.get("state") in {"completed", "failed", "stopped"}:
            return last
        await asyncio.sleep(0.02)
    raise AssertionError(f"task did not finish: {last}")


class TestTkydiveStdio:
    async def test_list_tools_and_dry_run_preview(self, tmp_path):
        async def check(session: ClientSession):
            tools = await session.list_tools()
            names = {tool.name for tool in tools.tools}
            assert names == EXPECTED_TOOLS
            assert not any(name.startswith("computer.") for name in names)
            for tool in tools.tools:
                assert tool.description
                assert _input_schema(tool)["type"] == "object"

            secret = "stdio-secret-body"
            started = _payload(
                await session.call_tool(
                    "tkydive.start",
                    {
                        "actions": [
                            {"action": "click", "x": 10, "y": 20},
                            {"action": "type", "text": secret},
                            {"action": "press", "key": "enter"},
                            {"action": "wait", "seconds": 0.01},
                        ]
                    },
                )
            )
            assert started["ok"] is True
            assert started["dry_run"] is True
            assert started["task_id"]
            final = await _poll_terminal(session, started["task_id"])
            assert final["state"] == "completed"
            assert final["stop_reason"] == "dry_run"
            assert final["step_count"] == 4
            assert [h["action"] for h in final["history"]] == [
                "click",
                "type",
                "press",
                "wait",
            ]
            serialized = json.dumps(final)
            assert secret not in serialized

            # Invalid arguments and actions are rejected without crashing.
            invalid_calls = [
                ("tkydive.start", {"actions": [{"action": "click", "x": 9999, "y": 0}]}),
                ("tkydive.start", {"actions": [{"action": "click", "x": "1", "y": 0}]}),
                (
                    "tkydive.start",
                    {"actions": [{"action": "type", "text": secret, "extra": 1}]},
                ),
                (
                    "tkydive.start",
                    {"actions": [{"action": "run_command", "command": "calc"}]},
                ),
                ("tkydive.start", {"actions": [], "bogus": 1}),
                ("tkydive.status", {"task_id": "task-1", "bogus": True}),
                ("tkydive.status", {"task_id": 123}),
            ]
            for tool_name, args in invalid_calls:
                payload = _payload(await session.call_tool(tool_name, args))
                assert payload["ok"] is False, (tool_name, args)
                assert secret not in json.dumps(payload)
            goal = _payload(await session.call_tool("tkydive.start", {"goal": "click save"}))
            assert goal["ok"] is False
            assert goal["error"]["type"] == "VisionUnavailable"
            unknown = _payload(await session.call_tool("tkydive.status", {"task_id": "task-999"}))
            assert unknown["ok"] is False

        await _with_session(tmp_path, check)

    async def test_control_flow_busy_pause_update_resume_stop(self, tmp_path):
        async def check(session: ClientSession):
            started = _payload(
                await session.call_tool(
                    "tkydive.start",
                    {"actions": [{"action": "wait", "seconds": 5}, {"action": "click", "x": 1, "y": 1}]},
                )
            )
            assert started["ok"] is True
            task_id = started["task_id"]
            busy = _payload(
                await session.call_tool(
                    "tkydive.start", {"actions": [{"action": "click", "x": 2, "y": 2}]}
                )
            )
            assert busy["ok"] is False and busy["error"]["type"] == "BusyError"
            paused = _payload(await session.call_tool("tkydive.pause", {"task_id": task_id}))
            assert paused["ok"] is True and paused["state"] == "paused"
            await asyncio.sleep(0.05)
            updated = _payload(
                await session.call_tool(
                    "tkydive.update",
                    {"task_id": task_id, "actions": [{"action": "click", "x": 10, "y": 20}]},
                )
            )
            assert updated["ok"] is True and updated["state"] == "paused"
            resumed = _payload(await session.call_tool("tkydive.resume", {"task_id": task_id}))
            assert resumed["ok"] is True
            final = await _poll_terminal(session, task_id)
            assert final["state"] == "completed"
            assert final["step_count"] == 1
            assert final["history"][-1]["summary"] == "click(10,20)"

            second = _payload(
                await session.call_tool(
                    "tkydive.start",
                    {"actions": [{"action": "wait", "seconds": 5}, {"action": "click", "x": 1, "y": 1}]},
                )
            )
            assert second["ok"] is True
            await asyncio.sleep(0.05)
            stopped = _payload(
                await session.call_tool("tkydive.stop", {"task_id": second["task_id"]})
            )
            assert stopped["ok"] is True
            assert stopped["state"] == "stopped"
            assert stopped["stop_reason"] == "user_stop"
            old = _payload(await session.call_tool("tkydive.pause", {"task_id": task_id}))
            assert old["ok"] is False and old["error"]["type"] == "TaskNotActive"

        await _with_session(tmp_path, check, UCC_TKYDIVE__EXECUTE="true")

    async def test_installed_console_entrypoint(self, tmp_path):
        import shutil
        import subprocess

        console = Path(sys.executable).with_name("tkydive.exe" if os.name == "nt" else "tkydive")
        if not console.is_file():
            console = shutil.which("tkydive")
            if console is None:
                pytest.skip("tkydive console entrypoint is not installed")
        proc = subprocess.run(
            [console, "--version"],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
            env=_server_env(tmp_path),
        )
        assert proc.returncode == 0, proc.stderr
        assert "tkydive" in proc.stdout

    async def test_open_url_dry_run_and_description(self, tmp_path):
        async def check(session: ClientSession):
            tools = await session.list_tools()
            start_tool = next(tool for tool in tools.tools if tool.name == "tkydive.start")
            description = start_tool.description or ""
            assert "open_url" in description
            assert '"action": "open_url"' in description
            assert "https://example.com/path" in description
            assert "navigation was requested" in description
            assert "not that the page loaded" in description
            status_tool = next(tool for tool in tools.tools if tool.name == "tkydive.status")
            status_description = status_tool.description or ""
            assert "phase" in status_description
            assert "no_progress_s" in status_description
            assert "stale_streak" in status_description

            url = "https://example.com/secret-stdio-path?token=hidden"
            started = _payload(
                await session.call_tool(
                    "tkydive.start",
                    {"actions": [{"action": "open_url", "url": url}]},
                )
            )
            assert started["ok"] is True
            assert started["dry_run"] is True
            assert url not in json.dumps(started)
            final = await _poll_terminal(session, started["task_id"])
            assert final["state"] == "completed"
            assert final["stop_reason"] == "dry_run"
            assert final["step_count"] == 1
            assert final["history"][0]["action"] == "open_url"
            assert final["history"][0]["summary"] == "open_url"
            assert url not in json.dumps(final)
            assert "secret-stdio-path" not in json.dumps(final)

            bad = _payload(
                await session.call_tool(
                    "tkydive.start",
                    {
                        "actions": [
                            {
                                "action": "open_url",
                                "url": "https://user:pass@example.com/secret-path",
                            }
                        ]
                    },
                )
            )
            assert bad["ok"] is False
            assert bad["error"]["type"] == "ValidationError"
            assert "secret-path" not in json.dumps(bad)
            assert "example.com" not in json.dumps(bad)

        await _with_session(tmp_path, check)
