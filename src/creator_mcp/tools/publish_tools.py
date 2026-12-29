"""MCP publish, login, validation, and account management tool registrations."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any, Literal

from mcp.server.fastmcp import FastMCP

from creator_mcp.browser import BrowserManager
from creator_mcp.config import AppConfig
from creator_mcp.models import (
    ALL_PLATFORMS,
    AccountProfile,
    ChapterItem,
    PlatformName,
    PublishMode,
    PublishPayload,
    PublishResult,
    ValidationIssue,
)
from creator_mcp.platforms import get_adapter
from creator_mcp.platforms.base import enforce_publish_safety
from creator_mcp.storage import CreatorStorage

logger = logging.getLogger("creator_mcp.tools.publish")

PLATFORM_LOGIN_URLS: dict[PlatformName, str] = {
    "bilibili": "https://member.bilibili.com/platform/home",
    "douyin": "https://creator.douyin.com/creator-micro/home",
    "xiaohongshu": "https://creator.xiaohongshu.com/new/home",
    "wechat_channels": "https://channels.weixin.qq.com/platform",
}


def _dedupe_issues(issues: list[ValidationIssue]) -> list[ValidationIssue]:
    seen: set[tuple[str, str, str]] = set()
    unique: list[ValidationIssue] = []
    for issue in issues:
        key = (issue.level, issue.field, issue.message)
        if key not in seen:
            seen.add(key)
            unique.append(issue)
    return unique


def _check_xhs_publish_interval(
    payload: PublishPayload,
    *,
    storage: CreatorStorage,
    config: AppConfig,
) -> list[ValidationIssue]:
    """Warn if a Xiaohongshu upload/review occurs within xhs_min_publish_interval_hours (default 12h)."""
    if payload.platform != "xiaohongshu" or config.xhs_min_publish_interval_hours <= 0:
        return []
    last_pub = storage.get_last_publish_time("xiaohongshu", payload.account)
    if last_pub is None:
        return []
    hours_ago = float(last_pub["hours_ago"])
    min_hours = float(config.xhs_min_publish_interval_hours)
    if hours_ago < min_hours:
        remaining = round(max(0.0, min_hours - hours_ago), 1)
        prev_label = last_pub.get("title") or last_pub.get("episode_id") or "上次作品"
        return [
            ValidationIssue(
                level="warning",
                field="publish_interval",
                message=(
                    f"小红书账号防风控提醒：距上次小红书发片/填表（{last_pub['created_at']}，「{prev_label}」）"
                    f"仅过去 {hours_ago:.1f} 小时，低于建议最小间隔 {min_hours:g} 小时（还需约 {remaining} 小时）。"
                    "请避免 12 小时内连续发片或同日 A/B 连发，以保护账号权重并避免流量互搏。"
                ),
            )
        ]
    return []


def _build_payload(
    *,
    platform: PlatformName,
    account: str = "main",
    video_path: str | None = None,
    image_paths: list[str] | None = None,
    cover_path: str | None = None,
    cover_portrait_path: str | None = None,
    title: str = "",
    short_title: str = "",
    description: str = "",
    tags: list[str] | None = None,
    collection: str | None = None,
    partition: str | None = None,
    chapters: list[dict[str, Any]] | None = None,
    pinned_comment: str | None = None,
    is_original: bool = True,
    schedule_at: str | None = None,
    mode: PublishMode = "review",
    confirm_publish: bool = False,
    upload_cover: bool = False,
    wait_for_upload_complete: bool | None = None,
    allow_image_note: bool = False,
    force_long_video: bool = False,
    duration_seconds: float | None = None,
    series: str | None = None,
    episode_id: str | None = None,
    extra: dict[str, Any] | None = None,
) -> PublishPayload:
    parsed_chapters = [
        c if isinstance(c, ChapterItem) else ChapterItem.model_validate(c)
        for c in (chapters or [])
    ]
    return PublishPayload(
        platform=platform,
        account=account,
        video_path=video_path,
        image_paths=list(image_paths or []),
        cover_path=cover_path,
        cover_portrait_path=cover_portrait_path,
        title=title,
        short_title=short_title,
        description=description,
        tags=list(tags or []),
        collection=collection,
        partition=partition,
        chapters=parsed_chapters,
        pinned_comment=pinned_comment,
        is_original=is_original,
        schedule_at=schedule_at,
        mode=mode,
        confirm_publish=confirm_publish,
        upload_cover=upload_cover,
        wait_for_upload_complete=wait_for_upload_complete,
        allow_image_note=allow_image_note,
        force_long_video=force_long_video,
        duration_seconds=duration_seconds,
        series=series,
        episode_id=episode_id,
        extra=dict(extra or {}),
    )


async def _dispatch_single_publish(
    payload: PublishPayload,
    *,
    browser: BrowserManager,
    config: AppConfig,
    storage: CreatorStorage,
    dry_run: bool = False,
) -> PublishResult:
    interval_warnings = _check_xhs_publish_interval(payload, storage=storage, config=config)

    # Router-level safety gate: never allow mode="publish" without explicit confirm_publish=True.
    safety_issues = enforce_publish_safety(payload)
    if safety_issues:
        blocked = PublishResult(
            platform=payload.platform,
            account=payload.account,
            status="error",
            message=safety_issues[0].message,
            validation_issues=_dedupe_issues(safety_issues + interval_warnings),
            dry_run=dry_run,
        )
        storage.log_publish(payload, blocked)
        return blocked

    try:
        adapter = get_adapter(payload.platform, browser, config)
        result = await adapter.publish(payload, dry_run=dry_run)
    except Exception as exc:
        logger.exception("Publish failed on %s: %s", payload.platform, exc)
        result = PublishResult(
            platform=payload.platform,
            account=payload.account,
            status="error",
            message=f"{payload.platform} 发布执行异常: {exc}",
            dry_run=dry_run,
        )

    if interval_warnings:
        result = result.model_copy(
            update={
                "validation_issues": _dedupe_issues(
                    list(result.validation_issues) + interval_warnings
                )
            }
        )

    storage.log_publish(payload, result)
    return result


def _summarize_results(results: dict[str, PublishResult]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for res in results.values():
        counts[res.status] = counts.get(res.status, 0) + 1
    return counts


def register_publish_tools(
    mcp: FastMCP,
    config: AppConfig,
    storage: CreatorStorage,
    browser: BrowserManager,
) -> None:
    """Register login, account, validation, and publishing tools on the FastMCP server."""

    @mcp.tool()
    async def check_platform_logins(
        account: str = "main",
        platforms: list[PlatformName] | None = None,
    ) -> dict[str, Any]:
        """Check login status across Bilibili, Douyin, Xiaohongshu, and WeChat Channels."""
        target_platforms: list[PlatformName] = list(platforms or ALL_PLATFORMS)
        profile = browser.resolve_account(account)
        results: dict[str, Any] = {}

        for platform in target_platforms:
            try:
                adapter = get_adapter(platform, browser, config)
                results[platform] = await adapter.check_login(account=profile.name)
            except Exception as exc:
                logger.warning("check_login failed on %s: %s", platform, exc)
                results[platform] = {
                    "platform": platform,
                    "account": profile.name,
                    "logged_in": False,
                    "status": "error",
                    "message": str(exc),
                }

        all_logged_in = bool(results) and all(
            bool(item.get("logged_in")) for item in results.values() if isinstance(item, dict)
        )
        return {
            "account": profile.name,
            "display_name": profile.display_name,
            "cdp_port": profile.cdp_port,
            "connection_mode": browser.get_connection_mode(profile.name),
            "all_logged_in": all_logged_in,
            "platforms": results,
        }

    @mcp.tool()
    async def open_login_browser(
        account: str = "main",
        platforms: list[PlatformName] | None = None,
    ) -> dict[str, Any]:
        """Launch Edge/Chrome in CDP mode with a D-drive profile for manual QR login."""
        target_platforms: list[PlatformName] = list(platforms or ALL_PLATFORMS)
        urls = [PLATFORM_LOGIN_URLS[p] for p in target_platforms if p in PLATFORM_LOGIN_URLS]
        return browser.launch_browser_cdp(account=account, start_urls=urls)

    @mcp.tool()
    async def manage_accounts(
        action: Literal["list", "get", "upsert", "delete"] = "list",
        name: str | None = None,
        display_name: str | None = None,
        cdp_port: int | None = None,
        profile_dir: str | None = None,
        browser_channel: str = "msedge",
        notes: str = "",
    ) -> dict[str, Any]:
        """List, inspect, upsert, or delete creator account browser/CDP profiles."""
        if action == "list":
            accounts = storage.list_accounts()
            return {
                "action": "list",
                "default_account": config.default_account,
                "count": len(accounts),
                "accounts": [acc.model_dump() for acc in accounts],
            }

        if not name or not name.strip():
            return {"action": action, "ok": False, "message": "缺少必填参数 name。"}
        clean_name = name.strip()

        if action == "get":
            found = storage.get_account(clean_name)
            if found is None:
                return {"action": "get", "ok": False, "message": f"未找到账号 '{clean_name}'。"}
            return {"action": "get", "ok": True, "account": found.model_dump()}

        if action == "delete":
            if clean_name == config.default_account:
                return {
                    "action": "delete",
                    "ok": False,
                    "message": f"不能删除默认主账号 '{clean_name}'。",
                }
            deleted = storage.delete_account(clean_name)
            return {
                "action": "delete",
                "ok": deleted,
                "message": f"已删除账号 '{clean_name}'。" if deleted else f"未找到账号 '{clean_name}'。",
            }

        # action == "upsert"
        existing = storage.get_account(clean_name)
        resolved_dir = Path(
            profile_dir
            or (existing.profile_dir if existing else str(config.profiles_dir / clean_name))
        )
        if resolved_dir.drive.upper().startswith("C:"):
            return {
                "action": "upsert",
                "ok": False,
                "message": f"禁止将浏览器配置目录写入 C 盘：{resolved_dir}，请改用 D 盘路径。",
            }

        used_ports = {acc.cdp_port for acc in storage.list_accounts() if acc.name != clean_name}
        resolved_port = cdp_port or (existing.cdp_port if existing else 9324)
        while resolved_port in used_ports:
            resolved_port += 1

        resolved_dir.mkdir(parents=True, exist_ok=True)
        profile = AccountProfile(
            name=clean_name,
            display_name=display_name or (existing.display_name if existing else clean_name),
            cdp_port=resolved_port,
            profile_dir=str(resolved_dir),
            browser_channel=browser_channel or (existing.browser_channel if existing else "msedge"),
            notes=notes if notes else (existing.notes if existing else ""),
        )
        storage.upsert_account(profile)
        return {"action": "upsert", "ok": True, "account": profile.model_dump()}

    @mcp.tool()
    async def validate_publish_payload(
        platform: PlatformName,
        title: str = "",
        short_title: str = "",
        description: str = "",
        tags: list[str] | None = None,
        video_path: str | None = None,
        image_paths: list[str] | None = None,
        cover_path: str | None = None,
        cover_portrait_path: str | None = None,
        collection: str | None = None,
        partition: str | None = None,
        chapters: list[dict[str, Any]] | None = None,
        pinned_comment: str | None = None,
        is_original: bool = True,
        schedule_at: str | None = None,
        mode: PublishMode = "review",
        confirm_publish: bool = False,
        allow_image_note: bool = False,
        force_long_video: bool = False,
        duration_seconds: float | None = None,
        series: str | None = None,
        episode_id: str | None = None,
        account: str = "main",
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Validate a publish payload against platform iron rules and safety gates."""
        payload = _build_payload(
            platform=platform,
            account=account,
            video_path=video_path,
            image_paths=image_paths,
            cover_path=cover_path,
            cover_portrait_path=cover_portrait_path,
            title=title,
            short_title=short_title,
            description=description,
            tags=tags,
            collection=collection,
            partition=partition,
            chapters=chapters,
            pinned_comment=pinned_comment,
            is_original=is_original,
            schedule_at=schedule_at,
            mode=mode,
            confirm_publish=confirm_publish,
            allow_image_note=allow_image_note,
            force_long_video=force_long_video,
            duration_seconds=duration_seconds,
            series=series,
            episode_id=episode_id,
            extra=extra,
        )
        adapter = get_adapter(platform, browser, config)
        interval_warnings = _check_xhs_publish_interval(payload, storage=storage, config=config)
        issues = _dedupe_issues(
            enforce_publish_safety(payload) + adapter.validate_payload(payload) + interval_warnings
        )
        errors = [i.model_dump() for i in issues if i.level == "error"]
        warnings = [i.model_dump() for i in issues if i.level == "warning"]
        return {
            "platform": platform,
            "account": account,
            "mode": mode,
            "valid": len(errors) == 0,
            "error_count": len(errors),
            "warning_count": len(warnings),
            "errors": errors,
            "warnings": warnings,
            "issues": [i.model_dump() for i in issues],
        }

    @mcp.tool()
    async def publish_video(
        platform: PlatformName,
        title: str = "",
        short_title: str = "",
        description: str = "",
        tags: list[str] | None = None,
        video_path: str | None = None,
        image_paths: list[str] | None = None,
        cover_path: str | None = None,
        cover_portrait_path: str | None = None,
        collection: str | None = None,
        partition: str | None = None,
        chapters: list[dict[str, Any]] | None = None,
        pinned_comment: str | None = None,
        is_original: bool = True,
        schedule_at: str | None = None,
        mode: PublishMode = "review",
        confirm_publish: bool = False,
        upload_cover: bool = False,
        wait_for_upload_complete: bool | None = None,
        allow_image_note: bool = False,
        force_long_video: bool = False,
        duration_seconds: float | None = None,
        series: str | None = None,
        episode_id: str | None = None,
        account: str = "main",
        extra: dict[str, Any] | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Publish a video to one platform (defaults strictly to mode='review' safe pause)."""
        payload = _build_payload(
            platform=platform,
            account=account,
            video_path=video_path,
            image_paths=image_paths,
            cover_path=cover_path,
            cover_portrait_path=cover_portrait_path,
            title=title,
            short_title=short_title,
            description=description,
            tags=tags,
            collection=collection,
            partition=partition,
            chapters=chapters,
            pinned_comment=pinned_comment,
            is_original=is_original,
            schedule_at=schedule_at,
            mode=mode,
            confirm_publish=confirm_publish,
            upload_cover=upload_cover,
            wait_for_upload_complete=wait_for_upload_complete,
            allow_image_note=allow_image_note,
            force_long_video=force_long_video,
            duration_seconds=duration_seconds,
            series=series,
            episode_id=episode_id,
            extra=extra,
        )
        result = await _dispatch_single_publish(
            payload,
            browser=browser,
            config=config,
            storage=storage,
            dry_run=dry_run,
        )
        return result.model_dump()

    @mcp.tool()
    async def publish_multi_platform(
        platforms: list[PlatformName] | None = None,
        title: str = "",
        short_title: str = "",
        description: str = "",
        tags: list[str] | None = None,
        video_path: str | None = None,
        image_paths: list[str] | None = None,
        cover_path: str | None = None,
        cover_portrait_path: str | None = None,
        collection: str | None = None,
        partition: str | None = None,
        chapters: list[dict[str, Any]] | None = None,
        pinned_comment: str | None = None,
        is_original: bool = True,
        schedule_at: str | None = None,
        mode: PublishMode = "review",
        confirm_publish: bool = False,
        upload_cover: bool = False,
        wait_for_upload_complete: bool | None = None,
        allow_image_note: bool = False,
        force_long_video: bool = False,
        duration_seconds: float | None = None,
        series: str | None = None,
        episode_id: str | None = None,
        account: str = "main",
        strategy: Literal["concurrent", "staggered"] = "concurrent",
        dispatch_mode: Literal["concurrent", "staggered"] | None = None,
        stagger_seconds: float = 2.0,
        platform_overrides: dict[str, dict[str, Any]] | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Publish to multiple platforms (defaults to concurrent asyncio.gather), enforcing all iron rules."""
        effective_mode: Literal["concurrent", "staggered"] = dispatch_mode or strategy
        target_platforms: list[PlatformName] = list(platforms or ALL_PLATFORMS)
        overrides = platform_overrides or {}

        payloads: list[PublishPayload] = []
        for platform in target_platforms:
            per_plat = dict(overrides.get(platform, {}))
            payload = _build_payload(
                platform=platform,
                account=per_plat.get("account", account),
                video_path=per_plat.get("video_path", video_path),
                image_paths=per_plat.get("image_paths", image_paths),
                cover_path=per_plat.get("cover_path", cover_path),
                cover_portrait_path=per_plat.get("cover_portrait_path", cover_portrait_path),
                title=per_plat.get("title", title),
                short_title=per_plat.get("short_title", short_title),
                description=per_plat.get("description", description),
                tags=per_plat.get("tags", tags),
                collection=per_plat.get("collection", collection),
                partition=per_plat.get("partition", partition),
                chapters=per_plat.get("chapters", chapters),
                pinned_comment=per_plat.get("pinned_comment", pinned_comment),
                is_original=per_plat.get("is_original", is_original),
                schedule_at=per_plat.get("schedule_at", schedule_at),
                mode=per_plat.get("mode", mode),
                confirm_publish=per_plat.get("confirm_publish", confirm_publish),
                upload_cover=per_plat.get("upload_cover", upload_cover),
                wait_for_upload_complete=per_plat.get(
                    "wait_for_upload_complete",
                    wait_for_upload_complete,
                ),
                allow_image_note=per_plat.get("allow_image_note", allow_image_note),
                force_long_video=per_plat.get("force_long_video", force_long_video),
                duration_seconds=per_plat.get("duration_seconds", duration_seconds),
                series=per_plat.get("series", series),
                episode_id=per_plat.get("episode_id", episode_id),
                extra=per_plat.get("extra"),
            )
            payloads.append(payload)

        results: dict[str, PublishResult] = {}
        if effective_mode == "concurrent":
            gathered = await asyncio.gather(
                *[
                    _dispatch_single_publish(
                        p,
                        browser=browser,
                        config=config,
                        storage=storage,
                        dry_run=dry_run,
                    )
                    for p in payloads
                ]
            )
            for payload, res in zip(payloads, gathered, strict=True):
                results[payload.platform] = res
        else:
            for idx, payload in enumerate(payloads):
                if idx > 0 and not dry_run and stagger_seconds > 0:
                    await asyncio.sleep(stagger_seconds)
                results[payload.platform] = await _dispatch_single_publish(
                    payload,
                    browser=browser,
                    config=config,
                    storage=storage,
                    dry_run=dry_run,
                )

        return {
            "account": account,
            "mode": mode,
            "strategy": effective_mode,
            "dispatch_mode": effective_mode,
            "dry_run": dry_run,
            "total": len(results),
            "summary_counts": _summarize_results(results),
            "results": {plat: res.model_dump() for plat, res in results.items()},
        }

    @mcp.tool()
    async def publish_episode_pack(
        episode_id: str,
        series: str = "auto",
        platforms: list[PlatformName] | None = None,
        account: str | None = None,
        mode: PublishMode = "review",
        confirm_publish: bool = False,
        upload_cover: bool = False,
        wait_for_upload_complete: bool | None = None,
        strategy: Literal["concurrent", "staggered"] = "concurrent",
        dispatch_mode: Literal["concurrent", "staggered"] | None = None,
        stagger_seconds: float = 2.0,
        force_long_video: bool = False,
        run_qc: bool = True,
        fail_on_qc_error: bool = True,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Parse an episode bundle from <studio_root>/releases/, run QC, validate, and dispatch concurrently."""
        from creator_mcp.tools.studio_ops import parse_episode_assets, run_content_qc_impl

        effective_mode: Literal["concurrent", "staggered"] = dispatch_mode or strategy
        pkg = parse_episode_assets(episode_id=episode_id, series=series, config=config)
        resolved_account = account or (
            "secondary" if pkg.series == "science_lab" else config.default_account
        )

        qc_report: dict[str, Any] | None = None
        if run_qc:
            qc_report = run_content_qc_impl(
                episode_id=episode_id,
                video_path=pkg.video_path,
                series=pkg.series,
                config=config,
            )
            qc_failed = (
                qc_report.get("passed") is False
                or str(qc_report.get("status", "")).lower() == "fail"
            )
            if fail_on_qc_error and qc_failed:
                return {
                    "status": "qc_blocked",
                    "episode_id": pkg.episode_id,
                    "series": pkg.series,
                    "title": pkg.title,
                    "account": resolved_account,
                    "mode": mode,
                    "dry_run": dry_run,
                    "qc_report": qc_report,
                    "results": {},
                }

        target_platforms: list[PlatformName] = list(
            platforms or list(pkg.platform_payloads.keys()) or list(ALL_PLATFORMS)
        )

        payloads: list[PublishPayload] = []
        for platform in target_platforms:
            base_payload = pkg.platform_payloads.get(platform)
            if base_payload is None:
                base_payload = PublishPayload(
                    platform=platform,
                    account=resolved_account,
                    video_path=pkg.video_path,
                    cover_path=pkg.covers.get("16x9") or next(iter(pkg.covers.values()), None),
                    cover_portrait_path=pkg.covers.get("3x4") or pkg.covers.get("9x16"),
                    title=pkg.title,
                    chapters=list(pkg.chapters),
                    pinned_comment=pkg.pinned_comment,
                    duration_seconds=pkg.duration_seconds,
                    series=pkg.series,
                    episode_id=pkg.episode_id,
                )
            updated = base_payload.model_copy(
                update={
                    "account": resolved_account,
                    "mode": mode,
                    "confirm_publish": confirm_publish,
                    "upload_cover": upload_cover,
                    "wait_for_upload_complete": wait_for_upload_complete,
                    "force_long_video": force_long_video or base_payload.force_long_video,
                    "duration_seconds": base_payload.duration_seconds or pkg.duration_seconds,
                    "series": base_payload.series or pkg.series,
                    "episode_id": base_payload.episode_id or pkg.episode_id,
                    "chapters": base_payload.chapters or list(pkg.chapters),
                    "pinned_comment": base_payload.pinned_comment or pkg.pinned_comment,
                }
            )
            payloads.append(updated)

        results: dict[str, PublishResult] = {}
        if effective_mode == "concurrent":
            gathered = await asyncio.gather(
                *[
                    _dispatch_single_publish(
                        p,
                        browser=browser,
                        config=config,
                        storage=storage,
                        dry_run=dry_run,
                    )
                    for p in payloads
                ]
            )
            for payload, res in zip(payloads, gathered, strict=True):
                results[payload.platform] = res
        else:
            for idx, payload in enumerate(payloads):
                if idx > 0 and not dry_run and stagger_seconds > 0:
                    await asyncio.sleep(stagger_seconds)
                results[payload.platform] = await _dispatch_single_publish(
                    payload,
                    browser=browser,
                    config=config,
                    storage=storage,
                    dry_run=dry_run,
                )

        return {
            "status": "completed",
            "episode_id": pkg.episode_id,
            "series": pkg.series,
            "title": pkg.title,
            "account": resolved_account,
            "mode": mode,
            "strategy": effective_mode,
            "dispatch_mode": effective_mode,
            "dry_run": dry_run,
            "qc_report": qc_report,
            "summary_counts": _summarize_results(results),
            "results": {plat: res.model_dump() for plat, res in results.items()},
        }
