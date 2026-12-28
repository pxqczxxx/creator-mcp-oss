"""Automated privacy & secret leak audit for creator-mcp before git commit/push."""

from __future__ import annotations

import pathlib
import re
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]

FORBIDDEN_TOP_DIRS = {"profiles", "data", ".venv", "venv", "workspace"}
FORBIDDEN_SUFFIXES = {".db", ".sqlite", ".sqlite3", ".log", ".mp4", ".mov", ".mkv", ".png", ".jpg", ".jpeg", ".webp"}
FORBIDDEN_FILENAMES = {"config.yaml", ".env"}

CONTENT_PATTERNS: dict[str, re.Pattern[str]] = {
    "personal_email": re.compile(r"[A-Za-z0-9._%+-]+@(?:gmail|qq|163|126|outlook|hotmail)\.com", re.I),
    "api_token": re.compile(
        r"(?:sk-[A-Za-z0-9]{16,}|AIza[0-9A-Za-z_-]{30,}|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})"
    ),
    "windows_user_path": re.compile(r"[A-Za-z]:[/\\]+Users[/\\]+(?!<)[A-Za-z0-9_.-]+", re.I),
    "local_drive_path": re.compile(r"D:[/\\]+(?:gemini|dsh)[/\\]+", re.I),
    "old_account": re.compile(r"pxqczxxx-crypto", re.I),
    "private_domain_markers": re.compile(
        r"哲人进考场|思想的肖像|格物全学科|格物物理|成都一诊|水开了|王阳明|庄子|尼采|伽达默尔|海德格尔|维特根斯坦|闲鱼|scrapling|last30days|gaokao_philosophy|philosophers_archive|mock_exams_2026|SCHEDULE_2027|00_目录与编号索引|01_运营数据复盘",
        re.I,
    ),
}

SKIP_DIRS = {".git", ".venv", "venv", "__pycache__", ".pytest_cache", ".ruff_cache", ".uv-cache"}


def main() -> int:
    findings: list[str] = []

    for p in ROOT.rglob("*"):
        rel = p.relative_to(ROOT)
        parts = rel.parts
        if any(part in SKIP_DIRS for part in parts):
            continue
        if not p.is_file():
            continue
        if parts and parts[0] in FORBIDDEN_TOP_DIRS:
            findings.append(f"FORBIDDEN_DIR_FILE: {rel}")
            continue
        if p.name in FORBIDDEN_FILENAMES or p.name.startswith(".env."):
            findings.append(f"FORBIDDEN_FILE: {rel}")
            continue
        if p.suffix.lower() in FORBIDDEN_SUFFIXES:
            findings.append(f"FORBIDDEN_BINARY: {rel}")
            continue
        if p == pathlib.Path(__file__).resolve():
            continue

        text = p.read_text(encoding="utf-8", errors="ignore")
        for label, rx in CONTENT_PATTERNS.items():
            for ln, line in enumerate(text.splitlines(), 1):
                if rx.search(line):
                    findings.append(f"{label}: {rel}:{ln}: {line.strip()[:120]}")

    if findings:
        print(f"PRIVACY AUDIT FAILED ({len(findings)} finding(s)):", file=sys.stderr)
        for item in findings[:40]:
            print(f"  - {item}", file=sys.stderr)
        return 1

    print(f"Privacy audit passed cleanly for {ROOT} (0 findings).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
