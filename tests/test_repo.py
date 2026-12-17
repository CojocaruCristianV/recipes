"""Repository checks: CI triggers, label scripts, the README and CLI text stay in step with the code."""
from __future__ import annotations

import json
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


class Labels(unittest.TestCase):
    """.github/labels.json is what the labels workflow creates."""

    def setUp(self):
        self.labels = json.loads((ROOT / ".github" / "labels.json").read_text(encoding="utf-8"))

    def test_every_label_the_bot_and_site_use_is_created(self):
        names = {lb["name"] for lb in self.labels}
        for label in [*STATUS_LABELS, *edits.KINDS, "recipe"]:
            self.assertIn(label, names)

    def test_labels_are_well_formed(self):
        for lb in self.labels:
            self.assertEqual(set(lb), {"name", "color", "description"})
            self.assertRegex(lb["color"], r"^[0-9a-f]{6}$")
            self.assertNotIn("\t", lb["description"])  # the workflow splits on tabs
            self.assertLessEqual(len(lb["description"]), 100)  # GitHub's limit
        self.assertEqual(len({lb["name"] for lb in self.labels}), len(self.labels))

    def test_the_bot_no_longer_uses_needs_local(self):
        self.assertNotIn("needs-local", STATUS_LABELS)
        self.assertNotIn("needs-local", {lb["name"] for lb in self.labels})


class Docs(unittest.TestCase):
    def _folder_section(self) -> str:
        text = (ROOT / "README.md").read_text(encoding="utf-8")
        start = text.index("## Folder structure")
        return text[start:text.index("\n## ", start + 1)]

    def test_readme_lists_every_module_prompt_workflow_and_script(self):
        section = self._folder_section()
        names = [p.name for p in (ROOT / "recipebot").glob("*.py") if not p.name.startswith("__")]
        names += [p.name for p in (ROOT / "recipebot" / "prompts").glob("*.txt")]
        names += [p.name for p in (ROOT / ".github" / "workflows").glob("*.yml")]
        names += [p.name for p in (ROOT / "scripts").iterdir() if p.is_file()]
        missing = [n for n in names if n not in section]
        self.assertEqual(missing, [], "add these to the README's folder structure")
        listed = re.findall(r"^\S*?([\w.-]+\.(?:py|yml|mjs|ps1|txt|json|toml|html))\b", section, re.M)
        gone = [n for n in listed if not list(ROOT.rglob(n))]
        self.assertEqual(gone, [], "the README lists files that no longer exist")

    def test_readme_names_no_removed_file(self):
        """Every script, workflow or bot module the README names anywhere (setup steps, troubleshooting)
        still exists."""
        text = (ROOT / "README.md").read_text(encoding="utf-8")
        named = set(re.findall(r"\b(?:scripts|recipebot|\.github/workflows)/[\w.-]+\.(?:py|mjs|ps1|yml)\b", text))
        named |= {"scripts/" + n for n in re.findall(r"\b(create-labels\.(?:py|ps1)|backfill\.py)\b", text)}
        gone = sorted(n for n in named if not (ROOT / n).exists())
        self.assertEqual(gone, [], "the README names files that no longer exist")

    def test_cli_help_names_every_source(self):
        import contextlib
        import io

        from recipebot import cli
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit):
            cli.main(["--help"])
        text = out.getvalue()
        for word in ("Instagram", "TikTok", "website"):
            self.assertIn(word, text)


WORKFLOWS = ROOT / ".github" / "workflows"


class SupplyChain(unittest.TestCase):
    def test_every_action_is_pinned_to_a_commit(self):
        for wf in WORKFLOWS.glob("*.yml"):
            for line in wf.read_text(encoding="utf-8").splitlines():
                m = re.match(r"\s*(?:- )?uses: (\S+)", line)
                if not m or m.group(1).startswith("./"):
                    continue
                self.assertRegex(m.group(1), r"^actions/[\w-]+@[0-9a-f]{40}$", f"{wf.name}: {line.strip()}")

    def test_every_package_is_pinned(self):
        for line in (ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines():
            if line.strip() and not line.startswith("#"):
                self.assertRegex(line, r"^[A-Za-z0-9_.-]+==[\w.]+$")

    def test_no_workflow_upgrades_packages_on_its_own(self):
        for wf in WORKFLOWS.glob("*.yml"):
            self.assertNotRegex(wf.read_text(encoding="utf-8"), r"pip install[^\n]*-U\b", wf.name)


class Deploy(unittest.TestCase):
    def test_one_shared_deploy_job(self):
        callers = [wf.name for wf in WORKFLOWS.glob("*.yml") if "uses: ./.github/workflows/deploy-site.yml" in wf.read_text()]
        self.assertEqual(sorted(callers), ["covers.yml", "deploy.yml", "migrate.yml", "process.yml", "reclassify.yml"])
        for wf in WORKFLOWS.glob("*.yml"):
            if wf.name != "deploy-site.yml":
                self.assertNotIn("deploy-pages@", wf.read_text(), wf.name)

    def test_every_file_the_site_uses_is_published(self):
        """Files index.html loads from the site (service worker, manifest, icons) are copied by the
        deploy job, and a change to any of them triggers deploy.yml and check.yml."""
        html = (ROOT / "index.html").read_text(encoding="utf-8")
        used = set(re.findall(r'<link rel="[^"]*" href="((?!data:|https?:)[^"]+)"', html))
        used |= set(re.findall(r'serviceWorker\.register\("([^"]+)"\)', html))
        self.assertIn("sw.js", used)
        self.assertIn("manifest.webmanifest", used)
        manifest = json.loads((ROOT / "manifest.webmanifest").read_text(encoding="utf-8"))
        used |= {icon["src"] for icon in manifest["icons"]}
        build = re.search(r"- name: Build site artifact\n\s+run: \|\n((?:\s{10}.+\n)+)",
                          (WORKFLOWS / "deploy-site.yml").read_text()).group(1)
        deploy_paths = re.findall(r"^      - (\S+)$", (WORKFLOWS / "deploy.yml").read_text(), re.M)
        check_paths = _paths("check.yml", "push")
        for f in sorted(used):
            self.assertTrue((ROOT / f).is_file(), f"{f} is used by the site but missing")
            top = f.split("/")[0]
            self.assertRegex(build, rf"(?<![\w.]){re.escape(top)}(?![\w.])", f"deploy-site.yml does not copy {f}")
            want = top + "/**" if "/" in f else f
            self.assertIn(want, deploy_paths, f"deploy.yml does not run when {f} changes")
            self.assertIn(want, check_paths, f"check.yml does not run when {f} changes")

    def test_queue_is_swept_every_hour(self):
        text = (WORKFLOWS / "process.yml").read_text()
        self.assertRegex(text, r'cron: "\d+ \* \* \* \*"')

    def test_no_self_hosted_runner(self):
        for wf in WORKFLOWS.glob("*.yml"):
            self.assertNotIn("self-hosted", wf.read_text(), wf.name)


if __name__ == "__main__":
    unittest.main()
