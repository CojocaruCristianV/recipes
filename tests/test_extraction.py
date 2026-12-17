"""Recipe extraction: source priority, links before video, TikTok, websites, duplicates, errors."""
from __future__ import annotations

import unittest
from unittest import mock

from recipebot import fetchers
from recipebot.gemini import GeminiBusy, QuotaExceeded

from .helpers import (FakeGemini, FakeWeb, ex, ld_page, post, processor, record, ro_microdata_page, run_one,
                      text_page)

IG = "https://www.instagram.com/reel/ABCDE12345/?igsh=xyz"
IG_CANON = "https://www.instagram.com/p/ABCDE12345/"
SITE = "https://cooking.example.com/crispy-chili-oil/"


class InstagramLinksFirst(unittest.TestCase):
    def test_link_in_caption_skips_video_and_gemini(self):
        g = FakeGemini()
        p = processor(g)
        pst = post(caption=f"Crispy chili oil\nFull recipe: {SITE}")
        with FakeWeb({SITE: ld_page()}) as w:
            out = run_one(p, IG, pst)
        self.assertEqual(out.status, "ok", out.error)
        self.assertEqual(out.source, "website, structured data (caption link)")
        self.assertEqual(pst.calls["download"], 0, "video must not be downloaded")
        self.assertEqual(g.calls, [], "schema.org data with cuisine and type needs no Gemini call")
        self.assertEqual(out.recipe.source, SITE)
        self.assertEqual(out.recipe.url, IG_CANON)
        self.assertEqual(out.recipe.ingredients[0], "1 cup neutral oil")
        self.assertEqual((out.recipe.servings, out.recipe.prep_time, out.recipe.cook_time),
                         ("4 servings", "10 min", "15 min"))
        self.assertEqual(out.recipe.image, "https://example.com/chili.jpg")
        self.assertTrue(out.trace["caption_link"])
        self.assertFalse(out.trace.get("video"))
        self.assertEqual(w.fetched, [SITE])

    def test_link_in_creator_comment(self):
        g = FakeGemini()
        p = processor(g)
        pst = post(caption="Crispy chili oil. Recipe in the comments!", comments=[f"Recipe here: {SITE}"])
        with FakeWeb({SITE: ld_page()}):
            out = run_one(p, IG, pst)
        self.assertEqual(out.status, "ok", out.error)
        self.assertEqual(out.source, "website, structured data (comment link)")
        self.assertEqual(pst.calls["download"], 0)
        self.assertTrue(out.trace["comment_link"])
        self.assertFalse(out.trace["caption_link"])

    def test_links_in_caption_and_comments_caption_wins(self):
        other = "https://other.example.org/chili-oil-recipe/"
        p = processor(FakeGemini())
        pst = post(caption=f"Crispy chili oil {SITE}", comments=[f"also {other}"])
        with FakeWeb({SITE: ld_page(), other: ld_page(name="Chili Oil Deluxe")}) as w:
            out = run_one(p, IG, pst)
        self.assertEqual(out.recipe.source, SITE)
        self.assertEqual(w.fetched[0], SITE)

    def test_link_in_other_persons_comment_needs_matching_dish(self):
        p = processor(FakeGemini())
        spam = "https://spam.example.net/brownies/"
        pst = post(caption="Crispy chili oil", others=[f"try mine {spam}", f"the recipe {SITE}"], media=False)
        with FakeWeb({spam: ld_page(name="Fudgy Brownies"), SITE: ld_page()}):
            out = run_one(p, IG, pst)
        self.assertEqual(out.status, "ok", out.error)
        self.assertEqual(out.recipe.source, SITE)
        self.assertEqual(out.source, "website, structured data (other comment link)")

    def test_no_link_falls_back_to_video(self):
        g = FakeGemini()
        p = processor(g)
        pst = post(caption="Crispy chili oil, so good")
        with FakeWeb({}):
            out = run_one(p, IG, pst)
        self.assertEqual(out.status, "ok", out.error)
        self.assertEqual(out.source, "video")
        self.assertEqual(pst.calls["download"], 1)
        self.assertEqual(g.calls, ["caption", "media"])
        self.assertTrue(out.trace["video"])
        self.assertEqual(out.trace["media_read"], "video")

    def test_full_recipe_in_caption_uses_caption_only(self):
        g = FakeGemini(caption=ex())
        p = processor(g)
        cap = "Chili oil\nIngredients:\n1 cup oil\n2 tbsp chili flakes\n1 tsp salt\nMethod: heat and pour. " + SITE
        pst = post(caption=cap)
        with FakeWeb({SITE: ld_page()}) as w:
            out = run_one(p, IG, pst)
        self.assertEqual(out.source, "caption")
        self.assertEqual(g.calls, ["caption"])
        self.assertEqual(w.fetched, [], "the caption had the recipe, so the link is not fetched")
        self.assertEqual(pst.calls["download"], 0)

    def test_short_link_to_link_page_is_followed(self):
        """Regression (issue 19): tr.ee short links were judged as the recipe page itself."""
        hub = "https://linktr.ee/spicecook"
        p = processor(FakeGemini())
        pst = post(caption="Crispy chili oil. Recipe: https://tr.ee/M8O5mZm1Cl")
        hub_html = f'<html><body><a href="{SITE}">Crispy Chili Oil</a><a href="https://shop.example.com/">Shop</a></body></html>'
        with FakeWeb({hub: hub_html, SITE: ld_page()}, {"https://tr.ee/M8O5mZm1Cl": hub}):
            out = run_one(p, IG, pst)
        self.assertEqual(out.status, "ok", out.error)
        self.assertEqual(out.recipe.source, SITE)
        self.assertEqual(pst.calls["download"], 0)

    def test_bitly_link_is_resolved_not_skipped(self):
        p = processor(FakeGemini())
        pst = post(caption="Crispy chili oil https://bit.ly/abc123")
        with FakeWeb({SITE: ld_page()}, {"https://bit.ly/abc123": SITE}):
            out = run_one(p, IG, pst)
        self.assertEqual(out.recipe.source, SITE)

    def test_paid_page_is_skipped(self):
        p = processor(FakeGemini())
        paid = ld_page(extra={"isAccessibleForFree": "False"})
        pst = post(caption=f"Crispy chili oil {SITE}")
        with FakeWeb({SITE: paid}):
            out = run_one(p, IG, pst)
        self.assertEqual(out.source, "video")

    def test_retry_reuses_work_and_creates_one_recipe(self):
        """Interrupted extraction: the first media download fails, the retry reuses the caption."""
        g = FakeGemini()
        p = processor(g)

        def dl(dest, n):
            if n == 1:
                raise fetchers.FetchError("Media download failed: ConnectionError")
            f = dest / "m.mp4"
            f.write_bytes(b"1")
            return [fetchers.MediaFile(f, "video/mp4")]

        pst = post(caption="Chili oil", download=dl)
        with FakeWeb({}):
            out = run_one(p, IG, pst)
        self.assertEqual(out.status, "ok", out.error)
        self.assertEqual(g.calls.count("caption"), 1)
        self.assertEqual(out.fetch_calls, 1, "the post is fetched once")

    def test_media_failure_reports_clearly(self):
        def dl(dest, n):
            raise fetchers.FetchError("Media download failed: Timeout")

        p = processor(FakeGemini())
        with FakeWeb({}):
            out = run_one(p, IG, post(caption="Chili oil", download=dl))
        self.assertEqual(out.status, "failed")
        self.assertEqual(out.error_kind, "media-failed")
        self.assertIn("could not be downloaded", out.error)

    def test_rate_limit_keeps_item_queued(self):
        p = processor(FakeGemini(caption=QuotaExceeded("daily quota")))
        with FakeWeb({}):
            out = run_one(p, IG, post(caption="Chili oil"))
        self.assertEqual(out.status, "quota")
        self.assertEqual(out.error_kind, "rate-limit")

    def test_busy_gemini_is_temporary(self):
        p = processor(FakeGemini(caption=GeminiBusy("caption", 3, "503")))
        with FakeWeb({}):
            out = run_one(p, IG, post(caption="Chili oil"))
        self.assertEqual(out.status, "busy")
        self.assertEqual(out.error_kind, "temporary")

    def test_blocked_post(self):
        p = processor(FakeGemini())
        out = run_one(p, IG, fetchers.AllBlocked("login required"))
        self.assertEqual(out.status, "blocked")
        self.assertEqual(out.error_kind, "inaccessible")

    def test_no_caption_no_media_no_link(self):
        p = processor(FakeGemini())
        with FakeWeb({}):
            out = run_one(p, IG, post(caption="", media=False))
        self.assertEqual(out.status, "not-recipe")


