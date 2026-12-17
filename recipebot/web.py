"""Find the full recipe on the web when the post itself does not contain it.

Where it looks, in order:
  1. links in the caption, then in the creator's own comments, then in other people's comments
     (short links such as bit.ly or tr.ee are followed first, so the real page is judged),
  2. the creator's bio links: link pages (Linktree and similar, or a "/links" page on the
     creator's site) and the creator's own website, searched for the dish through the
     WordPress search API or the sitemap.

How pages are read:
  - schema.org Recipe data, which most recipe sites embed, is used word for word: JSON-LD, or
    the older microdata markup (itemprop attributes in the HTML) that some blogs still use,
  - otherwise the readable page text is returned for Gemini to read (text only, no media).

Rules:
  - A page is only accepted when its recipe name or title matches the dish of the post
    (and, when known, its ingredients), so a different recipe of the same creator is never used.
  - Paid content (paywalled posts, recipes sold as products, courses) is never used.
  - Only public http(s) hosts are fetched; every redirect hop is checked again.
  - Pages are fetched directly first (free). When a site blocks plain requests (403, 429,
    503, Cloudflare, TLS problems) the same URL is fetched through Apify's cheerio-scraper.
"""
from __future__ import annotations

import html as htmllib
import json
import os
import re
import sys
import time
import unicodedata
from dataclasses import dataclass, field
from datetime import timedelta
from html.parser import HTMLParser
from typing import Callable
from urllib.parse import quote_plus, urljoin, urlparse

import requests

from . import urlnorm

BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/130.0 Safari/537.36"
)
_TEXT_TYPES = ("text/html", "application/xhtml", "application/json", "application/ld+json",
               "application/xml", "text/xml", "text/plain", "application/rss")


class WebError(Exception):
    """The page cannot be used (bad URL, private host, 404, not a web page, ...)."""


class Blocked(WebError):
    """The site refused a plain request; worth retrying through Apify."""


def _log(**fields) -> None:
    print(json.dumps(fields, ensure_ascii=False), file=sys.stderr, flush=True)


# --------------------------------------------------------------------------- hosts and URLs


def host_of(url: str) -> str:
    h = (urlparse(url).hostname or "").lower()
    return h[4:] if h.startswith("www.") else h


def _host_in(host: str, names: list[str]) -> bool:
    """True if host equals one of names or is a subdomain of one. "amazon.*" matches any TLD."""
    for n in names:
        n = n.lower().strip()
        if not n:
            continue
        if n.endswith(".*"):
            base = n[:-2]
            if re.search(rf"(^|\.){re.escape(base)}\.[a-z.]+$", host):
                return True
        elif host == n or host.endswith("." + n):
            return True
    return False


def _check_public(url: str) -> None:
    """Raise WebError unless url is http(s) on a public host (no private, loopback or link-local IPs)."""
    try:
        urlnorm.check_public(url)
    except urlnorm.InvalidUrl as e:
        raise WebError(str(e)) from None


# Links in text: full URLs, "www." links and bare domains with a path ("site.com/recipe").
_URL_TEXT_RE = re.compile(
    r"(?i)(?<![@\w.])(?:https?://[^\s<>()\"']+|www\.[^\s<>()\"']+|"
    r"[a-z0-9-]+(?:\.[a-z0-9-]+)*\.(?:com|net|org|co|io|blog|recipes|kitchen|food|me|uk|de|fr|ro|au|ca)"
    r"/[^\s<>()\"']*)"
)


def links_in_text(text: str) -> list[str]:
    out = []
    for m in _URL_TEXT_RE.findall(text or ""):
        u = m.rstrip(".,!?;:)]}'\"")
        if not u.lower().startswith("http"):
            u = "https://" + u
        out.append(u)
    return list(dict.fromkeys(out))


# --------------------------------------------------------------------------- fetching


@dataclass
class Page:
    url: str  # final URL after redirects
    status: int
    ctype: str
    text: str
    via: str  # "direct" | "apify"


def fetch_direct(url: str, wcfg: dict, session: requests.Session | None = None) -> Page:
    """GET a public page, following up to 5 redirects and checking every hop.

    timeout_s limits each connect and each read; page_s limits the whole fetch, so a server that
    sends a few bytes at a time cannot hold the run up to the job timeout.
    """
    s = session or requests.Session()
    limit = int(float(wcfg.get("max_page_mb", 3)) * 1024 * 1024)
    timeout = float(wcfg.get("timeout_s", 12))
    page_s = float(wcfg.get("page_s", 30))
    started = time.monotonic()

    def too_slow() -> WebError:
        return WebError(f"page too slow (over {page_s:g} s)")

    for _ in range(6):
        if time.monotonic() - started > page_s:
            raise too_slow()
        _check_public(url)
        try:
            r = s.get(url, headers={"User-Agent": BROWSER_UA, "Accept-Language": "en"},
                      timeout=timeout, allow_redirects=False, stream=True)
        except requests.exceptions.SSLError:
            raise Blocked("TLS error") from None
        except requests.RequestException as e:
            raise Blocked(type(e).__name__) from None
        with r:
            if r.status_code in (301, 302, 303, 307, 308):
                loc = r.headers.get("Location")
                if not loc:
                    raise WebError("redirect without a target")
                url = urljoin(url, loc)
                continue
            if r.status_code in (401, 403, 429, 503) or r.headers.get("cf-mitigated"):
                raise Blocked(f"HTTP {r.status_code}")
            if r.status_code >= 400:
                raise WebError(f"HTTP {r.status_code}")
            ctype = (r.headers.get("Content-Type") or "").lower()
            if ctype and not any(t in ctype for t in _TEXT_TYPES):
                raise WebError(f"not a web page ({ctype.split(';')[0]})")
            body = bytearray()
            for chunk in r.iter_content(64 * 1024):
                body += chunk
                if len(body) > limit:
                    break
                if time.monotonic() - started > page_s:
                    raise too_slow()
            text = bytes(body).decode(r.encoding or "utf-8", errors="replace")
            if "<title>Just a moment...</title>" in text or "cf-chl-" in text:
                raise Blocked("Cloudflare challenge")
            return Page(r.url or url, r.status_code, ctype, text, "direct")
    raise WebError("too many redirects")


