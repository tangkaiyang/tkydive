"""Strict, whitelisted task actions for tkydive.

Only five side-effecting actions are allowed: click, type, press, wait
(optionally with a verifiable wait condition) and open_url (strict http/https
navigation through the system default browser, batch-only). Extra fields,
coercion, unknown actions and non-whitelisted parameters are rejected by
Pydantic's strict validation. No arbitrary method names or commands are ever
accepted.
"""

from __future__ import annotations

import ipaddress
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError, model_validator

MAX_TEXT_LENGTH = 10000
MAX_TARGET_TEXT_LENGTH = 200
MAX_URL_LENGTH = 2048

_ALLOWED_NAMED_KEYS = frozenset(
    {
        "enter",
        "tab",
        "esc",
        "escape",
        "space",
        "backspace",
        "delete",
        "insert",
        "up",
        "down",
        "left",
        "right",
        "home",
        "end",
        "pageup",
        "pagedown",
        "capslock",
        "numlock",
        "scrolllock",
        "printscreen",
        "pause",
        "volumeup",
        "volumedown",
        "volumemute",
        *(f"f{index}" for index in range(1, 13)),
    }
)


class ActionValidationError(ValueError):
    """A safe, sanitized description of an invalid task input."""

    def __init__(self, message: str) -> None:
        self.message = str(message)
        super().__init__(self.message)

    def __str__(self) -> str:
        return self.message


class VisionProtocolError(ValueError):
    """The vision model returned something outside the restricted contract."""

    def __init__(self, message: str) -> None:
        self.message = str(message)
        super().__init__(self.message)

    def __str__(self) -> str:
        return self.message


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class ClickAction(_StrictModel):
    action: Literal["click"]
    x: int | None = None
    y: int | None = None
    text: str | None = Field(default=None, min_length=1, max_length=MAX_TARGET_TEXT_LENGTH)

    @model_validator(mode="after")
    def _validate_target(self) -> ClickAction:
        has_coords = self.x is not None or self.y is not None
        has_text = self.text is not None
        if has_coords and (self.x is None or self.y is None):
            raise ValueError("click requires both x and y, or text")
        if not has_coords and not has_text:
            raise ValueError("click requires coordinates (x, y) or a text target")
        if has_coords and has_text:
            raise ValueError("click accepts either coordinates or text, not both")
        if self.text is not None and _has_control_chars(self.text):
            raise ValueError("click text must not contain control characters")
        return self


class TypeAction(_StrictModel):
    action: Literal["type"]
    text: str = Field(min_length=1, max_length=MAX_TEXT_LENGTH)


class PressAction(_StrictModel):
    action: Literal["press"]
    key: str = Field(min_length=1, max_length=24)

    @model_validator(mode="after")
    def _validate_key(self) -> PressAction:
        normalized = self.key.strip().lower()
        if normalized in _ALLOWED_NAMED_KEYS:
            self.key = normalized
            return self
        if len(normalized) == 1 and normalized.isalnum() and normalized.isascii():
            self.key = normalized
            return self
        raise ValueError("press key is not in the allowed key whitelist")


class TextCondition(_StrictModel):
    kind: Literal["text"]
    text: str = Field(min_length=1, max_length=MAX_TARGET_TEXT_LENGTH)

    @model_validator(mode="after")
    def _validate_text(self) -> TextCondition:
        if _has_control_chars(self.text):
            raise ValueError("wait condition text must not contain control characters")
        return self


class WindowCondition(_StrictModel):
    kind: Literal["window"]
    title: str = Field(min_length=1, max_length=MAX_TARGET_TEXT_LENGTH)

    @model_validator(mode="after")
    def _validate_title(self) -> WindowCondition:
        if _has_control_chars(self.title):
            raise ValueError("wait condition title must not contain control characters")
        return self


class ChangeCondition(_StrictModel):
    kind: Literal["change"]


WaitCondition = Annotated[
    TextCondition | WindowCondition | ChangeCondition,
    Field(discriminator="kind"),
]


class WaitAction(_StrictModel):
    action: Literal["wait"]
    seconds: float | None = Field(default=None, gt=0, le=3600, allow_inf_nan=False)
    condition: WaitCondition | None = None
    timeout_s: float | None = Field(default=None, gt=0, le=3600, allow_inf_nan=False)

    @model_validator(mode="after")
    def _validate_wait(self) -> WaitAction:
        if self.seconds is not None:
            if self.condition is not None or self.timeout_s is not None:
                raise ValueError("wait accepts either seconds or condition+timeout_s, not both")
            return self
        if self.condition is None or self.timeout_s is None:
            raise ValueError("wait requires seconds, or condition with timeout_s")
        return self


