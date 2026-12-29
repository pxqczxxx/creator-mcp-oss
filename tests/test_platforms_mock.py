"""Mock Playwright & httpx tests for all 4 platform adapters + SQLite CreatorStorage."""

from __future__ import annotations

import ast
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from creator_mcp.config import AppConfig
from creator_mcp.models import (
    ALL_PLATFORMS,
    AccountProfile,
    AnalyticsRecord,
    ChapterItem,
    PublishPayload,
    PublishResult,
)
from creator_mcp.platforms import get_adapter
from creator_mcp.platforms.bilibili import BilibiliAdapter, av2bv
from creator_mcp.platforms.douyin import DouyinAdapter
from creator_mcp.platforms.wechat_channels import WeChatChannelsAdapter, parse_analytics_item
from creator_mcp.platforms.xiaohongshu import XiaohongshuAdapter
from creator_mcp.storage import CreatorStorage
from creator_mcp.tools.analytics_tools import fetch_creator_analytics_impl
from creator_mcp.tools.publish_tools import _check_xhs_publish_interval, _dispatch_single_publish
from tests.conftest import MockBrowserManager, MockPage, MockResponse


def _sample_chapters() -> list[ChapterItem]:
    return [
        ChapterItem(timestamp="00:00", seconds=0, title="第一幕 · 开篇破题"),
        ChapterItem(timestamp="01:30", seconds=90, title="第二幕 · 科普升维"),
        ChapterItem(timestamp="03:00", seconds=180, title="第三幕 · 考场落地"),
    ]


def _make_payload(platform: Any, media: dict[str, str], **overrides: Any) -> PublishPayload:
    base: dict[str, Any] = {
        "platform": platform,
        "account": "main",
        "video_path": media["video"],
        "cover_path": media["cover"],
        "cover_portrait_path": media["cover_portrait"],
        "title": "Python异步并发实战破题拆解",
        "short_title": "Python异步并发实战破题",
        "description": "用事件循环与协程调度拆解异步编程高并发问题。",
        "tags": ["异步编程", "专题解析", "并发模型"],
        "collection": "深度解析",
        "partition": "知识 -> 人文历史",
        "chapters": _sample_chapters(),
        "pinned_comment": "有用的扣 1",
        "series": "deep_dive",
        "duration_seconds": 311.0,
        "mode": "review",
        "confirm_publish": False,
    }
    base.update(overrides)
    return PublishPayload(**base)


# ---------------------------------------------------------------------------
# 1. dry_run=True across ALL 4 platforms (zero browser calls!)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_dry_run_publish_all_four_platforms(
    test_config: AppConfig,
    sample_media_files: dict[str, str],
) -> None:
    bm = MockBrowserManager(test_config)
    for platform in ALL_PLATFORMS:
        adapter = get_adapter(platform, bm, test_config)
        payload = _make_payload(platform, sample_media_files)
        res = await adapter.publish(payload, dry_run=True)
        assert res.dry_run is True
        assert res.status == "ready_for_review"
        assert res.platform == platform
        assert res.filled_fields
    assert bm.open_calls == []


# ---------------------------------------------------------------------------
# 2. mode="review" publish flow across ALL 4 platforms (NEVER clicks Publish!)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_bilibili_review_mode_fills_metadata_and_never_clicks_submit(
    test_config: AppConfig,
    sample_media_files: dict[str, str],
) -> None:
    page = MockPage(url="https://member.bilibili.com/platform/upload/video/frame")
    bm = MockBrowserManager(test_config, page=page)
    adapter = BilibiliAdapter(bm, test_config)
    payload = _make_payload("bilibili", sample_media_files)

    res = await adapter.publish(payload, dry_run=False)
    assert res.status == "ready_for_review"
    assert res.screenshot_path is not None and Path(res.screenshot_path).is_file()
    assert res.filled_fields["title_filled"] is True
    assert res.filled_fields["cover_uploaded"] is False
    assert res.filled_fields["cover_skipped_manual"] == sample_media_files["cover"]
    assert res.filled_fields["waited_for_upload_complete"] is False
    assert res.filled_fields["description_filled"] is True
    assert res.filled_fields["chapters_appended_to_description"] is True
    assert "00:00 第一幕" in res.filled_fields["description"]
    assert res.filled_fields["tags"] == ["异步编程", "专题解析", "并发模型"]
    # Tags submitted via Enter
    assert any(key == "Enter" for _, key in page.presses)
    # Only video uploaded by default (cover skipped for manual crop)
    assert len(page.uploads) == 1
    # Final Submit button MUST NEVER be clicked in mode="review"!
    assert not any("立即投稿" in c or "submit-add" in c for c in page.clicks)


@pytest.mark.asyncio
async def test_douyin_review_mode_fills_spaced_tags_chapters_cover_and_never_clicks_publish(
    test_config: AppConfig,
    sample_media_files: dict[str, str],
) -> None:
    page = MockPage(
        url="https://creator.douyin.com/creator-micro/content/publish",
        hidden_selectors={"div.progress-div", "upload-progress", "上传中", "文件解析中", "上传失败"},
    )
    bm = MockBrowserManager(test_config, page=page)
    adapter = DouyinAdapter(bm, test_config)
    payload = _make_payload("douyin", sample_media_files)

    res = await adapter.publish(payload, dry_run=False)
    assert res.status == "ready_for_review"
    assert res.screenshot_path is not None and Path(res.screenshot_path).is_file()
    assert res.filled_fields["title_filled"] is True
    assert res.filled_fields["formatted_hashtags"] == "#异步编程 #专题解析 #并发模型 "

    # Verify EVERY #tag was typed followed by Space
    kb_events = page.keyboard.events
    for tag in ("#异步编程", "#专题解析", "#并发模型"):
        assert ("type", tag) in kb_events
    assert ("press", "Space") in kb_events

    # Verify chapters modal filled & saved, cover skipped by default, collection selected
    assert res.filled_fields["chapters_result"]["ok"] is True
    assert res.filled_fields["chapters_result"]["applied"] == 3
    assert res.filled_fields["cover_result"]["skipped"] is True
    assert res.filled_fields["cover_skipped_manual"] == sample_media_files["cover"]
    assert res.filled_fields["waited_for_upload_complete"] is False
    assert res.filled_fields["collection_result"]["ok"] is True

    # Final Publish button MUST NEVER be clicked in mode="review"!
    assert not any('button.semi-button-primary:has-text("发布")' in c or 'button:text-is("发布")' in c for c in page.clicks)