class AllCommentsBeforeVideo(unittest.TestCase):
    """A recipe in a later (e.g. pinned) comment is not among the few that come with the post. All
    comments are read before the video is used, also when the caption does not mention them."""

    RECIPE_COMMENT = ("Recipe: 1 cup neutral oil, 3 tbsp chili flakes, 1 tsp salt. Heat the oil until hot, "
                      "pour it over the flakes and stir.")

    @staticmethod
    def caption_reader(caption, comments):
        # Gemini finds the recipe only when the recipe comment was sent along.
        if any("chili flakes" in c for c in comments):
            return ex(ingredients=("1 cup neutral oil", "3 tbsp chili flakes", "1 tsp salt"),
                      steps=("Heat the oil until hot.", "Pour it over the flakes and stir."))
        return ex(cap_ing=False, cap_steps=False, ingredients=(), steps=())

    def test_recipe_in_a_later_creator_comment(self):
        g = FakeGemini(caption=self.caption_reader)
        p = processor(g)
        pst = post(caption="Homemade chili oil, so good!", comments=["thanks all"],
                   more=([self.RECIPE_COMMENT], ["Looks great"]))
        with FakeWeb():
            out = run_one(p, IG, pst)
        self.assertEqual(out.status, "ok", out.error)
        self.assertEqual(pst.calls["more_comments"], 1)
        self.assertEqual(pst.calls["download"], 0, "the video must not be used")
        self.assertNotIn("media", g.calls)
        self.assertEqual(out.recipe.ingredients[1], "3 tbsp chili flakes")
        self.assertTrue(out.trace.get("more_comments"))
        self.assertFalse(out.trace.get("video"))

    def test_link_in_a_later_comment(self):
        g = FakeGemini()
        p = processor(g)
        pst = post(caption="Homemade chili oil", more=([f"Full recipe on my blog: {SITE}"], []))
        with FakeWeb({SITE: ld_page()}):
            out = run_one(p, IG, pst)
        self.assertEqual(out.status, "ok", out.error)
        self.assertEqual(out.recipe.source, SITE)
        self.assertEqual(pst.calls["download"], 0)
        self.assertTrue(out.trace["comment_link"])

    def test_video_only_after_all_comments(self):
        g = FakeGemini(caption=self.caption_reader)
        p = processor(g)
        pst = post(caption="Homemade chili oil", more=(["so tasty"], ["yum"]))
        with FakeWeb():
            out = run_one(p, IG, pst)
        self.assertEqual(out.status, "ok", out.error)
        self.assertEqual(pst.calls["more_comments"], 1)
        self.assertEqual(pst.calls["download"], 1)
        self.assertTrue(out.trace.get("video"))

    def test_comments_fetched_once_when_caption_points_to_them(self):
        g = FakeGemini(caption=self.caption_reader)
        p = processor(g)
        pst = post(caption="Chili oil! Recipe in the comments", more=([self.RECIPE_COMMENT], []))
        with FakeWeb():
            out = run_one(p, IG, pst)
        self.assertEqual(out.status, "ok", out.error)
        self.assertEqual(pst.calls["more_comments"], 1)
        self.assertEqual(g.calls.count("caption"), 1, "found on the first pass, no second caption call")
        self.assertEqual(pst.calls["download"], 0)

    def test_no_new_comments_means_no_second_caption_call(self):
        g = FakeGemini()
        p = processor(g)
        pst = post(caption="Homemade chili oil", comments=["nice"], more=(["nice"], []))
        with FakeWeb():
            out = run_one(p, IG, pst)
        self.assertEqual(out.status, "ok", out.error)
        self.assertEqual(g.calls.count("caption"), 1)
        self.assertEqual(pst.calls["download"], 1)


