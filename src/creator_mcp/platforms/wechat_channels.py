"""WeChat Channels (微信视频号) creator platform adapter for creator-mcp.

Targets https://channels.weixin.qq.com/ with 2026-accurate DOM/micro-frontend handling
(<wujie-app> Shadow DOM + micro-app iframe fallbacks via single-wait find_first_locator),
CDP >50 MB safe file injection (set_input_files_cdp_safe), non-blocking review mode,
opt-in cover upload (upload_cover=False default), strict user iron rules,
QR-login detection without bypass, XHR+DOM creator analytics (explicitly distinguishing
喜欢 hearts ❤️ vs 赞/推荐 likes 👍 vs 转发 shares ↗️), and comment management.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

from creator_mcp.models import (
    AnalyticsRecord,
    CommentItem,
    PlatformName,
    PublishPayload,
    PublishResult,
    ValidationIssue,
)
from creator_mcp.platforms.base import (
    BasePlatformAdapter,
    check_zero_episode_number_rule,
    copy_to_clipboard,
    find_first_locator,
    parse_cn_number,
    parse_cn_percent,
    safe_click,
    set_input_files_cdp_safe,
)

# ---------------------------------------------------------------------------
# Constants & 2026 WeChat Channels platform rules
# ---------------------------------------------------------------------------

AUTO_SKIP_LONG_VIDEO_MESSAGE = (
    "按铁律自动跳过微信视频号超15分钟/长片专栏长片；如需强发请传 force_long_video=True"
)
QR_LOGIN_MESSAGE = "请使用微信扫码登录视频号助手"

LONG_VIDEO_MAX_SECONDS: float = 900.0  # 15 minutes
SKIPPED_SERIES_NAMES: frozenset[str] = frozenset({"long_form", "长片专栏"})

SHORT_TITLE_MIN_LEN: int = 6
SHORT_TITLE_MAX_LEN: int = 16
MAX_DESCRIPTION_LEN: int = 1000
MAX_TAGS: int = 10

# Punctuation explicitly permitted by WeChat Channels short-title validator (2026 live check).
ALLOWED_SHORT_TITLE_PUNCT: frozenset[str] = frozenset("《》“”:+?%°")

BASE_URL = "https://channels.weixin.qq.com"
HOME_URL = "https://channels.weixin.qq.com/platform"
UPLOAD_URL = "https://channels.weixin.qq.com/platform/post/create"
POST_LIST_URL = "https://channels.weixin.qq.com/platform/post/list"
STATISTIC_URL = "https://channels.weixin.qq.com/platform/statistic/post"
COMMENT_URL = "https://channels.weixin.qq.com/platform/comment"

WECHAT_LOGIN_SELECTORS: tuple[str, ...] = (
    "div.login-qrcode-wrap",
    "div.qrcode-wrap",
    "img.qrcode",
    "iframe[src*='qrconnect']",
    "iframe[src*='login-for-iframe']",
    "text=微信扫码登录",
    "text=微信扫码登录 视频号助手",
)

WECHAT_CAPTCHA_SELECTORS: tuple[str, ...] = (
    "iframe[src*='captcha']",
    "iframe[src*='verify']",
    "div.weui-desktop-dialog__wrp:has-text('安全验证')",
    "text=请完成安全验证",
    "text=向右滑动完成拼图",
)

NICKNAME_SELECTORS: tuple[str, ...] = (
    ".finder-nickname",
    ".account-name",
    ".header-nickname",
    ".weui-desktop-account__nickname",
)

TRANSIENT_DIALOG_CLOSE_SELECTORS: tuple[str, ...] = (
    '.changeAccount-dialog button:has-text("取消")',
    ".changeAccount-dialog .weui-desktop-dialog__close-btn",
)

EDITOR_SELECTORS: tuple[str, ...] = (
    'div.input-editor[contenteditable="true"]',
    "div.input-editor",
    '[data-placeholder*="添加描述"]',
    '[placeholder*="添加描述"]',
    '.post-desc-box [contenteditable="true"]',
    '.desc-editor [contenteditable="true"]',
    '[contenteditable="true"]',
)

SHORT_TITLE_SELECTORS: tuple[str, ...] = (
    'input[placeholder="填写短标题有机会获得更多流量"]',
    'input[placeholder*="概括视频主要内容"]',
    'input[placeholder*="短标题"]',
    ".post-short-title-wrap input",
    ".short-title-wrap input",
    ".short-title input",
    '[class*="short-title"] input',
)

VIDEO_FILE_INPUT_SELECTORS: tuple[str, ...] = (
    'input[type="file"][accept*="video"]',
    'input[type="file"][accept*=".mp4"]',
    '.post-video-uploader input[type="file"]',
    'input[type="file"]',
)

PUBLISH_BTN_SELECTORS: tuple[str, ...] = (
    'div.form-btns button:has-text("发表")',
    'button.weui-desktop-btn_primary:has-text("发表")',
    'button:has-text("发表")',
)

DRAFT_BTN_SELECTORS: tuple[str, ...] = (
    'div.form-btns button:has-text("保存草稿")',
    'button:has-text("保存草稿")',
)

PUBLISH_MARKER_SELECTORS: tuple[str, ...] = (
    'button.weui-desktop-btn:has-text("发表视频")',
    'div:has-text("发表视频")',
    'button:has-text("发表")',
    'button:has-text("保存草稿")',
    ".finder-nickname",
    ".account-info",
)

XHR_ANALYTICS_PATTERNS: tuple[str, ...] = (
    "/cgi-bin/mmfinderassistant-bin/post/post_list",
    "/cgi-bin/mmfinderassistant-bin/statistic/",
)

XHR_COMMENT_PATTERNS: tuple[str, ...] = (
    "/cgi-bin/mmfinderassistant-bin/comment/",
    "comment_list",
)

# Extra CJK-adjacent episode leak pattern (Python's \b treats CJK as \w, so "EP.01示例" has no \b).
CJK_EPISODE_LEAK_RE = re.compile(r"(?<![A-Za-z0-9])EP\.?\s*\d+(?!\d)", re.IGNORECASE)


# ---------------------------------------------------------------------------
# Pure helper functions (reusable & unit-testable)
# ---------------------------------------------------------------------------


def sanitize_short_title(raw: str) -> str:
    """Strip disallowed punctuation from a WeChat Channels short title.

    Keeps Unicode alphanumerics (including CJK), spaces, and WeChat-permitted
    punctuation (`《》“”:+?%°`). Collapses whitespace and trims ends.
    """
    if not raw:
        return ""
    chars: list[str] = []
    for ch in raw:
        if ch.isalnum() or ch in ALLOWED_SHORT_TITLE_PUNCT:
            chars.append(ch)
        elif ch in {",", " "}:
            chars.append(" ")
        # All other disallowed punctuation (e.g. ，。！、—【】()（）·#/) is stripped.
    cleaned = re.sub(r"\s+", " ", "".join(chars)).strip()
    return cleaned


def should_skip_long_video(payload: PublishPayload) -> tuple[bool, str | None]:
    """Enforce Iron Rule #1: auto-skip portrait series or videos >15 min unless forced."""
    if payload.force_long_video:
        return False, None
    normalized_series = (payload.series or "").strip().lower()
    if normalized_series in SKIPPED_SERIES_NAMES:
        return True, "series"
    if payload.duration_seconds is not None and payload.duration_seconds > LONG_VIDEO_MAX_SECONDS:
        return True, "duration_seconds"
    return False, None


def parse_schedule_datetime(value: str) -> datetime | None:
    """Parse ISO-8601 or common Chinese schedule strings into datetime."""
    text = (value or "").strip()
    if not text:
        return None
    normalized = text.replace("T", " ").replace("/", "-")
    for fmt in (
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M",
        "%Y-%m-%d",
    ):
        try:
            return datetime.strptime(normalized, fmt)
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def _extract_existing_hashtags(text: str) -> set[str]:
    return {m.group(1).strip().lower() for m in re.finditer(r"#([^\s#]+)", text or "")}


def _build_description_and_tags(description: str, tags: Sequence[str]) -> tuple[str, list[str]]:
    """Return trimmed description text and up to MAX_TAGS deduplicated hashtags not already in body."""
    base_desc = (description or "").strip()
    existing = _extract_existing_hashtags(base_desc)
    pending_tags: list[str] = []
    seen: set[str] = set()
    for raw in tags:
        clean = str(raw).strip().lstrip("#").strip()
        if not clean:
            continue
        key = clean.lower()
        if key in seen:
            continue
        seen.add(key)
        if len(pending_tags) + len(existing) >= MAX_TAGS and key not in existing:
            break
        if key not in existing:
            pending_tags.append(clean)
        if len(pending_tags) >= MAX_TAGS:
            break

    if len(base_desc) > MAX_DESCRIPTION_LEN:
        base_desc = base_desc[:MAX_DESCRIPTION_LEN]
    return base_desc, pending_tags


def _first_non_none(mapping: dict[str, Any], keys: Sequence[str]) -> Any:
    for key in keys:
        if key in mapping and mapping[key] is not None:
            return mapping[key]
    return None


def _format_timestamp(raw: Any) -> str:
    if raw is None or raw == "":
        return ""
    if isinstance(raw, (int, float)):
        ts = float(raw)
        if ts > 1_000_000_000_000:
            ts /= 1000.0
        if ts > 0:
            return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")
        return ""
    text = str(raw).strip()
    if text.isdigit():
        return _format_timestamp(int(text))
    return text


def _extract_title_text(value: Any) -> str:
    """Recursively unwrap WeChat Channels title/shortTitle values.

    Live `post_list` JSON frequently returns `desc["shortTitle"]` as a list of
    dicts such as `[{"shortTitle": "科普视角打开2022专题解析"}]` or an empty list `[]`.
    Supports `str`, `dict` (`shortTitle`/`title`/`description`/`text`/`name`),
    and `list`/`tuple` of strings or dicts.
    """
    if value is None:
        return ""
    if isinstance(value, str):
        return re.sub(r"\s+", " ", value).strip()
    if isinstance(value, dict):
        for key in ("shortTitle", "title", "description", "text", "name"):
            extracted = _extract_title_text(value.get(key))
            if extracted:
                return extracted
        return ""
    if isinstance(value, (list, tuple)):
        for elem in value:
            extracted = _extract_title_text(elem)
            if extracted:
                return extracted
        return ""
    return ""


