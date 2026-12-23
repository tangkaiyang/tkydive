"""Restricted real-Notepad vision smoke test for tkydive (Windows only).

What it does
------------
1. Reads model connection settings only from process environment variables
   ``TKYDIVE_TEST_URL`` / ``TKYDIVE_TEST_MODEL`` / ``TKYDIVE_VLM_API_KEY``.
   Values are never printed, logged or written to disk.
2. Runs a real vision JSON connectivity probe with ``images/fallback_pipeline.png``
   through ``OpenAICompatibleVisionClient``. The expected reply is a JSON object
   with ``type`` = the large title below marker ``01`` (``UIA``). If the stock
   client returns empty/non-JSON, the script records a safe diagnostic and uses a
   test-only subclass with a larger ``max_tokens`` so a reasoning model has room
   to emit the JSON reply.
3. Checks that no Notepad process/window exists, opens exactly one dedicated
   blank Notepad, verifies its title is untitled and its edit control is empty.
4. Injects a restricted desktop + edit-region PrintWindow frame source into
   ``tkydive.server.build_task_manager`` together with a real
   ``OpenAICompatibleVisionClient``, wraps it with a strict next-step whitelist
   and runs a real ``tkydive.start(goal)`` / ``tkydive.status`` task through
   ``create_tkydive_app`` MCP ``call_tool``. Only the edit region of the new
   Notepad window is captured and sent; no full-screen capture, no global
   keyboard/mouse, no clipboard, no other windows, no saves, no closing.
5. Reads the final edit control text via ``WM_GETTEXT`` for an independent
   assertion and prints a sanitized JSON summary.

Run with::

    .venv/Scripts/python.exe scripts/tkydive_notepad_vision_smoke.py
"""

from __future__ import annotations

import argparse
import asyncio
import ctypes
import json
import logging
import os
import subprocess
import sys
import tempfile
import threading
import time
from ctypes import wintypes
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]

if str(PROJECT_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT / "src"))

from tkydive.desktop import Frame, FrameSource, _outcome, frame_from_image  # noqa: E402
from tkydive.manager import TaskManager  # noqa: E402
from tkydive.models import (  # noqa: E402
    ClickAction,
    DoneDecision,
    PressAction,
    TypeAction,
    VisionProtocolError,
    WaitAction,
    action_name,
    parse_vision_decision,
)
from tkydive.server import build_task_manager, create_tkydive_app  # noqa: E402
from tkydive.vision import (  # noqa: E402
    OpenAICompatibleVisionClient,
    VisionError,
    _VISION_PROMPT,
)
from universal_computer.config import AppConfig, TkydiveVisionConfig  # noqa: E402
from universal_computer.mcp.compat import extract_result  # noqa: E402

LINE1 = "你好，这是桌面自动化测试"
LINE2 = "DeepSeek V4.1 Flash"
EXPECTED_TEXT = f"{LINE1}\n{LINE2}"
EXPECTED_STATES = ["", LINE1, f"{LINE1}\n", EXPECTED_TEXT]
CONNECTIVITY_EXPECTED_TYPE = "UIA"
DEFAULT_ADJUSTED_MAX_TOKENS = 1200
ENV_URL = "TKYDIVE_TEST_URL"
ENV_MODEL = "TKYDIVE_TEST_MODEL"
ENV_KEY = "TKYDIVE_VLM_API_KEY"
TERMINAL_STATES = frozenset({"completed", "failed", "stopped"})

CONNECTIVITY_GOAL = (
    "Connectivity check only. Look at the image and identify the large text "
    "directly below the marker '01' (the first stage box title). Reply with "
    'ONLY a JSON object {"type": "<the identified text>"} and nothing else.'
)

NOTEPAD_GOAL = (
    "Windows 记事本视觉冒烟测试。截图只包含新建空白记事本的编辑区，编辑区已就绪，"
    "不需要点击或等待。必须严格按以下顺序逐步执行，每次只输出当前屏幕的下一个动作，"
    "格式为单个 JSON 对象："
    '第一步：action type，text 精确为 "你好，这是桌面自动化测试"；'
    '第二步：action press，key 精确为 "enter"；'
    '第三步：action type，text 精确为 "DeepSeek V4.1 Flash"；'
    "第四步：两行完成后 action done。"
    "只允许以上动作和文本，禁止 click、wait、其他按键或其他文字；"
    "不要保存文件，不要关闭窗口。"
)


def _ms_since(start: float) -> float:
    return round(time.monotonic() - start, 3)


