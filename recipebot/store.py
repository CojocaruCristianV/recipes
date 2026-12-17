"""recipes.json load / merge / atomic write, plus git commit + push with conflict retry."""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from . import history
from .config import ROOT
from .models import FIELD_DEFAULTS, RECIPE_FIELDS, Recipe

RECIPES = ROOT / "recipes.json"


class PublishError(Exception):
    pass


class Missing(LookupError):
    """The recipe an update is about is no longer in recipes.json."""


@dataclass
class Update:
    """An in-place change to one recipe (website edit or re-read).

    apply(current record) returns the new record. It runs again on the freshly pulled
    file before every push attempt, so it must re-check anything it depends on (an edit
    re-checks that the recipe still matches what the site showed) and may raise to refuse.
    """
    url: str
    apply: Callable[[dict], dict]


@dataclass
class Published:
    pushed: bool = False
    commit: str = ""
    # One entry per update, in order: (before, after) when applied, else None.
    applied: list = field(default_factory=list)
    # One entry per update, in order: the exception that refused it, else None.
    errors: list = field(default_factory=list)


def load(path: Path | None = None) -> list[dict]:
    """Read recipes.json. Fields added in later versions are filled with their defaults."""
    path = path or RECIPES
    if not path.exists():
        return []
    text = path.read_text(encoding="utf-8").strip()
    data = json.loads(text) if text else []
    if not isinstance(data, list):
        raise ValueError("recipes.json must contain a JSON array")
    return [upgrade(r) if isinstance(r, dict) else r for r in data]


def upgrade(record: dict) -> dict:
    """Add missing newer fields and put the keys in the standard order (extra keys kept last)."""
    rec = {**FIELD_DEFAULTS, **record}
    ordered = {k: rec[k] for k in RECIPE_FIELDS if k in rec}
    ordered.update({k: v for k, v in rec.items() if k not in ordered})
    return ordered


def invalid_entries(records: list) -> list[str]:
    """Human-readable problems in recipes.json, one per bad entry (empty list if all are valid)."""
    out = []
    for i, r in enumerate(records):
        if not isinstance(r, dict):
            out.append(f"entry {i + 1}: not an object")
            continue
        try:
            Recipe.model_validate(upgrade(r))
        except Exception as e:  # noqa: BLE001 - reported, never raised
            first = str(e).splitlines()
            out.append(f"entry {i + 1} ({r.get('url') or r.get('name') or '?'}): "
                       f"{' '.join(first[1:3]) if len(first) > 2 else first[0]}"[:240])
    return out


def distinct(recipes: list[dict], key: str) -> list[str]:
    seen: dict[str, str] = {}
    for r in recipes:
        v = str(r.get(key) or "").strip()
        if v and v.lower() not in seen:
            seen[v.lower()] = v
    return sorted(seen.values(), key=str.lower)


def urls(recipes: list[dict]) -> set[str]:
    return {r.get("url", "") for r in recipes if r.get("url")}


def _check(records: list[dict]) -> None:
    """Guard the format of records this run writes: never extra fields or a missing url.

    Only new and updated records are checked. A broken entry that is already in the file
    (for example from a hand edit) is left alone, so it can never block publishing.
    """
    for r in records:
        if set(r) != set(RECIPE_FIELDS) or not r.get("url"):
            raise ValueError(f"Invalid recipe entry for {r.get('url')!r}")


def merge(existing: list[dict], new: list[Recipe]) -> list[dict]:
    """Newest first. A new recipe replaces an existing entry with the same url."""
    fresh = [r.to_json() for r in reversed(new)]
    _check(fresh)
    new_urls = {r["url"] for r in fresh}
    rest = [r for r in existing if not isinstance(r, dict) or r.get("url") not in new_urls]
    return fresh + rest


# Returned by an Update's apply() to take the recipe out of recipes.json: only for a permanent
# delete, which the bot accepts for a recipe that is already in Deleted recipes.
REMOVE: dict = {"__remove__": True}


def apply_updates(records: list[dict], updates: list[Update]) -> tuple[list[dict], list, list]:
    """Apply updates in order, each replacing its recipe at the same position.

    Later updates see the result of earlier ones. Returns (records, applied, errors). A removal
    is reported as (before, {}).
    """
    out = [dict(r) if isinstance(r, dict) else r for r in records]
    index = {r.get("url"): i for i, r in enumerate(out) if isinstance(r, dict)}
    applied: list = []
    errors: list = []
    for u in updates:
        i = index.get(u.url)
        if i is None:
            applied.append(None)
            errors.append(Missing("This recipe is no longer in the library."))
            continue
        before = out[i]
        if before is None:  # removed by an earlier update in this batch
            applied.append(None)
            errors.append(Missing("This recipe is no longer in the library."))
            continue
        try:
            result = u.apply(dict(before))
            if result is REMOVE:
                out[i] = None
                applied.append((before, {}))
                errors.append(None)
                continue
            after = Recipe.model_validate(result).to_json()
        except Exception as e:  # noqa: BLE001 - reported per update, never blocks the others
            applied.append(None)
            errors.append(e)
            continue
        if after["url"] != before.get("url"):
            applied.append(None)
            errors.append(ValueError("An update may not change the recipe link"))
            continue
        _check([after])
        out[i] = after
        applied.append((before, after))
        errors.append(None)
    return [r for r in out if r is not None], applied, errors


