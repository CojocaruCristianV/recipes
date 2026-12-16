"""Safety checks: web fetching limits, the owner-only queue, comment mentions and secret redaction. No network."""
from __future__ import annotations

import itertools
import unittest
from unittest import mock

from recipebot import gh as ghmod
from recipebot import web
from recipebot.processor import sanitize

PUBLIC = "http://93.184.216.34/recipe"  # an IP literal: check_public needs no DNS lookup


class _Resp:
    def __init__(self, status=200, headers=None, chunks=(b"<html>ok</html>",), url=PUBLIC):
        self.status_code = status
        self.headers = headers or {"Content-Type": "text/html; charset=utf-8"}
        self._chunks = chunks
        self.encoding = "utf-8"
        self.url = url
        self.fetched = 0

    def iter_content(self, size):
        for c in self._chunks:
            self.fetched += 1
            yield c

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _session(*responses):
    s = mock.Mock()
    s.get.side_effect = list(responses)
    return s


WCFG = {"timeout_s": 5, "page_s": 30, "max_page_mb": 1}


class FetchDirect(unittest.TestCase):
    def test_plain_page(self):
        page = web.fetch_direct(PUBLIC, WCFG, _session(_Resp()))
        self.assertEqual(page.text, "<html>ok</html>")
        self.assertEqual(page.via, "direct")

    def test_redirect_to_a_private_address_is_refused(self):
        sess = _session(_Resp(302, {"Location": "http://127.0.0.1/admin"}))
        with self.assertRaises(web.WebError) as cm:
            web.fetch_direct(PUBLIC, WCFG, sess)
        self.assertIn("not a public host", str(cm.exception))
        self.assertEqual(sess.get.call_count, 1)  # the private address was never requested

    def test_redirect_to_another_scheme_is_refused(self):
        sess = _session(_Resp(301, {"Location": "file:///etc/passwd"}))
        with self.assertRaises(web.WebError):
            web.fetch_direct(PUBLIC, WCFG, sess)
        self.assertEqual(sess.get.call_count, 1)

    def test_redirects_are_not_followed_by_requests_itself(self):
        sess = _session(_Resp())
        web.fetch_direct(PUBLIC, WCFG, sess)
        self.assertIs(sess.get.call_args.kwargs["allow_redirects"], False)

    def test_too_many_redirects(self):
        loop = [_Resp(302, {"Location": PUBLIC}) for _ in range(6)]
        with self.assertRaises(web.WebError) as cm:
            web.fetch_direct(PUBLIC, WCFG, _session(*loop))
        self.assertIn("too many redirects", str(cm.exception))

    def test_big_page_is_cut_at_the_size_limit(self):
        chunk = b"a" * (64 * 1024)
        resp = _Resp(chunks=[chunk] * 100)  # 6.4 MB offered, 1 MB allowed
        page = web.fetch_direct(PUBLIC, WCFG, _session(resp))
        self.assertLessEqual(len(page.text), 1024 * 1024 + 64 * 1024)
        self.assertLess(resp.fetched, 100)

    def test_binary_content_is_refused(self):
        resp = _Resp(headers={"Content-Type": "video/mp4"})
        with self.assertRaises(web.WebError):
            web.fetch_direct(PUBLIC, WCFG, _session(resp))

    def test_slow_page_stops_at_page_s(self):
        # Every read arrives in time (no read timeout), but the page as a whole takes too long.
        clock = itertools.count(0, 4)  # 4 s pass between every check
        resp = _Resp(chunks=[b"x"] * 1000)
        with mock.patch.object(web.time, "monotonic", side_effect=lambda: next(clock)):
            with self.assertRaises(web.WebError) as cm:
                web.fetch_direct(PUBLIC, WCFG, _session(resp))
        self.assertIn("too slow", str(cm.exception))
        self.assertLess(resp.fetched, 20)

    def test_slow_page_is_not_sent_to_apify(self):
        """A slow page is a plain failure, not "blocked": no paid fallback for it."""
        clock = itertools.count(0, 4)
        with mock.patch.object(web.time, "monotonic", side_effect=lambda: next(clock)):
            with self.assertRaises(web.WebError) as cm:
                web.fetch_direct(PUBLIC, WCFG, _session(_Resp(chunks=[b"x"] * 1000)))
        self.assertNotIsInstance(cm.exception, web.Blocked)