def parse_analytics_item(
    item: dict[str, Any],
    account: str = "main",
    fetched_at: str | None = None,
) -> AnalyticsRecord | None:
    """Parse a single WeChat Channels post_list / statistic JSON item into AnalyticsRecord.

    Metric mapping (WeChat Channels):
    - plays: readCount / playCount / viewCount / browseCount
    - hearts (喜欢 ❤️): heartCount / redHeartCount / favCount / xihuanCount / fingerlikeCount
    - likes (赞/推荐 👍): likeCount / thumbUpCount / recommendCount / zanCount
    - shares (转发 ↗️ — user #1 KPI): forwardCount / shareCount
    - comments (评论): commentCount
    """
    if not isinstance(item, dict):
        return None

    desc_obj = item.get("desc") if isinstance(item.get("desc"), dict) else {}
    stat_obj = (
        item.get("stat")
        or item.get("statistic")
        or item.get("countInfo")
        or item.get("metrics")
        or {}
    )
    if not isinstance(stat_obj, dict):
        stat_obj = {}

    merged: dict[str, Any] = {**item, **stat_obj}

    video_id = str(
        _first_non_none(merged, ("objectId", "exportId", "feedId", "postId", "id", "video_id")) or ""
    ).strip()

    title = ""
    for candidate in (
        desc_obj.get("shortTitle"),
        desc_obj.get("description"),
        desc_obj.get("title"),
        merged.get("shortTitle"),
        merged.get("title"),
        merged.get("description"),
        merged.get("desc"),
        merged.get("name"),
    ):
        title = _extract_title_text(candidate)
        if title:
            break
    if not title and not video_id:
        return None
    if not title:
        title = video_id

    plays = parse_cn_number(
        _first_non_none(
            merged,
            ("readCount", "playCount", "plays", "viewCount", "browseCount", "exposeCount"),
        )
    )
    # Explicit heart keys take precedence; otherwise WeChat Channels `favCount` represents 喜欢 ❤️.
    explicit_heart = _first_non_none(
        merged,
        ("hearts", "heartCount", "redHeartCount", "xihuanCount", "fingerlikeCount", "friendLikeCount"),
    )
    raw_fav = merged.get("favCount")
    if explicit_heart is not None:
        hearts = parse_cn_number(explicit_heart)
        favorites = parse_cn_number(
            _first_non_none(merged, ("collectCount", "starCount", "favorites")) or raw_fav
        )
    else:
        hearts = parse_cn_number(raw_fav)
        favorites = parse_cn_number(
            _first_non_none(merged, ("collectCount", "starCount", "favorites"))
        )

    likes = parse_cn_number(
        _first_non_none(merged, ("likeCount", "likes", "thumbUpCount", "recommendCount", "zanCount"))
    )
    shares = parse_cn_number(
        _first_non_none(merged, ("forwardCount", "shares", "shareCount"))
    )
    comments = parse_cn_number(
        _first_non_none(merged, ("commentCount", "comments"))
    )
    new_followers = parse_cn_number(
        _first_non_none(merged, ("newFollowCount", "followCount", "incrFollowCount", "new_followers"))
    )

    raw_avg = _first_non_none(
        merged,
        ("avgPlayTimeSec", "avgPlayTime", "avgWatchTime", "averagePlayDuration", "avg_watch_seconds"),
    )
    avg_watch_seconds: float | None = None
    if raw_avg is not None and str(raw_avg).strip() not in {"", "-", "--"}:
        try:
            avg_val = float(raw_avg)
            # Heuristic: WeChat sometimes reports milliseconds (>10000 for typical short videos)
            avg_watch_seconds = round(avg_val / 1000.0, 2) if avg_val > 10_000 else round(avg_val, 2)
        except (TypeError, ValueError):
            avg_watch_seconds = None

    raw_completion = _first_non_none(
        merged, ("fullPlayRate", "finishPlayRate", "completionRate", "completion_rate")
    )
    completion_rate = parse_cn_percent(raw_completion)
    if completion_rate is not None and 0.0 < completion_rate <= 1.0 and "%" not in str(raw_completion):
        completion_rate = round(completion_rate * 100.0, 2)

    published_at = _format_timestamp(
        _first_non_none(merged, ("createTime", "publishTime", "published_at", "createTimeStr"))
    )
    url = str(merged.get("url") or (f"{POST_LIST_URL}?id={video_id}" if video_id else POST_LIST_URL))

    return AnalyticsRecord(
        platform="wechat_channels",
        account=account,
        video_id=video_id,
        title=title[:160],
        published_at=published_at,
        plays=plays,
        likes=likes,
        comments=comments,
        favorites=favorites,
        shares=shares,
        hearts=hearts,
        new_followers=new_followers,
        avg_watch_seconds=avg_watch_seconds,
        completion_rate=completion_rate,
        url=url,
        fetched_at=fetched_at or datetime.now().isoformat(timespec="seconds"),
        raw=item,
    )


def parse_analytics_row_text(
    text: str,
    account: str = "main",
    video_id: str = "",
    fetched_at: str | None = None,
) -> AnalyticsRecord | None:
    """Parse a DOM card/table row text into AnalyticsRecord with ❤️/👍/↗️ separation."""
    cleaned = (text or "").strip()
    if not cleaned:
        return None

    lines = [ln.strip() for ln in cleaned.splitlines() if ln.strip()]
    if not lines:
        return None

    # First non-pure-numeric line is typically the title/description preview.
    title = ""
    published_at = ""
    for line in lines:
        date_match = re.search(r"(\d{4}[-/年]\d{1,2}[-/月]\d{1,2}(?:\s+\d{1,2}:\d{2})?)", line)
        if date_match and not published_at:
            published_at = date_match.group(1)
            continue
        if not title and not re.fullmatch(r"[\d,.\s万wWkK亿+-]+", line):
            if line not in {"播放", "喜欢", "评论", "转发", "赞", "推荐", "收藏", "操作"}:
                title = line

    if not title:
        title = lines[0]

    def _extract_labeled(patterns: Sequence[str]) -> int | None:
        for pat in patterns:
            m = re.search(pat, cleaned)
            if m:
                return parse_cn_number(m.group(1))
        return None

    num_pat = r"([\d,.]+\s*[亿万千wWkK]?)"
    plays = _extract_labeled((rf"播放[量数]?\s*[:：]?\s*{num_pat}", rf"浏览[量数]?\s*[:：]?\s*{num_pat}"))
    hearts = _extract_labeled((rf"喜欢\s*[:：]?\s*{num_pat}", rf"红心\s*[:：]?\s*{num_pat}"))
    comments = _extract_labeled((rf"评论[数]?\s*[:：]?\s*{num_pat}",))
    shares = _extract_labeled((rf"转发[数]?\s*[:：]?\s*{num_pat}", rf"分享[数]?\s*[:：]?\s*{num_pat}"))
    likes = _extract_labeled(
        (
            rf"推荐[数]?\s*[:：]?\s*{num_pat}",
            rf"点赞[数]?\s*[:：]?\s*{num_pat}",
            rf"(?:^|[\s|/])赞\s*[:：]?\s*{num_pat}",
        )
    )
    favorites = _extract_labeled((rf"收藏[数]?\s*[:：]?\s*{num_pat}",))

    # Positional fallback for unlabeled WeChat Channels 5-column layout: 播放 / 喜欢 / 评论 / 转发 / 赞
    if all(v is None for v in (plays, hearts, comments, shares, likes)):
        standalone_nums = [
            parse_cn_number(ln)
            for ln in lines[1:]
            if re.fullmatch(r"[\d,.]+\s*[亿万千wWkK]?", ln)
        ]
        if len(standalone_nums) >= 5:
            plays, hearts, comments, shares, likes = standalone_nums[:5]
        elif len(standalone_nums) >= 1:
            plays = standalone_nums[0]

    return AnalyticsRecord(
        platform="wechat_channels",
        account=account,
        video_id=video_id,
        title=title[:160],
        published_at=published_at,
        plays=plays or 0,
        likes=likes or 0,
        comments=comments or 0,
        favorites=favorites or 0,
        shares=shares or 0,
        hearts=hearts or 0,
        url=f"{POST_LIST_URL}?id={video_id}" if video_id else POST_LIST_URL,
        fetched_at=fetched_at or datetime.now().isoformat(timespec="seconds"),
        raw={"dom_text": cleaned},
    )


def parse_comment_item(item: dict[str, Any], default_video_id: str = "") -> CommentItem | None:
    """Parse a WeChat Channels comment JSON item into CommentItem."""
    if not isinstance(item, dict):
        return None

    content = str(
        _first_non_none(item, ("commentContent", "content", "text", "msg")) or ""
    ).strip()
    if not content:
        return None

    comment_id = str(
        _first_non_none(item, ("commentId", "id", "comment_id")) or ""
    ).strip()
    video_id = str(
        _first_non_none(item, ("objectId", "exportId", "feedId", "video_id")) or default_video_id
    ).strip()
    author = str(
        _first_non_none(item, ("commentNickname", "nickname", "author", "userName", "username")) or ""
    ).strip()
    likes = parse_cn_number(
        _first_non_none(item, ("likeCount", "likes", "thumbUpCount"))
    )
    created_at = _format_timestamp(
        _first_non_none(item, ("commentCreatetime", "createTime", "created_at", "time"))
    )
    raw_pinned = _first_non_none(
        item, ("isTop", "isPinned", "is_pinned", "topFlag", "displayFlag")
    )
    is_pinned = bool(raw_pinned) and str(raw_pinned).lower() not in {"0", "false", "none"}
    reply_count = parse_cn_number(
        _first_non_none(item, ("replyCount", "expandCommentCount", "reply_count"))
    )

    return CommentItem(
        platform="wechat_channels",
        video_id=video_id,
        comment_id=comment_id,
        author=author,
        content=content,
        likes=likes,
        created_at=created_at,
        is_pinned=is_pinned,
        reply_count=reply_count,
    )


def _extract_list_candidates(payload: Any) -> list[dict[str, Any]]:
    """Extract list of item dicts from nested WeChat Channels JSON envelopes."""
    if isinstance(payload, list):
        return [x for x in payload if isinstance(x, dict)]
    if not isinstance(payload, dict):
        return []

    for container in (payload, payload.get("data") if isinstance(payload.get("data"), dict) else {}):
        if not isinstance(container, dict):
            continue
        for key in (
            "list",
            "object",
            "postList",
            "videoList",
            "items",
            "commentInfo",
            "commentList",
            "comments",
            "records",
        ):
            val = container.get(key)
            if isinstance(val, list):
                return [x for x in val if isinstance(x, dict)]
    return []


# ---------------------------------------------------------------------------
# WeChatChannelsAdapter
# ---------------------------------------------------------------------------


