"""Fakes for the bot tests: Gemini, the post fetchers and the web. No network, no API keys."""
from __future__ import annotations

import json
from pathlib import Path
from unittest import mock

from recipebot import config as config_mod
from recipebot import fetchers, urlnorm, web
from recipebot.gemini import GeminiBusy, QuotaExceeded
from recipebot.models import Extraction
from recipebot.processor import Item, Processor


def cfg() -> dict:
    c = config_mod.load()
    c["run"]["max_items_per_run"] = 50
    return c


def ex(name="Chili Oil", ingredients=("1 cup oil", "2 tbsp chili flakes"), steps=("Heat the oil.", "Pour it over."),
       cap_ing=True, cap_steps=True, is_recipe=True, cuisine="Asian", type_="Condiment") -> Extraction:
    return Extraction(is_recipe=is_recipe, name=name, cuisine=cuisine, type=type_, time="20 min",
                      ingredients=list(ingredients), steps=list(steps), caption_has_ingredients=cap_ing,
                      caption_has_steps=cap_steps, needs_review=False, review_reason="")


class FakeGemini:
    """Records every call. caption / web / media are Extractions or exceptions to raise."""

    def __init__(self, caption=None, web_=None, media=None):
        self.caption = caption if caption is not None else ex(cap_ing=False, cap_steps=False, ingredients=(), steps=())
        self.web = web_ if web_ is not None else ex()
        self.media = media if media is not None else ex(ingredients=("~1 cup oil",), steps=("Fry.",))
        self.calls: list[str] = []
        self.busy_retries = 0
        self.used: list[str] = []
        self.run_used: list[str] = []
        self.model = "fake-model"
        self.models = ["fake-model"]

    def start_item(self):
        pass

    def _ret(self, what, v):
        self.calls.append(what)
        if isinstance(v, Exception):
            raise v
        return v.model_copy(deep=True)

    def from_caption(self, caption, cuisines, types_, comments=None):
        # caption may be a function of (caption, comments), to answer from what was actually sent.
        v = self.caption(caption, list(comments or [])) if callable(self.caption) else self.caption
        return self._ret("caption", v)

    def from_web(self, page_text, title, url, caption, cuisines, types_):
        return self._ret("web", self.web)

    def from_media(self, caption, media, missing, cuisines, types_, comments=None):
        return self._ret("media", self.media)



def post(url="https://www.instagram.com/p/ABCDE12345/", caption="", comments=(), others=(), author="cook",
         platform="instagram", media=True, download=None, more=None, pinned=None) -> fetchers.Post:
    """more: (creator comments, other comments) returned by the deeper comments fetch, or None
    when the platform has none (TikTok)."""
    calls = {"download": 0, "more_comments": 0, "pinned": 0}

    def _pinned():
        calls["pinned"] += 1
        if isinstance(pinned, Exception):
            raise pinned
        return list(pinned[0]), list(pinned[1]), list(pinned[2])

    def _more():
        calls["more_comments"] += 1
        return list(more[0]), list(more[1])

    def _dl(dest: Path):
        calls["download"] += 1
        if download is not None:
            return download(dest, calls["download"])
        p = dest / "media_0.mp4"
        p.write_bytes(b"0" * 1024)
        return [fetchers.MediaFile(p, "video/mp4")]

    p = fetchers.Post(url, caption, "video", "apify", ["https://scontent.cdninstagram.com/v.mp4"] if media else [],
                      [], _dl if media else None, author=author, creator_comments=list(comments),
                      platform=platform, other_comments=list(others),
                      _more_comments=_more if more is not None else None,
                      _pinned_comments=_pinned if pinned is not None else None)
    p.calls = calls  # type: ignore[attr-defined]
    return p