class TikTok(unittest.TestCase):
    TT = "https://www.tiktok.com/@spice.cook/video/7300000000000000001?is_from_webapp=1&sender_device=pc"

    def test_link_in_description(self):
        p = processor(FakeGemini())
        pst = post(url=self.TT, caption=f"Crispy chili oil 🔥 recipe {SITE} #food", platform="tiktok", author="spice.cook")
        with FakeWeb({SITE: ld_page()}):
            out = run_one(p, self.TT, pst)
        self.assertEqual(out.status, "ok", out.error)
        self.assertEqual(out.recipe.url, "https://www.tiktok.com/@spice.cook/video/7300000000000000001")
        self.assertEqual(out.recipe.author, "spice.cook")
        self.assertEqual(pst.calls["download"], 0)

    def test_without_link_uses_video(self):
        g = FakeGemini()
        p = processor(g)
        pst = post(url=self.TT, caption="Chili oil #fyp", platform="tiktok", author="spice.cook")
        with FakeWeb({}):
            out = run_one(p, self.TT, pst)
        self.assertEqual(out.source, "video")
        self.assertEqual(pst.calls["download"], 1)

    def test_username_filled_in_when_link_had_none(self):
        p = processor(FakeGemini())
        url = "https://m.tiktok.com/v/7300000000000000002.html"
        pst = post(url=url, caption="Chili oil", platform="tiktok", author="spice.cook")
        with FakeWeb({}):
            out = run_one(p, url, pst)
        self.assertEqual(out.recipe.url, "https://www.tiktok.com/@spice.cook/video/7300000000000000002")


