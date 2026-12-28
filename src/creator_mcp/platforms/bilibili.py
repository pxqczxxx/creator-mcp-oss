"""Dual-engine Bilibili (B站) creator adapter for creator-mcp.

Combines:
1. Pure HTTP API Engine (preferred for login check, analytics, comment listing/posting/replying/pinning)
   with Bilibili WBI signing, realistic creator headers, and automatic Playwright DOM fallback
   when Bilibili returns auth/risk-control codes (-101 / -403 / -352 / -412).
2. Playwright Upload & Fill Engine targeting https://member.bilibili.com/platform/upload/video/frame
   with strict default review safety (mode='review' pauses before clicking 立即投稿 + full screenshot;
   mode='publish' requires confirm_publish=True; zero CAPTCHA/QR bypasses).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import time
import urllib.parse
from collections.abc import Sequence
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, NamedTuple

import httpx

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
    check_zero_episode_number_rule,
    copy_to_clipboard,
    find_first_locator,
    parse_cn_number,
    safe_click,
    safe_fill_text,
    safe_upload_file,
    set_input_files_cdp_safe,
)

# ---------------------------------------------------------------------------
# Bilibili endpoints, limits, and constants
# ---------------------------------------------------------------------------

BILIBILI_UPLOAD_URL = "https://member.bilibili.com/platform/upload/video/frame"
BILIBILI_HOME_URL = "https://member.bilibili.com/platform/home"
BILIBILI_ARCHIVES_PAGE_URL = "https://member.bilibili.com/platform/upload-manager/article"
BILIBILI_VIDEO_URL_PREFIX = "https://www.bilibili.com/video/"

BILIBILI_NAV_API = "https://api.bilibili.com/x/web-interface/nav"
BILIBILI_VIEW_API = "https://api.bilibili.com/x/web-interface/view"
BILIBILI_ARCHIVES_API = "https://member.bilibili.com/x/web/archives"
BILIBILI_INDEX_STAT_API = "https://member.bilibili.com/x/web/index/stat"
BILIBILI_REPLY_LIST_API = "https://api.bilibili.com/x/v2/reply"
BILIBILI_REPLY_WBI_MAIN_API = "https://api.bilibili.com/x/v2/reply/wbi/main"
BILIBILI_REPLY_ADD_API = "https://api.bilibili.com/x/v2/reply/add"
BILIBILI_REPLY_TOP_API = "https://api.bilibili.com/x/v2/reply/top"

BILIBILI_MAX_TITLE_LEN = 80
BILIBILI_MAX_TAGS = 10
BILIBILI_MAX_TAG_LEN = 20
BILIBILI_MAX_DESC_LEN = 2000
BILIBILI_MAX_CHAPTERS = 10
BILIBILI_MAX_COMMENT_LEN = 1000

HTTP_FALLBACK_CODES: frozenset[int] = frozenset({-101, -403, -352, -412})
WBI_CACHE_TTL_SECONDS = 3600.0
CN_TZ = timezone(timedelta(hours=8))

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36 Edg/131.0.0.0"
)

# Exact 64-integer WBI mixin permutation table
MIXIN_KEY_ENC_TAB: tuple[int, ...] = (
    46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35,
    27, 43, 5, 49, 33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13,
    37, 48, 7, 16, 24, 55, 40, 61, 26, 17, 0, 1, 60, 51, 30, 4,
    22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11, 36, 20, 34, 44, 52,
)

# Bilibili 2024+ 51-bit BV <-> AV conversion constants
_BV_XOR_CODE = 23442827791579
_BV_MASK_CODE = 2251799813685247
_BV_MAX_AID = 1 << 51
_BV_ALPHABET = "FcwAPNKTMug3GV5Lj7EJnHpWsx4tb8haYeviqBz6rkCy12mUSDQX9RdoZf"
_BV_BASE = len(_BV_ALPHABET)
_BV_PATTERN = re.compile(r"\b(BV1[0-9A-Za-z]{9})\b")
_AV_PATTERN = re.compile(r"\bav(\d+)\b", re.IGNORECASE)
_EP_COVER_PATTERN = re.compile(r"EP\.?\s*\d+", re.IGNORECASE)
_TIMESTAMP_LINE_PATTERN = re.compile(r"(?m)^\s*(?:\d{1,2}:)?\d{1,2}:\d{2}\s+\S+")
_TS_VALUE_PATTERN = re.compile(r"^(?:(\d{1,2}):)?(\d{1,2}):(\d{2})$")

# ---------------------------------------------------------------------------
# Partition (tid) catalog & resolver
# ---------------------------------------------------------------------------


class BilibiliPartition(NamedTuple):
    """Canonical Bilibili video partition definition."""

    tid: int
    parent: str
    name: str
    aliases: tuple[str, ...] = ()


BILIBILI_PARTITIONS: tuple[BilibiliPartition, ...] = (
    # 知识 (parent tid=36)
    BilibiliPartition(228, "知识", "人文历史", ("人文", "历史", "科普", "文学", "知识")),
    BilibiliPartition(208, "知识", "校园学习", ("学习", "校园", "专题", "专题解析", "写作", "进阶")),
    BilibiliPartition(201, "知识", "科学科普", ("科普", "科学", "物理", "化学", "生物", "数学", "地理")),
    BilibiliPartition(124, "知识", "社科·法律·心理", ("社科法律心理", "社科人文", "社科", "心理", "法律", "人文社科")),
    BilibiliPartition(207, "知识", "财经商业", ("财经", "商业", "经济")),
    BilibiliPartition(209, "知识", "职业职场", ("职场", "职业")),
    BilibiliPartition(229, "知识", "设计·创意", ("设计创意", "设计", "创意")),
    BilibiliPartition(122, "知识", "野生技能协会", ("野生技能", "技能")),
    # 科技 (parent tid=188)
    BilibiliPartition(95, "科技", "数码", ("科技数码",)),
    BilibiliPartition(230, "科技", "软件应用", ("软件", "工具")),
    BilibiliPartition(231, "科技", "计算机技术", ("计算机", "编程", "代码", "AI")),
    BilibiliPartition(232, "科技", "科工机械", ("机械", "科工")),
    BilibiliPartition(233, "科技", "极客DIY", ("极客", "DIY")),
    # 动画 (parent tid=1)
    BilibiliPartition(47, "动画", "短片·手书", ("短片手书", "手书", "动画短片")),
    BilibiliPartition(24, "动画", "MAD·AMV", ("MAD", "AMV")),
    BilibiliPartition(25, "动画", "MMD·3D", ("MMD",)),
    BilibiliPartition(257, "动画", "配音", ()),
    BilibiliPartition(27, "动画", "综合", ("动画综合",)),
    # 影视 (parent tid=181)
    BilibiliPartition(182, "影视", "影视杂谈", ()),
    BilibiliPartition(183, "影视", "影视剪辑", ()),
    BilibiliPartition(85, "影视", "小剧场", ()),
    BilibiliPartition(184, "影视", "预告·资讯", ("预告资讯",)),
    # 生活 (parent tid=160)
    BilibiliPartition(21, "生活", "日常", ("生活日常",)),
    BilibiliPartition(138, "生活", "搞笑", ()),
    BilibiliPartition(161, "生活", "手工", ()),
    BilibiliPartition(162, "生活", "绘画", ()),
    BilibiliPartition(250, "生活", "出行", ()),
    # 资讯 (parent tid=202)
    BilibiliPartition(203, "资讯", "热点", ()),
    BilibiliPartition(204, "资讯", "环球", ()),
    BilibiliPartition(205, "资讯", "社会", ()),
    BilibiliPartition(206, "资讯", "综合", ("资讯综合",)),
)

DEFAULT_PARTITION = BILIBILI_PARTITIONS[0]  # 知识 -> 人文历史 (tid=228)
SCIENCE_DEFAULT_PARTITION = BILIBILI_PARTITIONS[2]  # 知识 -> 科学科普 (tid=201)

_PARTITION_BY_TID: dict[int, BilibiliPartition] = {p.tid: p for p in BILIBILI_PARTITIONS}


def _norm_key(text: str) -> str:
    return re.sub(r"[\s·•・\.\-_/>→=>：:]+", "", text.strip().lower())


def _build_partition_lookup() -> dict[str, BilibiliPartition]:
    table: dict[str, BilibiliPartition] = {}
    for part in BILIBILI_PARTITIONS:
        # Exact full path ("知识人文历史") takes priority over bare sub-name ("综合")
        table[_norm_key(f"{part.parent}{part.name}")] = part
        table.setdefault(_norm_key(part.name), part)
        for alias in part.aliases:
            table.setdefault(_norm_key(alias), part)
    return table


_PARTITION_LOOKUP: dict[str, BilibiliPartition] = _build_partition_lookup()


def _is_portrait_series(series: str | None) -> bool:
    if not series:
        return False
    lowered = series.lower()
    return any(k in lowered for k in ("long_form", "portrait", "长片专栏", "长片"))


def _is_science_series(series: str | None) -> bool:
    if not series:
        return False
    lowered = series.lower()
    return any(k in lowered for k in ("science_lab", "physics_lab", "科普", "science", "物理"))


def resolve_bilibili_partition(
    partition: str | int | None,
    series: str | None = None,
) -> BilibiliPartition | None:
    """Resolve a partition name, path ('知识 -> 人文历史（或 校园学习）'), or tid into BilibiliPartition.

    Returns sensible default when partition is None/empty; returns None if explicitly unrecognized.
    """
    if partition is None or (isinstance(partition, str) and not partition.strip()):
        return SCIENCE_DEFAULT_PARTITION if _is_science_series(series) else DEFAULT_PARTITION

    if isinstance(partition, int):
        return _PARTITION_BY_TID.get(partition)

    raw = str(partition).strip()
    if raw.isdigit():
        return _PARTITION_BY_TID.get(int(raw))

    # Handle workspace format like "知识 → 人文历史（或 校园学习）"
    candidates: list[str] = []
    paren_match = re.search(r"[（(](?:或|or|/|\s)*([^）)]+)[）)]", raw, re.IGNORECASE)
    primary = re.sub(r"[（(][^）)]*[）)]", "", raw).strip()
    if primary:
        candidates.append(primary)
    if paren_match:
        candidates.append(paren_match.group(1).strip())
    if raw not in candidates:
        candidates.append(raw)

    for candidate in candidates:
        if candidate.isdigit():
            found = _PARTITION_BY_TID.get(int(candidate))
            if found:
                return found
        key = _norm_key(candidate)
        if key in _PARTITION_LOOKUP:
            return _PARTITION_LOOKUP[key]
        # Try splitting "parent -> sub" and resolving sub with parent disambiguation
        parts = [p.strip() for p in re.split(r"->|→|=>|/|>", candidate) if p.strip()]
        if len(parts) >= 2:
            combined = _norm_key(parts[0] + parts[-1])
            if combined in _PARTITION_LOOKUP:
                return _PARTITION_LOOKUP[combined]
            sub_key = _norm_key(parts[-1])
            if sub_key in _PARTITION_LOOKUP:
                return _PARTITION_LOOKUP[sub_key]

    return None


# ---------------------------------------------------------------------------
# WBI signing, BV/AV conversion, timestamp & chapter utilities
# ---------------------------------------------------------------------------


def get_mixin_key(orig: str) -> str:
    """Compute the 32-char WBI mixin key from concatenated img_key + sub_key."""
    return "".join(orig[i] for i in MIXIN_KEY_ENC_TAB if i < len(orig))[:32]


def extract_wbi_keys_from_nav(nav_data: dict[str, Any]) -> tuple[str, str] | None:
    """Extract (img_key, sub_key) from /x/web-interface/nav data payload."""
    wbi_img = nav_data.get("wbi_img")
    if not isinstance(wbi_img, dict):
        return None
    img_url = str(wbi_img.get("img_url") or "")
    sub_url = str(wbi_img.get("sub_url") or "")
    if not img_url or not sub_url:
        return None
    img_key = img_url.rsplit("/", 1)[-1].split(".", 1)[0]
    sub_key = sub_url.rsplit("/", 1)[-1].split(".", 1)[0]
    if not img_key or not sub_key:
        return None
    return img_key, sub_key


def sign_wbi_params(
    params: dict[str, Any],
    img_key: str,
    sub_key: str,
    *,
    wts: int | None = None,
) -> dict[str, Any]:
    """Attach WBI wts + w_rid MD5 signature to query parameters."""
    mixin_key = get_mixin_key(img_key + sub_key)
    signed = dict(params)
    signed["wts"] = int(time.time()) if wts is None else int(wts)
    sorted_items = sorted(signed.items(), key=lambda kv: kv[0])
    filtered = {
        k: "".join(ch for ch in str(v) if ch not in "!'()*")
        for k, v in sorted_items
    }
    query = urllib.parse.urlencode(filtered, quote_via=urllib.parse.quote)
    w_rid = hashlib.md5(f"{query}{mixin_key}".encode()).hexdigest()
    filtered["w_rid"] = w_rid
    return filtered


def bv2av(bvid: str) -> int:
    """Convert a Bilibili BV ID (12-char BV1...) to its numeric aid."""
    cleaned = bvid.strip()
    if len(cleaned) != 12 or not cleaned.startswith("BV1"):
        raise ValueError(f"Invalid Bilibili BV ID: {bvid!r}")
    chars = list(cleaned)
    chars[3], chars[9] = chars[9], chars[3]
    chars[4], chars[7] = chars[7], chars[4]
    tmp = 0
    for ch in chars[3:]:
        idx = _BV_ALPHABET.find(ch)
        if idx < 0:
            raise ValueError(f"Invalid Base58 character {ch!r} in BV ID {bvid!r}")
        tmp = tmp * _BV_BASE + idx
    return int((tmp & _BV_MASK_CODE) ^ _BV_XOR_CODE)


def av2bv(aid: int) -> str:
    """Convert a numeric Bilibili aid to its 12-char BV1... ID."""
    chars = list("BV1000000000")
    tmp = (_BV_MAX_AID | int(aid)) ^ _BV_XOR_CODE
    pos = 11
    while pos >= 3:
        chars[pos] = _BV_ALPHABET[tmp % _BV_BASE]
        tmp //= _BV_BASE
        pos -= 1
    chars[3], chars[9] = chars[9], chars[3]
    chars[4], chars[7] = chars[7], chars[4]
    return "".join(chars)


def extract_bvid(text: str | None) -> str | None:
    """Extract BV ID from a plain ID or Bilibili URL."""
    if not text:
        return None
    match = _BV_PATTERN.search(text)
    return match.group(1) if match else None


def format_timestamp(seconds: int, raw_ts: str = "") -> str:
    """Format a chapter timestamp cleanly as MM:SS or HH:MM:SS."""
    cleaned = raw_ts.strip()
    match = _TS_VALUE_PATTERN.match(cleaned)
    if match:
        hours_str, mins_str, secs_str = match.groups()
        if hours_str is not None:
            return f"{int(hours_str):02d}:{int(mins_str):02d}:{int(secs_str):02d}"
        return f"{int(mins_str):02d}:{int(secs_str):02d}"
    total = max(0, int(seconds))
    hours, rem = divmod(total, 3600)
    mins, secs = divmod(rem, 60)
    if hours > 0:
        return f"{hours:02d}:{mins:02d}:{secs:02d}"
    return f"{mins:02d}:{secs:02d}"


def normalize_chapters(chapters: Sequence[ChapterItem]) -> list[ChapterItem]:
    """Return chapters sorted by seconds with normalized timestamps."""
    normalized = [
        ChapterItem(
            timestamp=format_timestamp(c.seconds, c.timestamp),
            seconds=int(c.seconds),
            title=c.title.strip(),
        )
        for c in chapters
    ]
    normalized.sort(key=lambda c: c.seconds)
    return normalized


def description_has_timestamps(description: str) -> bool:
    """Detect whether description already contains Bilibili jump timestamp lines (e.g. '00:00 ...')."""
    if not description:
        return False
    return bool(_TIMESTAMP_LINE_PATTERN.search(description))


def format_chapters_block(chapters: Sequence[ChapterItem]) -> str:
    """Render Bilibili-compatible jump timestamps block (auto-recognized in Bilibili descriptions)."""
    if not chapters:
        return ""
    norm = normalize_chapters(chapters)
    header = f"【全片 {len(norm)} 幕空降时间戳】" if len(norm) == 7 else "【视频分段空降时间戳】"
    lines = [header, *[f"{c.timestamp} {c.title}" for c in norm]]
    return "\n".join(lines)


def build_description_with_chapters(
    description: str,
    chapters: Sequence[ChapterItem],
) -> tuple[str, bool]:
    """Append formatted jump timestamps to description if chapters exist and are not already embedded."""
    base = (description or "").strip()
    if not chapters or description_has_timestamps(base):
        return base, False
    block = format_chapters_block(chapters)
    if not base:
        return block, True
    return f"{base}\n\n{block}", True


def _clean_tags(tags: Sequence[str]) -> list[str]:
    cleaned: list[str] = []
    seen: set[str] = set()
    for raw in tags:
        tag = str(raw).strip().lstrip("#").strip()
        if not tag:
            continue
        key = tag.lower()
        if key in seen:
            continue
        seen.add(key)
        cleaned.append(tag)
    return cleaned


def _format_unix_ts(value: Any) -> str:
    """Convert Unix seconds timestamp (or pass through ISO/date string) into YYYY-MM-DD HH:MM:SS."""
    if value is None or value == "":
        return ""
    if isinstance(value, (int, float)):
        ts = float(value)
        if ts <= 0:
            return ""
        if ts > 10_000_000_000:  # milliseconds
            ts /= 1000.0
        return datetime.fromtimestamp(ts, tz=CN_TZ).strftime("%Y-%m-%d %H:%M:%S")
    text = str(value).strip()
    if text.isdigit():
        return _format_unix_ts(int(text))
    return text


def _parse_cookie_string(raw: str) -> dict[str, str]:
    cookies: dict[str, str] = {}
    for part in raw.split(";"):
        if "=" not in part:
            continue
        k, v = part.split("=", 1)
        k = k.strip()
        v = v.strip()
        if k:
            cookies[k] = v
    return cookies


def _parse_schedule_datetime(schedule_at: str) -> datetime | None:
    text = schedule_at.strip()
    if not text:
        return None
    for fmt in (
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M",
        "%Y/%m/%d %H:%M:%S",
        "%Y/%m/%d %H:%M",
    ):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# Playwright DOM selectors (resilient multi-fallback)
# ---------------------------------------------------------------------------

BILIBILI_LOGIN_URL_KEYWORDS: tuple[str, ...] = (
    "passport.bilibili.com",
    "login",
    "qrcode",
    "oauth",
)

BILIBILI_LOGIN_SELECTORS: tuple[str, ...] = (
    "text=扫码登录",
    "text=密码登录",
    "text=短信登录",
    ".bili-mini-login-wrapper",
    ".login-scan-wp",
    ".qrcode-box",
    "iframe[src*='passport.bilibili.com']",
)

BILIBILI_CAPTCHA_SELECTORS: tuple[str, ...] = (
    ".geetest_panel",
    ".geetest_popup_box",
    ".geetest_wind",
    "iframe[src*='geetest']",
    "iframe[src*='captcha']",
    "text=请完成安全验证",
    "text=请按顺序点击",
    "text=拖动滑块",
    "text=向右滑动完成拼图",
)

VIDEO_UPLOAD_SELECTORS: tuple[str, ...] = (
    ".bcc-upload input[type='file']",
    ".upload-area input[type='file']",
    "input[type='file'][accept*='mp4']",
    "input[type='file'][accept*='video']",
    "input[type='file']:not([accept*='image'])",
    "input[type='file']",
)

COVER_TRIGGER_SELECTORS: tuple[str, ...] = (
    "text=更换封面",
    "text=上传封面",
    ".cover-upload-btn",
    ".cover-editor-btn",
    "[class*='cover'] button:has-text('上传')",
    "[class*='cover'] [class*='upload']",
)

COVER_UPLOAD_SELECTORS: tuple[str, ...] = (
    ".cover-upload input[type='file']",
    "input[type='file'][accept*='image']",
    "input[type='file'][accept*='png']",
    "input[type='file'][accept*='jpg']",
)

COVER_CONFIRM_SELECTORS: tuple[str, ...] = (
    ".cover-cut-modal button:has-text('完成')",
    ".bcc-dialog button:has-text('完成')",
    ".bcc-dialog button:has-text('确定')",
    "button:has-text('完成')",
    "button:has-text('确 定')",
    "button:has-text('确认')",
)

TITLE_SELECTORS: tuple[str, ...] = (
    "input.input-val[placeholder*='标题']",
    "input[placeholder*='请输入稿件标题']",
    "input[placeholder*='清晰的标题']",
    "input[placeholder*='标题']",
    ".video-title input",
)

COPYRIGHT_ORIGINAL_SELECTORS: tuple[str, ...] = (
    "label:has-text('自制')",
    ".check-radio-v2-container:has-text('自制')",
    "span:has-text('自制')",
)

COPYRIGHT_REPOST_SELECTORS: tuple[str, ...] = (
    "label:has-text('转载')",
    ".check-radio-v2-container:has-text('转载')",
    "span:has-text('转载')",
)

PARTITION_TRIGGER_SELECTORS: tuple[str, ...] = (
    ".select-controller",
    ".type-select-container .select-box",
    "div[placeholder*='请选择分区']",
    "[class*='category-select']",
    "[class*='type-select'] .select-controller",
)

TAG_INPUT_SELECTORS: tuple[str, ...] = (
    "input[placeholder*='按回车键Enter创建标签']",
    "input[placeholder*='创建标签']",
    "input[placeholder*='标签']",
    ".tag-input-wrp input",
)

DESC_SELECTORS: tuple[str, ...] = (
    ".desc-text-wrp .ql-editor",
    ".archive-info-editor .ql-editor",
    "div.ql-editor[contenteditable='true']",
    "textarea[placeholder*='填写更全面的相关信息']",
    "textarea[placeholder*='简介']",
    "[class*='desc'] [contenteditable='true']",
    "[class*='desc'] textarea",
)

COLLECTION_TRIGGER_SELECTORS: tuple[str, ...] = (
    "text=加入合集",
    "text=选择合集",
    ".season-select .select-controller",
    "[class*='season'] .select-controller",
    "input[placeholder*='合集']",
)

SCHEDULE_TOGGLE_SELECTORS: tuple[str, ...] = (
    "label:has-text('定时发布')",
    ".dtime-wrp .switch-container",
    "[class*='dtime'] [role='switch']",
    "text=定时发布",
)

SCHEDULE_DATE_SELECTORS: tuple[str, ...] = (
    ".dtime-wrp input[placeholder*='日期']",
    "input[placeholder*='选择日期']",
    "input[placeholder*='定时']",
)

SCHEDULE_TIME_SELECTORS: tuple[str, ...] = (
    ".dtime-wrp input[placeholder*='时间']",
    "input[placeholder*='选择时间']",
)

CHAPTER_SECTION_TRIGGER_SELECTORS: tuple[str, ...] = (
    "text=分段章节",
    "button:has-text('切割章节')",
    "button:has-text('添加章节')",
    "text=添加分段",
)

DRAFT_BUTTON_SELECTORS: tuple[str, ...] = (
    "button:has-text('存草稿')",
    ".submit-draft:has-text('存草稿')",
    "span.submit-draft",
    "text=存草稿",
)

SUBMIT_BUTTON_SELECTORS: tuple[str, ...] = (
    "button:has-text('立即投稿')",
    ".submit-add:has-text('立即投稿')",
    "span.submit-add",
)

UPLOAD_DONE_SELECTORS: tuple[str, ...] = (
    "text=上传完成",
    "text=上传成功",
    ".item-upload-info .success",
    ".upload-status-intro:has-text('上传完成')",
    ".status-complete",
)


# ---------------------------------------------------------------------------
# BilibiliAdapter
# ---------------------------------------------------------------------------


class BilibiliAdapter(BasePlatformAdapter):
    """Dual-engine Bilibili (B站) adapter: pure HTTP API + Playwright DOM fallback."""

    platform: PlatformName = "bilibili"

    def __init__(self, browser_manager: Any, config: Any) -> None:
        super().__init__(browser_manager=browser_manager, config=config)
        self._wbi_keys: tuple[str, str] | None = None
        self._wbi_fetched_at: float = 0.0

    # ------------------------------------------------------------------
    # Validation
    # ------------------------------------------------------------------

    def validate_payload(
        self,
        payload: PublishPayload,
        dry_run: bool = False,
    ) -> list[ValidationIssue]:
        """Validate Bilibili iron rules, partition mapping, chapters, and zero-episode-number rule."""
        issues: list[ValidationIssue] = super().validate_payload(payload)

        # 1. Title rules: non-empty and <= 80 chars
        title = (payload.title or "").strip()
        if not title:
            issues.append(
                ValidationIssue(
                    level="error",
                    field="title",
                    message="B站稿件标题不能为空。",
                )
            )
        elif len(title) > BILIBILI_MAX_TITLE_LEN:
            issues.append(
                ValidationIssue(
                    level="error",
                    field="title",
                    message=f"B站标题不能超过 {BILIBILI_MAX_TITLE_LEN} 字（当前 {len(title)} 字）。",
                )
            )

        # 2. Zero-episode-number rule extras (cover filename EP.xx + 《长片专栏》 description check)
        if payload.cover_path:
            cover_name = Path(payload.cover_path).name
            if _EP_COVER_PATTERN.search(cover_name):
                issues.append(
                    ValidationIssue(
                        level="warning",
                        field="cover_path",
                        message=(
                            f"零期号铁律提醒：封面文件名 '{cover_name}' 包含期号标记（EP.xx），"
                            "请确认封面画面未暴露期号。"
                        ),
                    )
                )
        if _is_portrait_series(payload.series) and payload.description:
            issues.extend(
                check_zero_episode_number_rule(
                    payload.description,
                    field="description",
                    series=payload.series,
                )
            )

        # 3. Video file check (must exist when not dry_run)
        if not payload.video_path or not str(payload.video_path).strip():
            issues.append(
                ValidationIssue(
                    level="error",
                    field="video_path",
                    message="B站投稿必须提供本地视频路径 video_path。",
                )
            )
        else:
            video_file = Path(payload.video_path)
            if not video_file.is_file():
                issues.append(
                    ValidationIssue(
                        level="warning" if dry_run else "error",
                        field="video_path",
                        message=(
                            f"dry_run 模式提示：视频文件当前不存在于磁盘：{video_file}"
                            if dry_run
                            else f"B站视频文件不存在：{video_file}"
                        ),
                    )
                )

        # 4. Optional cover existence check
        if payload.cover_path:
            cover_file = Path(payload.cover_path)
            if not cover_file.is_file():
                issues.append(
                    ValidationIssue(
                        level="warning" if dry_run else "error",
                        field="cover_path",
                        message=(
                            f"dry_run 模式提示：封面文件当前不存在于磁盘：{cover_file}"
                            if dry_run
                            else f"B站封面文件不存在：{cover_file}"
                        ),
                    )
                )

        # 5. Tags rules: <= 10 tags, each <= 20 chars
        raw_tags = list(payload.tags or [])
        if len(raw_tags) > BILIBILI_MAX_TAGS:
            issues.append(
                ValidationIssue(
                    level="error",
                    field="tags",
                    message=f"B站标签最多 {BILIBILI_MAX_TAGS} 个（当前 {len(raw_tags)} 个）。",
                )
            )
        seen_tags: set[str] = set()
        valid_tag_count = 0
        for raw_tag in raw_tags:
            tag = str(raw_tag).strip().lstrip("#").strip()
            if not tag:
                issues.append(
                    ValidationIssue(
                        level="warning",
                        field="tags",
                        message="标签列表中包含空白标签，填表时将自动忽略。",
                    )
                )
                continue
            valid_tag_count += 1
            if len(tag) > BILIBILI_MAX_TAG_LEN:
                issues.append(
                    ValidationIssue(
                        level="error",
                        field="tags",
                        message=(
                            f"B站单个标签不能超过 {BILIBILI_MAX_TAG_LEN} 字："
                            f"{tag!r}（当前 {len(tag)} 字）。"
                        ),
                    )
                )
            key = tag.lower()
            if key in seen_tags:
                issues.append(
                    ValidationIssue(
                        level="warning",
                        field="tags",
                        message=f"检测到重复标签 {tag!r}，填表时将自动去重。",
                    )
                )
            seen_tags.add(key)
        if valid_tag_count == 0:
            issues.append(
                ValidationIssue(
                    level="warning",
                    field="tags",
                    message="未设置标签；B站建议填写 3–10 个精准标签提升搜索与推荐分发。",
                )
            )

        # 6. Partition mapping validation (with sensible default when omitted)
        resolved_partition = resolve_bilibili_partition(payload.partition, payload.series)
        if resolved_partition is None:
            issues.append(
                ValidationIssue(
                    level="error",
                    field="partition",
                    message=(
                        f"无法识别的B站分区：{payload.partition!r}。"
                        "支持如 '知识 -> 人文历史'(228)、'知识 -> 校园学习'(208)、"
                        "'知识 -> 科学科普'(201) 或对应分区 tid。"
                    ),
                )
            )

        # 7. Chapters (7-act jump timestamps / Bilibili 分段章节 max 10)
        chapters = list(payload.chapters or [])
        if len(chapters) > BILIBILI_MAX_CHAPTERS:
            issues.append(
                ValidationIssue(
                    level="error",
                    field="chapters",
                    message=(
                        f"B站分段章节最多支持 {BILIBILI_MAX_CHAPTERS} 个"
                        f"（当前 {len(chapters)} 个）。"
                    ),
                )
            )
        prev_sec = -1
        for idx, ch in enumerate(chapters):
            if ch.seconds < 0:
                issues.append(
                    ValidationIssue(
                        level="error",
                        field="chapters",
                        message=f"第 {idx + 1} 个章节秒数不能为负数（{ch.seconds}）。",
                    )
                )
            if not ch.title.strip():
                issues.append(
                    ValidationIssue(
                        level="error",
                        field="chapters",
                        message=f"第 {idx + 1} 个章节标题不能为空。",
                    )
                )
            if ch.seconds < prev_sec:
                issues.append(
                    ValidationIssue(
                        level="warning",
                        field="chapters",
                        message="章节时间未按升序排列，填入简介/分段前将自动按秒数排序。",
                    )
                )
            if payload.duration_seconds is not None and ch.seconds >= payload.duration_seconds:
                issues.append(
                    ValidationIssue(
                        level="warning",
                        field="chapters",
                        message=(
                            f"章节 {ch.timestamp} ({ch.seconds}s) 超出视频时长 "
                            f"{payload.duration_seconds:.0f}s。"
                        ),
                    )
                )
            prev_sec = max(prev_sec, ch.seconds)

        is_long_form = _is_portrait_series(payload.series) or (
            payload.duration_seconds is not None and payload.duration_seconds >= 900
        )
        if is_long_form and not chapters and not description_has_timestamps(payload.description):
            issues.append(
                ValidationIssue(
                    level="warning",
                    field="chapters",
                    message=(
                        "《长片专栏》或超过 15 分钟的长片建议提供 7 幕空降时间戳"
                        "（chapters 或简介 00:00 时间轴），便于 B 站进度条自动识别分段。"
                    ),
                )
            )

        # 8. Description total length (including auto-appended chapters)
        final_desc, _ = build_description_with_chapters(payload.description, chapters)
        if len(final_desc) > BILIBILI_MAX_DESC_LEN:
            issues.append(
                ValidationIssue(
                    level="error",
                    field="description",
                    message=(
                        f"B站简介（含空降时间戳）超过 {BILIBILI_MAX_DESC_LEN} 字上限"
                        f"（当前 {len(final_desc)} 字）。"
                    ),
                )
            )

        # 9. Schedule format validation
        if payload.schedule_at and _parse_schedule_datetime(payload.schedule_at) is None:
            issues.append(
                ValidationIssue(
                    level="error",
                    field="schedule_at",
                    message=(
                        f"定时发布时间格式无法解析：{payload.schedule_at!r}，"
                        "请使用 'YYYY-MM-DD HH:MM' 格式。"
                    ),
                )
            )

        return issues

    # ------------------------------------------------------------------
    # Cookie extraction & HTTP client helpers
    # ------------------------------------------------------------------

    async def _load_cookies(self, account: str = "main") -> dict[str, str]:
        """Extract Bilibili cookies from BrowserManager, with optional env/file fallback on D drive."""
        cookies: dict[str, str] = {}
        try:
            extracted = await self.browser_manager.extract_cookies(
                account=account,
                domain=".bilibili.com",
            )
            if isinstance(extracted, dict):
                cookies.update({str(k): str(v) for k, v in extracted.items() if v})
        except Exception as exc:
            self.logger.debug("extract_cookies failed for account=%s: %s", account, exc)

        # Optional environment variable overrides (fill only missing keys)
        env_raw = os.environ.get("BILIBILI_COOKIES", "").strip()
        if env_raw:
            for k, v in _parse_cookie_string(env_raw).items():
                cookies.setdefault(k, v)
        for env_key, cookie_key in (
            ("BILIBILI_SESSDATA", "SESSDATA"),
            ("BILIBILI_BILI_JCT", "bili_jct"),
            ("BILIBILI_DEDEUSERID", "DedeUserID"),
        ):
            val = os.environ.get(env_key, "").strip()
            if val:
                cookies.setdefault(cookie_key, val)

        # Optional D-drive cookie file fallback if SESSDATA still missing
        if "SESSDATA" not in cookies:
            file_candidates: list[Path] = []
            env_file = os.environ.get("BILIBILI_COOKIE_FILE", "").strip()
            if env_file:
                file_candidates.append(Path(env_file))
            data_dir = getattr(self.config, "data_dir", None)
            if data_dir is not None:
                base_dir = Path(data_dir)
                file_candidates.append(base_dir / f"bilibili_cookies_{account}.json")
                file_candidates.append(base_dir / "bilibili_cookies.json")
            for candidate in file_candidates:
                if not candidate.is_file():
                    continue
                try:
                    loaded = self._read_cookie_file(candidate)
                    for k, v in loaded.items():
                        cookies.setdefault(k, v)
                    if "SESSDATA" in cookies:
                        break
                except Exception as exc:
                    self.logger.debug("Failed reading cookie file %s: %s", candidate, exc)

        return cookies

    @staticmethod
    def _read_cookie_file(path: Path) -> dict[str, str]:
        text = path.read_text(encoding="utf-8").strip()
        if not text:
            return {}
        if text.startswith("{") or text.startswith("["):
            parsed = json.loads(text)
            if isinstance(parsed, dict):
                return {str(k): str(v) for k, v in parsed.items() if v is not None}
            if isinstance(parsed, list):
                return {
                    str(item["name"]): str(item["value"])
                    for item in parsed
                    if isinstance(item, dict) and "name" in item and "value" in item
                }
        return _parse_cookie_string(text)

    @staticmethod
    def _build_headers(*, for_creator: bool = False) -> dict[str, str]:
        if for_creator:
            return {
                "User-Agent": DEFAULT_USER_AGENT,
                "Referer": "https://member.bilibili.com/",
                "Origin": "https://member.bilibili.com",
                "Accept": "application/json, text/plain, */*",
                "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            }
        return {
            "User-Agent": DEFAULT_USER_AGENT,
            "Referer": "https://www.bilibili.com/",
            "Origin": "https://www.bilibili.com",
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        }

    def _create_http_client(
        self,
        cookies: dict[str, str],
        *,
        for_creator: bool = False,
        timeout: float = 15.0,
    ) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            headers=self._build_headers(for_creator=for_creator),
            cookies=cookies,
            timeout=httpx.Timeout(timeout),
            follow_redirects=True,
        )

    async def _ensure_wbi_keys(self, client: httpx.AsyncClient) -> tuple[str, str] | None:
        now = time.monotonic()
        if self._wbi_keys and (now - self._wbi_fetched_at) < WBI_CACHE_TTL_SECONDS:
            return self._wbi_keys
        try:
            resp = await client.get(BILIBILI_NAV_API)
            payload = resp.json()
            data = payload.get("data") if isinstance(payload, dict) else None
            if isinstance(data, dict):
                keys = extract_wbi_keys_from_nav(data)
                if keys:
                    self._wbi_keys = keys
                    self._wbi_fetched_at = now
                    return keys
        except Exception as exc:
            self.logger.debug("Failed fetching Bilibili WBI keys: %s", exc)
        return None

    async def _resolve_aid(
        self,
        video_id: str,
        client: httpx.AsyncClient | None = None,
    ) -> tuple[int, str]:
        """Resolve a BV ID, AV ID, numeric aid, or Bilibili URL into (aid, canonical_video_id)."""
        raw = str(video_id or "").strip()
        if not raw:
            raise ValueError("video_id 不能为空。")

        if raw.isdigit():
            return int(raw), raw

        av_match = _AV_PATTERN.search(raw)
        if av_match:
            aid = int(av_match.group(1))
            return aid, f"av{aid}"

        bvid = extract_bvid(raw)
        if bvid:
            try:
                aid = bv2av(bvid)
                if aid > 0:
                    return aid, bvid
            except ValueError:
                pass
            if client is not None:
                resp = await client.get(BILIBILI_VIEW_API, params={"bvid": bvid})
                data = resp.json()
                if isinstance(data, dict) and data.get("code") == 0:
                    aid_val = (data.get("data") or {}).get("aid")
                    if aid_val:
                        return int(aid_val), bvid

        # Fallback query by bvid if caller passed a non-standard ID string (e.g. mocked BV token)
        if client is not None and raw.upper().startswith("BV"):
            resp = await client.get(BILIBILI_VIEW_API, params={"bvid": raw})
            data = resp.json()
            if isinstance(data, dict) and data.get("code") == 0:
                aid_val = (data.get("data") or {}).get("aid")
                if aid_val:
                    return int(aid_val), raw

        raise ValueError(f"无法将 video_id={video_id!r} 解析为有效的 B站 aid/bvid。")

    # ------------------------------------------------------------------
    # 1. check_login (Pure HTTP API -> Playwright DOM fallback)
    # ------------------------------------------------------------------

    async def check_login(self, account: str = "main") -> dict[str, Any]:
        """Check Bilibili authentication via /x/web-interface/nav, falling back to Playwright."""
        cookies = await self._load_cookies(account)
        if cookies.get("SESSDATA"):
            try:
                async with self._create_http_client(cookies, for_creator=False) as client:
                    resp = await client.get(BILIBILI_NAV_API)
                    if resp.status_code == 200:
                        body = resp.json()
                        code = body.get("code")
                        data = body.get("data") or {}
                        keys = extract_wbi_keys_from_nav(data) if isinstance(data, dict) else None
                        if keys:
                            self._wbi_keys = keys
                            self._wbi_fetched_at = time.monotonic()

                        if code == 0 and data.get("isLogin"):
                            uid = str(data.get("mid") or cookies.get("DedeUserID") or "")
                            uname = str(data.get("uname") or "")
                            return {
                                "platform": self.platform,
                                "account": account,
                                "logged_in": True,
                                "status": "ok",
                                "method": "http_api",
                                "uid": uid,
                                "username": uname,
                                "has_csrf": bool(cookies.get("bili_jct")),
                                "message": f"B站已登录：{uname or uid} (UID: {uid})。",
                            }
                        if code == -101 or data.get("isLogin") is False:
                            return {
                                "platform": self.platform,
                                "account": account,
                                "logged_in": False,
                                "status": "auth_required",
                                "method": "http_api",
                                "uid": "",
                                "username": "",
                                "has_csrf": bool(cookies.get("bili_jct")),
                                "message": "B站 Cookie 未登录或已过期，请在浏览器扫码登录。",
                            }
                        if code not in HTTP_FALLBACK_CODES:
                            return {
                                "platform": self.platform,
                                "account": account,
                                "logged_in": False,
                                "status": "auth_required",
                                "method": "http_api",
                                "message": f"B站登录检测返回异常 code={code}: {body.get('message', '')}",
                            }
            except Exception as exc:
                self.logger.warning("Bilibili nav HTTP check failed, falling back to DOM: %s", exc)

        # Playwright DOM fallback
        return await self._check_login_playwright(account)

    async def _check_login_playwright(self, account: str) -> dict[str, Any]:
        page = await self.browser_manager.get_or_open_page(
            account=account,
            url_substring="member.bilibili.com",
            open_url=BILIBILI_HOME_URL,
        )
        gate = await self.browser_manager.detect_captcha_or_login(
            page,
            login_selectors=BILIBILI_LOGIN_SELECTORS,
            captcha_selectors=BILIBILI_CAPTCHA_SELECTORS,
            login_url_keywords=BILIBILI_LOGIN_URL_KEYWORDS,
        )
        if gate["status"] != "ok":
            shot = await self.browser_manager.save_screenshot(
                page,
                f"bilibili_login_{gate['status']}_{account}",
            )
            return {
                "platform": self.platform,
                "account": account,
                "logged_in": False,
                "status": gate["status"],
                "method": "playwright",
                "page_url": str(getattr(page, "url", "")),
                "screenshot_path": shot,
                "message": gate["reason"],
            }

        fresh_cookies = await self._load_cookies(account)
        return {
            "platform": self.platform,
            "account": account,
            "logged_in": True,
            "status": "ok",
            "method": "playwright",
            "uid": fresh_cookies.get("DedeUserID", ""),
            "has_csrf": bool(fresh_cookies.get("bili_jct")),
            "page_url": str(getattr(page, "url", "")),
            "message": "B站创作中心已登录（Playwright 页面校验通过）。",
        }

    # ------------------------------------------------------------------
    # 2. fetch_analytics (Pure HTTP API -> Playwright DOM fallback)
    # ------------------------------------------------------------------

    async def fetch_analytics(
        self,
        account: str = "main",
        limit: int = 30,
    ) -> list[AnalyticsRecord]:
        """Fetch Bilibili creator archive stats via member API with Playwright DOM fallback."""
        limit = max(1, int(limit))
        cookies = await self._load_cookies(account)

        if cookies.get("SESSDATA"):
            try:
                records = await self._fetch_analytics_http(
                    account=account,
                    cookies=cookies,
                    limit=limit,
                )
                if records is not None:
                    return records
            except Exception as exc:
                self.logger.warning(
                    "Bilibili HTTP analytics failed (%s); falling back to Playwright DOM.",
                    exc,
                )

        return await self._fetch_analytics_playwright(account=account, limit=limit)

    async def _fetch_analytics_http(
        self,
        *,
        account: str,
        cookies: dict[str, str],
        limit: int,
    ) -> list[AnalyticsRecord] | None:
        """Return list[AnalyticsRecord] via member HTTP API, or None to trigger Playwright fallback."""
        async with self._create_http_client(cookies, for_creator=True) as client:
            channel_stat: dict[str, Any] = {}
            try:
                stat_resp = await client.get(BILIBILI_INDEX_STAT_API)
                if stat_resp.status_code == 200:
                    stat_json = stat_resp.json()
                    if isinstance(stat_json, dict) and stat_json.get("code") == 0:
                        data_obj = stat_json.get("data")
                        if isinstance(data_obj, dict):
                            channel_stat = data_obj
            except Exception as exc:
                self.logger.debug("Optional index/stat fetch skipped: %s", exc)

            records: list[AnalyticsRecord] = []
            fetched_at = datetime.now().isoformat(timespec="seconds")
            pn = 1
            while len(records) < limit:
                ps = min(30, limit - len(records))
                resp = await client.get(
                    BILIBILI_ARCHIVES_API,
                    params={
                        "status": "pubed",
                        "pn": pn,
                        "ps": ps,
                        "coop": 1,
                        "interactive": 1,
                    },
                )
                if resp.status_code in {401, 403, 412}:
                    return None
                resp.raise_for_status()
                body = resp.json()
                code = body.get("code")
                if code in HTTP_FALLBACK_CODES:
                    self.logger.info("Bilibili archives API returned code=%s; falling back to DOM.", code)
                    return None
                if code != 0:
                    raise RuntimeError(
                        f"B站稿件列表接口异常 code={code}: {body.get('message', '')}"
                    )

                data = body.get("data") or {}
                items = data.get("arc_audits") or data.get("archives") or []
                if not items:
                    break

                for entry in items:
                    record = await self._parse_archive_entry(
                        entry=entry,
                        account=account,
                        fetched_at=fetched_at,
                        channel_stat=channel_stat,
                        client=client,
                    )
                    if record is not None:
                        records.append(record)
                    if len(records) >= limit:
                        break

                page_info = data.get("page") or {}
                total_count = parse_cn_number(page_info.get("count", 0))
                if len(items) < ps or (total_count and len(records) >= total_count):
                    break
                pn += 1

            return records

    async def _parse_archive_entry(
        self,
        *,
        entry: dict[str, Any],
        account: str,
        fetched_at: str,
        channel_stat: dict[str, Any],
        client: httpx.AsyncClient | None = None,
    ) -> AnalyticsRecord | None:
        if not isinstance(entry, dict):
            return None
        archive = entry.get("Archive") or entry.get("archive") or entry
        stat = entry.get("stat") or archive.get("stat")
        if not isinstance(archive, dict):
            return None

        # Support both nested stat dict and flat archive stats before querying view API
        if not isinstance(stat, dict) or not stat:
            if any(k in archive for k in ("view", "like", "coin", "favorite", "share", "reply", "danmaku")):
                stat = archive

        aid = archive.get("aid")
        bvid = str(archive.get("bvid") or "")
        title = str(archive.get("title") or "").strip()
        if not title and not bvid and not aid:
            return None

        # Only query public view API when stat block is completely absent from archive item
        if (not isinstance(stat, dict) or not stat) and client is not None and (bvid or aid):
            try:
                view_params = {"bvid": bvid} if bvid else {"aid": aid}
                vresp = await client.get(
                    BILIBILI_VIEW_API,
                    params=view_params,
                    headers=self._build_headers(for_creator=False),
                )
                if vresp.status_code == 200:
                    vjson = vresp.json()
                    if isinstance(vjson, dict) and vjson.get("code") == 0:
                        stat = (vjson.get("data") or {}).get("stat") or {}
            except Exception:
                stat = {}

        stat_dict = stat if isinstance(stat, dict) else {}
        pub_raw = archive.get("ptime") or archive.get("pubtime") or archive.get("ctime")
        video_id = bvid or (str(aid) if aid is not None else "")
        url = (
            f"{BILIBILI_VIDEO_URL_PREFIX}{bvid}"
            if bvid
            else (f"{BILIBILI_VIDEO_URL_PREFIX}av{aid}" if aid else "")
        )

        return AnalyticsRecord(
            platform=self.platform,
            account=account,
            video_id=video_id,
            title=title or video_id,
            published_at=_format_unix_ts(pub_raw),
            plays=parse_cn_number(stat_dict.get("view", 0)),
            likes=parse_cn_number(stat_dict.get("like", 0)),
            comments=parse_cn_number(stat_dict.get("reply", 0)),
            favorites=parse_cn_number(stat_dict.get("favorite", 0)),
            shares=parse_cn_number(stat_dict.get("share", 0)),
            coins=parse_cn_number(stat_dict.get("coin", 0)),
            url=url,
            fetched_at=fetched_at,
            raw={
                "source": "http_api",
                "aid": aid,
                "bvid": bvid,
                "danmaku": parse_cn_number(stat_dict.get("danmaku", 0)),
                "duration": archive.get("duration"),
                "state": archive.get("state"),
                "channel_stat": channel_stat,
            },
        )

    async def _fetch_analytics_playwright(
        self,
        *,
        account: str,
        limit: int,
    ) -> list[AnalyticsRecord]:
        page = await self.browser_manager.get_or_open_page(
            account=account,
            url_substring="member.bilibili.com",
            open_url=BILIBILI_ARCHIVES_PAGE_URL,
        )
        gate = await self.browser_manager.detect_captcha_or_login(
            page,
            login_selectors=BILIBILI_LOGIN_SELECTORS,
            captcha_selectors=BILIBILI_CAPTCHA_SELECTORS,
            login_url_keywords=BILIBILI_LOGIN_URL_KEYWORDS,
        )
        if gate["status"] != "ok":
            shot = await self.browser_manager.save_screenshot(
                page,
                f"bilibili_analytics_{gate['status']}_{account}",
            )
            raise RuntimeError(
                f"B站数据抓取受阻（{gate['status']}）：{gate['reason']}（截图：{shot}）"
            )

        fetched_at = datetime.now().isoformat(timespec="seconds")

        # First attempt authenticated same-origin fetch() inside the logged-in browser context
        try:
            in_page_json = await page.evaluate(
                """async (ps) => {
                    try {
                        const res = await fetch(
                            `/x/web/archives?status=pubed&pn=1&ps=${ps}&coop=1&interactive=1`,
                            { credentials: 'include' }
                        );
                        return await res.json();
                    } catch (e) {
                        return null;
                    }
                }""",
                min(30, limit),
            )
            if isinstance(in_page_json, dict) and in_page_json.get("code") == 0:
                items = (in_page_json.get("data") or {}).get("arc_audits") or []
                parsed: list[AnalyticsRecord] = []
                for entry in items[:limit]:
                    rec = await self._parse_archive_entry(
                        entry=entry,
                        account=account,
                        fetched_at=fetched_at,
                        channel_stat={},
                    )
                    if rec is not None:
                        rec.raw["source"] = "playwright_fetch"
                        parsed.append(rec)
                if parsed:
                    return parsed
        except Exception as exc:
            self.logger.debug("In-page Bilibili archives fetch failed, scraping DOM: %s", exc)

        # Fallback: scrape archive cards directly from creator-center DOM
        raw_cards = await page.evaluate(
            """(maxItems) => {
                const selectors = [
                    '.article-card',
                    '.bcc-archive-card',
                    '[class*="article-item"]',
                    '[class*="archive-item"]',
                    '.video-list-item'
                ];
                let nodes = [];
                for (const sel of selectors) {
                    const found = Array.from(document.querySelectorAll(sel));
                    if (found.length > 0) {
                        nodes = found;
                        break;
                    }
                }
                return nodes.slice(0, maxItems).map(el => {
                    const linkEl = el.querySelector('a[href*="/video/BV"], a[href*="BV1"]');
                    const titleEl = el.querySelector('.name, .title, a[title], [class*="title"]');
                    const timeEl = el.querySelector('.pubdate, .time, [class*="time"], [class*="date"]');
                    const statEls = Array.from(el.querySelectorAll('[class*="stat"] span, .meta-status span, [title]'));
                    const stats = statEls.map(s => ({
                        title: s.getAttribute('title') || s.className || '',
                        text: (s.textContent || '').trim()
                    }));
                    return {
                        title: (titleEl?.getAttribute('title') || titleEl?.textContent || '').trim(),
                        href: linkEl?.getAttribute('href') || '',
                        published_at: (timeEl?.textContent || '').trim(),
                        stats,
                        text: (el.innerText || '').trim()
                    };
                });
            }""",
            limit,
        )

        records: list[AnalyticsRecord] = []
        if not isinstance(raw_cards, list):
            return records

        for card in raw_cards[:limit]:
            if not isinstance(card, dict):
                continue
            title = str(card.get("title") or "").strip()
            href = str(card.get("href") or "")
            bvid = extract_bvid(href) or extract_bvid(str(card.get("text") or "")) or ""
            if not title and not bvid:
                continue

            metrics: dict[str, int] = {
                "plays": 0,
                "danmaku": 0,
                "comments": 0,
                "coins": 0,
                "favorites": 0,
                "likes": 0,
                "shares": 0,
            }
            for item in card.get("stats") or []:
                if not isinstance(item, dict):
                    continue
                label = str(item.get("title") or "")
                val = parse_cn_number(item.get("text"))
                if any(k in label for k in ("播放", "view", "play")):
                    metrics["plays"] = val
                elif any(k in label for k in ("弹幕", "danmaku", "dm")):
                    metrics["danmaku"] = val
                elif any(k in label for k in ("评论", "reply", "comment")):
                    metrics["comments"] = val
                elif any(k in label for k in ("硬币", "投币", "coin")):
                    metrics["coins"] = val
                elif any(k in label for k in ("收藏", "fav", "collect")):
                    metrics["favorites"] = val
                elif any(k in label for k in ("点赞", "like")):
                    metrics["likes"] = val
                elif any(k in label for k in ("分享", "share")):
                    metrics["shares"] = val

            records.append(
                AnalyticsRecord(
                    platform=self.platform,
                    account=account,
                    video_id=bvid,
                    title=title or bvid,
                    published_at=str(card.get("published_at") or ""),
                    plays=metrics["plays"],
                    likes=metrics["likes"],
                    comments=metrics["comments"],
                    favorites=metrics["favorites"],
                    shares=metrics["shares"],
                    coins=metrics["coins"],
                    url=f"{BILIBILI_VIDEO_URL_PREFIX}{bvid}" if bvid else "",
                    fetched_at=fetched_at,
                    raw={"source": "playwright_dom", "danmaku": metrics["danmaku"]},
                )
            )

        return records

    # ------------------------------------------------------------------
    # 3. Comments: list_comments, post_comment, reply_comment
    # ------------------------------------------------------------------

    async def list_comments(
        self,
        video_id: str,
        account: str = "main",
        limit: int = 20,
    ) -> list[CommentItem]:
        """List Bilibili video comments via /x/v2/reply (with WBI & Playwright DOM fallbacks)."""
        limit = max(1, int(limit))
        cookies = await self._load_cookies(account)
        try:
            items = await self._list_comments_http(
                video_id=video_id,
                cookies=cookies,
                limit=limit,
            )
            if items is not None:
                return items
        except Exception as exc:
            self.logger.warning(
                "Bilibili HTTP list_comments failed (%s); falling back to Playwright DOM.",
                exc,
            )

        return await self._list_comments_playwright(
            video_id=video_id,
            account=account,
            limit=limit,
        )

    async def _list_comments_http(
        self,
        *,
        video_id: str,
        cookies: dict[str, str],
        limit: int,
    ) -> list[CommentItem] | None:
        async with self._create_http_client(cookies, for_creator=False) as client:
            oid, canonical_id = await self._resolve_aid(video_id, client=client)

            # First try standard /x/v2/reply (paginated if limit > 20)
            collected: list[CommentItem] = []
            seen_ids: set[str] = set()
            pn = 1
            while len(collected) < limit:
                ps = min(20, limit - len(collected))
                resp = await client.get(
                    BILIBILI_REPLY_LIST_API,
                    params={"type": 1, "oid": oid, "pn": pn, "ps": ps, "sort": 2},
                )
                body: dict[str, Any] = resp.json() if resp.status_code == 200 else {"code": -403}
                code = body.get("code")

                # If blocked by WBI/risk control on page 1, retry once with WBI-signed /x/v2/reply/wbi/main
                if pn == 1 and (resp.status_code in {403, 412} or code in {-403, -352, -412}):
                    keys = await self._ensure_wbi_keys(client)
                    if keys:
                        wbi_params = sign_wbi_params(
                            {"type": 1, "oid": oid, "mode": 3, "next": 0, "plat": 1},
                            keys[0],
                            keys[1],
                        )
                        wbi_resp = await client.get(BILIBILI_REPLY_WBI_MAIN_API, params=wbi_params)
                        if wbi_resp.status_code == 200:
                            body = wbi_resp.json()
                            code = body.get("code")

                if code in HTTP_FALLBACK_CODES:
                    return collected if collected else None
                if code != 0:
                    raise RuntimeError(f"B站评论获取失败 code={code}: {body.get('message', '')}")

                data = body.get("data") or {}
                page_items = self._extract_comment_items(
                    data,
                    canonical_id,
                    limit - len(collected),
                    seen_ids=seen_ids,
                )
                collected.extend(page_items)
                raw_replies = data.get("replies") or []
                if len(raw_replies) < ps or len(collected) >= limit:
                    break
                pn += 1

            return collected

    def _extract_comment_items(
        self,
        data: dict[str, Any],
        video_id: str,
        limit: int,
        seen_ids: set[str] | None = None,
    ) -> list[CommentItem]:
        comments: list[CommentItem] = []
        seen: set[str] = seen_ids if seen_ids is not None else set()

        def _append_reply(raw: Any, *, is_pinned: bool) -> None:
            if not isinstance(raw, dict) or len(comments) >= limit:
                return
            rpid = str(raw.get("rpid_str") or raw.get("rpid") or "")
            if rpid and rpid in seen:
                return
            member = raw.get("member") or {}
            content_obj = raw.get("content") or {}
            message = str(content_obj.get("message") or "").strip()
            if not message:
                return
            if rpid:
                seen.add(rpid)
            comments.append(
                CommentItem(
                    platform=self.platform,
                    video_id=video_id,
                    comment_id=rpid,
                    author=str(member.get("uname") or ""),
                    content=message,
                    likes=parse_cn_number(raw.get("like", 0)),
                    created_at=_format_unix_ts(raw.get("ctime")),
                    is_pinned=is_pinned,
                    reply_count=parse_cn_number(raw.get("rcount", 0)),
                )
            )

        # Pinned comments can appear under upper.top, top.upper, or top_replies
        upper = data.get("upper") or {}
        if isinstance(upper, dict) and upper.get("top"):
            _append_reply(upper["top"], is_pinned=True)
        top_obj = data.get("top") or {}
        if isinstance(top_obj, dict) and top_obj.get("upper"):
            _append_reply(top_obj["upper"], is_pinned=True)
        for top_item in data.get("top_replies") or []:
            _append_reply(top_item, is_pinned=True)

        for item in data.get("replies") or []:
            _append_reply(item, is_pinned=False)
            if len(comments) >= limit:
                break

        return comments

    async def _list_comments_playwright(
        self,
        *,
        video_id: str,
        account: str,
        limit: int,
    ) -> list[CommentItem]:
        target_url = (
            video_id
            if video_id.startswith("http")
            else f"{BILIBILI_VIDEO_URL_PREFIX}{video_id}"
        )
        page = await self.browser_manager.get_or_open_page(
            account=account,
            url_substring=video_id,
            open_url=target_url,
        )
        try:
            await page.mouse.wheel(0, 1200)
            await asyncio.sleep(1.0)
        except Exception:
            pass

        raw_comments = await page.evaluate(
            """(maxItems) => {
                const results = [];
                // Classic DOM comments
                document.querySelectorAll('.reply-item').forEach(el => {
                    if (results.length >= maxItems) return;
                    const author = (el.querySelector('.user-name')?.textContent || '').trim();
                    const content = (el.querySelector('.reply-content')?.textContent || '').trim();
                    const likes = (el.querySelector('.reply-like span')?.textContent || '0').trim();
                    const isPinned = Boolean(el.querySelector('.top-icon, .stick-top'));
                    const rpid = el.getAttribute('data-id') || '';
                    if (content) {
                        results.push({ comment_id: rpid, author, content, likes, is_pinned: isPinned });
                    }
                });
                // Shadow DOM bili-comments (Bilibili 2024+ web)
                if (results.length === 0) {
                    const host = document.querySelector('bili-comments');
                    const root = host && host.shadowRoot;
                    if (root) {
                        const threads = root.querySelectorAll('bili-comment-thread-renderer');
                        threads.forEach(thread => {
                            if (results.length >= maxItems) return;
                            const renderer = thread.shadowRoot?.querySelector('bili-comment-renderer');
                            const rRoot = renderer?.shadowRoot;
                            if (!rRoot) return;
                            const author = (rRoot.querySelector('bili-comment-user-info')?.shadowRoot?.querySelector('#user-name')?.textContent || '').trim();
                            const content = (rRoot.querySelector('bili-rich-text')?.shadowRoot?.querySelector('#contents')?.textContent || '').trim();
                            const isPinned = Boolean(rRoot.querySelector('[class*="top"], #top'));
                            if (content) {
                                results.push({ comment_id: '', author, content, likes: '0', is_pinned: isPinned });
                            }
                        });
                    }
                }
                return results;
            }""",
            limit,
        )

        items: list[CommentItem] = []
        if isinstance(raw_comments, list):
            for entry in raw_comments[:limit]:
                if not isinstance(entry, dict) or not entry.get("content"):
                    continue
                items.append(
                    CommentItem(
                        platform=self.platform,
                        video_id=video_id,
                        comment_id=str(entry.get("comment_id") or ""),
                        author=str(entry.get("author") or ""),
                        content=str(entry.get("content") or ""),
                        likes=parse_cn_number(entry.get("likes", 0)),
                        is_pinned=bool(entry.get("is_pinned", False)),
                    )
                )
        return items

    async def post_comment(
        self,
        video_id: str,
        text: str,
        pin: bool = False,
        account: str = "main",
    ) -> dict[str, Any]:
        """Post a comment via /x/v2/reply/add and optionally pin via /x/v2/reply/top (action=1)."""
        cleaned_text = (text or "").strip()
        if not cleaned_text:
            return {
                "ok": False,
                "platform": self.platform,
                "account": account,
                "video_id": video_id,
                "message": "评论内容不能为空。",
            }
        if len(cleaned_text) > BILIBILI_MAX_COMMENT_LEN:
            return {
                "ok": False,
                "platform": self.platform,
                "account": account,
                "video_id": video_id,
                "message": f"B站评论长度不能超过 {BILIBILI_MAX_COMMENT_LEN} 字。",
            }

        cookies = await self._load_cookies(account)
        csrf = cookies.get("bili_jct", "")

        if cookies.get("SESSDATA") and csrf:
            try:
                async with self._create_http_client(cookies, for_creator=False) as client:
                    oid, canonical_id = await self._resolve_aid(video_id, client=client)
                    add_resp = await client.post(
                        BILIBILI_REPLY_ADD_API,
                        data={
                            "type": 1,
                            "oid": oid,
                            "message": cleaned_text,
                            "plat": 1,
                            "csrf": csrf,
                        },
                    )
                    add_body = add_resp.json() if add_resp.status_code == 200 else {"code": -403}
                    add_code = add_body.get("code")
                    if add_code == 0:
                        data = add_body.get("data") or {}
                        rpid = (
                            data.get("rpid")
                            or data.get("rpid_str")
                            or (data.get("reply") or {}).get("rpid")
                        )
                        pinned = False
                        pin_message = ""
                        if pin and rpid:
                            top_resp = await client.post(
                                BILIBILI_REPLY_TOP_API,
                                data={
                                    "type": 1,
                                    "oid": oid,
                                    "rpid": rpid,
                                    "action": 1,
                                    "csrf": csrf,
                                },
                            )
                            top_body = top_resp.json() if top_resp.status_code == 200 else {}
                            if top_body.get("code") == 0:
                                pinned = True
                                pin_message = "并已成功置顶"
                            else:
                                pin_message = (
                                    f"（置顶失败 code={top_body.get('code')}: "
                                    f"{top_body.get('message', '')}）"
                                )
                        return {
                            "ok": True,
                            "platform": self.platform,
                            "account": account,
                            "video_id": canonical_id,
                            "oid": oid,
                            "comment_id": str(rpid or ""),
                            "pinned": pinned,
                            "method": "http_api",
                            "message": f"B站评论发布成功{pin_message}。",
                        }
                    if add_code not in HTTP_FALLBACK_CODES:
                        return {
                            "ok": False,
                            "platform": self.platform,
                            "account": account,
                            "video_id": canonical_id,
                            "oid": oid,
                            "pinned": False,
                            "method": "http_api",
                            "code": add_code,
                            "message": f"B站评论发布失败 code={add_code}: {add_body.get('message', '')}",
                        }
            except Exception as exc:
                self.logger.warning(
                    "Bilibili HTTP post_comment failed (%s); falling back to Playwright DOM.",
                    exc,
                )

        return await self._post_comment_playwright(
            video_id=video_id,
            text=cleaned_text,
            pin=pin,
            account=account,
        )

    async def _post_comment_playwright(
        self,
        *,
        video_id: str,
        text: str,
        pin: bool,
        account: str,
    ) -> dict[str, Any]:
        target_url = (
            video_id
            if video_id.startswith("http")
            else f"{BILIBILI_VIDEO_URL_PREFIX}{video_id}"
        )
        page = await self.browser_manager.get_or_open_page(
            account=account,
            url_substring=video_id,
            open_url=target_url,
        )
        gate = await self.browser_manager.detect_captcha_or_login(
            page,
            login_selectors=BILIBILI_LOGIN_SELECTORS,
            captcha_selectors=BILIBILI_CAPTCHA_SELECTORS,
            login_url_keywords=BILIBILI_LOGIN_URL_KEYWORDS,
        )
        if gate["status"] != "ok":
            shot = await self.browser_manager.save_screenshot(
                page,
                f"bilibili_comment_{gate['status']}_{account}",
            )
            return {
                "ok": False,
                "status": gate["status"],
                "platform": self.platform,
                "account": account,
                "video_id": video_id,
                "pinned": False,
                "method": "playwright",
                "screenshot_path": shot,
                "message": gate["reason"],
            }

        filled = await safe_fill_text(
            page,
            (
                "textarea.reply-box-textarea",
                "textarea[placeholder*='评论']",
                "textarea[placeholder*='发一条友善的评论']",
                "#editor[contenteditable='true']",
            ),
            text,
        )
        if not filled:
            shot = await self.browser_manager.save_screenshot(page, f"bilibili_comment_miss_{account}")
            return {
                "ok": False,
                "platform": self.platform,
                "account": account,
                "video_id": video_id,
                "pinned": False,
                "method": "playwright",
                "screenshot_path": shot,
                "message": "未能在视频页面定位到评论输入框，请确认已登录并人工操作。",
            }

        clicked = await safe_click(
            page,
            ("button:has-text('发布')", ".reply-box-send", "text=发布"),
        )
        pinned = False
        if clicked and pin:
            await asyncio.sleep(1.5)
            # Best-effort click 置顶 in the newest comment's overflow menu
            if await safe_click(page, (".reply-operation-list text=置顶", "text=置顶"), timeout_ms=2500):
                pinned = True

        return {
            "ok": bool(clicked),
            "platform": self.platform,
            "account": account,
            "video_id": video_id,
            "comment_id": "",
            "pinned": pinned,
            "method": "playwright",
            "message": (
                "已通过页面发表评论" + ("并置顶。" if pinned else "（如需置顶请在页面确认）。")
                if clicked
                else "已填入评论文本，但未找到发布按钮。"
            ),
        }

    async def reply_comment(
        self,
        video_id: str,
        comment_id: str,
        text: str,
        account: str = "main",
    ) -> dict[str, Any]:
        """Reply to a specific Bilibili comment via /x/v2/reply/add with root/parent rpid."""
        cleaned_text = (text or "").strip()
        cleaned_rpid = str(comment_id or "").strip()
        if not cleaned_rpid:
            return {
                "ok": False,
                "platform": self.platform,
                "account": account,
                "video_id": video_id,
                "message": "comment_id (rpid) 不能为空。",
            }
        if not cleaned_text:
            return {
                "ok": False,
                "platform": self.platform,
                "account": account,
                "video_id": video_id,
                "parent_comment_id": cleaned_rpid,
                "message": "回复内容不能为空。",
            }
        if len(cleaned_text) > BILIBILI_MAX_COMMENT_LEN:
            return {
                "ok": False,
                "platform": self.platform,
                "account": account,
                "video_id": video_id,
                "parent_comment_id": cleaned_rpid,
                "message": f"B站回复长度不能超过 {BILIBILI_MAX_COMMENT_LEN} 字。",
            }

        cookies = await self._load_cookies(account)
        csrf = cookies.get("bili_jct", "")

        if cookies.get("SESSDATA") and csrf:
            try:
                async with self._create_http_client(cookies, for_creator=False) as client:
                    oid, canonical_id = await self._resolve_aid(video_id, client=client)
                    root_val: int | str = int(cleaned_rpid) if cleaned_rpid.isdigit() else cleaned_rpid
                    resp = await client.post(
                        BILIBILI_REPLY_ADD_API,
                        data={
                            "type": 1,
                            "oid": oid,
                            "root": root_val,
                            "parent": root_val,
                            "message": cleaned_text,
                            "plat": 1,
                            "csrf": csrf,
                        },
                    )
                    body = resp.json() if resp.status_code == 200 else {"code": -403}
                    code = body.get("code")
                    if code == 0:
                        data = body.get("data") or {}
                        new_rpid = (
                            data.get("rpid")
                            or data.get("rpid_str")
                            or (data.get("reply") or {}).get("rpid")
                        )
                        return {
                            "ok": True,
                            "platform": self.platform,
                            "account": account,
                            "video_id": canonical_id,
                            "oid": oid,
                            "parent_comment_id": cleaned_rpid,
                            "comment_id": str(new_rpid or ""),
                            "method": "http_api",
                            "message": "B站评论回复成功。",
                        }
                    if code not in HTTP_FALLBACK_CODES:
                        return {
                            "ok": False,
                            "platform": self.platform,
                            "account": account,
                            "video_id": canonical_id,
                            "oid": oid,
                            "parent_comment_id": cleaned_rpid,
                            "method": "http_api",
                            "code": code,
                            "message": f"B站评论回复失败 code={code}: {body.get('message', '')}",
                        }
            except Exception as exc:
                self.logger.warning(
                    "Bilibili HTTP reply_comment failed (%s); falling back to Playwright.",
                    exc,
                )

        # Playwright fallback: verify auth/captcha cleanly without bypassing
        target_url = (
            video_id
            if video_id.startswith("http")
            else f"{BILIBILI_VIDEO_URL_PREFIX}{video_id}"
        )
        page = await self.browser_manager.get_or_open_page(
            account=account,
            url_substring=video_id,
            open_url=target_url,
        )
        gate = await self.browser_manager.detect_captcha_or_login(
            page,
            login_selectors=BILIBILI_LOGIN_SELECTORS,
            captcha_selectors=BILIBILI_CAPTCHA_SELECTORS,
            login_url_keywords=BILIBILI_LOGIN_URL_KEYWORDS,
        )
        if gate["status"] != "ok":
            shot = await self.browser_manager.save_screenshot(
                page,
                f"bilibili_reply_{gate['status']}_{account}",
            )
            return {
                "ok": False,
                "status": gate["status"],
                "platform": self.platform,
                "account": account,
                "video_id": video_id,
                "parent_comment_id": cleaned_rpid,
                "method": "playwright",
                "screenshot_path": shot,
                "message": gate["reason"],
            }

        shot = await self.browser_manager.save_screenshot(page, f"bilibili_reply_manual_{account}")
        return {
            "ok": False,
            "platform": self.platform,
            "account": account,
            "video_id": video_id,
            "parent_comment_id": cleaned_rpid,
            "method": "playwright",
            "screenshot_path": shot,
            "message": "B站 HTTP 回复接口触发风控或缺少 Cookie/CSRF，已打开目标视频页供人工回复。",
        }

    # ------------------------------------------------------------------
    # 4. Upload & Fill Engine: publish()
    # ------------------------------------------------------------------

    async def publish(
        self,
        payload: PublishPayload,
        dry_run: bool = False,
    ) -> PublishResult:
        """Upload video & fill all Bilibili creator fields with strict review-first safety."""
        # Step 0: Enforce publish safety gate BEFORE everything else
        guard = self.check_publish_guard(payload)
        if guard is not None:
            return guard.model_copy(update={"dry_run": dry_run})

        # Step 1: Validate payload against all Bilibili rules
        issues = self.validate_payload(payload, dry_run=dry_run)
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

        # Normalize metadata
        resolved_partition = resolve_bilibili_partition(payload.partition, payload.series) or DEFAULT_PARTITION
        clean_title = payload.title.strip()
        clean_tags = _clean_tags(payload.tags)[:BILIBILI_MAX_TAGS]
        norm_chapters = normalize_chapters(payload.chapters)[:BILIBILI_MAX_CHAPTERS]
        final_description, chapters_appended = build_description_with_chapters(
            payload.description,
            norm_chapters,
        )
        copyright_label = "自制" if payload.is_original else "转载"

        planned_fields: dict[str, Any] = {
            "upload_url": BILIBILI_UPLOAD_URL,
            "video_path": payload.video_path,
            "cover_path": payload.cover_path,
            "upload_cover": payload.upload_cover,
            "should_wait_upload_complete": payload.should_wait_upload_complete,
            "title": clean_title,
            "copyright": copyright_label,
            "is_original": payload.is_original,
            "partition": f"{resolved_partition.parent} -> {resolved_partition.name}",
            "partition_tid": resolved_partition.tid,
            "tags": clean_tags,
            "description": final_description,
            "chapters": [c.model_dump() for c in norm_chapters],
            "chapters_appended_to_description": chapters_appended,
            "collection": payload.collection,
            "schedule_at": payload.schedule_at,
            "pinned_comment_planned": payload.pinned_comment,
            "mode": payload.mode,
        }
        if payload.cover_path and not payload.upload_cover:
            planned_fields["cover_uploaded"] = False
            planned_fields["cover_skipped_manual"] = payload.cover_path

        # Step 2: Dry-run short circuit (zero browser interaction, never touches clipboard)
        if dry_run:
            planned_actions = [
                f"打开投稿页 {BILIBILI_UPLOAD_URL}",
                f"上传视频：{payload.video_path}",
            ]
            if payload.cover_path:
                if payload.upload_cover:
                    planned_actions.append(f"上传16:9封面：{payload.cover_path}")
                else:
                    planned_actions.append(
                        f"跳过自动上传封面（upload_cover=False，留待人工裁切封面：{payload.cover_path}）"
                    )
            planned_actions.extend(
                [
                    f"勾选类型：{copyright_label}",
                    f"选择分区：{resolved_partition.parent} -> {resolved_partition.name} (tid={resolved_partition.tid})",
                    f"填写标题（{len(clean_title)}字）：{clean_title}",
                    f"填入标签（{len(clean_tags)}个）：{', '.join(clean_tags)}",
                    f"填写简介（{len(final_description)}字，含空降时间戳={bool(norm_chapters or description_has_timestamps(final_description))}）",
                ]
            )
            if payload.collection:
                planned_actions.append(f"选择合集：{payload.collection}")
            if payload.schedule_at:
                planned_actions.append(f"设置定时发布：{payload.schedule_at}")

            if payload.mode == "draft":
                planned_actions.append("点击【存草稿】保存草稿")
                dry_status = "draft_saved"
                dry_msg = "[dry_run] 校验通过，计划上传填表后保存为 B 站草稿。"
            elif payload.mode == "publish" and payload.confirm_publish:
                planned_actions.append("点击【立即投稿】（confirm_publish=True 已确认）")
                dry_status = "published"
                dry_msg = "[dry_run] 校验通过，计划上传填表并执行立即投稿。"
            else:
                planned_actions.append("停留在点击【立即投稿】前并截取全页预览图（mode=review）")
                dry_status = "ready_for_review"
                dry_msg = "[dry_run] 校验通过，计划上传填表并停在【立即投稿】前供人工审核。"

            planned_fields["planned_actions"] = planned_actions
            return PublishResult(
                platform=self.platform,
                account=payload.account,
                status=dry_status,
                message=dry_msg,
                page_url=BILIBILI_UPLOAD_URL,
                filled_fields=planned_fields,
                validation_issues=issues,
                dry_run=True,
            )

        # Step 3: Live browser upload & metadata fill
        page = await self.browser_manager.get_or_open_page(
            account=payload.account,
            url_substring="member.bilibili.com/platform/upload",
            open_url=BILIBILI_UPLOAD_URL,
        )

        gate = await self.browser_manager.detect_captcha_or_login(
            page,
            login_selectors=BILIBILI_LOGIN_SELECTORS,
            captcha_selectors=BILIBILI_CAPTCHA_SELECTORS,
            login_url_keywords=BILIBILI_LOGIN_URL_KEYWORDS,
        )
        if gate["status"] != "ok":
            shot = await self.browser_manager.save_screenshot(
                page,
                f"bilibili_publish_{gate['status']}_{payload.account}",
                full_page=True,
            )
            return PublishResult(
                platform=self.platform,
                account=payload.account,
                status=gate["status"],
                message=gate["reason"],
                page_url=str(getattr(page, "url", BILIBILI_UPLOAD_URL)),
                screenshot_path=shot,
                validation_issues=issues,
                dry_run=False,
            )

        target = await self._resolve_upload_target(page)
        filled_fields: dict[str, Any] = {
            "upload_url": BILIBILI_UPLOAD_URL,
            "partition_tid": resolved_partition.tid,
            "partition_target": f"{resolved_partition.parent} -> {resolved_partition.name}",
            "chapters_appended_to_description": chapters_appended,
        }

        # 3.1 Upload video file via CDP-safe uploader (supports >50MB files over CDP)
        video_sel = await self._upload_file_cdp_safe(
            page,
            target,
            VIDEO_UPLOAD_SELECTORS,
            str(payload.video_path),
            timeout_ms=min(15_000, int(getattr(self.config, "default_timeout_ms", 30_000))),
        )
        if not video_sel:
            shot = await self.browser_manager.save_screenshot(
                page,
                f"bilibili_upload_input_missing_{payload.account}",
                full_page=True,
            )
            return PublishResult(
                platform=self.platform,
                account=payload.account,
                status="error",
                message="未在 B站投稿页找到视频上传控件 <input type='file'>。",
                page_url=str(getattr(page, "url", BILIBILI_UPLOAD_URL)),
                screenshot_path=shot,
                filled_fields=filled_fields,
                validation_issues=issues,
                dry_run=False,
            )
        filled_fields["video_path"] = payload.video_path
        filled_fields["video_upload_selector"] = video_sel

        # Wait ONLY for metadata form render (max 15s); fill fields immediately while video uploads in background
        form_ready = await self._wait_for_form_ready(target, timeout_ms=15_000)
        filled_fields["form_ready"] = form_ready
        filled_fields["should_wait_upload_complete"] = payload.should_wait_upload_complete

        # 3.2 Cover upload: skipped by default when upload_cover=False so user crops manually without modal timeouts
        if payload.cover_path:
            filled_fields["cover_path"] = payload.cover_path
            if payload.upload_cover:
                cover_ok = await self._upload_cover(page, target, payload.cover_path)
                filled_fields["cover_uploaded"] = cover_ok
            else:
                filled_fields["cover_uploaded"] = False
                filled_fields["cover_skipped_manual"] = payload.cover_path
                filled_fields["cover_path_copied"] = copy_to_clipboard(payload.cover_path)

        # 3.3 Fill Title (<= 80 chars)
        title_sel = await safe_fill_text(target, TITLE_SELECTORS, clean_title, clear=True, timeout_ms=4000)
        filled_fields["title"] = clean_title
        filled_fields["title_filled"] = bool(title_sel)

        # 3.4 Select Copyright (自制 / 转载)
        copyright_sel = await safe_click(
            target,
            COPYRIGHT_ORIGINAL_SELECTORS if payload.is_original else COPYRIGHT_REPOST_SELECTORS,
            timeout_ms=3000,
        )
        filled_fields["copyright"] = copyright_label
        filled_fields["copyright_selected"] = bool(copyright_sel)

        # 3.5 Select Partition (知识 -> 人文历史 / 校园学习 / 科学科普 ...)
        partition_ok = await self._select_partition(target, resolved_partition)
        filled_fields["partition"] = f"{resolved_partition.parent} -> {resolved_partition.name}"
        filled_fields["partition_selected"] = partition_ok

        # 3.6 Fill Tags (<= 10, Enter per tag)
        added_tags = await self._fill_tags(target, clean_tags)
        filled_fields["tags"] = added_tags

        # 3.7 Fill Description (auto-appends 7-act jump timestamps if needed)
        desc_sel = await safe_fill_text(target, DESC_SELECTORS, final_description, clear=True, timeout_ms=4000)
        filled_fields["description"] = final_description
        filled_fields["description_filled"] = bool(desc_sel)

        # 3.8 Optional Bilibili Segmented Chapters UI (分段章节, max 10)
        if norm_chapters:
            seg_count = await self._fill_segmented_chapters(target, norm_chapters)
            filled_fields["chapters"] = [c.model_dump() for c in norm_chapters]
            filled_fields["segmented_chapters_filled"] = seg_count

        # 3.9 Optional Collection (合集)
        if payload.collection:
            coll_ok = await self._select_collection(target, payload.collection)
            filled_fields["collection"] = payload.collection
            filled_fields["collection_selected"] = coll_ok

        # 3.10 Optional Schedule (定时发布)
        if payload.schedule_at:
            sched_ok = await self._set_schedule(target, payload.schedule_at)
            filled_fields["schedule_at"] = payload.schedule_at
            filled_fields["schedule_set"] = sched_ok

        if payload.pinned_comment:
            filled_fields["pinned_comment_pending"] = payload.pinned_comment

        # 3.11 Non-blocking in review mode; wait for 100% upload completion only when required
        if payload.should_wait_upload_complete:
            upload_done = await self._wait_for_upload_complete(target)
            filled_fields["upload_completed"] = upload_done
            filled_fields["waited_for_upload_complete"] = True
            filled_fields["upload_in_background"] = not upload_done
        else:
            upload_done = await self._is_upload_already_complete(target)
            filled_fields["upload_completed"] = upload_done
            filled_fields["waited_for_upload_complete"] = False
            filled_fields["upload_in_background"] = not upload_done

        # Re-check CAPTCHA/login gate before final action
        gate_after = await self.browser_manager.detect_captcha_or_login(
            page,
            login_selectors=BILIBILI_LOGIN_SELECTORS,
            captcha_selectors=BILIBILI_CAPTCHA_SELECTORS,
            login_url_keywords=BILIBILI_LOGIN_URL_KEYWORDS,
        )
        if gate_after["status"] != "ok":
            shot = await self.browser_manager.save_screenshot(
                page,
                f"bilibili_gate_{gate_after['status']}_{payload.account}",
                full_page=True,
            )
            return PublishResult(
                platform=self.platform,
                account=payload.account,
                status=gate_after["status"],
                message=gate_after["reason"],
                page_url=str(getattr(page, "url", BILIBILI_UPLOAD_URL)),
                screenshot_path=shot,
                filled_fields=filled_fields,
                validation_issues=issues,
                dry_run=False,
            )

        # Step 4: Mode-specific completion (STRICT SAFETY DEFAULT = review)
        if payload.mode == "review":
            shot = await self.browser_manager.save_screenshot(
                page,
                f"bilibili_review_{payload.account}",
                full_page=True,
            )
            return PublishResult(
                platform=self.platform,
                account=payload.account,
                status="ready_for_review",
                message=(
                    "B站视频已上传并填好全部字段（分区/标题/标签/简介/时间戳），"
                    "已安全停留在【立即投稿】前，请核对截图后人工点击发布。"
                ),
                page_url=str(getattr(page, "url", BILIBILI_UPLOAD_URL)),
                screenshot_path=shot,
                filled_fields=filled_fields,
                validation_issues=issues,
                dry_run=False,
            )

        if payload.mode == "draft":
            draft_sel = await safe_click(target, DRAFT_BUTTON_SELECTORS, timeout_ms=4000)
            if draft_sel:
                await asyncio.sleep(1.0)
            shot = await self.browser_manager.save_screenshot(
                page,
                f"bilibili_draft_{payload.account}",
                full_page=True,
            )
            if draft_sel:
                filled_fields["draft_clicked"] = True
                return PublishResult(
                    platform=self.platform,
                    account=payload.account,
                    status="draft_saved",
                    message="B站稿件已填好并点击【存草稿】保存。",
                    page_url=str(getattr(page, "url", BILIBILI_UPLOAD_URL)),
                    screenshot_path=shot,
                    filled_fields=filled_fields,
                    validation_issues=issues,
                    dry_run=False,
                )
            filled_fields["draft_clicked"] = False
            return PublishResult(
                platform=self.platform,
                account=payload.account,
                status="ready_for_review",
                message="B站稿件已填好，但页面未显示【存草稿】按钮，已停留在投稿前供人工保存。",
                page_url=str(getattr(page, "url", BILIBILI_UPLOAD_URL)),
                screenshot_path=shot,
                filled_fields=filled_fields,
                validation_issues=issues,
                dry_run=False,
            )

        # mode == "publish" AND confirm_publish is True (double-checked!)
        if payload.mode == "publish" and payload.confirm_publish:
            if not upload_done and payload.should_wait_upload_complete:
                upload_done = await self._wait_for_upload_complete(target)
                filled_fields["upload_completed"] = upload_done
                filled_fields["waited_for_upload_complete"] = True
                filled_fields["upload_in_background"] = not upload_done
            submit_sel = await safe_click(target, SUBMIT_BUTTON_SELECTORS, timeout_ms=5000)
            if not submit_sel:
                shot = await self.browser_manager.save_screenshot(
                    page,
                    f"bilibili_submit_missing_{payload.account}",
                    full_page=True,
                )
                return PublishResult(
                    platform=self.platform,
                    account=payload.account,
                    status="error",
                    message="未找到【立即投稿】按钮，未能完成提交。",
                    page_url=str(getattr(page, "url", BILIBILI_UPLOAD_URL)),
                    screenshot_path=shot,
                    filled_fields=filled_fields,
                    validation_issues=issues,
                    dry_run=False,
                )

            await asyncio.sleep(1.5)
            post_gate = await self.browser_manager.detect_captcha_or_login(
                page,
                login_selectors=BILIBILI_LOGIN_SELECTORS,
                captcha_selectors=BILIBILI_CAPTCHA_SELECTORS,
                login_url_keywords=BILIBILI_LOGIN_URL_KEYWORDS,
            )
            shot = await self.browser_manager.save_screenshot(
                page,
                f"bilibili_published_{payload.account}",
                full_page=True,
            )
            if post_gate["status"] != "ok":
                return PublishResult(
                    platform=self.platform,
                    account=payload.account,
                    status=post_gate["status"],
                    message=f"点击投稿后触发安全验证：{post_gate['reason']}",
                    page_url=str(getattr(page, "url", BILIBILI_UPLOAD_URL)),
                    screenshot_path=shot,
                    filled_fields=filled_fields,
                    validation_issues=issues,
                    dry_run=False,
                )

            current_url = str(getattr(page, "url", BILIBILI_UPLOAD_URL))
            bvid = extract_bvid(current_url)
            return PublishResult(
                platform=self.platform,
                account=payload.account,
                status="published",
                message="B站稿件已点击【立即投稿】提交审核。",
                page_url=current_url,
                screenshot_path=shot,
                video_id=bvid,
                filled_fields=filled_fields,
                validation_issues=issues,
                dry_run=False,
            )

        # Defensive fallback (unreachable if check_publish_guard ran)
        return PublishResult(
            platform=self.platform,
            account=payload.account,
            status="error",
            message="未授权的发布模式组合，已拦截。",
            validation_issues=issues,
            dry_run=False,
        )

    # ------------------------------------------------------------------
    # Internal Playwright form-filling helpers
    # ------------------------------------------------------------------

    async def _resolve_upload_target(self, page: Any) -> Any:
        """Return the upload iframe if /platform/upload/video/frame wraps a sub-frame, else page."""
        try:
            if await page.locator("input[type='file']").first.count() > 0:
                return page
        except Exception:
            pass
        frames = getattr(page, "frames", None) or []
        for frame in frames:
            if frame is page:
                continue
            frame_url = str(getattr(frame, "url", "") or "").lower()
            if "upload" in frame_url or "videoup" in frame_url or "member.bilibili.com" in frame_url:
                try:
                    if await frame.locator("input[type='file']").first.count() > 0:
                        return frame
                except Exception:
                    continue
        return page

    async def _upload_file_cdp_safe(
        self,
        page: Any,
        target: Any,
        selectors: Sequence[str],
        file_path: str,
        *,
        timeout_ms: int = 10_000,
    ) -> str | None:
        """Upload a local file via safe_upload_file / set_input_files_cdp_safe (supports >50MB over CDP)."""
        if target is page:
            return await safe_upload_file(page, selectors, file_path, timeout_ms=timeout_ms)

        remaining = [s.strip() for s in selectors if s and s.strip()]
        wait_budget = timeout_ms
        while remaining:
            hit = await find_first_locator(target, remaining, timeout_ms=wait_budget, state="attached")
            if hit is None:
                return None
            locator, matched_selector = hit
            try:
                await set_input_files_cdp_safe(page, locator, file_path, timeout_ms=timeout_ms)
                return matched_selector
            except Exception:
                remaining = [s for s in remaining if s != matched_selector]
                wait_budget = min(wait_budget, 1500)
        return None

    async def _wait_for_form_ready(self, target: Any, *, timeout_ms: int = 15_000) -> bool:
        """Wait ONCE for the metadata title input to render (3-5s typical, max 15s)."""
        hit = await find_first_locator(target, TITLE_SELECTORS, timeout_ms=timeout_ms, state="visible")
        return hit is not None

    async def _is_upload_already_complete(self, target: Any) -> bool:
        """Instant non-blocking probe for upload-complete indicators (0ms wait)."""
        try:
            first_loc = target.locator(UPLOAD_DONE_SELECTORS[0])
            if hasattr(first_loc, "or_"):
                combined = first_loc
                for sel in UPLOAD_DONE_SELECTORS[1:]:
                    combined = combined.or_(target.locator(sel))
                if hasattr(combined, "filter"):
                    try:
                        combined = combined.filter(visible=True)
                    except TypeError:
                        pass
                candidate = combined.first
                return bool(await candidate.count() > 0 and await candidate.is_visible())
            for sel in UPLOAD_DONE_SELECTORS:
                candidate = target.locator(sel).first
                if await candidate.count() > 0 and await candidate.is_visible():
                    return True
        except Exception:
            return False
        return False

    async def _wait_for_upload_complete(self, target: Any) -> bool:
        """Wait via ONE combined find_first_locator call until upload finishes (bounded by upload_timeout_ms)."""
        timeout_ms = max(5_000, int(getattr(self.config, "upload_timeout_ms", 600_000)))
        hit = await find_first_locator(target, UPLOAD_DONE_SELECTORS, timeout_ms=timeout_ms, state="visible")
        return hit is not None

    async def _upload_cover(self, page: Any, target: Any, cover_path: str) -> bool:
        await safe_click(target, COVER_TRIGGER_SELECTORS, timeout_ms=3000)
        uploaded = await self._upload_file_cdp_safe(
            page,
            target,
            COVER_UPLOAD_SELECTORS,
            cover_path,
            timeout_ms=5000,
        )
        if not uploaded:
            return False
        await asyncio.sleep(0.3)
        await safe_click(target, COVER_CONFIRM_SELECTORS, timeout_ms=3000)
        return True

    async def _select_partition(self, target: Any, partition: BilibiliPartition) -> bool:
        opened = await safe_click(target, PARTITION_TRIGGER_SELECTORS, timeout_ms=3500)
        if not opened:
            return False
        parent_clicked = await safe_click(
            target,
            (
                f".drop-list-v2-item:has-text('{partition.parent}')",
                f".f-item-content:has-text('{partition.parent}')",
                f"li:has-text('{partition.parent}')",
                f"text={partition.parent}",
            ),
            timeout_ms=2500,
        )
        sub_clicked = await safe_click(
            target,
            (
                f".item-main:has-text('{partition.name}')",
                f".drop-list-v2-item:has-text('{partition.name}')",
                f"li:has-text('{partition.name}')",
                f"text={partition.name}",
            ),
            timeout_ms=2500,
        )
        return bool(sub_clicked or parent_clicked)

    async def _fill_tags(self, target: Any, tags: Sequence[str]) -> list[str]:
        added: list[str] = []
        if not tags:
            return added

        hit = await find_first_locator(target, TAG_INPUT_SELECTORS, timeout_ms=4000, state="visible")
        if hit is None:
            return added

        locator, _ = hit
        for tag in tags[:BILIBILI_MAX_TAGS]:
            try:
                await locator.fill("")
                await locator.fill(tag)
                await locator.press("Enter")
                added.append(tag)
                await asyncio.sleep(0.08)
            except Exception as exc:
                self.logger.debug("Failed adding Bilibili tag %r: %s", tag, exc)
        return added

    async def _fill_segmented_chapters(
        self,
        target: Any,
        chapters: Sequence[ChapterItem],
    ) -> int:
        """Best-effort fill Bilibili segmented chapters (分段章节, max 10) if UI is visible."""
        if not chapters:
            return 0
        opened = await safe_click(target, CHAPTER_SECTION_TRIGGER_SELECTORS, timeout_ms=1500)
        if not opened:
            return 0
        filled_count = 0
        for idx, ch in enumerate(chapters[:BILIBILI_MAX_CHAPTERS]):
            try:
                row = target.locator(".chapter-item, [class*='chapter-row']").nth(idx)
                ts_input = row.locator("input[placeholder*='时间']").first
                title_input = row.locator("input[placeholder*='标题']").first
                await ts_input.fill(ch.timestamp, timeout=1500)
                await title_input.fill(ch.title, timeout=1500)
                filled_count += 1
            except Exception:
                break
        return filled_count

    async def _select_collection(self, target: Any, collection_name: str) -> bool:
        opened = await safe_click(target, COLLECTION_TRIGGER_SELECTORS, timeout_ms=2500)
        if not opened:
            return False
        quoted_name = json.dumps(collection_name, ensure_ascii=False)
        clicked = await safe_click(
            target,
            (
                f".drop-list-v2-item:has-text({quoted_name})",
                f"li:has-text({quoted_name})",
                f"text={collection_name}",
            ),
            timeout_ms=2500,
        )
        return bool(clicked)

    async def _set_schedule(self, target: Any, schedule_at: str) -> bool:
        dt = _parse_schedule_datetime(schedule_at)
        if dt is None:
            return False
        toggled = await safe_click(target, SCHEDULE_TOGGLE_SELECTORS, timeout_ms=2500)
        if not toggled:
            return False
        date_str = dt.strftime("%Y-%m-%d")
        time_str = dt.strftime("%H:%M")
        date_sel = await safe_fill_text(target, SCHEDULE_DATE_SELECTORS, date_str, timeout_ms=2000)
        time_sel = await safe_fill_text(target, SCHEDULE_TIME_SELECTORS, time_str, timeout_ms=2000)
        return bool(date_sel or time_sel)


__all__ = [
    "BILIBILI_PARTITIONS",
    "BilibiliAdapter",
    "BilibiliPartition",
    "av2bv",
    "build_description_with_chapters",
    "bv2av",
    "description_has_timestamps",
    "extract_bvid",
    "format_chapters_block",
    "format_timestamp",
    "get_mixin_key",
    "normalize_chapters",
    "resolve_bilibili_partition",
    "sign_wbi_params",
]
