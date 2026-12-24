"""Strict wire protocol and validation for the tkydive companion bridge.

The companion is intentionally independent from the desktop task queue. It only
speaks length-prefixed JSON over a loopback IPC socket and Chrome/Edge native
messaging. No pickle, HTTP control endpoint, arbitrary JavaScript, selector,
keyboard/mouse or form-value access is part of this protocol.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import math
import re
import struct
import time
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from tkydive.models import _validate_open_url

PROTOCOL_VERSION = 1
NATIVE_HOST_NAME = "com.tkydive.companion"
COMPANION_TOOL_NAME = "tkydive.companion"
COMPANION_ACTIONS = ("inspect", "scroll", "wait_text", "follow")

MAX_FRAME_BYTES = 128 * 1024
MAX_SESSION_FILE_BYTES = 4096
MAX_CONFIG_FILE_BYTES = 4096
MAX_TITLE_CHARS = 200
MAX_NAME_CHARS = 200
MAX_TEXT_CHARS = 200
MAX_URL_CHARS = 1024
MAX_LINKS = 30
MAX_BUTTONS = 30
MIN_WAIT_TIMEOUT_S = 0.1
MAX_WAIT_TIMEOUT_S = 5.0
DEFAULT_WAIT_TIMEOUT_S = 3.0
MAX_SCROLL_STEPS = 3

EXTENSION_ID_RE = re.compile(r"^[a-p]{32}$")
ORIGIN_RE = re.compile(r"^chrome-extension://([a-p]{32})/$")
REQUEST_ID_RE = re.compile(r"^[0-9a-f]{32}$")
NONCE_RE = re.compile(r"^[0-9a-f]{16,64}$")
TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{32,128}$")
INSTANCE_RE = re.compile(r"^[0-9a-f]{16,64}$")
ERROR_TYPE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,63}$")
AUTH_ERROR_RE = re.compile(r"^[a-z_]{1,32}$")

_ACTION_KEYS: dict[str, frozenset[str]] = {
    "inspect": frozenset({"action"}),
    "scroll": frozenset({"action", "direction", "steps"}),
    "wait_text": frozenset({"action", "text", "timeout_s"}),
    "follow": frozenset({"action", "name"}),
}


class ProtocolError(ValueError):
    """Malformed framing/JSON; never contains raw payload data."""


class CompanionError(Exception):
    """A safe, diagnosable companion failure."""

    def __init__(self, kind: str, message: str) -> None:
        clean_kind = str(kind)[:64] if ERROR_TYPE_RE.match(str(kind)) else "CompanionError"
        clean_message = clean_text(str(message), 300) or "companion error"
        self.kind = clean_kind
        self.message = clean_message
        super().__init__(self.message)

    def to_payload(self) -> dict[str, Any]:
        return {
            "ok": False,
            "error": {"type": self.kind, "message": self.message},
        }


class CompanionValidationError(CompanionError):
    """Invalid companion request/response data."""

    def __init__(self, message: str) -> None:
        super().__init__("ValidationError", message)


def clean_text(value: Any, limit: int = MAX_TITLE_CHARS) -> str:
    if not isinstance(value, str):
        return ""
    chars: list[str] = []
    for ch in value[:4096]:
        code = ord(ch)
        chars.append(" " if code < 32 or code == 127 else ch)
    return " ".join("".join(chars).split())[:limit]


def _has_control_chars(text: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in text)


def _reject_json_constant(value: str) -> Any:
    raise ValueError("non-finite JSON number")


def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def strict_json_loads(data: bytes | str) -> Any:
    if isinstance(data, (bytes, bytearray)):
        try:
            text = bytes(data).decode("utf-8")
        except UnicodeDecodeError:
            raise ProtocolError("frame is not valid UTF-8") from None
    elif isinstance(data, str):
        text = data
    else:
        raise ProtocolError("JSON input must be text")
    try:
        return json.loads(
            text,
            object_pairs_hook=_no_duplicate_keys,
            parse_constant=_reject_json_constant,
        )
    except (json.JSONDecodeError, ValueError, RecursionError):
        raise ProtocolError("malformed JSON") from None


def encode_frame(message: Any) -> bytes:
    if not isinstance(message, dict):
        raise ProtocolError("frame must be a JSON object")
    try:
        payload = json.dumps(
            message,
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
    except (TypeError, ValueError, RecursionError):
        raise ProtocolError("frame is not JSON serializable") from None
    if not payload or len(payload) > MAX_FRAME_BYTES:
        raise ProtocolError("frame size is out of range")
    return struct.pack("=I", len(payload)) + payload


def decode_frame_payload(payload: bytes) -> dict[str, Any]:
    if not isinstance(payload, (bytes, bytearray)):
        raise ProtocolError("frame payload must be bytes")
    if not 0 < len(payload) <= MAX_FRAME_BYTES:
        raise ProtocolError("frame size is out of range")
    message = strict_json_loads(bytes(payload))
    if not isinstance(message, dict):
        raise ProtocolError("frame must be a JSON object")
    return message


def _read_exact(stream: Any, size: int) -> bytes:
    chunks: list[bytes] = []
    remaining = size
    while remaining > 0:
        chunk = stream.read(remaining)
        if not chunk:
            break
        if not isinstance(chunk, (bytes, bytearray)):
            raise ProtocolError("binary stream expected")
        chunks.append(bytes(chunk))
        remaining -= len(chunk)
    return b"".join(chunks)


def read_frame(stream: Any) -> dict[str, Any] | None:
    """Read one native-messaging frame; ``None`` means clean EOF."""
    header = _read_exact(stream, 4)
    if not header:
        return None
    if len(header) != 4:
        raise ProtocolError("truncated frame header")
    length = struct.unpack("=I", header)[0]
    if length == 0 or length > MAX_FRAME_BYTES:
        raise ProtocolError("frame size is out of range")
    payload = _read_exact(stream, length)
    if len(payload) != length:
        raise ProtocolError("truncated frame payload")
    return decode_frame_payload(payload)


def write_frame(stream: Any, message: dict[str, Any]) -> None:
    frame = encode_frame(message)
    try:
        stream.write(frame)
        stream.flush()
    except (OSError, ValueError):
        raise ProtocolError("frame write failed") from None


async def read_frame_async(reader: Any) -> dict[str, Any] | None:
    try:
        header = await reader.readexactly(4)
    except asyncio.IncompleteReadError as exc:
        if not exc.partial:
            return None
        raise ProtocolError("truncated frame header") from None
    length = struct.unpack("=I", header)[0]
    if length == 0 or length > MAX_FRAME_BYTES:
        raise ProtocolError("frame size is out of range")
    try:
        payload = await reader.readexactly(length)
    except asyncio.IncompleteReadError:
        raise ProtocolError("truncated frame payload") from None
    return decode_frame_payload(payload)


async def write_frame_async(writer: Any, message: dict[str, Any]) -> None:
    frame = encode_frame(message)
    try:
        writer.write(frame)
        await writer.drain()
    except (ConnectionError, OSError):
        raise ProtocolError("frame write failed") from None


# ---------------------------------------------------------------------------
# URL helpers
# ---------------------------------------------------------------------------


def _http_parts(value: Any) -> tuple[str, str, int | None, str] | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = urlsplit(value)
    except ValueError:
        return None
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"} or not parsed.hostname:
        return None
    try:
        port = parsed.port
    except ValueError:
        return None
    return scheme, parsed.hostname.lower(), port, parsed.path or "/"


def sanitize_http_url(value: Any, max_chars: int = MAX_URL_CHARS) -> str:
    """Return an http(s) URL with query, fragment and credentials removed."""
    parts = _http_parts(value)
    if parts is None:
        return ""
    scheme, host, port, path = parts
    default_port = 80 if scheme == "http" else 443
    host_text = f"[{host}]" if ":" in host else host
    port_text = f":{port}" if port is not None and port != default_port else ""
    result = urlunsplit((scheme, host_text + port_text, path, "", ""))
    if len(result) > max_chars:
        result = result[: max(0, max_chars - 3)] + "..."
    return result


def url_origin(value: Any) -> str:
    parts = _http_parts(value)
    if parts is None:
        return ""
    scheme, host, port, _path = parts
    default_port = 80 if scheme == "http" else 443
    host_text = f"[{host}]" if ":" in host else host
    port_text = f":{port}" if port is not None and port != default_port else ""
    return f"{scheme}://{host_text}{port_text}"


def validate_navigation_url(value: Any) -> str:
    if not isinstance(value, str):
        raise CompanionValidationError("url must be a string")
    try:
        _validate_open_url(value)
    except ValueError as exc:
        raise CompanionValidationError(str(exc)) from None
    if not url_origin(value):
        raise CompanionValidationError("url is not a valid http/https URL")
    return value


# ---------------------------------------------------------------------------
# Field validators
# ---------------------------------------------------------------------------


def validate_extension_id(value: Any) -> str:
    if not isinstance(value, str) or not EXTENSION_ID_RE.match(value):
        raise CompanionValidationError("extension id is invalid")
    return value


def validate_origin(value: Any) -> str:
    if not isinstance(value, str):
        raise CompanionValidationError("extension origin is invalid")
    match = ORIGIN_RE.match(value)
    if match is None:
        raise CompanionValidationError("extension origin is invalid")
    return match.group(1)


def validate_request_id(value: Any) -> str:
    if not isinstance(value, str) or not REQUEST_ID_RE.match(value):
        raise CompanionValidationError("request id is invalid")
    return value


def _validate_nonempty_text(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise CompanionValidationError(f"{name} must be a non-empty string")
    if len(value) > MAX_TEXT_CHARS:
        raise CompanionValidationError(f"{name} is too long")
    if _has_control_chars(value):
        raise CompanionValidationError(f"{name} contains control characters")
    return value


def _validate_timeout(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise CompanionValidationError("timeout_s must be a number")
    timeout = float(value)
    if not math.isfinite(timeout) or not MIN_WAIT_TIMEOUT_S <= timeout <= MAX_WAIT_TIMEOUT_S:
        raise CompanionValidationError(
            f"timeout_s must be between {MIN_WAIT_TIMEOUT_S:g} and {MAX_WAIT_TIMEOUT_S:g}"
        )
    return timeout


def validate_action_args(action: Any, args: Any) -> dict[str, Any]:
    if not isinstance(action, str) or action not in COMPANION_ACTIONS:
        raise CompanionValidationError("unknown companion action")
    if not isinstance(args, dict):
        raise CompanionValidationError("args must be an object")
    allowed_args = _ACTION_KEYS[action] - {"action"}
    extra = sorted(str(key)[:40] for key in args if key not in allowed_args)
    if extra:
        raise CompanionValidationError("unexpected argument(s): " + ", ".join(extra))

    if action == "inspect":
        if args:
            raise CompanionValidationError("inspect accepts no arguments")
        return {}
    if action == "scroll":
        direction = args.get("direction")
        if direction not in {"up", "down"}:
            raise CompanionValidationError("direction must be up or down")
        steps = args.get("steps", 1)
        if isinstance(steps, bool) or not isinstance(steps, int):
            raise CompanionValidationError("steps must be an integer")
        if not 1 <= steps <= MAX_SCROLL_STEPS:
            raise CompanionValidationError(f"steps must be between 1 and {MAX_SCROLL_STEPS}")
        return {"direction": direction, "steps": steps}
    if action == "wait_text":
        text = _validate_nonempty_text(args.get("text"), "text")
        timeout_s = _validate_timeout(args.get("timeout_s", DEFAULT_WAIT_TIMEOUT_S))
        return {"text": text, "timeout_s": timeout_s}
    name = _validate_nonempty_text(args.get("name"), "name")
    return {"name": name}


def validate_companion_tool_arguments(arguments: Any) -> dict[str, Any]:
    if not isinstance(arguments, dict):
        raise CompanionValidationError("arguments must be an object")
    action = arguments.get("action")
    if not isinstance(action, str) or action not in COMPANION_ACTIONS:
        raise CompanionValidationError(
            "action must be one of: follow, inspect, scroll, wait_text"
        )
    allowed = _ACTION_KEYS[action]
    extra = sorted(str(key)[:40] for key in arguments if key not in allowed)
    if extra:
        raise CompanionValidationError("unexpected argument(s): " + ", ".join(extra))
    args = {key: value for key, value in arguments.items() if key != "action"}
    return {"action": action, "args": validate_action_args(action, args)}


def validate_request_message(message: Any) -> dict[str, Any]:
    if not isinstance(message, dict):
        raise CompanionValidationError("request must be an object")
    required = {"v", "type", "id", "action", "args"}
    if set(message) != required:
        raise CompanionValidationError("request has missing or unexpected fields")
    if isinstance(message["v"], bool) or message["v"] != PROTOCOL_VERSION:
        raise CompanionValidationError("unsupported protocol version")
    if message["type"] != "request":
        raise CompanionValidationError("message is not a request")
    request_id = validate_request_id(message["id"])
    action = message["action"]
    args = validate_action_args(action, message["args"])
    return {
        "v": PROTOCOL_VERSION,
        "type": "request",
        "id": request_id,
        "action": action,
        "args": args,
    }


def validate_cancel_message(message: Any) -> dict[str, Any]:
    if not isinstance(message, dict) or set(message) != {"v", "type", "id"}:
        raise CompanionValidationError("invalid cancel message")
    if isinstance(message["v"], bool) or message["v"] != PROTOCOL_VERSION:
        raise CompanionValidationError("unsupported protocol version")
    if message["type"] != "cancel":
        raise CompanionValidationError("message is not a cancel")
    return {
        "v": PROTOCOL_VERSION,
        "type": "cancel",
        "id": validate_request_id(message["id"]),
    }


def _validate_error(error: Any) -> dict[str, str]:
    if not isinstance(error, dict) or set(error) != {"type", "message"}:
        raise CompanionValidationError("invalid error object")
    kind = error["type"]
    if not isinstance(kind, str) or not ERROR_TYPE_RE.match(kind):
        raise CompanionValidationError("invalid error type")
    message = clean_text(error["message"], 300)
    if not message:
        raise CompanionValidationError("invalid error message")
    return {"type": kind, "message": message}


def _validate_result_base(result: dict[str, Any], extra: set[str]) -> tuple[str, str]:
    if set(result) != {"title", "url"} | extra:
        raise CompanionValidationError("result has missing or unexpected fields")
    if not isinstance(result["title"], str):
        raise CompanionValidationError("result title must be a string")
    if not isinstance(result["url"], str):
        raise CompanionValidationError("result url must be a string")
    title = clean_text(result["title"], MAX_TITLE_CHARS)
    url = sanitize_http_url(result["url"])
    if not url:
        raise CompanionValidationError("result url is not a safe http/https URL")
    return title, url


def validate_result(action: str, result: Any) -> dict[str, Any]:
    if not isinstance(result, dict):
        raise CompanionValidationError("result must be an object")
    if action == "inspect":
        title, url = _validate_result_base(result, {"links", "buttons", "truncated"})
        raw_links = result["links"]
        if not isinstance(raw_links, list) or len(raw_links) > MAX_LINKS:
            raise CompanionValidationError("result links are out of bounds")
        links: list[dict[str, Any]] = []
        for item in raw_links:
            if not isinstance(item, dict) or set(item) != {"name", "url"}:
                raise CompanionValidationError("invalid link entry")
            if not isinstance(item["name"], str):
                raise CompanionValidationError("link name must be a string")
            name = clean_text(item["name"], MAX_NAME_CHARS)
            raw_url = item["url"]
            if raw_url is not None and not isinstance(raw_url, str):
                raise CompanionValidationError("link url must be a string or null")
            safe_url = sanitize_http_url(raw_url) if isinstance(raw_url, str) else ""
            if not name and not safe_url:
                raise CompanionValidationError("link entry is empty")
            links.append({"name": name or safe_url, "url": safe_url or None})
        raw_buttons = result["buttons"]
        if not isinstance(raw_buttons, list) or len(raw_buttons) > MAX_BUTTONS:
            raise CompanionValidationError("result buttons are out of bounds")
        buttons: list[str] = []
        for item in raw_buttons:
            if not isinstance(item, str):
                raise CompanionValidationError("button name must be a string")
            name = clean_text(item, MAX_NAME_CHARS)
            if not name:
                raise CompanionValidationError("button name is empty")
            buttons.append(name)
        if not isinstance(result["truncated"], bool):
            raise CompanionValidationError("truncated must be a boolean")
        return {
            "title": title,
            "url": url,
            "links": links,
            "buttons": buttons,
            "truncated": result["truncated"],
        }

    if action == "scroll":
        title, url = _validate_result_base(result, {"scroll_y", "at_top", "at_bottom"})
        scroll_y = result["scroll_y"]
        if isinstance(scroll_y, bool) or not isinstance(scroll_y, int):
            raise CompanionValidationError("scroll_y must be an integer")
        if not 0 <= scroll_y <= 1_000_000_000:
            raise CompanionValidationError("scroll_y is out of range")
        if not isinstance(result["at_top"], bool) or not isinstance(result["at_bottom"], bool):
            raise CompanionValidationError("scroll flags must be booleans")
        return {
            "title": title,
            "url": url,
            "scroll_y": scroll_y,
            "at_top": result["at_top"],
            "at_bottom": result["at_bottom"],
        }

    if action == "wait_text":
        title, url = _validate_result_base(result, {"found", "timeout_s"})
        if result["found"] is not True:
            raise CompanionValidationError("wait_text result must report found=true")
        timeout_s = _validate_timeout(result["timeout_s"])
        return {"title": title, "url": url, "found": True, "timeout_s": timeout_s}

    if action == "follow":
        title, url = _validate_result_base(result, {"navigated"})
        if result["navigated"] is not True:
            raise CompanionValidationError("follow result must report navigated=true")
        return {"title": title, "url": url, "navigated": True}

    raise CompanionValidationError("unknown companion action")


def validate_response_message(
    message: Any,
    *,
    expected_id: str | None = None,
    action: str | None = None,
) -> dict[str, Any]:
    if not isinstance(message, dict):
        raise CompanionValidationError("response must be an object")
    if not {"v", "type", "id", "ok"} <= set(message) or not set(message) <= {
        "v",
        "type",
        "id",
        "ok",
        "result",
        "error",
    }:
        raise CompanionValidationError("response has missing or unexpected fields")
    if isinstance(message["v"], bool) or message["v"] != PROTOCOL_VERSION:
        raise CompanionValidationError("unsupported protocol version")
    if message["type"] != "response":
        raise CompanionValidationError("message is not a response")
    request_id = validate_request_id(message["id"])
    if expected_id is not None and request_id != expected_id:
        raise CompanionValidationError("response id does not match request")
    ok = message["ok"]
    if not isinstance(ok, bool):
        raise CompanionValidationError("ok must be a boolean")
    if ok:
        if "error" in message or "result" not in message:
            raise CompanionValidationError("successful response needs result only")
        result = message["result"]
        if not isinstance(result, dict):
            raise CompanionValidationError("result must be an object")
        if action is not None:
            result = validate_result(action, result)
        return {
            "v": PROTOCOL_VERSION,
            "type": "response",
            "id": request_id,
            "ok": True,
            "result": result,
        }
    if "result" in message or "error" not in message:
        raise CompanionValidationError("failed response needs error only")
    return {
        "v": PROTOCOL_VERSION,
        "type": "response",
        "id": request_id,
        "ok": False,
        "error": _validate_error(message["error"]),
    }


def validate_hello_message(
    message: Any,
    *,
    origin_id: str,
    allowed_ids: set[str] | None = None,
) -> str:
    if not isinstance(message, dict) or set(message) != {"v", "type", "extensionId"}:
        raise CompanionValidationError("invalid hello message")
    if isinstance(message["v"], bool) or message["v"] != PROTOCOL_VERSION:
        raise CompanionValidationError("unsupported protocol version")
    if message["type"] != "hello":
        raise CompanionValidationError("first native message must be hello")
    extension_id = validate_extension_id(message["extensionId"])
    if extension_id != origin_id:
        raise CompanionValidationError("extension id does not match browser origin")
    if allowed_ids is not None and extension_id not in allowed_ids:
        raise CompanionValidationError("extension id is not allowed")
    return extension_id


def validate_challenge_message(message: Any) -> str:
    if not isinstance(message, dict) or set(message) != {"v", "type", "serverNonce"}:
        raise CompanionValidationError("invalid challenge message")
    if isinstance(message["v"], bool) or message["v"] != PROTOCOL_VERSION:
        raise CompanionValidationError("unsupported protocol version")
    if message["type"] != "challenge":
        raise CompanionValidationError("expected challenge")
    nonce = message["serverNonce"]
    if not isinstance(nonce, str) or not NONCE_RE.match(nonce):
        raise CompanionValidationError("invalid server nonce")
    return nonce


def validate_auth_message(
    message: Any,
    *,
    expected_token: str,
) -> tuple[str, str, str]:
    if not isinstance(message, dict) or set(message) != {
        "v",
        "type",
        "token",
        "clientNonce",
        "extensionId",
        "origin",
    }:
        raise CompanionValidationError("invalid auth message")
    if isinstance(message["v"], bool) or message["v"] != PROTOCOL_VERSION:
        raise CompanionValidationError("unsupported protocol version")
    if message["type"] != "auth":
        raise CompanionValidationError("expected auth")
    token = message["token"]
    if not isinstance(token, str) or not hmac.compare_digest(token, expected_token):
        raise CompanionValidationError("authentication failed")
    nonce = message["clientNonce"]
    if not isinstance(nonce, str) or not NONCE_RE.match(nonce):
        raise CompanionValidationError("invalid client nonce")
    extension_id = validate_extension_id(message["extensionId"])
    origin_id = validate_origin(message["origin"])
    if origin_id != extension_id:
        raise CompanionValidationError("extension origin mismatch")
    return nonce, extension_id, message["origin"]


def validate_auth_ok_message(message: Any, *, expected_proof: str) -> None:
    if not isinstance(message, dict) or set(message) != {"v", "type", "serverProof"}:
        raise CompanionValidationError("invalid auth_ok message")
    if isinstance(message["v"], bool) or message["v"] != PROTOCOL_VERSION:
        raise CompanionValidationError("unsupported protocol version")
    if message["type"] != "auth_ok":
        raise CompanionValidationError("authentication was not accepted")
    proof = message["serverProof"]
    if not isinstance(proof, str) or not hmac.compare_digest(proof, expected_proof):
        raise CompanionValidationError("server authentication failed")


def validate_auth_error_message(message: Any) -> str:
    if not isinstance(message, dict) or set(message) != {"v", "type", "error"}:
        raise CompanionValidationError("invalid auth_error message")
    if isinstance(message["v"], bool) or message["v"] != PROTOCOL_VERSION:
        raise CompanionValidationError("unsupported protocol version")
    if message["type"] != "auth_error":
        raise CompanionValidationError("expected auth_error")
    code = message["error"]
    if not isinstance(code, str) or not AUTH_ERROR_RE.match(code):
        raise CompanionValidationError("invalid auth error")
    return code


def compute_server_proof(
    token: str,
    server_nonce: str,
    client_nonce: str,
    extension_id: str,
) -> str:
    message = f"tkydive-companion-server:{server_nonce}:{client_nonce}:{extension_id}"
    return hmac.new(token.encode("utf-8"), message.encode("utf-8"), hashlib.sha256).hexdigest()


def validate_session_record(record: Any) -> dict[str, Any]:
    if not isinstance(record, dict) or set(record) != {
        "v",
        "port",
        "token",
        "pid",
        "createdAt",
        "instance",
    }:
        raise CompanionValidationError("invalid companion session record")
    if isinstance(record["v"], bool) or record["v"] != PROTOCOL_VERSION:
        raise CompanionValidationError("unsupported session version")
    port = record["port"]
    if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
        raise CompanionValidationError("invalid session port")
    token = record["token"]
    if not isinstance(token, str) or not TOKEN_RE.match(token):
        raise CompanionValidationError("invalid session token")
    pid = record["pid"]
    if isinstance(pid, bool) or not isinstance(pid, int) or not 1 <= pid <= 2_147_483_647:
        raise CompanionValidationError("invalid session pid")
    created = record["createdAt"]
    if isinstance(created, bool) or not isinstance(created, (int, float)):
        raise CompanionValidationError("invalid session timestamp")
    created_float = float(created)
    if not math.isfinite(created_float) or created_float <= 0 or created_float > time.time() + 86400:
        raise CompanionValidationError("invalid session timestamp")
    instance = record["instance"]
    if not isinstance(instance, str) or not INSTANCE_RE.match(instance):
        raise CompanionValidationError("invalid session instance")
    return {
        "v": PROTOCOL_VERSION,
        "port": port,
        "token": token,
        "pid": pid,
        "createdAt": created_float,
        "instance": instance,
    }


def validate_host_config(config: Any) -> dict[str, Any]:
    if not isinstance(config, dict) or set(config) != {"v", "allowed_extension_ids"}:
        raise CompanionValidationError("invalid native host config")
    if isinstance(config["v"], bool) or config["v"] != PROTOCOL_VERSION:
        raise CompanionValidationError("unsupported config version")
    raw_ids = config["allowed_extension_ids"]
    if not isinstance(raw_ids, list) or not 1 <= len(raw_ids) <= 8:
        raise CompanionValidationError("allowed_extension_ids must be a bounded list")
    ids = [validate_extension_id(item) for item in raw_ids]
    if len(set(ids)) != len(ids):
        raise CompanionValidationError("duplicate extension id")
    return {"v": PROTOCOL_VERSION, "allowed_extension_ids": ids}


def request_timeout_for(action: str, args: dict[str, Any]) -> float:
    if action in {"inspect", "scroll"}:
        return 4.0
    if action == "follow":
        return 7.0
    if action == "wait_text":
        timeout_s = float(args.get("timeout_s", DEFAULT_WAIT_TIMEOUT_S))
        return min(timeout_s + 1.5, MAX_WAIT_TIMEOUT_S + 1.5)
    return 4.0
