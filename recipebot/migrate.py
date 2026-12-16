"""Bulk import of an existing list of recipe links (Stage 2B).

  python -m recipebot --migrate-init <links.txt>   build migration/manifest.json from a list
  python -m recipebot --migrate N [--dry-run]       import up to N pending entries, then stop
  python -m recipebot --migrate-report              counts, costs and every open entry
  python -m recipebot --migrate-accept IDS          add chosen likely duplicates (saved recipe)
  python -m recipebot --migrate-drop IDS            settle chosen entries without importing them

Every link of the list is one entry of migration/manifest.json, with a status:

  pending          not processed yet
  imported         in recipes.json (needs_review=true when a part is missing / TBD)
  duplicate        already in the library (same link) or earlier in the list: skipped
  likely-duplicate read, but looks like a recipe already in the library (same creator, similar
                   name and ingredients): NOT imported, the extracted recipe is kept in the entry
                   ("candidate") for you to decide
  not-recipe       the post has no recipe (nothing to import)
  failed           could not be read after max_attempts tries (error says why)
  removed          taken off the list on request (e.g. the post no longer exists)
  waiting-credits  pending, but the Apify free credit is too low; picked up again once
                   the monthly credit resets

Reuses the normal pipeline per link (Processor.process_one: links first, caption and the
creator's comments, the creator's website, video last), with three cost limits:
  - posts are fetched in batches, in ONE Apify run per batch (billed per post, as before),
  - the deeper comments run and the creator-profile run are off ([migrate] in config.toml);
    the 12 comments that come with the post are still read,
  - before every batch the Apify usage of this month is checked; when the batch could take
    it within apify_reserve_usd of the free limit, nothing more is started.

Idempotent and resumable: an entry is only taken when pending (or failed with tries left),
the library is checked again before every link, and recipes.json and the manifest are
committed together after every few links (commit_every). An interrupted run loses at most
those few links' work; they are still pending and are read again by the next run.
Imported recipes do not go to history.json (the Extraction history and Home stay yours).
"""
from __future__ import annotations

import copy
import json
import time
from collections import Counter
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from . import fetchers, store, urlnorm
from .config import ROOT
from .models import Recipe
from .processor import Item, Processor, log, sanitize

MANIFEST = ROOT / "migration" / "manifest.json"

OPEN = ("pending", "waiting-credits")
FINAL = ("imported", "duplicate", "likely-duplicate", "not-recipe", "removed")
# Outcomes that mean "try this entry again later, it was not its fault".
RETRY_LATER = ("quota", "model-unavailable", "busy")
STOP_RUN = ("quota", "model-unavailable")


class CreditsLow(Exception):
    """Apify's free credit for this month is (nearly) used up."""


def now() -> str:
    return datetime.now(ZoneInfo("UTC")).isoformat(timespec="seconds")


# ---------------------------------------------------------------------- manifest


def build(lines: list[str], library: list[dict], source: str = "") -> dict:
    """A new manifest from the lines of a list (one link per line). Entries already in the
    library or repeated in the list are marked duplicate right away; nothing is fetched."""
    have = {}
    for r in library:
        for u in (r.get("url"), r.get("source")):
            k = urlnorm.key(u or "")
            if k:
                have.setdefault(k, r)
    seen: dict[str, int] = {}
    entries = []
    for n, raw in enumerate(lines, 1):
        url = raw.strip()
        if not url:
            continue
        e = {"id": n, "url": url, "canonical": "", "platform": "", "status": "pending", "name": "",
             "method": "", "error": "", "attempts": 0, "updated": ""}
        try:
            e["canonical"] = urlnorm.canonical(url)
            e["platform"] = urlnorm.platform(e["canonical"])
        except urlnorm.Unsupported as ex:
            e.update(status="failed", error=f"Unsupported link: {ex}", error_kind="unsupported", attempts=1)
        except ValueError as ex:
            e.update(status="failed", error=f"Not a valid link: {ex}", error_kind="invalid-url", attempts=1)
        if e["canonical"]:
            k = urlnorm.key(e["canonical"])
            if k in have:
                r = have[k]
                e.update(status="duplicate", name=r.get("name", ""), duplicate_of=r.get("url", ""),
                         error="Already in the library" + (" (in Deleted recipes)" if r.get("deleted") else ""))
            elif k in seen:
                e.update(status="duplicate", duplicate_of=e["canonical"], error=f"Same link as line {seen[k]}")
            else:
                seen[k] = n
        entries.append(e)
    return {"version": 1, "source": source, "created": now(), "updated": now(), "paused": "", "entries": entries}


