"""Central URL handling for every recipe source: platform detection, normalization,
comparison keys, redirect / short-link resolution and the site's recipe id.

  platform(url)   "instagram" | "tiktok" | "web"   (ValueError for anything that is not http(s))
  canonical(url)  the form stored in recipes.json:
                    Instagram  https://www.instagram.com/p/<code>/
                    TikTok     https://www.tiktok.com/@<user>/video/<id>   (user may be empty: "@")
                    website    scheme://host/path?query  (lower-case host, no fragment, no
                               tracking parameters, remaining parameters sorted)
  key(url)        what two URLs must share to be the same content: "ig:<code>", "tt:<id>",
                  "web:<host without www>/<path without trailing slash>?<query>"
  recipe_id(url)  the id the website uses in links and saved data (#/r/<id>); index.html
                  computes the same value (recipeId), keep the two in step.

Short links (Instagram /share/, vm.tiktok.com, bit.ly...) are only resolved by resolve(),
which follows redirects one hop at a time and refuses private or non-http(s) hosts.
"""
from __future__ import annotations

import ipaddress
import re
import socket
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlunparse

import requests

from . import urls as ig

BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/130.0 Safari/537.36"
)

# Query parameters that only track where a click came from. Dropped everywhere.
_TRACKING_PREFIXES = ("utm_", "mc_", "pk_", "hsa_", "ga_", "_hs", "vero_", "oly_")
_TRACKING = {
    "fbclid", "gclid", "dclid", "gbraid", "wbraid", "msclkid", "yclid", "twclid", "ttclid", "igsh", "igshid",
    "ig_rid", "ig_mid", "_ga", "_gl", "ref", "ref_src", "ref_url", "referrer", "si", "s_cid", "cmpid", "spm",
    "share_id", "share_app_id", "share_link_id", "share_item_id", "is_from_webapp", "sender_device",
    "sender_web_id", "web_id", "_r", "_t", "tt_from", "u_code", "preview_pb", "timestamp", "user_id",
    "is_copy_url", "checksum", "sec_uid", "social_sharing", "epik", "srsltid",
    "fb_action_ids", "fb_action_types", "fb_source", "mibextid", "rdt", "trk",
}
# Hosts that only redirect to another URL. Their links are resolved before anything else.
SHORTENERS = {
    "bit.ly", "bitly.com", "tinyurl.com", "goo.gl", "t.co", "ow.ly", "buff.ly", "rebrand.ly", "cutt.ly",
    "shorturl.at", "is.gd", "v.gd", "tr.ee", "lnkd.in", "rb.gy", "t.ly", "tiny.cc", "s.id", "shor.by",
    "bl.ink", "dub.sh", "spoti.fi", "vm.tiktok.com", "vt.tiktok.com", "pin.it", "l.instagram.com",
    "linkin.bio", "flip.it", "app.link", "trib.al", "hubs.ly", "zpr.io",
}

_TT_VIDEO_RE = re.compile(r"tiktok\.com/@([A-Za-z0-9._]{0,30})/(?:video|photo)/(\d{6,25})", re.I)
_TT_V_RE = re.compile(r"tiktok\.com/v/(\d{6,25})", re.I)
_TT_EMBED_RE = re.compile(r"tiktok\.com/(?:embed(?:/v2)?|player/v1)/(\d{6,25})", re.I)
_TT_SHORT_RE = re.compile(r"^https?://(?:vm|vt)\.tiktok\.com/|tiktok\.com/t/", re.I)
_ANY_URL_RE = re.compile(r"https?://[^\s<>\"'`{}|\\^\[\]]+", re.I)


class InvalidUrl(ValueError):
    """Not a link that can be processed (malformed, not http(s), a private host...)."""


class Unsupported(ValueError):
    """A recognised platform, but not a link to a single post (a profile, a story...)."""


def host_of(url: str) -> str:
    h = (urlparse(url or "").hostname or "").lower().rstrip(".")
    return h[4:] if h.startswith("www.") else h


def _host_is(host: str, name: str) -> bool:
    return host == name or host.endswith("." + name)


def platform(url: str) -> str:
    p = urlparse((url or "").strip())
    if p.scheme not in ("http", "https") or not p.hostname:
        raise InvalidUrl(f"Not a web link: {str(url)[:120]}")
    h = host_of(url)
    if _host_is(h, "instagram.com") or h == "instagr.am":
        return "instagram"
    if _host_is(h, "tiktok.com"):
        return "tiktok"
    return "web"


def is_short(url: str) -> bool:
    """True when the URL must be resolved (followed) before it can be normalized."""
    h = host_of(url)
    if h in SHORTENERS:
        return True
    if _host_is(h, "instagram.com") and "/share/" in (urlparse(url).path or ""):
        return True
    return bool(_TT_SHORT_RE.search(url or ""))


def extract_urls(text: str | None) -> list[str]:
    """Every http(s) URL in a text, in order, trailing punctuation removed, duplicates dropped."""
    out = []
    for m in _ANY_URL_RE.findall(text or ""):
        out.append(m.rstrip(".,!?;:)]}'\"’”"))
    return list(dict.fromkeys(out))


def first_url(text: str | None) -> str | None:
    """The first link in a shared text: an Instagram or TikTok link wins over others."""
    found = extract_urls(text)
    for u in found:
        try:
            if platform(u) in ("instagram", "tiktok"):
                return u
        except InvalidUrl:
            continue
    return found[0] if found else None


def _clean_query(query: str) -> str:
    keep = [(k, v) for k, v in parse_qsl(query, keep_blank_values=True)
            if k.lower() not in _TRACKING and not k.lower().startswith(_TRACKING_PREFIXES)]
    return urlencode(sorted(keep), doseq=True)


