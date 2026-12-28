"""Studio operations tools: real asset parsing, QC + ffprobe checks, index parsing, and safe ledger sync."""

from __future__ import annotations

import ast
import difflib
import json
import logging
import os
import re
import shutil
import subprocess
from datetime import datetime
from pathlib import Path
from typing import Any

from mcp.server.fastmcp import FastMCP

from creator_mcp.config import AppConfig
from creator_mcp.models import (
    ChapterItem,
    EpisodePackage,
    PlatformName,
    PublishPayload,
)
from creator_mcp.platforms.base import check_zero_episode_number_rule
from creator_mcp.storage import CreatorStorage

logger = logging.getLogger("creator_mcp.tools.studio_ops")

DEFAULT_BANNED_WORDS: tuple[str, ...] = (
    "二手平台",
    "微信",
    "加我",
    "私信领",
    "链接",
    "购买",
    "拍下",
    "淘宝",
    "拼多多",
    "QQ",
)

PLATFORM_CN_LABELS: dict[PlatformName, str] = {
    "bilibili": "B站",
    "douyin": "抖音",
    "xiaohongshu": "小红书",
    "wechat_channels": "视频号",
}

SERIES_ALIASES: dict[str, str] = {
    "auto": "auto",
    "deep_dive": "deep_dive",
    "main": "deep_dive",
    "深度解析": "deep_dive",
    "专题": "deep_dive",
    "long_form": "long_form",
    "portrait": "long_form",
    "portraits": "long_form",
    "长片专栏": "long_form",
    "长片": "long_form",
    "shorts": "shorts",
    "short": "shorts",
    "短片": "shorts",
    "短片引流": "shorts",
    "science_lab": "science_lab",
    "secondary": "science_lab",
    "科普": "science_lab",
    "科普实验室": "science_lab",
}

_SECTION_RE = re.compile(r"^={3,}\s*(.+?)\s*={3,}\s*$", re.MULTILINE)
_MAJOR_XHS_SPLIT_RE = re.compile(r"^={6,}\s*([一二三四]、\s*[^\r\n=]+?)\s*={6,}\s*$", re.MULTILINE)
_TIMESTAMP_LINE_RE = re.compile(r"^\s*(?:(\d{1,2}):)?(\d{1,2}):(\d{2})\s+(.+?)\s*$", re.MULTILINE)
_HASHTAG_RE = re.compile(r"#([^\s#，。！？、；：（）()\[\]【】]+)")
_CONFIG_LINE_RE = re.compile(r"^[·•\-]\s*([^：:]+?)\s*[：:]\s*(.+?)\s*$")
_DURATION_IN_NAME_RE = re.compile(r"(\d+)m(\d{1,2})s", re.IGNORECASE)
_COVER_EP_LEAK_RE = re.compile(r"(?:EP\.?\s*\d+|第\s*\d+\s*[期集话])", re.IGNORECASE)
_SHORT_PLAT_HEADER_RE = re.compile(
    r"={8,}\r?\n【([一二三四])、\s*(抖音|小红书|B\s*站|视频号)】[^\r\n]*\r?\n={8,}"
)
_NUMBERED_OPTION_RE = re.compile(r"^\s*1[\.、]\s*(.+?)\s*$")


# ---------------------------------------------------------------------------
# Internal helpers: config, binaries, ffprobe / ffmpeg, banned words
# ---------------------------------------------------------------------------


def _resolve_config(config: AppConfig | None) -> AppConfig:
    return config if config is not None else AppConfig()


def _find_binary(name: str, config: AppConfig) -> str | None:
    """Locate ffprobe / ffmpeg in PATH or studio's D-drive tools directory."""
    found = shutil.which(name)
    if found:
        return found

    exe_name = f"{name}.exe" if os.name == "nt" else name
    candidates = [
        config.studio_root / "tools" / "ffmpeg" / "ffmpeg-master-latest-win64-gpl" / "bin" / exe_name,
        config.studio_root / "tools" / "ffmpeg" / "bin" / exe_name,
    ]
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)

    ffmpeg_root = config.studio_root / "tools" / "ffmpeg"
    if ffmpeg_root.is_dir():
        for hit in ffmpeg_root.rglob(exe_name):
            if hit.is_file():
                return str(hit)
    return None


def load_studio_banned_words(config: AppConfig | None = None) -> list[str]:
    """Load BANNED_WORDS directly from <studio_root>/studio/pipeline/qc.py (AST-safe)."""
    cfg = _resolve_config(config)
    qc_path = cfg.studio_pipeline_dir / "pipeline" / "qc.py"
    if qc_path.is_file():
        try:
            tree = ast.parse(qc_path.read_text(encoding="utf-8"))
            for node in tree.body:
                if isinstance(node, ast.Assign):
                    for target in node.targets:
                        if isinstance(target, ast.Name) and target.id == "BANNED_WORDS":
                            value = ast.literal_eval(node.value)
                            if isinstance(value, (list, tuple)):
                                words = [str(w).strip() for w in value if str(w).strip()]
                                if words:
                                    return words
        except Exception as exc:
            logger.warning("Failed to parse BANNED_WORDS from %s: %s", qc_path, exc)
    return list(DEFAULT_BANNED_WORDS)


def _parse_fps(rate_str: str | None) -> float | None:
    if not rate_str or rate_str in {"0/0", "0"}:
        return None
    if "/" in rate_str:
        num_s, den_s = rate_str.split("/", 1)
        try:
            den = float(den_s)
            if den == 0:
                return None
            return round(float(num_s) / den, 3)
        except ValueError:
            return None
    try:
        return round(float(rate_str), 3)
    except ValueError:
        return None


def probe_video_media(
    video_path: str | Path,
    config: AppConfig | None = None,
) -> dict[str, Any]:
    """Probe a video file via ffprobe and return structured technical metrics."""
    cfg = _resolve_config(config)
    path = Path(video_path)
    if not path.is_file():
        return {
            "exists": False,
            "ffprobe_available": False,
            "video_path": str(path),
            "error": f"视频文件不存在：{path}",
        }

    ffprobe = _find_binary("ffprobe", cfg)
    size_bytes = path.stat().st_size
    if not ffprobe:
        fallback_dur = _duration_from_filename(path.name)
        return {
            "exists": True,
            "ffprobe_available": False,
            "video_path": str(path),
            "file_size_bytes": size_bytes,
            "file_size_mb": round(size_bytes / (1024 * 1024), 2),
            "duration_seconds": fallback_dur,
            "error": "未找到 ffprobe，已回退文件名时长估算。",
        }

    cmd = [
        ffprobe,
        "-v",
        "quiet",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        str(path),
    ]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            check=False,
        )
    except Exception as exc:
        return {
            "exists": True,
            "ffprobe_available": True,
            "video_path": str(path),
            "file_size_bytes": size_bytes,
            "file_size_mb": round(size_bytes / (1024 * 1024), 2),
            "error": f"ffprobe 执行失败：{exc}",
        }

    if proc.returncode != 0 or not proc.stdout.strip():
        return {
            "exists": True,
            "ffprobe_available": True,
            "video_path": str(path),
            "file_size_bytes": size_bytes,
            "file_size_mb": round(size_bytes / (1024 * 1024), 2),
            "error": f"ffprobe 返回码 {proc.returncode}: {proc.stderr.strip()[:300]}",
        }

    try:
        raw = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        return {
            "exists": True,
            "ffprobe_available": True,
            "video_path": str(path),
            "error": f"ffprobe JSON 解析失败：{exc}",
        }

    streams = raw.get("streams", [])
    fmt = raw.get("format", {})
    v_stream = next((s for s in streams if s.get("codec_type") == "video"), None)
    a_stream = next((s for s in streams if s.get("codec_type") == "audio"), None)

    def _to_float(val: Any) -> float | None:
        if val is None:
            return None
        try:
            return float(val)
        except (TypeError, ValueError):
            return None

    fmt_dur = _to_float(fmt.get("duration"))
    v_dur = _to_float(v_stream.get("duration")) if v_stream else None
    a_dur = _to_float(a_stream.get("duration")) if a_stream else None
    duration = fmt_dur if fmt_dur is not None else (v_dur if v_dur is not None else a_dur)
    av_diff = round(abs(v_dur - a_dur), 4) if (v_dur is not None and a_dur is not None) else None

    width = int(v_stream["width"]) if v_stream and v_stream.get("width") else None
    height = int(v_stream["height"]) if v_stream and v_stream.get("height") else None
    fps = (
        _parse_fps(v_stream.get("avg_frame_rate")) or _parse_fps(v_stream.get("r_frame_rate"))
        if v_stream
        else None
    )
    bit_rate = _to_float(fmt.get("bit_rate"))

    return {
        "exists": True,
        "ffprobe_available": True,
        "video_path": str(path),
        "file_size_bytes": size_bytes,
        "file_size_mb": round(size_bytes / (1024 * 1024), 2),
        "width": width,
        "height": height,
        "resolution": f"{width}x{height}" if width and height else None,
        "codec": v_stream.get("codec_name") if v_stream else None,
        "fps": fps,
        "pix_fmt": v_stream.get("pix_fmt") if v_stream else None,
        "color_primaries": v_stream.get("color_primaries") if v_stream else None,
        "color_space": v_stream.get("color_space") if v_stream else None,
        "color_transfer": v_stream.get("color_transfer") if v_stream else None,
        "color_range": v_stream.get("color_range") if v_stream else None,
        "duration_seconds": round(duration, 3) if duration is not None else None,
        "video_duration_seconds": round(v_dur, 3) if v_dur is not None else None,
        "audio_duration_seconds": round(a_dur, 3) if a_dur is not None else None,
        "av_diff_seconds": av_diff,
        "has_audio": a_stream is not None,
        "audio_codec": a_stream.get("codec_name") if a_stream else None,
        "audio_sample_rate": int(a_stream["sample_rate"]) if a_stream and a_stream.get("sample_rate") else None,
        "audio_channels": int(a_stream["channels"]) if a_stream and a_stream.get("channels") else None,
        "bit_rate_kbps": round(bit_rate / 1000.0, 1) if bit_rate else None,
    }


