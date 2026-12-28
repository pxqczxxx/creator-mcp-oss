"""Douyin (抖音) Creator Center adapter for creator-mcp (2026 DOM + XHR accurate).

Targets https://creator.douyin.com/ via Playwright/CDP (plus optional detection/helper
for official `douyin-open-cli` when installed on PATH).

Enforces all Douyin user iron rules:
1. Title <= 30 chars (`short_title` or `title`).
2. Hashtags <= 5 unique tags, EVERY `#话题` followed by a trailing space (` `) so Douyin's
   editor converts them into blue clickable topic chips.
3. Progress-bar chapters (`视频章节` / `添加章节`, up to 20 chapters, >= 5s spacing, 12-char
   UTF-16 title limit with overflow preserved in `章节简介`).
4. Collection (`合集`), custom 16:9 / 3:4 cover upload (avoiding AI-reference input trap),
   optional original/self-declaration and scheduled publish.
5. Default safety: `mode="review"` pauses before clicking `发布` with verification screenshot;
   `mode="draft"` clicks `暂存离开`; `mode="publish"` requires explicit `confirm_publish=True`.
   Never bypasses login QR, SMS 2FA, or slider CAPTCHAs.
6. Analytics (`fetch_analytics`) via live XHR interception + DOM scraping fallback, extracting
   `avg_watch_seconds`, `completion_rate`, and `bounce_2s_rate` (2秒跳出率).
7. Comments & pinning (`list_comments`, `post_comment(..., pin=True)`, `reply_comment`).
"""

from __future__ import annotations

import asyncio
import json
import re
import shutil
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

from creator_mcp.models import (
    AnalyticsRecord,
    ChapterItem,
    CommentItem,
    PlatformName,
    PublishPayload,
    PublishResult,
    ValidationIssue,
)
from creator_mcp.platforms.base import (
    BasePlatformAdapter,
    copy_to_clipboard,
    find_first_locator,
    format_hashtags,
    parse_cn_number,
    parse_cn_percent,
    safe_click,
    safe_fill_text,
    safe_upload_file,
)

# ---------------------------------------------------------------------------
# Douyin platform limits & URLs
# ---------------------------------------------------------------------------

DOUYIN_MAX_TITLE_LEN = 30
DOUYIN_MAX_NOTE_TITLE_LEN = 20
DOUYIN_MAX_DESCRIPTION_LEN = 1000
DOUYIN_MAX_TAGS = 5
DOUYIN_MAX_CHAPTERS = 20
DOUYIN_MAX_CHAPTER_TITLE_LEN = 12
DOUYIN_MAX_CHAPTER_DESC_LEN = 100
DOUYIN_MAX_CHAPTER_ABSTRACT_LEN = 200
DOUYIN_MIN_CHAPTER_GAP_SECONDS = 5
DOUYIN_MAX_IMAGES = 35

DOUYIN_BASE_URL = "https://creator.douyin.com"
DOUYIN_HOME_URL = "https://creator.douyin.com/creator-micro/home"
DOUYIN_UPLOAD_URL = "https://creator.douyin.com/creator-micro/content/upload"
DOUYIN_MANAGE_URL = "https://creator.douyin.com/creator-micro/content/manage"
DOUYIN_DATA_VIDEO_URL = "https://creator.douyin.com/creator-micro/data/stats/video"
DOUYIN_COMMENT_URL = "https://creator.douyin.com/creator-micro/interactive/comment"
DOUYIN_VIDEO_URL_TEMPLATE = "https://www.douyin.com/video/{video_id}"

# ---------------------------------------------------------------------------
# Multi-selector fallback chains (verified against 2026 creator.douyin.com DOM)
# ---------------------------------------------------------------------------

DOUYIN_LOGIN_URL_KEYWORDS: tuple[str, ...] = (
    "login",
    "passport",
    "signin",
    "oauth",
    "sso",
    "qrcode",
)

DOUYIN_LOGIN_SELECTORS: tuple[str, ...] = (
    "text=扫码登录",
    "text=手机号登录",
    "text=我是创作者",
    "text=二维码失效",
    "text=立即登录",
    "text=验证码登录",
    ".login-qrcode",
    "[class*='qrcode-login']",
)

DOUYIN_CAPTCHA_SELECTORS: tuple[str, ...] = (
    ".secsdk-captcha-drag-wrapper",
    ".captcha_verify_container",
    ".captcha-verify-container",
    "[class*='captcha-modal']",
    "iframe[src*='captcha']",
    "iframe[src*='verify']",
    "div.uc-ui-verify_sms-verify_button",
    "input[placeholder*='短信验证码']",
    "text=请完成安全验证",
    "text=向右滑动完成拼图",
    "text=拖动下方滑块",
    "text=获取验证码",
    "text=身份验证",
)

DOUYIN_NICKNAME_SELECTORS: tuple[str, ...] = (
    "[class*='user-name']",
    "[class*='nickname']",
    "[class*='account-name']",
    ".header-right-name",
    "[class*='avatar-name']",
)

VIDEO_UPLOAD_INPUT_SELECTORS: tuple[str, ...] = (
    "input.upload-btn-input",
    "div[class^='container'] input[type='file'][accept*='video']",
    "div[class^='container'] input[accept*='video']",
    "div[class*='upload'] input[type='file'][accept*='video']",
    "div[class*='container'] input[type='file']",
    "input[type='file'][accept*='video']",
    "input[type='file']",
)

IMAGE_UPLOAD_INPUT_SELECTORS: tuple[str, ...] = (
    "div[class^='container'] input[type='file'][accept*='image']",
    "div[class^='container'] input[accept*='image']",
    "input[type='file'][accept*='image']",
)

TITLE_INPUT_SELECTORS: tuple[str, ...] = (
    'input[placeholder*="填写作品标题"]',
    'input[placeholder*="好的作品标题可获得更多浏览"]',
    'input[placeholder*="作品标题"]',
    '.semi-input[placeholder*="标题"]',
    'input[placeholder*="标题"]',
)

DESCRIPTION_EDITOR_SELECTORS: tuple[str, ...] = (
    '.zone-container[contenteditable="true"]',
    'div.zone-container[contenteditable="true"]',
    '.zone-container [contenteditable="true"]',
    '[contenteditable="true"][data-placeholder*="简介"]',
    '[contenteditable="true"][data-placeholder*="添加作品简介"]',
    'div[data-slate-editor="true"]',
    '.editor-kit-container[contenteditable="true"]',
    '[aria-placeholder*="添加作品简介"]',
    'textarea[placeholder*="添加作品简介"]',
    '.ProseMirror[contenteditable="true"]',
    '.public-DraftEditor-content[contenteditable="true"]',
    '[contenteditable="true"]',
)

PUBLISH_FORM_READY_SELECTORS: tuple[str, ...] = (
    'input[placeholder*="填写作品标题"]',
    'input[placeholder*="作品标题"]',
    '.zone-container[contenteditable="true"]',
    '[contenteditable="true"][data-placeholder*="简介"]',
    '[contenteditable="true"]',
)

COLLECTION_TRIGGER_SELECTORS: tuple[str, ...] = (
    '[class*="select-collection-"] .semi-select-selection',
    '[class*="select-collection-"]',
    '.semi-select-selection:has-text("请选择合集")',
    '.semi-select-selection:has-text("合集")',
    'text=请选择合集',
    '[class*="collection"] .semi-select-selection',
    '[class*="collection-select"]',
    '[class*="mix-select"]',
)

CHAPTER_ENTRY_SELECTORS: tuple[str, ...] = (
    '[class*="content-obt4oA"]:has-text("视频章节") [class*="content-pfjQLZ"]',
    '[class*="content-obt4oA"]:has-text("视频章节")',
    'button:has-text("添加章节")',
    'span:has-text("添加章节")',
    'div:has-text("添加章节")',
    'text=添加章节',
    'text=视频章节',
)

CHAPTER_MODAL_SELECTORS: tuple[str, ...] = (
    '.dy-creator-content-modal-content:has([class*="chapter-info-"])',
    '.dy-creator-content-modal:has([class*="chapter-info-"])',
    '[class*="chapter-info-"]',
    '.semi-modal-content:has-text("章节")',
    '[role="dialog"]:has-text("章节")',
)

CHAPTER_MANUAL_ADD_SELECTORS: tuple[str, ...] = (
    'button:has-text("手动添加")',
    'button:has-text("添加章节")',
    'button:has-text("新增章节")',
    'text=手动添加',
)

COVER_TRIGGER_SELECTORS: tuple[str, ...] = (
    '.content-upload-new [class*="coverControl-"] [class*="cover-"]',
    '[class*="coverControl-"] [class*="cover-"]',
    'text=选择封面',
    'text=编辑封面',
    'text=设置封面',
    '[class*="cover-"]',
)

# Deliberately avoids Douyin's AI-reference cover upload & paid-video cover inputs!
COVER_FILE_INPUT_SELECTORS: tuple[str, ...] = (
    'div.dy-creator-content-modal [class*="selectArea-"] input.semi-upload-hidden-input:not([class*="replace"])',
    'div.dy-creator-content-modal .semi-upload:has(.semi-upload-drag-area-main-text) input.semi-upload-hidden-input',
    'div.dy-creator-content-modal [class*="selectArea-"] input[type="file"]',
    'div.dy-creator-content-modal input.semi-upload-hidden-input',
    '[class*="selectArea-"] input[type="file"][accept*="image"]',
    '[class*="cover"] input[type="file"][accept*="image"]',
)

DRAFT_BUTTON_SELECTORS: tuple[str, ...] = (
    'button:has-text("暂存离开")',
    'span:has-text("暂存离开")',
    'text=暂存离开',
    'button:has-text("存草稿")',
)

PUBLISH_BUTTON_SELECTORS: tuple[str, ...] = (
    'button.semi-button-primary:has-text("发布")',
    'button:text-is("发布")',
    'button:has-text("发布")',
)

ORIGINAL_SWITCH_SELECTORS: tuple[str, ...] = (
    '[class*="original"] .semi-switch',
    '[class*="original"] [role="switch"]',
    '[class*="original-switch"]',
    '[class*="original"] input[type="checkbox"]',
)

ANALYTICS_XHR_PATTERNS: tuple[str, ...] = (
    "/janus/douyin/creator/pc/work_list",
    "/aweme/v1/creator/item/list",
    "/janus/douyin/creator/data/",
    "/aweme/v1/creator/data/",
    "/creator/item/list",
    "/work_list",
)

COMMENT_LIST_XHR_PATTERNS: tuple[str, ...] = (
    "/aweme/v1/creator/comment/list",
    "/janus/douyin/creator/comment/list",
    "/comment/list",
    "/interactive/comment",
)

COMMENT_PUBLISH_XHR_PATTERNS: tuple[str, ...] = (
    "/comment/publish",
    "/comment/reply",
    "/creator/comment/reply",
)

VIDEO_PUBLISH_XHR_PATTERNS: tuple[str, ...] = (
    "/create_v2",
    "/aweme/v1/web/create",
    "/creator/item/create",
)

# ---------------------------------------------------------------------------
# Pure helper utilities (easy to test independently of Playwright)
# ---------------------------------------------------------------------------


def detect_douyin_open_cli() -> dict[str, Any]:
    """Detect whether ByteDance's official `douyin-open-cli` binary is installed on PATH."""
    cli_path = shutil.which("douyin-open-cli")
    return {
        "installed": bool(cli_path),
        "binary": "douyin-open-cli",
        "path": cli_path,
    }


async def run_douyin_open_cli(
    args: Sequence[str],
    *,
    timeout_seconds: float = 15.0,
) -> dict[str, Any]:
    """Run an optional `douyin-open-cli` subcommand safely without shell interpolation."""
    info = detect_douyin_open_cli()
    if not info["installed"] or not info["path"]:
        return {
            "ok": False,
            "installed": False,
            "returncode": None,
            "stdout": "",
            "stderr": "douyin-open-cli is not installed on PATH.",
        }

    proc = await asyncio.create_subprocess_exec(
        str(info["path"]),
        *[str(a) for a in args],
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout_seconds)
    except TimeoutError:
        proc.kill()
        await proc.communicate()
        return {
            "ok": False,
            "installed": True,
            "returncode": -1,
            "stdout": "",
            "stderr": f"douyin-open-cli timed out after {timeout_seconds}s",
        }

    stdout = stdout_b.decode("utf-8", errors="replace").strip()
    stderr = stderr_b.decode("utf-8", errors="replace").strip()
    return {
        "ok": proc.returncode == 0,
        "installed": True,
        "returncode": proc.returncode,
        "stdout": stdout,
        "stderr": stderr,
    }


def normalize_douyin_tags(tags: Sequence[str], max_count: int = DOUYIN_MAX_TAGS) -> list[str]:
    """Return deduplicated, stripped Douyin tag names (without leading '#'), capped at max_count."""
    result: list[str] = []
    seen: set[str] = set()
    for raw in tags:
        clean = re.sub(r"\s+", "", str(raw).strip().lstrip("#"))
        if not clean:
            continue
        key = clean.lower()
        if key in seen:
            continue
        seen.add(key)
        result.append(clean)
        if len(result) >= max_count:
            break
    return result


def format_douyin_hashtags(tags: Sequence[str], max_count: int = DOUYIN_MAX_TAGS) -> str:
    """Format Douyin hashtags strictly as `#tag1 #tag2 ` (<=5 tags, trailing space after EVERY tag)."""
    cleaned = normalize_douyin_tags(tags, max_count=max_count)
    return format_hashtags(cleaned, max_count=max_count, trailing_space=True)


def strip_trailing_hashtag_line(description: str) -> str:
    """Remove a trailing pure-hashtag line from description so tags are not duplicated when typed."""
    text = (description or "").strip()
    if not text:
        return ""
    lines = text.splitlines()
    while lines and not lines[-1].strip():
        lines.pop()
    if lines:
        last_line = lines[-1].strip()
        tokens = last_line.split()
        if tokens and all(tok.startswith("#") and len(tok) > 1 for tok in tokens):
            lines.pop()
            while lines and not lines[-1].strip():
                lines.pop()
    return "\n".join(lines).strip()


