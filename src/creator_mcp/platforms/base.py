"""Abstract BasePlatformAdapter and shared DOM/parsing utilities."""

from __future__ import annotations

import asyncio
import ctypes
import logging
import re
import subprocess
from abc import ABC, abstractmethod
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from creator_mcp.browser import BrowserManager
from creator_mcp.config import AppConfig
from creator_mcp.models import (
    AnalyticsRecord,
    CommentItem,
    PlatformName,
    PublishPayload,
    PublishResult,
    ValidationIssue,
)

EPISODE_LEAK_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?<![A-Za-z0-9])EP\.?\s*\d+(?!\d)", re.IGNORECASE),
    re.compile(r"第\s*\d+\s*[期集话]"),
    re.compile(r"长片\s*\d+"),
    re.compile(r"(上一期|下一期|上期|下期)"),
)


def parse_cn_number(text: str | int | float | None) -> int:
    """Parse Chinese/formatted numeric strings such as '1.2万', '6,267', '+22', '-' into int."""
    if text is None:
        return 0
    if isinstance(text, bool):
        return int(text)
    if isinstance(text, (int, float)):
        return int(round(text))

    cleaned = str(text).strip()
    if not cleaned or cleaned in {"-", "--", "—", "——", "N/A", "n/a", "暂无"}:
        return 0

    cleaned = cleaned.replace(",", "").replace("，", "").replace(" ", "").replace("+", "")
    match = re.search(r"(-?\d+(?:\.\d+)?)\s*(亿|万|[wWkK千])?", cleaned)
    if not match:
        return 0

    num = float(match.group(1))
    unit = (match.group(2) or "").lower()
    multiplier = 1.0
    if unit == "亿":
        multiplier = 100_000_000.0
    elif unit in {"万", "w"}:
        multiplier = 10_000.0
    elif unit in {"千", "k"}:
        multiplier = 1_000.0
    return int(round(num * multiplier))


def parse_cn_percent(text: str | int | float | None) -> float | None:
    """Parse percentage text like '34.54%' into float (34.54), or None if unavailable."""
    if text is None:
        return None
    if isinstance(text, (int, float)):
        return float(text)
    cleaned = str(text).strip()
    if not cleaned or cleaned in {"-", "--", "—", "N/A", "n/a"}:
        return None
    match = re.search(r"(-?\d+(?:\.\d+)?)\s*%?", cleaned)
    if not match:
        return None
    return float(match.group(1))


def format_hashtags(
    tags: Sequence[str],
    max_count: int = 10,
    trailing_space: bool = True,
) -> str:
    """Format clean deduplicated hashtags. Douyin requires trailing_space=True after every #tag."""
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
        cleaned.append(f"#{tag}")
        if len(cleaned) >= max_count:
            break
    if not cleaned:
        return ""
    joined = " ".join(cleaned)
    return f"{joined} " if trailing_space else joined


def check_zero_episode_number_rule(
    text: str,
    field: str = "title",
    series: str | None = None,
) -> list[ValidationIssue]:
    """Warn if a public title leaks episode numbers (violating the zero-episode-number iron rule)."""
    if not text:
        return []
    issues: list[ValidationIssue] = []
    for pattern in EPISODE_LEAK_PATTERNS:
        match = pattern.search(text)
        if match:
            series_hint = f"（系列: {series}）" if series else ""
            issues.append(
                ValidationIssue(
                    level="warning",
                    field=field,
                    message=(
                        f"零期号铁律提醒{series_hint}：对外标题疑似暴露期号/顺序 '{match.group(0)}'，"
                        "建议去掉期号以便热点与存量乱序发布。"
                    ),
                )
            )
            break
    return issues


def enforce_publish_safety(payload: PublishPayload) -> list[ValidationIssue]:
    """Enforce default review safety: mode='publish' requires confirm_publish=True."""
    if payload.mode == "publish" and not payload.confirm_publish:
        return [
            ValidationIssue(
                level="error",
                field="confirm_publish",
                message=(
                    "安全门禁拦截：mode='publish' 必须显式传入 confirm_publish=True 才允许最终发布；"
                    "默认请使用 mode='review'（上传填表后截图暂停，人工确认后发布）。"
                ),
            )
        ]
    return []


