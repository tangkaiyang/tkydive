"""Loopback-only IPC for the tkydive companion service and native host.

The MCP service binds ``127.0.0.1`` on a random port and writes a per-session
high-entropy token to a current-user LocalAppData file. The native host reads
that file, connects out to the service and proves knowledge of the token; the
service also proves it back. There is no HTTP control endpoint and no pickle.
"""

from __future__ import annotations

import asyncio
import hmac
import os
import secrets
import socket
import stat
import struct
import sys
import time
from collections import OrderedDict
from pathlib import Path
from typing import Any

from tkydive.companion_protocol import (
    MAX_CONFIG_FILE_BYTES,
    MAX_FRAME_BYTES,
    MAX_SESSION_FILE_BYTES,
    PROTOCOL_VERSION,
    REQUEST_ID_RE,
    CompanionError,
    CompanionValidationError,
    ProtocolError,
    compute_server_proof,
    decode_frame_payload,
    encode_frame,
    read_frame_async,
    strict_json_loads,
    validate_auth_error_message,
    validate_auth_message,
    validate_auth_ok_message,
    validate_challenge_message,
    validate_extension_id,
    validate_host_config,
    validate_origin,
    validate_response_message,
    validate_session_record,
    write_frame_async,
)

SESSION_FILE_NAME = "session.json"
_HOST_CONFIG_ENV = "TKYDIVE_COMPANION_CONFIG"
_ALLOWED_ID_ENV = "TKYDIVE_COMPANION_ALLOWED_EXTENSION_ID"
_RUNTIME_DIR_ENV = "TKYDIVE_COMPANION_RUNTIME_DIR"
_HANDSHAKE_TIMEOUT_S = 3.0
_MAX_CANCELED_IDS = 64


def default_runtime_dir() -> Path:
    override = os.environ.get(_RUNTIME_DIR_ENV)
    if override:
        path = Path(override)
        if not path.is_absolute():
            raise CompanionError("RuntimeUnavailable", "runtime directory must be absolute")
        return path
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA")
        if not base:
            raise CompanionError("RuntimeUnavailable", "LOCALAPPDATA is not available")
        return Path(base) / "tkydive" / "companion"
    return Path.home() / ".tkydive" / "companion"


def session_file_path(runtime_dir: Path) -> Path:
    return Path(runtime_dir) / SESSION_FILE_NAME


def write_session_file(runtime_dir: Path, record: dict[str, Any]) -> None:
    normalized = validate_session_record(record)
    runtime_dir = Path(runtime_dir)
    try:
        runtime_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            os.chmod(runtime_dir, 0o700)
        except OSError:
            pass
    except OSError as exc:
        raise CompanionError("RuntimeUnavailable", "cannot create companion runtime directory") from exc
    payload = encode_frame(normalized)
    # Store only the JSON payload, not the native-messaging length prefix.
    payload = payload[4:]
    target = session_file_path(runtime_dir)
    temp = runtime_dir / f".session.{os.getpid()}.{secrets.token_hex(8)}.tmp"
    try:
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except OSError as exc:
        raise CompanionError("RuntimeUnavailable", "cannot create companion session file") from exc
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, target)
        try:
            os.chmod(target, 0o600)
        except OSError:
            pass
    except OSError as exc:
        try:
            temp.unlink()
        except OSError:
            pass
        raise CompanionError("RuntimeUnavailable", "cannot write companion session file") from exc


def read_session_file(runtime_dir: Path | None = None) -> dict[str, Any]:
    runtime = Path(runtime_dir) if runtime_dir is not None else default_runtime_dir()
    path = session_file_path(runtime)
    try:
        info = path.stat()
    except OSError:
        raise CompanionError(
            "BridgeUnavailable",
            "companion service is not running (session file missing)",
        ) from None
    if not stat.S_ISREG(info.st_mode) or info.st_size <= 0 or info.st_size > MAX_SESSION_FILE_BYTES:
        raise CompanionError("BridgeUnavailable", "companion session file is invalid")
    try:
        raw = path.read_bytes()
        record = strict_json_loads(raw)
        return validate_session_record(record)
    except (OSError, ProtocolError, CompanionValidationError):
        raise CompanionError("BridgeUnavailable", "companion session file is invalid") from None


