"""Safety checks: web fetching limits, the owner-only queue and secret redaction. No network."""
from __future__ import annotations

import itertools
import unittest
from unittest import mock

from recipebot import web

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


if __name__ == "__main__":
    unittest.main()
