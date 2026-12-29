"""Real stdio MCP protocol end-to-end tests using synthetic workspace fixtures."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

import pytest
from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

from tests.test_studio_ops import _write_synthetic_studio

EXPECTED_TOOLS: set[str] = {
    "check_platform_logins",
    "open_login_browser",
    "manage_accounts",
    "validate_publish_payload",
    "publish_video",
    "publish_multi_platform",
    "publish_episode_pack",
    "fetch_creator_analytics",
    "sync_analytics_report",
    "compare_episode_performance",
    "get_video_comments",
    "post_and_pin_comment",
    "reply_comment",
    "parse_episode_assets",
    "run_content_qc",
    "list_pending_episodes",
    "sync_studio_ledgers",
    "scan_exam_hotspots",
    "fetch_public_video_intel",
}


def _parse_tool_json(call_result: Any) -> dict[str, Any]:
    assert not getattr(call_result, "isError", False), f"MCP tool call returned error: {call_result}"
    if getattr(call_result, "structuredContent", None) and isinstance(call_result.structuredContent, dict):
        return call_result.structuredContent
    texts = [
        getattr(block, "text", "")
        for block in (call_result.content or [])
        if getattr(block, "type", None) == "text"
    ]
    joined = "\n".join(texts).strip()
    assert joined, f"Empty text response from MCP tool: {call_result}"
    return json.loads(joined)


@pytest.mark.asyncio
async def test_mcp_stdio_e2e_synthetic_handshake_and_tools(d_tmp_dir: Path) -> None:
    """Spawn `python -m creator_mcp` over real stdio JSON-RPC against a synthetic workspace."""
    cfg = _write_synthetic_studio(d_tmp_dir)
    sample_video = str(cfg.social_media_dir / "视频" / "01_async_python_demo_60fps.mp4")
    sample_cover = str(cfg.social_media_dir / "小红书" / "01_cover_16x9.png")

    env = dict(os.environ)
    env.update(
        {
            "PYTHONUTF8": "1",
            "CREATOR_MCP_PROJECT_ROOT": str(d_tmp_dir),
            "CREATOR_MCP_DATA_DIR": str(d_tmp_dir / "data"),
            "CREATOR_MCP_PROFILES_DIR": str(d_tmp_dir / "profiles"),
            "CREATOR_MCP_STUDIO_ROOT": str(d_tmp_dir),
        }
    )

    server_params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "creator_mcp"],
        env=env,
        cwd=str(Path(__file__).resolve().parents[1]),
    )

    async with stdio_client(server_params) as (read_stream, write_stream):
        async with ClientSession(read_stream, write_stream) as session:
            init_res = await session.initialize()
            assert init_res.serverInfo.name == "creator-mcp"

            tools_res = await session.list_tools()
            assert {t.name for t in tools_res.tools} == EXPECTED_TOOLS
            for tool in tools_res.tools:
                schema = tool.inputSchema
                assert isinstance(schema, dict) and schema.get("type") == "object"
                props = schema.get("properties", {})
                if tool.name in {"publish_multi_platform", "publish_episode_pack"}:
                    assert props["strategy"]["default"] == "concurrent"
                    assert props["upload_cover"]["default"] is False
                    assert "wait_for_upload_complete" in props
                if tool.name == "publish_video":
                    assert props["upload_cover"]["default"] is False
                    assert "wait_for_upload_complete" in props
                if tool.name == "fetch_creator_analytics":
                    assert props["force_refresh"]["default"] is False

            acc_data = _parse_tool_json(await session.call_tool("manage_accounts", {"action": "list"}))
            ports_by_name = {a["name"]: a["cdp_port"] for a in acc_data["accounts"]}
            assert ports_by_name["main"] == 9322
            assert ports_by_name["secondary"] == 9323

            pending_data = _parse_tool_json(
                await session.call_tool("list_pending_episodes", {"series": "all"})
            )
            assert any(ep["episode_id"] == "01" for ep in pending_data["by_series"]["deep_dive"]["pending"])
            assert any(ep["episode_id"] == "长片06" for ep in pending_data["by_series"]["long_form"]["published"])

            ep_data = _parse_tool_json(
                await session.call_tool("parse_episode_assets", {"episode_id": "01"})
            )
            assert ep_data["episode_id"] == "01"
            assert ep_data["series"] == "deep_dive"
            assert "01_async_python_demo_60fps.mp4" in ep_data["video_path"]
            assert set(ep_data["platform_payloads"].keys()) == {
                "bilibili",
                "douyin",
                "xiaohongshu",
                "wechat_channels",
            }

            # Xiaohongshu rejects image-only note by default
            xhs_bad = _parse_tool_json(
                await session.call_tool(
                    "validate_publish_payload",
                    {
                        "platform": "xiaohongshu",
                        "title": "图文笔记测试示例",
                        "image_paths": [sample_cover],
                    },
                )
            )
            assert xhs_bad["valid"] is False

            # mode="publish" without confirm_publish=True blocked
            unsafe_pub = _parse_tool_json(
                await session.call_tool(
                    "validate_publish_payload",
                    {
                        "platform": "douyin",
                        "title": "Python异步并发实战",
                        "video_path": sample_video,
                        "tags": ["Python", "异步编程"],
                        "mode": "publish",
                        "confirm_publish": False,
                    },
                )
            )
            assert unsafe_pub["valid"] is False
            assert any(err["field"] == "confirm_publish" for err in unsafe_pub["errors"])

            # Long-form auto-skips WeChat Channels in dry_run
            multi_data = _parse_tool_json(
                await session.call_tool(
                    "publish_multi_platform",
                    {
                        "platforms": ["bilibili", "douyin", "xiaohongshu", "wechat_channels"],
                        "title": "分布式系统演进全传",
                        "short_title": "分布式系统演进",
                        "description": "深度长片解析系统架构",
                        "tags": ["分布式", "系统架构"],
                        "video_path": sample_video,
                        "series": "long_form",
                        "duration_seconds": 2346.0,
                        "mode": "review",
                        "dry_run": True,
                    },
                )
            )
            assert multi_data["strategy"] == "concurrent"
            assert multi_data["results"]["bilibili"]["status"] == "ready_for_review"
            assert multi_data["results"]["douyin"]["status"] == "ready_for_review"
            assert multi_data["results"]["xiaohongshu"]["status"] == "ready_for_review"
            assert multi_data["results"]["wechat_channels"]["status"] == "skipped"

            # Dry-run ledger preview
            ledger_preview = _parse_tool_json(
                await session.call_tool(
                    "sync_studio_ledgers",
                    {
                        "episode_id": "01",
                        "series": "deep_dive",
                        "status_text": "已发布（E2E预览）",
                        "dry_run": True,
                    },
                )
            )
            assert ledger_preview["status"] == "dry_run_preview"

            # Offline hotspot radar
            hotspot_data = _parse_tool_json(
                await session.call_tool("scan_exam_hotspots", {"include_web": False})
            )
            assert hotspot_data["status"] == "ok"
            assert hotspot_data["covered_episodes_count"] >= 1

            # Xiaohongshu frontend commenting strictly disabled_for_safety over live MCP
            xhs_cmt_res = _parse_tool_json(
                await session.call_tool(
                    "post_and_pin_comment",
                    {
                        "platform": "xiaohongshu",
                        "video_id": "67a1b2c3d4e5f6a7b8c9d0e1",
                        "text": "有用的扣 1",
                        "pin": True,
                    },
                )
            )
            assert xhs_cmt_res["result"]["ok"] is False
            assert xhs_cmt_res["result"]["status"] == "disabled_for_safety"

            xhs_rep_res = _parse_tool_json(
                await session.call_tool(
                    "reply_comment",
                    {
                        "platform": "xiaohongshu",
                        "video_id": "67a1b2c3d4e5f6a7b8c9d0e1",
                        "comment_id": "cmt_1",
                        "text": "谢谢支持",
                    },
                )
            )
            assert xhs_rep_res["result"]["ok"] is False
            assert xhs_rep_res["result"]["status"] == "disabled_for_safety"