@pytest.mark.asyncio
async def test_xiaohongshu_review_mode_fills_all_and_never_clicks_publish(
    test_config: AppConfig,
    sample_media_files: dict[str, str],
) -> None:
    page = MockPage(
        url="https://creator.xiaohongshu.com/publish/publish?from=menu&target=video",
        inner_texts={"preview-new": "上传成功 100%"},
        selector_counts={"#creator-editor-topic-container .item": 1, ".collection-plugin-popover .item": 1, ".time-field": 2},
    )
    bm = MockBrowserManager(test_config, page=page)
    adapter = XiaohongshuAdapter(bm, test_config)
    payload = _make_payload("xiaohongshu", sample_media_files)

    res = await adapter.publish(payload, dry_run=False)
    assert res.status == "ready_for_review"
    assert res.screenshot_path is not None and Path(res.screenshot_path).is_file()
    assert res.filled_fields["video_upload_ready"] is True
    assert res.filled_fields["upload_waited_complete"] is False
    assert res.filled_fields["title_selector"] is not None
    assert res.filled_fields["cover_uploaded"] is False
    assert res.filled_fields["cover_skipped_manual"] == sample_media_files["cover"]
    assert res.filled_fields["chapters_filled"] == 3
    # Verify hashtags typed with '#' and committed with Enter (NEVER Space!)
    assert ("type", "#异步编程") in page.keyboard.events
    assert ("press", "Enter") in page.keyboard.events
    assert ("press", "Space") not in page.keyboard.events
    # Final Publish button MUST NEVER be clicked in mode="review"!
    assert not any("xhs-publish-btn" in c or "bg-red" in c or "has-text('发布')" in c for c in page.clicks)


@pytest.mark.asyncio
async def test_wechat_channels_review_mode_fills_all_and_never_clicks_publish(
    test_config: AppConfig,
    sample_media_files: dict[str, str],
) -> None:
    page = MockPage(
        url="https://channels.weixin.qq.com/platform/post/create",
        hidden_selectors={"status-msg.error", "实名验证", "ant-checkbox-checked"},
    )
    bm = MockBrowserManager(test_config, page=page)
    adapter = WeChatChannelsAdapter(bm, test_config)
    payload = _make_payload("wechat_channels", sample_media_files)

    res = await adapter.publish(payload, dry_run=False)
    assert res.status == "ready_for_review"
    assert res.screenshot_path is not None and Path(res.screenshot_path).is_file()
    assert res.filled_fields["short_title"] == "Python异步并发实战破题"
    assert res.filled_fields["description_result"]["ok"] is True
    assert res.filled_fields["short_title_result"]["ok"] is True
    assert res.filled_fields["original_result"]["declared"] is True
    assert res.filled_fields["collection_result"]["selected"] is True
    assert res.filled_fields["cover_skipped_manual"] == sample_media_files["cover"]
    assert res.filled_fields["waited_for_upload_complete"] is False
    assert len(page.uploads) == 1
    # Final Publish button ('发表') MUST NEVER be clicked in mode="review"!
    assert not any('has-text("发表")' in c for c in page.clicks)


# ---------------------------------------------------------------------------
# 2b. Round-2 Live-Test Speedup & Reliability Regression Tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_upload_cover_false_default_vs_true_and_no_clipboard_on_dry_run(
    monkeypatch: pytest.MonkeyPatch,
    test_config: AppConfig,
    sample_media_files: dict[str, str],
) -> None:
    clipboard_calls: list[str] = []

    def _spy_clipboard(text: str) -> bool:
        clipboard_calls.append(text)
        return True

    for mod in ("bilibili", "douyin", "xiaohongshu", "wechat_channels"):
        monkeypatch.setattr(f"creator_mcp.platforms.{mod}.copy_to_clipboard", _spy_clipboard)

    # 1. dry_run=True with upload_cover=False MUST NEVER call copy_to_clipboard
    bm_dry = MockBrowserManager(test_config)
    for platform in ALL_PLATFORMS:
        adapter = get_adapter(platform, bm_dry, test_config)
        res_dry = await adapter.publish(_make_payload(platform, sample_media_files, upload_cover=False), dry_run=True)
        assert res_dry.status == "ready_for_review"
    assert clipboard_calls == [], f"dry_run unexpectedly wrote to clipboard: {clipboard_calls}"

    # 2. Live upload_cover=False skips cover modal & copies path; upload_cover=True uploads cover!
    for platform in ALL_PLATFORMS:
        clipboard_calls.clear()
        page_skip = MockPage(
            url=f"https://{platform}.example.com/publish",
            hidden_selectors={"div.progress-div", "upload-progress", "上传中", "文件解析中", "上传失败", "status-msg.error", "实名验证", "ant-checkbox-checked"},
            inner_texts={"preview-new": "上传成功 100%"},
        )
        adapter_skip = get_adapter(platform, MockBrowserManager(test_config, page=page_skip), test_config)
        res_skip = await adapter_skip.publish(_make_payload(platform, sample_media_files, upload_cover=False), dry_run=False)
        assert res_skip.status == "ready_for_review"
        assert res_skip.filled_fields.get("cover_skipped_manual") == sample_media_files["cover"]
        assert len(page_skip.uploads) == 1, f"{platform} uploaded cover despite upload_cover=False"
        assert len(clipboard_calls) == 1, f"{platform} did not copy manual cover path to clipboard"

        page_up = MockPage(
            url=f"https://{platform}.example.com/publish",
            hidden_selectors={"div.progress-div", "upload-progress", "上传中", "文件解析中", "上传失败", "status-msg.error", "实名验证", "ant-checkbox-checked"},
            inner_texts={"preview-new": "上传成功 100%"},
        )
        adapter_up = get_adapter(platform, MockBrowserManager(test_config, page=page_up), test_config)
        res_up = await adapter_up.publish(_make_payload(platform, sample_media_files, upload_cover=True), dry_run=False)
        assert res_up.status == "ready_for_review"
        assert "cover_skipped_manual" not in res_up.filled_fields
        assert len(page_up.uploads) >= 2, f"{platform} failed to upload cover when upload_cover=True"