class OpenUrlAction(_StrictModel):
    action: Literal["open_url"]
    url: str = Field(min_length=1, max_length=MAX_URL_LENGTH)

    @model_validator(mode="after")
    def _validate_url(self) -> OpenUrlAction:
        _validate_open_url(self.url)
        return self


class DoneDecision(_StrictModel):
    action: Literal["done"]


Action = Annotated[
    ClickAction | TypeAction | PressAction | WaitAction | OpenUrlAction,
    Field(discriminator="action"),
]
VisionDecision = Annotated[
    ClickAction | TypeAction | PressAction | WaitAction | DoneDecision,
    Field(discriminator="action"),
]

ACTION_ADAPTER: TypeAdapter[Any] = TypeAdapter(Action)
DECISION_ADAPTER: TypeAdapter[Any] = TypeAdapter(VisionDecision)


def _has_control_chars(text: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in text)


def _validate_host(host: str) -> None:
    if not host or len(host) > 253:
        raise ValueError("url host is invalid")
    labels = host.split(".")
    if any(not label or len(label) > 63 for label in labels):
        raise ValueError("url host is invalid")
    for label in labels:
        if label.startswith("-") or label.endswith("-"):
            raise ValueError("url host is invalid")
        if not all((ch.isascii() and ch.isalnum()) or ch == "-" for ch in label):
            raise ValueError("url host is invalid")
    if len(labels) == 4 and all(label.isdigit() for label in labels):
        try:
            ipaddress.IPv4Address(host)
        except ValueError:
            raise ValueError("url host is invalid") from None


def _validate_open_url(url: str) -> None:
    """Accept only strict, plain ASCII http/https URLs without credentials."""
    if not 1 <= len(url) <= MAX_URL_LENGTH:
        raise ValueError("url length is out of range")
    for ch in url:
        if ord(ch) < 0x21 or ord(ch) > 0x7E:
            raise ValueError("url must contain only printable ASCII without whitespace")
        if ch == "\\":
            raise ValueError("url must not contain backslashes")
    try:
        parsed = urlsplit(url)
    except ValueError:
        raise ValueError("url is not a valid http/https URL") from None
    if parsed.scheme.lower() not in {"http", "https"}:
        raise ValueError("url scheme must be http or https")
    netloc = parsed.netloc
    if not netloc:
        raise ValueError("url must include a host")
    if "@" in netloc or parsed.username is not None or parsed.password is not None:
        raise ValueError("url must not contain credentials")
    if parsed.hostname is None:
        raise ValueError("url must include a host")
    port_text: str | None = None
    if netloc.startswith("["):
        end = netloc.find("]")
        if end == -1:
            raise ValueError("url host is invalid")
        host_text = netloc[1:end]
        rest = netloc[end + 1 :]
        if rest:
            if not rest.startswith(":"):
                raise ValueError("url host is invalid")
            port_text = rest[1:]
        try:
            ipaddress.IPv6Address(host_text)
        except ValueError:
            raise ValueError("url host is invalid") from None
    else:
        if netloc.count(":") > 1:
            raise ValueError("url port is invalid")
        if ":" in netloc:
            host_text, port_text = netloc.split(":", 1)
        else:
            host_text = netloc
        _validate_host(host_text)
    if port_text is not None:
        if not port_text or not port_text.isascii() or not port_text.isdigit():
            raise ValueError("url port is invalid")
        port = int(port_text)
        if not 1 <= port <= 65535:
            raise ValueError("url port is invalid")
    try:
        _ = parsed.port
    except ValueError:
        raise ValueError("url port is invalid") from None


_SAFE_LOCATION_PARTS = frozenset(
    {
        "action",
        "x",
        "y",
        "text",
        "key",
        "seconds",
        "condition",
        "timeout_s",
        "kind",
        "title",
        "url",
    }
)

_SAFE_ERROR_MESSAGES = {
    "missing": "required field is missing",
    "extra_forbidden": "unexpected field",
    "literal_error": "invalid action or value",
    "union_tag_invalid": "invalid or missing tag",
    "union_tag_not_found": "missing tag",
    "int_type": "invalid integer",
    "int_parsing": "invalid integer",
    "int_from_float": "invalid integer",
    "bool_type": "invalid boolean",
    "bool_parsing": "invalid boolean",
    "string_type": "invalid string",
    "string_too_short": "text is too short",
    "string_too_long": "text is too long",
    "greater_than": "value is out of range",
    "greater_than_equal": "value is out of range",
    "less_than": "value is out of range",
    "less_than_equal": "value is out of range",
    "finite_number": "value must be finite",
    "float_type": "invalid number",
    "float_parsing": "invalid number",
    "json_invalid": "malformed JSON",
}