def copy_to_clipboard(text: str) -> bool:
    """Best-effort, non-blocking helper to copy text (e.g. cover path) to the Windows clipboard.

    Never raises and must NOT be called during dry_run=True.
    """
    if not text:
        return False
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)

    # Fast path (~20ms): clip.exe using active Windows console code page (falls back if unrepresentable).
    try:
        encoding = "mbcs"
        try:
            cp = int(ctypes.windll.kernel32.GetConsoleOutputCP())
            if cp == 65001:
                encoding = "utf-8"
            elif cp > 0:
                encoding = f"cp{cp}"
        except Exception:
            pass
        encoded = text.encode(encoding)
        proc = subprocess.run(
            ["clip.exe"],
            input=encoded,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=2.0,
            check=False,
            creationflags=creationflags,
        )
        if proc.returncode == 0:
            return True
    except Exception:
        pass

    # Fallback: PowerShell Set-Clipboard with explicit UTF-8 input encoding for full Unicode fidelity.
    try:
        proc = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-Command",
                "[Console]::InputEncoding = [Text.UTF8Encoding]::new($false); "
                "Set-Clipboard -Value ([Console]::In.ReadToEnd())",
            ],
            input=text.encode("utf-8"),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=3.0,
            check=False,
            creationflags=creationflags,
        )
        return proc.returncode == 0
    except Exception:
        return False


def _narrow_for_state(locator: Any, state: str) -> Any:
    """For state='visible', narrow Playwright locators to visible nodes so hidden DOM duplicates never block .first."""
    if state == "visible" and hasattr(locator, "filter"):
        try:
            return locator.filter(visible=True)
        except TypeError:
            return locator
    return locator


async def _instant_probe_selector(scope: Any, selector: str, state: str) -> Any | None:
    """Instant non-waiting check whether a selector already satisfies state ('visible' or 'attached')."""
    try:
        candidate = _narrow_for_state(scope.locator(selector), state).first
        if state == "attached":
            if await candidate.count() > 0:
                return candidate
            return None
        if await candidate.count() > 0 and await candidate.is_visible():
            return candidate
    except Exception:
        return None
    return None


async def find_first_locator(
    scope: Any,
    selectors: Sequence[str],
    *,
    timeout_ms: int = 5000,
    state: str = "visible",
) -> tuple[Any, str] | None:
    """Wait ONCE across all candidate selectors using Playwright .or_() (never N serial timeouts).

    Returns ``(matched_locator, matched_selector)`` or ``None`` if no selector matches within
    ``timeout_ms``. Gracefully falls back to instant priority probe + concurrent race when a
    mock locator does not implement ``.or_()``.
    """
    clean_selectors = [s.strip() for s in selectors if s and s.strip()]
    if not clean_selectors:
        return None

    if len(clean_selectors) == 1:
        sel = clean_selectors[0]
        try:
            loc = _narrow_for_state(scope.locator(sel), state).first
            await loc.wait_for(state=state, timeout=timeout_ms)
            return loc, sel
        except Exception:
            return None

    first_loc = scope.locator(clean_selectors[0])
    if hasattr(first_loc, "or_"):
        combined = first_loc
        for sel in clean_selectors[1:]:
            combined = combined.or_(scope.locator(sel))
        combined_target = _narrow_for_state(combined, state).first
        try:
            await combined_target.wait_for(state=state, timeout=timeout_ms)
        except Exception:
            return None
        for sel in clean_selectors:
            hit = await _instant_probe_selector(scope, sel, state)
            if hit is not None:
                return hit, sel
        return combined_target, clean_selectors[0]

    # Fallback for mock locators without .or_(): priority instant probe first, then single concurrent wait.
    for sel in clean_selectors:
        hit = await _instant_probe_selector(scope, sel, state)
        if hit is not None:
            return hit, sel

    async def _wait_one(sel: str) -> tuple[Any, str]:
        loc = scope.locator(sel).first
        await loc.wait_for(state=state, timeout=timeout_ms)
        return loc, sel

    tasks = [asyncio.create_task(_wait_one(sel)) for sel in clean_selectors]
    pending = set(tasks)
    winner: tuple[Any, str] | None = None
    try:
        while pending:
            done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
            for finished in done:
                if finished.cancelled():
                    continue
                if finished.exception() is None:
                    winner = finished.result()
                    break
            if winner is not None:
                break
    finally:
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
    return winner