_APIFY_PAGE_FUNCTION = r"""
async function pageFunction(context) {
    const { request, response, body, contentType } = context;
    const text = typeof body === 'string' ? body : (body ? body.toString() : '');
    return {
        key: request.userData.key,
        loadedUrl: request.loadedUrl || request.url,
        status: response ? (response.statusCode || response.status || 200) : 200,
        contentType: (contentType && contentType.type) || '',
        body: text.slice(0, __MAX__),
    };
}
"""


def fetch_via_apify(urls: list[str], wcfg: dict) -> dict[str, Page]:
    """Fetch several URLs in one Apify cheerio-scraper run (runs on Apify's servers)."""
    token = os.environ.get("APIFY_TOKEN", "").strip()
    if not token:
        raise WebError("APIFY_TOKEN not set")
    from apify_client import ApifyClient

    limit = int(float(wcfg.get("max_page_mb", 3)) * 1024 * 1024)
    client = ApifyClient(token)
    try:
        run = client.actor(wcfg.get("apify_actor") or "apify/cheerio-scraper").call(
            run_input={
                "startUrls": [{"url": u, "userData": {"key": u}} for u in urls],
                "pageFunction": _APIFY_PAGE_FUNCTION.replace("__MAX__", str(limit)),
                "maxRequestsPerCrawl": len(urls),
                "maxRequestRetries": 1,
                "maxCrawlingDepth": 0,
                "linkSelector": "",
                "maxConcurrency": 5,
                "additionalMimeTypes": ["application/json", "application/xml", "text/xml", "text/plain"],
                "ignoreSslErrors": False,
                "proxyConfiguration": {"useApifyProxy": True},
            },
            run_timeout=timedelta(seconds=int(wcfg.get("apify_timeout_s", 120))),
            logger=None,
        )
    except Exception as e:  # noqa: BLE001 - any Apify problem just means "not fetched"
        raise WebError(f"Apify: {str(e)[:160]}") from None
    if run is None or not getattr(run, "default_dataset_id", None):
        raise WebError("Apify: run did not finish")
    items = client.dataset(run.default_dataset_id).list_items(clean=True).items or []
    out: dict[str, Page] = {}
    for it in items:
        it = dict(it)
        key = it.get("key")
        status = int(it.get("status") or 200)
        if key and status < 400:
            out[key] = Page(str(it.get("loadedUrl") or key), status, str(it.get("contentType") or "").lower(),
                            str(it.get("body") or ""), "apify")
    return out


class Web:
    """Fetches pages with a per-item budget, a cache and the Apify fallback."""

    def __init__(self, cfg: dict, deadline: float | None = None):
        self.wcfg = cfg["web"]
        self.deadline = deadline
        self.started = time.monotonic()
        self.cache: dict[str, Page | Exception] = {}
        self.fetches = 0
        self.apify_runs = 0
        self.session = requests.Session()

    def time_left(self) -> float:
        left = float(self.wcfg.get("max_seconds", 120)) - (time.monotonic() - self.started)
        if self.deadline is not None:
            left = min(left, self.deadline - time.monotonic() - 60)
        return left

    def fetch_many(self, urls: list[str]) -> dict[str, Page | Exception]:
        out: dict[str, Page | Exception] = {}
        blocked: list[str] = []
        for u in dict.fromkeys(urls):
            if u in self.cache:
                out[u] = self.cache[u]
                continue
            if self.fetches >= int(self.wcfg.get("max_fetches", 15)):
                out[u] = WebError("page limit reached")
                continue
            if self.time_left() < 15:
                out[u] = WebError("no time left")
                continue
            self.fetches += 1
            try:
                out[u] = fetch_direct(u, self.wcfg, self.session)
            except Blocked as e:
                blocked.append(u)
                out[u] = e
            except WebError as e:
                out[u] = e
        if (blocked and self.wcfg.get("apify_fallback", True) and os.environ.get("APIFY_TOKEN")
                and self.apify_runs < int(self.wcfg.get("max_apify_runs", 3)) and self.time_left() > 40):
            self.apify_runs += 1
            try:
                pages = fetch_via_apify(blocked, self.wcfg)
                for u in blocked:
                    out[u] = pages.get(u) or WebError("not fetched (blocked)")
            except WebError as e:
                for u in blocked:
                    out[u] = e
        self.cache.update(out)
        return out

    def fetch(self, url: str) -> Page | Exception:
        return self.fetch_many([url])[url]


