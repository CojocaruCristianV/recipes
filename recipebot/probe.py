"""Debug helper: save the raw Apify output for a post and its creator's profile.

  python -m recipebot --probe <instagram post url>

Runs the configured Instagram actor three times (post, comments, creator profile) and
writes each raw dataset to .probe/<shortcode>_<kind>.json (git-ignored). Nothing is
committed and no issue is touched. Used to confirm which fields the actor returns
before code depends on them. Costs a few Apify runs (well under 0.01 USD each).

Then a free check, without Apify and without logging in: Instagram's own comment list for
the post (the one the Instagram app shows, which lists pinned comments first), asked
directly and through yt-dlp. It shows whether Instagram answers at all from this machine
and, if so, whether a comment carries a pin flag.
"""
from __future__ import annotations

import json
import os
import re
import sys
from datetime import timedelta

from . import urls, web
from .config import ROOT

PROBE_DIR = ROOT / ".probe"


def _run(client, actor: str, run_input: dict, timeout_s: int) -> list[dict]:
    run = client.actor(actor).call(run_input=run_input, run_timeout=timedelta(seconds=timeout_s), logger=None)
    if run is None:
        raise RuntimeError("actor run did not return")
    dataset_id = getattr(run, "default_dataset_id", None)
    if not dataset_id:
        raise RuntimeError(f"no dataset (status {getattr(run, 'status', '?')})")
    return [dict(i) for i in (client.dataset(dataset_id).list_items(limit=50, clean=True).items or [])]


def _summary(items: list[dict]) -> str:
    """Top-level keys of the first item, so the console shows what came back."""
    if not items:
        return "0 items"
    keys = sorted(items[0].keys())
    return f"{len(items)} item(s); keys: {', '.join(keys)}"


def _pin_fields(c: dict) -> dict:
    """Any field of a comment whose name mentions pinning, as the actor returned it."""
    return {k: v for k, v in c.items() if "pin" in k.lower()}


def _comment_lines(comments: list, owner: str, coauthors: set[str]) -> list[str]:
    """One line per comment: who wrote it (creator / collaborator / other, never other people's
    names), pin fields, whether it looks like a recipe, and the start of the text for the creator's
    own and recipe-like comments only."""
    out = []
    for i, c in enumerate(comments or []):
        if not isinstance(c, dict):
            continue
        who = str(c.get("ownerUsername") or (c.get("owner") or {}).get("username") or "").lower()
        role = "creator" if who and who == owner.lower() else "collaborator" if who in coauthors else "other"
        text = str(c.get("text") or "")
        recipe = web.looks_like_recipe_text(text)
        show = role != "other" or recipe
        line = f"  [{i}] {role:<12} len={len(text):<5} recipe_like={str(recipe):<5} pin={_pin_fields(c) or '-'}"
        if show:
            line += "  text: " + text[:90].replace("\n", " / ")
        out.append(line)
        for r in c.get("replies") or []:
            if isinstance(r, dict):
                rw = str(r.get("ownerUsername") or "").lower()
                rrole = "creator" if rw and rw == owner.lower() else "collaborator" if rw in coauthors else "other"
                rt = str(r.get("text") or "")
                out.append(f"      reply {rrole:<12} len={len(rt):<5} recipe_like={web.looks_like_recipe_text(rt)}")
    return out