def compose_douyin_description(description: str, tags: Sequence[str]) -> str:
    """Combine clean description body + spaced Douyin `#话题 ` block."""
    cleaned_tags = normalize_douyin_tags(tags, max_count=DOUYIN_MAX_TAGS)
    formatted_tags = format_douyin_hashtags(cleaned_tags, max_count=DOUYIN_MAX_TAGS)
    if not formatted_tags:
        return (description or "").strip()
    body = strip_trailing_hashtag_line(description)
    if not body:
        return formatted_tags
    return f"{body}\n\n{formatted_tags}"


def utf16_len(text: str) -> int:
    """Compute UTF-16 code-unit length (matching JS String.prototype.length used by Douyin counters)."""
    return len(text.encode("utf-16-le")) // 2


def truncate_utf16(text: str, max_units: int) -> tuple[str, bool]:
    """Truncate text cleanly so UTF-16 length <= max_units without splitting surrogate pairs."""
    if utf16_len(text) <= max_units:
        return text, False
    out_chars: list[str] = []
    used = 0
    for ch in text:
        ch_units = utf16_len(ch)
        if used + ch_units > max_units:
            break
        out_chars.append(ch)
        used += ch_units
    return "".join(out_chars), True


def format_chapter_timestamp(seconds: int, include_hours: bool = False) -> str:
    """Format seconds as MM:SS (or HH:MM:SS when >= 1 hour or include_hours=True)."""
    safe = max(0, int(seconds))
    if include_hours or safe >= 3600:
        h = safe // 3600
        m = (safe % 3600) // 60
        s = safe % 60
        return f"{h:02d}:{m:02d}:{s:02d}"
    m = safe // 60
    s = safe % 60
    return f"{m:02d}:{s:02d}"


def parse_chapter_seconds(chapter: ChapterItem) -> int:
    """Resolve chapter seconds from `chapter.seconds` or fallback `chapter.timestamp`."""
    if chapter.seconds is not None and chapter.seconds >= 0:
        return int(chapter.seconds)
    parts = [int(p) for p in re.findall(r"\d+", chapter.timestamp or "")]
    if len(parts) == 3:
        return parts[0] * 3600 + parts[1] * 60 + min(59, parts[2])
    if len(parts) == 2:
        return parts[0] * 60 + min(59, parts[1])
    if len(parts) == 1:
        return parts[0]
    return 0


def plan_douyin_chapters(
    chapters: Sequence[ChapterItem],
    *,
    max_chapters: int = DOUYIN_MAX_CHAPTERS,
    min_gap_seconds: int = DOUYIN_MIN_CHAPTER_GAP_SECONDS,
) -> tuple[list[ChapterItem], int, bool]:
    """Sort & filter chapters according to Douyin's >=5s spacing & <=20 cap.

    Returns (planned_chapters, skipped_gap_count, capped_by_limit).
    """
    sorted_items = sorted(chapters, key=parse_chapter_seconds)
    planned: list[ChapterItem] = []
    planned_secs: list[int] = []
    skipped_gap = 0
    capped = False

    for item in sorted_items:
        sec = parse_chapter_seconds(item)
        if any(abs(sec - prev) < min_gap_seconds for prev in planned_secs):
            skipped_gap += 1
            continue
        if len(planned) >= max_chapters:
            capped = True
            break
        planned_secs.append(sec)
        planned.append(
            ChapterItem(
                timestamp=item.timestamp.strip() or format_chapter_timestamp(sec),
                seconds=sec,
                title=item.title.strip(),
            )
        )
    return planned, skipped_gap, capped


def parse_schedule_datetime(schedule_at: str) -> datetime | None:
    """Parse common schedule datetime formats into datetime, or None if invalid."""
    raw = (schedule_at or "").strip()
    if not raw:
        return None
    normalized = raw.replace("T", " ").replace("/", "-")
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M:%S.%f"):
        try:
            return datetime.strptime(normalized, fmt)
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(raw)
    except ValueError:
        return None


def _normalize_rate_percent(raw: Any) -> float | None:
    """Normalize a rate field to 0..100 percentage scale (e.g. 0.3454 -> 34.54, '34.54%' -> 34.54)."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, str):
        cleaned = raw.strip()
        if not cleaned or cleaned in {"-", "--", "—", "N/A", "n/a", "暂无"}:
            return None
        has_pct = "%" in cleaned
        val = parse_cn_percent(cleaned)
        if val is None:
            return None
        if not has_pct and 0.0 < val <= 1.0:
            return round(val * 100.0, 2)
        return round(val, 2)
    if isinstance(raw, (int, float)):
        val = float(raw)
        if 0.0 < val <= 1.0:
            return round(val * 100.0, 2)
        return round(val, 2)
    return None


def _normalize_watch_seconds(raw: Any, key_hint: str = "") -> float | None:
    """Normalize average watch duration (handles seconds, ms, '1m23s', '12.5秒')."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        val = float(raw)
        if val < 0:
            return None
        if "ms" in key_hint.lower() or val > 7200.0:
            return round(val / 1000.0, 2)
        return round(val, 2)

    text = str(raw).strip()
    if not text or text in {"-", "--", "—", "N/A", "n/a", "暂无"}:
        return None

    # Handle MM:SS or HH:MM:SS
    if ":" in text:
        parts = [int(p) for p in re.findall(r"\d+", text)]
        if len(parts) == 3:
            return float(parts[0] * 3600 + parts[1] * 60 + parts[2])
        if len(parts) == 2:
            return float(parts[0] * 60 + parts[1])

    # Handle Chinese '1分23秒' or '12.5秒'
    min_match = re.search(r"(\d+(?:\.\d+)?)\s*(?:分|m(?:in)?)", text, re.IGNORECASE)
    sec_match = re.search(r"(\d+(?:\.\d+)?)\s*(?:秒|s(?:ec)?)", text, re.IGNORECASE)
    if min_match or sec_match:
        mins = float(min_match.group(1)) if min_match else 0.0
        secs = float(sec_match.group(1)) if sec_match else 0.0
        return round(mins * 60.0 + secs, 2)

    num_match = re.search(r"(\d+(?:\.\d+)?)", text)
    if not num_match:
        return None
    val = float(num_match.group(1))
    if "ms" in key_hint.lower() or "毫秒" in text or val > 7200.0:
        return round(val / 1000.0, 2)
    return round(val, 2)


def _format_timestamp_field(raw: Any) -> str:
    """Convert Unix epoch seconds/ms or string date to readable 'YYYY-MM-DD HH:MM'."""
    if raw is None or raw == "":
        return ""
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        ts = float(raw)
        if ts > 1e12:
            ts /= 1000.0
        if ts > 1_000_000_000:
            return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")
        return str(int(ts))
    text = str(raw).strip()
    if text.isdigit() and len(text) >= 10:
        ts = float(text)
        if ts > 1e12:
            ts /= 1000.0
        return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")
    return text


def _pick_first_present(sources: Sequence[dict[str, Any]], keys: Sequence[str]) -> tuple[Any, str]:
    """Return the first non-None value and its key across nested metric dictionaries."""
    for src in sources:
        if not isinstance(src, dict):
            continue
        for key in keys:
            if key in src and src[key] is not None and src[key] != "":
                return src[key], key
    return None, ""


def parse_douyin_analytics_item(
    item: dict[str, Any],
    *,
    account: str = "main",
    fetched_at: str = "",
) -> AnalyticsRecord | None:
    """Parse a single Douyin Creator Center XHR work/metrics dict into AnalyticsRecord."""
    if not isinstance(item, dict):
        return None

    item_info = item.get("item_info") if isinstance(item.get("item_info"), dict) else {}
    sources: list[dict[str, Any]] = [
        item,
        item_info,
    ]
    for container in (item, item_info):
        for subkey in ("metrics", "statistics", "stat", "data_info", "analysis_brief", "item_metrics"):
            sub = container.get(subkey)
            if isinstance(sub, dict):
                sources.append(sub)

    video_id_val, _ = _pick_first_present(
        sources,
        ("item_id", "item_id_plain", "aweme_id", "video_id", "id", "sec_item_id"),
    )
    video_id = str(video_id_val).strip() if video_id_val is not None else ""

    title_val, _ = _pick_first_present(
        sources,
        ("title", "item_title", "desc", "caption", "name"),
    )
    title = str(title_val or "").strip()
    if not title and not video_id:
        return None
    if not title:
        title = f"抖音作品 {video_id}"

    pub_val, _ = _pick_first_present(
        sources,
        ("create_time", "publish_time", "published_at", "create_time_str"),
    )
    published_at = _format_timestamp_field(pub_val)

    plays_val, _ = _pick_first_present(
        sources,
        ("play_count", "play", "view_count", "vv", "plays", "watch_count"),
    )
    likes_val, _ = _pick_first_present(
        sources,
        ("digg_count", "like_count", "likes", "digg", "praise_count"),
    )
    comments_val, _ = _pick_first_present(
        sources,
        ("comment_count", "comments", "comment"),
    )
    favorites_val, _ = _pick_first_present(
        sources,
        ("collect_count", "favorite_count", "favorites", "collect", "star_count"),
    )
    shares_val, _ = _pick_first_present(
        sources,
        ("share_count", "forward_count", "shares", "share"),
    )
    followers_val, _ = _pick_first_present(
        sources,
        (
            "new_followers",
            "new_follower_count",
            "follow_count",
            "fan_add_count",
            "fans_increment",
            "add_fans",
            "subscribe_count",
        ),
    )

    avg_watch_val, avg_watch_key = _pick_first_present(
        sources,
        (
            "avg_play_duration",
            "average_play_time",
            "play_duration_avg",
            "average_time",
            "avg_watch_seconds",
            "avg_watch_duration",
            "avg_play_time_ms",
            "avg_play_time",
        ),
    )
    completion_val, _ = _pick_first_present(
        sources,
        (
            "finish_rate",
            "complete_playback_rate",
            "play_complete_percentage",
            "full_playback_rate",
            "play_over_rate",
            "completion_rate",
            "avg_play_rate",
        ),
    )
    bounce_val, _ = _pick_first_present(
        sources,
        (
            "two_sec_bounce_rate",
            "bounce_2s_rate",
            "jump_rate_2s",
            "two_second_skip_rate",
            "play_skip_rate_2s",
            "skip_rate_2s",
            "two_s_bounce_rate",
            "leave_rate_2s",
        ),
    )

    url_val, _ = _pick_first_present(sources, ("share_url", "url", "item_url"))
    url = str(url_val).strip() if url_val else (
        DOUYIN_VIDEO_URL_TEMPLATE.format(video_id=video_id) if video_id.isdigit() else ""
    )

    return AnalyticsRecord(
        platform="douyin",
        account=account,
        video_id=video_id,
        title=title,
        published_at=published_at,
        plays=parse_cn_number(plays_val),
        likes=parse_cn_number(likes_val),
        comments=parse_cn_number(comments_val),
        favorites=parse_cn_number(favorites_val),
        shares=parse_cn_number(shares_val),
        new_followers=parse_cn_number(followers_val),
        avg_watch_seconds=_normalize_watch_seconds(avg_watch_val, key_hint=avg_watch_key),
        completion_rate=_normalize_rate_percent(completion_val),
        bounce_2s_rate=_normalize_rate_percent(bounce_val),
        url=url,
        fetched_at=fetched_at or datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        raw=item,
    )


def parse_douyin_work_list_payload(
    payload: dict[str, Any],
    *,
    account: str = "main",
    fetched_at: str = "",
) -> list[AnalyticsRecord]:
    """Extract AnalyticsRecord entries from any Douyin Creator Center work/metrics JSON payload."""
    if not isinstance(payload, dict):
        return []

    candidates: list[Any] = []
    containers: list[dict[str, Any]] = [payload]
    data_node = payload.get("data")
    if isinstance(data_node, dict):
        containers.append(data_node)

    for container in containers:
        for list_key in (
            "aweme_list",
            "work_list",
            "item_list",
            "item_info_list",
            "items",
            "list",
            "data_list",
        ):
            val = container.get(list_key)
            if isinstance(val, list) and val:
                candidates.extend(val)
        if isinstance(container.get("item_info"), dict) and not candidates:
            candidates.append(container)

    records: list[AnalyticsRecord] = []
    stamp = fetched_at or datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    for entry in candidates:
        if not isinstance(entry, dict):
            continue
        rec = parse_douyin_analytics_item(entry, account=account, fetched_at=stamp)
        if rec is not None:
            records.append(rec)
    return records


def parse_douyin_comments_payload(
    payload: dict[str, Any],
    *,
    video_id: str,
) -> list[CommentItem]:
    """Extract CommentItem entries from Douyin Creator Center comment XHR JSON."""
    if not isinstance(payload, dict):
        return []

    raw_list: list[Any] = []
    containers: list[dict[str, Any]] = [payload]
    if isinstance(payload.get("data"), dict):
        containers.append(payload["data"])

    for container in containers:
        for key in ("comment_info_list", "comment_list", "comments", "list", "items"):
            val = container.get(key)
            if isinstance(val, list) and val:
                raw_list.extend(val)
                break
        if raw_list:
            break

    items: list[CommentItem] = []
    for entry in raw_list:
        if not isinstance(entry, dict):
            continue
        item_video_id = str(
            entry.get("item_id")
            or entry.get("aweme_id")
            or entry.get("video_id")
            or video_id
            or ""
        ).strip()
        if video_id and item_video_id and item_video_id != video_id and video_id not in item_video_id:
            # Skip comments belonging to a different video when caller requested a specific video_id
            continue

        user_info = entry.get("user") or entry.get("user_info") or {}
        if not isinstance(user_info, dict):
            user_info = {}
        author = str(
            user_info.get("nickname")
            or user_info.get("screen_name")
            or entry.get("author")
            or entry.get("nickname")
            or ""
        ).strip()
        content = str(entry.get("text") or entry.get("content") or entry.get("comment") or "").strip()
        if not content:
            continue
        comment_id = str(
            entry.get("comment_id")
            or entry.get("cid")
            or entry.get("id")
            or ""
        ).strip()
        is_pinned = bool(
            entry.get("is_top")
            or entry.get("stick_position")
            or entry.get("is_pinned")
            or entry.get("top")
        )
        items.append(
            CommentItem(
                platform="douyin",
                video_id=item_video_id or video_id,
                comment_id=comment_id,
                author=author,
                content=content,
                likes=parse_cn_number(entry.get("digg_count") or entry.get("like_count") or entry.get("likes")),
                created_at=_format_timestamp_field(entry.get("create_time") or entry.get("created_at")),
                is_pinned=is_pinned,
                reply_count=parse_cn_number(
                    entry.get("reply_comment_total") or entry.get("reply_count") or 0
                ),
            )
        )
    return items