@pytest.mark.asyncio
async def test_review_mode_non_blocking_while_video_uploading_all_four_platforms(
    monkeypatch: pytest.MonkeyPatch,
    test_config: AppConfig,
    sample_media_files: dict[str, str],
) -> None:
    """Even while upload is visibly still in progress, mode='review' fills metadata immediately without blocking."""
    for mod in ("bilibili", "douyin", "xiaohongshu", "wechat_channels"):
        monkeypatch.setattr(f"creator_mcp.platforms.{mod}.copy_to_clipboard", lambda _t: True)

    # Bilibili: '上传完成' hidden (uploading in background)
    bili_page = MockPage(
        url="https://member.bilibili.com/platform/upload/video/frame",
        hidden_selectors={"上传完成", "上传成功", "status-complete", ".success"},
    )
    bili_res = await BilibiliAdapter(MockBrowserManager(test_config, page=bili_page), test_config).publish(
        _make_payload("bilibili", sample_media_files, mode="review"), dry_run=False
    )
    assert bili_res.status == "ready_for_review"
    assert bili_res.filled_fields["waited_for_upload_complete"] is False
    assert bili_res.filled_fields["title_filled"] is True

    # Douyin: progress-div visible (uploading in background)
    dy_page = MockPage(
        url="https://creator.douyin.com/creator-micro/content/publish",
        hidden_selectors={"重新上传", "上传失败"},
    )
    dy_res = await DouyinAdapter(MockBrowserManager(test_config, page=dy_page), test_config).publish(
        _make_payload("douyin", sample_media_files, mode="review"), dry_run=False
    )
    assert dy_res.status == "ready_for_review"
    assert dy_res.filled_fields["waited_for_upload_complete"] is False
    assert dy_res.filled_fields["title_filled"] is True

    # Xiaohongshu: preview-new shows '上传中 5%' and publish btn disabled
    xhs_page = MockPage(
        url="https://creator.xiaohongshu.com/publish/publish?from=menu&target=video",
        inner_texts={"preview-new": "上传中 5%"},
        attributes={("xhs-publish-btn", "submit-disabled"): "true"},
    )
    xhs_res = await XiaohongshuAdapter(MockBrowserManager(test_config, page=xhs_page), test_config).publish(
        _make_payload("xiaohongshu", sample_media_files, mode="review"), dry_run=False
    )
    assert xhs_res.status == "ready_for_review"
    assert xhs_res.filled_fields["upload_waited_complete"] is False
    assert xhs_res.filled_fields["title_selector"] is not None

    # WeChat Channels: '发表' button still disabled (transcoding in background)
    wx_page = MockPage(
        url="https://channels.weixin.qq.com/platform/post/create",
        hidden_selectors={"status-msg.error", "实名验证", "ant-checkbox-checked"},
        disabled_selectors={'has-text("发表")'},
    )
    wx_res = await WeChatChannelsAdapter(MockBrowserManager(test_config, page=wx_page), test_config).publish(
        _make_payload("wechat_channels", sample_media_files, mode="review"), dry_run=False
    )
    assert wx_res.status == "ready_for_review"
    assert wx_res.filled_fields["waited_for_upload_complete"] is False
    assert wx_res.filled_fields["short_title_result"]["ok"] is True


@pytest.mark.asyncio
async def test_douyin_live_title_react_fallback_and_contenteditable_editor(
    monkeypatch: pytest.MonkeyPatch,
    test_config: AppConfig,
    sample_media_files: dict[str, str],
) -> None:
    """Simulate React ignoring .fill() on input[placeholder*='填写作品标题'] so Ctrl+A + keyboard.type triggers."""
    monkeypatch.setattr("creator_mcp.platforms.douyin.copy_to_clipboard", lambda _t: True)

    def _react_controlled_input_value(selector: str, pg: MockPage) -> str:
        # Ignore locator.fill(); only return typed text once keyboard.type() ran!
        if "填写作品标题" in selector:
            for kind, text in reversed(pg.keyboard.events):
                if kind == "type" and not text.startswith("#"):
                    return text
            return ""
        return ""

    page = MockPage(
        url="https://creator.douyin.com/creator-micro/content/publish",
        visible_selectors={'input[type="file"]', "input[type='file']", 'input[placeholder*="填写作品标题"]', '[contenteditable="true"]'},
        input_value_override=_react_controlled_input_value,
    )
    adapter = DouyinAdapter(MockBrowserManager(test_config, page=page), test_config)
    payload = _make_payload("douyin", sample_media_files, title="Python异步并发实战破题拆解", short_title="", chapters=[], collection=None)
    res = await adapter.publish(payload, dry_run=False)

    assert res.status == "ready_for_review"
    assert res.filled_fields["title_filled"] is True
    assert res.filled_fields["title_fill_result"]["used_keyboard_fallback"] is True
    assert res.filled_fields["title_selector"] == 'input[placeholder*="填写作品标题"]'
    assert ("type", "Python异步并发实战破题拆解") in page.keyboard.events
    assert res.filled_fields["description_fill_result"]["ok"] is True
    assert "[contenteditable=\"true\"]" in (res.filled_fields["description_fill_result"]["selector"] or "")


@pytest.mark.asyncio
async def test_douyin_overlay_cleanup_never_deletes_mention_wrapper_or_semi_portal(
    monkeypatch: pytest.MonkeyPatch,
    test_config: AppConfig,
    sample_media_files: dict[str, str],
) -> None:
    """Regression for #31: _clear_blocking_overlays / _dismiss_shepherd_tours MUST NEVER delete editor/portal DOM."""
    monkeypatch.setattr("creator_mcp.platforms.douyin.copy_to_clipboard", lambda _t: True)
    evaluated_scripts: list[str] = []

    def _capture_eval(script: str, arg: Any) -> Any:
        _ = arg
        evaluated_scripts.append(script)
        return None

    page = MockPage(
        url="https://creator.douyin.com/creator-micro/content/publish",
        hidden_selectors={"div.progress-div", "upload-progress", "上传中", "文件解析中", "上传失败"},
        evaluate_handler=_capture_eval,
    )
    adapter = DouyinAdapter(MockBrowserManager(test_config, page=page), test_config)

    # Directly exercise both overlay helpers
    await adapter._dismiss_shepherd_tours(page)
    await adapter._clear_blocking_overlays(page)
    assert len(evaluated_scripts) == 2

    for js in evaluated_scripts:
        assert "mention-wrapper" not in js, "Overlay cleanup must NEVER remove [class*='mention-wrapper']!"
        assert "semi-portal" not in js, "Overlay cleanup must NEVER remove .semi-portal nodes!"
        assert "shepherd-element" in js
        assert 'input, textarea, [contenteditable="true"]' in js

    # Also verify full publish() never runs any script removing mention-wrapper / semi-portal
    evaluated_scripts.clear()
    res = await adapter.publish(
        _make_payload("douyin", sample_media_files, chapters=[], collection=None),
        dry_run=False,
    )
    assert res.status == "ready_for_review"
    assert res.filled_fields["title_filled"] is True
    for js in evaluated_scripts:
        assert "mention-wrapper" not in js
        assert "semi-portal" not in js


def test_wechat_parse_analytics_item_unwraps_short_title_list_of_dicts_and_fallbacks() -> None:
    """Regression for #31: real WeChat post_list returns desc['shortTitle'] as list[dict] or []."""
    # 1. Real live shape: list[dict]
    rec1 = parse_analytics_item(
        {
            "objectId": "wx_live_01",
            "desc": {
                "shortTitle": [{"shortTitle": "科普视角打开2022专题解析"}],
                "description": "备用长描述文本",
            },
            "readCount": 680,
            "favCount": 18,
            "likeCount": 12,
            "forwardCount": 30,
            "commentCount": 5,
            "avgPlayTimeSec": 42.5,
        }
    )
    assert rec1 is not None
    assert rec1.title == "科普视角打开2022专题解析"
    assert rec1.avg_watch_seconds == 42.5

    # 2. Empty list [] falls back to desc['description']
    rec2 = parse_analytics_item(
        {
            "objectId": "wx_live_02",
            "desc": {
                "shortTitle": [],
                "description": "异步编程语言诗意破题拆解",
            },
            "readCount": 420,
        }
    )
    assert rec2 is not None
    assert rec2.title == "异步编程语言诗意破题拆解"

    # 3. List containing empty shortTitle dict falls back cleanly to desc['description']
    rec3 = parse_analytics_item(
        {
            "objectId": "wx_live_03",
            "desc": {
                "shortTitle": [{"shortTitle": "   "}],
                "description": "空短标题回退描述",
            },
        }
    )
    assert rec3 is not None
    assert rec3.title == "空短标题回退描述"

    # 4. All title/desc empty falls back cleanly to video_id
    rec4 = parse_analytics_item({"objectId": "wx_live_04", "desc": {"shortTitle": []}})
    assert rec4 is not None
    assert rec4.title == "wx_live_04"