def _probe_loudness_ebur128(video_path: str | Path, config: AppConfig) -> dict[str, Any]:
    """Run optional EBU R128 loudness measurement via ffmpeg."""
    ffmpeg = _find_binary("ffmpeg", config)
    if not ffmpeg:
        return {"available": False, "error": "未找到 ffmpeg，跳过 EBU R128 响度体检。"}

    null_sink = "NUL" if os.name == "nt" else "/dev/null"
    cmd = [
        ffmpeg,
        "-hide_banner",
        "-nostats",
        "-i",
        str(video_path),
        "-vn",
        "-af",
        "ebur128=peak=true",
        "-f",
        "null",
        null_sink,
    ]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
            check=False,
        )
    except Exception as exc:
        return {"available": True, "error": f"EBU R128 响度分析失败：{exc}"}

    stderr = proc.stderr or ""
    integrated_matches = re.findall(r"I:\s*(-?\d+(?:\.\d+)?)\s*LUFS", stderr)
    lra_matches = re.findall(r"LRA:\s*(-?\d+(?:\.\d+)?)\s*LU", stderr)
    peak_matches = re.findall(r"Peak:\s*(-?\d+(?:\.\d+)?)\s*dBFS", stderr)

    integrated_lufs = float(integrated_matches[-1]) if integrated_matches else None
    lra_lu = float(lra_matches[-1]) if lra_matches else None
    true_peak_dbfs = float(peak_matches[-1]) if peak_matches else None

    status = "pass"
    note = "响度在推荐平台范围内（-20 ~ -12 LUFS）。"
    if integrated_lufs is None:
        status = "warn"
        note = "未能从 ffmpeg 输出解析集成响度。"
    elif integrated_lufs < -22.0 or integrated_lufs > -10.0:
        status = "warn"
        note = f"集成响度 {integrated_lufs:.1f} LUFS 偏离主流平台目标（建议 -16 ~ -14 LUFS）。"

    return {
        "available": True,
        "status": status,
        "integrated_lufs": integrated_lufs,
        "loudness_range_lu": lra_lu,
        "true_peak_dbfs": true_peak_dbfs,
        "note": note,
    }


def _duration_from_filename(name: str) -> float | None:
    match = _DURATION_IN_NAME_RE.search(name)
    if not match:
        return None
    return float(int(match.group(1)) * 60 + int(match.group(2)))


# ---------------------------------------------------------------------------
# Copy text parsing helpers
# ---------------------------------------------------------------------------


def _clean_ref_value(raw: str) -> str:
    """Strip inline parenthetical hints (file size, notes) and backticks from config lines."""
    val = raw.strip().strip("`").strip()
    val = re.sub(r"[（(][^（）()]*[）)]\s*$", "", val).strip()
    # Handle cases with multiple parentheticals or trailing notes
    val = re.split(r"[（(](?:约|仅|\d|或|建议|支持|含)", val, maxsplit=1)[0].strip()
    return val.strip("`").strip()


def _parse_config_header(text: str) -> dict[str, str]:
    """Parse `· key：value` lines appearing before the first `===` section."""
    first_section = _SECTION_RE.search(text)
    major_section = _MAJOR_XHS_SPLIT_RE.search(text)
    cut_positions = [m.start() for m in (first_section, major_section) if m]
    header_text = text[: min(cut_positions)] if cut_positions else text

    cfg: dict[str, str] = {}
    for line in header_text.splitlines():
        m = _CONFIG_LINE_RE.match(line.strip())
        if not m:
            continue
        key = m.group(1).strip()
        val = m.group(2).strip()
        if key not in cfg:
            cfg[key] = val
    return cfg


def _extract_xhs_video_subblock(text: str) -> tuple[str, str | None]:
    """For legacy XHS copy files containing both 图文笔记 & 视频笔记, isolate 视频笔记."""
    matches = list(_MAJOR_XHS_SPLIT_RE.finditer(text))
    if not matches:
        return text, None

    for idx, m in enumerate(matches):
        heading = m.group(1)
        if "视频笔记" in heading:
            start = m.end()
            end = matches[idx + 1].start() if idx + 1 < len(matches) else len(text)
            return text[start:end], heading
    return text, None


def _split_sections(text: str) -> list[tuple[str, str]]:
    """Split a standard copy text into (section_heading, section_body) pairs."""
    matches = list(_SECTION_RE.finditer(text))
    sections: list[tuple[str, str]] = []
    for idx, m in enumerate(matches):
        heading = m.group(1).strip()
        start = m.end()
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(text)
        body = text[start:end].strip()
        sections.append((heading, body))
    return sections


def _extract_recommended_title(body: str) -> str:
    """Pick option 1 from a 3-choice numbered list, or the first non-empty line."""
    lines = [ln.strip() for ln in body.splitlines() if ln.strip()]
    if not lines:
        return ""
    m = _NUMBERED_OPTION_RE.match(lines[0])
    if m:
        return m.group(1).strip()
    return lines[0]


def _extract_tags_from_text(text: str) -> list[str]:
    """Extract unique hashtags (without `#`) preserving order."""
    seen: set[str] = set()
    tags: list[str] = []
    for raw in _HASHTAG_RE.findall(text):
        tag = raw.strip()
        if not tag:
            continue
        key = tag.lower()
        if key not in seen:
            seen.add(key)
            tags.append(tag)
    return tags


def _split_comma_tags(body: str) -> list[str]:
    """Split comma/newline-delimited Bilibili tags."""
    raw_items = re.split(r"[,，、\r\n]+", body)
    seen: set[str] = set()
    tags: list[str] = []
    for item in raw_items:
        cleaned = item.strip().lstrip("#").strip()
        if not cleaned:
            continue
        key = cleaned.lower()
        if key not in seen:
            seen.add(key)
            tags.append(cleaned)
    return tags


def _strip_trailing_hashtag_lines(body: str) -> str:
    """Remove trailing pure-hashtag lines from description to avoid duplicating tags."""
    lines = body.splitlines()
    while lines and not lines[-1].strip():
        lines.pop()
    while lines:
        stripped = lines[-1].strip()
        without_tags = _HASHTAG_RE.sub("", stripped).strip()
        if stripped.startswith("#") and not without_tags:
            lines.pop()
            while lines and not lines[-1].strip():
                lines.pop()
        else:
            break
    # Also strip trailing inline hashtags at the very end of the last line if >2 hashtags appended.
    if lines:
        last = lines[-1]
        trailing = re.search(r"(\s+#[^\s#]+){2,}\s*$", last)
        if trailing:
            lines[-1] = last[: trailing.start()].rstrip()
    return "\n".join(lines).strip()


def _parse_chapters(text: str) -> list[ChapterItem]:
    """Parse MM:SS or HH:MM:SS chapter timestamps into ChapterItem objects."""
    chapters: list[ChapterItem] = []
    seen_seconds: set[int] = set()
    for m in _TIMESTAMP_LINE_RE.finditer(text):
        hours = int(m.group(1)) if m.group(1) else 0
        minutes = int(m.group(2))
        seconds = int(m.group(3))
        title = m.group(4).strip()
        total_seconds = hours * 3600 + minutes * 60 + seconds
        if total_seconds in seen_seconds:
            continue
        seen_seconds.add(total_seconds)
        ts = f"{hours:02d}:{minutes:02d}:{seconds:02d}" if hours else f"{minutes:02d}:{seconds:02d}"
        chapters.append(ChapterItem(timestamp=ts, seconds=total_seconds, title=title))
    chapters.sort(key=lambda item: item.seconds)
    return chapters


def _synthesize_wechat_short_title(title: str, description: str) -> str:
    """Synthesize a compliant 6–16 char WeChat Channels short_title when absent in copy."""
    seed = title.strip()
    if not seed:
        seed = next((ln.strip() for ln in description.splitlines() if ln.strip()), "")

    def _clean_phrase(raw: str) -> str:
        s = re.sub(r"【[^】]*】", "", raw)
        s = re.sub(r"\bEP\.?\s*\d+\b", "", s, flags=re.IGNORECASE)
        s = re.sub(r"第\s*\d+\s*[期集话]", "", s)
        s = re.sub(r"长片\s*\d+", "", s)
        s = re.sub(r"[《》“”\"'‘’！!？?：:，,。\.、｜|·—\-\s🏛️🏮🔥👇👉]+", "", s)
        return s

    # Prefer natural first clause or quoted title if it fits 6-16 chars cleanly
    clauses = [c.strip() for c in re.split(r"[！!？?。\n｜|]", seed) if c.strip()]
    for clause in clauses:
        cand = _clean_phrase(clause)
        if len(cand) > 16:
            cand = re.sub(r"^20\d{2}届?", "", cand)
        if 6 <= len(cand) <= 16:
            return cand

    quoted = re.findall(r"《([^》]{4,24})》", seed + " " + description)
    for q in quoted:
        cand = _clean_phrase(q)
        if 6 <= len(cand) <= 16:
            return cand

    cleaned = _clean_phrase(seed)
    if len(cleaned) > 16:
        cleaned = re.sub(r"^20\d{2}届?", "", cleaned)
    if len(cleaned) > 16:
        cleaned = cleaned[:16]
    if len(cleaned) < 6:
        fallback = re.sub(r"[^\w\u4e00-\u9fff]+", "", description)[:12]
        cleaned = (cleaned + fallback)[:12]
    return cleaned


def _resolve_media_path(
    raw_ref: str | None,
    *,
    search_roots: list[Path],
    fallback_dirs: list[Path] | None = None,
    fallback_globs: list[str] | None = None,
) -> str | None:
    """Resolve a relative video/cover reference from copy text against real D-drive directories."""
    if raw_ref:
        cleaned = _clean_ref_value(raw_ref)
        # Normalize Windows/POSIX separators
        rel = Path(cleaned.replace("\\", os.sep).replace("/", os.sep))
        if rel.is_absolute() and rel.is_file():
            return str(rel)
        for root in search_roots:
            candidate = root / rel
            if candidate.is_file():
                return str(candidate)
            by_name = root / rel.name
            if by_name.is_file():
                return str(by_name)

    if fallback_dirs and fallback_globs:
        for directory in fallback_dirs:
            if not directory.is_dir():
                continue
            for pattern in fallback_globs:
                matches = sorted(directory.glob(pattern))
                for hit in matches:
                    if hit.is_file():
                        return str(hit)
    return None


