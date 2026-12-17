"""covers.py: crop maths, downloads, picking, preview and apply runs (no network, no Gemini)."""
from __future__ import annotations

import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from PIL import Image

from recipebot import covers, store
from recipebot.models import CoverCheck, Recipe

from .helpers import cfg, record


def jpeg(w: int, h: int, colour=(200, 120, 40)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (w, h), colour).save(buf, "JPEG")
    return buf.getvalue()


class CropBox(unittest.TestCase):
    def aspect(self, b):
        return (b[2] - b[0]) / (b[3] - b[1])

    def test_no_box_takes_the_middle_at_full_width(self):
        b = covers.crop_box(1080, 1920, None)
        self.assertEqual((b[0], b[2]), (0, 1080))
        self.assertAlmostEqual(self.aspect(b), 4 / 3, places=2)
        self.assertAlmostEqual((b[1] + b[3]) / 2, 960, delta=1)

    def test_centred_on_the_food_and_inside_the_photo(self):
        # Food in the lower left quarter of a tall photo.
        b = covers.crop_box(1080, 1920, [600, 100, 800, 400])
        self.assertTrue(0 <= b[0] < b[2] <= 1080 and 0 <= b[1] < b[3] <= 1920)
        self.assertAlmostEqual(self.aspect(b), 4 / 3, places=2)
        self.assertLessEqual(b[1], 0.6 * 1920)
        self.assertGreaterEqual(b[3], 0.8 * 1920)
        self.assertGreaterEqual(b[2] - b[0], 1080 * covers.MIN_SHARE - 1, "never zooms in too far")

    def test_food_box_near_the_edge_is_shifted_back_inside(self):
        b = covers.crop_box(1080, 1920, [0, 900, 100, 1000])
        self.assertEqual(b[2], 1080)
        self.assertEqual(b[1], 0)

    def test_wide_photo(self):
        b = covers.crop_box(1600, 900, [100, 100, 900, 900])
        self.assertTrue(b[3] - b[1] <= 900 and b[2] - b[0] <= 1600)
        self.assertAlmostEqual(self.aspect(b), 4 / 3, places=2)

    def test_bad_boxes_fall_back_to_the_middle(self):
        for box in ([500, 500, 400, 400], [1, 2, 3], [-50, -50, 2000, 2000]):
            b = covers.crop_box(1080, 1920, box)
            self.assertTrue(0 <= b[0] < b[2] <= 1080 and 0 <= b[1] < b[3] <= 1920, box)

    def test_make_cover_is_a_small_4_by_3_jpeg(self):
        out = covers.make_cover(jpeg(1080, 1920), [400, 0, 800, 1000])
        with Image.open(io.BytesIO(out)) as im:
            self.assertEqual((im.format, im.size), ("JPEG", (covers.COVER_W, covers.COVER_H)))
        close = covers.make_cover(jpeg(1080, 1920), [600, 100, 800, 400])
        with Image.open(io.BytesIO(close)) as im:
            self.assertLessEqual(im.width, covers.COVER_W, "a close crop is never enlarged")
            self.assertAlmostEqual(im.width / im.height, 4 / 3, places=1)
        small = covers.make_cover(jpeg(320, 568), None)
        with Image.open(io.BytesIO(small)) as im:
            self.assertEqual(im.size, (320, 240), "a small photo is not enlarged")


class FakeResponse:
    def __init__(self, url, status=200, ctype="image/jpeg", body=b"x"):
        self.url, self.status_code, self.headers, self.body = url, status, {"Content-Type": ctype}, body

    def iter_content(self, n):
        yield self.body

    def close(self):
        pass