class Websites(unittest.TestCase):
    def test_structured_data(self):
        g = FakeGemini()
        p = processor(g)
        with FakeWeb({SITE: ld_page()}):
            out = run_one(p, SITE + "?utm_source=ig&fbclid=1")
        self.assertEqual(out.status, "ok", out.error)
        self.assertEqual(out.recipe.url, SITE)
        self.assertEqual(out.recipe.source, SITE)
        self.assertEqual(out.recipe.name, "Crispy Chili Oil")
        self.assertEqual(out.recipe.cuisine, "Chinese")
        self.assertEqual(out.recipe.time, "25 min")
        self.assertEqual(out.fetch_calls, 0)
        self.assertEqual(g.calls, [])
        self.assertEqual(out.source, "website, structured data")

    def test_without_structured_data_uses_page_text(self):
        g = FakeGemini(web_=ex(name="Plum Cake", ingredients=("200 g flour",), steps=("Bake.",)))
        p = processor(g)
        url = "https://blog.example.com/plum-cake"
        with FakeWeb({url: text_page()}):
            out = run_one(p, url)
        self.assertEqual(out.status, "ok", out.error)
        self.assertEqual(g.calls, ["web"])
        self.assertEqual(out.source, "website, page text")

    def test_romanian_microdata_page_is_read_and_translated(self):
        # An older WordPress recipe card (EasyRecipe): schema.org microdata, no JSON-LD, Romanian.
        # It used to go through the page-text route; now its data is read and translated in one call.
        g = FakeGemini()
        url = "https://blog.example.ro/2019/08/biscuiti.html"
        with FakeWeb({url: ro_microdata_page()}):
            out = run_one(processor(g), url)
        self.assertEqual(out.status, "ok", out.error)
        self.assertEqual(g.calls, ["translation"], "one call translates and picks cuisine and type")
        self.assertEqual(out.source, "website, structured data, translated")
        self.assertEqual(g.translated[0][1][:2], ["120 gr unt moale", "75 gr zahar brun"])
        self.assertEqual(len(g.translated[0][2]), 3)
        self.assertEqual(out.recipe.name, "English Biscuiti cu ciocolata")
        self.assertEqual(out.recipe.ingredients[0], "the 120 gr unt moale with salt")
        self.assertEqual(out.recipe.steps[0], "Add the Incalzeste cuptorul la 180 de grade. and mix it")
        self.assertEqual((out.recipe.cuisine, out.recipe.type), ("Romanian", "Dessert"),
                         "the page's own words for cuisine and category are not used")
        self.assertEqual((out.recipe.time, out.recipe.prep_time, out.recipe.cook_time, out.recipe.servings),
                         ("32 min", "20 min", "12 min", "10-14"))
        self.assertEqual(out.recipe.image, "https://blog.example.ro/img/biscuiti.jpg")
        self.assertEqual(out.trace["translation"], "ok")

    def test_translation_that_drops_a_line_is_not_used(self):
        short = ex(name="Chocolate Biscuits", ingredients=("120 g butter",), steps=("Heat the oven.",))
        g = FakeGemini(translation=short, caption=ex(cuisine="Romanian", type_="Dessert"))
        url = "https://blog.example.ro/2019/08/biscuiti.html"
        with FakeWeb({url: ro_microdata_page()}), mock.patch("recipebot.processor.log") as log:
            out = run_one(processor(g), url)
        self.assertEqual(out.status, "ok", out.error)
        self.assertEqual(g.calls, ["translation", "caption"], "cuisine and type still get filled")
        self.assertEqual(out.source, "website, structured data")
        self.assertEqual(out.recipe.ingredients[0], "120 gr unt moale", "kept as read, nothing lost")
        self.assertEqual(len(out.recipe.ingredients), 4)
        self.assertEqual(out.trace["translation"], "failed")
        skips = [c.kwargs for c in log.call_args_list if c.kwargs.get("status") == "translation-skip"]
        self.assertEqual(len(skips), 1)
        self.assertIn("1 ingredients and 1 steps instead of 4 and 3", skips[0]["reason"])

    def test_translation_answer_unreadable_keeps_recipe(self):
        from recipebot.gemini import GeminiError
        g = FakeGemini(translation=GeminiError("Invalid model output after retry: x"))
        url = "https://blog.example.ro/2019/08/biscuiti.html"
        with FakeWeb({url: ro_microdata_page()}):
            out = run_one(processor(g), url)
        self.assertEqual(out.status, "ok", out.error)
        self.assertEqual(g.calls, ["translation", "caption"], "tried once, not again before the build")
        self.assertEqual(out.recipe.ingredients[0], "120 gr unt moale")

    def test_translation_busy_is_handled_like_other_gemini_calls(self):
        g = FakeGemini(translation=GeminiBusy("translation", 3, "overloaded"))
        url = "https://blog.example.ro/2019/08/biscuiti.html"
        with FakeWeb({url: ro_microdata_page()}):
            out = run_one(processor(g), url)
        self.assertEqual(out.status, "busy")
        self.assertEqual(out.step, "translation")
        self.assertIsNone(out.recipe, "never saved untranslated because Gemini was busy")

    def test_english_microdata_page_needs_no_gemini_call(self):
        g = FakeGemini()
        url = "https://blog.example.com/pancakes"
        page = ("<html><head><title>Pancakes | Blog</title></head><body>"
                '<div itemscope itemtype="https://schema.org/Recipe"><h1 itemprop="name">Fluffy Pancakes</h1>'
                '<meta itemprop="recipeCuisine" content="American"><meta itemprop="recipeCategory" content="Breakfast">'
                '<meta itemprop="totalTime" content="PT25M">'
                '<ul><li itemprop="recipeIngredient">2 cups flour<li itemprop="recipeIngredient">2 eggs'
                '<li itemprop="recipeIngredient">1 cup milk</ul>'
                '<div itemprop="recipeInstructions"><p>Whisk the eggs and the milk.</p>'
                "<p>Add the flour and mix until smooth.</p><p>Fry in a hot pan until golden.</p></div>"
                "</div></body></html>")
        with FakeWeb({url: page}):
            out = run_one(processor(g), url)
        self.assertEqual(out.status, "ok", out.error)
        self.assertEqual(g.calls, [])
        self.assertEqual(out.source, "website, structured data")
        self.assertEqual(out.recipe.ingredients, ["2 cups flour", "2 eggs", "1 cup milk"])
        self.assertEqual(len(out.recipe.steps), 3)
        self.assertEqual((out.recipe.cuisine, out.recipe.type, out.recipe.time), ("American", "Breakfast", "25 min"))

    def test_caption_still_not_in_english_is_translated(self):
        ro = ex(name="Prajitura cu morcovi", ingredients=("250 g faina alba de grau", "350 g morcovi rasi",
                                                         "3 oua", "200 g zahar"),
                steps=("Incingem cuptorul la 170 de grade.", "Amestecam ouale cu zaharul pana se albesc.",
                       "Adaugam morcovii si faina, apoi coacem 40 de minute."), cuisine="Romanian", type_="Dessert")
        g = FakeGemini(caption=ro)
        out = run_one(processor(g), IG, post(caption="Prajitura cu morcovi ..."))
        self.assertEqual(out.status, "ok", out.error)
        self.assertEqual(g.calls, ["caption", "translation"])
        self.assertEqual(out.source, "caption, translated")
        self.assertTrue(out.recipe.ingredients[0].startswith("the 250 g"))
        self.assertEqual((out.recipe.cuisine, out.recipe.type), ("Romanian", "Dessert"),
                         "cuisine and type chosen while reading are kept")

    def test_english_caption_is_not_translated(self):
        g = FakeGemini(caption=ex(ingredients=("1 cup oil", "2 tbsp chili flakes", "1 tsp salt"),
                                  steps=("Heat the oil in a pan until it shimmers.", "Pour it over the flakes and stir.")))
        out = run_one(processor(g), IG, post(caption="Chili oil ..."))
        self.assertEqual(out.status, "ok", out.error)
        self.assertEqual(g.calls, ["caption"])
        self.assertNotIn("translation", out.trace)

    def test_type_names_that_mean_main_become_main(self):
        for t in ("Main Course", "dinner", "Lunch", "Main"):
            g = FakeGemini(caption=ex(type_=t))
            out = run_one(processor(g), IG, post(caption="Chili oil ..."))
            self.assertEqual(out.recipe.type, "Main", t)

    def test_recipe_text_check_in_other_languages(self):
        from recipebot import web
        yes = [
            "Ingredients\n200 g flour\n100 g sugar\n2 tbsp butter",
            "Ingrediente\n120 gr unt\n75 gr zahar\n½ lingurita sare",
            "Ingredienti\n200 gr farina\n2 cucchiai olio\n100 g zucchero",
            "Ingredientes\n2 cucharadas aceite\n200 gr harina\n1 l leche",
            "Ingrédients\n200 g farine\n10 cl lait\n2 cuillères... 50 g beurre",
            "Zutaten\n200 g Mehl\n2 EL Öl\n1 TL Salz",
        ]
        no = [
            "Ingrediente bune, gatit cu drag.",  # the word alone
            "200 g flour, 100 g sugar, 2 tbsp butter",  # amounts without an ingredient list heading
            "We used 5 grains and the 3 gremlins ate 2 elephants and 1 tiger.",  # no heading, no real units
        ]
        for t in yes:
            self.assertTrue(web.looks_like_recipe_text(t), t)
        for t in no:
            self.assertFalse(web.looks_like_recipe_text(t), t)

    def test_page_without_recipe(self):
        url = "https://blog.example.com/about"
        with FakeWeb({url: "<html><title>About</title><body>Hello</body></html>"}):
            out = run_one(processor(FakeGemini()), url)
        self.assertEqual(out.status, "not-recipe")

    def test_inaccessible_page(self):
        with FakeWeb({}):
            out = run_one(processor(FakeGemini()), "https://gone.example.com/recipe")
        self.assertEqual(out.status, "failed")
        self.assertEqual(out.error_kind, "inaccessible")

    def test_paid_page(self):
        url = "https://paid.example.com/recipe"
        with FakeWeb({url: ld_page(extra={"isAccessibleForFree": False})}):
            out = run_one(processor(FakeGemini()), url)
        self.assertEqual(out.status, "failed")
        self.assertEqual(out.error_kind, "paid")