def _parse_standard_platform_file(
    txt_path: Path,
    platform: PlatformName,
    *,
    series: str,
    episode_id: str,
    account: str,
    search_roots: list[Path],
    video_fallback_dirs: list[Path],
    video_fallback_globs: list[str],
    cover_fallback_dirs: list[Path],
    cover_fallback_globs: list[str],
) -> tuple[PublishPayload, list[ChapterItem], list[str]]:
    """Parse one standard per-platform `.txt` copy file into a PublishPayload."""
    raw_text = txt_path.read_text(encoding="utf-8")
    cfg = _parse_config_header(raw_text)
    notes: list[str] = []

    work_text = raw_text
    if platform == "xiaohongshu":
        sub_text, sub_heading = _extract_xhs_video_subblock(raw_text)
        if sub_heading:
            work_text = sub_text
            notes.append(f"小红书文案含历史图文/视频双区块，已按铁律提取「{sub_heading.strip()}」。")
            # Extract inline video/cover hint from sub_heading if present
            vid_hint = re.search(r"([\w\\/\u4e00-\u9fff_\-]+\.mp4)", sub_heading, re.IGNORECASE)
            if vid_hint and "视频文件" not in cfg and "上传视频" not in cfg:
                cfg["视频文件"] = vid_hint.group(1)
            cov_hint = re.search(r"([\w\\/\u4e00-\u9fff_\-]+\.(?:png|jpg|jpeg))", sub_heading, re.IGNORECASE)
            if cov_hint and "封面文件" not in cfg and "上传封面" not in cfg:
                cfg["封面文件"] = cov_hint.group(1)

    sections = _split_sections(work_text)

    title = ""
    short_title = ""
    description = ""
    tags: list[str] = []
    pinned_comment: str | None = None
    chapters: list[ChapterItem] = []

    for heading, body in sections:
        if not body:
            continue
        if "置顶评论" in heading:
            pinned_comment = body.strip()
        elif "标签" in heading and "正文" not in heading and "描述" not in heading:
            tags = _split_comma_tags(body)
        elif "短标题" in heading:
            extracted = _extract_recommended_title(body)
            if platform == "wechat_channels":
                short_title = extracted
                if not title:
                    title = extracted
            else:
                title = extracted
        elif "标题/描述" in heading or "标题与正文" in heading:
            tags = tags or _extract_tags_from_text(body)
            clean_desc = _strip_trailing_hashtag_lines(body)
            description = clean_desc
            first_line = next((ln.strip() for ln in clean_desc.splitlines() if ln.strip()), "")
            if platform == "douyin":
                title = first_line[:30] if len(first_line) > 30 else first_line
            elif platform == "wechat_channels":
                title = first_line
        elif "标题" in heading:
            title = _extract_recommended_title(body)
        elif any(k in heading for k in ("简介", "正文", "描述")):
            if "标签" in heading or "#" in body:
                parsed_tags = _extract_tags_from_text(body)
                if parsed_tags and not tags:
                    tags = parsed_tags
            chapters_in_body = _parse_chapters(body)
            if chapters_in_body:
                chapters = chapters_in_body
            if platform == "bilibili":
                description = body.strip()
            else:
                description = _strip_trailing_hashtag_lines(body)

    # Extract tags from description if still empty
    if not tags and description:
        tags = _extract_tags_from_text(description)

    # Platform-specific hygiene & metadata
    extra: dict[str, Any] = {"copy_file": str(txt_path)}
    if platform == "douyin" and len(tags) > 5:
        extra["all_parsed_tags"] = list(tags)
        notes.append(f"抖音文案原含 {len(tags)} 个话题，已按铁律截断保留前 5 个核心话题。")
        tags = tags[:5]
    elif platform == "bilibili" and len(tags) > 10:
        extra["all_parsed_tags"] = list(tags)
        notes.append(f"B站文案原含 {len(tags)} 个标签，已按上限截断保留前 10 个。")
        tags = tags[:10]

    partition = None
    if "推荐分区" in cfg:
        partition = _clean_ref_value(cfg["推荐分区"])

    collection = None
    for col_key in ("所属合集", "合集名"):
        if col_key in cfg:
            collection = _clean_ref_value(cfg[col_key])
            break

    raw_video_ref = cfg.get("视频文件") or cfg.get("上传视频")
    raw_cover_ref = cfg.get("封面文件") or cfg.get("上传封面")

    video_path = _resolve_media_path(
        raw_video_ref,
        search_roots=search_roots,
        fallback_dirs=video_fallback_dirs,
        fallback_globs=video_fallback_globs,
    )
    cover_path = _resolve_media_path(
        raw_cover_ref,
        search_roots=search_roots,
        fallback_dirs=cover_fallback_dirs,
        fallback_globs=cover_fallback_globs,
    )

    if platform == "wechat_channels" and not short_title:
        short_title = _synthesize_wechat_short_title(title, description)
        extra["short_title_synthesized"] = True

    payload = PublishPayload(
        platform=platform,
        account=account,
        video_path=video_path,
        cover_path=cover_path,
        title=title,
        short_title=short_title,
        description=description,
        tags=tags,
        collection=collection,
        partition=partition,
        chapters=list(chapters),
        pinned_comment=pinned_comment,
        series=series,
        episode_id=episode_id,
        extra=extra,
    )
    return payload, chapters, notes


def _parse_shorts_combined_file(
    txt_path: Path,
    *,
    short_dir: Path,
    episode_id: str,
    account: str,
    variant: str | None = None,
) -> tuple[dict[PlatformName, PublishPayload], list[ChapterItem], list[str]]:
    """Parse a 4-platform combined copy file under `releases\\长片专栏\\短片引流\\`."""
    raw_text = txt_path.read_text(encoding="utf-8")
    notes: list[str] = []
    all_chapters: list[ChapterItem] = []

    mp4_files = sorted(short_dir.glob("*.mp4"))
    png_files = sorted(short_dir.glob("*.png"))
    default_video = str(mp4_files[0]) if mp4_files else None
    default_cover = str(png_files[0]) if png_files else None

    # Variant selection for A/B shorts (e.g. 01_demo_ab_test)
    chosen_variant = (variant or "A").upper()
    if len(mp4_files) > 1:
        for f in mp4_files:
            if f"{chosen_variant}版" in f.name or f"_{chosen_variant}_" in f.name:
                default_video = str(f)
                break

    plat_map: dict[str, PlatformName] = {
        "抖音": "douyin",
        "小红书": "xiaohongshu",
        "B站": "bilibili",
        "视频号": "wechat_channels",
    }

    matches = list(_SHORT_PLAT_HEADER_RE.finditer(raw_text))
    payloads: dict[PlatformName, PublishPayload] = {}

    for idx, m in enumerate(matches):
        plat_key = re.sub(r"\s+", "", m.group(2))
        platform = plat_map.get(plat_key)
        if not platform:
            continue
        start = m.end()
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(raw_text)
        block = raw_text[start:end].strip()

        # Isolate A/B variant subblock if present
        variant_headers = list(re.finditer(r"^▶\s*([AB])\s*版[^\r\n]*$", block, re.MULTILINE))
        if variant_headers:
            selected_idx = 0
            for v_idx, vm in enumerate(variant_headers):
                if vm.group(1).upper() == chosen_variant:
                    selected_idx = v_idx
                    break
            v_start = variant_headers[selected_idx].end()
            v_end = (
                variant_headers[selected_idx + 1].start()
                if selected_idx + 1 < len(variant_headers)
                else len(block)
            )
            variant_header_line = variant_headers[selected_idx].group(0)
            block = block[v_start:v_end].strip()
            vid_m = re.search(r"`([^`]+\.mp4)`", variant_header_line)
            if vid_m and (short_dir / vid_m.group(1)).is_file():
                default_video = str(short_dir / vid_m.group(1))
            notes.append(f"引流短片含 A/B 双版本，已提取 {chosen_variant} 版（{platform}）。")

        # Parse field labels inside the platform block
        field_re = re.compile(
            r"^(标题/正文|标题（[^）]*）|短标题（[^）]*）|标题|短标题|标签|简介|正文|置顶评论)\s*[：:]\s*",
            re.MULTILINE,
        )
        f_matches = list(field_re.finditer(block))
        title = ""
        short_title = ""
        description = ""
        tags: list[str] = []
        pinned_comment: str | None = None
        chapters: list[ChapterItem] = []

        for f_idx, fm in enumerate(f_matches):
            label = fm.group(1)
            val_start = fm.end()
            val_end = f_matches[f_idx + 1].start() if f_idx + 1 < len(f_matches) else len(block)
            val = block[val_start:val_end].strip()

            if label.startswith("置顶评论"):
                pinned_comment = val
            elif label.startswith("标签"):
                tags = _split_comma_tags(val)
            elif label.startswith("短标题"):
                short_title = val.splitlines()[0].strip()
                if not title:
                    title = short_title
            elif label == "标题/正文":
                tags = tags or _extract_tags_from_text(val)
                description = _strip_trailing_hashtag_lines(val)
                first_sentence = re.split(r"[！!？?。\n]", description, maxsplit=1)[0].strip()
                title = first_sentence[:30]
            elif label.startswith("标题"):
                title = val.splitlines()[0].strip()
            elif label in {"简介", "正文"}:
                if not tags:
                    tags = _extract_tags_from_text(val)
                found_chapters = _parse_chapters(val)
                if found_chapters:
                    chapters = found_chapters
                    all_chapters = found_chapters
                description = val if platform == "bilibili" else _strip_trailing_hashtag_lines(val)

        if platform == "douyin" and len(tags) > 5:
            tags = tags[:5]
        if platform == "wechat_channels" and not short_title:
            short_title = _synthesize_wechat_short_title(title, description)

        payloads[platform] = PublishPayload(
            platform=platform,
            account=account,
            video_path=default_video,
            cover_path=default_cover,
            title=title,
            short_title=short_title,
            description=description,
            tags=tags,
            chapters=list(chapters),
            pinned_comment=pinned_comment,
            series="shorts",
            episode_id=episode_id,
            extra={"copy_file": str(txt_path), "variant": chosen_variant},
        )

    return payloads, all_chapters, notes


