"""Queue processing: issue -> fetch -> Gemini -> Recipe -> publish -> issue updates.

Kinds of issues:
  add      a shared link (iOS Shortcut or the website): an Instagram post, a TikTok video or a
           recipe web page; becomes a new recipe
  edit     a change made on the website: checked and applied as is, no Gemini call
  reread   "Read again" on the website: read from scratch in the same order as a new recipe, or
           only from text the user pasted or a recipe page they gave;
           ingredients, steps and source are replaced, name / cuisine / type / date stay
  delete   "Delete recipe" on the website: the recipe is marked deleted (soft delete), no Gemini
  restore  "Restore" on the website: the deleted mark is removed, no Gemini

Where a recipe comes from, written sources first (see _extract):
  1. links in the caption / description and in the comments: a page with schema.org recipe
     data is used word for word (no Gemini call when it also names cuisine and type),
  2. the caption text with the creator's comments (one text-only Gemini call),
  3. the web page text of such a link (text-only Gemini call), the creator's bio links and site,
  4. all comments (one more fetch), then 1 and 2 again with them,
  5. the video or images (download + Gemini media call), only when nothing else had the recipe.
Every attempt is written to history.json (recipebot/history.py).
"""
from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import time
from dataclasses import dataclass, field
from urllib.parse import urlparse
from datetime import datetime
from pathlib import Path
from typing import Callable
from zoneinfo import ZoneInfo

from pydantic import ValidationError

from . import clean, edits, fetchers, history, store, urlnorm, web
from .gemini import Gemini, GeminiBusy, GeminiError, ModelUnavailable, QuotaExceeded, media_kind
from .models import Extraction, Recipe

STATUS_LABELS = [
    "queued", "retry", "processing", "done", "failed", "duplicate",
    "not-recipe", "needs-review", "possible-duplicate",
]

# Human wording for each processing step, used in logs and issue comments.
STEP_TEXT = {
    "fetch": "fetching the post",
    "caption": "reading the caption",
    "web": "looking for the recipe on the creator's website",
    "download": "downloading the video",
    "video": "reading the video",
    "images": "reading the images",
    "build": "building the recipe",
    "edit": "applying the edit",
    "page": "reading the recipe page",
    "translation": "translating the recipe into English",
    "delete": "deleting the recipe",
    "restore": "restoring the recipe",
}

# history.json: processor status -> overall status, and the kind of error.
HISTORY_STATUS = {
    "ok": "completed", "duplicate": "duplicate", "restored": "completed",
    "quota": "waiting-for-retry", "busy": "waiting-for-retry", "model-unavailable": "waiting-for-retry",
    "blocked": "waiting-for-retry",
}
ERROR_KIND = {
    "quota": "rate-limit", "busy": "temporary", "model-unavailable": "temporary", "blocked": "inaccessible",
    "not-recipe": "not-recipe", "nothing": "not-recipe", "invalid-url": "invalid-url", "unsupported": "unsupported",
    "paid": "paid", "inaccessible": "inaccessible", "duplicate": "", "ok": "", "restored": "",
}

# Captions that point to the recipe in the comments ("full recipe in the comments", "comment
# RECIPE and I'll send it"). "Let me know in the comments" must not match.
_COMMENT_HINT_RE = re.compile(
    r"(?i)\b(?:recipe|ingredients|measurements|instructions|method)\b[^.\n]{0,40}"
    r"\b(?:in|below|pinned)\b[^.\n]{0,20}\bcomments?\b|\bpinned comment\b|"
    r"\b(?:recipe|ingredients)\s+(?:is\s+|are\s+)?below\b"
)
_COMMENT_KEYWORD_RE = re.compile(r"\b[Cc]omment\s+[\"'\u201c]?[A-Z]{3,}\b")

RETRY_HOWTO = (
    "**To try again:** add the `retry` label to this issue. In the GitHub app: open the issue, "
    "tap **Labels** (or **...** > **Edit labels**), tick `retry`. The bot starts within a minute."
)


class NotRecipe(Exception):
    pass


class NothingToReread(Exception):
    """Reading a recipe again found nothing usable; the recipe is left as it is."""


class Duplicate(Exception):
    """The recipe is already in the library (found while reading it, e.g. by its web page)."""

    def __init__(self, existing: dict, why: str):
        super().__init__(why)
        self.existing = existing
        self.why = why


class Inaccessible(Exception):
    """The page or post could not be opened (404, blocked, private)."""


class Paid(Exception):
    """The page is paid content, which is never used."""


_SECRET_RE = re.compile(
    r"(apify_api_[A-Za-z0-9]+|AIza[0-9A-Za-z_\-]{20,}|gh[pousr]_[A-Za-z0-9]{20,}|"
    r"github_pat_[A-Za-z0-9_]{20,}|(?:token|key|sig|signature)=[^&\s]+)"
)


def sanitize(msg, limit: int = 300) -> str:
    return _SECRET_RE.sub("[redacted]", str(msg or "")).strip()[:limit]


def log(**fields) -> None:
    fields = {"ts": datetime.now().astimezone().isoformat(timespec="seconds"), **fields}
    print(json.dumps(fields, ensure_ascii=False), file=sys.stderr, flush=True)



_SOCIAL_HOSTS = ("instagram.com", "tiktok.com")


def creator(r: dict) -> str:
    """Who made a recipe: "@username" for Instagram / TikTok, else the website it came from
    (e.g. "cooking.example.com"). Empty when unknown."""
    a = (r.get("author") or "").strip().lstrip("@").lower()
    if a:
        return "@" + a
    for link in (r.get("source"), r.get("url")):
        host = (urlparse(link or "").hostname or "").lower().removeprefix("www.").removeprefix("m.")
        if host and not any(host == h or host.endswith("." + h) for h in _SOCIAL_HOSTS):
            return host
    return ""

@dataclass
class Item:
    url: str  # raw URL as shared (or as named by an edit / re-read request)
    issue: dict | None = None
    canonical: str = ""
    kind: str = "add"  # "add" | "edit" | "reread" | "delete" | "restore"
    data: dict | None = None  # parsed request block of an edit / re-read issue

    @property
    def number(self) -> int | None:
        return self.issue["number"] if self.issue else None

    @property
    def labels(self) -> list[str]:
        return [lb["name"] for lb in (self.issue or {}).get("labels", [])]


@dataclass
class Outcome:
    item: Item
    status: str
    recipe: Recipe | None = None
    source: str = ""
    fetcher: str = ""
    error: str = ""
    review_reason: str = ""
    step: str = ""
    retries: int = 0  # Gemini busy retries used for this item
    model: str = ""  # Gemini model(s) that answered for this item, e.g. "gemini-3.7-flash"
    media_mb: float | None = None
    kind: str = "add"
    # Edit / re-read: the change to publish, the record before and after, notes for the comment.
    update: store.Update | None = None
    before: dict | None = None
    after: dict | None = None
    warnings: list[str] = field(default_factory=list)
    commit: str = ""
    # Extraction history: what was tried and found (see recipebot/history.py).
    trace: dict = field(default_factory=dict)
    duplicate_of: str = ""  # canonical link of the existing recipe
    possible_duplicate: bool = False
    error_kind: str = ""
    ms: int = 0


@dataclass
class _Work:
    """Per-item state kept across attempts so a retry never repeats a step that worked."""
    tmp: Path
    post: fetchers.Post | None = None
    cap: Extraction | None = None
    cap_done: bool = False
    comments_done: bool = False
    web_done: bool = False
    source_url: str = ""  # web page the recipe came from, "" if from the post itself
    media: list[fetchers.MediaFile] | None = None
    media_mb: float | None = None
    step: str = "fetch"
    platform: str = "instagram"  # "instagram" | "tiktok" | "web"
    url: str = ""  # canonical link of the item being read
    # Translations asked for, by recipe text: a retry never pays for the same call twice.
    translations: dict = field(default_factory=dict)
    links_done: bool = False
    web: object | None = None  # web.Web, shared by every lookup of this item (one page cache)
    # Extra fields from structured recipe data: servings, prep_time, cook_time, image.
    extra: dict = field(default_factory=dict)
    trace: dict = field(default_factory=dict)


