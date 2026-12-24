"""Integration tests: real companion MCP stdio, loopback IPC and native frames.

No real browser, extension, registry or external network is used. A real
``python -m tkydive.companion`` MCP server is launched over stdio; a real
``python -m tkydive.companion_host`` process is driven over stdin/stdout with
the Chrome/Edge 4-byte length-prefixed native messaging protocol, simulating
the extension's hello/response frames.
"""

from __future__ import annotations

import asyncio
import json
import os
import struct
import sys
from pathlib import Path

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from tkydive.companion_protocol import (
    MAX_FRAME_BYTES,
    PROTOCOL_VERSION,
    encode_frame,
    read_frame_async,
)

PROJECT_ROOT = Path(__file__).resolve().parents[2]
SRC = PROJECT_ROOT / "src"
EXT_ID = "a" * 32
OTHER_ID = "b" * 32
ORIGIN = f"chrome-extension://{EXT_ID}/"

pytestmark = pytest.mark.timeout(120)


def _base_env(tmp_path: Path) -> dict[str, str]:
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("TKYDIVE_COMPANION_") and not key.startswith("UCC_")
    }
    env["TKYDIVE_COMPANION_RUNTIME_DIR"] = str(tmp_path / "runtime")
    env["PYTHONPATH"] = str(SRC) + os.pathsep + env.get("PYTHONPATH", "")
    return env


def _server_env(tmp_path: Path) -> dict[str, str]:
    return _base_env(tmp_path)


def _host_env(tmp_path: Path, *, allowed_id: str = EXT_ID) -> dict[str, str]:
    env = _base_env(tmp_path)
    config = tmp_path / "host.json"
    config.write_text(
        json.dumps({"v": PROTOCOL_VERSION, "allowed_extension_ids": [allowed_id]}),
        encoding="utf-8",
    )
    env["TKYDIVE_COMPANION_CONFIG"] = str(config)
    return env


async def _start_host(
    tmp_path: Path,
    *,
    origin: str = ORIGIN,
    allowed_id: str = EXT_ID,
) -> asyncio.subprocess.Process:
    return await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "tkydive.companion_host",
        origin,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        cwd=str(PROJECT_ROOT),
        env=_host_env(tmp_path, allowed_id=allowed_id),
    )


async def _send_native(process: asyncio.subprocess.Process, message: dict) -> None:
    assert process.stdin is not None
    process.stdin.write(encode_frame(message))
    await process.stdin.drain()


async def _recv_native(process: asyncio.subprocess.Process, timeout: float = 5.0) -> dict:
    assert process.stdout is not None
    message = await asyncio.wait_for(read_frame_async(process.stdout), timeout=timeout)
    assert message is not None, "native host closed stdout"
    return message


async def _hello(process: asyncio.subprocess.Process) -> None:
    await _send_native(
        process,
        {"v": PROTOCOL_VERSION, "type": "hello", "extensionId": EXT_ID},
    )
    reply = await _recv_native(process, timeout=5.0)
    assert reply == {"v": PROTOCOL_VERSION, "type": "hello_ok"}


async def _close_host(process: asyncio.subprocess.Process | None) -> None:
    if process is None:
        return
    if process.returncode is None:
        try:
            if process.stdin is not None:
                process.stdin.close()
        except Exception:  # noqa: BLE001
            pass
        try:
            await asyncio.wait_for(process.wait(), timeout=3.0)
        except TimeoutError:
            process.kill()
            await process.wait()
    for stream in (process.stdin, process.stdout, process.stderr):
        if stream is not None:
            try:
                stream.close()
            except Exception:  # noqa: BLE001
                pass


