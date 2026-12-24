"""tkydive MCP server entrypoint (stdio).

Reuses UCC's configuration, engine, security policy, emergency stop and
verification, while exposing only the task-queue MCP interface. The original
``ucc`` / ``universal-computer-control`` entrypoints remain unchanged.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from contextlib import asynccontextmanager
from typing import Any

from tkydive.browser import (
    BrowserController,
    browser_tool_enabled,
    playwright_available,
)
from tkydive.desktop import (
    Desktop,
    DryRunDesktop,
    EngineDesktop,
    EngineFrameSource,
    EscListener,
    FakeDesktop,
    FakeFrameSource,
    FrameSource,
    NullEscListener,
    WindowsEscListener,
    detect_screen_size,
    make_frame,
)
from tkydive.manager import TaskManager
from tkydive.mcp_tools import (
    install_argument_guard,
    register_browser_tool,
    register_task_tools,
)
from tkydive.vision import OpenAICompatibleVisionClient, VisionClient
from universal_computer.config import AppConfig, load_config
from universal_computer.core.bootstrap import build_default_engine
from universal_computer.logging import get_logger, setup_logging
from universal_computer.mcp.compat import FastMCP
from universal_computer.persistence.state import PersistenceManager

logger = get_logger("tkydive.server")

__version__ = "0.1.0"


def build_task_manager(
    config: AppConfig,
    *,
    desktop: Desktop | None = None,
    frame_source: FrameSource | None = None,
    vision_client: VisionClient | None = None,
    esc_listener: EscListener | None = None,
) -> TaskManager:
    """Assemble a TaskManager from UCC configuration.

    The default path is an explicit dry-run desktop: no input, no screen
    capture and no network. Real execution requires ``tkydive.execute=true``.
    ``tkydive.fake_desktop=true`` provides an offline rehearsal desktop that
    never touches the OS.
    """
    tk = config.tkydive
    engine: Any | None = None
    owns_engine = False
    resolved_vision = vision_client
    resolved_listener = esc_listener or NullEscListener()
    manager_config = config

    if desktop is not None:
        resolved_desktop = desktop
        resolved_frames = frame_source
    elif tk.fake_desktop:
        resolved_desktop = FakeDesktop(tk.screen_width, tk.screen_height)
        resolved_frames = frame_source or FakeFrameSource(
            make_frame("initial", tk.screen_width, tk.screen_height)
        )
    elif tk.execute:
        # Use an independent copy so tkydive never persists screenshots or
        # observations and never falls back to UCC's own VLM configuration.
        # The original UCC defaults and config object remain untouched.
        engine_config = config.model_copy(deep=True)
        engine_config.persistence.save_screenshots = False
        engine_config.persistence.save_observations = False
        engine_config.vision.vlm.enabled = False
        manager_config = engine_config
        engine = build_default_engine(engine_config)
        owns_engine = True
        resolved_desktop = EngineDesktop(engine)
        resolved_frames = frame_source or EngineFrameSource(engine)
        if esc_listener is None and sys.platform == "win32":
            resolved_listener = WindowsEscListener()
    else:
        width, height = detect_screen_size(tk.screen_width, tk.screen_height)
        resolved_desktop = DryRunDesktop(width, height)
        resolved_frames = frame_source

    if resolved_vision is None and tk.vision.enabled:
        resolved_vision = OpenAICompatibleVisionClient(tk.vision)
    return TaskManager(
        manager_config,
        desktop=resolved_desktop,
        frame_source=resolved_frames,
        vision_client=resolved_vision,
        esc_listener=resolved_listener,
        engine=engine,
        owns_engine=owns_engine,
    )


def create_tkydive_app(
    manager: TaskManager | None = None,
    config_path: str | None = None,
    config: AppConfig | None = None,
) -> Any:
    """Create the FastMCP application exposing only tkydive task tools."""
    cfg = config if config is not None else load_config(config_path)
    if manager is None:
        manager = build_task_manager(cfg)
    persistence = PersistenceManager(cfg.persistence)
    setup_logging(cfg.logging, persistence.home)
    browser_controller: BrowserController | None = None
    browser_enabled = browser_tool_enabled(cfg)
    if browser_enabled:
        browser_controller = BrowserController(cfg.tkydive.browser, manager)
    elif (
        cfg.tkydive.execute
        and not cfg.tkydive.fake_desktop
        and cfg.tkydive.browser.enabled
        and not playwright_available()
    ):
        logger.warning("tkydive.browser is disabled: playwright is not installed")

    @asynccontextmanager
    async def lifespan(_app: Any):
        try:
            yield
        finally:
            if browser_controller is not None:
                try:
                    await browser_controller.shutdown()
                except Exception:  # noqa: BLE001 - cleanup must not mask exit
                    pass

    app = FastMCP(
        name="tkydive",
        instructions=(
            "tkydive is a queued desktop task service. Use tkydive.start with a "
            "bounded actions list or a vision goal, then poll tkydive.status with "
            "the returned task ID. Use pause/resume/update/stop strictly by task ID. "
            "When registered, tkydive.browser controls an isolated dedicated Edge "
            "instance for DOM-based web navigation. Dry-run is the default; real "
            "input needs local opt-in."
        ),
        lifespan=lifespan,
    )
    register_task_tools(app, manager)
    if browser_controller is not None:
        register_browser_tool(app, browser_controller)
    install_argument_guard(
        app,
        browser_enabled=browser_controller is not None,
        browser_allow_interaction=bool(cfg.tkydive.browser.allow_interaction),
    )

    original_run = app.run

    async def _cleanup() -> None:
        if browser_controller is not None:
            try:
                await browser_controller.shutdown()
            except Exception:  # noqa: BLE001 - cleanup must not mask exit
                pass
        try:
            await manager.shutdown()
        except Exception:  # noqa: BLE001 - cleanup must not mask exit
            pass

    def run_with_cleanup(*args: Any, **kwargs: Any) -> None:
        try:
            original_run(*args, **kwargs)
        finally:
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                try:
                    asyncio.run(_cleanup())
                except Exception:  # noqa: BLE001 - cleanup must not mask exit
                    pass
            else:  # pragma: no cover - unexpected loop reuse
                asyncio.ensure_future(_cleanup())

    app.run = run_with_cleanup  # type: ignore[method-assign]
    app.tkydive_browser = browser_controller  # type: ignore[attr-defined]
    return app


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="tkydive",
        description="tkydive task-queue MCP server (stdio transport)",
    )
    parser.add_argument("--config", help="path to UCC/tkydive config.yaml", default=None)
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    args = parser.parse_args(argv)

    app = create_tkydive_app(config_path=args.config)
    logger.info("Starting tkydive MCP server (stdio)")
    try:
        app.run(transport="stdio")
    except KeyboardInterrupt:  # pragma: no cover - interactive shutdown
        logger.info("Shutting down (keyboard interrupt)")
    except Exception as exc:  # noqa: BLE001
        logger.error("Server crashed: %s", type(exc).__name__)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
