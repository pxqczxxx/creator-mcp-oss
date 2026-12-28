"""BrowserManager supporting both CDP attach and D-drive persistent Playwright contexts."""

from __future__ import annotations

import asyncio
import logging
import re
import shutil
import subprocess
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx

from creator_mcp.config import AppConfig
from creator_mcp.models import AccountProfile

if TYPE_CHECKING:
    from playwright.async_api import Browser, BrowserContext, Page, Playwright

    from creator_mcp.storage import CreatorStorage

logger = logging.getLogger("creator_mcp.browser")

DEFAULT_LOGIN_URL_KEYWORDS: tuple[str, ...] = (
    "login",
    "passport",
    "signin",
    "sign-in",
    "oauth",
    "sso",
    "qrcode",
)

DEFAULT_CAPTCHA_SELECTORS: tuple[str, ...] = (
    "iframe[src*='captcha']",
    "iframe[src*='verify']",
    "iframe[src*='geetest']",
    ".geetest_panel",
    ".secsdk-captcha-drag-wrapper",
    ".captcha-verify-container",
    "[class*='captcha-modal']",
    "[id*='captcha']",
    "text=请完成安全验证",
    "text=向右滑动完成拼图",
    "text=拖动下方滑块",
    "text=安全验证",
)

DEFAULT_LOGIN_SELECTORS: tuple[str, ...] = (
    "text=扫码登录",
    "text=微信扫码登录",
    "text=验证码登录",
    "text=立即登录",
    "text=请先登录",
    ".login-qrcode",
    "[class*='qrcode-login']",
)

DEFAULT_CREATOR_URLS: tuple[str, ...] = (
    "https://member.bilibili.com/platform/home",
    "https://creator.douyin.com/creator-micro/home",
    "https://creator.xiaohongshu.com/new/home",
    "https://channels.weixin.qq.com/platform",
)

WINDOWS_BROWSER_CANDIDATES: dict[str, tuple[str, ...]] = {
    "msedge": (
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    ),
    "chrome": (
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    ),
}


def find_browser_executable(channel: str = "msedge") -> str | None:
    """Locate the installed Edge or Chrome executable on Windows."""
    normalized = (channel or "msedge").lower()
    candidates = WINDOWS_BROWSER_CANDIDATES.get(normalized, ())
    for candidate in candidates:
        if Path(candidate).exists():
            return candidate
    for fallback_name in (normalized, "msedge", "chrome"):
        found = shutil.which(fallback_name)
        if found:
            return found
    for group in WINDOWS_BROWSER_CANDIDATES.values():
        for candidate in group:
            if Path(candidate).exists():
                return candidate
    return None


def _sanitize_filename(name: str) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", name.strip())
    cleaned = cleaned.strip("._ ")
    return cleaned or "screenshot"


