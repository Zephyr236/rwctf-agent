#!/usr/bin/env python3
"""Scan the repository for real credentials accidentally committed."""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
SKIP_DIRS = {".git", ".venv", "__pycache__", "runs", "dist", "node_modules", ".pytest_cache", ".mypy_cache"}
SKIP_SUFFIXES = {".db", ".sqlite", ".pyc", ".png", ".jpg", ".gif", ".zip", ".tar", ".gz"}
MAX_FILE_BYTES = 2 * 1024 * 1024
PLACEHOLDER_WORDS = ("test", "fake", "dummy", "example", "placeholder", "redacted", "sample", "your-")
PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("model_api_key", re.compile(r"sk-[A-Za-z0-9_-]{20,}")),
    ("github_pat", re.compile(r"github_pat_[A-Za-z0-9_]{20,}")),
    ("arena_token", re.compile(r"\barena_[A-Za-z0-9_-]{20,}")),
    ("solver_token", re.compile(r"\bst_[A-Za-z0-9_-]{20,}")),
    ("private_key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
]


def is_placeholder(token: str) -> bool:
    lowered = token.lower()
    return any(word in lowered for word in PLACEHOLDER_WORDS) or token.endswith("...") or "…" in token


def scan_text(path: str, text: str) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    for line_number, line in enumerate(text.splitlines(), start=1):
        if "# secret-scan-allow" in line:
            continue
        for kind, pattern in PATTERNS:
            for match in pattern.finditer(line):
                token = match.group(0)
                if is_placeholder(token):
                    continue
                findings.append({"path": path, "line": line_number, "kind": kind})
    return findings


def iter_files(root: Path) -> list[Path]:
    files: list[Path] = []
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        if any(part in SKIP_DIRS for part in path.parts):
            continue
        if path.suffix.lower() in SKIP_SUFFIXES:
            continue
        files.append(path)
    return files


def scan_repo(root: Path) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    for path in iter_files(root):
        try:
            if path.stat().st_size > MAX_FILE_BYTES:
                continue
            raw = path.read_bytes()
        except OSError:
            continue
        if b"\x00" in raw:
            continue
        text = raw.decode("utf-8", errors="replace")
        rel = str(path.relative_to(root))
        findings.extend(scan_text(rel, text))
    return findings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Scan repository for secrets")
    parser.add_argument("root", nargs="?", default=str(ROOT))
    args = parser.parse_args(argv)
    findings = scan_repo(Path(args.root))
    for finding in findings:
        print(f"{finding['path']}:{finding['line']}: {finding['kind']}")
    if findings:
        print(f"secret scan failed: {len(findings)} finding(s)", file=sys.stderr)
        return 1
    print("secret scan passed")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
