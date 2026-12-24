"""Unit tests for companion wire framing, validation and session files."""

from __future__ import annotations

import io
import json
import struct
import time

import pytest

from tkydive.companion_ipc import (
    default_runtime_dir,
    load_allowed_extension_ids,
    read_session_file,
    remove_session_file,
    session_file_path,
    write_session_file,
)
from tkydive.companion_protocol import (
    MAX_FRAME_BYTES,
    MAX_LINKS,
    CompanionError,
    CompanionValidationError,
    ProtocolError,
    clean_text,
    compute_server_proof,
    encode_frame,
    read_frame,
    request_timeout_for,
    sanitize_http_url,
    strict_json_loads,
    url_origin,
    validate_action_args,
    validate_auth_error_message,
    validate_auth_message,
    validate_auth_ok_message,
    validate_cancel_message,
    validate_challenge_message,
    validate_companion_tool_arguments,
    validate_extension_id,
    validate_hello_message,
    validate_host_config,
    validate_navigation_url,
    validate_origin,
    validate_request_message,
    validate_response_message,
    validate_result,
    validate_session_record,
    write_frame,
)

EXT_ID = "a" * 32
OTHER_ID = "b" * 32
REQ_ID = "0" * 32
TOKEN = "T" * 43


def _inspect_result(**overrides):
    result = {
        "title": "Home",
        "url": "http://127.0.0.1:8000/page?secret=1#frag",
        "links": [{"name": "Page Two", "url": "http://127.0.0.1:8000/page2?x=1#y"}],
        "buttons": ["Submit"],
        "truncated": False,
    }
    result.update(overrides)
    return result


def _record(**overrides):
    record = {
        "v": 1,
        "port": 54321,
        "token": TOKEN,
        "pid": 1234,
        "createdAt": time.time(),
        "instance": "c" * 32,
    }
    record.update(overrides)
    return record


class TestFraming:
    def test_roundtrip_and_eof(self):
        frame = encode_frame({"v": 1, "type": "hello", "extensionId": EXT_ID})
        assert frame[:4] == struct.pack("=I", len(frame) - 4)
        assert read_frame(io.BytesIO(frame)) == {
            "v": 1,
            "type": "hello",
            "extensionId": EXT_ID,
        }
        assert read_frame(io.BytesIO(b"")) is None

    def test_write_frame_roundtrip(self):
        stream = io.BytesIO()
        write_frame(stream, {"v": 1, "type": "hello_ok"})
        stream.seek(0)
        assert read_frame(stream) == {"v": 1, "type": "hello_ok"}

    @pytest.mark.parametrize(
        "payload",
        [
            b"\x01\x00",
            struct.pack("=I", 0),
            struct.pack("=I", MAX_FRAME_BYTES + 1),
            struct.pack("=I", 10) + b"{}",
            struct.pack("=I", 2) + b"\xff\xfe",
            struct.pack("=I", 7) + b"notjson",
            struct.pack("=I", 13) + b'{"a":1,"a":2}',
            struct.pack("=I", 3) + b"[1]",
            struct.pack("=I", 9) + b'{"v":NaN}',
        ],
    )
    def test_malformed_frames_rejected(self, payload):
        with pytest.raises(ProtocolError):
            read_frame(io.BytesIO(payload))

    def test_encode_rejects_bad_frames(self):
        with pytest.raises(ProtocolError):
            encode_frame([1, 2])
        with pytest.raises(ProtocolError):
            encode_frame({"x": object()})
        with pytest.raises(ProtocolError):
            encode_frame({"x": "a" * (MAX_FRAME_BYTES + 1)})

    def test_strict_json_rejects_duplicates_and_non_finite(self):
        assert strict_json_loads('{"a":1}') == {"a": 1}
        for raw in ('{"a":1,"a":2}', '{"a":NaN}', '{"a":Infinity}', "not json"):
            with pytest.raises(ProtocolError):
                strict_json_loads(raw)
        with pytest.raises(ProtocolError):
            strict_json_loads(b"\xff")


