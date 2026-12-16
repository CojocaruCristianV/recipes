"""Repository checks: CI triggers stay in step with the code."""
from __future__ import annotations

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _paths(workflow: str, event: str) -> list[str]:
    """The `paths:` list of one trigger in a workflow file (plain YAML lists only)."""
    text = (ROOT / ".github" / "workflows" / workflow).read_text(encoding="utf-8")
    m = re.search(rf"^  {event}:\n    paths:\n((?:      - .+\n)+)", text, re.M)
    if not m:
        raise AssertionError(f"{workflow}: no paths list under {event}")
    return [line.strip()[2:] for line in m.group(1).splitlines()]


class CheckWorkflow(unittest.TestCase):
    def test_push_and_pull_request_check_the_same_files(self):
        self.assertEqual(_paths("check.yml", "push"), _paths("check.yml", "pull_request"))

    def test_everything_the_bot_and_site_read_triggers_the_checks(self):
        paths = _paths("check.yml", "pull_request")
        for needed in ("index.html", "recipes.json", "history.json", "config.toml", "requirements.txt",
                       "scripts/**", "recipebot/**", "tests/**", ".github/workflows/**"):
            self.assertIn(needed, paths)


if __name__ == "__main__":
    unittest.main()
