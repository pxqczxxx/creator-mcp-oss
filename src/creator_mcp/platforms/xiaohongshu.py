"""Xiaohongshu / RedNote (小红书) creator studio adapter for creator-mcp.

Enforces studio iron rules:
1. Video notes ONLY by default (rejects image-only payloads unless ``allow_image_note=True``).
2. Strict title length <= 20 characters (validation error if exceeded).
3. Interactive ``#话题`` topic autocomplete pill conversion (up to 10 topics).
4. Optional custom cover, collection (合集), video chapters, original declaration, and scheduling.
5. Default ``mode="review"`` safety pause before Publish; ``mode="draft"`` clicks ``暂存离开``;
   only clicks ``发布`` when ``mode="publish"`` AND ``confirm_publish=True``.
6. Passive login/CAPTCHA detection without ever attempting bypasses.
7. Creator analytics via live XHR interception with DOM scraping fallback, plus comment
   listing, replying, posting, and top-comment pinning.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Sequence
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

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
    copy_to_clipboard,
    find_first_locator,
    parse_cn_number,
    parse_cn_percent,
    safe_click,
    safe_fill_text,
    safe_upload_file,
)

CST = timezone(timedelta(hours=8))

XHS_CREATOR_BASE = "https://creator.xiaohongshu.com"
XHS_CREATOR_HOME_URL = f"{XHS_CREATOR_BASE}/new/home"
XHS_PUBLISH_VIDEO_URL = f"{XHS_CREATOR_BASE}/publish/publish?from=menu&target=video"
XHS_PUBLISH_IMAGE_URL = f"{XHS_CREATOR_BASE}/publish/publish?from=menu&target=image"
XHS_NOTE_MANAGER_URL = f"{XHS_CREATOR_BASE}/new/note-manager"
XHS_DATA_ANALYSIS_URL = f"{XHS_CREATOR_BASE}/statistics/data-analysis"
XHS_COMMENT_MANAGER_URL = f"{XHS_CREATOR_BASE}/creator/comment"
XHS_EXPLORE_NOTE_URL = "https://www.xiaohongshu.com/explore/{note_id}"

XHS_API_ANALYZE_LIST = "/api/galaxy/creator/datacenter/note/analyze/list"
XHS_API_NOTE_POSTED = "/api/galaxy/creator/note/user/posted"
XHS_API_COMMENT_MARKERS: tuple[str, ...] = (
    "/api/galaxy/creator/comment",
    "/api/sns/web/v2/comment/page",
    "/comment/list",
    "/comment/page",
)

XHS_TITLE_MAX_LEN = 20
XHS_DESC_MAX_LEN = 1000
XHS_MAX_TAGS = 10
XHS_TOPIC_POPUP_WAIT_MS = 900
XHS_REVIEW_FORM_TIMEOUT_MS = 15_000
XHS_CHAPTER_TITLE_MAX_LEN = 11
XHS_CHAPTER_DESC_MAX_LEN = 100
XHS_CHAPTER_MIN_GAP_SECONDS = 3

XHS_OFF_PLATFORM_KEYWORDS: tuple[str, ...] = (
    "微信",
    "加微",
    "加V",
    "公众号",
    "B站",
    "哔哩哔哩",
    "抖音",
    "二手平台",
    "私信领",
)

XHS_LOGIN_SELECTORS: tuple[str, ...] = (
    "div[class*='login-box']",
    ".login-box-container",
    "text=APP扫一扫登录",
    "text=短信登录",
    "text=小红书扫码登录",
    "input[placeholder*='手机号']",
)

XHS_CAPTCHA_SELECTORS: tuple[str, ...] = (
    "iframe[src*='captcha']",
    ".red-captcha-modal",
    ".captcha-container",
    "[class*='captcha-modal']",
    "text=请完成安全验证",
    "text=扫码验证",
    "text=安全验证",
)

VIDEO_FILE_INPUT_SELECTORS: tuple[str, ...] = (
    "div.upload-content input.upload-input[type='file']",
    "div[class^='upload-content'] input.upload-input",
    "input.upload-input[type='file']",
    "input.upload-input",
    "input[type='file'][accept*='video']",
    "input[type='file']",
)

IMAGE_FILE_INPUT_SELECTORS: tuple[str, ...] = (
    "div.upload-content input.upload-input[type='file']",
    "input[type='file'][accept*='image']",
    "input.upload-input",
    "input[type='file']",
)

TITLE_INPUT_SELECTORS: tuple[str, ...] = (
    "input[placeholder*='填写标题会有更多赞哦']",
    "input[placeholder*='填写标题']",
    "div.d-input input[placeholder*='标题']",
    "div.d-input input",
    "input.d-text[placeholder*='标题']",
    ".titleInput input",
    "input[placeholder*='标题']",
)

DESC_EDITOR_SELECTORS: tuple[str, ...] = (
    "#post-textarea",
    "div.tiptap.ProseMirror[contenteditable='true']",
    "div.ProseMirror[contenteditable='true']",
    "div[role='textbox'][contenteditable='true']",
    "div.ql-editor[contenteditable='true']",
    "div.ql-editor",
    "p[data-placeholder*='输入正文描述']",
    "[data-placeholder*='输入正文描述']",
    "[contenteditable='true']",
)

TOPIC_OPTION_SELECTORS: tuple[str, ...] = (
    "#creator-editor-topic-container .item",
    ".publish-topic-item",
    "[class*='topic-item']",
    "[role='option']",
)

COVER_TRIGGER_SELECTORS: tuple[str, ...] = (
    "div.upload-cover",
    ".cover-edit-entry",
    ".cover-edit-entry-text",
    "div.cover-plugin-preview div.default.pointer",
    "button:has-text('设置封面')",
    "text=设置封面",
    "text=编辑封面",
    "text=更换封面",
)

COVER_UPLOAD_TAB_SELECTORS: tuple[str, ...] = (
    "div.d-modal >> text=上传封面",
    "text=上传封面",
    "text=本地上传",
    "text=自定义封面",
)

COVER_FILE_INPUT_SELECTORS: tuple[str, ...] = (
    "div.d-modal div.upload-wrapper input[type='file'][accept*='image']",
    "div.d-modal .d-tabs-pane[name='uploadTab'] input.upload-input[type='file']",
    "div.d-modal input.upload-input[type='file'][accept*='image']",
    "div.d-modal input[type='file'][accept*='image']",
    "[role='dialog'] input[type='file'][accept*='image']",
    "div.upload-wrapper input[type='file']",
    "input[type='file'][accept*='image']",
)

COVER_CONFIRM_SELECTORS: tuple[str, ...] = (
    "div.d-modal-footer button:has-text('确定')",
    "div.d-modal-footer >> text=确定",
    "div.d-modal button:has-text('确定')",
    "div.d-modal button:has-text('完成')",
    "div.d-modal button:has-text('保存')",
)

COLLECTION_TRIGGER_SELECTORS: tuple[str, ...] = (
    ".collection-plugin-button",
    "[class*='collection'] [class*='select']",
    "[class*='collection-select']",
    "text=加入合集",
    "text=添加至合集",
)

COLLECTION_OPTION_SELECTORS: tuple[str, ...] = (
    ".collection-plugin-popover .item",
    "div.d-options-wrapper div.d-grid-item",
    "[class*='collection'] li",
    ".select-item",
)

CHAPTER_ENTRY_SELECTORS: tuple[str, ...] = (
    "span.add-chapter-title",
    ".chapter-container .add-box",
    "button:has-text('添加章节')",
    "text=手动添加章节",
    "text=添加章节",
)

ORIGINAL_SWITCH_SELECTORS: tuple[str, ...] = (
    ".original-wrapper .d-switch-simulator",
    ".original-wrapper .d-switch",
    "div.custom-switch-card:has-text('原创声明') div.d-switch",
    "[class*='original'] .d-switch",
    "[class*='original'] [role='switch']",
    "[class*='original'] input[type='checkbox']",
)

SCHEDULE_SWITCH_SELECTORS: tuple[str, ...] = (
    ".post-time-wrapper .d-switch",
    "div.custom-switch-card:has-text('定时发布') div.d-switch",
    "text=定时发布",
)

SCHEDULE_INPUT_SELECTORS: tuple[str, ...] = (
    ".date-picker-container input",
    ".d-datepicker-input-filter input.d-text",
    "input[placeholder*='选择日期和时间']",
    "input[placeholder*='定时发布']",
)

DRAFT_BUTTON_SELECTORS: tuple[str, ...] = (
    "button:has-text('暂存离开')",
    ".publish-page-cancel-btn button:has-text('暂存离开')",
    "text=暂存离开",
    "button:has-text('存草稿')",
)

PUBLISH_BUTTON_SELECTORS: tuple[str, ...] = (
    "xhs-publish-btn",
    ".publish-page-publish-btn button.bg-red",
    "button.bg-red:has-text('发布')",
    "button:has-text('发布')",
)

SCHEDULE_PUBLISH_BUTTON_SELECTORS: tuple[str, ...] = (
    "xhs-publish-btn",
    ".publish-page-publish-btn button.bg-red",
    "button:has-text('定时发布')",
    "button.bg-red:has-text('发布')",
    "button:has-text('发布')",
)

NICKNAME_SELECTORS: tuple[str, ...] = (
    ".user-name",
    ".account-name",
    ".creator-name",
    ".name-box",
    "[class*='user-info'] [class*='name']",
)

UPLOAD_READY_KEYWORDS: tuple[str, ...] = (
    "上传成功",
    "重新上传",
    "分辨率",
    "编辑封面",
    "设置封面",
    "已上传",
    "100%",
)

UPLOAD_IN_PROGRESS_KEYWORDS: tuple[str, ...] = (
    "上传中",
    "转码中",
    "解析中",
    "视频处理中",
)

HASHTAG_LINE_RE = re.compile(r"^(?:\s*#[^\s#]+)+\s*$")
HASHTAG_TOKEN_RE = re.compile(r"#([^\s#]+)")


def _format_epoch_ms(value: Any) -> str:
    """Format epoch milliseconds/seconds or string timestamp into Beijing time string."""
    if value is None or value == "":
        return ""
    if isinstance(value, str):
        cleaned = value.strip()
        if not cleaned.isdigit():
            return cleaned
        num = int(cleaned)
    elif isinstance(value, (int, float)):
        num = int(value)
    else:
        return str(value)

    if num <= 0:
        return ""
    # Distinguish ms vs seconds
    ts_seconds = num / 1000.0 if num > 10_000_000_000 else float(num)
    try:
        return datetime.fromtimestamp(ts_seconds, tz=CST).strftime("%Y-%m-%d %H:%M")
    except (OSError, OverflowError, ValueError):
        return ""


def _parse_watch_seconds(value: Any) -> float | None:
    """Parse Xiaohongshu average watch duration values (numeric seconds or Chinese duration strings)."""
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return round(float(value), 2) if value >= 0 else None

    text = str(value).strip()
    if not text or text in {"-", "--", "—", "N/A", "n/a", "暂无"}:
        return None

    # Handle mm:ss or hh:mm:ss
    if ":" in text:
        parts = text.split(":")
        try:
            nums = [float(p) for p in parts]
            if len(nums) == 2:
                return round(nums[0] * 60 + nums[1], 2)
            if len(nums) == 3:
                return round(nums[0] * 3600 + nums[1] * 60 + nums[2], 2)
        except ValueError:
            pass

    # Handle Chinese e.g. '1分05秒', '42秒', '13.5s'
    min_match = re.search(r"(\d+(?:\.\d+)?)\s*分", text)
    sec_match = re.search(r"(\d+(?:\.\d+)?)\s*(?:秒|s|S)", text)
    if min_match or sec_match:
        mins = float(min_match.group(1)) if min_match else 0.0
        secs = float(sec_match.group(1)) if sec_match else 0.0
        return round(mins * 60.0 + secs, 2)

    num_match = re.search(r"(\d+(?:\.\d+)?)", text)
    return round(float(num_match.group(1)), 2) if num_match else None


def _parse_schedule_datetime(raw: str) -> datetime | None:
    """Parse schedule_at string into a datetime object."""
    cleaned = raw.strip()
    if not cleaned:
        return None
    for fmt in (
        "%Y-%m-%d %H:%M",
        "%Y-%m-%d %H:%M:%S",
        "%Y/%m/%d %H:%M",
        "%Y-%m-%dT%H:%M",
        "%Y-%m-%dT%H:%M:%S",
    ):
        try:
            return datetime.strptime(cleaned, fmt)
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(cleaned.replace("Z", "+00:00"))
    except ValueError:
        return None


def _clean_tags(tags: Sequence[str], max_count: int | None = None) -> list[str]:
    """Strip leading '#' and deduplicate topic names while preserving order."""
    cleaned: list[str] = []
    seen: set[str] = set()
    for raw in tags:
        name = str(raw).strip().lstrip("#").strip()
        if not name:
            continue
        key = name.lower()
        if key in seen:
            continue
        seen.add(key)
        cleaned.append(name)
        if max_count is not None and len(cleaned) >= max_count:
            break
    return cleaned


def _split_description_and_tags(
    description: str,
    explicit_tags: Sequence[str],
    max_tags: int = XHS_MAX_TAGS,
) -> tuple[str, list[str]]:
    """Separate body prose from trailing raw hashtag lines so tags become real #话题 pills."""
    tags = _clean_tags(explicit_tags, max_count=max_tags)
    raw_desc = (description or "").strip()
    if not raw_desc:
        return "", tags

    lines = raw_desc.splitlines()
    while lines and not lines[-1].strip():
        lines.pop()

    if lines and HASHTAG_LINE_RE.match(lines[-1].strip()):
        trailing_tokens = _clean_tags(HASHTAG_TOKEN_RE.findall(lines[-1]))
        if not tags:
            tags = trailing_tokens[:max_tags]
            lines.pop()
        else:
            existing_keys = {t.lower() for t in tags}
            if trailing_tokens and all(t.lower() in existing_keys for t in trailing_tokens):
                lines.pop()

    body = "\n".join(lines).strip()
    return body, tags