class WeChatChannelsAdapter(BasePlatformAdapter):
    """Playwright-backed creator adapter for WeChat Channels (微信视频号)."""

    platform: PlatformName = "wechat_channels"

    # ------------------------------------------------------------------
    # Validation (all iron rules enforced strictly)
    # ------------------------------------------------------------------

    def validate_payload(self, payload: PublishPayload) -> list[ValidationIssue]:
        """Validate payload against WeChat Channels iron rules and safety gates."""
        issues = super().validate_payload(payload)

        # Zero-episode-number check on description and CJK-adjacent EP numbers across public fields.
        if payload.description:
            issues.extend(
                check_zero_episode_number_rule(
                    payload.description,
                    field="description",
                    series=payload.series,
                )
            )
        flagged_ep_fields = {i.field for i in issues if "零期号" in i.message}
        for field_name, field_val in (
            ("title", payload.title),
            ("short_title", payload.short_title),
            ("description", payload.description),
        ):
            if field_val and field_name not in flagged_ep_fields:
                m = CJK_EPISODE_LEAK_RE.search(field_val)
                if m:
                    issues.append(
                        ValidationIssue(
                            level="warning",
                            field=field_name,
                            message=(
                                f"零期号铁律提醒：对外文案疑似暴露期号 '{m.group(0)}'，"
                                "建议去掉期号以便热点与存量乱序发布。"
                            ),
                        )
                    )

        # Iron Rule #1: Auto-skip long-form portrait videos (>15 min or long_form).
        skipped, skip_field = should_skip_long_video(payload)
        if skipped:
            issues.append(
                ValidationIssue(
                    level="warning",
                    field=skip_field or "series",
                    message=AUTO_SKIP_LONG_VIDEO_MESSAGE,
                )
            )

        # Video file requirement.
        if not payload.video_path or not str(payload.video_path).strip():
            issues.append(
                ValidationIssue(
                    level="error",
                    field="video_path",
                    message="微信视频号视频投稿必须提供 video_path。",
                )
            )
        elif not Path(payload.video_path).exists():
            issues.append(
                ValidationIssue(
                    level="warning",
                    field="video_path",
                    message=f"本地视频文件暂未找到：{payload.video_path}",
                )
            )

        # Iron Rule #2: Short title MUST be 6-16 chars (strip disallowed punctuation & validate strictly).
        explicit_short = (payload.short_title or "").strip()
        fallback_title = (payload.title or "").strip()

        if explicit_short:
            cleaned = sanitize_short_title(explicit_short)
            if cleaned != explicit_short:
                issues.append(
                    ValidationIssue(
                        level="warning",
                        field="short_title",
                        message=f"短标题包含微信视频号不支持的标点，填写时将自动清洗为：{cleaned}",
                    )
                )
            if len(cleaned) < SHORT_TITLE_MIN_LEN or len(cleaned) > SHORT_TITLE_MAX_LEN:
                issues.append(
                    ValidationIssue(
                        level="error",
                        field="short_title",
                        message=(
                            f"微信视频号短标题必须为 {SHORT_TITLE_MIN_LEN}–{SHORT_TITLE_MAX_LEN} 字"
                            f"（当前清洗后 {len(cleaned)} 字：'{cleaned}'）。"
                        ),
                    )
                )
        elif fallback_title:
            cleaned = sanitize_short_title(fallback_title)
            if len(cleaned) < SHORT_TITLE_MIN_LEN:
                issues.append(
                    ValidationIssue(
                        level="error",
                        field="short_title",
                        message=(
                            f"微信视频号短标题必须为 {SHORT_TITLE_MIN_LEN}–{SHORT_TITLE_MAX_LEN} 字"
                            f"（未传 short_title 且 title 清洗后仅 {len(cleaned)} 字）。"
                        ),
                    )
                )
            elif len(cleaned) > SHORT_TITLE_MAX_LEN:
                issues.append(
                    ValidationIssue(
                        level="warning",
                        field="short_title",
                        message=(
                            f"未显式传入 short_title，将从 title 清洗截断至 {SHORT_TITLE_MAX_LEN} 字"
                            f"（建议显式传入 6–16 字短标题）：'{cleaned[:SHORT_TITLE_MAX_LEN]}'"
                        ),
                    )
                )
        else:
            issues.append(
                ValidationIssue(
                    level="error",
                    field="short_title",
                    message=(
                        f"微信视频号必须提供 {SHORT_TITLE_MIN_LEN}–{SHORT_TITLE_MAX_LEN} 字短标题"
                        "（short_title 或 title）。"
                    ),
                )
            )

        # Iron Rule #3: Description (<=1000 chars) and up to 10 #hashtags.
        if len(payload.tags) > MAX_TAGS:
            issues.append(
                ValidationIssue(
                    level="warning",
                    field="tags",
                    message=(
                        f"微信视频号最多支持 {MAX_TAGS} 个 #话题 标签"
                        f"（当前 {len(payload.tags)} 个，将自动截取前 {MAX_TAGS} 个）。"
                    ),
                )
            )

        if len(payload.description or "") > MAX_DESCRIPTION_LEN:
            issues.append(
                ValidationIssue(
                    level="warning",
                    field="description",
                    message=f"微信视频号视频描述超过 {MAX_DESCRIPTION_LEN} 字上限，填写时将自动截断。",
                )
            )

        # Schedule format check.
        if payload.schedule_at and parse_schedule_datetime(payload.schedule_at) is None:
            issues.append(
                ValidationIssue(
                    level="error",
                    field="schedule_at",
                    message=f"无法解析定时发表时间 '{payload.schedule_at}'，请使用 YYYY-MM-DD HH:MM 格式。",
                )
            )

        return issues

    def _resolve_short_title(self, payload: PublishPayload) -> str:
        raw = (payload.short_title or "").strip() or (payload.title or "").strip()
        cleaned = sanitize_short_title(raw)
        if len(cleaned) > SHORT_TITLE_MAX_LEN:
            return cleaned[:SHORT_TITLE_MAX_LEN]
        return cleaned

    # ------------------------------------------------------------------
    # Micro-frontend (<wujie-app> Shadow DOM + iframe) single-wait helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _iter_scopes(page: Any) -> list[Any]:
        """Return main page first (Playwright pierces open Shadow DOM automatically), then child frames."""
        scopes: list[Any] = [page]
        raw_frames = getattr(page, "frames", None)
        if isinstance(raw_frames, (list, tuple)):
            for frame in raw_frames:
                if frame is page:
                    continue
                frame_url = str(getattr(frame, "url", "") or "").lower()
                if "qrconnect" in frame_url or "login-for-iframe" in frame_url:
                    continue
                scopes.append(frame)
        return scopes

    async def _find_locator_across_scopes(
        self,
        page: Any,
        selectors: Sequence[str],
        *,
        visible_only: bool = True,
        timeout_ms: int = 3000,
    ) -> tuple[Any | None, str | None, Any | None]:
        """Locate the first matching selector across main page (Shadow DOM) & iframes in ONE wait budget."""
        state = "visible" if visible_only else "attached"
        scopes = self._iter_scopes(page)
        if not scopes:
            return None, None, None

        if len(scopes) == 1:
            hit = await find_first_locator(
                scopes[0], selectors, timeout_ms=timeout_ms, state=state
            )
            if hit is None:
                return None, None, None
            return hit[0], hit[1], scopes[0]

        async def _probe_scope(scope: Any) -> tuple[Any, str, Any] | None:
            hit = await find_first_locator(scope, selectors, timeout_ms=timeout_ms, state=state)
            if hit is None:
                return None
            return hit[0], hit[1], scope

        tasks = [asyncio.create_task(_probe_scope(scope)) for scope in scopes]
        pending = set(tasks)
        winner: tuple[Any, str, Any] | None = None
        try:
            while pending:
                done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
                for finished in done:
                    if finished.cancelled():
                        continue
                    if finished.exception() is None:
                        res = finished.result()
                        if res is not None:
                            winner = res
                            break
                if winner is not None:
                    break
        finally:
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)

        if winner is None:
            return None, None, None
        return winner

    # ------------------------------------------------------------------
    # QR Login & CAPTCHA Detection (NEVER bypass!)
    # ------------------------------------------------------------------

    async def _capture_qr_screenshot(self, page: Any, account: str) -> str:
        """Save QR/login page screenshot strictly to <data_dir>/screenshots/wechat_qr_<account>.png."""
        filename = f"wechat_qr_{account}.png"
        return await self.browser_manager.save_screenshot(page, filename)

    async def _detect_auth_or_captcha(self, page: Any) -> dict[str, Any]:
        """Detect WeChat Channels login/QR wall or CAPTCHA gate without ever bypassing it."""
        # Check open.weixin.qq.com QR iframe across all frames first (2026 login flow).
        raw_frames = getattr(page, "frames", None)
        if isinstance(raw_frames, (list, tuple)):
            for frame in raw_frames:
                frame_url = str(getattr(frame, "url", "") or "").lower()
                if "open.weixin.qq.com/connect/qrconnect" in frame_url or "login-for-iframe" in frame_url:
                    return {
                        "status": "auth_required",
                        "reason": QR_LOGIN_MESSAGE,
                        "matched_selector": f"frame:{frame_url[:80]}",
                        "url": str(getattr(page, "url", "") or ""),
                    }

        # Check real-time admin QR verification dialog (实名验证) if popped mid-flow.
        try:
            verify_dialog = page.locator(
                "div.weui-desktop-dialog__wrp:has-text('实名验证')"
            ).first
            if await verify_dialog.count():
                visible = False
                try:
                    visible = bool(await verify_dialog.is_visible(timeout=350))
                except TypeError:
                    visible = bool(await verify_dialog.is_visible())
                if visible:
                    return {
                        "status": "auth_required",
                        "reason": "检测到视频号管理员微信扫码实名验证弹窗，请扫码确认后重试",
                        "matched_selector": "div.weui-desktop-dialog__wrp:has-text('实名验证')",
                        "url": str(getattr(page, "url", "") or ""),
                    }
        except Exception:
            pass

        return await self.browser_manager.detect_captcha_or_login(
            page,
            login_selectors=WECHAT_LOGIN_SELECTORS,
            captcha_selectors=WECHAT_CAPTCHA_SELECTORS,
            login_url_keywords=("login", "qrconnect", "qrcode", "oauth", "passport"),
        )

    async def check_login(self, account: str = "main") -> dict[str, Any]:
        """Check WeChat Channels login state; save QR screenshot cleanly if unauthenticated."""
        page = await self.browser_manager.get_or_open_page(
            account=account,
            url_substring="channels.weixin.qq.com",
            open_url=HOME_URL,
        )

        # Skip redirect wait when creator UI markers are already visible; else wait briefly for login redirect.
        marker_hit = await find_first_locator(
            page, PUBLISH_MARKER_SELECTORS, timeout_ms=400, state="visible"
        )
        if marker_hit is None and "login" not in str(getattr(page, "url", "") or "").lower():
            try:
                await page.wait_for_url("**/login**", timeout=1500)
            except Exception:
                pass

        gate = await self._detect_auth_or_captcha(page)
        current_url = str(getattr(page, "url", "") or "")

        if gate.get("status") == "captcha_required":
            shot_path = await self.browser_manager.save_screenshot(
                page, f"wechat_captcha_{account}.png"
            )
            return {
                "platform": self.platform,
                "account": account,
                "logged_in": False,
                "status": "captcha_required",
                "screenshot_path": shot_path,
                "page_url": current_url,
                "message": gate.get("reason") or "检测到视频号安全验证，请人工完成验证",
            }

        if gate.get("status") == "auth_required":
            qr_path = await self._capture_qr_screenshot(page, account)
            return {
                "platform": self.platform,
                "account": account,
                "logged_in": False,
                "status": "auth_required",
                "qr_screenshot_path": qr_path,
                "page_url": current_url,
                "message": QR_LOGIN_MESSAGE,
            }

        account_name = ""
        nick_hit = await find_first_locator(
            page, NICKNAME_SELECTORS, timeout_ms=500, state="visible"
        )
        if nick_hit is not None:
            try:
                account_name = (await nick_hit[0].inner_text()).strip()
            except Exception:
                account_name = ""

        return {
            "platform": self.platform,
            "account": account,
            "logged_in": True,
            "status": "ok",
            "account_name": account_name,
            "page_url": current_url,
            "message": "微信视频号助手已登录",
        }

    # ------------------------------------------------------------------
    # Publish Pipeline (review / draft / publish with strict safety)
    # ------------------------------------------------------------------

    async def _dismiss_transient_dialogs(self, page: Any) -> None:
        """Dismiss non-blocking '切换视频号' modal if it pops up after upload."""
        loc, _, _ = await self._find_locator_across_scopes(
            page, TRANSIENT_DIALOG_CLOSE_SELECTORS, visible_only=True, timeout_ms=350
        )
        if loc is not None:
            try:
                await loc.click(timeout=1500)
                await asyncio.sleep(0.2)
            except Exception:
                pass

    async def _ensure_upload_page_mounted(self, page: Any) -> None:
        """Handle 2026 WeChat Channels quirk where direct /post/create falls back to /platform home."""
        clicked = await safe_click(
            page,
            (
                'button.weui-desktop-btn:has-text("发表视频")',
                'button:has-text("发表视频")',
            ),
            timeout_ms=3000,
        )
        if clicked:
            try:
                await page.wait_for_url("**/platform/post/create**", timeout=8000)
            except Exception:
                pass
            try:
                await page.wait_for_load_state("domcontentloaded", timeout=5000)
            except Exception:
                pass

    async def _upload_video_file(self, page: Any, video_path: str) -> str | None:
        """Locate <input type='file'> across Shadow DOM / iframes in ONE wait and attach via CDP-safe helper."""
        locator, selector, _ = await self._find_locator_across_scopes(
            page, VIDEO_FILE_INPUT_SELECTORS, visible_only=False, timeout_ms=2500
        )
        if locator is None:
            await self._ensure_upload_page_mounted(page)
            locator, selector, _ = await self._find_locator_across_scopes(
                page, VIDEO_FILE_INPUT_SELECTORS, visible_only=False, timeout_ms=8000
            )
        if locator is None:
            return None

        await set_input_files_cdp_safe(page, locator, str(video_path))
        return selector

    async def _wait_for_form_ready(
        self,
        page: Any,
        timeout_seconds: float = 15.0,
    ) -> dict[str, Any]:
        """Non-blocking form-ready wait for review mode: wait ONLY for editor/short-title render (<=15s)."""
        gate = await self._detect_auth_or_captcha(page)
        if gate.get("status") in {"auth_required", "captcha_required"}:
            return gate

        try:
            err_loc = page.locator("div.status-msg.error").first
            if await err_loc.count() and await err_loc.is_visible():
                err_text = ""
                try:
                    err_text = (await err_loc.inner_text()).strip()
                except Exception:
                    pass
                return {
                    "status": "error",
                    "reason": f"视频上传失败：{err_text or '平台返回上传错误状态'}",
                }
        except Exception:
            pass

        form_selectors = (*EDITOR_SELECTORS, *SHORT_TITLE_SELECTORS)
        locator, selector, _ = await self._find_locator_across_scopes(
            page,
            form_selectors,
            visible_only=True,
            timeout_ms=int(timeout_seconds * 1000),
        )
        if locator is not None:
            return {
                "status": "ok",
                "reason": f"表单已就绪（{selector}），review 模式非阻塞填表（视频后台上传中）",
                "non_blocking": True,
            }

        gate = await self._detect_auth_or_captcha(page)
        if gate.get("status") in {"auth_required", "captcha_required"}:
            return gate

        return {
            "status": "ok",
            "reason": "未在 15s 内检测到表单切换，继续尝试填充可见字段",
            "non_blocking": True,
        }

    async def _wait_for_upload_complete(
        self,
        page: Any,
        timeout_seconds: float | None = None,
    ) -> dict[str, Any]:
        """Poll until video upload/transcode completes (used for draft/publish or explicit wait)."""
        max_wait = timeout_seconds if timeout_seconds is not None else max(
            30.0, self.config.upload_timeout_ms / 1000.0
        )
        deadline = time.monotonic() + max_wait
        saw_disabled = False

        while time.monotonic() < deadline:
            gate = await self._detect_auth_or_captcha(page)
            if gate.get("status") in {"auth_required", "captcha_required"}:
                return gate

            try:
                err_loc = page.locator("div.status-msg.error").first
                if await err_loc.count() and await err_loc.is_visible():
                    err_text = ""
                    try:
                        err_text = (await err_loc.inner_text()).strip()
                    except Exception:
                        pass
                    return {
                        "status": "error",
                        "reason": f"视频上传失败：{err_text or '平台返回上传错误状态'}",
                    }
            except Exception:
                pass

            btn, _, _ = await self._find_locator_across_scopes(
                page, PUBLISH_BTN_SELECTORS, visible_only=False, timeout_ms=500
            )
            if btn is not None:
                try:
                    is_disabled = bool(await btn.is_disabled())
                except Exception:
                    is_disabled = False
                try:
                    cls = str(await btn.get_attribute("class") or "")
                except Exception:
                    cls = ""

                if not is_disabled and "weui-desktop-btn_disabled" not in cls:
                    return {"status": "ok", "reason": "视频上传与转码完成"}
                saw_disabled = True
            else:
                try:
                    cover_img = page.locator(".cover-preview-wrap img[src]").first
                    if await cover_img.count():
                        src = str(await cover_img.get_attribute("src") or "").strip()
                        if src.startswith(("http", "blob:", "data:image/")):
                            return {"status": "ok", "reason": "视频封面预览已生成"}
                except Exception:
                    pass
                if not saw_disabled:
                    return {"status": "ok", "reason": "上传控件已提交（未检测到阻塞中的转码态）"}

            await asyncio.sleep(1.5)

        return {
            "status": "error",
            "reason": f"等待视频上传/转码超时（>{int(max_wait)}s），发表按钮仍未解锁",
        }

    async def _fill_description_and_tags(
        self,
        page: Any,
        description: str,
        tags: Sequence[str],
    ) -> dict[str, Any]:
        """Fill video description and up to 10 #话题 hashtags in div.input-editor."""
        await self._dismiss_transient_dialogs(page)
        body, pending_tags = _build_description_and_tags(description, tags)

        editor, selector, _ = await self._find_locator_across_scopes(
            page, EDITOR_SELECTORS, visible_only=True, timeout_ms=3500
        )
        if editor is None:
            return {
                "ok": False,
                "selector": None,
                "description_len": len(body),
                "tags_added": [],
            }

        await editor.click(timeout=4000)
        try:
            await page.keyboard.press("Control+KeyA")
            await page.keyboard.press("Backspace")
        except Exception:
            pass

        if body:
            try:
                await page.keyboard.insert_text(body)
            except Exception:
                await page.keyboard.type(body)

        if pending_tags:
            try:
                await page.keyboard.press("Enter")
            except Exception:
                pass
            for tag in pending_tags:
                token = f"#{tag}"
                try:
                    await page.keyboard.type(token)
                    await page.keyboard.press("Space")
                except Exception:
                    try:
                        await page.keyboard.insert_text(token + " ")
                    except Exception:
                        pass

        return {
            "ok": True,
            "selector": selector,
            "description_len": len(body),
            "tags_added": pending_tags,
        }

    async def _fill_short_title(self, page: Any, short_title: str) -> dict[str, Any]:
        """Fill the 6-16 char WeChat Channels short title field via ONE combined wait."""
        if not short_title:
            return {"ok": False, "value": "", "selector": None}

        locator, selector, _ = await self._find_locator_across_scopes(
            page, SHORT_TITLE_SELECTORS, visible_only=True, timeout_ms=3000
        )
        if locator is not None:
            await locator.fill(short_title)
            return {"ok": True, "value": short_title, "selector": selector}

        # Fallback to label-adjacent input ("短标题").
        try:
            fallback = (
                page.get_by_text("短标题", exact=True)
                .locator("..")
                .locator("xpath=following-sibling::div")
                .locator('input[type="text"]')
                .first
            )
            if await fallback.count():
                await fallback.fill(short_title)
                return {"ok": True, "value": short_title, "selector": "label:短标题"}
        except Exception:
            pass

        return {"ok": False, "value": short_title, "selector": None}

    async def _upload_single_cover_card(
        self,
        page: Any,
        *,
        cover_path: str,
        card_selectors: Sequence[str],
        dialog_titles: Sequence[str],
        label: str,
    ) -> bool:
        """Open one dual-cover card (3:4 portrait or 4:3 share card), upload via CDP-safe helper, and save."""
        card, _, scope = await self._find_locator_across_scopes(
            page, card_selectors, visible_only=True, timeout_ms=3000
        )
        if card is None or scope is None:
            return False

        # Handle WeChat's cross-card popover ("使用此素材作为封面？" -> "直接编辑") if open.
        direct_btn = scope.locator(
            '.img-recommend-wrap .btn-directly-edit button, button:has-text("直接编辑")'
        ).first
        opened = False
        try:
            if await direct_btn.count() and await direct_btn.is_visible():
                await direct_btn.click(timeout=2000)
                opened = True
        except Exception:
            pass

        if not opened:
            try:
                await card.click(timeout=3000)
            except Exception:
                return False
            await asyncio.sleep(0.3)
            try:
                if await direct_btn.count() and await direct_btn.is_visible():
                    await direct_btn.click(timeout=2000)
                    await asyncio.sleep(0.25)
            except Exception:
                pass

        # Locate visible edit cover dialog in ONE combined wait (never serial title loop).
        dialog_selectors = [f'div.weui-desktop-dialog:has-text("{t}")' for t in dialog_titles]
        dialog_selectors.append(".edit-cover-dialog .weui-desktop-dialog")
        dialog_hit = await find_first_locator(
            scope, dialog_selectors, timeout_ms=3000, state="visible"
        )
        if dialog_hit is None:
            return False
        dialog = dialog_hit[0]

        try:
            file_hit = await find_first_locator(
                dialog,
                ('.single-cover-uploader-wrap input[type="file"]', 'input[type="file"]'),
                timeout_ms=3000,
                state="attached",
            )
            if file_hit is None:
                return False
            await set_input_files_cdp_safe(page, file_hit[0], str(cover_path))
            await asyncio.sleep(0.6)

            # Handle optional nested inner cropper dialog ("裁剪封面图" -> "确定").
            crop_dialog = scope.locator('div.weui-desktop-dialog:has-text("裁剪封面图")').first
            if await crop_dialog.count() and await crop_dialog.is_visible():
                crop_ok = crop_dialog.locator(
                    'button.weui-desktop-btn_primary:has-text("确定")'
                ).first
                if await crop_ok.count():
                    await crop_ok.click(timeout=2500)
                    await asyncio.sleep(0.3)

            confirm_hit = await find_first_locator(
                dialog,
                (
                    'div.weui-desktop-dialog__ft button.weui-desktop-btn_primary:has-text("确认")',
                    'button:has-text("确认")',
                    'button:has-text("完成")',
                ),
                timeout_ms=3500,
                state="visible",
            )
            if confirm_hit is not None:
                await confirm_hit[0].click(timeout=3500)
                await asyncio.sleep(0.4)
            self.logger.info("Uploaded WeChat Channels %s cover: %s", label, cover_path)
            return True
        except Exception as exc:
            self.logger.warning("Failed uploading %s cover: %s", label, exc)
            return False

    async def _upload_covers(self, page: Any, payload: PublishPayload) -> dict[str, Any]:
        """Support horizontal (4:3/16:9 `cover_path`) and vertical (3:4 `cover_portrait_path`) covers."""
        uploaded: dict[str, str] = {}
        if not payload.cover_path and not payload.cover_portrait_path:
            return {"uploaded": uploaded}

        # Vertical 3:4 个人主页卡片
        if payload.cover_portrait_path:
            ok = await self._upload_single_cover_card(
                page,
                cover_path=payload.cover_portrait_path,
                card_selectors=(
                    ".vertical-cover-wrap .vertical-img-wrap",
                    'div.vertical-cover-wrap:has-text("3:4")',
                    ".vertical-cover-wrap",
                ),
                dialog_titles=("编辑个人主页卡片", "编辑封面"),
                label="3:4 竖版",
            )
            if ok:
                uploaded["portrait"] = payload.cover_portrait_path

        # Horizontal 4:3 视频号动态/分享卡片
        if payload.cover_path:
            ok = await self._upload_single_cover_card(
                page,
                cover_path=payload.cover_path,
                card_selectors=(
                    ".horizon-cover-wrap .horizon-img-wrap",
                    ".horizon-cover-wrap",
                    'div.horizontal-cover-wrap:has-text("4:3")',
                    'div[class*="cover-wrap"]:has-text("4:3")',
                ),
                dialog_titles=("编辑视频号动态封面", "编辑动态封面", "编辑分享卡片", "编辑封面"),
                label="4:3 横版",
            )
            if ok:
                uploaded["landscape"] = payload.cover_path

        # Direct image file input fallback (e.g., simplified/mocked DOM).
        if not uploaded:
            fallback_cover = payload.cover_path or payload.cover_portrait_path
            if fallback_cover:
                loc, _, _ = await self._find_locator_across_scopes(
                    page,
                    (
                        '.single-cover-uploader-wrap input[type="file"]',
                        'input[type="file"][accept*="image"]',
                    ),
                    visible_only=False,
                    timeout_ms=1500,
                )
                if loc is not None:
                    await set_input_files_cdp_safe(page, loc, str(fallback_cover))
                    uploaded["fallback"] = fallback_cover

        return {"uploaded": uploaded}

    async def _apply_original_declaration(self, page: Any, payload: PublishPayload) -> dict[str, Any]:
        """Toggle 声明原创 (with optional original category & protocol modal confirmation)."""
        if not payload.is_original:
            return {"declared": False, "skipped": True}

        category = str(
            payload.extra.get("original_category")
            or payload.extra.get("original_type")
            or payload.partition
            or ""
        ).strip()

        orig_wrap, _, scope = await self._find_locator_across_scopes(
            page,
            (
                ".declare-original-checkbox",
                'label:has-text("声明原创")',
                'div:has-text("声明原创")',
            ),
            visible_only=True,
            timeout_ms=2500,
        )
        if orig_wrap is None or scope is None:
            return {"declared": False, "reason": "未找到声明原创控件"}

        try:
            checked = orig_wrap.locator(".ant-checkbox.ant-checkbox-checked").first
            if await checked.count():
                return {"declared": True, "already_checked": True, "category": category}

            trigger = orig_wrap.locator("label.ant-checkbox-wrapper").first
            if await trigger.count():
                await trigger.click(timeout=2500)
            else:
                await orig_wrap.click(timeout=2500)
            await asyncio.sleep(0.35)

            dialog_hit = await find_first_locator(
                scope,
                (
                    ".declare-original-dialog .weui-desktop-dialog__wrp",
                    'div.weui-desktop-dialog:has-text("声明原创")',
                ),
                timeout_ms=2000,
                state="visible",
            )
            if dialog_hit is not None:
                dialog = dialog_hit[0]
                if category:
                    cat_hit = await find_first_locator(
                        dialog,
                        (
                            ".original-type-wrap",
                            'input[placeholder*="原创类型"]',
                            '[class*="category"]',
                        ),
                        timeout_ms=1200,
                        state="visible",
                    )
                    if cat_hit is not None:
                        try:
                            await cat_hit[0].click(timeout=2000)
                            await asyncio.sleep(0.25)
                            cat_opt = await find_first_locator(
                                scope,
                                (
                                    f'.option-item:has-text("{category}")',
                                    f'li:has-text("{category}")',
                                    f'span:has-text("{category}")',
                                ),
                                timeout_ms=1500,
                                state="visible",
                            )
                            if cat_opt is not None:
                                await cat_opt[0].click(timeout=2000)
                                await asyncio.sleep(0.2)
                        except Exception:
                            pass

                proto_hit = await find_first_locator(
                    dialog,
                    (
                        ".original-proto-wrapper label.ant-checkbox-wrapper",
                        'label:has-text("我已阅读并同意")',
                    ),
                    timeout_ms=2000,
                    state="visible",
                )
                if proto_hit is not None:
                    await proto_hit[0].click(timeout=2000)
                    await asyncio.sleep(0.25)

                confirm_hit = await find_first_locator(
                    dialog,
                    (
                        'button.weui-desktop-btn_primary:has-text("声明原创")',
                        'button.weui-desktop-btn_primary:has-text("确认声明")',
                        'button.weui-desktop-btn_primary:has-text("确定")',
                    ),
                    timeout_ms=2500,
                    state="visible",
                )
                if confirm_hit is not None:
                    await confirm_hit[0].click(timeout=2500)
                    await asyncio.sleep(0.25)

            return {"declared": True, "category": category}
        except Exception as exc:
            self.logger.warning("Failed to declare original on WeChat Channels: %s", exc)
            return {"declared": False, "reason": str(exc)}

    async def _apply_content_label(self, page: Any, content_label: str) -> bool:
        """Optionally set 视频标注 (e.g., '含AI生成内容') if requested via payload.extra."""
        if not content_label:
            return False
        try:
            entry, _, scope = await self._find_locator_across_scopes(
                page, ('text="选择视频标注"', 'div:has-text("选择视频标注")'), timeout_ms=1500
            )
            if entry is None or scope is None:
                return False
            await entry.click(timeout=2500)
            await asyncio.sleep(0.25)
            option = scope.get_by_text(content_label, exact=True).first
            if await option.count():
                await option.click(timeout=2500)
                return True
        except Exception:
            pass
        return False

    async def _apply_collection(self, page: Any, collection_name: str | None) -> dict[str, Any]:
        """Select a collection (添加到合集) using ONE combined find_first_locator wait."""
        if not collection_name or not collection_name.strip():
            return {"selected": False, "skipped": True}
        target = collection_name.strip()

        trigger, _, scope = await self._find_locator_across_scopes(
            page,
            (
                ".post-album-wrap .post-album-display-wrap",
                ".post-album-wrap .post-album-display",
                'div:has-text("添加到合集")',
            ),
            visible_only=True,
            timeout_ms=2500,
        )
        if trigger is None or scope is None:
            return {"selected": False, "reason": "未找到合集选择入口"}

        try:
            await trigger.click(timeout=2500)
            await asyncio.sleep(0.4)

            opt_hit = await find_first_locator(
                scope,
                (
                    f'.option-item:has(.name:text-is("{target}"))',
                    f'.option-item:text-is("{target}")',
                    f'.option-item:has-text("{target}")',
                ),
                timeout_ms=2000,
                state="visible",
            )
            if opt_hit is not None:
                await opt_hit[0].click(timeout=2500)
                return {"selected": True, "collection": target}

            try:
                await page.keyboard.press("Escape")
            except Exception:
                pass
            return {"selected": False, "reason": f"未在合集列表中找到「{target}」"}
        except Exception as exc:
            self.logger.warning("Failed selecting collection '%s': %s", target, exc)
            return {"selected": False, "reason": str(exc)}

    async def _apply_schedule(self, page: Any, schedule_at: str | None) -> dict[str, Any]:
        """Configure 定时发表 date and time if schedule_at is provided."""
        if not schedule_at:
            return {"scheduled": False, "skipped": True}
        dt = parse_schedule_datetime(schedule_at)
        if dt is None:
            return {"scheduled": False, "reason": f"非法定时格式：{schedule_at}"}

        try:
            toggle, _, scope = await self._find_locator_across_scopes(
                page,
                ('label:has-text("定时发表")', 'label:has-text("定时")'),
                visible_only=True,
                timeout_ms=2500,
            )
            if toggle is None or scope is None:
                return {"scheduled": False, "reason": "未找到定时发表开关"}
            await toggle.click(timeout=2500)
            await asyncio.sleep(0.25)

            date_hit = await find_first_locator(
                scope,
                ('input[placeholder*="请选择发表时间"]', 'input[placeholder*="发表时间"]'),
                timeout_ms=2000,
                state="visible",
            )
            if date_hit is not None:
                await date_hit[0].click(timeout=2500)
                await asyncio.sleep(0.25)
                target_month = dt.strftime("%m月")
                month_label = scope.locator('span.weui-desktop-picker__panel__label:has-text("月")').first
                if await month_label.count():
                    current_month = (await month_label.inner_text()).strip()
                    if target_month not in current_month:
                        next_btn = scope.locator("button.weui-desktop-btn__icon__right").first
                        if await next_btn.count():
                            await next_btn.click(timeout=2000)
                            await asyncio.sleep(0.2)

                day_links = scope.locator("table.weui-desktop-picker__table a")
                day_count = await day_links.count()
                for idx in range(day_count):
                    el = day_links.nth(idx)
                    cls = str(await el.get_attribute("class") or "")
                    if "disabled" in cls:
                        continue
                    if (await el.inner_text()).strip() == str(dt.day):
                        await el.click(timeout=2000)
                        break

            time_input = scope.locator('input[placeholder="请选择时间"]').first
            if await time_input.count():
                await time_input.click(timeout=2000)
                await page.keyboard.press("Control+KeyA")
                await page.keyboard.type(dt.strftime("%H:%M"))
                await page.keyboard.press("Enter")
                await asyncio.sleep(0.2)

            try:
                await page.keyboard.press("Escape")
            except Exception:
                pass
            return {"scheduled": True, "schedule_at": dt.strftime("%Y-%m-%d %H:%M")}
        except Exception as exc:
            self.logger.warning("Failed setting schedule '%s': %s", schedule_at, exc)
            return {"scheduled": False, "reason": str(exc)}

    async def publish(self, payload: PublishPayload, dry_run: bool = False) -> PublishResult:
        """Publish to WeChat Channels enforcing all iron rules, non-blocking review, and safe defaults."""
        # 1. Safety guard first: mode='publish' MUST have confirm_publish=True.
        guard_error = self.check_publish_guard(payload)
        if guard_error is not None:
            return guard_error.model_copy(update={"dry_run": dry_run})

        # 2. Run full validation.
        issues = self.validate_payload(payload)

        # 3. Iron Rule #1: Auto-skip long-form portrait / >15 min videos unless forced.
        skipped, _ = should_skip_long_video(payload)
        if skipped:
            return PublishResult(
                platform=self.platform,
                account=payload.account,
                status="skipped",
                message=AUTO_SKIP_LONG_VIDEO_MESSAGE,
                validation_issues=issues,
                dry_run=dry_run,
            )

        # 4. Block on validation errors (e.g. invalid short_title length or missing video_path).
        errors = [i for i in issues if i.level == "error"]
        if errors:
            return PublishResult(
                platform=self.platform,
                account=payload.account,
                status="error",
                message="；".join(e.message for e in errors),
                validation_issues=issues,
                dry_run=dry_run,
            )

        resolved_short_title = self._resolve_short_title(payload)
        desc_body, pending_tags = _build_description_and_tags(payload.description, payload.tags)
        manual_cover_path = payload.cover_path or payload.cover_portrait_path
        filled_fields: dict[str, Any] = {
            "short_title": resolved_short_title,
            "description": desc_body,
            "tags": pending_tags,
            "cover_path": payload.cover_path,
            "cover_portrait_path": payload.cover_portrait_path,
            "upload_cover": payload.upload_cover,
            "is_original": payload.is_original,
            "collection": payload.collection,
            "schedule_at": payload.schedule_at,
            "mode": payload.mode,
            "waited_for_upload_complete": payload.should_wait_upload_complete,
        }
        if not payload.upload_cover and manual_cover_path:
            filled_fields["cover_skipped_manual"] = manual_cover_path

        # 5. Dry-run exits cleanly before touching browser or clipboard.
        if dry_run:
            return PublishResult(
                platform=self.platform,
                account=payload.account,
                status="ready_for_review",
                message="微信视频号 dry_run 校验通过（未启动浏览器、未上传视频）。",
                filled_fields=filled_fields,
                validation_issues=issues,
                dry_run=True,
            )

        # 6. Open creator upload page & check QR login / CAPTCHA.
        page = await self.browser_manager.get_or_open_page(
            account=payload.account,
            url_substring="channels.weixin.qq.com",
            open_url=UPLOAD_URL,
        )
        gate = await self._detect_auth_or_captcha(page)
        current_url = str(getattr(page, "url", "") or "")

        if gate.get("status") == "captcha_required":
            shot_path = await self.browser_manager.save_screenshot(
                page, f"wechat_captcha_{payload.account}"
            )
            return PublishResult(
                platform=self.platform,
                account=payload.account,
                status="captcha_required",
                message=gate.get("reason") or "检测到视频号安全验证，请人工在浏览器中完成验证。",
                page_url=current_url,
                screenshot_path=shot_path,
                validation_issues=issues,
                dry_run=False,
            )

        if gate.get("status") == "auth_required":
            qr_path = await self._capture_qr_screenshot(page, payload.account)
            return PublishResult(
                platform=self.platform,
                account=payload.account,
                status="auth_required",
                message=QR_LOGIN_MESSAGE,
                page_url=current_url,
                screenshot_path=qr_path,
                validation_issues=issues,
                dry_run=False,
            )

        # 7. Upload video via CDP-safe injection, then wait non-blocking (review) or full (draft/publish).
        upload_selector = await self._upload_video_file(page, str(payload.video_path))
        if upload_selector is None:
            shot_path = await self.browser_manager.save_screenshot(
                page, f"wechat_upload_missing_{payload.account}"
            )
            return PublishResult(
                platform=self.platform,
                account=payload.account,
                status="error",
                message="未找到微信视频号视频上传控件（请检查页面是否正常进入发表视频表单）。",
                page_url=str(getattr(page, "url", "") or ""),
                screenshot_path=shot_path,
                validation_issues=issues,
                dry_run=False,
            )
        filled_fields["video_upload_selector"] = upload_selector

        if payload.should_wait_upload_complete:
            upload_state = await self._wait_for_upload_complete(page)
        else:
            upload_state = await self._wait_for_form_ready(page, timeout_seconds=15.0)

        if upload_state.get("status") == "auth_required":
            qr_path = await self._capture_qr_screenshot(page, payload.account)
            return PublishResult(
                platform=self.platform,
                account=payload.account,
                status="auth_required",
                message=upload_state.get("reason") or QR_LOGIN_MESSAGE,
                page_url=str(getattr(page, "url", "") or ""),
                screenshot_path=qr_path,
                validation_issues=issues,
                dry_run=False,
            )
        if upload_state.get("status") == "captcha_required":
            shot_path = await self.browser_manager.save_screenshot(
                page, f"wechat_captcha_{payload.account}"
            )
            return PublishResult(
                platform=self.platform,
                account=payload.account,
                status="captcha_required",
                message=upload_state.get("reason") or "上传过程中触发安全验证，请人工处理。",
                page_url=str(getattr(page, "url", "") or ""),
                screenshot_path=shot_path,
                validation_issues=issues,
                dry_run=False,
            )
        if upload_state.get("status") != "ok":
            shot_path = await self.browser_manager.save_screenshot(
                page, f"wechat_upload_error_{payload.account}"
            )
            return PublishResult(
                platform=self.platform,
                account=payload.account,
                status="error",
                message=upload_state.get("reason") or "视频上传失败。",
                page_url=str(getattr(page, "url", "") or ""),
                screenshot_path=shot_path,
                validation_issues=issues,
                dry_run=False,
            )

        # 8. Fill metadata immediately (video uploads in background in review mode!).
        desc_res = await self._fill_description_and_tags(page, payload.description, payload.tags)
        short_res = await self._fill_short_title(page, resolved_short_title)

        if payload.upload_cover:
            cover_res = await self._upload_covers(page, payload)
        else:
            clipboard_copied = bool(manual_cover_path and copy_to_clipboard(manual_cover_path))
            cover_res = {
                "uploaded": {},
                "skipped_manual": True,
                "cover_path": payload.cover_path,
                "cover_portrait_path": payload.cover_portrait_path,
                "clipboard_copied": clipboard_copied,
            }
            if manual_cover_path:
                filled_fields["cover_skipped_manual"] = manual_cover_path

        orig_res = await self._apply_original_declaration(page, payload)
        if payload.extra.get("content_label"):
            filled_fields["content_label_applied"] = await self._apply_content_label(
                page, str(payload.extra["content_label"])
            )
        collection_res = await self._apply_collection(page, payload.collection)
        schedule_res = await self._apply_schedule(page, payload.schedule_at)

        filled_fields.update(
            {
                "description_result": desc_res,
                "short_title_result": short_res,
                "cover_result": cover_res,
                "original_result": orig_res,
                "collection_result": collection_res,
                "schedule_result": schedule_res,
            }
        )

        # 9. Mode dispatch with strict safety boundary.
        if payload.mode == "review":
            shot_path = await self.browser_manager.save_screenshot(
                page, f"wechat_review_{payload.account}"
            )
            return PublishResult(
                platform=self.platform,
                account=payload.account,
                status="ready_for_review",
                message="微信视频号视频与元数据已填写完成，按安全默认暂停在「发表」前，请人工复核后发布。",
                page_url=str(getattr(page, "url", "") or ""),
                screenshot_path=shot_path,
                filled_fields=filled_fields,
                validation_issues=issues,
                dry_run=False,
            )

        if payload.mode == "draft":
            draft_btn, _, _ = await self._find_locator_across_scopes(
                page, DRAFT_BTN_SELECTORS, visible_only=True, timeout_ms=3000
            )
            if draft_btn is None:
                shot_path = await self.browser_manager.save_screenshot(
                    page, f"wechat_draft_missing_{payload.account}"
                )
                return PublishResult(
                    platform=self.platform,
                    account=payload.account,
                    status="error",
                    message="未找到「保存草稿」按钮，请检查页面状态。",
                    page_url=str(getattr(page, "url", "") or ""),
                    screenshot_path=shot_path,
                    filled_fields=filled_fields,
                    validation_issues=issues,
                    dry_run=False,
                )
            await draft_btn.click(timeout=5000)
            await asyncio.sleep(0.8)
            shot_path = await self.browser_manager.save_screenshot(
                page, f"wechat_draft_{payload.account}"
            )
            return PublishResult(
                platform=self.platform,
                account=payload.account,
                status="draft_saved",
                message="已点击「保存草稿」，微信视频号草稿保存完成。",
                page_url=str(getattr(page, "url", "") or ""),
                screenshot_path=shot_path,
                filled_fields=filled_fields,
                validation_issues=issues,
                dry_run=False,
            )

        # payload.mode == "publish" — double-check confirm_publish!
        if not payload.confirm_publish:
            return PublishResult(
                platform=self.platform,
                account=payload.account,
                status="error",
                message="安全门禁拦截：未显式传入 confirm_publish=True，拒绝点击最终发表按钮。",
                page_url=str(getattr(page, "url", "") or ""),
                filled_fields=filled_fields,
                validation_issues=issues,
                dry_run=False,
            )

        await self._dismiss_transient_dialogs(page)
        pub_btn, _, _ = await self._find_locator_across_scopes(
            page, PUBLISH_BTN_SELECTORS, visible_only=True, timeout_ms=3500
        )
        if pub_btn is None:
            shot_path = await self.browser_manager.save_screenshot(
                page, f"wechat_publish_missing_{payload.account}"
            )
            return PublishResult(
                platform=self.platform,
                account=payload.account,
                status="error",
                message="未找到可用的「发表」按钮。",
                page_url=str(getattr(page, "url", "") or ""),
                screenshot_path=shot_path,
                filled_fields=filled_fields,
                validation_issues=issues,
                dry_run=False,
            )

        await pub_btn.click(timeout=5000)
        await asyncio.sleep(1.2)

        post_gate = await self._detect_auth_or_captcha(page)
        if post_gate.get("status") == "auth_required":
            qr_path = await self._capture_qr_screenshot(page, payload.account)
            return PublishResult(
                platform=self.platform,
                account=payload.account,
                status="auth_required",
                message=post_gate.get("reason") or QR_LOGIN_MESSAGE,
                page_url=str(getattr(page, "url", "") or ""),
                screenshot_path=qr_path,
                filled_fields=filled_fields,
                validation_issues=issues,
                dry_run=False,
            )

        shot_path = await self.browser_manager.save_screenshot(
            page, f"wechat_published_{payload.account}"
        )
        return PublishResult(
            platform=self.platform,
            account=payload.account,
            status="published",
            message="已点击「发表」，微信视频号视频发布已提交。",
            page_url=str(getattr(page, "url", "") or ""),
            screenshot_path=shot_path,
            filled_fields=filled_fields,
            validation_issues=issues,
            dry_run=False,
        )

    # ------------------------------------------------------------------
    # Creator Analytics (XHR interception + DOM fallback)
    # ------------------------------------------------------------------

    async def _scrape_analytics_from_dom(
        self,
        page: Any,
        account: str,
        limit: int,
        fetched_at: str,
    ) -> list[AnalyticsRecord]:
        """Fallback DOM scraper for WeChat Channels post list / statistic tables."""
        records: list[AnalyticsRecord] = []
        row_selectors = (
            ".post-item",
            ".finder-post-item",
            '[class*="post-list"] [class*="post-item"]',
            ".weui-desktop-table tbody tr",
            "table tbody tr",
        )
        _, matched_sel, scope = await self._find_locator_across_scopes(
            page, row_selectors, visible_only=False, timeout_ms=2000
        )
        if matched_sel is None or scope is None:
            return records

        try:
            rows = scope.locator(matched_sel)
            count = await rows.count()
            for idx in range(min(count, limit)):
                row = rows.nth(idx)
                text = (await row.inner_text()).strip()
                if not text:
                    continue
                vid = ""
                for attr in ("data-id", "data-object-id", "data-export-id"):
                    try:
                        val = await row.get_attribute(attr)
                        if val:
                            vid = str(val).strip()
                            break
                    except Exception:
                        continue
                rec = parse_analytics_row_text(
                    text,
                    account=account,
                    video_id=vid,
                    fetched_at=fetched_at,
                )
                if rec is not None:
                    records.append(rec)
        except Exception:
            pass
        return records[:limit]

    async def fetch_analytics(
        self,
        account: str = "main",
        limit: int = 30,
    ) -> list[AnalyticsRecord]:
        """Fetch creator analytics via XHR interception (/mmfinderassistant-bin/) + DOM fallback."""
        page = await self.browser_manager.get_or_open_page(
            account=account,
            url_substring="channels.weixin.qq.com",
            open_url=HOME_URL,
        )

        captured_payloads: list[tuple[str, Any]] = []
        pending_tasks: list[asyncio.Task[Any]] = []

        async def _capture_response(resp: Any) -> None:
            try:
                url = str(getattr(resp, "url", "") or "")
                if not any(pat in url for pat in XHR_ANALYTICS_PATTERNS):
                    return
                if getattr(resp, "status", 200) >= 400:
                    return
                body = await resp.json()
                captured_payloads.append((url, body))
            except Exception:
                try:
                    txt = await resp.text()
                    if txt and txt.lstrip().startswith(("{", "[")):
                        captured_payloads.append((str(getattr(resp, "url", "")), json.loads(txt)))
                except Exception:
                    pass

        def _on_response(resp: Any) -> None:
            try:
                task = asyncio.create_task(_capture_response(resp))
                pending_tasks.append(task)
            except Exception:
                pass

        listener_attached = False
        if hasattr(page, "on"):
            try:
                page.on("response", _on_response)
                listener_attached = True
            except Exception:
                pass

        try:
            for target_url in (POST_LIST_URL, STATISTIC_URL):
                try:
                    await page.goto(
                        target_url,
                        wait_until="domcontentloaded",
                        timeout=self.config.default_timeout_ms,
                    )
                    try:
                        await page.wait_for_load_state("networkidle", timeout=4000)
                    except Exception:
                        await asyncio.sleep(0.8)
                except Exception as exc:
                    self.logger.debug("Navigation to %s warning: %s", target_url, exc)

                gate = await self._detect_auth_or_captcha(page)
                if gate.get("status") == "auth_required":
                    qr_path = await self._capture_qr_screenshot(page, account)
                    raise PermissionError(
                        f"auth_required: {QR_LOGIN_MESSAGE}（二维码截图：{qr_path}）"
                    )
                if gate.get("status") == "captcha_required":
                    raise PermissionError("captcha_required: 检测到视频号安全验证，请人工处理。")

                if captured_payloads and target_url == POST_LIST_URL and pending_tasks:
                    await asyncio.gather(*pending_tasks, return_exceptions=True)
                    pending_tasks.clear()

            if pending_tasks:
                await asyncio.gather(*pending_tasks, return_exceptions=True)
        finally:
            if listener_attached and hasattr(page, "remove_listener"):
                try:
                    page.remove_listener("response", _on_response)
                except Exception:
                    pass

        fetched_at = datetime.now().isoformat(timespec="seconds")
        merged_by_key: dict[str, AnalyticsRecord] = {}
        ordered_keys: list[str] = []

        for _, payload_data in captured_payloads:
            for item in _extract_list_candidates(payload_data):
                rec = parse_analytics_item(item, account=account, fetched_at=fetched_at)
                if rec is None:
                    continue
                key = rec.video_id or rec.title
                if key not in merged_by_key:
                    merged_by_key[key] = rec
                    ordered_keys.append(key)
                else:
                    prev = merged_by_key[key]
                    merged_by_key[key] = prev.model_copy(
                        update={
                            "plays": max(prev.plays, rec.plays),
                            "hearts": max(prev.hearts, rec.hearts),
                            "likes": max(prev.likes, rec.likes),
                            "comments": max(prev.comments, rec.comments),
                            "shares": max(prev.shares, rec.shares),
                            "favorites": max(prev.favorites, rec.favorites),
                            "new_followers": max(prev.new_followers, rec.new_followers),
                            "avg_watch_seconds": rec.avg_watch_seconds or prev.avg_watch_seconds,
                            "completion_rate": rec.completion_rate or prev.completion_rate,
                        }
                    )

        records = [merged_by_key[k] for k in ordered_keys][:limit]
        if records:
            return records

        return await self._scrape_analytics_from_dom(
            page, account=account, limit=limit, fetched_at=fetched_at
        )

    # ------------------------------------------------------------------
    # Comments Management & Pinning (channels.weixin.qq.com/platform/comment)
    # ------------------------------------------------------------------

    async def _select_video_in_comment_page(self, page: Any, video_id: str) -> bool:
        """Select a specific video on the comment management page via ONE combined wait."""
        if not video_id or not video_id.strip():
            return False
        needle = video_id.strip()
        loc, _, _ = await self._find_locator_across_scopes(
            page,
            (
                f'[data-id="{needle}"]',
                f'[data-object-id="{needle}"]',
                f'[data-export-id="{needle}"]',
                f'.video-item:has-text("{needle}")',
                f'.post-item:has-text("{needle}")',
            ),
            visible_only=True,
            timeout_ms=1500,
        )
        if loc is None:
            return False
        try:
            await loc.click(timeout=2500)
            await asyncio.sleep(0.4)
            return True
        except Exception:
            return False

    async def _scrape_comments_from_dom(
        self,
        page: Any,
        video_id: str,
        limit: int,
    ) -> list[CommentItem]:
        """Fallback DOM scraper for WeChat Channels comment items."""
        items: list[CommentItem] = []
        selectors = (
            ".comment-item",
            '[class*="comment-list"] [class*="comment-item"]',
            '[class*="comment-list"] [class*="item"]',
        )
        _, matched_sel, scope = await self._find_locator_across_scopes(
            page, selectors, visible_only=False, timeout_ms=2000
        )
        if matched_sel is None or scope is None:
            return items

        try:
            rows = scope.locator(matched_sel)
            count = await rows.count()
            for idx in range(min(count, limit)):
                row = rows.nth(idx)
                full_text = (await row.inner_text()).strip()
                if not full_text:
                    continue
                cid = ""
                for attr in ("data-comment-id", "data-id"):
                    try:
                        val = await row.get_attribute(attr)
                        if val:
                            cid = str(val).strip()
                            break
                    except Exception:
                        continue

                author = ""
                content = ""
                try:
                    author_loc = row.locator(
                        '.comment-author, .nickname, [class*="nickname"], [class*="author"]'
                    ).first
                    if await author_loc.count():
                        author = (await author_loc.inner_text()).strip()
                except Exception:
                    pass
                try:
                    content_loc = row.locator(
                        '.comment-content, .content, [class*="content"], [class*="text"]'
                    ).first
                    if await content_loc.count():
                        content = (await content_loc.inner_text()).strip()
                except Exception:
                    pass

                if not content:
                    lines = [ln.strip() for ln in full_text.splitlines() if ln.strip()]
                    if not author and len(lines) >= 2:
                        author = lines[0]
                        content = lines[1]
                    else:
                        content = lines[0] if lines else full_text

                is_pinned = "置顶" in full_text and "取消置顶" not in content
                items.append(
                    CommentItem(
                        platform=self.platform,
                        video_id=video_id,
                        comment_id=cid or f"dom_{idx}",
                        author=author,
                        content=content,
                        is_pinned=is_pinned,
                    )
                )
        except Exception:
            pass
        return items[:limit]

    async def list_comments(
        self,
        video_id: str,
        account: str = "main",
        limit: int = 20,
    ) -> list[CommentItem]:
        """List comments on https://channels.weixin.qq.com/platform/comment (XHR + DOM fallback)."""
        page = await self.browser_manager.get_or_open_page(
            account=account,
            url_substring="channels.weixin.qq.com",
            open_url=HOME_URL,
        )

        captured: list[Any] = []
        pending_tasks: list[asyncio.Task[Any]] = []

        async def _capture_comment_resp(resp: Any) -> None:
            try:
                url = str(getattr(resp, "url", "") or "")
                if not any(pat in url for pat in XHR_COMMENT_PATTERNS):
                    return
                if getattr(resp, "status", 200) >= 400:
                    return
                captured.append(await resp.json())
            except Exception:
                pass

        def _on_response(resp: Any) -> None:
            try:
                pending_tasks.append(asyncio.create_task(_capture_comment_resp(resp)))
            except Exception:
                pass

        listener_attached = False
        if hasattr(page, "on"):
            try:
                page.on("response", _on_response)
                listener_attached = True
            except Exception:
                pass

        try:
            await page.goto(
                COMMENT_URL,
                wait_until="domcontentloaded",
                timeout=self.config.default_timeout_ms,
            )
            try:
                await page.wait_for_load_state("networkidle", timeout=4000)
            except Exception:
                await asyncio.sleep(0.6)

            gate = await self._detect_auth_or_captcha(page)
            if gate.get("status") == "auth_required":
                qr_path = await self._capture_qr_screenshot(page, account)
                raise PermissionError(
                    f"auth_required: {QR_LOGIN_MESSAGE}（二维码截图：{qr_path}）"
                )
            if gate.get("status") == "captcha_required":
                raise PermissionError("captcha_required: 检测到视频号安全验证，请人工处理。")

            await self._select_video_in_comment_page(page, video_id)
            if pending_tasks:
                await asyncio.gather(*pending_tasks, return_exceptions=True)
        finally:
            if listener_attached and hasattr(page, "remove_listener"):
                try:
                    page.remove_listener("response", _on_response)
                except Exception:
                    pass

        comments: list[CommentItem] = []
        seen_ids: set[str] = set()
        for payload_data in captured:
            for raw_item in _extract_list_candidates(payload_data):
                parsed = parse_comment_item(raw_item, default_video_id=video_id)
                if parsed is None:
                    continue
                dedupe_key = parsed.comment_id or f"{parsed.author}:{parsed.content}"
                if dedupe_key in seen_ids:
                    continue
                seen_ids.add(dedupe_key)
                comments.append(parsed)
                if len(comments) >= limit:
                    return comments

        if comments:
            return comments[:limit]

        return await self._scrape_comments_from_dom(page, video_id=video_id, limit=limit)

    async def _pin_comment_in_dom(self, page: Any, text_snippet: str) -> bool:
        """Hover over the matching comment item, click 置顶, and confirm dialog if shown."""
        snippet = text_snippet.strip()[:24]
        if not snippet:
            return False

        row, _, scope = await self._find_locator_across_scopes(
            page,
            (
                f'.comment-item:has-text("{snippet}")',
                f'[class*="comment"]:has-text("{snippet}")',
            ),
            visible_only=False,
            timeout_ms=2500,
        )
        if row is None or scope is None:
            return False

        try:
            try:
                await row.hover(timeout=1500)
                await asyncio.sleep(0.25)
            except Exception:
                pass

            pin_btn = row.locator(
                'button:has-text("置顶"), a:has-text("置顶"), span:has-text("置顶")'
            ).first
            if not await pin_btn.count():
                more_btn = row.locator('[class*="more"], button:has-text("更多")').first
                if await more_btn.count():
                    await more_btn.click(timeout=1500)
                    await asyncio.sleep(0.2)
                pin_hit = await find_first_locator(
                    scope,
                    ('.weui-desktop-dropdown__list-item:has-text("置顶")', 'button:has-text("置顶")'),
                    timeout_ms=1500,
                    state="visible",
                )
                pin_btn = pin_hit[0] if pin_hit is not None else None

            if pin_btn is not None and await pin_btn.count():
                await pin_btn.click(timeout=2500)
                await asyncio.sleep(0.35)
                confirm_hit = await find_first_locator(
                    scope,
                    (
                        '.weui-desktop-dialog button.weui-desktop-btn_primary:has-text("确定")',
                        '.weui-desktop-dialog button:has-text("置顶")',
                    ),
                    timeout_ms=1500,
                    state="visible",
                )
                if confirm_hit is not None:
                    await confirm_hit[0].click(timeout=2000)
                    await asyncio.sleep(0.25)
                return True
        except Exception:
            pass
        return False

    async def post_comment(
        self,
        video_id: str,
        text: str,
        pin: bool = False,
        account: str = "main",
    ) -> dict[str, Any]:
        """Post a comment under a video on WeChat Channels and optionally pin it."""
        clean_text = (text or "").strip()
        if not clean_text:
            return {
                "ok": False,
                "status": "error",
                "platform": self.platform,
                "account": account,
                "video_id": video_id,
                "pinned": False,
                "message": "评论内容不能为空。",
            }

        page = await self.browser_manager.get_or_open_page(
            account=account,
            url_substring="channels.weixin.qq.com",
            open_url=COMMENT_URL,
        )

        gate = await self._detect_auth_or_captcha(page)
        if gate.get("status") == "auth_required":
            qr_path = await self._capture_qr_screenshot(page, account)
            return {
                "ok": False,
                "status": "auth_required",
                "platform": self.platform,
                "account": account,
                "video_id": video_id,
                "pinned": False,
                "qr_screenshot_path": qr_path,
                "message": QR_LOGIN_MESSAGE,
            }
        if gate.get("status") == "captcha_required":
            shot = await self.browser_manager.save_screenshot(page, f"wechat_captcha_{account}")
            return {
                "ok": False,
                "status": "captcha_required",
                "platform": self.platform,
                "account": account,
                "video_id": video_id,
                "pinned": False,
                "screenshot_path": shot,
                "message": "检测到安全验证，请人工处理。",
            }

        await self._select_video_in_comment_page(page, video_id)

        input_selectors = (
            'textarea[placeholder*="评论"]',
            'textarea[placeholder*="说点什么"]',
            ".comment-input textarea",
            '.comment-editor [contenteditable="true"]',
            "div.input-editor",
            "textarea",
        )
        submit_selectors = (
            'button.weui-desktop-btn_primary:has-text("评论")',
            'button.weui-desktop-btn_primary:has-text("发表")',
            'button.weui-desktop-btn_primary:has-text("发送")',
            'button:has-text("发表评论")',
            'button:has-text("评论")',
            'button:has-text("发送")',
        )

        input_loc, used_sel, _ = await self._find_locator_across_scopes(
            page, input_selectors, visible_only=True, timeout_ms=3000
        )
        if input_loc is None or used_sel is None:
            shot = await self.browser_manager.save_screenshot(page, f"wechat_comment_err_{account}")
            return {
                "ok": False,
                "status": "error",
                "platform": self.platform,
                "account": account,
                "video_id": video_id,
                "pinned": False,
                "screenshot_path": shot,
                "message": "未找到视频号评论输入框。",
            }

        try:
            await input_loc.fill(clean_text)
        except Exception:
            await input_loc.click(timeout=2000)
            await page.keyboard.insert_text(clean_text)

        submit_btn, submit_sel, _ = await self._find_locator_across_scopes(
            page, submit_selectors, visible_only=True, timeout_ms=3000
        )
        if submit_btn is None or submit_sel is None:
            shot = await self.browser_manager.save_screenshot(page, f"wechat_comment_err_{account}")
            return {
                "ok": False,
                "status": "error",
                "platform": self.platform,
                "account": account,
                "video_id": video_id,
                "pinned": False,
                "screenshot_path": shot,
                "message": "已填写评论但未找到发送/发表按钮。",
            }

        await submit_btn.click(timeout=3000)
        await asyncio.sleep(0.6)
        pinned = False
        if pin:
            pinned = await self._pin_comment_in_dom(page, clean_text)

        shot = await self.browser_manager.save_screenshot(page, f"wechat_comment_{account}")
        return {
            "ok": True,
            "status": "ok",
            "platform": self.platform,
            "account": account,
            "video_id": video_id,
            "text": clean_text,
            "pinned": pinned,
            "screenshot_path": shot,
            "message": "评论已发表并置顶。" if pinned else (
                "评论已发表（未能自动置顶，请手动确认置顶）。" if pin else "评论已发表。"
            ),
        }

    async def reply_comment(
        self,
        video_id: str,
        comment_id: str,
        text: str,
        account: str = "main",
    ) -> dict[str, Any]:
        """Reply to a specific audience comment on WeChat Channels."""
        clean_text = (text or "").strip()
        if not clean_text:
            return {
                "ok": False,
                "status": "error",
                "platform": self.platform,
                "account": account,
                "video_id": video_id,
                "comment_id": comment_id,
                "message": "回复内容不能为空。",
            }

        page = await self.browser_manager.get_or_open_page(
            account=account,
            url_substring="channels.weixin.qq.com",
            open_url=COMMENT_URL,
        )

        gate = await self._detect_auth_or_captcha(page)
        if gate.get("status") == "auth_required":
            qr_path = await self._capture_qr_screenshot(page, account)
            return {
                "ok": False,
                "status": "auth_required",
                "platform": self.platform,
                "account": account,
                "video_id": video_id,
                "comment_id": comment_id,
                "qr_screenshot_path": qr_path,
                "message": QR_LOGIN_MESSAGE,
            }
        if gate.get("status") == "captcha_required":
            shot = await self.browser_manager.save_screenshot(page, f"wechat_captcha_{account}")
            return {
                "ok": False,
                "status": "captcha_required",
                "platform": self.platform,
                "account": account,
                "video_id": video_id,
                "comment_id": comment_id,
                "screenshot_path": shot,
                "message": "检测到安全验证，请人工处理。",
            }

        await self._select_video_in_comment_page(page, video_id)

        row_selectors = (
            f'[data-comment-id="{comment_id}"]',
            f'[data-id="{comment_id}"]',
            f'.comment-item:has-text("{comment_id}")',
            ".comment-item",
        )
        target_row, _, target_scope = await self._find_locator_across_scopes(
            page, row_selectors, visible_only=False, timeout_ms=2500
        )
        if target_row is None or target_scope is None:
            shot = await self.browser_manager.save_screenshot(page, f"wechat_reply_err_{account}")
            return {
                "ok": False,
                "status": "error",
                "platform": self.platform,
                "account": account,
                "video_id": video_id,
                "comment_id": comment_id,
                "screenshot_path": shot,
                "message": f"未找到目标评论 '{comment_id}'。",
            }

        try:
            await target_row.hover(timeout=1500)
            await asyncio.sleep(0.2)
        except Exception:
            pass

        reply_trigger = target_row.locator(
            'button:has-text("回复"), a:has-text("回复"), span:has-text("回复")'
        ).first
        if await reply_trigger.count():
            await reply_trigger.click(timeout=2500)
            await asyncio.sleep(0.25)

        reply_inputs = (
            'textarea[placeholder*="回复"]',
            ".reply-input textarea",
            '.reply-editor [contenteditable="true"]',
            'textarea[placeholder*="评论"]',
            "textarea",
        )
        reply_submits = (
            'button.weui-desktop-btn_primary:has-text("回复")',
            'button.weui-desktop-btn_primary:has-text("发送")',
            'button:has-text("发送")',
            'button:has-text("回复")',
        )

        inp, used_sel, _ = await self._find_locator_across_scopes(
            page, reply_inputs, visible_only=True, timeout_ms=3000
        )
        if inp is None or used_sel is None:
            shot = await self.browser_manager.save_screenshot(page, f"wechat_reply_err_{account}")
            return {
                "ok": False,
                "status": "error",
                "platform": self.platform,
                "account": account,
                "video_id": video_id,
                "comment_id": comment_id,
                "screenshot_path": shot,
                "message": "未找到回复输入框。",
            }

        try:
            await inp.fill(clean_text)
        except Exception:
            await inp.click(timeout=2000)
            await page.keyboard.insert_text(clean_text)

        submit_btn, submit_sel, _ = await self._find_locator_across_scopes(
            page, reply_submits, visible_only=True, timeout_ms=3000
        )
        if submit_btn is None or submit_sel is None:
            shot = await self.browser_manager.save_screenshot(page, f"wechat_reply_err_{account}")
            return {
                "ok": False,
                "status": "error",
                "platform": self.platform,
                "account": account,
                "video_id": video_id,
                "comment_id": comment_id,
                "screenshot_path": shot,
                "message": "已填写回复但未找到发送按钮。",
            }

        await submit_btn.click(timeout=3000)
        await asyncio.sleep(0.5)
        shot = await self.browser_manager.save_screenshot(page, f"wechat_reply_{account}")
        return {
            "ok": True,
            "status": "ok",
            "platform": self.platform,
            "account": account,
            "video_id": video_id,
            "comment_id": comment_id,
            "text": clean_text,
            "screenshot_path": shot,
            "message": "评论回复已发送。",
        }
