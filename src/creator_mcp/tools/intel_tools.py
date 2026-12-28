"""Creator intelligence tools: 2027 mock exam hotspot radar & public video benchmarking intel."""

from __future__ import annotations

import hashlib
import html
import json
import logging
import re
import shutil
import subprocess
import urllib.parse
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
from mcp.server.fastmcp import FastMCP

from creator_mcp.config import AppConfig
from creator_mcp.storage import CreatorStorage

logger = logging.getLogger("creator_mcp.tools.intel_tools")

CST = timezone(timedelta(hours=8))

DEFAULT_HEADERS: dict[str, str] = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36 Edg/131.0.0.0"
    ),
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}

BILIBILI_API_HEADERS: dict[str, str] = {
    **DEFAULT_HEADERS,
    "Referer": "https://www.bilibili.com/",
    "Origin": "https://www.bilibili.com",
}

BILIBILI_VIEW_API = "https://api.bilibili.com/x/web-interface/view"
BILIBILI_TAGS_API = "https://api.bilibili.com/x/tag/archive/tags"
BILIBILI_PLAYER_V2_API = "https://api.bilibili.com/x/player/v2"
BILIBILI_REPLY_API = "https://api.bilibili.com/x/v2/reply"
BILIBILI_SEARCH_API = "https://api.bilibili.com/x/web-interface/search/type"
BING_RSS_SEARCH_URL = "https://www.bing.com/search"

_BV_RE = re.compile(r"\b(BV1[0-9A-Za-z]{9})\b")
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_ANTIBOT_MARKERS: tuple[str, ...] = (
    "请完成安全验证",
    "安全验证",
    "验证码",
    "人机验证",
    "captcha",
    "verify you are human",
    "access denied",
    "just a moment",
)
_QUESTION_MARKERS: tuple[str, ...] = ("?", "？", "请问", "怎么", "为什么", "为啥", "求", "能不能", "有没有")

_PRIORITY_SCORE: dict[str, int] = {
    "SS": 100,
    "S": 85,
    "A+": 70,
    "A": 55,
}


def _resolve_config(config: AppConfig | None) -> AppConfig:
    return config if config is not None else AppConfig()


def _strip_md(text: str) -> str:
    cleaned = text.strip()
    cleaned = re.sub(r"\*\*([^*]+)\*\*", r"\1", cleaned)
    cleaned = re.sub(r"`([^`]+)`", r"\1", cleaned)
    return cleaned.strip()


def _strip_html(text: str) -> str:
    return html.unescape(_HTML_TAG_RE.sub("", text or "")).strip()


def _norm_key(text: str) -> str:
    return re.sub(r"[\s\W_]+", "", (text or "").lower())


def _parse_md_rows(text: str, section_prefix: str) -> list[list[str]]:
    """Parse Markdown table data rows under a specific heading prefix."""
    in_section = False
    header_skipped = False
    rows: list[list[str]] = []
    for line in text.splitlines():
        s = line.strip()
        if s.startswith(section_prefix):
            in_section = True
            header_skipped = False
            continue
        if in_section and s.startswith("## "):
            break
        if not in_section:
            continue
        if not (s.startswith("|") and s.endswith("|")):
            continue
        cells = [c.strip() for c in s.strip("|").split("|")]
        if all(re.fullmatch(r":?-{2,}:?", c.replace(" ", "")) for c in cells if c):
            continue
        if not header_skipped:
            header_skipped = True
            continue
        rows.append(cells)
    return rows


# ---------------------------------------------------------------------------
# Local studio radar & covered-topic readers
# ---------------------------------------------------------------------------


def _load_schedule_radar(config: AppConfig) -> list[dict[str, Any]]:
    """Parse priority upcoming exams from schedule.md."""
    sched_path = config.studio_pipeline_dir / "series" / "deep_dive" / "schedule.md"
    if not sched_path.is_file():
        return []
    text = sched_path.read_text(encoding="utf-8")
    radar: list[dict[str, Any]] = []
    for cells in _parse_md_rows(text, "## 二、"):
        if len(cells) < 5:
            continue
        priority = _strip_md(cells[0])
        exam_name = _strip_md(cells[1])
        exam_date = _strip_md(cells[2])
        target_pub = _strip_md(cells[3])
        strategy = _strip_md(cells[4])
        radar.append(
            {
                "priority": priority,
                "exam_name": exam_name,
                "exam_date": exam_date,
                "target_publish_date": target_pub,
                "strategy": strategy,
                "priority_score": _PRIORITY_SCORE.get(priority.upper(), 40),
            }
        )
    return radar