# ---------------------------------------------------------------------------
# Series & Episode detection
# ---------------------------------------------------------------------------


def _normalize_series(series: str) -> str:
    key = (series or "auto").strip().lower()
    if key in SERIES_ALIASES:
        return SERIES_ALIASES[key]
    raw = (series or "auto").strip()
    return SERIES_ALIASES.get(raw, key)


def _find_short_dir(social_dir: Path, raw_id: str) -> tuple[Path, str | None] | None:
    shorts_root = social_dir / "长片专栏" / "短片引流"
    if not shorts_root.is_dir():
        return None
    cleaned = raw_id.strip()
    variant: str | None = None
    m_var = re.search(r"(?:_|^|\s)([AB])版?$", cleaned, re.IGNORECASE)
    probe = cleaned
    if m_var:
        variant = m_var.group(1).upper()
        probe = cleaned[: m_var.start()].strip()

    subdirs = sorted([p for p in shorts_root.iterdir() if p.is_dir()])
    for sub in subdirs:
        if sub.name.lower() == probe.lower():
            return sub, variant
    for sub in subdirs:
        if probe and probe.lower() in sub.name.lower():
            return sub, variant
    return None


def _find_science_lab_dir(social_dir: Path, raw_id: str) -> Path | None:
    science_lab_root = social_dir / "科普实验室"
    if not science_lab_root.is_dir():
        return None
    cleaned = raw_id.strip().lstrip("科普").strip("_ ").strip() or raw_id.strip()
    subdirs = sorted(
        [p for p in science_lab_root.iterdir() if p.is_dir() and not p.name.startswith("00_主页装修")]
    )
    for sub in subdirs:
        if sub.name.lower() == raw_id.strip().lower() or sub.name.lower() == cleaned.lower():
            return sub
    for sub in subdirs:
        if cleaned.lower() in sub.name.lower() or raw_id.strip().lower() in sub.name.lower():
            return sub
    return None


def _find_portrait_num(social_dir: Path, raw_id: str) -> tuple[str, str] | None:
    """Return (two_digit_num, subject_name) for a long-form episode if found."""
    portrait_dir = social_dir / "长片专栏"
    if not portrait_dir.is_dir():
        return None
    cleaned = raw_id.strip()

    m_num = re.match(r"^(?:长片|EP\.?)?\s*(\d{1,3})(?:_.*)?$", cleaned, re.IGNORECASE)
    if m_num:
        num = m_num.group(1).zfill(2)
        for f in sorted(portrait_dir.glob(f"长片{num}_*_B站发布文案.txt")):
            parts = f.name.split("_")
            name = parts[1] if len(parts) >= 3 else ""
            return num, name
        for f in sorted(portrait_dir.glob(f"长片{num}_*.txt")):
            parts = f.name.split("_")
            name = parts[1] if len(parts) >= 3 else ""
            return num, name

    # Match by subject name (e.g. "示例人物A", "示例人物B")
    for f in sorted(portrait_dir.glob("长片*_*_B站发布文案.txt")):
        m = re.match(r"^长片(\d{2,3})_([^_]+)_", f.name)
        if m and cleaned in f.name:
            return m.group(1), m.group(2)
    return None


def _detect_series_and_target(
    episode_id: str,
    series: str,
    social_dir: Path,
) -> tuple[str, dict[str, Any]]:
    """Auto-detect series and normalized lookup metadata for an episode_id."""
    norm_series = _normalize_series(series)
    raw = episode_id.strip()

    if norm_series == "deep_dive":
        m = re.search(r"(\d{1,3})", raw)
        if not m:
            raise FileNotFoundError(f"无法从 '{episode_id}' 解析《深度解析》两位期号。")
        num = m.group(1).zfill(2)
        return "deep_dive", {"num": num, "canonical_id": num}

    if norm_series == "long_form":
        found = _find_portrait_num(social_dir, raw)
        if not found:
            raise FileNotFoundError(f"未在《长片专栏》找到 '{episode_id}' 对应素材。")
        num, subject_name = found
        return "long_form", {"num": num, "subject": subject_name, "canonical_id": f"长片{num}"}

    if norm_series == "shorts":
        found_short = _find_short_dir(social_dir, raw)
        if not found_short:
            raise FileNotFoundError(f"未在《长片专栏\\短片引流》找到 '{episode_id}'。")
        short_dir, variant = found_short
        return "shorts", {"dir": short_dir, "variant": variant, "canonical_id": short_dir.name}

    if norm_series == "science_lab":
        science_lab_dir = _find_science_lab_dir(social_dir, raw)
        if not science_lab_dir:
            raise FileNotFoundError(f"未在《科普实验室》找到 '{episode_id}'。")
        return "science_lab", {"dir": science_lab_dir, "canonical_id": science_lab_dir.name}

    # Auto-detection order:
    # 1. Explicit "长片..." prefix -> long_form
    if raw.startswith("长片"):
        found = _find_portrait_num(social_dir, raw)
        if found:
            num, subject_name = found
            return "long_form", {
                "num": num,
                "subject": subject_name,
                "canonical_id": f"长片{num}",
            }

    # 2. Pure digits or "EP.xx" -> deep_dive
    m_ep = re.match(r"^(?:EP\.?\s*)?(\d{1,3})$", raw, re.IGNORECASE)
    if m_ep:
        num = m_ep.group(1).zfill(2)
        if any(
            (social_dir / sub / f"{num}_{suffix}").is_file()
            for sub, suffix in (
                ("抖音", "抖音发布文案.txt"),
                ("B站", "B站发布文案.txt"),
                ("小红书", "小红书发布文案.txt"),
                ("微信视频号", "视频号发布文案.txt"),
            )
        ) or list((social_dir / "视频").glob(f"{num}_*.mp4")):
            return "deep_dive", {"num": num, "canonical_id": num}

    # 3. Science-lab sub-directory match (e.g. "00_全学科", "01_物理", "科普...")
    if raw.startswith("科普") or re.match(r"^\d{2}_(?:全学科|高中|初中)", raw):
        science_lab_dir = _find_science_lab_dir(social_dir, raw)
        if science_lab_dir:
            return "science_lab", {"dir": science_lab_dir, "canonical_id": science_lab_dir.name}

    # 4. Shorts sub-directory match (e.g. "示例人物B", "02_示例人物B", "01_demo_ab_test")
    found_short = _find_short_dir(social_dir, raw)
    if found_short:
        short_dir, variant = found_short
        return "shorts", {"dir": short_dir, "variant": variant, "canonical_id": short_dir.name}

    # 5. Science-lab fuzzy match
    science_lab_dir = _find_science_lab_dir(social_dir, raw)
    if science_lab_dir:
        return "science_lab", {"dir": science_lab_dir, "canonical_id": science_lab_dir.name}

    # 6. Long-form subject name match
    found_portrait = _find_portrait_num(social_dir, raw)
    if found_portrait:
        num, subject_name = found_portrait
        return "long_form", {
            "num": num,
            "subject": subject_name,
            "canonical_id": f"长片{num}",
        }

    raise FileNotFoundError(
        f"无法自动识别 '{episode_id}' 所属系列（检查目录：{social_dir}）。"
        "支持格式：'01'/'EP.01'（深度解析）、'长片01'（长片专栏）、'示例人物B'/'02_示例人物B'（短片引流）、'00_全学科'/'01_物理'（科普实验室）。"
    )


# ---------------------------------------------------------------------------
# Public helper 1: parse_episode_assets
# ---------------------------------------------------------------------------


