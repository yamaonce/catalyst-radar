import hashlib
import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from PIL import Image

from radar import model, render, web

from .test_render import LABEL, fixture


def alert(story, source, source_type, tier, symbols, impact, published, scope="SYMBOL", headline_symbols=None):
    return {"story_id": story, "source_name": source, "source_type": source_type, "symbols": symbols,
            "scope": scope, "potential_impact": impact, "published_at": published,
            "credibility": {"tier": tier, "reference": "credibility-tiers-v1", "basis": source},
            "selection": {"headline_symbols": headline_symbols if headline_symbols is not None else symbols, "ticker_basis": None}}


ALERTS = {
    "wire": alert("wire", "CNBC / top news", "NEWS", "WIRE", ["NVDA"], "NEGATIVE", "2026-12-07T13:00:00+00:00"),
    "older": alert("older", "BBC Business", "NEWS", "WIRE", [], "UNKNOWN", "2026-12-07T11:00:00+00:00", scope="MARKET_WIDE"),
    "agg": alert("agg", "Telegram @FinancialJuice", "SOCIAL", "AGGREGATOR", ["AMD", "NVDA"], "UNKNOWN", "2026-12-07T12:00:00+00:00"),
    "comment": alert("comment", "Yahoo Finance RSS", "NEWS", "WIRE", ["TSM"], "POSITIVE", "2026-12-07T09:00:00+00:00"),
}


class CardAssemblyTests(unittest.TestCase):
    def test_pills_prefer_directional_names_and_market_wide_is_not_a_cashtag(self):
        tickers, scope, inferred = render._card_pills(ALERTS, ["wire", "older", "comment"])
        self.assertEqual(tickers, ["$NVDA", "$TSM"])
        self.assertEqual(scope, ["MARKET-WIDE"])
        self.assertEqual(inferred, [])

    def test_topic_derived_symbols_never_become_ticker_pills(self):
        entry = alert("exposure", "CNBC / top news", "NEWS", "WIRE", ["AMD"], "UNKNOWN", None, headline_symbols=[])
        entry["topics"] = {"TRADE": "US chip export controls"}
        entry["topic_exposure"] = {"china_tech_friction": {
            "symbols": ["AMD"], "evidence": "US chip export controls",
            "explanation": "Possible indirect exposure only; the capture does not name AMD.",
            "reference": "topic-exposure-v1"}}
        tickers, scope, indirect = render._card_pills({**ALERTS, "exposure": entry}, ["exposure"])
        self.assertEqual(tickers, [])
        self.assertEqual(scope, ["#Trade"])
        self.assertEqual(indirect, ["AMD"])

    def test_body_only_mentions_stay_out_of_the_pills(self):
        entry = alert("bodyonly", "CNBC / top news", "NEWS", "WIRE", ["NVDA", "AMD"], "UNKNOWN", None,
                      headline_symbols=["NVDA"])
        tickers, scope, indirect = render._card_pills({**ALERTS, "bodyonly": entry}, ["bodyonly"])
        self.assertEqual(tickers, ["$NVDA"])
        self.assertEqual(scope, [])
        self.assertEqual(indirect, ["AMD"])

    def test_a_company_own_feed_tags_that_company(self):
        entry = alert("ownfeed", "NVIDIA newsroom (company-published)", "PRIMARY", "WIRE", [], "UNKNOWN", None,
                      headline_symbols=[])
        entry["selection"]["publisher_entity"] = {"symbol": "NVDA", "basis": "Published by the company itself.",
                                                  "reference": "publisher-entity-mapping-v1"}
        tickers, scope, indirect = render._card_pills({**ALERTS, "ownfeed": entry}, ["ownfeed"])
        self.assertEqual(tickers, ["$NVDA"])
        self.assertEqual(scope, [])
        self.assertEqual(indirect, [])

    def test_wire_source_tag_counts_the_other_wires(self):
        self.assertEqual(render._card_source(ALERTS, ["wire", "older", "comment"]), "CNBC +2 · 07 Dec 21:00 SGT")

    def test_aggregator_source_tag_is_labelled_unconfirmed(self):
        self.assertEqual(render._card_source(ALERTS, ["agg"]), "UNCONFIRMED · @FinancialJuice")

    def test_social_cards_never_borrow_a_directional_badge(self):
        direction, badge, accent = render._card_badge(ALERTS, ["wire"], True)
        self.assertEqual((badge, accent), ("UNVERIFIED", web.SOCIAL_ACCENT))
        self.assertEqual(direction, "NEGATIVE")
        self.assertEqual(render._card_badge(ALERTS, ["wire"], False), ("NEGATIVE", None, None))

    def test_unknown_directions_do_not_dilute_a_directional_theme(self):
        self.assertEqual(render._card_direction(ALERTS, ["wire", "older"]), "NEGATIVE")
        self.assertEqual(render._card_direction(ALERTS, ["older", "agg"]), "UNKNOWN")
        self.assertEqual(render._card_direction(ALERTS, ["wire", "comment"]), "MIXED")