class Download(unittest.TestCase):
    def session(self, resp):
        s = mock.Mock()
        s.get.return_value = resp
        return s

    def test_photo_from_instagram_image_server(self):
        s = self.session(FakeResponse("https://scontent-iad3-1.cdninstagram.com/v/a.jpg", body=b"img"))
        self.assertEqual(covers.download("ABCDEF", "m", s), b"img")
        url = s.get.call_args[0][0]
        self.assertEqual(url, "https://www.instagram.com/p/ABCDEF/media/?size=m")

    def test_login_page_is_refused(self):
        s = self.session(FakeResponse("https://www.instagram.com/accounts/login/?next=x", ctype="text/html"))
        with self.assertRaises(covers.Refused) as cm:
            covers.download("ABCDEF", "m", s)
        self.assertIn("login page", str(cm.exception))

    def test_not_an_image(self):
        s = self.session(FakeResponse("https://scontent.cdninstagram.com/x", ctype="text/html"))
        with self.assertRaises(covers.CoverError):
            covers.download("ABCDEF", "m", s)

    def test_too_large(self):
        s = self.session(FakeResponse("https://scontent.cdninstagram.com/x", body=b"x" * (covers.MAX_BYTES + 1)))
        with self.assertRaises(covers.CoverError):
            covers.download("ABCDEF", "m", s)


IG = "https://www.instagram.com/p/{}/"


def library():
    recs = [record(IG.format(f"CODE{i:04d}"), name=f"Dish {i}") for i in range(6)]
    recs[1]["image"] = "https://example.com/photo.jpg"  # from a web page: kept
    recs[2]["deleted"] = "2026-12-01"
    recs.append(record("https://example.com/recipe", name="Web dish"))
    return recs


class FakeG:
    answers: dict = {}

    def __init__(self, cfg, deadline=None):
        self.tokens = {"in": 0, "out": 0, "calls": 0}
        self.model = "fake-model"

    def start_item(self):
        pass

    def locate_food(self, image, name):
        self.tokens = {"in": self.tokens["in"] + 400, "out": self.tokens["out"] + 40, "calls": self.tokens["calls"] + 1}
        food = self.answers.get(name, True)
        return CoverCheck(food_visible=food, reason="bowl of food" if food else "creator's face",
                          box=[300, 200, 700, 800] if food else [0, 0, 1000, 1000])

    def cost_usd(self):
        return self.tokens["in"] * 0.375 / 1e6 + self.tokens["out"] * 1.875 / 1e6