def report(post: list[dict], comments: list[dict] | None) -> str:
    """Plain-text summary of what the actor returned for a post, for the Actions log."""
    if not post:
        return "post: nothing returned"
    p = post[0]
    owner = str(p.get("ownerUsername") or "")
    coauthors = {str(c.get("username") or "").lower() for c in (p.get("coauthorProducers") or []) if isinstance(c, dict)}
    caption = str(p.get("caption") or "")
    lines = [
        f"post: owner=@{owner} collaborators={sorted(coauthors) or '-'} type={p.get('type')} "
        f"commentsCount={p.get('commentsCount')}",
        f"caption: len={len(caption)} recipe_like={web.looks_like_recipe_text(caption)} "
        f"links={web.links_in_text(caption)[:5]}",
        f"comment keys (post): {sorted((p.get('latestComments') or [{}])[0].keys()) if p.get('latestComments') else '-'}",
        f"latestComments (come with the post): {len(p.get('latestComments') or [])}",
    ]
    fc = p.get("firstComment")
    if isinstance(fc, dict):
        lines.append(f"firstComment: dict keys={sorted(fc.keys())}")
        lines += _comment_lines([fc], owner, coauthors)
    elif fc:
        t = str(fc)
        lines.append(f"firstComment: text len={len(t)} recipe_like={web.looks_like_recipe_text(t)} "
                     f"in comments run={any(str(c.get('text') or '') == t for c in (comments or []))}"
                     f" in latestComments={any(str(c.get('text') or '') == t for c in (p.get('latestComments') or []))}")
        lines.append("  text: " + t[:400].replace("\n", " / "))
    else:
        lines.append("firstComment: -")
    lines += _comment_lines(p.get("latestComments") or [], owner, coauthors)
    if comments is not None:
        lines.append(f"comments run: {len(comments)} item(s); keys: {sorted(comments[0].keys()) if comments else '-'}")
        lines += _comment_lines(comments, owner, coauthors)
    return "\n".join(lines)


