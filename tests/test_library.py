"""Deleting and restoring recipes, the extraction history, publishing, and the media download."""
from __future__ import annotations

import io
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from recipebot import edits, fetchers, history, store, urlnorm
from recipebot.models import Recipe
from recipebot.processor import Item, Processor

from .helpers import FakeGemini, FakeWeb, cfg, ld_page, post, processor, record, run_one

IG = "https://www.instagram.com/p/ABCDE12345/"
OTHER = "https://www.instagram.com/p/OTHER1234/"
SITE = "https://cooking.example.com/crispy-chili-oil/"
ROOT = Path(__file__).resolve().parent.parent


def issue(n, kind, url, labels=None):
    body = "x\n```json\n" + json.dumps({"recipebot": kind, "v": 1, "url": url}) + "\n```\n"
    return {"number": n, "title": f"{kind}: x", "body": body, "labels": [{"name": lb} for lb in (labels or [kind, "queued"])],
            "user": {"login": "owner"}}


class DeleteRestore(unittest.TestCase):
    def test_delete_is_soft_and_only_touches_that_recipe(self):
        recs = [record(IG, name="A"), record(OTHER, name="B")]
        p = processor(FakeGemini(), recs)
        item = Processor.item_from_issue(issue(1, "delete", IG))
        self.assertEqual(item.kind, "delete")
        out = run_one(p, item.url, records=recs, kind="delete", data=item.data)
        self.assertEqual(out.status, "ok", out.error)
        self.assertTrue(out.after["deleted"])
        self.assertEqual(out.after["ingredients"], recs[0]["ingredients"], "nothing else changes")
        updated, applied, errors = store.apply_updates(recs, [out.update])
        self.assertEqual(errors, [None])
        self.assertTrue(updated[0]["deleted"])
        self.assertEqual(updated[1]["deleted"], "", "other recipes are unaffected")
        self.assertEqual(len(updated), 2, "the record is kept (soft delete)")

    def test_restore(self):
        recs = [record(IG, deleted="2026-12-10")]
        p = processor(FakeGemini(), recs)
        item = Processor.item_from_issue(issue(2, "restore", IG))
        out = run_one(p, item.url, records=recs, kind="restore", data=item.data)
        self.assertEqual(out.after["deleted"], "")

    def test_delete_unknown_recipe(self):
        p = processor(FakeGemini(), [])
        item = Processor.item_from_issue(issue(3, "delete", IG))
        out = run_one(p, item.url, records=[], kind="delete", data=item.data)
        self.assertEqual(out.status, "invalid")

    def test_delete_without_request_block(self):
        p = processor(FakeGemini(), [record(IG)])
        out = run_one(p, IG, kind="delete", data=None)
        self.assertEqual(out.status, "invalid")

    def test_sharing_a_deleted_recipe_reads_it_again(self):
        # Delete + share again is how a badly read recipe is redone: it must be read from scratch,
        # not restored, and the new version replaces the deleted record.
        recs = [record(IG, name="Old wrong version", deleted="2026-12-10")]
        p = processor(FakeGemini(), recs)
        pst = post(caption=f"Crispy chili oil\nFull recipe: {SITE}")
        with FakeWeb({SITE: ld_page()}):
            out = run_one(p, "https://www.instagram.com/reel/ABCDE12345/?igsh=1", pst, records=recs)
        self.assertEqual((out.status, out.kind), ("ok", "add"), out.error)
        self.assertEqual(out.fetch_calls, 1)
        self.assertEqual(out.recipe.url, IG)
        self.assertEqual(out.recipe.deleted, "")
        self.assertNotEqual(out.recipe.name, "Old wrong version")
        self.assertIn("read again from scratch", " ".join(out.warnings))
        merged = store.merge(recs, [out.recipe])
        self.assertEqual(len(merged), 1, "the deleted record is replaced, not duplicated")
        self.assertEqual((merged[0]["deleted"], merged[0]["source"]), ("", SITE))

    def test_failed_reread_of_deleted_recipe_keeps_it_deleted(self):
        recs = [record(IG, deleted="2026-12-10")]
        p = processor(FakeGemini(), recs)
        out = run_one(p, IG, fetchers.FetchError("blocked"), records=recs)
        self.assertNotEqual(out.status, "ok")
        self.assertIsNone(out.recipe)
        self.assertIsNone(out.update, "nothing touches the deleted record")
        self.assertIn("still in Deleted recipes", " ".join(out.warnings))

    def test_sharing_an_active_recipe_is_still_a_duplicate(self):
        recs = [record(IG)]
        p = processor(FakeGemini(), recs)
        out = run_one(p, "https://www.instagram.com/reel/ABCDE12345/", records=recs)
        self.assertEqual(out.status, "duplicate")
        self.assertEqual(out.fetch_calls, 0)

    def test_deleted_recipes_do_not_count_for_similarity(self):
        old = record(OTHER, name="Crispy Chili Oil", ingredients=("1 cup neutral oil", "3 tbsp chili flakes", "1 tsp salt"),
                     deleted="2026-12-01")
        p = processor(FakeGemini(), [old])
        with FakeWeb({SITE: ld_page()}):
            out = run_one(p, SITE)
        self.assertFalse(out.possible_duplicate)

    def test_purge_removes_only_that_deleted_recipe(self):
        recs = [record(IG, name="A", deleted="2026-12-10"), record(OTHER, name="B")]
        p = processor(FakeGemini(), recs)
        item = Processor.item_from_issue(issue(4, "purge", IG))
        self.assertEqual(item.kind, "purge")
        out = run_one(p, item.url, records=recs, kind="purge", data=item.data)
        self.assertEqual(out.status, "ok", out.error)
        updated, applied, errors = store.apply_updates(recs, [out.update])
        self.assertEqual(errors, [None])
        self.assertEqual([r["name"] for r in updated], ["B"], "only that record is removed")
        self.assertEqual(applied[0], (recs[0], {}))
        self.assertEqual(store.commit_message(recs, updated, [], applied), "Delete for good: A")
        self.assertIn(urlnorm.key(IG), p._index, "still known until the removal is pushed")
        p._unindex(IG)
        self.assertNotIn(urlnorm.key(IG), p._index, "then its link can be shared again as a new recipe")

    def test_purge_refuses_an_active_recipe(self):
        recs = [record(IG, name="A")]
        p = processor(FakeGemini(), recs)
        item = Processor.item_from_issue(issue(5, "purge", IG))
        out = run_one(p, item.url, records=recs, kind="purge", data=item.data)
        self.assertEqual(out.status, "invalid")
        self.assertIn("Delete it first", out.error)
        self.assertIsNone(out.update)

    def test_purge_refused_when_restored_meanwhile(self):
        recs = [record(IG, name="A", deleted="2026-12-10")]
        p = processor(FakeGemini(), recs)
        item = Processor.item_from_issue(issue(6, "purge", IG))
        out = run_one(p, item.url, records=recs, kind="purge", data=item.data)
        restored = [dict(recs[0], deleted="")]  # a restore was pushed before this purge
        updated, applied, errors = store.apply_updates(restored, [out.update])
        self.assertEqual(updated, restored, "the restored recipe is kept")
        self.assertIsInstance(errors[0], edits.EditError)

    def test_purge_then_other_update_of_same_recipe(self):
        recs = [record(IG, name="A", deleted="2026-12-10")]
        p = processor(FakeGemini(), recs)
        item = Processor.item_from_issue(issue(7, "purge", IG))
        purge = run_one(p, item.url, records=recs, kind="purge", data=item.data).update
        restore = store.Update(IG, edits.build_restore)
        updated, applied, errors = store.apply_updates(recs, [purge, restore])
        self.assertEqual(updated, [])
        self.assertIsInstance(errors[1], store.Missing)

    def test_cover_choice_changes_only_the_cover_field(self):
        recs = [dict(record(IG, name="A"), image="covers/X.jpg"), record(OTHER, name="B")]
        p = processor(FakeGemini(), recs)
        item = Processor.item_from_issue(issue(8, "cover", IG))
        item.data["cover"] = "colour"
        out = run_one(p, item.url, records=recs, kind="cover", data=item.data)
        self.assertEqual(out.status, "ok", out.error)
        updated, applied, errors = store.apply_updates(recs, [out.update])
        self.assertEqual(errors, [None])
        self.assertEqual(updated[0]["cover"], "colour")
        diff = {k for k in updated[0] if updated[0][k] != recs[0].get(k, "")}
        self.assertEqual(diff, {"cover"})
        self.assertEqual(updated[1], recs[1])
        back = dict(item.data, cover="")
        out = run_one(processor(FakeGemini(), updated), item.url, records=updated, kind="cover", data=back)
        self.assertEqual(store.apply_updates(updated, [out.update])[0][0]["cover"], "")

    def test_cover_issue_as_the_site_sends_it(self):
        # Body copied from the site (More > Use colour cover), as posted in a browser test.
        body = ("Show the colour cover instead of the photo: A\n" + IG + "\n\n"
                "<!-- Read by the recipebot workflow. Please do not edit the block below. -->\n```json\n"
                + json.dumps({"recipebot": "cover", "v": 1, "url": IG, "cover": "colour"}, indent=1) + "\n```\n")
        gh = {"number": 10, "title": "Cover: A", "body": body, "labels": [{"name": "cover"}, {"name": "queued"}],
              "user": {"login": "owner"}}
        item = Processor.item_from_issue(gh)
        self.assertEqual((item.kind, item.url, item.data.get("cover")), ("cover", IG, "colour"))
        recs = [dict(record(IG, name="A"), image="covers/X.jpg")]
        out = run_one(processor(FakeGemini(), recs), item.url, records=recs, kind="cover", data=item.data)
        self.assertEqual(out.status, "ok", out.error)
        self.assertEqual(store.apply_updates(recs, [out.update])[0][0]["cover"], "colour")

    def test_cover_choice_is_checked(self):
        recs = [record(IG, name="A")]
        p = processor(FakeGemini(), recs)
        item = Processor.item_from_issue(issue(9, "cover", IG))
        for want, why in (("red", "Unknown cover"), ("", "no photo yet")):
            out = run_one(p, item.url, records=recs, kind="cover", data=dict(item.data, cover=want))
            self.assertEqual(out.status, "invalid")
            self.assertIn(why, out.error)

    def test_build_helpers(self):
        r = record(IG)
        self.assertEqual(edits.build_delete(r, "2026-12-15")["deleted"], "2026-12-15")
        self.assertEqual(edits.build_delete({**r, "deleted": "2026-01-01"}, "2026-12-15")["deleted"], "2026-01-01")
        self.assertEqual(edits.build_restore({**r, "deleted": "2026-01-01"})["deleted"], "")


