"""Unit tests for Pydantic domain models, platform iron rules, and safety gates."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from creator_mcp.browser import BrowserManager
from creator_mcp.config import AppConfig
from creator_mcp.models import (
    ALL_PLATFORMS,
    ChapterItem,
    PublishPayload,
)
from creator_mcp.platforms import SUPPORTED_PLATFORMS, get_adapter
from creator_mcp.platforms.base import (
    check_zero_episode_number_rule,
    enforce_publish_safety,
    find_first_locator,
    format_hashtags,
    parse_cn_number,
    parse_cn_percent,
    set_input_files_cdp_safe,
)
from creator_mcp.platforms.bilibili import (
    BilibiliAdapter,
    av2bv,
    build_description_with_chapters,
    bv2av,
    resolve_bilibili_partition,
    sign_wbi_params,
)
from creator_mcp.platforms.douyin import (
    DouyinAdapter,
    compose_douyin_description,
    format_douyin_hashtags,
    plan_douyin_chapters,
)
from creator_mcp.platforms.wechat_channels import (
    AUTO_SKIP_LONG_VIDEO_MESSAGE,
    WeChatChannelsAdapter,
    sanitize_short_title,
)
from creator_mcp.platforms.xiaohongshu import XiaohongshuAdapter
from creator_mcp.storage import CreatorStorage
from creator_mcp.tools.publish_tools import _dispatch_single_publish
from tests.conftest import MockBrowserManager


def _seven_chapters() -> list[ChapterItem]:
    return [
        ChapterItem(timestamp="00:00", seconds=0, title="第一幕 · 早期探索与余姚少年"),
        ChapterItem(timestamp="06:29", seconds=389, title="第二幕 · 佛道徘徊与午门廷杖"),
        ChapterItem(timestamp="11:50", seconds=710, title="第三幕 · 龙场悟道与心即理"),
        ChapterItem(timestamp="17:32", seconds=1052, title="第四幕 · 庐陵实政与南赣戡乱"),
        ChapterItem(timestamp="22:24", seconds=1344, title="第五幕 · 四十三天平宁王与深渊"),
        ChapterItem(timestamp="27:13", seconds=1633, title="第六幕 · 致良知万物一体与天泉证道"),
        ChapterItem(timestamp="33:18", seconds=1998, title="第七幕 · 晚明回响与结语展望"),
    ]


# ---------------------------------------------------------------------------
# 0. Scope & Shared Parsers
# ---------------------------------------------------------------------------


def test_supported_platforms_strictly_four_no_xianyu() -> None:
    assert set(ALL_PLATFORMS) == {"bilibili", "douyin", "xiaohongshu", "wechat_channels"}
    assert set(SUPPORTED_PLATFORMS) == {"bilibili", "douyin", "xiaohongshu", "wechat_channels"}
    assert "xianyu" not in ALL_PLATFORMS


def test_default_cdp_ports_avoid_flow_chrome_9222() -> None:
    cfg = AppConfig()
    assert cfg.accounts["main"].cdp_port == 9322
    assert cfg.accounts["secondary"].cdp_port == 9323
    assert cfg.get_account("custom_lab").cdp_port == 9324


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("1.2万", 12_000),
        ("6,267", 6_267),
        ("+22", 22),
        ("-", 0),
        ("--", 0),
        ("暂无", 0),
        ("1.5亿", 150_000_000),
        ("3.4千", 3_400),
        ("2.5w", 25_000),
        (42, 42),
        (None, 0),
    ],
)
def test_parse_cn_number_and_percent(raw: object, expected: int) -> None:
    assert parse_cn_number(raw) == expected  # type: ignore[arg-type]
    assert parse_cn_percent("34.54%") == 34.54
    assert parse_cn_percent("-") is None


# ---------------------------------------------------------------------------
# 1. Default Safety & Zero-Episode-Number Iron Rule
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_default_safety_mode_and_confirm_publish_gate(
    test_config: AppConfig,
    test_storage: CreatorStorage,
    sample_media_files: dict[str, str],
) -> None:
    # Default mode MUST be "review" and confirm_publish MUST be False
    default_payload = PublishPayload(platform="bilibili", title="测试标题")
    assert default_payload.mode == "review"
    assert default_payload.confirm_publish is False
    assert enforce_publish_safety(default_payload) == []

    bm = MockBrowserManager(test_config)
    for platform in ALL_PLATFORMS:
        unsafe = PublishPayload(
            platform=platform,
            video_path=sample_media_files["video"],
            title="并发模型与异步调度",
            short_title="Python异步并发实战",
            description="测试描述",
            tags=["异步编程", "专题解析"],
            mode="publish",
            confirm_publish=False,
        )
        adapter = get_adapter(platform, bm, test_config)

        # Validation MUST emit error
        issues = adapter.validate_payload(unsafe)
        assert any(i.level == "error" and i.field == "confirm_publish" for i in issues), (
            f"{platform} validate_payload did not block mode='publish' without confirm_publish=True"
        )

        # Direct adapter.publish MUST refuse to publish (and never touch browser!)
        direct_res = await adapter.publish(unsafe, dry_run=False)
        assert direct_res.status == "error", f"{platform} direct publish failed to block unsafe publish"
        assert bm.open_calls == [], f"{platform} opened browser despite unsafe publish guard!"

        # Router _dispatch_single_publish MUST also refuse
        router_res = await _dispatch_single_publish(
            unsafe,
            browser=bm,  # type: ignore[arg-type]
            config=test_config,
            storage=test_storage,
            dry_run=False,
        )
        assert router_res.status == "error"
        assert bm.open_calls == []


@pytest.mark.parametrize(
    "leaky_title",
    [
        "EP.01 异步编程作文拆解",
        "EP.01异步编程作文拆解",
        "示例EP.01高并发",
        "第19期：Python异步并发实战",
        "长片06 分布式系统演进",
        "接上一期继续讲事件循环",
    ],
)
def test_zero_episode_number_rule_warnings(leaky_title: str) -> None:
    issues = check_zero_episode_number_rule(leaky_title, field="title", series="long_form")
    assert len(issues) >= 1, f"Failed to warn on episode number leak: {leaky_title!r}"
    assert issues[0].level == "warning"


def test_zero_episode_number_clean_title_has_no_warning() -> None:
    clean = "异步编程专题“高并发”！协程×事件循环：别再串行等待IO了"
    assert check_zero_episode_number_rule(clean, field="title") == []
    # Alphanumeric word ending in 'EP' followed by digits (e.g. STEP01) must not false-positive
    assert check_zero_episode_number_rule("STEP01 技术方法论", field="title") == []


# ---------------------------------------------------------------------------
# 2. Bilibili Iron Rules
# ---------------------------------------------------------------------------


def test_bilibili_iron_rules_validation_and_helpers(
    test_config: AppConfig,
    sample_media_files: dict[str, str],
) -> None:
    adapter = BilibiliAdapter(MockBrowserManager(test_config), test_config)

    # Valid payload with 80-char title, 10 tags, workspace partition format, 7-act chapters
    valid = PublishPayload(
        platform="bilibili",
        video_path=sample_media_files["video"],
        cover_path=sample_media_files["cover"],
        title="一" * 80,
        description="深度长片简介",
        tags=[f"标签{i}" for i in range(10)],
        partition="知识 → 人文历史（或 校园学习）",
        chapters=_seven_chapters(),
        series="long_form",
        duration_seconds=2346,
    )
    issues = adapter.validate_payload(valid)
    assert [i for i in issues if i.level == "error"] == []

    # Title > 80 -> error
    too_long_title = valid.model_copy(update={"title": "一" * 81})
    assert any(i.level == "error" and i.field == "title" for i in adapter.validate_payload(too_long_title))

    # Tags > 10 -> error
    too_many_tags = valid.model_copy(update={"tags": [f"标签{i}" for i in range(11)]})
    assert any(i.level == "error" and i.field == "tags" for i in adapter.validate_payload(too_many_tags))

    # Single tag > 20 chars -> error
    long_tag = valid.model_copy(update={"tags": ["超" * 21]})
    assert any(i.level == "error" and i.field == "tags" for i in adapter.validate_payload(long_tag))

    # Partition mapping checks
    assert resolve_bilibili_partition(None).tid == 228  # type: ignore[union-attr]
    assert resolve_bilibili_partition("知识 -> 人文历史").tid == 228  # type: ignore[union-attr]
    assert resolve_bilibili_partition("知识 → 人文历史（或 校园学习）").tid == 228  # type: ignore[union-attr]
    assert resolve_bilibili_partition("校园学习").tid == 208  # type: ignore[union-attr]
    assert resolve_bilibili_partition(None, series="science_lab").tid == 201  # type: ignore[union-attr]
    assert resolve_bilibili_partition("不存在的玄学分区") is None
    bad_part = valid.model_copy(update={"partition": "不存在的玄学分区"})
    assert any(i.level == "error" and i.field == "partition" for i in adapter.validate_payload(bad_part))

    # Chapters: >10 error, auto-append 7-act timestamps without duplicating
    eleven_chapters = [ChapterItem(timestamp=f"{i:02d}:00", seconds=i * 60, title=f"第{i}幕") for i in range(11)]
    assert any(
        i.level == "error" and i.field == "chapters"
        for i in adapter.validate_payload(valid.model_copy(update={"chapters": eleven_chapters}))
    )

    desc_with_ts, appended = build_description_with_chapters("普通简介", _seven_chapters())
    assert appended is True
    assert "【全片 7 幕空降时间戳】" in desc_with_ts
    assert "00:00 第一幕" in desc_with_ts
    assert "33:18 第七幕" in desc_with_ts

    # Idempotent if description already contains timestamps
    desc_again, appended_again = build_description_with_chapters(desc_with_ts, _seven_chapters())
    assert appended_again is False
    assert desc_again == desc_with_ts

    # BV <-> AV roundtrip & WBI signing
    test_aid = 170001
    bvid = av2bv(test_aid)
    assert bvid.startswith("BV1") and len(bvid) == 12
    assert bv2av(bvid) == test_aid
    signed = sign_wbi_params({"oid": test_aid, "type": 1}, "7cd084941338484aae1ad9425b84077c", "4932caff0ff746eab6f01bf08b70ac45", wts=1700000000)
    assert signed["wts"] == "1700000000"
    assert len(signed["w_rid"]) == 32


# ---------------------------------------------------------------------------
# 3. Douyin Iron Rules
# ---------------------------------------------------------------------------


def test_douyin_iron_rules_title_spaced_hashtags_and_chapters(
    test_config: AppConfig,
    sample_media_files: dict[str, str],
) -> None:
    adapter = DouyinAdapter(MockBrowserManager(test_config), test_config)

    # Trailing space after EVERY #tag
    formatted = format_douyin_hashtags(["#异步编程", "专题解析", "高中写作"])
    assert formatted == "#异步编程 #专题解析 #高中写作 "
    assert formatted.endswith(" ")
    assert format_hashtags(["a", "b"], max_count=5, trailing_space=True) == "#a #b "

    composed = compose_douyin_description("正文内容", ["异步编程", "专题解析"])
    assert composed.endswith("#异步编程 #专题解析 ")

    # Valid Douyin payload: 30-char title, 5 tags, 20 chapters
    twenty_chapters = [
        ChapterItem(timestamp=f"{i:02d}:00", seconds=i * 60, title=f"第{i + 1}幕")
        for i in range(20)
    ]
    valid = PublishPayload(
        platform="douyin",
        video_path=sample_media_files["video"],
        title="一" * 30,
        description="正文内容",
        tags=["异步编程", "专题解析", "工程实践", "并发模型", "性能调优"],
        chapters=twenty_chapters,
        duration_seconds=1800,
    )
    assert [i for i in adapter.validate_payload(valid) if i.level == "error"] == []

    # Title > 30 -> error
    bad_title = valid.model_copy(update={"title": "一" * 31})
    assert any(i.level == "error" and i.field == "title" for i in adapter.validate_payload(bad_title))

    # Tags > 5 -> error
    bad_tags = valid.model_copy(update={"tags": ["t1", "t2", "t3", "t4", "t5", "t6"]})
    assert any(i.level == "error" and i.field == "tags" for i in adapter.validate_payload(bad_tags))

    # Chapters > 20 -> error
    twenty_one = twenty_chapters + [ChapterItem(timestamp="20:00", seconds=1200, title="第21幕")]
    bad_chaps = valid.model_copy(update={"chapters": twenty_one})
    assert any(i.level == "error" and i.field == "chapters" for i in adapter.validate_payload(bad_chaps))

    # Chapters spacing (<5s) planning skips too-close entries cleanly
    planned, skipped_gap, capped = plan_douyin_chapters(
        [
            ChapterItem(timestamp="00:10", seconds=10, title="开场"),
            ChapterItem(timestamp="00:12", seconds=12, title="太近了"),
            ChapterItem(timestamp="00:25", seconds=25, title="第二幕"),
        ]
    )
    assert len(planned) == 2
    assert skipped_gap == 1
    assert capped is False


# ---------------------------------------------------------------------------
# 4. Xiaohongshu Iron Rules
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_xiaohongshu_iron_rules_title_and_video_only(
    test_config: AppConfig,
    sample_media_files: dict[str, str],
) -> None:
    bm = MockBrowserManager(test_config)
    adapter = XiaohongshuAdapter(bm, test_config)

    # Valid video note with exact 20-char title (including EP.01 real title length check)
    valid_video = PublishPayload(
        platform="xiaohongshu",
        video_path=sample_media_files["video"],
        title="异步编程“高并发”！别写42分套话了🏛️",  # 20 chars
        description="用古典木刻动画拆透异步编程作文。",
        tags=["异步编程", "专题解析", "高中写作"],
    )
    assert len(valid_video.title) <= 20
    assert [i for i in adapter.validate_payload(valid_video) if i.level == "error"] == []

    # Title > 20 chars -> error
    long_title = valid_video.model_copy(update={"title": "一" * 21})
    assert any(i.level == "error" and i.field == "title" for i in adapter.validate_payload(long_title))

    # Image-only payload WITHOUT allow_image_note=True MUST BE REJECTED!
    image_only = PublishPayload(
        platform="xiaohongshu",
        video_path=None,
        image_paths=[sample_media_files["image"]],
        title="异步编程图文卡片",
        description="图文正文",
    )
    img_issues = adapter.validate_payload(image_only)
    assert any(i.level == "error" and i.field == "video_path" for i in img_issues)
    pub_res = await adapter.publish(image_only, dry_run=True)
    assert pub_res.status == "error"
    assert bm.open_calls == []

    # Image-only payload WITH allow_image_note=True is permitted (with warning)
    allowed_img = image_only.model_copy(update={"allow_image_note": True})
    allowed_issues = adapter.validate_payload(allowed_img)
    assert [i for i in allowed_issues if i.level == "error"] == []
    assert any(i.level == "warning" and i.field == "allow_image_note" for i in allowed_issues)
    allowed_res = await adapter.publish(allowed_img, dry_run=True)
    assert allowed_res.status == "ready_for_review"


# ---------------------------------------------------------------------------
# 5. WeChat Channels Iron Rules
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_wechat_channels_short_title_and_auto_skip_long_videos(
    test_config: AppConfig,
    sample_media_files: dict[str, str],
) -> None:
    bm = MockBrowserManager(test_config)
    adapter = WeChatChannelsAdapter(bm, test_config)

    # Short title sanitation & 6-16 char bounds
    assert sanitize_short_title("异步编程！“高并发”：破题？") == "异步编程“高并发”:破题?" or "异步编程" in sanitize_short_title("异步编程！“高并发”：破题？")
    valid = PublishPayload(
        platform="wechat_channels",
        video_path=sample_media_files["video"],
        short_title="Python异步并发实战破题",  # 9 chars
        description="5分钟拆解异步编程语言诗意题",
        tags=["异步编程", "专题解析"],
        series="deep_dive",
        duration_seconds=311.0,
    )
    assert [i for i in adapter.validate_payload(valid) if i.level == "error"] == []

    # Short title < 6 chars -> error
    too_short = valid.model_copy(update={"short_title": "高并发吗呀"})  # 5 chars
    assert any(i.level == "error" and i.field == "short_title" for i in adapter.validate_payload(too_short))

    # Short title > 16 chars -> error
    too_long = valid.model_copy(update={"short_title": "一" * 17})
    assert any(i.level == "error" and i.field == "short_title" for i in adapter.validate_payload(too_long))

    # Boundary 6 and 16 -> valid
    assert [i for i in adapter.validate_payload(valid.model_copy(update={"short_title": "一" * 6})) if i.level == "error"] == []
    assert [i for i in adapter.validate_payload(valid.model_copy(update={"short_title": "一" * 16})) if i.level == "error"] == []

    # AUTO-SKIP: long_form series (even if duration <= 900)
    portrait_payload = valid.model_copy(update={"series": "long_form", "duration_seconds": 600.0})
    portrait_issues = adapter.validate_payload(portrait_payload)
    assert any(i.level == "warning" and "跳过" in i.message for i in portrait_issues)
    portrait_res = await adapter.publish(portrait_payload, dry_run=False)
    assert portrait_res.status == "skipped"
    assert portrait_res.message == AUTO_SKIP_LONG_VIDEO_MESSAGE
    assert bm.open_calls == []

    # AUTO-SKIP: duration_seconds > 900 (even on non-portrait series)
    long_payload = valid.model_copy(update={"series": "deep_dive", "duration_seconds": 901.0})
    long_res = await adapter.publish(long_payload, dry_run=False)
    assert long_res.status == "skipped"
    assert bm.open_calls == []

    # Boundary duration_seconds == 900 -> NOT skipped
    boundary_res = await adapter.publish(valid.model_copy(update={"duration_seconds": 900.0}), dry_run=True)
    assert boundary_res.status == "ready_for_review"

    # Override force_long_video=True -> NOT skipped!
    forced = portrait_payload.model_copy(update={"duration_seconds": 2358.0, "force_long_video": True})
    forced_res = await adapter.publish(forced, dry_run=True)
    assert forced_res.status == "ready_for_review"
    assert not any("跳过" in i.message for i in forced_res.validation_issues)


# ---------------------------------------------------------------------------
# 6. Round-2 Speedup & Hotfix Preservation Regression Tests
# ---------------------------------------------------------------------------


def test_payload_upload_cover_and_should_wait_upload_complete_defaults() -> None:
    review_p = PublishPayload(platform="bilibili", title="测试")
    assert review_p.upload_cover is False
    assert review_p.wait_for_upload_complete is None
    assert review_p.should_wait_upload_complete is False

    draft_p = PublishPayload(platform="bilibili", title="测试", mode="draft")
    assert draft_p.should_wait_upload_complete is True

    pub_p = PublishPayload(platform="bilibili", title="测试", mode="publish", confirm_publish=True)
    assert pub_p.should_wait_upload_complete is True

    # Explicit overrides win
    assert PublishPayload(platform="douyin", mode="review", wait_for_upload_complete=True).should_wait_upload_complete is True
    assert PublishPayload(platform="douyin", mode="draft", wait_for_upload_complete=False).should_wait_upload_complete is False


@pytest.mark.asyncio
async def test_find_first_locator_uses_single_combined_or_wait() -> None:
    """Verify Playwright .or_() combined locator triggers exactly ONE wait_for call (never N serial waits)."""
    wait_calls: list[tuple[str, int]] = []

    class _OrLocator:
        def __init__(self, selectors: tuple[str, ...], visible_set: set[str]) -> None:
            self.selectors = selectors
            self.visible_set = visible_set

        def or_(self, other: _OrLocator) -> _OrLocator:
            return _OrLocator(self.selectors + other.selectors, self.visible_set)

        def filter(self, *, visible: bool = True) -> _OrLocator:
            _ = visible
            return self

        @property
        def first(self) -> _OrLocator:
            return self

        async def wait_for(self, *, state: str = "visible", timeout: int = 5000) -> None:
            _ = state
            wait_calls.append(("|".join(self.selectors), timeout))
            if not any(s in self.visible_set for s in self.selectors):
                raise TimeoutError("none visible")

        async def count(self) -> int:
            return 1 if any(s in self.visible_set for s in self.selectors) else 0

        async def is_visible(self) -> bool:
            return any(s in self.visible_set for s in self.selectors)

    class _OrScope:
        def __init__(self, visible_set: set[str]) -> None:
            self.visible_set = visible_set

        def locator(self, sel: str) -> _OrLocator:
            return _OrLocator((sel,), self.visible_set)

    selectors = ("sel_miss_1", "sel_miss_2", "sel_miss_3", "sel_miss_4", "sel_hit_5")
    hit = await find_first_locator(_OrScope({"sel_hit_5"}), selectors, timeout_ms=4000, state="visible")
    assert hit is not None
    assert hit[1] == "sel_hit_5"
    # Critically: ONLY ONE wait_for call was issued on the combined .or_() locator!
    assert len(wait_calls) == 1
    assert wait_calls[0][1] == 4000


@pytest.mark.asyncio
async def test_set_input_files_cdp_safe_falls_back_over_50mb(sample_media_files: dict[str, str]) -> None:
    """Verify >50MB Playwright CDP error triggers raw CDP DOM.setFileInputFiles hotfix cleanly."""
    from tests.conftest import MockPage

    page = MockPage(url="https://channels.weixin.qq.com/platform/post/create", fail_50mb_upload=True)
    locator = page.locator("input[type='file']").first
    await set_input_files_cdp_safe(page, locator, sample_media_files["video"])

    assert len(page.context.cdp_sessions) == 1
    session = page.context.cdp_sessions[0]
    assert session.detached is True
    methods = [m for m, _ in session.commands]
    assert "Runtime.evaluate" in methods
    assert "DOM.setFileInputFiles" in methods
    dom_cmd = next(params for m, params in session.commands if m == "DOM.setFileInputFiles")
    assert dom_cmd["files"] == [str(Path(sample_media_files["video"]).resolve())]


@pytest.mark.asyncio
async def test_browser_manager_persistent_to_cdp_hotfix_and_concurrent_4tab_lock(
    test_config: AppConfig,
) -> None:
    """Verify BOTH BrowserManager hotfix (persistent -> CDP switch) AND 4-tab parallel concurrency safety."""
    bm = BrowserManager(test_config)
    closed_persistent = False
    created_tabs: list[Any] = []
    active_gotos = 0
    max_concurrent_gotos = 0

    class _FakePage:
        def __init__(self) -> None:
            self.url = "about:blank"

        def is_closed(self) -> bool:
            return False

        async def bring_to_front(self) -> None:
            return None

        async def goto(self, url: str, wait_until: str = "domcontentloaded", timeout: int = 30000) -> None:
            nonlocal active_gotos, max_concurrent_gotos
            _ = (wait_until, timeout)
            active_gotos += 1
            max_concurrent_gotos = max(max_concurrent_gotos, active_gotos)
            await asyncio.sleep(0.05)
            self.url = url
            active_gotos -= 1

    class _FakePersistentCtx:
        def __init__(self) -> None:
            self.pages: list[Any] = []

        async def close(self) -> None:
            nonlocal closed_persistent
            closed_persistent = True

    class _FakeCdpCtx:
        def __init__(self) -> None:
            self.pages: list[Any] = []

        async def new_page(self) -> _FakePage:
            p = _FakePage()
            self.pages.append(p)
            created_tabs.append(p)
            return p

    class _FakeCdpBrowser:
        def __init__(self, ctx: _FakeCdpCtx) -> None:
            self.contexts = [ctx]

        def is_connected(self) -> bool:
            return True

    cdp_ctx = _FakeCdpCtx()
    cdp_browser = _FakeCdpBrowser(cdp_ctx)

    class _FakeChromium:
        async def connect_over_cdp(self, url: str) -> _FakeCdpBrowser:
            assert "9322" in url
            return cdp_browser

    class _FakePw:
        chromium = _FakeChromium()

    # Seed a cached persistent context, then simulate user launching CDP on port 9322!
    bm._contexts["main"] = _FakePersistentCtx()  # type: ignore[assignment]
    bm._connection_modes["main"] = "persistent"
    bm._playwright = _FakePw()  # type: ignore[assignment]

    async def _cdp_ready(port: int, host: str = "127.0.0.1") -> bool:
        _ = host
        return port == 9322

    bm.is_cdp_available = _cdp_ready  # type: ignore[method-assign]

    # 4 concurrent platform calls on the same account MUST switch to CDP once, open 4 distinct tabs, and goto concurrently!
    targets = [
        ("member.bilibili.com", "https://member.bilibili.com/platform/upload/video/frame"),
        ("creator.douyin.com", "https://creator.douyin.com/creator-micro/content/upload"),
        ("creator.xiaohongshu.com", "https://creator.xiaohongshu.com/publish/publish?from=menu&target=video"),
        ("channels.weixin.qq.com", "https://channels.weixin.qq.com/platform/post/create"),
    ]
    pages = await asyncio.gather(
        *[
            bm.get_or_open_page(account="main", url_substring=sub, open_url=url)
            for sub, url in targets
        ]
    )

    assert closed_persistent is True
    assert bm.get_connection_mode("main") == "cdp"
    assert len(created_tabs) == 4
    assert len({id(p) for p in pages}) == 4
    assert {p.url for p in pages} == {url for _, url in targets}
    # Lock was released BEFORE page.goto(), so navigations genuinely overlapped concurrently!
    assert max_concurrent_gotos >= 2
