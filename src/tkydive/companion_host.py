"""Native messaging host entrypoint: ``python -m tkydive.companion_host``.

Chrome/Edge launches this process through the per-user native host manifest.
The browser supplies the calling extension origin as the first argument. The
host validates that origin and the extension hello message, connects out to
the loopback companion IPC listener, authenticates both directions, then
forwards only whitelisted framed requests/responses. Standard output carries
native-messaging frames only; diagnostics go to stderr.
"""

from __future__ import annotations

import os
import queue
import sys
import threading
from collections import OrderedDict
from typing import Any

from tkydive.companion_ipc import (
    CompanionIpcClient,
    load_allowed_extension_ids,
)
from tkydive.companion_protocol import (
    PROTOCOL_VERSION,
    REQUEST_ID_RE,
    CompanionError,
    CompanionValidationError,
    ProtocolError,
    read_frame,
    validate_cancel_message,
    validate_hello_message,
    validate_origin,
    validate_request_message,
    validate_response_message,
    write_frame,
)

_HELLO_TIMEOUT_S = 5.0
_IPC_CONNECT_TIMEOUT_S = 3.0
_QUEUE_LIMIT = 16
_MAX_CANCELED_IDS = 64


class _HostProtocolError(Exception):
    pass


def _log(message: str) -> None:
    print(f"tkydive companion host: {message}", file=sys.stderr, flush=True)


def _set_binary_stdio() -> None:
    if os.name != "nt":
        return
    try:
        import msvcrt
    except ImportError:  # pragma: no cover - Windows-only
        return
    try:
        msvcrt.setmode(sys.stdin.fileno(), os.O_BINARY)
        msvcrt.setmode(sys.stdout.fileno(), os.O_BINARY)
    except (OSError, ValueError):
        pass


def _put(queue_obj: queue.Queue, item: tuple[str, Any]) -> None:
    try:
        queue_obj.put(item)
    except Exception:  # pragma: no cover - interpreter shutdown
        pass


def _native_reader(stream: Any, queue_obj: queue.Queue) -> None:
    try:
        while True:
            message = read_frame(stream)
            if message is None:
                _put(queue_obj, ("eof", None))
                return
            _put(queue_obj, ("msg", message))
    except ProtocolError:
        _put(queue_obj, ("error", "malformed native frame"))
    except Exception:  # noqa: BLE001 - fail closed on stream errors
        _put(queue_obj, ("error", "native read failed"))


def _ipc_reader(client: CompanionIpcClient, queue_obj: queue.Queue) -> None:
    try:
        while True:
            message = client.recv_message(None)
            if message is None:
                _put(queue_obj, ("eof", None))
                return
            _put(queue_obj, ("msg", message))
    except Exception:  # noqa: BLE001 - disconnect/error both end the bridge
        _put(queue_obj, ("error", "IPC read failed"))


def _send_native(stream: Any, lock: threading.Lock, message: dict[str, Any]) -> None:
    try:
        with lock:
            write_frame(stream, message)
    except ProtocolError:
        raise _HostProtocolError from None


def _send_native_best_effort(stream: Any, lock: threading.Lock, message: dict[str, Any]) -> None:
    try:
        with lock:
            write_frame(stream, message)
    except Exception:  # noqa: BLE001 - browser may already be gone
        pass


def _handle_ipc_message(
    message: Any,
    native_out: Any,
    native_lock: threading.Lock,
    pending: dict[str, str],
    canceled: OrderedDict[str, None],
) -> None:
    if not isinstance(message, dict):
        raise _HostProtocolError
    message_type = message.get("type")
    if message_type == "request":
        try:
            request = validate_request_message(message)
        except CompanionValidationError:
            raise _HostProtocolError from None
        request_id = request["id"]
        if request_id in pending or request_id in canceled:
            raise _HostProtocolError
        pending[request_id] = request["action"]
        _send_native(native_out, native_lock, request)
        return
    if message_type == "cancel":
        try:
            cancel = validate_cancel_message(message)
        except CompanionValidationError:
            raise _HostProtocolError from None
        request_id = cancel["id"]
        if request_id in pending:
            pending.pop(request_id, None)
            canceled[request_id] = None
            while len(canceled) > _MAX_CANCELED_IDS:
                canceled.popitem(last=False)
            _send_native(native_out, native_lock, cancel)
        return
    raise _HostProtocolError


