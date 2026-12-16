#!/usr/bin/env python3
"""Creates (or updates) all labels used by recipebot. Works on Windows, macOS and Linux.

Requires the GitHub CLI, signed in: gh auth login
Usage: python scripts/create-labels.py [--repo CojocaruCristianV/recipes]

Same labels as scripts/create-labels.ps1 (tests/test_repo.py keeps the two in step).
Safe to re-run: existing labels are only updated (--force), never deleted.
"""
from __future__ import annotations

import argparse
import shutil
import subprocess
import sys

# (name, color, description)
LABELS = [
    ("recipe", "5319e7", "Recipe link from the iOS Shortcut"),
    ("edit", "0075ca", "Change made from the website"),
    ("reread", "7057ff", "Re-read the recipe from the video (website)"),
    ("delete", "b60205", "Delete a recipe (soft delete, can be restored)"),
    ("restore", "0e8a16", "Restore a deleted recipe"),
    ("queued", "fbca04", "Waiting to be processed"),
    ("retry", "f9d0c4", "Add to re-queue a failed or reviewed item"),
    ("processing", "1d76db", "Being processed"),
    ("done", "0e8a16", "Added to recipes.json"),
    ("needs-review", "d93f0b", "Added, but contains TBD items"),
    ("failed", "b60205", "Failed after retry; see comment"),
    ("duplicate", "cfd3d7", "Already in the library"),
    ("possible-duplicate", "fef2c0", "Saved, but very similar to an existing recipe"),
    ("not-recipe", "eeeeee", "No ingredients and no method"),
    ("needs-local", "c5def5", "Blocked from GitHub IPs; for the self-hosted runner"),
]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--repo", default="CojocaruCristianV/recipes", help="owner/repo")
    args = ap.parse_args(argv)
    gh = shutil.which("gh")
    if not gh:
        print("The GitHub CLI (gh) is not installed: https://cli.github.com", file=sys.stderr)
        return 1
    for name, color, desc in LABELS:
        r = subprocess.run([gh, "label", "create", name, "--repo", args.repo, "--color", color,
                            "--description", desc, "--force"])
        if r.returncode != 0:
            print(f"Failed to create label {name}", file=sys.stderr)
            return 1
    print(f"Labels ready on {args.repo}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
