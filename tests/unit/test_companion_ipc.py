"""Unit tests for the real loopback companion IPC and session lifecycle."""

from __future__ import annotations

import asyncio
import socket
import struct
import threading
import time

import pytest

from tkydive.companion import CompanionService
from tkydive.companion_ipc import (
    CompanionIpcClient,
    read_session_file,
    session_file_path,
    write_session_file,
)
from tkydive.companion_protocol import (
    PROTOCOL_VERSION,
    CompanionError,
    encode_frame,
    read_frame,
)

EXT_ID = "a" * 32
OTHER_ID = "b" * 32
ORIGIN = f"chrome-extension://{EXT_ID}/"


async def _start(tmp_path) -> CompanionService:
    service = CompanionService(tmp_path / "runtime")
    await service.start()
    return service


async def _connect(service: CompanionService, *, runtime_dir=None, ext_id: str = EXT_ID):
    return await asyncio.to_thread(
        CompanionIpcClient.connect,
        runtime_dir if runtime_dir is not None else service.ipc.runtime_dir,
        origin=f"chrome-extension://{ext_id}/",
        extension_id=ext_id,
        timeout=2.0,
    )


async def _recv(client: CompanionIpcClient, timeout: float = 2.0):
    return await asyncio.to_thread(client.recv_message, timeout)


def _inspect_result():
    return {
        "title": "Home",
        "url": "http://127.0.0.1:8000/page?secret=1#frag",
        "links": [{"name": "Page Two", "url": "http://127.0.0.1:8000/page2?x=1#y"}],
        "buttons": ["Submit"],
        "truncated": False,
    }


class TestSessionLifecycle:
    async def test_loopback_session_file_and_cleanup(self, tmp_path):
        service = await _start(tmp_path)
        path = session_file_path(service.ipc.runtime_dir)
        assert path.is_file()
        record = read_session_file(service.ipc.runtime_dir)
        assert record["port"] == service.ipc.port
        assert 1 <= record["port"] <= 65535
        assert len(record["token"]) >= 32
        assert record["pid"] == __import__("os").getpid()
        assert service.ipc._server is not None
        sockets = service.ipc._server.sockets or []
        assert sockets and sockets[0].getsockname()[0] == "127.0.0.1"
        await service.stop()
        assert not path.exists()
        assert service.ipc.active_extension_id is None

        second = await _start(tmp_path)
        record2 = read_session_file(second.ipc.runtime_dir)
        assert record2["token"] != record["token"]
        await second.stop()

    async def test_not_started_and_validation_errors(self, tmp_path):
        service = CompanionService(tmp_path / "runtime")
        invalid = await service.handle({"action": "inspect", "extra": 1})
        assert invalid["ok"] is False
        assert invalid["error"]["type"] == "ValidationError"
        unavailable = await service.handle({"action": "inspect"})
        assert unavailable["ok"] is False
        assert unavailable["error"]["type"] == "ServiceUnavailable"


class TestHandshakeAndRequests:
    async def test_authenticated_roundtrip(self, tmp_path):
        service = await _start(tmp_path)
        client = await _connect(service)
        try:
            task = asyncio.create_task(service.handle({"action": "inspect"}))
            request = await _recv(client)
            assert request is not None
            assert request["type"] == "request"
            assert request["action"] == "inspect"
            assert request["args"] == {}
            assert len(request["id"]) == 32
            assert service.ipc.active_extension_id == EXT_ID
            client.send_message(
                {
                    "v": PROTOCOL_VERSION,
                    "type": "response",
                    "id": request["id"],
                    "ok": True,
                    "result": _inspect_result(),
                }
            )
            payload = await asyncio.wait_for(task, timeout=2.0)
            assert payload["ok"] is True
            assert payload["action"] == "inspect"
            assert payload["title"] == "Home"
            assert payload["url"] == "http://127.0.0.1:8000/page"
            assert payload["links"] == [
                {"name": "Page Two", "url": "http://127.0.0.1:8000/page2"}
            ]
            assert payload["buttons"] == ["Submit"]
        finally:
            client.close()
            await asyncio.sleep(0.05)
            await service.stop()
        assert service.ipc.active_extension_id is None

    async def test_wrong_token_and_busy_connection_rejected(self, tmp_path):
        service = await _start(tmp_path)
        client = await _connect(service)
        try:
            record = read_session_file(service.ipc.runtime_dir)
            bad_dir = tmp_path / "bad-runtime"
            write_session_file(bad_dir, {**record, "token": "X" * 43})
            with pytest.raises(CompanionError) as excinfo:
                await _connect(service, runtime_dir=bad_dir)
            assert excinfo.value.kind == "Unauthorized"

            with pytest.raises(CompanionError) as excinfo:
                await _connect(service)
            assert excinfo.value.kind == "Unauthorized"
            assert "busy" in excinfo.value.message

            task = asyncio.create_task(service.handle({"action": "scroll", "direction": "down"}))
            request = await _recv(client)
            assert request["action"] == "scroll"
            assert request["args"] == {"direction": "down", "steps": 1}
            client.send_message(
                {
                    "v": PROTOCOL_VERSION,
                    "type": "response",
                    "id": request["id"],
                    "ok": True,
                    "result": {
                        "title": "Home",
                        "url": "http://127.0.0.1:8000/",
                        "scroll_y": 120,
                        "at_top": False,
                        "at_bottom": False,
                    },
                }
            )
            payload = await asyncio.wait_for(task, timeout=2.0)
            assert payload["ok"] is True
            assert payload["scroll_y"] == 120
        finally:
            client.close()
            await asyncio.sleep(0.05)
            await service.stop()

    async def test_host_rejects_bad_server_proof(self, tmp_path):
        runtime = tmp_path / "fake-runtime"
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        port = listener.getsockname()[1]
        errors = []

        def fake_server():
            try:
                listener.settimeout(2.0)
                conn, _ = listener.accept()
                with conn:
                    stream = conn.makefile("rb")
                    try:
                        conn.sendall(
                            encode_frame(
                                {
                                    "v": PROTOCOL_VERSION,
                                    "type": "challenge",
                                    "serverNonce": "1" * 32,
                                }
                            )
                        )
                        auth = read_frame(stream)
                        assert auth is not None and auth["type"] == "auth"
                        conn.sendall(
                            encode_frame(
                                {
                                    "v": PROTOCOL_VERSION,
                                    "type": "auth_ok",
                                    "serverProof": "0" * 64,
                                }
                            )
                        )
                    finally:
                        stream.close()
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)
            finally:
                listener.close()

        thread = threading.Thread(target=fake_server, daemon=True)
        thread.start()
        write_session_file(
            runtime,
            {
                "v": PROTOCOL_VERSION,
                "port": port,
                "token": "T" * 43,
                "pid": 1234,
                "createdAt": time.time(),
                "instance": "c" * 32,
            },
        )
        with pytest.raises(CompanionError) as excinfo:
            await _connect(service=None, runtime_dir=runtime)  # type: ignore[arg-type]
        assert excinfo.value.kind == "Unauthorized"
        thread.join(timeout=2.0)
        assert not errors