# ---------------------------------------------------------------------------
# Vision client: real OpenAICompatibleVisionClient posts
# ---------------------------------------------------------------------------
class SmokeVisionClient(OpenAICompatibleVisionClient):
    """Test-only OpenAICompatibleVisionClient with room for reasoning tokens.

    This is the only production-class behaviour adjusted by the smoke test:
    ``max_tokens`` is raised (default 1200) because the stock client's fixed
    ``max_tokens=200`` is consumed by reasoning tokens on this model, leaving
    ``content`` empty. Prompt, payload shape, endpoint construction and error
    sanitization remain identical. Redirects are not followed and environment
    proxies/netrc are ignored (``trust_env=False``).
    """

    def __init__(
        self,
        config: TkydiveVisionConfig,
        *,
        max_tokens: int = DEFAULT_ADJUSTED_MAX_TOKENS,
    ) -> None:
        super().__init__(config)
        self.max_tokens = int(max_tokens)
        self.last_meta: dict[str, Any] = {}

    async def decide_with_meta(
        self,
        *,
        goal: str,
        frame: Frame,
        screen_size: tuple[int, int],
        timeout_s: float,
    ) -> tuple[str, dict[str, Any]]:
        if not self.is_configured():
            raise VisionError("vision endpoint is not configured")
        try:
            import httpx  # noqa: PLC0415
        except ImportError as exc:
            raise VisionError("httpx is not installed") from exc
        prompt = _VISION_PROMPT.format(
            goal=goal,
            width=screen_size[0],
            height=screen_size[1],
        )
        data_url = await asyncio.to_thread(frame.to_data_url)
        payload: dict[str, Any] = {
            "model": self.config.model,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": prompt},
                        {"type": "image_url", "image_url": {"url": data_url}},
                    ],
                }
            ],
            "max_tokens": self.max_tokens,
            "temperature": 0.0,
        }
        headers: dict[str, str] = {"Content-Type": "application/json"}
        api_key = os.environ.get(self.config.api_key_env, "")
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        url = f"{self.config.base_url.rstrip('/')}/chat/completions"
        try:
            async with httpx.AsyncClient(
                timeout=timeout_s, follow_redirects=False, trust_env=False
            ) as client:
                response = await client.post(url, headers=headers, json=payload)
        except Exception as exc:  # noqa: BLE001 - never expose request details
            raise VisionError(f"vision request failed: {type(exc).__name__}") from None
        if response.status_code >= 300:
            raise VisionError(f"vision request failed: HTTP {response.status_code}")
        try:
            body = response.json()
            choice = body["choices"][0]
            message = choice["message"]
            content = message["content"]
        except Exception:  # noqa: BLE001 - unexpected response shape
            raise VisionError("vision response had an unexpected shape") from None
        if not isinstance(content, str):
            raise VisionError("vision response content was not text")
        usage = body.get("usage") if isinstance(body.get("usage"), dict) else {}
        details = (
            usage.get("completion_tokens_details")
            if isinstance(usage.get("completion_tokens_details"), dict)
            else {}
        )
        reasoning = message.get("reasoning_content")
        meta = {
            "max_tokens": self.max_tokens,
            "status": int(response.status_code),
            "finish_reason": choice.get("finish_reason"),
            "prompt_tokens": usage.get("prompt_tokens"),
            "completion_tokens": usage.get("completion_tokens"),
            "reasoning_tokens": details.get("reasoning_tokens"),
            "content_len": len(content),
            "reasoning_len": len(reasoning) if isinstance(reasoning, str) else None,
        }
        self.last_meta = meta
        return content, meta

    async def decide(
        self,
        *,
        goal: str,
        frame: Frame,
        screen_size: tuple[int, int],
        timeout_s: float,
    ) -> str:
        content, _ = await self.decide_with_meta(
            goal=goal,
            frame=frame,
            screen_size=screen_size,
            timeout_s=timeout_s,
        )
        return content


def _validate_type_reply(raw: Any) -> tuple[bool, dict[str, Any]]:
    if not isinstance(raw, str):
        return False, {"reason": "non_text_reply"}
    text = raw.strip()
    if not text:
        return False, {"reason": "empty_content", "raw_len": 0}
    if text.startswith("```"):
        lines = text.splitlines()
        if len(lines) >= 3 and lines[-1].strip() == "```":
            text = "\n".join(lines[1:-1]).strip()
    try:
        parsed = json.loads(text)
    except (json.JSONDecodeError, ValueError):
        return False, {"reason": "non_json", "raw_len": len(raw)}
    if not isinstance(parsed, dict):
        return False, {"reason": "non_object_json", "raw_len": len(raw)}
    if "type" not in parsed:
        return False, {"reason": "missing_type_key", "keys": sorted(parsed)[:10]}
    value = str(parsed["type"]).strip()
    if value.upper() != CONNECTIVITY_EXPECTED_TYPE:
        return False, {"reason": "wrong_type_value", "type_value": value[:80]}
    return True, {"reason": "ok", "type_value": value, "raw_len": len(raw)}


async def _connectivity_check(
    vision_cfg: TkydiveVisionConfig,
    image_path: Path,
    adjusted_max_tokens: int,
) -> tuple[dict[str, Any], OpenAICompatibleVisionClient | None]:
    from PIL import Image  # noqa: PLC0415

    im = Image.open(image_path).convert("RGB")
    frame = frame_from_image(im)
    screen_size = im.size
    report: dict[str, Any] = {
        "image": str(image_path.relative_to(PROJECT_ROOT)).replace("\\", "/"),
        "expected_type": CONNECTIVITY_EXPECTED_TYPE,
    }
    timeout_s = float(vision_cfg.request_timeout_s)

    official = OpenAICompatibleVisionClient(vision_cfg)
    started = time.monotonic()
    official_raw: Any = None
    official_error: str | None = None
    try:
        official_raw = await official.decide(
            goal=CONNECTIVITY_GOAL,
            frame=frame,
            screen_size=screen_size,
            timeout_s=timeout_s,
        )
    except Exception as exc:  # noqa: BLE001 - sanitized diagnostics only
        official_error = getattr(exc, "message", None) or type(exc).__name__
    official_ok, official_detail = _validate_type_reply(official_raw)
    report["official"] = {
        "elapsed_s": _ms_since(started),
        "ok": official_ok,
        "detail": official_detail,
        "error": official_error,
    }
    if official_ok:
        report["adjusted_used"] = False
        report["active_client"] = "OpenAICompatibleVisionClient(max_tokens=200)"
        return report, official

    # Safe diagnostic with the stock token budget to expose reasoning usage.
    diagnostic_max_tokens = 200
    diag = SmokeVisionClient(vision_cfg, max_tokens=diagnostic_max_tokens)
    started = time.monotonic()
    try:
        diag_raw, diag_meta = await diag.decide_with_meta(
            goal=CONNECTIVITY_GOAL,
            frame=frame,
            screen_size=screen_size,
            timeout_s=timeout_s,
        )
        diag_ok, diag_detail = _validate_type_reply(diag_raw)
        report["diagnostic_max_tokens_200"] = {
            "elapsed_s": _ms_since(started),
            "ok": diag_ok,
            "detail": diag_detail,
            "meta": diag_meta,
        }
    except Exception as exc:  # noqa: BLE001
        report["diagnostic_max_tokens_200"] = {
            "elapsed_s": _ms_since(started),
            "error": getattr(exc, "message", None) or type(exc).__name__,
        }

    adjusted = SmokeVisionClient(vision_cfg, max_tokens=adjusted_max_tokens)
    started = time.monotonic()
    try:
        adjusted_raw, adjusted_meta = await adjusted.decide_with_meta(
            goal=CONNECTIVITY_GOAL,
            frame=frame,
            screen_size=screen_size,
            timeout_s=timeout_s,
        )
        adjusted_ok, adjusted_detail = _validate_type_reply(adjusted_raw)
        report["adjusted_client"] = {
            "max_tokens": adjusted_max_tokens,
            "elapsed_s": _ms_since(started),
            "ok": adjusted_ok,
            "detail": adjusted_detail,
            "meta": adjusted_meta,
        }
    except Exception as exc:  # noqa: BLE001
        report["adjusted_client"] = {
            "max_tokens": adjusted_max_tokens,
            "elapsed_s": _ms_since(started),
            "ok": False,
            "error": getattr(exc, "message", None) or type(exc).__name__,
        }
        return report, None

    if not adjusted_ok:
        return report, None
    report["adjusted_used"] = True
    report["active_client"] = (
        f"SmokeVisionClient(OpenAICompatibleVisionClient, max_tokens={adjusted_max_tokens})"
    )
    return report, adjusted