# --------------------------------------------------------------------------- page parsing

_LD_RE = re.compile(r"<script[^>]*type=[\"']application/ld\+json[\"'][^>]*>(.*?)</script>", re.S | re.I)
_NEXT_RE = re.compile(r"<script[^>]*id=[\"']__NEXT_DATA__[\"'][^>]*>(.*?)</script>", re.S | re.I)
_A_RE = re.compile(r"<a\b[^>]*?\bhref\s*=\s*[\"']([^\"']+)[\"'][^>]*>(.*?)</a>", re.S | re.I)
_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")


def clean_text(v) -> str:
    """Plain text from a JSON-LD or HTML string: entities decoded (twice), tags removed."""
    s = htmllib.unescape(htmllib.unescape(str(v or "")))
    return _WS_RE.sub(" ", _TAG_RE.sub(" ", s)).strip()


def _ld_objects(html: str):
    """Every JSON-LD object on the page, including @graph members and mainEntity."""
    stack = []
    for block in _LD_RE.findall(html or ""):
        try:
            stack.append(json.loads(block.strip()))
        except ValueError:
            continue
    while stack:
        o = stack.pop()
        if isinstance(o, list):
            stack.extend(o)
        elif isinstance(o, dict):
            yield o
            for key in ("@graph", "mainEntity", "mainEntityOfPage", "itemListElement"):
                if isinstance(o.get(key), (list, dict)):
                    stack.append(o[key])


def _has_type(o: dict, name: str) -> bool:
    t = o.get("@type")
    return name in (t if isinstance(t, list) else [t])


def _steps(v) -> list[str]:
    if isinstance(v, str):
        return [clean_text(x) for x in re.split(r"\n+|<br\s*/?>|</p>", v) if clean_text(x)]
    out: list[str] = []
    if isinstance(v, dict):
        v = [v]
    for x in v if isinstance(v, list) else []:
        if isinstance(x, str):
            out += _steps(x)
        elif isinstance(x, dict):
            if _has_type(x, "HowToSection") or "itemListElement" in x:
                out += _steps(x.get("itemListElement") or [])
            else:
                t = clean_text(x.get("text") or x.get("name") or "")
                if t:
                    out.append(t)
    return out


_ISO_RE = re.compile(r"^P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:\d+S)?)?$", re.I)


def iso_minutes(v) -> int | None:
    m = _ISO_RE.match(str(v or "").strip())
    if not m or not any(m.groups()):
        return None
    d, h, mi = (int(x or 0) for x in m.groups())
    return d * 1440 + h * 60 + mi


def fmt_minutes(m: int | None) -> str:
    if not m:
        return ""
    if m < 60:
        return f"{m} min"
    h, mm = divmod(m, 60)
    return f"{h} h {mm} min" if mm else f"{h} h"


@dataclass
class WebRecipe:
    name: str
    ingredients: list[str]
    steps: list[str]
    minutes: int | None = None
    servings: str = ""
    prep_minutes: int | None = None
    cook_minutes: int | None = None
    image: str = ""
    cuisine: str = ""
    category: str = ""


def _first_str(v) -> str:
    """First usable string of a schema.org value that may be a string, list or object."""
    if isinstance(v, list):
        for x in v:
            s = _first_str(x)
            if s:
                return s
        return ""
    if isinstance(v, dict):
        return _first_str(v.get("url") or v.get("contentUrl") or v.get("name") or "")
    return clean_text(v) if v else ""


# ---- schema.org microdata: itemscope / itemtype / itemprop attributes in the HTML.

# Elements whose value is an attribute, not their text (as in the microdata spec), plus the lazy
# loading attributes many blogs put the real image address in.
_MD_URL_ATTR = {"a": "href", "area": "href", "link": "href", "img": "src", "audio": "src",
                "video": "src", "source": "src", "embed": "src", "iframe": "src", "track": "src",
                "object": "data"}
_MD_LAZY = ("data-src", "data-lazy-src", "data-original")
_MD_VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source",
            "track", "wbr", "param", "keygen"}
# Tags that start a new line in the text of a property, so one block of steps can be split.
_MD_BREAK = {"br", "p", "div", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "ul", "ol", "dt", "dd"}
# Older vocabulary (data-vocabulary.org and early schema.org) names for the same fields.
_MD_ALIAS = {"ingredient": "recipeIngredient", "ingredients": "recipeIngredient",
             "instructions": "recipeInstructions", "photo": "image", "yield": "recipeYield"}
# Fields that are always lists; the rest keep their first value only.
_MD_LISTS = {"recipeIngredient", "recipeInstructions", "itemListElement"}


