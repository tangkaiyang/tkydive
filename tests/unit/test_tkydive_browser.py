"""Unit tests for the tkydive browser fast path validation and guards."""

from __future__ import annotations

import asyncio
import json
import time

import pytest

from tests.mocks.tkydive_mocks import make_config
from tkydive.browser import (
    BrowserController,
    BrowserOperationError,
    BrowserValidationError,
    _DIAGRAM_FOCUS_JS,
    _button_rejection,
    _field_rejection,
    _is_dangerous_button_name,
    _is_sensitive_text,
    sanitize_url,
    validate_browser_arguments,
)
from tkydive.desktop import FakeDesktop
from tkydive.manager import TaskManager
from tkydive.server import create_tkydive_app


def _payload(result):
    from universal_computer.mcp.compat import extract_result

    return extract_result(result)


class TestBrowserValidation:
    @pytest.mark.parametrize(
        "arguments",
        [
            None,
            [],
            {},
            {"action": "nope"},
            {"action": 1},
            {"action": "tabs", "extra": 1},
            {"action": "open"},
            {"action": "open", "url": 123},
            {"action": "open", "url": "https://example.com", "extra": 1},
            {"action": "open", "url": "https://example.com", "new_tab": "yes"},
            {"action": "open", "url": "javascript:alert(1)"},
            {"action": "open", "url": "file:///etc/passwd"},
            {"action": "open", "url": "https://user:pass@example.com/x"},
            {"action": "open", "url": "https://example.com/a b"},
            {"action": "open", "url": "https://example.com\\x"},
            {"action": "open", "url": "http://127.0.0.1:99999/"},
            {"action": "switch"},
            {"action": "switch", "tab_id": "bad id"},
            {"action": "switch", "tab_id": "x" * 40},
            {"action": "follow"},
            {"action": "follow", "name": ""},
            {"action": "follow", "name": "   "},
            {"action": "follow", "name": "line\nbreak"},
            {"action": "follow", "name": "x" * 201},
            {"action": "follow", "name": "Ok", "extra": 1},
            {"action": "wait_text"},
            {"action": "wait_text", "text": ""},
            {"action": "wait_text", "text": "ok", "timeout_s": True},
            {"action": "wait_text", "text": "ok", "timeout_s": "1"},
            {"action": "wait_text", "text": "ok", "timeout_s": 0},
            {"action": "wait_text", "text": "ok", "timeout_s": -1},
            {"action": "wait_text", "text": "ok", "timeout_s": float("inf")},
            {"action": "wait_text", "text": "ok", "timeout_s": 31},
            {"action": "wait_text", "text": "ok", "timeout_s": 1, "extra": 1},
        ],
    )
    def test_invalid_arguments_rejected_without_echo(self, arguments):
        with pytest.raises(BrowserValidationError) as excinfo:
            validate_browser_arguments(arguments)
        message = str(excinfo.value)
        assert message
        if isinstance(arguments, dict) and isinstance(arguments.get("url"), str):
            assert not arguments["url"] or arguments["url"] not in message
        if isinstance(arguments, dict) and isinstance(arguments.get("name"), str):
            assert not arguments["name"].strip() or arguments["name"] not in message
        if isinstance(arguments, dict) and isinstance(arguments.get("text"), str):
            assert not arguments["text"].strip() or arguments["text"] not in message

    def test_valid_arguments_and_defaults(self):
        assert validate_browser_arguments(
            {"action": "open", "url": "http://127.0.0.1:8000/path?x=1#f"}
        ) == {
            "action": "open",
            "url": "http://127.0.0.1:8000/path?x=1#f",
            "new_tab": False,
        }
        assert validate_browser_arguments(
            {"action": "open", "url": "https://example.com/", "new_tab": True}
        )["new_tab"] is True
        assert validate_browser_arguments({"action": "tabs"}) == {"action": "tabs"}
        assert validate_browser_arguments({"action": "inspect"}) == {"action": "inspect"}
        assert validate_browser_arguments({"action": "back"}) == {"action": "back"}
        assert validate_browser_arguments({"action": "switch", "tab_id": "tab-1"}) == {
            "action": "switch",
            "tab_id": "tab-1",
        }
        assert validate_browser_arguments({"action": "follow", "name": "Next"}) == {
            "action": "follow",
            "name": "Next",
        }
        assert validate_browser_arguments(
            {"action": "wait_text", "text": "Done", "timeout_s": 1}
        ) == {"action": "wait_text", "text": "Done", "timeout_s": 1.0}
        assert validate_browser_arguments({"action": "wait_text", "text": "Done"}) == {
            "action": "wait_text",
            "text": "Done",
            "timeout_s": None,
        }

    @pytest.mark.parametrize(
        "arguments",
        [
            {"action": "batch"},
            {"action": "batch", "steps": "tabs"},
            {"action": "batch", "steps": []},
            {"action": "batch", "steps": [{"action": "tabs"}] * 21},
            {"action": "batch", "steps": ["tabs"]},
            {"action": "batch", "steps": [{"action": "batch", "steps": [{"action": "tabs"}]}]},
            {"action": "batch", "steps": [{"action": "tabs", "extra": 1}]},
            {"action": "batch", "steps": [{"action": "nope"}]},
            {"action": "batch", "steps": [{"action": "tabs"}], "extra": 1},
            {"action": "batch", "steps": [{"action": "open", "url": "javascript:alert(1)"}]},
            {"action": "scroll"},
            {"action": "scroll", "dy": True},
            {"action": "scroll", "dy": 1.0},
            {"action": "scroll", "dy": "1"},
            {"action": "scroll", "dy": 2001},
            {"action": "scroll", "dy": -2001},
            {"action": "scroll", "dy": 1, "extra": 1},
            {"action": "click", "name": ""},
            {"action": "click", "name": "   "},
            {"action": "click", "name": "line\nbreak"},
            {"action": "click", "name": "x" * 201},
            {"action": "click", "name": "Save", "extra": 1},
            {"action": "click", "name": "Save", "frame_url": ""},
            {"action": "click", "name": "Save", "frame_url": None},
            {"action": "click", "name": "Save", "frame_url": "http://127.0.0.1:8000/frame?x=1"},
            {"action": "click", "name": "Save", "frame_url": "javascript:alert(1)"},
            {"action": "fill", "name": "Display Name"},
            {"action": "fill", "name": "Display Name", "text": ""},
            {"action": "fill", "name": "Display Name", "text": "line\rbreak"},
            {"action": "fill", "name": "Display Name", "text": "\x00"},
            {"action": "fill", "name": "Display Name", "text": "x" * 10001},
            {"action": "fill", "name": "Display Name", "text": "ok", "extra": 1},
        ],
    )
    def test_invalid_batch_scroll_click_fill_rejected_without_echo(self, arguments):
        with pytest.raises(BrowserValidationError) as excinfo:
            validate_browser_arguments(arguments, allow_interaction=True)
        message = str(excinfo.value)
        assert message
        if isinstance(arguments, dict):
            for key in ("url", "name", "text"):
                value = arguments.get(key)
                if isinstance(value, str) and value.strip():
                    assert value not in message

    def test_interaction_requires_explicit_config_and_batch_prevalidates(self):
        for arguments in (
            {"action": "click", "name": "Save"},
            {"action": "fill", "name": "Display Name", "text": "Ada"},
            {
                "action": "diagram_add_child",
                "frame_url": "https://app.xmind.com/xmind-embed-editor",
                "name": "Central Topic",
            },
            {
                "action": "batch",
                "steps": [
                    {"action": "tabs"},
                    {"action": "fill", "name": "Display Name", "text": "Ada"},
                ],
            },
        ):
            with pytest.raises(BrowserValidationError) as excinfo:
                validate_browser_arguments(arguments)
            assert "allow_interaction" in str(excinfo.value)
        assert validate_browser_arguments(
            {"action": "batch", "steps": [{"action": "tabs"}, {"action": "scroll", "dy": 100}]}
        ) == {
            "action": "batch",
            "steps": [{"action": "tabs"}, {"action": "scroll", "dy": 100}],
        }

    def test_valid_scroll_click_fill_and_batch_arguments(self):
        assert validate_browser_arguments({"action": "scroll", "dy": -2000}) == {
            "action": "scroll",
            "dy": -2000,
        }
        assert validate_browser_arguments({"action": "scroll", "dy": 0}) == {
            "action": "scroll",
            "dy": 0,
        }
        assert validate_browser_arguments(
            {"action": "click", "name": "Apply"}, allow_interaction=True
        ) == {"action": "click", "name": "Apply"}
        assert validate_browser_arguments(
            {
                "action": "click",
                "name": "Apply",
                "frame_url": "http://127.0.0.1:8000/frame",
            },
            allow_interaction=True,
        ) == {
            "action": "click",
            "name": "Apply",
            "frame_url": "http://127.0.0.1:8000/frame",
        }
        assert validate_browser_arguments(
            {"action": "fill", "name": "Note", "text": "line1\nline2\t!"},
            allow_interaction=True,
        ) == {"action": "fill", "name": "Note", "text": "line1\nline2\t!"}
        batch = {
            "action": "batch",
            "steps": [
                {"action": "open", "url": "http://127.0.0.1:8000/", "new_tab": True},
                {"action": "inspect"},
                {"action": "follow", "name": "Next"},
                {"action": "wait_text", "text": "Done", "timeout_s": 2},
                {"action": "tabs"},
                {"action": "switch", "tab_id": "tab-1"},
                {"action": "back"},
                {"action": "scroll", "dy": 400},
                {"action": "fill", "name": "Display Name", "text": "Ada"},
                {"action": "click", "name": "Apply"},
            ],
        }
        assert validate_browser_arguments(batch, allow_interaction=True) == {
            "action": "batch",
            "steps": [
                {
                    "action": "open",
                    "url": "http://127.0.0.1:8000/",
                    "new_tab": True,
                },
                {"action": "inspect"},
                {"action": "follow", "name": "Next"},
                {"action": "wait_text", "text": "Done", "timeout_s": 2.0},
                {"action": "tabs"},
                {"action": "switch", "tab_id": "tab-1"},
                {"action": "back"},
                {"action": "scroll", "dy": 400},
                {"action": "fill", "name": "Display Name", "text": "Ada"},
                {"action": "click", "name": "Apply"},
            ],
        }

    def test_sensitive_and_dangerous_target_classification(self):
        for value in (
            "Password",
            "API Token",
            "Credit Card Number",
            "one-time-code",
            "邮箱",
        ):
            assert _is_sensitive_text(value) is True
        for value in ("Display Name", "Note", "Search", "Comment"):
            assert _is_sensitive_text(value) is False
        for value in ("Delete", "Buy Now", "Send Message", "提交", "Sign Out"):
            assert _is_dangerous_button_name(value) is True
        for value in ("Apply", "Save", "Next", "Add Row"):
            assert _is_dangerous_button_name(value) is False

    def test_field_and_button_rejection_rules(self):
        assert _field_rejection({"tag": "INPUT", "type": "text"}, "Display Name") == ""
        assert _field_rejection({"tag": "INPUT", "type": "search"}, "Search") == ""
        assert _field_rejection({"tag": "TEXTAREA", "type": ""}, "Note") == ""
        for info, name in [
            ({"tag": "INPUT", "type": "password"}, "Password"),
            ({"tag": "INPUT", "type": "file"}, "Avatar"),
            ({"tag": "INPUT", "type": "hidden"}, "Hidden"),
            ({"tag": "INPUT", "type": "number"}, "Count"),
            ({"tag": "INPUT", "type": "text", "name": "password"}, "Display"),
            ({"tag": "INPUT", "type": "text", "autocomplete": "one-time-code"}, "Code"),
            ({"tag": "INPUT", "type": "text", "readOnly": True}, "Display"),
            ({"tag": "INPUT", "type": "text", "hasSensitiveAttr": True}, "Display"),
            ({"tag": "DIV", "type": ""}, "Display"),
        ]:
            assert _field_rejection(info, name), (info, name)
        assert _button_rejection({"tag": "BUTTON", "type": "button"}) == ""
        assert _button_rejection({"tag": "BUTTON", "type": "", "hasForm": False}) == ""
        assert _button_rejection({"tag": "INPUT", "type": "button"}) == ""
        assert (
            _button_rejection(
                _button_info(tag="BUTTON", type="button", role="link", name="Next")
            )
            == ""
        )
        assert (
            _button_rejection(
                _button_info(
                    tag="A",
                    type="",
                    role="button",
                    href="#",
                    hasHref=True,
                    name="Zoom",
                )
            )
            == ""
        )
        assert (
            _button_rejection(
                _button_info(
                    tag="A",
                    type="",
                    role="button",
                    href="#",
                    hasHref=True,
                    name="Zoom",
                    baseTarget="_self",
                )
            )
            == ""
        )
        assert (
            _button_rejection(
                _button_info(
                    tag="H3",
                    type="",
                    role="tab",
                    hasAriaControls=True,
                    name="Tab One",
                )
            )
            == ""
        )
        assert (
            _button_rejection(
                _button_info(
                    tag="A",
                    type="",
                    role="",
                    name="Randomize",
                    hasHref=False,
                    hasChartActionClass=True,
                )
            )
            == ""
        )
        for info in [
            {"tag": "BUTTON", "type": "submit"},
            {"tag": "BUTTON", "type": "reset"},
            {"tag": "BUTTON", "type": "", "hasForm": True},
            {"tag": "INPUT", "type": "submit"},
            {"tag": "DIV", "type": ""},
            {"tag": "BUTTON", "type": "button", "disabled": True},
            {"tag": "BUTTON", "type": "button", "hasFormAttrs": True},
        ]:
            assert _button_rejection(info), info
        for info in [
            _button_info(tag="A", type="", role="", href="#", hasHref=True),
            _button_info(tag="A", type="", role="button", href="/other", hasHref=True),
            _button_info(tag="A", type="", role="button", href="#", hasHref=True, hasForm=True),
            _button_info(tag="A", type="", role="button", href="#", hasHref=True, disabled=True),
            _button_info(tag="A", type="", role="button", href="#", hasHref=True, hasNavAttrs=True),
            _button_info(tag="A", type="", role="button", href="#", hasHref=True, baseHref="/sub/"),
            _button_info(
                tag="A",
                type="",
                role="button",
                href="#",
                hasHref=True,
                baseHref="https://evil.example/",
                hrefUnsafe=True,
            ),
            _button_info(tag="A", type="", role="button", href="#", hasHref=True, baseTarget="_blank"),
            _button_info(tag="A", type="", role="button", href="#", hasHref=True, baseTarget="other"),
            _button_info(tag="A", type="", role="button", href="#", hasHref=True, hrefUnsafe=True),
            _button_info(tag="A", type="", role="button", href="", hasHref=False),
            _button_info(tag="BUTTON", type="button", role="link", hasHref=True),
            _button_info(tag="BUTTON", type="submit", role="link"),
            _button_info(tag="BUTTON", type="", role="link", hasForm=True),
            _button_info(tag="BUTTON", type="button", role="link", disabled=True),
            _button_info(tag="BUTTON", type="button", role="link", hasFormAttrs=True),
            _button_info(tag="BUTTON", type="button", role="link", hasNavAttrs=True),
            _button_info(tag="BUTTON", type="button", role="link", href="#", hasHref=True),
            _button_info(tag="H3", type="", role="tab", hasAriaControls=False),
            _button_info(tag="H3", type="", role="tab", hasAriaControls=True, hasForm=True),
            _button_info(tag="H3", type="", role="tab", hasAriaControls=True, disabled=True),
            _button_info(tag="H3", type="", role="tab", hasAriaControls=True, hasHref=True),
            _button_info(tag="H3", type="", role="tab", hasAriaControls=True, hasNavAttrs=True),
            _button_info(tag="H3", type="", role="", hasAriaControls=True),
            _button_info(tag="DIV", type="", role="tab", hasAriaControls=True),
            _button_info(tag="A", type="", role="", hasHref=False),
            _button_info(
                tag="A", type="", role="", hasHref=False, hasChartActionClass=False
            ),
            _button_info(
                tag="A",
                type="",
                role="",
                href="#",
                hasHref=True,
                hasChartActionClass=True,
            ),
            _button_info(
                tag="A",
                type="",
                role="button",
                hasHref=False,
                hasChartActionClass=True,
            ),
            _button_info(
                tag="A",
                type="",
                role="link",
                hasHref=False,
                hasChartActionClass=True,
            ),
            _button_info(
                tag="A",
                type="",
                role="",
                hasHref=False,
                hasChartActionClass=True,
                hasForm=True,
            ),
            _button_info(
                tag="A",
                type="",
                role="",
                hasHref=False,
                hasChartActionClass=True,
                hasFormAttrs=True,
            ),
            _button_info(
                tag="A",
                type="",
                role="",
                hasHref=False,
                hasChartActionClass=True,
                hasNavAttrs=True,
            ),
            _button_info(
                tag="A",
                type="",
                role="",
                hasHref=False,
                hasChartActionClass=True,
                disabled=True,
            ),
        ]:
            assert _button_rejection(info), info

    def test_narrow_local_dialog_close_rejection_rules(self):
        def close_info(**overrides):
            info = _button_info(
                tag="BUTTON",
                type="",
                role="",
                name="Close",
                hasForm=True,
                hasTypeAttr=False,
                hasFormAttr=False,
                ariaLabel="Close",
                visibleText="×",
                formMatches=True,
                formMethod="dialog",
                formHasAction=False,
                formHasTarget=False,
                formInsideOpenDialog=True,
                hasFormAttrs=False,
            )
            info.update(overrides)
            return info

        assert _button_rejection(close_info(), "Close") == ""
        assert _button_rejection(
            close_info(name="关闭", ariaLabel="关闭", visibleText="关闭"), "关闭"
        ) == ""
        assert _button_rejection(
            close_info(name="Close", ariaLabel="Close", visibleText="Close"), "Close"
        ) == ""

        rejected = [
            (close_info(), None),
            (close_info(), "Continue"),
            (
                close_info(
                    name="Continue",
                    ariaLabel="Continue",
                    visibleText="Continue",
                ),
                "Continue",
            ),
            (close_info(name="Close", ariaLabel="关闭"), "Close"),
            (close_info(name="关闭", ariaLabel="关闭"), "Close"),
            (close_info(ariaLabel=""), "Close"),
            (close_info(visibleText="Continue"), "Close"),
            (close_info(visibleText="× Close"), "Close"),
            (close_info(hasTypeAttr=True), "Close"),
            (
                close_info(type="submit", hasTypeAttr=True),
                "Close",
            ),
            (close_info(role="button"), "Close"),
            (close_info(role="link"), "Close"),
            (close_info(formMethod="get"), "Close"),
            (close_info(formMethod="post"), "Close"),
            (close_info(formMethod=""), "Close"),
            (close_info(formHasAction=True), "Close"),
            (close_info(formHasTarget=True), "Close"),
            (close_info(formMatches=False), "Close"),
            (close_info(formInsideOpenDialog=False), "Close"),
            (close_info(hasFormAttr=True), "Close"),
            (close_info(hasFormAttrs=True), "Close"),
            (close_info(disabled=True), "Close"),
            (close_info(hasNavAttrs=True), "Close"),
            (close_info(hasHref=True), "Close"),
            (close_info(tag="INPUT"), "Close"),
            (close_info(tag="A", hasForm=False), "Close"),
        ]
        for info, request_name in rejected:
            assert _button_rejection(info, request_name), (info, request_name)

    def test_sanitize_url_hides_query_fragment_and_credentials(self):
        assert (
            sanitize_url("https://user:pass@example.com:8443/a/b?token=secret#frag")
            == "https://example.com:8443/a/b"
        )
        assert sanitize_url("http://127.0.0.1:8000/?q=1#x") == "http://127.0.0.1:8000/"
        assert sanitize_url("javascript:alert(1)") == "javascript:alert(1)"
        assert sanitize_url(None) == ""
        assert sanitize_url("http://[::1]:8000/a?q=1") == "http://[::1]:8000/a"

    def test_frame_url_validation_and_batch_propagation(self):
        assert validate_browser_arguments(
            {"action": "inspect", "frame_url": "http://127.0.0.1:8000/frame"}
        ) == {"action": "inspect", "frame_url": "http://127.0.0.1:8000/frame"}
        assert validate_browser_arguments(
            {
                "action": "wait_text",
                "text": "Ready",
                "frame_url": "https://example.com/a%20b",
            }
        ) == {
            "action": "wait_text",
            "text": "Ready",
            "timeout_s": None,
            "frame_url": "https://example.com/a%20b",
        }
        assert validate_browser_arguments(
            {
                "action": "batch",
                "steps": [
                    {
                        "action": "inspect",
                        "frame_url": "http://127.0.0.1:8000/frame",
                    },
                    {
                        "action": "wait_text",
                        "text": "Ready",
                        "frame_url": "http://127.0.0.1:8000/frame",
                    },
                    {
                        "action": "click",
                        "name": "Next",
                        "frame_url": "http://127.0.0.1:8000/frame",
                    },
                ],
            },
            allow_interaction=True,
        )["steps"][2]["frame_url"] == "http://127.0.0.1:8000/frame"
        for value in (
            None,
            123,
            "",
            "javascript:alert(1)",
            "https://example.com/a?x=1",
            "https://example.com/a#frag",
            "https://example.com/a?",
            "https://user:pass@example.com/a",
            "https://example.com/a b",
            "https://example.com/" + "a" * 3000,
        ):
            with pytest.raises(BrowserValidationError) as excinfo:
                validate_browser_arguments({"action": "inspect", "frame_url": value})
            message = str(excinfo.value)
            assert message
            if isinstance(value, str) and value.strip():
                assert value not in message
        with pytest.raises(BrowserValidationError):
            validate_browser_arguments(
                {"action": "wait_text", "text": "Done", "frame_url": None}
            )
        with pytest.raises(BrowserValidationError):
            validate_browser_arguments(
                {"action": "tabs", "frame_url": "http://127.0.0.1:8000/frame"}
            )

    def test_diagram_add_child_validation_gating_and_batch_rejection(self):
        frame_url = "https://app.xmind.com/xmind-embed-editor"
        assert validate_browser_arguments(
            {
                "action": "diagram_add_child",
                "frame_url": frame_url,
                "name": "Central Topic",
            },
            allow_interaction=True,
        ) == {
            "action": "diagram_add_child",
            "frame_url": frame_url,
            "name": "Central Topic",
        }
        with pytest.raises(BrowserValidationError) as excinfo:
            validate_browser_arguments(
                {
                    "action": "diagram_add_child",
                    "frame_url": frame_url,
                    "name": "Central Topic",
                }
            )
        assert "allow_interaction" in str(excinfo.value)

        batch = {
            "action": "batch",
            "steps": [
                {"action": "tabs"},
                {
                    "action": "diagram_add_child",
                    "frame_url": frame_url,
                    "name": "Central Topic",
                },
            ],
        }
        with pytest.raises(BrowserValidationError) as excinfo:
            validate_browser_arguments(batch, allow_interaction=True)
        message = str(excinfo.value)
        assert "batch" in message
        assert frame_url not in message
        assert "Central Topic" not in message

        for arguments in (
            {
                "action": "diagram_add_child",
                "frame_url": "https://example.com/editor",
                "name": "Central Topic",
            },
            {
                "action": "diagram_add_child",
                "frame_url": frame_url + "?x=1",
                "name": "Central Topic",
            },
            {"action": "diagram_add_child", "frame_url": frame_url, "name": ""},
            {
                "action": "diagram_add_child",
                "frame_url": frame_url,
                "name": "line\nbreak",
            },
            {
                "action": "diagram_add_child",
                "frame_url": frame_url,
                "name": "x" * 201,
            },
            {"action": "diagram_add_child", "frame_url": frame_url},
            {
                "action": "diagram_add_child",
                "frame_url": frame_url,
                "name": "Central Topic",
                "extra": 1,
            },
            {"action": "diagram_add_child", "name": "Central Topic"},
            {"action": "diagram_add_child", "frame_url": frame_url},
        ):
            with pytest.raises(BrowserValidationError) as excinfo:
                validate_browser_arguments(arguments, allow_interaction=True)
            message = str(excinfo.value)
            assert message
            for key in ("frame_url", "name"):
                value = arguments.get(key)
                if isinstance(value, str) and value.strip():
                    assert value not in message