# ---------------------------------------------------------------------------
# Win32 helpers: windows, Notepad edit control, PrintWindow
# ---------------------------------------------------------------------------
if sys.platform != "win32":  # pragma: no cover - Windows-only smoke test
    raise SystemExit("This smoke test requires Windows.")

import win32con  # noqa: E402
import win32gui  # noqa: E402
import win32process  # noqa: E402
import win32ui  # noqa: E402

_user32 = ctypes.WinDLL("user32", use_last_error=True)
_user32.SendMessageW.argtypes = [
    wintypes.HWND,
    wintypes.UINT,
    wintypes.WPARAM,
    wintypes.LPARAM,
]
_user32.SendMessageW.restype = ctypes.c_ssize_t
_user32.PrintWindow.argtypes = [wintypes.HWND, wintypes.HDC, wintypes.UINT]
_user32.PrintWindow.restype = wintypes.BOOL
_user32.MapVirtualKeyW.argtypes = [wintypes.UINT, wintypes.UINT]
_user32.MapVirtualKeyW.restype = wintypes.UINT

WM_GETTEXT = 0x000D
WM_GETTEXTLENGTH = 0x000E
WM_CHAR = 0x0102
WM_KEYDOWN = 0x0100
WM_KEYUP = 0x0101
VK_RETURN = 0x0D
PW_RENDERFULLCONTENT = 0x00000002
TH32CS_SNAPPROCESS = 0x00000002
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value


class _PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("cntUsage", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD),
        ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", wintypes.DWORD),
        ("cntThreads", wintypes.DWORD),
        ("th32ParentProcessID", wintypes.DWORD),
        ("pcPriClassBase", ctypes.c_long),
        ("dwFlags", wintypes.DWORD),
        ("szExeFile", wintypes.WCHAR * 260),
    ]


def _set_dpi_awareness() -> None:
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:  # noqa: BLE001
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:  # noqa: BLE001
            pass


def _send_message(hwnd: int, msg: int, wparam: int = 0, lparam: int = 0) -> int:
    return int(_user32.SendMessageW(hwnd, msg, wparam, lparam))


def read_control_text(hwnd: int) -> str:
    if not win32gui.IsWindow(hwnd):
        raise RuntimeError("target control window no longer exists")
    length = _send_message(hwnd, WM_GETTEXTLENGTH, 0, 0)
    if length <= 0:
        return ""
    buffer = ctypes.create_unicode_buffer(length + 2)
    copied = _send_message(hwnd, WM_GETTEXT, length + 2, ctypes.addressof(buffer))
    if copied < 0:
        raise RuntimeError("WM_GETTEXT failed")
    return buffer.value[:copied] if copied <= len(buffer.value) else buffer.value


def send_char(hwnd: int, ch: str) -> None:
    _send_message(hwnd, WM_CHAR, ord(ch), 0)


def send_enter_key(hwnd: int) -> None:
    """Send targeted Enter key messages to the dedicated edit control."""
    scan = int(_user32.MapVirtualKeyW(VK_RETURN, 0)) & 0xFF
    down_lparam = 1 | (scan << 16)
    up_lparam = down_lparam | (1 << 30) | (1 << 31)
    _send_message(hwnd, WM_KEYDOWN, VK_RETURN, down_lparam)
    _send_message(hwnd, WM_KEYUP, VK_RETURN, up_lparam)


def _normalize_newlines(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _enum_top_windows() -> dict[int, dict[str, Any]]:
    windows: dict[int, dict[str, Any]] = {}

    def _cb(hwnd: int, _extra: Any) -> bool:
        try:
            _tid, pid = win32process.GetWindowThreadProcessId(hwnd)
            windows[hwnd] = {
                "class": win32gui.GetClassName(hwnd),
                "pid": int(pid),
                "visible": bool(win32gui.IsWindowVisible(hwnd)),
            }
        except Exception:  # noqa: BLE001
            pass
        return True

    win32gui.EnumWindows(_cb, None)
    return windows


def _list_notepad_pids() -> list[int]:
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel32.Process32FirstW.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(_PROCESSENTRY32W),
    ]
    kernel32.Process32FirstW.restype = wintypes.BOOL
    kernel32.Process32NextW.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(_PROCESSENTRY32W),
    ]
    kernel32.Process32NextW.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    snapshot = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if snapshot == INVALID_HANDLE_VALUE:
        raise OSError("CreateToolhelp32Snapshot failed")
    pids: list[int] = []
    try:
        entry = _PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(entry)
        ok = kernel32.Process32FirstW(snapshot, ctypes.byref(entry))
        while ok:
            if entry.szExeFile.lower() == "notepad.exe":
                pids.append(int(entry.th32ProcessID))
            ok = kernel32.Process32NextW(snapshot, ctypes.byref(entry))
    finally:
        kernel32.CloseHandle(snapshot)
    return sorted(pids)


def _iter_descendants(hwnd: int):
    child = win32gui.GetWindow(hwnd, win32con.GW_CHILD)
    while child:
        yield child
        yield from _iter_descendants(child)
        child = win32gui.GetWindow(child, win32con.GW_HWNDNEXT)