def load(path: Path = MANIFEST) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def dumps(m: dict) -> str:
    # One entry per line: readable on GitHub and small diffs per batch.
    head = {k: v for k, v in m.items() if k != "entries"}
    body = ",\n".join("  " + json.dumps(e, ensure_ascii=False) for e in m["entries"])
    text = json.dumps(head, ensure_ascii=False, indent=1)[:-2]
    return text + ',\n "entries": [\n' + body + "\n ]\n}\n"


def counts(m: dict) -> Counter:
    return Counter(e["status"] for e in m["entries"])


def todo(m: dict, max_attempts: int) -> list[dict]:
    """Entries to read, in list order: pending first, then failed ones with tries left."""
    first = [e for e in m["entries"] if e["status"] in OPEN]
    again = [e for e in m["entries"] if e["status"] == "failed" and e.get("attempts", 0) < max_attempts
             and e.get("error_kind") not in ("unsupported", "invalid-url", "paid")]
    return first + again


# ---------------------------------------------------------------------- credits


def apify_room(mcfg: dict, n: int) -> tuple[bool, str]:
    """Whether n more posts fit in this month's free Apify credit (with the reserve kept for
    everyday sharing). Unknown usage counts as no room: nothing is started blind."""
    usage = fetchers.apify_usage()
    if usage is None:
        return False, "Apify usage could not be read"
    used, cap = usage
    cost = n * float(mcfg["apify_usd_per_post"])
    reserve = float(mcfg["apify_reserve_usd"])
    if used + cost > cap - reserve:
        return False, (f"Apify credit: {used:.2f} of {cap:.2f} USD used this month; {n} more posts "
                       f"(~{cost:.2f}) would go past the {reserve:.2f} USD kept for everyday sharing")
    return True, f"Apify credit: {used:.2f} of {cap:.2f} USD used this month"


# ---------------------------------------------------------------------- running


def _cfg_for_import(cfg: dict) -> dict:
    c = copy.deepcopy(cfg)
    mcfg = c["migrate"]
    c["fetch"]["more_comments"] = bool(mcfg["more_comments"])
    c["fetch"]["profile_links"] = bool(mcfg["profile_links"])
    return c


def _mark(e: dict, out) -> None:
    """Record one outcome on its manifest entry."""
    e["updated"] = now()
    e["attempts"] = e.get("attempts", 0) + (0 if out.status in RETRY_LATER else 1)
    e["method"] = out.source or e.get("method", "")
    e["fetcher"] = out.fetcher or e.get("fetcher", "")
    e["video"] = bool(out.trace.get("video"))
    for k in ("error", "error_kind", "duplicate_of", "candidate", "needs_review"):
        e.pop(k, None)
    if out.status == "ok" and out.recipe is not None:
        r = out.recipe
        e["name"] = r.name
        if out.possible_duplicate:
            e.update(status="likely-duplicate", duplicate_of=out.duplicate_of, candidate=r.to_json(),
                     error="Same creator, similar name and ingredients to a recipe already in the library; not imported")
        else:
            e.update(status="imported", recipe_url=r.url)
            if r.needs_review:
                e["needs_review"] = True
                e["error"] = out.review_reason or "Some parts are missing (TBD)"
    elif out.status == "duplicate":
        e.update(status="duplicate", duplicate_of=out.duplicate_of, error=out.error or "Already in the library")
    elif out.status == "not-recipe":
        e.update(status="not-recipe", error=out.error, error_kind=out.error_kind or "not-recipe")
    elif out.status in RETRY_LATER:
        e.update(status="pending", error=out.error, error_kind=out.status)
    else:
        e.update(status="failed", error=out.error or out.status, error_kind=out.error_kind or out.status)


def spread(entries: list[dict], n: int) -> list[dict]:
    """n entries evenly spaced over the list (a representative sample: new and old posts)."""
    if n >= len(entries):
        return list(entries)
    step = len(entries) / n
    return [entries[int(i * step)] for i in range(n)]


