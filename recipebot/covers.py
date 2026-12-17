"""Photo covers for Instagram recipes, centred on the food.

python -m recipebot --covers N [--apply] [--only CODES]   (run by the covers workflow)

For up to N active Instagram recipes without a photo:
1. download the post's cover photo from Instagram's public preview address
   (https://www.instagram.com/p/<code>/media/?size=...), free, no Apify, no login;
   One request per recipe: the large photo; Gemini gets a copy shrunk to CHECK_W here;
2. ask Gemini once, with the small copy, whether the dish is clearly visible and where
   (one small image call, well under 0.001 USD);
3. crop the large version to COVER_W x COVER_H around the food (or the middle when no food
   is visible) and save it as covers/<code>.jpg; the record gets image = "covers/<code>.jpg",
   and cover = "colour" when the photo does not show the food (the site then keeps the
   generated colour cover, and the photo can still be chosen on the recipe page).

A failed download is reported and left for a later run: nothing is written for that recipe.
Without --apply nothing is committed: the photos and a contact sheet go to .covers-preview/
(a local folder, ignored by git). With --apply they are committed in
groups of SAVE_EVERY together with recipes.json, and a recipe that got a photo meanwhile is
left alone. Recipes from web pages keep the photo of the page.
"""
from __future__ import annotations

import io
import os
import time
from pathlib import Path

import requests

from . import store, urlnorm
from .config import ROOT
from .gemini import Gemini, GeminiError, QuotaExceeded
from .processor import log, sanitize
from .store import Update

COVERS = ROOT / "covers"
PREVIEW = ROOT / ".covers-preview"
MEDIA_URL = "https://www.instagram.com/p/{code}/media/?size={size}"
COVER_W, COVER_H = 720, 540  # 4:3; the site crops the middle for square and wide tiles
CHECK_W = 320  # width of the copy Gemini looks at (as Instagram's "m" size)
JPEG_QUALITY = 80
MARGIN = 0.12  # room kept around the food, as a share of the food box
MIN_SHARE = 0.55  # the crop is at least this share of the photo's width: no extreme zoom
MAX_BYTES = 8 * 1024 * 1024
PACE_S = 2.0  # between recipes, to stay well under Instagram's limits
MAX_PER_RUN = 1200
RUN_LIMIT_S = 50 * 60
SAVE_EVERY = 25
REFUSED_STOP = 3  # stop after this many refusals in a row: Instagram is blocking this server
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0) AppleWebKit/605.1.15 (KHTML, like Gecko) "
      "Version/18.0 Safari/605.1.15")
_IMAGE_HOSTS = (".cdninstagram.com", ".fbcdn.net")


class CoverError(Exception):
    pass


class Refused(CoverError):
    """Instagram answered with a login page or an error instead of the photo."""


def path_for(code: str) -> str:
    return f"covers/{code}.jpg"


def download(code: str, size: str, session: requests.Session | None = None) -> bytes:
    """The post's cover photo: size "m" (320 px wide) or "l" (full size)."""
    s = session or requests
    try:
        r = s.get(MEDIA_URL.format(code=code, size=size), headers={"User-Agent": UA}, timeout=25,
                  allow_redirects=True, stream=True)
    except requests.RequestException as e:
        raise CoverError(f"network error: {type(e).__name__}") from None
    try:
        host = urlnorm.host_of(r.url)
        if r.status_code != 200 or not host.endswith(_IMAGE_HOSTS):
            where = "login page" if "/accounts/login" in r.url else host or "?"
            raise Refused(f"Instagram answered HTTP {r.status_code} ({where}) instead of the photo")
        if not r.headers.get("Content-Type", "").startswith("image/"):
            raise CoverError(f"not an image ({r.headers.get('Content-Type', '?')})")
        data = b""
        for chunk in r.iter_content(64 * 1024):
            data += chunk
            if len(data) > MAX_BYTES:
                raise CoverError("photo larger than 8 MB")
        return data
    finally:
        r.close()