def _gh(owner="Owner"):
    with mock.patch.dict("os.environ", {"GITHUB_REPOSITORY": "Owner/recipes", "GITHUB_REPOSITORY_OWNER": owner,
                                         "GITHUB_TOKEN": "x"}):
        return ghmod.GitHub()


def _issue(n, login, labels=(), pr=False):
    it = {"number": n, "user": {"login": login}, "labels": [{"name": lb} for lb in labels]}
    if pr:
        it["pull_request"] = {"url": "x"}
    return it


class OwnerOnlyQueue(unittest.TestCase):
    """Only the repo owner's issues are processed: anyone can open an issue on a public repo."""

    def test_owner_issue(self):
        g = _gh()
        self.assertTrue(g.is_owner_issue(_issue(1, "owner")))  # logins compare case-insensitively
        self.assertFalse(g.is_owner_issue(_issue(2, "someone-else")))
        self.assertFalse(g.is_owner_issue(_issue(3, "Owner", pr=True)))
        self.assertFalse(g.is_owner_issue({"number": 4}))

    def test_queue_skips_other_peoples_issues_and_pull_requests(self):
        g = _gh()
        page = [_issue(5, "Owner", ["queued"]), _issue(6, "stranger", ["queued"]), _issue(7, "Owner", ["queued"], pr=True),
                _issue(8, "Owner", []), _issue(9, "Owner", ["done"]), _issue(4, "Owner", ["retry"])]
        with mock.patch.object(g, "_req", return_value=page):
            got = g.open_issues(["queued", "retry", "processing"], status_labels=["queued", "retry", "processing", "done"])
        self.assertEqual([i["number"] for i in got], [4, 5, 8])  # oldest first; 8 has no status label at all


class Mentions(unittest.TestCase):
    def test_handles_do_not_become_github_mentions(self):
        self.assertEqual(ghmod.no_mentions("by @shredhappens"), "by @\u2060shredhappens")
        self.assertEqual(ghmod.no_mentions("@chef's tip\n@other"), "@\u2060chef's tip\n@\u2060other")
        self.assertEqual(ghmod.no_mentions("x-@y (@z)"), "x-@\u2060y (@\u2060z)")

    def test_links_and_email_addresses_are_unchanged(self):
        for text in ("https://www.tiktok.com/@user/video/7300000000000000001", "write to me@example.com", "@ 5 min"):
            self.assertEqual(ghmod.no_mentions(text), text)

    def test_every_comment_goes_through_it(self):
        g = _gh()
        with mock.patch.object(g, "_req") as req:
            g.comment(12, "### Chili Oil\n\nOriginal: https://www.instagram.com/p/ABCDE12345/ by @creator")
        body = req.call_args.kwargs["json"]["body"]
        self.assertIn("by @\u2060creator", body)
        self.assertIn("https://www.instagram.com/p/ABCDE12345/", body)


class Redaction(unittest.TestCase):
    """Errors end up in issue comments and the public history.json, so keys must never appear in them."""

    def test_keys_and_tokens_are_redacted(self):
        secrets = ["apify_api_" + "A" * 30, "AIza" + "b" * 35, "ghp_" + "c" * 36, "github_pat_" + "d" * 40]
        for sec in secrets:
            out = sanitize(f"HTTPError: 401 for https://api.example.com/x?token={sec} ({sec})")
            self.assertNotIn(sec, out)
            self.assertIn("[redacted]", out)

    def test_signed_media_links_lose_their_signature(self):
        out = sanitize("ConnectionError: https://scontent.cdninstagram.com/v/t51/x.mp4?oh=1&sig=SECRETSIG&oe=2")
        self.assertNotIn("SECRETSIG", out)

    def test_long_errors_are_cut(self):
        self.assertEqual(len(sanitize("x" * 1000)), 300)


if __name__ == "__main__":
    unittest.main()