class Run(unittest.TestCase):
    def test_pick_only_instagram_without_photo(self):
        got = covers.pick(library(), 10)
        self.assertEqual([r["name"] for r in got], ["Dish 0", "Dish 3", "Dish 4", "Dish 5"])
        self.assertEqual([r["name"] for r in covers.pick(library(), 10, ["CODE0004"])], ["Dish 4"])

    def test_pick_recent_only(self):
        recs = library()
        for i, r in enumerate(recs):
            r["added"] = f"2026-12-{10 + i:02d}"
        got = covers.pick(recs, 10, since="2026-12-14")
        self.assertEqual([r["name"] for r in got], ["Dish 5", "Dish 4"], "newest first, older ones left out")

    def test_nothing_recent_makes_no_gemini_setup(self):
        with mock.patch.object(store, "load", lambda *a: [dict(r) for r in library()]), \
                mock.patch.object(covers, "Gemini", side_effect=AssertionError("no Gemini")):
            out = covers.run(cfg(), 10, apply=True, recent_days=3)
        self.assertEqual(out, {"checked": 0, "saved": 0, "usd": 0.0, "stopped": ""})

    def run_covers(self, recs, apply, fake_download, publish=None, n=10, answers=None):
        FakeG.answers = answers or {}
        with tempfile.TemporaryDirectory() as tmp:
            summary = os.path.join(tmp, "summary.md")
            patches = [mock.patch.object(store, "load", lambda *a: [dict(r) for r in recs]),
                       mock.patch.object(covers, "Gemini", FakeG),
                       mock.patch.object(covers, "download", fake_download),
                       mock.patch.object(covers, "PACE_S", 0),
                       mock.patch.object(covers, "PREVIEW", Path(tmp) / "preview"),
                       mock.patch.object(store, "publish", publish or mock.Mock(side_effect=AssertionError("no publish"))),
                       mock.patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": summary}),
                       mock.patch("sys.stdout", new_callable=io.StringIO),
                       mock.patch("sys.stderr", new_callable=io.StringIO)]
            for p in patches:
                p.start()
            try:
                out = covers.run(cfg(), n, apply=apply)
                preview = sorted(x.name for x in (Path(tmp) / "preview").glob("*")) if not apply else []
            finally:
                for p in reversed(patches):
                    p.stop()
            text = open(summary, encoding="utf-8").read()
        return out, text, preview

    def test_preview_writes_nothing_to_the_library(self):
        def dl(code, size, session=None):
            if code == "CODE0004":
                raise covers.CoverError("network error: Timeout")
            return jpeg(320, 568) if size == "m" else jpeg(1080, 1920)

        out, text, preview = self.run_covers(library(), False, dl, answers={"Dish 3": False})
        self.assertEqual((out["checked"], out["saved"]), (4, 0))
        self.assertIn("preview only: nothing was saved", text)
        self.assertIn("| [Dish 0](https://www.instagram.com/p/CODE0000/) | photo, centred on the food | bowl of food |", text)
        self.assertIn("colour cover (photo kept) | creator's face", text)
        self.assertIn("**failed**: network error: Timeout", text)
        self.assertIn("2 with a photo, 1 keep the colour cover, 1 failed", text)
        self.assertEqual(preview, ["CODE0000.jpg", "CODE0003.jpg", "CODE0005.jpg", "contact-sheet.jpg"])

    def test_one_instagram_request_per_recipe(self):
        calls = []

        def dl(code, size, session=None):
            calls.append((code, size))
            return jpeg(1080, 1920)

        out, text, _ = self.run_covers(library(), False, dl)
        self.assertEqual(len(calls), out["checked"])
        self.assertEqual({size for _, size in calls}, {"l"})

    def test_shrink_for_gemini(self):
        small = covers.shrink(jpeg(1080, 1920))
        with Image.open(io.BytesIO(small)) as im:
            self.assertEqual(im.size, (320, 569))
        with Image.open(io.BytesIO(covers.shrink(jpeg(200, 300)))) as im:
            self.assertEqual(im.size, (200, 300), "never enlarged")
        with self.assertRaises(covers.CoverError):
            covers.shrink(b"not a photo")

    def test_stops_when_instagram_keeps_refusing(self):
        calls = []

        def dl(code, size, session=None):
            calls.append(code)
            raise covers.Refused("Instagram answered HTTP 200 (login page) instead of the photo")

        recs = [record(IG.format(f"CODE{i:04d}"), name=f"Dish {i}") for i in range(8)]
        out, text, _ = self.run_covers(recs, False, dl)
        self.assertEqual(len(calls), covers.REFUSED_STOP)
        self.assertIn("Stopped early: Instagram refused 3 times in a row", text)

    def test_apply_saves_photos_and_only_image_and_cover_fields(self):
        recs = library()
        commits = []

        def fake_publish(new, updates, extra_files=None, message="", **kw):
            commits.append((message, sorted(p.name for p in extra_files)))
            lib = [dict(r) for r in recs]
            # Dish 3 got a photo meanwhile (e.g. read again from its web page): left alone.
            for r in lib:
                if r["name"] == "Dish 3":
                    r["image"] = "https://example.com/other.jpg"
            merged, applied, errors = store.apply_updates(lib, updates)
            recs[:] = merged
            return store.Published(pushed=True, applied=applied, errors=errors)

        before = {r["url"]: dict(r) for r in recs}
        dl = lambda code, size, session=None: jpeg(320, 568) if size == "m" else jpeg(1080, 1920)  # noqa: E731
        with mock.patch.object(covers, "SAVE_EVERY", 2):
            out, text, _ = self.run_covers(recs, True, dl, publish=fake_publish, answers={"Dish 5": False})
        self.assertEqual(out["saved"], 3, "Dish 3 got a photo meanwhile and is left alone")
        self.assertEqual(commits, [("Covers: photos for 2 recipes", ["CODE0000.jpg", "CODE0003.jpg"]),
                                   ("Covers: photos for 2 recipes", ["CODE0004.jpg", "CODE0005.jpg"])])
        after = {r["url"]: r for r in recs}
        for url, old in before.items():
            diff = {k for k in set(old) | set(after[url]) if old.get(k) != after[url].get(k)}
            self.assertLessEqual(diff, {"image", "cover"})
        self.assertEqual(after[IG.format("CODE0000")]["image"], "covers/CODE0000.jpg")
        self.assertEqual(after[IG.format("CODE0000")].get("cover", ""), "")
        self.assertEqual(after[IG.format("CODE0005")]["cover"], "colour", "no food visible: colour cover, photo kept")
        self.assertEqual(after[IG.format("CODE0003")]["image"], "https://example.com/other.jpg")
        for r in recs:
            Recipe.model_validate(r)