def ld_page(name="Crispy Chili Oil", ingredients=("1 cup neutral oil", "3 tbsp chili flakes", "1 tsp salt"),
            steps=("Heat the oil.", "Pour over the flakes."), extra: dict | None = None) -> str:
    data = {"@context": "https://schema.org", "@type": "Recipe", "name": name,
            "recipeIngredient": list(ingredients),
            "recipeInstructions": [{"@type": "HowToStep", "text": s} for s in steps],
            "prepTime": "PT10M", "cookTime": "PT15M", "totalTime": "PT25M", "recipeYield": ["4 servings"],
            "image": ["https://example.com/chili.jpg"], "recipeCuisine": "Chinese", "recipeCategory": "Condiment"}
    data.update(extra or {})
    return (f"<html><head><title>{name} | Site</title><script type=\"application/ld+json\">{json.dumps(data)}"
            "</script></head><body><h1>" + name + "</h1></body></html>")


def text_page(title="Grandma's Plum Cake") -> str:
    return (f"<html><head><title>{title}</title></head><body><article><h1>{title}</h1><h2>Ingredients</h2><ul>"
            "<li>200 g flour</li><li>100 g sugar</li><li>2 tbsp butter</li><li>500 g plums</li></ul>"
            "<h2>Method</h2><p>Mix and bake.</p></article></body></html>")


class FakeWeb:
    """Patches web.Web.fetch_many and urlnorm.follow with fixed pages and redirects."""

    def __init__(self, pages: dict[str, str | Exception] | None = None, redirects: dict[str, str] | None = None):
        self.pages = pages or {}
        self.redirects = redirects or {}
        self.fetched: list[str] = []
        self._patches = []

    def _fetch_many(self, w, urls):
        out = {}
        for u in dict.fromkeys(urls):
            if u in w.cache:
                out[u] = w.cache[u]
                continue
            w.fetches += 1
            self.fetched.append(u)
            final = self.redirects.get(u, u)
            body = self.pages.get(final)
            if body is None:
                out[u] = web.WebError("HTTP 404")
            elif isinstance(body, Exception):
                out[u] = body
            else:
                out[u] = web.Page(final, 200, "text/html", body, "direct")
        w.cache.update(out)
        return out

    def _follow(self, url, timeout=10, max_hops=6, session=None):
        return self.redirects.get(url, url)

    def __enter__(self):
        fake = self

        def fm(w, urls):
            return fake._fetch_many(w, urls)

        self._patches = [mock.patch.object(web.Web, "fetch_many", fm),
                         mock.patch.object(urlnorm, "follow", self._follow)]
        for p in self._patches:
            p.start()
        return self

    def __exit__(self, *a):
        for p in self._patches:
            p.stop()


def processor(gemini: FakeGemini, records: list[dict] | None = None, **kw) -> Processor:
    p = Processor(cfg(), dry_run=True, **kw)
    p._gemini = gemini  # type: ignore[assignment]
    p.load_library(records or [])
    return p


def record(url, name="Old Recipe", ingredients=("1 cup oil",), source="", deleted="") -> dict:
    return {"name": name, "cuisine": "Asian", "type": "Main", "time": "10 min", "ingredients": list(ingredients),
            "steps": ["Cook."], "url": url, "author": "", "source": source, "needs_review": False,
            "added": "2026-12-01", "servings": "", "prep_time": "", "cook_time": "", "image": "", "deleted": deleted}


def run_one(p: Processor, url: str, fetched=None, records=None, issue=None, kind="add", data=None):
    """process_one with fetchers.fetch patched to return `fetched` (a Post, an exception, or None)."""
    calls = {"fetch": 0}

    def fake_fetch(u, cfg, order, platform="instagram"):
        calls["fetch"] += 1
        if isinstance(fetched, Exception):
            raise fetched
        if fetched is None:
            raise AssertionError("fetch should not be called")
        return fetched

    recs = records if records is not None else list(p._records)
    state = {r["url"]: r for r in recs}
    known = set(p._index)
    item = Item(url=url, issue=issue, kind=kind, data=data)
    with mock.patch.object(fetchers, "fetch", fake_fetch), mock.patch("time.sleep"), \
            mock.patch.object(fetchers, "tiktok_bio_links", lambda *a: []), \
            mock.patch.object(fetchers, "profile_links", lambda *a: []):
        out = p.process_one(item, known, ["Asian"], ["Main", "Condiment"], state)
    out.fetch_calls = calls["fetch"]  # type: ignore[attr-defined]
    return out


__all__ = ["GeminiBusy", "QuotaExceeded"]