class _Microdata(HTMLParser):
    """The top-level microdata items of a page, as {"@type": ..., field: [values]} dicts."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.items: list[dict] = []
        # Open elements: (tag, item started here or None, text capture started here or None).
        # A capture is (text parts, the value lists its text goes into when the element ends).
        self.stack: list[tuple[str, dict | None, tuple[list, list] | None]] = []
        self.skip = 0  # inside <script> / <style>

    def _scope(self) -> dict | None:
        return next((item for _, item, _c in reversed(self.stack) if item is not None), None)

    def _text(self, piece: str) -> None:
        for _, _i, cap in self.stack:
            if cap is not None:
                cap[0].append(piece)

    def _close(self, i: int) -> None:
        """Close the open elements from index i up; a closed property gets its text as value."""
        for tag, _item, cap in reversed(self.stack[i:]):
            if cap is not None:
                lines = (ln.strip() for ln in "".join(cap[0]).split("\n"))
                text = "\n".join(ln for ln in lines if ln)
                for target in cap[1]:
                    target.append(text)
            if tag in ("script", "style"):
                self.skip = max(0, self.skip - 1)
        del self.stack[i:]

    def handle_starttag(self, tag, attrs):
        a = {k: (v if v is not None else "") for k, v in attrs}
        if tag == "p" and self.stack and self.stack[-1][0] == "p":
            self._close(len(self.stack) - 1)  # <p>one<p>two: the first paragraph ends
        if tag == "li":  # an <li> left open in the same list ends where the next one starts
            for i in range(len(self.stack) - 1, -1, -1):
                t = self.stack[i][0]
                if t in ("ul", "ol", "menu"):
                    break
                if t == "li":
                    self._close(i)
                    break
        if tag in _MD_BREAK:
            self._text("\n")
        props = [_MD_ALIAS.get(p, p) for p in a.get("itemprop", "").split()]
        parent = self._scope()
        item = cap = None
        if "itemscope" in a:
            types = [t.rstrip("/").rsplit("/", 1)[-1] for t in a.get("itemtype", "").split()]
            item = {"@type": types[0] if len(types) == 1 else types}
            if parent is None:
                self.items.append(item)
            for p in props if parent is not None else []:
                parent.setdefault(p, []).append(item)
        elif props and parent is not None:
            value = self._attr_value(tag, a)
            if value is not None:
                for p in props:
                    parent.setdefault(p, []).append(value)
            elif tag not in _MD_VOID:
                cap = ([], [parent.setdefault(p, []) for p in props])
        if tag not in _MD_VOID:
            self.stack.append((tag, item, cap))
            if tag in ("script", "style"):
                self.skip += 1

    @staticmethod
    def _attr_value(tag: str, a: dict) -> str | None:
        if tag in _MD_URL_ATTR:
            v = a.get(_MD_URL_ATTR[tag], "")
            if not v or v.startswith("data:"):  # a placeholder: the real image is lazy-loaded
                v = next((a[k] for k in _MD_LAZY if a.get(k)), v)
            return v
        if tag == "meta" or "content" in a:
            return a.get("content", "")
        if tag == "time" and a.get("datetime"):
            return a["datetime"]
        if tag in ("data", "meter") and "value" in a:
            return a["value"]
        return None

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in _MD_VOID and self.stack and self.stack[-1][0] == tag:
            self._close(len(self.stack) - 1)

    def handle_endtag(self, tag):
        if tag in _MD_BREAK:
            self._text("\n")
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][0] == tag:
                self._close(i)
                return

    def handle_data(self, data):
        if not self.skip:
            # Line breaks in the HTML source are only spaces; <br>, <p>, <li> make the lines.
            self._text(_WS_RE.sub(" ", data))

    def close(self):
        super().close()
        self._close(0)


def _md_flat(item: dict) -> dict:
    """A microdata item as a JSON-LD-like object: list fields stay lists, others keep one value."""
    out: dict = {"@type": item.get("@type")}
    for k, vals in item.items():
        if k == "@type":
            continue
        vals = [_md_flat(v) if isinstance(v, dict) else v for v in vals]
        if k == "recipeIngredient":
            # One element may hold the whole list, one ingredient per line.
            vals = [ln for v in vals if isinstance(v, str) for ln in v.split("\n") if ln.strip()]
        out[k] = vals if k in _MD_LISTS else vals[0] if vals else ""
    return out


def _md_objects(html: str):
    """Every microdata item on the page, nested items included (like _ld_objects)."""
    if "itemscope" not in (html or ""):
        return
    p = _Microdata()
    try:
        p.feed(html)
        p.close()
    except Exception:  # noqa: BLE001 - broken markup: use what was read
        pass
    stack = [_md_flat(i) for i in p.items]
    while stack:
        o = stack.pop(0)
        yield o
        for v in o.values():
            for x in v if isinstance(v, list) else [v]:
                if isinstance(x, dict):
                    stack.append(x)


def _recipe_objects(html: str):
    """JSON-LD objects first; the page's microdata is only read when JSON-LD gave no recipe."""
    yield from _ld_objects(html)
    yield from _md_objects(html)


def _one(v):
    """The first value of a field that may hold several."""
    return v[0] if isinstance(v, list) and v else v


