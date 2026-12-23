"""Strict action-model validation tests (acceptance item 6)."""

from __future__ import annotations

import pytest

from tkydive.models import (
    ActionValidationError,
    ClickAction,
    DoneDecision,
    PressAction,
    TypeAction,
    VisionProtocolError,
    WaitAction,
    action_summary,
    parse_action,
    parse_actions,
    parse_vision_decision,
)


class TestActionModels:
    def test_valid_actions(self):
        click = parse_action({"action": "click", "x": 10, "y": 20})
        assert isinstance(click, ClickAction)
        assert (click.x, click.y) == (10, 20)
        text_click = parse_action({"action": "click", "text": "Continue"})
        assert isinstance(text_click, ClickAction)
        assert text_click.text == "Continue"
        typed = parse_action({"action": "type", "text": "hello"})
        assert isinstance(typed, TypeAction)
        assert typed.text == "hello"
        press = parse_action({"action": "press", "key": "Enter"})
        assert isinstance(press, PressAction)
        assert press.key == "enter"
        wait = parse_action({"action": "wait", "seconds": 0.5})
        assert isinstance(wait, WaitAction)
        assert wait.seconds == 0.5
        cond = parse_action(
            {"action": "wait", "condition": {"kind": "text", "text": "Done"}, "timeout_s": 2}
        )
        assert isinstance(cond, WaitAction)
        assert cond.condition.kind == "text"
        assert cond.timeout_s == 2.0
        for kind, extra in [
            ("window", {"title": "Notepad"}),
            ("change", {}),
        ]:
            cond_model = parse_action(
                {"action": "wait", "condition": {"kind": kind, **extra}, "timeout_s": 1}
            )
            assert cond_model.condition.kind == kind

    @pytest.mark.parametrize(
        "payload",
        [
            {"action": "click", "x": 1, "y": 2, "extra": 1},
            {"action": "type", "text": "hi", "verify": True},
            {"action": "press", "key": "enter", "times": 2},
            {"action": "wait", "seconds": 1, "timeout_s": 2},
            {"action": "wait", "condition": {"kind": "text", "text": "x"}, "timeout_s": 1, "x": 1},
            {"action": "wait", "condition": {"kind": "change", "x": 1}, "timeout_s": 1},
        ],
    )
    def test_rejects_extra_parameters(self, payload):
        with pytest.raises(ActionValidationError):
            parse_action(payload)

    @pytest.mark.parametrize(
        "payload",
        [
            {"action": "click", "x": "1", "y": 2},
            {"action": "click", "x": True, "y": 2},
            {"action": "click", "x": 1.5, "y": 2},
            {"action": "click", "x": 1},
            {"action": "click", "y": 2},
            {"action": "click"},
            {"action": "click", "x": 1, "y": 2, "text": "Save"},
            {"action": "type", "text": 123},
            {"action": "type", "text": ""},
            {"action": "press", "key": 5},
            {"action": "press", "key": "ctrl+a"},
            {"action": "press", "key": "run"},
            {"action": "wait", "seconds": "1"},
            {"action": "wait", "seconds": True},
            {"action": "wait", "seconds": 1.0, "condition": {"kind": "change"}, "timeout_s": 1},
            {"action": "wait", "condition": {"kind": "change"}},
            {"action": "wait"},
            {"action": "wait", "seconds": 1, "condition": {"kind": "change"}},
            {"action": "unknown", "value": 1},
            "click",
        ],
    )
    def test_rejects_bad_types_and_shapes(self, payload):
        with pytest.raises(ActionValidationError):
            parse_action(payload)

    @pytest.mark.parametrize(
        "payload",
        [
            {"action": "run_command", "command": "calc"},
            {"action": "hotkey", "keys": "ctrl+r"},
            {"action": "launch_application", "command": "cmd"},
            {"action": "observe"},
            {"action": "double_click", "x": 1, "y": 2},
        ],
    )
    def test_rejects_non_whitelisted_actions(self, payload):
        with pytest.raises(ActionValidationError):
            parse_action(payload)

    def test_plan_limits(self):
        with pytest.raises(ActionValidationError):
            parse_actions([], max_steps=2)
        with pytest.raises(ActionValidationError):
            parse_actions(
                [{"action": "wait", "seconds": 0.1}] * 3,
                max_steps=2,
            )
        plan = parse_actions(
            [{"action": "click", "x": 1, "y": 2}, {"action": "wait", "seconds": 0.1}],
            max_steps=2,
        )
        assert len(plan) == 2
        with pytest.raises(ActionValidationError):
            parse_actions("click", max_steps=2)

    def test_errors_never_echo_input_text(self):
        secret = "hunter2-secret-value"
        with pytest.raises(ActionValidationError) as info:
            parse_action({"action": "type", "text": secret, "extra_field": secret})
        assert secret not in str(info.value)
        with pytest.raises(ActionValidationError) as info2:
            parse_action({"action": "click", "x": 1, "y": 2, "text": secret})
        assert secret not in str(info2.value)

    def test_action_summary_hides_text(self):
        secret = "top-secret-typed"
        assert secret not in action_summary(parse_action({"action": "type", "text": secret}))
        assert secret not in action_summary(parse_action({"action": "click", "text": secret}))
        assert action_summary(parse_action({"action": "click", "x": 3, "y": 4})) == "click(3,4)"


