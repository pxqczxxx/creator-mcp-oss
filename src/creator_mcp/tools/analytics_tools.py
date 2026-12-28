"""MCP analytics, Markdown report sync, episode benchmarking, and comment management tools."""

from __future__ import annotations

import logging
import shutil
from datetime import datetime
from pathlib import Path
from typing import Any

from mcp.server.fastmcp import FastMCP

from creator_mcp.browser import BrowserManager
from creator_mcp.config import AppConfig
from creator_mcp.models import ALL_PLATFORMS, AnalyticsRecord, PlatformName
from creator_mcp.platforms import get_adapter
from creator_mcp.storage import CreatorStorage

logger = logging.getLogger("creator_mcp.tools.analytics")


def register_analytics_tools(
    mcp: FastMCP,
    config: AppConfig,
    storage: CreatorStorage,
    browser: BrowserManager,
) -> None:
    """Register creator analytics and comment interaction tools on FastMCP."""

    async def _fetch_and_optionally_store(
        account: str,
        platforms: list[PlatformName],
        limit: int,
        save_to_db: bool,
    ) -> dict[str, Any]:
        all_records: list[AnalyticsRecord] = []
        records_by_platform: dict[str, list[dict[str, Any]]] = {}
        errors: dict[str, str] = {}

        for platform in platforms:
            try:
                adapter = get_adapter(platform, browser, config)
                records = await adapter.fetch_analytics(account=account, limit=limit)
                all_records.extend(records)
                records_by_platform[platform] = [r.model_dump() for r in records]
            except Exception as exc:
                logger.warning("fetch_analytics failed on %s: %s", platform, exc)
                errors[platform] = str(exc)
                records_by_platform[platform] = []

        persist_summary: dict[str, Any] | None = None
        if save_to_db and all_records:
            persist_summary = storage.save_analytics_snapshots(all_records)

        return {
            "account": account,
            "platforms": platforms,
            "total_records": len(all_records),
            "saved_to_db": bool(save_to_db and all_records),
            "persist_summary": persist_summary,
            "records_by_platform": records_by_platform,
            "errors": errors,
        }

    @mcp.tool()
    async def fetch_creator_analytics(
        account: str = "main",
        platforms: list[PlatformName] | None = None,
        limit: int = 30,
        save_to_db: bool = True,
    ) -> dict[str, Any]:
        """Fetch latest creator analytics across 1..4 platforms and persist snapshots to SQLite."""
        target_platforms: list[PlatformName] = list(platforms or ALL_PLATFORMS)
        return await _fetch_and_optionally_store(
            account=account,
            platforms=target_platforms,
            limit=limit,
            save_to_db=save_to_db,
        )

    @mcp.tool()
    async def sync_analytics_report(
        account: str = "main",
        output_path: str | None = None,
        title: str | None = None,
        fetch_fresh: bool = False,
        platforms: list[PlatformName] | None = None,
        limit: int = 30,
        dry_run: bool = True,
    ) -> dict[str, Any]:
        """Render and optionally write a Markdown analytics report with deltas (defaults to dry_run=True)."""
        fetch_summary: dict[str, Any] | None = None
        if fetch_fresh:
            target_platforms: list[PlatformName] = list(platforms or ALL_PLATFORMS)
            fetch_summary = await _fetch_and_optionally_store(
                account=account,
                platforms=target_platforms,
                limit=limit,
                save_to_db=True,
            )

        target_path = Path(output_path) if output_path else config.analytics_report_path
        if target_path.drive.upper().startswith("C:"):
            return {
                "ok": False,
                "message": f"禁止向 C 盘写入复盘报告：{target_path}，请改用 D 盘路径。",
            }

        markdown = storage.render_analytics_markdown(account=account, title=title)
        backup_path: str | None = None

        if not dry_run:
            target_path.parent.mkdir(parents=True, exist_ok=True)
            if target_path.exists():
                config.ledger_backups_dir.mkdir(parents=True, exist_ok=True)
                stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
                backup_file = config.ledger_backups_dir / f"{target_path.stem}_{stamp}{target_path.suffix}"
                shutil.copy2(target_path, backup_file)
                backup_path = str(backup_file)
            tmp_path = target_path.with_suffix(target_path.suffix + ".tmp")
            tmp_path.write_text(markdown, encoding="utf-8")
            tmp_path.replace(target_path)

        return {
            "ok": True,
            "account": account,
            "output_path": str(target_path),
            "dry_run": dry_run,
            "backup_path": backup_path,
            "bytes_written": 0 if dry_run else len(markdown.encode("utf-8")),
            "fetch_summary": fetch_summary,
            "markdown": markdown,
        }

    @mcp.tool()
    async def compare_episode_performance(
        query: str,
        account: str = "main",
        platforms: list[PlatformName] | None = None,
    ) -> dict[str, Any]:
        """Compare cross-platform performance and deltas for a specific episode or keyword."""
        needle = query.strip().lower()
        target_platforms = set(platforms or ALL_PLATFORMS)
        items = storage.get_analytics_with_deltas(account=account)

        matched: list[dict[str, Any]] = []
        for item in items:
            rec: AnalyticsRecord = item["record"]
            if rec.platform not in target_platforms:
                continue
            if needle in rec.title.lower() or (rec.video_id and needle in rec.video_id.lower()):
                plays = rec.plays
                like_rate = round((rec.likes / plays * 100), 2) if plays > 0 else 0.0
                fav_rate = round((rec.favorites / plays * 100), 2) if plays > 0 else 0.0
                share_rate = round((rec.shares / plays * 100), 2) if plays > 0 else 0.0
                engagement_rate = (
                    round(((rec.likes + rec.comments + rec.favorites + rec.shares + rec.hearts) / plays * 100), 2)
                    if plays > 0
                    else 0.0
                )
                matched.append(
                    {
                        "platform": rec.platform,
                        "video_id": rec.video_id,
                        "title": rec.title,
                        "published_at": rec.published_at,
                        "metrics": {
                            "plays": rec.plays,
                            "likes": rec.likes,
                            "comments": rec.comments,
                            "favorites": rec.favorites,
                            "shares": rec.shares,
                            "coins": rec.coins,
                            "hearts": rec.hearts,
                            "new_followers": rec.new_followers,
                            "avg_watch_seconds": rec.avg_watch_seconds,
                            "completion_rate": rec.completion_rate,
                            "bounce_2s_rate": rec.bounce_2s_rate,
                        },
                        "rates_pct": {
                            "like_rate": like_rate,
                            "favorite_rate": fav_rate,
                            "share_rate": share_rate,
                            "engagement_rate": engagement_rate,
                        },
                        "delta": item["delta"],
                        "has_previous": item["has_previous"],
                        "fetched_at": rec.fetched_at,
                    }
                )

        matched.sort(key=lambda m: m["metrics"]["plays"], reverse=True)
        totals = {
            "plays": sum(m["metrics"]["plays"] for m in matched),
            "likes": sum(m["metrics"]["likes"] for m in matched),
            "comments": sum(m["metrics"]["comments"] for m in matched),
            "favorites": sum(m["metrics"]["favorites"] for m in matched),
            "shares": sum(m["metrics"]["shares"] for m in matched),
            "coins": sum(m["metrics"]["coins"] for m in matched),
            "hearts": sum(m["metrics"]["hearts"] for m in matched),
            "new_followers": sum(m["metrics"]["new_followers"] for m in matched),
        }
        top_by_plays = matched[0]["platform"] if matched else None
        top_by_engagement = (
            max(matched, key=lambda m: m["rates_pct"]["engagement_rate"])["platform"]
            if matched
            else None
        )
        return {
            "query": query,
            "account": account,
            "match_count": len(matched),
            "totals": totals,
            "top_platform_by_plays": top_by_plays,
            "top_platform_by_engagement": top_by_engagement,
            "matches": matched,
        }

    @mcp.tool()
    async def get_video_comments(
        platform: PlatformName,
        video_id: str,
        account: str = "main",
        limit: int = 20,
    ) -> dict[str, Any]:
        """Fetch audience comments for a published video on the specified platform."""
        adapter = get_adapter(platform, browser, config)
        comments = await adapter.list_comments(video_id=video_id, account=account, limit=limit)
        return {
            "platform": platform,
            "account": account,
            "video_id": video_id,
            "count": len(comments),
            "comments": [c.model_dump() for c in comments],
        }

    @mcp.tool()
    async def post_and_pin_comment(
        platform: PlatformName,
        video_id: str,
        text: str,
        pin: bool = True,
        account: str = "main",
    ) -> dict[str, Any]:
        """Post a comment under a video and optionally pin it to top (cold-start iron rule)."""
        if not text.strip():
            return {
                "ok": False,
                "platform": platform,
                "video_id": video_id,
                "message": "评论内容不能为空。",
            }
        adapter = get_adapter(platform, browser, config)
        result = await adapter.post_comment(
            video_id=video_id,
            text=text.strip(),
            pin=pin,
            account=account,
        )
        return {
            "platform": platform,
            "account": account,
            "video_id": video_id,
            "pin": pin,
            "result": result,
        }

    @mcp.tool()
    async def reply_comment(
        platform: PlatformName,
        video_id: str,
        comment_id: str,
        text: str,
        account: str = "main",
    ) -> dict[str, Any]:
        """Reply to a specific audience comment on a platform."""
        if not text.strip():
            return {
                "ok": False,
                "platform": platform,
                "video_id": video_id,
                "comment_id": comment_id,
                "message": "回复内容不能为空。",
            }
        adapter = get_adapter(platform, browser, config)
        result = await adapter.reply_comment(
            video_id=video_id,
            comment_id=comment_id,
            text=text.strip(),
            account=account,
        )
        return {
            "platform": platform,
            "account": account,
            "video_id": video_id,
            "comment_id": comment_id,
            "result": result,
        }