# ---------------------------------------------------------------------------
# Async DOM helpers resilient to both live Playwright pages and mock tests
# ---------------------------------------------------------------------------


async def _safe_wait(page: Any, ms: int) -> None:
    try:
        await page.wait_for_timeout(ms)
    except Exception:
        await asyncio.sleep(min(ms / 1000.0, 0.25))


async def _safe_count(locator: Any) -> int:
    try:
        cnt = await locator.count()
        return cnt if isinstance(cnt, int) else 0
    except Exception:
        return 0


async def _safe_is_visible(locator: Any, timeout_ms: int = 800) -> bool:
    try:
        visible = await locator.is_visible(timeout=timeout_ms)
        return visible if isinstance(visible, bool) else False
    except Exception:
        try:
            visible = await locator.is_visible()
            return visible if isinstance(visible, bool) else False
        except Exception:
            return False


async def _safe_attr(locator: Any, name: str) -> str:
    try:
        val = await locator.get_attribute(name)
        return str(val) if isinstance(val, str) else ""
    except Exception:
        return ""


def _is_class_disabled(cls: str, aria_disabled: str = "") -> bool:
    if aria_disabled.lower() == "true":
        return True
    return bool(re.search(r"(^|\s|[-_])disabled(\s|[-_]|$)", cls or "", re.IGNORECASE))


async def _native_or_normal_click(page: Any, locator: Any, timeout_ms: int = 5000) -> bool:
    """Click a Douyin custom control reliably (normal click, then mouse+pointer event fallback)."""
    try:
        await locator.scroll_into_view_if_needed(timeout=min(timeout_ms, 3000))
    except Exception:
        pass
    try:
        await locator.click(timeout=timeout_ms)
        return True
    except Exception:
        pass
    try:
        box = await locator.bounding_box()
    except Exception:
        box = None
    if isinstance(box, dict) and {"x", "y", "width", "height"} <= set(box.keys()):
        x = float(box["x"]) + float(box["width"]) / 2.0
        y = float(box["y"]) + float(box["height"]) / 2.0
        try:
            await page.mouse.move(x, y)
            await page.mouse.click(x, y)
            return True
        except Exception:
            pass
    try:
        await locator.click(force=True, timeout=timeout_ms)
        return True
    except Exception:
        return False


# ---------------------------------------------------------------------------
# DouyinAdapter
# ---------------------------------------------------------------------------