def _find_edit_controls(main_hwnd: int) -> list[tuple[int, str, tuple[int, int, int, int]]]:
    found: list[tuple[int, str, tuple[int, int, int, int]]] = []
    for child in _iter_descendants(main_hwnd):
        try:
            cls = win32gui.GetClassName(child)
            if cls not in {"RichEditD2DPT", "Edit"}:
                continue
            if not win32gui.IsWindowVisible(child):
                continue
            rect = win32gui.GetWindowRect(child)
            if rect[2] > rect[0] and rect[3] > rect[1]:
                found.append((child, cls, rect))
        except Exception:  # noqa: BLE001
            continue
    return found


def _is_all_black(image: Any) -> bool:
    return image.getbbox() is None


def _printwindow_to_image(hwnd: int, width: int, height: int, flag: int) -> Any:
    from PIL import Image  # noqa: PLC0415

    hwnd_dc = win32gui.GetWindowDC(hwnd)
    if not hwnd_dc:
        return None
    src_dc = None
    mem_dc = None
    bmp = None
    try:
        src_dc = win32ui.CreateDCFromHandle(hwnd_dc)
        mem_dc = src_dc.CreateCompatibleDC()
        bmp = win32ui.CreateBitmap()
        bmp.CreateCompatibleBitmap(src_dc, width, height)
        mem_dc.SelectObject(bmp)
        ok = _user32.PrintWindow(hwnd, mem_dc.GetSafeHdc(), flag)
        if not ok:
            return None
        bits = bmp.GetBitmapBits(True)
        image = Image.frombuffer(
            "RGB", (width, height), bits, "raw", "BGRX", 0, 1
        ).copy()
        return image
    except Exception:  # noqa: BLE001 - caller falls back or reports failure
        return None
    finally:
        try:
            if bmp is not None:
                win32gui.DeleteObject(bmp.GetHandle())
        except Exception:  # noqa: BLE001
            pass
        try:
            if mem_dc is not None:
                mem_dc.DeleteDC()
        except Exception:  # noqa: BLE001
            pass
        try:
            if src_dc is not None:
                src_dc.DeleteDC()
        except Exception:  # noqa: BLE001
            pass
        try:
            win32gui.ReleaseDC(hwnd, hwnd_dc)
        except Exception:  # noqa: BLE001
            pass


class NotepadSession:
    """The single dedicated blank Notepad window and its edit control."""

    def __init__(
        self,
        main_hwnd: int,
        edit_hwnd: int,
        edit_class: str,
        title_ok: bool,
    ) -> None:
        self.main_hwnd = int(main_hwnd)
        self.edit_hwnd = int(edit_hwnd)
        self.edit_class = edit_class
        self.title_ok = title_ok
        rect = win32gui.GetWindowRect(self.edit_hwnd)
        self.edit_rect = rect
        self.edit_size = (int(rect[2] - rect[0]), int(rect[3] - rect[1]))
        self.lock = threading.Lock()
        self.capture_method = ""
        self.scratch_path: str | None = None

    def read_text_raw(self) -> str:
        return read_control_text(self.edit_hwnd)

    def read_text_normalized(self) -> str:
        return _normalize_newlines(self.read_text_raw())

    def send_text_chars(self, text: str) -> None:
        for ch in text:
            send_char(self.edit_hwnd, ch)

    def send_enter_key(self) -> None:
        send_enter_key(self.edit_hwnd)

    def capture_edit_image(self) -> tuple[Any, str]:
        """Capture only the Notepad edit area via PrintWindow; never the screen."""
        from PIL import Image  # noqa: PLC0415

        if not win32gui.IsWindow(self.main_hwnd) or not win32gui.IsWindow(self.edit_hwnd):
            raise RuntimeError("Notepad window is no longer available")
        edit_rect = win32gui.GetWindowRect(self.edit_hwnd)
        main_rect = win32gui.GetWindowRect(self.main_hwnd)
        edit_size = (int(edit_rect[2] - edit_rect[0]), int(edit_rect[3] - edit_rect[1]))
        main_w = int(main_rect[2] - main_rect[0])
        main_h = int(main_rect[3] - main_rect[1])
        if edit_size != self.edit_size:
            raise RuntimeError(
                f"edit area size changed: {self.edit_size} -> {edit_size}"
            )

        # Primary: PrintWindow the full new Notepad window, then crop strictly to
        # the edit control rectangle before creating the outbound frame.
        for flag in (PW_RENDERFULLCONTENT, 0):
            full = _printwindow_to_image(self.main_hwnd, main_w, main_h, flag)
            if full is None:
                continue
            box = (
                int(edit_rect[0] - main_rect[0]),
                int(edit_rect[1] - main_rect[1]),
                int(edit_rect[2] - main_rect[0]),
                int(edit_rect[3] - main_rect[1]),
            )
            if box[0] < 0 or box[1] < 0 or box[2] > main_w or box[3] > main_h:
                continue
            cropped = full.crop(box)
            if cropped.size == edit_size and not _is_all_black(cropped):
                self.capture_method = f"PrintWindow(main)+crop_edit(flag={flag})"
                return cropped, self.capture_method

        # Fallback: PrintWindow directly on the edit control.
        for flag in (PW_RENDERFULLCONTENT, 0):
            direct = _printwindow_to_image(
                self.edit_hwnd, edit_size[0], edit_size[1], flag
            )
            if direct is not None and direct.size == edit_size and not _is_all_black(direct):
                self.capture_method = f"PrintWindow(edit,flag={flag})"
                return direct, self.capture_method
        raise RuntimeError("PrintWindow failed for Notepad edit area")


def _capture_nonwhite_ratio(image: Any) -> float:
    gray = image.convert("L")
    histogram = gray.histogram()
    total = max(1, image.size[0] * image.size[1])
    nonwhite = sum(histogram[:240])
    return round(nonwhite / total, 6)


