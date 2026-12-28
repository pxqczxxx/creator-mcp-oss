"""Shared fixtures and reusable Playwright / BrowserManager mocks for creator-mcp tests."""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from creator_mcp.config import AppConfig
from creator_mcp.models import AccountProfile
from creator_mcp.storage import CreatorStorage


@pytest.fixture
def d_tmp_dir(tmp_path: Path) -> Iterator[Path]:
    """Return a clean, unique temporary directory for isolated test runs."""
    yield tmp_path


@pytest.fixture
def test_config(d_tmp_dir: Path) -> AppConfig:
    """Isolated AppConfig writing all runtime outputs under D-drive temp dir."""
    data_dir = d_tmp_dir / "data"
    profiles_dir = d_tmp_dir / "profiles"
    accounts = {
        "main": AccountProfile(
            name="main",
            display_name="深度解析 / 长片专栏",
            cdp_port=9322,
            profile_dir=str(profiles_dir / "main"),
            browser_channel="msedge",
            notes="主号测试配置",
        ),
        "secondary": AccountProfile(
            name="secondary",
            display_name="科普实验室",
            cdp_port=9323,
            profile_dir=str(profiles_dir / "secondary"),
            browser_channel="msedge",
            notes="副号测试配置",
        ),
    }
    cfg = AppConfig(
        project_root=d_tmp_dir,
        data_dir=data_dir,
        db_path=data_dir / "creator.db",
        screenshots_dir=data_dir / "screenshots",
        ledger_backups_dir=data_dir / "ledger_backups",
        profiles_dir=profiles_dir,
        accounts=accounts,
        default_timeout_ms=2000,
        upload_timeout_ms=5000,
    )
    cfg.ensure_directories()
    return cfg


@pytest.fixture
def test_storage(test_config: AppConfig) -> CreatorStorage:
    """Fresh SQLite CreatorStorage seeded with default accounts on D drive."""
    storage = CreatorStorage(test_config.db_path)
    storage.seed_default_accounts(test_config.accounts)
    return storage


@pytest.fixture
def sample_media_files(d_tmp_dir: Path) -> dict[str, str]:
    """Create lightweight placeholder video/cover/image files on D drive for mock tests."""
    video = d_tmp_dir / "sample_video.mp4"
    cover = d_tmp_dir / "sample_cover_16x9.png"
    cover_portrait = d_tmp_dir / "sample_cover_3x4.png"
    img1 = d_tmp_dir / "card_01.png"
    video.write_bytes(b"\x00\x00\x00\x18ftypmp42")
    cover.write_bytes(b"\x89PNG\r\n\x1a\n")
    cover_portrait.write_bytes(b"\x89PNG\r\n\x1a\n")
    img1.write_bytes(b"\x89PNG\r\n\x1a\n")
    return {
        "video": str(video),
        "cover": str(cover),
        "cover_portrait": str(cover_portrait),
        "image": str(img1),
    }


# ---------------------------------------------------------------------------
# Reusable Playwright Page / Locator / Keyboard / Response / BrowserManager Mocks
# ---------------------------------------------------------------------------


class MockKeyboard:
    """Records all keyboard interactions for verification."""

    def __init__(self) -> None:
        self.events: list[tuple[str, str]] = []

    async def press(self, key: str) -> None:
        self.events.append(("press", key))

    async def type(self, text: str, delay: int | None = None) -> None:
        self.events.append(("type", text))

    async def insert_text(self, text: str) -> None:
        self.events.append(("insert_text", text))


class MockMouse:
    """Records mouse operations."""

    def __init__(self) -> None:
        self.events: list[tuple[str, Any]] = []

    async def wheel(self, dx: float, dy: float) -> None:
        self.events.append(("wheel", (dx, dy)))

    async def move(self, x: float, y: float) -> None:
        self.events.append(("move", (x, y)))

    async def click(self, x: float, y: float) -> None:
        self.events.append(("click", (x, y)))