class Models(unittest.TestCase):
    def test_new_sources_valid(self):
        for url in (IG, "https://www.tiktok.com/@a/video/7300000000000000001", SITE):
            Recipe.model_validate(record(url))

    def test_bad_values_refused(self):
        for k, v in (("url", "ftp://x.com/a"), ("deleted", "yesterday"), ("image", "http://insecure.example.com/a.jpg")):
            with self.assertRaises(Exception):
                Recipe.model_validate({**record(IG), k: v})

    def test_old_records_upgraded(self):
        old = {k: v for k, v in record(IG).items() if k not in ("servings", "prep_time", "cook_time", "image", "deleted")}
        up = store.upgrade(old)
        self.assertEqual(up["deleted"], "")
        Recipe.model_validate(up)

    def test_existing_recipes_json_still_valid(self):
        data = store.load(ROOT / "recipes.json")
        self.assertEqual(store.invalid_entries(data), [])


class RunAndHistory(unittest.TestCase):
    def _run(self, items, records, fetched, pages=None, old_history=None):
        p = Processor(cfg(), dry_run=True)
        p._gemini = FakeGemini()  # type: ignore[assignment]

        def fake_fetch(u, c, order, platform="instagram"):
            return fetched[u] if isinstance(fetched, dict) else fetched

        entries = []
        with mock.patch.object(store, "load", lambda *a: [dict(r) for r in records]), \
                mock.patch.object(history, "load", lambda *a: list(old_history or [])), \
                mock.patch.object(fetchers, "fetch", fake_fetch), \
                mock.patch.object(fetchers, "apify_usage", lambda: None), \
                mock.patch("time.sleep"), \
                mock.patch.object(Processor, "_history_entry", lambda self, o: entries.append(
                    Processor.__dict__["_history_entry_orig"](self, o)) or entries[-1]), \
                mock.patch("builtins.print"), FakeWeb(pages or {}):
            summary = p.run(items)
        return summary, entries

    @classmethod
    def setUpClass(cls):
        Processor._history_entry_orig = Processor._history_entry  # type: ignore[attr-defined]

    def test_concurrent_submissions_of_same_url(self):
        items = [Item(url="https://www.instagram.com/reel/ABCDE12345/?a=1", issue={"number": 1, "labels": []}),
                 Item(url="https://www.instagram.com/p/ABCDE12345/", issue={"number": 2, "labels": []})]
        summary, entries = self._run(items, [], post(caption=f"Crispy chili oil {SITE}"), {SITE: ld_page()})
        self.assertEqual(summary["statuses"], {"ok": 1, "duplicate": 1})
        self.assertEqual(summary["added"], 1)
        self.assertEqual([e["status"] for e in entries], ["completed", "duplicate"])

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_entries_the_bot_writes_pass_the_site_check(self):
        """check-site.mjs runs before every deploy, so what the bot writes must always pass it."""
        items = [Item(url="https://www.instagram.com/reel/ABCDE12345/?a=1", issue={"number": 1, "labels": []}),
                 Item(url="https://www.instagram.com/p/ABCDE12345/", issue={"number": 2, "labels": []})]
        _, entries = self._run(items, [], post(caption=f"Crispy chili oil {SITE}"), {SITE: ld_page()})
        _, failed = self._run([Item(url="ftp://x.example.com/a", issue={"number": 3, "labels": []})], [], post())
        entries = [history.clean(e) for e in entries + failed]
        self.assertEqual([e["status"] for e in entries], ["completed", "duplicate", "failed"])
        self.assertTrue(any(e.get("link_used") for e in entries))
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "recipes.json").write_text(json.dumps([record(IG)]))
            (Path(d) / "history.json").write_text(history.dumps(entries))
            r = subprocess.run(["node", str(ROOT / "scripts/check-site.mjs"), str(ROOT / "index.html"),
                                str(Path(d) / "recipes.json")], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout)

    def test_history_entry_fields(self):
        items = [Item(url=IG + "?igsh=secret", issue={"number": 5, "labels": []})]
        old = [{"at": "2026-12-01T00:00:00+00:00", "status": "failed", "issue": 5}]
        _, entries = self._run(items, [], post(caption="Crispy chili oil", comments=[f"Recipe: {SITE}"]),
                               {SITE: ld_page()}, old_history=old)
        e = entries[0]
        self.assertEqual(e["status"], "completed")
        self.assertEqual(e["method"], "website, structured data (comment link)")
        self.assertTrue(e["comment_link"])
        self.assertNotIn("video", e)
        self.assertEqual(e["link_used"], SITE)
        self.assertEqual(e["attempt"], 2, "second attempt of issue 5")
        self.assertEqual(e["submitted"], IG, "share tracking is not stored")
        self.assertTrue(e["saved"])
        self.assertEqual(e["platform"], "instagram")
        self.assertIn("ms", e)

    def test_failed_entry_has_reason(self):
        items = [Item(url="https://www.instagram.com/somecook/", issue={"number": 6, "labels": []})]
        _, entries = self._run(items, [], None)
        self.assertEqual((entries[0]["status"], entries[0]["error_kind"]), ("failed", "unsupported"))
        self.assertFalse(entries[0]["saved"])

    def test_video_fallback_recorded(self):
        items = [Item(url=IG, issue={"number": 8, "labels": []})]
        _, entries = self._run(items, [], post(caption="Chili oil"))
        self.assertTrue(entries[0]["video"])
        self.assertEqual(entries[0]["media_read"], "video")
        self.assertEqual(entries[0]["method"], "video")

    def test_waiting_for_retry(self):
        from recipebot.gemini import QuotaExceeded

        p_items = [Item(url=IG, issue={"number": 9, "labels": []})]
        with mock.patch.object(FakeGemini, "from_caption", side_effect=QuotaExceeded("quota")):
            _, entries = self._run(p_items, [], post(caption="Chili oil"))
        self.assertEqual((entries[0]["status"], entries[0]["error_kind"]), ("waiting-for-retry", "rate-limit"))

    def _wait_run(self, old_history, error=None):
        from recipebot.gemini import QuotaExceeded

        items = [Item(url=IG, issue={"number": 9, "labels": []})]
        with mock.patch.object(FakeGemini, "from_caption", side_effect=error or QuotaExceeded("quota")):
            return self._run(items, [], post(caption="Chili oil"), old_history=old_history)

    def test_waiting_items_give_up_after_max_waits_tries_in_a_row(self):
        wait = {"at": "x", "status": "waiting-for-retry", "issue": 9}
        other = {"at": "x", "status": "waiting-for-retry", "issue": 8}
        limit = cfg()["run"]["max_waits"]
        summary, entries = self._wait_run([wait, other] * (limit - 2))  # this is try limit - 1
        self.assertEqual(summary["statuses"], {"quota": 1})
        summary, entries = self._wait_run([wait] * (limit - 1))  # this is try number `limit`
        self.assertEqual(summary["statuses"], {"failed": 1})
        self.assertEqual((entries[0]["status"], entries[0]["error_kind"]), ("failed", "rate-limit"))
        self.assertTrue(entries[0]["error"].startswith(f"Gave up after {limit} tries in a row"))

    def test_a_retry_after_giving_up_starts_from_zero(self):
        old = [{"at": "x", "status": "failed", "issue": 9}] + [{"at": "x", "status": "waiting-for-retry", "issue": 9}] * 50
        summary, _ = self._wait_run(old)
        self.assertEqual(summary["statuses"], {"quota": 1})

    def test_busy_gemini_counts_too(self):
        from recipebot.gemini import GeminiBusy

        old = [{"at": "x", "status": "waiting-for-retry", "issue": 9}] * 30
        summary, entries = self._wait_run(old, GeminiBusy("caption", 3, "503"))
        self.assertEqual(summary["statuses"], {"failed": 1})
        self.assertEqual(entries[0]["error_kind"], "temporary")

    def test_blocked_post_waits_for_the_next_run(self):
        from recipebot.processor import ERROR_KIND, HISTORY_STATUS

        self.assertEqual((HISTORY_STATUS["blocked"], ERROR_KIND["blocked"]), ("waiting-for-retry", "inaccessible"))

    def test_duplicate_recorded(self):
        items = [Item(url=IG, issue={"number": 10, "labels": []})]
        _, entries = self._run(items, [record(IG)], None)
        self.assertEqual(entries[0]["status"], "duplicate")
        self.assertEqual(entries[0]["duplicate_of"], IG)

    def test_history_merge_and_cap(self):
        merged = history.merged([{"at": "1"}, {"at": "0"}], [{"at": "2"}, {"at": "3"}], max_entries=3)
        self.assertEqual([e["at"] for e in merged], ["3", "2", "1"])


