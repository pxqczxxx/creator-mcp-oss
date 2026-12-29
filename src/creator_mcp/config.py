"""Configuration management for creator-mcp (portable, env- and YAML-driven)."""

from __future__ import annotations

import logging
import os
import sys
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field

from creator_mcp.models import AccountProfile


def _default_project_root() -> Path:
    env_home = os.environ.get("CREATOR_MCP_PROJECT_ROOT") or os.environ.get("CREATOR_MCP_HOME")
    if env_home:
        return Path(env_home)
    return Path.cwd()


DEFAULT_PROJECT_ROOT = _default_project_root()
DEFAULT_STUDIO_ROOT = Path(os.environ.get("CREATOR_MCP_STUDIO_ROOT") or (DEFAULT_PROJECT_ROOT / "workspace"))


def _default_accounts(profiles_dir: Path | None = None) -> dict[str, AccountProfile]:
    base = profiles_dir or (DEFAULT_PROJECT_ROOT / "profiles")
    return {
        "main": AccountProfile(
            name="main",
            display_name="Main Channel",
            cdp_port=9322,
            profile_dir=str(base / "main"),
            browser_channel="msedge" if os.name == "nt" else "chromium",
            notes="Primary creator account (override via config.yaml)",
        ),
        "secondary": AccountProfile(
            name="secondary",
            display_name="Secondary Channel",
            cdp_port=9323,
            profile_dir=str(base / "secondary"),
            browser_channel="msedge" if os.name == "nt" else "chromium",
            notes="Optional secondary creator account (override via config.yaml)",
        ),
    }


class AppConfig(BaseModel):
    """Runtime configuration for creator-mcp."""

    project_root: Path = Field(default=DEFAULT_PROJECT_ROOT)
    data_dir: Path = Field(default=DEFAULT_PROJECT_ROOT / "data")
    db_path: Path = Field(default=DEFAULT_PROJECT_ROOT / "data" / "creator.db")
    screenshots_dir: Path = Field(default=DEFAULT_PROJECT_ROOT / "data" / "screenshots")
    ledger_backups_dir: Path = Field(default=DEFAULT_PROJECT_ROOT / "data" / "ledger_backups")
    profiles_dir: Path = Field(default=DEFAULT_PROJECT_ROOT / "profiles")
    playwright_browsers_path: Path | None = Field(default=None)

    studio_root: Path = Field(default=DEFAULT_STUDIO_ROOT)
    social_media_dir: Path = Field(default=DEFAULT_STUDIO_ROOT / "releases")
    analytics_report_path: Path = Field(default=DEFAULT_STUDIO_ROOT / "releases" / "01_analytics_report.md")
    catalog_index_path: Path = Field(default=DEFAULT_STUDIO_ROOT / "releases" / "00_catalog_index.md")
    studio_pipeline_dir: Path = Field(default=DEFAULT_STUDIO_ROOT / "studio")

    default_account: str = "main"
    browser_channel: str = "msedge" if os.name == "nt" else "chromium"
    default_timeout_ms: int = 30_000
    upload_timeout_ms: int = 600_000
    analytics_cooldown_minutes: int = 60
    analytics_daily_limit: int = 1
    xhs_min_publish_interval_hours: float = 12.0

    accounts: dict[str, AccountProfile] = Field(default_factory=_default_accounts)

    def ensure_directories(self) -> None:
        """Create required local runtime directories if missing."""
        for directory in (
            self.data_dir,
            self.screenshots_dir,
            self.ledger_backups_dir,
            self.profiles_dir,
        ):
            directory.mkdir(parents=True, exist_ok=True)
        for profile in self.accounts.values():
            Path(profile.profile_dir).mkdir(parents=True, exist_ok=True)

    def apply_env_defaults(self) -> None:
        """Propagate optional PLAYWRIGHT_BROWSERS_PATH when explicitly configured."""
        if self.playwright_browsers_path is not None:
            os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", str(self.playwright_browsers_path))

    def get_account(self, name: str | None = None) -> AccountProfile:
        """Return an existing AccountProfile or construct one dynamically."""
        account_name = (name or self.default_account).strip() or self.default_account
        if account_name in self.accounts:
            return self.accounts[account_name]
        used_ports = {acc.cdp_port for acc in self.accounts.values()}
        next_port = 9324
        while next_port in used_ports:
            next_port += 1
        return AccountProfile(
            name=account_name,
            display_name=account_name,
            cdp_port=next_port,
            profile_dir=str(self.profiles_dir / account_name),
            browser_channel=self.browser_channel,
            notes="Dynamically created account profile",
        )


def configure_logging(level: int = logging.INFO) -> None:
    """Configure logging strictly to stderr so MCP stdio JSON-RPC stays uncorrupted."""
    root = logging.getLogger("creator_mcp")
    if not root.handlers:
        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(
            logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
        )
        root.addHandler(handler)
    root.setLevel(level)
    root.propagate = False


def load_config(config_path: str | Path | None = None) -> AppConfig:
    """Load AppConfig from optional YAML file and environment overrides."""
    raw: dict[str, Any] = {}
    default_cfg_path = Path(os.environ.get("CREATOR_MCP_CONFIG") or (_default_project_root() / "config.yaml"))
    candidate = Path(config_path) if config_path else default_cfg_path
    if candidate.exists():
        loaded = yaml.safe_load(candidate.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            raw.update(loaded)

    env_map = {
        "CREATOR_MCP_PROJECT_ROOT": "project_root",
        "CREATOR_MCP_HOME": "project_root",
        "CREATOR_MCP_DATA_DIR": "data_dir",
        "CREATOR_MCP_DB_PATH": "db_path",
        "CREATOR_MCP_SCREENSHOTS_DIR": "screenshots_dir",
        "CREATOR_MCP_PROFILES_DIR": "profiles_dir",
        "PLAYWRIGHT_BROWSERS_PATH": "playwright_browsers_path",
        "CREATOR_MCP_STUDIO_ROOT": "studio_root",
        "CREATOR_MCP_SOCIAL_DIR": "social_media_dir",
        "CREATOR_MCP_DEFAULT_ACCOUNT": "default_account",
        "CREATOR_MCP_BROWSER_CHANNEL": "browser_channel",
    }
    for env_key, field_name in env_map.items():
        value = os.environ.get(env_key)
        if value:
            raw[field_name] = value

    if "project_root" in raw:
        proj_root = Path(raw["project_root"])
        raw.setdefault("data_dir", proj_root / "data")
        raw.setdefault("profiles_dir", proj_root / "profiles")

    if "data_dir" in raw:
        data_dir = Path(raw["data_dir"])
        raw.setdefault("db_path", data_dir / "creator.db")
        raw.setdefault("screenshots_dir", data_dir / "screenshots")
        raw.setdefault("ledger_backups_dir", data_dir / "ledger_backups")

    if "studio_root" in raw:
        studio_root = Path(raw["studio_root"])
        raw.setdefault("social_media_dir", studio_root / "releases")
        raw.setdefault("analytics_report_path", Path(raw["social_media_dir"]) / "01_analytics_report.md")
        raw.setdefault("catalog_index_path", Path(raw["social_media_dir"]) / "00_catalog_index.md")
        raw.setdefault("studio_pipeline_dir", studio_root / "studio")

    if "profiles_dir" in raw and "accounts" not in raw:
        raw["accounts"] = _default_accounts(Path(raw["profiles_dir"]))

    config = AppConfig(**raw)
    config.apply_env_defaults()
    config.ensure_directories()
    return config