class TestIdentifiersAndUrls:
    def test_extension_id_and_origin(self):
        assert validate_extension_id(EXT_ID) == EXT_ID
        for bad in ("A" * 32, "a" * 31, "z" * 32, 123, None, "a" * 33):
            with pytest.raises(CompanionValidationError):
                validate_extension_id(bad)
        origin = f"chrome-extension://{EXT_ID}/"
        assert validate_origin(origin) == EXT_ID
        for bad in (
            f"chrome-extension://{EXT_ID}",
            f"chrome-extension://{EXT_ID}/extra",
            f"https://{EXT_ID}/",
            f"chrome-extension://{EXT_ID}/?x=1",
            None,
        ):
            with pytest.raises(CompanionValidationError):
                validate_origin(bad)

    def test_sanitize_http_url(self):
        assert (
            sanitize_http_url("https://user:pass@Example.com:8443/a/b?token=secret#frag")
            == "https://example.com:8443/a/b"
        )
        assert sanitize_http_url("http://127.0.0.1:8000/?q=1#x") == "http://127.0.0.1:8000/"
        assert sanitize_http_url("http://[::1]:8000/a?q=1") == "http://[::1]:8000/a"
        assert sanitize_http_url("http://example.com:80/x") == "http://example.com/x"
        assert sanitize_http_url("javascript:alert(1)") == ""
        assert sanitize_http_url("file:///etc/passwd") == ""
        assert sanitize_http_url(None) == ""
        assert sanitize_http_url("http://example.com/" + "a" * 2000, max_chars=64).endswith("...")
        assert len(sanitize_http_url("http://example.com/" + "a" * 2000, max_chars=64)) == 64

    def test_url_origin(self):
        assert url_origin("http://Example.COM:80/a?x=1") == "http://example.com"
        assert url_origin("https://example.com:443/a") == "https://example.com"
        assert url_origin("https://example.com:8443/a") == "https://example.com:8443"
        assert url_origin("javascript:alert(1)") == ""
        assert url_origin("http://[::1]:8000/a") == "http://[::1]:8000"

    def test_validate_navigation_url(self):
        assert validate_navigation_url("https://example.com/a?x=1") == "https://example.com/a?x=1"
        for bad in (
            "javascript:alert(1)",
            "file:///etc/passwd",
            "https://user:pass@example.com/x",
            "https://example.com/a b",
            "https://example.com\\x",
            "http://127.0.0.1:99999/",
            123,
        ):
            with pytest.raises(CompanionValidationError):
                validate_navigation_url(bad)