class TestVisionDecisionParsing:
    def test_done_and_actions(self):
        decision = parse_vision_decision('{"action": "done"}')
        assert isinstance(decision, DoneDecision)
        action = parse_vision_decision(
            '```json\n{"action": "click", "x": 5, "y": 6}\n```'
        )
        assert isinstance(action, ClickAction)
        action2 = parse_vision_decision('```\n{"action": "press", "key": "tab"}\n```')
        assert isinstance(action2, PressAction)
        typed = parse_vision_decision({"action": "type", "text": "abc"})
        assert isinstance(typed, TypeAction)

    @pytest.mark.parametrize(
        "reply",
        [
            "",
            "not json",
            "[]",
            '{"action": "done", "x": 1}',
            '{"action": "run_command", "command": "calc"}',
            '{"action": "click", "x": "1", "y": 2}',
            '{"action": "click", "x": 1, "y": 2, "extra": true}',
            '{"action": "hotkey", "keys": "ctrl+r"}',
            'Sure: {"action": "press", "key": "tab"} done',
            'Note ```json\n{"action": "done"}\n```',
            '```json\n{"action": "done"}\n``` trailing',
            '{"action": "done"} {"action": "done"}',
            '```json\n{"action": "done"}\n{"action": "done"}\n```',
            '```json\n{"action": "done"}\n```\n```json\n{"action": "done"}\n```',
            '```json\n{"action": "done"}',
            '[{"action": "done"}]',
            '{"action": "done", "action": "done"}',
            '{"action": "wait", "condition": {"kind": "change", "kind": "change"}, "timeout_s": 1}',
            '{"action": "type", "text": NaN}',
        ],
    )
    def test_invalid_replies_rejected(self, reply):
        with pytest.raises(VisionProtocolError) as info:
            parse_vision_decision(reply)
        assert info.value.message
        assert str(info.value) == info.value.message

    def test_protocol_error_does_not_echo_model_text(self):
        secret = "secret-model-output"
        with pytest.raises(VisionProtocolError) as info:
            parse_vision_decision(f"prose {secret} without json")
        assert secret not in str(info.value)
        assert secret not in info.value.message
        with pytest.raises(VisionProtocolError) as info2:
            parse_vision_decision(f'{{"action": "type", "text": "{secret}", "bad": 1}}')
        assert secret not in str(info2.value)
        assert secret not in info2.value.message
        untrusted_field = "untrusted_extra_field_name"
        with pytest.raises(VisionProtocolError) as info3:
            parse_vision_decision(
                f'{{"action": "type", "text": "ok", "{untrusted_field}": 1}}'
            )
        assert untrusted_field not in str(info3.value)
        assert untrusted_field not in info3.value.message
        untrusted_tag = "untrusted_action_tag"
        with pytest.raises(VisionProtocolError) as info4:
            parse_vision_decision(f'{{"action": "{untrusted_tag}"}}')
        assert untrusted_tag not in str(info4.value)
        assert untrusted_tag not in info4.value.message
        with pytest.raises(ActionValidationError) as info5:
            parse_action({"action": "type", "text": "ok", untrusted_field: 1})
        assert untrusted_field not in str(info5.value)
        assert untrusted_field not in info5.value.message
