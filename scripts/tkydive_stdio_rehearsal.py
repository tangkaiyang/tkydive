"""Real MCP stdio rehearsal for tkydive using a fake desktop (dry-run only).

Run with::

    .venv/Scripts/python.exe scripts/tkydive_stdio_rehearsal.py

The script boots the real ``tkydive`` MCP server over stdio with
``UCC_TKYDIVE__FAKE_DESKTOP=true``, lists tools, starts an action batch in the
default dry-run mode and polls until completion. It never captures a real
screenshot, injects input, reads API keys or touches the network.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _payload(result) -> dict:
    return json.loads(result.content[0].text)


async def _run() -> int:
    with tempfile.TemporaryDirectory(prefix="tkydive-rehearsal-") as home:
        # Isolate from host UCC_* environment overrides so local config cannot
        # accidentally enable real execution or persistence during rehearsal.
        env = {k: v for k, v in os.environ.items() if not k.startswith("UCC_")}
        env["UCC_HOME"] = home
        env["UCC_LOGGING__CONSOLE"] = "false"
        env["UCC_TKYDIVE__EXECUTE"] = "false"
        env["UCC_TKYDIVE__FAKE_DESKTOP"] = "true"
        env["PYTHONPATH"] = str(PROJECT_ROOT / "src") + os.pathsep + env.get("PYTHONPATH", "")
        console = Path(sys.executable).with_name("tkydive.exe" if os.name == "nt" else "tkydive")
        if console.is_file():
            command, args, entrypoint = str(console), [], str(console)
        else:
            command, args, entrypoint = sys.executable, ["-m", "tkydive"], "python -m tkydive"
        params = StdioServerParameters(
            command=command,
            args=args,
            env=env,
            cwd=str(PROJECT_ROOT),
        )
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                tools = await session.list_tools()
                names = [tool.name for tool in tools.tools]
                started = _payload(
                    await session.call_tool(
                        "tkydive.start",
                        {
                            "actions": [
                                {"action": "click", "x": 10, "y": 20},
                                {"action": "type", "text": "rehearsal"},
                                {"action": "press", "key": "enter"},
                                {"action": "wait", "seconds": 0.01},
                            ]
                        },
                    )
                )
                final = started
                for _ in range(100):
                    final = _payload(
                        await session.call_tool(
                            "tkydive.status", {"task_id": started["task_id"]}
                        )
                    )
                    if final.get("state") in {"completed", "failed", "stopped"}:
                        break
                    await asyncio.sleep(0.02)
                summary = {
                    "entrypoint": entrypoint,
                    "tools": names,
                    "started_ok": started.get("ok"),
                    "task_id": started.get("task_id"),
                    "state": final.get("state"),
                    "stop_reason": final.get("stop_reason"),
                    "step_count": final.get("step_count"),
                    "dry_run": final.get("dry_run"),
                    "history_actions": [h.get("action") for h in final.get("history", [])],
                }
                print(json.dumps(summary, ensure_ascii=False, indent=2))
                ok = (
                    names
                    == [
                        "tkydive.start",
                        "tkydive.status",
                        "tkydive.pause",
                        "tkydive.resume",
                        "tkydive.stop",
                        "tkydive.update",
                    ]
                    and final.get("state") == "completed"
                    and final.get("stop_reason") == "dry_run"
                    and final.get("step_count") == 4
                )
                return 0 if ok else 1


def main() -> int:
    return asyncio.run(_run())


if __name__ == "__main__":
    sys.exit(main())