@unittest.skipUnless(shutil.which("git"), "git not installed")
class Publish(unittest.TestCase):
    """store.publish against a real temporary git repository with a remote."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        remote, work = self.tmp / "remote.git", self.tmp / "work"
        git = lambda *a, cwd=None: subprocess.run(["git", *a], cwd=cwd, check=True, capture_output=True)  # noqa: E731
        git("init", "-q", "--bare", "-b", "main", str(remote))
        git("clone", "-q", str(remote), str(work))
        git("config", "user.email", "t@example.com", cwd=work)
        git("config", "user.name", "t", cwd=work)
        (work / "recipes.json").write_text(json.dumps([record(IG)]), encoding="utf-8")
        git("add", ".", cwd=work)
        git("commit", "-q", "-m", "init", cwd=work)
        git("push", "-q", "origin", "HEAD:main", cwd=work)
        git("branch", "--set-upstream-to=origin/main", cwd=work)
        self.work = work
        self.patches = [mock.patch.object(store, "ROOT", work), mock.patch.object(store, "RECIPES", work / "recipes.json"),
                        mock.patch.object(history, "HISTORY", work / "history.json")]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def log(self):
        return subprocess.run(["git", "log", "--format=%s", "--name-only"], cwd=self.work, capture_output=True, text=True).stdout

    def test_history_only_commit(self):
        res = store.publish([], [], history_entries=[{"at": "now", "status": "failed"}])
        self.assertTrue(res.pushed)
        self.assertIn("Log 1 extraction attempt", self.log())
        self.assertEqual(json.loads((self.work / "history.json").read_text())[0]["status"], "failed")

    def test_delete_and_history_in_one_commit(self):
        upd = store.Update(IG, lambda cur: edits.build_delete(cur, "2026-12-15"))
        res = store.publish([], [upd], history_entries=[{"at": "now", "status": "completed"}])
        self.assertTrue(res.pushed)
        data = json.loads((self.work / "recipes.json").read_text())
        self.assertEqual(data[0]["deleted"], "2026-12-15")
        self.assertEqual(len(data), 1)
        files = subprocess.run(["git", "show", "--name-only", "--format=%s", "HEAD"], cwd=self.work,
                               capture_output=True, text=True).stdout
        self.assertIn("Delete: Old Recipe", files)
        self.assertIn("recipes.json", files)
        self.assertIn("history.json", files)


class MediaDownload(unittest.TestCase):
    """Regression (issue 19): a redirect between Instagram CDN hosts failed the download."""

    class Resp:
        def __init__(self, code, loc=None, body=b"video"):
            self.status_code, self.body = code, body
            self.headers = {"Location": loc} if loc else {"Content-Type": "video/mp4"}

        def iter_content(self, n):
            yield self.body

        def raise_for_status(self):
            pass

        def close(self):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

    def test_cdn_to_cdn_redirect_followed(self):
        hops = {"https://scontent-a.cdninstagram.com/v.mp4": self.Resp(302, "https://scontent-b.cdninstagram.com/v.mp4"),
                "https://scontent-b.cdninstagram.com/v.mp4": self.Resp(200)}
        with tempfile.TemporaryDirectory() as d, mock.patch("requests.get", lambda u, **k: hops[u]):
            files = fetchers.download_cdn(["https://scontent-a.cdninstagram.com/v.mp4"], Path(d), "video/mp4", 10)
            self.assertEqual(files[0].path.read_bytes(), b"video")

    def test_redirect_off_cdn_refused(self):
        hops = {"https://scontent-a.cdninstagram.com/v.mp4": self.Resp(302, "https://evil.example.com/v.mp4")}
        with tempfile.TemporaryDirectory() as d, mock.patch("requests.get", lambda u, **k: hops[u]):
            with self.assertRaises(fetchers.FetchError):
                fetchers.download_cdn(["https://scontent-a.cdninstagram.com/v.mp4"], Path(d), "video/mp4", 10)


    def _flaky(self, failures, exc=None):
        calls = {"n": 0}

        def get(u, **k):
            calls["n"] += 1
            if calls["n"] <= failures:
                if exc is None:
                    return self.Resp(503)
                raise exc
            return self.Resp(200)
        return get, calls

    def test_dropped_connection_is_tried_again(self):
        import requests
        get, calls = self._flaky(2, requests.ConnectionError("reset"))
        with tempfile.TemporaryDirectory() as d, mock.patch("requests.get", get), mock.patch("time.sleep") as slept:
            files = fetchers.download_cdn(["https://scontent-a.cdninstagram.com/v.mp4"], Path(d), "video/mp4", 10)
            self.assertEqual(files[0].path.read_bytes(), b"video")
        self.assertEqual(calls["n"], 3)
        self.assertEqual(slept.call_count, 2)

    def test_server_error_is_tried_again(self):
        get, calls = self._flaky(1)
        with tempfile.TemporaryDirectory() as d, mock.patch("requests.get", get), mock.patch("time.sleep"):
            fetchers.download_cdn(["https://scontent-a.cdninstagram.com/v.mp4"], Path(d), "video/mp4", 10)
        self.assertEqual(calls["n"], 2)

    def test_gives_up_after_three_tries(self):
        import requests
        get, calls = self._flaky(99, requests.Timeout("slow"))
        with tempfile.TemporaryDirectory() as d, mock.patch("requests.get", get), mock.patch("time.sleep"):
            with self.assertRaises(fetchers.FetchError) as cm:
                fetchers.download_cdn(["https://scontent-a.cdninstagram.com/v.mp4"], Path(d), "video/mp4", 10)
        self.assertEqual(calls["n"], 3)
        self.assertIn("after 3 tries: Timeout", str(cm.exception))
        self.assertIn("Media download failed", str(cm.exception))

    def test_refused_access_is_not_tried_again(self):
        calls = {"n": 0}

        def get(u, **k):
            calls["n"] += 1
            return self.Resp(403)
        with tempfile.TemporaryDirectory() as d, mock.patch("requests.get", get), mock.patch("time.sleep"):
            with self.assertRaises(fetchers.Blocked):
                fetchers.download_cdn(["https://scontent-a.cdninstagram.com/v.mp4"], Path(d), "video/mp4", 10)
        self.assertEqual(calls["n"], 1)


class SiteChecks(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_check_site_accepts_new_fields(self):
        with tempfile.TemporaryDirectory() as d:
            recs = [record(IG, deleted="2026-12-01"), record("https://www.tiktok.com/@a/video/7300000000000000001"),
                    {**record(SITE), "servings": "4", "image": "https://example.com/a.jpg"}]
            (Path(d) / "recipes.json").write_text(json.dumps(recs))
            (Path(d) / "history.json").write_text(json.dumps([{"at": "x", "status": "completed"}]))
            r = subprocess.run(["node", str(ROOT / "scripts/check-site.mjs"), str(ROOT / "index.html"), str(Path(d) / "recipes.json")],
                               capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stdout)
            self.assertIn("history.json: valid JSON, 1 entries", r.stdout)

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_check_site_refuses_bad_url(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "recipes.json").write_text(json.dumps([record("ftp://x.example.com/a")]))
            r = subprocess.run(["node", str(ROOT / "scripts/check-site.mjs"), str(ROOT / "index.html"), str(Path(d) / "recipes.json")],
                               capture_output=True, text=True)
            self.assertEqual(r.returncode, 1)

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_check_site_refuses_bad_history_entries(self):
        good = {"at": "2026-12-16T10:00:00+00:00", "status": "completed", "issue": 12, "url": IG,
                "link_used": SITE, "name": "Chili Oil"}
        bad = [{**good, "link_used": "javascript:alert(1)"}, {**good, "name": ["x"]}, {**good, "issue": "12"},
               {**good, "duplicate_of": "data:text/html,x"}, {"status": "failed"}]
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "recipes.json").write_text(json.dumps([record(IG)]))
            for entry, ok in [(good, True)] + [(b, False) for b in bad]:
                (Path(d) / "history.json").write_text(json.dumps([entry]))
                r = subprocess.run(["node", str(ROOT / "scripts/check-site.mjs"), str(ROOT / "index.html"),
                                    str(Path(d) / "recipes.json")], capture_output=True, text=True)
                self.assertEqual(r.returncode, 0 if ok else 1, (entry, r.stdout))


if __name__ == "__main__":
    unittest.main()


class CuisineCheck(unittest.TestCase):
    """--reclassify: a report only. Never writes recipes.json or anything else."""

    def library(self):
        from .helpers import record
        recs = []
        for i in range(5):
            for j, c in enumerate(("Asian", "Asian Fusion", "Fusion", "Various", "Italian")):
                r = record(f"https://www.instagram.com/p/C{j}{i:08d}/", name=f"{c} dish {i}")
                r["cuisine"] = c
                recs.append(r)
        recs[0]["deleted"] = "2026-12-01"  # deleted recipes are never checked
        return recs

    def test_pick_takes_each_broad_value_in_turn(self):
        from recipebot import reclassify
        recs = self.library()
        got = reclassify.pick(recs, 6)
        self.assertEqual([r["cuisine"] for r in got], ["Asian", "Asian Fusion", "Fusion", "Various", "Asian", "Asian Fusion"])
        self.assertTrue(all(not r.get("deleted") for r in got))
        self.assertEqual([r["url"] for r in got], [r["url"] for r in reclassify.pick(recs, 6)], "same order every run")
        self.assertEqual(len(reclassify.pick(recs, 100)), 19, "4 broad values x 5, one deleted")

    def test_run_reports_and_writes_nothing(self):
        import os
        import tempfile
        from recipebot import reclassify

        answers = {"Asian": "thai", "Asian Fusion": "Asian Fusion", "Fusion": "Korean", "Various": "Various"}
        FakeG = self.fake_gemini(answers)
        recs = self.library()
        with tempfile.TemporaryDirectory() as tmp:
            summary = os.path.join(tmp, "summary.md")
            with mock.patch.object(store, "load", lambda *a: [dict(r) for r in recs]), \
                    mock.patch.object(store, "write_atomic", side_effect=AssertionError("must not write")), \
                    mock.patch.object(store, "publish", side_effect=AssertionError("must not publish")), \
                    mock.patch.object(reclassify, "Gemini", FakeG), \
                    mock.patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": summary}), \
                    mock.patch("sys.stdout", new_callable=io.StringIO), mock.patch("sys.stderr", new_callable=io.StringIO):
                out = reclassify.run(cfg(), 8)
            text = open(summary, encoding="utf-8").read()
        self.assertEqual((out["checked"], out["would_change"], out["calls"], out["saved"]), (8, 4, 8, 0))
        self.assertAlmostEqual(out["gemini_usd"], 0.0045, places=4)
        self.assertIn("report only: nothing was changed", text)
        self.assertIn("| Asian | **Thai** |", text)
        self.assertIn("| Fusion | **Korean** |", text)
        self.assertIn("| Various | Various |", text)
        self.assertIn("4 would change, 4 stay.", text)

    @staticmethod
    def fake_gemini(answers):
        from .helpers import ex

        class FakeG:
            def __init__(self, cfg, deadline=None):
                self.tokens = {"in": 0, "out": 0, "calls": 0}
                self.model = "fake-model"

            def start_item(self):
                pass

            def reclassify(self, recipe, cuisines):
                self.tokens = {"in": self.tokens["in"] + 1000, "out": self.tokens["out"] + 100,
                               "calls": self.tokens["calls"] + 1}
                return ex(cuisine=answers[recipe["cuisine"]])

            def cost_usd(self):
                return self.tokens["in"] * 0.375 / 1e6 + self.tokens["out"] * 1.875 / 1e6

        return FakeG

    def test_apply_saves_only_specific_cuisines_and_nothing_else(self):
        import os
        import tempfile
        from recipebot import reclassify

        answers = {"Asian": "Thai", "Asian Fusion": "Fusion", "Fusion": "Korean", "Various": "Various"}
        recs = self.library()
        recs[6]["cuisine"] = "Asian Fusion"  # stays broad
        calls = []

        def fake_publish(new, updates, **kw):
            calls.append(kw.get("message"))
            lib = [dict(r) for r in recs]
            # One recipe was edited on the site while the check ran: its update must refuse.
            edited = next(r for r in lib if r["url"] == updates[0].url)
            edited["cuisine"] = "Chinese"
            merged, applied, errors = store.apply_updates(lib, updates)
            recs[:] = merged
            return store.Published(pushed=True, applied=applied, errors=errors)

        with tempfile.TemporaryDirectory() as tmp:
            summary = os.path.join(tmp, "summary.md")
            with mock.patch.object(store, "load", lambda *a: [dict(r) for r in recs]), \
                    mock.patch.object(store, "publish", fake_publish), \
                    mock.patch.object(reclassify, "Gemini", self.fake_gemini(answers)), \
                    mock.patch.object(reclassify, "SAVE_EVERY", 2), \
                    mock.patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": summary}), \
                    mock.patch("sys.stdout", new_callable=io.StringIO), mock.patch("sys.stderr", new_callable=io.StringIO):
                before = [dict(r) for r in recs]
                out = reclassify.run(cfg(), 100, apply=True)
            text = open(summary, encoding="utf-8").read()
        # Asian (4 active) -> Thai and Fusion (5) -> Korean: 9 changes, saved 2 at a time.
        self.assertEqual(out["would_change"], 9)
        self.assertEqual(len(calls), 5)
        self.assertEqual(out["saved"], 9 - 5, "the recipe edited meanwhile is left alone, once per batch")
        changed = {r["url"]: r for r in recs}
        for old in before:
            new = changed[old["url"]]
            diff = {k for k in old if old[k] != new[k]}
            self.assertLessEqual(diff, {"cuisine"}, "only the cuisine field may change")
            if old["cuisine"] == "Asian Fusion":
                self.assertIn(new["cuisine"], ("Asian Fusion", "Chinese"), "never one broad value for another")
        self.assertIn("Fusion (not saved: still a broad value)", text)
        self.assertIn("recipes saved with a more specific cuisine", text)
