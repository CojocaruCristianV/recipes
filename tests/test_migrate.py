"""Bulk import (recipebot/migrate.py): inventory, credit guard, batching, resume, duplicates."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from recipebot import fetchers, migrate, store
from recipebot.gemini import QuotaExceeded

from .helpers import FakeGemini, FakeWeb, cfg, ex, post, record

A, B, C, D = ("https://www.instagram.com/reel/AAAAA11111/", "https://www.instagram.com/reel/BBBBB22222/",
              "https://www.instagram.com/p/CCCCC33333/", "https://www.instagram.com/reel/DDDDD44444/")


_TMP = tempfile.TemporaryDirectory()


def tearDownModule():
    _TMP.cleanup()


def canon(u):
    return "https://www.instagram.com/p/" + u.rstrip("/").rsplit("/", 1)[1] + "/"


class Env:
    """Patches Apify, Gemini, recipes.json and git; keeps the manifest in a temp dir."""

    def __init__(self, lines, library=(), usage=(1.0, 5.0), posts=None, gemini=None, conf=None):
        self.path = Path(tempfile.mkdtemp(dir=_TMP.name)) / "manifest.json"
        self.library = [dict(r) for r in library]
        self.usage = usage
        self.posts = posts or {}
        self.gemini = gemini or FakeGemini()
        self.batches: list[list[str]] = []
        self.commits: list[tuple[list[str], str]] = []
        self.cfg = cfg()
        self.cfg["migrate"].update(conf or {})
        self.path.write_text(migrate.dumps(migrate.build(lines, self.library, "list.txt")), encoding="utf-8")

    def _batch(self, urls, c):
        self.batches.append(list(urls))
        if isinstance(self.posts, Exception):
            raise self.posts
        return {u: self.posts.get(u) or fetchers.Blocked("no item") for u in urls}

    def _publish(self, new, updates, attempts, extra_files=None, message=""):
        self.library += [r.to_json() for r in new]
        for path, text in (extra_files or {}).items():
            Path(path).write_text(text, encoding="utf-8")
        self.commits.append(([r.name for r in new], message))
        return store.Published(pushed=True)

    def run(self, n, **kw):
        g = self.gemini

        class P(migrate.Processor):
            @property
            def gemini(self):
                return g

        def no_single_fetch(*a, **k):
            raise AssertionError("posts must come from the batch run")

        with mock.patch.object(migrate, "Processor", P), \
                mock.patch.object(fetchers, "apify_usage", lambda: self.usage), \
                mock.patch.object(fetchers, "fetch_apify_batch", self._batch), \
                mock.patch.object(fetchers, "fetch", no_single_fetch), \
                mock.patch.object(store, "load", lambda path=None: [dict(r) for r in self.library]), \
                mock.patch.object(store, "publish", self._publish), \
                mock.patch("time.sleep"), FakeWeb():
            return migrate.run(self.cfg, n, path=self.path, **kw)

    def manifest(self):
        return migrate.load(self.path)

    def status(self, url):
        return next(e for e in self.manifest()["entries"] if e["url"] == url)


def caption_post(u, name_caption="Chili oil\n1 cup oil\n2 tbsp chili flakes\nHeat the oil and pour it over."):
    return post(url=canon(u), caption=name_caption, media=True)


class BatchFetch(unittest.TestCase):
    def test_one_run_maps_results_by_shortcode(self):
        item = {"shortCode": "AAAAA11111", "caption": "Soup", "ownerUsername": "cook", "type": "Video",
                "videoUrl": "https://cdn.example/v.mp4", "latestComments": [], "url": canon(A)}
        runs = []

        def fake_run(run_input, c, limit=5, timeout_s=None):
            runs.append(run_input)
            return [item]

        with mock.patch.object(fetchers, "_apify_run", fake_run):
            got = fetchers.fetch_apify_batch([canon(A), canon(B)], cfg())
        self.assertEqual(len(runs), 1)
        self.assertEqual(runs[0]["directUrls"], [canon(A), canon(B)])
        self.assertEqual((got[canon(A)].caption, got[canon(A)].author), ("Soup", "cook"))
        self.assertIsInstance(got[canon(B)], fetchers.Blocked)

    def test_import_config_turns_off_the_extra_apify_runs(self):
        c = migrate._cfg_for_import(cfg())
        item = {"shortCode": "AAAAA11111", "caption": "x", "ownerUsername": "cook", "latestComments": []}
        self.assertFalse(fetchers._post_from_item(canon(A), item, c).can_fetch_more_comments)
        self.assertTrue(fetchers._post_from_item(canon(A), item, cfg()).can_fetch_more_comments, "normal sharing keeps it")
        self.assertFalse(c["fetch"]["profile_links"])


class Inventory(unittest.TestCase):
    def test_classifies_and_marks_duplicates_without_fetching(self):
        lines = [A, "", A.replace("/reel/", "/p/") + "?igsh=x", B, "https://www.instagram.com/somecook/", "not a link"]
        m = migrate.build(lines, [record(canon(B), name="Known")], "list.txt")
        by = {e["id"]: e for e in m["entries"]}
        self.assertEqual(len(m["entries"]), 5, "blank lines are skipped, every other line is an entry")
        self.assertEqual((by[1]["status"], by[1]["canonical"], by[1]["platform"]), ("pending", canon(A), "instagram"))
        self.assertEqual(by[3]["status"], "duplicate")
        self.assertIn("line 1", by[3]["error"])
        self.assertEqual((by[4]["status"], by[4]["name"]), ("duplicate", "Known"))
        self.assertEqual(by[5]["status"], "failed")
        self.assertEqual(by[6]["status"], "failed")
        self.assertEqual(by[6]["error_kind"], "invalid-url")
        json.loads(migrate.dumps(m))


class Running(unittest.TestCase):
    def test_imports_in_one_batch_run_and_commits_with_the_manifest(self):
        g = FakeGemini(caption=ex(name="Chili Oil"))
        env = Env([A, B, C], posts={canon(A): caption_post(A), canon(C): caption_post(C)}, gemini=g)
        s = env.run(10)
        self.assertEqual(env.batches, [[canon(A), canon(B), canon(C)]], "one Apify run for the whole batch")
        self.assertEqual(env.status(A)["status"], "imported")
        self.assertEqual(env.status(A)["recipe_url"], canon(A))
        self.assertEqual(env.status(B)["status"], "failed", "a post Apify did not return")
        self.assertEqual(env.status(B)["attempts"], 1)
        self.assertEqual(env.status(C)["status"], "likely-duplicate", "same name and ingredients as A")
        self.assertIn("candidate", env.status(C))
        self.assertEqual([r["url"] for r in env.library], [canon(A)], "the likely duplicate is not imported")
        self.assertEqual(s["this_run"], {"imported": 1, "failed": 1, "likely-duplicate": 1})
        self.assertTrue(env.commits and env.commits[-1][1].startswith("Import"))

    def test_resume_never_reads_an_imported_link_again_and_retries_failures_once(self):
        env = Env([A, B], posts={canon(A): caption_post(A)}, conf={"max_attempts": 2})
        env.run(10)
        env.run(10)
        self.assertEqual(env.batches[1], [canon(B)], "only the failed link is read again")
        self.assertEqual(env.status(B)["attempts"], 2)
        env.run(10)
        self.assertEqual(len(env.batches), 2, "no tries left: nothing more is started")
        self.assertEqual(sum(1 for r in env.library if r["url"] == canon(A)), 1)

    def test_link_already_in_library_is_skipped_without_apify(self):
        env = Env([A, B], library=[record(canon(A))], posts={canon(B): caption_post(B)})
        env.run(10)
        self.assertEqual(env.batches, [[canon(B)]])
        self.assertEqual(env.status(A)["status"], "duplicate")

    def test_low_credit_starts_nothing_and_marks_waiting(self):
        env = Env([A, B], usage=(4.0, 5.0), conf={"apify_reserve_usd": 1.0})
        s = env.run(10)
        self.assertEqual(env.batches, [])
        self.assertEqual(s["stopped"], "apify-credits")
        self.assertEqual({env.status(A)["status"], env.status(B)["status"]}, {"waiting-credits"})
        self.assertIn("4.00 of 5.00", env.manifest()["paused"])
        # Next month: the credit is back and the run continues where it stopped.
        env.usage = (0.0, 5.0)
        env.posts = {canon(A): caption_post(A), canon(B): caption_post(B, "Pickles\n1 cucumber\nSalt it.")}
        env.gemini.caption = lambda cap, com: ex(name=cap.split("\n")[0])
        env.run(10)
        self.assertEqual(env.status(A)["status"], "imported")
        self.assertEqual(env.manifest()["paused"], "")

    def test_unknown_usage_counts_as_no_credit(self):
        env = Env([A], usage=None)
        s = env.run(10)
        self.assertEqual((env.batches, s["stopped"]), ([], "apify-credits"))

    def test_batch_size_limits_each_apify_run(self):
        urls = [f"https://www.instagram.com/p/EEEEE{i:05d}/" for i in range(5)]
        names = iter(["Soup", "Cake", "Bread", "Stew", "Salad"])
        ings = iter(["leek", "flour", "yeast", "beef", "lettuce"])
        g = FakeGemini(caption=lambda cap, com: ex(name=next(names), ingredients=("1 cup " + next(ings),)))
        env = Env(urls, posts={u: caption_post(u) for u in urls}, conf={"batch_size": 2}, gemini=g)
        env.run(5)
        self.assertEqual([len(b) for b in env.batches], [2, 2, 1])

    def test_gemini_quota_stops_the_run_and_keeps_the_link_pending(self):
        g = FakeGemini(caption=QuotaExceeded("daily quota"))
        env = Env([A, B], posts={canon(A): caption_post(A), canon(B): caption_post(B)}, gemini=g)
        s = env.run(10)
        self.assertEqual(s["stopped"], "quota")
        self.assertEqual(env.status(A)["status"], "pending")
        self.assertEqual(env.status(A)["attempts"], 0, "not the link's fault: no try used")
        self.assertEqual(env.status(B)["status"], "pending")

    def test_commits_every_few_links(self):
        urls = [f"https://www.instagram.com/p/FFFFF{i:05d}/" for i in range(5)]
        names = iter(["Soup", "Cake", "Bread", "Stew", "Salad"])
        ings = iter(["leek", "flour", "yeast", "beef", "lettuce"])
        g = FakeGemini(caption=lambda cap, com: ex(name=next(names), ingredients=("1 cup " + next(ings),)))
        env = Env(urls, posts={u: caption_post(u) for u in urls}, gemini=g, conf={"commit_every": 2})
        env.run(5)
        self.assertEqual([c[0] for c in env.commits], [["Soup", "Cake"], ["Bread", "Stew"], ["Salad"]])
        self.assertEqual(migrate.counts(env.manifest())["imported"], 5)

    def test_spread_sample_covers_the_whole_list(self):
        entries = [{"id": i} for i in range(1, 1072)]
        got = [e["id"] for e in migrate.spread(entries, 25)]
        self.assertEqual(len(got), 25)
        self.assertEqual(got[0], 1)
        self.assertGreater(got[-1], 1000)
        self.assertEqual(len(set(got)), 25)

    def test_dry_run_writes_nothing(self):
        env = Env([A], posts={canon(A): caption_post(A)})
        before = env.path.read_text()
        env.run(10, dry_run=True)
        self.assertEqual(env.commits, [])
        self.assertEqual(env.path.read_text(), before)

    def test_report_reconciles_with_the_library(self):
        env = Env([A, B], posts={canon(A): caption_post(A)})
        env.run(10)
        text = migrate.report(env.manifest(), env.library)
        self.assertIn("imported         1", text)
        self.assertIn("imported but not in recipes.json: 0", text)
        self.assertIn(B, text, "every failure is listed with its link")


if __name__ == "__main__":
    unittest.main()