def _web_canonical(url: str) -> str:
    p = urlparse(url.strip())
    if p.scheme not in ("http", "https") or not p.hostname:
        raise InvalidUrl(f"Not a web link: {url[:120]}")
    if p.username or p.password:
        raise InvalidUrl("Links with a user name or password are not accepted")
    host = p.hostname.lower().rstrip(".")
    port = p.port
    netloc = host if port in (None, 80, 443) else f"{host}:{port}"
    path = re.sub(r"/{2,}", "/", p.path or "/")
    return urlunparse((p.scheme.lower(), netloc, path, "", _clean_query(p.query), ""))


def canonical(url: str) -> str:
    """The stored form of a post or page URL. Short links must be resolved first."""
    plat = platform(url)
    if is_short(url) and plat != "web":
        raise Unsupported("Short link must be resolved first")
    if plat == "instagram":
        try:
            return ig.canonical(url)
        except ValueError:
            raise Unsupported("Only Instagram post and reel links can be added (not profiles or stories)") from None
    if plat == "tiktok":
        m = _TT_VIDEO_RE.search(url)
        if m:
            return f"https://www.tiktok.com/@{m.group(1)}/video/{m.group(2)}"
        m = _TT_V_RE.search(url) or _TT_EMBED_RE.search(url)
        if m:
            return f"https://www.tiktok.com/@/video/{m.group(1)}"
        raise Unsupported("Only TikTok video links can be added (not profiles or searches)")
    if is_short(url):
        raise Unsupported("Short link must be resolved first")
    return _web_canonical(url)


def key(url: str) -> str:
    """Comparison key: equal keys mean the same post or page."""
    try:
        c = canonical(url)
    except ValueError:
        return ""
    plat = platform(c)
    if plat == "instagram":
        return "ig:" + ig.shortcode(c)
    if plat == "tiktok":
        return "tt:" + c.rsplit("/", 1)[-1]
    p = urlparse(c)
    path = p.path.rstrip("/") or ""
    return "web:" + host_of(c) + path + (("?" + p.query) if p.query else "")


def recipe_id(url: str) -> str:
    """Site id: the Instagram code, "tt<video id>", or "w" + FNV-1a hash of the web key."""
    k = key(url)
    if k.startswith("ig:"):
        return k[3:]
    if k.startswith("tt:"):
        return "tt" + k[3:]
    h = 0x811C9DC5
    for b in (k or url).encode("utf-8"):
        h ^= b
        h = (h * 0x01000193) & 0xFFFFFFFF
    return "w" + _base36(h)


def _base36(n: int) -> str:
    digits = "0123456789abcdefghijklmnopqrstuvwxyz"
    out = ""
    while True:
        n, r = divmod(n, 36)
        out = digits[r] + out
        if not n:
            return out


def check_public(url: str) -> None:
    """Raise InvalidUrl unless url is http(s) on a public host (no private, loopback or link-local IPs)."""
    p = urlparse(url)
    if p.scheme not in ("http", "https") or not p.hostname or p.username or p.password:
        raise InvalidUrl(f"not a public web link: {url[:120]}")
    if p.port not in (None, 80, 443):
        raise InvalidUrl(f"unusual port in {url[:120]}")
    try:
        infos = socket.getaddrinfo(p.hostname, None)
    except OSError:
        raise InvalidUrl(f"host not found: {p.hostname}") from None
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if not ip.is_global or ip.is_multicast:
            raise InvalidUrl(f"{p.hostname} is not a public host")


_RESOLVE_CACHE: dict[str, str] = {}


def follow(url: str, timeout: float = 10, max_hops: int = 6, session: requests.Session | None = None) -> str:
    """Final URL after redirects, checking every hop is public. Cached per run.

    Uses HEAD first and falls back to a streamed GET (some shorteners refuse HEAD). The body is
    never read. Returns the last URL reached even when a later hop fails.
    """
    if url in _RESOLVE_CACHE:
        return _RESOLVE_CACHE[url]
    s = session or requests
    current = url
    for _ in range(max_hops):
        check_public(current)
        r = None
        for method in ("HEAD", "GET"):
            try:
                r = s.request(method, current, headers={"User-Agent": BROWSER_UA}, timeout=timeout,
                              allow_redirects=False, stream=True)
                r.close()
            except requests.RequestException:
                r = None
                continue
            if method == "HEAD" and r.status_code in (403, 405, 400, 501):
                continue
            break
        if r is None:
            break
        loc = r.headers.get("Location")
        if r.status_code not in (301, 302, 303, 307, 308) or not loc:
            break
        nxt = urljoin(current, loc)
        if platform(nxt) == "instagram" and not is_short(nxt):
            current = nxt
            break  # never request instagram.com pages themselves (login walls)
        current = nxt
    _RESOLVE_CACHE[url] = current
    return current


def resolve(url: str, timeout: float = 15) -> str:
    """Canonical form of a submitted link, following short links when needed.

    Raises InvalidUrl / Unsupported with a message meant for the user.
    """
    url = (url or "").strip()
    if not url:
        raise InvalidUrl("Empty link")
    plat = platform(url)
    if plat == "instagram":
        try:
            return ig.resolve(url, timeout=int(timeout))
        except ValueError as e:
            raise Unsupported(str(e)) from None
    if is_short(url):
        final = follow(url, timeout=timeout)
        if final == url or is_short(final):
            raise InvalidUrl(f"Could not follow the short link {url[:80]}")
        return canonical(final)
    return canonical(url)