@pytest.mark.asyncio
async def test_xiaohongshu_8_of_8_blue_tags_900ms_and_enter_zero_space(
    monkeypatch: pytest.MonkeyPatch,
    test_config: AppConfig,
    sample_media_files: dict[str, str],
) -> None:
    """Verify XHS commits all 8/8 EP.01 tags with 900ms popup wait + Enter (NEVER Space!)."""
    monkeypatch.setattr("creator_mcp.platforms.xiaohongshu.copy_to_clipboard", lambda _t: True)
    ep01_tags = ["异步编程", "专题解析", "工程实践", "源码解析", "性能调优", "科普", "并发模型", "事件循环"]

    page = MockPage(
        url="https://creator.xiaohongshu.com/publish/publish?from=menu&target=video",
        inner_texts={"preview-new": "上传中 12%"},
    )
    adapter = XiaohongshuAdapter(MockBrowserManager(test_config, page=page), test_config)
    payload = _make_payload("xiaohongshu", sample_media_files, tags=ep01_tags, chapters=[], collection=None)
    res = await adapter.publish(payload, dry_run=False)

    assert res.status == "ready_for_review"
    assert res.filled_fields["topic_results"]["committed"] == ep01_tags
    assert res.filled_fields["topic_results"]["fallback"] == []
    assert page.wait_timeouts.count(900) == 8
    for tag in ep01_tags:
        assert ("type", f"#{tag}") in page.keyboard.events
    assert ("press", "Space") not in page.keyboard.events
    assert page.keyboard.events.count(("press", "Enter")) >= 8


@pytest.mark.asyncio
async def test_cdp_safe_over_50mb_upload_preserved_across_all_four_platforms(
    monkeypatch: pytest.MonkeyPatch,
    test_config: AppConfig,
    sample_media_files: dict[str, str],
) -> None:
    """Simulate Playwright >50MB CDP cap across ALL 4 adapters and prove raw CDP DOM.setFileInputFiles succeeds."""
    for mod in ("bilibili", "douyin", "xiaohongshu", "wechat_channels"):
        monkeypatch.setattr(f"creator_mcp.platforms.{mod}.copy_to_clipboard", lambda _t: True)

    expected_resolved = str(Path(sample_media_files["video"]).resolve())
    for platform in ALL_PLATFORMS:
        page = MockPage(
            url=f"https://{platform}.example.com/publish",
            hidden_selectors={"div.progress-div", "upload-progress", "上传中", "文件解析中", "上传失败", "status-msg.error", "实名验证", "ant-checkbox-checked"},
            fail_50mb_upload=True,
        )
        adapter = get_adapter(platform, MockBrowserManager(test_config, page=page), test_config)
        res = await adapter.publish(
            _make_payload(platform, sample_media_files, mode="review", upload_cover=False, chapters=[], collection=None),
            dry_run=False,
        )
        assert res.status == "ready_for_review", f"{platform} failed >50MB CDP fallback: {res.message}"
        assert len(page.context.cdp_sessions) >= 1, f"{platform} bypassed set_input_files_cdp_safe!"
        dom_cmds = [
            params
            for sess in page.context.cdp_sessions
            for method, params in sess.commands
            if method == "DOM.setFileInputFiles"
        ]
        assert any(cmd["files"] == [expected_resolved] for cmd in dom_cmds), (
            f"{platform} did not inject resolved video path via DOM.setFileInputFiles"
        )


@pytest.mark.asyncio
async def test_draft_mode_all_four_platforms_never_clicks_publish(
    test_config: AppConfig,
    sample_media_files: dict[str, str],
) -> None:
    for platform in ALL_PLATFORMS:
        page = MockPage(
            url=f"https://{platform}.example.com/publish",
            hidden_selectors={
                "div.progress-div",
                "upload-progress",
                "上传中",
                "文件解析中",
                "上传失败",
                "status-msg.error",
                "实名验证",
                "ant-checkbox-checked",
            },
            inner_texts={"preview-new": "上传成功 100%"},
        )
        bm = MockBrowserManager(test_config, page=page)
        adapter = get_adapter(platform, bm, test_config)
        payload = _make_payload(platform, sample_media_files, mode="draft")
        res = await adapter.publish(payload, dry_run=False)
        assert res.status == "draft_saved", f"{platform} draft mode returned {res.status}: {res.message}"
        assert res.screenshot_path is not None and Path(res.screenshot_path).is_file()
        # Final Publish button MUST NEVER be clicked in mode="draft"!
        assert not any(
            any(tok in c for tok in ("立即投稿", "submit-add", "xhs-publish-btn", 'has-text("发表")', 'text-is("发布")'))
            for c in page.clicks
        ), f"{platform} clicked final publish button during mode='draft': {page.clicks}"


# ---------------------------------------------------------------------------
# 3. auth_required & captcha_required clean pause on ALL 4 platforms
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("gate_status", ["auth_required", "captcha_required"])
async def test_all_four_platforms_clean_pause_on_auth_and_captcha(
    gate_status: str,
    test_config: AppConfig,
    sample_media_files: dict[str, str],
) -> None:
    for platform in ALL_PLATFORMS:
        page = MockPage(
            url=f"https://{platform}.example.com/login",
            hidden_selectors={"实名验证"},
        )
        bm = MockBrowserManager(
            test_config,
            page=page,
            gate_status=gate_status,
            gate_reason=f"模拟 {platform} {gate_status}",
        )
        adapter = get_adapter(platform, bm, test_config)
        payload = _make_payload(platform, sample_media_files)
        res = await adapter.publish(payload, dry_run=False)
        assert res.status == gate_status, f"{platform} did not return {gate_status}"
        assert res.screenshot_path is not None and Path(res.screenshot_path).is_file()
        # No video upload attempted when gated
        assert page.uploads == []


@pytest.mark.asyncio
async def test_wechat_check_login_saves_qr_screenshot(test_config: AppConfig) -> None:
    page = MockPage(url="https://channels.weixin.qq.com/login.html")
    bm = MockBrowserManager(test_config, page=page, gate_status="auth_required")
    adapter = WeChatChannelsAdapter(bm, test_config)

    res = await adapter.check_login(account="main")
    assert res["logged_in"] is False
    assert res["status"] == "auth_required"
    assert res["qr_screenshot_path"].endswith("wechat_qr_main.png")
    assert Path(res["qr_screenshot_path"]).is_file()