def parse_episode_assets(
    episode_id: str,
    series: str = "auto",
    config: AppConfig | None = None,
) -> EpisodePackage:
    """Parse real multi-platform copy files, video, covers, chapters, and duration for an episode."""
    cfg = _resolve_config(config)
    social_dir = cfg.social_media_dir
    detected_series, target = _detect_series_and_target(episode_id, series, social_dir)
    canonical_id: str = target["canonical_id"]
    account = "secondary" if detected_series == "science_lab" else cfg.default_account

    platform_payloads: dict[PlatformName, PublishPayload] = {}
    covers: dict[str, str] = {}
    source_files: dict[str, str] = {}
    all_chapters: list[ChapterItem] = []
    notes: list[str] = []
    primary_video: str | None = None

    if detected_series == "deep_dive":
        num = target["num"]
        plat_specs: list[tuple[PlatformName, Path, list[str]]] = [
            ("bilibili", social_dir / "B站" / f"{num}_B站发布文案.txt", [f"{num}_封面_16x9.png", f"{num}_*封面*.png"]),
            ("douyin", social_dir / "抖音" / f"{num}_抖音发布文案.txt", [f"{num}_封面_16x9.png", f"{num}_*封面*.png"]),
            (
                "xiaohongshu",
                social_dir / "小红书" / f"{num}_小红书发布文案.txt",
                [f"{num}_视频笔记封面_16x9.png", f"{num}_封面_16x9.png"],
            ),
            (
                "wechat_channels",
                social_dir / "微信视频号" / f"{num}_视频号发布文案.txt",
                [f"{num}_封面_16x9.png", f"{num}_*封面*.png"],
            ),
        ]
        for plat, txt_path, cover_globs in plat_specs:
            if not txt_path.is_file():
                notes.append(f"缺少 {PLATFORM_CN_LABELS[plat]} 文案文件：{txt_path.name}")
                continue
            source_files[plat] = str(txt_path)
            payload, chs, p_notes = _parse_standard_platform_file(
                txt_path,
                plat,
                series=detected_series,
                episode_id=canonical_id,
                account=account,
                search_roots=[txt_path.parent, social_dir],
                video_fallback_dirs=[social_dir / "视频"],
                video_fallback_globs=[f"{num}_*.mp4"],
                cover_fallback_dirs=[txt_path.parent],
                cover_fallback_globs=cover_globs,
            )
            platform_payloads[plat] = payload
            if chs and not all_chapters:
                all_chapters = chs
            notes.extend(p_notes)
            if payload.video_path and not primary_video:
                primary_video = payload.video_path
            if payload.cover_path:
                covers[plat] = payload.cover_path
                covers.setdefault("16x9", payload.cover_path)

    elif detected_series == "long_form":
        num = target["num"]
        portrait_dir = social_dir / "长片专栏"
        plat_globs: list[tuple[PlatformName, str]] = [
            ("bilibili", f"长片{num}_*_B站发布文案.txt"),
            ("douyin", f"长片{num}_*_抖音发布文案.txt"),
            ("xiaohongshu", f"长片{num}_*_小红书发布文案.txt"),
            ("wechat_channels", f"长片{num}_*_视频号发布文案.txt"),
        ]
        for plat, glob_pat in plat_globs:
            hits = sorted(portrait_dir.glob(glob_pat))
            if not hits:
                notes.append(f"缺少 {PLATFORM_CN_LABELS[plat]} 文案文件（{glob_pat}）")
                continue
            txt_path = hits[0]
            source_files[plat] = str(txt_path)
            payload, chs, p_notes = _parse_standard_platform_file(
                txt_path,
                plat,
                series=detected_series,
                episode_id=canonical_id,
                account=account,
                search_roots=[portrait_dir, portrait_dir / "视频"],
                video_fallback_dirs=[portrait_dir / "视频"],
                video_fallback_globs=[f"长片{num}_*.mp4"],
                cover_fallback_dirs=[portrait_dir],
                cover_fallback_globs=[f"长片{num}_*_封面_16x9.png", f"长片{num}_*.png"],
            )
            platform_payloads[plat] = payload
            if chs and not all_chapters:
                all_chapters = chs
            notes.extend(p_notes)
            if payload.video_path and not primary_video:
                primary_video = payload.video_path
            if payload.cover_path:
                covers[plat] = payload.cover_path
                covers.setdefault("16x9", payload.cover_path)

        # Propagate 7-act chapters to Bilibili & Douyin payloads
        if all_chapters:
            for plat in ("bilibili", "douyin"):
                if plat in platform_payloads and not platform_payloads[plat].chapters:
                    platform_payloads[plat].chapters = list(all_chapters)

    elif detected_series == "shorts":
        short_dir: Path = target["dir"]
        variant: str | None = target.get("variant")
        copy_files = sorted(short_dir.glob("*文案*.txt"))
        if not copy_files:
            raise FileNotFoundError(f"引流短片目录中未找到四平台文案文件：{short_dir}")
        txt_path = copy_files[0]
        payloads, all_chapters, s_notes = _parse_shorts_combined_file(
            txt_path,
            short_dir=short_dir,
            episode_id=canonical_id,
            account=account,
            variant=variant,
        )
        platform_payloads.update(payloads)
        notes.extend(s_notes)
        for plat, pl in platform_payloads.items():
            source_files[plat] = str(txt_path)
            if pl.video_path and not primary_video:
                primary_video = pl.video_path
            if pl.cover_path:
                covers[plat] = pl.cover_path
                covers.setdefault("16x9", pl.cover_path)

    elif detected_series == "science_lab":
        science_lab_dir: Path = target["dir"]
        plat_patterns: list[tuple[PlatformName, str, list[str], list[str]]] = [
            (
                "bilibili",
                "*B站发布文案.txt",
                ["*16比9*.mp4", "*16x9*.mp4", "*.mp4"],
                ["*16比9*.png", "*16x9*.png", "*.png"],
            ),
            (
                "douyin",
                "*抖音发布文案.txt",
                ["*9比16*.mp4", "*9x16*.mp4", "*.mp4"],
                ["*9比16*.png", "*9x16*.png", "*.png"],
            ),
            (
                "xiaohongshu",
                "*小红书发布文案.txt",
                ["*9比16*.mp4", "*9x16*.mp4", "*.mp4"],
                ["*9比16*.png", "*9x16*.png", "*.png"],
            ),
            (
                "wechat_channels",
                "*视频号发布文案.txt",
                ["*9比16*.mp4", "*9x16*.mp4", "*.mp4"],
                ["*9比16*.png", "*9x16*.png", "*.png"],
            ),
        ]
        for plat, txt_glob, vid_globs, cov_globs in plat_patterns:
            hits = sorted(science_lab_dir.glob(txt_glob))
            if not hits:
                continue
            txt_path = hits[0]
            source_files[plat] = str(txt_path)
            payload, chs, p_notes = _parse_standard_platform_file(
                txt_path,
                plat,
                series=detected_series,
                episode_id=canonical_id,
                account=account,
                search_roots=[science_lab_dir],
                video_fallback_dirs=[science_lab_dir],
                video_fallback_globs=vid_globs,
                cover_fallback_dirs=[science_lab_dir],
                cover_fallback_globs=cov_globs,
            )
            platform_payloads[plat] = payload
            if chs and not all_chapters:
                all_chapters = chs
            notes.extend(p_notes)
            if payload.video_path and not primary_video:
                primary_video = payload.video_path
            if payload.cover_path:
                covers[plat] = payload.cover_path
                if "16比9" in payload.cover_path or "16x9" in payload.cover_path:
                    covers.setdefault("16x9", payload.cover_path)
                if "9比16" in payload.cover_path or "9x16" in payload.cover_path:
                    covers.setdefault("9x16", payload.cover_path)

    if not platform_payloads and not primary_video:
        raise FileNotFoundError(f"未找到 '{episode_id}'（系列：{detected_series}）的任何可用发布素材。")

    # Probe video durations cleanly via ffprobe (cache by path so we only probe each distinct file once)
    probed_durations: dict[str, float | None] = {}
    for path_str in {
        p for p in ([primary_video] + [pl.video_path for pl in platform_payloads.values()]) if p
    }:
        info = probe_video_media(path_str, cfg)
        dur = info.get("duration_seconds")
        probed_durations[path_str] = float(dur) if dur is not None else _duration_from_filename(Path(path_str).name)

    primary_duration = probed_durations.get(primary_video) if primary_video else None
    for pl in platform_payloads.values():
        vid = pl.video_path or primary_video
        if vid:
            pl.video_path = vid
            pl.duration_seconds = probed_durations.get(vid, primary_duration)

    # Pick package-level title & pinned comment
    pkg_title = ""
    for pref in ("bilibili", "douyin", "xiaohongshu", "wechat_channels"):
        if pref in platform_payloads and platform_payloads[pref].title:
            pkg_title = platform_payloads[pref].title
            break

    pkg_pinned: str | None = None
    for pref in ("douyin", "bilibili", "xiaohongshu", "wechat_channels"):
        if pref in platform_payloads and platform_payloads[pref].pinned_comment:
            pkg_pinned = platform_payloads[pref].pinned_comment
            break

    return EpisodePackage(
        episode_id=canonical_id,
        series=detected_series,
        title=pkg_title,
        video_path=primary_video,
        duration_seconds=primary_duration,
        covers=covers,
        platform_payloads=platform_payloads,
        chapters=all_chapters,
        pinned_comment=pkg_pinned,
        source_files=source_files,
        notes=notes,
    )


# ---------------------------------------------------------------------------
# Public helper 2: run_content_qc_impl
# ---------------------------------------------------------------------------


def _scan_banned_words(text: str, banned_words: list[str]) -> list[str]:
    """Match qc.py behavior: ignore `·` config hint lines and detect banned words."""
    lines = [ln for ln in text.splitlines() if not ln.strip().startswith("·")]
    body = "\n".join(lines)
    return [w for w in banned_words if w in body]