class InvalidLinks(unittest.TestCase):
    def test_not_a_link(self):
        out = run_one(processor(FakeGemini()), "")
        self.assertEqual((out.status, out.error_kind), ("failed", "invalid-url"))

    def test_ftp(self):
        out = run_one(processor(FakeGemini()), "ftp://example.com/x")
        self.assertEqual((out.status, out.error_kind), ("failed", "invalid-url"))

    def test_instagram_profile_unsupported(self):
        out = run_one(processor(FakeGemini()), "https://www.instagram.com/somecook/")
        self.assertEqual((out.status, out.error_kind), ("failed", "unsupported"))

    def test_tiktok_profile_unsupported(self):
        out = run_one(processor(FakeGemini()), "https://www.tiktok.com/@somecook")
        self.assertEqual((out.status, out.error_kind), ("failed", "unsupported"))


class Duplicates(unittest.TestCase):
    def test_same_url_is_duplicate_without_fetching(self):
        p = processor(FakeGemini(), [record(IG_CANON)])
        out = run_one(p, "https://www.instagram.com/reel/ABCDE12345/?igsh=other&utm_source=x")
        self.assertEqual(out.status, "duplicate")
        self.assertEqual(out.fetch_calls, 0)
        self.assertEqual(out.duplicate_of, IG_CANON)

    def test_equivalent_web_urls(self):
        p = processor(FakeGemini(), [record("https://cooking.example.com/crispy-chili-oil/")])
        out = run_one(p, "https://WWW.Cooking.Example.com/crispy-chili-oil?utm_campaign=a&fbclid=b#jump")
        self.assertEqual(out.status, "duplicate")

    def test_website_already_used_by_instagram_recipe(self):
        p = processor(FakeGemini(), [record(IG_CANON, source=SITE)])
        out = run_one(p, SITE)
        self.assertEqual(out.status, "duplicate")
        self.assertEqual(out.duplicate_of, IG_CANON)

    def test_instagram_post_linking_to_existing_web_recipe(self):
        g = FakeGemini()
        p = processor(g, [record(SITE, source=SITE)])
        pst = post(caption=f"Crispy chili oil {SITE}")
        with FakeWeb({SITE: ld_page()}):
            out = run_one(p, IG, pst)
        self.assertEqual(out.status, "duplicate")
        self.assertEqual(out.duplicate_of, SITE)
        self.assertEqual(g.calls, [], "no Gemini call once the duplicate is known")
        self.assertEqual(pst.calls["download"], 0)

    def test_tiktok_and_web_same_recipe(self):
        tt = "https://www.tiktok.com/@a/video/7300000000000000009"
        p = processor(FakeGemini(), [record(tt, source=SITE)])
        out = run_one(p, SITE + "?utm_medium=social")
        self.assertEqual(out.status, "duplicate")

    def test_similar_recipe_flagged_not_dropped(self):
        old = record("https://cooking.example.com/chili-oil-v1/", name="Crispy Chili Oil", source="https://cooking.example.com/chili-oil-v1/",
                     ingredients=("1 cup neutral oil", "3 tbsp chili flakes", "1 tsp salt"))
        p = processor(FakeGemini(), [old])
        with FakeWeb({SITE: ld_page()}):
            out = run_one(p, SITE)
        self.assertEqual(out.status, "ok")
        self.assertTrue(out.possible_duplicate)
        self.assertEqual(out.duplicate_of, old["url"])

    def test_same_dish_by_another_creator_is_not_a_duplicate(self):
        old = record("https://www.instagram.com/p/OLDCODE11/", name="Crispy Chili Oil", author="someone_else",
                     ingredients=("1 cup neutral oil", "3 tbsp chili flakes", "1 tsp salt"))
        p = processor(FakeGemini(), [old])
        with FakeWeb({SITE: ld_page()}):
            out = run_one(p, SITE)
        self.assertEqual(out.status, "ok")
        self.assertFalse(out.possible_duplicate)

    def test_creator(self):
        from recipebot.processor import creator
        self.assertEqual(creator({"author": "@Cook.Book", "url": "https://www.instagram.com/p/X/"}), "@cook.book")
        self.assertEqual(creator({"author": "", "url": "https://www.instagram.com/p/X/"}), "", "unknown creator")
        self.assertEqual(creator({"author": "", "url": SITE, "source": "https://www.cooking.example.com/a/"}),
                         "cooking.example.com")
        self.assertEqual(creator({"author": "", "url": "https://www.tiktok.com/@/video/1", "source": ""}), "")

    def test_different_recipe_not_flagged(self):
        old = record("https://www.instagram.com/p/OLDCODE11/", name="Banana Bread", ingredients=("3 bananas", "flour"))
        p = processor(FakeGemini(), [old])
        with FakeWeb({SITE: ld_page()}):
            out = run_one(p, SITE)
        self.assertFalse(out.possible_duplicate)

    def test_retry_label_reprocesses(self):
        p = processor(FakeGemini(), [record(SITE, source=SITE)])
        issue = {"number": 7, "labels": [{"name": "retry"}], "title": SITE, "body": SITE}
        with FakeWeb({SITE: ld_page()}):
            out = run_one(p, SITE, issue=issue)
        self.assertEqual(out.status, "ok", out.error)


