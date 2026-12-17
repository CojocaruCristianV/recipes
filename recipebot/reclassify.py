"""Check again the cuisine of recipes saved with a broad one (Asian, Asian Fusion, Fusion, Various).

python -m recipebot --reclassify N   (run by the reclassify workflow)

Picks N such recipes, spread over the broad values in a fixed order, asks Gemini once per recipe
(text only: name, ingredients, steps) and lists what would change, with the Gemini cost.

Without --apply nothing is written. With --apply the new cuisines are saved to recipes.json (in
commits of SAVE_EVERY recipes, so a stopped run keeps what it did). Only a change to a specific
cuisine is saved, never one broad value for another (Asian Fusion -> Fusion), and a recipe whose
cuisine was changed meanwhile (an edit on the site) is left alone. Nothing else in a recipe changes.
"""
from __future__ import annotations

import hashlib
import os
import time

from . import clean, store
from .gemini import Gemini, GeminiError, QuotaExceeded
from .store import Update
from .processor import log, sanitize

BROAD = ("Asian", "Asian Fusion", "Fusion", "Various")
MAX_PER_RUN = 500
RUN_LIMIT_S = 50 * 60  # busy waits never run past this; the workflow stops at 60 minutes
SAVE_EVERY = 50


def better(old: str, new: str) -> bool:
    """A change worth saving: to a specific cuisine, not from one broad value to another."""
    return bool(new) and new != old and new not in BROAD


def _update(url: str, old: str, new: str) -> Update:
    def apply(rec: dict) -> dict:
        if rec.get("cuisine") != old:
            raise ValueError(f"its cuisine is now {rec.get('cuisine')!r}, not {old!r}; left alone")
        return {**rec, "cuisine": new}
    return Update(url, apply)


def pick(recipes: list[dict], n: int) -> list[dict]:
    """n active recipes with a broad cuisine, taken in turn from each broad value. The order within
    a value is fixed (by a hash of the link), so a later run checks the same ones first."""
    active = [r for r in recipes if not r.get("deleted") and r.get("url")]
    groups = [sorted((r for r in active if r.get("cuisine") == b),
                     key=lambda r: hashlib.sha256(r["url"].encode()).hexdigest()) for b in BROAD]
    out: list[dict] = []
    while len(out) < n and any(groups):
        for g in groups:
            if g and len(out) < n:
                out.append(g.pop(0))
    return out


def report(rows: list[dict], counts: dict[str, int], tokens: dict, usd: float, model: str, stopped: str,
           apply: bool = False, saved: int = 0) -> str:
    changed = [r for r in rows if better(r["old"], r.get("new") or "")]
    head = (f"## Cuisine check: {saved} recipes saved with a more specific cuisine" if apply
            else "## Cuisine check (report only: nothing was changed)")
    lines = [
        head,
        "",
        f"Checked {len(rows)} of {sum(counts.values())} recipes with a broad cuisine ("
        + ", ".join(f"{k} {v}" for k, v in counts.items()) + ").",
        "",
        "| Recipe | Now | Proposed |",
        "|---|---|---|",
    ]
    for r in rows:
        new = r.get("new") or f"(no answer: {r.get('error', '')})"
        if better(r["old"], r.get("new") or ""):
            new = f"**{new}**"
        elif r.get("new") and r["new"] != r["old"]:
            new += " (not saved: still a broad value)"
        name = r["name"].replace("|", "/")
        lines.append(f"| [{name}]({r['url']}) | {r['old']} | {new} |")
    lines += [
        "",
        f"{len(changed)} {'changed' if apply else 'would change'}, {len(rows) - len(changed)} stay.",
        f"Gemini: {tokens.get('calls', 0)} calls, {tokens.get('in', 0)} input and {tokens.get('out', 0)} output "
        f"tokens, about {usd:.4f} USD (model {model}).",
    ]
    if apply and saved != len(changed):
        lines.append(f"Saved {saved} of {len(changed)}: the others were changed meanwhile and left alone (see the log).")
    if stopped:
        lines.append(f"Stopped early: {stopped}.")
    return "\n".join(lines) + "\n"


def _save(pending: list[tuple[str, str, str]]) -> int:
    """Commit and push the pending changes; returns how many were saved."""
    if not pending:
        return 0
    res = store.publish([], [_update(u, o, n) for u, o, n in pending],
                        message=f"Cuisine check: {len(pending)} recipes get a more specific cuisine")
    for (url, _o, _n), err in zip(pending, res.errors):
        if err is not None:
            log(status="cuisine-skip", url=url, reason=sanitize(err))
    return sum(1 for a in res.applied if a is not None) if res.pushed else 0


def run(cfg: dict, n: int, apply: bool = False) -> dict:
    n = max(1, min(int(n), MAX_PER_RUN))
    recipes = store.load()
    active = [r for r in recipes if not r.get("deleted")]
    cuisines = store.distinct(active, "cuisine")
    counts = {b: sum(1 for r in active if r.get("cuisine") == b) for b in BROAD}
    g = Gemini(cfg, deadline=time.monotonic() + RUN_LIMIT_S)
    rows: list[dict] = []
    pending: list[tuple[str, str, str]] = []
    saved = 0
    stopped = ""
    try:
        for r in pick(recipes, n):
            g.start_item()
            row = {"name": r.get("name", ""), "url": r["url"], "old": r.get("cuisine", "")}
            try:
                ex = g.reclassify(r, cuisines)
                row["new"] = clean.normalize_category(ex.cuisine, cuisines, row["old"])
            except QuotaExceeded as e:
                stopped = f"Gemini quota ({sanitize(e)[:120]})"
                break
            except GeminiError as e:
                row["error"] = sanitize(e)[:120]
                if type(e) is not GeminiError:  # busy for too long or no model left
                    rows.append(row)
                    stopped = sanitize(e)[:160]
                    break
            rows.append(row)
            log(status="cuisine-check", url=row["url"], old=row["old"], new=row.get("new"), error=row.get("error"))
            if apply and better(row["old"], row.get("new") or ""):
                if row["new"] not in cuisines:
                    cuisines.append(row["new"])  # later recipes reuse it (Thai, not "Thai Cuisine")
                pending.append((row["url"], row["old"], row["new"]))
                if len(pending) >= SAVE_EVERY:
                    saved += _save(pending)
                    pending = []
    finally:
        if apply:
            saved += _save(pending)
    usd = g.cost_usd()
    text = report(rows, counts, g.tokens, usd, g.model, stopped, apply, saved)
    print(text)
    summary_file = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_file:
        with open(summary_file, "a", encoding="utf-8") as fh:
            fh.write(text)
    changed = sum(1 for r in rows if better(r["old"], r.get("new") or ""))
    out = {"checked": len(rows), "would_change": changed, "saved": saved, "calls": g.tokens.get("calls", 0),
           "tokens_in": g.tokens.get("in", 0), "tokens_out": g.tokens.get("out", 0),
           "gemini_usd": round(usd, 4), "model": g.model, "stopped": stopped or None}
    log(status="cuisine-check-done", **out)
    return out