def commit_message(current: list[dict], merged: list[dict], new: list[Recipe], applied: list) -> str:
    added = len(urls(merged) - urls(current)) or len(new)
    changed = [a for b, a in (x for x in applied if x) if a != b]
    n = len(changed)
    if added and n:
        return f"Add {added}, update {n} recipe{'s' if added + n != 1 else ''}"
    if added:
        return f"Add {added} recipe{'s' if added != 1 else ''}"
    if n == 1:
        b, a = next((b, a) for b, a in (x for x in applied if x) if a != b)
        if not a:
            return f"Delete for good: {b['name']}"
        verb = ("Delete" if a.get("deleted") and not b.get("deleted")
                else "Restore" if b.get("deleted") and not a.get("deleted") else "Update")
        return f"{verb}: {a['name']}"
    return f"Update {n} recipes"


def write_atomic(data: list[dict], path: Path | None = None, payload: str | None = None) -> None:
    path = path or RECIPES
    payload = payload if payload is not None else json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    fd, tmp = tempfile.mkstemp(prefix=".recipes.json.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def write_bytes_atomic(path: Path, data: bytes) -> None:
    fd, tmp = tempfile.mkstemp(prefix="." + path.name + ".", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _git(*args: str, check: bool = True) -> subprocess.CompletedProcess:
    r = subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True)
    if check and r.returncode != 0:
        raise PublishError(f"git {args[0]} failed: {(r.stderr or r.stdout).strip()[:200]}")
    return r


def publish(new: list[Recipe], updates: list[Update] | None = None, max_attempts: int = 5,
            history_entries: list[dict] | None = None, history_max: int = 500,
            extra_files: dict[Path, str | bytes] | None = None, message: str = "") -> Published:
    """Merge new recipes and apply updates to recipes.json, add the extraction history
    entries to history.json, then commit and push (one commit for both files).
    extra_files: other files to write in the same commit (path -> text, or bytes for a binary
    file such as a cover photo), e.g. the bulk import manifest; message replaces the commit
    message when given.

    Every attempt starts from the freshly pulled files, so updates are re-applied (and
    re-checked) against whatever is on the remote at that moment.
    """
    updates = list(updates or [])
    entries = list(history_entries or [])
    extra = dict(extra_files or {})
    if not new and not updates and not entries and not extra:
        return Published()
    rel = RECIPES.relative_to(ROOT).as_posix()
    hrel = history.HISTORY.relative_to(ROOT).as_posix()
    for attempt in range(max_attempts):
        _git("pull", "--rebase", "--autostash", "-q")
        try:
            current = load()
            merged, applied, errors = apply_updates(merge(current, new), updates)
        except (ValueError, OSError) as e:
            # e.g. recipes.json is not valid JSON after a hand edit. PublishError makes the
            # caller put every item back to "queued" instead of losing it.
            raise PublishError(f"recipes.json could not be read or merged: {e}") from None
        res = Published(applied=applied, errors=errors)
        if merged == current and not entries and not extra:
            return res
        paths = []
        if merged != current:
            write_atomic(merged)
            paths.append(rel)
            msg = commit_message(current, merged, new, applied)
        else:
            msg = f"Log {len(entries)} extraction attempt{'s' if len(entries) != 1 else ''}"
        if entries:
            write_atomic([], history.HISTORY,
                         history.dumps(history.merged(history.load(), entries, history_max)))
            paths.append(hrel)
        for path, content in extra.items():
            if isinstance(content, bytes):
                if path.exists() and path.read_bytes() == content:
                    continue
                path.parent.mkdir(parents=True, exist_ok=True)
                write_bytes_atomic(path, content)
            else:
                if path.exists() and path.read_text(encoding="utf-8") == content:
                    continue
                write_atomic([], path, content)
            paths.append(path.relative_to(ROOT).as_posix())
        if not paths:
            return res
        msg = message or msg
        _git("add", *paths)
        _git("commit", "-q", "-m", msg)
        if _git("push", "-q", check=False).returncode == 0:
            res.pushed = True
            res.commit = _git("rev-parse", "HEAD").stdout.strip()
            return res
        # Rejected (someone pushed meanwhile): undo our commit, restore the file, re-merge.
        _git("reset", "-q", "--soft", "HEAD~1")
        for path in paths:
            if _git("cat-file", "-e", f"HEAD:{path}", check=False).returncode == 0:
                _git("restore", "--staged", "--worktree", "--source=HEAD", path)
            else:  # a file this commit created
                _git("rm", "-q", "--cached", "-f", path, check=False)
                (ROOT / path).unlink(missing_ok=True)
        time.sleep(2 * attempt + 1)
    raise PublishError(f"Push rejected {max_attempts} times")