def _load_covered_topics(config: AppConfig) -> list[dict[str, Any]]:
    """Extract already-covered episodes from episode_catalog.md and 00_catalog_index.md."""
    covered: list[dict[str, Any]] = []
    seen_ep: set[str] = set()

    paths = [
        config.studio_pipeline_dir / "series" / "deep_dive" / "episode_catalog.md",
        config.catalog_index_path,
    ]
    for path in paths:
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8")
        for cells in _parse_md_rows(text, "## 二、"):
            if len(cells) < 2:
                continue
            ep_num = _strip_md(cells[0])
            title = _strip_md(cells[1])
            status = _strip_md(cells[-1]) if len(cells) >= 5 else ""
            if ep_num in seen_ep:
                continue
            seen_ep.add(ep_num)
            # Extract distinctive tokens (exam names + quoted/core topic phrases)
            tokens: set[str] = set()
            for tok in re.findall(r"[\u4e00-\u9fffA-Za-z0-9]{2,}", title):
                if tok not in {"专题", "作文", "全国", "新专题", "2020", "2021", "2022", "2023", "2024", "2025", "2026", "2027", "高三"}:
                    tokens.add(tok.lower())
            covered.append(
                {
                    "episode_id": ep_num,
                    "title": title,
                    "status": status,
                    "tokens": sorted(tokens),
                }
            )
    return covered


def _is_topic_covered(text: str, covered_topics: list[dict[str, Any]]) -> tuple[bool, str | None]:
    """Check whether a candidate exam/essay topic is already covered in the studio catalog."""
    haystack = text.lower()
    distinctive_exam_keys = (
        ("t8", ("t8", "岁月", "反省")),
        ("广州零模", ("广州", "马车")),
        ("异步编程", ("异步编程", "高并发")),
        ("本手妙手俗手", ("本手", "妙手", "俗手")),
        ("大观园题额", ("大观园", "移用", "化用")),
        ("体育之研究", ("体育之研究", "强与弱")),
        ("扬雄射箭", ("扬雄", "修身", "矫思")),
        ("可为与有为", ("可为与有为",)),
    )
    for ep in covered_topics:
        ep_title_lower = ep["title"].lower()
        for _label, anchors in distinctive_exam_keys:
            if any(a in ep_title_lower for a in anchors) and sum(1 for a in anchors if a in haystack) >= min(2, len(anchors)):
                return True, f"EP.{ep['episode_id']} {ep['title']}"
        # Strong direct substring match for core topic phrases
        for phrase in re.findall(r"[“《]([^”》]{3,12})[”》]", ep["title"]):
            if phrase.lower() in haystack:
                return True, f"EP.{ep['episode_id']} {ep['title']}"
    return False, None


def _load_local_mock_bank(config: AppConfig) -> list[dict[str, Any]]:
    """Read curated local mock exam candidates from topic_bank.md if present."""
    bank_path = config.studio_pipeline_dir / "series" / "deep_dive" / "topic_bank.md"
    if not bank_path.is_file():
        return []
    text = bank_path.read_text(encoding="utf-8")
    candidates: list[dict[str, Any]] = []
    for cells in _parse_md_rows(text, "## 总览速查表"):
        if len(cells) < 7:
            continue
        exam_name = _strip_md(cells[1])
        exam_date = _strip_md(cells[2])
        keywords = _strip_md(cells[3])
        structure = _strip_md(cells[4])
        subjects = _strip_md(cells[5])
        rating = _strip_md(cells[6])
        score = 88 if "S 级" in rating else (74 if "A+" in rating else 62)
        candidates.append(
            {
                "title": f"{exam_name}：{keywords}",
                "exam_name": exam_name,
                "exam_date": exam_date,
                "topic_keywords": keywords,
                "structure": structure,
                "subjects": subjects,
                "rating": rating,
                "source": "local_mock_exam_bank",
                "url": "",
                "score": score,
            }
        )
    return candidates


def _load_topic_reports(
    config: AppConfig,
    filter_terms: list[str],
) -> list[dict[str, Any]]:
    """Scan local <studio_root>/reports/*.md for matching topic clusters."""
    reports_dir = config.studio_root / "topic_reports" / "reports"
    if not reports_dir.is_dir():
        return []

    findings: list[dict[str, Any]] = []
    lowered_terms = [t.lower() for t in filter_terms if t.strip()]
    for md_file in sorted(reports_dir.glob("*.md")):
        try:
            content = md_file.read_text(encoding="utf-8", errors="replace")
        except Exception:
            continue
        clusters = re.findall(r"^###\s+\d+\.\s+(.+?)\s*$", content, re.MULTILINE)
        for cluster_title in clusters:
            if lowered_terms and not any(term in cluster_title.lower() or term in md_file.name.lower() for term in lowered_terms):
                continue
            findings.append(
                {
                    "title": cluster_title,
                    "source": "local_topic_report",
                    "report_file": str(md_file),
                    "url": "",
                    "score": 50,
                }
            )
    return findings


# ---------------------------------------------------------------------------
# Compliant public web / Bilibili / RSS search helpers (zero bypasses)
# ---------------------------------------------------------------------------