if __name__ == "__main__":
    unittest.main()


class ReadAgainFromTextOrLink(unittest.TestCase):
    """Read again steered by the user: the recipe text they pasted, or a recipe page they gave."""

    PASTED = ("Chili oil\n1 cup neutral oil\n3 tbsp chili flakes\n1 tsp salt\n"
              "Heat the oil to 120C. Pour it over the flakes and salt.")

    @staticmethod
    def data(**kw):
        return {"recipebot": "reread", "v": 1, "url": IG_CANON, **kw}

    def test_pasted_text_replaces_ingredients_and_steps_without_fetching(self):
        old = record(IG_CANON, name="Homemade Chili Oil", ingredients=("~1 cup oil", "~1 star anise"), source=SITE)
        old["servings"] = "4 servings"
        g = FakeGemini(text=ex(name="Whatever", ingredients=("1 cup neutral oil", "3 tbsp chili flakes"),
                               steps=("Heat the oil.", "Pour it over the flakes.")))
        p = processor(g, [old])
        out = run_one(p, IG_CANON, None, kind="reread", data=self.data(text="  " + self.PASTED + "\n"))
        self.assertEqual((out.status, out.kind, out.source), ("ok", "reread", "pasted text"), out.error)
        self.assertEqual(out.fetch_calls, 0, "nothing is fetched (no Apify, no video)")
        self.assertEqual(g.calls, ["text"])
        self.assertEqual(g.texts, [self.PASTED])
        self.assertEqual(out.after["ingredients"], ["1 cup neutral oil", "3 tbsp chili flakes"])
        self.assertEqual(out.after["steps"], ["Heat the oil.", "Pour it over the flakes."])
        self.assertEqual(out.after["name"], "Homemade Chili Oil", "name stays")
        self.assertEqual((out.after["source"], out.after["servings"]), (SITE, "4 servings"), "page and details stay")
        self.assertEqual(out.after["added"], old["added"])
        self.assertEqual(out.trace["reread_from"], "text")

    def test_text_with_only_ingredients_keeps_current_steps(self):
        old = record(IG_CANON)
        old["steps"] = ["Old step one.", "Old step two."]
        g = FakeGemini(text=ex(steps=(), cap_steps=False))
        p = processor(g, [old])
        out = run_one(p, IG_CANON, None, kind="reread", data=self.data(text=self.PASTED))
        self.assertEqual(out.status, "ok", out.error)
        self.assertEqual(out.after["steps"], ["Old step one.", "Old step two."])
        self.assertFalse(any("TBD" in s for s in out.after["steps"]))
        self.assertTrue(any("current steps were kept" in w for w in out.warnings))

    def test_text_without_a_recipe_changes_nothing(self):
        old = record(IG_CANON)
        g = FakeGemini(text=ex(is_recipe=False, ingredients=(), steps=(), cap_ing=False, cap_steps=False))
        p = processor(g, [old])
        out = run_one(p, IG_CANON, None, kind="reread", data=self.data(text="Looks great!"))
        self.assertEqual(out.status, "nothing")
        self.assertIn("text you pasted", out.error)
        self.assertIsNone(out.update)

    def test_given_link_is_read_and_becomes_the_source(self):
        old = record(IG_CANON, ingredients=("~1 cup oil",))
        g = FakeGemini()
        p = processor(g, [old])
        with FakeWeb({SITE: ld_page()}):
            out = run_one(p, IG_CANON, None, kind="reread", data=self.data(link=SITE + "?utm_source=ig"))
        self.assertEqual(out.status, "ok", out.error)
        self.assertEqual(out.fetch_calls, 0, "the post is not fetched")
        self.assertEqual(out.after["source"], SITE)
        self.assertEqual(out.after["ingredients"][0], "1 cup neutral oil")
        self.assertEqual(out.after["servings"], "4 servings")
        self.assertEqual(out.after["url"], IG_CANON, "the recipe keeps its own link")

    def test_given_page_in_another_language_is_translated(self):
        old = record(IG_CANON, name="Chocolate Biscuits", ingredients=("~120 g butter",))
        g = FakeGemini()
        p = processor(g, [old])
        page = "https://blog.example.ro/2019/08/biscuiti.html"
        with FakeWeb({page: ro_microdata_page()}):
            out = run_one(p, IG_CANON, None, kind="reread", data=self.data(link=page))
        self.assertEqual(out.status, "ok", out.error)
        self.assertEqual(g.calls, ["translation"])
        self.assertEqual(out.source, "website, structured data, translated")
        self.assertEqual(out.after["ingredients"][0], "the 120 gr unt moale with salt")
        self.assertEqual(out.after["name"], "Chocolate Biscuits", "name stays")

    def test_link_without_a_recipe_changes_nothing(self):
        old = record(IG_CANON)
        p = processor(FakeGemini(web_=ex(is_recipe=False, ingredients=(), steps=())), [old])
        with FakeWeb({SITE: "<html><head><title>About us</title></head><body><p>We love food.</p></body></html>"}):
            out = run_one(p, IG_CANON, None, kind="reread", data=self.data(link=SITE))
        self.assertIn(out.status, ("nothing", "failed"))
        self.assertIsNone(out.update)

    def test_bad_requests_are_refused_before_anything_runs(self):
        old = record(IG_CANON)
        cases = [
            (dict(text="   "), "empty"),
            (dict(text="x" * 20001), "longer than"),
            (dict(link="https://www.instagram.com/p/OTHER12345/"), "not a recipe page"),
            (dict(link="not a link"), "not a valid"),
            (dict(text="1 cup oil", link=SITE), "both"),
        ]
        for extra, why in cases:
            g = FakeGemini()
            p = processor(g, [old])
            out = run_one(p, IG_CANON, None, kind="reread", data=self.data(**extra))
            self.assertEqual(out.status, "invalid", extra)
            self.assertIn(why, out.error)
            self.assertEqual(g.calls, [])

    def test_comment_says_how_it_was_read(self):
        old = record(IG_CANON)
        p = processor(FakeGemini(), [old])
        out = run_one(p, IG_CANON, None, kind="reread", data=self.data(text=self.PASTED))
        comments = []
        p.gh = type("GH", (), {"comment": lambda self, n, body: comments.append(body),
                               "set_labels": lambda *a, **k: None, "close": lambda *a, **k: None})()
        p._set = lambda item, add, close=None, comment=None: comments.append(comment or "")
        p._apply_update_success(out)
        self.assertIn("Read again from the text you pasted", comments[-1])
        self.assertIn("Nothing was downloaded", comments[-1])