class TestBrowserToolRegistration:
    async def test_browser_registered_only_when_config_allows(self, tmp_path):
        cfg = make_config(tmp_path, execute=False, fake_desktop=False)
        manager = TaskManager(cfg, desktop=FakeDesktop())
        app = create_tkydive_app(manager=manager, config=cfg)
        names = {tool.name for tool in await app.list_tools()}
        assert "tkydive.browser" not in names
        assert len(names) == 6
        blocked = _payload(await app.call_tool("tkydive.browser", {"action": "tabs"}))
        assert blocked["ok"] is False
        assert blocked["error"]["type"] == "TaskNotFound"
        await manager.shutdown()

        cfg = make_config(tmp_path, execute=True, fake_desktop=True)
        manager = TaskManager(cfg, desktop=FakeDesktop())
        app = create_tkydive_app(manager=manager, config=cfg)
        names = {tool.name for tool in await app.list_tools()}
        assert "tkydive.browser" not in names
        await manager.shutdown()

        cfg = make_config(tmp_path, execute=True, fake_desktop=False)
        cfg.tkydive.browser.enabled = False
        manager = TaskManager(cfg, desktop=FakeDesktop())
        app = create_tkydive_app(manager=manager, config=cfg)
        names = {tool.name for tool in await app.list_tools()}
        assert "tkydive.browser" not in names
        await manager.shutdown()

    async def test_browser_registered_with_description_and_guard(self, tmp_path):
        cfg = make_config(tmp_path, execute=True, fake_desktop=False)
        cfg.tkydive.browser.enabled = True
        manager = TaskManager(cfg, desktop=FakeDesktop())
        app = create_tkydive_app(manager=manager, config=cfg)
        tools = await app.list_tools()
        names = {tool.name for tool in tools}
        assert "tkydive.browser" in names
        assert len(names) == 7
        browser_tool = next(tool for tool in tools if tool.name == "tkydive.browser")
        description = browser_tool.description or ""
        assert '"action": "open"' in description
        assert "http://127.0.0.1:8000/" in description
        assert "untrusted" in description.lower()
        assert "batch" in description
        assert "allow_interaction" in description
        assert "fill" in description and "click" in description
        assert "diagram_add_child" in description
        assert "foreignObject" in description
        assert "not to repeat" in description.lower()
        assert "click(name, frame_url?)" in description
        assert "button[role=link]" in description
        assert "a[role=button]" in description
        assert "h3[role=tab][aria-controls]" in description
        assert "a.chart-action" in description
        assert "without JavaScript event dispatch or force" in description
        assert app.tkydive_browser is not None

        tabs = _payload(await app.call_tool("tkydive.browser", {"action": "tabs"}))
        assert tabs["ok"] is True
        assert tabs["tabs"] == []
        assert app.tkydive_browser.started is False

        invalid = _payload(
            await app.call_tool(
                "tkydive.browser", {"action": "open", "url": "http://127.0.0.1:1/", "extra": 1}
            )
        )
        assert invalid["ok"] is False
        assert invalid["error"]["type"] == "ValidationError"
        assert app.tkydive_browser.started is False

        await app.tkydive_browser.shutdown()
        await manager.shutdown()

    async def test_missing_playwright_disables_registration(self, tmp_path, monkeypatch):
        import tkydive.browser as browser_module
        import tkydive.server as server_module

        monkeypatch.setattr(browser_module, "playwright_available", lambda: False)
        monkeypatch.setattr(server_module, "playwright_available", lambda: False)
        cfg = make_config(tmp_path, execute=True, fake_desktop=False)
        manager = TaskManager(cfg, desktop=FakeDesktop())
        app = create_tkydive_app(manager=manager, config=cfg)
        names = {tool.name for tool in await app.list_tools()}
        assert "tkydive.browser" not in names
        await manager.shutdown()


class TestBrowserMutexAndEmergency:
    async def test_browser_op_excludes_task_manager_and_vice_versa(self, tmp_path):
        cfg = make_config(tmp_path, execute=True, fake_desktop=False)
        desktop = FakeDesktop()
        manager = TaskManager(cfg, desktop=desktop)
        controller = BrowserController(cfg.tkydive.browser, manager)

        started = await manager.start(actions=[{"action": "wait", "seconds": 5}])
        assert started["ok"] is True
        blocked = await controller.handle({"action": "tabs"})
        assert blocked["ok"] is False
        assert blocked["error"]["type"] == "BusyError"
        await manager.stop(started["task_id"])

        assert await manager.begin_browser_operation() is None
        busy_task = await manager.start(actions=[{"action": "click", "x": 1, "y": 1}])
        assert busy_task["ok"] is False
        assert busy_task["error"]["type"] == "BusyError"
        second = await manager.begin_browser_operation()
        assert second is not None and second["error"]["type"] == "BusyError"
        await manager.end_browser_operation()
        started = await manager.start(actions=[{"action": "click", "x": 1, "y": 1}])
        assert started["ok"] is True
        await manager.stop(started["task_id"])

        await controller.shutdown()
        await manager.shutdown()

    async def test_emergency_stop_blocks_browser_actions(self, tmp_path):
        cfg = make_config(tmp_path, execute=True, fake_desktop=False)
        desktop = FakeDesktop()
        desktop.trigger_emergency_stop("test stop")
        manager = TaskManager(cfg, desktop=desktop)
        controller = BrowserController(cfg.tkydive.browser, manager)
        result = await controller.handle({"action": "tabs"})
        assert result["ok"] is False
        assert result["error"]["type"] == "EmergencyStopEngaged"
        assert controller.started is False
        await controller.shutdown()
        await manager.shutdown()

    async def test_shutdown_blocks_new_browser_calls(self, tmp_path):
        cfg = make_config(tmp_path, execute=True, fake_desktop=False)
        manager = TaskManager(cfg, desktop=FakeDesktop())
        controller = BrowserController(cfg.tkydive.browser, manager)
        result = await controller.handle({"action": "tabs"})
        assert result["ok"] is True
        await controller.shutdown()
        blocked = await controller.handle({"action": "tabs"})
        assert blocked["ok"] is False
        assert blocked["error"]["type"] == "ShutdownError"
        await manager.shutdown()

    async def test_begin_browser_operation_after_manager_shutdown(self, tmp_path):
        cfg = make_config(tmp_path, execute=True, fake_desktop=False)
        manager = TaskManager(cfg, desktop=FakeDesktop())
        await manager.shutdown()
        blocked = await manager.begin_browser_operation()
        assert blocked is not None and blocked["error"]["type"] == "ShutdownError"


