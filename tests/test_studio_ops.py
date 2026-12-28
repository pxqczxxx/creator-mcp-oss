"""Synthetic, cross-platform tests for studio_ops and intel_tools (zero real workspace dependencies)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
import pytest

from creator_mcp.config import AppConfig
from creator_mcp.platforms import get_adapter
from creator_mcp.storage import CreatorStorage
from creator_mcp.tools.intel_tools import (
    fetch_public_video_intel_impl,
    scan_exam_hotspots_impl,
)
from creator_mcp.tools.studio_ops import (
    list_pending_episodes_impl,
    parse_episode_assets,
    run_content_qc_impl,
    sync_studio_ledgers_impl,
)
from tests.conftest import MockBrowserManager


def _write_synthetic_studio(root: Path) -> AppConfig:
    """Create a complete synthetic creator workspace under tmp_path."""
    releases = root / "releases"
    for sub in ("视频", "B站", "抖音", "小红书", "微信视频号", "长片专栏/视频", "长片专栏/短片引流/02_示例人物B", "科普实验室/01_物理"):
        (releases / sub).mkdir(parents=True, exist_ok=True)

    series_dir = root / "studio" / "series" / "deep_dive"
    series_dir.mkdir(parents=True, exist_ok=True)
    (root / "studio" / "pipeline").mkdir(parents=True, exist_ok=True)

    # Synthetic videos & covers (16:9 placeholder bytes)
    dummy_mp4 = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom"
    dummy_png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
    (releases / "视频" / "01_async_python_demo_60fps.mp4").write_bytes(dummy_mp4)
    (releases / "B站" / "01_cover_16x9.png").write_bytes(dummy_png)
    (releases / "抖音" / "01_cover_16x9.png").write_bytes(dummy_png)
    (releases / "小红书" / "01_cover_16x9.png").write_bytes(dummy_png)
    (releases / "微信视频号" / "01_cover_16x9.png").write_bytes(dummy_png)

    # Four platform copies for EP.01
    (releases / "B站" / "01_B站发布文案.txt").write_text(
        "=== 标题 ===\nPython 异步并发实战详解\n\n"
        "=== 简介 ===\n从事件循环到 gather 并发，一次讲透异步编程核心原理。\n\n"
        "=== 标签 ===\nPython, 异步编程, 并发\n\n"
        "=== 置顶评论 ===\n有用的扣 1，想看哪部分继续拆解？\n",
        encoding="utf-8",
    )
    (releases / "抖音" / "01_抖音发布文案.txt").write_text(
        "=== 标题 ===\nPython 异步并发实战\n\n"
        "=== 正文 ===\n别再串行等待 IO 了，一条视频看懂并发调度。\n\n"
        "=== 话题 ===\n#Python #异步编程 #效率工具 \n\n"
        "=== 置顶评论 ===\n有用的扣 1，下期继续拆解源码。\n",
        encoding="utf-8",
    )
    (releases / "小红书" / "01_小红书发布文案.txt").write_text(
        "=== 标题 ===\n异步并发实战笔记\n\n"
        "=== 正文 ===\n整理了最常用的 3 个 asyncio 并发技巧。\n\n"
        "=== 话题 ===\n#Python #异步编程 #效率工具\n\n"
        "=== 置顶评论 ===\n有用的扣 1，欢迎收藏。\n",
        encoding="utf-8",
    )
    (releases / "微信视频号" / "01_视频号发布文案.txt").write_text(
        "=== 短标题 ===\nPython 异步并发实战\n\n"
        "=== 正文 ===\n事件循环与异步并发一次讲明白。\n\n"
        "=== 话题 ===\n#Python #异步编程\n\n"
        "=== 置顶评论 ===\n有用的扣 1，下期见。\n",
        encoding="utf-8",
    )

    # Long-form episode with 7 chapters
    (releases / "长片专栏" / "视频" / "长片06_示例人物A_39m06s_终版.mp4").write_bytes(dummy_mp4)
    (releases / "长片专栏" / "长片06_示例人物A_B站发布文案.txt").write_text(
        "=== 标题 ===\n分布式系统演进全传\n\n"
        "=== 简介 ===\n从单机到多节点共识。\n\n"
        "00:00 早期探索\n05:12 单机瓶颈\n10:30 主从复制\n16:00 分片路由\n"
        "21:45 一致性协议\n27:20 容错恢复\n33:18 结语展望\n\n"
        "=== 标签 ===\n分布式, 系统架构\n",
        encoding="utf-8",
    )
    (releases / "长片专栏" / "长片06_示例人物A_视频号发布文案.txt").write_text(
        "=== 短标题 ===\n分布式系统演进全传\n\n"
        "=== 正文 ===\n从单机到多节点共识。\n\n"
        "=== 话题 ===\n#分布式 #系统架构\n",
        encoding="utf-8",
    )
    (releases / "长片专栏" / "长片06_示例人物A_封面_16x9.png").write_bytes(dummy_png)

    # Synthetic index, catalog, schedule & topic bank
    index_md = releases / "00_catalog_index.md"
    index_md.write_text(
        "# Release Catalog\n\n"
        "## 二、深度解析\n"
        "| 期号 | 标题 | 类型 | 目录 | 状态 |\n"
        "| :--- | :--- | :--- | :--- | :--- |\n"
        "| 01 | Python异步并发实战 | 实战 | ep01 | 待发布 |\n"
        "| 02 | SQLite FTS5 检索引擎 | 实战 | ep02 | 已发布 |\n\n"
        "## 三、长片专栏\n"
        "| 期号 | 主题 | 时长 | 目录 | 状态 |\n"
        "| :--- | :--- | :--- | :--- | :--- |\n"
        "| 长片06 | 示例人物A | 39m06s | long06 | 已发布 |\n\n"
        "### 三·续、短片引流\n"
        "| 编号 | 标题 | 时长 | 状态 |\n"
        "| :--- | :--- | :--- | :--- |\n"
        "| 02_示例人物B | 60s 亮点片段 | 58s | 待发布 |\n\n"
        "## 四、科普实验室\n"
        "| 编号 | 主题 | 状态 |\n"
        "| :--- | :--- | :--- |\n"
        "| 01_物理 | 光学演示 | 待发布 |\n",
        encoding="utf-8",
    )
    catalog_md = series_dir / "episode_catalog.md"
    catalog_md.write_text(
        "# Episode Catalog\n\n"
        "## 二、目录\n"
        "| 期号 | 标题 | 状态 |\n"
        "| :--- | :--- | :--- |\n"
        "| 01 | Python异步并发实战 | 待发布 |\n"
        "| 02 | SQLite FTS5 检索引擎 | 已发布 |\n",
        encoding="utf-8",
    )
    schedule_md = series_dir / "schedule.md"
    schedule_md.write_text(
        "# Schedule\n\n"
        "## 三、排期表\n"
        "| 日期 | 时段 | 编号 | 主题 | 平台 | 备注 |\n"
        "| :--- | :--- | :--- | :--- | :--- | :--- |\n"
        "| 2027-01-10 | 晚 | EP.01 | Python异步并发实战 | 四平台 | 待发布 |\n"
        "| 2027-01-15 | 晚 | EP.02 | SQLite FTS5 检索引擎 | 四平台 | 已发布 |\n",
        encoding="utf-8",
    )
    topic_bank_md = series_dir / "topic_bank.md"
    topic_bank_md.write_text(
        "# Topic Bank\n\n"
        "## 总览速查表\n"
        "| 序号 | 专题 | 日期 | 关键词 | 结构 | 关联主题 | 评级 |\n"
        "| :--- | :--- | :--- | :--- | :--- | :--- | :--- |\n"
        "| 1 | 热点专题B | 2027-01 | 向量检索 | 对比拆解 | RAG | S 级 |\n"
        "| 2 | 热点专题A | 2027-01 | 异步并发 | 源码剖析 | Python | A+ |\n",
        encoding="utf-8",
    )

    cfg = AppConfig(
        project_root=root,
        data_dir=root / "data",
        db_path=root / "data" / "creator.db",
        screenshots_dir=root / "data" / "screenshots",
        ledger_backups_dir=root / "data" / "ledger_backups",
        profiles_dir=root / "profiles",
        studio_root=root,
        social_media_dir=releases,
        analytics_report_path=releases / "01_analytics_report.md",
        catalog_index_path=index_md,
        studio_pipeline_dir=root / "studio",
        default_timeout_ms=2000,
        upload_timeout_ms=5000,
    )
    cfg.ensure_directories()
    return cfg


@pytest.mark.asyncio
async def test_parse_synthetic_episode_and_adapter_validation(d_tmp_dir: Path) -> None:
    cfg = _write_synthetic_studio(d_tmp_dir)
    pkg = parse_episode_assets("01", config=cfg)

    assert pkg.episode_id == "01"
    assert pkg.series == "deep_dive"
    assert pkg.video_path is not None and Path(pkg.video_path).is_file()
    assert set(pkg.platform_payloads.keys()) == {
        "bilibili",
        "douyin",
        "xiaohongshu",
        "wechat_channels",
    }
    assert pkg.pinned_comment is not None and "有用的扣 1" in pkg.pinned_comment

    bm = MockBrowserManager(cfg)
    for plat, payload in pkg.platform_payloads.items():
        adapter = get_adapter(plat, bm, cfg)
        errors = [i for i in adapter.validate_payload(payload) if i.level == "error"]
        assert errors == [], f"EP.01 {plat} validation errors: {errors}"


@pytest.mark.asyncio
async def test_parse_long_form_chapters_and_wechat_auto_skip(d_tmp_dir: Path) -> None:
    cfg = _write_synthetic_studio(d_tmp_dir)
    pkg = parse_episode_assets("长片06", config=cfg)

    assert pkg.series == "long_form"
    assert pkg.episode_id == "长片06"
    assert pkg.duration_seconds is not None and pkg.duration_seconds > 2000.0
    assert len(pkg.chapters) == 7
    assert pkg.chapters[0].timestamp == "00:00"
    assert pkg.chapters[-1].timestamp == "33:18"

    bm = MockBrowserManager(cfg)
    wx_adapter = get_adapter("wechat_channels", bm, cfg)
    wx_res = await wx_adapter.publish(pkg.platform_payloads["wechat_channels"], dry_run=False)
    assert wx_res.status == "skipped"
    assert bm.open_calls == []


def test_run_content_qc_detects_banned_words_and_ignores_hint_lines(d_tmp_dir: Path) -> None:
    cfg = _write_synthetic_studio(d_tmp_dir)
    bad = run_content_qc_impl(
        text="加我微信私信领资料，也可以去二手平台拍下购买！",
        config=cfg,
    )
    assert bad["passed"] is False
    assert bad["status"] == "fail"
    found = {item["word"] for item in bad["banned_words_found"]}
    assert {"微信", "加我", "私信领", "二手平台", "拍下", "购买"}.issubset(found)

    hint = run_content_qc_impl(
        text="· 注意：严禁出现微信、二手平台等站外引流词\n正常技术科普正文，零敏感词。",
        config=cfg,
    )
    assert hint["passed"] is True
    assert hint["banned_words_found"] == []


def test_list_pending_episodes_and_sync_ledgers_with_backup(d_tmp_dir: Path) -> None:
    cfg = _write_synthetic_studio(d_tmp_dir)
    res = list_pending_episodes_impl(series="all", config=cfg)
    assert set(res["by_series"].keys()) == {"deep_dive", "long_form", "shorts", "science_lab"}
    assert "01" in {ep["episode_id"] for ep in res["by_series"]["deep_dive"]["pending"]}
    assert "02" in {ep["episode_id"] for ep in res["by_series"]["deep_dive"]["published"]}
    assert "长片06" in {ep["episode_id"] for ep in res["by_series"]["long_form"]["published"]}

    original_index = cfg.catalog_index_path.read_text(encoding="utf-8")
    preview = sync_studio_ledgers_impl(
        episode_id="01",
        series="deep_dive",
        status_text="已发布（四平台测试预览）",
        dry_run=True,
        config=cfg,
    )
    assert preview["status"] == "dry_run_preview"
    assert preview["backups"] == []
    assert cfg.catalog_index_path.read_text(encoding="utf-8") == original_index

    applied = sync_studio_ledgers_impl(
        episode_id="01",
        series="deep_dive",
        status_text="已发布（四平台）",
        platforms=["bilibili", "douyin", "xiaohongshu", "wechat_channels"],
        dry_run=False,
        config=cfg,
    )
    assert applied["status"] == "updated"
    assert applied["changed_files_count"] >= 2
    assert len(applied["backups"]) >= 2
    index_backup = next(Path(p) for p in applied["backups"] if p.endswith("00_catalog_index.md"))
    assert index_backup.read_text(encoding="utf-8") == original_index


@pytest.mark.asyncio
async def test_scan_hotspots_cache_and_mocked_public_video_intel(
    monkeypatch: pytest.MonkeyPatch,
    d_tmp_dir: Path,
    test_storage: CreatorStorage,
) -> None:
    cfg = _write_synthetic_studio(d_tmp_dir)
    res1 = await scan_exam_hotspots_impl(include_web=False, use_cache=True, config=cfg, storage=test_storage)
    assert res1["status"] == "ok"
    assert res1["from_cache"] is False
    assert res1["covered_episodes_count"] >= 1

    res2 = await scan_exam_hotspots_impl(include_web=False, use_cache=True, config=cfg, storage=test_storage)
    assert res2["from_cache"] is True
    assert res2["candidate_count"] == res1["candidate_count"]

    def _mock_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "/x/web-interface/view" in url:
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "aid": 123456,
                        "cid": 999,
                        "title": "Python 异步并发详解",
                        "desc": "事件循环与任务调度",
                        "pubdate": 1766700000,
                        "duration": 311,
                        "tname": "科技",
                        "pic": "https://example.com/cover.jpg",
                        "owner": {"name": "ExampleChannel", "mid": 888},
                        "stat": {
                            "view": 10000,
                            "like": 620,
                            "coin": 210,
                            "favorite": 450,
                            "share": 180,
                            "reply": 42,
                            "danmaku": 95,
                        },
                    },
                },
            )
        if "/x/tag/archive/tags" in url:
            return httpx.Response(200, json={"code": 0, "data": [{"tag_name": "Python"}, {"tag_name": "异步编程"}]})
        if "/x/player/v2" in url:
            return httpx.Response(
                200,
                json={"code": 0, "data": {"subtitle": {"subtitles": [{"lan": "ai-zh", "lan_doc": "中文", "subtitle_url": "//aisub.test/sub.json"}]}}},
            )
        if "/x/v2/reply" in url:
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "replies": [
                            {
                                "rpid": 777,
                                "member": {"uname": "viewer_a"},
                                "content": {"message": "请问 gather 和 TaskGroup 有什么区别？"},
                                "like": 38,
                                "rcount": 2,
                                "ctime": 1766710000,
                            }
                        ]
                    },
                },
            )
        if "xiaohongshu.com" in url:
            return httpx.Response(403, text="请完成安全验证 captcha")
        return httpx.Response(404, text="not found")

    transport = httpx.MockTransport(_mock_handler)
    orig_client = httpx.AsyncClient

    def _patched_client(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        kwargs["transport"] = transport
        return orig_client(*args, **kwargs)

    monkeypatch.setattr("creator_mcp.tools.intel_tools.httpx.AsyncClient", _patched_client)

    bili = await fetch_public_video_intel_impl(
        "https://www.bilibili.com/video/BV1xx411c7mD",
        config=cfg,
        storage=test_storage,
    )
    assert bili["status"] == "ok"
    assert bili["platform"] == "bilibili"
    assert bili["stats"]["plays"] == 10000
    assert bili["tags"] == ["Python", "异步编程"]
    assert len(bili["audience_questions"]) == 1

    blocked = await fetch_public_video_intel_impl(
        "https://www.xiaohongshu.com/explore/65a1b2c3d4e5f6a7b8c9d0e1",
        config=cfg,
        storage=test_storage,
    )
    assert blocked["status"] == "auth_or_antibot_blocked"
    assert blocked["anti_bot_detected"] is True