def recheck_duplicates(m: dict, p: Processor, state: dict) -> list[Recipe]:
    """Entries held as likely-duplicate under an earlier, looser rule (e.g. the same dish by another
    creator): those that are not duplicates under the current rule become imported, from the
    recipe saved in the entry. Nothing is fetched and Gemini is not called. Returns the new recipes."""
    added = []
    for e in m["entries"]:
        if e["status"] != "likely-duplicate" or not e.get("candidate"):
            continue
        try:
            r = Recipe(**e["candidate"])
        except Exception as ex:  # noqa: BLE001 - a bad saved recipe stays held, with the reason
            log(status="import-recheck-invalid", id=e["id"], error=sanitize(ex))
            continue
        if r.url in state or p._similar(r):
            continue
        was = e.get("duplicate_of", "")
        for k in ("candidate", "duplicate_of", "error", "needs_review"):
            e.pop(k, None)
        e.update(status="imported", recipe_url=r.url, name=r.name, updated=now(),
                 note=f"Held as a likely duplicate of {was}, but a different creator: imported")
        if r.needs_review:
            e["needs_review"] = True
            e["error"] = "Some parts are missing (TBD)"
        p._index_record(r.to_json())
        state[r.url] = r.to_json()
        added.append(r)
        log(status="import-recheck", id=e["id"], url=e["canonical"], result="imported", was_duplicate_of=was)
    return added


def accept(m: dict, ids: list[int], library: list[dict]) -> list[Recipe]:
    """Import the likely-duplicate entries you chose (by their # in the list), from the recipe
    saved in each entry: nothing is fetched and Gemini is not called. Raises ValueError, changing
    nothing, if an id is not a likely-duplicate with a saved recipe or its link is already in
    the library."""
    by_id = {e["id"]: e for e in m["entries"]}
    have = {r.get("url") for r in library}
    picked = []
    for i in ids:
        e = by_id.get(i)
        if e is None:
            raise ValueError(f"#{i} is not in the list")
        if e["status"] != "likely-duplicate" or not e.get("candidate"):
            raise ValueError(f"#{i} is {e['status']}, not a likely-duplicate with a saved recipe")
        r = Recipe(**e["candidate"])
        if r.url in have:
            raise ValueError(f"#{i} ({r.url}) is already in the library")
        picked.append((e, r))
    for e, r in picked:
        was = e.get("duplicate_of", "")
        for k in ("candidate", "duplicate_of", "error", "needs_review"):
            e.pop(k, None)
        e.update(status="imported", recipe_url=r.url, name=r.name, updated=now(),
                 note=f"Held as a likely duplicate of {was}; imported on request as a separate recipe")
        if r.needs_review:
            e["needs_review"] = True
            e["error"] = "Some parts are missing (TBD)"
    m["updated"] = now()
    return [r for _, r in picked]


def drop(m: dict, ids: list[int], reason: str = "") -> list[dict]:
    """Settle the chosen entries without importing anything. A likely-duplicate becomes duplicate
    (its saved recipe is discarded); a failed or not-recipe entry becomes removed. Nothing in
    recipes.json changes. Raises ValueError, changing nothing, for any other entry."""
    by_id = {e["id"]: e for e in m["entries"]}
    picked = []
    for i in ids:
        e = by_id.get(i)
        if e is None:
            raise ValueError(f"#{i} is not in the list")
        if e["status"] not in ("likely-duplicate", "failed", "not-recipe"):
            raise ValueError(f"#{i} is {e['status']}: only likely-duplicate, failed or not-recipe entries can be dropped")
        picked.append(e)
    for e in picked:
        if e["status"] == "likely-duplicate":
            e.pop("candidate", None)
            e.pop("needs_review", None)
            e.update(status="duplicate",
                     error=reason or "Same recipe as one already in the library (same creator); dropped on request")
        else:
            e.update(status="removed", note=reason or "Removed from the list on request", was=e["status"])
        e["updated"] = now()
    m["updated"] = now()
    return picked