def probe(url: str, cfg: dict) -> int:
    token = os.environ.get("APIFY_TOKEN", "").strip()
    if not token:
        print("APIFY_TOKEN not set (a repository secret)", file=sys.stderr)
        return 2
    from apify_client import ApifyClient

    canonical = urls.resolve(url)
    code = urls.shortcode(canonical)
    fcfg = cfg["fetch"]
    actor = fcfg["apify_actor"]
    timeout_s = int(fcfg["apify_timeout_s"])
    client = ApifyClient(token)
    PROBE_DIR.mkdir(exist_ok=True)

    jobs = [
        ("post", {"directUrls": [canonical], "resultsType": "posts", "resultsLimit": 1, "addParentData": False}),
        ("comments", {"directUrls": [canonical], "resultsType": "comments",
                      "resultsLimit": int(fcfg.get("comments_limit", 30))}),
    ]
    owner = ""
    got: dict[str, list[dict]] = {}
    for kind, run_input in jobs:
        try:
            items = _run(client, actor, run_input, timeout_s)
        except Exception as e:  # noqa: BLE001 - debug tool, report and continue
            print(f"{kind}: FAILED {type(e).__name__}: {str(e)[:200]}", file=sys.stderr)
            continue
        got[kind] = items
        path = PROBE_DIR / f"{code}_{kind}.json"
        path.write_text(json.dumps(items, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
        print(f"{kind}: {_summary(items)} -> {path.relative_to(ROOT)}", file=sys.stderr)
        if kind == "post" and items:
            owner = str(items[0].get("ownerUsername") or "")

    if owner:
        profile_url = f"https://www.instagram.com/{owner}/"
        try:
            items = _run(client, actor, {"directUrls": [profile_url], "resultsType": "details", "resultsLimit": 1},
                         timeout_s)
            path = PROBE_DIR / f"{code}_profile.json"
            path.write_text(json.dumps(items, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
            print(f"profile (@{owner}): {_summary(items)} -> {path.relative_to(ROOT)}", file=sys.stderr)
        except Exception as e:  # noqa: BLE001
            print(f"profile: FAILED {type(e).__name__}: {str(e)[:200]}", file=sys.stderr)
    else:
        print("profile: skipped (no ownerUsername in the post result)", file=sys.stderr)
    print("\n" + report(got.get("post") or [], got.get("comments")), file=sys.stderr)
    print("\n" + instagram_api_report(canonical, code, owner), file=sys.stderr)
    return 0


# Instagram's web app id, as yt-dlp uses it (yt_dlp/extractor/instagram.py, _APP_IDS["web"]).
_IG_APP_ID = "936619743392459"
_IG_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"


def _media_pk(code: str) -> int:
    """Instagram's numeric media id for a shortcode (as yt-dlp's _id_to_pk)."""
    if len(code) > 28:
        code = code[:-28]
    n = 0
    for ch in code:
        n = n * 64 + _IG_ALPHABET.index(ch)
    return n


def _api_comment_lines(comments: list, owner: str) -> list[str]:
    """Like _comment_lines, for Instagram's own comment objects (user.username, text, pin fields)."""
    out = []
    for i, c in enumerate(comments or []):
        if not isinstance(c, dict):
            continue
        who = str((c.get("user") or {}).get("username") or (c.get("owner") or {}).get("username") or "").lower()
        role = "creator" if who and owner and who == owner.lower() else "other"
        text = str(c.get("text") or "")
        recipe = web.looks_like_recipe_text(text)
        line = f"  [{i}] {role:<7} len={len(text):<5} recipe_like={str(recipe):<5} pin={_pin_fields(c) or '-'}"
        if role == "creator" or recipe:
            line += "  text: " + text[:90].replace("\n", " / ")
        out.append(line)
    return out


def instagram_api_report(url: str, code: str, owner: str) -> str:
    """Free check: Instagram's own comment list, without login. Writes the raw answer to
    .probe/<code>_igapi.json and returns a summary (status, error message, pin fields)."""
    import requests

    UA = urls.UA

    lines = ["instagram comments (free, no login):"]
    if not code:
        return lines[0] + " skipped (no shortcode in the link)"
    pk = _media_pk(code)
    api = f"https://www.instagram.com/api/v1/media/{pk}/comments/?can_support_threading=true&permalink_enabled=false"
    headers = {"User-Agent": UA, "X-IG-App-ID": _IG_APP_ID, "X-ASBD-ID": "359341", "X-IG-WWW-Claim": "0",
               "Origin": "https://www.instagram.com", "Referer": url, "Accept": "*/*"}
    try:
        r = requests.get(api, headers=headers, timeout=20, allow_redirects=False)
        body: object = None
        try:
            body = r.json()
        except ValueError:
            pass
        where = r.headers.get("Location", "")
        lines.append(f"  direct: HTTP {r.status_code}" + (f" -> {where[:80]}" if where else "") +
                     (f" json keys={sorted(body.keys())}" if isinstance(body, dict) else f" not JSON ({len(r.text)} chars)"))
        if isinstance(body, dict):
            (PROBE_DIR / f"{code}_igapi.json").write_text(json.dumps(body, ensure_ascii=False, indent=2, default=str),
                                                          encoding="utf-8")
            if body.get("message") or body.get("status") != "ok":
                lines.append(f"  direct: status={body.get('status')!r} message={str(body.get('message'))[:120]!r}")
            top_pins = {k: v for k, v in body.items() if "pin" in k.lower()}
            if top_pins:
                lines.append(f"  direct: pin fields on the answer: {json.dumps(top_pins, default=str)[:300]}")
            comments = body.get("comments") or []
            if comments:
                lines.append(f"  direct: {len(comments)} comment(s); keys: {sorted(comments[0].keys())}")
                lines += _api_comment_lines(comments, owner)
    except Exception as e:  # noqa: BLE001 - debug tool
        lines.append(f"  direct: FAILED {type(e).__name__}: {str(e)[:200]}")

    try:
        import yt_dlp

        msgs: list[str] = []

        class _Log:
            def debug(self, m):
                if "comment" in str(m).lower():
                    msgs.append(str(m))

            def info(self, m):
                self.debug(m)

            def warning(self, m):
                msgs.append("WARNING " + str(m))

            def error(self, m):
                msgs.append("ERROR " + str(m))

        opts = {"quiet": True, "skip_download": True, "getcomments": True, "logger": _Log(),
                "socket_timeout": 30, "http_headers": {"User-Agent": UA}}
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=False) or {}
            got = info.get("comments")
            lines.append(f"  yt-dlp: post read; comment_count={info.get('comment_count')} "
                         f"comments returned={len(got) if isinstance(got, list) else got!r}")
            for i, c in enumerate((got or [])[:20]):
                who = str(c.get("author") or "").lower()
                role = "creator" if who and owner and who == owner.lower() else "other"
                text = str(c.get("text") or "")
                line = f"  [{i}] {role:<7} len={len(text):<5} recipe_like={web.looks_like_recipe_text(text)}"
                if role == "creator":
                    line += "  text: " + text[:90].replace("\n", " / ")
                lines.append(line)
        except Exception as e:  # noqa: BLE001
            msg = re.sub(r"\x1b\[[0-9;]*m", "", str(e))
            lines.append(f"  yt-dlp: FAILED {type(e).__name__}: {msg[:200]}")
        lines += ["  yt-dlp: " + m[:200] for m in msgs[:6]]
    except ImportError:
        lines.append("  yt-dlp: not installed")
    return "\n".join(lines)