class ReadAgain(unittest.TestCase):
    """"Read again" on the website uses the same order as adding: written sources before the video."""

    @staticmethod
    def data(url=IG_CANON):
        return {"recipebot": "reread", "v": 1, "url": url}

    def test_recipe_from_a_later_comment_replaces_the_video_version(self):
        old = record(IG_CANON, name="Homemade Chili Oil", ingredients=("~1 cup oil", "~1 star anise"))
        g = FakeGemini(caption=AllCommentsBeforeVideo.caption_reader)
        p = processor(g, [old])
        pst = post(caption="Homemade chili oil", more=([AllCommentsBeforeVideo.RECIPE_COMMENT], []))
        with FakeWeb():
            out = run_one(p, IG_CANON, pst, kind="reread", data=self.data())
        self.assertEqual((out.status, out.kind), ("ok", "reread"), out.error)
        self.assertEqual(pst.calls["download"], 0, "the video is not used when a comment has the recipe")
        self.assertEqual(out.after["ingredients"], ["1 cup neutral oil", "3 tbsp chili flakes", "1 tsp salt"])
        self.assertEqual(out.after["name"], "Homemade Chili Oil", "name stays")
        self.assertEqual(out.after["added"], old["added"])
        self.assertEqual(out.update.url, IG_CANON)

    def test_link_found_updates_source_and_details(self):
        old = record(IG_CANON)
        p = processor(FakeGemini(), [old])
        pst = post(caption=f"Chili oil, recipe: {SITE}")
        with FakeWeb({SITE: ld_page()}):
            out = run_one(p, IG_CANON, pst, kind="reread", data=self.data())
        self.assertEqual(out.status, "ok", out.error)
        self.assertEqual(out.after["source"], SITE)
        self.assertEqual(out.after["servings"], "4 servings")
        self.assertEqual(pst.calls["download"], 0)

    def test_web_recipe_reads_the_page_again(self):
        old = record(SITE, ingredients=("1 cup oil",))
        p = processor(FakeGemini(), [old])
        with FakeWeb({SITE: ld_page()}):
            out = run_one(p, SITE, None, kind="reread", data=self.data(SITE))
        self.assertEqual(out.status, "ok", out.error)
        self.assertEqual(out.after["ingredients"][0], "1 cup neutral oil")
        self.assertEqual(out.after["source"], "")

    def test_nothing_found_leaves_recipe_unchanged(self):
        old = record(IG_CANON)
        g = FakeGemini(caption=ex(is_recipe=False, cap_ing=False, cap_steps=False, ingredients=(), steps=()))
        p = processor(g, [old])
        pst = post(caption="Just vibes", media=False, more=([], []))
        with FakeWeb():
            out = run_one(p, IG_CANON, pst, kind="reread", data=self.data())
        self.assertEqual(out.status, "nothing", out.error)
        self.assertIsNone(out.update)