def _classify_xhs_url_gate(raw_url: str) -> dict[str, Any] | None:
    """Passively classify Xiaohongshu login / captcha redirect URLs by path only."""
    if not raw_url:
        return None
    try:
        parsed = urlparse(raw_url)
    except Exception:
        return None

    path = (parsed.path or "").lower()
    if path == "/website-login/captcha" or path.startswith("/website-login/captcha/"):
        return {
            "status": "captcha_required",
            "reason": f"检测到小红书安全验证页 ({raw_url})，请人工使用手机 App 扫码或完成验证。",
            "matched_selector": None,
            "url": raw_url,
        }
    if (
        path == "/login"
        or path.startswith("/login/")
        or path == "/website-login"
        or path.startswith("/website-login/")
    ):
        return {
            "status": "auth_required",
            "reason": f"小红书创作者中心未登录或登录态失效 ({raw_url})，请人工扫码登录。",
            "matched_selector": None,
            "url": raw_url,
        }
    return None


def _extract_note_id_from_url(url: str) -> str | None:
    """Best-effort extraction of Xiaohongshu note_id from publish success or detail URL."""
    if not url:
        return None
    try:
        parsed = urlparse(url)
        qs = parse_qs(parsed.query)
        for key in ("noteId", "note_id", "id", "feed_id"):
            vals = qs.get(key)
            if vals and vals[0].strip():
                return vals[0].strip()
        match = re.search(r"/(?:explore|discovery/item)/([0-9a-fA-F]{16,32})", parsed.path)
        if match:
            return match.group(1)
    except Exception:
        pass
    return None


