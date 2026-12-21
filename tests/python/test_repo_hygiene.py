"""Generic repository keyword filter test."""

from __future__ import annotations

import os
from pathlib import Path
import re


REPO_ROOT = Path(__file__).resolve().parents[2]


def _scan_forbidden_keywords(root: Path, keywords: list[str]) -> list[str]:
    cleaned = [kw.strip() for kw in keywords if kw.strip()]
    if not cleaned:
        return []
    pattern = re.compile(
        r"(?<![A-Za-z0-9])(?:" + "|".join(re.escape(kw) for kw in cleaned) + r")(?![A-Za-z0-9])",
        re.IGNORECASE,
    )
    skip_dirs = {
        ".git", "__pycache__", "_build", "build", "dist",
        ".pytest_cache", ".venv", ".local-sim", ".tmp", "svtypes.egg-info",
    }
    hits: list[str] = []
    for path in sorted(root.rglob("*")):
        if not path.is_file() or any(part in skip_dirs for part in path.relative_to(root).parts):
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        match = pattern.search(text)
        if match:
            hits.append(f"{path.relative_to(root)}: {match.group(0)!r}")
    return hits


def test_repository_forbidden_keyword_filter(tmp_path: Path):
    (tmp_path / "clean.txt").write_text("neutral content only\n", encoding="utf-8")
    (tmp_path / "flagged.txt").write_text("contains disallowed_token here\n", encoding="utf-8")
    assert _scan_forbidden_keywords(tmp_path, ["other_word"]) == []
    assert _scan_forbidden_keywords(tmp_path, ["disallowed_token"]) == ["flagged.txt: 'disallowed_token'"]

    keywords: list[str] = []
    raw_env = os.environ.get("REPO_FORBIDDEN_KEYWORDS", "")
    if raw_env:
        keywords.extend(raw_env.split(","))
    kw_file = os.environ.get("REPO_FORBIDDEN_KEYWORDS_FILE", "")
    if kw_file:
        for line in Path(kw_file).expanduser().read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if stripped and not stripped.startswith("#"):
                keywords.append(stripped)
    if keywords:
        hits = _scan_forbidden_keywords(REPO_ROOT, keywords)
        assert not hits, "forbidden keyword match(es) found in repository files:\n" + "\n".join(hits)