async def _fill_locator(
    page: Any,
    locator: Any,
    text: str,
    *,
    clear: bool = True,
    press_enter: bool = False,
) -> None:
    tag_name = ""
    is_editable = False
    try:
        tag_name = str(await locator.evaluate("el => el.tagName.toLowerCase()"))
        is_editable = bool(await locator.evaluate("el => Boolean(el.isContentEditable)"))
    except Exception:
        pass

    if is_editable and tag_name not in {"input", "textarea"}:
        await locator.click()
        if clear:
            try:
                await page.keyboard.press("Control+A")
                await page.keyboard.press("Backspace")
            except Exception:
                pass
        try:
            await locator.fill(text)
        except Exception:
            await page.keyboard.insert_text(text)
    else:
        if clear:
            await locator.fill("")
        await locator.fill(text)

    if press_enter:
        await locator.press("Enter")


async def safe_fill_text(
    page: Any,
    selectors: Sequence[str],
    text: str,
    *,
    clear: bool = True,
    press_enter: bool = False,
    timeout_ms: int = 5000,
) -> str | None:
    """Fill an input/textarea/contenteditable via ONE combined find_first_locator wait."""
    remaining = [s.strip() for s in selectors if s and s.strip()]
    wait_budget = timeout_ms
    while remaining:
        hit = await find_first_locator(page, remaining, timeout_ms=wait_budget, state="visible")
        if hit is None:
            return None
        locator, matched_selector = hit
        try:
            await _fill_locator(page, locator, text, clear=clear, press_enter=press_enter)
            return matched_selector
        except Exception:
            remaining = [s for s in remaining if s != matched_selector]
            wait_budget = min(wait_budget, 1000)
    return None


async def safe_click(
    page: Any,
    selectors: Sequence[str],
    *,
    timeout_ms: int = 5000,
    force: bool = False,
) -> str | None:
    """Click the first visible matching element via ONE combined find_first_locator wait."""
    remaining = [s.strip() for s in selectors if s and s.strip()]
    wait_budget = timeout_ms
    while remaining:
        hit = await find_first_locator(page, remaining, timeout_ms=wait_budget, state="visible")
        if hit is None:
            return None
        locator, matched_selector = hit
        try:
            await locator.click(force=force, timeout=timeout_ms)
            return matched_selector
        except Exception:
            remaining = [s for s in remaining if s != matched_selector]
            wait_budget = min(wait_budget, 1000)
    return None


async def set_input_files_cdp_safe(
    page: Any,
    locator: Any,
    files: str | list[str],
    *,
    timeout_ms: int = 10_000,
) -> None:
    """Set files on an <input type='file'>, falling back to raw CDP DOM.setFileInputFiles for >50MB over CDP."""
    file_list = [str(Path(files).resolve())] if isinstance(files, (str, Path)) else [str(Path(f).resolve()) for f in files]
    try:
        await locator.set_input_files(files, timeout=timeout_ms)
        return
    except Exception as exc:
        msg = str(exc).lower()
        if "50mb" not in msg and "co-located" not in msg:
            raise

    # Bypass Playwright's 50MB wire-transfer limit when attached to a local browser over CDP.
    marker = "__creator_mcp_cdp_upload_target__"
    await locator.evaluate("(el, m) => { el.setAttribute('data-cdp-upload', m); }", marker)
    cdp = await page.context.new_cdp_session(page)
    try:
        finder_js = f"""
        (() => {{
            const findInRoot = (root) => {{
                if (!root) return null;
                const direct = root.querySelector && root.querySelector('[data-cdp-upload="{marker}"]');
                if (direct) return direct;
                const all = root.querySelectorAll ? root.querySelectorAll('*') : [];
                for (const node of all) {{
                    if (node.shadowRoot) {{
                        const hit = findInRoot(node.shadowRoot);
                        if (hit) return hit;
                    }}
                    if (node.tagName === 'IFRAME') {{
                        try {{
                            const doc = node.contentDocument;
                            if (doc) {{
                                const hit = findInRoot(doc);
                                if (hit) return hit;
                            }}
                        }} catch (e) {{}}
                    }}
                }}
                return null;
            }};
            return findInRoot(document);
        }})()
        """
        eval_res = await cdp.send("Runtime.evaluate", {"expression": finder_js, "returnByValue": False})
        obj_id = (eval_res.get("result") or {}).get("objectId")
        if not obj_id:
            raise RuntimeError("CDP fallback could not locate tagged <input type='file'> element.")
        await cdp.send("DOM.setFileInputFiles", {"files": file_list, "objectId": obj_id})
    finally:
        try:
            await locator.evaluate("(el) => { el.removeAttribute('data-cdp-upload'); }")
        except Exception:
            pass
        try:
            await cdp.detach()
        except Exception:
            pass


