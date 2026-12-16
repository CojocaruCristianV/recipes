"""Repository checks: CI triggers, label scripts and CLI text stay in step with the code."""
from __future__ import annotations

import importlib.util
import re
import unittest
from pathlib import Path

from recipebot import edits
from recipebot.processor import STATUS_LABELS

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


def _load_script(name: str):
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), ROOT / "scripts" / name)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class Labels(unittest.TestCase):
    def setUp(self):
        self.py = _load_script("create-labels.py").LABELS
        ps1 = (ROOT / "scripts" / "create-labels.ps1").read_text(encoding="utf-8")
        self.ps1 = re.findall(r'@\{ n = "([^"]+)";\s*c = "([0-9a-f]{6})"; d = "([^"]*)" \}', ps1)

    def test_python_and_powershell_scripts_create_the_same_labels(self):
        self.assertEqual(len(self.ps1), 15)
        self.assertEqual([tuple(x) for x in self.py], self.ps1)

    def test_every_label_the_bot_uses_is_created(self):
        names = {n for n, _, _ in self.py}
        for label in [*STATUS_LABELS, *edits.KINDS, "recipe"]:
            self.assertIn(label, names)

    def test_script_runs_gh_without_a_shell(self):
        mod = _load_script("create-labels.py")
        calls = []

        class Done:
            returncode = 0

        def fake_run(cmd, **kw):
            calls.append((cmd, kw))
            return Done()

        from unittest import mock
        with mock.patch.object(mod.shutil, "which", return_value="gh"), \
                mock.patch.object(mod.subprocess, "run", side_effect=fake_run):
            self.assertEqual(mod.main(["--repo", "someone/recipes"]), 0)
        self.assertEqual(len(calls), len(self.py))
        cmd, kw = calls[0]
        self.assertEqual(cmd[:4], ["gh", "label", "create", "recipe"])
        self.assertIn("someone/recipes", cmd)
        self.assertNotIn("shell", kw)

    def test_missing_gh_is_reported(self):
        mod = _load_script("create-labels.py")
        from unittest import mock
        with mock.patch.object(mod.shutil, "which", return_value=None):
            self.assertEqual(mod.main([]), 1)


if __name__ == "__main__":
    unittest.main()
