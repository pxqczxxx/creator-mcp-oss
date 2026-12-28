"""Pydantic v2 domain models and frozen contracts for creator-mcp."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

PlatformName = Literal["bilibili", "douyin", "xiaohongshu", "wechat_channels"]
ALL_PLATFORMS: tuple[PlatformName, ...] = (
    "bilibili",
    "douyin",
    "xiaohongshu",
    "wechat_channels",
)

PublishMode = Literal["review", "draft", "publish"]
PublishStatus = Literal[
    "ready_for_review",
    "draft_saved",
    "published",
    "skipped",
    "auth_required",
    "captcha_required",
    "error",
]


class ChapterItem(BaseModel):
    """Progress-bar / segmented chapter marker for long-form videos."""

    timestamp: str
    seconds: int
    title: str


class ValidationIssue(BaseModel):
    """Structured pre-publish validation issue."""

    level: Literal["error", "warning"]
    field: str
    message: str


class PublishPayload(BaseModel):
    """Unified multi-platform publishing payload."""

    platform: PlatformName
    account: str = "main"
    video_path: str | None = None
    image_paths: list[str] = Field(default_factory=list)
    cover_path: str | None = None
    cover_portrait_path: str | None = None
    title: str = ""
    short_title: str = ""
    description: str = ""
    tags: list[str] = Field(default_factory=list)
    collection: str | None = None
    partition: str | None = None
    chapters: list[ChapterItem] = Field(default_factory=list)
    pinned_comment: str | None = None
    is_original: bool = True
    schedule_at: str | None = None
    mode: PublishMode = "review"
    confirm_publish: bool = False
    upload_cover: bool = False
    wait_for_upload_complete: bool | None = None
    allow_image_note: bool = False
    force_long_video: bool = False
    duration_seconds: float | None = None
    series: str | None = None
    episode_id: str | None = None
    extra: dict[str, Any] = Field(default_factory=dict)

    @property
    def should_wait_upload_complete(self) -> bool:
        """Whether to block until 100% upload/transcode completion (False by default in review mode)."""
        if self.wait_for_upload_complete is not None:
            return bool(self.wait_for_upload_complete)
        return self.mode != "review"


class PublishResult(BaseModel):
    """Result returned by a platform adapter's publish() operation."""

    platform: PlatformName
    account: str
    status: PublishStatus
    message: str
    page_url: str | None = None
    screenshot_path: str | None = None
    video_id: str | None = None
    filled_fields: dict[str, Any] = Field(default_factory=dict)
    validation_issues: list[ValidationIssue] = Field(default_factory=list)
    dry_run: bool = False


class AnalyticsRecord(BaseModel):
    """Normalized creator analytics metrics for a single published work."""

    platform: PlatformName
    account: str
    video_id: str = ""
    title: str
    published_at: str = ""
    plays: int = 0
    likes: int = 0
    comments: int = 0
    favorites: int = 0
    shares: int = 0
    coins: int = 0
    hearts: int = 0
    new_followers: int = 0
    avg_watch_seconds: float | None = None
    completion_rate: float | None = None
    bounce_2s_rate: float | None = None
    url: str = ""
    fetched_at: str = ""
    raw: dict[str, Any] = Field(default_factory=dict)


class CommentItem(BaseModel):
    """Normalized audience comment entry."""

    platform: PlatformName
    video_id: str
    comment_id: str = ""
    author: str = ""
    content: str
    likes: int = 0
    created_at: str = ""
    is_pinned: bool = False
    reply_count: int = 0


class AccountProfile(BaseModel):
    """Browser & CDP configuration for a creator account."""

    name: str
    display_name: str
    cdp_port: int
    profile_dir: str
    browser_channel: str = "msedge"
    notes: str = ""


class EpisodePackage(BaseModel):
    """Structured multi-platform release bundle parsed from <studio_root>/releases/."""

    episode_id: str
    series: str
    title: str = ""
    video_path: str | None = None
    duration_seconds: float | None = None
    covers: dict[str, str] = Field(default_factory=dict)
    platform_payloads: dict[PlatformName, PublishPayload] = Field(default_factory=dict)
    chapters: list[ChapterItem] = Field(default_factory=list)
    pinned_comment: str | None = None
    source_files: dict[str, str] = Field(default_factory=dict)
    notes: list[str] = Field(default_factory=list)