async def _query_bilibili_search(
    client: httpx.AsyncClient,
    keyword: str,
    limit: int = 5,
) -> tuple[list[dict[str, Any]], str]:
    """Query public Bilibili video search API gracefully (no anti-bot bypass)."""
    params = {
        "search_type": "video",
        "keyword": keyword,
        "order": "pubdate",
        "page": 1,
        "page_size": max(1, min(limit, 15)),
    }
    try:
        resp = await client.get(BILIBILI_SEARCH_API, params=params, headers=BILIBILI_API_HEADERS)
        if resp.status_code != 200:
            return [], f"http_{resp.status_code}"
        data = resp.json()
        code = data.get("code")
        if code != 0:
            return [], f"api_code_{code}"
        raw_items = (data.get("data") or {}).get("result") or []
        results: list[dict[str, Any]] = []
        for item in raw_items[:limit]:
            bvid = str(item.get("bvid") or "")
            title = _strip_html(str(item.get("title") or ""))
            if not title:
                continue
            pub_ts = item.get("pubdate")
            pub_str = (
                datetime.fromtimestamp(int(pub_ts), tz=CST).strftime("%Y-%m-%d")
                if isinstance(pub_ts, (int, float)) and pub_ts > 0
                else ""
            )
            results.append(
                {
                    "title": title,
                    "author": str(item.get("author") or ""),
                    "published_at": pub_str,
                    "plays": int(item.get("play") or 0),
                    "url": f"https://www.bilibili.com/video/{bvid}" if bvid else str(item.get("arcurl") or ""),
                    "query": keyword,
                    "source": "bilibili_public_search",
                    "score": 65,
                }
            )
        return results, "ok"
    except Exception as exc:
        logger.debug("Bilibili public search skipped for '%s': %s", keyword, exc)
        return [], f"error:{type(exc).__name__}"


async def _query_bing_rss(
    client: httpx.AsyncClient,
    keyword: str,
    limit: int = 5,
) -> tuple[list[dict[str, Any]], str]:
    """Query public Bing RSS search feed cleanly using XML parsing."""
    params = {"format": "rss", "q": keyword, "mkt": "zh-CN"}
    try:
        resp = await client.get(BING_RSS_SEARCH_URL, params=params, headers=DEFAULT_HEADERS)
        if resp.status_code != 200:
            return [], f"http_{resp.status_code}"
        body = resp.text
        if "<rss" not in body.lower() and "<item" not in body.lower():
            return [], "non_rss_response"
        root = ET.fromstring(body)
        items: list[dict[str, Any]] = []
        for elem in root.findall(".//item")[:limit]:
            title = (elem.findtext("title") or "").strip()
            link = (elem.findtext("link") or "").strip()
            desc = _strip_html(elem.findtext("description") or "")
            pub_date = (elem.findtext("pubDate") or "").strip()
            if not title:
                continue
            items.append(
                {
                    "title": title,
                    "snippet": desc[:200],
                    "published_at": pub_date,
                    "url": link,
                    "query": keyword,
                    "source": "web_rss_search",
                    "score": 60,
                }
            )
        return items, "ok"
    except Exception as exc:
        logger.debug("Web RSS search skipped for '%s': %s", keyword, exc)
        return [], f"error:{type(exc).__name__}"


# ---------------------------------------------------------------------------
# Public helper 1: scan_exam_hotspots_impl
# ---------------------------------------------------------------------------