class BrowserManager:
    """Manages per-account Playwright contexts via CDP attach or D-drive persistent profile."""

    def __init__(self, config: AppConfig, storage: CreatorStorage | None = None) -> None:
        self.config = config
        self.storage = storage
        self._playwright: Playwright | None = None
        self._cdp_browsers: dict[str, Browser] = {}
        self._contexts: dict[str, BrowserContext] = {}
        self._connection_modes: dict[str, str] = {}
        self._lock = asyncio.Lock()
        self._account_locks: dict[str, asyncio.Lock] = {}
        self._pending_page_urls: dict[int, str] = {}

    def _get_account_lock(self, account_name: str) -> asyncio.Lock:
        lock = self._account_locks.get(account_name)
        if lock is None:
            lock = asyncio.Lock()
            self._account_locks[account_name] = lock
        return lock

    def resolve_account(self, account: str | None = None) -> AccountProfile:
        """Resolve an account from SQLite storage first, falling back to AppConfig."""
        account_name = (account or self.config.default_account).strip() or self.config.default_account
        if self.storage is not None:
            stored = self.storage.get_account(account_name)
            if stored is not None:
                return stored
        return self.config.get_account(account_name)

    def get_connection_mode(self, account: str | None = None) -> str | None:
        """Return 'cdp', 'persistent', or None if not currently connected."""
        profile = self.resolve_account(account)
        return self._connection_modes.get(profile.name)

    async def _ensure_playwright(self) -> Playwright:
        self.config.apply_env_defaults()
        async with self._lock:
            if self._playwright is None:
                from playwright.async_api import async_playwright

                self._playwright = await async_playwright().start()
            return self._playwright

    async def is_cdp_available(self, cdp_port: int, host: str = "127.0.0.1") -> bool:
        """Probe whether a Chromium/Edge CDP endpoint is listening on the given port."""
        url = f"http://{host}:{cdp_port}/json/version"
        try:
            async with httpx.AsyncClient(timeout=1.5) as client:
                resp = await client.get(url)
                return resp.status_code == 200 and "webSocketDebuggerUrl" in resp.text
        except Exception:
            return False

    def _is_context_alive(self, account_name: str) -> bool:
        ctx = self._contexts.get(account_name)
        if ctx is None:
            return False
        mode = self._connection_modes.get(account_name)
        if mode == "cdp":
            browser = self._cdp_browsers.get(account_name)
            return browser is not None and browser.is_connected()
        try:
            browser = getattr(ctx, "browser", None)
            if browser is not None and not browser.is_connected():
                return False
            _ = ctx.pages
            return True
        except Exception:
            return False

    async def _get_context_unlocked(
        self,
        profile: AccountProfile,
        headless: bool = False,
    ) -> BrowserContext:
        """Connect or reuse context for profile; caller MUST hold _get_account_lock(profile.name)."""
        alive = self._is_context_alive(profile.name)
        current_mode = self._connection_modes.get(profile.name)

        # Fast-path: live CDP context is already active — reuse immediately with zero extra probe.
        if alive and current_mode == "cdp":
            return self._contexts[profile.name]

        cdp_ready = await self.is_cdp_available(profile.cdp_port)
        if alive:
            # Preserve hotfix: if user launched CDP login browser while a persistent context was cached, switch to CDP.
            if not cdp_ready:
                return self._contexts[profile.name]
            old_ctx = self._contexts.pop(profile.name, None)
            self._connection_modes.pop(profile.name, None)
            if old_ctx is not None:
                try:
                    await old_ctx.close()
                except Exception:
                    pass

        # Clean stale cache entries before reconnecting.
        self._contexts.pop(profile.name, None)
        self._cdp_browsers.pop(profile.name, None)
        self._connection_modes.pop(profile.name, None)

        pw = await self._ensure_playwright()

        # Mode A: Preferred CDP Attach to user's already-running Edge/Chrome.
        if cdp_ready:
            cdp_url = f"http://127.0.0.1:{profile.cdp_port}"
            logger.info("Connecting account '%s' over CDP: %s", profile.name, cdp_url)
            browser = await pw.chromium.connect_over_cdp(cdp_url)
            context = browser.contexts[0] if browser.contexts else await browser.new_context()
            self._cdp_browsers[profile.name] = browser
            self._contexts[profile.name] = context
            self._connection_modes[profile.name] = "cdp"
            return context

        # Mode B: Persistent Context Launch stored strictly on D drive.
        profile_dir = Path(profile.profile_dir)
        profile_dir.mkdir(parents=True, exist_ok=True)
        launch_kwargs: dict[str, Any] = {
            "user_data_dir": str(profile_dir),
            "headless": headless,
            "viewport": {"width": 1440, "height": 900},
            "locale": "zh-CN",
            "args": ["--disable-blink-features=AutomationControlled"],
        }
        channel = (profile.browser_channel or self.config.browser_channel or "").strip()
        if channel in ("msedge", "chrome"):
            launch_kwargs["channel"] = channel

        try:
            logger.info(
                "Launching persistent context for '%s' (channel=%s, dir=%s)",
                profile.name,
                launch_kwargs.get("channel", "chromium"),
                profile_dir,
            )
            context = await pw.chromium.launch_persistent_context(**launch_kwargs)
        except Exception as exc:
            if "channel" not in launch_kwargs:
                raise
            logger.warning(
                "Failed launching channel=%s (%s); falling back to bundled Chromium on D drive",
                launch_kwargs["channel"],
                exc,
            )
            launch_kwargs.pop("channel", None)
            context = await pw.chromium.launch_persistent_context(**launch_kwargs)

        self._contexts[profile.name] = context
        self._connection_modes[profile.name] = "persistent"
        return context

    async def get_context(self, account: str = "main", headless: bool = False) -> BrowserContext:
        """Attach via CDP if port is open; otherwise launch a persistent D-drive context."""
        profile = self.resolve_account(account)
        async with self._get_account_lock(profile.name):
            return await self._get_context_unlocked(profile, headless=headless)

    async def get_or_open_page(
        self,
        account: str = "main",
        url_substring: str | None = None,
        open_url: str | None = None,
        wait_until: str = "domcontentloaded",
        timeout_ms: int | None = None,
    ) -> Page:
        """Safely reuse or open a tab per account (concurrency-safe for asyncio.gather across platforms)."""
        profile = self.resolve_account(account)
        timeout = timeout_ms or self.config.default_timeout_ms
        matched_page: Page | None = None
        needs_goto = False

        # Serialize context init + tab lookup/creation per account so concurrent platforms get distinct tabs cleanly,
        # then release the lock before page.goto() so all platforms navigate in parallel.
        async with self._get_account_lock(profile.name):
            context = await self._get_context_unlocked(profile)

            if url_substring:
                needle = url_substring.lower()
                for existing in list(context.pages):
                    try:
                        if existing.is_closed():
                            continue
                        existing_url = (existing.url or "").lower()
                        pending_url = self._pending_page_urls.get(id(existing), "").lower()
                        if needle in existing_url or (pending_url and needle in pending_url):
                            matched_page = existing
                            break
                    except Exception:
                        continue

            if matched_page is not None:
                page = matched_page
                if open_url:
                    target_base = open_url.split("?", 1)[0].rstrip("/")
                    current_base = (page.url or "").split("?", 1)[0].rstrip("/")
                    if target_base and target_base.lower() not in current_base.lower():
                        needs_goto = True
                        self._pending_page_urls[id(page)] = open_url
            else:
                page = await context.new_page()
                if open_url:
                    needs_goto = True
                    self._pending_page_urls[id(page)] = open_url
                elif url_substring:
                    self._pending_page_urls[id(page)] = url_substring

        if matched_page is not None:
            try:
                await page.bring_to_front()
            except Exception:
                pass

        if needs_goto and open_url:
            try:
                await page.goto(open_url, wait_until=wait_until, timeout=timeout)
            finally:
                self._pending_page_urls.pop(id(page), None)
        elif not needs_goto and matched_page is None:
            self._pending_page_urls.pop(id(page), None)

        return page

    async def extract_cookie_list(
        self,
        account: str = "main",
        domain: str | None = None,
    ) -> list[dict[str, Any]]:
        """Extract raw Playwright cookie dicts for an account, optionally filtered by domain."""
        context = await self.get_context(account)
        cookies = await context.cookies()
        if not domain:
            return [dict(c) for c in cookies]
        needle = domain.lstrip(".").lower()
        matched: list[dict[str, Any]] = []
        for cookie in cookies:
            cookie_domain = str(cookie.get("domain", "")).lstrip(".").lower()
            if cookie_domain == needle or cookie_domain.endswith("." + needle) or needle in cookie_domain:
                matched.append(dict(cookie))
        return matched

    async def extract_cookies(
        self,
        account: str = "main",
        domain: str | None = None,
    ) -> dict[str, str]:
        """Extract {name: value} cookie map for an account, optionally filtered by domain."""
        cookie_list = await self.extract_cookie_list(account=account, domain=domain)
        return {
            str(cookie["name"]): str(cookie["value"])
            for cookie in cookie_list
            if "name" in cookie and "value" in cookie
        }

    async def save_screenshot(
        self,
        page: Page,
        name: str,
        full_page: bool = False,
    ) -> str:
        """Capture a screenshot into <data_dir>/screenshots/."""
        self.config.screenshots_dir.mkdir(parents=True, exist_ok=True)
        raw_name = Path(name).name  # strip any directory traversal components
        if raw_name.lower().endswith(".png"):
            filename = _sanitize_filename(raw_name[:-4]) + ".png"
        else:
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            filename = f"{_sanitize_filename(raw_name)}_{stamp}.png"
        out_path = self.config.screenshots_dir / filename
        await page.screenshot(path=str(out_path), full_page=full_page)
        return str(out_path)

    async def detect_captcha_or_login(
        self,
        page: Page,
        login_selectors: Sequence[str] | None = None,
        captcha_selectors: Sequence[str] | None = None,
        login_url_keywords: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        """Passively detect CAPTCHA or login gates without ever bypassing them."""
        current_url = str(getattr(page, "url", "") or "")
        lower_url = current_url.lower()

        # 1. Check CAPTCHA selectors first (more specific than generic login screen).
        cap_checks = list(captcha_selectors or ()) + [
            s for s in DEFAULT_CAPTCHA_SELECTORS if not captcha_selectors or s not in captcha_selectors
        ]
        for selector in cap_checks:
            if await self._is_selector_visible(page, selector):
                return {
                    "status": "captcha_required",
                    "reason": f"检测到安全验证/滑块门禁 ({selector})，需人工在浏览器中完成验证。",
                    "matched_selector": selector,
                    "url": current_url,
                }

        # 2. Check login URL patterns.
        url_keywords = login_url_keywords if login_url_keywords is not None else DEFAULT_LOGIN_URL_KEYWORDS
        for keyword in url_keywords:
            if keyword.lower() in lower_url:
                return {
                    "status": "auth_required",
                    "reason": f"当前页面处于登录入口 ({current_url})，请人工扫码或登录。",
                    "matched_selector": None,
                    "url": current_url,
                }

        # 3. Check explicit login UI selectors.
        login_checks = list(login_selectors or ()) + [
            s for s in DEFAULT_LOGIN_SELECTORS if not login_selectors or s not in login_selectors
        ]
        for selector in login_checks:
            if await self._is_selector_visible(page, selector):
                return {
                    "status": "auth_required",
                    "reason": f"检测到未登录界面 ({selector})，请人工扫码或登录。",
                    "matched_selector": selector,
                    "url": current_url,
                }

        return {
            "status": "ok",
            "reason": "未检测到登录墙或验证码拦截。",
            "matched_selector": None,
            "url": current_url,
        }

    @staticmethod
    async def _is_selector_visible(page: Any, selector: str) -> bool:
        try:
            locator = page.locator(selector).first
            return bool(await locator.is_visible(timeout=350))
        except Exception:
            return False

    def launch_browser_cdp(
        self,
        account: str = "main",
        start_urls: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        """Launch Edge/Chrome with remote debugging enabled and a D-drive profile."""
        profile = self.resolve_account(account)
        profile_dir = Path(profile.profile_dir)
        profile_dir.mkdir(parents=True, exist_ok=True)
        cdp_url = f"http://127.0.0.1:{profile.cdp_port}"

        # Quick sync check if CDP is already running.
        try:
            resp = httpx.get(f"{cdp_url}/json/version", timeout=1.0)
            if resp.status_code == 200 and "webSocketDebuggerUrl" in resp.text:
                return {
                    "launched": False,
                    "already_running": True,
                    "account": profile.name,
                    "cdp_port": profile.cdp_port,
                    "cdp_url": cdp_url,
                    "profile_dir": str(profile_dir),
                    "message": f"浏览器已在 CDP 端口 {profile.cdp_port} 运行，可直接复用。",
                }
        except Exception:
            pass

        executable = find_browser_executable(profile.browser_channel)
        if not executable:
            return {
                "launched": False,
                "already_running": False,
                "account": profile.name,
                "cdp_port": profile.cdp_port,
                "cdp_url": cdp_url,
                "profile_dir": str(profile_dir),
                "message": "未找到本机 Edge 或 Chrome 可执行文件，请检查安装路径。",
            }

        self._contexts.pop(profile.name, None)
        self._cdp_browsers.pop(profile.name, None)
        self._connection_modes.pop(profile.name, None)

        urls = list(start_urls) if start_urls is not None else list(DEFAULT_CREATOR_URLS)
        cmd = [
            executable,
            f"--remote-debugging-port={profile.cdp_port}",
            f"--user-data-dir={profile_dir}",
            "--no-first-run",
            "--no-default-browser-check",
            *urls,
        ]
        creationflags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(
            subprocess, "CREATE_NEW_PROCESS_GROUP", 0
        )
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=creationflags,
        )
        return {
            "launched": True,
            "already_running": False,
            "pid": proc.pid,
            "account": profile.name,
            "cdp_port": profile.cdp_port,
            "cdp_url": cdp_url,
            "profile_dir": str(profile_dir),
            "executable": executable,
            "opened_urls": urls,
            "message": f"已启动 {Path(executable).name} (CDP 端口 {profile.cdp_port})，请在打开的窗口中完成各平台扫码登录。",
        }

    async def close(self, account: str | None = None) -> None:
        """Close managed persistent contexts or disconnect CDP clients cleanly."""
        targets = [account] if account else list(self._contexts.keys())
        for name in targets:
            async with self._get_account_lock(name):
                mode = self._connection_modes.pop(name, None)
                ctx = self._contexts.pop(name, None)
                browser = self._cdp_browsers.pop(name, None)
                try:
                    if mode == "persistent" and ctx is not None:
                        await ctx.close()
                    elif mode == "cdp" and browser is not None:
                        await browser.close()
                except Exception as exc:
                    logger.debug("Error closing browser handle for %s: %s", name, exc)

        if account is None:
            async with self._lock:
                self._pending_page_urls.clear()
                if self._playwright is not None:
                    try:
                        await self._playwright.stop()
                    except Exception:
                        pass
                    self._playwright = None
