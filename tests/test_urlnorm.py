"""URL normalization, comparison keys, short links and the site id (same as index.html)."""
from __future__ import annotations

import json
import shutil
import subprocess
import unittest
from pathlib import Path
from unittest import mock

from recipebot import urlnorm

ROOT = Path(__file__).resolve().parent.parent


class Normalize(unittest.TestCase):
    def test_platforms(self):
        self.assertEqual(urlnorm.platform("https://www.instagram.com/p/ABCDE/"), "instagram")
        self.assertEqual(urlnorm.platform("https://vm.tiktok.com/ZMabc/"), "tiktok")
        self.assertEqual(urlnorm.platform("https://example.com/x"), "web")
        with self.assertRaises(urlnorm.InvalidUrl):
            urlnorm.platform("javascript:alert(1)")

    def test_instagram_forms(self):
        for u in ("https://www.instagram.com/reel/ABCDE12345/?igsh=1", "https://instagram.com/reels/ABCDE12345",
                  "https://www.instagram.com/cook/p/ABCDE12345/", "https://www.instagram.com/tv/ABCDE12345/?utm_source=ig"):
            self.assertEqual(urlnorm.canonical(u), "https://www.instagram.com/p/ABCDE12345/")

    def test_tiktok_forms(self):
        self.assertEqual(urlnorm.canonical("https://www.tiktok.com/@a.b/video/7300000000000000001?is_from_webapp=1"),
                         "https://www.tiktok.com/@a.b/video/7300000000000000001")
        self.assertEqual(urlnorm.canonical("https://m.tiktok.com/v/7300000000000000001.html"),
                         "https://www.tiktok.com/@/video/7300000000000000001")
        self.assertEqual(urlnorm.key("https://www.tiktok.com/@x/video/7300000000000000001"),
                         urlnorm.key("https://m.tiktok.com/v/7300000000000000001.html"))
        with self.assertRaises(urlnorm.Unsupported):
            urlnorm.canonical("https://vm.tiktok.com/ZMabc/")

    def test_web_tracking_removed_and_sorted(self):
        c = urlnorm.canonical("https://Example.COM//recipes/cake/?utm_source=ig&b=2&fbclid=x&a=1#comments")
        self.assertEqual(c, "https://example.com/recipes/cake/?a=1&b=2")

    def test_equivalent_web_keys(self):
        a = urlnorm.key("https://www.example.com/cake/?utm_medium=x")
        b = urlnorm.key("http://example.com/cake")
        self.assertEqual(a, b)
        self.assertNotEqual(a, urlnorm.key("https://example.com/cake?page=2"))

    def test_meaningful_params_kept(self):
        self.assertIn("p=123", urlnorm.canonical("https://example.com/?p=123&utm_source=x"))

    def test_extract_urls_prefers_social(self):
        text = "see https://blog.example.com/x and https://www.instagram.com/reel/ABCDE12345/?igsh=1."
        self.assertEqual(urlnorm.first_url(text), "https://www.instagram.com/reel/ABCDE12345/?igsh=1")
        self.assertEqual(urlnorm.extract_urls("(https://a.example.com/x)."), ["https://a.example.com/x"])

    def test_short_links(self):
        self.assertTrue(urlnorm.is_short("https://bit.ly/abc"))
        self.assertTrue(urlnorm.is_short("https://tr.ee/abc"))
        self.assertTrue(urlnorm.is_short("https://www.instagram.com/share/BAUnx7IM87"))
        self.assertFalse(urlnorm.is_short("https://example.com/abc"))

    def test_resolve_short_link(self):
        with mock.patch.object(urlnorm, "follow", lambda u, timeout=15: "https://example.com/cake?utm_source=bitly"):
            self.assertEqual(urlnorm.resolve("https://bit.ly/abc"), "https://example.com/cake")

    def test_resolve_short_link_failure(self):
        with mock.patch.object(urlnorm, "follow", lambda u, timeout=15: u):
            with self.assertRaises(urlnorm.InvalidUrl):
                urlnorm.resolve("https://bit.ly/abc")

    def test_follow_checks_every_hop(self):
        class R:
            def __init__(self, code, loc=None):
                self.status_code, self.headers = code, ({"Location": loc} if loc else {})

            def close(self):
                pass

        hops = {"https://bit.ly/a": R(301, "http://127.0.0.1/admin")}
        sess = mock.Mock()
        sess.request.side_effect = lambda m, u, **k: hops[u]
        urlnorm._RESOLVE_CACHE.clear()
        with mock.patch.object(urlnorm, "check_public", side_effect=lambda u: (_ for _ in ()).throw(
                urlnorm.InvalidUrl("private")) if "127.0.0.1" in u else None):
            with self.assertRaises(urlnorm.InvalidUrl):
                urlnorm.follow("https://bit.ly/a", session=sess)

    def test_private_hosts_refused(self):
        with self.assertRaises(urlnorm.InvalidUrl):
            urlnorm.check_public("http://localhost/x")
        with self.assertRaises(urlnorm.InvalidUrl):
            urlnorm.check_public("https://example.com:8443/x")


class SiteIds(unittest.TestCase):
    SAMPLES = [
        "https://www.instagram.com/p/DgpayA-N6-1/",
        "https://www.tiktok.com/@spice.cook/video/7300000000000000001",
        "https://www.tiktok.com/@/video/7300000000000000001",
        "https://cooking.example.com/crispy-chili-oil/",
        "https://www.example.com/r/café-au-lait?a=1&b=2",
        "http://example.org/",
    ]

    def test_ids(self):
        self.assertEqual(urlnorm.recipe_id(self.SAMPLES[0]), "DgpayA-N6-1")
        self.assertEqual(urlnorm.recipe_id(self.SAMPLES[1]), "tt7300000000000000001")
        self.assertEqual(urlnorm.recipe_id(self.SAMPLES[1]), urlnorm.recipe_id(self.SAMPLES[2]))
        self.assertTrue(urlnorm.recipe_id(self.SAMPLES[3]).startswith("w"))

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_same_ids_as_the_website(self):
        """index.html computes the same ids (recipeId), so links from issue comments open the recipe."""
        html = (ROOT / "index.html").read_text(encoding="utf-8")
        start = html.index("  const igCode = ")
        end = html.index("    return \"w\" + h.toString(36);\n  }", start) + len("    return \"w\" + h.toString(36);\n  }")
        js = html[start:end] + "\nconsole.log(JSON.stringify(" + json.dumps(self.SAMPLES) + ".map(recipeId)));"
        out = subprocess.run(["node", "-e", js], capture_output=True, text=True, check=True).stdout
        self.assertEqual(json.loads(out), [urlnorm.recipe_id(u) for u in self.SAMPLES])


if __name__ == "__main__":
    unittest.main()