def remove_session_file(runtime_dir: Path, token: str) -> None:
    path = session_file_path(Path(runtime_dir))
    try:
        raw = path.read_bytes()
        if len(raw) > MAX_SESSION_FILE_BYTES:
            return
        record = strict_json_loads(raw)
    except (OSError, ProtocolError):
        return
    if not isinstance(record, dict):
        return
    stored = record.get("token")
    if isinstance(stored, str) and hmac.compare_digest(stored, token):
        try:
            path.unlink()
        except OSError:
            pass


def load_allowed_extension_ids() -> set[str] | None:
    config_path = os.environ.get(_HOST_CONFIG_ENV)
    if config_path:
        path = Path(config_path)
        if not path.is_absolute():
            raise CompanionError("ConfigError", "companion host config path must be absolute")
        try:
            info = path.stat()
            if not stat.S_ISREG(info.st_mode) or info.st_size <= 0 or info.st_size > MAX_CONFIG_FILE_BYTES:
                raise CompanionError("ConfigError", "companion host config is invalid")
            raw = path.read_bytes()
            config = strict_json_loads(raw)
            normalized = validate_host_config(config)
        except CompanionError as exc:
            if exc.kind == "ConfigError":
                raise
            raise CompanionError("ConfigError", "companion host config is invalid") from None
        except (OSError, ProtocolError, CompanionValidationError):
            raise CompanionError("ConfigError", "companion host config is invalid") from None
        return set(normalized["allowed_extension_ids"])
    single = os.environ.get(_ALLOWED_ID_ENV)
    if single:
        try:
            return {validate_extension_id(single)}
        except CompanionValidationError:
            raise CompanionError("ConfigError", "allowed extension id is invalid") from None
    return None


class _HostConnection:
    def __init__(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        extension_id: str,
        origin: str,
    ) -> None:
        self.reader = reader
        self.writer = writer
        self.extension_id = extension_id
        self.origin = origin
        self.pending: dict[str, tuple[asyncio.Future, str]] = {}
        self.canceled: OrderedDict[str, None] = OrderedDict()
        self._write_lock = asyncio.Lock()
        self.closed = False

    async def send(self, message: dict[str, Any]) -> None:
        async with self._write_lock:
            if self.closed:
                raise CompanionError("BridgeUnavailable", "companion bridge is closed")
            try:
                await write_frame_async(self.writer, message)
            except ProtocolError:
                raise CompanionError("BridgeUnavailable", "companion bridge write failed") from None

    def mark_canceled(self, request_id: str) -> None:
        self.canceled[request_id] = None
        while len(self.canceled) > _MAX_CANCELED_IDS:
            self.canceled.popitem(last=False)

    async def close(self, error: CompanionError) -> None:
        if self.closed:
            return
        self.closed = True
        for request_id, (future, _action) in list(self.pending.items()):
            self.pending.pop(request_id, None)
            if not future.done():
                future.set_exception(error)
        try:
            self.writer.close()
            await self.writer.wait_closed()
        except Exception:  # noqa: BLE001 - cleanup must not mask shutdown
            pass