def sanitize_errors(exc: ValidationError) -> str:
    """Render Pydantic errors without echoing untrusted input or field names."""
    parts: list[str] = []
    for error in exc.errors(
        include_input=False, include_url=False, include_context=False
    ):
        kind = str(error.get("type", ""))
        if kind == "value_error":
            message = str(error.get("msg", "")).removeprefix("Value error, ")
        else:
            message = _SAFE_ERROR_MESSAGES.get(kind, "invalid value")
        message = message[:200]
        location = ".".join(
            str(part)
            for part in error.get("loc", ())
            if (isinstance(part, int) or (isinstance(part, str) and part in _SAFE_LOCATION_PARTS))
        )
        parts.append(f"{location}: {message}" if location else message)
        if len(parts) >= 4:
            break
    return "; ".join(parts) or "invalid input"


def parse_action(data: Any) -> Any:
    """Validate one action dict into a strict action model."""
    if not isinstance(data, dict):
        raise ActionValidationError("each action must be an object")
    try:
        return ACTION_ADAPTER.validate_python(data)
    except ValidationError as exc:
        raise ActionValidationError(sanitize_errors(exc)) from None


def parse_actions(raw: Any, *, max_steps: int) -> list[Any]:
    """Validate a bounded action list; errors never include input text."""
    if not isinstance(raw, list):
        raise ActionValidationError("actions must be a list")
    if not raw:
        raise ActionValidationError("actions must not be empty")
    if len(raw) > max_steps:
        raise ActionValidationError(f"plan exceeds max_steps ({max_steps})")
    return [parse_action(item) for item in raw]


def parse_vision_decision(content: Any) -> Any:
    """Parse a model reply into a single restricted action or ``done``.

    A string reply must contain exactly one complete JSON object, optionally
    wrapped in a single complete code fence. Prose, arrays, multiple objects
    and duplicate keys are rejected. Raw model text is never echoed in errors.
    """
    if isinstance(content, dict):
        payload: Any = content
    else:
        if not isinstance(content, str) or not content.strip():
            raise VisionProtocolError("vision reply was empty")
        payload = _parse_strict_json_object(content)
    try:
        return DECISION_ADAPTER.validate_python(payload)
    except ValidationError as exc:
        raise VisionProtocolError(sanitize_errors(exc)) from None


class _DuplicateKeyError(ValueError):
    pass


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for key, value in pairs:
        if key in obj:
            raise _DuplicateKeyError
        obj[key] = value
    return obj


def _reject_constant(_value: str) -> Any:
    raise ValueError


def _parse_strict_json_object(text: str) -> dict[str, Any]:
    import json  # noqa: PLC0415

    stripped = text.strip()
    if stripped.startswith("```"):
        lines = stripped.splitlines()
        if (
            len(lines) < 3
            or lines[-1].strip() != "```"
            or lines[0].strip().lower() not in {"```", "```json"}
        ):
            raise VisionProtocolError("vision reply must be one complete JSON object")
        inner = "\n".join(lines[1:-1])
        if "```" in inner:
            raise VisionProtocolError("vision reply must contain a single code fence")
        stripped = inner.strip()
    if not stripped:
        raise VisionProtocolError("vision reply was empty")
    try:
        parsed = json.loads(
            stripped,
            object_pairs_hook=_reject_duplicate_keys,
            parse_constant=_reject_constant,
        )
    except _DuplicateKeyError:
        raise VisionProtocolError("vision reply contained duplicate keys") from None
    except (json.JSONDecodeError, ValueError):
        raise VisionProtocolError("vision reply must be one complete JSON object") from None
    if not isinstance(parsed, dict):
        raise VisionProtocolError("vision reply must be a JSON object")
    return parsed


def action_name(action: Any) -> str:
    return str(getattr(action, "action", "unknown"))


def action_summary(action: Any) -> str:
    """Log/status-safe action description (never includes typed text)."""
    kind = action_name(action)
    if isinstance(action, ClickAction):
        if action.x is not None and action.y is not None:
            return f"click({action.x},{action.y})"
        return f"click_text(chars={len(action.text or '')})"
    if isinstance(action, TypeAction):
        return f"type(chars={len(action.text)})"
    if isinstance(action, PressAction):
        return f"press({action.key})"
    if isinstance(action, WaitAction):
        if action.seconds is not None:
            return f"wait({action.seconds}s)"
        return f"wait({action.condition.kind},timeout={action.timeout_s}s)"
    if isinstance(action, OpenUrlAction):
        return "open_url"
    return kind