# ---------------------------------------------------------------------------
# 4. fetch_analytics parsing (Chinese units, WeChat hearts/likes/shares, Douyin bounce_2s_rate)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_bilibili_fetch_analytics_http_and_risk_fallback(
    monkeypatch: pytest.MonkeyPatch,
    test_config: AppConfig,
) -> None:
    bvid = av2bv(170001)

    def _http_ok(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "/x/web/index/stat" in url:
            return httpx.Response(200, json={"code": 0, "data": {"follower": 888}})
        if "/x/web/archives" in url:
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "page": {"count": 1},
                        "arc_audits": [
                            {
                                "Archive": {
                                    "aid": 170001,
                                    "bvid": bvid,
                                    "title": "2027届T8热点作文拆解",
                                    "ptime": 1766700000,
                                },
                                "stat": {
                                    "view": "1.2万",
                                    "like": "6,267",
                                    "coin": 180,
                                    "favorite": 520,
                                    "share": 95,
                                    "reply": 44,
                                    "danmaku": 60,
                                },
                            }
                        ],
                    },
                },
            )
        return httpx.Response(404)

    orig_client = httpx.AsyncClient
    monkeypatch.setattr(
        "creator_mcp.platforms.bilibili.httpx.AsyncClient",
        lambda *a, **kw: orig_client(*a, **{**kw, "transport": httpx.MockTransport(_http_ok)}),
    )

    bm = MockBrowserManager(test_config, cookies={"SESSDATA": "s", "bili_jct": "csrf123", "DedeUserID": "99"})
    adapter = BilibiliAdapter(bm, test_config)
    records = await adapter.fetch_analytics(account="main", limit=10)
    assert len(records) == 1
    assert records[0].video_id == bvid
    assert records[0].plays == 12_000
    assert records[0].likes == 6_267
    assert records[0].coins == 180
    assert records[0].favorites == 520

    # Risk control code -352 triggers clean Playwright DOM fallback!
    monkeypatch.setattr(
        "creator_mcp.platforms.bilibili.httpx.AsyncClient",
        lambda *a, **kw: orig_client(
            *a,
            **{
                **kw,
                "transport": httpx.MockTransport(
                    lambda req: httpx.Response(200, json={"code": -352, "message": "风控拦截"})
                ),
            },
        ),
    )

    def _dom_eval(script: str, arg: Any) -> Any:
        _ = arg
        if "fetch(" in script:
            return None
        return [
            {
                "title": "DOM回退测试稿件",
                "href": f"/video/{bvid}",
                "published_at": "2026-12-27",
                "stats": [
                    {"title": "播放", "text": "1.5万"},
                    {"title": "点赞", "text": "320"},
                    {"title": "硬币", "text": "45"},
                ],
                "text": "",
            }
        ]

    dom_page = MockPage(url="https://member.bilibili.com/platform/upload-manager/article", evaluate_handler=_dom_eval)
    bm_fallback = MockBrowserManager(test_config, page=dom_page, cookies={"SESSDATA": "s"})
    fb_records = await BilibiliAdapter(bm_fallback, test_config).fetch_analytics(account="main")
    assert len(fb_records) == 1
    assert fb_records[0].plays == 15_000
    assert fb_records[0].coins == 45
    assert fb_records[0].raw["source"] == "playwright_dom"


@pytest.mark.asyncio
async def test_douyin_fetch_analytics_xhr_bounce_2s_and_cn_units(test_config: AppConfig) -> None:
    xhr_resp = MockResponse(
        url="https://creator.douyin.com/janus/douyin/creator/pc/work_list?count=20",
        body={
            "aweme_list": [
                {
                    "item_id": "74500112233",
                    "title": "Python异步并发实战",
                    "create_time": 1766700000,
                    "metrics": {
                        "play_count": "1.2万",
                        "digg_count": "6,267",
                        "comment_count": 88,
                        "collect_count": 410,
                        "share_count": 135,
                        "new_follower_count": "+22",
                        "avg_play_duration": 48.6,
                        "complete_playback_rate": 0.285,
                        "two_sec_bounce_rate": "34.54%",
                    },
                }
            ]
        },
    )
    page = MockPage(
        url="https://creator.douyin.com/creator-micro/content/manage",
        xhr_by_url={"content/manage": [xhr_resp]},
    )
    bm = MockBrowserManager(test_config, page=page)
    records = await DouyinAdapter(bm, test_config).fetch_analytics(account="main", limit=10)
    assert len(records) == 1
    rec = records[0]
    assert rec.video_id == "74500112233"
    assert rec.plays == 12_000
    assert rec.likes == 6_267
    assert rec.new_followers == 22
    assert rec.avg_watch_seconds == 48.6
    assert rec.completion_rate == 28.5
    assert rec.bounce_2s_rate == 34.54


@pytest.mark.asyncio
async def test_xiaohongshu_fetch_analytics_xhr_parsing(test_config: AppConfig) -> None:
    xhr_resp = MockResponse(
        url="https://creator.xiaohongshu.com/api/galaxy/creator/datacenter/note/analyze/list",
        body={
            "data": {
                "total": 1,
                "note_infos": [
                    {
                        "id": "67a1b2c3d4e5f6a7b8c9d0e1",
                        "title": "Python异步并发实战！",
                        "post_time": 1766700000000,
                        "read_count": "1.2万",
                        "like_count": "6,267",
                        "comment_count": 52,
                        "fav_count": 380,
                        "share_count": 64,
                        "increase_fans_count": 31,
                        "view_time_avg": "1分05秒",
                    }
                ],
            }
        },
    )
    page = MockPage(
        url="https://creator.xiaohongshu.com/statistics/data-analysis",
        xhr_by_url={"data-analysis": [xhr_resp]},
    )
    bm = MockBrowserManager(test_config, page=page)
    records = await XiaohongshuAdapter(bm, test_config).fetch_analytics(account="main", limit=10)
    assert len(records) == 1
    assert records[0].plays == 12_000
    assert records[0].likes == 6_267
    assert records[0].favorites == 380
    assert records[0].avg_watch_seconds == 65.0