class MarkupTests(unittest.TestCase):
    def meta(self):
        return {"is_fixture": True, "up": 2, "down": 5, "denominator": 7, "split_note": "7 of 9 stories met the bar",
                "notes": ["Some sources failed to read"], "generated_at": "2026-12-07T14:00:00+00:00",
                "stamp": ["10 Dec 2026 22:00 SGT"], "footer": ["INFORMATION ONLY"]}

    def card(self, **overrides):
        card = {"direction": "NEGATIVE", "tickers": ["$NVDA"], "headline": "head", "impact": "why",
                "source": "CNBC · 10 Dec 21:00 SGT", "badge": None, "accent": None}
        card.update(overrides)
        return card

    def test_category_labels_never_wear_the_cashtag_treatment(self):
        markup = web.sheet_html([self.card(tickers=["$NVDA"], scope_tags=["MARKET-WIDE", "#Stablecoins"])], self.meta())
        self.assertIn('<span class="tk">$NVDA</span>', markup)
        self.assertIn('<span class="sc">MARKET-WIDE</span>', markup)
        self.assertIn('<span class="sc">#Stablecoins</span>', markup)
        self.assertNotIn('<span class="tk">MARKET-WIDE', markup)

    def test_captured_markup_is_escaped_and_never_executes(self):
        hostile = self.card(headline='</article><script>alert("x")</script>',
                            impact='<img src=x onerror=alert(1)>', source='<b>CNBC</i>',
                            tickers=['<svg onload=1>'], badge='<b>RUMOR</b>', accent='<i>')
        markup = web.sheet_html([hostile], self.meta())
        for fragment in ('</article><script>', '<img src=x', '<svg onload', "<script>", "</b>RUMOR", 'color:<i>'):
            self.assertNotIn(fragment, markup)
        self.assertIn("&lt;script&gt;alert", markup)
        self.assertIn("&lt;b&gt;RUMOR&lt;/b&gt;", markup)
        self.assertIn("border-left-color:#F43F5E", markup)

    def test_only_a_plain_hex_accent_reaches_a_style_attribute(self):
        self.assertIn("border-left-color:#F59E0B", web.sheet_html([self.card(accent="#F59E0B")], self.meta()))
        for bad in ("red", "#FFF", "#12345G", "url(x)", "#10B981;color:#000"):
            with self.subTest(accent=bad):
                markup = web.sheet_html([self.card(accent=bad)], self.meta())
                self.assertNotIn(bad, markup)
                self.assertIn("border-left-color:#F43F5E", markup)

    def test_sheet_has_no_remote_reference_and_a_locking_content_policy(self):
        markup = web.sheet_html([self.card()], self.meta())
        self.assertIn("default-src 'none'; style-src 'unsafe-inline'", markup)
        self.assertIsNone(re.search(r"(?:src|href)\s*=\s*['\"](?:https?:)?//", markup))
        self.assertNotIn("<script", markup)

    def test_fixture_label_and_split_segments_are_rendered(self):
        markup = web.sheet_html([self.card()], self.meta())
        self.assertIn(LABEL, markup)
        self.assertEqual(markup.count("<i style=\"flex:"), 2)
        self.assertIn("2 BULLISH", markup)
        self.assertIn("5 BEARISH", markup)
        mixed = web.sheet_html([self.card()], self.meta() | {"denominator": 9})
        self.assertEqual(mixed.count("<i style=\"flex:"), 3)
        self.assertIn('<i style="flex:2;background:#16294F"></i>', mixed)

    def test_declared_sheet_width_is_the_css_width(self):
        self.assertIn("body,.sheet{width:540px}", web.sheet_html([self.card()], self.meta(), 540))
        self.assertIn("body,.sheet{width:540px}", web.sheet_html([self.card()], self.meta()))
        self.assertIn("body,.sheet{width:700px}", web.sheet_html([self.card()], self.meta(), 700))

    def test_zero_denominator_split_stays_neutral(self):
        meta = self.meta() | {"up": 0, "down": 0, "denominator": 0}
        markup = web.sheet_html([self.card()], meta)
        self.assertIn('<i style="flex:1;background:#16294F"></i>', markup)


class EngineSelectionTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def render(self, feed, **kwargs):
        return render.render_feed(feed, self.directory, **kwargs)

    def test_sheet_geometry_checks_run_before_launching_a_browser(self):
        meta = {"is_fixture": True, "up": 0, "down": 0, "denominator": 0, "split_note": "x", "notes": [],
                "generated_at": "2026-12-07T14:00:00+00:00", "stamp": ["10 Dec 2026 22:00 SGT"], "footer": ["x"]}
        card = {"direction": "UNKNOWN", "tickers": ["$NVDA"], "headline": "h", "impact": "i", "source": "s",
                "badge": None, "accent": None}
        with mock.patch.object(web, "browser_path", return_value=None):
            with self.assertRaisesRegex(ValueError, "WEB_REQUIRES_AT_LEAST_ONE_CARD"):
                web.render_sheet([], meta, self.directory)
            with self.assertRaisesRegex(ValueError, "INVALID_SHEET_DIMENSIONS"):
                web.render_sheet([card], meta, self.directory, css_width=200, scale=2)
            with self.assertRaisesRegex(RuntimeError, "NO_BROWSER_BINARY"):
                web.render_sheet([card], meta, self.directory, css_width=1080, scale=1)

    def test_missing_browser_falls_back_to_pillow_and_records_the_reason(self):
        with mock.patch.object(web, "browser_path", return_value=None):
            result = self.render(fixture(2), render_options={"engine": "auto"})
        self.assertEqual(result["renderer"]["engine"], "pillow")
        self.assertEqual(result["renderer"]["fallback_reason"], "NO_BROWSER_BINARY")
        self.assertEqual([(page["width"], page["height"]) for page in result["pages"]], [(1080, 1350)] * len(result["pages"]))

    def test_browser_engine_raises_instead_of_silently_downgrading(self):
        with mock.patch.object(web, "browser_path", return_value=None):
            with self.assertRaisesRegex(Exception, "NO_BROWSER_BINARY"):
                self.render(fixture(2), render_options={"engine": "browser"})

    def test_invalid_render_options_are_refused(self):
        for options in ({"engine": "webkit"}, {"cards": 0}, {"cards": 7}, {"scale": "2"}, {"unknown": 1},
                        {"css_width": 300}, {"scale": 0}, {"css_width": 540, "scale": 3}):
            with self.subTest(options=options), self.assertRaisesRegex(ValueError, "INVALID_RENDER_OPTIONS"):
                self.render(fixture(1), render_options=options)

    def test_root_containers_get_the_sandbox_and_shm_flags_a_desktop_needs(self):
        calls = []

        def shoot(command, **kwargs):
            calls.append(list(command))
            return mock.Mock(returncode=1)

        binary, source = self.directory / "chrome", self.directory / "sheet.html"
        source.write_text("x")
        for euid, expected in ((0, True), (1000, False)):
            with mock.patch.object(web.subprocess, "run", side_effect=shoot), \
                    mock.patch.object(web.os, "geteuid", return_value=euid, create=True):
                with self.assertRaisesRegex(RuntimeError, "BROWSER_SCREENSHOT_FAILED"):
                    web._shoot(binary, source, self.directory / "out.png", self.directory / "profile", 540, 1200, 2)
            self.assertEqual("--no-sandbox" in calls[-1], expected)
            self.assertEqual("--disable-dev-shm-usage" in calls[-1], expected)
        self.assertEqual(calls[1][:2], [str(binary), "--headless=new"])

    def tall_card(self, index, words=120):
        return {"direction": "UNKNOWN", "tickers": ["$NVDA"], "headline": "Fixture headline %d" % index,
                "impact": "Fixture impact line %d" % index, "source": "FIXTURE · 10 Dec 21:00 SGT",
                "badge": None, "accent": None, "age": "Published 5m ago", "chips": ["EVIDENCE · MEDIA REPORT"],
                "count": "1 article · 1 event", "event_id": "fixture%03d" % index,
                "happened": "%s fixture sentence about event %d." % (LABEL, index) * words,
                "unknown": "Nothing here is market data."}

    def meta_block(self):
        return {"is_fixture": True, "up": 0, "down": 0, "denominator": 0, "split_note": "",
                "summary_line": "3 new events", "notes": [], "generated_at": "2026-12-07T14:00:00+00:00",
                "stamp": ["10 Dec 2026 22:00 SGT"], "footer": ["INFORMATION ONLY"]}

    @unittest.skipIf(web.browser_path() is None, "no local headless browser binary")
    def test_cards_are_never_split_across_a_page_boundary(self):
        cards = [self.tall_card(index) for index in range(5)]
        pages = web.render_pages(cards, self.meta_block(), self.directory)
        covered = [index for page in pages for index in page["card_index"]]
        self.assertEqual(covered, list(range(5)))
        for page in pages:
            self.assertTrue(model.PAGE_MIN_HEIGHT <= page["height"] <= model.PAGE_MAX_HEIGHT, page["height"])
            self.assertFalse(page["engine"]["clipping_detected"])
        self.assertEqual([Path(page["path"]).name for page in pages],
                         [web._page_names(index)[0] for index in range(len(pages))])

    @unittest.skipIf(web.browser_path() is None, "no local headless browser binary")
    def test_an_over_tall_card_is_condensed_rather_than_clipped(self):
        pages = web.render_pages([self.tall_card(0, words=400)], self.meta_block(), self.directory)
        self.assertEqual(len(pages), 1)
        self.assertEqual(pages[0]["card_index"], [0])
        self.assertTrue(model.PAGE_MIN_HEIGHT <= pages[0]["height"] <= model.PAGE_MAX_HEIGHT)
        markup = Path(pages[0]["engine"]["markup"]).read_text(encoding="utf-8")
        self.assertIn("Condensed to fit one page", markup)
        self.assertNotIn("STILL UNKNOWN", markup)

    @unittest.skipIf(web.browser_path() is None, "no local headless browser binary")
    def test_real_browser_pages_are_retina_and_within_bounds(self):
        result = self.render(fixture(9), render_options={"engine": "auto", "cards": 5})
        self.assertEqual(result["renderer"]["engine"], "headless-chrome")
        self.assertEqual(result["renderer"]["cards"], 5)
        self.assertGreaterEqual(len(result["pages"]), 1)
        for index, page in enumerate(result["pages"], 1):
            self.assertEqual(page["width"], model.PAGE_WIDTH)
            self.assertTrue(model.PAGE_MIN_HEIGHT <= page["height"] <= model.PAGE_MAX_HEIGHT)
            expected = "catalyst_infographic.png" if index == 1 else f"catalyst_infographic_p{index}.png"
            self.assertEqual(Path(page["path"]).name, expected)
            self.assertEqual(hashlib.sha256(Path(page["path"]).read_bytes()).hexdigest(), page["sha256"])
            with Image.open(page["path"]) as image:
                self.assertEqual(image.size, (page["width"], page["height"]))
        self.assertFalse(result["renderer"]["sheet"]["clipping_detected"])
        self.assertEqual(result["renderer"]["sheet"]["css_width"], 540)
        self.assertEqual(result["renderer"]["sheet"]["scale"], 2)
        self.assertEqual(len(result["renderer"]["entries"]), 5)
        self.assertEqual(sum(entry["kind"] is None for entry in result["renderer"]["entries"]), 5)

    @unittest.skipIf(web.browser_path() is None, "no local headless browser binary")
    def test_browser_engine_still_writes_the_full_audit_report(self):
        result = self.render(fixture(3), render_options={"engine": "auto"})
        report = Path(result["report_path"]).read_text()
        self.assertIn(LABEL, report)
        self.assertIn("Fixture event 00", report)


if __name__ == "__main__":
    unittest.main()