class EditRegionFrameSource(FrameSource):  # type: ignore[misc]
    """In-memory frame source limited to the new Notepad's edit area."""

    def __init__(self, session: NotepadSession) -> None:
        self.session = session
        self.capture_count = 0
        self.failed_captures = 0
        self.last_error: str | None = None
        self.unique_digests: set[str] = set()
        self.initial_nonwhite_ratio: float | None = None
        self.last_nonwhite_ratio: float | None = None
        self.last_frame_size: tuple[int, int] | None = None

    async def capture(self) -> Frame | None:
        try:
            frame, image = await asyncio.to_thread(self._capture_sync)
        except Exception as exc:  # noqa: BLE001 - TaskManager records frame_error
            self.failed_captures += 1
            self.last_error = f"{type(exc).__name__}: {exc}"[:200]
            raise
        self.capture_count += 1
        self.unique_digests.add(frame.digest)
        self.last_frame_size = (frame.width, frame.height)
        ratio = await asyncio.to_thread(_capture_nonwhite_ratio, image)
        if self.initial_nonwhite_ratio is None:
            self.initial_nonwhite_ratio = ratio
        self.last_nonwhite_ratio = ratio
        return frame

    def _capture_sync(self) -> tuple[Frame, Any]:
        with self.session.lock:
            image, _method = self.session.capture_edit_image()
            frame = frame_from_image(image)
            return frame, image

    async def close(self) -> None:
        return None


class NotepadGuardDesktop:
    """Restricted desktop: only the exact next step for the two lines + done."""

    def __init__(self, session: NotepadSession) -> None:
        self.session = session
        self.state = 0  # 0 expect LINE1 type, 1 expect enter, 2 expect LINE2 type, 3 expect done
        self.failed = False
        self.failure: str | None = None
        self.rejected: list[str] = []
        self.steps: list[dict[str, Any]] = []
        self.emergency = False
        self.emergency_reason = ""

    def screen_size(self) -> tuple[int, int] | None:
        return self.session.edit_size

    def allowed_decision(self, decision: Any) -> tuple[bool, str]:
        if self.failed:
            return False, "desktop is locked after a failed safety check"
        if isinstance(decision, TypeAction):
            if self.state == 0 and decision.text == LINE1:
                return True, ""
            if self.state == 2 and decision.text == LINE2:
                return True, ""
            return False, "unexpected type text/step"
        if isinstance(decision, PressAction):
            if self.state == 1 and decision.key == "enter":
                return True, ""
            return False, "unexpected press key/step"
        if isinstance(decision, DoneDecision):
            if self.state == 3:
                return True, ""
            return False, "done before both lines were entered"
        if isinstance(decision, (ClickAction, WaitAction)):
            return False, f"{action_name(decision)} is not allowed"
        return False, "unknown action"

    def _lock_failure(self, reason: str) -> None:
        self.failed = True
        self.failure = reason

    def _verify_expected_text(self, expected: str, context: str) -> str:
        actual = self.session.read_text_normalized()
        if actual != expected:
            self._lock_failure(f"{context}: edit text mismatch")
            raise RuntimeError(f"{context}: edit text mismatch")
        return actual

    def _type_sync(self, text: str, expected_before: str, expected_after: str) -> None:
        with self.session.lock:
            self._verify_expected_text(expected_before, "before type")
            self.session.send_text_chars(text)
            self._verify_expected_text(expected_after, "after type")

    def _enter_sync(self) -> None:
        with self.session.lock:
            self._verify_expected_text(LINE1, "before enter")
            self.session.send_enter_key()
            actual = self.session.read_text_normalized()
            if actual != f"{LINE1}\n":
                self._lock_failure("after enter: edit text mismatch")
                raise RuntimeError("after enter: edit text mismatch")

    async def type_text(self, text: str) -> dict:
        if self.failed:
            return _outcome(False, "desktop locked after safety check failure")
        if self.state == 0 and text == LINE1:
            expected_before, expected_after, next_state = "", LINE1, 1
        elif self.state == 2 and text == LINE2:
            expected_before, expected_after, next_state = (
                f"{LINE1}\n",
                EXPECTED_TEXT,
                3,
            )
        else:
            self.rejected.append("type")
            return _outcome(False, "blocked: type action is not the allowed next step")
        try:
            await asyncio.to_thread(
                self._type_sync, text, expected_before, expected_after
            )
        except Exception as exc:  # noqa: BLE001
            return _outcome(False, str(exc))
        self.state = next_state
        self.steps.append({"action": "type", "chars": len(text), "ok": True})
        return _outcome(True)

    async def press(self, key: str) -> dict:
        if self.failed:
            return _outcome(False, "desktop locked after safety check failure")
        if self.state != 1 or key != "enter":
            self.rejected.append(f"press({key})")
            return _outcome(False, "blocked: press action is not the allowed next step")
        try:
            await asyncio.to_thread(self._enter_sync)
        except Exception as exc:  # noqa: BLE001
            return _outcome(False, str(exc))
        self.state = 2
        self.steps.append({"action": "press", "key": "enter", "ok": True})
        return _outcome(True)

    async def click(self, action: ClickAction) -> dict:
        self.rejected.append("click")
        return _outcome(False, "blocked: click is not allowed in restricted smoke test")

    async def wait_for(self, condition: Any, timeout_s: float) -> dict:
        self.rejected.append("wait")
        return _outcome(False, "blocked: wait is not allowed in restricted smoke test")

    def emergency_stop_triggered(self) -> bool:
        return self.emergency

    def emergency_stop_reason(self) -> str:
        return self.emergency_reason

    def trigger_emergency_stop(self, reason: str) -> None:
        self.emergency = True
        self.emergency_reason = reason