@dataclass
class Processor:
    cfg: dict
    dry_run: bool = False
    force: bool = False
    gh: object | None = None
    _gemini: Gemini | None = field(default=None, init=False)
    _deadline: float | None = field(default=None, init=False)
    # Every record of recipes.json (deleted ones included), and comparison key -> record for
    # each recipe's own link and the web page it came from (urlnorm.key). Kept current in a run.
    _records: list[dict] = field(default_factory=list, init=False)
    _index: dict[str, dict] = field(default_factory=dict, init=False)
    _history: list[dict] = field(default_factory=list, init=False)
    # Posts fetched ahead in one batch (bulk import): canonical url -> Post or the FetchError.
    prefetched: dict = field(default_factory=dict, init=False)

    def _index_record(self, r: dict) -> None:
        self._records = [x for x in self._records if x.get("url") != r.get("url")] + [r]
        for u in (r.get("url"), r.get("source")):
            k = urlnorm.key(u or "")
            if k:
                self._index[k] = r

    def _unindex(self, url: str) -> None:
        """Forget a recipe removed for good, so its link can be shared again as a new recipe."""
        self._records = [x for x in self._records if x.get("url") != url]
        self._index = {k: r for k, r in self._index.items() if r.get("url") != url}

    def load_library(self, records: list[dict]) -> None:
        self._records, self._index = [], {}
        for r in records:
            if isinstance(r, dict) and r.get("url"):
                self._index_record(r)

    # ------------------------------------------------------------------ setup

    @property
    def gemini(self) -> Gemini:
        if self._gemini is None:
            self._gemini = Gemini(self.cfg, deadline=self._deadline)
        return self._gemini

    def today(self) -> str:
        return datetime.now(ZoneInfo(self.cfg["run"]["timezone"])).strftime("%Y-%m-%d")

    @staticmethod
    def item_from_issue(issue: dict) -> Item:
        text = f"{issue.get('title') or ''}\n{issue.get('body') or ''}"
        names = {lb["name"] for lb in issue.get("labels", [])}
        data = edits.payload(issue.get("body"))
        # The label decides; the request block is the fallback if the labels were dropped.
        kind = next((k for k in edits.KINDS if k in names), "") or (data or {}).get("recipebot") or "add"
        url = (data or {}).get("url") if kind != "add" else None
        return Item(url=str(url or urlnorm.first_url(text) or ""), issue=issue, kind=kind, data=data)

    # ------------------------------------------------------------------ issue helpers

    def _set(self, item: Item, add: list[str], close: str | None = None, comment: str | None = None) -> None:
        if self.dry_run or not item.issue or self.gh is None:
            return
        n = item.number
        try:
            if comment:
                self.gh.comment(n, comment)
            current = item.labels
            self.gh.relabel(n, add, [lb for lb in STATUS_LABELS if lb not in add], current)
            item.issue["labels"] = [{"name": lb} for lb in current if lb not in STATUS_LABELS or lb in add] + [
                {"name": lb} for lb in add if lb not in current
            ]
            if close:
                self.gh.close(n, close)
        except Exception as e:  # issue bookkeeping must never crash the run
            log(issue=n, status="issue-update-error", error=sanitize(e))

    def _repo(self) -> str:
        return os.environ.get("GITHUB_REPOSITORY") or (getattr(self.gh, "repo", "") or "")

    # ------------------------------------------------------------------ extraction

    def _media(self, work: _Work) -> list[fetchers.MediaFile]:
        """Download the post media once per item; later attempts reuse the files."""
        if work.media is None:
            work.step = "download"
            assert work.post is not None
            work.media = work.post.download(work.tmp)
            work.media_mb = round(sum(m.size for m in work.media) / 1048576, 1) if work.media else 0.0
        return work.media

    @staticmethod
    def _points_to_comments(caption: str) -> bool:
        return bool(_COMMENT_HINT_RE.search(caption) or _COMMENT_KEYWORD_RE.search(caption))

    def _web(self, work: _Work) -> "web.Web":
        if work.web is None:
            work.web = web.Web(self.cfg, self._deadline)
        return work.web  # type: ignore[return-value]

    def _post_links(self, post: fetchers.Post) -> tuple[list[str], list[str], list[str]]:
        """(caption links, creator comment links, other comment links), each normalized and deduplicated."""
        cap = web.links_in_text(post.caption or "")
        own = web.links_in_text("\n".join(post.creator_comments))
        other = web.links_in_text("\n".join(post.other_comments))
        seen: set[str] = set()
        out = []
        for links in (cap, own, other):
            keep = []
            for u in links:
                k = urlnorm.key(u) or u
                try:
                    social = urlnorm.platform(u) == "instagram"
                except ValueError:
                    continue
                if k not in seen and not social:
                    seen.add(k)
                    keep.append(u)
            out.append(keep)
        return out[0], out[1], out[2]

    def _find_on_web(self, work: _Work, caption: str, cap: Extraction | None,
                     cuisines: list[str], types_: list[str], links_only: bool = False
                     ) -> tuple[Extraction, str] | None:
        """The full recipe from a web page, or None.

        links_only: only the links in the caption and comments (no bio lookup, no Gemini call
        for the dish name). Otherwise the full search, at most once per item. Pages are cached
        per item, so the second search never downloads a page twice.
        """
        if not self.cfg["web"].get("enabled", True):
            return None
        if links_only:
            if work.links_done:
                return None
            work.links_done = True
        else:
            if work.web_done:
                return None
            work.web_done = True
        post = work.post
        assert post is not None
        first_line = next((ln.strip() for ln in caption.splitlines() if ln.strip()), "")[:120]
        dish = [d for d in ((cap.name if cap else ""), clean.clean_line(first_line)) if d]
        cap_links, own_links, other_links = self._post_links(post)
        if not dish and not (cap_links or own_links):
            return None
        author = post.author

        def bio() -> list[tuple[str, str]]:
            if links_only or not author:
                return []
            if post.platform == "tiktok":
                return fetchers.tiktok_bio_links(author, self.cfg)
            if ("apify" not in self.cfg["fetch"]["order"] or not os.environ.get("APIFY_TOKEN")
                    or not self.cfg["fetch"].get("profile_links", True)):
                return []
            return fetchers.profile_links(author, self.cfg)

        lookup = web.Lookup(
            dish=dish,
            known_ingredients=list(cap.ingredients) if cap else [],
            caption_links=cap_links,
            comment_links=own_links,
            other_links=other_links,
            creator_ids=[x for x in (author, post.author_name) if x],
            bio_links=bio,
        )
        work.step = "web"
        w = self._web(work)
        try:
            found = web.Finder(w, self.cfg).find(lookup)
        except Exception as e:  # noqa: BLE001 - the web search is a bonus, never fatal
            log(url=post.url, status="web-error", error=sanitize(f"{type(e).__name__}: {e}"))
            return None
        log(url=post.url, status="web-search", stage="links" if links_only else "full",
            found=found.url if found else None, fetched=w.fetches, apify_runs=w.apify_runs or None,
            tried=lookup.tried[-8:] or None)
        if not found:
            return None
        return self._from_found(work, found, caption, cap, cuisines, types_)

    def _from_found(self, work: _Work, found: "web.Found", caption: str, cap: Extraction | None,
                    cuisines: list[str], types_: list[str]) -> tuple[Extraction, str] | None:
        """Extraction from a found web page; raises Duplicate when that page is already a recipe."""
        dup = self._index.get(urlnorm.key(found.url))
        if dup and dup.get("url") != work.url and not self.force:
            raise Duplicate(dup, f"its recipe page {found.url} is already in the library")
        if found.recipe:
            r = found.recipe
            # A page in another language: its own cuisine and category words are not used either.
            foreign = not web.looks_english([r.name, *r.ingredients, *r.steps])
            ex = Extraction(
                is_recipe=True,
                name=(cap.name if cap and cap.name else r.name) or r.name or found.title,
                cuisine=(cap.cuisine if cap else "") or ("" if foreign else r.cuisine),
                type=(cap.type if cap else "") or ("" if foreign else r.category),
                time=web.fmt_minutes(r.minutes) or (cap.time if cap else ""),
                ingredients=r.ingredients, steps=r.steps,
                caption_has_ingredients=True, caption_has_steps=True,
                needs_review=False, review_reason="",
            )
            translated = foreign and self._english(work, ex, cuisines, types_)  # fills cuisine and type too
            if not ex.cuisine or not ex.type:
                # A tiny text-only call fills cuisine and type when neither the caption nor the
                # page named them.
                guess = self.gemini.from_caption(f"{r.name}\n" + "\n".join(r.ingredients[:15]), cuisines, types_)
                ex.cuisine, ex.type = ex.cuisine or guess.cuisine, ex.type or guess.type
            work.extra = {"servings": r.servings, "prep_time": web.fmt_minutes(r.prep_minutes),
                          "cook_time": web.fmt_minutes(r.cook_minutes), "image": found.image}
            how = "structured data, translated" if translated else "structured data"
        else:
            work.step = "page"
            ex = self.gemini.from_web(found.text, found.title, found.url, caption, cuisines, types_)
            if not ex.is_recipe or not (ex.ingredients and ex.steps):
                log(url=found.url, status="web-skip", page=found.url, reason="page text had no full recipe")
                return None
            work.extra = {"image": found.image}
            how = "page text"
        work.source_url = found.url
        work.trace["link_used"] = found.url
        return ex, f"website, {how} ({found.via})"

    def _english(self, work: _Work, ex: Extraction, cuisines: list[str], types_: list[str]) -> bool:
        """Translate a recipe that is still not in English: one small text-only Gemini call.

        Pages with recipe data are copied word for word, and Gemini sometimes keeps a caption in its
        own language. The translation is only used when it keeps every ingredient and step (same
        number of items, now in English); otherwise the recipe stays as read and the reason goes
        to the log and the history. Returns True when ex was translated.
        """
        if web.looks_english([ex.name, *ex.ingredients, *ex.steps]):
            return False
        key = json.dumps([ex.name, ex.ingredients, ex.steps], ensure_ascii=False)
        if key not in work.translations:
            step, work.step = work.step, "translation"
            tr, why = None, ""
            try:
                tr = self.gemini.translate(ex.name, ex.ingredients, ex.steps, ex.time, cuisines, types_)
            except GeminiError as e:
                if type(e) is not GeminiError:
                    raise  # busy or unavailable: handled like any other Gemini call (step stays)
                why = "the answer could not be read"
            work.step = step
            if tr is not None:
                tr.ingredients = [x for x in tr.ingredients if str(x).strip()]
                tr.steps = [x for x in tr.steps if str(x).strip()]
                if (len(tr.ingredients), len(tr.steps)) != (len(ex.ingredients), len(ex.steps)):
                    why = (f"it had {len(tr.ingredients)} ingredients and {len(tr.steps)} steps instead of "
                           f"{len(ex.ingredients)} and {len(ex.steps)}")
                elif not web.looks_english([tr.name, *tr.ingredients, *tr.steps]):
                    why = "it was still not in English"
            if why:
                tr = None
                log(url=work.url, status="translation-skip", reason=f"Kept in the original language: {why}")
            work.translations[key] = tr
        tr = work.translations[key]
        work.trace["translation"] = "ok" if tr else "failed"
        if not tr:
            return False
        ex.name = tr.name.strip() or ex.name
        ex.ingredients, ex.steps = list(tr.ingredients), list(tr.steps)
        ex.cuisine, ex.type = ex.cuisine or tr.cuisine, ex.type or tr.type
        ex.time = ex.time or tr.time
        return True

    def _translated(self, work: _Work, ex: Extraction, source: str, cuisines: list[str],
                    types_: list[str]) -> str:
        """The last check before a recipe is built: translate it if it is still not in English."""
        return source + ", translated" if self._english(work, ex, cuisines, types_) else source

    def _more_comments(self, work: _Work) -> list[str]:
        """The deeper comments fetch (once per item); returns the comments that were new."""
        assert work.post is not None
        new = work.post.more_comments()
        work.trace["more_comments"] = True
        return new

    def _from_post_text(self, work: _Work, caption: str, cuisines: list[str], types_: list[str]
                        ) -> tuple[Extraction, str, bool, bool] | None:
        """Steps 1 and 2 of _extract: links in the caption / comments, then the caption and the
        creator's comments via Gemini. None if neither gave a complete recipe (work.cap keeps
        what the caption gave)."""
        post = work.post
        assert post is not None
        comments = post.creator_comments
        cap_links, own_links, other_links = self._post_links(post)
        work.trace["caption_link"] = bool(cap_links)
        work.trace["comment_link"] = bool(own_links or other_links)
        text = "\n".join([caption] + comments)
        if (cap_links or own_links or other_links) and not web.looks_like_recipe_text(text):
            found = self._find_on_web(work, caption, None, cuisines, types_, links_only=True)
            if found:
                ex, source = found
                return ex, source, True, True
        if (caption or comments) and not work.cap_done:
            work.step = "caption"
            work.cap = self.gemini.from_caption(caption, cuisines, types_, comments)
            work.cap_done = True
        cap = work.cap
        if cap and cap.caption_has_ingredients and cap.ingredients and cap.caption_has_steps and cap.steps:
            return cap, "caption + comments" if comments and not caption else "caption", True, True
        return None

    def _extract(self, work: _Work, cuisines: list[str], types_: list[str]) -> tuple[Extraction, str, bool, bool]:
        """Return (extraction, source, ingredients_from_caption, steps_from_caption).

        Written sources first; the first complete one wins:
          1. links in the caption and comments, when the caption itself does not hold the recipe
             (a schema.org page needs no Gemini call at all),
          2. the caption with the creator's own comments (one text-only Gemini call),
          3. the full web search: those links again (cached) matched against the dish name, then
             the creator's bio links and site,
          4. all comments (one extra fetch, up to comments_limit), then 1 and 2 again with them:
             a recipe in a later or pinned comment is not in the first few that come with the post,
          5. the video or images, only for what is still missing.
        The deeper comments fetch happens up front instead when the caption points to the comments.
        """
        post = work.post
        assert post is not None
        caption = (post.caption or "").strip()
        if not work.comments_done:
            work.comments_done = True
            if self._points_to_comments(caption) and not post.creator_comments:
                self._more_comments(work)
        found = self._from_post_text(work, caption, cuisines, types_)
        if found:
            return found
        found = self._find_on_web(work, caption, work.cap, cuisines, types_)
        if found:
            ex, source = found
            return ex, source, True, True
        # Nothing written so far: read all comments before falling back to the video.
        if post.can_fetch_more_comments and self._more_comments(work):
            work.links_done = work.cap_done = False
            found = self._from_post_text(work, caption, cuisines, types_)
            if found:
                return found
        cap = work.cap
        cap_ing = bool(cap and cap.caption_has_ingredients and cap.ingredients)
        cap_steps = bool(cap and cap.caption_has_steps and cap.steps)
        comments = post.creator_comments

        missing = [p for p, have in (("ingredients", cap_ing), ("steps", cap_steps)) if not have]
        if post.has_media:
            try:
                media = self._media(work)
            except fetchers.FetchError as e:
                work.trace["media_error"] = True
                raise fetchers.FetchError(f"No recipe in the caption, comments or links, and the media "
                                          f"could not be downloaded: {e}") from None
            work.trace["video"] = True
            if media:
                kind = media_kind(media)
                work.step = kind
                work.trace["media_read"] = kind
                try:
                    med = self.gemini.from_media(caption, media, missing, cuisines, types_, comments)
                except GeminiBusy:
                    # Keep what the caption gave instead of losing the recipe; the gap is
                    # marked TBD and flagged for review (fix later by editing or re-reading).
                    if cap and cap.is_recipe and (cap.ingredients or cap.steps):
                        cap.needs_review = True
                        cap.review_reason = (
                            f"The {kind} could not be read (Gemini was busy), so the "
                            f"{' and '.join(missing)} are missing"
                        )
                        return cap, f"caption (partial, {kind} not read)", cap_ing, cap_steps
                    raise
                if cap_ing or cap_steps:
                    assert cap is not None
                    med.ingredients = cap.ingredients if cap_ing else med.ingredients
                    med.steps = cap.steps if cap_steps else med.steps
                    med.is_recipe = True
                    source = f"caption + {kind}"
                else:
                    source = kind
                return med, source, cap_ing, cap_steps
        if cap is None:
            raise NotRecipe("The post has no caption, no recipe link and no downloadable media")
        if not (cap.ingredients or cap.steps):
            raise NotRecipe("No ingredients or method in the caption, the comments or the links, and no media to read")
        # Partial caption, no media: keep what exists and flag the gap.
        cap.needs_review = True
        cap.review_reason = cap.review_reason or f"Missing {' and '.join(missing)}; media not available"
        return cap, "caption (partial)", cap_ing, cap_steps

    def _build(self, ex: Extraction, url: str, from_cap_ing: bool, from_cap_steps: bool,
               cuisines: list[str], types_: list[str], author: str = "", source: str = "",
               extra: dict | None = None) -> Recipe:
        ingredients = clean.clean_lines(ex.ingredients, numbering=False)
        steps = clean.clean_lines(ex.steps, numbering=True)
        if not ex.is_recipe or (not ingredients and not steps):
            raise NotRecipe("No ingredients and no method found")
        needs_review = bool(ex.needs_review)
        if not ingredients:
            ingredients, needs_review = ["TBD: ingredients not shown"], True
        if not steps:
            steps, needs_review = ["TBD: method not shown"], True
        if clean.has_tbd(ingredients) or clean.has_tbd(steps):
            needs_review = True
        name = clean.clean_line(ex.name) or "Untitled Recipe"
        extra = extra or {}
        image = str(extra.get("image") or "")
        return Recipe(
            name=name,
            cuisine=clean.normalize_category(ex.cuisine, cuisines, "Various"),
            type=clean.normalize_category(clean.tidy_type(ex.type), types_, "Other"),
            time=clean.clean_line(ex.time) or "TBD",
            ingredients=ingredients,
            steps=steps,
            url=url,  # always set in code, never by the model
            author=author if fetchers.USERNAME_RE.match(author or "") else "",
            source=source if re.match(r"^https?://\S+$", source or "") and len(source) <= 500 else "",
            needs_review=needs_review,
            added=self.today(),
            servings=clean.clean_line(str(extra.get("servings") or ""))[:60],
            prep_time=str(extra.get("prep_time") or "")[:40],
            cook_time=str(extra.get("cook_time") or "")[:40],
            image=image if re.match(r"^https://\S+$", image) and len(image) <= 500 else "",
        )

    # ------------------------------------------------------------------ per item

    def process_one(self, item: Item, known: set[str], cuisines: list[str], types_: list[str],
                    state: dict[str, dict] | None = None) -> Outcome:
        """known: comparison keys (urlnorm.key) of everything already in the library or done
        earlier in this run. state: url -> current record, kept up to date within the run."""
        state = state if state is not None else {}
        if item.kind == "edit":
            return self.process_edit(item, state, cuisines, types_)
        if item.kind == "reread":
            return self.process_reread(item, state, cuisines, types_)
        if item.kind in ("delete", "restore", "purge", "cover"):
            return self.process_delete(item, state)
        if not item.url:
            return Outcome(item, "failed", error="No link found in the issue. Share an Instagram post, a TikTok "
                           "video or a recipe web page.", step="fetch", error_kind="invalid-url")
        try:
            plat = urlnorm.platform(item.url)
            item.canonical = urlnorm.resolve(item.url)
        except urlnorm.Unsupported as e:
            return Outcome(item, "failed", error=sanitize(e), step="fetch", error_kind="unsupported")
        except ValueError as e:
            return Outcome(item, "failed", error=sanitize(e), step="fetch", error_kind="invalid-url")
        k = urlnorm.key(item.canonical)

        reprocess = self.force or "retry" in item.labels
        existing = self._index.get(k)
        # Shared again after it was deleted: read it again from scratch (usually the old version was
        # read wrong). The new recipe replaces the deleted one; if reading fails, the deleted one is
        # kept as it is. "Restore" on the website brings back the old version without reading.
        redo = bool(existing and existing.get("deleted"))
        if (k in known or existing) and not reprocess and not redo:
            return Outcome(item, "duplicate", duplicate_of=(existing or {}).get("url", item.canonical))
        known.add(k)

        self._set(item, ["processing"])
        if self._gemini is not None:
            self._gemini.start_item()

        def run(work: _Work) -> Outcome:
            if work.platform == "web":
                ex, source = self._extract_page(work, item.canonical, cuisines, types_)
                author, ci, cs = "", True, True
            else:
                ex, source, ci, cs = self._extract(work, cuisines, types_)
                assert work.post is not None
                author = work.post.author
                if work.platform == "tiktok" and "/@/video/" in item.canonical and author:
                    item.canonical = item.canonical.replace("/@/", f"/@{author}/")
            source = self._translated(work, ex, source, cuisines, types_)
            work.step = "build"
            recipe = self._build(ex, item.canonical, ci, cs, cuisines, types_, author=author,
                                 source=work.source_url, extra=work.extra)
            similar = self._similar(recipe)
            return self._out(item, work, "ok", recipe=recipe, source=source, review_reason=ex.review_reason,
                             duplicate_of=similar.get("url", "") if similar else "", possible_duplicate=bool(similar))

        with tempfile.TemporaryDirectory(prefix="rb_media_") as tmp:
            out = self._attempts(item, _Work(tmp=Path(tmp), platform=plat, url=item.canonical), run)
        if redo:
            out.warnings.append(
                "This recipe was in Deleted recipes. It was read again from scratch and replaces the deleted version."
                if out.status == "ok" else
                "This recipe is still in Deleted recipes, unchanged. Restore it on the website if you want the old version back.")
        return out

    def _extract_page(self, work: _Work, url: str, cuisines: list[str], types_: list[str]) -> tuple[Extraction, str]:
        """A recipe web page submitted directly: schema.org data first, else the page text via Gemini."""
        work.step = "page"
        try:
            found = web.read_page(self._web(work), url)
        except web.PaidContent as e:
            raise Paid(str(e)) from None
        except web.WebError as e:
            raise Inaccessible(f"The page could not be opened ({e})") from None
        if not found:
            raise NotRecipe("No recipe found on this page (no recipe data and no ingredient list)")
        work.trace["link_used"] = found.url
        res = self._from_found(work, found, "", None, cuisines, types_)
        if not res:
            raise NotRecipe("The page text did not contain a complete recipe")
        work.source_url = url
        ex, source = res
        return ex, source.replace(" (submitted page)", "")

    def _similar(self, recipe: Recipe) -> dict | None:
        """An active recipe by the same creator with nearly the same name and ingredients (possible
        duplicate), or None. The same dish by two different creators is not a duplicate, and neither
        is a recipe whose creator is unknown."""
        d = self.cfg.get("dedup") or {}
        name_min, ing_min = float(d.get("name_score", 0.8)), float(d.get("ingredient_overlap", 0.7))
        who = creator(recipe.to_json())
        if not who:
            return None
        best, best_score = None, 0.0
        for r in self._records:
            if r.get("deleted") or r.get("url") == recipe.url or creator(r) != who:
                continue
            ns = web.name_score(recipe.name, r.get("name") or "")
            if ns < name_min:
                continue
            ov = min(web.ingredient_overlap(recipe.ingredients, r.get("ingredients") or []),
                     web.ingredient_overlap(r.get("ingredients") or [], recipe.ingredients))
            if ov >= ing_min and ns + ov > best_score:
                best, best_score = r, ns + ov
        return best

    def process_delete(self, item: Item, state: dict[str, dict]) -> Outcome:
        """Soft delete / restore / permanent delete requested on the website. Never calls Gemini.

        A permanent delete ("purge") removes the record from recipes.json, and only a record that is
        already in Deleted recipes: an active recipe is always deleted softly first."""
        kind = item.kind

        def out(status: str, **kw) -> Outcome:
            return Outcome(item, status, kind=kind, step=kind, **kw)

        data = item.data
        if not data or data.get("recipebot") != kind:
            return out("invalid", error="The request details are missing from this issue. Try again on the website.")
        try:
            item.canonical = edits.target_url(data, item.url)
        except edits.EditError as e:
            return out("invalid", error=str(e))
        current = state.get(item.canonical)
        if current is None:
            return out("invalid", error="This recipe is no longer in the library.")
        today = self.today()
        not_deleted = ("Only a recipe in Deleted recipes can be deleted for good. Delete it first; "
                       "nothing was changed.")
        if kind == "purge":
            if not current.get("deleted"):
                return out("invalid", error=not_deleted)

            def purge(cur: dict) -> dict:
                if not cur.get("deleted"):  # restored meanwhile: keep it
                    raise edits.EditError(not_deleted)
                return store.REMOVE

            return out("ok", before=current, after={}, update=store.Update(item.canonical, purge))
        if kind == "cover":
            want = data.get("cover")
            if want not in ("colour", ""):
                return out("invalid", error="Unknown cover choice. Choose it again on the website.")
            if want == "" and not current.get("image"):
                return out("invalid", error="This recipe has no photo yet, so it keeps the colour cover.")

            def set_cover(cur: dict) -> dict:
                return {**cur, "cover": want}

            after = Recipe.model_validate(set_cover(current)).to_json()
            state[item.canonical] = after
            return out("ok", before=current, after=after, update=store.Update(item.canonical, set_cover))

        def apply(cur: dict) -> dict:
            return edits.build_delete(cur, today) if kind == "delete" else edits.build_restore(cur)

        after = Recipe.model_validate(apply(current)).to_json()
        state[item.canonical] = after
        self._index_record(after)
        return out("ok", before=current, after=after, update=store.Update(item.canonical, apply))

    def process_edit(self, item: Item, state: dict[str, dict], cuisines: list[str], types_: list[str]) -> Outcome:
        """Validate a website edit against the current recipe. Never calls Gemini."""
        def out(status: str, **kw) -> Outcome:
            return Outcome(item, status, kind="edit", step="edit", **kw)

        data = item.data
        if not data or data.get("recipebot") != "edit":
            return out("invalid", error="The edit details are missing from this issue. Make the edit again on the website.")
        cu, ty = list(cuisines), list(types_)  # snapshot, so a re-apply at publish time gives the same result
        try:
            item.canonical = edits.target_url(data, item.url)
            current = state.get(item.canonical)
            if current is None:
                raise store.Missing("This recipe is no longer in the library.")
            edits.check_base(current, data)
            after, warnings = edits.build_edit(current, data, cu, ty)
            after = Recipe.model_validate(after).to_json()
        except edits.Conflict as e:
            return out("conflict", error=str(e))
        except (edits.EditError, store.Missing) as e:
            return out("invalid", error=str(e))
        except ValidationError as e:
            return out("invalid", error=sanitize(f"The edited recipe is not valid: {e}"))

        def apply(cur: dict) -> dict:
            # Runs again on the freshly pulled recipes.json before every push attempt.
            edits.check_base(cur, data)
            return edits.build_edit(cur, data, cu, ty)[0]

        state[item.canonical] = after
        return out("ok", before=current, after=after, warnings=warnings,
                   update=store.Update(item.canonical, apply))

    def process_reread(self, item: Item, state: dict[str, dict], cuisines: list[str], types_: list[str]) -> Outcome:
        """"Read again" on the website. By default the recipe is read from scratch in the same order
        as a new one (caption, comments, links, all comments, video last; a web page is read again).
        The request can steer it instead (edits.reread_source):
          text  the recipe text the user pasted (a pinned comment, say): one text-only Gemini call,
                nothing is fetched,
          link  a recipe web page the user gave: only that page is read.
        The ingredients and steps (and, from a page, its source link and details) replace the current
        ones. Name, cuisine, type, time, date and creator stay. If nothing usable comes back, the
        recipe is not changed."""
        try:
            item.canonical = edits.target_url(item.data, item.url)
            mode, value = edits.reread_source(item.data)
        except edits.EditError as e:
            return Outcome(item, "invalid", kind="reread", step="fetch", error=str(e))
        if item.canonical not in state:
            return Outcome(item, "invalid", kind="reread", step="fetch",
                           error="This recipe is no longer in the library.")
        plat = {"text": "text", "link": "web"}.get(mode) or urlnorm.platform(item.canonical)
        self._set(item, ["processing"])
        if self._gemini is not None:
            self._gemini.start_item()

        def run(work: _Work) -> Outcome:
            work.trace["reread_from"] = mode
            details = ("servings", "prep_time", "cook_time", "image")
            try:
                if mode == "text":
                    work.step = "text"
                    ex = self.gemini.from_text(value, cuisines, types_)
                    if not ex.is_recipe:
                        raise NotRecipe("the text has no ingredients or method")
                    source = "pasted text"
                    fresh = None
                elif work.platform == "web":
                    page = value or item.canonical
                    ex, source = self._extract_page(work, page, cuisines, types_)
                    ci = cs = True
                    if page == item.canonical:
                        work.source_url = ""  # the recipe's own link is the page
                else:
                    ex, source, ci, cs = self._extract(work, cuisines, types_)
            except NotRecipe as e:
                where = {"text": "in the text you pasted", "link": "on that page"}.get(mode, "when reading it again")
                raise NothingToReread(f"No recipe was found {where} ({e}).") from None
            source = self._translated(work, ex, source, cuisines, types_)
            work.step = "build"
            if mode == "text":
                # Only what the text holds; a part it lacks keeps the current lines (no TBD filler).
                ingredients = clean.clean_lines(ex.ingredients, numbering=False)
                steps = clean.clean_lines(ex.steps, numbering=True)
                if not ingredients and not steps:
                    raise NothingToReread("No recipe was found in the text you pasted (no ingredients or method).")
            else:
                fresh = self._build(ex, item.canonical, ci, cs, cuisines, types_, source=work.source_url,
                                    extra=work.extra).to_json()
                ingredients, steps = fresh["ingredients"], fresh["steps"]
            if not ingredients and not steps:
                # GeminiError is retried once by _attempts; the recipe is never emptied.
                raise GeminiError("The recipe was read again, but no ingredients or steps came back")
            warnings = []
            if not ingredients:
                warnings.append("No ingredients came back, so the current ingredients were kept.")
            if not steps:
                warnings.append("No steps came back, so the current steps were kept.")

            def apply(cur: dict) -> dict:
                rec = dict(cur)
                if ingredients:
                    rec["ingredients"] = list(ingredients)
                if steps:
                    rec["steps"] = list(steps)
                if fresh is not None:
                    moved = (cur.get("source") or "") != fresh["source"]
                    rec["source"] = fresh["source"]
                    for k in details:
                        # From another page (or no page) now: its details replace the old ones.
                        if fresh.get(k) or moved:
                            rec[k] = fresh.get(k) or ""
                rec["needs_review"] = bool(ex.needs_review) or clean.has_tbd(rec["ingredients"]) or clean.has_tbd(rec["steps"])
                return rec

            before = state[item.canonical]
            after = Recipe.model_validate(apply(before)).to_json()
            state[item.canonical] = after
            return self._out(item, work, "ok", kind="reread", source=source, before=before, after=after,
                             warnings=warnings, review_reason=ex.review_reason if after["needs_review"] else "",
                             update=store.Update(item.canonical, apply))

        with tempfile.TemporaryDirectory(prefix="rb_media_") as tmp:
            return self._attempts(item, _Work(tmp=Path(tmp), platform=plat, url=value if mode == "link" else item.canonical),
                                  run, kind="reread")

    def _out(self, item: Item, work: _Work, status: str, **kw) -> Outcome:
        g = self._gemini
        retries = g.busy_retries if g else 0
        model = " + ".join(g.used) if g else ""
        kw.setdefault("trace", dict(work.trace))
        return Outcome(item, status, step=work.step, retries=retries, model=model, media_mb=work.media_mb,
                       fetcher=work.post.fetcher if work.post else ("direct" if work.platform == "web" else ""), **kw)

    def _attempts(self, item: Item, work: _Work, run: Callable[[_Work], Outcome], kind: str = "add") -> Outcome:
        """Fetch the post (once) and call run(work), with one retry for ordinary errors.

        Nothing is written until the whole run publishes, so a failed or interrupted attempt
        never leaves a partial recipe behind, and a retry reuses whatever already worked.
        """
        if work.platform == "tiktok":
            order = self.cfg["fetch"].get("tiktok_order") or ["ytdlp"]
        else:
            order = self.cfg["fetch"]["order"]
        last_err = ""
        last_kind = "failed"

        def out(status: str, **kw) -> Outcome:
            kw.setdefault("error_kind", ERROR_KIND.get(status, ""))
            return self._out(item, work, status, kind=kind, **kw)

        for attempt in range(2):  # one retry for ordinary errors; busy errors retry inside Gemini
            try:
                if work.post is None and work.platform not in ("web", "text"):
                    work.step = "fetch"
                    pre = self.prefetched.get(item.canonical)  # an error stays: no second Apify run
                    if isinstance(pre, Exception):
                        raise pre
                    work.post = pre or fetchers.fetch(item.canonical, self.cfg, order, platform=work.platform)
                return run(work)
            except Duplicate as e:
                return out("duplicate", duplicate_of=e.existing.get("url", ""), error=sanitize(e.why))
            except QuotaExceeded as e:
                return out("quota", error=sanitize(e))
            except ModelUnavailable as e:
                return out("model-unavailable", error=sanitize(e))
            except GeminiBusy as e:
                return out("busy", error=sanitize(e.detail))
            except fetchers.AllBlocked as e:
                return out("blocked", error=sanitize(e))
            except NotRecipe as e:
                return out("not-recipe", error=sanitize(e))
            except NothingToReread as e:
                return out("nothing", error=sanitize(e))
            except Paid as e:
                return out("failed", error=sanitize(e), error_kind="paid")
            except Inaccessible as e:
                last_err, last_kind = sanitize(e), "inaccessible"
            except (fetchers.FetchError, GeminiError, ValidationError, OSError, RuntimeError, ValueError) as e:
                last_err = sanitize(f"{type(e).__name__}: {e}")
                if isinstance(e, GeminiError) and "not set" in str(e):
                    raise
                if work.step in ("download", "video", "images"):
                    last_kind = "media-failed"
                elif isinstance(e, (GeminiError, ValidationError)):
                    last_kind = "malformed-response"
                elif isinstance(e, fetchers.FetchError):
                    last_kind = "inaccessible" if work.post is None else "failed"
                else:
                    last_kind = "failed"
            except Exception as e:  # noqa: BLE001 - last-resort guard per item
                last_err = sanitize(f"{type(e).__name__}: {e}")
            if attempt == 0:
                time.sleep(3)
        return out("failed", error=last_err, error_kind=last_kind)

    # ------------------------------------------------------------------ run

    def run(self, items: list[Item]) -> dict:
        start = time.monotonic()
        # Busy waits never run past this point, so the job always has time to publish.
        self._deadline = start + int(self.cfg["run"].get("hard_deadline_s") or 780)
        existing = store.load()
        self.load_library(existing)
        self._history = history.load()
        known = set(self._index)
        state = {r["url"]: r for r in existing if r.get("url")}
        active = [r for r in existing if not r.get("deleted")]
        cuisines = store.distinct(active, "cuisine")
        types_ = clean.type_choices(store.distinct(active, "type"))
        budget = int(self.cfg["run"]["run_budget_s"])
        limit = int(self.cfg["run"]["max_items_per_run"])

        outcomes: list[Outcome] = []
        stopped = ""
        for idx, item in enumerate(items):
            if idx >= limit or time.monotonic() - start > budget:
                stopped = stopped or "budget"
                break
            if stopped and item.kind not in ("edit", "delete", "restore", "purge", "cover"):
                continue  # Gemini stopped this run; these need no Gemini, the rest stays queued
            t0 = time.monotonic()
            out = self.process_one(item, known, cuisines, types_, state)
            out.ms = int((time.monotonic() - t0) * 1000)
            self._give_up_if_waited_too_long(out)
            outcomes.append(out)
            log(issue=item.number, kind=item.kind if item.kind != "add" else None,
                url=item.canonical or item.url, status=out.status,
                source=out.source, fetcher=out.fetcher, model=out.model or None, step=out.step or None,
                busy_retries=out.retries or None, media_mb=out.media_mb, ms=out.ms, error=out.error or None,
                error_kind=out.error_kind or None, duplicate_of=out.duplicate_of or None,
                trace=out.trace or None)
            if out.recipe:
                for value, pool in ((out.recipe.cuisine, cuisines), (out.recipe.type, types_)):
                    if value not in pool:
                        pool.append(value)
                self._index_record(out.recipe.to_json())
            self._apply_immediate(out)
            if out.status in ("quota", "model-unavailable", "busy") and not stopped:
                # Busy: Gemini is overloaded right now; the rest would most likely fail too.
                stopped = out.status

        recipes = [o.recipe for o in outcomes if o.status == "ok" and o.recipe]
        upd = [o for o in outcomes if o.status == "ok" and o.update]
        entries = [self._history_entry(o) for o in outcomes if o.kind in ("add", "reread", "restore") and o.item.kind
                   in ("add", "reread")]
        published = False
        if self.dry_run:
            for o in upd:
                log(issue=o.item.number, kind=o.kind, status="dry-run-changes",
                    changes=edits.changes(o.before or {}, o.after or {}))
            for e in entries:
                log(status="dry-run-history", entry=e)
            print(json.dumps([r.to_json() for r in recipes] + [o.after for o in upd], ensure_ascii=False, indent=2))
        elif recipes or upd or entries:
            try:
                res = store.publish(recipes, [o.update for o in upd], int(self.cfg["run"]["max_push_attempts"]),
                                    history_entries=entries,
                                    history_max=int((self.cfg.get("history") or {}).get("max_entries", 500)))
            except store.PublishError as e:
                log(status="publish-error", error=sanitize(e))
                for o in outcomes:
                    if o.status == "ok":
                        self._set(o.item, ["queued"])
                raise
            published = res.pushed
            for o, applied, err in zip(upd, res.applied, res.errors):
                if err is not None:
                    # Refused against the freshly pulled file (e.g. changed by a push meanwhile).
                    o.status = "conflict" if isinstance(err, edits.Conflict) else "invalid"
                    o.error = sanitize(err)
                    log(issue=o.item.number, kind=o.kind, status=o.status, error=o.error)
                    self._apply_immediate(o)
                else:
                    o.before, o.after = applied
                    o.commit = res.commit if res.pushed and applied[0] != applied[1] else ""
        for o in outcomes:
            if o.status == "ok":
                self._apply_success(o)

        g = self._gemini
        summary = {
            "model": g.model if g else self.cfg["gemini"]["model"],
            "models_used": (g.run_used or None) if g else None,
            "processed": len(outcomes),
            "added": len(recipes),
            "updated": sum(1 for o in upd if o.status == "ok" and o.before != o.after),
            "published": published,
            "stopped": stopped or None,
            "statuses": {s: sum(1 for o in outcomes if o.status == s) for s in {o.status for o in outcomes}},
            "video_downloads": sum(1 for o in outcomes if o.trace.get("video")) or None,
        }
        usage = fetchers.apify_usage()
        if usage:
            summary["apify_usd"] = f"{usage[0]:.2f} of {usage[1]:.2f} this month"
        log(status="run-summary", **summary)
        return summary

    # Outcomes that leave an item queued for the next run (no Gemini quota, Gemini busy, post blocked).
    WAITING = ("quota", "busy", "blocked")

    def _max_waits(self) -> int:
        return max(1, int(self.cfg["run"].get("max_waits", 24)))

    def _waits_in_a_row(self, issue: int) -> int:
        """How many of this issue's latest history entries in a row were 'waiting-for-retry'."""
        n = 0
        for e in self._history or []:  # newest first
            if e.get("issue") != issue:
                continue
            if e.get("status") != "waiting-for-retry":
                break
            n += 1
        return n

    def _give_up_if_waited_too_long(self, o: Outcome) -> None:
        """Every run retries waiting items, so cap the tries in a row: each one may use Apify credit.

        After [run] max_waits tries the item is marked failed with the reason (not closed), and the
        retry label starts it again from zero.
        """
        if o.status not in self.WAITING or not o.item.number:
            return
        tries = self._waits_in_a_row(o.item.number) + 1
        if tries < self._max_waits():
            return
        o.status = "failed"
        o.error = sanitize(f"Gave up after {tries} tries in a row: {o.error}")

    def _history_entry(self, o: Outcome) -> dict:
        item = o.item
        submitted = item.url or ""
        try:
            if urlnorm.platform(submitted) in ("instagram", "tiktok"):
                submitted = submitted.split("?", 1)[0]
            else:
                submitted = urlnorm.canonical(submitted) if not urlnorm.is_short(submitted) else submitted.split("?", 1)[0]
        except ValueError:
            submitted = submitted.split("?", 1)[0][:300]
        try:
            plat = urlnorm.platform(item.canonical or item.url)
        except ValueError:
            plat = ""
        rec = o.recipe.to_json() if o.recipe else (o.after or {})
        t = o.trace
        status = HISTORY_STATUS.get(o.status, "failed")
        entry = {
            "at": datetime.now(ZoneInfo("UTC")).isoformat(timespec="seconds"),
            "issue": item.number or "",
            "kind": item.kind,
            "attempt": history.attempts(self._history, item.number) + 1 if item.number else 1,
            "submitted": submitted[:300],
            "url": item.canonical,
            "platform": plat,
            "status": status,
            "outcome": o.status if o.kind != "restore" else "restored",
            "method": o.source if o.status == "ok" else "",
            "caption_link": t.get("caption_link"),
            "comment_link": t.get("comment_link"),
            "link_used": t.get("link_used", ""),
            "video": t.get("video"),
            "media_read": t.get("media_read", ""),
            "ms": o.ms,
            "error": "" if status == "completed" else sanitize(o.error, 240),
            "error_kind": "" if status in ("completed", "duplicate") else (o.error_kind or ERROR_KIND.get(o.status, "failed")),
            "duplicate_of": o.duplicate_of,
            "possible_duplicate": o.possible_duplicate,
            "saved": o.status == "ok",
            "name": rec.get("name", "") if rec else "",
            "model": o.model,
        }
        return history.clean(entry)

    # ------------------------------------------------------------------ issue outcomes

    def _apply_immediate(self, o: Outcome) -> None:
        item = o.item
        step = STEP_TEXT.get(o.step, o.step or "processing")
        what = {"edit": "this edit", "reread": "this re-read", "delete": "this deletion",
                "restore": "this restore"}.get(o.kind, "this recipe")
        notes = "".join(f"\n\n**Note:** {w}" for w in o.warnings)
        if o.status == "duplicate":
            dup = o.duplicate_of or item.canonical
            site = self._site_url(dup)
            why = f" ({o.error})" if o.error else ""
            self._set(item, ["duplicate"], close="not_planned",
                      comment=f"**Already in the library**{why}: {dup}" + (f"\n\nLibrary: {site}" if site else "")
                      + "\n\nNothing was downloaded or read again.")
        elif o.status == "not-recipe":
            self._set(item, ["not-recipe"], close="not_planned",
                      comment=f"Not a recipe (no ingredients and no method found). {item.canonical}{notes}")
        elif o.status == "conflict":
            self._set(item, ["failed"], close="not_planned",
                      comment=f"**Edit not applied.** {o.error}")
        elif o.status == "invalid":
            self._set(item, ["failed"], close="not_planned",
                      comment=f"**Could not apply {what}.** {o.error}")
        elif o.status == "nothing":
            self._set(item, ["failed"], close="not_planned",
                      comment=f"**Nothing to read again.** {o.error} The recipe was not changed.")
        elif o.status == "quota":
            self._set(item, ["queued"], comment=(
                f"**Gemini's daily free quota is used up** (on every model) while {step}. Nothing is "
                f"lost: {what} stays queued and runs automatically once the quota resets (the hourly "
                "run or your next share).\n\n"
                f"`{o.error[:200]}`"))
        elif o.status == "model-unavailable":
            self._set(item, ["queued"])
        elif o.status == "busy":
            tries = f"tried {o.retries} more time{'s' if o.retries != 1 else ''}" if o.retries else "no time left to retry"
            if self._gemini is not None and len(self._gemini.models) > 1:
                tries += ", across all fallback models"
            self._set(item, ["queued"], comment=(
                f"**Gemini was busy** while {step} ({tries}). Nothing is lost: {what} stays "
                "queued and is tried again automatically in the hourly run or with the next recipe "
                "you share.\n\n"
                "To try sooner, add the `retry` label (GitHub app: open the issue, tap **Labels**, "
                f"tick `retry`).\n\n`{o.error[:200]}`"))
        elif o.status == "blocked":
            self._set(item, ["queued"], comment=(
                f"**Instagram or TikTok blocked the request** (login wall or rate limit) while {step}. "
                f"Nothing is lost: {what} stays queued and is tried again automatically in the hourly run "
                f"(up to {self._max_waits()} tries in a row, then it is marked failed).\n\n"
                f"To try sooner, add the `retry` label.\n\n`{o.error[:200]}`"))
        elif o.status == "failed":
            head = "Could not add this recipe" if o.kind == "add" else f"Could not finish {what}"
            reason = {
                "invalid-url": "The link could not be used.",
                "unsupported": "This kind of link is not supported. Share an Instagram post or reel, a TikTok "
                               "video, or the page of a recipe on a website.",
                "inaccessible": "The post or page could not be opened (it may be private, deleted, or blocking "
                                "automated requests).",
                "paid": "The recipe is paid content (paywall or sold as a product), which is never used.",
                "media-failed": "There was no recipe in the caption, the comments or any link, and the video or "
                                "images could not be read.",
                "malformed-response": "Gemini's answer could not be read.",
                "rate-limit": "Gemini stayed out of quota through every automatic try.",
                "temporary": "Gemini stayed busy through every automatic try.",
            }.get(o.error_kind, f"It failed while {step}, also on the second try.")
            final = o.error_kind in ("invalid-url", "unsupported", "paid")
            self._set(item, ["failed"], close="not_planned" if final else None, comment=(
                f"**{head}.** {reason}\n\n`{o.error[:300]}`{notes}" + ("" if final else f"\n\n{RETRY_HOWTO}")))

    def _site_url(self, url: str) -> str:
        repo = self._repo()
        if "/" not in repo:
            return ""
        owner, name = repo.split("/", 1)
        return f"https://{owner.lower()}.github.io/{name}/#/r/{urlnorm.recipe_id(url)}"

    def _apply_success(self, o: Outcome) -> None:
        if o.kind in ("delete", "restore", "purge", "cover"):
            self._apply_delete_success(o)
            return
        if o.kind in ("edit", "reread"):
            self._apply_update_success(o)
            return
        r = o.recipe
        assert r is not None
        lines = [
            f"### {r.name}",
            f"{r.cuisine} \u00b7 {r.type} \u00b7 {r.time} \u00b7 source: {o.source}"
            + (f" \u00b7 model: {o.model}" if o.model else ""),
            "",
            f"Original: {r.url}" + (f" by @{r.author}" if r.author else ""),
        ]
        t = o.trace
        how = []
        if t.get("caption_link") or t.get("comment_link"):
            how.append("links found in the " + " and ".join(
                x for x, v in (("caption", t.get("caption_link")), ("comments", t.get("comment_link"))) if v))
        if t.get("more_comments"):
            how.append("all comments read")
        how.append("video downloaded" if t.get("video") else "no video download needed")
        if t.get("translation") == "failed":
            how.append("kept in its original language: the English translation could not be used (see the log)")
        lines.append(f"Extraction: {'; '.join(how)}.")
        if r.source:
            lines.append(f"Recipe from: {r.source}")
        site = self._site_url(r.url)
        if site:
            lines.append(f"Library: {site}")
        if r.needs_review:
            lines += ["", f"**Needs review:** {o.review_reason or 'see TBD items'}"]
        for w in o.warnings:
            lines += ["", f"**Note:** {w}"]
        lines += ["", "**Ingredients**"] + [f"- {i}" for i in r.ingredients]
        lines += ["", "**Steps**"] + [f"{n}. {s}" for n, s in enumerate(r.steps, 1)]
        labels = ["done"] + (["needs-review"] if r.needs_review else [])
        if o.possible_duplicate:
            labels.append("possible-duplicate")
            lines[1:1] = ["", f"**Possible duplicate** of {o.duplicate_of} ({self._site_url(o.duplicate_of)}): "
                          "same creator, and the name and ingredients are very similar. It was saved anyway; delete one of them "
                          "on the website if they are the same recipe.", ""]
        body = "\n".join(lines)
        if r.needs_review or o.possible_duplicate:
            self._set(o.item, labels, comment=body)
        else:
            self._set(o.item, ["done"], close="completed", comment=body)

    def _apply_delete_success(self, o: Outcome) -> None:
        r = o.after or {}
        before = o.before or {}
        site = self._site_url(r.get("url", ""))
        if o.kind == "purge":
            changed = not r
            self._unindex(before.get("url", ""))  # removed and pushed: its link counts as new from now on
            r = before
            lines = [f"### Deleted for good: {before.get('name', '')}",
                     "It was removed from recipes.json and cannot be restored from the website. Sharing its "
                     "link again adds it as a new recipe."]
            site = ""
        elif o.kind == "cover":
            colour = r.get("cover") == "colour"
            changed = before.get("cover", "") != r.get("cover", "")
            lines = [f"### Cover: {r.get('name', '')}",
                     ("It now shows the colour cover." if colour else "It now shows the photo.") if changed
                     else "It already showed that cover, so nothing changed."]
        elif o.kind == "restore":
            changed = bool(before.get("deleted"))
            lines = [f"### Restored: {r.get('name', '')}",
                     "It is back in the library." if changed else "It was not deleted, so nothing changed."]
        else:
            changed = not before.get("deleted")
            lines = [f"### Deleted: {r.get('name', '')}",
                     ("It is hidden from the library, search, Saved and the shopping list. Nothing was erased: "
                      "restore it on the website under Settings > Deleted recipes.") if changed
                     else "It was already deleted, so nothing changed."]
        for w in o.warnings:
            lines += ["", w]
        if site:
            lines += ["", f"Library: {site}"]
        repo = self._repo()
        if o.commit and "/" in repo:
            lines += ["", f"Commit: https://github.com/{repo}/commit/{o.commit}"]
        self._set(o.item, ["done"], close="completed", comment="\n".join(lines))

    def _apply_update_success(self, o: Outcome) -> None:
        r = o.after or {}
        title = "Edited" if o.kind == "edit" else "Re-read"
        lines = [f"### {title}: {r.get('name', '')}"]
        before = o.before or {}
        if o.kind == "reread":
            # A re-read usually rewrites most lines, so the new lists say more than a diff.
            nb = (len(before.get("ingredients") or []), len(before.get("steps") or []))
            na = (len(r.get("ingredients") or []), len(r.get("steps") or []))
            t = o.trace or {}
            model = f" (model: {o.model})" if o.model else ""
            if t.get("reread_from") == "text":
                lines.append(f"Read again from the text you pasted{model}. Nothing was downloaded. "
                             "Name, cuisine, type, time, date and recipe page were kept.")
            elif t.get("reread_from") == "link":
                lines.append(f"Read again from the page you gave. Source: {o.source}{model}. "
                             "Name, cuisine, type, time and date were kept.")
            else:
                lines.append(f"Read again from scratch. Source: {o.source}{model}. "
                             "Name, cuisine, type, time and date were kept.")
                how = (["all comments read"] if t.get("more_comments") else []) + \
                    ["video downloaded" if t.get("video") else "no video download needed"]
                if t.get("translation") == "failed":
                    how.append("kept in its original language: the English translation could not be used (see the log)")
                lines.append(f"Extraction: {'; '.join(how)}.")
            if r.get("source") != before.get("source"):
                lines.append(f"Recipe from: {r.get('source') or 'the post itself'}")
            if before == r:
                lines += ["", "No changes: the re-read gave the same ingredients and steps."]
            else:
                lines += ["", f"Now {na[0]} ingredients and {na[1]} steps (before: {nb[0]} and {nb[1]})."]
            lines += ["", "**Ingredients**"] + [f"- {i}" for i in r.get("ingredients") or []]
            lines += ["", "**Steps**"] + [f"{n}. {s}" for n, s in enumerate(r.get("steps") or [], 1)]
        else:
            changes = edits.changes(before, r)
            if changes:
                lines += ["", "**Changes**"] + changes
            else:
                lines += ["", "No changes: the recipe already looked like this."]
        for w in o.warnings:
            lines += ["", f"**Note:** {w}"]
        if r.get("needs_review"):
            lines += ["", f"**Needs review:** {o.review_reason or 'see the TBD items'}"]
        site = self._site_url(r.get("url", ""))
        if site:
            lines += ["", f"Library: {site} (live in about a minute)"]
        repo = self._repo()
        if o.commit and "/" in repo:
            lines += ["", f"Commit: https://github.com/{repo}/commit/{o.commit}",
                      "To undo: open `recipes.json` on GitHub, tap **History**; the previous version "
                      "is the commit before this one."]
        labels = ["done"] + (["needs-review"] if r.get("needs_review") else [])
        self._set(o.item, labels, close="completed", comment="\n".join(lines))