class XiaohongshuAdapter(BasePlatformAdapter):
    """Playwright-backed Xiaohongshu / RedNote (小红书) creator studio adapter."""

    platform: PlatformName = "xiaohongshu"

    # ------------------------------------------------------------------
    # Validation (Iron Rules Enforcement)
    # ------------------------------------------------------------------

    def validate_payload(self, payload: PublishPayload) -> list[ValidationIssue]:
        """Validate Xiaohongshu iron rules: video-only default, title <= 20, tags <= 10, safety."""
        issues = super().validate_payload(payload)

        if payload.platform != self.platform:
            issues.append(
                ValidationIssue(
                    level="error",
                    field="platform",
                    message=f"平台不匹配：XiaohongshuAdapter 收到 platform='{payload.platform}'。",
                )
            )

        has_video = bool(payload.video_path and payload.video_path.strip())
        valid_images = [p.strip() for p in payload.image_paths if str(p).strip()]
        has_images = bool(valid_images)

        # IRON RULE 1: Video notes ONLY by default unless allow_image_note=True
        if not has_video:
            if not payload.allow_image_note:
                issues.append(
                    ValidationIssue(
                        level="error",
                        field="video_path",
                        message=(
                            "小红书铁律拦截：默认仅允许发布视频笔记（实测图文仅 41–82 观看，"
                            "视频笔记可达 1,252+ 观看）。请提供 video_path，或显式设置 "
                            "allow_image_note=True 允许图文笔记。"
                        ),
                    )
                )
            elif not has_images:
                issues.append(
                    ValidationIssue(
                        level="error",
                        field="image_paths",
                        message="已设置 allow_image_note=True，但未提供任何 image_paths 图片路径。",
                    )
                )
            else:
                issues.append(
                    ValidationIssue(
                        level="warning",
                        field="allow_image_note",
                        message="当前以图文笔记模式发布（allow_image_note=True）；历史数据显示小红书视频笔记表现显著优于图文。",
                    )
                )
        elif not Path(payload.video_path).exists():  # type: ignore[arg-type]
            issues.append(
                ValidationIssue(
                    level="warning",
                    field="video_path",
                    message=f"本地视频文件当前未在磁盘找到，真机上传前请确认路径：{payload.video_path}",
                )
            )

        # IRON RULE 2: Title strictly <= 20 characters
        title = (payload.title or "").strip()
        if not title:
            issues.append(
                ValidationIssue(
                    level="error",
                    field="title",
                    message="小红书笔记标题不能为空。",
                )
            )
        elif len(title) > XHS_TITLE_MAX_LEN:
            issues.append(
                ValidationIssue(
                    level="error",
                    field="title",
                    message=(
                        f"小红书标题严格限制 ≤{XHS_TITLE_MAX_LEN} 字，当前 {len(title)} 字："
                        f"'{title}'"
                    ),
                )
            )

        # IRON RULE 3: Body length & hashtag limit (up to 10 #话题)
        desc = payload.description or ""
        if len(desc) > XHS_DESC_MAX_LEN:
            issues.append(
                ValidationIssue(
                    level="error",
                    field="description",
                    message=f"小红书正文上限 {XHS_DESC_MAX_LEN} 字，当前 {len(desc)} 字。",
                )
            )

        cleaned_tags = _clean_tags(payload.tags)
        if len(cleaned_tags) > XHS_MAX_TAGS:
            issues.append(
                ValidationIssue(
                    level="warning",
                    field="tags",
                    message=(
                        f"小红书最多支持 {XHS_MAX_TAGS} 个 #话题标签，当前提供 {len(cleaned_tags)} 个，"
                        f"发布时将自动取前 {XHS_MAX_TAGS} 个。"
                    ),
                )
            )

        # Off-platform diversion warning
        combined_text = f"{title}\n{desc}"
        hit_words = [kw for kw in XHS_OFF_PLATFORM_KEYWORDS if kw in combined_text]
        if hit_words:
            issues.append(
                ValidationIssue(
                    level="warning",
                    field="description",
                    message=f"小红书零站外引流提醒：文案包含敏感引流词 {', '.join(hit_words)}，请确认是否需要替换。",
                )
            )

        # Cover path warning if provided but missing
        chosen_cover = payload.cover_path or payload.cover_portrait_path
        if chosen_cover and not Path(chosen_cover).exists():
            issues.append(
                ValidationIssue(
                    level="warning",
                    field="cover_path",
                    message=f"封面文件当前未在磁盘找到，真机上传前请确认路径：{chosen_cover}",
                )
            )

        # Schedule format check
        if payload.schedule_at:
            if _parse_schedule_datetime(payload.schedule_at) is None:
                issues.append(
                    ValidationIssue(
                        level="error",
                        field="schedule_at",
                        message=(
                            f"定时发布时间格式无效：'{payload.schedule_at}'，"
                            "请使用 'YYYY-MM-DD HH:MM' 或 ISO-8601 格式。"
                        ),
                    )
                )

        # Video chapter length advisory (Xiaohongshu title-field max 11 chars)
        long_chapters = [
            ch.title for ch in payload.chapters if len(ch.title.strip()) > XHS_CHAPTER_TITLE_MAX_LEN
        ]
        if long_chapters:
            issues.append(
                ValidationIssue(
                    level="warning",
                    field="chapters",
                    message=(
                        f"检测到 {len(long_chapters)} 条章节标题超过小红书 {XHS_CHAPTER_TITLE_MAX_LEN} 字上限，"
                        "填表时将自动精简标题并将完整标题写入章节描述。"
                    ),
                )
            )

        return issues

    # ------------------------------------------------------------------
    # Passive Auth / CAPTCHA Detection & Helpers
    # ------------------------------------------------------------------

    async def _safe_wait(self, page: Any, ms: int) -> None:
        wait_fn = getattr(page, "wait_for_timeout", None)
        if callable(wait_fn):
            try:
                await wait_fn(ms)
                return
            except Exception:
                pass
        await asyncio.sleep(min(ms / 1000.0, 0.05))

    async def _try_screenshot(self, page: Any, name: str, full_page: bool = False) -> str | None:
        try:
            return await self.browser_manager.save_screenshot(page, name=name, full_page=full_page)
        except Exception as exc:
            self.logger.debug("Screenshot '%s' skipped: %s", name, exc)
            return None

    async def _check_gate(self, page: Any) -> dict[str, Any]:
        """Passively detect CAPTCHA or login walls; NEVER attempt to bypass them."""
        gate = await self.browser_manager.detect_captcha_or_login(
            page,
            login_selectors=XHS_LOGIN_SELECTORS,
            captcha_selectors=XHS_CAPTCHA_SELECTORS,
        )
        if gate.get("status") in {"auth_required", "captcha_required"}:
            return gate

        url_gate = _classify_xhs_url_gate(str(getattr(page, "url", "") or ""))
        if url_gate is not None:
            return url_gate

        return gate

    async def _dismiss_overlays(self, page: Any) -> None:
        """Close non-blocking feature guide cards or onboarding popovers if visible."""
        hit = await find_first_locator(
            page,
            (".feature-guide__btn", "button:has-text('我知道了')"),
            timeout_ms=400,
            state="visible",
        )
        if hit is not None:
            try:
                await hit[0].click(timeout=1000)
            except Exception:
                pass

    async def _read_creator_nickname(self, page: Any) -> str:
        hit = await find_first_locator(page, NICKNAME_SELECTORS, timeout_ms=1000, state="visible")
        if hit is None:
            return ""
        try:
            text = str(await hit[0].inner_text(timeout=1000) or "").strip()
            if text:
                return text.splitlines()[0].strip()
        except Exception:
            pass
        return ""

    # ------------------------------------------------------------------
    # Login Check
    # ------------------------------------------------------------------

    async def check_login(self, account: str = "main") -> dict[str, Any]:
        """Check whether Xiaohongshu Creator Center session is authenticated."""
        page = await self.browser_manager.get_or_open_page(
            account=account,
            url_substring="creator.xiaohongshu.com",
            open_url=XHS_CREATOR_HOME_URL,
        )
        await self._safe_wait(page, 1200)

        gate = await self._check_gate(page)
        current_url = str(getattr(page, "url", "") or XHS_CREATOR_HOME_URL)

        if gate.get("status") != "ok":
            screenshot_path = await self._try_screenshot(page, f"xhs_login_{account}")
            return {
                "platform": self.platform,
                "account": account,
                "logged_in": False,
                "status": gate["status"],
                "url": current_url,
                "screenshot_path": screenshot_path,
                "message": gate["reason"],
            }

        cookies: dict[str, str] = {}
        try:
            cookies = await self.browser_manager.extract_cookies(
                account=account,
                domain="xiaohongshu.com",
            )
        except Exception:
            pass

        has_session_cookie = any(
            k in cookies
            for k in (
                "web_session",
                "a1",
                "access-token-creator.xiaohongshu.com",
                "galaxy_creator_session_id",
            )
        )
        nickname = await self._read_creator_nickname(page)
        return {
            "platform": self.platform,
            "account": account,
            "logged_in": True,
            "status": "ok",
            "nickname": nickname,
            "has_session_cookie": has_session_cookie,
            "url": current_url,
            "message": f"小红书创作者中心已登录{f'（{nickname}）' if nickname else ''}",
        }

    # ------------------------------------------------------------------
    # Publishing Pipeline
    # ------------------------------------------------------------------

    async def publish(self, payload: PublishPayload, dry_run: bool = False) -> PublishResult:
        """Upload video (or explicitly opted-in images), fill metadata, and enforce mode safety."""
        issues = self.validate_payload(payload)
        errors = [issue for issue in issues if issue.level == "error"]
        if errors:
            return PublishResult(
                platform=self.platform,
                account=payload.account,
                status="error",
                message="；".join(e.message for e in errors),
                validation_issues=issues,
                dry_run=dry_run,
            )

        guard_result = self.check_publish_guard(payload)
        if guard_result is not None:
            guard_result.dry_run = dry_run
            return guard_result

        is_video = bool(payload.video_path and payload.video_path.strip())
        target_url = XHS_PUBLISH_VIDEO_URL if is_video else XHS_PUBLISH_IMAGE_URL
        title = payload.title.strip()
        body_text, tags = _split_description_and_tags(payload.description, payload.tags, XHS_MAX_TAGS)
        chosen_cover = payload.cover_path or payload.cover_portrait_path

        filled_fields: dict[str, Any] = {
            "note_type": "video" if is_video else "image",
            "target_url": target_url,
            "video_path": payload.video_path if is_video else None,
            "image_paths": list(payload.image_paths) if not is_video else [],
            "cover_path": chosen_cover,
            "upload_cover": payload.upload_cover,
            "title": title,
            "description": body_text,
            "tags": tags,
            "collection": payload.collection,
            "chapters_count": len(payload.chapters),
            "is_original": payload.is_original,
            "schedule_at": payload.schedule_at,
            "mode": payload.mode,
            "should_wait_upload_complete": payload.should_wait_upload_complete,
        }
        if is_video and chosen_cover and not payload.upload_cover:
            filled_fields["cover_skipped_manual"] = chosen_cover

        if dry_run:
            kind_label = "视频笔记" if is_video else "图文笔记"
            return PublishResult(
                platform=self.platform,
                account=payload.account,
                status="ready_for_review",
                message=(
                    f"[dry_run] 小红书{kind_label}校验通过（标题 {len(title)}/{XHS_TITLE_MAX_LEN} 字，"
                    f"{len(tags)} 个 #话题，mode={payload.mode}），未触发浏览器上传。"
                ),
                page_url=target_url,
                filled_fields=filled_fields,
                validation_issues=issues,
                dry_run=True,
            )

        page = await self.browser_manager.get_or_open_page(
            account=payload.account,
            url_substring="creator.xiaohongshu.com/publish",
            open_url=target_url,
        )
        # Ensure we are on the intended target=video (or target=image) publish URL
        current_url = str(getattr(page, "url", "") or "")
        expected_target = "target=video" if is_video else "target=image"
        if expected_target not in current_url and "publish/publish" in current_url:
            try:
                await page.goto(
                    target_url,
                    wait_until="domcontentloaded",
                    timeout=self.config.default_timeout_ms,
                )
            except Exception as exc:
                self.logger.debug("Re-navigating to %s skipped: %s", target_url, exc)

        await self._safe_wait(page, 500)

        gate = await self._check_gate(page)
        if gate.get("status") != "ok":
            shot = await self._try_screenshot(page, f"xhs_{gate['status']}_{payload.account}")
            return PublishResult(
                platform=self.platform,
                account=payload.account,
                status=gate["status"],
                message=gate["reason"],
                page_url=str(getattr(page, "url", "") or target_url),
                screenshot_path=shot,
                filled_fields=filled_fields,
                validation_issues=issues,
                dry_run=False,
            )

        await self._dismiss_overlays(page)

        # Ensure correct publish tab ('上传视频' vs '上传图文') if page landed on another tab
        await self._ensure_publish_tab(page, is_video=is_video)

        # Step 1: Upload media (uses CDP-safe >50MB file injection inside safe_upload_file)
        upload_timeout_ms = min(self.config.default_timeout_ms, 10_000)
        if is_video:
            upload_sel = await safe_upload_file(
                page,
                VIDEO_FILE_INPUT_SELECTORS,
                payload.video_path,  # type: ignore[arg-type]
                timeout_ms=upload_timeout_ms,
            )
            if not upload_sel:
                shot = await self._try_screenshot(page, f"xhs_upload_err_{payload.account}")
                return PublishResult(
                    platform=self.platform,
                    account=payload.account,
                    status="error",
                    message="未找到小红书视频上传控件（.upload-input / input[type='file']）。",
                    page_url=str(getattr(page, "url", "") or target_url),
                    screenshot_path=shot,
                    filled_fields=filled_fields,
                    validation_issues=issues,
                )
            filled_fields["video_upload_selector"] = upload_sel

            if payload.should_wait_upload_complete:
                ready_ok, ready_msg, ready_gate = await self._wait_for_video_ready(page)
                filled_fields["upload_waited_complete"] = True
            else:
                # Non-blocking review mode: wait ONLY for title/editor form render (max 15s)
                # while the video uploads in the background.
                ready_ok, ready_msg, ready_gate = await self._wait_for_form_ready(
                    page,
                    timeout_ms=XHS_REVIEW_FORM_TIMEOUT_MS,
                )
                filled_fields["upload_waited_complete"] = False

            if ready_gate is not None:
                shot = await self._try_screenshot(page, f"xhs_{ready_gate['status']}_{payload.account}")
                return PublishResult(
                    platform=self.platform,
                    account=payload.account,
                    status=ready_gate["status"],
                    message=ready_gate["reason"],
                    page_url=str(getattr(page, "url", "") or target_url),
                    screenshot_path=shot,
                    filled_fields=filled_fields,
                    validation_issues=issues,
                )
            filled_fields["video_upload_ready"] = ready_ok
            filled_fields["video_upload_note"] = ready_msg
            if not ready_ok:
                shot = await self._try_screenshot(page, f"xhs_transcode_timeout_{payload.account}")
                return PublishResult(
                    platform=self.platform,
                    account=payload.account,
                    status="error",
                    message=ready_msg,
                    page_url=str(getattr(page, "url", "") or target_url),
                    screenshot_path=shot,
                    filled_fields=filled_fields,
                    validation_issues=issues,
                )
        else:
            upload_sel = await safe_upload_file(
                page,
                IMAGE_FILE_INPUT_SELECTORS,
                payload.image_paths,
                timeout_ms=upload_timeout_ms,
            )
            if not upload_sel:
                shot = await self._try_screenshot(page, f"xhs_img_upload_err_{payload.account}")
                return PublishResult(
                    platform=self.platform,
                    account=payload.account,
                    status="error",
                    message="未找到小红书图文上传控件（input[type='file']）。",
                    page_url=str(getattr(page, "url", "") or target_url),
                    screenshot_path=shot,
                    filled_fields=filled_fields,
                    validation_issues=issues,
                )
            filled_fields["image_upload_selector"] = upload_sel
            await self._wait_for_title_visible(page, timeout_ms=XHS_REVIEW_FORM_TIMEOUT_MS)

        await self._dismiss_overlays(page)

        # Step 2: Fill Title (<= 20 chars)
        title_sel = await self._fill_title(page, title)
        filled_fields["title_selector"] = title_sel
        if not title_sel:
            issues.append(
                ValidationIssue(
                    level="warning",
                    field="title",
                    message="未能定位小红书标题输入框，请在复核界面手动确认标题。",
                )
            )

        # Step 3: Fill Description + Interactive #话题 Tags
        desc_sel, topic_report = await self._fill_description_and_tags(page, body_text, tags)
        filled_fields["description_selector"] = desc_sel
        filled_fields["topic_results"] = topic_report

        # Step 4: Optional Custom Cover (Video Mode — skipped by default unless upload_cover=True)
        if is_video and chosen_cover:
            if payload.upload_cover:
                cover_ok, cover_note = await self._upload_custom_cover(page, chosen_cover)
                filled_fields["cover_uploaded"] = cover_ok
                filled_fields["cover_note"] = cover_note
                if not cover_ok:
                    issues.append(
                        ValidationIssue(
                            level="warning",
                            field="cover_path",
                            message=f"自定义封面上传未确认完成（将保留视频默认封面）：{cover_note}",
                        )
                    )
            else:
                filled_fields["cover_uploaded"] = False
                filled_fields["cover_skipped_manual"] = chosen_cover
                filled_fields["cover_path_copied"] = copy_to_clipboard(chosen_cover)
                filled_fields["cover_note"] = (
                    f"已按默认策略（upload_cover=False）跳过封面裁剪弹窗，请人工选择封面：{chosen_cover}"
                )

        # Step 5: Optional Collection / 合集
        if payload.collection:
            col_ok, col_note = await self._select_collection(page, payload.collection)
            filled_fields["collection_selected"] = col_ok
            filled_fields["collection_note"] = col_note
            if not col_ok:
                issues.append(
                    ValidationIssue(
                        level="warning",
                        field="collection",
                        message=col_note,
                    )
                )

        # Step 6: Optional Video Chapters
        if is_video and payload.chapters:
            ch_count, ch_note = await self._fill_video_chapters(page, payload.chapters, body_text)
            filled_fields["chapters_filled"] = ch_count
            filled_fields["chapters_note"] = ch_note
            if ch_count == 0:
                issues.append(
                    ValidationIssue(
                        level="warning",
                        field="chapters",
                        message=ch_note,
                    )
                )

        # Step 7: Original Declaration
        if payload.is_original:
            orig_ok, orig_note = await self._set_original_declaration(page)
            filled_fields["original_declared"] = orig_ok
            filled_fields["original_note"] = orig_note
            if not orig_ok:
                issues.append(
                    ValidationIssue(
                        level="warning",
                        field="is_original",
                        message=orig_note,
                    )
                )

        # Step 8: Optional Schedule Publish
        if payload.schedule_at:
            sched_ok, sched_note = await self._set_schedule_time(page, payload.schedule_at)
            filled_fields["schedule_set"] = sched_ok
            filled_fields["schedule_note"] = sched_note
            if not sched_ok:
                issues.append(
                    ValidationIssue(
                        level="warning",
                        field="schedule_at",
                        message=sched_note,
                    )
                )

        # Pre-action passive gate check
        gate_after = await self._check_gate(page)
        if gate_after.get("status") != "ok":
            shot = await self._try_screenshot(page, f"xhs_{gate_after['status']}_{payload.account}")
            return PublishResult(
                platform=self.platform,
                account=payload.account,
                status=gate_after["status"],
                message=gate_after["reason"],
                page_url=str(getattr(page, "url", "") or target_url),
                screenshot_path=shot,
                filled_fields=filled_fields,
                validation_issues=issues,
            )

        # Step 9: Mode Dispatch (STRICT SAFETY ENFORCEMENT)
        shot_tag = payload.episode_id or payload.account

        if payload.mode == "review":
            shot = await self._try_screenshot(page, f"xhs_review_{shot_tag}", full_page=True)
            return PublishResult(
                platform=self.platform,
                account=payload.account,
                status="ready_for_review",
                message=(
                    "小红书视频笔记已上传并填完全部元数据，已保存核验截图并暂停在「发布」按钮前等待人工确认。"
                ),
                page_url=str(getattr(page, "url", "") or target_url),
                screenshot_path=shot,
                filled_fields=filled_fields,
                validation_issues=issues,
                dry_run=False,
            )

        if payload.mode == "draft":
            draft_sel = await safe_click(page, DRAFT_BUTTON_SELECTORS, timeout_ms=5000)
            await self._safe_wait(page, 800)
            # Handle confirmation dialog if Xiaohongshu asks to confirm saving draft
            await safe_click(
                page,
                (
                    "div.d-modal button:has-text('暂存离开')",
                    "div.d-modal button:has-text('确定')",
                    "button:has-text('确定离开')",
                ),
                timeout_ms=2000,
            )
            await self._safe_wait(page, 1000)
            shot = await self._try_screenshot(page, f"xhs_draft_{shot_tag}")
            if not draft_sel:
                return PublishResult(
                    platform=self.platform,
                    account=payload.account,
                    status="error",
                    message="未找到「暂存离开」草稿按钮，请检查页面状态。",
                    page_url=str(getattr(page, "url", "") or target_url),
                    screenshot_path=shot,
                    filled_fields=filled_fields,
                    validation_issues=issues,
                )
            filled_fields["draft_button_selector"] = draft_sel
            return PublishResult(
                platform=self.platform,
                account=payload.account,
                status="draft_saved",
                message="已点击「暂存离开」，小红书笔记已保存至草稿箱。",
                page_url=str(getattr(page, "url", "") or target_url),
                screenshot_path=shot,
                filled_fields=filled_fields,
                validation_issues=issues,
                dry_run=False,
            )

        # mode == "publish" AND confirm_publish == True (already verified above)
        if not payload.confirm_publish:
            return PublishResult(
                platform=self.platform,
                account=payload.account,
                status="error",
                message="安全门禁拦截：未显式传入 confirm_publish=True，拒绝点击发布按钮。",
                page_url=str(getattr(page, "url", "") or target_url),
                filled_fields=filled_fields,
                validation_issues=issues,
            )

        btn_selectors = (
            SCHEDULE_PUBLISH_BUTTON_SELECTORS if payload.schedule_at else PUBLISH_BUTTON_SELECTORS
        )
        pub_sel = await self._click_publish_button(page, btn_selectors)
        if not pub_sel:
            shot = await self._try_screenshot(page, f"xhs_publish_btn_err_{shot_tag}")
            return PublishResult(
                platform=self.platform,
                account=payload.account,
                status="error",
                message="未找到可点击的小红书「发布」按钮，发布未提交。",
                page_url=str(getattr(page, "url", "") or target_url),
                screenshot_path=shot,
                filled_fields=filled_fields,
                validation_issues=issues,
            )

        filled_fields["publish_button_selector"] = pub_sel
        await self._wait_publish_redirect(page, timeout_s=15.0)
        final_url = str(getattr(page, "url", "") or target_url)
        note_id = _extract_note_id_from_url(final_url)
        shot = await self._try_screenshot(page, f"xhs_published_{shot_tag}")
        return PublishResult(
            platform=self.platform,
            account=payload.account,
            status="published",
            message=(
                f"小红书笔记已提交{'定时' if payload.schedule_at else ''}发布"
                f"{f'（note_id={note_id}）' if note_id else ''}。"
            ),
            page_url=final_url,
            screenshot_path=shot,
            video_id=note_id,
            filled_fields=filled_fields,
            validation_issues=issues,
            dry_run=False,
        )

    # ------------------------------------------------------------------
    # Publish Form Sub-Steps
    # ------------------------------------------------------------------

    async def _ensure_publish_tab(self, page: Any, *, is_video: bool) -> None:
        tab_text = "上传视频" if is_video else "上传图文"
        try:
            # Only click tab if upload input is not already present or tab is visibly switchable
            tab = page.locator(f".creator-tab:has-text('{tab_text}'), div.tab:has-text('{tab_text}')").first
            if await tab.is_visible(timeout=800):
                cls = str(await tab.get_attribute("class") or "")
                if "active" not in cls:
                    await tab.click(timeout=2000)
                    await self._safe_wait(page, 600)
        except Exception:
            pass

    async def _wait_for_title_visible(self, page: Any, timeout_ms: int = XHS_REVIEW_FORM_TIMEOUT_MS) -> bool:
        hit = await find_first_locator(page, TITLE_INPUT_SELECTORS, timeout_ms=timeout_ms, state="visible")
        return hit is not None

    async def _wait_for_form_ready(
        self,
        page: Any,
        *,
        timeout_ms: int = XHS_REVIEW_FORM_TIMEOUT_MS,
    ) -> tuple[bool, str, dict[str, Any] | None]:
        """Non-blocking review wait: wait ONLY for title/editor form render (max 15s) while video uploads."""
        hit = await find_first_locator(
            page,
            (*TITLE_INPUT_SELECTORS, *DESC_EDITOR_SELECTORS),
            timeout_ms=timeout_ms,
            state="visible",
        )
        if hit is not None:
            return True, f"发布表单已渲染（{hit[1]}），视频正在后台上传", None

        gate = await self._check_gate(page)
        if gate.get("status") != "ok":
            return False, gate["reason"], gate

        return False, f"等待小红书发布表单渲染超时（>{max(1, timeout_ms // 1000)}s）。", None

    async def _wait_for_video_ready(
        self,
        page: Any,
    ) -> tuple[bool, str, dict[str, Any] | None]:
        """Wait for full video upload & transcode readiness (used for draft/publish or explicit wait)."""
        timeout_s = max(5.0, self.config.upload_timeout_ms / 1000.0)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_s

        while loop.time() < deadline:
            gate = await self._check_gate(page)
            if gate.get("status") != "ok":
                return False, gate["reason"], gate

            title_visible = (
                await find_first_locator(page, TITLE_INPUT_SELECTORS, timeout_ms=500, state="visible")
                is not None
            )

            preview_text = ""
            preview_hit = await find_first_locator(
                page,
                ("div.preview-new", "div.stage", "[class*='upload-status']"),
                timeout_ms=300,
                state="visible",
            )
            if preview_hit is not None:
                try:
                    preview_text = str(await preview_hit[0].inner_text(timeout=500) or "")
                except Exception:
                    pass

            if preview_text and any(k in preview_text for k in UPLOAD_READY_KEYWORDS):
                return True, "视频上传/解析完成", None

            # Check if publish widget is visible and enabled
            publish_enabled = await self._is_publish_button_enabled(page)
            if title_visible and publish_enabled:
                return True, "视频已就绪，发布表单可用", None

            # If title input is visible and there is no active uploading indicator, proceed cleanly
            if title_visible and not any(k in preview_text for k in UPLOAD_IN_PROGRESS_KEYWORDS):
                return True, "视频表单已加载就绪", None

            await self._safe_wait(page, 1500)

        return False, f"等待小红书视频上传/转码就绪超时（>{int(timeout_s)}s）。", None

    async def _is_publish_button_enabled(self, page: Any) -> bool:
        hit = await find_first_locator(
            page,
            ("xhs-publish-btn", ".publish-page-publish-btn button.bg-red", "button.bg-red:has-text('发布')"),
            timeout_ms=400,
            state="visible",
        )
        if hit is None:
            return False
        btn, matched_sel = hit
        try:
            if matched_sel == "xhs-publish-btn":
                return (await btn.get_attribute("submit-disabled")) != "true"
            disabled_attr = await btn.get_attribute("disabled")
            aria_disabled = await btn.get_attribute("aria-disabled")
            cls = str(await btn.get_attribute("class") or "")
            if disabled_attr is not None or aria_disabled == "true" or "disabled" in cls.split():
                return False
            return True
        except Exception:
            return False

    async def _fill_title(self, page: Any, title: str) -> str | None:
        """Fill Xiaohongshu title input via ONE combined wait so Vue/React reactive state commits."""
        hit = await find_first_locator(page, TITLE_INPUT_SELECTORS, timeout_ms=5000, state="visible")
        if hit is not None:
            loc, sel = hit
            try:
                await loc.click(timeout=2000)
                try:
                    await loc.fill("")
                except Exception:
                    pass
                try:
                    await loc.fill(title)
                except Exception:
                    keyboard = getattr(page, "keyboard", None)
                    if keyboard is not None:
                        await keyboard.type(title, delay=25)
                    else:
                        raise
                # Verify reactive value committed; fallback to Ctrl+A + keyboard.type if empty.
                input_val_fn = getattr(loc, "input_value", None)
                if callable(input_val_fn):
                    try:
                        val = await input_val_fn(timeout=1000)
                        if isinstance(val, str) and not val.strip():
                            keyboard = getattr(page, "keyboard", None)
                            if keyboard is not None:
                                await keyboard.press("Control+A")
                                await keyboard.type(title, delay=25)
                    except Exception:
                        pass
                return sel
            except Exception:
                pass
        return await safe_fill_text(page, TITLE_INPUT_SELECTORS, title, timeout_ms=3000)

    async def _fill_description_and_tags(
        self,
        page: Any,
        body_text: str,
        tags: list[str],
    ) -> tuple[str | None, dict[str, Any]]:
        """Fill ProseMirror/TipTap/Quill description and convert up to 10 #话题 blue pills."""
        hit = await find_first_locator(page, DESC_EDITOR_SELECTORS, timeout_ms=5000, state="visible")
        if hit is None:
            return None, {"committed": [], "fallback": list(tags), "error": "未找到正文编辑器"}

        editor_loc, editor_sel = hit
        await editor_loc.click(timeout=2000)
        keyboard = getattr(page, "keyboard", None)

        # Clear existing content cleanly
        if keyboard is not None:
            try:
                await keyboard.press("Control+A")
                await keyboard.press("Backspace")
            except Exception:
                pass

        # Write body text preserving paragraph breaks
        if body_text:
            wrote_body = False
            if keyboard is not None:
                try:
                    lines = body_text.splitlines()
                    insert_fn = getattr(keyboard, "insert_text", None)
                    type_fn = getattr(keyboard, "type", None)
                    if callable(insert_fn) or callable(type_fn):
                        for idx, line in enumerate(lines):
                            if line:
                                if callable(insert_fn):
                                    await insert_fn(line)
                                else:
                                    await type_fn(line)
                            if idx < len(lines) - 1:
                                await keyboard.press("Enter")
                        wrote_body = True
                except Exception:
                    wrote_body = False
            if not wrote_body:
                try:
                    await editor_loc.fill(body_text)
                except Exception:
                    pass

        committed: list[str] = []
        fallback: list[str] = []

        if tags:
            if keyboard is not None:
                try:
                    await keyboard.press("Enter")
                    await keyboard.press("Enter")
                except Exception:
                    pass
            await self._safe_wait(page, 250)

            for tag in tags[:XHS_MAX_TAGS]:
                tag_name = tag.strip().lstrip("#").strip()
                if not tag_name:
                    continue
                ok = await self._insert_single_topic(page, editor_loc, tag_name)
                if ok:
                    committed.append(tag_name)
                else:
                    fallback.append(tag_name)

        return editor_sel, {"committed": committed, "fallback": fallback}

    async def _insert_single_topic(self, page: Any, editor_loc: Any, tag_name: str) -> bool:
        """Type '#tag', wait fixed 900ms for topic popup, and press Enter (NEVER Space) for blue pill."""
        keyboard = getattr(page, "keyboard", None)
        try:
            if keyboard is not None:
                await keyboard.type(f"#{tag_name}", delay=35)
            else:
                await editor_loc.type(f"#{tag_name}")
        except Exception as exc:
            self.logger.debug("Typing topic '#%s' failed: %s", tag_name, exc)
            return False

        # Wait fixed 900ms so Xiaohongshu's topic autocomplete popup reliably populates.
        wait_fn = getattr(page, "wait_for_timeout", None)
        if callable(wait_fn):
            try:
                await wait_fn(XHS_TOPIC_POPUP_WAIT_MS)
            except Exception:
                await asyncio.sleep(0.05)
        else:
            await asyncio.sleep(0.05)

        # Press Enter (NEVER Space!) to convert the highlighted suggestion into a blue topic pill.
        try:
            if keyboard is not None:
                await keyboard.press("Enter")
            else:
                await editor_loc.press("Enter")
        except Exception as exc:
            self.logger.debug("Committing topic '#%s' via Enter failed: %s", tag_name, exc)
            return False

        await self._safe_wait(page, 200)
        return True

    async def _upload_custom_cover(self, page: Any, cover_path: str) -> tuple[bool, str]:
        """Upload custom video cover via Xiaohongshu's cover modal."""
        try:
            trigger_sel = await safe_click(page, COVER_TRIGGER_SELECTORS, timeout_ms=4000, force=True)
            if not trigger_sel:
                # Direct file input fallback if cover modal trigger not needed
                direct_sel = await safe_upload_file(page, COVER_FILE_INPUT_SELECTORS, cover_path, timeout_ms=3000)
                if direct_sel:
                    await self._safe_wait(page, 1200)
                    await safe_click(page, COVER_CONFIRM_SELECTORS, timeout_ms=3000)
                    return True, f"通过 {direct_sel} 上传封面"
                return False, "未找到封面编辑入口（div.upload-cover / 设置封面）"

            await self._safe_wait(page, 1000)
            # Switch to '上传封面' tab inside cover modal (default tab is '截取封面')
            await safe_click(page, COVER_UPLOAD_TAB_SELECTORS, timeout_ms=3500)
            await self._safe_wait(page, 600)

            file_sel = await safe_upload_file(page, COVER_FILE_INPUT_SELECTORS, cover_path, timeout_ms=5000)
            if not file_sel:
                await self._try_press_escape(page)
                return False, "封面弹窗内未找到图片上传控件"

            await self._safe_wait(page, 1500)
            confirm_sel = await safe_click(page, COVER_CONFIRM_SELECTORS, timeout_ms=5000)
            await self._safe_wait(page, 800)
            if not confirm_sel:
                return False, "已选择封面文件但未找到弹窗「确定」按钮"
            return True, f"封面上传并确认成功 ({file_sel})"
        except Exception as exc:
            await self._try_press_escape(page)
            return False, f"封面上传异常: {exc}"

    async def _select_collection(self, page: Any, collection_name: str) -> tuple[bool, str]:
        """Select Xiaohongshu collection (合集) via .collection-plugin-button popover."""
        target_norm = collection_name.strip()
        try:
            trigger_sel = await safe_click(page, COLLECTION_TRIGGER_SELECTORS, timeout_ms=3000)
            if not trigger_sel:
                return False, f"未找到小红书合集选择入口（目标合集：{target_norm}）"

            opt_hit = await find_first_locator(
                page,
                COLLECTION_OPTION_SELECTORS,
                timeout_ms=2500,
                state="visible",
            )
            if opt_hit is None:
                await self._try_press_escape(page)
                return False, f"未在合集列表中找到「{target_norm}」"

            opts = page.locator(opt_hit[1])
            count = await opts.count()
            if isinstance(count, int) and count > 0:
                matched_partial: tuple[int, str] | None = None
                for idx in range(min(count, 50)):
                    item = opts.nth(idx)
                    if not await item.is_visible(timeout=200):
                        continue
                    label = str(await item.inner_text(timeout=300) or "").strip()
                    first_line = label.splitlines()[0].strip() if label else ""
                    if first_line == target_norm:
                        await item.click(timeout=2000)
                        await self._safe_wait(page, 300)
                        return True, f"已选择合集「{first_line}」"
                    if (
                        matched_partial is None
                        and len(first_line) >= 2
                        and (target_norm in first_line or first_line in target_norm)
                    ):
                        matched_partial = (idx, first_line)

                if matched_partial is not None:
                    await opts.nth(matched_partial[0]).click(timeout=2000)
                    await self._safe_wait(page, 300)
                    return True, f"已模糊匹配合集「{matched_partial[1]}」"

            await self._try_press_escape(page)
            return False, f"未在合集列表中找到「{target_norm}」"
        except Exception as exc:
            await self._try_press_escape(page)
            return False, f"选择合集异常: {exc}"

    async def _fill_video_chapters(
        self,
        page: Any,
        chapters: list[Any],
        description: str,
    ) -> tuple[int, str]:
        """Fill Xiaohongshu video chapters via manual chapter modal (never clicking AI smart-generate)."""
        try:
            entry_sel = await safe_click(page, CHAPTER_ENTRY_SELECTORS, timeout_ms=3000)
            if not entry_sel:
                return 0, "未找到小红书手动「添加章节」入口（跳过章节填充）"

            modal_hit = await find_first_locator(
                page,
                (".creator-chapter-content", "[class*='chapter-modal']", "div.d-modal"),
                timeout_ms=3000,
                state="visible",
            )
            if modal_hit is None:
                return 0, "点击章节入口后未弹出章节编辑弹窗"
            modal = modal_hit[0]

            # Filter out chapters violating Xiaohongshu's 3-second minimum gap
            planned: list[tuple[int, str]] = []
            for ch in chapters:
                sec = max(0, int(getattr(ch, "seconds", 0)))
                ch_title = str(getattr(ch, "title", "")).strip()
                if not ch_title:
                    continue
                if any(abs(sec - prev_sec) < XHS_CHAPTER_MIN_GAP_SECONDS for prev_sec, _ in planned):
                    continue
                planned.append((sec, ch_title))

            if not planned:
                return 0, "有效章节列表为空"

            # Optional 100-char summary textarea
            try:
                summary = modal.locator(".summary-textarea").first
                if await summary.is_visible(timeout=300) and description.strip():
                    clean_sum = re.sub(r"\s+", " ", description).strip()[:XHS_CHAPTER_DESC_MAX_LEN]
                    await summary.fill(clean_sum)
            except Exception:
                pass

            filled = 0
            for idx, (sec, raw_title) in enumerate(planned):
                add_hit = await find_first_locator(
                    modal,
                    (".add-chapter-btn", "button:has-text('添加章节')"),
                    timeout_ms=1500,
                    state="visible",
                )
                if add_hit is None:
                    break
                await add_hit[0].click(timeout=2000)
                await self._safe_wait(page, 250)

                row = modal.locator(".chapter-item").last
                short_title = raw_title[:XHS_CHAPTER_TITLE_MAX_LEN]
                try:
                    title_input = row.locator(".title-field").first
                    await title_input.fill(short_title)
                    if len(raw_title) > XHS_CHAPTER_TITLE_MAX_LEN:
                        desc_input = row.locator(".description-field").first
                        if await desc_input.is_visible(timeout=200):
                            await desc_input.fill(raw_title[:XHS_CHAPTER_DESC_MAX_LEN])

                    time_fields = row.locator(".time-field")
                    tf_count = await time_fields.count()
                    hours = sec // 3600
                    mins_60 = (sec % 3600) // 60
                    total_mins = sec // 60
                    rem_secs = sec % 60
                    if isinstance(tf_count, int) and tf_count >= 3:
                        await time_fields.nth(0).fill(f"{hours:02d}")
                        await time_fields.nth(1).fill(f"{mins_60:02d}")
                        await time_fields.nth(2).fill(f"{rem_secs:02d}")
                    elif isinstance(tf_count, int) and tf_count >= 2:
                        await time_fields.nth(0).fill(f"{total_mins:02d}")
                        await time_fields.nth(1).fill(f"{rem_secs:02d}")

                    await title_input.press("Enter")
                    filled += 1
                except Exception as exc:
                    self.logger.debug("Filling chapter #%d failed: %s", idx + 1, exc)
                    continue

            if filled > 0:
                await safe_click(
                    page,
                    (
                        ".creator-chapter-content .confirm-button",
                        "button:has-text('保存章节')",
                        "div.d-modal button:has-text('保存')",
                    ),
                    timeout_ms=3000,
                )
                await self._safe_wait(page, 600)
                return filled, f"已填充并保存 {filled}/{len(planned)} 个小红书视频章节"

            await self._try_press_escape(page)
            return 0, "章节弹窗已打开但未能成功添加章节行"
        except Exception as exc:
            await self._try_press_escape(page)
            return 0, f"视频章节填充异常: {exc}"

    async def _set_original_declaration(self, page: Any) -> tuple[bool, str]:
        """Enable Xiaohongshu original declaration (原创声明) via ONE combined locator wait."""
        try:
            hit = await find_first_locator(
                page,
                ORIGINAL_SWITCH_SELECTORS,
                timeout_ms=2500,
                state="visible",
            )
            if hit is None:
                return False, "未找到原创声明开关（可能账号暂未开通或页面改版）"

            sw, sel = hit
            already_on = False
            try:
                already_on = bool(
                    await sw.evaluate(
                        "el => { const i = el.matches('input') ? el : el.querySelector('input[type=\"checkbox\"]'); "
                        "return Boolean((i && i.checked) || el.classList.contains('checked') || el.getAttribute('aria-checked') === 'true'); }"
                    )
                )
            except Exception:
                pass

            if already_on:
                return True, "原创声明已开启"

            await sw.click(timeout=2000)
            await self._safe_wait(page, 600)

            # Confirm original declaration agreement modal if shown
            await safe_click(
                page,
                (
                    "div.footer:has-text('原创声明须知') div.d-checkbox",
                    "div.d-modal:has-text('原创') div.d-checkbox",
                ),
                timeout_ms=1500,
            )
            await self._safe_wait(page, 300)
            await safe_click(
                page,
                (
                    "div.footer:has-text('声明原创') button.custom-button",
                    "button:has-text('声明原创')",
                    "div.d-modal button:has-text('确认')",
                ),
                timeout_ms=2000,
            )
            return True, f"已开启原创声明 ({sel})"
        except Exception as exc:
            return False, f"原创声明设置异常: {exc}"

    async def _set_schedule_time(self, page: Any, schedule_at: str) -> tuple[bool, str]:
        """Toggle scheduled publishing (定时发布) and enter formatted datetime."""
        parsed = _parse_schedule_datetime(schedule_at)
        if parsed is None:
            return False, f"定时时间解析失败：{schedule_at}"
        formatted = parsed.strftime("%Y-%m-%d %H:%M")

        try:
            sw_sel = await safe_click(page, SCHEDULE_SWITCH_SELECTORS, timeout_ms=3000)
            if not sw_sel:
                return False, "未找到「定时发布」开关"
            await self._safe_wait(page, 700)

            inp_sel = await safe_fill_text(
                page,
                SCHEDULE_INPUT_SELECTORS,
                formatted,
                clear=True,
                press_enter=True,
                timeout_ms=3500,
            )
            if not inp_sel:
                return False, "已开启定时发布开关，但未找到日期时间输入框"
            return True, f"已设置定时发布：{formatted}"
        except Exception as exc:
            return False, f"设置定时发布异常: {exc}"

    async def _click_publish_button(self, page: Any, selectors: Sequence[str]) -> str | None:
        """Click Xiaohongshu's new <xhs-publish-btn> web component or legacy button.bg-red via ONE wait."""
        remaining = list(selectors)
        wait_budget = 5000
        while remaining:
            hit = await find_first_locator(page, remaining, timeout_ms=wait_budget, state="visible")
            if hit is None:
                return None
            loc, sel = hit
            try:
                if sel == "xhs-publish-btn" and (await loc.get_attribute("submit-disabled")) == "true":
                    remaining = [s for s in remaining if s != sel]
                    wait_budget = min(wait_budget, 1500)
                    continue
                await loc.click(timeout=5000)
                return sel
            except Exception:
                remaining = [s for s in remaining if s != sel]
                wait_budget = min(wait_budget, 1500)
        return None

    async def _wait_publish_redirect(self, page: Any, timeout_s: float = 15.0) -> bool:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_s
        while loop.time() < deadline:
            cur = str(getattr(page, "url", "") or "")
            if cur and "/publish/publish" not in cur:
                return True
            try:
                if await page.locator("text=发布成功").first.is_visible(timeout=300):
                    return True
            except Exception:
                pass
            await self._safe_wait(page, 500)
        return False

    async def _try_press_escape(self, page: Any) -> None:
        keyboard = getattr(page, "keyboard", None)
        if keyboard is not None:
            try:
                await keyboard.press("Escape")
            except Exception:
                pass

    # ------------------------------------------------------------------
    # Creator Analytics (XHR Interception + DOM Scraping Fallback)
    # ------------------------------------------------------------------

    async def fetch_analytics(
        self,
        account: str = "main",
        limit: int = 30,
    ) -> list[AnalyticsRecord]:
        """Fetch creator note metrics by intercepting Galaxy XHR APIs with DOM fallback."""
        fetched_at = datetime.now(tz=CST).isoformat(timespec="seconds")
        page = await self.browser_manager.get_or_open_page(
            account=account,
            url_substring="creator.xiaohongshu.com",
            open_url=None,
        )

        captured_analyze: list[dict[str, Any]] = []
        captured_posted: list[dict[str, Any]] = []
        pending_tasks: set[asyncio.Task[Any]] = set()

        async def _consume_response(response: Any) -> None:
            try:
                url = str(getattr(response, "url", "") or "")
                is_analyze = XHS_API_ANALYZE_LIST in url
                is_posted = XHS_API_NOTE_POSTED in url
                if not (is_analyze or is_posted):
                    return
                status = getattr(response, "status", 200)
                if isinstance(status, int) and status != 200:
                    return
                payload = await response.json()
                if not isinstance(payload, dict):
                    return
                if is_analyze:
                    captured_analyze.append(payload)
                elif is_posted:
                    captured_posted.append(payload)
            except Exception as exc:
                self.logger.debug("Skipping non-JSON XHS analytics response: %s", exc)

        def _on_response(response: Any) -> None:
            task = asyncio.create_task(_consume_response(response))
            pending_tasks.add(task)
            task.add_done_callback(pending_tasks.discard)

        on_fn = getattr(page, "on", None)
        remove_fn = getattr(page, "remove_listener", None)
        if callable(on_fn):
            try:
                on_fn("response", _on_response)
            except Exception:
                pass

        try:
            # 1. Primary: Data Analysis page -> triggers /api/galaxy/creator/datacenter/note/analyze/list
            try:
                await page.goto(
                    XHS_DATA_ANALYSIS_URL,
                    wait_until="domcontentloaded",
                    timeout=self.config.default_timeout_ms,
                )
            except Exception as exc:
                self.logger.debug("Navigate to %s warning: %s", XHS_DATA_ANALYSIS_URL, exc)

            await self._safe_wait(page, 2500)
            if pending_tasks:
                await asyncio.gather(*list(pending_tasks), return_exceptions=True)

            gate = await self._check_gate(page)
            if gate.get("status") != "ok" and not captured_analyze:
                self.logger.warning("Xiaohongshu analytics blocked: %s", gate["reason"])
                return []

            records_by_id: dict[str, AnalyticsRecord] = {}
            ordered_records: list[AnalyticsRecord] = []
            expected_total = 0

            def _ingest_analyze_payloads() -> None:
                nonlocal expected_total
                while captured_analyze:
                    raw_payload = captured_analyze.pop(0)
                    data_node = (
                        raw_payload.get("data")
                        if isinstance(raw_payload.get("data"), dict)
                        else raw_payload
                    )
                    if isinstance(data_node, dict):
                        total_val = parse_cn_number(data_node.get("total"))
                        expected_total = max(expected_total, total_val)
                    for rec in self.parse_analyze_list_payload(
                        raw_payload,
                        account=account,
                        fetched_at=fetched_at,
                    ):
                        key = rec.video_id or rec.title
                        if key not in records_by_id:
                            records_by_id[key] = rec
                            ordered_records.append(rec)

            _ingest_analyze_payloads()

            # Paginate data-analysis table only when API explicitly reports more notes than fetched
            for _ in range(4):
                if len(ordered_records) >= limit or expected_total <= len(ordered_records):
                    break
                next_clicked = await safe_click(
                    page,
                    (
                        "button.btn-next:not([disabled])",
                        ".d-pagination .next:not(.disabled)",
                        "button[aria-label='下一页']:not([disabled])",
                        "button:has-text('下一页')",
                    ),
                    timeout_ms=1500,
                )
                if not next_clicked:
                    break
                await self._safe_wait(page, 1800)
                if pending_tasks:
                    await asyncio.gather(*list(pending_tasks), return_exceptions=True)
                before_len = len(ordered_records)
                _ingest_analyze_payloads()
                if len(ordered_records) == before_len:
                    break

            # 2. Secondary: Note Manager page -> triggers /api/galaxy/creator/note/user/posted
            if len(ordered_records) < limit:
                try:
                    await page.goto(
                        XHS_NOTE_MANAGER_URL,
                        wait_until="domcontentloaded",
                        timeout=self.config.default_timeout_ms,
                    )
                    await self._safe_wait(page, 2200)
                    if pending_tasks:
                        await asyncio.gather(*list(pending_tasks), return_exceptions=True)
                except Exception as exc:
                    self.logger.debug("Navigate to %s warning: %s", XHS_NOTE_MANAGER_URL, exc)

                for raw_payload in captured_posted:
                    for rec in self.parse_posted_notes_payload(
                        raw_payload,
                        account=account,
                        fetched_at=fetched_at,
                    ):
                        key = rec.video_id or rec.title
                        if key not in records_by_id:
                            records_by_id[key] = rec
                            ordered_records.append(rec)

            # 3. Clean DOM Scraping Fallback when XHR interception yielded nothing
            if not ordered_records:
                ordered_records = await self._scrape_analytics_dom(
                    page,
                    account=account,
                    fetched_at=fetched_at,
                    limit=limit,
                )

            return ordered_records[:limit]
        finally:
            if callable(remove_fn):
                try:
                    remove_fn("response", _on_response)
                except Exception:
                    pass

    @classmethod
    def parse_analyze_list_payload(
        cls,
        payload: dict[str, Any],
        *,
        account: str = "main",
        fetched_at: str = "",
    ) -> list[AnalyticsRecord]:
        """Parse /api/galaxy/creator/datacenter/note/analyze/list JSON into AnalyticsRecords."""
        data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
        if not isinstance(data, dict):
            return []
        note_infos = data.get("note_infos") or data.get("notes") or data.get("list") or []
        if not isinstance(note_infos, list):
            return []

        records: list[AnalyticsRecord] = []
        for item in note_infos:
            if not isinstance(item, dict):
                continue
            note_id = str(item.get("id") or item.get("note_id") or "").strip()
            title = str(item.get("title") or item.get("display_title") or item.get("desc") or "").strip()
            if not title and not note_id:
                continue

            read_val = item.get("read_count")
            if read_val is None:
                read_val = item.get("view_count")
            if read_val is None:
                read_val = item.get("views")
            if read_val is None:
                read_val = item.get("imp_count")

            completion = parse_cn_percent(item.get("full_view_rate") or item.get("completion_rate"))
            if completion is not None and 0.0 < completion <= 1.0:
                completion = round(completion * 100.0, 2)

            records.append(
                AnalyticsRecord(
                    platform="xiaohongshu",
                    account=account,
                    video_id=note_id,
                    title=title or note_id,
                    published_at=_format_epoch_ms(item.get("post_time") or item.get("create_time")),
                    plays=parse_cn_number(read_val),
                    likes=parse_cn_number(item.get("like_count") or item.get("likes")),
                    comments=parse_cn_number(item.get("comment_count") or item.get("comments")),
                    favorites=parse_cn_number(
                        item.get("fav_count") or item.get("collect_count") or item.get("collects")
                    ),
                    shares=parse_cn_number(item.get("share_count") or item.get("shares")),
                    new_followers=parse_cn_number(
                        item.get("increase_fans_count") or item.get("rise_fans_count")
                    ),
                    avg_watch_seconds=_parse_watch_seconds(
                        item.get("view_time_avg") or item.get("avg_view_time")
                    ),
                    completion_rate=completion,
                    url=XHS_EXPLORE_NOTE_URL.format(note_id=note_id) if note_id else "",
                    fetched_at=fetched_at,
                    raw=dict(item),
                )
            )
        return records

    @classmethod
    def parse_posted_notes_payload(
        cls,
        payload: dict[str, Any],
        *,
        account: str = "main",
        fetched_at: str = "",
    ) -> list[AnalyticsRecord]:
        """Parse /api/galaxy/creator/note/user/posted JSON into AnalyticsRecords."""
        data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
        if not isinstance(data, dict):
            return []
        notes = data.get("notes") or data.get("note_infos") or data.get("items") or []
        if not isinstance(notes, list):
            return []

        records: list[AnalyticsRecord] = []
        for item in notes:
            if not isinstance(item, dict):
                continue
            note_id = str(item.get("id") or item.get("note_id") or "").strip()
            title = str(
                item.get("display_title") or item.get("title") or item.get("desc") or ""
            ).strip()
            if not title and not note_id:
                continue

            records.append(
                AnalyticsRecord(
                    platform="xiaohongshu",
                    account=account,
                    video_id=note_id,
                    title=title or note_id,
                    published_at=_format_epoch_ms(
                        item.get("time") or item.get("post_time") or item.get("create_time")
                    ),
                    plays=parse_cn_number(
                        item.get("view_count")
                        or item.get("views")
                        or item.get("read_count")
                        or item.get("imp_count")
                    ),
                    likes=parse_cn_number(
                        item.get("likes") or item.get("like_count") or item.get("liked_count")
                    ),
                    comments=parse_cn_number(item.get("comments") or item.get("comment_count")),
                    favorites=parse_cn_number(
                        item.get("collects")
                        or item.get("collected_count")
                        or item.get("fav_count")
                        or item.get("collect_count")
                    ),
                    shares=parse_cn_number(item.get("shares") or item.get("share_count")),
                    new_followers=parse_cn_number(
                        item.get("increase_fans_count") or item.get("new_followers")
                    ),
                    avg_watch_seconds=_parse_watch_seconds(
                        item.get("view_time_avg") or item.get("avg_view_time")
                    ),
                    url=XHS_EXPLORE_NOTE_URL.format(note_id=note_id) if note_id else "",
                    fetched_at=fetched_at,
                    raw=dict(item),
                )
            )
        return records

    async def _scrape_analytics_dom(
        self,
        page: Any,
        *,
        account: str,
        fetched_at: str,
        limit: int,
    ) -> list[AnalyticsRecord]:
        """Fallback DOM scraper for Xiaohongshu data-analysis table or note-manager cards."""
        evaluate_fn = getattr(page, "evaluate", None)
        if not callable(evaluate_fn):
            return []

        try:
            raw_rows = await evaluate_fn(
                """() => {
                    const rows = [];
                    const trList = document.querySelectorAll('table tbody tr, .d-table tbody tr');
                    for (const tr of trList) {
                        const cells = Array.from(tr.querySelectorAll('td')).map(td => (td.innerText || '').trim());
                        if (cells.length >= 4) {
                            const link = tr.querySelector('a[href]');
                            rows.push({
                                kind: 'table',
                                href: link ? link.getAttribute('href') || '' : '',
                                note_id: tr.getAttribute('data-note-id') || tr.getAttribute('data-id') || '',
                                cells,
                            });
                        }
                    }
                    if (rows.length > 0) return rows;

                    const cards = document.querySelectorAll('.note-item, .note-card, [class*="note-row"]');
                    for (const card of cards) {
                        const titleEl = card.querySelector('.title, [class*="title"]');
                        const timeEl = card.querySelector('.time, [class*="time"], [class*="date"]');
                        const link = card.querySelector('a[href]');
                        const stats = Array.from(card.querySelectorAll('[class*="count"], [class*="num"], .icon-list span'))
                            .map(el => (el.innerText || '').trim())
                            .filter(Boolean);
                        rows.push({
                            kind: 'card',
                            href: link ? link.getAttribute('href') || '' : '',
                            note_id: card.getAttribute('data-note-id') || card.getAttribute('data-id') || '',
                            title: titleEl ? (titleEl.innerText || '').trim() : (card.innerText || '').split('\\n')[0].trim(),
                            published_at: timeEl ? (timeEl.innerText || '').trim() : '',
                            stats,
                            text: (card.innerText || '').trim(),
                        });
                    }
                    return rows;
                }"""
            )
        except Exception as exc:
            self.logger.debug("DOM analytics fallback evaluate failed: %s", exc)
            return []

        if not isinstance(raw_rows, list):
            return []

        records: list[AnalyticsRecord] = []
        for row in raw_rows:
            if not isinstance(row, dict):
                continue
            note_id = str(row.get("note_id") or "").strip() or (
                _extract_note_id_from_url(str(row.get("href") or "")) or ""
            )

            if row.get("kind") == "table":
                cells = row.get("cells") or []
                if not isinstance(cells, list) or len(cells) < 4:
                    continue
                first_lines = [ln.strip() for ln in str(cells[0]).splitlines() if ln.strip()]
                title = first_lines[0] if first_lines else str(cells[0]).strip()
                published_at = first_lines[1] if len(first_lines) > 1 else ""
                # Typical Xiaohongshu data-analysis columns:
                # [0] 笔记信息, [1] 曝光, [2] 观看, [3] 封面点击率, [4] 点赞, [5] 评论, [6] 收藏, [7] 涨粉, [8] 分享, [9] 人均观看时长
                if len(cells) >= 9:
                    plays = parse_cn_number(cells[2])
                    likes = parse_cn_number(cells[4])
                    comments = parse_cn_number(cells[5])
                    favorites = parse_cn_number(cells[6])
                    new_followers = parse_cn_number(cells[7])
                    shares = parse_cn_number(cells[8])
                    avg_watch = _parse_watch_seconds(cells[9]) if len(cells) > 9 else None
                else:
                    plays = parse_cn_number(cells[1])
                    likes = parse_cn_number(cells[2])
                    comments = parse_cn_number(cells[3])
                    favorites = parse_cn_number(cells[4]) if len(cells) > 4 else 0
                    shares = parse_cn_number(cells[5]) if len(cells) > 5 else 0
                    new_followers = parse_cn_number(cells[6]) if len(cells) > 6 else 0
                    avg_watch = _parse_watch_seconds(cells[7]) if len(cells) > 7 else None

                records.append(
                    AnalyticsRecord(
                        platform="xiaohongshu",
                        account=account,
                        video_id=note_id,
                        title=title or note_id,
                        published_at=published_at,
                        plays=plays,
                        likes=likes,
                        comments=comments,
                        favorites=favorites,
                        shares=shares,
                        new_followers=new_followers,
                        avg_watch_seconds=avg_watch,
                        url=XHS_EXPLORE_NOTE_URL.format(note_id=note_id) if note_id else "",
                        fetched_at=fetched_at,
                        raw=dict(row),
                    )
                )
            else:
                title = str(row.get("title") or "").strip()
                stats = row.get("stats") or []
                if not title and not note_id:
                    continue
                records.append(
                    AnalyticsRecord(
                        platform="xiaohongshu",
                        account=account,
                        video_id=note_id,
                        title=title or note_id,
                        published_at=str(row.get("published_at") or ""),
                        plays=parse_cn_number(stats[0]) if len(stats) > 0 else 0,
                        likes=parse_cn_number(stats[1]) if len(stats) > 1 else 0,
                        comments=parse_cn_number(stats[2]) if len(stats) > 2 else 0,
                        favorites=parse_cn_number(stats[3]) if len(stats) > 3 else 0,
                        shares=parse_cn_number(stats[4]) if len(stats) > 4 else 0,
                        url=XHS_EXPLORE_NOTE_URL.format(note_id=note_id) if note_id else "",
                        fetched_at=fetched_at,
                        raw=dict(row),
                    )
                )

            if len(records) >= limit:
                break

        return records

    # ------------------------------------------------------------------
    # Comments & Top-Comment Pinning
    # ------------------------------------------------------------------

    async def list_comments(
        self,
        video_id: str,
        account: str = "main",
        limit: int = 20,
    ) -> list[CommentItem]:
        """List comments for a Xiaohongshu note via Creator Comment Manager or note detail page."""
        note_id = video_id.strip()
        page = await self.browser_manager.get_or_open_page(
            account=account,
            url_substring="creator.xiaohongshu.com",
            open_url=None,
        )

        captured_payloads: list[dict[str, Any]] = []
        pending_tasks: set[asyncio.Task[Any]] = set()

        async def _consume(response: Any) -> None:
            try:
                url = str(getattr(response, "url", "") or "")
                if not any(marker in url for marker in XHS_API_COMMENT_MARKERS):
                    return
                data = await response.json()
                if isinstance(data, dict):
                    captured_payloads.append(data)
            except Exception:
                pass

        def _on_response(response: Any) -> None:
            task = asyncio.create_task(_consume(response))
            pending_tasks.add(task)
            task.add_done_callback(pending_tasks.discard)

        on_fn = getattr(page, "on", None)
        remove_fn = getattr(page, "remove_listener", None)
        if callable(on_fn):
            try:
                on_fn("response", _on_response)
            except Exception:
                pass

        try:
            # 1. Try Creator Comment Management page first
            try:
                await page.goto(
                    XHS_COMMENT_MANAGER_URL,
                    wait_until="domcontentloaded",
                    timeout=self.config.default_timeout_ms,
                )
            except Exception as exc:
                self.logger.debug("Open creator comment manager warning: %s", exc)

            await self._safe_wait(page, 2000)
            if pending_tasks:
                await asyncio.gather(*list(pending_tasks), return_exceptions=True)

            comments = self._collect_comments_from_payloads(captured_payloads, video_id=note_id, limit=limit)

            # 2. Fallback to note detail page /explore/{note_id} when note_id provided
            if not comments and note_id:
                try:
                    await page.goto(
                        XHS_EXPLORE_NOTE_URL.format(note_id=note_id),
                        wait_until="domcontentloaded",
                        timeout=self.config.default_timeout_ms,
                    )
                    await self._safe_wait(page, 2000)
                    if pending_tasks:
                        await asyncio.gather(*list(pending_tasks), return_exceptions=True)
                except Exception as exc:
                    self.logger.debug("Open explore page for comments warning: %s", exc)

                comments = self._collect_comments_from_payloads(
                    captured_payloads,
                    video_id=note_id,
                    limit=limit,
                )

            # 3. DOM scraping fallback
            if not comments:
                comments = await self._scrape_comments_dom(page, video_id=note_id, limit=limit)

            return comments[:limit]
        finally:
            if callable(remove_fn):
                try:
                    remove_fn("response", _on_response)
                except Exception:
                    pass

    @classmethod
    def parse_comments_payload(
        cls,
        payload: dict[str, Any],
        *,
        video_id: str = "",
    ) -> list[CommentItem]:
        """Parse Xiaohongshu creator or web comment JSON payloads into CommentItem objects."""
        data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
        if not isinstance(data, dict):
            return []

        raw_list = (
            data.get("comments")
            or data.get("comment_list")
            or data.get("items")
            or data.get("list")
            or []
        )
        if not isinstance(raw_list, list):
            return []

        items: list[CommentItem] = []
        for entry in raw_list:
            if not isinstance(entry, dict):
                continue
            item_note_id = str(
                entry.get("note_id")
                or (entry.get("note_info") or {}).get("id")
                or video_id
                or ""
            ).strip()
            if video_id and item_note_id and item_note_id != video_id:
                continue

            user_info = entry.get("user_info") or entry.get("user") or {}
            author = str(
                (user_info.get("nickname") if isinstance(user_info, dict) else "")
                or entry.get("author")
                or entry.get("nickname")
                or ""
            ).strip()
            content = str(entry.get("content") or entry.get("text") or "").strip()
            if not content:
                continue

            comment_id = str(entry.get("id") or entry.get("comment_id") or "").strip()
            is_pinned = bool(
                entry.get("is_top")
                or entry.get("is_pinned")
                or entry.get("top")
                or ("置顶" in str(entry.get("show_tags") or ""))
            )
            items.append(
                CommentItem(
                    platform="xiaohongshu",
                    video_id=item_note_id or video_id,
                    comment_id=comment_id,
                    author=author,
                    content=content,
                    likes=parse_cn_number(entry.get("like_count") or entry.get("likes")),
                    created_at=_format_epoch_ms(
                        entry.get("create_time") or entry.get("time") or entry.get("created_at")
                    ),
                    is_pinned=is_pinned,
                    reply_count=parse_cn_number(
                        entry.get("sub_comment_count") or entry.get("reply_count")
                    ),
                )
            )
        return items

    def _collect_comments_from_payloads(
        self,
        payloads: list[dict[str, Any]],
        *,
        video_id: str,
        limit: int,
    ) -> list[CommentItem]:
        seen: set[str] = set()
        results: list[CommentItem] = []
        for payload in payloads:
            for item in self.parse_comments_payload(payload, video_id=video_id):
                key = item.comment_id or f"{item.author}:{item.content}"
                if key in seen:
                    continue
                seen.add(key)
                results.append(item)
                if len(results) >= limit:
                    return results
        return results

    async def _scrape_comments_dom(
        self,
        page: Any,
        *,
        video_id: str,
        limit: int,
    ) -> list[CommentItem]:
        evaluate_fn = getattr(page, "evaluate", None)
        if not callable(evaluate_fn):
            return []
        try:
            raw_items = await evaluate_fn(
                """() => {
                    const out = [];
                    const nodes = document.querySelectorAll(
                        '.comments-container .comment-item, .comment-list .comment-item, [class*="comment-item"]'
                    );
                    for (const el of nodes) {
                        const rawId = el.getAttribute('id') || el.getAttribute('data-comment-id') || '';
                        const commentId = rawId.replace(/^comment-/, '');
                        const authorEl = el.querySelector('.author-wrapper .name, .author, [class*="nickname"], [class*="author"]');
                        const textEl = el.querySelector('.content .note-text, .content, [class*="comment-content"]');
                        const likeEl = el.querySelector('.like-wrapper .count, [class*="like"] .count');
                        const timeEl = el.querySelector('.date, .time, [class*="time"]');
                        const content = textEl ? (textEl.innerText || '').trim() : '';
                        if (!content) continue;
                        const fullText = el.innerText || '';
                        out.push({
                            comment_id: commentId,
                            author: authorEl ? (authorEl.innerText || '').trim() : '',
                            content,
                            likes: likeEl ? (likeEl.innerText || '').trim() : '0',
                            created_at: timeEl ? (timeEl.innerText || '').trim() : '',
                            is_pinned: fullText.includes('置顶'),
                        });
                    }
                    return out;
                }"""
            )
        except Exception:
            return []

        if not isinstance(raw_items, list):
            return []

        comments: list[CommentItem] = []
        for entry in raw_items[:limit]:
            if not isinstance(entry, dict):
                continue
            comments.append(
                CommentItem(
                    platform="xiaohongshu",
                    video_id=video_id,
                    comment_id=str(entry.get("comment_id") or ""),
                    author=str(entry.get("author") or ""),
                    content=str(entry.get("content") or ""),
                    likes=parse_cn_number(entry.get("likes")),
                    created_at=str(entry.get("created_at") or ""),
                    is_pinned=bool(entry.get("is_pinned")),
                )
            )
        return comments

    async def post_comment(
        self,
        video_id: str,
        text: str,
        pin: bool = False,
        account: str = "main",
    ) -> dict[str, Any]:
        """Post a comment under a Xiaohongshu note and optionally pin it to top (置顶)."""
        note_id = video_id.strip()
        comment_text = text.strip()
        if not note_id or not comment_text:
            return {
                "ok": False,
                "platform": self.platform,
                "account": account,
                "video_id": note_id,
                "pinned": False,
                "message": "video_id 与评论内容均不能为空。",
            }

        note_url = XHS_EXPLORE_NOTE_URL.format(note_id=note_id)
        page = await self.browser_manager.get_or_open_page(
            account=account,
            url_substring="xiaohongshu.com",
            open_url=note_url,
        )
        await self._safe_wait(page, 1500)

        gate = await self._check_gate(page)
        if gate.get("status") != "ok":
            shot = await self._try_screenshot(page, f"xhs_comment_gate_{note_id}")
            return {
                "ok": False,
                "status": gate["status"],
                "platform": self.platform,
                "account": account,
                "video_id": note_id,
                "pinned": False,
                "screenshot_path": shot,
                "message": gate["reason"],
            }

        # Activate comment composer
        await safe_click(
            page,
            (
                "div.input-box div.content-edit span",
                "div.input-box div.content-edit",
                "p.content-input",
            ),
            timeout_ms=3000,
        )
        await self._safe_wait(page, 300)

        input_sel = await safe_fill_text(
            page,
            (
                "div.input-box div.content-edit p.content-input",
                "p.content-input",
                "textarea[placeholder*='评论']",
                "textarea.comment-input",
                "[contenteditable='true']",
            ),
            comment_text,
            clear=False,
            timeout_ms=4000,
        )
        if not input_sel:
            shot = await self._try_screenshot(page, f"xhs_comment_no_input_{note_id}")
            return {
                "ok": False,
                "platform": self.platform,
                "account": account,
                "video_id": note_id,
                "pinned": False,
                "screenshot_path": shot,
                "message": "未找到小红书评论输入框，该笔记可能不可访问或评论区未加载。",
            }

        await self._safe_wait(page, 300)
        submit_sel = await safe_click(
            page,
            (
                "div.engage-bar div.bottom button.submit",
                "button.submit",
                "button:has-text('发送')",
                "button:has-text('发布')",
            ),
            timeout_ms=4000,
        )
        if not submit_sel:
            shot = await self._try_screenshot(page, f"xhs_comment_no_submit_{note_id}")
            return {
                "ok": False,
                "platform": self.platform,
                "account": account,
                "video_id": note_id,
                "pinned": False,
                "screenshot_path": shot,
                "message": "已填入评论内容，但未找到提交按钮。",
            }

        await self._safe_wait(page, 1500)
        pinned = False
        if pin:
            pinned = await self._pin_comment_by_text(page, comment_text, account=account)

        shot = await self._try_screenshot(page, f"xhs_comment_{note_id}")
        return {
            "ok": True,
            "platform": self.platform,
            "account": account,
            "video_id": note_id,
            "text": comment_text,
            "pinned": pinned,
            "screenshot_path": shot,
            "message": (
                f"小红书评论发送成功{'并已置顶' if pinned else ('（置顶按钮未命中，请核对截图）' if pin else '')}。"
            ),
        }

    async def _pin_comment_by_text(self, page: Any, comment_text: str, *, account: str) -> bool:
        """Pin a posted comment on the note page or via Creator Comment Manager."""
        snippet = comment_text[:24]

        async def _try_pin_on_current_page() -> bool:
            try:
                item = page.locator(".comment-item, [class*='comment-item']").filter(has_text=snippet).first
                if await item.is_visible(timeout=2000):
                    # Try direct pin trigger inside comment item
                    direct_pin = item.locator("button:has-text('置顶'), span:has-text('置顶'), text=置顶").first
                    try:
                        if await direct_pin.is_visible(timeout=600):
                            await direct_pin.click(timeout=2000)
                            await self._safe_wait(page, 400)
                            await safe_click(
                                page,
                                ("button:has-text('确定')", "button:has-text('确认置顶')", "button:has-text('置顶')"),
                                timeout_ms=1500,
                            )
                            return True
                    except Exception:
                        pass

                    # Open '...' / more menu inside comment item then click '置顶'
                    more_btn = item.locator(".more, [class*='more'], [aria-label*='更多']").first
                    try:
                        if await more_btn.is_visible(timeout=600):
                            await more_btn.click(timeout=2000)
                            await self._safe_wait(page, 300)
                    except Exception:
                        pass
            except Exception:
                pass

            pin_sel = await safe_click(
                page,
                (
                    "button:has-text('置顶评论')",
                    "button:has-text('置顶')",
                    "li:has-text('置顶')",
                    "text=置顶",
                ),
                timeout_ms=1500,
            )
            if pin_sel:
                await self._safe_wait(page, 400)
                await safe_click(
                    page,
                    ("div.d-modal button:has-text('确定')", "button:has-text('确定')"),
                    timeout_ms=1500,
                )
                return True
            return False

        if await _try_pin_on_current_page():
            return True

        # Fallback: Creator Center comment management page
        try:
            creator_page = await self.browser_manager.get_or_open_page(
                account=account,
                url_substring="creator.xiaohongshu.com/creator/comment",
                open_url=XHS_COMMENT_MANAGER_URL,
            )
            await self._safe_wait(creator_page, 1800)
            row = creator_page.locator("tr, .comment-item, [class*='comment-row']").filter(
                has_text=snippet
            ).first
            if await row.is_visible(timeout=2500):
                pin_btn = row.locator("button:has-text('置顶'), span:has-text('置顶'), text=置顶").first
                if await pin_btn.is_visible(timeout=1000):
                    await pin_btn.click(timeout=2000)
                    await self._safe_wait(creator_page, 400)
                    await safe_click(
                        creator_page,
                        ("div.d-modal button:has-text('确定')", "button:has-text('确定')"),
                        timeout_ms=1500,
                    )
                    return True
        except Exception as exc:
            self.logger.debug("Creator comment manager pin fallback failed: %s", exc)

        return False

    async def reply_comment(
        self,
        video_id: str,
        comment_id: str,
        text: str,
        account: str = "main",
    ) -> dict[str, Any]:
        """Reply to a specific audience comment by comment_id."""
        note_id = video_id.strip()
        target_comment_id = comment_id.strip()
        reply_text = text.strip()
        if not target_comment_id or not reply_text:
            return {
                "ok": False,
                "platform": self.platform,
                "account": account,
                "video_id": note_id,
                "comment_id": target_comment_id,
                "message": "comment_id 与回复内容均不能为空。",
            }

        target_url = (
            XHS_EXPLORE_NOTE_URL.format(note_id=note_id) if note_id else XHS_COMMENT_MANAGER_URL
        )
        page = await self.browser_manager.get_or_open_page(
            account=account,
            url_substring="xiaohongshu.com",
            open_url=target_url,
        )
        await self._safe_wait(page, 1500)

        gate = await self._check_gate(page)
        if gate.get("status") != "ok":
            shot = await self._try_screenshot(page, f"xhs_reply_gate_{target_comment_id}")
            return {
                "ok": False,
                "status": gate["status"],
                "platform": self.platform,
                "account": account,
                "video_id": note_id,
                "comment_id": target_comment_id,
                "screenshot_path": shot,
                "message": gate["reason"],
            }

        # Locate comment node and its reply button via combined single-wait locators
        reply_clicked = False
        item_hit = await find_first_locator(
            page,
            (
                f"#comment-{target_comment_id}",
                f"[data-comment-id='{target_comment_id}']",
                f"[id*='{target_comment_id}']",
            ),
            timeout_ms=3000,
            state="visible",
        )
        if item_hit is not None:
            btn_hit = await find_first_locator(
                item_hit[0],
                (
                    ".right .interactions .reply",
                    ".action-reply",
                    "button:has-text('回复')",
                    "span:has-text('回复')",
                    "text=回复",
                ),
                timeout_ms=1500,
                state="visible",
            )
            if btn_hit is not None:
                try:
                    await btn_hit[0].click(timeout=2000)
                    reply_clicked = True
                except Exception:
                    pass

        if not reply_clicked:
            # Generic creator comment manager reply button fallback
            reply_sel = await safe_click(
                page,
                (".action-reply", "button:has-text('回复')", ".right .interactions .reply"),
                timeout_ms=2500,
            )
            reply_clicked = reply_sel is not None

        if not reply_clicked:
            shot = await self._try_screenshot(page, f"xhs_reply_not_found_{target_comment_id}")
            return {
                "ok": False,
                "platform": self.platform,
                "account": account,
                "video_id": note_id,
                "comment_id": target_comment_id,
                "screenshot_path": shot,
                "message": f"未定位到目标评论 {target_comment_id} 的回复按钮。",
            }

        await self._safe_wait(page, 400)
        input_sel = await safe_fill_text(
            page,
            (
                "div.input-box div.content-edit p.content-input",
                "textarea.comment-input",
                "textarea[placeholder*='回复']",
                "p.content-input",
                "[contenteditable='true']",
            ),
            reply_text,
            clear=False,
            timeout_ms=4000,
        )
        if not input_sel:
            shot = await self._try_screenshot(page, f"xhs_reply_no_input_{target_comment_id}")
            return {
                "ok": False,
                "platform": self.platform,
                "account": account,
                "video_id": note_id,
                "comment_id": target_comment_id,
                "screenshot_path": shot,
                "message": "已点击回复但未找到回复输入框。",
            }

        submit_sel = await safe_click(
            page,
            (
                "div.engage-bar div.bottom button.submit",
                "button.submit",
                "button:has-text('发送')",
                "button:has-text('回复')",
            ),
            timeout_ms=4000,
        )
        await self._safe_wait(page, 1200)
        shot = await self._try_screenshot(page, f"xhs_reply_{target_comment_id}")
        if not submit_sel:
            return {
                "ok": False,
                "platform": self.platform,
                "account": account,
                "video_id": note_id,
                "comment_id": target_comment_id,
                "screenshot_path": shot,
                "message": "已填写回复内容，但未找到发送按钮。",
            }

        return {
            "ok": True,
            "platform": self.platform,
            "account": account,
            "video_id": note_id,
            "comment_id": target_comment_id,
            "text": reply_text,
            "screenshot_path": shot,
            "message": f"已回复小红书评论 {target_comment_id}。",
        }


__all__ = ["XiaohongshuAdapter"]