async def safe_upload_file(
    page: Any,
    input_selectors: Sequence[str],
    file_path: str | Path | Sequence[str | Path],
    *,
    timeout_ms: int = 10_000,
) -> str | None:
    """Attach one or more local files via ONE combined wait + CDP-safe >50MB file injection."""
    if isinstance(file_path, (str, Path)):
        files: str | list[str] = str(file_path)
    else:
        files = [str(p) for p in file_path]

    remaining = [s.strip() for s in input_selectors if s and s.strip()]
    wait_budget = timeout_ms
    while remaining:
        hit = await find_first_locator(page, remaining, timeout_ms=wait_budget, state="attached")
        if hit is None:
            return None
        locator, matched_selector = hit
        try:
            await set_input_files_cdp_safe(page, locator, files, timeout_ms=timeout_ms)
            return matched_selector
        except Exception:
            remaining = [s for s in remaining if s != matched_selector]
            wait_budget = min(wait_budget, 1500)
    return None


class BasePlatformAdapter(ABC):
    """Abstract base adapter implemented by every platform module."""

    platform: PlatformName

    def __init__(self, browser_manager: BrowserManager, config: AppConfig) -> None:
        self.browser_manager = browser_manager
        self.config = config
        self.logger = logging.getLogger(
            f"creator_mcp.platforms.{getattr(self, 'platform', self.__class__.__name__)}"
        )

    def validate_payload(self, payload: PublishPayload) -> list[ValidationIssue]:
        """Run shared validation rules (publish safety + zero-episode-number warning)."""
        issues: list[ValidationIssue] = []
        issues.extend(enforce_publish_safety(payload))
        issues.extend(check_zero_episode_number_rule(payload.title, field="title", series=payload.series))
        if payload.short_title:
            issues.extend(
                check_zero_episode_number_rule(
                    payload.short_title,
                    field="short_title",
                    series=payload.series,
                )
            )
        return issues

    def check_publish_guard(self, payload: PublishPayload) -> PublishResult | None:
        """Return an immediate error PublishResult if unsafe publish is requested."""
        safety_issues = enforce_publish_safety(payload)
        if safety_issues:
            return PublishResult(
                platform=self.platform,
                account=payload.account,
                status="error",
                message=safety_issues[0].message,
                validation_issues=safety_issues,
                dry_run=False,
            )
        return None

    @abstractmethod
    async def check_login(self, account: str = "main") -> dict[str, Any]:
        """Verify whether the given account is currently authenticated on this platform."""

    @abstractmethod
    async def publish(self, payload: PublishPayload, dry_run: bool = False) -> PublishResult:
        """Upload & fill metadata (or dry-run validate) following mode='review'|'draft'|'publish'."""

    @abstractmethod
    async def fetch_analytics(
        self,
        account: str = "main",
        limit: int = 30,
    ) -> list[AnalyticsRecord]:
        """Fetch recent published works and performance metrics from creator center."""

    @abstractmethod
    async def list_comments(
        self,
        video_id: str,
        account: str = "main",
        limit: int = 20,
    ) -> list[CommentItem]:
        """List audience comments on a specific work."""

    @abstractmethod
    async def post_comment(
        self,
        video_id: str,
        text: str,
        pin: bool = False,
        account: str = "main",
    ) -> dict[str, Any]:
        """Post a comment under a work and optionally pin it to top."""

    @abstractmethod
    async def reply_comment(
        self,
        video_id: str,
        comment_id: str,
        text: str,
        account: str = "main",
    ) -> dict[str, Any]:
        """Reply to a specific audience comment."""