@pytest.mark.asyncio
async def test_wechat_fetch_analytics_hearts_vs_likes_vs_shares(test_config: AppConfig) -> None:
    xhr_resp = MockResponse(
        url="https://channels.weixin.qq.com/cgi-bin/mmfinderassistant-bin/post/post_list",
        body={
            "data": {
                "list": [
                    {
                        "objectId": "wx_feed_17",
                        "desc": {"shortTitle": "T8热点岁月与反省"},
                        "createTime": 1766700000,
                        "readCount": "1.2万",
                        "favCount": 145,       # 喜欢 ❤️
                        "likeCount": 89,       # 赞/推荐 👍
                        "forwardCount": 312,   # 转发 ↗️
                        "commentCount": 27,
                    }
                ]
            }
        },
    )
    page = MockPage(
        url="https://channels.weixin.qq.com/platform/post/list",
        hidden_selectors={"实名验证"},
        xhr_by_url={"post/list": [xhr_resp]},
    )
    bm = MockBrowserManager(test_config, page=page)
    records = await WeChatChannelsAdapter(bm, test_config).fetch_analytics(account="main", limit=10)
    assert len(records) == 1
    rec = records[0]
    assert rec.video_id == "wx_feed_17"
    assert rec.plays == 12_000
    assert rec.hearts == 145
    assert rec.likes == 89
    assert rec.shares == 312
    assert rec.comments == 27


# ---------------------------------------------------------------------------
# 5. Comments: list_comments, post_comment(pin=True), reply_comment across ALL 4 platforms
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_bilibili_comments_http_list_post_pin_reply(
    monkeypatch: pytest.MonkeyPatch,
    test_config: AppConfig,
) -> None:
    bvid = av2bv(170001)
    seen_posts: list[tuple[str, str]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if request.method == "GET" and "/x/v2/reply" in url:
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "upper": {
                            "top": {
                                "rpid": 1001,
                                "member": {"uname": "深度解析"},
                                "content": {"message": "有用的扣 1"},
                                "like": 25,
                                "ctime": 1766700000,
                                "rcount": 3,
                            }
                        },
                        "replies": [
                            {
                                "rpid": 1002,
                                "member": {"uname": "考生A"},
                                "content": {"message": "1！太真实了"},
                                "like": 5,
                                "ctime": 1766701000,
                                "rcount": 0,
                            }
                        ],
                    },
                },
            )
        if request.method == "POST" and "/x/v2/reply/add" in url:
            seen_posts.append(("add", request.content.decode("utf-8")))
            return httpx.Response(200, json={"code": 0, "data": {"rpid": 2001}})
        if request.method == "POST" and "/x/v2/reply/top" in url:
            seen_posts.append(("top", request.content.decode("utf-8")))
            return httpx.Response(200, json={"code": 0, "data": {}})
        return httpx.Response(404)

    orig_client = httpx.AsyncClient
    monkeypatch.setattr(
        "creator_mcp.platforms.bilibili.httpx.AsyncClient",
        lambda *a, **kw: orig_client(*a, **{**kw, "transport": httpx.MockTransport(_handler)}),
    )

    bm = MockBrowserManager(test_config, cookies={"SESSDATA": "s", "bili_jct": "csrf_tok", "DedeUserID": "99"})
    adapter = BilibiliAdapter(bm, test_config)

    cmts = await adapter.list_comments(bvid, account="main", limit=10)
    assert len(cmts) == 2
    assert cmts[0].is_pinned is True
    assert cmts[0].content == "有用的扣 1"

    post_res = await adapter.post_comment(bvid, "有用的扣 1", pin=True, account="main")
    assert post_res["ok"] is True
    assert post_res["pinned"] is True
    assert any(kind == "top" and "action=1" in body and "csrf=csrf_tok" in body for kind, body in seen_posts)

    reply_res = await adapter.reply_comment(bvid, "1002", "感谢支持！", account="main")
    assert reply_res["ok"] is True
    assert any(kind == "add" and "root=1002" in body for kind, body in seen_posts)


@pytest.mark.asyncio
async def test_douyin_xhs_wechat_comments_list_post_pin_reply(test_config: AppConfig) -> None:
    # Douyin comments
    dy_xhr = MockResponse(
        url="https://creator.douyin.com/aweme/v1/creator/comment/list",
        body={
            "comment_info_list": [
                {"item_id": "745001", "comment_id": "dy_c1", "user": {"nickname": "小王"}, "text": "太有启发了", "digg_count": 12, "is_top": True}
            ]
        },
    )
    dy_page = MockPage(url="https://creator.douyin.com/creator-micro/interactive/comment", xhr_by_url={"interactive/comment": [dy_xhr]})
    dy_adapter = DouyinAdapter(MockBrowserManager(test_config, page=dy_page), test_config)
    dy_cmts = await dy_adapter.list_comments("745001")
    assert len(dy_cmts) == 1 and dy_cmts[0].is_pinned is True
    dy_post = await dy_adapter.post_comment("745001", "有用的扣 1", pin=True)
    assert dy_post["ok"] is True and dy_post["pinned"] is True
    dy_rep = await dy_adapter.reply_comment("745001", "dy_c1", "加油冲高分！")
    assert dy_rep["ok"] is True

    # Xiaohongshu comments: list_comments reads creator.xiaohongshu.com only; post/reply disabled_for_safety
    xhs_xhr = MockResponse(
        url="https://creator.xiaohongshu.com/api/galaxy/creator/comment/list",
        body={
            "data": {
                "comments": [
                    {"id": "xhs_c1", "note_id": "note123", "user_info": {"nickname": "考场笔记"}, "content": "已收藏！", "like_count": 9, "is_top": False}
                ]
            }
        },
    )
    xhs_page = MockPage(url="https://creator.xiaohongshu.com/creator/comment", xhr_by_url={"creator/comment": [xhs_xhr]})
    xhs_bm = MockBrowserManager(test_config, page=xhs_page)
    xhs_adapter = XiaohongshuAdapter(xhs_bm, test_config)
    xhs_cmts = await xhs_adapter.list_comments("note123")
    assert len(xhs_cmts) == 1 and xhs_cmts[0].comment_id == "xhs_c1"
    assert not any("explore" in u or "www.xiaohongshu.com" in u for u in xhs_page.gotos)
    xhs_post = await xhs_adapter.post_comment("note123", "有用的扣 1", pin=True)
    assert xhs_post["ok"] is False and xhs_post["status"] == "disabled_for_safety"
    xhs_rep = await xhs_adapter.reply_comment("note123", "xhs_c1", "谢谢点赞！")
    assert xhs_rep["ok"] is False and xhs_rep["status"] == "disabled_for_safety"

    # WeChat Channels comments
    wx_xhr = MockResponse(
        url="https://channels.weixin.qq.com/cgi-bin/mmfinderassistant-bin/comment/comment_list",
        body={
            "data": {
                "commentList": [
                    {"commentId": "wx_c1", "objectId": "wx_v1", "commentNickname": "写作老师", "commentContent": "转发给班里同学看了", "likeCount": 16, "isTop": 1}
                ]
            }
        },
    )
    wx_page = MockPage(
        url="https://channels.weixin.qq.com/platform/comment",
        hidden_selectors={"实名验证"},
        xhr_by_url={"platform/comment": [wx_xhr]},
    )
    wx_adapter = WeChatChannelsAdapter(MockBrowserManager(test_config, page=wx_page), test_config)
    wx_cmts = await wx_adapter.list_comments("wx_v1")
    assert len(wx_cmts) == 1 and wx_cmts[0].is_pinned is True
    wx_post = await wx_adapter.post_comment("wx_v1", "有用的扣 1", pin=True)
    assert wx_post["ok"] is True and wx_post["pinned"] is True
    wx_rep = await wx_adapter.reply_comment("wx_v1", "wx_c1", "感谢老师转发！")
    assert wx_rep["ok"] is True