class TestToolArguments:
    def test_valid_arguments_and_defaults(self):
        assert validate_companion_tool_arguments({"action": "inspect"}) == {
            "action": "inspect",
            "args": {},
        }
        assert validate_companion_tool_arguments(
            {"action": "scroll", "direction": "down"}
        ) == {"action": "scroll", "args": {"direction": "down", "steps": 1}}
        assert validate_companion_tool_arguments(
            {"action": "scroll", "direction": "up", "steps": 3}
        ) == {"action": "scroll", "args": {"direction": "up", "steps": 3}}
        assert validate_companion_tool_arguments(
            {"action": "wait_text", "text": "Done"}
        ) == {"action": "wait_text", "args": {"text": "Done", "timeout_s": 3.0}}
        assert validate_companion_tool_arguments(
            {"action": "wait_text", "text": "Done", "timeout_s": 0.5}
        ) == {"action": "wait_text", "args": {"text": "Done", "timeout_s": 0.5}}
        assert validate_companion_tool_arguments(
            {"action": "follow", "name": "Next Page"}
        ) == {"action": "follow", "args": {"name": "Next Page"}}

    @pytest.mark.parametrize(
        "arguments",
        [
            None,
            [],
            {},
            {"action": "open"},
            {"action": 1},
            {"action": "inspect", "extra": 1},
            {"action": "inspect", "steps": 1},
            {"action": "scroll"},
            {"action": "scroll", "direction": "left"},
            {"action": "scroll", "direction": "down", "steps": 0},
            {"action": "scroll", "direction": "down", "steps": 4},
            {"action": "scroll", "direction": "down", "steps": 1.5},
            {"action": "scroll", "direction": "down", "steps": True},
            {"action": "scroll", "direction": "down", "steps": "1"},
            {"action": "scroll", "direction": "down", "extra": 1},
            {"action": "wait_text"},
            {"action": "wait_text", "text": ""},
            {"action": "wait_text", "text": "   "},
            {"action": "wait_text", "text": "line\nbreak"},
            {"action": "wait_text", "text": "x" * 201},
            {"action": "wait_text", "text": "ok", "timeout_s": 0.05},
            {"action": "wait_text", "text": "ok", "timeout_s": 5.1},
            {"action": "wait_text", "text": "ok", "timeout_s": True},
            {"action": "wait_text", "text": "ok", "timeout_s": "1"},
            {"action": "wait_text", "text": "ok", "timeout_s": float("inf")},
            {"action": "wait_text", "text": "ok", "extra": 1},
            {"action": "follow"},
            {"action": "follow", "name": ""},
            {"action": "follow", "name": "   "},
            {"action": "follow", "name": "line\rbreak"},
            {"action": "follow", "name": "x" * 201},
            {"action": "follow", "name": "Ok", "extra": 1},
        ],
    )
    def test_invalid_arguments_rejected_without_echo(self, arguments):
        with pytest.raises(CompanionValidationError) as excinfo:
            validate_companion_tool_arguments(arguments)
        message = str(excinfo.value)
        assert message
        if isinstance(arguments, dict):
            for key in ("text", "name"):
                value = arguments.get(key)
                if isinstance(value, str) and value.strip():
                    assert value not in message

    def test_action_args_validation(self):
        assert validate_action_args("scroll", {"direction": "up"}) == {
            "direction": "up",
            "steps": 1,
        }
        with pytest.raises(CompanionValidationError):
            validate_action_args("nope", {})
        with pytest.raises(CompanionValidationError):
            validate_action_args("inspect", {"x": 1})
        with pytest.raises(CompanionValidationError):
            validate_action_args("follow", {"name": None})

    def test_request_timeouts(self):
        assert request_timeout_for("inspect", {}) == 4.0
        assert request_timeout_for("scroll", {}) == 4.0
        assert request_timeout_for("follow", {}) == 7.0
        assert request_timeout_for("wait_text", {"timeout_s": 0.5}) == 2.0
        assert request_timeout_for("wait_text", {"timeout_s": 5.0}) == 6.5