class CompanionIpcServer:
    """MCP-side loopback listener and authenticated host connection manager."""

    def __init__(self, runtime_dir: Path | None = None) -> None:
        self.runtime_dir = Path(runtime_dir) if runtime_dir is not None else default_runtime_dir()
        self.token = ""
        self.instance = ""
        self.port: int | None = None
        self._server: asyncio.AbstractServer | None = None
        self._active: _HostConnection | None = None
        self._handlers: set[asyncio.Task] = set()
        self._started = False
        self._request_lock = asyncio.Lock()
        self._connect_lock = asyncio.Lock()

    @property
    def started(self) -> bool:
        return self._started

    @property
    def active_extension_id(self) -> str | None:
        return self._active.extension_id if self._active is not None else None

    async def start(self) -> None:
        if self._started:
            return
        token = secrets.token_urlsafe(32)
        instance = secrets.token_hex(16)
        try:
            server = await asyncio.start_server(
                self._handle_client,
                host="127.0.0.1",
                port=0,
                limit=MAX_FRAME_BYTES * 2,
            )
        except OSError as exc:
            raise CompanionError("IpcUnavailable", "failed to start companion IPC listener") from exc
        sockets = server.sockets or []
        if not sockets or sockets[0].getsockname()[0] != "127.0.0.1":
            server.close()
            try:
                await server.wait_closed()
            except Exception:  # noqa: BLE001
                pass
            raise CompanionError("IpcUnavailable", "companion IPC must bind loopback only")
        port = int(sockets[0].getsockname()[1])
        record = {
            "v": PROTOCOL_VERSION,
            "port": port,
            "token": token,
            "pid": os.getpid(),
            "createdAt": time.time(),
            "instance": instance,
        }
        try:
            write_session_file(self.runtime_dir, record)
        except CompanionError:
            server.close()
            try:
                await server.wait_closed()
            except Exception:  # noqa: BLE001
                pass
            raise
        self.token = token
        self.instance = instance
        self.port = port
        self._server = server
        self._started = True

    async def stop(self) -> None:
        self._started = False
        server, self._server = self._server, None
        if server is not None:
            server.close()
        connection, self._active = self._active, None
        if connection is not None:
            await connection.close(CompanionError("BridgeUnavailable", "companion service stopped"))
        tasks = list(self._handlers)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if server is not None:
            try:
                await server.wait_closed()
            except Exception:  # noqa: BLE001
                pass
        try:
            remove_session_file(self.runtime_dir, self.token)
        except OSError:
            pass
        self.port = None

    async def _handshake_verify(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> tuple[str, str, str, str] | None:
        server_nonce = secrets.token_hex(16)
        try:
            await write_frame_async(
                writer,
                {"v": PROTOCOL_VERSION, "type": "challenge", "serverNonce": server_nonce},
            )
            message = await asyncio.wait_for(
                read_frame_async(reader), timeout=_HANDSHAKE_TIMEOUT_S
            )
        except (TimeoutError, ProtocolError, asyncio.IncompleteReadError, ConnectionError, OSError):
            return None
        if message is None:
            return None
        try:
            client_nonce, extension_id, origin = validate_auth_message(
                message, expected_token=self.token
            )
        except CompanionValidationError:
            try:
                await write_frame_async(
                    writer, {"v": PROTOCOL_VERSION, "type": "auth_error", "error": "unauthorized"}
                )
            except Exception:  # noqa: BLE001
                pass
            return None
        return server_nonce, client_nonce, extension_id, origin

    async def _handle_client(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        task = asyncio.current_task()
        if task is not None:
            self._handlers.add(task)
        connection: _HostConnection | None = None
        try:
            peer = writer.get_extra_info("peername")
            if not peer or peer[0] != "127.0.0.1":
                return
            verified = await self._handshake_verify(reader, writer)
            if verified is None:
                return
            server_nonce, client_nonce, extension_id, origin = verified
            async with self._connect_lock:
                if not self._started:
                    return
                if self._active is not None:
                    try:
                        await write_frame_async(
                            writer,
                            {"v": PROTOCOL_VERSION, "type": "auth_error", "error": "busy"},
                        )
                    except Exception:  # noqa: BLE001
                        pass
                    return
                proof = compute_server_proof(self.token, server_nonce, client_nonce, extension_id)
                try:
                    await write_frame_async(
                        writer,
                        {"v": PROTOCOL_VERSION, "type": "auth_ok", "serverProof": proof},
                    )
                except ProtocolError:
                    return
                connection = _HostConnection(reader, writer, extension_id, origin)
                self._active = connection
            await self._read_loop(connection)
        except asyncio.CancelledError:
            pass
        except (TimeoutError, ProtocolError, asyncio.IncompleteReadError, ConnectionError, OSError):
            pass
        finally:
            if connection is not None:
                if self._active is connection:
                    self._active = None
                await connection.close(
                    CompanionError("BridgeUnavailable", "companion host disconnected")
                )
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:  # noqa: BLE001
                pass
            if task is not None:
                self._handlers.discard(task)

    async def _read_loop(self, connection: _HostConnection) -> None:
        while True:
            message = await read_frame_async(connection.reader)
            if message is None:
                return
            if (
                not isinstance(message, dict)
                or isinstance(message.get("v"), bool)
                or message.get("v") != PROTOCOL_VERSION
                or message.get("type") != "response"
            ):
                raise ProtocolError("unexpected IPC message")
            request_id = message.get("id")
            if not isinstance(request_id, str) or not REQUEST_ID_RE.match(request_id):
                raise ProtocolError("invalid IPC response id")
            entry = connection.pending.pop(request_id, None)
            if entry is None:
                if request_id in connection.canceled:
                    continue
                raise ProtocolError("unexpected IPC response id")
            future, action = entry
            if future.done():
                continue
            try:
                normalized = validate_response_message(
                    message, expected_id=request_id, action=action
                )
            except CompanionValidationError:
                if not future.done():
                    future.set_exception(
                        CompanionError("BridgeError", "invalid response from companion host")
                    )
                raise ProtocolError("invalid IPC response") from None
            if not future.done():
                future.set_result(normalized)

    async def request(
        self,
        action: str,
        args: dict[str, Any],
        timeout: float,
    ) -> dict[str, Any]:
        if not self._started:
            return CompanionError(
                "ServiceUnavailable", "companion service is not started"
            ).to_payload()
        async with self._request_lock:
            connection = self._active
            if connection is None or connection.closed:
                return CompanionError(
                    "BridgeUnavailable",
                    "companion native host is not connected; start tkydive.companion and "
                    "authorize a tab in Edge/Chrome",
                ).to_payload()
            request_id = secrets.token_hex(16)
            future: asyncio.Future = asyncio.get_running_loop().create_future()
            connection.pending[request_id] = (future, action)
            try:
                await connection.send(
                    {
                        "v": PROTOCOL_VERSION,
                        "type": "request",
                        "id": request_id,
                        "action": action,
                        "args": args,
                    }
                )
            except CompanionError as exc:
                connection.pending.pop(request_id, None)
                return exc.to_payload()
            try:
                message = await asyncio.wait_for(asyncio.shield(future), timeout=timeout)
            except TimeoutError:
                connection.pending.pop(request_id, None)
                connection.mark_canceled(request_id)
                try:
                    await connection.send(
                        {"v": PROTOCOL_VERSION, "type": "cancel", "id": request_id}
                    )
                except Exception:  # noqa: BLE001
                    pass
                return CompanionError(
                    "TimeoutError", f"companion {action} timed out"
                ).to_payload()
            except asyncio.CancelledError:
                connection.pending.pop(request_id, None)
                connection.mark_canceled(request_id)
                try:
                    await connection.send(
                        {"v": PROTOCOL_VERSION, "type": "cancel", "id": request_id}
                    )
                except Exception:  # noqa: BLE001
                    pass
                raise
            except CompanionError as exc:
                connection.pending.pop(request_id, None)
                return exc.to_payload()
            except Exception:  # noqa: BLE001
                connection.pending.pop(request_id, None)
                return CompanionError("BridgeUnavailable", "companion bridge failed").to_payload()
            if not message.get("ok"):
                error = message["error"]
                return {
                    "ok": False,
                    "error": {"type": error["type"], "message": error["message"]},
                }
            return {"ok": True, "action": action, **message["result"]}


class CompanionIpcClient:
    """Synchronous client used by the native host and IPC tests."""

    def __init__(self, sock: socket.socket) -> None:
        self.sock = sock
        self._buffer = bytearray()
        self.closed = False

    @classmethod
    def connect(
        cls,
        runtime_dir: Path | None = None,
        *,
        origin: str,
        extension_id: str,
        timeout: float = 3.0,
    ) -> CompanionIpcClient:
        try:
            origin_id = validate_origin(origin)
            validated_id = validate_extension_id(extension_id)
        except CompanionValidationError as exc:
            raise CompanionError("ValidationError", exc.message) from None
        if origin_id != validated_id:
            raise CompanionError("ValidationError", "extension origin does not match extension id")
        record = read_session_file(runtime_dir)
        try:
            sock = socket.create_connection(("127.0.0.1", record["port"]), timeout=timeout)
        except OSError as exc:
            raise CompanionError("BridgeUnavailable", "cannot connect to companion IPC") from exc
        client = cls(sock)
        try:
            challenge = client.recv_message(timeout=timeout)
            if challenge is None:
                raise CompanionError("Unauthorized", "companion IPC closed during handshake")
            server_nonce = validate_challenge_message(challenge)
            client_nonce = secrets.token_hex(16)
            token = record["token"]
            client.send_message(
                {
                    "v": PROTOCOL_VERSION,
                    "type": "auth",
                    "token": token,
                    "clientNonce": client_nonce,
                    "extensionId": validated_id,
                    "origin": origin,
                }
            )
            reply = client.recv_message(timeout=timeout)
            if reply is None:
                raise CompanionError("Unauthorized", "companion IPC closed during authentication")
            if isinstance(reply, dict) and reply.get("type") == "auth_error":
                try:
                    code = validate_auth_error_message(reply)
                except CompanionValidationError:
                    code = "unauthorized"
                raise CompanionError("Unauthorized", f"companion IPC rejected authentication ({code})")
            expected = compute_server_proof(token, server_nonce, client_nonce, validated_id)
            try:
                validate_auth_ok_message(reply, expected_proof=expected)
            except CompanionValidationError:
                raise CompanionError("Unauthorized", "companion IPC authentication failed") from None
            sock.settimeout(None)
            return client
        except CompanionError:
            client.close()
            raise
        except (CompanionValidationError, ProtocolError, TimeoutError, OSError):
            client.close()
            raise CompanionError("Unauthorized", "companion IPC authentication failed") from None

    def _recv_exact(self, size: int, deadline: float | None) -> bytes | None:
        while len(self._buffer) < size:
            if self.closed:
                raise CompanionError("BridgeUnavailable", "IPC connection is closed")
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("IPC read timed out")
                self.sock.settimeout(remaining)
            else:
                self.sock.settimeout(None)
            try:
                chunk = self.sock.recv(max(4096, size - len(self._buffer)))
            except TimeoutError:
                raise TimeoutError("IPC read timed out") from None
            except OSError as exc:
                raise CompanionError("BridgeUnavailable", "IPC receive failed") from exc
            if not chunk:
                if not self._buffer:
                    return None
                raise ProtocolError("truncated IPC frame")
            self._buffer.extend(chunk)
        data = bytes(self._buffer[:size])
        del self._buffer[:size]
        return data

    def recv_message(self, timeout: float | None = None) -> dict[str, Any] | None:
        deadline = None if timeout is None else time.monotonic() + timeout
        header = self._recv_exact(4, deadline)
        if header is None:
            return None
        length = struct.unpack("=I", header)[0]
        if length == 0 or length > MAX_FRAME_BYTES:
            raise ProtocolError("IPC frame size is out of range")
        payload = self._recv_exact(length, deadline)
        if payload is None:
            raise ProtocolError("truncated IPC frame")
        return decode_frame_payload(payload)

    def send_message(self, message: dict[str, Any]) -> None:
        if self.closed:
            raise CompanionError("BridgeUnavailable", "IPC connection is closed")
        try:
            self.sock.sendall(encode_frame(message))
        except (OSError, ProtocolError) as exc:
            raise CompanionError("BridgeUnavailable", "IPC send failed") from exc

    def close(self) -> None:
        self.closed = True
        try:
            self.sock.close()
        except OSError:
            pass