def crop_box(w: int, h: int, box: list[int] | None) -> tuple[int, int, int, int]:
    """(left, top, right, bottom) of a COVER_W:COVER_H crop of a w x h photo: around the food
    box ([ymin, xmin, ymax, xmax] on 0-1000) when given, else the middle."""
    aspect = COVER_W / COVER_H
    cx, cy = w / 2, h / 2
    cw = float(w)  # no food box: the middle, at full width
    if box and len(box) == 4:
        y0, x0, y1, x1 = (max(0, min(1000, int(v))) for v in box)
        if y1 > y0 and x1 > x0:
            bw, bh = (x1 - x0) / 1000 * w, (y1 - y0) / 1000 * h
            bw, bh = bw * (1 + 2 * MARGIN), bh * (1 + 2 * MARGIN)
            cx, cy = (x0 + x1) / 2000 * w, (y0 + y1) / 2000 * h
            cw = max(bw, bh * aspect, w * MIN_SHARE)
    cw = min(cw, w, h * aspect)
    ch = cw / aspect
    left = min(max(cx - cw / 2, 0), w - cw)
    top = min(max(cy - ch / 2, 0), h - ch)
    return round(left), round(top), round(left + cw), round(top + ch)


def shrink(data: bytes, width: int | None = None) -> bytes:
    """A small JPEG copy for Gemini (the size Instagram's "m" photo has), so each recipe needs
    one request to Instagram, not two. A photo that can't be read raises CoverError."""
    from PIL import Image

    width = width or CHECK_W
    try:
        with Image.open(io.BytesIO(data)) as im:
            im = im.convert("RGB")
            if im.width > width:
                im = im.resize((width, max(1, round(im.height * width / im.width))), Image.LANCZOS)
            buf = io.BytesIO()
            im.save(buf, "JPEG", quality=85)
            return buf.getvalue()
    except Exception as e:  # noqa: BLE001 - reported for that recipe, never stops the run
        raise CoverError(f"could not read the photo: {type(e).__name__}") from e


def make_cover(data: bytes, box: list[int] | None) -> bytes:
    from PIL import Image

    with Image.open(io.BytesIO(data)) as im:
        im = im.convert("RGB")
        out = im.crop(crop_box(im.width, im.height, box))
        if out.width > COVER_W:
            out = out.resize((COVER_W, COVER_H), Image.LANCZOS)
        buf = io.BytesIO()
        out.save(buf, "JPEG", quality=JPEG_QUALITY, optimize=True, progressive=True)
        return buf.getvalue()


def _covers_cfg(cfg: dict) -> dict:
    """cfg with [covers] model first and the [gemini] model and backups after it."""
    import copy

    out = copy.deepcopy(cfg)
    first = str((cfg.get("covers") or {}).get("model") or "").strip()
    if first:
        g = out["gemini"]
        rest = [g["model"], *(g.get("fallback_models") or [])]
        g["model"] = first
        g["fallback_models"] = [m for m in rest if m != first]
    return out


def pick(recipes: list[dict], n: int, only: list[str] | None = None, since: str = "") -> list[dict]:
    """Active Instagram recipes without a photo, newest first (or the given post codes; or only
    those added on or after `since`, YYYY-MM-DD)."""
    out = []
    for r in sorted(recipes, key=lambda x: str(x.get("added") or ""), reverse=True):
        if since and str(r.get("added") or "") < since:
            continue
        url = r.get("url") or ""
        if r.get("deleted") or r.get("image") or not url.startswith("https://www.instagram.com/p/"):
            continue
        if only is not None and urlnorm.recipe_id(url) not in only:
            continue
        out.append(r)
    return out[:n]


def _update(url: str, image: str, colour: bool) -> Update:
    def apply(rec: dict) -> dict:
        if rec.get("image"):
            raise ValueError("it got a photo meanwhile; left alone")
        return {**rec, "image": image, "cover": "colour" if colour else rec.get("cover", "")}
    return Update(url, apply)


