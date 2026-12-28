"""FastMCP stdio server entrypoint for creator-mcp."""

from __future__ import annotations

import importlib
import logging

from mcp.server.fastmcp import FastMCP

from creator_mcp.browser import BrowserManager
from creator_mcp.config import AppConfig, configure_logging, load_config
from creator_mcp.storage import CreatorStorage
from creator_mcp.tools.analytics_tools import register_analytics_tools
from creator_mcp.tools.publish_tools import register_publish_tools

logger = logging.getLogger("creator_mcp.server")


def _register_optional_tool_module(
    module_name: str,
    registrar_name: str,
    mcp: FastMCP,
    config: AppConfig,
    storage: CreatorStorage,
) -> bool:
    """Safely register extension tool modules owned by sibling developers."""
    try:
        module = importlib.import_module(module_name)
    except ModuleNotFoundError as exc:
        if exc.name == module_name:
            logger.warning("Optional tool module %s not yet installed; skipping.", module_name)
            return False
        raise

    registrar = getattr(module, registrar_name, None)
    if registrar is None:
        logger.warning("Module %s does not expose %s; skipping.", module_name, registrar_name)
        return False

    registrar(mcp, config, storage)
    return True


def create_server(
    config: AppConfig | None = None,
    storage: CreatorStorage | None = None,
    browser: BrowserManager | None = None,
) -> FastMCP:
    """Construct and wire the complete creator-mcp FastMCP instance."""
    configure_logging()
    app_config = config or load_config()
    app_config.apply_env_defaults()
    app_config.ensure_directories()

    app_storage = storage or CreatorStorage(app_config.db_path)
    app_storage.seed_default_accounts(app_config.accounts)

    app_browser = browser or BrowserManager(config=app_config, storage=app_storage)

    mcp = FastMCP("creator-mcp")
    register_publish_tools(mcp, app_config, app_storage, app_browser)
    register_analytics_tools(mcp, app_config, app_storage, app_browser)
    _register_optional_tool_module(
        "creator_mcp.tools.studio_ops",
        "register_studio_ops_tools",
        mcp,
        app_config,
        app_storage,
    )
    _register_optional_tool_module(
        "creator_mcp.tools.intel_tools",
        "register_intel_tools",
        mcp,
        app_config,
        app_storage,
    )
    return mcp


def main() -> None:
    """Run creator-mcp over stdio MCP transport (strictly no stdout prints)."""
    server = create_server()
    server.run(transport="stdio")


if __name__ == "__main__":
    main()