async def scan_exam_hotspots_impl(
    keywords: list[str] | None = None,
    exam_targets: list[str] | None = None,
    max_results: int = 15,
    include_web: bool = True,
    use_cache: bool = True,
    config: AppConfig | None = None,
    storage: CreatorStorage | None = None,
) -> dict[str, Any]:
    """Scan upcoming 2027 mock exams & essay hotspots, deduplicated against covered episodes."""
    cfg = _resolve_config(config)
    max_results = max(1, min(int(max_results), 50))

    cache_payload = {
        "keywords": sorted(keywords or []),
        "exam_targets": sorted(exam_targets or []),
        "max_results": max_results,
        "include_web": include_web,
    }
    cache_key = "exam_hotspots:" + hashlib.sha256(
        json.dumps(cache_payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()[:16]

    if use_cache and storage is not None:
        cached = storage.get_hotspot_cache(cache_key, max_age_hours=6.0)
        if cached and isinstance(cached.get("results"), dict):
            result = dict(cached["results"])
            result["from_cache"] = True
            result["cache_fetched_at"] = cached["fetched_at"]
            return result

    radar = _load_schedule_radar(cfg)
    covered = _load_covered_topics(cfg)
    local_bank = _load_local_mock_bank(cfg)

    # Determine target exams & query terms
    if exam_targets:
        target_exams = [t.strip() for t in exam_targets if t.strip()]
    else:
        target_exams = [r["exam_name"] for r in radar[:5]] or [
            "郑州一测",
            "北京海淀高三期末",
            "广东佛山专题",
            "江苏南京盐城专题",
        ]

    base_keywords = [k.strip() for k in (keywords or []) if k.strip()]
    search_queries: list[str] = []
    if base_keywords:
        for kw in base_keywords[:4]:
            search_queries.append(kw)
    for exam in target_exams[:4]:
        q = f"2027 {exam} 写作 作文"
        if q not in search_queries:
            search_queries.append(q)
    if not search_queries:
        search_queries = ["2027 高三 专题 写作作文", "2027 高三 热点 写作作文"]

    raw_candidates: list[dict[str, Any]] = []
    source_status: dict[str, str] = {
        "schedule_radar": "ok" if radar else "not_found",
        "episode_catalog": "ok" if covered else "not_found",
        "local_mock_bank": "ok" if local_bank else "not_found",
    }

    # 1. Local mock exam bank candidates (filtered by keywords/targets if explicitly specified)
    explicit_terms = [t.lower() for t in (base_keywords + (exam_targets or [])) if t.strip()]
    for item in local_bank:
        blob = f"{item['title']} {item.get('subjects', '')} {item.get('structure', '')}".lower()
        if explicit_terms and not any(term in blob for term in explicit_terms):
            continue
        raw_candidates.append(item)

    # 2. Local topic_reports reports
    report_terms = explicit_terms or ["专题", "科普", "写作", "热点"]
    l30_hits = _load_topic_reports(cfg, report_terms)
    source_status["topic_reports"] = f"ok ({len(l30_hits)} matched)"
    raw_candidates.extend(l30_hits)

    # 3. Public open web & Bilibili search via httpx
    if include_web:
        bili_statuses: list[str] = []
        rss_statuses: list[str] = []
        async with httpx.AsyncClient(timeout=httpx.Timeout(10.0), follow_redirects=True) as client:
            for query in search_queries[:4]:
                bili_hits, b_st = await _query_bilibili_search(client, query, limit=5)
                bili_statuses.append(b_st)
                raw_candidates.extend(bili_hits)

                rss_hits, r_st = await _query_bing_rss(client, query, limit=5)
                rss_statuses.append(r_st)
                raw_candidates.extend(rss_hits)

        source_status["bilibili_public_search"] = "ok" if "ok" in bili_statuses else (bili_statuses[0] if bili_statuses else "skipped")
        source_status["web_rss_search"] = "ok" if "ok" in rss_statuses else (rss_statuses[0] if rss_statuses else "skipped")
    else:
        source_status["bilibili_public_search"] = "disabled"
        source_status["web_rss_search"] = "disabled"

    # Deduplicate & filter against already-covered episodes
    seen_titles: set[str] = set()
    fresh_candidates: list[dict[str, Any]] = []
    filtered_covered: list[dict[str, Any]] = []

    for cand in raw_candidates:
        title = str(cand.get("title") or "").strip()
        if not title:
            continue
        norm = _norm_key(title)
        if not norm or norm in seen_titles:
            continue
        seen_titles.add(norm)

        # Boost score if candidate matches a priority exam in schedule.md
        matched_priority = None
        score = int(cand.get("score") or 50)
        for rad in radar:
            exam_short = re.sub(r"（.*?）", "", rad["exam_name"]).strip()
            key_tokens = [tok for tok in re.split(r"[\s/]+", exam_short) if len(tok) >= 2]
            if any(tok in title for tok in key_tokens):
                matched_priority = rad["priority"]
                score = max(score, int(rad["priority_score"]))
                break

        is_cov, matched_ep = _is_topic_covered(
            f"{title} {cand.get('snippet', '')} {cand.get('exam_name', '')}",
            covered,
        )
        enriched = {
            **cand,
            "score": score,
            "matched_radar_priority": matched_priority,
            "already_covered": is_cov,
            "matched_episode": matched_ep,
        }
        if is_cov:
            filtered_covered.append(enriched)
        else:
            fresh_candidates.append(enriched)

    fresh_candidates.sort(key=lambda item: (item["score"], item.get("plays", 0)), reverse=True)
    top_candidates = fresh_candidates[:max_results]

    result: dict[str, Any] = {
        "status": "ok",
        "scanned_at": datetime.now(CST).strftime("%Y-%m-%d %H:%M:%S"),
        "from_cache": False,
        "queries": search_queries,
        "upcoming_priority_exams": radar,
        "covered_episodes_count": len(covered),
        "filtered_covered_count": len(filtered_covered),
        "candidate_count": len(top_candidates),
        "candidates": top_candidates,
        "filtered_covered_samples": [
            {"title": c["title"], "matched_episode": c["matched_episode"]}
            for c in filtered_covered[:10]
        ],
        "source_status": source_status,
    }

    if storage is not None:
        try:
            storage.save_hotspot_cache(cache_key, cache_payload, result)
        except Exception as exc:
            logger.warning("Failed to save hotspot cache: %s", exc)

    return result


scan_exam_hotspots = scan_exam_hotspots_impl


# ---------------------------------------------------------------------------
# Public helper 2: fetch_public_video_intel_impl
# ---------------------------------------------------------------------------


def _detect_url_platform(url: str) -> str:
    lowered = url.strip().lower()
    if _BV_RE.search(url) or "bilibili.com" in lowered or "b23.tv" in lowered:
        return "bilibili"
    if "douyin.com" in lowered or "iesdouyin.com" in lowered:
        return "douyin"
    if "xiaohongshu.com" in lowered or "xhslink.com" in lowered:
        return "xiaohongshu"
    return "other"


def _compute_engagement_ratios(stats: dict[str, int]) -> dict[str, float]:
    plays = int(stats.get("plays") or 0)
    if plays <= 0:
        return {}
    return {
        "like_rate_pct": round(stats.get("likes", 0) / plays * 100, 2),
        "coin_rate_pct": round(stats.get("coins", 0) / plays * 100, 2),
        "favorite_rate_pct": round(stats.get("favorites", 0) / plays * 100, 2),
        "share_rate_pct": round(stats.get("shares", 0) / plays * 100, 2),
        "comment_rate_pct": round(stats.get("comments", 0) / plays * 100, 2),
    }


def _extract_audience_questions(comments: list[dict[str, Any]]) -> list[dict[str, Any]]:
    questions: list[dict[str, Any]] = []
    for c in comments:
        content = str(c.get("content") or "").strip()
        if not content:
            continue
        if any(m in content for m in _QUESTION_MARKERS):
            questions.append(
                {
                    "author": c.get("author", ""),
                    "content": content,
                    "likes": c.get("likes", 0),
                }
            )
    return questions[:10]


def _extract_html_metadata(html_text: str) -> dict[str, Any]:
    """Extract OpenGraph, standard meta tags, and JSON-LD blocks from public HTML."""
    meta: dict[str, Any] = {}

    def _find_meta(prop_or_name: str) -> str:
        pat1 = re.compile(
            rf"""<meta[^>]+(?:property|name)=["']{re.escape(prop_or_name)}["'][^>]+content=["']([^"']+)["']""",
            re.IGNORECASE,
        )
        pat2 = re.compile(
            rf"""<meta[^>]+content=["']([^"']+)["'][^>]+(?:property|name)=["']{re.escape(prop_or_name)}["']""",
            re.IGNORECASE,
        )
        for pat in (pat1, pat2):
            m = pat.search(html_text)
            if m:
                return html.unescape(m.group(1)).strip()
        return ""

    title_m = re.search(r"<title[^>]*>(.*?)</title>", html_text, re.IGNORECASE | re.DOTALL)
    meta["title"] = _find_meta("og:title") or (_strip_html(title_m.group(1)) if title_m else "")
    meta["description"] = _find_meta("og:description") or _find_meta("description")
    meta["cover_url"] = _find_meta("og:image")
    meta["canonical_url"] = _find_meta("og:url")
    meta["keywords"] = _find_meta("keywords")

    # Extract JSON-LD if present
    ld_blocks: list[dict[str, Any]] = []
    for ld_m in re.finditer(
        r"""<script[^>]+type=["']application/ld\+json["'][^>]*>(.*?)</script>""",
        html_text,
        re.IGNORECASE | re.DOTALL,
    ):
        try:
            parsed = json.loads(ld_m.group(1).strip())
            if isinstance(parsed, dict):
                ld_blocks.append(parsed)
            elif isinstance(parsed, list):
                ld_blocks.extend(item for item in parsed if isinstance(item, dict))
        except Exception:
            continue
    meta["json_ld"] = ld_blocks
    return meta


def _try_yt_dlp_metadata(url: str) -> dict[str, Any] | None:
    """Invoke local yt-dlp --dump-json cleanly if available (no anti-bot bypass flags)."""
    yt_dlp = shutil.which("yt-dlp")
    if not yt_dlp:
        return None
    cmd = [
        yt_dlp,
        "--dump-json",
        "--no-download",
        "--no-playlist",
        "--no-warnings",
        "--socket-timeout",
        "10",
        url,
    ]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
            check=False,
        )
    except Exception:
        return None
    if proc.returncode != 0 or not proc.stdout.strip():
        return None
    first_line = next((ln for ln in proc.stdout.splitlines() if ln.strip().startswith("{")), "")
    if not first_line:
        return None
    try:
        data = json.loads(first_line)
        return data if isinstance(data, dict) else None
    except json.JSONDecodeError:
        return None


async def _fetch_bilibili_intel(
    url: str,
    *,
    include_comments: bool,
    max_comments: int,
) -> dict[str, Any]:
    """Fetch public Bilibili video metadata, stats, tags, subtitles, and top comments."""
    bvid_match = _BV_RE.search(url)
    resolved_url = url.strip()

    async with httpx.AsyncClient(timeout=httpx.Timeout(12.0), follow_redirects=True) as client:
        if not bvid_match and "b23.tv" in resolved_url.lower():
            try:
                head_resp = await client.get(resolved_url, headers=BILIBILI_API_HEADERS)
                resolved_url = str(head_resp.url)
                bvid_match = _BV_RE.search(resolved_url)
            except Exception as exc:
                return {
                    "status": "error",
                    "platform": "bilibili",
                    "url": url,
                    "message": f"解析 b23.tv 短链失败：{exc}",
                }

        if not bvid_match:
            return {
                "status": "error",
                "platform": "bilibili",
                "url": url,
                "message": "未能从链接中提取合法的 B 站 BV 号（如 BV1xxxxxxxxx）。",
            }

        bvid = bvid_match.group(1)
        canonical_url = f"https://www.bilibili.com/video/{bvid}"

        view_resp = await client.get(
            BILIBILI_VIEW_API,
            params={"bvid": bvid},
            headers=BILIBILI_API_HEADERS,
        )
        if view_resp.status_code != 200:
            return {
                "status": "auth_or_antibot_blocked" if view_resp.status_code in {403, 412, 429} else "error",
                "platform": "bilibili",
                "url": canonical_url,
                "video_id": bvid,
                "message": f"B 站公开接口返回 HTTP {view_resp.status_code}（未绕过风控）。",
            }

        view_json = view_resp.json()
        if view_json.get("code") != 0 or not isinstance(view_json.get("data"), dict):
            return {
                "status": "error",
                "platform": "bilibili",
                "url": canonical_url,
                "video_id": bvid,
                "message": f"B 站视频接口返回错误：code={view_json.get('code')} {view_json.get('message', '')}",
            }

        vdata = view_json["data"]
        aid = vdata.get("aid")
        cid = vdata.get("cid")
        stat_raw = vdata.get("stat") or {}
        owner = vdata.get("owner") or {}
        pub_ts = vdata.get("pubdate")
        pub_str = (
            datetime.fromtimestamp(int(pub_ts), tz=CST).strftime("%Y-%m-%d %H:%M:%S")
            if isinstance(pub_ts, (int, float)) and pub_ts > 0
            else ""
        )

        stats = {
            "plays": int(stat_raw.get("view") or 0),
            "likes": int(stat_raw.get("like") or 0),
            "coins": int(stat_raw.get("coin") or 0),
            "favorites": int(stat_raw.get("favorite") or 0),
            "shares": int(stat_raw.get("share") or 0),
            "comments": int(stat_raw.get("reply") or 0),
            "danmaku": int(stat_raw.get("danmaku") or 0),
        }

        # Tags
        tags: list[str] = []
        try:
            tags_resp = await client.get(
                BILIBILI_TAGS_API,
                params={"bvid": bvid},
                headers=BILIBILI_API_HEADERS,
            )
            if tags_resp.status_code == 200:
                tj = tags_resp.json()
                if tj.get("code") == 0 and isinstance(tj.get("data"), list):
                    tags = [str(t.get("tag_name") or "").strip() for t in tj["data"] if t.get("tag_name")]
        except Exception as exc:
            logger.debug("Bilibili tags fetch failed for %s: %s", bvid, exc)

        # Subtitles metadata (player/v2)
        subtitles: list[dict[str, Any]] = []
        if cid:
            try:
                pl_resp = await client.get(
                    BILIBILI_PLAYER_V2_API,
                    params={"bvid": bvid, "cid": cid},
                    headers=BILIBILI_API_HEADERS,
                )
                if pl_resp.status_code == 200:
                    pj = pl_resp.json()
                    sub_list = ((pj.get("data") or {}).get("subtitle") or {}).get("subtitles") or []
                    for sub in sub_list:
                        sub_url = str(sub.get("subtitle_url") or "")
                        if sub_url.startswith("//"):
                            sub_url = f"https:{sub_url}"
                        subtitles.append(
                            {
                                "lan": sub.get("lan", ""),
                                "lan_doc": sub.get("lan_doc", ""),
                                "url": sub_url,
                            }
                        )
            except Exception as exc:
                logger.debug("Bilibili subtitle metadata fetch failed for %s: %s", bvid, exc)

        # Top comments (public API, clean fallback on auth/rate-limit codes)
        top_comments: list[dict[str, Any]] = []
        comments_status = "skipped"
        if include_comments and aid:
            try:
                cmt_resp = await client.get(
                    BILIBILI_REPLY_API,
                    params={"type": 1, "oid": aid, "sort": 2, "ps": max(1, min(max_comments, 20)), "pn": 1},
                    headers=BILIBILI_API_HEADERS,
                )
                if cmt_resp.status_code == 200:
                    cj = cmt_resp.json()
                    if cj.get("code") == 0:
                        replies = (cj.get("data") or {}).get("replies") or []
                        for r in replies[:max_comments]:
                            member = r.get("member") or {}
                            content = ((r.get("content") or {}).get("message") or "").strip()
                            if not content:
                                continue
                            ctime = r.get("ctime")
                            c_str = (
                                datetime.fromtimestamp(int(ctime), tz=CST).strftime("%Y-%m-%d %H:%M")
                                if isinstance(ctime, (int, float)) and ctime > 0
                                else ""
                            )
                            top_comments.append(
                                {
                                    "comment_id": str(r.get("rpid") or ""),
                                    "author": str(member.get("uname") or ""),
                                    "content": content,
                                    "likes": int(r.get("like") or 0),
                                    "reply_count": int(r.get("rcount") or 0),
                                    "created_at": c_str,
                                }
                            )
                        comments_status = "ok"
                    else:
                        comments_status = f"api_code_{cj.get('code')}"
                else:
                    comments_status = f"http_{cmt_resp.status_code}"
            except Exception as exc:
                comments_status = f"error:{type(exc).__name__}"

        title = str(vdata.get("title") or "").strip()
        desc = str(vdata.get("desc") or "").strip()
        ratios = _compute_engagement_ratios(stats)
        questions = _extract_audience_questions(top_comments)

        benchmark_notes: list[str] = []
        if ratios.get("favorite_rate_pct", 0) >= 3.0:
            benchmark_notes.append(f"高收藏率（{ratios['favorite_rate_pct']}%）：干货/备考价值突出。")
        if ratios.get("share_rate_pct", 0) >= 1.5:
            benchmark_notes.append(f"高转发率（{ratios['share_rate_pct']}%）：社交传播/共鸣钩子强。")
        if questions:
            benchmark_notes.append(f"评论区提取到 {len(questions)} 条观众高频追问，可直接用于下期立意或置顶互动。")

        return {
            "status": "ok",
            "platform": "bilibili",
            "url": canonical_url,
            "video_id": bvid,
            "aid": aid,
            "title": title,
            "author": str(owner.get("name") or ""),
            "author_mid": owner.get("mid"),
            "description": desc,
            "hook_preview": desc[:200],
            "published_at": pub_str,
            "duration_seconds": int(vdata.get("duration") or 0),
            "partition": str(vdata.get("tname") or ""),
            "cover_url": str(vdata.get("pic") or ""),
            "tags": tags,
            "stats": stats,
            "engagement_ratios": ratios,
            "subtitles": subtitles,
            "comments_status": comments_status,
            "top_comments": top_comments,
            "audience_questions": questions,
            "benchmark_notes": benchmark_notes,
            "source": "bilibili_public_api",
        }


async def _fetch_generic_video_intel(
    url: str,
    platform: str,
) -> dict[str, Any]:
    """Fetch public OpenGraph / JSON-LD metadata via httpx (optional clean yt-dlp fallback; zero bypasses)."""
    clean_url = url.strip()
    meta: dict[str, Any] = {}
    anti_bot_detected = False
    http_status: int | None = None

    async with httpx.AsyncClient(timeout=httpx.Timeout(12.0), follow_redirects=True) as client:
        try:
            resp = await client.get(clean_url, headers=DEFAULT_HEADERS)
            http_status = resp.status_code
            body = resp.text or ""
            lowered = body.lower()
            if resp.status_code in {403, 429} or any(marker in lowered for marker in _ANTIBOT_MARKERS):
                anti_bot_detected = True
            meta = _extract_html_metadata(body)
            clean_url = str(resp.url)
        except Exception as exc:
            logger.debug("HTTP metadata fetch failed for %s: %s", url, exc)

    title = str(meta.get("title") or "").strip()
    description = str(meta.get("description") or "").strip()
    cover_url = str(meta.get("cover_url") or "").strip()
    author = ""
    duration_seconds: int | None = None
    tags: list[str] = [
        t.strip() for t in re.split(r"[,，\s]+", str(meta.get("keywords") or "")) if t.strip()
    ]
    stats: dict[str, int] = {}
    source = "html_metadata"

    # Enrich from JSON-LD if available
    for ld in meta.get("json_ld") or []:
        if not title and ld.get("name"):
            title = str(ld["name"]).strip()
        if not description and ld.get("description"):
            description = str(ld["description"]).strip()
        if not author:
            ld_author = ld.get("author")
            if isinstance(ld_author, dict):
                author = str(ld_author.get("name") or "")
            elif isinstance(ld_author, str):
                author = ld_author

    # Clean yt-dlp metadata fallback only when HTML lacked core fields and no anti-bot gate was hit
    if (not title or not stats) and not anti_bot_detected:
        yt_data = _try_yt_dlp_metadata(clean_url)
        if yt_data:
            source = "yt_dlp"
            title = title or str(yt_data.get("title") or "").strip()
            description = description or str(yt_data.get("description") or "").strip()
            author = author or str(yt_data.get("uploader") or yt_data.get("channel") or "").strip()
            cover_url = cover_url or str(yt_data.get("thumbnail") or "").strip()
            if yt_data.get("duration") is not None:
                duration_seconds = int(round(float(yt_data["duration"])))
            if isinstance(yt_data.get("tags"), list) and yt_data["tags"]:
                tags = [str(t).strip() for t in yt_data["tags"] if str(t).strip()]
            stats = {
                "plays": int(yt_data.get("view_count") or 0),
                "likes": int(yt_data.get("like_count") or 0),
                "comments": int(yt_data.get("comment_count") or 0),
                "shares": int(yt_data.get("repost_count") or 0),
            }

    if anti_bot_detected and not title:
        return {
            "status": "auth_or_antibot_blocked",
            "platform": platform,
            "url": clean_url,
            "http_status": http_status,
            "anti_bot_detected": True,
            "message": (
                f"{platform} 页面触发登录/反爬验证（HTTP {http_status}），已按合规原则停止采集，"
                "建议在已登录的浏览器中人工打开查看。"
            ),
            "source": source,
        }

    parsed_url = urllib.parse.urlparse(clean_url)
    path_parts = [p for p in parsed_url.path.split("/") if p]
    video_id = path_parts[-1] if path_parts else ""

    status = "ok" if title else ("partial" if description or cover_url else "auth_or_antibot_blocked")
    return {
        "status": status,
        "platform": platform,
        "url": clean_url,
        "video_id": video_id,
        "title": title,
        "author": author,
        "description": description,
        "hook_preview": description[:200],
        "duration_seconds": duration_seconds,
        "cover_url": cover_url,
        "tags": tags,
        "stats": stats,
        "engagement_ratios": _compute_engagement_ratios(stats),
        "subtitles": [],
        "top_comments": [],
        "audience_questions": [],
        "anti_bot_detected": anti_bot_detected,
        "benchmark_notes": (
            ["页面存在登录/反爬门控，仅返回公开元信息。"] if anti_bot_detected else []
        ),
        "source": source,
    }


async def fetch_public_video_intel_impl(
    url: str,
    include_comments: bool = True,
    max_comments: int = 20,
    config: AppConfig | None = None,
    storage: CreatorStorage | None = None,
) -> dict[str, Any]:
    """Fetch structured public video benchmarking intel for Bilibili, Douyin, Xiaohongshu, or web URLs."""
    _ = _resolve_config(config)
    clean_url = (url or "").strip()
    if not clean_url:
        return {"status": "error", "message": "url 参数不能为空。"}

    platform = _detect_url_platform(clean_url)
    if platform == "bilibili":
        result = await _fetch_bilibili_intel(
            clean_url,
            include_comments=include_comments,
            max_comments=max(1, min(int(max_comments), 50)),
        )
    else:
        result = await _fetch_generic_video_intel(clean_url, platform=platform)

    if storage is not None and result.get("status") in {"ok", "partial"}:
        cache_key = "video_intel:" + hashlib.sha256(clean_url.encode("utf-8")).hexdigest()[:16]
        try:
            storage.save_hotspot_cache(cache_key, {"url": clean_url, "platform": platform}, result)
        except Exception as exc:
            logger.debug("Failed to cache video intel: %s", exc)

    return result


fetch_public_video_intel = fetch_public_video_intel_impl


# ---------------------------------------------------------------------------
# FastMCP tool registration
# ---------------------------------------------------------------------------


def register_intel_tools(
    mcp: FastMCP,
    config: AppConfig,
    storage: CreatorStorage | None = None,
) -> None:
    """Register exam hotspot radar and public video intelligence MCP tools."""

    @mcp.tool(name="scan_exam_hotspots")
    async def scan_exam_hotspots_tool(
        keywords: list[str] | None = None,
        exam_targets: list[str] | None = None,
        max_results: int = 15,
        include_web: bool = True,
        use_cache: bool = True,
    ) -> dict[str, Any]:
        """Scan upcoming 2027 mock exams and fresh essay topics, deduplicated against studio catalog."""
        return await scan_exam_hotspots_impl(
            keywords=keywords,
            exam_targets=exam_targets,
            max_results=max_results,
            include_web=include_web,
            use_cache=use_cache,
            config=config,
            storage=storage,
        )

    @mcp.tool(name="fetch_public_video_intel")
    async def fetch_public_video_intel_tool(
        url: str,
        include_comments: bool = True,
        max_comments: int = 20,
    ) -> dict[str, Any]:
        """Fetch public benchmarking intel (title, stats, tags, subtitles, top comments) for a video URL."""
        return await fetch_public_video_intel_impl(
            url=url,
            include_comments=include_comments,
            max_comments=max_comments,
            config=config,
            storage=storage,
        )
