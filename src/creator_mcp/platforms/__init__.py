"""Lazy, safe platform adapter factory (4 video platforms: bilibili, douyin, xiaohongshu, wechat_channels)."""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING

from creator_mcp.models import ALL_PLATFORMS, PlatformName
from creator_mcp.platforms.base import BasePlatformAdapter

if TYPE_CHECKING:
    from creator_mcp.browser import BrowserManager
    from creator_mcp.config import AppConfig

SUPPORTED_PLATFORMS: tuple[PlatformName, ...] = ALL_PLATFORMS

_ADAPTER_SPECS: dict[PlatformName, tuple[str, str]] = {
    "bilibili": ("creator_mcp.platforms.bilibili", "BilibiliAdapter"),
    "douyin": ("creator_mcp.platforms.douyin", "DouyinAdapter"),
    "xiaohongshu": ("creator_mcp.platforms.xiaohongshu", "XiaohongshuAdapter"),
    "wechat_channels": ("creator_mcp.platforms.wechat_channels", "WeChatChannelsAdapter"),
}


def get_adapter_class(platform: PlatformName) -> type[BasePlatformAdapter]:
    """Lazily import and return the adapter class for a supported platform."""
    if platform not in _ADAPTER_SPECS:
        raise ValueError(
            f"Unsupported platform '{platform}'. Supported platforms: {', '.join(SUPPORTED_PLATFORMS)}"
        )
    module_name, class_name = _ADAPTER_SPECS[platform]
    module = importlib.import_module(module_name)
    adapter_cls = getattr(module, class_name)
    if not issubclass(adapter_cls, BasePlatformAdapter):
        raise TypeError(f"{module_name}.{class_name} must subclass BasePlatformAdapter")
    return adapter_cls


def get_adapter(
    platform: PlatformName,
    browser_manager: BrowserManager,
    config: AppConfig,
) -> BasePlatformAdapter:
    """Instantiate a platform adapter cleanly via lazy import."""
    adapter_cls = get_adapter_class(platform)
    return adapter_cls(browser_manager=browser_manager, config=config)


def list_available_adapters() -> dict[PlatformName, bool]:
    """Report which platform adapter modules are currently importable."""
    status: dict[PlatformName, bool] = {}
    for platform in SUPPORTED_PLATFORMS:
        try:
            get_adapter_class(platform)
            status[platform] = True
        except Exception:
            status[platform] = False
    return status


__all__ = [
    "BasePlatformAdapter",
    "SUPPORTED_PLATFORMS",
    "get_adapter",
    "get_adapter_class",
    "list_available_adapters",
]