class TestBrowserLaunchIsolation:
    async def test_launch_uses_dedicated_edge_context_without_debug_port(
        self, tmp_path, monkeypatch
    ):
        import sys
        import types

        captured: dict = {}

        class FakeContext:
            async def close(self):
                captured["context_closed"] = True

        class FakeBrowser:
            def __init__(self):
                self.kwargs = None

            async def new_context(self, **kwargs):
                captured["context"] = kwargs
                return FakeContext()

            def is_connected(self):
                return True

            async def close(self):
                captured["browser_closed"] = True

        class FakeChromium:
            async def launch(self, **kwargs):
                captured["launch"] = kwargs
                return FakeBrowser()

        class FakePlaywright:
            def __init__(self):
                self.chromium = FakeChromium()

            async def stop(self):
                captured["stopped"] = True

        class Starter:
            async def start(self):
                return FakePlaywright()

        fake_async = types.ModuleType("playwright.async_api")
        fake_async.async_playwright = lambda: Starter()
        fake_root = types.ModuleType("playwright")
        fake_root.async_api = fake_async
        monkeypatch.setitem(sys.modules, "playwright", fake_root)
        monkeypatch.setitem(sys.modules, "playwright.async_api", fake_async)

        cfg = make_config(tmp_path, execute=True, fake_desktop=False)
        cfg.tkydive.browser.headless = True
        manager = TaskManager(cfg, desktop=FakeDesktop())
        controller = BrowserController(cfg.tkydive.browser, manager)
        await controller._ensure_browser()
        launch = captured["launch"]
        assert launch == {"channel": "msedge", "headless": True}
        assert "args" not in launch and "user_data_dir" not in launch
        assert "remote-debugging-port" not in str(launch)
        assert captured["context"] == {"accept_downloads": False}
        await controller.shutdown()
        assert captured.get("context_closed") is True
        assert captured.get("browser_closed") is True
        assert captured.get("stopped") is True
        await manager.shutdown()


class _FakeResponse:
    def __init__(self, status: int, url: str):
        self.status = status
        self.url = url
        self.request = None


class _FakeLocator:
    def __init__(self, visible: bool):
        self.visible = visible
        self.first = self

    async def is_visible(self):
        return self.visible


class _FakeFrame:
    def __init__(
        self,
        url: str,
        *,
        inspect=None,
        visible_text: str | None = None,
        detached: bool = False,
        child_frames=None,
    ):
        self.url = url
        self.inspect = inspect
        self.visible_text = visible_text
        self.detached = detached
        self.child_frames = list(child_frames or [])
        self.evaluate_calls = []
        self.text_queries = []

    def is_detached(self):
        return self.detached

    async def evaluate(self, script, arg=None):
        self.evaluate_calls.append((script, arg))
        return self.inspect

    def get_by_text(self, text, exact=False):
        self.text_queries.append((text, exact))
        return _FakeLocator(
            self.visible_text is not None and text in self.visible_text
        )


class _FakeMainFrame:
    def __init__(self, child_frames=None):
        self.child_frames = list(child_frames or [])


class _FakePage:
    def __init__(
        self,
        *,
        response=None,
        goto_error=None,
        load_error=None,
        load_delay=False,
        dom=None,
        inspect=None,
        title="Delayed",
        url="http://127.0.0.1:8000/delayed",
        visible_text: str | None = None,
        main_frame=None,
    ):
        self.response = response
        self.goto_error = goto_error
        self.load_error = load_error
        self.load_delay = load_delay
        self.dom = dom
        self.inspect = inspect
        self._title = title
        self.url = url
        self.visible_text = visible_text
        self.main_frame = main_frame if main_frame is not None else _FakeMainFrame()
        self.goto_kwargs = None
        self.goto_calls = []
        self.load_calls = []
        self.evaluate_calls = []
        self.text_queries = []

    def is_closed(self):
        return False

    async def goto(self, url, **kwargs):
        self.goto_kwargs = kwargs
        self.goto_calls.append(("goto", url, kwargs))
        if self.goto_error is not None:
            raise self.goto_error
        return self.response

    async def go_back(self, **kwargs):
        self.goto_kwargs = kwargs
        self.goto_calls.append(("go_back", None, kwargs))
        if self.goto_error is not None:
            raise self.goto_error
        return self.response

    async def wait_for_load_state(self, state, timeout=None):
        self.load_calls.append((state, timeout))
        if self.load_delay and timeout:
            await asyncio.sleep(max(0, timeout) / 1000.0)
        if self.load_error is not None:
            raise self.load_error

    async def evaluate(self, script, arg=None):
        self.evaluate_calls.append((script, arg))
        if callable(self.dom):
            return self.dom(self)
        if self.dom is not None:
            return self.dom
        return self.inspect

    def get_by_text(self, text, exact=False):
        self.text_queries.append((text, exact))
        return _FakeLocator(
            self.visible_text is not None and text in self.visible_text
        )

    async def title(self):
        return self._title


class _ClickCandidate:
    def __init__(
        self,
        info,
        *,
        visible=True,
        click_error=None,
        click_hook=None,
    ):
        self.info = info
        self.visible = visible
        self.click_error = click_error
        self.click_hook = click_hook
        self.click_calls = []
        self.evaluate_calls = []

    async def is_visible(self):
        return self.visible

    async def evaluate(self, script, arg=None):
        self.evaluate_calls.append((script, arg))
        return self.info

    async def click(self, **kwargs):
        self.click_calls.append(kwargs)
        if self.click_hook is not None:
            self.click_hook()
        if self.click_error is not None:
            raise self.click_error


class _ClickLocator:
    def __init__(self, candidates):
        self.candidates = list(candidates)

    async def count(self):
        return len(self.candidates)

    def nth(self, index):
        return self.candidates[index]

    def and_(self, other):
        allowed = {id(candidate) for candidate in other.candidates}
        return _ClickLocator(
            [
                candidate
                for candidate in self.candidates
                if id(candidate) in allowed
            ]
        )


def _click_candidate_name_matches(candidate, name, exact):
    if name is None:
        return True
    info = getattr(candidate, "info", None)
    if not isinstance(info, dict):
        return True
    candidate_name = info.get("name")
    if not isinstance(candidate_name, str):
        return True
    if exact:
        return candidate_name == name
    return str(name).lower() in candidate_name.lower()


class _ClickTargetMixin:
    def _init_click_target(self, role_candidates=None, selector_candidates=None):
        if isinstance(role_candidates, dict):
            self.role_candidates = {
                role: list(candidates)
                for role, candidates in role_candidates.items()
            }
        else:
            self.role_candidates = {"button": list(role_candidates or [])}
        self.selector_candidates = {
            key: list(value) for key, value in (selector_candidates or {}).items()
        }
        self.role_queries = []
        self.selector_queries = []

    def get_by_role(self, role, name=None, exact=False):
        self.role_queries.append((role, name, exact))
        candidates = [
            candidate
            for candidate in self.role_candidates.get(role, [])
            if _click_candidate_name_matches(candidate, name, exact)
        ]
        return _ClickLocator(candidates)

    def locator(self, selector):
        self.selector_queries.append(selector)
        return _ClickLocator(self.selector_candidates.get(selector, []))

    def get_by_text(self, text, exact=False):
        self.text_queries.append((text, exact))
        pool = []
        seen = set()
        for candidates in list(self.role_candidates.values()) + list(
            self.selector_candidates.values()
        ):
            for candidate in candidates:
                if id(candidate) in seen:
                    continue
                seen.add(id(candidate))
                pool.append(candidate)
        return _ClickLocator(
            [
                candidate
                for candidate in pool
                if _click_candidate_name_matches(candidate, text, exact)
            ]
        )


class _ClickFrame(_ClickTargetMixin, _FakeFrame):
    def __init__(
        self,
        url,
        *,
        role_candidates=None,
        selector_candidates=None,
        detached=False,
        child_frames=None,
    ):
        _FakeFrame.__init__(
            self,
            url,
            detached=detached,
            child_frames=child_frames,
        )
        self._init_click_target(role_candidates, selector_candidates)


class _ClickPage(_ClickTargetMixin, _FakePage):
    def __init__(
        self,
        *,
        role_candidates=None,
        selector_candidates=None,
        main_frame=None,
        title="Click Page",
        url="http://127.0.0.1:8000/click",
    ):
        _FakePage.__init__(
            self, title=title, url=url, main_frame=main_frame or _FakeMainFrame()
        )
        self._init_click_target(role_candidates, selector_candidates)


def _button_info(**overrides):
    info = {
        "tag": "BUTTON",
        "type": "button",
        "role": "",
        "name": "Apply",
        "hasHref": False,
        "hasChartActionClass": False,
        "href": "",
        "baseHref": "",
        "baseTarget": "",
        "hrefUnsafe": False,
        "hasAriaControls": False,
        "hasForm": False,
        "disabled": False,
        "hasFormAttrs": False,
        "hasNavAttrs": False,
    }
    info.update(overrides)
    return info


class _FakeDiagramCandidate:
    def __init__(
        self,
        info,
        *,
        visible=True,
        click_hook=None,
        click_error=None,
        box=None,
        hit=None,
    ):
        self.info = info
        self.visible = visible
        self.click_hook = click_hook
        self.click_error = click_error
        self.box = (
            dict(box)
            if box is not None
            else {"x": 10.0, "y": 20.0, "width": 120.0, "height": 30.0}
        )
        self.hit = (
            dict(hit) if hit is not None else {"ok": True, "inOwnText": True}
        )
        self.click_calls = []
        self.scroll_calls = []
        self.box_calls = []
        self.evaluate_calls = []

    async def is_visible(self):
        return self.visible

    def contains_point(self, x, y):
        left = float(self.box["x"])
        top = float(self.box["y"])
        return (
            left <= x <= left + float(self.box["width"])
            and top <= y <= top + float(self.box["height"])
        )

    async def evaluate(self, script, arg=None):
        self.evaluate_calls.append((script, arg))
        if "isInteractive" in script:
            return dict(self.hit)
        return self.info

    async def scroll_into_view_if_needed(self, **kwargs):
        self.scroll_calls.append(kwargs)

    async def bounding_box(self, **kwargs):
        self.box_calls.append(kwargs)
        return dict(self.box)

    async def click(self, **kwargs):
        self.click_calls.append(kwargs)
        if self.click_hook is not None:
            self.click_hook()
        if self.click_error is not None:
            raise self.click_error


class _FakeDiagramLocator:
    def __init__(self, candidates):
        self.candidates = list(candidates)

    async def count(self):
        return len(self.candidates)

    def nth(self, index):
        return self.candidates[index]


class _FakeFrameElement:
    def __init__(self, frame):
        self.frame = frame
        self.evaluate_calls = []

    async def evaluate(self, script, arg=None):
        self.evaluate_calls.append((script, arg))
        point = arg if isinstance(arg, dict) else {}
        return self.frame.hit_at(point.get("x"), point.get("y"))


_DEFAULT_DIAGRAM_FOCUS = {
    "hasFocus": True,
    "editing": False,
    "activeTag": "DIV",
    "sheetActive": True,
    "activeInSheet": True,
    "readyState": "complete",
    "fontsStatus": "loaded",
    "targetFound": True,
    "toolbarReady": True,
    "toolbarReason": "ready",
    "toolbarLabel": "Subtopic",
    "activeRect": [0.0, 0.0, 202.0, 35.0],
    "targetRect": [10.0, 10.0, 200.0, 40.0],
}


class _FakeDiagramFrame(_FakeFrame):
    def __init__(self, url, *, candidates=None, count=1, focus=None, main_hit=True):
        super().__init__(url)
        self.candidates = list(candidates or [])
        self.count_value = count
        self._focus_base = dict(_DEFAULT_DIAGRAM_FOCUS)
        self.focus = dict(self._focus_base) if focus is None else focus
        self.focus_calls = 0
        self.main_hit = main_hit
        self.frame_element_obj = _FakeFrameElement(self)
        self.locator_selectors = []

    def hit_at(self, x, y):
        if callable(self.main_hit):
            return bool(self.main_hit(x, y))
        return bool(self.main_hit)

    async def frame_element(self):
        return self.frame_element_obj

    def locator(self, selector):
        self.locator_selectors.append(selector)
        return _FakeDiagramLocator(self.candidates)

    async def evaluate(self, script, arg=None):
        self.evaluate_calls.append((script, arg))
        if "hasFocus" in script:
            value = self.focus
            if callable(value):
                value = value(self.focus_calls)
            self.focus_calls += 1
            if isinstance(value, dict):
                merged = dict(self._focus_base)
                merged.update(value)
                return merged
            return value
        if "count: nodes.length" in script:
            return {"count": self.count_value}
        return None


class _FakeMouse:
    def __init__(self, page):
        self.page = page
        self.clicks = []

    async def click(self, x, y, **kwargs):
        self.clicks.append({"x": x, "y": y, **kwargs})
        for frame in reversed(self.page.main_frame.child_frames):
            candidates = getattr(frame, "candidates", None) or []
            for candidate in reversed(candidates):
                if candidate.contains_point(x, y):
                    await candidate.click()
                    return


class _FakeKeyboard:
    def __init__(self, on_press=None):
        self.on_press = on_press
        self.press_calls = []

    async def press(self, key):
        self.press_calls.append(key)
        if self.on_press is not None:
            self.on_press(key)


class _FakeDiagramPage(_FakePage):
    def __init__(self, url, frames, *, on_tab=None):
        super().__init__(
            url=url,
            main_frame=_FakeMainFrame(frames),
            title="Mind Map Maker",
        )
        self.keyboard = _FakeKeyboard(on_press=on_tab)
        self.mouse = _FakeMouse(self)