def _handle_native_message(
    message: Any,
    client: CompanionIpcClient,
    pending: dict[str, str],
    canceled: OrderedDict[str, None],
) -> None:
    if (
        not isinstance(message, dict)
        or isinstance(message.get("v"), bool)
        or message.get("v") != PROTOCOL_VERSION
        or message.get("type") != "response"
    ):
        raise _HostProtocolError
    request_id = message.get("id")
    if not isinstance(request_id, str) or not REQUEST_ID_RE.match(request_id):
        raise _HostProtocolError
    if request_id in canceled:
        canceled.pop(request_id, None)
        return
    action = pending.get(request_id)
    if action is None:
        raise _HostProtocolError
    try:
        normalized = validate_response_message(
            message, expected_id=request_id, action=action
        )
    except CompanionValidationError:
        raise _HostProtocolError from None
    pending.pop(request_id, None)
    try:
        client.send_message(normalized)
    except CompanionError:
        raise _HostProtocolError from None


def run_host(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args:
        _log("missing browser extension origin")
        return 2
    origin = args[0]
    try:
        origin_id = validate_origin(origin)
        allowed_ids = load_allowed_extension_ids()
        if allowed_ids is not None and origin_id not in allowed_ids:
            raise CompanionValidationError("extension id is not allowed")
    except CompanionError as exc:
        _log(f"rejected extension origin ({exc.kind})")
        return 2

    _set_binary_stdio()
    native_in = sys.stdin.buffer
    native_out = sys.stdout.buffer
    native_queue: queue.Queue = queue.Queue(maxsize=_QUEUE_LIMIT)
    ipc_queue: queue.Queue = queue.Queue(maxsize=_QUEUE_LIMIT)
    native_thread = threading.Thread(
        target=_native_reader,
        args=(native_in, native_queue),
        name="tkydive-native-reader",
        daemon=True,
    )
    native_thread.start()

    try:
        kind, payload = native_queue.get(timeout=_HELLO_TIMEOUT_S)
    except queue.Empty:
        _log("timed out waiting for extension hello")
        return 2
    if kind != "msg":
        _log("native connection closed before extension hello")
        return 2
    try:
        extension_id = validate_hello_message(
            payload, origin_id=origin_id, allowed_ids=allowed_ids
        )
    except CompanionValidationError:
        _log("rejected extension hello")
        return 2

    try:
        client = CompanionIpcClient.connect(
            origin=origin,
            extension_id=extension_id,
            timeout=_IPC_CONNECT_TIMEOUT_S,
        )
    except CompanionError as exc:
        _log(f"companion IPC unavailable ({exc.kind})")
        return 2

    native_lock = threading.Lock()
    pending: dict[str, str] = {}
    canceled: OrderedDict[str, None] = OrderedDict()
    try:
        _send_native(native_out, native_lock, {"v": PROTOCOL_VERSION, "type": "hello_ok"})
        ipc_thread = threading.Thread(
            target=_ipc_reader,
            args=(client, ipc_queue),
            name="tkydive-ipc-reader",
            daemon=True,
        )
        ipc_thread.start()
        while True:
            while True:
                try:
                    ipc_kind, ipc_payload = ipc_queue.get_nowait()
                except queue.Empty:
                    break
                if ipc_kind == "eof":
                    _send_native_best_effort(
                        native_out, native_lock, {"v": PROTOCOL_VERSION, "type": "closed"}
                    )
                    return 0
                if ipc_kind == "error":
                    _send_native_best_effort(
                        native_out, native_lock, {"v": PROTOCOL_VERSION, "type": "closed"}
                    )
                    return 2
                _handle_ipc_message(
                    ipc_payload, native_out, native_lock, pending, canceled
                )
            try:
                native_kind, native_payload = native_queue.get(timeout=0.05)
            except queue.Empty:
                continue
            if native_kind == "eof":
                return 0
            if native_kind == "error":
                _log("malformed native message")
                return 2
            _handle_native_message(native_payload, client, pending, canceled)
    except _HostProtocolError:
        _log("protocol error")
        _send_native_best_effort(
            native_out, native_lock, {"v": PROTOCOL_VERSION, "type": "closed"}
        )
        return 2
    finally:
        client.close()


def main(argv: list[str] | None = None) -> int:
    return run_host(argv)


if __name__ == "__main__":
    sys.exit(main())