def ld_recipe(html: str) -> WebRecipe | None:
    """The first schema.org Recipe on the page (JSON-LD or microdata) with ingredients and steps."""
    for o in _recipe_objects(html):
        if not _has_type(o, "Recipe"):
            continue
        ings = [clean_text(x) for x in (o.get("recipeIngredient") or o.get("ingredients") or [])
                if isinstance(x, str) and clean_text(x)]
        steps = _steps(o.get("recipeInstructions") or [])
        if not ings or not steps:
            continue
        minutes = iso_minutes(_one(o.get("totalTime")))
        if minutes is None:
            parts = [iso_minutes(_one(o.get(k))) for k in ("prepTime", "cookTime")]
            minutes = sum(p for p in parts if p) or None
        y = o.get("recipeYield")
        servings = clean_text(y[0] if isinstance(y, list) and y else y) if y else ""
        image = _first_str(o.get("image"))
        return WebRecipe(clean_text(_one(o.get("name"))), ings, steps, minutes, servings[:60],
                         iso_minutes(_one(o.get("prepTime"))), iso_minutes(_one(o.get("cookTime"))),
                         image if image.startswith("https://") and len(image) <= 500 else "",
                         _first_str(o.get("recipeCuisine"))[:40], _first_str(o.get("recipeCategory"))[:40])
    return None


# Common English recipe words. A recipe in English has plenty of them (at least 18% of its words
# in every recipe of the library, 45% typically); other languages have almost none (under 12%).
_EN_WORDS = frozenset("""
the and with of to in into until for or on onto add mix stir heat cook bake serve minute minutes
cup cups tbsp tsp teaspoon teaspoons tablespoon tablespoons then about over from each large small
chopped finely is it your you salt pepper water oil sugar flour butter garlic onion egg eggs cut
place remove pan bowl together let when are fresh black white sauce some all once while can be out
up off well this that pour taste""".split())


def looks_english(lines: list[str]) -> bool:
    """A cheap check, no API call: is this recipe text in English? Short texts count as English."""
    words = re.findall(r"[^\W\d_]+", " ".join(lines).lower())
    if len(words) < 8:
        return True
    letters = "".join(words)
    if sum(c.isascii() for c in letters) < 0.5 * len(letters):
        return False  # another script (Cyrillic, Greek, Arabic, Chinese...)
    return sum(w in _EN_WORDS for w in words) >= 0.15 * len(words)


def og_image(page: "Page") -> str:
    m = re.search(r"<meta[^>]+property=[\"']og:image(?::secure_url)?[\"'][^>]+content=[\"'](https://[^\"']+)", page.text, re.I)
    u = htmllib.unescape(m.group(1)) if m else ""
    return u if len(u) <= 500 and " " not in u else ""


def canonical_link(page: "Page") -> str:
    """The page's own <link rel="canonical"> (absolute), or ""."""
    m = (re.search(r"<link[^>]+rel=[\"']canonical[\"'][^>]+href=[\"']([^\"']+)", page.text, re.I)
         or re.search(r"<link[^>]+href=[\"']([^\"']+)[\"'][^>]+rel=[\"']canonical[\"']", page.text, re.I))
    if not m:
        return ""
    u = urljoin(page.url, htmllib.unescape(m.group(1).strip()))
    return u if u.startswith(("http://", "https://")) else ""


_PAYWALL_RE = re.compile(
    r"This post is for paid subscribers|Keep reading with a \d+-day free trial|"
    r"Subscribe to keep reading|Upgrade to paid to|available to paid subscribers|"
    r"for paying members only|members[- ]only content",
    re.I,
)


def paid_reason(page: Page) -> str:
    """Non-empty when the page is paid content: paywalled, or a recipe sold as a product."""
    for o in _ld_objects(page.text):
        if str(o.get("isAccessibleForFree", "")).lower() == "false":
            return "paywalled"
        if _has_type(o, "Product"):
            offers = o.get("offers")
            offers = offers if isinstance(offers, list) else [offers]
            for off in offers:
                try:
                    if isinstance(off, dict) and float(off.get("price") or off.get("lowPrice") or 0) > 0:
                        return "sold as a product"
                except (TypeError, ValueError):
                    pass
    if re.search(r"<meta[^>]+property=[\"']og:type[\"'][^>]+content=[\"']product", page.text, re.I):
        return "sold as a product"
    if _PAYWALL_RE.search(page.text):
        return "paywalled"
    return ""


def page_title(page: Page) -> str:
    m = (re.search(r"<meta[^>]+property=[\"']og:title[\"'][^>]+content=[\"']([^\"']+)", page.text, re.I)
         or re.search(r"<title[^>]*>(.*?)</title>", page.text, re.S | re.I)
         or re.search(r"<h1[^>]*>(.*?)</h1>", page.text, re.S | re.I))
    title = clean_text(m.group(1)) if m else ""
    # "Dish Name | Site" / "Dish Name - Site": keep the dish part.
    return re.split(r"\s+[|\u2013\u2014-]\s+", title)[0].strip() if title else ""


def readable_text(html: str, limit: int = 12000) -> str:
    h = re.sub(r"(?is)<(script|style|noscript|svg|template|iframe|form|nav|header|footer|aside)\b.*?</\1>",
               " ", html or "")
    m = re.search(r"(?is)<article\b.*?</article>", h) or re.search(r"(?is)<main\b.*?</main>", h)
    if m:
        h = m.group(0)
    h = re.sub(r"(?i)<br\s*/?>|</(?:p|li|h[1-6]|div|tr|section|ul|ol)>", "\n", h)
    h = htmllib.unescape(_TAG_RE.sub(" ", h))
    lines = [re.sub(r"[ \t\u00a0]+", " ", ln).strip() for ln in h.splitlines()]
    return "\n".join(ln for ln in lines if ln)[:limit]