# ---------------------------------------------------------------------------
# 6. CreatorStorage SQLite Persistence, Snapshot Deltas & Markdown Report
# ---------------------------------------------------------------------------


def test_creator_storage_snapshots_deltas_and_markdown(
    test_storage: CreatorStorage,
    d_tmp_dir: Path,
) -> None:
    # Account CRUD
    extra_acc = AccountProfile(
        name="backup_acc",
        display_name="备用测试号",
        cdp_port=9325,
        profile_dir=str(d_tmp_dir / "profiles" / "backup_acc"),
    )
    test_storage.upsert_account(extra_acc)
    assert test_storage.get_account("backup_acc") is not None
    assert test_storage.delete_account("backup_acc") is True

    # Round 1 snapshots across all 4 platforms
    round1 = [
        AnalyticsRecord(platform="douyin", account="main", video_id="dy19", title="Python异步并发实战", published_at="2026-12-28", plays=1000, likes=50, comments=10, favorites=30, shares=15, new_followers=5, bounce_2s_rate=32.5),
        AnalyticsRecord(platform="bilibili", account="main", video_id="BV1xx411c7mD", title="Python异步并发实战", published_at="2026-12-28", plays=2000, likes=120, comments=20, favorites=90, shares=25, coins=40),
        AnalyticsRecord(platform="xiaohongshu", account="main", video_id="xhs19", title="Python异步并发实战", published_at="2026-12-28", plays=800, likes=60, comments=8, favorites=45, shares=12),
        AnalyticsRecord(platform="wechat_channels", account="main", video_id="wx19", title="Python异步并发实战", published_at="2026-12-28", plays=1500, hearts=40, likes=25, comments=12, shares=60),
    ]
    sum1 = test_storage.save_analytics_snapshots(round1)
    assert sum1["saved_count"] == 4
    assert all(d["is_first_snapshot"] is True for d in sum1["deltas"])

    # Round 2 snapshots -> verify exact deltas
    round2 = [
        AnalyticsRecord(platform="douyin", account="main", video_id="dy19", title="Python异步并发实战", published_at="2026-12-28", plays=2500, likes=140, comments=24, favorites=80, shares=45, new_followers=19),
        AnalyticsRecord(platform="wechat_channels", account="main", video_id="wx19", title="Python异步并发实战", published_at="2026-12-28", plays=2100, hearts=65, likes=35, comments=18, shares=95),
    ]
    sum2 = test_storage.save_analytics_snapshots(round2)
    assert sum2["saved_count"] == 2
    dy_delta = next(d for d in sum2["deltas"] if d["platform"] == "douyin")
    wx_delta = next(d for d in sum2["deltas"] if d["platform"] == "wechat_channels")
    assert dy_delta["is_first_snapshot"] is False
    assert dy_delta["delta"]["plays_delta"] == 1500
    assert dy_delta["delta"]["likes_delta"] == 90
    assert wx_delta["delta"]["hearts_delta"] == 25
    assert wx_delta["delta"]["shares_delta"] == 35

    # Markdown report compatible with 01_analytics_report.md
    md = test_storage.render_analytics_markdown(account="main")
    assert "## 一、抖音 / 小红书 / B 站横向对比" in md
    assert "## 二、微信视频号明细" in md
    assert "喜欢 ❤️" in md
    assert "转发 ↗️" in md
    assert "赞 👍" in md
    assert "## 三、较上次采集增量变化（Delta）" in md
    assert "+1,500" in md
    assert "Python异步并发实战" in md