class Model(unittest.TestCase):
    def test_image_and_cover_values(self):
        r = record(IG.format("CODE0001"))
        for image in ("", "https://example.com/a.jpg", "covers/CODE0001.jpg", "covers/tt123_a-b.jpg"):
            Recipe.model_validate({**r, "image": image})
        for image in ("covers/../x.jpg", "covers/a.png", "http://example.com/a.jpg", "/covers/a.jpg"):
            with self.assertRaises(Exception, msg=image):
                Recipe.model_validate({**r, "image": image})
        Recipe.model_validate({**r, "cover": "colour"})
        with self.assertRaises(Exception):
            Recipe.model_validate({**r, "cover": "red"})


class Publish(unittest.TestCase):
    def test_binary_extra_file_is_written_as_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "covers" / "x.jpg"
            p.parent.mkdir()
            store.write_bytes_atomic(p, b"\xff\xd8\x00")
            self.assertEqual(p.read_bytes(), b"\xff\xd8\x00")


if __name__ == "__main__":
    unittest.main()


class Prices(unittest.TestCase):
    """Per-model paid-tier prices from config.toml, with Google's 1 January 2027 change."""

    def gemini(self):
        from types import SimpleNamespace as NS

        from recipebot import config
        from recipebot.gemini import Gemini

        g = Gemini.__new__(Gemini)
        g.cfg = config.load()["gemini"]
        g.models = ["gemini-3.8-flash", "gemini-3.5-flash-lite"]
        g._active = 0
        g.tokens = {"in": 0, "out": 0, "calls": 0}
        return g, NS

    def test_config_prices(self):
        g, _ = self.gemini()
        self.assertEqual(g.price("gemini-3.8-flash", "2026-12-17"), (0.75, 3.75))
        self.assertEqual(g.price("gemini-3.8-flash", "2027-01-01"), (1.50, 7.50))
        self.assertEqual(g.price("gemini-3.5-flash-lite", "2027-01-01"), (0.30, 2.50))
        self.assertEqual(g.price("gemini-4-hydrogen", "2026-12-17"), (1.50, 7.50))
        self.assertEqual(g.price("some-new-model", "2026-12-17"), (0.75, 3.75))

    def test_run_cost_uses_the_model_that_answered(self):
        g, NS = self.gemini()
        with mock.patch("time.strftime", return_value="2026-12-17"):
            g._count(NS(usage_metadata=NS(prompt_token_count=1_000_000, candidates_token_count=0, thoughts_token_count=0)))
            g._active = 1
            g._count(NS(usage_metadata=NS(prompt_token_count=1_000_000, candidates_token_count=0, thoughts_token_count=0)))
        self.assertAlmostEqual(g.cost_usd(), 0.75 + 0.30)

    def test_fallbacks_are_different_models(self):
        from recipebot import config

        c = config.load()["gemini"]
        chain = [c["model"], *c["fallback_models"]]
        self.assertEqual(len(chain), len(set(chain)))
        for alias in ("gemini-3.7-flash", "gemini-3.5-flash"):
            self.assertNotIn(alias, chain, "Google routes it to another model in the list")


class CoversModel(unittest.TestCase):
    def test_covers_model_first_then_the_usual_chain(self):
        c = {"gemini": {"model": "gemini-3.8-flash", "fallback_models": ["gemini-4-hydrogen", "gemini-3.5-flash-lite"]},
             "covers": {"model": "gemini-3.5-flash-lite"}}
        g = covers._covers_cfg(c)["gemini"]
        self.assertEqual([g["model"], *g["fallback_models"]], ["gemini-3.5-flash-lite", "gemini-3.8-flash", "gemini-4-hydrogen"])
        self.assertEqual(c["gemini"]["model"], "gemini-3.8-flash", "the shared config is not changed")