class TestMessagesAndResults:
    def test_request_and_cancel_messages(self):
        assert validate_request_message(
            {"v": 1, "type": "request", "id": REQ_ID, "action": "scroll", "args": {"direction": "down"}}
        ) == {
            "v": 1,
            "type": "request",
            "id": REQ_ID,
            "action": "scroll",
            "args": {"direction": "down", "steps": 1},
        }
        assert validate_cancel_message({"v": 1, "type": "cancel", "id": REQ_ID}) == {
            "v": 1,
            "type": "cancel",
            "id": REQ_ID,
        }
        for bad in (
            None,
            {},
            {"v": True, "type": "request", "id": REQ_ID, "action": "inspect", "args": {}},
            {"v": 1, "type": "request", "id": "bad", "action": "inspect", "args": {}},
            {"v": 1, "type": "request", "id": REQ_ID, "action": "eval", "args": {}},
            {"v": 1, "type": "request", "id": REQ_ID, "action": "inspect", "args": {"x": 1}},
            {"v": 1, "type": "request", "id": REQ_ID, "action": "inspect", "args": {}, "x": 1},
        ):
            with pytest.raises(CompanionValidationError):
                validate_request_message(bad)
        with pytest.raises(CompanionValidationError):
            validate_cancel_message({"v": 1, "type": "cancel", "id": REQ_ID, "extra": 1})

    def test_inspect_response_sanitized_and_bounded(self):
        message = {
            "v": 1,
            "type": "response",
            "id": REQ_ID,
            "ok": True,
            "result": _inspect_result(
                links=[
                    {"name": "Page Two", "url": "http://127.0.0.1:8000/page2?x=1#y"},
                    {"name": "JS", "url": "javascript:alert(1)"},
                    {"name": "", "url": "http://127.0.0.1:8000/only-url?secret=1"},
                ]
            ),
        }
        normalized = validate_response_message(message, expected_id=REQ_ID, action="inspect")
        result = normalized["result"]
        assert result["url"] == "http://127.0.0.1:8000/page"
        assert result["links"] == [
            {"name": "Page Two", "url": "http://127.0.0.1:8000/page2"},
            {"name": "JS", "url": None},
            {"name": "http://127.0.0.1:8000/only-url", "url": "http://127.0.0.1:8000/only-url"},
        ]
        too_many = [{"name": f"L{i}", "url": "http://127.0.0.1/"} for i in range(MAX_LINKS + 1)]
        with pytest.raises(CompanionValidationError):
            validate_result("inspect", _inspect_result(links=too_many))
        with pytest.raises(CompanionValidationError):
            validate_result("inspect", _inspect_result(url="javascript:alert(1)"))
        with pytest.raises(CompanionValidationError):
            validate_result("inspect", _inspect_result(extra=1))
        with pytest.raises(CompanionValidationError):
            validate_result("inspect", _inspect_result(truncated="no"))

    def test_other_action_results(self):
        scroll = {
            "title": "Home",
            "url": "http://127.0.0.1:8000/",
            "scroll_y": 120,
            "at_top": False,
            "at_bottom": False,
        }
        assert validate_result("scroll", scroll) == scroll
        assert validate_result(
            "wait_text",
            {
                "title": "Home",
                "url": "http://127.0.0.1:8000/",
                "found": True,
                "timeout_s": 1.0,
            },
        ) == {
            "title": "Home",
            "url": "http://127.0.0.1:8000/",
            "found": True,
            "timeout_s": 1.0,
        }
        assert validate_result(
            "follow",
            {
                "title": "Page Two",
                "url": "http://127.0.0.1:8000/page2?secret=1",
                "navigated": True,
            },
        ) == {
            "title": "Page Two",
            "url": "http://127.0.0.1:8000/page2",
            "navigated": True,
        }
        with pytest.raises(CompanionValidationError):
            validate_result("scroll", {**scroll, "scroll_y": True})
        with pytest.raises(CompanionValidationError):
            validate_result("scroll", {**scroll, "scroll_y": -1})
        with pytest.raises(CompanionValidationError):
            validate_result(
                "wait_text",
                {"title": "Home", "url": "http://127.0.0.1/", "found": False, "timeout_s": 1.0},
            )
        with pytest.raises(CompanionValidationError):
            validate_result(
                "follow",
                {"title": "Home", "url": "http://127.0.0.1/", "navigated": False},
            )
        with pytest.raises(CompanionValidationError):
            validate_result("unknown", {})

    def test_response_error_and_envelope_validation(self):
        error_message = {
            "v": 1,
            "type": "response",
            "id": REQ_ID,
            "ok": False,
            "error": {"type": "TimeoutError", "message": "line\nbreak"},
        }
        normalized = validate_response_message(error_message, expected_id=REQ_ID, action="inspect")
        assert normalized["error"] == {"type": "TimeoutError", "message": "line break"}
        for bad in (
            None,
            {},
            {"v": 1, "type": "response", "id": REQ_ID, "ok": True, "result": {}},
            {"v": 1, "type": "response", "id": "x" * 32, "ok": False, "error": {"type": "X", "message": "m"}},
            {"v": 1, "type": "response", "id": REQ_ID, "ok": "yes", "result": {}},
            {"v": 1, "type": "response", "id": REQ_ID, "ok": True, "result": {}, "error": {"type": "X", "message": "m"}},
            {"v": 1, "type": "response", "id": REQ_ID, "ok": False, "error": {"type": "bad type", "message": "m"}},
            {"v": 1, "type": "response", "id": REQ_ID, "ok": False, "error": {"type": "X", "message": ""}},
            {"v": 1, "type": "response", "id": REQ_ID, "ok": False, "error": {"type": "X", "message": "m"}, "extra": 1},
        ):
            with pytest.raises(CompanionValidationError):
                validate_response_message(bad, expected_id=REQ_ID, action="inspect")

    def test_hello_and_auth_messages(self):
        origin = f"chrome-extension://{EXT_ID}/"
        assert validate_hello_message(
            {"v": 1, "type": "hello", "extensionId": EXT_ID},
            origin_id=EXT_ID,
            allowed_ids={EXT_ID},
        ) == EXT_ID
        for message, allowed in (
            ({"v": 1, "type": "hello", "extensionId": OTHER_ID}, None),
            ({"v": 1, "type": "hello", "extensionId": EXT_ID, "extra": 1}, None),
            ({"v": 2, "type": "hello", "extensionId": EXT_ID}, None),
            ({"v": 1, "type": "hello", "extensionId": EXT_ID}, {OTHER_ID}),
        ):
            with pytest.raises(CompanionValidationError):
                validate_hello_message(message, origin_id=EXT_ID, allowed_ids=allowed)
        nonce = "1" * 32
        assert validate_challenge_message({"v": 1, "type": "challenge", "serverNonce": nonce}) == nonce
        auth = {
            "v": 1,
            "type": "auth",
            "token": TOKEN,
            "clientNonce": "2" * 32,
            "extensionId": EXT_ID,
            "origin": origin,
        }
        assert validate_auth_message(auth, expected_token=TOKEN) == ("2" * 32, EXT_ID, origin)
        with pytest.raises(CompanionValidationError):
            validate_auth_message({**auth, "token": "wrong"}, expected_token=TOKEN)
        with pytest.raises(CompanionValidationError):
            validate_auth_message({**auth, "extensionId": OTHER_ID}, expected_token=TOKEN)
        proof = compute_server_proof(TOKEN, nonce, "2" * 32, EXT_ID)
        assert proof != compute_server_proof(TOKEN, nonce, "2" * 32, OTHER_ID)
        validate_auth_ok_message(
            {"v": 1, "type": "auth_ok", "serverProof": proof}, expected_proof=proof
        )
        with pytest.raises(CompanionValidationError):
            validate_auth_ok_message(
                {"v": 1, "type": "auth_ok", "serverProof": "0" * 64}, expected_proof=proof
            )
        assert validate_auth_error_message(
            {"v": 1, "type": "auth_error", "error": "unauthorized"}
        ) == "unauthorized"
        with pytest.raises(CompanionValidationError):
            validate_auth_error_message({"v": 1, "type": "auth_error", "error": "bad error"})


