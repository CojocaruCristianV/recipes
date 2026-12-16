"""Extraction history: one entry per attempt to add (or re-read) a recipe, kept in history.json.

The file is committed next to recipes.json and served with the site, which shows it on the
History page. It must never hold secrets: error texts are sanitized by the processor, URLs are
stored without query strings for social links (they only carry share tracking), and only
public facts about the attempt are kept.

Entry fields (all optional except at / status):
  at            ISO time the attempt finished (UTC)
  issue         GitHub issue number ("" for --url runs)
  kind          "add" | "reread"
  attempt       1 for the first attempt of an issue, 2 for its first retry...
  submitted     the link as shared (query string dropped for Instagram / TikTok)
  url           the canonical link (recipebot/urlnorm.py), "" when the link was not usable
  platform      "instagram" | "tiktok" | "web" | ""
  status        "completed" | "duplicate" | "failed" | "waiting-for-retry"
  outcome       the processor's status ("ok", "duplicate", "not-recipe", "busy", ...)
  method        how the recipe was read, e.g. "website, structured data (comment link)", "caption", "video"
  caption_link  a link was found in the caption / description
  comment_link  a link was found in the comments
  pinned_comment  a comment pinned by the creator was found (and read)
  link_used     the page the recipe was taken from ("" when it came from the post itself)
  video         the video (or images) had to be downloaded
  media_read    "video" | "images" when Gemini read the media
  ms            processing time of the attempt
  error         short, sanitized reason when it did not succeed
  error_kind    "invalid-url" | "unsupported" | "inaccessible" | "not-recipe" | "paid" |
                "rate-limit" | "temporary" | "media-failed" | "malformed-response" | "failed"
  duplicate_of  canonical link of the existing recipe (duplicate or possible duplicate)
  possible_duplicate  true when a similar recipe exists but it was saved anyway (for review)
  saved         the recipe was written to recipes.json
  name          recipe name, when known
  model         Gemini model(s) used
"""
from __future__ import annotations

import json
from pathlib import Path

from .config import ROOT

HISTORY = ROOT / "history.json"


def load(path: Path | None = None) -> list[dict]:
    path = path or HISTORY
    try:
        data = json.loads(path.read_text(encoding="utf-8") or "[]")
    except (OSError, ValueError):
        return []
    return [e for e in data if isinstance(e, dict)] if isinstance(data, list) else []


def merged(existing: list[dict], new: list[dict], max_entries: int = 500) -> list[dict]:
    """Newest first, at most max_entries. Entries are never edited, only added or dropped."""
    out = list(reversed(new)) + list(existing)
    return out[: max(1, int(max_entries))]


def dumps(entries: list[dict]) -> str:
    return json.dumps(entries, ensure_ascii=False, indent=1) + "\n"


def attempts(existing: list[dict], issue: int | None) -> int:
    """How many attempts of this issue are already in the history."""
    if not issue:
        return 0
    return sum(1 for e in existing if e.get("issue") == issue)


def clean(entry: dict) -> dict:
    """Drops empty values so the file stays small."""
    return {k: v for k, v in entry.items() if v not in (None, "", [], {}) and v is not False or k == "saved"}