class Microdata(unittest.TestCase):
    """schema.org microdata (itemprop attributes), read like JSON-LD."""

    def read(self, html):
        from recipebot import web
        return web.ld_recipe(html)

    def test_nested_steps_meta_values_and_unclosed_list_items(self):
        r = self.read('<div itemscope itemtype="https://schema.org/Recipe"><h1 itemprop="name">Pancakes</h1>'
                      '<meta itemprop="totalTime" content="PT1H5M"><meta itemprop="image" content="https://x.example/a.jpg">'
                      '<span itemprop="author" itemscope itemtype="https://schema.org/Person"><span itemprop="name">Bob</span></span>'
                      '<ul><li itemprop="recipeIngredient">2 cups\n   flour<li itemprop="recipeIngredient">1 egg</ul><ol>'
                      '<li itemprop="recipeInstructions" itemscope itemtype="https://schema.org/HowToStep"><span itemprop="text">Mix.</span></li>'
                      '<li itemprop="recipeInstructions" itemscope itemtype="https://schema.org/HowToStep">'
                      '<span itemprop="text">Fry &amp; serve.</span></li></ol></div>')
        self.assertEqual((r.name, r.ingredients, r.steps, r.minutes, r.image),
                         ("Pancakes", ["2 cups flour", "1 egg"], ["Mix.", "Fry & serve."], 65, "https://x.example/a.jpg"))

    def test_one_element_holding_the_whole_list(self):
        r = self.read('<div itemscope itemtype="http://schema.org/Recipe"><span itemprop="name">Soup</span>'
                      '<div itemprop="ingredients">1 onion<br>2 carrots<br/>1 l stock</div>'
                      '<div itemprop="recipeInstructions"><p>Chop.</p><p>Boil 20 min.</p>'
                      '<script>var x = "<p>not a step</p>";</script></div></div>')
        self.assertEqual(r.ingredients, ["1 onion", "2 carrots", "1 l stock"])
        self.assertEqual(r.steps, ["Chop.", "Boil 20 min."])

    def test_older_data_vocabulary_names(self):
        r = self.read('<div itemscope itemtype="http://data-vocabulary.org/Recipe"><h2 itemprop="name">Tea</h2>'
                      '<img itemprop="photo" src="https://x.example/t.jpg"><span itemprop="ingredient">1 tea bag</span>'
                      '<span itemprop="ingredient">water</span><div itemprop="instructions">Steep 3 min.</div>'
                      '<span itemprop="yield">1 cup</span></div>')
        self.assertEqual((r.ingredients, r.steps, r.servings, r.image),
                         (["1 tea bag", "water"], ["Steep 3 min."], "1 cup", "https://x.example/t.jpg"))

    def test_recipe_inside_another_item(self):
        r = self.read('<div itemscope itemtype="http://schema.org/BlogPosting"><span itemprop="headline">Post</span>'
                      '<div itemprop="hasPart" itemscope itemtype="http://schema.org/Recipe"><span itemprop="name">Inner</span>'
                      '<span itemprop="recipeIngredient">salt</span><span itemprop="recipeInstructions">Season.</span></div></div>')
        self.assertEqual((r.name, r.ingredients), ("Inner", ["salt"]))

    def test_json_ld_comes_first_and_incomplete_microdata_is_ignored(self):
        both = ('<script type="application/ld+json">{"@type": "Recipe", "name": "LD", "recipeIngredient": ["a"],'
                ' "recipeInstructions": "b"}</script><div itemscope itemtype="http://schema.org/Recipe">'
                '<span itemprop="name">MD</span><span itemprop="recipeIngredient">a</span>'
                '<span itemprop="recipeInstructions">b</span></div>')
        self.assertEqual(self.read(both).name, "LD")
        self.assertIsNone(self.read('<div itemscope itemtype="http://schema.org/Recipe"><span itemprop="name">X</span>'
                                    '<span itemprop="recipeIngredient">a</span></div>'), "no steps: not a recipe")
        self.assertIsNone(self.read("<p>no markup</p>"))
        self.assertIsNone(self.read('<div itemscope itemtype="http://schema.org/Recipe"><span itemprop="name">'))


class Language(unittest.TestCase):
    def test_looks_english(self):
        from recipebot import web
        english = [
            ["Chili Oil", "1 cup oil", "2 tbsp chili flakes", "Heat the oil.", "Pour it over."],
            ["Fluffy Pancakes", "2 cups flour", "2 eggs", "1 cup milk", "Whisk the eggs and the milk.",
             "Add the flour and mix until smooth."],
            ["Fried Egg", "1 egg", "Fry."],  # too short to judge: counts as English
        ]
        other = [
            ["Biscuiti cu ciocolata", "120 gr unt moale", "75 gr zahar brun", "Incalzeste cuptorul la 180 de grade.",
             "Amesteca untul cu zaharul, apoi adauga faina."],
            ["Spaghetti alle vongole", "800 g di vongole", "400 g di pasta", "Fate soffriggere uno spicchio d'aglio.",
             "Scolate la pasta e mescolatela con le vongole."],
            ["Apfelkuchen", "200 g Mehl", "100 g Butter", "Den Backofen auf 180 Grad vorheizen.",
             "Die Äpfel schälen und in Scheiben schneiden."],
            ["Борщ", "500 г свёклы", "1 морковь", "Нарежьте свёклу и морковь.", "Варите 40 минут."],
        ]
        for lines in english:
            self.assertTrue(web.looks_english(lines), lines[0])
        for lines in other:
            self.assertFalse(web.looks_english(lines), lines[0])

    def test_type_choices_drop_merged_names(self):
        from recipebot import clean
        self.assertEqual(clean.type_choices(["Beef", "Dessert", "Dinner", "Main", "Main Course", "Soup"]),
                         ["Main", "Dessert", "Soup"])
        self.assertEqual(clean.tidy_type(" main  course "), "Main")
        self.assertEqual(clean.tidy_type("Noodles"), "Noodles")