class TestSessionFiles:
    def test_session_record_and_host_config_validation(self):
        assert validate_session_record(_record())["port"] == 54321
        for overrides in (
            {"v": True},
            {"port": 0},
            {"port": 65536},
            {"port": True},
            {"token": "short"},
            {"token": "T" * 129},
            {"pid": 0},
            {"createdAt": float("inf")},
            {"createdAt": 0},
            {"instance": "xyz"},
            {"extra": 1},
        ):
            with pytest.raises(CompanionValidationError):
                validate_session_record(_record(**overrides))
        assert validate_host_config(
            {"v": 1, "allowed_extension_ids": [EXT_ID]}
        ) == {"v": 1, "allowed_extension_ids": [EXT_ID]}
        for bad in (
            {"v": 1, "allowed_extension_ids": []},
            {"v": 1, "allowed_extension_ids": [EXT_ID, EXT_ID]},
            {"v": 1, "allowed_extension_ids": ["bad"]},
            {"v": 1, "allowed_extension_ids": [EXT_ID], "extra": 1},
        ):
            with pytest.raises(CompanionValidationError):
                validate_host_config(bad)

    def test_session_file_lifecycle_and_token_scoped_removal(self, tmp_path):
        runtime = tmp_path / "runtime"
        record = _record(port=12345)
        write_session_file(runtime, record)
        path = session_file_path(runtime)
        assert path.is_file()
        loaded = read_session_file(runtime)
        assert loaded["token"] == TOKEN
        assert loaded["port"] == 12345
        remove_session_file(runtime, "wrong-token")
        assert path.is_file()
        remove_session_file(runtime, TOKEN)
        assert not path.exists()
        with pytest.raises(CompanionError) as excinfo:
            read_session_file(runtime)
        assert excinfo.value.kind == "BridgeUnavailable"

    def test_invalid_session_file_rejected(self, tmp_path):
        runtime = tmp_path / "runtime"
        runtime.mkdir()
        path = session_file_path(runtime)
        path.write_text('{"v":1,"port":1,"token":"short"}', encoding="utf-8")
        with pytest.raises(CompanionError) as excinfo:
            read_session_file(runtime)
        assert excinfo.value.kind == "BridgeUnavailable"
        path.write_bytes(b"x" * 5000)
        with pytest.raises(CompanionError):
            read_session_file(runtime)

    def test_runtime_dir_override_must_be_absolute(self, tmp_path, monkeypatch):
        monkeypatch.setenv("TKYDIVE_COMPANION_RUNTIME_DIR", str(tmp_path / "custom"))
        assert default_runtime_dir() == tmp_path / "custom"
        monkeypatch.setenv("TKYDIVE_COMPANION_RUNTIME_DIR", "relative/path")
        with pytest.raises(CompanionError) as excinfo:
            default_runtime_dir()
        assert excinfo.value.kind == "RuntimeUnavailable"

    def test_allowed_extension_ids_from_env_and_config(self, tmp_path, monkeypatch):
        monkeypatch.delenv("TKYDIVE_COMPANION_CONFIG", raising=False)
        monkeypatch.delenv("TKYDIVE_COMPANION_ALLOWED_EXTENSION_ID", raising=False)
        assert load_allowed_extension_ids() is None
        monkeypatch.setenv("TKYDIVE_COMPANION_ALLOWED_EXTENSION_ID", EXT_ID)
        assert load_allowed_extension_ids() == {EXT_ID}
        monkeypatch.setenv("TKYDIVE_COMPANION_ALLOWED_EXTENSION_ID", "bad")
        with pytest.raises(CompanionError) as excinfo:
            load_allowed_extension_ids()
        assert excinfo.value.kind == "ConfigError"

        monkeypatch.delenv("TKYDIVE_COMPANION_ALLOWED_EXTENSION_ID")
        config = tmp_path / "host.json"
        config.write_text(
            json.dumps({"v": 1, "allowed_extension_ids": [EXT_ID]}),
            encoding="utf-8",
        )
        monkeypatch.setenv("TKYDIVE_COMPANION_CONFIG", str(config))
        assert load_allowed_extension_ids() == {EXT_ID}
        config.write_text(json.dumps({"v": 1, "allowed_extension_ids": ["bad"]}), encoding="utf-8")
        with pytest.raises(CompanionError) as excinfo:
            load_allowed_extension_ids()
        assert excinfo.value.kind == "ConfigError"
        monkeypatch.setenv("TKYDIVE_COMPANION_CONFIG", "relative.json")
        with pytest.raises(CompanionError):
            load_allowed_extension_ids()

    def test_clean_text_and_error_payload(self):
        assert clean_text(" a\n\tb  c ", 200) == "a b c"
        assert clean_text(None) == ""
        error = CompanionError("bad type", "bad\x00message")
        assert error.to_payload() == {
            "ok": False,
            "error": {"type": "CompanionError", "message": "bad message"},
        }
        assert CompanionValidationError("x").to_payload()["error"]["type"] == "ValidationError"
