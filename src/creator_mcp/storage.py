"""SQLite persistence layer for accounts, publish logs, analytics snapshots, and hotspot cache."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from creator_mcp.models import AccountProfile, AnalyticsRecord, PlatformName, PublishPayload, PublishResult

METRIC_FIELDS: tuple[str, ...] = (
    "plays",
    "likes",
    "comments",
    "favorites",
    "shares",
    "coins",
    "hearts",
    "new_followers",
)


def _now_iso() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _parse_local_datetime(value: str | datetime | None) -> datetime | None:
    """Parse stored SQLite/ISO timestamps into naive local datetime for safe arithmetic."""
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            return value.astimezone().replace(tzinfo=None)
        return value
    raw = str(value).strip()
    if not raw:
        return None
    normalized = raw.replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(normalized)
        if dt.tzinfo is not None:
            return dt.astimezone().replace(tzinfo=None)
        return dt
    except ValueError:
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y/%m/%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(raw, fmt)
        except ValueError:
            continue
    return None


def _record_key(video_id: str, title: str) -> str:
    cleaned_id = (video_id or "").strip()
    if cleaned_id:
        return f"id:{cleaned_id}"
    return f"title:{(title or '').strip()}"


def _fmt_int(value: int, delta: int = 0) -> str:
    base = f"{value:,}"
    if delta > 0:
        return f"{base}(+{delta:,})"
    if delta < 0:
        return f"{base}({delta:,})"
    return base


class CreatorStorage:
    """SQLite storage located on D drive (<data_dir>/creator.db)."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.init_db()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path))
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA foreign_keys=ON;")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def init_db(self) -> None:
        """Create required tables and indexes if they do not exist."""
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS accounts (
                    name TEXT PRIMARY KEY,
                    display_name TEXT NOT NULL,
                    cdp_port INTEGER NOT NULL,
                    profile_dir TEXT NOT NULL,
                    browser_channel TEXT NOT NULL DEFAULT 'msedge',
                    notes TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS publish_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at TEXT NOT NULL,
                    platform TEXT NOT NULL,
                    account TEXT NOT NULL,
                    episode_id TEXT,
                    series TEXT,
                    title TEXT,
                    mode TEXT NOT NULL,
                    dry_run INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL,
                    message TEXT NOT NULL,
                    page_url TEXT,
                    screenshot_path TEXT,
                    video_id TEXT,
                    payload_json TEXT NOT NULL,
                    result_json TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_publish_logs_lookup
                    ON publish_logs(platform, account, created_at DESC);

                CREATE TABLE IF NOT EXISTS analytics_snapshots (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    fetched_at TEXT NOT NULL,
                    platform TEXT NOT NULL,
                    account TEXT NOT NULL,
                    video_id TEXT NOT NULL DEFAULT '',
                    title TEXT NOT NULL,
                    published_at TEXT NOT NULL DEFAULT '',
                    plays INTEGER NOT NULL DEFAULT 0,
                    likes INTEGER NOT NULL DEFAULT 0,
                    comments INTEGER NOT NULL DEFAULT 0,
                    favorites INTEGER NOT NULL DEFAULT 0,
                    shares INTEGER NOT NULL DEFAULT 0,
                    coins INTEGER NOT NULL DEFAULT 0,
                    hearts INTEGER NOT NULL DEFAULT 0,
                    new_followers INTEGER NOT NULL DEFAULT 0,
                    avg_watch_seconds REAL,
                    completion_rate REAL,
                    bounce_2s_rate REAL,
                    url TEXT NOT NULL DEFAULT '',
                    raw_json TEXT NOT NULL DEFAULT '{}'
                );

                CREATE INDEX IF NOT EXISTS idx_analytics_lookup
                    ON analytics_snapshots(platform, account, video_id, title, id DESC);

                CREATE TABLE IF NOT EXISTS analytics_fetch_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    platform TEXT NOT NULL,
                    account TEXT NOT NULL,
                    fetched_at TEXT NOT NULL,
                    local_date TEXT NOT NULL,
                    record_count INTEGER NOT NULL DEFAULT 0,
                    forced INTEGER NOT NULL DEFAULT 0
                );

                CREATE INDEX IF NOT EXISTS idx_analytics_fetch_log_lookup
                    ON analytics_fetch_log(platform, account, local_date, id DESC);

                CREATE TABLE IF NOT EXISTS hotspot_cache (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    cache_key TEXT UNIQUE NOT NULL,
                    query_json TEXT NOT NULL DEFAULT '{}',
                    results_json TEXT NOT NULL DEFAULT '[]',
                    fetched_at TEXT NOT NULL
                );
                """
            )

    # ------------------------------------------------------------------
    # Accounts
    # ------------------------------------------------------------------
    def seed_default_accounts(self, accounts: dict[str, AccountProfile]) -> None:
        """Insert default accounts if not already stored."""
        with self._connect() as conn:
            for profile in accounts.values():
                conn.execute(
                    """
                    INSERT OR IGNORE INTO accounts
                        (name, display_name, cdp_port, profile_dir, browser_channel, notes, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        profile.name,
                        profile.display_name,
                        profile.cdp_port,
                        profile.profile_dir,
                        profile.browser_channel,
                        profile.notes,
                        _now_iso(),
                    ),
                )

    def upsert_account(self, profile: AccountProfile) -> AccountProfile:
        """Insert or update an account profile."""
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO accounts
                    (name, display_name, cdp_port, profile_dir, browser_channel, notes, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(name) DO UPDATE SET
                    display_name=excluded.display_name,
                    cdp_port=excluded.cdp_port,
                    profile_dir=excluded.profile_dir,
                    browser_channel=excluded.browser_channel,
                    notes=excluded.notes,
                    updated_at=excluded.updated_at
                """,
                (
                    profile.name,
                    profile.display_name,
                    profile.cdp_port,
                    profile.profile_dir,
                    profile.browser_channel,
                    profile.notes,
                    _now_iso(),
                ),
            )
        return profile

    def get_account(self, name: str) -> AccountProfile | None:
        """Fetch an account profile by name."""
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM accounts WHERE name = ?", (name,)).fetchone()
        if row is None:
            return None
        return AccountProfile(
            name=row["name"],
            display_name=row["display_name"],
            cdp_port=row["cdp_port"],
            profile_dir=row["profile_dir"],
            browser_channel=row["browser_channel"],
            notes=row["notes"],
        )

    def list_accounts(self) -> list[AccountProfile]:
        """List all persisted account profiles."""
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM accounts ORDER BY cdp_port ASC, name ASC").fetchall()
        return [
            AccountProfile(
                name=row["name"],
                display_name=row["display_name"],
                cdp_port=row["cdp_port"],
                profile_dir=row["profile_dir"],
                browser_channel=row["browser_channel"],
                notes=row["notes"],
            )
            for row in rows
        ]

    def delete_account(self, name: str) -> bool:
        """Delete an account profile by name."""
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM accounts WHERE name = ?", (name,))
            return cur.rowcount > 0

    # ------------------------------------------------------------------
    # Publish logs
    # ------------------------------------------------------------------
    def log_publish(self, payload: PublishPayload, result: PublishResult) -> int:
        """Record a publish attempt and its result."""
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO publish_logs (
                    created_at, platform, account, episode_id, series, title, mode,
                    dry_run, status, message, page_url, screenshot_path, video_id,
                    payload_json, result_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    _now_iso(),
                    result.platform,
                    result.account,
                    payload.episode_id,
                    payload.series,
                    payload.title or payload.short_title,
                    payload.mode,
                    1 if result.dry_run else 0,
                    result.status,
                    result.message,
                    result.page_url,
                    result.screenshot_path,
                    result.video_id,
                    payload.model_dump_json(),
                    result.model_dump_json(),
                ),
            )
            return int(cur.lastrowid or 0)

    def list_publish_logs(
        self,
        platform: PlatformName | None = None,
        account: str | None = None,
        episode_id: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """Query recent publish logs."""
        clauses: list[str] = []
        params: list[Any] = []
        if platform:
            clauses.append("platform = ?")
            params.append(platform)
        if account:
            clauses.append("account = ?")
            params.append(account)
        if episode_id:
            clauses.append("episode_id = ?")
            params.append(episode_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(limit)
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM publish_logs {where} ORDER BY id DESC LIMIT ?",
                params,
            ).fetchall()
        return [dict(row) for row in rows]

    def get_last_publish_time(
        self,
        platform: PlatformName,
        account: str = "main",
        *,
        now: datetime | str | None = None,
    ) -> dict[str, Any] | None:
        """Return latest non-dry-run publish/review attempt metadata and elapsed hours."""
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT created_at, episode_id, title, status
                FROM publish_logs
                WHERE platform = ? AND account = ?
                  AND dry_run = 0
                  AND status IN ('ready_for_review', 'draft_saved', 'published')
                ORDER BY created_at DESC, id DESC
                LIMIT 1
                """,
                (platform, account),
            ).fetchone()
        if row is None:
            return None
        now_dt = _parse_local_datetime(now) or datetime.now()
        created_dt = _parse_local_datetime(row["created_at"])
        hours_ago = (
            round(max(0.0, (now_dt - created_dt).total_seconds() / 3600.0), 2)
            if created_dt is not None
            else 0.0
        )
        return {
            "created_at": str(row["created_at"]),
            "episode_id": row["episode_id"],
            "title": row["title"],
            "status": str(row["status"]),
            "hours_ago": hours_ago,
        }

    # ------------------------------------------------------------------
    # Analytics snapshots & deltas
    # ------------------------------------------------------------------
    @staticmethod
    def _row_to_analytics(row: sqlite3.Row) -> AnalyticsRecord:
        try:
            raw = json.loads(row["raw_json"] or "{}")
        except Exception:
            raw = {}
        return AnalyticsRecord(
            platform=row["platform"],
            account=row["account"],
            video_id=row["video_id"],
            title=row["title"],
            published_at=row["published_at"],
            plays=row["plays"],
            likes=row["likes"],
            comments=row["comments"],
            favorites=row["favorites"],
            shares=row["shares"],
            coins=row["coins"],
            hearts=row["hearts"],
            new_followers=row["new_followers"],
            avg_watch_seconds=row["avg_watch_seconds"],
            completion_rate=row["completion_rate"],
            bounce_2s_rate=row["bounce_2s_rate"],
            url=row["url"],
            fetched_at=row["fetched_at"],
            raw=raw if isinstance(raw, dict) else {},
        )

    def _find_previous_snapshot(
        self,
        conn: sqlite3.Connection,
        record: AnalyticsRecord,
    ) -> sqlite3.Row | None:
        if record.video_id:
            row = conn.execute(
                """
                SELECT * FROM analytics_snapshots
                WHERE platform = ? AND account = ? AND video_id = ?
                ORDER BY id DESC LIMIT 1
                """,
                (record.platform, record.account, record.video_id),
            ).fetchone()
            if row is not None:
                return row
        return conn.execute(
            """
            SELECT * FROM analytics_snapshots
            WHERE platform = ? AND account = ? AND title = ?
            ORDER BY id DESC LIMIT 1
            """,
            (record.platform, record.account, record.title),
        ).fetchone()

    def save_analytics_snapshots(self, records: Sequence[AnalyticsRecord]) -> dict[str, Any]:
        """Persist analytics snapshots and return per-video deltas since the previous fetch."""
        fetched_at = _now_iso()
        deltas: list[dict[str, Any]] = []

        with self._connect() as conn:
            for rec in records:
                stamp = rec.fetched_at or fetched_at
                prev = self._find_previous_snapshot(conn, rec)
                delta_metrics: dict[str, int] = {}
                for field in METRIC_FIELDS:
                    cur_val = int(getattr(rec, field, 0) or 0)
                    prev_val = int(prev[field] or 0) if prev is not None else 0
                    delta_metrics[f"{field}_delta"] = cur_val - prev_val if prev is not None else 0

                conn.execute(
                    """
                    INSERT INTO analytics_snapshots (
                        fetched_at, platform, account, video_id, title, published_at,
                        plays, likes, comments, favorites, shares, coins, hearts,
                        new_followers, avg_watch_seconds, completion_rate, bounce_2s_rate,
                        url, raw_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        stamp,
                        rec.platform,
                        rec.account,
                        rec.video_id,
                        rec.title,
                        rec.published_at,
                        rec.plays,
                        rec.likes,
                        rec.comments,
                        rec.favorites,
                        rec.shares,
                        rec.coins,
                        rec.hearts,
                        rec.new_followers,
                        rec.avg_watch_seconds,
                        rec.completion_rate,
                        rec.bounce_2s_rate,
                        rec.url,
                        json.dumps(rec.raw, ensure_ascii=False),
                    ),
                )
                deltas.append(
                    {
                        "platform": rec.platform,
                        "account": rec.account,
                        "video_id": rec.video_id,
                        "title": rec.title,
                        "is_first_snapshot": prev is None,
                        "previous_fetched_at": prev["fetched_at"] if prev is not None else None,
                        "fetched_at": stamp,
                        "current": {f: getattr(rec, f) for f in METRIC_FIELDS},
                        "delta": delta_metrics,
                    }
                )

        return {
            "saved_count": len(records),
            "fetched_at": fetched_at,
            "deltas": deltas,
        }

    def get_latest_analytics(
        self,
        account: str = "main",
        platform: PlatformName | None = None,
    ) -> list[AnalyticsRecord]:
        """Return the latest snapshot for each unique video under an account."""
        rows_with_deltas = self.get_analytics_with_deltas(account=account, platform=platform)
        return [item["record"] for item in rows_with_deltas]

    def get_latest_analytics_records(
        self,
        platform: PlatformName,
        account: str = "main",
        limit: int = 30,
    ) -> list[AnalyticsRecord]:
        """Return latest cached AnalyticsRecord per unique video for (platform, account)."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM analytics_snapshots
                WHERE platform = ? AND account = ?
                ORDER BY id DESC
                """,
                (platform, account),
            ).fetchall()

        latest: list[AnalyticsRecord] = []
        seen_keys: set[str] = set()
        for row in rows:
            key = _record_key(row["video_id"], row["title"])
            if key in seen_keys:
                continue
            seen_keys.add(key)
            latest.append(self._row_to_analytics(row))
            if limit > 0 and len(latest) >= limit:
                break
        return latest

    def record_analytics_fetch(
        self,
        platform: PlatformName,
        account: str,
        record_count: int,
        *,
        forced: bool = False,
        fetched_at: str | datetime | None = None,
    ) -> int:
        """Record a live analytics fetch execution for cooldown & daily-limit enforcement."""
        dt = _parse_local_datetime(fetched_at) or datetime.now()
        stamp = dt.strftime("%Y-%m-%d %H:%M:%S")
        local_date = dt.strftime("%Y-%m-%d")
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO analytics_fetch_log
                    (platform, account, fetched_at, local_date, record_count, forced)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (platform, account, stamp, local_date, int(record_count), 1 if forced else 0),
            )
            return int(cur.lastrowid or 0)

    def get_analytics_fetch_guard(
        self,
        platform: PlatformName,
        account: str = "main",
        *,
        cooldown_minutes: int = 60,
        daily_limit: int = 1,
        now: datetime | str | None = None,
    ) -> dict[str, Any]:
        """Evaluate cooldown + daily-limit guard using BOTH analytics_fetch_log and analytics_snapshots."""
        now_dt = _parse_local_datetime(now) or datetime.now()
        today_str = now_dt.strftime("%Y-%m-%d")

        with self._connect() as conn:
            latest_log_row = conn.execute(
                """
                SELECT fetched_at FROM analytics_fetch_log
                WHERE platform = ? AND account = ?
                ORDER BY fetched_at DESC, id DESC
                LIMIT 1
                """,
                (platform, account),
            ).fetchone()
            today_log_rows = conn.execute(
                """
                SELECT fetched_at FROM analytics_fetch_log
                WHERE platform = ? AND account = ? AND local_date = ?
                ORDER BY fetched_at DESC, id DESC
                """,
                (platform, account, today_str),
            ).fetchall()

            latest_snap_row = conn.execute(
                """
                SELECT fetched_at FROM analytics_snapshots
                WHERE platform = ? AND account = ?
                ORDER BY fetched_at DESC, id DESC
                LIMIT 1
                """,
                (platform, account),
            ).fetchone()
            today_snap_rows = conn.execute(
                """
                SELECT DISTINCT fetched_at FROM analytics_snapshots
                WHERE platform = ? AND account = ? AND substr(fetched_at, 1, 10) = ?
                ORDER BY fetched_at DESC
                """,
                (platform, account, today_str),
            ).fetchall()

        today_log_dts = [
            dt for r in today_log_rows if (dt := _parse_local_datetime(r["fetched_at"])) is not None
        ]
        # Count legacy/unlogged snapshot batches from today without double-counting logged runs.
        unlogged_snap_batches: list[datetime] = []
        for row in today_snap_rows:
            snap_dt = _parse_local_datetime(row["fetched_at"])
            if snap_dt is None:
                continue
            if any(abs((snap_dt - log_dt).total_seconds()) <= 60.0 for log_dt in today_log_dts):
                continue
            if any(abs((snap_dt - prev_dt).total_seconds()) <= 60.0 for prev_dt in unlogged_snap_batches):
                continue
            unlogged_snap_batches.append(snap_dt)

        fetches_today = len(today_log_rows) + len(unlogged_snap_batches)

        candidates = [
            dt
            for dt in (
                _parse_local_datetime(latest_log_row["fetched_at"]) if latest_log_row else None,
                _parse_local_datetime(latest_snap_row["fetched_at"]) if latest_snap_row else None,
            )
            if dt is not None
        ]
        last_fetched_dt = max(candidates) if candidates else None
        last_fetched_str = last_fetched_dt.strftime("%Y-%m-%d %H:%M:%S") if last_fetched_dt else None

        if last_fetched_dt is not None and cooldown_minutes > 0:
            elapsed_seconds = (now_dt - last_fetched_dt).total_seconds()
            cooldown_seconds = cooldown_minutes * 60.0
            if elapsed_seconds < cooldown_seconds:
                remaining_minutes = round(max(0.0, (cooldown_seconds - elapsed_seconds) / 60.0), 1)
                next_allowed = (last_fetched_dt + timedelta(minutes=cooldown_minutes)).strftime(
                    "%Y-%m-%d %H:%M:%S"
                )
                return {
                    "allowed": False,
                    "reason": "cooldown_active",
                    "last_fetched_at": last_fetched_str,
                    "fetches_today": fetches_today,
                    "cooldown_minutes": cooldown_minutes,
                    "daily_limit": daily_limit,
                    "cooldown_remaining_minutes": remaining_minutes,
                    "next_allowed_at": next_allowed,
                }

        if daily_limit > 0 and fetches_today >= daily_limit:
            next_day = (now_dt.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)).strftime(
                "%Y-%m-%d %H:%M:%S"
            )
            return {
                "allowed": False,
                "reason": "daily_limit_reached",
                "last_fetched_at": last_fetched_str,
                "fetches_today": fetches_today,
                "cooldown_minutes": cooldown_minutes,
                "daily_limit": daily_limit,
                "cooldown_remaining_minutes": 0.0,
                "next_allowed_at": next_day,
            }

        return {
            "allowed": True,
            "reason": "ok",
            "last_fetched_at": last_fetched_str,
            "fetches_today": fetches_today,
            "cooldown_minutes": cooldown_minutes,
            "daily_limit": daily_limit,
            "cooldown_remaining_minutes": 0.0,
            "next_allowed_at": None,
        }

    def get_analytics_with_deltas(
        self,
        account: str = "main",
        platform: PlatformName | None = None,
    ) -> list[dict[str, Any]]:
        """Return latest analytics records paired with deltas vs the immediately previous snapshot."""
        clauses = ["account = ?"]
        params: list[Any] = [account]
        if platform:
            clauses.append("platform = ?")
            params.append(platform)
        where = " AND ".join(clauses)

        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM analytics_snapshots WHERE {where} ORDER BY id DESC",
                params,
            ).fetchall()

        latest_by_key: dict[tuple[str, str], sqlite3.Row] = {}
        prev_by_key: dict[tuple[str, str], sqlite3.Row] = {}
        for row in rows:
            key = (str(row["platform"]), _record_key(row["video_id"], row["title"]))
            if key not in latest_by_key:
                latest_by_key[key] = row
            elif key not in prev_by_key:
                prev_by_key[key] = row

        results: list[dict[str, Any]] = []
        for key, latest in latest_by_key.items():
            prev = prev_by_key.get(key)
            rec = self._row_to_analytics(latest)
            delta: dict[str, int] = {}
            for field in METRIC_FIELDS:
                cur_val = int(getattr(rec, field, 0) or 0)
                prev_val = int(prev[field] or 0) if prev is not None else 0
                delta[field] = cur_val - prev_val if prev is not None else 0
            results.append(
                {
                    "record": rec,
                    "delta": delta,
                    "has_previous": prev is not None,
                    "previous_fetched_at": prev["fetched_at"] if prev is not None else None,
                }
            )
        return results

    def get_analytics_history(
        self,
        query: str,
        account: str = "main",
        platform: PlatformName | None = None,
        limit: int = 20,
    ) -> list[AnalyticsRecord]:
        """Fetch historical snapshots matching a video_id or title substring."""
        clauses = ["account = ?", "(video_id = ? OR title LIKE ?)"]
        params: list[Any] = [account, query, f"%{query}%"]
        if platform:
            clauses.append("platform = ?")
            params.append(platform)
        params.append(limit)
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM analytics_snapshots WHERE {' AND '.join(clauses)} ORDER BY id DESC LIMIT ?",
                params,
            ).fetchall()
        return [self._row_to_analytics(row) for row in rows]

    def render_analytics_markdown(
        self,
        account: str = "main",
        title: str | None = None,
    ) -> str:
        """Render a Markdown analytics report compatible with 01_analytics_report.md."""
        items = self.get_analytics_with_deltas(account=account)
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M")
        date_str = datetime.now().strftime("%Y-%m-%d")
        heading = title or f"多平台播放互动复盘（{date_str} · 账号 `{account}`）"

        counts: dict[str, int] = {
            "douyin": 0,
            "bilibili": 0,
            "xiaohongshu": 0,
            "wechat_channels": 0,
        }
        grouped_three: dict[str, dict[str, Any]] = {}
        wechat_rows: list[dict[str, Any]] = []
        delta_highlights: list[dict[str, Any]] = []

        for item in items:
            rec: AnalyticsRecord = item["record"]
            delta: dict[str, int] = item["delta"]
            counts[rec.platform] = counts.get(rec.platform, 0) + 1
            if item["has_previous"] and any(delta.get(k, 0) != 0 for k in METRIC_FIELDS):
                delta_highlights.append(item)

            if rec.platform == "wechat_channels":
                wechat_rows.append(item)
                continue

            norm_title = rec.title.strip()
            bucket = grouped_three.setdefault(
                norm_title,
                {"title": norm_title, "published_at": rec.published_at, "platforms": {}},
            )
            if rec.published_at and not bucket["published_at"]:
                bucket["published_at"] = rec.published_at
            bucket["platforms"][rec.platform] = item

        lines: list[str] = [
            f"# {heading}",
            "",
            (
                f"> 采集时间：`{now_str}`（SQLite 快照统计："
                f"**抖音 {counts['douyin']} 条、B 站 {counts['bilibili']} 条、"
                f"小红书 {counts['xiaohongshu']} 条、微信视频号 {counts['wechat_channels']} 条**）。"
            ),
            "",
            "---",
            "",
            "## 一、抖音 / 小红书 / B 站横向对比",
            "",
            "| 作品 | 发布时间 | 抖音（播/赞/评/藏/转/+粉） | 小红书视频（观/赞/评/藏/转） | B 站（播/赞/评/币/藏/转） |",
            "| :--- | :---: | :---: | :---: | :---: |",
        ]

        if not grouped_three:
            lines.append("| *暂无三平台快照数据* | — | — | — | — |")
        else:
            sorted_buckets = sorted(
                grouped_three.values(),
                key=lambda b: (b["published_at"] or "", b["title"]),
                reverse=True,
            )
            for bucket in sorted_buckets:
                dy = bucket["platforms"].get("douyin")
                xhs = bucket["platforms"].get("xiaohongshu")
                bili = bucket["platforms"].get("bilibili")

                dy_cell = self._format_douyin_cell(dy) if dy else "—"
                xhs_cell = self._format_xhs_cell(xhs) if xhs else "—"
                bili_cell = self._format_bili_cell(bili) if bili else "—"
                pub = bucket["published_at"] or "—"
                safe_title = bucket["title"].replace("|", "\\|")
                lines.append(f"| **{safe_title}** | {pub} | {dy_cell} | {xhs_cell} | {bili_cell} |")

        lines.extend(
            [
                "",
                "---",
                "",
                f"## 二、微信视频号明细（共 {len(wechat_rows)} 条 · 播 / 喜欢 / 评 / 转发 / 赞）",
                "",
                "| 作品 | 发布时间 | 播放 | 喜欢 ❤️ | 评论 | 转发 ↗️ | 赞 👍 | 转发率 |",
                "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
            ]
        )

        if not wechat_rows:
            lines.append("| *暂无微信视频号快照数据* | — | — | — | — | — | — | — |")
        else:
            for item in sorted(
                wechat_rows,
                key=lambda it: (it["record"].published_at or "", it["record"].plays),
                reverse=True,
            ):
                rec = item["record"]
                delta = item["delta"]
                share_rate = f"{(rec.shares / rec.plays * 100):.2f}%" if rec.plays > 0 else "0.00%"
                safe_title = rec.title.replace("|", "\\|")
                lines.append(
                    f"| **{safe_title}** | {rec.published_at or '—'} | "
                    f"{_fmt_int(rec.plays, delta['plays'])} | "
                    f"{_fmt_int(rec.hearts, delta['hearts'])} | "
                    f"{_fmt_int(rec.comments, delta['comments'])} | "
                    f"{_fmt_int(rec.shares, delta['shares'])} | "
                    f"{_fmt_int(rec.likes, delta['likes'])} | {share_rate} |"
                )

        if delta_highlights:
            lines.extend(
                [
                    "",
                    "---",
                    "",
                    "## 三、较上次采集增量变化（Delta）",
                    "",
                    "| 平台 | 作品 | 播放增量 | 点赞增量 | 收藏增量 | 转发增量 | 评论增量 |",
                    "| :---: | :--- | :---: | :---: | :---: | :---: | :---: |",
                ]
            )
            delta_highlights.sort(key=lambda it: it["delta"].get("plays", 0), reverse=True)
            for item in delta_highlights[:20]:
                rec = item["record"]
                d = item["delta"]
                safe_title = rec.title.replace("|", "\\|")
                lines.append(
                    f"| `{rec.platform}` | {safe_title} | "
                    f"{d['plays']:+,} | {d['likes']:+,} | {d['favorites']:+,} | "
                    f"{d['shares']:+,} | {d['comments']:+,} |"
                )

        lines.append("")
        return "\n".join(lines)

    @staticmethod
    def _format_douyin_cell(item: dict[str, Any]) -> str:
        r: AnalyticsRecord = item["record"]
        d: dict[str, int] = item["delta"]
        nf = f"+{r.new_followers}" if r.new_followers else "0"
        return (
            f"{_fmt_int(r.plays, d['plays'])} / {_fmt_int(r.likes, d['likes'])} / "
            f"{_fmt_int(r.comments, d['comments'])} / {_fmt_int(r.favorites, d['favorites'])} / "
            f"{_fmt_int(r.shares, d['shares'])} / {nf}"
        )

    @staticmethod
    def _format_xhs_cell(item: dict[str, Any]) -> str:
        r: AnalyticsRecord = item["record"]
        d: dict[str, int] = item["delta"]
        return (
            f"{_fmt_int(r.plays, d['plays'])} / {_fmt_int(r.likes, d['likes'])} / "
            f"{_fmt_int(r.comments, d['comments'])} / {_fmt_int(r.favorites, d['favorites'])} / "
            f"{_fmt_int(r.shares, d['shares'])}"
        )

    @staticmethod
    def _format_bili_cell(item: dict[str, Any]) -> str:
        r: AnalyticsRecord = item["record"]
        d: dict[str, int] = item["delta"]
        return (
            f"{_fmt_int(r.plays, d['plays'])} / {_fmt_int(r.likes, d['likes'])} / "
            f"{_fmt_int(r.comments, d['comments'])} / {_fmt_int(r.coins, d['coins'])} / "
            f"{_fmt_int(r.favorites, d['favorites'])} / {_fmt_int(r.shares, d['shares'])}"
        )

    # ------------------------------------------------------------------
    # Hotspot cache
    # ------------------------------------------------------------------
    def save_hotspot_cache(self, cache_key: str, query: dict[str, Any], results: Any) -> None:
        """Cache hotspot discovery results in SQLite."""
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO hotspot_cache (cache_key, query_json, results_json, fetched_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(cache_key) DO UPDATE SET
                    query_json=excluded.query_json,
                    results_json=excluded.results_json,
                    fetched_at=excluded.fetched_at
                """,
                (
                    cache_key,
                    json.dumps(query, ensure_ascii=False),
                    json.dumps(results, ensure_ascii=False),
                    _utc_now_iso(),
                ),
            )

    def get_hotspot_cache(
        self,
        cache_key: str,
        max_age_hours: float | None = None,
    ) -> dict[str, Any] | None:
        """Retrieve cached hotspot discovery results if present and within TTL."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM hotspot_cache WHERE cache_key = ?",
                (cache_key,),
            ).fetchone()
        if row is None:
            return None
        fetched_at = row["fetched_at"]
        if max_age_hours is not None:
            try:
                ts = datetime.fromisoformat(fetched_at)
                if ts.tzinfo is None:
                    ts = ts.replace(tzinfo=UTC)
                age_hours = (datetime.now(UTC) - ts).total_seconds() / 3600.0
                if age_hours > max_age_hours:
                    return None
            except Exception:
                pass
        return {
            "cache_key": row["cache_key"],
            "query": json.loads(row["query_json"] or "{}"),
            "results": json.loads(row["results_json"] or "[]"),
            "fetched_at": fetched_at,
        }
