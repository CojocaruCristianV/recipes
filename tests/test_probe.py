"""The probe's free Instagram comments check (no network: requests and yt-dlp are faked)."""
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

from recipebot import probe


class _Resp:
    def __init__(self, status, body):
        self.status_code = status
        self._body = body
        self.headers = {}
        self.text = "" if body is None else str(body)

    def json(self):
        if self._body is None:
            raise ValueError("not json")
        return self._body


def _fake_ytdlp(info=None, error=None):
    class YDL:
        def __init__(self, opts):
            self.opts = opts

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def extract_info(self, url, download=False):
            if error:
                raise error
            return info

    return types.SimpleNamespace(YoutubeDL=YDL)


class InstagramApiReport(unittest.TestCase):
    URL = "https://www.instagram.com/p/DdqWVO6BpwA/"

    def run_report(self, resp, ytdlp):
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(probe, "PROBE_DIR", Path(d)), \
                mock.patch("requests.get", return_value=resp) as get, \
                mock.patch.dict(sys.modules, {"yt_dlp": ytdlp}):
            out = probe.instagram_api_report(self.URL, "DdqWVO6BpwA", "maker")
            saved = (Path(d) / "DdqWVO6BpwA_igapi.json").exists()
        return out, get, saved

    def test_media_id_matches_ytdlp(self):
        self.assertEqual(probe._media_pk("DdqWVO6BpwA"), 3993102235755518976)

    def test_comments_with_pin_flag_are_listed(self):
        body = {"status": "ok", "comments": [
            {"user": {"username": "maker"}, "text": "Ingredients: 1 cup oil, 2 tbsp chili flakes. Heat the oil.",
             "is_pinned": True},
            {"user": {"username": "someone"}, "text": "Chilli oil"},
        ]}
        out, get, saved = self.run_report(_Resp(200, body), _fake_ytdlp(info={"comment_count": 2, "comments": []}))
        self.assertIn("/api/v1/media/3993102235755518976/comments/", get.call_args.args[0])
        self.assertIn("direct: HTTP 200", out)
        self.assertIn("2 comment(s)", out)
        self.assertIn("[0] creator", out)
        self.assertIn("'is_pinned': True", out)
        self.assertIn("text: Ingredients", out)
        self.assertNotIn("someone", out)  # other people's names are never printed
        self.assertTrue(saved)

    def test_login_required_and_ytdlp_failure_are_reported(self):
        out, _, _ = self.run_report(_Resp(401, {"status": "fail", "message": "login_required"}),
                                    _fake_ytdlp(error=RuntimeError("\x1b[0;31mERROR:\x1b[0m login required")))
        self.assertIn("HTTP 401", out)
        self.assertIn("login_required", out)
        self.assertIn("yt-dlp: FAILED RuntimeError: ERROR: login required", out)

    def test_html_answer_is_not_json(self):
        out, _, saved = self.run_report(_Resp(200, None), _fake_ytdlp(info={"comments": None}))
        self.assertIn("not JSON", out)
        self.assertIn("comments returned=None", out)
        self.assertFalse(saved)


if __name__ == "__main__":
    unittest.main()