# A cheap check before any Gemini call: a word that heads an ingredient list and at least three
# measured amounts. Not only English: ingredient(s) / ingrediente / ingredienti / ingredientes /
# ingrédients / ingrediënten / ingredienser, Zutaten, Hozzávalók, Składniki, Sastojci, Suroviny.
_RECIPE_SIGNAL_RE = re.compile(
    r"(?i)\b(?:ingr[eé]di[eë]n\w*|zutaten|hozz[aá]val[oó]k|sk[lł]adniki|sastojci|suroviny)\b")
# Amounts: a number or fraction character, then a unit. Besides the English units: gr (grams, common
# in Romanian, Italian and Spanish recipes), dl / cl, Romanian lingură / linguriță / cană / bucăți,
# Italian cucchiaio, Spanish cucharada, German EL / TL.
_UNIT_RE = re.compile(
    r"(?i)[\d\u00bc-\u00be\u2150-\u215e]\s*(?:g|gr|grs|grams?|grame|kg|ml|l|dl|cl|tbsp|tsp|cups?|oz|lbs?|cloves?|"
    r"tablespoons?|teaspoons?|lingur\w*|c[aă]n[aă]|c[aă]ni|buc\w*|cucchia\w*|cuchar\w*|el|tl)\b")


def looks_like_recipe_text(text: str) -> bool:
    return bool(_RECIPE_SIGNAL_RE.search(text)) and len(_UNIT_RE.findall(text)) >= 3


def page_links(page: Page) -> list[tuple[str, str]]:
    """(text, absolute url) for every link on the page, Linktree's own link list included."""
    out: list[tuple[str, str]] = []
    m = _NEXT_RE.search(page.text)
    if m:
        try:
            data = json.loads(m.group(1))
            for ln in (data.get("props", {}).get("pageProps", {}).get("links") or []):
                if isinstance(ln, dict) and ln.get("url"):
                    out.append((clean_text(ln.get("title")), str(ln["url"])))
        except ValueError:
            pass
    for href, text in _A_RE.findall(page.text):
        href = htmllib.unescape(href.strip())
        if href.startswith(("mailto:", "tel:", "javascript:", "#")):
            continue
        out.append((clean_text(text), urljoin(page.url, href)))
    seen: set[str] = set()
    uniq = []
    for t, u in out:
        if u.startswith("http") and u not in seen:
            seen.add(u)
            uniq.append((t, u))
    return uniq


# --------------------------------------------------------------------------- matching the dish

_STOP = {
    "the", "a", "an", "and", "with", "my", "easy", "best", "recipe", "recipes", "homemade", "how",
    "to", "make", "of", "in", "for", "on", "style", "simple", "quick", "perfect", "ultimate", "you",
    "your", "this", "that", "day", "is", "it", "at", "from", "by", "or", "made", "minute", "minutes",
    "www", "com", "html", "php", "p",
}


def tokens(text: str) -> set[str]:
    """Normalized significant words: accents and plurals removed, doubled letters collapsed."""
    s = unicodedata.normalize("NFKD", str(text or "").lower())
    s = "".join(c for c in s if not unicodedata.combining(c))
    out = set()
    for w in re.split(r"[^a-z0-9]+", s):
        if len(w) < 2 or w in _STOP or w.isdigit():
            continue
        if len(w) > 3 and w.endswith("s") and not w.endswith("ss"):
            w = w[:-1]
        out.add(re.sub(r"(.)\1+", r"\1", w))
    return out


def name_score(a: str | set[str], b: str | set[str]) -> float:
    ta = a if isinstance(a, set) else tokens(a)
    tb = b if isinstance(b, set) else tokens(b)
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / max(len(ta), len(tb))


def ingredient_overlap(known: list[str], found: list[str]) -> float:
    """Share of the known ingredient lines that have a word in common with the found ones."""
    pool = set().union(*(tokens(x) for x in found)) if found else set()
    lines = [tokens(x) for x in known if tokens(x)]
    if not lines or not pool:
        return 0.0
    return sum(1 for t in lines if t & pool) / len(lines)


def _slug_text(url: str) -> str:
    path = urlparse(url).path.rstrip("/")
    return path.rsplit("/", 1)[-1].replace("-", " ").replace("_", " ")


# --------------------------------------------------------------------------- the search


@dataclass
class Found:
    url: str
    title: str
    via: str  # "caption link" | "comment link" | "other comment link" | "bio link" | "submitted page"
    recipe: WebRecipe | None = None  # schema.org data, used word for word
    text: str = ""  # readable page text, for Gemini, when there is no schema.org data
    image: str = ""  # og:image when the schema.org data has none

# Links the creator gave for this very post: a page there with recipe data needs a looser
# name match than a page found by searching the creator's site.
EXPLICIT = ("caption link", "comment link")


@dataclass
class Lookup:
    """Inputs of one search plus a trace of what was tried (for logs)."""
    dish: list[str]  # names to match: Gemini's name and the caption's first line
    known_ingredients: list[str]
    caption_links: list[str]
    comment_links: list[str]
    creator_ids: list[str]  # username, full name: used to recognise the creator's own site
    bio_links: Callable[[], list[tuple[str, str]]]  # loaded only when needed (costs an Apify run)
    other_links: list[str] = field(default_factory=list)  # links in other people's comments
    tried: list[str] = field(default_factory=list)