def run(cfg: dict, limit: int, dry_run: bool = False, path: Path = MANIFEST, sample: bool = False) -> dict:
    """Import up to `limit` entries (list order, or spread over the whole list with sample=True).
    Returns a summary dict (also logged)."""
    cfg = _cfg_for_import(cfg)
    mcfg = cfg["migrate"]
    m = load(path)
    start = time.monotonic()
    budget = int(mcfg["run_budget_s"])
    batch_size = max(1, int(mcfg["batch_size"]))
    every = max(1, int(mcfg["commit_every"]))
    max_attempts = int(mcfg["max_attempts"])

    p = Processor(cfg, dry_run=dry_run)
    p._deadline = start + budget + 120
    library = store.load()
    p.load_library(library)
    known = set(p._index)
    state = {r["url"]: r for r in library if r.get("url")}
    active = [r for r in library if not r.get("deleted")]
    cuisines, types_ = store.distinct(active, "cuisine"), store.distinct(active, "type")

    queue = spread(todo(m, max_attempts), limit) if sample else todo(m, max_attempts)[:limit]
    done: list[tuple[dict, object]] = []
    stopped = ""
    new_recipes = []
    pending_commit = 0
    paused_before = m.get("paused", "")
    use = m.setdefault("usage", {})
    for k in ("gemini_in", "gemini_out", "gemini_calls"):
        use.setdefault(k, 0)
    use.setdefault("gemini_usd", 0.0)
    seen = {"in": 0, "out": 0, "calls": 0}  # this run's tokens already added to the manifest
    gemini_budget = float(mcfg["gemini_budget_usd"])
    rechecked = recheck_duplicates(m, p, state)
    new_recipes.extend(rechecked)

    def fold() -> None:
        """Add the Gemini tokens used since the last fold to the manifest's running total."""
        g = p._gemini
        if g is None or not hasattr(g, "tokens"):
            return
        d = {k: g.tokens.get(k, 0) - seen[k] for k in seen}
        if not any(d.values()):
            return
        use["gemini_in"] += d["in"]
        use["gemini_out"] += d["out"]
        use["gemini_calls"] += d["calls"]
        use["gemini_usd"] = round(use["gemini_usd"] + g.cost_usd(d), 4)
        seen.update({k: g.tokens.get(k, 0) for k in seen})

    def commit(final: bool = False) -> None:
        nonlocal new_recipes, pending_commit
        fold()
        if final and not done and not rechecked and m.get("paused", "") == paused_before:
            return  # nothing happened (e.g. an hourly run with nothing left): no commit
        m["updated"] = now()
        if dry_run:
            log(status="dry-run-import", recipes=[r.name for r in new_recipes], counts=dict(counts(m)))
            new_recipes, pending_commit = [], 0
            return
        if not new_recipes and not pending_commit and not final:
            return
        n = len(new_recipes)
        msg = f"Import {n} recipe{'s' if n != 1 else ''} from the list ({sum(1 for e in m['entries'] if e['status'] in FINAL)} of {len(m['entries'])} done)"
        store.publish(new_recipes, [], int(cfg["run"]["max_push_attempts"]),
                      extra_files={path: dumps(m)}, message=msg)
        new_recipes, pending_commit = [], 0

    i = 0
    while i < len(queue) and not stopped:
        if time.monotonic() - start > budget:
            stopped = "time budget"
            break
        batch = queue[i:i + batch_size]
        fold()
        need = use["gemini_usd"] + len(batch) * float(mcfg["gemini_usd_per_link_max"])
        if need > gemini_budget:
            m["paused"] = (f"Gemini budget: about {use['gemini_usd']:.2f} of {gemini_budget:.2f} USD used by the import; "
                           f"{len(batch)} more links could go past it. Raise gemini_budget_usd in config.toml to continue.")
            log(status="import-gemini-budget", used_usd=use["gemini_usd"], budget_usd=gemini_budget)
            stopped = "gemini-budget"
            break
        i += len(batch)
        ig = [e for e in batch if e["platform"] == "instagram"]
        if ig:
            ok, why = apify_room(mcfg, len(ig))
            log(status="import-credit-check", ok=ok, detail=why)
            if not ok:
                for e in todo(m, max_attempts):
                    if e["status"] == "pending" and e["platform"] == "instagram":
                        e["status"] = "waiting-credits"
                m["paused"] = why
                stopped = "apify-credits"
                break
            try:
                got = fetchers.fetch_apify_batch([e["canonical"] for e in ig], cfg)
            except fetchers.Unavailable as ex:
                m["paused"] = f"Apify refused the run: {sanitize(ex)}"
                stopped = "apify-credits"
                break
            except fetchers.FetchError as ex:
                # The batch run failed: each post is fetched on its own below instead.
                log(status="import-batch-error", error=sanitize(ex))
                got = {}
            p.prefetched.update(got)
        m["paused"] = ""
        for e in batch:
            if e["status"] == "waiting-credits":
                e["status"] = "pending"
            t0 = time.monotonic()
            item = Item(url=e["canonical"] or e["url"], kind="add")
            try:
                out = p.process_one(item, known, cuisines, types_, state)
            except Exception as ex:  # noqa: BLE001 - one link never stops the batch
                from .processor import Outcome
                out = Outcome(item, "failed", error=sanitize(f"{type(ex).__name__}: {ex}"), error_kind="failed")
            out.ms = int((time.monotonic() - t0) * 1000)
            _mark(e, out)
            log(status="import-item", id=e["id"], url=e["canonical"], result=e["status"], method=e.get("method"),
                video=e.get("video") or None, ms=out.ms, error=e.get("error") or None)
            done.append((e, out))
            if e["status"] == "imported" and out.recipe is not None:
                new_recipes.append(out.recipe)
                p._index_record(out.recipe.to_json())
                state[out.recipe.url] = out.recipe.to_json()
                for value, pool in ((out.recipe.cuisine, cuisines), (out.recipe.type, types_)):
                    if value not in pool:
                        pool.append(value)
            pending_commit += 1
            if pending_commit >= every:
                commit()
            if out.status in STOP_RUN:
                stopped = out.status  # Gemini out of quota / model gone: the rest would fail too
                break
        p.prefetched.clear()
    commit(final=True)

    c = counts(m)
    summary = {
        "processed": len(done),
        "this_run": dict(Counter(e["status"] for e, _ in done)),
        "videos": sum(1 for e, _ in done if e.get("video")),
        "rechecked_imported": len(rechecked),
        "stopped": stopped or None,
        "paused": m.get("paused") or None,
        "totals": dict(c),
        "left": sum(c[s] for s in OPEN) + sum(1 for e in m["entries"] if e["status"] == "failed"
                                              and e.get("attempts", 0) < max_attempts),
        "seconds": int(time.monotonic() - start),
        "gemini_tokens_in": seen["in"],
        "gemini_tokens_out": seen["out"],
        "gemini_usd_this_run": round(p._gemini.cost_usd(seen), 4) if p._gemini is not None and hasattr(p._gemini, "cost_usd") else 0,
        "gemini_usd_import_total": use["gemini_usd"],
    }
    summary["done"] = summary["left"] == 0
    usage = fetchers.apify_usage() if done else None
    if usage:
        summary["apify_usd"] = f"{usage[0]:.2f} of {usage[1]:.2f} this month"
    if p._gemini is not None:
        summary["gemini_models"] = p._gemini.run_used or None
    log(status="import-summary", **summary)
    return summary