class TestTimeoutsAndDisconnects:
    async def test_timeout_cancels_late_response_is_ignored(self, tmp_path):
        service = await _start(tmp_path)
        client = await _connect(service)
        try:
            task = asyncio.create_task(
                service.handle({"action": "wait_text", "text": "never", "timeout_s": 0.1})
            )
            request = await _recv(client)
            assert request["action"] == "wait_text"
            assert request["args"] == {"text": "never", "timeout_s": 0.1}
            payload = await asyncio.wait_for(task, timeout=4.0)
            assert payload["ok"] is False
            assert payload["error"]["type"] == "TimeoutError"

            cancel = await _recv(client, timeout=2.0)
            assert cancel is not None
            assert cancel["type"] == "cancel"
            assert cancel["id"] == request["id"]

            # A late response for a cancelled id must be ignored, not kill the bridge.
            client.send_message(
                {
                    "v": PROTOCOL_VERSION,
                    "type": "response",
                    "id": request["id"],
                    "ok": True,
                    "result": {
                        "title": "Home",
                        "url": "http://127.0.0.1:8000/",
                        "found": True,
                        "timeout_s": 0.1,
                    },
                }
            )
            next_task = asyncio.create_task(service.handle({"action": "inspect"}))
            next_request = await _recv(client)
            client.send_message(
                {
                    "v": PROTOCOL_VERSION,
                    "type": "response",
                    "id": next_request["id"],
                    "ok": True,
                    "result": _inspect_result(),
                }
            )
            next_payload = await asyncio.wait_for(next_task, timeout=2.0)
            assert next_payload["ok"] is True
            assert service.ipc.active_extension_id == EXT_ID
        finally:
            client.close()
            await asyncio.sleep(0.05)
            await service.stop()

    async def test_disconnect_fails_pending_and_allows_reconnect(self, tmp_path):
        service = await _start(tmp_path)
        client = await _connect(service)
        try:
            task = asyncio.create_task(service.handle({"action": "inspect"}))
            request = await _recv(client)
            assert request["action"] == "inspect"
            client.close()
            payload = await asyncio.wait_for(task, timeout=2.0)
            assert payload["ok"] is False
            assert payload["error"]["type"] == "BridgeUnavailable"
            await asyncio.sleep(0.05)
            assert service.ipc.active_extension_id is None

            second = await _connect(service)
            try:
                next_task = asyncio.create_task(service.handle({"action": "inspect"}))
                next_request = await _recv(second)
                second.send_message(
                    {
                        "v": PROTOCOL_VERSION,
                        "type": "response",
                        "id": next_request["id"],
                        "ok": True,
                        "result": _inspect_result(),
                    }
                )
                assert (await asyncio.wait_for(next_task, timeout=2.0))["ok"] is True
            finally:
                second.close()
        finally:
            await asyncio.sleep(0.05)
            await service.stop()

    async def test_malformed_host_frame_closes_connection(self, tmp_path):
        service = await _start(tmp_path)
        client = await _connect(service)
        try:
            task = asyncio.create_task(service.handle({"action": "inspect"}))
            await _recv(client)
            client.sock.sendall(struct.pack("=I", 0))
            payload = await asyncio.wait_for(task, timeout=2.0)
            assert payload["ok"] is False
            assert payload["error"]["type"] == "BridgeUnavailable"
            await asyncio.sleep(0.05)
            assert service.ipc.active_extension_id is None
        finally:
            client.close()
            await service.stop()

    async def test_service_stop_fails_pending_and_removes_session(self, tmp_path):
        service = await _start(tmp_path)
        client = await _connect(service)
        path = session_file_path(service.ipc.runtime_dir)
        task = asyncio.create_task(service.handle({"action": "inspect"}))
        await _recv(client)
        await service.stop()
        payload = await asyncio.wait_for(task, timeout=2.0)
        assert payload["ok"] is False
        assert payload["error"]["type"] == "BridgeUnavailable"
        assert not path.exists()
        assert service.ipc.active_extension_id is None
        client.close()