_BAD_PATH_RE = re.compile(
    r"(?i)/(?:products?|collections?|shop|store|cart|checkout|tag|tags|category|categories|author|"
    r"account|login|wp-admin|feed)(?:/|$)|\.(?:jpe?g|png|gif|webp|pdf|mp4|zip)$"
)
_LINK_PAGE_RE = re.compile(r"(?i)/(?:links?|link-in-bio|linkinbio|bio)/?$")


class Finder:
    def __init__(self, web: Web, cfg: dict):
        self.web = web
        self.wcfg = cfg["web"]
        self.skip = list(self.wcfg.get("skip_hosts") or [])
        self.hubs = list(self.wcfg.get("link_pages") or [])
        self.min_score = float(self.wcfg.get("min_name_score", 0.7))
        self.min_link_score = float(self.wcfg.get("min_link_score", 0.4))

    def expand(self, url: str) -> str:
        """Follows short links (bit.ly, tr.ee...) to the page they point to; "" if that fails."""
        if host_of(url) not in urlnorm.SHORTENERS:
            return url
        if self.web.fetches >= int(self.wcfg.get("max_fetches", 15)) or self.web.time_left() < 15:
            return ""
        self.web.fetches += 1
        try:
            final = urlnorm.follow(url, timeout=float(self.wcfg.get("timeout_s", 12)), session=self.web.session)
        except (urlnorm.InvalidUrl, ValueError):
            return ""
        if final != url:
            _log(status="web-short-link", url=url[:120], to=final[:200])
        return "" if host_of(final) in urlnorm.SHORTENERS else final

    # ---- helpers

    def usable(self, url: str) -> bool:
        h = host_of(url)
        return bool(h) and not _host_in(h, self.skip) and not _BAD_PATH_RE.search(urlparse(url).path)

    def is_hub(self, url: str) -> bool:
        return _host_in(host_of(url), self.hubs) or bool(_LINK_PAGE_RE.search(urlparse(url).path))

    def score(self, lk: Lookup, *texts: str) -> float:
        return max((name_score(d, t) for d in lk.dish for t in texts if t), default=0.0)

    def own_site(self, lk: Lookup, url: str) -> bool:
        """True if the host looks like the creator's own (contains their username or name)."""
        label = re.sub(r"[^a-z0-9]", "", host_of(url))
        ids = [re.sub(r"[^a-z0-9]", "", i.lower()) for i in lk.creator_ids]
        return any(len(i) >= 4 and i in label for i in ids)

    # ---- site search

    def _queries(self, lk: Lookup) -> list[str]:
        words = [w for w in re.split(r"[^\w]+", (lk.dish[0] if lk.dish else "").lower())
                 if len(w) > 2 and w not in _STOP]
        out = []
        if words:
            out.append(" ".join(words[:5]))
            longest = sorted(words, key=len, reverse=True)[:1]
            if longest and longest[0] != out[0]:
                out.append(longest[0])
        return out

    def search_site(self, lk: Lookup, root: str) -> list[tuple[float, str]]:
        """Candidate recipe URLs on a creator's site: WordPress search first, then the sitemap."""
        found: list[tuple[float, str]] = []
        wp_ok = False
        for q in self._queries(lk):
            api = f"{root}/wp-json/wp/v2/posts?search={quote_plus(q)}&per_page=8&_fields=link,title"
            lk.tried.append(api)
            page = self.web.fetch(api)
            if isinstance(page, Exception):
                break
            try:
                rows = json.loads(page.text)
            except ValueError:
                break
            if not isinstance(rows, list):
                break
            wp_ok = True
            for row in rows:
                if isinstance(row, dict) and row.get("link"):
                    title = clean_text((row.get("title") or {}).get("rendered", ""))
                    found.append((self.score(lk, title, _slug_text(row["link"])), str(row["link"])))
            if found:
                return found
        if wp_ok:
            return found
        return self._from_sitemap(lk, root)

    def _from_sitemap(self, lk: Lookup, root: str) -> list[tuple[float, str]]:
        for name in ("sitemap_index.xml", "sitemap.xml", "wp-sitemap.xml"):
            url = f"{root}/{name}"
            lk.tried.append(url)
            page = self.web.fetch(url)
            if isinstance(page, Exception) or "<loc>" not in page.text:
                continue
            locs = re.findall(r"<loc>\s*(.*?)\s*</loc>", page.text, re.S)
            if "<sitemapindex" in page.text:
                children = [u for u in locs if re.search(r"(?i)post|recipe|blog|page", u)
                            and not re.search(r"(?i)product|collection|categor|tag|author|image|video", u)]
                locs = []
                for child in children[:2]:
                    lk.tried.append(child)
                    sub = self.web.fetch(child)
                    if not isinstance(sub, Exception):
                        locs += re.findall(r"<loc>\s*(.*?)\s*</loc>", sub.text, re.S)
            scored = [(self.score(lk, _slug_text(u)), htmllib.unescape(u)) for u in locs]
            return [x for x in scored if x[0] > 0]
        return []

    # ---- evaluation

    def evaluate(self, lk: Lookup, page: Page, via: str) -> Found | None:
        paid = paid_reason(page)
        if paid:
            _log(status="web-skip", url=page.url[:200], reason=paid)
            return None
        title = page_title(page)
        rec = ld_recipe(page.text)
        if rec:
            s = self.score(lk, rec.name, title)
            ok = (not lk.dish and via in EXPLICIT + ("submitted page",)) or s >= self.min_score or (via in EXPLICIT and s >= self.min_link_score) or (
                s >= 0.4 and lk.known_ingredients
                and ingredient_overlap(lk.known_ingredients, rec.ingredients) >= 0.6)
            if ok:
                return Found(page.url, rec.name or title, via, recipe=rec, image=rec.image or og_image(page))
            _log(status="web-skip", url=page.url[:200], reason=f"other dish ({rec.name[:60]!r}, score {s:.2f})")
            return None
        text = readable_text(page.text, int(self.wcfg.get("max_text_chars", 12000)))
        need = self.min_link_score if via in EXPLICIT else self.min_score
        if ((not lk.dish and via in EXPLICIT) or self.score(lk, title) >= need) and looks_like_recipe_text(text):
            return Found(page.url, title, via, text=text, image=og_image(page))
        return None

    # ---- main

    def find(self, lk: Lookup) -> Found | None:
        # (score, url, via): links the creator gave for this post come first.
        cands: list[tuple[float, str, str]] = []
        hubs: list[tuple[str, str]] = []
        sources = (("caption link", lk.caption_links, 3.0), ("comment link", lk.comment_links, 2.5),
                   ("other comment link", lk.other_links, 1.0))
        seen: set[str] = set()
        for via, links, prio in sources:
            for u in links:
                u = self.expand(u)
                k = urlnorm.key(u) if u else ""
                if not u or k in seen:
                    continue
                seen.add(k)
                if self.is_hub(u):
                    if via != "other comment link":  # someone else's link page is not the creator's
                        hubs.append((u, via))
                elif self.usable(u):
                    cands.append((prio, u, via))
        found = self._try(lk, cands)
        if found:
            return found

        if not hubs and self.wcfg.get("follow_bio_links", True):
            for _, u in lk.bio_links():
                u = self.expand(u)
                if u and (self.usable(u) or self.is_hub(u)):
                    hubs.append((u, "bio link"))
        roots: list[tuple[str, str]] = []
        cands = []
        for u, via in hubs[: int(self.wcfg.get("max_bio_links", 3))]:
            if not self.is_hub(u):
                # The creator's site itself: the page may be the recipe, and the site is searchable.
                cands.append((self.score(lk, _slug_text(u)) + 0.5, u, via))
                roots.append((f"https://{urlparse(u).hostname}", via))
                continue
            lk.tried.append(u)
            page = self.web.fetch(u)
            if isinstance(page, Exception):
                continue
            if not _host_in(host_of(page.url), self.hubs):
                roots.append((f"https://{urlparse(page.url).hostname}", via))
            for text, link in page_links(page):
                if not self.usable(link):
                    continue
                s = self.score(lk, text, _slug_text(link))
                if s > 0.3:
                    cands.append((s, link, via))
                if self.own_site(lk, link):
                    roots.append((f"https://{urlparse(link).hostname}", via))
        found = self._try(lk, cands)
        if found:
            return found

        cands = []
        for root, via in list(dict.fromkeys(roots))[:2]:
            if not self.usable(root + "/"):
                continue
            cands += [(s, u, via) for s, u in self.search_site(lk, root) if self.usable(u)]
        return self._try(lk, cands)

    def _try(self, lk: Lookup, cands: list[tuple[float, str, str]]) -> Found | None:
        best: dict[str, tuple[float, str]] = {}
        for s, u, via in cands:
            if u not in best or s > best[u][0]:
                best[u] = (s, via)
        ranked = sorted(best.items(), key=lambda kv: -kv[1][0])[: int(self.wcfg.get("max_pages", 6))]
        if not ranked:
            return None
        pages = self.web.fetch_many([u for u, _ in ranked])
        for u, (_, via) in ranked:
            lk.tried.append(u)
            page = pages.get(u)
            if isinstance(page, Page):
                found = self.evaluate(lk, page, via)
                if found:
                    return found
        return None


def read_page(web: Web, url: str) -> Found | None:
    """A recipe page submitted directly. Raises WebError when the page cannot be fetched.

    Returns Found with schema.org data (used word for word) or with the readable text (for
    Gemini) when the page looks like a recipe, else None. Paid pages are refused.
    """
    page = web.fetch(url)
    if isinstance(page, Exception):
        raise page if isinstance(page, WebError) else WebError(str(page))
    paid = paid_reason(page)
    if paid:
        raise PaidContent(f"This page is {paid}, so it is not used")
    rec = ld_recipe(page.text)
    title = page_title(page)
    if rec:
        return Found(page.url, rec.name or title, "submitted page", recipe=rec, image=rec.image or og_image(page))
    text = readable_text(page.text, int(web.wcfg.get("max_text_chars", 12000)))
    if looks_like_recipe_text(text):
        return Found(page.url, title, "submitted page", text=text, image=og_image(page))
    return None


class PaidContent(WebError):
    """A paywalled page or a recipe sold as a product: never used."""