class TestBrowserNavigationAndInspect:
    def _controller(self, tmp_path, timeout_s=5.0):
        cfg = make_config(tmp_path, execute=True, fake_desktop=False)
        cfg.tkydive.browser.timeout_s = timeout_s
        manager = TaskManager(cfg, desktop=FakeDesktop())
        return BrowserController(cfg.tkydive.browser, manager), manager

    async def test_commit_then_partial_dom_is_reported_honestly(self, tmp_path):
        page = _FakePage(
            response=_FakeResponse(200, "http://127.0.0.1:8000/delayed"),
            load_error=TimeoutError("domcontentloaded pending"),
            dom={"title": "Delayed", "hasBody": True, "hasText": True},
        )
        controller, manager = self._controller(tmp_path)
        result = await controller._goto(
            "open", page, "tab-1", "http://127.0.0.1:8000/delayed"
        )
        assert page.goto_kwargs["wait_until"] == "commit"
        assert page.load_calls
        assert page.load_calls[0][0] == "domcontentloaded"
        assert 1 <= page.load_calls[0][1] <= 1500
        assert result["ok"] is True
        assert result["readiness"] == "partial"
        assert result["inspect_available"] is True
        assert result["wait_text_available"] is True
        assert isinstance(result["elapsed_ms"], int)
        await controller.shutdown()
        await manager.shutdown()

    async def test_http_error_is_never_success_and_empty_page_times_out(self, tmp_path):
        error_page = _FakePage(
            response=_FakeResponse(404, "http://127.0.0.1:8000/missing"),
            dom={"title": "Not Found", "hasBody": True, "hasText": True},
            title="Not Found",
            url="http://127.0.0.1:8000/missing",
        )
        controller, manager = self._controller(tmp_path)
        result = await controller._goto(
            "open", error_page, "tab-1", "http://127.0.0.1:8000/missing"
        )
        assert result["ok"] is False
        assert result["error"]["type"] == "HttpError"
        assert result["status"] == 404
        assert "inspect_available" not in result

        empty_page = _FakePage(
            response=_FakeResponse(200, "http://127.0.0.1:8000/empty"),
            dom={"title": "", "hasBody": False, "hasText": False},
            title="",
            url="http://127.0.0.1:8000/empty",
        )
        with pytest.raises(BrowserOperationError) as excinfo:
            await controller._goto(
                "open", empty_page, "tab-1", "http://127.0.0.1:8000/empty"
            )
        assert excinfo.value.kind == "TimeoutError"
        assert excinfo.value.extra["readiness"] == "empty"
        assert isinstance(excinfo.value.extra["elapsed_ms"], int)

        no_response = _FakePage(response=None)
        with pytest.raises(BrowserOperationError) as excinfo:
            await controller._goto(
                "open", no_response, "tab-1", "http://127.0.0.1:8000/none"
            )
        assert excinfo.value.kind == "TimeoutError"
        assert excinfo.value.extra["status"] is None
        await controller.shutdown()
        await manager.shutdown()

    async def test_delayed_body_is_polled_until_readable_without_renavigation(
        self, tmp_path
    ):
        t0 = 0.0

        def dom_provider(page):
            if time.monotonic() - t0 < 0.25:
                return {
                    "title": "Delayed Body",
                    "hasBody": False,
                    "hasText": False,
                    "readyState": "interactive",
                }
            return {
                "title": "Delayed Body",
                "hasBody": True,
                "hasText": True,
                "readyState": "complete",
            }

        page = _FakePage(
            response=_FakeResponse(200, "http://127.0.0.1:8000/delayed-body"),
            dom=dom_provider,
            title="Delayed Body",
            url="http://127.0.0.1:8000/delayed-body",
        )
        controller, manager = self._controller(tmp_path, timeout_s=5.0)
        t0 = time.monotonic()
        started = time.perf_counter()
        result = await controller._goto(
            "open", page, "tab-1", "http://127.0.0.1:8000/delayed-body"
        )
        elapsed = time.perf_counter() - started
        assert result["ok"] is True
        assert result["readiness"] == "complete"
        assert result["status"] == 200
        assert result["title"] == "Delayed Body"
        assert result["inspect_available"] is True
        assert result["wait_text_available"] is True
        assert result["elapsed_ms"] >= 200
        assert 0.2 <= elapsed < 2.0
        assert len(page.goto_calls) == 1
        assert len(page.load_calls) == 1
        assert len(page.evaluate_calls) >= 3
        await controller.shutdown()
        await manager.shutdown()

    async def test_slow_script_returns_partial_after_short_initial_wait(self, tmp_path):
        page = _FakePage(
            response=_FakeResponse(200, "http://127.0.0.1:8000/slow-script"),
            load_error=TimeoutError("domcontentloaded pending"),
            load_delay=True,
            dom={
                "title": "Delayed Script",
                "hasBody": True,
                "hasText": True,
                "readyState": "loading",
            },
            title="Delayed Script",
            url="http://127.0.0.1:8000/slow-script",
        )
        controller, manager = self._controller(tmp_path, timeout_s=5.0)
        started = time.perf_counter()
        result = await controller._goto(
            "open", page, "tab-1", "http://127.0.0.1:8000/slow-script"
        )
        elapsed = time.perf_counter() - started
        assert result["ok"] is True
        assert result["readiness"] == "partial"
        assert result["inspect_available"] is True
        assert result["wait_text_available"] is True
        assert len(page.goto_calls) == 1
        assert len(page.load_calls) == 1
        state, timeout_ms = page.load_calls[0]
        assert state == "domcontentloaded"
        assert 1 <= timeout_ms <= 300
        assert 0.15 <= elapsed < 1.0
        assert len(page.evaluate_calls) == 1
        await controller.shutdown()
        await manager.shutdown()

    async def test_loading_ready_state_is_partial_even_when_domcontentloaded_waits(
        self, tmp_path
    ):
        page = _FakePage(
            response=_FakeResponse(200, "http://127.0.0.1:8000/loading"),
            dom={
                "title": "Loading Scripts",
                "hasBody": True,
                "hasText": True,
                "readyState": "loading",
            },
            title="Loading Scripts",
            url="http://127.0.0.1:8000/loading",
        )
        controller, manager = self._controller(tmp_path, timeout_s=5.0)
        result = await controller._goto(
            "open", page, "tab-1", "http://127.0.0.1:8000/loading"
        )
        assert result["ok"] is True
        assert result["readiness"] == "partial"
        assert page.load_calls
        assert len(page.evaluate_calls) == 1
        await controller.shutdown()
        await manager.shutdown()

    async def test_interactive_ready_state_is_partial_until_domcontentloaded(
        self, tmp_path
    ):
        page = _FakePage(
            response=_FakeResponse(200, "http://127.0.0.1:8000/defer"),
            load_error=TimeoutError("domcontentloaded pending"),
            load_delay=True,
            dom={
                "title": "Defer Script",
                "hasBody": True,
                "hasText": True,
                "readyState": "interactive",
            },
            title="Defer Script",
            url="http://127.0.0.1:8000/defer",
        )
        controller, manager = self._controller(tmp_path, timeout_s=5.0)
        started = time.perf_counter()
        result = await controller._goto(
            "open", page, "tab-1", "http://127.0.0.1:8000/defer"
        )
        elapsed = time.perf_counter() - started
        assert result["ok"] is True
        assert result["readiness"] == "partial"
        assert result["inspect_available"] is True
        assert result["wait_text_available"] is True
        assert 0.15 <= elapsed < 1.0
        assert len(page.load_calls) == 1
        assert len(page.evaluate_calls) == 1
        await controller.shutdown()
        await manager.shutdown()

    async def test_interactive_ready_state_is_complete_after_domcontentloaded(
        self, tmp_path
    ):
        page = _FakePage(
            response=_FakeResponse(200, "http://127.0.0.1:8000/interactive"),
            dom={
                "title": "Interactive Page",
                "hasBody": True,
                "hasText": True,
                "readyState": "interactive",
            },
            title="Interactive Page",
            url="http://127.0.0.1:8000/interactive",
        )
        controller, manager = self._controller(tmp_path, timeout_s=5.0)
        result = await controller._goto(
            "open", page, "tab-1", "http://127.0.0.1:8000/interactive"
        )
        assert result["ok"] is True
        assert result["readiness"] == "complete"
        assert result["inspect_available"] is True
        assert len(page.load_calls) == 1
        assert len(page.evaluate_calls) == 1
        await controller.shutdown()
        await manager.shutdown()

    async def test_empty_page_polling_is_capped_and_reports_empty(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.setattr("tkydive.browser._NAV_READY_MAX_WAIT_S", 0.3)
        page = _FakePage(
            response=_FakeResponse(200, "http://127.0.0.1:8000/empty"),
            dom={
                "title": "",
                "hasBody": False,
                "hasText": False,
                "readyState": "complete",
            },
            title="",
            url="http://127.0.0.1:8000/empty",
        )
        controller, manager = self._controller(tmp_path, timeout_s=5.0)
        started = time.perf_counter()
        with pytest.raises(BrowserOperationError) as excinfo:
            await controller._goto(
                "open", page, "tab-1", "http://127.0.0.1:8000/empty"
            )
        elapsed = time.perf_counter() - started
        assert excinfo.value.kind == "TimeoutError"
        assert excinfo.value.extra["readiness"] == "empty"
        assert excinfo.value.extra["status"] == 200
        assert 0.25 <= elapsed < 1.5
        assert len(page.goto_calls) == 1
        assert len(page.evaluate_calls) >= 2
        await controller.shutdown()
        await manager.shutdown()

    async def test_navigation_polling_honors_short_deadline(self, tmp_path):
        t0 = 0.0

        def dom_provider(page):
            if time.monotonic() - t0 < 0.5:
                return {
                    "title": "",
                    "hasBody": False,
                    "hasText": False,
                    "readyState": "loading",
                }
            return {
                "title": "Late Body",
                "hasBody": True,
                "hasText": True,
                "readyState": "complete",
            }

        page = _FakePage(
            response=_FakeResponse(200, "http://127.0.0.1:8000/late"),
            dom=dom_provider,
            title="Late Body",
            url="http://127.0.0.1:8000/late",
        )
        controller, manager = self._controller(tmp_path, timeout_s=5.0)
        t0 = time.monotonic()
        deadline = time.monotonic() + 0.15
        started = time.perf_counter()
        with pytest.raises(BrowserOperationError) as excinfo:
            await controller._goto(
                "open",
                page,
                "tab-1",
                "http://127.0.0.1:8000/late",
                deadline=deadline,
            )
        elapsed = time.perf_counter() - started
        assert excinfo.value.kind == "TimeoutError"
        assert excinfo.value.extra["readiness"] == "empty"
        assert 0.1 <= elapsed < 0.8
        assert len(page.goto_calls) == 1

        expired_page = _FakePage(
            response=_FakeResponse(200, "http://127.0.0.1:8000/late")
        )
        with pytest.raises(BrowserOperationError) as excinfo:
            await controller._goto(
                "open",
                expired_page,
                "tab-1",
                "http://127.0.0.1:8000/late",
                deadline=time.monotonic() - 1,
            )
        assert excinfo.value.kind == "TimeoutError"
        assert expired_page.goto_calls == []
        await controller.shutdown()
        await manager.shutdown()

    async def test_http_error_never_polls_or_retries(self, tmp_path):
        page = _FakePage(
            response=_FakeResponse(500, "http://127.0.0.1:8000/missing"),
            dom={
                "title": "",
                "hasBody": False,
                "hasText": False,
                "readyState": "complete",
            },
            title="Server Error",
            url="http://127.0.0.1:8000/missing",
        )
        controller, manager = self._controller(tmp_path, timeout_s=5.0)
        started = time.perf_counter()
        result = await controller._goto(
            "open", page, "tab-1", "http://127.0.0.1:8000/missing"
        )
        elapsed = time.perf_counter() - started
        assert result["ok"] is False
        assert result["error"]["type"] == "HttpError"
        assert result["status"] == 500
        assert result["readiness"] == "empty"
        assert elapsed < 0.5
        assert len(page.goto_calls) == 1
        assert len(page.load_calls) == 1
        assert len(page.evaluate_calls) == 1
        await controller.shutdown()
        await manager.shutdown()

    async def test_navigation_polling_checks_emergency_stop(self, tmp_path):
        page = _FakePage(
            response=_FakeResponse(200, "http://127.0.0.1:8000/empty"),
            dom={
                "title": "",
                "hasBody": False,
                "hasText": False,
                "readyState": "complete",
            },
            title="",
            url="http://127.0.0.1:8000/empty",
        )
        controller, manager = self._controller(tmp_path, timeout_s=5.0)

        async def trigger_later():
            await asyncio.sleep(0.15)
            controller.manager.desktop.trigger_emergency_stop("test stop")

        task = asyncio.create_task(trigger_later())
        started = time.perf_counter()
        try:
            with pytest.raises(BrowserOperationError) as excinfo:
                await controller._goto(
                    "open", page, "tab-1", "http://127.0.0.1:8000/empty"
                )
        finally:
            await task
        elapsed = time.perf_counter() - started
        assert excinfo.value.kind == "EmergencyStopEngaged"
        assert elapsed < 1.0
        assert len(page.goto_calls) == 1
        await controller.shutdown()
        await manager.shutdown()

    async def test_inspect_uses_one_bounded_batch_read(self, tmp_path):
        page = _FakePage(
            inspect={
                "links": [
                    {"name": "Page Two", "href": "/page2?secret=abc#frag"},
                    {"name": "JS Link", "href": "javascript:alert(1)"},
                    {"name": "", "href": ""},
                ],
                "buttons": [{"name": "Submit"}, {"name": ""}],
            }
        )
        controller, manager = self._controller(tmp_path)
        controller._pages = {"tab-1": page}
        controller._current_tab = "tab-1"
        result = await controller._inspect()
        assert result["ok"] is True
        assert result["links"] == [
            {"name": "Page Two", "url": "http://127.0.0.1:8000/page2"},
            {"name": "JS Link", "url": None},
        ]
        assert result["buttons"] == ["Submit"]
        assert len(page.evaluate_calls) == 1
        script, arg = page.evaluate_calls[0]
        assert "querySelectorAll" in script
        assert "a.chart-action:not([href]):not([role])" in script
        assert arg == {"limit": 40, "scan": 200}
        assert "secret" not in str(result)
        await controller.shutdown()
        await manager.shutdown()

    async def test_inspect_main_reports_bounded_sanitized_child_frames(self, tmp_path):
        children = [
            _FakeFrame("http://127.0.0.1:8000/frame-a?token=secret#frag"),
            _FakeFrame("https://example.com/svg?x=1"),
            _FakeFrame("about:blank"),
            _FakeFrame("http://127.0.0.1:8000/detached", detached=True),
        ] + [
            _FakeFrame(f"http://127.0.0.1:8000/frame-{index}")
            for index in range(25)
        ]
        page = _FakePage(
            inspect={"links": [], "buttons": []},
            main_frame=_FakeMainFrame(children),
        )
        controller, manager = self._controller(tmp_path)
        controller._pages = {"tab-1": page}
        controller._current_tab = "tab-1"
        result = await controller._inspect()
        assert result["frames"][:2] == [
            "http://127.0.0.1:8000/frame-a",
            "https://example.com/svg",
        ]
        assert len(result["frames"]) == 20
        assert "about:blank" not in result["frames"]
        assert "http://127.0.0.1:8000/detached" not in result["frames"]
        assert result["truncated"] is True
        assert "secret" not in str(result)
        assert page.evaluate_calls[0][1] == {"limit": 40, "scan": 200}
        await controller.shutdown()
        await manager.shutdown()

    async def test_inspect_selected_frame_lists_svg_text_without_input_values(self, tmp_path):
        frame = _FakeFrame(
            "http://127.0.0.1:8000/frame?token=secret#frag",
            inspect={
                "links": [{"name": "Inner", "href": "/inner?x=1#frag"}],
                "buttons": [{"name": "Go"}],
                "svgTexts": [
                    "Chart A",
                    "  long\ttext " + "x" * 200,
                    "",
                ]
                + [f"label-{index}" for index in range(25)],
            },
        )
        page = _FakePage(
            main_frame=_FakeMainFrame(
                [_FakeFrame("http://127.0.0.1:8000/other"), frame]
            )
        )
        controller, manager = self._controller(tmp_path)
        controller._pages = {"tab-1": page}
        controller._current_tab = "tab-1"
        result = await controller._inspect("http://127.0.0.1:8000/frame")
        assert result["ok"] is True
        assert result["frame_url"] == "http://127.0.0.1:8000/frame"
        assert result["links"] == [
            {"name": "Inner", "url": "http://127.0.0.1:8000/inner"}
        ]
        assert result["buttons"] == ["Go"]
        assert result["svg_texts"][0] == "Chart A"
        assert len(result["svg_texts"]) == 20
        assert len(result["svg_texts"][1]) <= 80
        assert result["truncated"] is True
        assert page.evaluate_calls == []
        assert len(frame.evaluate_calls) == 1
        script, arg = frame.evaluate_calls[0]
        assert arg == {"limit": 40, "scan": 200, "svgLimit": 20}
        assert "svg text" in script
        assert 'svg foreignObject[data-view-type="text"]' in script
        assert "innerText" in script
        assert "isContentEditable" in script
        assert "contenteditable" in script
        assert "input, textarea, select" in script
        assert ".value" not in script
        assert "secret" not in str(result)
        await controller.shutdown()
        await manager.shutdown()

    async def test_frame_selection_rejects_ambiguous_missing_and_nested_frames(self, tmp_path):
        first = _FakeFrame("http://127.0.0.1:8000/frame?a=1")
        second = _FakeFrame("http://127.0.0.1:8000/frame#frag")
        nested = _FakeFrame("http://127.0.0.1:8000/nested")
        parent = _FakeFrame(
            "http://127.0.0.1:8000/other", child_frames=[nested]
        )
        page = _FakePage(main_frame=_FakeMainFrame([first, second, parent]))
        controller, manager = self._controller(tmp_path)
        controller._pages = {"tab-1": page}
        controller._current_tab = "tab-1"
        with pytest.raises(BrowserOperationError) as excinfo:
            await controller._inspect("http://127.0.0.1:8000/frame")
        assert excinfo.value.kind == "AmbiguousFrame"
        assert first.evaluate_calls == [] and second.evaluate_calls == []
        with pytest.raises(BrowserOperationError) as excinfo:
            await controller._inspect("http://127.0.0.1:8000/nested")
        assert excinfo.value.kind == "FrameNotFound"
        assert nested.evaluate_calls == []
        await controller.shutdown()
        await manager.shutdown()

    async def test_frame_inspect_respects_expired_deadline(self, tmp_path):
        import time

        frame = _FakeFrame("http://127.0.0.1:8000/frame")
        page = _FakePage(main_frame=_FakeMainFrame([frame]))
        controller, manager = self._controller(tmp_path)
        controller._pages = {"tab-1": page}
        controller._current_tab = "tab-1"
        with pytest.raises(BrowserOperationError) as excinfo:
            await controller._inspect(
                "http://127.0.0.1:8000/frame", deadline=time.monotonic() - 1
            )
        assert excinfo.value.kind == "TimeoutError"
        assert frame.evaluate_calls == []
        await controller.shutdown()
        await manager.shutdown()

    async def test_wait_text_uses_selected_frame_and_preserves_main_page_behavior(
        self, tmp_path
    ):
        frame = _FakeFrame(
            "http://127.0.0.1:8000/frame?token=secret", visible_text="Ready now"
        )
        page = _FakePage(main_frame=_FakeMainFrame([frame]))
        controller, manager = self._controller(tmp_path)
        controller._pages = {"tab-1": page}
        controller._current_tab = "tab-1"
        result = await controller._wait_text(
            "Ready", 0.2, frame_url="http://127.0.0.1:8000/frame"
        )
        assert result["ok"] is True
        assert result["found"] is True
        assert result["frame_url"] == "http://127.0.0.1:8000/frame"
        assert frame.text_queries == [("Ready", False)]
        assert page.text_queries == []
        assert "secret" not in str(result)

        main_page = _FakePage(visible_text="Hello main")
        controller._pages = {"tab-1": main_page}
        main_result = await controller._wait_text("Hello", 0.1)
        assert main_result["found"] is True
        assert "frame_url" not in main_result
        assert main_page.text_queries == [("Hello", False)]

        with pytest.raises(BrowserOperationError) as excinfo:
            await controller._wait_text(
                "Ready", 0.1, frame_url="http://127.0.0.1:8000/missing"
            )
        assert excinfo.value.kind == "FrameNotFound"
        await controller.shutdown()
        await manager.shutdown()

    async def test_wait_text_frame_url_waits_for_delayed_child_frame(self, tmp_path):
        import time

        frame = _FakeFrame(
            "http://127.0.0.1:8000/frame", visible_text="Ready now"
        )
        page = _FakePage(main_frame=_FakeMainFrame([]))
        controller, manager = self._controller(tmp_path)
        controller._pages = {"tab-1": page}
        controller._current_tab = "tab-1"

        async def add_frame_later():
            await asyncio.sleep(0.25)
            page.main_frame.child_frames.append(frame)

        task = asyncio.create_task(add_frame_later())
        started = time.perf_counter()
        try:
            result = await controller._wait_text(
                "Ready", 2.0, frame_url="http://127.0.0.1:8000/frame"
            )
        finally:
            await task
        elapsed = time.perf_counter() - started
        assert result["ok"] is True
        assert result["found"] is True
        assert result["frame_url"] == "http://127.0.0.1:8000/frame"
        assert elapsed >= 0.2
        assert frame.text_queries == [("Ready", False)]
        await controller.shutdown()
        await manager.shutdown()

    async def test_wait_text_frame_url_timeout_ambiguity_and_emergency(self, tmp_path):
        import time

        page = _FakePage(main_frame=_FakeMainFrame([]))
        controller, manager = self._controller(tmp_path)
        controller._pages = {"tab-1": page}
        controller._current_tab = "tab-1"

        started = time.perf_counter()
        with pytest.raises(BrowserOperationError) as excinfo:
            await controller._wait_text(
                "Ready", 0.25, frame_url="http://127.0.0.1:8000/frame"
            )
        elapsed = time.perf_counter() - started
        assert excinfo.value.kind == "FrameNotFound"
        assert elapsed >= 0.2

        page.main_frame.child_frames = [
            _FakeFrame("http://127.0.0.1:8000/frame"),
            _FakeFrame("http://127.0.0.1:8000/frame"),
        ]
        started = time.perf_counter()
        with pytest.raises(BrowserOperationError) as excinfo:
            await controller._wait_text(
                "Ready", 2.0, frame_url="http://127.0.0.1:8000/frame"
            )
        elapsed = time.perf_counter() - started
        assert excinfo.value.kind == "AmbiguousFrame"
        assert elapsed < 0.5

        page.main_frame.child_frames = []

        async def trigger_emergency_later():
            await asyncio.sleep(0.15)
            controller.manager.desktop.trigger_emergency_stop("test stop")

        task = asyncio.create_task(trigger_emergency_later())
        started = time.perf_counter()
        try:
            with pytest.raises(BrowserOperationError) as excinfo:
                await controller._wait_text(
                    "Ready", 2.0, frame_url="http://127.0.0.1:8000/frame"
                )
        finally:
            await task
        elapsed = time.perf_counter() - started
        assert excinfo.value.kind == "EmergencyStopEngaged"
        assert elapsed < 1.5
        await controller.shutdown()
        await manager.shutdown()


class TestBrowserClickTargets:
    def _controller(self, tmp_path, *, allow_interaction=True, timeout_s=1.0):
        cfg = make_config(tmp_path, execute=True, fake_desktop=False)
        cfg.tkydive.browser.allow_interaction = allow_interaction
        cfg.tkydive.browser.timeout_s = timeout_s
        manager = TaskManager(cfg, desktop=FakeDesktop())
        return BrowserController(cfg.tkydive.browser, manager), manager

    def _setup(self, controller, page):
        controller._pages = {"tab-1": page}
        controller._current_tab = "tab-1"
        return page

    async def test_click_supports_datatables_leaflet_and_jquery_ui_targets(
        self, tmp_path
    ):
        controller, manager = self._controller(tmp_path)
        try:
            cases = [
                (
                    "Next",
                    "link",
                    'button[role="link"]',
                    _button_info(
                        tag="BUTTON", type="button", role="link", name="Next"
                    ),
                ),
                (
                    "Zoom",
                    "button",
                    None,
                    _button_info(
                        tag="A",
                        type="",
                        role="button",
                        href="#",
                        hasHref=True,
                        name="Zoom",
                    ),
                ),
                (
                    "Details",
                    "tab",
                    'h3[role="tab"][aria-controls]',
                    _button_info(
                        tag="H3",
                        type="",
                        role="tab",
                        hasAriaControls=True,
                        name="Details",
                    ),
                ),
            ]
            for name, role, selector, info in cases:
                candidate = _ClickCandidate(info)
                page = _ClickPage(
                    role_candidates={role: [candidate]},
                    selector_candidates=(
                        {selector: [candidate]} if selector is not None else {}
                    ),
                )
                self._setup(controller, page)
                result = await controller.handle({"action": "click", "name": name})
                assert result["ok"] is True, (name, result)
                assert result["action"] == "click"
                assert result["clicked"] is True
                assert "frame_url" not in result
                assert len(candidate.click_calls) == 1, name
                assert set(candidate.click_calls[0]) == {"timeout"}
                assert "force" not in candidate.click_calls[0]
                assert candidate.evaluate_calls
                for script, _arg in candidate.evaluate_calls:
                    assert "dispatchEvent" not in script
                    assert ".click(" not in script
                assert page.role_queries == [
                    ("button", name, True),
                    ("link", name, True),
                    ("tab", name, True),
                ]
                assert page.selector_queries == [
                    'button[role="link"]',
                    'h3[role="tab"][aria-controls]',
                    'a.chart-action:not([href]):not([role])',
                ]
                assert page.text_queries == [(name, True)]
        finally:
            await controller.shutdown()
            await manager.shutdown()

    async def test_click_allows_only_strict_local_dialog_close_with_request_name(
        self, tmp_path
    ):
        controller, manager = self._controller(tmp_path)
        try:
            def close_info(**overrides):
                info = _button_info(
                    tag="BUTTON",
                    type="",
                    role="",
                    name="Close",
                    hasForm=True,
                    hasTypeAttr=False,
                    hasFormAttr=False,
                    ariaLabel="Close",
                    visibleText="×",
                    formMatches=True,
                    formMethod="dialog",
                    formHasAction=False,
                    formHasTarget=False,
                    formInsideOpenDialog=True,
                    hasFormAttrs=False,
                )
                info.update(overrides)
                return info

            candidate = _ClickCandidate(close_info())
            page = _ClickPage(role_candidates={"button": [candidate]})
            self._setup(controller, page)
            result = await controller.handle({"action": "click", "name": "Close"})
            assert result["ok"] is True, result
            assert result["clicked"] is True
            assert len(candidate.click_calls) == 1
            assert set(candidate.click_calls[0]) == {"timeout"}
            assert candidate.evaluate_calls
            assert "_BUTTON_CHECK_JS" not in candidate.evaluate_calls[0][0]
            assert "formMethod" in candidate.evaluate_calls[0][0]
            assert "formInsideOpenDialog" in candidate.evaluate_calls[0][0]

            for info in (
                close_info(name="Close", ariaLabel="关闭"),
                close_info(formMethod="post"),
                close_info(formMethod="get"),
                close_info(hasFormAttr=True),
                close_info(hasFormAttrs=True),
                close_info(role="button"),
                close_info(visibleText="Continue"),
                close_info(disabled=True),
                close_info(hasNavAttrs=True),
            ):
                rejected = _ClickCandidate(info)
                page = _ClickPage(role_candidates={"button": [rejected]})
                self._setup(controller, page)
                result = await controller.handle({"action": "click", "name": "Close"})
                assert result["ok"] is False, (info, result)
                assert result["error"]["type"] == "UnsafeButton", (info, result)
                assert rejected.click_calls == []
                assert "Close" not in json.dumps(result)
        finally:
            await controller.shutdown()
            await manager.shutdown()

    async def test_click_rejects_unsafe_new_targets_ordinary_links_and_dangerous_names(
        self, tmp_path
    ):
        controller, manager = self._controller(tmp_path)
        try:
            rejected = [
                (
                    _button_info(
                        tag="A",
                        type="",
                        role="button",
                        href="https://evil.example/",
                        hasHref=True,
                        name="Nav",
                    ),
                    None,
                ),
                (
                    _button_info(
                        tag="A",
                        type="",
                        role="button",
                        href="#",
                        hasHref=True,
                        hasNavAttrs=True,
                        name="Nav",
                    ),
                    None,
                ),
                (
                    _button_info(
                        tag="A",
                        type="",
                        role="button",
                        href="#",
                        hasHref=True,
                        hasForm=True,
                        name="Nav",
                    ),
                    None,
                ),
                (
                    _button_info(
                        tag="BUTTON",
                        type="button",
                        role="link",
                        hasHref=True,
                        name="Nav",
                    ),
                    'button[role="link"]',
                ),
                (
                    _button_info(
                        tag="BUTTON", type="submit", role="link", name="Nav"
                    ),
                    'button[role="link"]',
                ),
                (
                    _button_info(
                        tag="BUTTON",
                        type="button",
                        role="link",
                        disabled=True,
                        name="Nav",
                    ),
                    'button[role="link"]',
                ),
                (
                    _button_info(
                        tag="BUTTON",
                        type="button",
                        role="link",
                        hasFormAttrs=True,
                        name="Nav",
                    ),
                    'button[role="link"]',
                ),
                (
                    _button_info(
                        tag="H3",
                        type="",
                        role="tab",
                        hasAriaControls=True,
                        hasForm=True,
                        name="Nav",
                    ),
                    'h3[role="tab"][aria-controls]',
                ),
                (
                    _button_info(
                        tag="H3",
                        type="",
                        role="tab",
                        hasAriaControls=True,
                        disabled=True,
                        name="Nav",
                    ),
                    'h3[role="tab"][aria-controls]',
                ),
                (
                    _button_info(
                        tag="H3",
                        type="",
                        role="tab",
                        hasAriaControls=True,
                        hasNavAttrs=True,
                        name="Nav",
                    ),
                    'h3[role="tab"][aria-controls]',
                ),
            ]
            for info, selector in rejected:
                candidate = _ClickCandidate(info)
                role = info.get("role") or "button"
                page = _ClickPage(
                    role_candidates={role: [candidate]},
                    selector_candidates=(
                        {selector: [candidate]} if selector is not None else {}
                    ),
                )
                self._setup(controller, page)
                result = await controller.handle({"action": "click", "name": "Nav"})
                assert result["ok"] is False, result
                assert result["error"]["type"] == "UnsafeButton", (info, result)
                assert candidate.click_calls == []
                assert "Nav" not in json.dumps(result)

            page = _ClickPage()
            self._setup(controller, page)
            result = await controller.handle(
                {"action": "click", "name": "Ordinary Link"}
            )
            assert result["ok"] is False
            assert result["error"]["type"] == "ButtonNotFound"

            hidden = _ClickCandidate(_button_info(name="Hidden"), visible=False)
            page = _ClickPage(
                role_candidates={"link": [hidden]},
                selector_candidates={'button[role="link"]': [hidden]},
            )
            self._setup(controller, page)
            result = await controller.handle({"action": "click", "name": "Hidden"})
            assert result["ok"] is False
            assert result["error"]["type"] == "ButtonNotFound"
            assert hidden.click_calls == []

            dangerous = _ClickCandidate(
                _button_info(tag="BUTTON", type="button", role="link", name="Delete")
            )
            page = _ClickPage(
                role_candidates={"link": [dangerous]},
                selector_candidates={'button[role="link"]': [dangerous]},
            )
            self._setup(controller, page)
            result = await controller.handle({"action": "click", "name": "Delete"})
            assert result["ok"] is False
            assert result["error"]["type"] == "UnsafeButton"
            assert dangerous.click_calls == []
            assert page.role_queries == []
            assert page.selector_queries == []
        finally:
            await controller.shutdown()
            await manager.shutdown()

    async def test_click_rejects_same_name_ambiguity_across_all_target_types(
        self, tmp_path
    ):
        controller, manager = self._controller(tmp_path)
        try:
            normal = _ClickCandidate(_button_info(name="Dup"))
            datatable = _ClickCandidate(
                _button_info(tag="BUTTON", type="button", role="link", name="Dup")
            )
            page = _ClickPage(
                role_candidates={"button": [normal], "link": [datatable]},
                selector_candidates={'button[role="link"]': [datatable]},
            )
            self._setup(controller, page)
            result = await controller.handle({"action": "click", "name": "Dup"})
            assert result["error"]["type"] == "AmbiguousButton"
            assert normal.click_calls == [] and datatable.click_calls == []

            normal2 = _ClickCandidate(_button_info(name="Dup2"))
            leaflet = _ClickCandidate(
                _button_info(
                    tag="A",
                    type="",
                    role="button",
                    href="#",
                    hasHref=True,
                    name="Dup2",
                )
            )
            page = _ClickPage(role_candidates={"button": [normal2, leaflet]})
            self._setup(controller, page)
            result = await controller.handle({"action": "click", "name": "Dup2"})
            assert result["error"]["type"] == "AmbiguousButton"
            assert normal2.click_calls == [] and leaflet.click_calls == []

            datatable2 = _ClickCandidate(
                _button_info(tag="BUTTON", type="button", role="link", name="Dup3")
            )
            tab = _ClickCandidate(
                _button_info(
                    tag="H3",
                    type="",
                    role="tab",
                    hasAriaControls=True,
                    name="Dup3",
                )
            )
            page = _ClickPage(
                role_candidates={"link": [datatable2], "tab": [tab]},
                selector_candidates={
                    'button[role="link"]': [datatable2],
                    'h3[role="tab"][aria-controls]': [tab],
                },
            )
            self._setup(controller, page)
            result = await controller.handle({"action": "click", "name": "Dup3"})
            assert result["error"]["type"] == "AmbiguousButton"
            assert datatable2.click_calls == [] and tab.click_calls == []

            first = _ClickCandidate(
                _button_info(tag="BUTTON", type="button", role="link", name="Dup4")
            )
            second = _ClickCandidate(
                _button_info(tag="BUTTON", type="button", role="link", name="Dup4")
            )
            page = _ClickPage(
                role_candidates={"link": [first, second]},
                selector_candidates={'button[role="link"]': [first, second]},
            )
            self._setup(controller, page)
            result = await controller.handle({"action": "click", "name": "Dup4"})
            assert result["error"]["type"] == "AmbiguousButton"
            assert first.click_calls == [] and second.click_calls == []

            visible = _ClickCandidate(_button_info(name="Only"))
            hidden = _ClickCandidate(_button_info(name="Only"), visible=False)
            page = _ClickPage(role_candidates={"button": [visible, hidden]})
            self._setup(controller, page)
            result = await controller.handle({"action": "click", "name": "Only"})
            assert result["ok"] is True, result
            assert len(visible.click_calls) == 1
            assert hidden.click_calls == []
        finally:
            await controller.shutdown()
            await manager.shutdown()

    async def test_click_frame_url_matches_inspect_unique_direct_child_rules(
        self, tmp_path
    ):
        controller, manager = self._controller(tmp_path)
        try:
            target = _ClickCandidate(
                _button_info(
                    tag="BUTTON", type="button", role="link", name="Next"
                )
            )
            frame = _ClickFrame(
                "http://127.0.0.1:8000/frame?token=secret#frag",
                role_candidates={"link": [target]},
                selector_candidates={'button[role="link"]': [target]},
            )
            main = _ClickCandidate(_button_info(name="Next"))
            page = _ClickPage(
                role_candidates={"button": [main]},
                main_frame=_FakeMainFrame([frame]),
            )
            self._setup(controller, page)
            result = await controller.handle(
                {
                    "action": "click",
                    "name": "Next",
                    "frame_url": "http://127.0.0.1:8000/frame",
                }
            )
            assert result["ok"] is True, result
            assert result["clicked"] is True
            assert result["frame_url"] == "http://127.0.0.1:8000/frame"
            assert len(target.click_calls) == 1
            assert main.click_calls == []
            assert page.role_queries == []
            assert "secret" not in json.dumps(result)

            missing_frame_candidate = _ClickCandidate(
                _button_info(name="Next", role="link")
            )
            missing_frame = _ClickFrame(
                "http://127.0.0.1:8000/frame",
                role_candidates={"link": [missing_frame_candidate]},
                selector_candidates={
                    'button[role="link"]': [missing_frame_candidate]
                },
            )
            page = _ClickPage(main_frame=_FakeMainFrame([missing_frame]))
            self._setup(controller, page)
            result = await controller.handle(
                {
                    "action": "click",
                    "name": "Next",
                    "frame_url": "http://127.0.0.1:8000/missing",
                }
            )
            assert result["ok"] is False
            assert result["error"]["type"] == "FrameNotFound"
            assert missing_frame_candidate.click_calls == []
            assert missing_frame.role_queries == []

            first_frame = _ClickFrame("http://127.0.0.1:8000/frame?a=1")
            second_frame = _ClickFrame("http://127.0.0.1:8000/frame#frag")
            page = _ClickPage(
                main_frame=_FakeMainFrame([first_frame, second_frame])
            )
            self._setup(controller, page)
            result = await controller.handle(
                {
                    "action": "click",
                    "name": "Next",
                    "frame_url": "http://127.0.0.1:8000/frame",
                }
            )
            assert result["ok"] is False
            assert result["error"]["type"] == "AmbiguousFrame"
            assert first_frame.role_queries == []
            assert second_frame.role_queries == []

            nested_candidate = _ClickCandidate(_button_info(name="Next"))
            nested = _ClickFrame(
                "http://127.0.0.1:8000/nested",
                role_candidates=[nested_candidate],
            )
            parent = _ClickFrame(
                "http://127.0.0.1:8000/parent", child_frames=[nested]
            )
            page = _ClickPage(main_frame=_FakeMainFrame([parent]))
            self._setup(controller, page)
            result = await controller.handle(
                {
                    "action": "click",
                    "name": "Next",
                    "frame_url": "http://127.0.0.1:8000/nested",
                }
            )
            assert result["ok"] is False
            assert result["error"]["type"] == "FrameNotFound"
            assert nested_candidate.click_calls == []
            assert nested.role_queries == []

            deadline_frame = _ClickFrame("http://127.0.0.1:8000/frame")
            page = _ClickPage(main_frame=_FakeMainFrame([deadline_frame]))
            self._setup(controller, page)
            with pytest.raises(BrowserOperationError) as excinfo:
                await controller._click(
                    "Next",
                    frame_url="http://127.0.0.1:8000/frame",
                    deadline=time.monotonic() - 1,
                )
            assert excinfo.value.kind == "TimeoutError"
            assert deadline_frame.role_queries == []

            emergency_frame = _ClickFrame("http://127.0.0.1:8000/frame")
            page = _ClickPage(main_frame=_FakeMainFrame([emergency_frame]))
            self._setup(controller, page)
            controller.manager.desktop.trigger_emergency_stop("test stop")
            result = await controller.handle(
                {
                    "action": "click",
                    "name": "Next",
                    "frame_url": "http://127.0.0.1:8000/frame",
                }
            )
            assert result["ok"] is False
            assert result["error"]["type"] == "EmergencyStopEngaged"
            assert emergency_frame.role_queries == []
        finally:
            await controller.shutdown()
            await manager.shutdown()

    async def test_click_finds_and_detects_duplicates_beyond_200_pagination_buttons(
        self, tmp_path
    ):
        controller, manager = self._controller(tmp_path)
        try:
            pagination = [
                _ClickCandidate(
                    _button_info(
                        tag="BUTTON",
                        type="button",
                        role="link",
                        name=f"Page {index}",
                    )
                )
                for index in range(230)
            ]
            target = _ClickCandidate(
                _button_info(
                    tag="BUTTON",
                    type="button",
                    role="link",
                    name="Next Record",
                )
            )
            candidates = pagination + [target]
            page = _ClickPage(
                role_candidates={"link": candidates},
                selector_candidates={'button[role="link"]': candidates},
            )
            self._setup(controller, page)
            result = await controller.handle(
                {"action": "click", "name": "Next Record"}
            )
            assert result["ok"] is True, result
            assert len(target.click_calls) == 1
            assert all(candidate.click_calls == [] for candidate in pagination)

            duplicates = [
                _ClickCandidate(
                    _button_info(
                        tag="BUTTON",
                        type="button",
                        role="link",
                        name="Far Duplicate",
                    )
                )
                for _ in range(2)
            ]
            duplicate_candidates = pagination + duplicates
            page = _ClickPage(
                role_candidates={"link": duplicate_candidates},
                selector_candidates={'button[role="link"]': duplicate_candidates},
            )
            self._setup(controller, page)
            result = await controller.handle(
                {"action": "click", "name": "Far Duplicate"}
            )
            assert result["ok"] is False
            assert result["error"]["type"] == "AmbiguousButton"
            assert all(candidate.click_calls == [] for candidate in duplicates)

            hidden_many = [
                _ClickCandidate(
                    _button_info(name="Deep Action"), visible=False
                )
                for _ in range(210)
            ]
            deep_visible = _ClickCandidate(_button_info(name="Deep Action"))
            button_candidates = hidden_many + [deep_visible]
            page = _ClickPage(role_candidates={"button": button_candidates})
            self._setup(controller, page)
            result = await controller.handle(
                {"action": "click", "name": "Deep Action"}
            )
            assert result["ok"] is True, result
            assert len(deep_visible.click_calls) == 1
            assert all(candidate.click_calls == [] for candidate in hidden_many)
        finally:
            await controller.shutdown()
            await manager.shutdown()

    async def test_click_rejects_anchor_buttons_with_base_href_or_base_target(
        self, tmp_path
    ):
        controller, manager = self._controller(tmp_path)
        try:
            rejected = [
                _button_info(
                    tag="A",
                    type="",
                    role="button",
                    href="#",
                    hasHref=True,
                    name="Zoom",
                    baseHref="https://evil.example/",
                    hrefUnsafe=True,
                ),
                _button_info(
                    tag="A",
                    type="",
                    role="button",
                    href="#",
                    hasHref=True,
                    name="Zoom",
                    baseTarget="_blank",
                ),
                _button_info(
                    tag="A",
                    type="",
                    role="button",
                    href="#",
                    hasHref=True,
                    name="Zoom",
                    baseTarget="other",
                ),
            ]
            for info in rejected:
                candidate = _ClickCandidate(info)
                page = _ClickPage(role_candidates={"button": [candidate]})
                self._setup(controller, page)
                result = await controller.handle(
                    {"action": "click", "name": "Zoom"}
                )
                assert result["ok"] is False, result
                assert result["error"]["type"] == "UnsafeButton", result
                assert candidate.click_calls == []

            allowed = _ClickCandidate(
                _button_info(
                    tag="A",
                    type="",
                    role="button",
                    href="#",
                    hasHref=True,
                    name="Zoom",
                    baseTarget="_self",
                )
            )
            page = _ClickPage(role_candidates={"button": [allowed]})
            self._setup(controller, page)
            result = await controller.handle({"action": "click", "name": "Zoom"})
            assert result["ok"] is True, result
            assert len(allowed.click_calls) == 1
        finally:
            await controller.shutdown()
            await manager.shutdown()

    async def test_click_supports_chartjs_no_href_action_anchor(self, tmp_path):
        controller, manager = self._controller(tmp_path)
        try:
            selector = "a.chart-action:not([href]):not([role])"
            candidate = _ClickCandidate(
                _button_info(
                    tag="A",
                    type="",
                    role="",
                    name="Randomize",
                    hasHref=False,
                    href="",
                    hasChartActionClass=True,
                )
            )
            page = _ClickPage(selector_candidates={selector: [candidate]})
            self._setup(controller, page)
            result = await controller.handle(
                {"action": "click", "name": "Randomize"}
            )
            assert result["ok"] is True, result
            assert result["action"] == "click"
            assert result["clicked"] is True
            assert "Randomize" not in json.dumps(result)
            assert len(candidate.click_calls) == 1
            assert set(candidate.click_calls[0]) == {"timeout"}
            assert page.role_queries == [
                ("button", "Randomize", True),
                ("link", "Randomize", True),
                ("tab", "Randomize", True),
            ]
            assert page.selector_queries == [
                'button[role="link"]',
                'h3[role="tab"][aria-controls]',
                selector,
            ]
            assert page.text_queries == [("Randomize", True)]
            assert candidate.evaluate_calls
            for script, _arg in candidate.evaluate_calls:
                assert "dispatchEvent" not in script
                assert ".click(" not in script
            assert "classList.contains" in candidate.evaluate_calls[0][0]
            assert "chart-action" in candidate.evaluate_calls[0][0]
        finally:
            await controller.shutdown()
            await manager.shutdown()

    async def test_click_chartjs_anchor_rejects_unsafe_shapes_and_ambiguity(
        self, tmp_path
    ):
        controller, manager = self._controller(tmp_path)
        try:
            selector = "a.chart-action:not([href]):not([role])"
            not_chart = _ClickCandidate(
                _button_info(
                    tag="A",
                    type="",
                    role="",
                    name="Not Chart",
                    hasHref=False,
                    hasChartActionClass=False,
                )
            )
            page = _ClickPage(selector_candidates={selector: [not_chart]})
            self._setup(controller, page)
            result = await controller.handle(
                {"action": "click", "name": "Not Chart"}
            )
            assert result["ok"] is False, result
            assert result["error"]["type"] == "UnsafeButton"
            assert not_chart.click_calls == []

            role_chart = _ClickCandidate(
                _button_info(
                    tag="A",
                    type="",
                    role="button",
                    name="Role Chart",
                    hasHref=False,
                    hasChartActionClass=True,
                )
            )
            page = _ClickPage(role_candidates={"button": [role_chart]})
            self._setup(controller, page)
            result = await controller.handle(
                {"action": "click", "name": "Role Chart"}
            )
            assert result["ok"] is False, result
            assert result["error"]["type"] == "UnsafeButton"
            assert role_chart.click_calls == []

            dangerous = _ClickCandidate(
                _button_info(
                    tag="A",
                    type="",
                    role="",
                    name="Delete",
                    hasHref=False,
                    hasChartActionClass=True,
                )
            )
            page = _ClickPage(selector_candidates={selector: [dangerous]})
            self._setup(controller, page)
            result = await controller.handle({"action": "click", "name": "Delete"})
            assert result["ok"] is False
            assert result["error"]["type"] == "UnsafeButton"
            assert dangerous.click_calls == []
            assert page.role_queries == []
            assert page.selector_queries == []
            assert page.text_queries == []

            normal = _ClickCandidate(_button_info(name="Randomize"))
            chart = _ClickCandidate(
                _button_info(
                    tag="A",
                    type="",
                    role="",
                    name="Randomize",
                    hasHref=False,
                    hasChartActionClass=True,
                )
            )
            page = _ClickPage(
                role_candidates={"button": [normal]},
                selector_candidates={selector: [chart]},
            )
            self._setup(controller, page)
            result = await controller.handle(
                {"action": "click", "name": "Randomize"}
            )
            assert result["ok"] is False
            assert result["error"]["type"] == "AmbiguousButton"
            assert normal.click_calls == [] and chart.click_calls == []

            first = _ClickCandidate(
                _button_info(
                    tag="A",
                    type="",
                    role="",
                    name="Dup Chart",
                    hasHref=False,
                    hasChartActionClass=True,
                )
            )
            second = _ClickCandidate(
                _button_info(
                    tag="A",
                    type="",
                    role="",
                    name="Dup Chart",
                    hasHref=False,
                    hasChartActionClass=True,
                )
            )
            page = _ClickPage(selector_candidates={selector: [first, second]})
            self._setup(controller, page)
            result = await controller.handle(
                {"action": "click", "name": "Dup Chart"}
            )
            assert result["ok"] is False
            assert result["error"]["type"] == "AmbiguousButton"
            assert first.click_calls == [] and second.click_calls == []
        finally:
            await controller.shutdown()
            await manager.shutdown()


class TestBrowserBatchController:
    def _controller(
        self, tmp_path, *, allow_interaction: bool = True, batch_timeout_s: float = 5.0
    ):
        cfg = make_config(tmp_path, execute=True, fake_desktop=False)
        cfg.tkydive.browser.allow_interaction = allow_interaction
        cfg.tkydive.browser.batch_timeout_s = batch_timeout_s
        manager = TaskManager(cfg, desktop=FakeDesktop())
        return BrowserController(cfg.tkydive.browser, manager), manager

    async def test_interaction_disabled_rejected_before_dispatch(self, tmp_path, monkeypatch):
        controller, manager = self._controller(tmp_path, allow_interaction=False)
        calls: list[str] = []

        async def fake_dispatch(request, *, deadline=None):
            calls.append(request["action"])
            return {"ok": True}

        monkeypatch.setattr(controller, "_dispatch_single", fake_dispatch)
        for arguments in (
            {"action": "click", "name": "Apply"},
            {
                "action": "click",
                "name": "Apply",
                "frame_url": "http://127.0.0.1:8000/frame",
            },
            {"action": "fill", "name": "Display Name", "text": "Ada"},
            {
                "action": "diagram_add_child",
                "frame_url": "https://app.xmind.com/xmind-embed-editor",
                "name": "Central Topic",
            },
            {
                "action": "batch",
                "steps": [{"action": "tabs"}, {"action": "click", "name": "Apply"}],
            },
        ):
            result = await controller.handle(arguments)
            assert result["ok"] is False
            assert result["error"]["type"] == "ValidationError"
            assert "Ada" not in str(result)
        assert calls == []
        assert controller.started is False
        await controller.shutdown()
        await manager.shutdown()

    async def test_batch_success_failure_and_no_replay(self, tmp_path, monkeypatch):
        controller, manager = self._controller(tmp_path)
        calls: list[str] = []

        async def fake_dispatch(request, *, deadline=None):
            calls.append(request["action"])
            if request["action"] == "click":
                return {
                    "ok": False,
                    "action": "click",
                    "error": {
                        "type": "ButtonNotFound",
                        "message": "no visible button with that exact accessible name",
                    },
                }
            return {"ok": True, "action": request["action"]}

        monkeypatch.setattr(controller, "_dispatch_single", fake_dispatch)
        result = await controller.handle(
            {
                "action": "batch",
                "steps": [
                    {"action": "scroll", "dy": 100},
                    {"action": "click", "name": "Missing"},
                    {"action": "scroll", "dy": 200},
                ],
            }
        )
        assert result["ok"] is False
        assert result["action"] == "batch"
        assert result["failed_step"] == 1
        assert result["completed_steps"] == 1
        assert [step["index"] for step in result["steps"]] == [0, 1]
        assert [step["ok"] for step in result["steps"]] == [True, False]
        assert all(isinstance(step["elapsed_ms"], int) for step in result["steps"])
        assert result["steps"][1]["result"]["error"]["type"] == "ButtonNotFound"
        assert result["error"]["type"] == "ButtonNotFound"
        assert isinstance(result["total_elapsed_ms"], int)
        assert calls == ["scroll", "click"]

        calls.clear()
        result = await controller.handle(
            {
                "action": "batch",
                "steps": [
                    {"action": "scroll", "dy": 1},
                    {"action": "wait_text", "text": "Done"},
                ],
            }
        )
        assert result["ok"] is True
        assert result["failed_step"] is None
        assert result["completed_steps"] == 2
        assert [step["action"] for step in result["steps"]] == ["scroll", "wait_text"]
        assert "error" not in result
        assert calls == ["scroll", "wait_text"]
        await controller.shutdown()
        await manager.shutdown()

    async def test_batch_timeout_stops_remaining_steps(self, tmp_path, monkeypatch):
        controller, manager = self._controller(tmp_path, batch_timeout_s=0.03)
        calls: list[str] = []

        async def fake_dispatch(request, *, deadline=None):
            calls.append(request["action"])
            await asyncio.sleep(0.06)
            return {"ok": True, "action": request["action"]}

        monkeypatch.setattr(controller, "_dispatch_single", fake_dispatch)
        result = await controller.handle(
            {
                "action": "batch",
                "steps": [{"action": "scroll", "dy": 1}, {"action": "scroll", "dy": 2}],
            }
        )
        assert result["ok"] is False
        assert result["failed_step"] == 0
        assert result["error"]["type"] == "TimeoutError"
        assert result["steps"][0]["ok"] is False
        assert calls == ["scroll"]
        await controller.shutdown()
        await manager.shutdown()

    async def test_batch_emergency_stop_checked_between_steps(self, tmp_path, monkeypatch):
        controller, manager = self._controller(tmp_path)
        calls: list[str] = []

        async def fake_dispatch(request, *, deadline=None):
            calls.append(request["action"])
            if request["action"] == "scroll":
                controller.manager.desktop.trigger_emergency_stop("test")
            return {"ok": True, "action": request["action"]}

        monkeypatch.setattr(controller, "_dispatch_single", fake_dispatch)
        result = await controller.handle(
            {
                "action": "batch",
                "steps": [
                    {"action": "scroll", "dy": 1},
                    {"action": "wait_text", "text": "Done"},
                ],
            }
        )
        assert result["ok"] is False
        assert result["failed_step"] == 1
        assert result["error"]["type"] == "EmergencyStopEngaged"
        assert result["steps"][0]["ok"] is True
        assert calls == ["scroll"]
        await controller.shutdown()
        await manager.shutdown()


class TestBrowserDiagramAction:
    _PARENT = "https://xmind.com/tools/mind-map-maker"
    _FRAME = "https://app.xmind.com/xmind-embed-editor"

    def _controller(self, tmp_path, *, allow_interaction=True, timeout_s=0.2):
        cfg = make_config(tmp_path, execute=True, fake_desktop=False)
        cfg.tkydive.browser.allow_interaction = allow_interaction
        cfg.tkydive.browser.timeout_s = timeout_s
        manager = TaskManager(cfg, desktop=FakeDesktop())
        return BrowserController(cfg.tkydive.browser, manager), manager

    def _candidate(self, text, *, visible=True, blocked=False, **kwargs):
        return _FakeDiagramCandidate(
            {"visible": True, "blocked": blocked, "text": text},
            visible=visible,
            **kwargs,
        )

    def _setup(self, controller, frame, page_url=None):
        page = _FakeDiagramPage(page_url or self._PARENT, [frame])
        controller._pages = {"tab-1": page}
        controller._current_tab = "tab-1"
        return page

    async def test_diagram_add_child_clicks_then_presses_tab_and_verifies_count(
        self, tmp_path
    ):
        controller, manager = self._controller(tmp_path)
        frame = _FakeDiagramFrame(self._FRAME, count=2)
        target = self._candidate("Central Topic")
        other = self._candidate("Other Topic")
        hidden = self._candidate("Central Topic", visible=False)
        blocked = self._candidate("Central Topic", blocked=True)
        frame.candidates = [other, hidden, blocked, target]
        page = self._setup(controller, frame)

        def on_tab(key):
            if key == "Tab":
                frame.count_value = 3

        page.keyboard.on_press = on_tab
        result = await controller.handle(
            {
                "action": "diagram_add_child",
                "frame_url": self._FRAME,
                "name": "Central Topic",
            }
        )
        assert result["ok"] is True, result
        assert result["action"] == "diagram_add_child"
        assert result["frame_url"] == self._FRAME
        assert result["clicked"] is True
        assert result["pressed"] == "Tab"
        assert result["nodes_before"] == 2
        assert result["nodes_after"] == 3
        assert result["added_nodes"] == 1
        assert result["verified"] is True
        assert len(target.click_calls) == 1
        assert other.click_calls == []
        assert hidden.click_calls == []
        assert blocked.click_calls == []
        assert page.keyboard.press_calls == ["Tab"]
        assert frame.locator_selectors == ['svg foreignObject[data-view-type="text"]']
        assert "Central Topic" not in json.dumps(result)
        await controller.shutdown()
        await manager.shutdown()

    async def test_diagram_add_child_requires_unique_exact_visible_topic(
        self, tmp_path
    ):
        controller, manager = self._controller(tmp_path)
        first = self._candidate("Central Topic")
        second = self._candidate("Central Topic")
        frame = _FakeDiagramFrame(
            self._FRAME, count=2, candidates=[first, second]
        )
        page = self._setup(controller, frame)
        ambiguous = await controller.handle(
            {
                "action": "diagram_add_child",
                "frame_url": self._FRAME,
                "name": "Central Topic",
            }
        )
        assert ambiguous["ok"] is False
        assert ambiguous["error"]["type"] == "AmbiguousTopic"
        assert first.click_calls == [] and second.click_calls == []
        assert page.keyboard.press_calls == []

        frame.candidates = [first]
        partial = await controller.handle(
            {
                "action": "diagram_add_child",
                "frame_url": self._FRAME,
                "name": "Central",
            }
        )
        assert partial["ok"] is False
        assert partial["error"]["type"] == "TopicNotFound"
        assert first.click_calls == []
        assert page.keyboard.press_calls == []

        frame.candidates = [self._candidate("Central Topic", visible=False)]
        hidden = await controller.handle(
            {
                "action": "diagram_add_child",
                "frame_url": self._FRAME,
                "name": "Central Topic",
            }
        )
        assert hidden["ok"] is False
        assert hidden["error"]["type"] == "TopicNotFound"
        assert page.keyboard.press_calls == []
        await controller.shutdown()
        await manager.shutdown()

    async def test_diagram_add_child_only_on_xmind_parent_page_and_frame(
        self, tmp_path
    ):
        controller, manager = self._controller(tmp_path)
        frame = _FakeDiagramFrame(self._FRAME, count=1)
        page = self._setup(controller, frame, "https://xmind.com/tools/other")
        result = await controller.handle(
            {
                "action": "diagram_add_child",
                "frame_url": self._FRAME,
                "name": "Topic",
            }
        )
        assert result["ok"] is False
        assert result["error"]["type"] == "UnsupportedPage"
        assert frame.locator_selectors == []
        assert page.keyboard.press_calls == []

        controller._pages = {"tab-1": _FakeDiagramPage(self._PARENT, [frame])}
        controller._current_tab = "tab-1"
        with pytest.raises(BrowserOperationError) as excinfo:
            await controller._diagram_add_child(
                "https://example.com/editor", "Topic"
            )
        assert excinfo.value.kind == "ValidationError"

        controller._pages = {"tab-1": _FakeDiagramPage(self._PARENT, [])}
        controller._current_tab = "tab-1"
        result = await controller.handle(
            {
                "action": "diagram_add_child",
                "frame_url": self._FRAME,
                "name": "Topic",
            }
        )
        assert result["ok"] is False
        assert result["error"]["type"] == "FrameNotFound"
        await controller.shutdown()
        await manager.shutdown()

    async def test_diagram_add_child_resolves_frame_once_without_retry(self, tmp_path):
        controller, manager = self._controller(tmp_path, timeout_s=2.0)
        page = _FakeDiagramPage(self._PARENT, [])
        controller._pages = {"tab-1": page}
        controller._current_tab = "tab-1"
        calls: list[tuple] = []
        original = controller._resolve_child_frame

        async def counted(*args, **kwargs):
            calls.append(args)
            return await original(*args, **kwargs)

        controller._resolve_child_frame = counted
        result = await controller.handle(
            {
                "action": "diagram_add_child",
                "frame_url": self._FRAME,
                "name": "Topic",
            }
        )
        assert result["ok"] is False
        assert result["error"]["type"] == "FrameNotFound"
        assert len(calls) == 1
        await controller.shutdown()
        await manager.shutdown()

    async def test_diagram_add_child_refuses_tab_without_focus_and_on_url_change(
        self, tmp_path
    ):
        controller, manager = self._controller(tmp_path, timeout_s=0.1)

        editing_frame = _FakeDiagramFrame(
            self._FRAME,
            count=1,
            focus={"hasFocus": True, "editing": True},
        )
        editing_candidate = self._candidate("Topic")
        editing_frame.candidates = [editing_candidate]
        editing_page = self._setup(controller, editing_frame)
        editing = await controller.handle(
            {
                "action": "diagram_add_child",
                "frame_url": self._FRAME,
                "name": "Topic",
            }
        )
        assert editing["ok"] is False
        assert editing["error"]["type"] == "UnsafeFocus"
        assert editing["tab_pressed"] is False
        assert editing["do_not_repeat"] is True
        assert "do not repeat" in editing["error"]["message"].lower()
        assert len(editing_candidate.click_calls) == 1
        assert editing_page.keyboard.press_calls == []

        changed_frame = _FakeDiagramFrame(
            self._FRAME,
            count=1,
            focus={"hasFocus": True, "editing": False},
        )

        def change_url():
            changed_frame.url = self._FRAME + "/changed"

        changed_candidate = self._candidate("Topic", click_hook=change_url)
        changed_frame.candidates = [changed_candidate]
        changed_page = self._setup(controller, changed_frame)
        changed = await controller.handle(
            {
                "action": "diagram_add_child",
                "frame_url": self._FRAME,
                "name": "Topic",
            }
        )
        assert changed["ok"] is False
        assert changed["error"]["type"] == "UrlChanged"
        assert changed["tab_pressed"] is False
        assert changed["do_not_repeat"] is True
        assert "do not repeat" in changed["error"]["message"].lower()
        assert len(changed_candidate.click_calls) == 1
        assert changed_page.keyboard.press_calls == []

        nofocus_frame = _FakeDiagramFrame(
            self._FRAME,
            count=1,
            focus={"hasFocus": False, "editing": False},
        )
        nofocus_candidate = self._candidate("Topic")
        nofocus_frame.candidates = [nofocus_candidate]
        nofocus_page = self._setup(controller, nofocus_frame)
        nofocus = await controller.handle(
            {
                "action": "diagram_add_child",
                "frame_url": self._FRAME,
                "name": "Topic",
            }
        )
        assert nofocus["ok"] is False
        assert nofocus["error"]["type"] == "UnsafeFocus"
        assert nofocus["tab_pressed"] is False
        assert nofocus["do_not_repeat"] is True
        assert len(nofocus_candidate.click_calls) == 1
        assert nofocus_page.keyboard.press_calls == []
        await controller.shutdown()
        await manager.shutdown()

    async def test_diagram_add_child_unverified_is_explicit_and_never_retried(
        self, tmp_path
    ):
        controller, manager = self._controller(tmp_path, timeout_s=0.15)
        frame = _FakeDiagramFrame(self._FRAME, count=2)
        candidate = self._candidate("Topic")
        frame.candidates = [candidate]
        page = self._setup(controller, frame)
        result = await controller.handle(
            {
                "action": "diagram_add_child",
                "frame_url": self._FRAME,
                "name": "Topic",
            }
        )
        assert result["ok"] is False
        assert result["error"]["type"] == "WriteUnverified"
        assert result["do_not_repeat"] is True
        assert result["write_attempted"] is True
        assert result["verified"] is False
        assert result["tab_pressed"] is True
        assert result["nodes_before"] == 2
        assert result["nodes_after"] == 2
        assert result["added_nodes"] == 0
        assert "do not repeat" in result["error"]["message"].lower()
        assert len(candidate.click_calls) == 1
        assert page.keyboard.press_calls == ["Tab"]
        await controller.shutdown()
        await manager.shutdown()

    async def test_diagram_add_child_click_failure_is_not_retried(self, tmp_path):
        controller, manager = self._controller(tmp_path, timeout_s=0.2)
        frame = _FakeDiagramFrame(self._FRAME, count=2)
        candidate = self._candidate("Topic", click_error=RuntimeError("boom"))
        frame.candidates = [candidate]
        page = self._setup(controller, frame)
        result = await controller.handle(
            {
                "action": "diagram_add_child",
                "frame_url": self._FRAME,
                "name": "Topic",
            }
        )
        assert result["ok"] is False
        assert result["error"]["type"] == "BrowserError"
        assert result["do_not_repeat"] is True
        assert result["write_attempted"] is True
        assert result["verified"] is False
        assert "do not repeat" in result["error"]["message"].lower()
        assert len(candidate.click_calls) == 1
        assert page.keyboard.press_calls == []
        assert "Topic" not in json.dumps(result)
        await controller.shutdown()
        await manager.shutdown()

    async def test_diagram_add_child_rejects_occluded_topic_without_clicking(
        self, tmp_path
    ):
        controller, manager = self._controller(tmp_path, timeout_s=0.2)

        occluded_frame = _FakeDiagramFrame(
            self._FRAME, count=2, main_hit=False
        )
        occluded_candidate = self._candidate("Topic")
        occluded_frame.candidates = [occluded_candidate]
        occluded_page = self._setup(controller, occluded_frame)
        with pytest.raises(BrowserOperationError) as occluded:
            await controller._diagram_add_child(
                self._FRAME, "Topic", deadline=time.monotonic() + 0.12
            )
        assert occluded.value.kind == "TimeoutError"
        assert occluded.value.extra.get("do_not_repeat") is True
        assert occluded_candidate.click_calls == []
        assert occluded_candidate.scroll_calls != []
        assert occluded_page.mouse.clicks == []
        assert occluded_page.keyboard.press_calls == []

        covered_frame = _FakeDiagramFrame(self._FRAME, count=2)
        covered_candidate = self._candidate(
            "Topic", hit={"ok": False, "reason": "outside"}
        )
        covered_frame.candidates = [covered_candidate]
        covered_page = self._setup(controller, covered_frame)
        with pytest.raises(BrowserOperationError) as covered:
            await controller._diagram_add_child(
                self._FRAME, "Topic", deadline=time.monotonic() + 0.12
            )
        assert covered.value.kind == "TimeoutError"
        assert covered.value.extra.get("do_not_repeat") is True
        assert covered_candidate.click_calls == []
        assert covered_page.mouse.clicks == []
        assert covered_page.keyboard.press_calls == []

        interactive_frame = _FakeDiagramFrame(self._FRAME, count=2)
        interactive_candidate = self._candidate(
            "Topic", hit={"ok": False, "reason": "interactive"}
        )
        interactive_frame.candidates = [interactive_candidate]
        interactive_page = self._setup(controller, interactive_frame)
        with pytest.raises(BrowserOperationError) as interactive:
            await controller._diagram_add_child(
                self._FRAME, "Topic", deadline=time.monotonic() + 0.5
            )
        assert interactive.value.kind == "BrowserError"
        assert interactive.value.extra.get("do_not_repeat") is True
        assert interactive_candidate.click_calls == []
        assert interactive_page.mouse.clicks == []
        assert interactive_page.keyboard.press_calls == []
        await controller.shutdown()
        await manager.shutdown()


    def test_diagram_focus_script_checks_real_xmind_state_and_geometry(self):
        for token in (
            "div.sheet-viewer.active",
            "document.activeElement",
            "document.fonts",
            "readyState",
            'svg foreignObject[data-view-type="text"]',
            "getBoundingClientRect",
            "contenteditable",
            "opacity",
            ".editor-container",
            "span.text-desktop-caption",
            "pointer-events-none",
            "div.flex.flex-col.items-center",
            "Subtopic",
            "子主题",
            "tooltip",
            "aria-disabled",
            "toolbarReady",
            "toolbarReason",
            "toolbarLabel",
        ):
            assert token in _DIAGRAM_FOCUS_JS

    async def test_diagram_add_child_waits_for_canvas_fonts_target_and_stable_geometry(
        self, tmp_path
    ):
        controller, manager = self._controller(tmp_path, timeout_s=1.2)
        frame = _FakeDiagramFrame(self._FRAME, count=2)
        candidate = self._candidate("Central Topic")
        frame.candidates = [candidate]
        page = self._setup(controller, frame)

        def on_tab(key):
            if key == "Tab":
                frame.count_value = 3

        page.keyboard.on_press = on_tab
        stages = [
            {"hasFocus": False},
            {"sheetActive": False},
            {"activeInSheet": False},
            {"fontsStatus": "loading"},
            {"readyState": "interactive"},
            {"targetFound": False},
            {"activeRect": [0.0, 0.0, 202.0, 35.0]},
            {"activeRect": [8.0, 0.0, 202.0, 35.0]},
            {"activeRect": [0.0, 0.0, 202.0, 35.0]},
        ]

        def focus_for(call_index):
            if call_index < len(stages):
                return stages[call_index]
            return {}

        frame.focus = focus_for
        result = await controller.handle(
            {
                "action": "diagram_add_child",
                "frame_url": self._FRAME,
                "name": "Central Topic",
            }
        )
        assert result["ok"] is True, result
        assert result["pressed"] == "Tab"
        assert result["verified"] is True
        assert page.keyboard.press_calls == ["Tab"]
        assert frame.focus_calls >= len(stages) + 4
        focus_args = [
            arg for script, arg in frame.evaluate_calls if "hasFocus" in script
        ]
        assert focus_args
        assert all(arg == "Central Topic" for arg in focus_args)
        await controller.shutdown()
        await manager.shutdown()

    async def test_diagram_add_child_scales_stability_window_for_short_budget(
        self, tmp_path
    ):
        controller, manager = self._controller(tmp_path, timeout_s=0.12)
        frame = _FakeDiagramFrame(self._FRAME, count=1)
        candidate = self._candidate("Central Topic")
        frame.candidates = [candidate]
        page = self._setup(controller, frame)
        page.keyboard.on_press = lambda key: (
            setattr(frame, "count_value", 2) if key == "Tab" else None
        )
        started = time.monotonic()
        result = await controller.handle(
            {
                "action": "diagram_add_child",
                "frame_url": self._FRAME,
                "name": "Central Topic",
            }
        )
        elapsed = time.monotonic() - started
        assert result["ok"] is True, result
        assert page.keyboard.press_calls == ["Tab"]
        assert elapsed < 0.8
        await controller.shutdown()
        await manager.shutdown()

    async def test_diagram_add_child_rejects_unready_canvas_and_jittering_geometry(
        self, tmp_path
    ):
        for override in (
            {"sheetActive": False},
            {"activeInSheet": False},
            {"fontsStatus": "loading"},
            {"readyState": "interactive"},
            {"targetFound": False},
        ):
            controller, manager = self._controller(tmp_path, timeout_s=0.08)
            frame = _FakeDiagramFrame(self._FRAME, count=1, focus=override)
            candidate = self._candidate("Topic")
            frame.candidates = [candidate]
            page = self._setup(controller, frame)
            result = await controller.handle(
                {
                    "action": "diagram_add_child",
                    "frame_url": self._FRAME,
                    "name": "Topic",
                }
            )
            assert result["ok"] is False, override
            assert result["error"]["type"] == "UnsafeFocus", override
            assert result["tab_pressed"] is False, override
            assert result["do_not_repeat"] is True, override
            assert page.keyboard.press_calls == [], override
            await controller.shutdown()
            await manager.shutdown()

        controller, manager = self._controller(tmp_path, timeout_s=0.15)
        frame = _FakeDiagramFrame(self._FRAME, count=1)
        candidate = self._candidate("Topic")
        frame.candidates = [candidate]
        page = self._setup(controller, frame)

        def jitter(call_index):
            offset = 8.0 if call_index % 2 else 0.0
            return {
                "activeRect": [offset, 0.0, 202.0, 35.0],
                "targetRect": [10.0 + offset, 10.0, 200.0, 40.0],
            }

        frame.focus = jitter
        jittered = await controller.handle(
            {
                "action": "diagram_add_child",
                "frame_url": self._FRAME,
                "name": "Topic",
            }
        )
        assert jittered["ok"] is False
        assert jittered["error"]["type"] == "UnsafeFocus"
        assert jittered["tab_pressed"] is False
        assert page.keyboard.press_calls == []
        await controller.shutdown()
        await manager.shutdown()

    async def test_diagram_add_child_refuses_tab_without_toolbar(self, tmp_path):
        for focus_override, expected_reason in (
            (
                {
                    "toolbarReady": False,
                    "toolbarReason": "not_found",
                    "toolbarLabel": "",
                },
                "no exact subtopic or 子主题 toolbar label was found",
            ),
            (
                {
                    "toolbarReady": False,
                    "toolbarReason": "hidden",
                    "toolbarLabel": "Subtopic",
                },
                "the toolbar label is hidden",
            ),
            (
                {
                    "toolbarReady": False,
                    "toolbarReason": "disabled",
                    "toolbarLabel": "子主题",
                },
                "the toolbar label is disabled",
            ),
            (
                {
                    "toolbarReady": False,
                    "toolbarReason": "tooltip",
                    "toolbarLabel": "Subtopic",
                },
                "only a tooltip label was found",
            ),
            (
                {
                    "toolbarReady": False,
                    "toolbarReason": "canvas",
                    "toolbarLabel": "Subtopic",
                },
                "only a canvas topic label was found",
            ),
            (
                {
                    "toolbarReady": False,
                    "toolbarReason": "location",
                    "toolbarLabel": "Subtopic",
                },
                "the label is not in the editor toolbar",
            ),
        ):
            controller, manager = self._controller(tmp_path, timeout_s=0.08)
            frame = _FakeDiagramFrame(
                self._FRAME, count=1, focus=focus_override
            )
            candidate = self._candidate("Topic")
            frame.candidates = [candidate]
            page = self._setup(controller, frame)
            result = await controller.handle(
                {
                    "action": "diagram_add_child",
                    "frame_url": self._FRAME,
                    "name": "Topic",
                }
            )
            assert result["ok"] is False, focus_override
            assert result["error"]["type"] == "UnsafeFocus", focus_override
            assert result["tab_pressed"] is False, focus_override
            assert result["do_not_repeat"] is True, focus_override
            message = result["error"]["message"].lower()
            assert "toolbar" in message, focus_override
            assert "tab was not pressed" in message, focus_override
            assert expected_reason in message, (focus_override, message)
            assert len(candidate.click_calls) == 1, focus_override
            assert page.keyboard.press_calls == [], focus_override
            await controller.shutdown()
            await manager.shutdown()

    async def test_diagram_add_child_rejects_real_editing_immediately(
        self, tmp_path
    ):
        controller, manager = self._controller(tmp_path, timeout_s=2.0)
        frame = _FakeDiagramFrame(
            self._FRAME,
            count=1,
            focus={"editing": True, "sheetActive": False},
        )
        candidate = self._candidate("Topic")
        frame.candidates = [candidate]
        page = self._setup(controller, frame)
        started = time.monotonic()
        result = await controller.handle(
            {
                "action": "diagram_add_child",
                "frame_url": self._FRAME,
                "name": "Topic",
            }
        )
        elapsed = time.monotonic() - started
        assert result["ok"] is False
        assert result["error"]["type"] == "UnsafeFocus"
        assert result["tab_pressed"] is False
        assert page.keyboard.press_calls == []
        assert elapsed < 0.8
        await controller.shutdown()
        await manager.shutdown()


class TestBrowserMcpGuardInteraction:
    async def test_guard_rejects_interaction_by_default_and_batch_nesting(self, tmp_path):
        cfg = make_config(tmp_path, execute=True, fake_desktop=False)
        cfg.tkydive.browser.enabled = True
        manager = TaskManager(cfg, desktop=FakeDesktop())
        app = create_tkydive_app(manager=manager, config=cfg)
        for arguments in (
            {"action": "click", "name": "Apply"},
            {"action": "fill", "name": "Display Name", "text": "Ada"},
            {
                "action": "diagram_add_child",
                "frame_url": "https://app.xmind.com/xmind-embed-editor",
                "name": "Central Topic",
            },
            {
                "action": "batch",
                "steps": [{"action": "tabs"}, {"action": "click", "name": "Apply"}],
            },
            {"action": "batch", "steps": [{"action": "batch", "steps": [{"action": "tabs"}]}]},
            {"action": "batch", "steps": []},
        ):
            result = _payload(await app.call_tool("tkydive.browser", arguments))
            assert result["ok"] is False, arguments
            assert result["error"]["type"] == "ValidationError", arguments
        allowed = _payload(
            await app.call_tool(
                "tkydive.browser", {"action": "batch", "steps": [{"action": "tabs"}]}
            )
        )
        assert allowed["ok"] is True
        assert allowed["completed_steps"] == 1
        await app.tkydive_browser.shutdown()
        await manager.shutdown()

    async def test_guard_allows_interaction_when_configured(self, tmp_path):
        cfg = make_config(tmp_path, execute=True, fake_desktop=False)
        cfg.tkydive.browser.enabled = True
        cfg.tkydive.browser.allow_interaction = True
        manager = TaskManager(cfg, desktop=FakeDesktop())
        app = create_tkydive_app(manager=manager, config=cfg)
        click = _payload(
            await app.call_tool("tkydive.browser", {"action": "click", "name": "Apply"})
        )
        assert click["ok"] is False
        assert click["error"]["type"] == "NoTab"
        batch = _payload(
            await app.call_tool(
                "tkydive.browser",
                {"action": "batch", "steps": [{"action": "click", "name": "Apply"}]},
            )
        )
        assert batch["ok"] is False
        assert batch["failed_step"] == 0
        assert batch["error"]["type"] == "NoTab"
        assert batch["steps"][0]["ok"] is False
        diagram = _payload(
            await app.call_tool(
                "tkydive.browser",
                {
                    "action": "diagram_add_child",
                    "frame_url": "https://app.xmind.com/xmind-embed-editor",
                    "name": "Central Topic",
                },
            )
        )
        assert diagram["ok"] is False
        assert diagram["error"]["type"] == "NoTab"
        batch_diagram = _payload(
            await app.call_tool(
                "tkydive.browser",
                {
                    "action": "batch",
                    "steps": [
                        {
                            "action": "diagram_add_child",
                            "frame_url": "https://app.xmind.com/xmind-embed-editor",
                            "name": "Central Topic",
                        }
                    ],
                },
            )
        )
        assert batch_diagram["ok"] is False
        assert batch_diagram["error"]["type"] == "ValidationError"
        await app.tkydive_browser.shutdown()
        await manager.shutdown()

    async def test_browser_tool_validates_and_forwards_frame_url(self, tmp_path):
        cfg = make_config(tmp_path, execute=True, fake_desktop=False)
        cfg.tkydive.browser.enabled = True
        cfg.tkydive.browser.allow_interaction = True
        manager = TaskManager(cfg, desktop=FakeDesktop())
        app = create_tkydive_app(manager=manager, config=cfg)
        bad = _payload(
            await app.call_tool(
                "tkydive.browser",
                {
                    "action": "inspect",
                    "frame_url": "http://127.0.0.1:8000/frame?secret=1",
                },
            )
        )
        assert bad["ok"] is False
        assert bad["error"]["type"] == "ValidationError"
        inspect = _payload(
            await app.call_tool(
                "tkydive.browser",
                {
                    "action": "inspect",
                    "frame_url": "http://127.0.0.1:8000/frame",
                },
            )
        )
        assert inspect["ok"] is False
        assert inspect["error"]["type"] == "NoTab"
        wait = _payload(
            await app.call_tool(
                "tkydive.browser",
                {
                    "action": "wait_text",
                    "text": "Ready",
                    "frame_url": "http://127.0.0.1:8000/frame",
                    "timeout_s": 0.1,
                },
            )
        )
        assert wait["ok"] is False
        assert wait["error"]["type"] == "NoTab"
        bad_click = _payload(
            await app.call_tool(
                "tkydive.browser",
                {
                    "action": "click",
                    "name": "Next",
                    "frame_url": "http://127.0.0.1:8000/frame?secret=1",
                },
            )
        )
        assert bad_click["ok"] is False
        assert bad_click["error"]["type"] == "ValidationError"
        click = _payload(
            await app.call_tool(
                "tkydive.browser",
                {
                    "action": "click",
                    "name": "Next",
                    "frame_url": "http://127.0.0.1:8000/frame",
                },
            )
        )
        assert click["ok"] is False
        assert click["error"]["type"] == "NoTab"
        await app.tkydive_browser.shutdown()
        await manager.shutdown()