class MockResponse:
    """Minimal Playwright Response mock for XHR interception tests."""

    def __init__(self, url: str, body: Any, status: int = 200) -> None:
        self.url = url
        self._body = body
        self.status = status

    async def json(self) -> Any:
        return self._body

    async def text(self) -> str:
        import json

        if isinstance(self._body, str):
            return self._body
        return json.dumps(self._body, ensure_ascii=False)


class MockCdpSession:
    """Mock Playwright CDPSession recording Runtime.evaluate & DOM.setFileInputFiles calls."""

    def __init__(self) -> None:
        self.commands: list[tuple[str, dict[str, Any]]] = []
        self.detached: bool = False

    async def send(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        payload = dict(params or {})
        self.commands.append((method, payload))
        if method == "Runtime.evaluate":
            return {"result": {"objectId": "mock-cdp-input-obj-1"}}
        return {}

    async def detach(self) -> None:
        self.detached = True


class MockBrowserContext:
    """Minimal page.context mock providing new_cdp_session(page)."""

    def __init__(self) -> None:
        self.cdp_sessions: list[MockCdpSession] = []

    async def new_cdp_session(self, page: Any) -> MockCdpSession:
        _ = page
        session = MockCdpSession()
        self.cdp_sessions.append(session)
        return session


class MockLocator:
    """Chainable Playwright Locator mock wired to a parent MockPage."""

    def __init__(self, page: MockPage, selector: str) -> None:
        self._page = page
        self.selector = selector

    @property
    def first(self) -> MockLocator:
        return self

    @property
    def last(self) -> MockLocator:
        return self

    def nth(self, idx: int) -> MockLocator:
        return MockLocator(self._page, f"{self.selector}>>nth={idx}")

    def locator(self, sub_selector: str) -> MockLocator:
        return MockLocator(self._page, f"{self.selector} >> {sub_selector}")

    def filter(
        self,
        *,
        has_text: str | None = None,
        visible: bool | None = None,
        **_kwargs: Any,
    ) -> MockLocator:
        _ = visible
        suffix = f":has-text({has_text!r})" if has_text else ""
        return MockLocator(self._page, f"{self.selector}{suffix}")

    def _matches_any(self, rules: set[str] | tuple[str, ...]) -> bool:
        return any(r in self.selector for r in rules)

    async def count(self) -> int:
        if self._matches_any(self._page.hidden_selectors):
            return 0
        if self.selector in self._page.selector_counts:
            return self._page.selector_counts[self.selector]
        for key, val in self._page.selector_counts.items():
            if key in self.selector:
                return val
        if self._page.visible_selectors is None:
            return 1
        return 1 if self._matches_any(self._page.visible_selectors) else 0

    async def is_visible(self, timeout: int | None = None) -> bool:
        _ = timeout
        if self._matches_any(self._page.hidden_selectors):
            return False
        if self._page.visible_selectors is None:
            return True
        return self._matches_any(self._page.visible_selectors)

    async def is_disabled(self) -> bool:
        return self._matches_any(self._page.disabled_selectors)

    async def wait_for(self, state: str = "visible", timeout: int | None = None) -> None:
        _ = timeout
        if state == "visible" and not await self.is_visible():
            raise TimeoutError(f"Element not visible: {self.selector}")
        if state == "attached" and await self.count() <= 0:
            raise TimeoutError(f"Element not attached: {self.selector}")

    async def click(self, force: bool = False, timeout: int | None = None) -> None:
        _ = (force, timeout)
        if not await self.is_visible():
            raise TimeoutError(f"Cannot click invisible element: {self.selector}")
        self._page.clicks.append(self.selector)

    async def hover(self, timeout: int | None = None) -> None:
        _ = timeout
        self._page.hovers.append(self.selector)

    async def fill(self, text: str, timeout: int | None = None) -> None:
        _ = timeout
        self._page.fills.append((self.selector, text))

    async def type(self, text: str, delay: int | None = None) -> None:
        _ = delay
        self._page.keyboard.events.append(("type", text))

    async def press(self, key: str) -> None:
        self._page.presses.append((self.selector, key))

    async def set_input_files(self, files: str | list[str], timeout: int | None = None) -> None:
        _ = timeout
        if await self.count() <= 0:
            raise TimeoutError(f"File input missing: {self.selector}")
        if self._page.fail_50mb_upload:
            raise RuntimeError("Cannot transfer files larger than 50MB over CDP")
        self._page.uploads.append((self.selector, files))

    async def input_value(self, timeout: int | None = None) -> str:
        _ = timeout
        if self._page.input_value_override is not None:
            return self._page.input_value_override(self.selector, self._page)
        for sel, val in reversed(self._page.fills):
            if sel == self.selector:
                return val
        return ""

    async def inner_text(self, timeout: int | None = None) -> str:
        _ = timeout
        for key, text in self._page.inner_texts.items():
            if key in self.selector:
                return text
        return ""

    async def get_attribute(self, name: str) -> str | None:
        for (sel_key, attr_name), val in self._page.attributes.items():
            if attr_name == name and sel_key in self.selector:
                return val
        return None

    async def evaluate(self, script: str, arg: Any = None) -> Any:
        _ = arg
        if "tagName" in script:
            return "div" if "contenteditable" in self.selector or "editor" in self.selector else "input"
        if "isContentEditable" in script:
            return "contenteditable" in self.selector or "editor" in self.selector
        return False

    async def scroll_into_view_if_needed(self, timeout: int | None = None) -> None:
        _ = timeout

    async def bounding_box(self) -> dict[str, float] | None:
        return {"x": 10.0, "y": 10.0, "width": 100.0, "height": 40.0}


class MockPage:
    """Controllable Playwright Page mock tracking every DOM, XHR, and screenshot action."""

    def __init__(
        self,
        url: str = "https://example.com",
        *,
        visible_selectors: set[str] | None = None,
        hidden_selectors: set[str] | None = None,
        disabled_selectors: set[str] | None = None,
        selector_counts: dict[str, int] | None = None,
        inner_texts: dict[str, str] | None = None,
        attributes: dict[tuple[str, str], str] | None = None,
        evaluate_handler: Callable[[str, Any], Any] | None = None,
        xhr_by_url: dict[str, list[MockResponse]] | None = None,
        fail_50mb_upload: bool = False,
        input_value_override: Callable[[str, MockPage], str] | None = None,
    ) -> None:
        self.url = url
        self.visible_selectors = visible_selectors
        self.hidden_selectors: set[str] = set(hidden_selectors or set())
        self.disabled_selectors: set[str] = set(disabled_selectors or set())
        self.selector_counts: dict[str, int] = dict(selector_counts or {})
        self.inner_texts: dict[str, str] = dict(inner_texts or {})
        self.attributes: dict[tuple[str, str], str] = dict(attributes or {})
        self._evaluate_handler = evaluate_handler
        self.xhr_by_url: dict[str, list[MockResponse]] = dict(xhr_by_url or {})
        self.fail_50mb_upload = fail_50mb_upload
        self.input_value_override = input_value_override

        self.context = MockBrowserContext()
        self.keyboard = MockKeyboard()
        self.mouse = MockMouse()
        self.frames: list[Any] = [self]
        self.clicks: list[str] = []
        self.hovers: list[str] = []
        self.fills: list[tuple[str, str]] = []
        self.presses: list[tuple[str, str]] = []
        self.uploads: list[tuple[str, str | list[str]]] = []
        self.gotos: list[str] = []
        self.screenshots: list[str] = []
        self.wait_timeouts: list[int] = []
        self._listeners: dict[str, list[Callable[..., Any]]] = {}

    def locator(self, selector: str) -> MockLocator:
        return MockLocator(self, selector)

    def get_by_text(self, text: str, exact: bool = False) -> MockLocator:
        _ = exact
        return MockLocator(self, f"text={text}")

    def on(self, event: str, handler: Callable[..., Any]) -> None:
        self._listeners.setdefault(event, []).append(handler)

    def remove_listener(self, event: str, handler: Callable[..., Any]) -> None:
        handlers = self._listeners.get(event, [])
        if handler in handlers:
            handlers.remove(handler)

    async def emit_response(self, response: MockResponse) -> None:
        """Emit a mock XHR response, handling both sync and async listeners (like pyee)."""
        pending: list[Any] = []
        for handler in list(self._listeners.get("response", [])):
            res = handler(response)
            if inspect.isawaitable(res):
                pending.append(asyncio.create_task(res))
        if pending:
            await asyncio.gather(*pending)
        await asyncio.sleep(0)

    async def goto(self, url: str, wait_until: str = "domcontentloaded", timeout: int = 30000) -> None:
        _ = (wait_until, timeout)
        self.url = url
        self.gotos.append(url)
        for prefix, responses in self.xhr_by_url.items():
            if prefix in url:
                for resp in responses:
                    await self.emit_response(resp)

    async def wait_for_timeout(self, ms: int) -> None:
        self.wait_timeouts.append(ms)
        await asyncio.sleep(0)

    async def wait_for_url(self, pattern: str, timeout: int = 2500) -> None:
        _ = (pattern, timeout)
        raise TimeoutError("MockPage wait_for_url no redirect")

    async def wait_for_load_state(self, state: str = "networkidle", timeout: int = 5000) -> None:
        _ = (state, timeout)
        await asyncio.sleep(0)

    async def screenshot(self, path: str, full_page: bool = False) -> None:
        _ = full_page
        out = Path(path)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(b"\x89PNG\r\n\x1a\nMOCK")
        self.screenshots.append(str(out))

    async def evaluate(self, script: str, arg: Any = None) -> Any:
        if self._evaluate_handler is not None:
            res = self._evaluate_handler(script, arg)
            if inspect.isawaitable(res):
                return await res
            return res
        return None

    def is_closed(self) -> bool:
        return False

    async def bring_to_front(self) -> None:
        return None


class MockBrowserManager:
    """In-memory BrowserManager mock wired to test_config and controllable MockPage."""

    def __init__(
        self,
        config: AppConfig,
        *,
        page: MockPage | None = None,
        cookies: dict[str, str] | None = None,
        gate_status: str = "ok",
        gate_reason: str = "未检测到登录墙或验证码拦截。",
    ) -> None:
        self.config = config
        self.page = page or MockPage()
        self.cookies: dict[str, str] = dict(cookies or {})
        self.gate_status = gate_status
        self.gate_reason = gate_reason
        self.open_calls: list[tuple[str, str | None, str | None]] = []
        self.screenshot_calls: list[str] = []

    def resolve_account(self, account: str | None = None) -> AccountProfile:
        return self.config.get_account(account)

    def get_connection_mode(self, account: str | None = None) -> str | None:
        _ = account
        return "mock"

    async def get_or_open_page(
        self,
        account: str = "main",
        url_substring: str | None = None,
        open_url: str | None = None,
        wait_until: str = "domcontentloaded",
        timeout_ms: int | None = None,
    ) -> MockPage:
        _ = (wait_until, timeout_ms)
        self.open_calls.append((account, url_substring, open_url))
        if open_url:
            await self.page.goto(open_url)
        return self.page

    async def extract_cookies(self, account: str = "main", domain: str | None = None) -> dict[str, str]:
        _ = (account, domain)
        return dict(self.cookies)

    async def save_screenshot(self, page: MockPage, name: str, full_page: bool = False) -> str:
        self.config.screenshots_dir.mkdir(parents=True, exist_ok=True)
        filename = name if name.lower().endswith(".png") else f"{name}.png"
        out = self.config.screenshots_dir / Path(filename).name
        await page.screenshot(str(out), full_page=full_page)
        self.screenshot_calls.append(str(out))
        return str(out)

    async def detect_captcha_or_login(
        self,
        page: MockPage,
        login_selectors: Any = None,
        captcha_selectors: Any = None,
        login_url_keywords: Any = None,
    ) -> dict[str, Any]:
        _ = (login_selectors, captcha_selectors, login_url_keywords)
        return {
            "status": self.gate_status,
            "reason": self.gate_reason,
            "matched_selector": "mock-gate" if self.gate_status != "ok" else None,
            "url": page.url,
        }