class GuardedVisionClient:
    """Delegates real model calls but rejects any non-next-step decision."""

    def __init__(
        self, inner: OpenAICompatibleVisionClient, desktop: NotepadGuardDesktop
    ) -> None:
        self.inner = inner
        self.desktop = desktop
        self.calls = 0
        self.rejected: list[str] = []
        self.frame_sizes: list[tuple[int, int]] = []

    def is_configured(self) -> bool:
        checker = getattr(self.inner, "is_configured", None)
        return bool(checker()) if callable(checker) else True

    async def decide(
        self,
        *,
        goal: str,
        frame: Frame,
        screen_size: tuple[int, int],
        timeout_s: float,
    ) -> str | dict:
        self.calls += 1
        self.frame_sizes.append((frame.width, frame.height))
        raw = await self.inner.decide(
            goal=goal, frame=frame, screen_size=screen_size, timeout_s=timeout_s
        )
        try:
            decision = parse_vision_decision(raw)
        except VisionProtocolError:
            raise
        allowed, reason = self.desktop.allowed_decision(decision)
        if not allowed:
            self.rejected.append(reason)
            raise VisionProtocolError(
                f"action rejected by notepad smoke-test whitelist: {reason}"
            )
        return raw


def _wait_for_notepad_window(
    before_hwnds: set[int], timeout_s: float = 15.0
) -> tuple[int, dict[str, Any], dict[int, dict[str, Any]]]:
    deadline = time.monotonic() + timeout_s
    last_windows: dict[int, dict[str, Any]] = {}
    while time.monotonic() < deadline:
        windows = _enum_top_windows()
        last_windows = windows
        new_notepads = [
            hwnd
            for hwnd, info in windows.items()
            if hwnd not in before_hwnds
            and info["visible"]
            and info["class"].lower() == "notepad"
        ]
        if len(new_notepads) > 1:
            raise RuntimeError("multiple new Notepad windows detected")
        if len(new_notepads) == 1:
            hwnd = new_notepads[0]
            return hwnd, windows[hwnd], windows
        time.sleep(0.1)
    raise RuntimeError("new Notepad window did not appear")


def _wait_for_edit_control(
    main_hwnd: int, timeout_s: float = 5.0
) -> tuple[int, str, tuple[int, int, int, int]]:
    deadline = time.monotonic() + timeout_s
    last: list[tuple[int, str, tuple[int, int, int, int]]] = []
    while time.monotonic() < deadline:
        candidates = _find_edit_controls(main_hwnd)
        last = candidates
        if candidates:
            break
        time.sleep(0.1)
    if not last:
        raise RuntimeError("no RichEditD2DPT/Edit control found in new Notepad")
    if len(last) > 1:
        raise RuntimeError(f"multiple Editable controls detected ({len(last)})")
    return last[0]


def _launch_blank_notepad() -> tuple[NotepadSession, dict[str, Any]]:
    info: dict[str, Any] = {}
    if _list_notepad_pids():
        raise RuntimeError("existing notepad.exe process detected before launch")
    before_windows = _enum_top_windows()
    before_hwnds = set(before_windows)
    existing_notepad_windows = [
        hwnd
        for hwnd, winfo in before_windows.items()
        if winfo["visible"] and winfo["class"].lower() == "notepad"
    ]
    if existing_notepad_windows:
        raise RuntimeError("existing visible Notepad window detected before launch")
    info["windows_before_count"] = len(before_windows)
    info["notepad_pids_before"] = 0

    exe = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "notepad.exe")
    if not os.path.isfile(exe):
        raise RuntimeError("notepad.exe not found in System32")
    # Windows 11 Notepad restores the previous session when launched without a
    # file argument. Launch with a brand-new, uniquely named empty scratch file
    # we create ourselves so no existing user file can be restored or edited.
    scratch_dir = tempfile.mkdtemp(prefix="tkydive-notepad-smoke-")
    scratch_path = Path(scratch_dir) / "tkydive_smoke_new_blank.txt"
    try:
        with open(scratch_path, "x", encoding="utf-8"):
            pass
    except FileExistsError:
        raise RuntimeError("scratch file unexpectedly exists; aborting") from None
    if os.path.getsize(scratch_path) != 0:
        raise RuntimeError("scratch file is not empty; aborting")
    info["launch_mode"] = "dedicated_new_temp_file"
    info["scratch_file_created_empty"] = True
    started = time.monotonic()
    process = subprocess.Popen([exe, str(scratch_path)], close_fds=True)
    info["launched_pid"] = int(process.pid)
    info["launch_elapsed_s"] = None  # filled below

    main_hwnd, main_info, windows_after = _wait_for_notepad_window(before_hwnds)
    info["launch_elapsed_s"] = _ms_since(started)
    all_visible_notepads = [
        hwnd
        for hwnd, winfo in windows_after.items()
        if winfo["visible"] and winfo["class"].lower() == "notepad"
    ]
    if all_visible_notepads != [main_hwnd]:
        raise RuntimeError("unexpected set of visible Notepad windows after launch")
    info["windows_after_count"] = len(windows_after)
    info["notepad_windows_after"] = len(all_visible_notepads)
    info["main_window_class"] = main_info["class"]
    info["main_window_pid"] = int(main_info["pid"])
    info["notepad_pids_after"] = len(_list_notepad_pids())

    title_ok = False
    title_deadline = time.monotonic() + 5.0
    while time.monotonic() < title_deadline:
        title = win32gui.GetWindowText(main_hwnd).strip()
        if scratch_path.name in title and (
            "notepad" in title.lower() or "记事本" in title
        ):
            title_ok = True
            break
        time.sleep(0.1)
    if not title_ok:
        raise RuntimeError(
            "Notepad title does not match the new scratch file; possible restored/existing file, aborting"
        )
    info["title_matches_scratch_file"] = True

    edit_hwnd, edit_class, _rect = _wait_for_edit_control(main_hwnd)
    initial_text = read_control_text(edit_hwnd)
    if initial_text != "":
        raise RuntimeError(
            f"Notepad edit area is not empty before input (chars={len(initial_text)}); aborting"
        )
    info["edit_class"] = edit_class
    info["edit_empty_before"] = True

    session = NotepadSession(main_hwnd, edit_hwnd, edit_class, title_ok)
    session.scratch_path = str(scratch_path)
    info["edit_size"] = list(session.edit_size)
    return session, info