# ---------------------------------------------------------------------- report


def report(m: dict, library: list[dict]) -> str:
    """Plain-text reconciliation of the manifest against recipes.json."""
    c = counts(m)
    by_url = {r.get("url"): r for r in library}
    lines = [f"Entries: {len(m['entries'])}  ({m.get('source') or 'list'})"]
    for s in ("imported", "duplicate", "likely-duplicate", "not-recipe", "removed", "failed", "waiting-credits", "pending"):
        lines.append(f"  {s:<17}{c.get(s, 0)}")
    review = [e for e in m["entries"] if e.get("needs_review")]
    lines.append(f"  imported but incomplete (needs review): {len(review)}")
    if m.get("paused"):
        lines.append(f"Paused: {m['paused']}")
    u = m.get("usage") or {}
    if u.get("gemini_calls"):
        lines.append(f"Gemini (counted since token counting began): {u['gemini_calls']} calls, {u['gemini_in']:,} tokens in, "
                     f"{u['gemini_out']:,} out, about {u['gemini_usd']:.2f} USD")
    # Reconciliation: every imported entry must be in the library with ingredients and steps.
    missing = [e for e in m["entries"] if e["status"] == "imported" and e.get("recipe_url") not in by_url]
    empty = [e for e in m["entries"] if e["status"] == "imported" and e.get("recipe_url") in by_url
             and not (by_url[e["recipe_url"]].get("ingredients") and by_url[e["recipe_url"]].get("steps"))]
    urls = Counter(r.get("url") for r in library)
    lines.append(f"Check: imported but not in recipes.json: {len(missing)}; without ingredients or steps: "
                 f"{len(empty)}; repeated links in recipes.json: {sum(1 for v in urls.values() if v > 1)}")
    methods = Counter((e.get("method") or "?").split(" (")[0] for e in m["entries"] if e["status"] == "imported")
    if methods:
        lines.append("Read from: " + ", ".join(f"{k} {v}" for k, v in methods.most_common()))
    errs = Counter(e.get("error_kind") or "?" for e in m["entries"] if e["status"] == "failed")
    if errs:
        lines.append("Failures: " + ", ".join(f"{k} {v}" for k, v in errs.most_common()))
    for s in ("failed", "likely-duplicate", "not-recipe", "removed"):
        rows = [e for e in m["entries"] if e["status"] == s]
        if rows:
            lines.append(f"\n{s} ({len(rows)}):")
            lines += [f"  #{e['id']} {e['url']}  {e.get('error', '')[:150]}" for e in rows]
    return "\n".join(lines)