def _save(pending: list[dict]) -> int:
    if not pending:
        return 0
    res = store.publish([], [_update(p["url"], p["image"], p["colour"]) for p in pending],
                        extra_files={ROOT / p["image"]: p["bytes"] for p in pending},
                        message=f"Covers: photos for {len(pending)} recipes")
    for p, err in zip(pending, res.errors):
        if err is not None:
            log(status="cover-skip", url=p["url"], reason=sanitize(err))
    return sum(1 for a in res.applied if a is not None) if res.pushed else 0


def contact_sheet(rows: list[dict]) -> bytes | None:
    """Preview: each photo with the food box and the crop drawn on it, next to the saved cover."""
    from PIL import Image, ImageDraw

    done = [r for r in rows if r.get("large") and r.get("cover_bytes")]
    if not done:
        return None
    th = 300
    sheet = Image.new("RGB", (900, (th + 40) * len(done)), "white")
    d = ImageDraw.Draw(sheet)
    for i, r in enumerate(done):
        y = i * (th + 40)
        with Image.open(io.BytesIO(r["large"])) as im:
            im = im.convert("RGB")
            w, h = im.size
            dr = ImageDraw.Draw(im)
            lw = max(2, w // 150)
            if r.get("box"):
                y0, x0, y1, x1 = r["box"]
                dr.rectangle([x0 / 1000 * w, y0 / 1000 * h, x1 / 1000 * w, y1 / 1000 * h], outline="yellow", width=lw)
            dr.rectangle(r["crop"], outline="red", width=lw)
            im.thumbnail((th * 2, th))
            sheet.paste(im, (0, y))
        with Image.open(io.BytesIO(r["cover_bytes"])) as c:
            c = c.convert("RGB")
            c.thumbnail((th * 4 // 3, th))
            sheet.paste(c, (500, y))
        label = f"{r['name'][:60]}  |  {'PHOTO' if r['ok'] else 'COLOUR'}: {r.get('reason', '')[:60]}"
        d.text((4, y + th + 6), label, fill="black")
    buf = io.BytesIO()
    sheet.save(buf, "JPEG", quality=82)
    return buf.getvalue()


def _print_preview() -> None:
    """The preview folder as a base64 tar.gz in the log (test runs only: the log is the one place
    a preview can be read back from without storing it in the repository)."""
    import base64
    import tarfile

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for f in sorted(PREVIEW.glob("*.jpg")):
            tar.add(f, arcname=f.name)
    data = base64.b64encode(buf.getvalue()).decode()
    print("COVERS-PREVIEW-BEGIN")
    for i in range(0, len(data), 1000):
        print(data[i:i + 1000])
    print("COVERS-PREVIEW-END")


def report(rows: list[dict], total: int, tokens: dict, usd: float, model: str, stopped: str,
           apply: bool, saved: int) -> str:
    ok = sum(1 for r in rows if r.get("ok"))
    colour = sum(1 for r in rows if r.get("cover_bytes") and not r.get("ok"))
    failed = [r for r in rows if not r.get("cover_bytes")]
    head = (f"## Covers: {saved} recipes saved with a photo" if apply
            else "## Covers (preview only: nothing was saved)")
    lines = [head, "",
             f"Checked {len(rows)} of {total} Instagram recipes without a photo.", "",
             "| Recipe | Result | What the photo shows | Size |", "|---|---|---|---|"]
    for r in rows:
        name = r["name"].replace("|", "/")
        if r.get("cover_bytes"):
            res = "photo, centred on the food" if r["ok"] else "colour cover (photo kept)"
            size = f"{len(r['cover_bytes']) // 1024} KB"
        else:
            res, size = f"**failed**: {r.get('error', '')}", ""
        lines.append(f"| [{name}]({r['url']}) | {res} | {r.get('reason', '').replace('|', '/')} | {size} |")
    lines += ["", f"{ok} with a photo, {colour} keep the colour cover, {len(failed)} failed (tried again next run).",
              f"Gemini: {tokens.get('calls', 0)} calls, {tokens.get('in', 0)} input and {tokens.get('out', 0)} "
              f"output tokens, about {usd:.4f} USD (model {model})."]
    if stopped:
        lines.append(f"Stopped early: {stopped}.")
    return "\n".join(lines) + "\n"


def run(cfg: dict, n: int, apply: bool = False, only: list[str] | None = None, recent_days: int = 0) -> dict:
    n = max(1, min(int(n), MAX_PER_RUN))
    recipes = store.load()
    todo_all = pick(recipes, MAX_PER_RUN * 10)
    since = ""
    if recent_days > 0:
        from datetime import date, timedelta

        since = (date.today() - timedelta(days=recent_days)).isoformat()
    todo = pick(recipes, n, only, since)
    if not todo and since:
        return {"checked": 0, "saved": 0, "usd": 0.0, "stopped": ""}  # nothing new: no Gemini setup
    g = Gemini(_covers_cfg(cfg), deadline=time.monotonic() + RUN_LIMIT_S)
    session = requests.Session()
    rows: list[dict] = []
    pending: list[dict] = []
    saved = 0
    stopped = ""
    refused = 0
    start = time.monotonic()
    if not apply:
        PREVIEW.mkdir(exist_ok=True)
    try:
        for i, r in enumerate(todo):
            if time.monotonic() - start > RUN_LIMIT_S:
                stopped = "time limit"
                break
            if i:
                time.sleep(PACE_S)
            code = urlnorm.recipe_id(r["url"])
            row = {"name": r.get("name", ""), "url": r["url"], "ok": False}
            rows.append(row)
            try:
                large = download(code, "l", session)
                refused = 0
                small = shrink(large)
                g.start_item()
                check = g.locate_food(small, row["name"])
            except Refused as e:
                row["error"] = sanitize(e)[:120]
                refused += 1
                log(status="cover-failed", url=r["url"], error=row["error"])
                if refused >= REFUSED_STOP:
                    stopped = f"Instagram refused {refused} times in a row ({row['error']})"
                    break
                continue
            except QuotaExceeded as e:
                row["error"] = "Gemini quota"
                stopped = f"Gemini quota ({sanitize(e)[:120]})"
                break
            except (CoverError, GeminiError) as e:
                row["error"] = sanitize(e)[:120]
                log(status="cover-failed", url=r["url"], error=row["error"])
                if isinstance(e, GeminiError) and type(e) is not GeminiError:  # busy too long / no model
                    stopped = row["error"]
                    break
                continue
            row["ok"] = bool(check.food_visible)
            row["reason"] = sanitize(check.reason)[:80]
            row["box"] = list(check.box) if check.food_visible else None
            try:
                from PIL import Image

                with Image.open(io.BytesIO(large)) as im:
                    row["crop"] = crop_box(im.width, im.height, row["box"])
                row["cover_bytes"] = make_cover(large, row["box"])
            except Exception as e:  # noqa: BLE001 - a broken image is reported, never stops the run
                row["error"] = f"could not read the photo: {type(e).__name__}"
                row["ok"] = False
                log(status="cover-failed", url=r["url"], error=row["error"])
                continue
            log(status="cover", url=r["url"], food=row["ok"], reason=row["reason"], kb=len(row["cover_bytes"]) // 1024)
            if apply:
                pending.append({"url": r["url"], "image": path_for(code), "colour": not row["ok"],
                                "bytes": row["cover_bytes"]})
                if len(pending) >= SAVE_EVERY:
                    saved += _save(pending)
                    pending = []
            else:
                row["large"] = large
                (PREVIEW / f"{code}.jpg").write_bytes(row["cover_bytes"])
    finally:
        if apply:
            saved += _save(pending)
    if not apply:
        sheet = contact_sheet(rows)
        if sheet:
            (PREVIEW / "contact-sheet.jpg").write_bytes(sheet)
        if os.environ.get("COVERS_PREVIEW_LOG") == "1":
            _print_preview()
    usd = g.cost_usd()
    text = report(rows, len(todo_all), g.tokens, usd, g.model, stopped, apply, saved)
    print(text)
    summary_file = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_file:
        with open(summary_file, "a", encoding="utf-8") as fh:
            fh.write(text)
    return {"checked": len(rows), "saved": saved, "usd": round(usd, 4), "stopped": stopped}
