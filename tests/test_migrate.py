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
            def __init__(self, *a, **k):
                super().__init__(*a, **k)
                self._gemini = g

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


class GeminiTokens(unittest.TestCase):
    def test_usage_metadata_is_counted(self):
        from types import SimpleNamespace as NS

        from recipebot.gemini import Gemini

        g = Gemini.__new__(Gemini)
        g.cfg = {"price_in_per_m": 0.375, "price_out_per_m": 1.875}
        g.tokens = {"in": 0, "out": 0, "calls": 0}
        g._count(NS(usage_metadata=NS(prompt_token_count=20_000, candidates_token_count=500, thoughts_token_count=300)))
        g._count(NS(usage_metadata=None))
        self.assertEqual(g.tokens, {"in": 20_000, "out": 800, "calls": 2})
        self.assertAlmostEqual(g.cost_usd(), 0.0075 + 0.0015)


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

    def test_same_dish_by_another_creator_is_imported(self):
        g = FakeGemini(caption=ex(name="Chili Oil"))
        other = post(url=canon(C), caption="Chili oil\n1 cup oil\n2 tbsp chili flakes\nHeat the oil.", author="another_cook")
        env = Env([A, C], posts={canon(A): caption_post(A), canon(C): other}, gemini=g)
        env.run(10)
        self.assertEqual(env.status(C)["status"], "imported")
        self.assertEqual([r["author"] for r in env.library], ["cook", "another_cook"])

    def test_held_duplicates_by_another_creator_are_imported_without_fetching(self):
        g = FakeGemini(caption=ex(name="Chili Oil"))
        env = Env([A, B, C], posts={canon(A): caption_post(A), canon(B): caption_post(B), canon(C): caption_post(C)},
                  gemini=g)
        env.run(10)
        self.assertEqual([env.status(u)["status"] for u in (B, C)], ["likely-duplicate"] * 2)
        m = env.manifest()  # B was held under the old rule although another creator made it
        next(e for e in m["entries"] if e["url"] == B)["candidate"]["author"] = "another_cook"
        env.path.write_text(migrate.dumps(m), encoding="utf-8")
        calls = list(g.calls)
        s = env.run(10)
        self.assertEqual(len(env.batches), 1, "nothing is fetched again")
        self.assertEqual(g.calls, calls, "Gemini is not called")
        self.assertEqual(env.status(B)["status"], "imported")
        self.assertIn("different creator", env.status(B)["note"])
        self.assertNotIn("candidate", env.status(B))
        self.assertEqual(env.status(C)["status"], "likely-duplicate", "same creator as A: still held")
        self.assertEqual([r["url"] for r in env.library], [canon(A), canon(B)])
        self.assertEqual(s["rechecked_imported"], 1)
        self.assertTrue(env.commits[-1][1].startswith("Import 1 recipe "))
        env.run(10)
        self.assertEqual(len(env.library), 2, "imported once only")

    def test_accept_imports_chosen_duplicates_from_the_saved_recipe(self):
        g = FakeGemini(caption=ex(name="Chili Oil"))
        env = Env([A, B, C], posts={u: caption_post(u) for u in (canon(A), canon(B), canon(C))}, gemini=g)
        env.run(10)
        m = env.manifest()
        ids = {e["url"]: e["id"] for e in m["entries"]}
        calls = list(g.calls)
        new = migrate.accept(m, [ids[C]], env.library)
        self.assertEqual([r.url for r in new], [canon(C)])
        self.assertEqual(g.calls, calls, "Gemini is not called")
        e = next(x for x in m["entries"] if x["url"] == C)
        self.assertEqual((e["status"], e["recipe_url"]), ("imported", canon(C)))
        self.assertNotIn("candidate", e)
        self.assertIn("on request", e["note"])
        self.assertEqual(next(x for x in m["entries"] if x["url"] == B)["status"], "likely-duplicate")

    def test_accept_refuses_anything_but_a_held_duplicate_and_changes_nothing(self):
        g = FakeGemini(caption=ex(name="Chili Oil"))
        env = Env([A, C], posts={canon(A): caption_post(A), canon(C): caption_post(C)}, gemini=g)
        env.run(10)
        m = env.manifest()
        ids = {e["url"]: e["id"] for e in m["entries"]}
        before = migrate.dumps(m)
        for bad in ([ids[A]], [ids[C], 999]):
            with self.assertRaises(ValueError):
                migrate.accept(m, bad, env.library)
        self.assertEqual(migrate.dumps(m), before)
        with self.assertRaises(ValueError):
            migrate.accept(m, [ids[C]], env.library + [record(canon(C))])

    def test_drop_settles_entries_without_touching_the_library(self):
        g = FakeGemini(caption=ex(name="Chili Oil"))
        env = Env([A, B, C], posts={canon(A): caption_post(A), canon(C): caption_post(C)}, gemini=g,
                  conf={"max_attempts": 1})
        env.run(10)
        m = env.manifest()
        ids = {e["url"]: e["id"] for e in m["entries"]}
        self.assertEqual([env.status(u)["status"] for u in (B, C)], ["failed", "likely-duplicate"])
        before = migrate.dumps(m)
        with self.assertRaises(ValueError):
            migrate.drop(m, [ids[C], ids[A]], "x")  # A is imported: refused, nothing changes
        self.assertEqual(migrate.dumps(m), before)
        migrate.drop(m, [ids[B], ids[C]], "")
        b, c = (next(e for e in m["entries"] if e["url"] == u) for u in (B, C))
        self.assertEqual((b["status"], b["was"]), ("removed", "failed"))
        self.assertEqual(c["status"], "duplicate")
        self.assertNotIn("candidate", c)
        self.assertEqual(migrate.todo(m, 2), [], "dropped entries are never tried again")
        text = migrate.report(m, env.library)
        self.assertIn("removed          1", text)
        self.assertIn(B, text)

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

    def test_gemini_budget_stops_before_fetching(self):
        env = Env([A, B], posts={canon(A): caption_post(A)}, conf={"gemini_budget_usd": 1.0})
        m = env.manifest()
        m["usage"] = {"gemini_in": 0, "gemini_out": 0, "gemini_calls": 0, "gemini_usd": 0.99}
        env.path.write_text(migrate.dumps(m))
        s = env.run(10)
        self.assertEqual((s["stopped"], env.batches), ("gemini-budget", []), "no Apify run either")
        self.assertIn("Gemini budget", env.manifest()["paused"])
        self.assertEqual(env.status(A)["status"], "pending")

    def test_gemini_tokens_add_up_across_runs(self):
        class Counting(FakeGemini):
            def __init__(self, *a, **k):
                super().__init__(*a, **k)
                self.tokens = {"in": 0, "out": 0, "calls": 0}

            def _ret(self, what, v):
                self.tokens["in"] += 10_000
                self.tokens["out"] += 1_000
                self.tokens["calls"] += 1
                return super()._ret(what, v)

            def cost_usd(self, t=None):
                t = t or self.tokens
                return (t["in"] * 0.375 + t["out"] * 1.875) / 1e6

        names = iter(["Soup", "Cake"])
        ings = iter(["leek", "flour"])
        g = Counting(caption=lambda cap, com: ex(name=next(names), ingredients=("1 cup " + next(ings),)))
        env = Env([A, B], posts={canon(A): caption_post(A), canon(B): caption_post(B)}, gemini=g, conf={"batch_size": 1})
        s = env.run(1)
        u = env.manifest()["usage"]
        self.assertEqual((u["gemini_calls"], u["gemini_in"], u["gemini_out"]), (1, 10_000, 1_000))
        self.assertAlmostEqual(u["gemini_usd"], 0.0056, places=4)
        self.assertEqual(s["gemini_tokens_in"], 10_000)
        g.tokens = {"in": 0, "out": 0, "calls": 0}  # a new run starts from zero
        env.run(1)
        self.assertEqual(env.manifest()["usage"]["gemini_calls"], 2, "kept in the manifest across runs")

    def test_nothing_left_makes_no_commit_and_says_done(self):
        env = Env([A], library=[record(canon(A))])
        s = env.run(100)
        self.assertEqual(env.commits, [])
        self.assertTrue(s["done"])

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