async def _stderr(process: asyncio.subprocess.Process) -> str:
    if process.stderr is None:
        return ""
    try:
        data = await asyncio.wait_for(process.stderr.read(), timeout=1.0)
        return data.decode("utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        return ""


def _payload(result) -> dict:
    return json.loads(result.content[0].text)


def _inspect_result() -> dict:
    return {
        "title": "Home",
        "url": "http://127.0.0.1:8000/page?token=secret#frag",
        "links": [
            {"name": "Page Two", "url": "http://127.0.0.1:8000/page2?token=secret#frag"},
            {"name": "JS", "url": "javascript:alert(1)"},
        ],
        "buttons": ["Submit"],
        "truncated": False,
    }


async def _wait_for_file(path: Path, timeout: float = 5.0) -> None:
    deadline = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < deadline:
        if path.is_file():
            return
        await asyncio.sleep(0.05)
    raise AssertionError(f"file was not created: {path}")


async def _wait_until(predicate, timeout: float = 5.0) -> None:
    deadline = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < deadline:
        if await predicate():
            return
        await asyncio.sleep(0.05)
    raise AssertionError("condition was not met before timeout")


async def _mcp_request(
    session: ClientSession,
    host: asyncio.subprocess.Process,
    arguments: dict,
    *,
    response: dict | None = None,
) -> tuple[dict, dict]:
    task = asyncio.create_task(session.call_tool("tkydive.companion", arguments))
    request = await _recv_native(host, timeout=5.0)
    assert request["type"] == "request"
    if response is not None:
        reply = {**response, "id": request["id"]}
        await _send_native(host, reply)
    result = await asyncio.wait_for(task, timeout=6.0)
    return request, _payload(result)


class TestCompanionStdio:
    async def test_real_mcp_ipc_native_roundtrip_timeout_and_cleanup(self, tmp_path):
        runtime = tmp_path / "runtime"
        session_file = runtime / "session.json"
        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "tkydive.companion"],
            env=_server_env(tmp_path),
            cwd=str(PROJECT_ROOT),
        )
        hosts: list[asyncio.subprocess.Process] = []
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                await _wait_for_file(session_file)
                record = json.loads(session_file.read_text(encoding="utf-8"))
                assert 1 <= record["port"] <= 65535
                assert len(record["token"]) >= 32

                tools = await session.list_tools()
                assert [tool.name for tool in tools.tools] == ["tkydive.companion"]
                description = tools.tools[0].description or ""
                for word in ("inspect", "scroll", "wait_text", "follow", "untrusted", "authorized"):
                    assert word in description
                schema = tools.tools[0].input_schema
                assert "action" in schema["properties"]

                no_host = _payload(
                    await session.call_tool("tkydive.companion", {"action": "inspect"})
                )
                assert no_host["ok"] is False
                assert no_host["error"]["type"] == "BridgeUnavailable"

                invalid_arguments = [
                    {"action": "inspect", "extra": 1},
                    {"action": "open"},
                    {"action": "scroll", "direction": "down", "steps": 4},
                    {"action": "scroll", "direction": "down", "steps": "1"},
                    {"action": "wait_text", "text": "x", "timeout_s": 6},
                    {"action": "follow", "name": "Next", "extra": 1},
                ]
                for arguments in invalid_arguments:
                    payload = _payload(
                        await session.call_tool("tkydive.companion", arguments)
                    )
                    assert payload["ok"] is False, arguments
                    assert payload["error"]["type"] == "ValidationError"

                host = await _start_host(tmp_path)
                hosts.append(host)
                await _hello(host)

                # inspect roundtrip: host -> native frame -> extension response -> MCP.
                task = asyncio.create_task(
                    session.call_tool("tkydive.companion", {"action": "inspect"})
                )
                request = await _recv_native(host)
                assert request["type"] == "request"
                assert request["action"] == "inspect"
                assert request["args"] == {}
                assert len(request["id"]) == 32
                await _send_native(
                    host,
                    {
                        "v": PROTOCOL_VERSION,
                        "type": "response",
                        "id": request["id"],
                        "ok": True,
                        "result": _inspect_result(),
                    },
                )
                payload = _payload(await asyncio.wait_for(task, timeout=5.0))
                assert payload["ok"] is True
                assert payload["action"] == "inspect"
                assert payload["title"] == "Home"
                assert payload["url"] == "http://127.0.0.1:8000/page"
                assert payload["links"] == [
                    {"name": "Page Two", "url": "http://127.0.0.1:8000/page2"},
                    {"name": "JS", "url": None},
                ]
                assert payload["buttons"] == ["Submit"]
                assert "secret" not in json.dumps(payload)

                request, payload = await _mcp_request(
                    session,
                    host,
                    {"action": "scroll", "direction": "down", "steps": 2},
                    response={
                        "v": PROTOCOL_VERSION,
                        "type": "response",
                        "ok": True,
                        "result": {
                            "title": "Home",
                            "url": "http://127.0.0.1:8000/?x=1#frag",
                            "scroll_y": 800,
                            "at_top": False,
                            "at_bottom": False,
                        },
                    },
                )
                assert request["args"] == {"direction": "down", "steps": 2}
                assert payload["ok"] is True
                assert payload["url"] == "http://127.0.0.1:8000/"
                assert payload["scroll_y"] == 800

                request, payload = await _mcp_request(
                    session,
                    host,
                    {"action": "wait_text", "text": "Welcome", "timeout_s": 0.5},
                    response={
                        "v": PROTOCOL_VERSION,
                        "type": "response",
                        "ok": True,
                        "result": {
                            "title": "Home",
                            "url": "http://127.0.0.1:8000/",
                            "found": True,
                            "timeout_s": 0.5,
                        },
                    },
                )
                assert request["args"] == {"text": "Welcome", "timeout_s": 0.5}
                assert payload["ok"] is True
                assert payload["found"] is True

                request, payload = await _mcp_request(
                    session,
                    host,
                    {"action": "follow", "name": "Page Two"},
                    response={
                        "v": PROTOCOL_VERSION,
                        "type": "response",
                        "ok": True,
                        "result": {
                            "title": "Page Two",
                            "url": "http://127.0.0.1:8000/page2?token=secret#frag",
                            "navigated": True,
                        },
                    },
                )
                assert request["args"] == {"name": "Page Two"}
                assert payload["ok"] is True
                assert payload["url"] == "http://127.0.0.1:8000/page2"
                assert payload["navigated"] is True
                assert "secret" not in json.dumps(payload)

                # Extension errors are passed through safely.
                request, payload = await _mcp_request(
                    session,
                    host,
                    {"action": "follow", "name": "Missing"},
                    response={
                        "v": PROTOCOL_VERSION,
                        "type": "response",
                        "ok": False,
                        "error": {"type": "LinkNotFound", "message": "no visible link"},
                    },
                )
                assert payload["ok"] is False
                assert payload["error"]["type"] == "LinkNotFound"

                # Timeout sends cancel; a late response is ignored and the bridge stays usable.
                task = asyncio.create_task(
                    session.call_tool(
                        "tkydive.companion",
                        {"action": "wait_text", "text": "never", "timeout_s": 0.1},
                    )
                )
                request = await _recv_native(host)
                assert request["action"] == "wait_text"
                payload = _payload(await asyncio.wait_for(task, timeout=5.0))
                assert payload["ok"] is False
                assert payload["error"]["type"] == "TimeoutError"
                cancel = await _recv_native(host, timeout=2.0)
                assert cancel == {
                    "v": PROTOCOL_VERSION,
                    "type": "cancel",
                    "id": request["id"],
                }
                await _send_native(
                    host,
                    {
                        "v": PROTOCOL_VERSION,
                        "type": "response",
                        "id": request["id"],
                        "ok": True,
                        "result": {
                            "title": "Late",
                            "url": "http://127.0.0.1:8000/",
                            "found": True,
                            "timeout_s": 0.1,
                        },
                    },
                )
                _, payload = await _mcp_request(
                    session,
                    host,
                    {"action": "inspect"},
                    response={
                        "v": PROTOCOL_VERSION,
                        "type": "response",
                        "ok": True,
                        "result": _inspect_result(),
                    },
                )
                assert payload["ok"] is True

                # Simulated revocation/disconnect while a request is pending.
                task = asyncio.create_task(
                    session.call_tool("tkydive.companion", {"action": "inspect"})
                )
                request = await _recv_native(host)
                assert request["action"] == "inspect"
                assert host.stdin is not None
                host.stdin.close()
                payload = _payload(await asyncio.wait_for(task, timeout=5.0))
                assert payload["ok"] is False
                assert payload["error"]["type"] == "BridgeUnavailable"
                await asyncio.wait_for(host.wait(), timeout=5.0)

                # Reconnect with a fresh native host and prove the bridge still works.
                host2 = await _start_host(tmp_path)
                hosts.append(host2)
                await _hello(host2)
                _, payload = await _mcp_request(
                    session,
                    host2,
                    {"action": "inspect"},
                    response={
                        "v": PROTOCOL_VERSION,
                        "type": "response",
                        "ok": True,
                        "result": _inspect_result(),
                    },
                )
                assert payload["ok"] is True
                # Leave host2 connected: MCP shutdown must close IPC, make host exit
                # and remove the session file.
            # exit MCP client context here
        try:
            await asyncio.wait_for(hosts[-1].wait(), timeout=5.0)
        finally:
            for process in hosts:
                await _close_host(process)
        await _wait_until(lambda: _path_missing(session_file), timeout=5.0)

    async def test_native_host_rejects_bad_origin_and_malformed_frame(self, tmp_path):
        # Wrong origin for the configured allowlist: exits before touching IPC.
        bad = await _start_host(tmp_path, origin=f"chrome-extension://{OTHER_ID}/")
        await asyncio.wait_for(bad.wait(), timeout=5.0)
        assert bad.returncode == 2
        assert bad.stdout is not None
        assert await bad.stdout.read() == b""
        assert "rejected extension origin" in await _stderr(bad)
        await _close_host(bad)

        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "tkydive.companion"],
            env=_server_env(tmp_path),
            cwd=str(PROJECT_ROOT),
        )
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                await _wait_for_file(tmp_path / "runtime" / "session.json")
                host = await _start_host(tmp_path)
                try:
                    await _hello(host)
                    # Oversized native frame must make the host fail closed.
                    assert host.stdin is not None
                    host.stdin.write(struct.pack("=I", MAX_FRAME_BYTES + 1))
                    await host.stdin.drain()
                    await asyncio.wait_for(host.wait(), timeout=5.0)
                    assert host.returncode == 2
                    assert host.stdout is not None
                    assert await asyncio.wait_for(host.stdout.read(), timeout=2.0) == b""
                    # MCP bridge should see the disconnect and report it cleanly.
                    payload = _payload(
                        await session.call_tool("tkydive.companion", {"action": "inspect"})
                    )
                    assert payload["ok"] is False
                    assert payload["error"]["type"] == "BridgeUnavailable"
                finally:
                    await _close_host(host)


async def _path_missing(path: Path) -> bool:
    return not path.exists()