# ---------------------------------------------------------------------------
# 7. Account-Safety Tightening Regression Tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_xiaohongshu_account_safety_zero_explore_and_disabled_commenting(
    test_config: AppConfig,
) -> None:
    """Verify XHS post_comment/reply_comment make ZERO browser calls and xiaohongshu.py never navigates to /explore/."""

    class _BoomBrowserManager(MockBrowserManager):
        async def get_or_open_page(self, *args: Any, **kwargs: Any) -> MockPage:  # type: ignore[override]
            raise AssertionError("Browser MUST NOT be accessed by disabled XHS commenting methods!")

    boom_adapter = XiaohongshuAdapter(_BoomBrowserManager(test_config), test_config)

    post_res = await boom_adapter.post_comment("67a1b2c3d4e5f6a7b8c9d0e1", "有用的扣 1", pin=True)
    assert post_res["ok"] is False
    assert post_res["status"] == "disabled_for_safety"
    assert post_res["platform"] == "xiaohongshu"

    reply_res = await boom_adapter.reply_comment("67a1b2c3d4e5f6a7b8c9d0e1", "cmt_1", "感谢支持")
    assert reply_res["ok"] is False
    assert reply_res["status"] == "disabled_for_safety"
    assert reply_res["platform"] == "xiaohongshu"

    empty_page = MockPage(url="https://creator.xiaohongshu.com/creator/comment")
    list_adapter = XiaohongshuAdapter(MockBrowserManager(test_config, page=empty_page), test_config)
    comments = await list_adapter.list_comments("67a1b2c3d4e5f6a7b8c9d0e1")
    assert comments == []
    assert empty_page.gotos == ["https://creator.xiaohongshu.com/creator/comment"]
    assert not any("explore" in u or "www.xiaohongshu.com" in u for u in empty_page.gotos)

    # Portable static AST audit: ZERO goto / get_or_open_page calls referencing explore or www.xiaohongshu.com
    xhs_src_path = Path(__file__).resolve().parents[1] / "src" / "creator_mcp" / "platforms" / "xiaohongshu.py"
    tree = ast.parse(xhs_src_path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if node.func.attr in {"goto", "get_or_open_page"}:
                call_src = ast.unparse(node).lower()
                assert "explore" not in call_src, f"Forbidden /explore/ navigation call: {call_src}"
                assert "www.xiaohongshu.com" not in call_src, f"Forbidden www.xiaohongshu.com navigation: {call_src}"


@pytest.mark.asyncio
async def test_analytics_cooldown_daily_limit_sqlite_cache_and_force_refresh(
    monkeypatch: pytest.MonkeyPatch,
    test_config: AppConfig,
    test_storage: CreatorStorage,
) -> None:
    """Verify 1h cooldown, 1/day daily limit, SQLite cache-first (0 adapter calls), force_refresh, and legacy snapshots."""
    assert test_config.analytics_cooldown_minutes == 60
    assert test_config.analytics_daily_limit == 1
    assert test_config.xhs_min_publish_interval_hours == 12.0

    live_calls: list[str] = []

    class _FakeAdapter:
        def __init__(self, plat: str) -> None:
            self.platform = plat

        async def fetch_analytics(self, account: str = "main", limit: int = 30) -> list[AnalyticsRecord]:
            _ = limit
            live_calls.append(self.platform)
            return [
                AnalyticsRecord(
                    platform=self.platform,  # type: ignore[arg-type]
                    account=account,
                    video_id=f"{self.platform}_v1",
                    title="Python异步并发实战",
                    plays=1000 + len(live_calls) * 100,
                    likes=50,
                )
            ]

    monkeypatch.setattr(
        "creator_mcp.tools.analytics_tools.get_adapter",
        lambda platform, _bm, _cfg: _FakeAdapter(platform),
    )
    bm = MockBrowserManager(test_config)

    r1 = await fetch_creator_analytics_impl(
        config=test_config,
        storage=test_storage,
        browser=bm,  # type: ignore[arg-type]
        account="main",
        platforms=["xiaohongshu"],
    )
    assert live_calls == ["xiaohongshu"]
    assert r1["live_fetched_platforms"] == ["xiaohongshu"]
    assert r1["from_cache_platforms"] == []
    assert r1["fetch_status_by_platform"]["xiaohongshu"]["source"] == "live"
    assert r1["total_records"] == 1

    r2 = await fetch_creator_analytics_impl(
        config=test_config,
        storage=test_storage,
        browser=bm,  # type: ignore[arg-type]
        account="main",
        platforms=["xiaohongshu"],
    )
    assert live_calls == ["xiaohongshu"]
    assert r2["from_cache_platforms"] == ["xiaohongshu"]
    assert r2["live_fetched_platforms"] == []
    assert r2["fetch_status_by_platform"]["xiaohongshu"]["source"] == "sqlite_cache"
    assert r2["fetch_status_by_platform"]["xiaohongshu"]["from_cache"] is True
    assert r2["fetch_status_by_platform"]["xiaohongshu"]["reason"] == "cooldown_active"
    assert r2["total_records"] == 1
    assert r2["records_by_platform"]["xiaohongshu"][0]["video_id"] == "xiaohongshu_v1"

    two_hours_earlier = datetime.now().replace(hour=10, minute=0, second=0, microsecond=0)
    later_same_day = two_hours_earlier + timedelta(hours=2)
    test_storage.record_analytics_fetch("douyin", "main", 3, fetched_at=two_hours_earlier)
    guard_daily = test_storage.get_analytics_fetch_guard(
        "douyin",
        "main",
        cooldown_minutes=60,
        daily_limit=1,
        now=later_same_day,
    )
    assert guard_daily["allowed"] is False
    assert guard_daily["reason"] == "daily_limit_reached"
    assert guard_daily["fetches_today"] == 1

    r3 = await fetch_creator_analytics_impl(
        config=test_config,
        storage=test_storage,
        browser=bm,  # type: ignore[arg-type]
        account="main",
        platforms=["xiaohongshu"],
        cooldown_minutes=0,
        daily_limit=1,
    )
    assert live_calls == ["xiaohongshu"]
    assert r3["from_cache_platforms"] == ["xiaohongshu"]
    assert r3["fetch_status_by_platform"]["xiaohongshu"]["reason"] == "daily_limit_reached"

    r4 = await fetch_creator_analytics_impl(
        config=test_config,
        storage=test_storage,
        browser=bm,  # type: ignore[arg-type]
        account="main",
        platforms=["xiaohongshu"],
        force_refresh=True,
    )
    assert live_calls == ["xiaohongshu", "xiaohongshu"]
    assert r4["live_fetched_platforms"] == ["xiaohongshu"]
    assert r4["fetch_status_by_platform"]["xiaohongshu"]["source"] == "live"
    assert r4["fetch_status_by_platform"]["xiaohongshu"]["forced"] is True

    legacy_time = datetime.now().replace(hour=9, minute=0, second=0, microsecond=0)
    test_storage.save_analytics_snapshots(
        [
            AnalyticsRecord(
                platform="bilibili",
                account="main",
                video_id="BV1legacy1234",
                title="历史快照测试",
                plays=500,
                fetched_at=legacy_time.strftime("%Y-%m-%d %H:%M:%S"),
            )
        ]
    )
    g_legacy_cd = test_storage.get_analytics_fetch_guard(
        "bilibili", "main", cooldown_minutes=60, daily_limit=1, now=legacy_time + timedelta(minutes=20)
    )
    assert g_legacy_cd["allowed"] is False and g_legacy_cd["reason"] == "cooldown_active"
    g_legacy_daily = test_storage.get_analytics_fetch_guard(
        "bilibili", "main", cooldown_minutes=60, daily_limit=1, now=legacy_time + timedelta(hours=3)
    )
    assert g_legacy_daily["allowed"] is False and g_legacy_daily["reason"] == "daily_limit_reached"
    g_next_day = test_storage.get_analytics_fetch_guard(
        "bilibili", "main", cooldown_minutes=60, daily_limit=1, now=legacy_time + timedelta(days=1)
    )
    assert g_next_day["allowed"] is True and g_next_day["reason"] == "ok"


@pytest.mark.asyncio
async def test_xiaohongshu_12h_publish_interval_warning(
    test_config: AppConfig,
    test_storage: CreatorStorage,
    sample_media_files: dict[str, str],
) -> None:
    """Verify <12h consecutive Xiaohongshu publish emits publish_interval warning (ignoring dry_run)."""
    xhs_payload = _make_payload("xiaohongshu", sample_media_files)

    assert _check_xhs_publish_interval(xhs_payload, storage=test_storage, config=test_config) == []

    test_storage.log_publish(
        xhs_payload,
        PublishResult(
            platform="xiaohongshu",
            account="main",
            status="ready_for_review",
            message="dry run only",
            dry_run=True,
        ),
    )
    assert _check_xhs_publish_interval(xhs_payload, storage=test_storage, config=test_config) == []

    test_storage.log_publish(
        xhs_payload,
        PublishResult(
            platform="xiaohongshu",
            account="main",
            status="ready_for_review",
            message="real review fill",
            dry_run=False,
        ),
    )
    warnings = _check_xhs_publish_interval(xhs_payload, storage=test_storage, config=test_config)
    assert len(warnings) == 1
    assert warnings[0].level == "warning"
    assert warnings[0].field == "publish_interval"
    assert "12" in warnings[0].message

    bm = MockBrowserManager(test_config)
    dispatched = await _dispatch_single_publish(
        xhs_payload,
        browser=bm,  # type: ignore[arg-type]
        config=test_config,
        storage=test_storage,
        dry_run=True,
    )
    assert any(i.level == "warning" and i.field == "publish_interval" for i in dispatched.validation_issues)

    bili_payload = _make_payload("bilibili", sample_media_files)
    assert _check_xhs_publish_interval(bili_payload, storage=test_storage, config=test_config) == []