class DouyinAdapter(BasePlatformAdapter):
    """2026-accurate Douyin (抖音) Creator Center adapter."""

    platform: PlatformName = "douyin"

    # ------------------------------------------------------------------
    # Optional CLI helper
    # ------------------------------------------------------------------
    def check_cli_available(self) -> dict[str, Any]:
        """Report whether official `douyin-open-cli` is available on PATH."""
        return detect_douyin_open_cli()

    # ------------------------------------------------------------------
    # Validation (all Douyin iron rules)
    # ------------------------------------------------------------------
    def validate_payload(self, payload: PublishPayload) -> list[ValidationIssue]:
        """Validate Douyin title, hashtags (<=5 + spaces), chapters (<=20), media, and safety."""
        issues = super().validate_payload(payload)

        is_image_note = not payload.video_path and bool(payload.image_paths)
        effective_title = (payload.short_title or payload.title or "").strip()
        title_field = "short_title" if (payload.short_title or "").strip() else "title"

        # 1. Media check
        if not payload.video_path and not payload.image_paths:
            issues.append(
                ValidationIssue(
                    level="error",
                    field="video_path",
                    message="抖音发布缺少视频文件（video_path）。",
                )
            )
        elif payload.video_path and not Path(payload.video_path).exists():
            issues.append(
                ValidationIssue(
                    level="warning",
                    field="video_path",
                    message=f"本地未找到视频文件（将在实机上传时校验）：{payload.video_path}",
                )
            )

        if is_image_note and len(payload.image_paths) > DOUYIN_MAX_IMAGES:
            issues.append(
                ValidationIssue(
                    level="error",
                    field="image_paths",
                    message=f"抖音图文最多支持 {DOUYIN_MAX_IMAGES} 张图片（当前 {len(payload.image_paths)} 张）。",
                )
            )

        # 2. Title check (<= 30 chars for video; warn > 20 for image note)
        if not effective_title:
            issues.append(
                ValidationIssue(
                    level="error",
                    field=title_field,
                    message="抖音作品标题不能为空（建议 30 字以内强钩子短标题）。",
                )
            )
        elif len(effective_title) > DOUYIN_MAX_TITLE_LEN:
            issues.append(
                ValidationIssue(
                    level="error",
                    field=title_field,
                    message=(
                        f"抖音作品标题不能超过 {DOUYIN_MAX_TITLE_LEN} 字"
                        f"（当前 {len(effective_title)} 字）：'{effective_title}'"
                    ),
                )
            )
        elif is_image_note and len(effective_title) > DOUYIN_MAX_NOTE_TITLE_LEN:
            issues.append(
                ValidationIssue(
                    level="warning",
                    field=title_field,
                    message=f"抖音图文标题建议不超过 {DOUYIN_MAX_NOTE_TITLE_LEN} 字（当前 {len(effective_title)} 字）。",
                )
            )

        # 3. Hashtags iron rule: <= 5 unique tags, each followed by space
        deduped_all = normalize_douyin_tags(payload.tags, max_count=1000)
        if len(deduped_all) > DOUYIN_MAX_TAGS:
            issues.append(
                ValidationIssue(
                    level="error",
                    field="tags",
                    message=(
                        f"抖音话题标签铁律：最多 {DOUYIN_MAX_TAGS} 个话题"
                        f"（当前 {len(deduped_all)} 个），请精简至 ≤{DOUYIN_MAX_TAGS} 个，"
                        "填表时每个 #话题后会自动追加空格以触发蓝色话题标签。"
                    ),
                )
            )

        if payload.description and re.search(r"#[^\s#]+#", payload.description):
            issues.append(
                ValidationIssue(
                    level="warning",
                    field="description",
                    message="正文中检测到相邻未加空格的 #话题（如 #A#B），抖音要求每个 #话题后必须敲空格。",
                )
            )

        full_desc = compose_douyin_description(payload.description, payload.tags)
        if len(full_desc) > DOUYIN_MAX_DESCRIPTION_LEN:
            issues.append(
                ValidationIssue(
                    level="warning",
                    field="description",
                    message=(
                        f"抖音正文+话题总字数超过 {DOUYIN_MAX_DESCRIPTION_LEN} 字"
                        f"（当前 {len(full_desc)} 字），可能被截断。"
                    ),
                )
            )

        # 4. Chapters iron rule (<= 20 chapters, non-negative timestamps, >= 5s spacing, <= 12-char title)
        if payload.chapters:
            if len(payload.chapters) > DOUYIN_MAX_CHAPTERS:
                issues.append(
                    ValidationIssue(
                        level="error",
                        field="chapters",
                        message=(
                            f"抖音最多支持 {DOUYIN_MAX_CHAPTERS} 个进度条章节"
                            f"（当前 {len(payload.chapters)} 个）。"
                        ),
                    )
                )
            for idx, ch in enumerate(payload.chapters, start=1):
                if ch.seconds < 0:
                    issues.append(
                        ValidationIssue(
                            level="error",
                            field="chapters",
                            message=f"第 {idx} 个章节时间不能为负数（seconds={ch.seconds}）。",
                        )
                    )
                if not ch.title.strip():
                    issues.append(
                        ValidationIssue(
                            level="error",
                            field="chapters",
                            message=f"第 {idx} 个章节标题不能为空。",
                        )
                    )
            _, skipped_gap, _ = plan_douyin_chapters(payload.chapters)
            if skipped_gap > 0:
                issues.append(
                    ValidationIssue(
                        level="warning",
                        field="chapters",
                        message=(
                            f"抖音要求相邻章节间隔至少 {DOUYIN_MIN_CHAPTER_GAP_SECONDS} 秒，"
                            f"有 {skipped_gap} 条冲突章节将在填表时自动跳过。"
                        ),
                    )
                )
            long_ch_titles = [
                ch.title for ch in payload.chapters if utf16_len(ch.title.strip()) > DOUYIN_MAX_CHAPTER_TITLE_LEN
            ]
            if long_ch_titles:
                issues.append(
                    ValidationIssue(
                        level="warning",
                        field="chapters",
                        message=(
                            f"有 {len(long_ch_titles)} 条章节标题超过抖音 {DOUYIN_MAX_CHAPTER_TITLE_LEN} 字上限，"
                            "填表时将自动精简章节名并将完整标题写入章节简介。"
                        ),
                    )
                )
            if payload.duration_seconds is not None and payload.duration_seconds < 60:
                issues.append(
                    ValidationIssue(
                        level="warning",
                        field="chapters",
                        message="抖音仅对时长大于 1 分钟（60 秒）的视频开放进度条章节功能。",
                    )
                )

        # 5. Cover existence advisory
        for cover_field, cover_val in (
            ("cover_path", payload.cover_path),
            ("cover_portrait_path", payload.cover_portrait_path),
        ):
            if cover_val and not Path(cover_val).exists():
                issues.append(
                    ValidationIssue(
                        level="warning",
                        field=cover_field,
                        message=f"本地未找到封面文件（将在实机上传时校验）：{cover_val}",
                    )
                )

        # 6. Schedule format validation
        if payload.schedule_at and parse_schedule_datetime(payload.schedule_at) is None:
            issues.append(
                ValidationIssue(
                    level="error",
                    field="schedule_at",
                    message=f"定时发布时间格式无法解析：'{payload.schedule_at}'（请使用 'YYYY-MM-DD HH:MM'）。",
                )
            )

        return issues

    # ------------------------------------------------------------------
    # Login status check
    # ------------------------------------------------------------------
    async def check_login(self, account: str = "main") -> dict[str, Any]:
        """Check whether the Douyin Creator Center session is authenticated."""
        cli_info = self.check_cli_available()
        try:
            page = await self.browser_manager.get_or_open_page(
                account=account,
                url_substring="creator.douyin.com",
                open_url=DOUYIN_HOME_URL,
            )
            await _safe_wait(page, 1200)

            cookies: dict[str, str] = {}
            try:
                cookies = await self.browser_manager.extract_cookies(account=account, domain="douyin.com")
            except Exception:
                cookies = {}
            has_session_cookie = bool(cookies.get("sessionid") or cookies.get("sessionid_ss"))

            gate = await self.browser_manager.detect_captcha_or_login(
                page,
                login_selectors=DOUYIN_LOGIN_SELECTORS,
                captcha_selectors=DOUYIN_CAPTCHA_SELECTORS,
                login_url_keywords=DOUYIN_LOGIN_URL_KEYWORDS,
            )
            current_url = str(getattr(page, "url", "") or "")

            if gate["status"] == "captcha_required":
                shot = await self._best_effort_screenshot(page, "douyin_login_captcha")
                return {
                    "platform": self.platform,
                    "account": account,
                    "logged_in": False,
                    "status": "captcha_required",
                    "url": current_url,
                    "nickname": "",
                    "has_session_cookie": has_session_cookie,
                    "screenshot_path": shot,
                    "cli": cli_info,
                    "message": gate["reason"],
                }

            at_root_landing = (
                "creator.douyin.com" in current_url.lower()
                and "/creator-micro" not in current_url.lower()
            )
            if gate["status"] == "auth_required" or (at_root_landing and not has_session_cookie):
                shot = await self._best_effort_screenshot(page, "douyin_login_required")
                return {
                    "platform": self.platform,
                    "account": account,
                    "logged_in": False,
                    "status": "auth_required",
                    "url": current_url,
                    "nickname": "",
                    "has_session_cookie": has_session_cookie,
                    "screenshot_path": shot,
                    "cli": cli_info,
                    "message": gate["reason"] if gate["status"] == "auth_required" else "抖音创作者后台未登录，请扫码登录。",
                }

            nickname = await self._extract_nickname(page)
            return {
                "platform": self.platform,
                "account": account,
                "logged_in": True,
                "status": "logged_in",
                "url": current_url,
                "nickname": nickname,
                "has_session_cookie": has_session_cookie,
                "screenshot_path": None,
                "cli": cli_info,
                "message": f"抖音创作者后台已登录{f'（{nickname}）' if nickname else ''}。",
            }
        except Exception as exc:
            self.logger.warning("Douyin check_login error: %s", exc)
            return {
                "platform": self.platform,
                "account": account,
                "logged_in": False,
                "status": "error",
                "url": "",
                "nickname": "",
                "has_session_cookie": False,
                "screenshot_path": None,
                "cli": cli_info,
                "message": f"检查抖音登录状态失败: {exc}",
            }

    # ------------------------------------------------------------------
    # Publishing workflow (review / draft / confirmed publish)
    # ------------------------------------------------------------------
    async def publish(self, payload: PublishPayload, dry_run: bool = False) -> PublishResult:
        """Upload & fill Douyin video metadata with strict default review safety."""
        # Defense-in-depth safety gate BEFORE anything else.
        guard_error = self.check_publish_guard(payload)
        if guard_error is not None:
            return guard_error.model_copy(update={"dry_run": dry_run})

        issues = self.validate_payload(payload)
        errors = [issue for issue in issues if issue.level == "error"]

        effective_title = (payload.short_title or payload.title or "").strip()[:DOUYIN_MAX_TITLE_LEN]
        cleaned_tags = normalize_douyin_tags(payload.tags, max_count=DOUYIN_MAX_TAGS)
        formatted_hashtags = format_douyin_hashtags(cleaned_tags, max_count=DOUYIN_MAX_TAGS)
        description_body = strip_trailing_hashtag_line(payload.description) if cleaned_tags else (payload.description or "").strip()
        full_description = compose_douyin_description(payload.description, cleaned_tags)
        planned_chapters, skipped_gap, capped_chapters = plan_douyin_chapters(payload.chapters)

        filled_fields: dict[str, Any] = {
            "title": effective_title,
            "description": description_body,
            "tags": cleaned_tags,
            "formatted_hashtags": formatted_hashtags,
            "full_description": full_description,
            "video_path": payload.video_path,
            "cover_path": payload.cover_path,
            "cover_portrait_path": payload.cover_portrait_path,
            "upload_cover": payload.upload_cover,
            "collection": payload.collection,
            "chapters": [c.model_dump() for c in planned_chapters],
            "chapters_planned_count": len(planned_chapters),
            "chapters_skipped_gap": skipped_gap,
            "chapters_capped": capped_chapters,
            "is_original": payload.is_original,
            "schedule_at": payload.schedule_at,
            "pinned_comment": payload.pinned_comment,
            "mode": payload.mode,
            "should_wait_upload_complete": payload.should_wait_upload_complete,
        }
        if not payload.upload_cover and (payload.cover_path or payload.cover_portrait_path):
            filled_fields["cover_skipped_manual"] = payload.cover_path or payload.cover_portrait_path

        if errors:
            return PublishResult(
                platform=self.platform,
                account=payload.account,
                status="error",
                message="; ".join(err.message for err in errors),
                filled_fields=filled_fields,
                validation_issues=issues,
                dry_run=dry_run,
            )

        if dry_run:
            return PublishResult(
                platform=self.platform,
                account=payload.account,
                status="ready_for_review",
                message=(
                    f"[dry_run] 抖音投稿预检通过（模式: {payload.mode}，标题 {len(effective_title)} 字，"
                    f"话题 {len(cleaned_tags)} 个 '{formatted_hashtags}'，章节 {len(planned_chapters)} 个）。"
                ),
                page_url=DOUYIN_UPLOAD_URL,
                filled_fields=filled_fields,
                validation_issues=issues,
                dry_run=True,
            )

        # Live Playwright automation
        page = await self.browser_manager.get_or_open_page(
            account=payload.account,
            url_substring="creator.douyin.com/creator-micro/content/upload",
            open_url=DOUYIN_UPLOAD_URL,
        )
        await _safe_wait(page, 500)

        # Attach passive XHR listener to capture published aweme_id if mode='publish'
        captured_publish_ids: list[str] = []

        async def _on_publish_response(response: Any) -> None:
            try:
                url = str(getattr(response, "url", "") or "")
                if not any(pat in url for pat in VIDEO_PUBLISH_XHR_PATTERNS):
                    return
                body = await response.json()
                if not isinstance(body, dict):
                    return
                for candidate in (
                    body.get("aweme_id"),
                    body.get("item_id"),
                    (body.get("aweme") or {}).get("aweme_id") if isinstance(body.get("aweme"), dict) else None,
                    (body.get("data") or {}).get("item_id") if isinstance(body.get("data"), dict) else None,
                    (body.get("data") or {}).get("aweme_id") if isinstance(body.get("data"), dict) else None,
                ):
                    if candidate:
                        captured_publish_ids.append(str(candidate))
                        return
            except Exception:
                return

        listener_attached = self._attach_response_listener(page, _on_publish_response)

        try:
            # 1. Check login / CAPTCHA gate (NEVER bypass!)
            gate_result = await self._check_gate_for_publish(page, payload, issues, filled_fields)
            if gate_result is not None:
                return gate_result

            # 2. Upload video (or images if image note) via CDP-safe safe_upload_file (>50MB capable)
            wait_complete = payload.should_wait_upload_complete
            if payload.video_path:
                upload_selector = await safe_upload_file(
                    page,
                    VIDEO_UPLOAD_INPUT_SELECTORS,
                    payload.video_path,
                    timeout_ms=10_000,
                )
                if not upload_selector:
                    shot = await self._best_effort_screenshot(page, "douyin_upload_input_missing")
                    return PublishResult(
                        platform=self.platform,
                        account=payload.account,
                        status="error",
                        message="未找到抖音视频上传控件（input[type='file']），请确认已进入创作者上传页。",
                        page_url=str(getattr(page, "url", "") or ""),
                        screenshot_path=shot,
                        filled_fields=filled_fields,
                        validation_issues=issues,
                    )
                filled_fields["video_upload_selector"] = upload_selector
                upload_ok = await self._wait_for_upload_ready(
                    page,
                    payload.video_path,
                    wait_complete=wait_complete,
                )
                filled_fields["video_upload_ready"] = upload_ok
                filled_fields["waited_for_upload_complete"] = wait_complete
            else:
                await safe_click(page, ('text=发布图文', 'span:has-text("发布图文")'), timeout_ms=3000)
                await _safe_wait(page, 400)
                img_selector = await safe_upload_file(
                    page,
                    IMAGE_UPLOAD_INPUT_SELECTORS,
                    payload.image_paths,
                    timeout_ms=10_000,
                )
                if not img_selector:
                    shot = await self._best_effort_screenshot(page, "douyin_image_upload_missing")
                    return PublishResult(
                        platform=self.platform,
                        account=payload.account,
                        status="error",
                        message="未找到抖音图文上传控件。",
                        page_url=str(getattr(page, "url", "") or ""),
                        screenshot_path=shot,
                        filled_fields=filled_fields,
                        validation_issues=issues,
                    )
                filled_fields["image_upload_selector"] = img_selector

            # Re-check gate after navigation to publish form page
            gate_result = await self._check_gate_for_publish(page, payload, issues, filled_fields)
            if gate_result is not None:
                return gate_result

            # Dismiss Shepherd tour tooltips safely without disturbing focus or form DOM
            await self._dismiss_shepherd_tours(page)

            # 3. Fill title (<= 30 chars) via single combined find_first_locator + value verification
            title_res = await self._fill_title(page, effective_title)
            filled_fields["title_filled"] = bool(title_res["ok"])
            filled_fields["title_selector"] = title_res["selector"]
            filled_fields["title_fill_result"] = title_res

            # 4. Fill description + spaced #话题 (<=5 tags, each followed by a space!)
            desc_res = await self._fill_description_and_hashtags(
                page,
                description=description_body,
                tags=cleaned_tags,
            )
            filled_fields["description_fill_result"] = desc_res

            # Clear mention popover so it NEVER intercepts Collection / Chapters / Cover!
            await self._clear_blocking_overlays(page)

            # 5. Select collection (合集)
            if payload.collection:
                col_res = await self._select_collection(page, payload.collection)
                filled_fields["collection_result"] = col_res

            # 6. Fill progress-bar chapters (视频章节 / 添加章节)
            if planned_chapters:
                chap_res = await self._fill_chapters(
                    page,
                    planned_chapters,
                    description=description_body,
                )
                filled_fields["chapters_result"] = chap_res

            # 7. Custom cover(s): skipped by default (upload_cover=False) so user crops manually without modal timeouts
            if payload.cover_path or payload.cover_portrait_path:
                if payload.upload_cover:
                    cover_res = await self._upload_cover(
                        page,
                        cover_path=payload.cover_path,
                        cover_portrait_path=payload.cover_portrait_path,
                    )
                    filled_fields["cover_result"] = cover_res
                else:
                    manual_cover = payload.cover_path or payload.cover_portrait_path or ""
                    filled_fields["cover_skipped_manual"] = manual_cover
                    copied = copy_to_clipboard(manual_cover) if manual_cover else False
                    filled_fields["cover_path_copied_to_clipboard"] = copied
                    filled_fields["cover_result"] = {
                        "ok": True,
                        "skipped": True,
                        "manual_cover": manual_cover,
                        "copied_to_clipboard": copied,
                        "reason": "upload_cover_disabled_manual",
                    }

            # 8. Original toggle, optional self-declaration, and scheduled publish
            filled_fields["original_result"] = await self._apply_original_toggle(page, payload.is_original)

            self_decl = str(payload.extra.get("self_declaration") or "").strip()
            if self_decl:
                filled_fields["self_declaration_result"] = await self._apply_self_declaration(
                    page, self_decl
                )

            if payload.schedule_at:
                dt = parse_schedule_datetime(payload.schedule_at)
                if dt is not None:
                    filled_fields["schedule_result"] = await self._apply_schedule(page, dt)

            # Re-check gate before screenshot / final action
            gate_result = await self._check_gate_for_publish(page, payload, issues, filled_fields)
            if gate_result is not None:
                return gate_result

            # 9. Mode handling (STRICT DEFAULT SAFETY)
            if payload.mode == "review":
                shot = await self._best_effort_screenshot(page, "douyin_review", full_page=True)
                return PublishResult(
                    platform=self.platform,
                    account=payload.account,
                    status="ready_for_review",
                    message=(
                        f"抖音视频与元数据已全部填写完毕（标题 {len(effective_title)} 字、"
                        f"话题 {len(cleaned_tags)} 个、章节 {len(planned_chapters)} 个），"
                        "已按默认安全策略暂停在【发布前】，请人工核对后点击发布。"
                    ),
                    page_url=str(getattr(page, "url", "") or ""),
                    screenshot_path=shot,
                    filled_fields=filled_fields,
                    validation_issues=issues,
                )

            if payload.mode == "draft":
                await self._clear_blocking_overlays(page)
                draft_sel = await safe_click(page, DRAFT_BUTTON_SELECTORS, timeout_ms=5000)
                if not draft_sel:
                    shot = await self._best_effort_screenshot(page, "douyin_draft_missing")
                    return PublishResult(
                        platform=self.platform,
                        account=payload.account,
                        status="error",
                        message="未能定位抖音「暂存离开」草稿按钮，已暂停避免误发。",
                        page_url=str(getattr(page, "url", "") or ""),
                        screenshot_path=shot,
                        filled_fields=filled_fields,
                        validation_issues=issues,
                    )
                await _safe_wait(page, 800)
                await safe_click(
                    page,
                    (
                        '.semi-modal-content button:has-text("确定")',
                        '.semi-modal-content button:has-text("暂存")',
                        'button:text-is("确定")',
                    ),
                    timeout_ms=2000,
                )
                await _safe_wait(page, 1000)
                shot = await self._best_effort_screenshot(page, "douyin_draft_saved")
                return PublishResult(
                    platform=self.platform,
                    account=payload.account,
                    status="draft_saved",
                    message="抖音作品已点击「暂存离开」保存到草稿箱。",
                    page_url=str(getattr(page, "url", "") or ""),
                    screenshot_path=shot,
                    filled_fields=filled_fields,
                    validation_issues=issues,
                )

            # mode == "publish" — explicit confirmation MUST be True
            if not payload.confirm_publish:
                return PublishResult(
                    platform=self.platform,
                    account=payload.account,
                    status="error",
                    message="安全门禁拦截：未显式传入 confirm_publish=True，拒绝点击抖音「发布」按钮。",
                    page_url=str(getattr(page, "url", "") or ""),
                    filled_fields=filled_fields,
                    validation_issues=issues,
                )

            await self._clear_blocking_overlays(page)
            pub_sel = await safe_click(page, PUBLISH_BUTTON_SELECTORS, timeout_ms=6000)
            if not pub_sel:
                shot = await self._best_effort_screenshot(page, "douyin_publish_btn_missing")
                return PublishResult(
                    platform=self.platform,
                    account=payload.account,
                    status="error",
                    message="未能定位抖音「发布」按钮。",
                    page_url=str(getattr(page, "url", "") or ""),
                    screenshot_path=shot,
                    filled_fields=filled_fields,
                    validation_issues=issues,
                )

            await _safe_wait(page, 2500)

            # Check if clicking Publish triggered SMS 2FA or slider CAPTCHA — NEVER bypass!
            post_gate = await self.browser_manager.detect_captcha_or_login(
                page,
                login_selectors=DOUYIN_LOGIN_SELECTORS,
                captcha_selectors=DOUYIN_CAPTCHA_SELECTORS,
                login_url_keywords=DOUYIN_LOGIN_URL_KEYWORDS,
            )
            if post_gate["status"] in ("captcha_required", "auth_required"):
                shot = await self._best_effort_screenshot(page, f"douyin_publish_{post_gate['status']}")
                return PublishResult(
                    platform=self.platform,
                    account=payload.account,
                    status=post_gate["status"],
                    message=f"点击发布后触发安全验证，已暂停交由人工完成：{post_gate['reason']}",
                    page_url=str(getattr(page, "url", "") or ""),
                    screenshot_path=shot,
                    filled_fields=filled_fields,
                    validation_issues=issues,
                )

            video_id = captured_publish_ids[0] if captured_publish_ids else None
            shot = await self._best_effort_screenshot(page, "douyin_published")
            return PublishResult(
                platform=self.platform,
                account=payload.account,
                status="published",
                message=(
                    f"抖音作品已提交发布{f'（video_id={video_id}）' if video_id else ''}。"
                    + (
                        " 提示：发布生效后可调用 post_and_pin_comment 立刻置顶冷启动评论。"
                        if payload.pinned_comment
                        else ""
                    )
                ),
                page_url=str(getattr(page, "url", "") or ""),
                screenshot_path=shot,
                video_id=video_id,
                filled_fields=filled_fields,
                validation_issues=issues,
            )
        finally:
            if listener_attached:
                self._detach_response_listener(page, _on_publish_response)

    # ------------------------------------------------------------------
    # Analytics (live XHR JSON interception + DOM scraping fallback)
    # ------------------------------------------------------------------
    async def fetch_analytics(
        self,
        account: str = "main",
        limit: int = 30,
    ) -> list[AnalyticsRecord]:
        """Fetch Douyin video metrics (including bounce_2s_rate) via XHR interception + DOM fallback."""
        page = await self.browser_manager.get_or_open_page(
            account=account,
            url_substring="creator.douyin.com/creator-micro/content/manage",
            open_url=None,
        )

        fetched_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        xhr_payloads: list[dict[str, Any]] = []

        async def _on_analytics_response(response: Any) -> None:
            try:
                url = str(getattr(response, "url", "") or "")
                if not any(pat in url for pat in ANALYTICS_XHR_PATTERNS):
                    return
                status = getattr(response, "status", 200)
                if isinstance(status, int) and status >= 400:
                    return
                data = await response.json()
                if isinstance(data, dict):
                    xhr_payloads.append(data)
            except Exception:
                return

        listener_attached = self._attach_response_listener(page, _on_analytics_response)
        try:
            await page.goto(
                DOUYIN_MANAGE_URL,
                wait_until="domcontentloaded",
                timeout=self.config.default_timeout_ms,
            )
            await _safe_wait(page, 2200)

            gate = await self.browser_manager.detect_captcha_or_login(
                page,
                login_selectors=DOUYIN_LOGIN_SELECTORS,
                captcha_selectors=DOUYIN_CAPTCHA_SELECTORS,
                login_url_keywords=DOUYIN_LOGIN_URL_KEYWORDS,
            )
            if gate["status"] in ("auth_required", "captcha_required"):
                await self._best_effort_screenshot(page, f"douyin_analytics_{gate['status']}")
                raise RuntimeError(f"Douyin {gate['status']}: {gate['reason']}")

            # Parse intercepted XHR payloads
            records = self._merge_analytics_payloads(xhr_payloads, account=account, fetched_at=fetched_at)

            # Scroll once if we need more items and page has more works
            if records and len(records) < limit:
                try:
                    await page.evaluate("() => window.scrollTo(0, document.body.scrollHeight)")
                    await _safe_wait(page, 1200)
                    records = self._merge_analytics_payloads(
                        xhr_payloads, account=account, fetched_at=fetched_at
                    )
                except Exception:
                    pass

            # Enrich missing 2s bounce / completion / avg watch metrics from video stats page if needed
            needs_depth_metrics = bool(records) and all(
                r.bounce_2s_rate is None and r.completion_rate is None and r.avg_watch_seconds is None
                for r in records
            )
            if needs_depth_metrics:
                try:
                    await page.goto(
                        DOUYIN_DATA_VIDEO_URL,
                        wait_until="domcontentloaded",
                        timeout=self.config.default_timeout_ms,
                    )
                    await _safe_wait(page, 1800)
                    enriched = self._merge_analytics_payloads(
                        xhr_payloads, account=account, fetched_at=fetched_at
                    )
                    if enriched:
                        records = enriched
                except Exception as exc:
                    self.logger.debug("Optional Douyin data stats enrichment skipped: %s", exc)

            # Fallback: DOM scraping when XHR interception yielded no items
            if not records:
                records = await self._scrape_analytics_from_dom(
                    page, account=account, fetched_at=fetched_at
                )

            return records[: max(1, int(limit))]
        finally:
            if listener_attached:
                self._detach_response_listener(page, _on_analytics_response)

    # ------------------------------------------------------------------
    # Comment management & pinning
    # ------------------------------------------------------------------
    async def list_comments(
        self,
        video_id: str,
        account: str = "main",
        limit: int = 20,
    ) -> list[CommentItem]:
        """Read audience comments for a video from Douyin Creator Center comment management."""
        page = await self.browser_manager.get_or_open_page(
            account=account,
            url_substring="creator.douyin.com/creator-micro/interactive/comment",
            open_url=None,
        )
        xhr_payloads: list[dict[str, Any]] = []

        async def _on_comment_response(response: Any) -> None:
            try:
                url = str(getattr(response, "url", "") or "")
                if not any(pat in url for pat in COMMENT_LIST_XHR_PATTERNS):
                    return
                data = await response.json()
                if isinstance(data, dict):
                    xhr_payloads.append(data)
            except Exception:
                return

        listener_attached = self._attach_response_listener(page, _on_comment_response)
        try:
            await page.goto(
                DOUYIN_COMMENT_URL,
                wait_until="domcontentloaded",
                timeout=self.config.default_timeout_ms,
            )
            await _safe_wait(page, 1800)

            gate = await self.browser_manager.detect_captcha_or_login(
                page,
                login_selectors=DOUYIN_LOGIN_SELECTORS,
                captcha_selectors=DOUYIN_CAPTCHA_SELECTORS,
                login_url_keywords=DOUYIN_LOGIN_URL_KEYWORDS,
            )
            if gate["status"] in ("auth_required", "captcha_required"):
                await self._best_effort_screenshot(page, f"douyin_comments_{gate['status']}")
                raise RuntimeError(f"Douyin {gate['status']}: {gate['reason']}")

            if video_id:
                await self._select_comment_video(page, video_id)
                await _safe_wait(page, 1200)

            comments: list[CommentItem] = []
            seen_keys: set[str] = set()
            for payload in xhr_payloads:
                for item in parse_douyin_comments_payload(payload, video_id=video_id):
                    key = item.comment_id or f"{item.author}:{item.content}"
                    if key in seen_keys:
                        continue
                    seen_keys.add(key)
                    comments.append(item)

            if not comments:
                comments = await self._scrape_comments_from_dom(page, video_id=video_id)

            return comments[: max(1, int(limit))]
        finally:
            if listener_attached:
                self._detach_response_listener(page, _on_comment_response)

    async def post_comment(
        self,
        video_id: str,
        text: str,
        pin: bool = False,
        account: str = "main",
    ) -> dict[str, Any]:
        """Post a comment under a video and optionally pin it to top (cold-start iron rule)."""
        clean_text = (text or "").strip()
        if not clean_text:
            return {
                "ok": False,
                "platform": self.platform,
                "account": account,
                "video_id": video_id,
                "comment_id": "",
                "text": "",
                "pin_requested": pin,
                "pinned": False,
                "status": "error",
                "message": "评论内容不能为空。",
            }

        page = await self.browser_manager.get_or_open_page(
            account=account,
            url_substring="creator.douyin.com/creator-micro/interactive/comment",
            open_url=DOUYIN_COMMENT_URL,
        )
        await _safe_wait(page, 1500)

        captured_comment_ids: list[str] = []

        async def _on_post_response(response: Any) -> None:
            try:
                url = str(getattr(response, "url", "") or "")
                if not any(pat in url for pat in COMMENT_PUBLISH_XHR_PATTERNS):
                    return
                data = await response.json()
                if not isinstance(data, dict):
                    return
                for cand in (
                    data.get("comment_id"),
                    (data.get("comment") or {}).get("cid") if isinstance(data.get("comment"), dict) else None,
                    (data.get("data") or {}).get("comment_id") if isinstance(data.get("data"), dict) else None,
                ):
                    if cand:
                        captured_comment_ids.append(str(cand))
                        return
            except Exception:
                return

        listener_attached = self._attach_response_listener(page, _on_post_response)
        try:
            gate = await self.browser_manager.detect_captcha_or_login(
                page,
                login_selectors=DOUYIN_LOGIN_SELECTORS,
                captcha_selectors=DOUYIN_CAPTCHA_SELECTORS,
                login_url_keywords=DOUYIN_LOGIN_URL_KEYWORDS,
            )
            if gate["status"] in ("auth_required", "captcha_required"):
                shot = await self._best_effort_screenshot(page, f"douyin_post_comment_{gate['status']}")
                return {
                    "ok": False,
                    "platform": self.platform,
                    "account": account,
                    "video_id": video_id,
                    "comment_id": "",
                    "text": clean_text,
                    "pin_requested": pin,
                    "pinned": False,
                    "status": gate["status"],
                    "screenshot_path": shot,
                    "message": gate["reason"],
                }

            if video_id:
                await self._select_comment_video(page, video_id)
                await _safe_wait(page, 800)

            comment_input_selectors = (
                'textarea[placeholder*="评论"]',
                'textarea[placeholder*="说点什么"]',
                'input[placeholder*="评论"]',
                'div[contenteditable="true"][data-placeholder*="评论"]',
                '[class*="comment-input"] [contenteditable="true"]',
                '[data-e2e="comment-input"] [contenteditable="true"]',
                '.public-DraftEditor-content[contenteditable="true"]',
            )
            filled_sel = await safe_fill_text(
                page,
                comment_input_selectors,
                clean_text,
                clear=True,
                timeout_ms=3500,
            )

            # Fallback to the public video page when Creator Center has no top-level comment composer
            used_video_page = False
            if not filled_sel and video_id:
                video_url = DOUYIN_VIDEO_URL_TEMPLATE.format(video_id=video_id)
                await page.goto(
                    video_url,
                    wait_until="domcontentloaded",
                    timeout=self.config.default_timeout_ms,
                )
                await _safe_wait(page, 1800)
                used_video_page = True
                video_gate = await self.browser_manager.detect_captcha_or_login(
                    page,
                    login_selectors=DOUYIN_LOGIN_SELECTORS,
                    captcha_selectors=DOUYIN_CAPTCHA_SELECTORS,
                    login_url_keywords=DOUYIN_LOGIN_URL_KEYWORDS,
                )
                if video_gate["status"] in ("auth_required", "captcha_required"):
                    shot = await self._best_effort_screenshot(
                        page, f"douyin_video_comment_{video_gate['status']}"
                    )
                    return {
                        "ok": False,
                        "platform": self.platform,
                        "account": account,
                        "video_id": video_id,
                        "comment_id": "",
                        "text": clean_text,
                        "pin_requested": pin,
                        "pinned": False,
                        "status": video_gate["status"],
                        "screenshot_path": shot,
                        "message": video_gate["reason"],
                    }
                filled_sel = await safe_fill_text(
                    page,
                    (
                        '[data-e2e="comment-input"] .public-DraftEditor-content[contenteditable="true"]',
                        '[data-e2e="comment-input"] [contenteditable="true"]',
                        'div[contenteditable="true"][data-placeholder*="善语"]',
                        'div[contenteditable="true"][data-placeholder*="评论"]',
                        *comment_input_selectors,
                    ),
                    clean_text,
                    clear=True,
                    timeout_ms=5000,
                )

            if not filled_sel:
                shot = await self._best_effort_screenshot(page, "douyin_comment_input_missing")
                return {
                    "ok": False,
                    "platform": self.platform,
                    "account": account,
                    "video_id": video_id,
                    "comment_id": "",
                    "text": clean_text,
                    "pin_requested": pin,
                    "pinned": False,
                    "status": "error",
                    "screenshot_path": shot,
                    "message": "未找到抖音评论输入框。",
                }

            send_sel = await safe_click(
                page,
                (
                    'button:text-is("发送")',
                    'button:has-text("发送")',
                    'button:text-is("评论")',
                    '[class*="comment-submit"]',
                    '[data-e2e="comment-post-btn"]',
                ),
                timeout_ms=3500,
            )
            if not send_sel:
                try:
                    await page.keyboard.press("Enter")
                except Exception:
                    pass
            await _safe_wait(page, 1500)

            comment_id = captured_comment_ids[0] if captured_comment_ids else ""
            pinned = False
            if pin:
                pinned = await self._pin_comment_on_page(
                    page,
                    video_id=video_id,
                    comment_id=comment_id,
                    text_snippet=clean_text[:20],
                    navigate_to_creator_center=used_video_page,
                )

            shot = await self._best_effort_screenshot(page, "douyin_post_comment")
            return {
                "ok": True,
                "platform": self.platform,
                "account": account,
                "video_id": video_id,
                "comment_id": comment_id,
                "text": clean_text,
                "pin_requested": pin,
                "pinned": pinned,
                "status": "ok",
                "screenshot_path": shot,
                "message": (
                    "评论已发布并成功置顶。"
                    if (pin and pinned)
                    else (
                        "评论已发布，但未能自动点击「置顶」，请在抖音创作者评论管理中手动置顶。"
                        if pin
                        else "评论已发布。"
                    )
                ),
            }
        finally:
            if listener_attached:
                self._detach_response_listener(page, _on_post_response)

    async def reply_comment(
        self,
        video_id: str,
        comment_id: str,
        text: str,
        account: str = "main",
    ) -> dict[str, Any]:
        """Reply to a specific audience comment via Douyin Creator Center comment management."""
        clean_text = (text or "").strip()
        if not clean_text:
            return {
                "ok": False,
                "platform": self.platform,
                "account": account,
                "video_id": video_id,
                "comment_id": comment_id,
                "reply_text": "",
                "status": "error",
                "message": "回复内容不能为空。",
            }

        page = await self.browser_manager.get_or_open_page(
            account=account,
            url_substring="creator.douyin.com/creator-micro/interactive/comment",
            open_url=DOUYIN_COMMENT_URL,
        )
        await _safe_wait(page, 1500)

        gate = await self.browser_manager.detect_captcha_or_login(
            page,
            login_selectors=DOUYIN_LOGIN_SELECTORS,
            captcha_selectors=DOUYIN_CAPTCHA_SELECTORS,
            login_url_keywords=DOUYIN_LOGIN_URL_KEYWORDS,
        )
        if gate["status"] in ("auth_required", "captcha_required"):
            shot = await self._best_effort_screenshot(page, f"douyin_reply_{gate['status']}")
            return {
                "ok": False,
                "platform": self.platform,
                "account": account,
                "video_id": video_id,
                "comment_id": comment_id,
                "reply_text": clean_text,
                "status": gate["status"],
                "screenshot_path": shot,
                "message": gate["reason"],
            }

        if video_id:
            await self._select_comment_video(page, video_id)
            await _safe_wait(page, 800)

        # Locate the target comment card and click its 回复 button via single combined find_first_locator
        reply_clicked = False
        if comment_id:
            card_selectors = (
                f'[data-comment-id="{comment_id}"]',
                f'[id*="{comment_id}"]',
            )
            card_hit = await find_first_locator(page, card_selectors, timeout_ms=2000, state="attached")
            if card_hit is not None:
                card_loc, _ = card_hit
                btn_hit = await find_first_locator(
                    card_loc,
                    ('button:has-text("回复")', 'span:text-is("回复")', 'text=回复'),
                    timeout_ms=2000,
                    state="visible",
                )
                if btn_hit is not None:
                    reply_clicked = await _native_or_normal_click(page, btn_hit[0], timeout_ms=3000)

        if not reply_clicked:
            clicked_sel = await safe_click(
                page,
                (
                    'button:text-is("回复")',
                    'span:text-is("回复")',
                    'div:text-is("回复")',
                    'text=回复',
                ),
                timeout_ms=4000,
            )
            reply_clicked = bool(clicked_sel)

        if not reply_clicked:
            shot = await self._best_effort_screenshot(page, "douyin_reply_btn_missing")
            return {
                "ok": False,
                "platform": self.platform,
                "account": account,
                "video_id": video_id,
                "comment_id": comment_id,
                "reply_text": clean_text,
                "status": "error",
                "screenshot_path": shot,
                "message": f"未找到评论 {comment_id} 对应的「回复」按钮。",
            }

        await _safe_wait(page, 400)
        filled_sel = await safe_fill_text(
            page,
            (
                'textarea[placeholder*="回复"]',
                'input[placeholder*="回复"]',
                'div[contenteditable="true"][data-placeholder*="回复"]',
                'textarea[placeholder*="评论"]',
                'div[contenteditable="true"]',
            ),
            clean_text,
            clear=True,
            timeout_ms=4000,
        )
        if not filled_sel:
            shot = await self._best_effort_screenshot(page, "douyin_reply_input_missing")
            return {
                "ok": False,
                "platform": self.platform,
                "account": account,
                "video_id": video_id,
                "comment_id": comment_id,
                "reply_text": clean_text,
                "status": "error",
                "screenshot_path": shot,
                "message": "未找到回复输入框。",
            }

        sent_sel = await safe_click(
            page,
            (
                'button:text-is("发送")',
                'button:has-text("发送")',
                'button.semi-button-primary:has-text("回复")',
            ),
            timeout_ms=4000,
        )
        if not sent_sel:
            try:
                await page.keyboard.press("Enter")
            except Exception:
                pass
        await _safe_wait(page, 1000)

        shot = await self._best_effort_screenshot(page, "douyin_reply_sent")
        return {
            "ok": True,
            "platform": self.platform,
            "account": account,
            "video_id": video_id,
            "comment_id": comment_id,
            "reply_text": clean_text,
            "status": "ok",
            "screenshot_path": shot,
            "message": f"已回复评论 {comment_id}。",
        }

    # ------------------------------------------------------------------
    # Internal publish helpers
    # ------------------------------------------------------------------
    async def _check_gate_for_publish(
        self,
        page: Any,
        payload: PublishPayload,
        issues: list[ValidationIssue],
        filled_fields: dict[str, Any],
    ) -> PublishResult | None:
        gate = await self.browser_manager.detect_captcha_or_login(
            page,
            login_selectors=DOUYIN_LOGIN_SELECTORS,
            captcha_selectors=DOUYIN_CAPTCHA_SELECTORS,
            login_url_keywords=DOUYIN_LOGIN_URL_KEYWORDS,
        )
        if gate["status"] in ("auth_required", "captcha_required"):
            shot = await self._best_effort_screenshot(page, f"douyin_{gate['status']}")
            return PublishResult(
                platform=self.platform,
                account=payload.account,
                status=gate["status"],
                message=gate["reason"],
                page_url=str(getattr(page, "url", "") or ""),
                screenshot_path=shot,
                filled_fields=filled_fields,
                validation_issues=issues,
            )
        return None

    async def _wait_for_upload_ready(
        self,
        page: Any,
        video_path: str,
        *,
        wait_complete: bool = False,
    ) -> bool:
        """Wait for publish form render (max 15s); only wait for 100% upload when wait_complete=True."""
        # Step 1: Wait ONCE via combined .or_() locator for title/editor form to mount (max 15s).
        form_hit = await find_first_locator(
            page,
            PUBLISH_FORM_READY_SELECTORS,
            timeout_ms=15_000,
            state="visible",
        )
        form_ready = form_hit is not None

        # Non-blocking review mode: NEVER wait for 100% upload/transcode completion!
        if not wait_complete:
            return form_ready

        # Step 2 (draft/publish or explicit wait_for_upload_complete=True): wait for upload completion.
        max_wait_s = max(5.0, min(self.config.upload_timeout_ms / 1000.0, 600.0))
        poll_interval_ms = 1500
        max_polls = max(3, int(max_wait_s * 1000 / poll_interval_ms))
        retried_once = False

        reupload_selectors = (
            '[class^="long-card"] div:has-text("重新上传")',
            '[class*="upload-card"] div:has-text("重新上传")',
            'text=重新上传',
        )
        failed_selectors = (
            'div.progress-div :has-text("上传失败")',
            'text=上传失败',
        )
        uploading_selectors = (
            'div.progress-div',
            '[class*="upload-progress"]',
            'text=上传中',
            'text=文件解析中',
        )

        for _ in range(max_polls):
            if await find_first_locator(page, reupload_selectors, timeout_ms=250, state="attached") is not None:
                return True

            if (
                not retried_once
                and await find_first_locator(page, failed_selectors, timeout_ms=200, state="attached") is not None
            ):
                retried_once = True
                self.logger.warning("Douyin upload reported failure; retrying file upload once.")
                await safe_upload_file(page, VIDEO_UPLOAD_INPUT_SELECTORS, video_path, timeout_ms=10_000)
                await _safe_wait(page, poll_interval_ms)
                continue

            if await find_first_locator(page, uploading_selectors, timeout_ms=250, state="visible") is None:
                return True

            await _safe_wait(page, poll_interval_ms)

        return form_ready

    async def _fill_title(self, page: Any, effective_title: str) -> dict[str, Any]:
        """Fill Douyin title via ONE combined find_first_locator wait + input_value() verification."""
        hit = await find_first_locator(
            page,
            TITLE_INPUT_SELECTORS,
            timeout_ms=6000,
            state="visible",
        )
        if hit is None:
            return {
                "ok": False,
                "selector": None,
                "value": "",
                "verified": False,
                "used_keyboard_fallback": False,
            }

        title_loc, title_sel = hit
        try:
            await title_loc.scroll_into_view_if_needed(timeout=1500)
        except Exception:
            pass

        used_keyboard_fallback = False
        verified = False
        try:
            await title_loc.click(timeout=3000)
        except Exception:
            pass

        try:
            await title_loc.fill("")
            await title_loc.fill(effective_title)
            verified = True
        except Exception:
            verified = False

        # Verify controlled React input state via input_value(); fallback to Ctrl+A + keyboard.type
        actual_val: str | None = None
        if hasattr(title_loc, "input_value"):
            try:
                raw_val = await title_loc.input_value(timeout=1500)
                if isinstance(raw_val, str):
                    actual_val = raw_val
            except Exception:
                actual_val = None

        if not verified or (actual_val is not None and actual_val.strip() != effective_title):
            used_keyboard_fallback = True
            try:
                await title_loc.click(timeout=2000)
                await page.keyboard.press("Control+A")
                await page.keyboard.press("Backspace")
                await page.keyboard.type(effective_title)
                await _safe_wait(page, 150)
                if hasattr(title_loc, "input_value"):
                    raw_after = await title_loc.input_value(timeout=1500)
                    if isinstance(raw_after, str):
                        if raw_after.strip() != effective_title:
                            await page.keyboard.press("Control+A")
                            await page.keyboard.press("Backspace")
                            await page.keyboard.insert_text(effective_title)
                            await _safe_wait(page, 150)
                            raw_after = await title_loc.input_value(timeout=1500)
                        verified = isinstance(raw_after, str) and raw_after.strip() == effective_title
                else:
                    verified = True
            except Exception:
                verified = False

        return {
            "ok": verified,
            "selector": title_sel,
            "value": effective_title,
            "verified": verified,
            "used_keyboard_fallback": used_keyboard_fallback,
        }

    @staticmethod
    async def _read_editor_text(editor_locator: Any) -> str | None:
        """Read actual text from a live contenteditable editor (returns None on non-DOM mocks)."""
        try:
            val = await editor_locator.evaluate(
                "el => (el && typeof el.innerText === 'string') ? el.innerText : null"
            )
            if isinstance(val, str):
                return val
        except Exception:
            pass
        return None

    async def _dismiss_shepherd_tours(self, page: Any) -> None:
        """Remove only Shepherd onboarding overlays; never touch editor/portal DOM nodes."""
        try:
            await page.evaluate(
                """() => {
                    document.querySelectorAll(
                        '.shepherd-element, .shepherd-modal-overlay-container'
                    ).forEach(el => {
                        if (el.querySelector('input, textarea, [contenteditable="true"]')) return;
                        el.remove();
                    });
                }"""
            )
        except Exception:
            pass

    async def _clear_blocking_overlays(self, page: Any) -> None:
        """Dismiss popovers via Escape/blur and remove guarded Shepherd tour overlays only.

        NEVER removes `[class*="mention-wrapper"]` (which matches Douyin's live Title+Description
        editor container!) and NEVER removes `.semi-portal` nodes (React portal tree).
        """
        try:
            await page.keyboard.press("Escape")
        except Exception:
            pass
        try:
            await page.evaluate(
                """() => {
                    if (document.activeElement && document.activeElement.blur) {
                        document.activeElement.blur();
                    }
                    document.querySelectorAll(
                        '.shepherd-element, .shepherd-modal-overlay-container'
                    ).forEach(el => {
                        if (el.querySelector('input, textarea, [contenteditable="true"]')) return;
                        el.remove();
                    });
                }"""
            )
        except Exception:
            pass
        await _safe_wait(page, 180)

    async def _fill_description_and_hashtags(
        self,
        page: Any,
        *,
        description: str,
        tags: Sequence[str],
    ) -> dict[str, Any]:
        """Fill description and type <=5 `#话题 ` chips via ONE combined find_first_locator wait."""
        cleaned_tags = normalize_douyin_tags(tags, max_count=DOUYIN_MAX_TAGS)
        formatted_tags = format_douyin_hashtags(cleaned_tags, max_count=DOUYIN_MAX_TAGS)

        hit = await find_first_locator(
            page,
            DESCRIPTION_EDITOR_SELECTORS,
            timeout_ms=6000,
            state="visible",
        )
        if hit is None:
            return {
                "ok": False,
                "selector": None,
                "tags_typed": [],
                "formatted_hashtags": formatted_tags,
                "verified": False,
            }

        editor_locator, matched_selector = hit
        try:
            await editor_locator.scroll_into_view_if_needed(timeout=1500)
        except Exception:
            pass
        await editor_locator.click(timeout=3000)
        await _safe_wait(page, 120)

        # Clear any existing editor content
        try:
            await page.keyboard.press("Control+A")
            await page.keyboard.press("Delete")
        except Exception:
            try:
                await editor_locator.fill("")
            except Exception:
                pass

        used_keyboard = False
        try:
            if description:
                await page.keyboard.insert_text(description)
                used_keyboard = True
                if cleaned_tags:
                    await page.keyboard.press("Enter")
                    await page.keyboard.press("Enter")

            # CRITICAL DOUYIN IRON RULE: type each #话题 followed by a Space (' ')
            # so Douyin converts it into a clickable blue topic chip.
            for tag in cleaned_tags:
                await page.keyboard.type(f"#{tag}")
                used_keyboard = True
                await _safe_wait(page, 250)

                # If Douyin's hashtag suggest popup shows an exact match, click it; else commit via Space
                clicked_exact = await self._click_exact_hashtag_suggestion(page, tag)
                if not clicked_exact:
                    await page.keyboard.press("Space")
                else:
                    # Ensure trailing space after chip as well
                    await page.keyboard.press("Space")
                await _safe_wait(page, 120)

            # Close any lingering mention dropdown so subsequent clicks (合集/章节/封面) aren't blocked
            await page.keyboard.press("Escape")
        except Exception:
            used_keyboard = False

        if not used_keyboard:
            # Fallback for simplified mock pages without full keyboard emulation
            combined = compose_douyin_description(description, cleaned_tags)
            try:
                await editor_locator.fill(combined)
            except Exception:
                pass

        # Verify non-empty text on live DOM; if Slate/contenteditable ignored insert_text, retry once via type
        verified = True
        if description or cleaned_tags:
            actual_text = await self._read_editor_text(editor_locator)
            if actual_text is not None and not actual_text.strip():
                try:
                    await editor_locator.click(timeout=2000)
                    await _safe_wait(page, 120)
                    if description:
                        await page.keyboard.type(description)
                        if cleaned_tags:
                            await page.keyboard.press("Enter")
                    for tag in cleaned_tags:
                        await page.keyboard.type(f"#{tag}")
                        await _safe_wait(page, 200)
                        await page.keyboard.press("Space")
                    await page.keyboard.press("Escape")
                except Exception:
                    pass
                recheck = await self._read_editor_text(editor_locator)
                if recheck is not None:
                    verified = bool(recheck.strip())

        return {
            "ok": verified,
            "selector": matched_selector,
            "tags_typed": cleaned_tags,
            "formatted_hashtags": formatted_tags,
            "used_keyboard": used_keyboard,
            "verified": verified,
        }

    async def _click_exact_hashtag_suggestion(self, page: Any, tag: str) -> bool:
        """Click an exact matching hashtag item in `.mention-suggest-mount-dom` if visible."""
        try:
            suggest_items = page.locator(
                '.mention-suggest-mount-dom [class*="tag-hash-view-name-"], '
                '.mention-suggest-mount-dom [role="option"]'
            )
            count = await _safe_count(suggest_items)
            target_lower = tag.lower()
            for idx in range(min(count, 8)):
                item = suggest_items.nth(idx)
                txt = str(await item.inner_text() or "").strip().lstrip("#").strip()
                if txt.lower() == target_lower:
                    await item.click(timeout=1500)
                    return True
        except Exception:
            pass
        return False

    async def _select_collection(self, page: Any, collection_name: str) -> dict[str, Any]:
        """Select an existing Douyin collection (合集) via Semi Design select dropdown."""
        target = collection_name.strip()
        if not target:
            return {"ok": False, "collection": "", "reason": "empty_collection"}

        await self._clear_blocking_overlays(page)
        trigger_sel = await safe_click(page, COLLECTION_TRIGGER_SELECTORS, timeout_ms=4000)
        if not trigger_sel:
            return {
                "ok": False,
                "collection": target,
                "reason": "trigger_not_found",
            }
        await _safe_wait(page, 600)

        option_selectors = (
            f'.semi-select-option.collection-option:has-text("{target}")',
            f'[class*="option-title-"]:text-is("{target}")',
            f'.semi-select-option:has-text("{target}")',
            f'[role="option"]:has-text("{target}")',
            f'text={target}',
        )
        matched_opt = await safe_click(page, option_selectors, timeout_ms=3000)
        if not matched_opt:
            try:
                await page.keyboard.press("Escape")
            except Exception:
                pass
            return {
                "ok": False,
                "collection": target,
                "trigger_selector": trigger_sel,
                "reason": "option_not_found",
            }

        await _safe_wait(page, 300)
        return {
            "ok": True,
            "collection": target,
            "trigger_selector": trigger_sel,
            "option_selector": matched_opt,
        }

    async def _fill_chapters(
        self,
        page: Any,
        chapters: Sequence[ChapterItem],
        *,
        description: str = "",
    ) -> dict[str, Any]:
        """Open Douyin `视频章节` / `添加章节` modal, add each ChapterItem, and save/verify."""
        if not chapters:
            return {"ok": True, "applied": 0, "total": 0, "saved": False}

        await self._clear_blocking_overlays(page)
        entry_sel = await safe_click(page, CHAPTER_ENTRY_SELECTORS, timeout_ms=5000)
        if not entry_sel:
            return {
                "ok": False,
                "applied": 0,
                "total": len(chapters),
                "saved": False,
                "reason": "chapter_entry_not_found",
            }
        await _safe_wait(page, 800)

        modal_hit = await find_first_locator(
            page,
            CHAPTER_MODAL_SELECTORS,
            timeout_ms=3000,
            state="visible",
        )
        scope = modal_hit[0] if modal_hit is not None else page

        # Pause video inside chapter modal so seeking stays exact
        try:
            await page.evaluate(
                """() => {
                    const modal = document.querySelector(
                        '.dy-creator-content-modal-content, .dy-creator-content-modal, .semi-modal'
                    );
                    const vid = (modal || document).querySelector('video');
                    if (vid && !vid.paused) vid.pause();
                }"""
            )
        except Exception:
            pass

        # Clear previously saved chapters if `清空` button is enabled
        clear_btn = scope.locator('[class*="clear-btn-"], button:has-text("清空")').first
        if await _safe_is_visible(clear_btn, timeout_ms=400):
            cls = await _safe_attr(clear_btn, "class")
            aria_dis = await _safe_attr(clear_btn, "aria-disabled")
            if not _is_class_disabled(cls, aria_dis):
                await _native_or_normal_click(page, clear_btn, timeout_ms=2000)
                await _safe_wait(page, 300)
                await safe_click(
                    page,
                    (
                        '.semi-modal-content button:text-is("确定")',
                        '.semi-popover button:text-is("确定")',
                        'button:text-is("清空")',
                    ),
                    timeout_ms=1500,
                )
                await _safe_wait(page, 300)

        # Optional 全文总结 (<=200 UTF-16 chars)
        if description.strip():
            add_abs_btn = scope.locator('[class*="add-abstract-button-"], button:has-text("添加全文总结")').first
            if await _safe_is_visible(add_abs_btn, timeout_ms=300):
                await _native_or_normal_click(page, add_abs_btn, timeout_ms=1500)
                await _safe_wait(page, 250)
            abs_input = scope.locator('[class*="abstract-content-"] textarea').first
            if await _safe_is_visible(abs_input, timeout_ms=300):
                summary, _ = truncate_utf16(re.sub(r"\s+", " ", description).strip(), DOUYIN_MAX_CHAPTER_ABSTRACT_LEN)
                try:
                    await abs_input.fill(summary)
                except Exception:
                    pass

        applied = 0
        truncated_count = 0
        added_details: list[dict[str, Any]] = []

        for ch in chapters:
            target_secs = parse_chapter_seconds(ch)
            # 1. Seek modal <video> to target timestamp (live 2026 Douyin chapter modal)
            try:
                await page.evaluate(
                    """(secs) => {
                        const modal = document.querySelector(
                            '.dy-creator-content-modal-content, .dy-creator-content-modal, .semi-modal'
                        );
                        const vid = (modal || document).querySelector('video');
                        if (!vid) return false;
                        try { if (!vid.paused) vid.pause(); } catch (_) {}
                        const dur = Number.isFinite(vid.duration) && vid.duration > 2
                            ? Math.max(0, Math.floor(vid.duration) - 1)
                            : secs;
                        vid.currentTime = Math.min(secs, dur);
                        vid.dispatchEvent(new Event('timeupdate'));
                        return true;
                    }""",
                    target_secs,
                )
            except Exception:
                pass
            await _safe_wait(page, 250)

            # 2. Click `手动添加` / `添加章节` via ONE combined find_first_locator call
            add_clicked = False
            add_hit = await find_first_locator(
                scope,
                CHAPTER_MANUAL_ADD_SELECTORS,
                timeout_ms=2500,
                state="visible",
            )
            if add_hit is not None:
                btn = add_hit[0]
                cls = await _safe_attr(btn, "class")
                aria_dis = await _safe_attr(btn, "aria-disabled")
                if not _is_class_disabled(cls, aria_dis):
                    add_clicked = await _native_or_normal_click(page, btn, timeout_ms=2500)
            if not add_clicked:
                add_clicked = bool(await safe_click(page, CHAPTER_MANUAL_ADD_SELECTORS, timeout_ms=2000))
            if not add_clicked:
                continue
            await _safe_wait(page, 200)

            # 3. Fallback timestamp input if present in DOM
            ts_input = scope.locator(
                'input[placeholder*="时间"], input[placeholder*="00:00"], [class*="time-input"] input'
            ).first
            if await _safe_is_visible(ts_input, timeout_ms=300):
                try:
                    await ts_input.fill(ch.timestamp or format_chapter_timestamp(target_secs))
                except Exception:
                    pass

            # 4. Fill chapter title (UTF-16 <= 12 chars) + overflow into chapter description (<= 100 chars)
            clean_title = ch.title.strip()
            short_title, was_truncated = truncate_utf16(clean_title, DOUYIN_MAX_CHAPTER_TITLE_LEN)
            if was_truncated:
                truncated_count += 1

            title_filled = await safe_fill_text(
                scope,
                (
                    '[class*="input-mode-"] input[placeholder*="章节名"]',
                    'input[placeholder*="输入章节名"]',
                    'input[placeholder*="章节名"]',
                    'input[placeholder*="章节标题"]',
                ),
                short_title,
                clear=True,
                timeout_ms=2500,
            )
            if not title_filled:
                continue

            if was_truncated:
                full_desc_val, _ = truncate_utf16(clean_title, DOUYIN_MAX_CHAPTER_DESC_LEN)
                await safe_fill_text(
                    scope,
                    (
                        '[class*="input-mode-"] textarea[placeholder*="章节简介"]',
                        'textarea[placeholder*="输入章节简介"]',
                        'textarea[placeholder*="章节简介"]',
                    ),
                    full_desc_val,
                    clear=True,
                    timeout_ms=1200,
                )

            await _safe_wait(page, 150)

            # 5. Click inline confirm (`确定`)
            inline_confirmed = await safe_click(
                scope,
                (
                    '[class*="input-mode-"] [class*="confirm-btn-"]',
                    '[class*="input-mode-"] button:has-text("确定")',
                    '[class*="input-mode-"] div:text-is("确定")',
                    'button:text-is("确定")',
                ),
                timeout_ms=2500,
            )
            if inline_confirmed:
                applied += 1
                added_details.append(
                    {
                        "timestamp": ch.timestamp or format_chapter_timestamp(target_secs),
                        "seconds": target_secs,
                        "title_filled": short_title,
                        "original_title": clean_title,
                        "truncated": was_truncated,
                    }
                )
            await _safe_wait(page, 150)

        # 6. Click modal `保存` button and verify
        saved = False
        if applied > 0:
            save_sel = await safe_click(
                scope,
                (
                    'button[class*="confirm-btn-"]:has-text("保存")',
                    'button.semi-button-primary:has-text("保存")',
                    'button:text-is("保存")',
                    'button:has-text("保存")',
                ),
                timeout_ms=3500,
            )
            saved = bool(save_sel)
            await _safe_wait(page, 600)

        return {
            "ok": applied > 0 and saved,
            "entry_selector": entry_sel,
            "applied": applied,
            "total": len(chapters),
            "truncated_count": truncated_count,
            "saved": saved,
            "chapters": added_details,
        }

    async def _upload_cover(
        self,
        page: Any,
        *,
        cover_path: str | None = None,
        cover_portrait_path: str | None = None,
    ) -> dict[str, Any]:
        """Upload custom 16:9/4:3 and/or 3:4 cover through Douyin's cover modal."""
        if not cover_path and not cover_portrait_path:
            return {"ok": True, "skipped": True}

        await self._clear_blocking_overlays(page)
        trigger_sel = await safe_click(page, COVER_TRIGGER_SELECTORS, timeout_ms=4000)
        if not trigger_sel:
            return {"ok": False, "reason": "cover_trigger_not_found"}
        await _safe_wait(page, 800)

        uploaded: list[str] = []
        if cover_path:
            await safe_click(
                page,
                (
                    'div.dy-creator-content-modal :text-is("设置横封面")',
                    'text=设置横封面',
                ),
                timeout_ms=1500,
            )
            await _safe_wait(page, 300)
            sel = await safe_upload_file(page, COVER_FILE_INPUT_SELECTORS, cover_path, timeout_ms=5000)
            if sel:
                uploaded.append(f"landscape:{Path(cover_path).name}")
                await _safe_wait(page, 1200)

        if cover_portrait_path:
            await safe_click(
                page,
                (
                    'div.dy-creator-content-modal button:has-text("设置竖封面")',
                    'div.dy-creator-content-modal :text-is("设置竖封面")',
                    'text=设置竖封面',
                ),
                timeout_ms=2500,
            )
            await _safe_wait(page, 500)
            sel = await safe_upload_file(
                page, COVER_FILE_INPUT_SELECTORS, cover_portrait_path, timeout_ms=5000
            )
            if sel:
                uploaded.append(f"portrait:{Path(cover_portrait_path).name}")
                await _safe_wait(page, 1200)

        if not uploaded:
            return {
                "ok": False,
                "trigger_selector": trigger_sel,
                "reason": "cover_file_input_not_found",
            }

        # Wait briefly for `完成` button to leave disabled state, then click
        finish_btn = page.locator(
            'div.dy-creator-content-modal button:text-is("完成"), '
            'div.dy-creator-content-modal button.semi-button:has-text("完成"), '
            'button:text-is("完成")'
        ).first
        for _ in range(12):
            cls = await _safe_attr(finish_btn, "class")
            aria_dis = await _safe_attr(finish_btn, "aria-disabled")
            if not _is_class_disabled(cls, aria_dis):
                break
            await _safe_wait(page, 400)

        confirmed = await _native_or_normal_click(page, finish_btn, timeout_ms=4000)
        await _safe_wait(page, 800)

        # Handle optional secondary confirmation modal ("确定完成？")
        await safe_click(
            page,
            (
                '.semi-modal-content button:text-is("确定")',
                '.semi-modal-content button:text-is("确认")',
                '.semi-modal-content button:text-is("仍然完成")',
            ),
            timeout_ms=1500,
        )
        await _safe_wait(page, 500)

        return {
            "ok": bool(uploaded and confirmed),
            "trigger_selector": trigger_sel,
            "uploaded": uploaded,
            "confirmed": confirmed,
        }

    async def _apply_original_toggle(self, page: Any, is_original: bool) -> dict[str, Any]:
        """Set original declaration switch via ONE combined find_first_locator check if rendered."""
        hit = await find_first_locator(
            page,
            ORIGINAL_SWITCH_SELECTORS,
            timeout_ms=1500,
            state="visible",
        )
        if hit is not None:
            loc, sel = hit
            cls = await _safe_attr(loc, "class")
            aria_checked = await _safe_attr(loc, "aria-checked")
            currently_checked = ("checked" in cls.lower()) or (aria_checked.lower() == "true")
            if currently_checked != is_original:
                await _native_or_normal_click(page, loc, timeout_ms=2500)
            return {"ok": True, "selector": sel, "is_original": is_original}
        return {"ok": True, "skipped": True, "reason": "original_toggle_not_rendered"}

    async def _apply_self_declaration(self, page: Any, declaration: str) -> dict[str, Any]:
        """Select a Douyin self-declaration radio option (e.g. '内容由AI生成') when requested."""
        await self._clear_blocking_overlays(page)
        entry = await safe_click(
            page,
            (
                'text=请选择自主声明',
                'text=请选择声明类型',
                'text=添加自主声明',
                'text=自主声明',
            ),
            timeout_ms=2500,
        )
        if not entry:
            return {"ok": False, "declaration": declaration, "reason": "entry_not_found"}
        await _safe_wait(page, 600)
        opt = await safe_click(
            page,
            (
                f'.semi-modal-content label.semi-radio:has-text("{declaration}")',
                f'.semi-modal-content :text-is("{declaration}")',
                f'text={declaration}',
            ),
            timeout_ms=2500,
        )
        if not opt:
            await safe_click(page, ('.semi-modal-close', 'button:text-is("取消")'), timeout_ms=1000)
            return {"ok": False, "declaration": declaration, "reason": "option_not_found"}
        await _safe_wait(page, 300)
        confirm = await safe_click(
            page,
            (
                '.semi-modal-content button.semi-button-primary:has-text("确定")',
                '.semi-modal-content button:text-is("确定")',
            ),
            timeout_ms=2500,
        )
        return {"ok": bool(confirm), "declaration": declaration}

    async def _apply_schedule(self, page: Any, publish_dt: datetime) -> dict[str, Any]:
        """Enable `定时发布` radio and fill 'YYYY-MM-DD HH:MM'."""
        radio_sel = await safe_click(
            page,
            (
                "[class^='radio']:has-text('定时发布')",
                "label:has-text('定时发布')",
                "text=定时发布",
            ),
            timeout_ms=3000,
        )
        if not radio_sel:
            return {"ok": False, "reason": "schedule_radio_not_found"}
        await _safe_wait(page, 500)
        formatted = publish_dt.strftime("%Y-%m-%d %H:%M")
        input_sel = await safe_fill_text(
            page,
            (
                '.semi-input[placeholder="日期和时间"]',
                'input[placeholder*="日期和时间"]',
                'input[placeholder*="发布时间"]',
            ),
            formatted,
            clear=True,
            press_enter=True,
            timeout_ms=3000,
        )
        return {"ok": bool(input_sel), "schedule_at": formatted, "selector": input_sel}

    # ------------------------------------------------------------------
    # Internal analytics & comment helpers
    # ------------------------------------------------------------------
    @staticmethod
    def _merge_analytics_payloads(
        payloads: Sequence[dict[str, Any]],
        *,
        account: str,
        fetched_at: str,
    ) -> list[AnalyticsRecord]:
        """Deduplicate and merge work-list + data-stats XHR payloads into AnalyticsRecord list."""
        ordered_keys: list[str] = []
        by_key: dict[str, AnalyticsRecord] = {}

        for payload in payloads:
            for rec in parse_douyin_work_list_payload(payload, account=account, fetched_at=fetched_at):
                key = rec.video_id or rec.title
                if key not in by_key:
                    ordered_keys.append(key)
                    by_key[key] = rec
                    continue
                existing = by_key[key]
                merged = existing.model_copy(
                    update={
                        "published_at": existing.published_at or rec.published_at,
                        "plays": max(existing.plays, rec.plays),
                        "likes": max(existing.likes, rec.likes),
                        "comments": max(existing.comments, rec.comments),
                        "favorites": max(existing.favorites, rec.favorites),
                        "shares": max(existing.shares, rec.shares),
                        "new_followers": max(existing.new_followers, rec.new_followers),
                        "avg_watch_seconds": (
                            existing.avg_watch_seconds
                            if existing.avg_watch_seconds is not None
                            else rec.avg_watch_seconds
                        ),
                        "completion_rate": (
                            existing.completion_rate
                            if existing.completion_rate is not None
                            else rec.completion_rate
                        ),
                        "bounce_2s_rate": (
                            existing.bounce_2s_rate
                            if existing.bounce_2s_rate is not None
                            else rec.bounce_2s_rate
                        ),
                        "url": existing.url or rec.url,
                    }
                )
                by_key[key] = merged

        return [by_key[k] for k in ordered_keys]

    async def _scrape_analytics_from_dom(
        self,
        page: Any,
        *,
        account: str,
        fetched_at: str,
    ) -> list[AnalyticsRecord]:
        """Fallback DOM scraper for Douyin Creator Center work management / video data cards."""
        try:
            raw_rows = await page.evaluate(
                """() => {
                    const cardSelectors = [
                        '[class*="video-card"]',
                        '[class*="content-card"]',
                        '[class*="info-card"]',
                        '[class*="item-card"]',
                        'table tbody tr',
                    ];
                    let nodes = [];
                    for (const sel of cardSelectors) {
                        const found = Array.from(document.querySelectorAll(sel));
                        if (found.length > 0) {
                            nodes = found;
                            break;
                        }
                    }
                    return nodes.map(node => {
                        const titleEl = node.querySelector(
                            '[class*="title"], [class*="desc"], a, td'
                        );
                        const linkEl = node.querySelector('a[href*="/video/"]');
                        return {
                            title: (titleEl ? titleEl.innerText : '').trim(),
                            href: linkEl ? linkEl.getAttribute('href') : '',
                            video_id: node.getAttribute('data-item-id') || node.getAttribute('data-aweme-id') || '',
                            text: (node.innerText || '').trim(),
                        };
                    });
                }"""
            )
        except Exception:
            return []

        if not isinstance(raw_rows, list):
            return []

        records: list[AnalyticsRecord] = []
        for row in raw_rows:
            if not isinstance(row, dict):
                continue
            # Support both already-structured mock dicts AND raw card text blocks
            if any(k in row for k in ("plays", "play_count", "likes", "digg_count", "bounce_2s_rate")):
                parsed = parse_douyin_analytics_item(row, account=account, fetched_at=fetched_at)
                if parsed is not None:
                    records.append(parsed)
                continue

            card_text = str(row.get("text") or "")
            title = str(row.get("title") or "").strip()
            if not title and card_text:
                title = card_text.splitlines()[0].strip()
            if not title:
                continue

            href = str(row.get("href") or "")
            vid_match = re.search(r"/video/(\d+)", href)
            video_id = str(row.get("video_id") or (vid_match.group(1) if vid_match else "")).strip()

            def _extract_label_val(pattern: str, text_blob: str = card_text) -> str | None:
                m = re.search(pattern, text_blob)
                return m.group(1) if m else None

            plays_s = _extract_label_val(r"(?:播放|浏览)[^\d-]*([0-9.,万亿wWkK千]+)")
            likes_s = _extract_label_val(r"(?:点赞|赞)[^\d-]*([0-9.,万亿wWkK千]+)")
            comments_s = _extract_label_val(r"评论[^\d-]*([0-9.,万亿wWkK千]+)")
            favs_s = _extract_label_val(r"收藏[^\d-]*([0-9.,万亿wWkK千]+)")
            shares_s = _extract_label_val(r"(?:分享|转发)[^\d-]*([0-9.,万亿wWkK千]+)")
            fans_s = _extract_label_val(r"(?:涨粉|新增粉丝|\+粉)[^\d+-]*([+-]?[0-9.,万亿wWkK千]+)")
            avg_s = _extract_label_val(r"平均播放时长[^\d]*([0-9.:分秒ms]+)")
            comp_s = _extract_label_val(r"(?:完播率|平均播放占比)[^\d]*([0-9.]+%?)")
            bounce_s = _extract_label_val(r"2秒跳出率[^\d]*([0-9.]+%?)")
            pub_s = _extract_label_val(r"(\d{4}[-/]\d{2}[-/]\d{2}(?:\s+\d{2}:\d{2})?)")

            records.append(
                AnalyticsRecord(
                    platform="douyin",
                    account=account,
                    video_id=video_id,
                    title=title,
                    published_at=(pub_s or "").replace("/", "-"),
                    plays=parse_cn_number(plays_s),
                    likes=parse_cn_number(likes_s),
                    comments=parse_cn_number(comments_s),
                    favorites=parse_cn_number(favs_s),
                    shares=parse_cn_number(shares_s),
                    new_followers=parse_cn_number(fans_s),
                    avg_watch_seconds=_normalize_watch_seconds(avg_s),
                    completion_rate=_normalize_rate_percent(comp_s),
                    bounce_2s_rate=_normalize_rate_percent(bounce_s),
                    url=DOUYIN_VIDEO_URL_TEMPLATE.format(video_id=video_id) if video_id.isdigit() else "",
                    fetched_at=fetched_at,
                    raw=row,
                )
            )
        return records

    async def _select_comment_video(self, page: Any, video_id: str) -> bool:
        """Select a specific video inside Douyin Creator Center comment management if picker exists."""
        if not video_id:
            return False
        direct = await safe_click(
            page,
            (
                f'[data-item-id="{video_id}"]',
                f'[data-aweme-id="{video_id}"]',
            ),
            timeout_ms=1200,
        )
        if direct:
            return True
        picker_opened = await safe_click(
            page,
            (
                'text=选择作品',
                'text=全部作品',
                '[class*="video-select"]',
                '[class*="work-select"]',
            ),
            timeout_ms=1500,
        )
        if not picker_opened:
            return False
        await _safe_wait(page, 400)
        picked = await safe_click(
            page,
            (
                f'[data-item-id="{video_id}"]',
                f'[class*="item"]:has-text("{video_id}")',
            ),
            timeout_ms=1500,
        )
        return bool(picked)

    async def _scrape_comments_from_dom(self, page: Any, *, video_id: str) -> list[CommentItem]:
        """Fallback DOM scraper for Douyin Creator Center comment management list."""
        try:
            raw_rows = await page.evaluate(
                """() => {
                    const selectors = [
                        '[class*="comment-item"]',
                        '[class*="comment-card"]',
                        '[class*="CommentItem"]',
                    ];
                    let nodes = [];
                    for (const sel of selectors) {
                        const found = Array.from(document.querySelectorAll(sel));
                        if (found.length > 0) {
                            nodes = found;
                            break;
                        }
                    }
                    return nodes.map(node => ({
                        comment_id: node.getAttribute('data-comment-id') || node.getAttribute('id') || '',
                        author: (node.querySelector('[class*="user"], [class*="author"], [class*="name"]')?.innerText || '').trim(),
                        content: (node.querySelector('[class*="content"], [class*="text"]')?.innerText || node.innerText || '').trim(),
                        likes: (node.querySelector('[class*="like"], [class*="digg"]')?.innerText || '0').trim(),
                        created_at: (node.querySelector('[class*="time"], [class*="date"]')?.innerText || '').trim(),
                        is_pinned: (node.innerText || '').includes('置顶'),
                    }));
                }"""
            )
        except Exception:
            return []

        if not isinstance(raw_rows, list):
            return []

        items: list[CommentItem] = []
        for row in raw_rows:
            if not isinstance(row, dict):
                continue
            content = str(row.get("content") or "").strip()
            if not content:
                continue
            items.append(
                CommentItem(
                    platform="douyin",
                    video_id=video_id,
                    comment_id=str(row.get("comment_id") or "").strip(),
                    author=str(row.get("author") or "").strip(),
                    content=content,
                    likes=parse_cn_number(row.get("likes")),
                    created_at=str(row.get("created_at") or "").strip(),
                    is_pinned=bool(row.get("is_pinned")),
                )
            )
        return items

    async def _pin_comment_on_page(
        self,
        page: Any,
        *,
        video_id: str,
        comment_id: str,
        text_snippet: str,
        navigate_to_creator_center: bool = False,
    ) -> bool:
        """Locate a newly posted comment and click `置顶` (direct or via More menu)."""
        if navigate_to_creator_center:
            try:
                await page.goto(
                    DOUYIN_COMMENT_URL,
                    wait_until="domcontentloaded",
                    timeout=self.config.default_timeout_ms,
                )
                await _safe_wait(page, 1500)
                if video_id:
                    await self._select_comment_video(page, video_id)
                    await _safe_wait(page, 800)
            except Exception:
                pass

        # Narrow scope to matching comment card if identifiable
        scope: Any = page
        card_candidates: list[str] = []
        if comment_id:
            card_candidates.append(f'[data-comment-id="{comment_id}"]')
        if text_snippet:
            safe_snip = json.dumps(text_snippet, ensure_ascii=False)
            card_candidates.append(f'[class*="comment-item"]:has-text({safe_snip})')
            card_candidates.append(f'[class*="comment-card"]:has-text({safe_snip})')

        if card_candidates:
            card_hit = await find_first_locator(page, card_candidates, timeout_ms=1500, state="attached")
            if card_hit is not None:
                scope = card_hit[0]

        # Attempt 1: direct `置顶` action button
        pinned_sel = await safe_click(
            scope,
            (
                'button:text-is("置顶")',
                'span:text-is("置顶")',
                'div:text-is("置顶")',
                'button:has-text("置顶")',
                'text=置顶',
            ),
            timeout_ms=2500,
        )

        # Attempt 2: open `...` / `更多` menu inside comment item, then click `置顶`
        if not pinned_sel:
            more_sel = await safe_click(
                scope,
                (
                    '.more-action-icon',
                    '[class*="more-icon"]',
                    '[class*="operation"]',
                    '[aria-label*="更多"]',
                ),
                timeout_ms=2000,
            )
            if more_sel:
                await _safe_wait(page, 350)
                pinned_sel = await safe_click(
                    page,
                    (
                        'li:has-text("置顶")',
                        'span:text-is("置顶")',
                        'div:text-is("置顶")',
                        'text=置顶',
                    ),
                    timeout_ms=2500,
                )

        if not pinned_sel:
            return False

        await _safe_wait(page, 400)
        # Confirm optional pin dialog
        await safe_click(
            page,
            (
                '.semi-modal-content button:text-is("确定")',
                '.semi-modal-content button:text-is("确认置顶")',
                'button:text-is("确认")',
            ),
            timeout_ms=1500,
        )
        await _safe_wait(page, 400)
        return True

    async def _extract_nickname(self, page: Any) -> str:
        hit = await find_first_locator(
            page,
            DOUYIN_NICKNAME_SELECTORS,
            timeout_ms=1500,
            state="visible",
        )
        if hit is not None:
            try:
                txt = str(await hit[0].inner_text() or "").strip()
                if txt:
                    return txt
            except Exception:
                pass
        return ""

    async def _best_effort_screenshot(
        self,
        page: Any,
        name: str,
        *,
        full_page: bool = False,
    ) -> str | None:
        try:
            return await self.browser_manager.save_screenshot(page, name, full_page=full_page)
        except Exception as exc:
            self.logger.debug("Screenshot '%s' skipped: %s", name, exc)
            return None

    @staticmethod
    def _attach_response_listener(page: Any, callback: Any) -> bool:
        try:
            if hasattr(page, "on") and callable(page.on):
                page.on("response", callback)
                return True
        except Exception:
            pass
        return False

    @staticmethod
    def _detach_response_listener(page: Any, callback: Any) -> None:
        try:
            if hasattr(page, "remove_listener") and callable(page.remove_listener):
                page.remove_listener("response", callback)
        except Exception:
            pass


__all__ = [
    "DOUYIN_MAX_CHAPTERS",
    "DOUYIN_MAX_CHAPTER_TITLE_LEN",
    "DOUYIN_MAX_DESCRIPTION_LEN",
    "DOUYIN_MAX_TAGS",
    "DOUYIN_MAX_TITLE_LEN",
    "DOUYIN_MIN_CHAPTER_GAP_SECONDS",
    "DouyinAdapter",
    "compose_douyin_description",
    "detect_douyin_open_cli",
    "format_chapter_timestamp",
    "format_douyin_hashtags",
    "normalize_douyin_tags",
    "parse_douyin_analytics_item",
    "parse_douyin_comments_payload",
    "parse_douyin_work_list_payload",
    "plan_douyin_chapters",
    "run_douyin_open_cli",
    "truncate_utf16",
    "utf16_len",
]
