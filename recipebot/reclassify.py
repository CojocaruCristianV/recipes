"""Check again the cuisine of recipes saved with a broad one (Asian, Asian Fusion, Fusion, Various).

python -m recipebot --reclassify N   (run by the reclassify workflow)

Picks N such recipes, spread over the broad values in a fixed order, asks Gemini once per recipe
(text only: name, ingredients, steps) and lists what would change, with the Gemini cost. Nothing is
written: recipes.json, the history and the issues stay as they are.
"""
from __future__ import annotations

import hashlib
import os
import time

from . import clean, store
from .gemini import Gemini, GeminiError, QuotaExceeded
from .processor import log, sanitize

BROAD = ("Asian", "Asian Fusion", "Fusion", "Various")
MAX_PER_RUN = 500
RUN_LIMIT_S = 50 * 60  # busy waits never run past this; the workflow stops at 60 minutes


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


def report(rows: list[dict], counts: dict[str, int], tokens: dict, usd: float, model: str, stopped: str) -> str:
    changed = [r for r in rows if r.get("new") and r["new"] != r["old"]]
    lines = [
        "## Cuisine check (trial: nothing was changed)",
        "",
        f"Checked {len(rows)} of {sum(counts.values())} recipes with a broad cuisine ("
        + ", ".join(f"{k} {v}" for k, v in counts.items()) + ").",
        "",
        "| Recipe | Now | Proposed |",
        "|---|---|---|",
    ]
    for r in rows:
        new = r.get("new") or f"(no answer: {r.get('error', '')})"
        mark = f"**{new}**" if r.get("new") and r["new"] != r["old"] else new
        name = r["name"].replace("|", "/")
        lines.append(f"| [{name}]({r['url']}) | {r['old']} | {mark} |")
    lines += [
        "",
        f"{len(changed)} would change, {len(rows) - len(changed)} would stay.",
        f"Gemini: {tokens.get('calls', 0)} calls, {tokens.get('in', 0)} input and {tokens.get('out', 0)} output "
        f"tokens, about {usd:.4f} USD (model {model}).",
    ]
    if stopped:
        lines.append(f"Stopped early: {stopped}.")
    return "\n".join(lines) + "\n"


def run(cfg: dict, n: int) -> dict:
    n = max(1, min(int(n), MAX_PER_RUN))
    recipes = store.load()
    active = [r for r in recipes if not r.get("deleted")]
    cuisines = store.distinct(active, "cuisine")
    counts = {b: sum(1 for r in active if r.get("cuisine") == b) for b in BROAD}
    g = Gemini(cfg, deadline=time.monotonic() + RUN_LIMIT_S)
    rows: list[dict] = []
    stopped = ""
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
    usd = g.cost_usd()
    text = report(rows, counts, g.tokens, usd, g.model, stopped)
    print(text)
    summary_file = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_file:
        with open(summary_file, "a", encoding="utf-8") as fh:
            fh.write(text)
    changed = sum(1 for r in rows if r.get("new") and r["new"] != r["old"])
    out = {"checked": len(rows), "would_change": changed, "calls": g.tokens.get("calls", 0),
           "tokens_in": g.tokens.get("in", 0), "tokens_out": g.tokens.get("out", 0),
           "gemini_usd": round(usd, 4), "model": g.model, "stopped": stopped or None}
    log(status="cuisine-check-done", **out)
    return out