def _evaluate_media_checks(
    media_info: dict[str, Any],
    *,
    check_loudness: bool,
    config: AppConfig,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Evaluate hard media QC rules on ffprobe output."""
    issues: list[dict[str, Any]] = []
    checks: list[dict[str, Any]] = []

    if not media_info.get("exists"):
        issues.append(
            {
                "level": "error",
                "category": "media",
                "platform": "all",
                "message": media_info.get("error", "视频文件不存在"),
            }
        )
        return {
            "status": "fail",
            "video_path": media_info.get("video_path"),
            "ffprobe_available": False,
            "metrics": media_info,
            "checks": checks,
            "loudness": None,
        }, issues

    if not media_info.get("ffprobe_available") or media_info.get("error"):
        msg = media_info.get("error", "ffprobe 不可用")
        issues.append({"level": "warning", "category": "media", "platform": "all", "message": msg})
        return {
            "status": "warn",
            "video_path": media_info.get("video_path"),
            "ffprobe_available": bool(media_info.get("ffprobe_available")),
            "metrics": media_info,
            "checks": checks,
            "loudness": None,
        }, issues

    # 1. Resolution check
    width = media_info.get("width")
    height = media_info.get("height")
    if width and height and min(width, height) >= 720:
        checks.append({"name": "resolution", "status": "pass", "value": f"{width}x{height}"})
    else:
        checks.append({"name": "resolution", "status": "fail", "value": f"{width}x{height}"})
        issues.append(
            {
                "level": "error",
                "category": "media",
                "platform": "all",
                "message": f"视频分辨率过低或异常：{width}x{height}（要求短边 >= 720px）。",
            }
        )

    # 2. FPS check
    fps = media_info.get("fps")
    if fps is not None and fps >= 23.9:
        checks.append({"name": "fps", "status": "pass", "value": fps})
    else:
        checks.append({"name": "fps", "status": "warn", "value": fps})
        issues.append(
            {
                "level": "warning",
                "category": "media",
                "platform": "all",
                "message": f"视频帧率偏低或未知：{fps} fps（推荐 24 / 30 / 60 fps）。",
            }
        )

    # 3. Pixel format check (yuv420p preferred; yuvj420p 8-bit 4:2:0 is warn, non-420/10bit is fail)
    pix_fmt = media_info.get("pix_fmt")
    if pix_fmt == "yuv420p":
        checks.append({"name": "pix_fmt", "status": "pass", "value": pix_fmt})
    elif pix_fmt == "yuvj420p":
        checks.append({"name": "pix_fmt", "status": "warn", "value": pix_fmt})
        issues.append(
            {
                "level": "warning",
                "category": "media",
                "platform": "all",
                "message": "像素格式为 yuvj420p（全范围 8-bit 4:2:0），主流平台兼容，推荐标准 yuv420p。",
            }
        )
    else:
        checks.append({"name": "pix_fmt", "status": "fail", "value": pix_fmt})
        issues.append(
            {
                "level": "error",
                "category": "media",
                "platform": "all",
                "message": f"像素格式不合规：{pix_fmt}（必须为 8-bit yuv420p 以防平台灰屏/偏色）。",
            }
        )

    # 4. Color primaries / bt709 check
    primaries = media_info.get("color_primaries")
    color_space = media_info.get("color_space")
    if primaries == "bt709" or color_space == "bt709":
        checks.append({"name": "color_primaries", "status": "pass", "value": primaries or color_space})
    else:
        checks.append({"name": "color_primaries", "status": "warn", "value": primaries or "unknown"})
        issues.append(
            {
                "level": "warning",
                "category": "media",
                "platform": "all",
                "message": f"色彩原色未标注为 bt709（当前：{primaries or 'unknown'}），上传可能发生轻微色偏。",
            }
        )

    # 5. Duration & audio presence
    dur = media_info.get("duration_seconds")
    if dur is not None and dur > 1.0:
        checks.append({"name": "duration", "status": "pass", "value": dur})
    else:
        checks.append({"name": "duration", "status": "fail", "value": dur})
        issues.append(
            {
                "level": "error",
                "category": "media",
                "platform": "all",
                "message": f"视频时长异常：{dur} 秒。",
            }
        )

    # 6. Audio/Video sync check (av_diff)
    av_diff = media_info.get("av_diff_seconds")
    if not media_info.get("has_audio"):
        checks.append({"name": "av_sync", "status": "warn", "value": "no_audio"})
        issues.append(
            {
                "level": "warning",
                "category": "media",
                "platform": "all",
                "message": "视频不含音轨（如为静默宣传片可忽略）。",
            }
        )
    elif av_diff is None:
        checks.append({"name": "av_sync", "status": "warn", "value": None})
    elif av_diff <= 0.5:
        checks.append({"name": "av_sync", "status": "pass", "value": av_diff})
    elif av_diff <= 1.5:
        checks.append({"name": "av_sync", "status": "warn", "value": av_diff})
        issues.append(
            {
                "level": "warning",
                "category": "media",
                "platform": "all",
                "message": f"音画时长差 {av_diff:.3f}s（轻微漂移，建议 <= 0.5s）。",
            }
        )
    else:
        checks.append({"name": "av_sync", "status": "fail", "value": av_diff})
        issues.append(
            {
                "level": "error",
                "category": "media",
                "platform": "all",
                "message": f"音画不同步风险：音视频时长相差 {av_diff:.3f}s（> 1.5s）。",
            }
        )

    loudness_report: dict[str, Any] | None = None
    if check_loudness and media_info.get("has_audio") and media_info.get("video_path"):
        loudness_report = _probe_loudness_ebur128(media_info["video_path"], config)
        if loudness_report.get("status") == "warn":
            issues.append(
                {
                    "level": "warning",
                    "category": "loudness",
                    "platform": "all",
                    "message": loudness_report.get("note", "响度提醒"),
                }
            )

    has_error = any(c["status"] == "fail" for c in checks)
    has_warn = any(c["status"] == "warn" for c in checks) or (
        loudness_report is not None and loudness_report.get("status") == "warn"
    )
    media_status = "fail" if has_error else ("warn" if has_warn else "pass")
    return {
        "status": media_status,
        "video_path": media_info.get("video_path"),
        "ffprobe_available": True,
        "metrics": media_info,
        "checks": checks,
        "loudness": loudness_report,
    }, issues


def run_content_qc_impl(
    episode_id: str | None = None,
    text: str | None = None,
    video_path: str | None = None,
    series: str = "auto",
    check_loudness: bool = False,
    config: AppConfig | None = None,
) -> dict[str, Any]:
    """Run studio banned-word QC (qc.py rules), zero-episode-number checks, and ffprobe media QC."""
    cfg = _resolve_config(config)
    banned_words = load_studio_banned_words(cfg)
    issues: list[dict[str, Any]] = []
    banned_hits: list[dict[str, Any]] = []
    zero_ep_issues: list[dict[str, Any]] = []
    copy_checks: dict[str, Any] = {}

    pkg: EpisodePackage | None = None
    resolved_series = series
    resolved_episode_id = episode_id
    resolved_video_path = video_path

    if episode_id:
        pkg = parse_episode_assets(episode_id=episode_id, series=series, config=cfg)
        resolved_series = pkg.series
        resolved_episode_id = pkg.episode_id
        if not resolved_video_path:
            resolved_video_path = pkg.video_path

        for plat, payload in pkg.platform_payloads.items():
            # Scan combined public copy text for this platform
            combined_parts = [
                payload.title,
                payload.short_title,
                payload.description,
                payload.pinned_comment or "",
            ]
            combined_text = "\n".join(part for part in combined_parts if part)
            hits = _scan_banned_words(combined_text, banned_words)

            # Match qc.py iron rule: Douyin & Xiaohongshu are strict hard-fail on off-platform words.
            plat_level = "error" if plat in {"douyin", "xiaohongshu"} else "warning"
            if hits:
                for w in hits:
                    entry = {
                        "platform": plat,
                        "word": w,
                        "level": plat_level,
                        "source": payload.extra.get("copy_file", ""),
                    }
                    banned_hits.append(entry)
                    issues.append(
                        {
                            "level": plat_level,
                            "category": "banned_word",
                            "platform": plat,
                            "message": f"[{PLATFORM_CN_LABELS[plat]}] 检测到站外引流敏感词：{w}",
                        }
                    )

            # Zero-episode-number iron rule on public titles & cover names
            ep_leaks = check_zero_episode_number_rule(payload.title, field="title", series=pkg.series)
            if payload.short_title:
                ep_leaks.extend(
                    check_zero_episode_number_rule(
                        payload.short_title, field="short_title", series=pkg.series
                    )
                )
            if payload.cover_path and _COVER_EP_LEAK_RE.search(Path(payload.cover_path).name):
                ep_leaks.append(
                    check_zero_episode_number_rule("EP.00", field="cover_path", series=pkg.series)[0].model_copy(
                        update={
                            "message": f"封面文件名疑似含期号标记：{Path(payload.cover_path).name}"
                        }
                    )
                )

            for leak in ep_leaks:
                zero_ep_issues.append(
                    {"platform": plat, "field": leak.field, "message": leak.message}
                )
                issues.append(
                    {
                        "level": "warning",
                        "category": "zero_episode_number",
                        "platform": plat,
                        "message": f"[{PLATFORM_CN_LABELS[plat]}] {leak.message}",
                    }
                )

            copy_checks[plat] = {
                "status": "fail" if (hits and plat_level == "error") else ("warn" if (hits or ep_leaks) else "pass"),
                "banned_words": hits,
                "zero_episode_leaks": [lk.message for lk in ep_leaks],
                "title_length": len(payload.title),
                "tag_count": len(payload.tags),
            }

    if text:
        raw_hits = _scan_banned_words(text, banned_words)
        for w in raw_hits:
            banned_hits.append({"platform": "text", "word": w, "level": "error", "source": "direct_text"})
            issues.append(
                {
                    "level": "error",
                    "category": "banned_word",
                    "platform": "text",
                    "message": f"文本检测到禁词：{w}",
                }
            )
        raw_ep_leaks = check_zero_episode_number_rule(text, field="text", series=resolved_series)
        for leak in raw_ep_leaks:
            zero_ep_issues.append({"platform": "text", "field": "text", "message": leak.message})
            issues.append(
                {
                    "level": "warning",
                    "category": "zero_episode_number",
                    "platform": "text",
                    "message": leak.message,
                }
            )
        copy_checks["direct_text"] = {
            "status": "fail" if raw_hits else ("warn" if raw_ep_leaks else "pass"),
            "banned_words": raw_hits,
            "zero_episode_leaks": [lk.message for lk in raw_ep_leaks],
        }

    # Media ffprobe QC
    if resolved_video_path:
        raw_media = probe_video_media(resolved_video_path, cfg)
        media_checks, media_issues = _evaluate_media_checks(
            raw_media,
            check_loudness=check_loudness,
            config=cfg,
        )
        issues.extend(media_issues)
    else:
        media_checks = {
            "status": "skipped",
            "video_path": None,
            "ffprobe_available": bool(_find_binary("ffprobe", cfg)),
            "metrics": {},
            "checks": [],
            "loudness": None,
        }

    has_error = any(i["level"] == "error" for i in issues)
    has_warning = any(i["level"] == "warning" for i in issues)
    overall_status = "fail" if has_error else ("warn" if has_warning else "pass")

    summary_parts = [
        f"QC {overall_status.upper()}",
        f"禁词命中 {len(banned_hits)} 处",
        f"零期号提醒 {len(zero_ep_issues)} 处",
        f"媒体体检 {media_checks['status']}",
    ]
    return {
        "status": overall_status,
        "passed": not has_error,
        "episode_id": resolved_episode_id,
        "series": resolved_series,
        "banned_words_checked": banned_words,
        "banned_words_found": banned_hits,
        "zero_episode_number_issues": zero_ep_issues,
        "copy_checks": copy_checks,
        "media_checks": media_checks,
        "issues": issues,
        "summary": " | ".join(summary_parts),
    }


run_content_qc = run_content_qc_impl


# ---------------------------------------------------------------------------
# Public helper 3: list_pending_episodes_impl
# ---------------------------------------------------------------------------


def _strip_md_cell(cell: str) -> str:
    cleaned = cell.strip()
    cleaned = re.sub(r"^\*\*(.+)\*\*$", r"\1", cleaned).strip()
    cleaned = re.sub(r"^`(.+)`$", r"\1", cleaned).strip()
    cleaned = re.sub(r"^\*\*(.+)\*\*$", r"\1", cleaned).strip()
    return cleaned


def _parse_md_table_row(line: str) -> list[str] | None:
    stripped = line.strip()
    if not (stripped.startswith("|") and stripped.endswith("|")):
        return None
    cells = [c.strip() for c in stripped.strip("|").split("|")]
    # Skip alignment separator rows (e.g. | :---: | :--- |)
    if all(re.fullmatch(r":?-{2,}:?", c.replace(" ", "")) for c in cells if c):
        return None
    return cells


def list_pending_episodes_impl(
    series: str = "all",
    config: AppConfig | None = None,
    index_path: str | Path | None = None,
) -> dict[str, Any]:
    """Parse 00_catalog_index.md into structured pending vs published episodes across all 4 series."""
    cfg = _resolve_config(config)
    target_index = Path(index_path) if index_path else cfg.catalog_index_path
    if not target_index.is_file():
        raise FileNotFoundError(f"未找到发行总账文件：{target_index}")

    content = target_index.read_text(encoding="utf-8")
    current_section: str | None = None
    header_seen_for_section: set[str] = set()

    by_series: dict[str, dict[str, list[dict[str, Any]]]] = {
        "deep_dive": {"pending": [], "published": []},
        "long_form": {"pending": [], "published": []},
        "shorts": {"pending": [], "published": []},
        "science_lab": {"pending": [], "published": []},
    }

    for line in content.splitlines():
        s = line.strip()
        if s.startswith("## 二、"):
            current_section = "deep_dive"
            continue
        if s.startswith("## 三、"):
            current_section = "long_form"
            continue
        if s.startswith("### 三·续"):
            current_section = "shorts"
            continue
        if s.startswith("## 四、"):
            current_section = "science_lab"
            continue
        if s.startswith("## "):
            current_section = None
            continue

        if current_section is None:
            continue

        cells = _parse_md_table_row(s)
        if not cells:
            continue

        if current_section not in header_seen_for_section:
            header_seen_for_section.add(current_section)
            continue

        if current_section == "deep_dive" and len(cells) >= 5:
            ep_num = _strip_md_cell(cells[0])
            title = _strip_md_cell(cells[1])
            topic_type = _strip_md_cell(cells[2])
            studio_dir = _strip_md_cell(cells[3])
            status = cells[4].strip()
            is_pub = "已发布" in status
            item = {
                "episode_id": ep_num,
                "display_id": f"EP.{ep_num}",
                "series": "deep_dive",
                "title": title,
                "topic_type": topic_type,
                "studio_dir": studio_dir,
                "status": status,
                "is_published": is_pub,
            }
            bucket = "published" if is_pub else "pending"
            by_series["deep_dive"][bucket].append(item)

        elif current_section == "long_form" and len(cells) >= 5:
            ep_id = _strip_md_cell(cells[0])
            subject_name = _strip_md_cell(cells[1])
            duration = _strip_md_cell(cells[2])
            studio_dir = _strip_md_cell(cells[3])
            status = cells[4].strip()
            is_pub = "已发布" in status
            item = {
                "episode_id": ep_id,
                "display_id": f"{ep_id} {subject_name}",
                "series": "long_form",
                "title": subject_name,
                "duration": duration,
                "studio_dir": studio_dir,
                "status": status,
                "is_published": is_pub,
                "needs_hook": "补紧凑钩子" in status or "补钩" in status,
            }
            bucket = "published" if is_pub else "pending"
            by_series["long_form"][bucket].append(item)

        elif current_section == "shorts" and len(cells) >= 3:
            short_id = _strip_md_cell(cells[0])
            if "候补" in short_id or short_id.startswith("*"):
                continue
            route = _strip_md_cell(cells[1])
            status = cells[2].strip()
            is_pub = "已发布" in status
            item = {
                "episode_id": short_id,
                "display_id": short_id,
                "series": "shorts",
                "title": route,
                "status": status,
                "is_published": is_pub,
            }
            bucket = "published" if is_pub else "pending"
            by_series["shorts"][bucket].append(item)

        elif current_section == "science_lab" and len(cells) >= 4:
            sub_name = _strip_md_cell(cells[0]).rstrip("\\/")
            if "主页装修" in sub_name:
                continue
            desc = _strip_md_cell(cells[1])
            size = _strip_md_cell(cells[2])
            assets_note = _strip_md_cell(cells[3])
            is_pub = "已发布" in assets_note
            item = {
                "episode_id": sub_name,
                "display_id": sub_name,
                "series": "science_lab",
                "title": desc,
                "bundle_size": size,
                "status": assets_note,
                "is_published": is_pub,
            }
            bucket = "published" if is_pub else "pending"
            by_series["science_lab"][bucket].append(item)

    # Supplement on-disk shorts that are ready in 长片专栏\短片引流\ but not yet in the index table
    shorts_dir = cfg.social_media_dir / "长片专栏" / "短片引流"
    if shorts_dir.is_dir():
        known_shorts = {
            ep["episode_id"]
            for b in ("pending", "published")
            for ep in by_series["shorts"][b]
        }
        for sub in sorted(shorts_dir.iterdir()):
            if sub.is_dir() and sub.name not in known_shorts and list(sub.glob("*.mp4")):
                by_series["shorts"]["pending"].append(
                    {
                        "episode_id": sub.name,
                        "display_id": sub.name,
                        "series": "shorts",
                        "title": sub.name,
                        "status": "待发（磁盘物料已齐备，待登记入总索引）",
                        "is_published": False,
                    }
                )

    norm_filter = (series or "all").strip().lower()
    if norm_filter != "all":
        norm_filter = _normalize_series(norm_filter)
        if norm_filter not in by_series:
            raise ValueError(
                f"未知 series='{series}'，可选值：all, deep_dive, long_form, shorts, science_lab。"
            )
        selected_keys = [norm_filter]
    else:
        selected_keys = list(by_series.keys())

    pending_all = [ep for k in selected_keys for ep in by_series[k]["pending"]]
    published_all = [ep for k in selected_keys for ep in by_series[k]["published"]]

    counts_by_series = {
        k: {
            "pending": len(by_series[k]["pending"]),
            "published": len(by_series[k]["published"]),
            "total": len(by_series[k]["pending"]) + len(by_series[k]["published"]),
        }
        for k in selected_keys
    }

    return {
        "index_path": str(target_index),
        "series_filter": norm_filter,
        "counts": {
            "total": len(pending_all) + len(published_all),
            "pending": len(pending_all),
            "published": len(published_all),
            "by_series": counts_by_series,
        },
        "pending": pending_all,
        "published": published_all,
        "by_series": {k: by_series[k] for k in selected_keys},
    }


list_pending_episodes = list_pending_episodes_impl


# ---------------------------------------------------------------------------
# Public helper 4: sync_studio_ledgers_impl
# ---------------------------------------------------------------------------


def _format_status_with_platforms(status_text: str, platforms: list[str] | None) -> str:
    clean_status = status_text.strip()
    if not platforms:
        return clean_status
    short_labels = []
    for p in platforms:
        p_norm = p.strip().lower()
        label = {
            "bilibili": "B站",
            "douyin": "抖音",
            "xiaohongshu": "小红书",
            "wechat_channels": "视频号",
        }.get(p_norm, p.strip())
        if label and label not in short_labels:
            short_labels.append(label)
    if not short_labels:
        return clean_status
    if any(lbl in clean_status for lbl in short_labels):
        return clean_status
    return f"{clean_status}（{'/'.join(short_labels)}）"


def _update_markdown_table_last_cell(
    content: str,
    *,
    section_prefix: str | None,
    first_cell_matcher: re.Pattern[str],
    new_status: str,
) -> tuple[str, bool, str | None]:
    """Update the last cell of the matching row in a Markdown table."""
    newline = "\r\n" if "\r\n" in content else "\n"
    lines = content.splitlines()
    in_section = section_prefix is None
    updated = False
    old_status: str | None = None

    for idx, line in enumerate(lines):
        stripped = line.strip()
        if section_prefix is not None:
            if stripped.startswith(section_prefix):
                in_section = True
                continue
            if in_section and stripped.startswith("## "):
                in_section = False
                continue
        if not in_section:
            continue
        if not (stripped.startswith("|") and stripped.endswith("|")):
            continue
        raw_cells = stripped.strip("|").split("|")
        if len(raw_cells) < 3:
            continue
        first_clean = _strip_md_cell(raw_cells[0])
        if first_cell_matcher.fullmatch(first_clean):
            old_status = raw_cells[-1].strip()
            raw_cells[-1] = f" {new_status} "
            lines[idx] = "|" + "|".join(raw_cells) + "|"
            updated = True
            break

    trailing_nl = newline if content.endswith(("\n", "\r\n")) else ""
    return newline.join(lines) + trailing_nl, updated, old_status


def _update_schedule_row(
    content: str,
    *,
    token_pattern: re.Pattern[str],
    new_status: str,
) -> tuple[str, bool, str | None]:
    """Update the matching row in schedule.md daily table without altering other rows."""
    newline = "\r\n" if "\r\n" in content else "\n"
    lines = content.splitlines()
    in_daily = False
    updated = False
    old_cell: str | None = None

    for idx, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith("## 三、"):
            in_daily = True
            continue
        if in_daily and stripped.startswith("## "):
            in_daily = False
            continue
        if not in_daily:
            continue
        if not (stripped.startswith("|") and stripped.endswith("|")):
            continue
        raw_cells = stripped.strip("|").split("|")
        if len(raw_cells) < 6:
            continue
        row_body = "|".join(raw_cells[2:5])
        if token_pattern.search(row_body):
            old_cell = raw_cells[-1].strip()
            # Replace existing `[状态: ...]` marker or append clean status
            if re.search(r"\[状态[：:][^\]]+\]", old_cell):
                updated_cell = re.sub(r"\[状态[：:][^\]]+\]", f"[状态: {new_status}]", old_cell)
            else:
                updated_cell = f"{old_cell} [状态: {new_status}]" if old_cell and old_cell != "—" else f"[状态: {new_status}]"
            raw_cells[-1] = f" {updated_cell} "
            lines[idx] = "|" + "|".join(raw_cells) + "|"
            updated = True
            break

    trailing_nl = newline if content.endswith(("\n", "\r\n")) else ""
    return newline.join(lines) + trailing_nl, updated, old_cell


def _atomic_write_with_backup(
    target_path: Path,
    new_content: str,
    backup_dir: Path,
) -> Path:
    """Write a timestamped backup and atomically replace target_path."""
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    backup_path = backup_dir / f"{stamp}_{target_path.name}"
    shutil.copy2(target_path, backup_path)

    tmp_path = target_path.with_name(f".{target_path.name}.{os.getpid()}.tmp")
    with tmp_path.open("w", encoding="utf-8", newline="") as handle:
        handle.write(new_content)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp_path, target_path)
    return backup_path


def sync_studio_ledgers_impl(
    episode_id: str,
    series: str = "auto",
    status_text: str = "",
    platforms: list[str] | None = None,
    dry_run: bool = True,
    config: AppConfig | None = None,
    index_path: str | Path | None = None,
    catalog_path: str | Path | None = None,
    schedule_path: str | Path | None = None,
    backup_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Safely update studio Markdown ledgers with unified diff preview and backup + atomic write."""
    if not status_text or not status_text.strip():
        raise ValueError("status_text 不能为空，例如 '已发布（12-28 四平台抢发）'。")

    cfg = _resolve_config(config)
    norm_series = _normalize_series(series)
    raw_ep = episode_id.strip()

    if norm_series == "auto":
        if raw_ep.startswith("长片"):
            norm_series = "long_form"
        elif re.fullmatch(r"(?:EP\.?\s*)?\d{1,3}", raw_ep, re.IGNORECASE):
            norm_series = "deep_dive"
        elif raw_ep.startswith("科普") or re.match(r"^\d{2}_(?:全学科|高中|初中)", raw_ep):
            norm_series = "science_lab"
        else:
            norm_series = "shorts"

    final_status = _format_status_with_platforms(status_text, platforms)

    # Determine matching regexes per series
    if norm_series == "deep_dive":
        m_num = re.search(r"(\d{1,3})", raw_ep)
        if not m_num:
            raise ValueError(f"无法解析《深度解析》期号：{episode_id}")
        ep_num = m_num.group(1).zfill(2)
        index_section = "## 二、"
        index_matcher = re.compile(rf"^{re.escape(ep_num)}$")
        schedule_matcher = re.compile(rf"\bEP\.?\s*{re.escape(ep_num)}\b(?!\d)", re.IGNORECASE)
        canonical_id = ep_num
    elif norm_series == "long_form":
        m_num = re.search(r"(\d{1,3})", raw_ep)
        if not m_num:
            raise ValueError(f"无法解析《长片专栏》编号：{episode_id}")
        ep_num = m_num.group(1).zfill(2)
        canonical_id = f"长片{ep_num}"
        index_section = "## 三、"
        index_matcher = re.compile(rf"^长片\s*{re.escape(ep_num)}$")
        schedule_matcher = re.compile(rf"长片\s*{re.escape(ep_num)}(?!\d)")
    elif norm_series == "shorts":
        canonical_id = raw_ep
        index_section = "### 三·续"
        index_matcher = re.compile(rf".*{re.escape(raw_ep)}.*", re.IGNORECASE)
        schedule_matcher = re.compile(rf"{re.escape(raw_ep)}", re.IGNORECASE)
    else:
        canonical_id = raw_ep
        index_section = "## 四、"
        index_matcher = re.compile(rf".*{re.escape(raw_ep)}.*", re.IGNORECASE)
        schedule_matcher = None

    target_index = Path(index_path) if index_path else cfg.catalog_index_path
    target_catalog = (
        Path(catalog_path)
        if catalog_path
        else (cfg.studio_pipeline_dir / "series" / "deep_dive" / "episode_catalog.md")
    )
    target_schedule = (
        Path(schedule_path)
        if schedule_path
        else (cfg.studio_pipeline_dir / "series" / "deep_dive" / "schedule.md")
    )
    target_backup_dir = Path(backup_dir) if backup_dir else cfg.ledger_backups_dir

    updates: list[dict[str, Any]] = []
    diffs: list[str] = []
    backups: list[str] = []

    # 1. 00_catalog_index.md
    if target_index.is_file():
        old_text = target_index.read_text(encoding="utf-8")
        new_text, matched, prev_status = _update_markdown_table_last_cell(
            old_text,
            section_prefix=index_section,
            first_cell_matcher=index_matcher,
            new_status=final_status,
        )
        diff_text = "".join(
            difflib.unified_diff(
                old_text.splitlines(keepends=True),
                new_text.splitlines(keepends=True),
                fromfile=f"a/{target_index.name}",
                tofile=f"b/{target_index.name}",
                n=2,
            )
        )
        changed = matched and (new_text != old_text)
        backup_file: str | None = None
        if changed and not dry_run:
            backup_file = str(_atomic_write_with_backup(target_index, new_text, target_backup_dir))
            backups.append(backup_file)
        if diff_text:
            diffs.append(diff_text)
        updates.append(
            {
                "file": str(target_index),
                "matched": matched,
                "changed": changed,
                "previous_status": prev_status,
                "new_status": final_status if matched else None,
                "backup_path": backup_file,
                "diff": diff_text,
            }
        )

    # 2. episode_catalog.md (only for deep_dive)
    if norm_series == "deep_dive" and target_catalog.is_file():
        old_text = target_catalog.read_text(encoding="utf-8")
        new_text, matched, prev_status = _update_markdown_table_last_cell(
            old_text,
            section_prefix="## 二、",
            first_cell_matcher=index_matcher,
            new_status=final_status,
        )
        diff_text = "".join(
            difflib.unified_diff(
                old_text.splitlines(keepends=True),
                new_text.splitlines(keepends=True),
                fromfile=f"a/{target_catalog.name}",
                tofile=f"b/{target_catalog.name}",
                n=2,
            )
        )
        changed = matched and (new_text != old_text)
        backup_file = None
        if changed and not dry_run:
            backup_file = str(_atomic_write_with_backup(target_catalog, new_text, target_backup_dir))
            backups.append(backup_file)
        if diff_text:
            diffs.append(diff_text)
        updates.append(
            {
                "file": str(target_catalog),
                "matched": matched,
                "changed": changed,
                "previous_status": prev_status,
                "new_status": final_status if matched else None,
                "backup_path": backup_file,
                "diff": diff_text,
            }
        )

    # 3. schedule.md (when episode appears in the daily schedule table)
    if schedule_matcher is not None and target_schedule.is_file():
        old_text = target_schedule.read_text(encoding="utf-8")
        new_text, matched, prev_cell = _update_schedule_row(
            old_text,
            token_pattern=schedule_matcher,
            new_status=final_status,
        )
        if matched:
            diff_text = "".join(
                difflib.unified_diff(
                    old_text.splitlines(keepends=True),
                    new_text.splitlines(keepends=True),
                    fromfile=f"a/{target_schedule.name}",
                    tofile=f"b/{target_schedule.name}",
                    n=2,
                )
            )
            changed = new_text != old_text
            backup_file = None
            if changed and not dry_run:
                backup_file = str(_atomic_write_with_backup(target_schedule, new_text, target_backup_dir))
                backups.append(backup_file)
            if diff_text:
                diffs.append(diff_text)
            updates.append(
                {
                    "file": str(target_schedule),
                    "matched": True,
                    "changed": changed,
                    "previous_status": prev_cell,
                    "new_status": final_status,
                    "backup_path": backup_file,
                    "diff": diff_text,
                }
            )

    matched_any = any(u["matched"] for u in updates)
    changed_count = sum(1 for u in updates if u["changed"])
    return {
        "status": "dry_run_preview" if dry_run else ("updated" if changed_count else "no_changes"),
        "dry_run": dry_run,
        "episode_id": canonical_id,
        "series": norm_series,
        "status_text": final_status,
        "matched_any": matched_any,
        "changed_files_count": changed_count,
        "backup_dir": str(target_backup_dir),
        "backups": backups,
        "files": updates,
        "unified_diff": "\n".join(diffs),
    }


sync_studio_ledgers = sync_studio_ledgers_impl


# ---------------------------------------------------------------------------
# FastMCP tool registration
# ---------------------------------------------------------------------------


def register_studio_ops_tools(
    mcp: FastMCP,
    config: AppConfig,
    storage: CreatorStorage | None = None,
) -> None:
    """Register studio asset parser, QC, index inspector, and ledger sync tools."""
    _ = storage  # Reserved for future studio audit logging

    @mcp.tool(name="parse_episode_assets")
    async def parse_episode_assets_tool(
        episode_id: str,
        series: str = "auto",
    ) -> dict[str, Any]:
        """Parse copy files, video, covers, chapters, pinned comment, and ffprobe duration for an episode."""
        pkg = parse_episode_assets(episode_id=episode_id, series=series, config=config)
        return pkg.model_dump()

    @mcp.tool(name="run_content_qc")
    async def run_content_qc_tool(
        episode_id: str | None = None,
        text: str | None = None,
        video_path: str | None = None,
        series: str = "auto",
        check_loudness: bool = False,
    ) -> dict[str, Any]:
        """Run studio qc.py banned-word checks, zero-episode-number rule, and ffprobe media checks."""
        return run_content_qc_impl(
            episode_id=episode_id,
            text=text,
            video_path=video_path,
            series=series,
            check_loudness=check_loudness,
            config=config,
        )

    @mcp.tool(name="list_pending_episodes")
    async def list_pending_episodes_tool(
        series: str = "all",
    ) -> dict[str, Any]:
        """List pending vs published episodes from 00_catalog_index.md across all four studio series."""
        return list_pending_episodes_impl(series=series, config=config)

    @mcp.tool(name="sync_studio_ledgers")
    async def sync_studio_ledgers_tool(
        episode_id: str,
        series: str = "auto",
        status_text: str = "",
        platforms: list[str] | None = None,
        dry_run: bool = True,
    ) -> dict[str, Any]:
        """Safely update studio ledgers (defaults to dry_run=True diff preview; backs up before atomic write)."""
        return sync_studio_ledgers_impl(
            episode_id=episode_id,
            series=series,
            status_text=status_text,
            platforms=platforms,
            dry_run=dry_run,
            config=config,
        )