# ---------------------------------------------------------------------------
# Main flow
# ---------------------------------------------------------------------------
def _read_model_env() -> tuple[str, str, str] | None:
    missing = [name for name in (ENV_URL, ENV_MODEL, ENV_KEY) if not os.environ.get(name)]
    if missing:
        print(
            json.dumps(
                {
                    "ok": False,
                    "error": {
                        "type": "MissingEnv",
                        "message": "missing required environment variable(s): "
                        + ", ".join(missing),
                    },
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return None
    return (
        os.environ[ENV_URL].strip(),
        os.environ[ENV_MODEL].strip(),
        os.environ[ENV_KEY],
    )


def _close_ucm_logging() -> None:
    root = logging.getLogger("universal_computer")
    for handler in list(root.handlers):
        try:
            handler.close()
        except Exception:  # noqa: BLE001
            pass
        root.removeHandler(handler)
    try:
        root._ucm_configured = False  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001
        pass


async def _run(args: argparse.Namespace) -> int:
    total_start = time.monotonic()
    report: dict[str, Any] = {
        "ok": False,
        "env": {
            "TKYDIVE_TEST_URL": bool(os.environ.get(ENV_URL)),
            "TKYDIVE_TEST_MODEL": bool(os.environ.get(ENV_MODEL)),
            "TKYDIVE_VLM_API_KEY": bool(os.environ.get(ENV_KEY)),
        },
    }
    env_values = _read_model_env()
    if env_values is None:
        return 2
    url, model, _api_key = env_values
    if not url.lower().startswith(("http://", "https://")):
        report["error"] = {"type": "ConfigError", "message": "invalid endpoint scheme"}
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 2
    if not model:
        report["error"] = {"type": "ConfigError", "message": "empty model name"}
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 2

    vision_cfg = TkydiveVisionConfig(
        enabled=True,
        base_url=url,
        model=model,
        api_key_env=ENV_KEY,
        request_timeout_s=120.0,
        poll_interval_s=0.2,
    )

    image_path = (PROJECT_ROOT / args.image).resolve()
    if not image_path.is_file():
        report["error"] = {
            "type": "MissingImage",
            "message": f"image not found: {args.image}",
        }
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 2

    # 1) Real vision JSON connectivity test BEFORE touching Notepad.
    connectivity, active_vision = await _connectivity_check(
        vision_cfg, image_path, args.adjusted_max_tokens
    )
    report["connectivity"] = connectivity
    if active_vision is None:
        report["error"] = {
            "type": "VisionConnectivityFailed",
            "message": "fallback_pipeline.png type=UIA connectivity check failed",
        }
        report["timings_s"] = {"total": _ms_since(total_start)}
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 1

    # 2) Launch exactly one blank Notepad only after connectivity passes.
    try:
        session, notepad_info = _launch_blank_notepad()
    except Exception as exc:  # noqa: BLE001
        report["error"] = {"type": "NotepadSafetyError", "message": str(exc)[:300]}
        report["timings_s"] = {"total": _ms_since(total_start)}
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 1
    report["notepad"] = notepad_info

    # The stock client's fixed max_tokens=200 can truncate reasoning at any
    # step (observed intermittently), so use the test-only max_tokens override
    # for the multi-step task as well; connectivity above still exercised the
    # stock OpenAICompatibleVisionClient unmodified.
    task_vision = (
        active_vision
        if isinstance(active_vision, SmokeVisionClient)
        else SmokeVisionClient(vision_cfg, max_tokens=args.adjusted_max_tokens)
    )
    report["task_vision_client"] = {
        "class": type(task_vision).__name__,
        "inherits_openai_compatible": isinstance(
            task_vision, OpenAICompatibleVisionClient
        ),
        "max_tokens": getattr(task_vision, "max_tokens", 200),
    }

    frame_source = EditRegionFrameSource(session)
    desktop = NotepadGuardDesktop(session)
    guarded_vision = GuardedVisionClient(task_vision, desktop)

    home_dir = tempfile.mkdtemp(prefix="tkydive-vision-smoke-")
    manager: TaskManager | None = None
    try:
        cfg = AppConfig()
        cfg.persistence.home = home_dir
        cfg.persistence.save_screenshots = False
        cfg.persistence.save_observations = False
        cfg.logging.console = False
        cfg.logging.level = "WARNING"
        cfg.tkydive.execute = True
        cfg.tkydive.fake_desktop = False
        cfg.tkydive.max_steps = 6
        cfg.tkydive.max_duration_s = 240.0
        cfg.tkydive.wait_max_s = 10.0
        cfg.tkydive.vision = vision_cfg

        manager = build_task_manager(
            cfg,
            desktop=desktop,
            frame_source=frame_source,
            vision_client=guarded_vision,
        )
        app = create_tkydive_app(manager=manager, config=cfg)
        report["wiring"] = {
            "manager_is_task_manager": isinstance(manager, TaskManager),
            "desktop_is_restricted": isinstance(manager.desktop, NotepadGuardDesktop),
            "frame_source_is_edit_region": isinstance(
                manager.frame_source, EditRegionFrameSource
            ),
            "vision_uses_openai_compatible_client": isinstance(
                task_vision, OpenAICompatibleVisionClient
            ),
            "dry_run": bool(getattr(manager, "tk").execute is False),
        }

        task_started_wall = time.monotonic()
        started = extract_result(
            await app.call_tool("tkydive.start", {"goal": NOTEPAD_GOAL})
        )
        if not started.get("ok"):
            report["task"] = {"start": started}
            report["error"] = {
                "type": "TaskStartFailed",
                "message": str(started.get("error", {}))[:200],
            }
        else:
            task_id = started["task_id"]
            final = started
            deadline = time.monotonic() + 240.0
            timed_out = False
            while time.monotonic() < deadline:
                status = extract_result(
                    await app.call_tool("tkydive.status", {"task_id": task_id})
                )
                if status.get("ok"):
                    final = status
                if status.get("state") in TERMINAL_STATES:
                    break
                await asyncio.sleep(0.1)
            else:
                timed_out = True
            if timed_out and final.get("state") not in TERMINAL_STATES:
                try:
                    stopped = extract_result(
                        await app.call_tool("tkydive.stop", {"task_id": task_id})
                    )
                    if stopped.get("ok"):
                        final = stopped
                except Exception:  # noqa: BLE001
                    pass
            task_elapsed = _ms_since(task_started_wall)
            report["task"] = {
                "ok": bool(started.get("ok")),
                "started": {
                    "task_id": task_id,
                    "kind": started.get("kind"),
                    "dry_run": started.get("dry_run"),
                },
                "state": final.get("state"),
                "stop_reason": final.get("stop_reason"),
                "error": final.get("error"),
                "step_count": final.get("step_count"),
                "inferences": final.get("inferences"),
                "stale_discarded": final.get("stale_discarded"),
                "elapsed_s": final.get("elapsed_s"),
                "wall_elapsed_s": task_elapsed,
                "history": final.get("history"),
                "timed_out": timed_out,
            }
            report["vision_requests"] = {
                "calls": guarded_vision.calls,
                "rejected": list(guarded_vision.rejected),
                "frame_sizes": sorted(set(guarded_vision.frame_sizes)),
            }
            report["desktop_guard"] = {
                "final_state": desktop.state,
                "failed": desktop.failed,
                "failure": desktop.failure,
                "rejected": list(desktop.rejected),
                "steps": desktop.steps,
            }
            report["capture"] = {
                "method": session.capture_method,
                "capture_count": frame_source.capture_count,
                "failed_captures": frame_source.failed_captures,
                "last_error": frame_source.last_error,
                "unique_digests": len(frame_source.unique_digests),
                "frame_size": list(frame_source.last_frame_size)
                if frame_source.last_frame_size
                else None,
                "initial_nonwhite_ratio": frame_source.initial_nonwhite_ratio,
                "last_nonwhite_ratio": frame_source.last_nonwhite_ratio,
            }

        # 3) Independent assertion from the real window control text.
        try:
            window_alive = bool(win32gui.IsWindow(session.main_hwnd))
            window_visible = bool(win32gui.IsWindowVisible(session.main_hwnd))
            edit_alive = bool(win32gui.IsWindow(session.edit_hwnd))
            actual_raw = session.read_text_raw() if edit_alive else ""
            actual_norm = _normalize_newlines(actual_raw)
            text_matches = actual_norm == EXPECTED_TEXT
            disk_size = (
                os.path.getsize(session.scratch_path)
                if session.scratch_path and os.path.isfile(session.scratch_path)
                else None
            )
            report["final_assertion"] = {
                "expected": EXPECTED_TEXT,
                "actual": actual_norm,
                "text_matches": text_matches,
                "window_alive": window_alive,
                "window_visible": window_visible,
                "edit_alive": edit_alive,
                "scratch_file_size_bytes": disk_size,
                "not_saved_to_disk": disk_size == 0,
                "saved_or_closed_by_test": False,
            }
        except Exception as exc:  # noqa: BLE001
            report["final_assertion"] = {
                "text_matches": False,
                "error": f"{type(exc).__name__}: {exc}"[:200],
            }

        capture_ok = (
            report.get("capture", {}).get("failed_captures", 1) == 0
            and report.get("capture", {}).get("unique_digests", 0) >= 3
            and report.get("capture", {}).get("frame_size")
            == list(session.edit_size)
            and report.get("capture", {}).get("last_nonwhite_ratio") is not None
            and report.get("capture", {}).get("initial_nonwhite_ratio") is not None
            and report["capture"]["last_nonwhite_ratio"]
            > report["capture"]["initial_nonwhite_ratio"]
        )
        report["image_capture_real"] = bool(capture_ok)
        history_ok = [
            (entry.get("action"), entry.get("summary"), entry.get("ok"))
            for entry in report.get("task", {}).get("history", [])
        ] == [
            ("type", f"type(chars={len(LINE1)})", True),
            ("press", "press(enter)", True),
            ("type", f"type(chars={len(LINE2)})", True),
        ]
        report["action_sequence_ok"] = bool(history_ok)
        report["checks"] = {
            "connectivity_ok": bool(connectivity.get("adjusted_client", connectivity.get("official", {})).get("ok")),
            "task_completed": report.get("task", {}).get("state") == "completed"
            and report.get("task", {}).get("stop_reason") == "done",
            "action_sequence_ok": report["action_sequence_ok"],
            "final_text_matches": bool(
                report.get("final_assertion", {}).get("text_matches")
            ),
            "image_capture_real": report["image_capture_real"],
            "notepad_left_open_visible": bool(
                report.get("final_assertion", {}).get("window_alive")
                and report.get("final_assertion", {}).get("window_visible")
            ),
            "not_saved_to_disk": bool(
                report.get("final_assertion", {}).get("not_saved_to_disk")
            ),
            "no_rejected_actions": not desktop.rejected
            and not guarded_vision.rejected,
        }
        report["ok"] = all(report["checks"].values())
    finally:
        if manager is not None:
            try:
                await manager.shutdown()
            except Exception:  # noqa: BLE001
                pass
        _close_ucm_logging()
        try:
            import shutil  # noqa: PLC0415

            shutil.rmtree(home_dir, ignore_errors=True)
        except Exception:  # noqa: BLE001
            pass

    report["timings_s"] = {"total": _ms_since(total_start)}
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report.get("ok") else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Restricted real-Notepad vision smoke test for tkydive"
    )
    parser.add_argument(
        "--image",
        default="images/fallback_pipeline.png",
        help="connectivity test image relative to project root",
    )
    parser.add_argument(
        "--adjusted-max-tokens",
        type=int,
        default=DEFAULT_ADJUSTED_MAX_TOKENS,
        help="test-only max_tokens override when the stock client returns empty",
    )
    args = parser.parse_args(argv)
    # Never allow HTTP client loggers to emit endpoint URLs or request info.
    for logger_name in ("httpx", "httpcore", "httpcore.connection", "httpcore.http11"):
        logger = logging.getLogger(logger_name)
        logger.disabled = True
        logger.propagate = False
        logger.handlers = [logging.NullHandler()]
    _set_dpi_awareness()
    return asyncio.run(_run(args))


if __name__ == "__main__":
    sys.exit(main())
