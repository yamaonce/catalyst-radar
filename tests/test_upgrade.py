"""Checks for the source-coverage, retrieval, extraction and delivery upgrades.

Everything here uses labelled fixture data; no test contacts the network or Telegram.
"""
import json
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

from radar import briefing, content, events, extract, ingest, market, model, render, sources, web
from tests.test_briefing import synthesis
from tests.test_events import NOW, STAMP, build, named, story
from tests.test_render import LABEL, fixture, visible_text


def edgar_payload() -> bytes:
    return json.dumps({
        "cik": "1045810",
        "filings": {"recent": {
            "accessionNumber": ["0001045810-26-000123", "0001045810-26-000124"],
            "form": ["8-K", "424B5"],
            "filingDate": ["2026-12-12", "2026-12-11"],
            "reportDate": ["2026-11-30", ""],
            "acceptanceDateTime": ["2026-12-12T16:05:00", ""],
            "primaryDocument": ["fixture-20261130.htm", ""],
            "primaryDocDescription": ["Fixture results exhibit", ""],
            "items": ["2.02", ""],
        }},
    }).encode("utf-8")


class EdgarParserTests(unittest.TestCase):
    def test_records_come_only_from_supplied_columns(self):
        records = sources.parse_edgar(edgar_payload())
        self.assertEqual(len(records), 2)
        record = records[0]
        self.assertEqual(record["form"], "8-K")
        self.assertEqual(record["items"], "2.02")
        self.assertIn("8-K filing", record["headline"])
        self.assertIn("Fixture results exhibit", record["headline"])
        self.assertIn("(Items 2.02)", record["headline"])
        self.assertEqual(record["source_url"],
                         "https://www.sec.gov/Archives/edgar/data/1045810/000104581026000123/fixture-20261130.htm")
        self.assertIn("Period of report: 2026-11-30", record["full_text"])
        self.assertIn("(US Eastern as published by EDGAR)", record["full_text"])
        stamp = model.timestamp(record["published_at"])
        self.assertIsNotNone(stamp.tzinfo)
        self.assertEqual(stamp.year, 2026)

    def test_forms_outside_the_requested_set_are_marked_not_parsed(self):
        records = sources.parse_edgar(edgar_payload())
        self.assertEqual(records[1], {"invalid": "FORM_OUTSIDE_REQUESTED_SET"})

    def test_filing_without_acceptance_time_falls_back_to_filing_date(self):
        payload = json.loads(edgar_payload())
        recent = payload["filings"]["recent"]
        recent["form"] = ["10-Q"]
        recent["acceptanceDateTime"] = [""]
        records = sources.parse_edgar(json.dumps(payload).encode("utf-8"))
        self.assertEqual(len(records), 1)
        self.assertIsNotNone(model.timestamp(records[0]["published_at"]).tzinfo)


class ConditionalFetchTests(unittest.TestCase):
    def test_304_with_etag_raises_source_not_modified(self):
        source = sources.SOURCES["fed"]
        cache = {source.url: {"etag": '"fixture-v1"', "last_modified": None, "fetched_at": STAMP}}
        seen = {}

        def fake_open(request, timeout=None):
            seen["headers"] = dict(request.headers)
            raise HTTPError(request.full_url, 304, "Not Modified", {}, None)

        with patch("urllib.request.OpenerDirector.open", side_effect=fake_open):
            with self.assertRaises(sources.SourceNotModified):
                sources.fetch(source, cache, sleep=lambda seconds: None)
        self.assertIn('"fixture-v1"', str(seen["headers"]))


class ContentAccessTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.config = {"content": {"enabled": True, "max_stories": 5, "timeout_seconds": 1,
                                   "full_text_chars": 1200, "preview_chars": 300}}

    def test_levels_are_measured_and_detail_is_never_invented(self):
        long_page = b"<html><head><title>Fixture</title>" \
                    b"<meta property='og:site_name' content='Fixture Publisher'>" \
                    b"<link rel='canonical' href='https://example.invalid/fixture/canonical'>" \
                    b"</head><body><p>" + (b"fixture word " * 300) + b"</p></body></html>"
        failing = story("fail", LABEL + ": fixture article that fails to load")
        social = story("soc", LABEL + ": fixture social post", source_type="SOCIAL")
        nolink = story("nolink", LABEL + ": fixture without any article link", source_url="")
        pdf = story("pdf", LABEL + ": fixture manual PDF",
                    manual_access={"kind": "PDF", "note": "PDF_TEXT_EXTRACTION_UNAVAILABLE_IN_STDLIB_RUNTIME"})
        alerts = [story("ok", LABEL + ": fixture article that loads"), failing, social, nolink, pdf]

        def fetcher(url, timeout):
            if "fail" in url:
                raise OSError("fixture connection reset")
            return long_page

        summary = content.enrich(alerts, self.config, self.root, fetcher=fetcher)
        by_id = {alert["story_id"]: alert["content"] for alert in alerts}
        self.assertEqual(by_id["ok"]["access_level"], "FULL_TEXT")
        self.assertEqual(by_id["ok"]["publisher_hint"], "Fixture Publisher")
        self.assertEqual(by_id["ok"]["canonical_url"], "https://example.invalid/fixture/canonical")
        self.assertEqual(by_id["fail"]["access_level"], "FAILED")
        self.assertTrue(by_id["fail"]["reason"])
        self.assertEqual(by_id["soc"]["access_level"], "PREVIEW_ONLY")
        self.assertIn("not verification", by_id["soc"]["reason"])
        self.assertEqual(by_id["nolink"]["access_level"], "HEADLINE_ONLY")
        self.assertNotIn("article_excerpt", by_id["nolink"])
        self.assertEqual(by_id["pdf"]["access_level"], "FAILED")
        self.assertEqual(summary["levels"]["FULL_TEXT"], 1)
        self.assertFalse(any("full_text" in entry for entry in by_id.values()))

    def test_budget_exhaustion_is_labelled_not_hidden(self):
        self.config["content"]["max_stories"] = 1
        alerts = [story("first", LABEL + ": first fixture"), story("second", LABEL + ": second fixture",
                                                                  summary=LABEL + ": second summary")]
        content.enrich(alerts, self.config, self.root,
                       fetcher=lambda url, timeout: b"<html><body>" + (b"fixture word " * 300) + b"</body></html>")
        exhausted = [alert["content"] for alert in alerts if alert["story_id"] == "second"][0]
        self.assertEqual(exhausted["access_level"], "PREVIEW_ONLY")
        self.assertIn("FETCH_BUDGET_EXHAUSTED", exhausted["reason"])


class ExtractFactTests(unittest.TestCase):
    def test_periods_figures_prior_values_and_attributed_estimates_stay_separate(self):
        alert = story("earn", "Fixture issuer reports third-quarter revenue of $35.1 billion, up 62% from a year earlier",
                      summary=("Revenue beat the $33.0 billion consensus estimate, according to LSEG data. "
                               "That compared with $30.0 billion previously reported for the prior period."),
                      filing_form="10-Q")
        alert["full_text"] = alert["summary"]
        extract.annotate(alert)
        extraction = alert["extraction"]
        self.assertEqual(extraction["content_type"], "EARNINGS_FILING")
        facts = {fact["field"]: fact for fact in extraction["facts"]}
        self.assertIn("reporting_period", facts)
        self.assertIn("third-quarter", facts["reporting_period"]["value"].lower())
        self.assertIn("reported_figure", facts)
        self.assertIn("35.1", facts["reported_figure"]["value"])
        self.assertIn("attributed_estimate", facts)
        self.assertIn("33.0", facts["attributed_estimate"]["value"])
        self.assertIn("LSEG", facts["attributed_estimate"]["passage"])
        self.assertIn("previous_or_revised_value", facts)
        self.assertIn("30.0", facts["previous_or_revised_value"]["value"])
        self.assertNotIn("30.0", facts["attributed_estimate"]["value"])
        pool = alert["headline"] + "\n" + alert["summary"] + "\n" + alert["full_text"]
        for fact in extraction["facts"]:
            self.assertIn(fact["passage"], pool)

    def test_headline_only_capture_produces_no_article_detail(self):
        alert = story("thin", "Fixture issuer confirms a previously announced completion", summary="",
                      filing_form=None, source_id="fixture_source", source_name="Fixture Source")
        alert["full_text"] = ""
        extract.annotate(alert)
        for fact in alert["extraction"]["facts"]:
            self.assertIn(fact["passage"], alert["headline"])

    def test_social_post_is_an_unverified_claim_not_news(self):
        alert = story("rumour", LABEL + ": fixture account says a deal was signed", provenance="SOCIAL_RUMOUR")
        extract.annotate(alert)
        self.assertEqual(alert["extraction"]["content_type"], "UNVERIFIED_CLAIM")


class FigureFactsTests(unittest.TestCase):
    def test_a_figure_deep_in_a_long_sentence_stays_inside_its_stored_passage(self):
        # The defect this guards: the 300-character cap could truncate a passage so that it no
        # longer contained its own figure, failing validation with INVALID_EVENT_FIGURE.
        alert = story("long", "Fixture headline carries 12 times the usual volume",
                      full_text="The fixture desk wrote " + "filler words here " * 60
                                + "about 12 times above the prior year and expects more.")
        for fact in events.figure_facts(alert):
            self.assertIn(fact["value"], fact["passage"])
        self.assertLessEqual(max(len(fact["passage"]) for fact in events.figure_facts(alert)), 302)

    def test_a_short_sentence_passage_is_stored_verbatim(self):
        alert = {"headline": "Fixture chip sales rose 12 times", "summary": "", "full_text": ""}
        facts = events.figure_facts(alert)
        self.assertEqual(facts[0]["value"], "12 times")
        self.assertEqual(facts[0]["passage"], "Fixture chip sales rose 12 times")


class EventLayerUpgradeTests(unittest.TestCase):
    def test_opinion_is_not_displayed_as_a_new_factual_event(self):
        opinion = named("op", "NVDA", "Opinion: the rally will not last, argues a fixture columnist",
                        extraction={"content_type": "OPINION", "content_type_basis": "fixture basis", "facts": []})
        block, _ = build([opinion])
        event = block["events"][0]
        self.assertEqual(event["content_type"], "OPINION")
        self.assertEqual(carded(block["events"]), [])
        self.assertTrue(any("not a new factual development" in change for change in event["what_changed"]))

    def test_late_discovery_is_flagged_as_newly_discovered_not_backdated(self):
        old = named("old", "NVDA", "Fixture development first published two days ago",
                    published_at=model.iso(NOW - timedelta(hours=30)))
        block, _ = build([old])
        event = block["events"][0]
        self.assertTrue(event.get("newly_discovered"))
        self.assertIn("newly discovered", event.get("discovery_note", "").lower())

    def test_fresh_discovery_is_not_flagged(self):
        fresh = named("fresh", "NVDA", "Fixture development published minutes ago")
        block, _ = build([fresh])
        self.assertFalse(block["events"][0].get("newly_discovered"))


def link_event(event_id, display_state="NEW_EVENT", n_sources=1, pad=0, **extra):
    content_type = extra.pop("content_type", None)
    return {
        "event_id": event_id, "headline": LABEL + ": fixture event " + event_id,
        "lead_story_id": "lead-" + event_id, "story_ids": ["lead-" + event_id], "section": "positive",
        "reader_status": "New development", "update_status": "NEW_EVENT", "content_type": content_type,
        # Mirrors what events.build derives: an argument or an open question is never a card.
        "development_state": extra.pop("development_state",
                                       "COMMENTARY" if content_type in {"OPINION", "RETROSPECTIVE"} else "NEW_DEVELOPMENT"),
        "evidence_status": "MEDIA_REPORT", "relationship": "DIRECT",
        "published_at": STAMP, "first_observed_at": STAMP, "newly_discovered": False,
        "what_changed": [], "display_state": display_state,
        "outlets": {"outlet_count": n_sources, "outlets": ["Fixture Publisher %d" % index for index in range(min(n_sources, 3))],
                    "origins": [], "origin_state": "NOT_STATED"},
        "confirmation_note": "Fixture note: syndicated copies of one report are not independent confirmation.",
        "sources": [{"name": "Fixture Publisher %d" % index, "published_at": STAMP,
                     "url": "https://example.invalid/fixture/%s/%d%s" % (event_id, index, "?pad=" + "x" * pad)}
                    for index in range(n_sources)],
        **extra,
    }


def carded(evs):
    """The same selection the image cards and the link message use, so they cannot drift apart."""
    return events.cards(link_feed(evs))


def link_feed(evs):
    return {"events": {"events": evs}}


class LinksMessageTests(unittest.TestCase):
    def test_only_carded_events_appear_and_nothing_is_truncated(self):
        evs = [link_event("aaaaaaaa1111"), link_event("bbbbbbbb2222", display_state="UNCHANGED"),
               link_event("cccccccc3333")]
        parts = events.links_messages(link_feed(evs), carded(evs), NOW)
        joined = "\n".join(parts)
        self.assertIn("AAAAAAAA", joined)
        self.assertIn("CCCCCCCC", joined)
        self.assertNotIn("BBBBBBBB", joined)
        self.assertNotIn("fixture/bbbbbbbb2222", joined)
        for part in parts:
            self.assertLessEqual(len(part), 3900)
            self.assertLess(len(part), 4096)

    def test_a_live_opinion_is_not_carded_so_it_is_not_linked(self):
        evs = [link_event("ffffffff6666", content_type="OPINION")]
        self.assertEqual(events.links_messages(link_feed(evs), carded(evs), NOW), [])

    def test_oversized_event_splits_at_boundaries_and_keeps_every_url(self):
        evs = [link_event("dddddddd4444", n_sources=40, pad=160)]
        parts = events.links_messages(link_feed(evs), carded(evs), NOW)
        self.assertGreater(len(parts), 1)
        joined = "\n".join(parts)
        for index in range(40):
            self.assertIn("/fixture/dddddddd4444/%d" % index, joined)
        for part in parts:
            self.assertLessEqual(len(part), 3900)
        self.assertIn("[Source list part 1 of %d]" % len(parts), parts[0])
        self.assertIn("(continued)", parts[1])

    def test_no_carded_events_means_no_links_message(self):
        evs = [link_event("eeeeeeee5555", display_state="UNCHANGED")]
        self.assertEqual(events.links_messages(link_feed(evs), carded(evs), NOW), [])


class CausationGuardTests(unittest.TestCase):
    def test_unhedged_causal_claim_is_rejected_and_hedged_claim_passes(self):
        feed = fixture(3)
        draft = synthesis(feed, (0, 1))
        draft["items"][0]["why_it_matters"] = "This fixture announcement caused the shares to fall."
        with self.assertRaisesRegex(model.FeedError, "UNSUPPORTED_CAUSATION_CLAIM"):
            briefing.validate(draft, feed)
        draft["items"][0]["why_it_matters"] = "Whether this caused the fixture move is unknown."
        briefing.validate(draft, feed)


class MarketContextTests(unittest.TestCase):
    CONFIG = {"market_context": {"enabled": True, "provider": "coingecko", "assets": {"BTC": "bitcoin"}}}

    def test_snapshot_reports_provider_window_and_never_claims_total_volume(self):
        payload = json.dumps({"bitcoin": {"usd": 50000, "usd_24h_change": 1.5, "usd_24h_vol": 999}}).encode("utf-8")
        snap = market.snapshot(self.CONFIG, NOW, fetcher=lambda url: payload)
        self.assertEqual(snap["status"], "OK")
        self.assertEqual(snap["instruments"][0]["price_usd"], 50000)
        self.assertIn("never total global market volume", snap["volume_note"])
        self.assertIn("not a consolidated real-time tape", snap["delay_note"])

    def test_failure_is_unavailable_and_the_pipeline_stays_complete(self):
        def broken(url):
            raise OSError("fixture provider down")
        snap = market.snapshot(self.CONFIG, NOW, fetcher=broken)
        self.assertEqual(snap["status"], "UNAVAILABLE")
        self.assertIn("complete without it", snap["note"])

    def test_disabled_provider_is_never_fetched(self):
        snap = market.snapshot({"market_context": {"enabled": False}}, NOW,
                               fetcher=lambda url: self.fail("must not fetch"))
        self.assertEqual(snap["status"], "DISABLED")


class IngestRouteTests(unittest.TestCase):
    def test_exactly_one_payload_kind_is_required(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        with self.assertRaisesRegex(model.FeedError, "INGEST_REQUIRES_EXACTLY_ONE_OF_TEXT_URL_PDF"):
            ingest.submit(root, title="Fixture note", text=LABEL, url="https://example.invalid/a")
        with self.assertRaisesRegex(model.FeedError, "INGEST_REQUIRES_EXACTLY_ONE_OF_TEXT_URL_PDF"):
            ingest.submit(root, title="Fixture note")

    def test_pasted_text_is_stored_as_a_manual_record(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        receipt = ingest.submit(root, title="Fixture pasted note", text=LABEL + ": pasted by the owner",
                                publisher="Fixture Publisher", published=STAMP)
        self.assertEqual(receipt["status"], "STORED")
        files = sorted((root / "data" / "manual").glob("*.json"))
        self.assertEqual(len(files), 1)
        entry = json.loads(files[0].read_text(encoding="utf-8"))
        self.assertEqual(entry["kind"], "TEXT")
        self.assertEqual(entry["publisher"], "Fixture Publisher")


class RegistryTests(unittest.TestCase):
    def test_registry_states_purpose_method_and_exact_disabled_failures(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        reg = sources.registry(root, None)
        rows = {row["id"]: row for row in reg["sources"]}
        self.assertIn("edgar_nvda", rows)
        self.assertTrue(rows["edgar_nvda"]["purpose"])
        self.assertIn("sec.gov", rows["edgar_nvda"]["endpoint"])
        self.assertIn("manual_ingestion", rows)
        self.assertEqual(rows["manual_ingestion"]["endpoint"], "local files")
        for blocked in ("eia", "nasdaq_halts", "amd_ir", "tsmc_pr", "avgo_ir"):
            self.assertEqual(rows[blocked]["last_status"], "DISABLED")
            self.assertTrue(rows[blocked]["last_reason"])
        self.assertNotIn("sec_edgar", rows)


class DirectionReadTests(unittest.TestCase):
    def alerts(self, *impacts, social=0):
        rows = [{"source_type": "NEWS", "provenance": "NEWS_REPORT", "potential_impact": value} for value in impacts]
        rows += [{"source_type": "SOCIAL", "provenance": "SOCIAL_RUMOUR", "potential_impact": "POSITIVE"}] * social
        return {"alerts": rows}

    def test_the_verdict_names_the_leading_side_and_keeps_the_denominator_visible(self):
        read = model.direction_read(self.alerts("NEGATIVE", "NEGATIVE", "NEGATIVE", "NEGATIVE", "POSITIVE", "UNKNOWN"))
        self.assertEqual((read["verdict"], read["balance"]), ("BEARISH LEAN", "negative"))
        self.assertEqual(read["basis"], "MAJORITY_DIRECTION")
        self.assertIn("4 BEARISH", read["text"])
        self.assertIn("1 BULLISH", read["text"])
        self.assertIn("1 UNASSESSED", read["text"])
        self.assertIn("of 6 non-social", read["text"])
        self.assertIn("not a forecast", read["text"])
        # Each tally is stated apart: a mixed story is neither neutral nor an unassessed one.
        spread = model.direction_read(self.alerts("POSITIVE", "POSITIVE", "NEGATIVE", "NEGATIVE", "MIXED",
                                                  "NEUTRAL", "UNKNOWN"))["counts"]
        self.assertEqual((spread["bullish"], spread["bearish"], spread["mixed"], spread["neutral"],
                          spread["unassessed"]), (2, 2, 1, 1, 1))
        self.assertEqual(model.direction_read(self.alerts("POSITIVE", "POSITIVE", "POSITIVE", "NEGATIVE",
                                                          "NEGATIVE", "NEGATIVE", "MIXED"))["verdict"], "MIXED")
        self.assertEqual(model.direction_read(self.alerts("POSITIVE", "POSITIVE", "POSITIVE", "POSITIVE",
                                                          "NEGATIVE", "NEUTRAL"))["verdict"], "BULLISH LEAN")

    def test_one_classified_story_cannot_produce_a_lean(self):
        # Measured on the 2026-12-14 brief: 1 bearish story out of 118 printed "BEARISH LEAN".
        read = model.direction_read(self.alerts(*(["UNKNOWN"] * 117 + ["NEGATIVE"])))
        self.assertEqual(read["verdict"], "INCONCLUSIVE")
        self.assertEqual(read["basis"], "TOO_FEW_CLASSIFIED")
        self.assertIn("1 BEARISH", read["text"])
        self.assertIn("118 non-social", read["text"])
        self.assertNotIn("BEARISH LEAN", read["text"])

    def test_the_floor_is_an_owner_setting(self):
        feed = self.alerts("NEGATIVE", "NEGATIVE", "POSITIVE")
        feed["events"] = {"options": {"direction_min_classified": 2}}
        self.assertEqual(model.direction_read(feed)["verdict"], "BEARISH LEAN")
        feed["events"]["options"]["direction_min_classified"] = 5
        self.assertEqual(model.direction_read(feed)["verdict"], "INCONCLUSIVE")

    def test_a_quiet_scan_is_not_reported_as_bearish(self):
        read = model.direction_read(self.alerts("UNKNOWN", "MIXED", "NEUTRAL", social=2))
        self.assertEqual(read["verdict"], "INCONCLUSIVE")
        self.assertEqual(read["basis"], "NO_ONE_WAY_CLASSIFIED")
        self.assertEqual(read["balance"], "neutral")
        self.assertIn("not a bearish signal", read["text"])
        self.assertIn("3 non-social", read["text"])
        self.assertIn("1 MIXED", read["text"])

    def test_the_header_line_reaches_the_sheet_and_the_links_message(self):
        evs = [link_event("eeeeeeee5555")]
        feed = self.alerts("NEGATIVE", "NEGATIVE", "NEGATIVE", "NEGATIVE", "POSITIVE")
        feed["events"] = {"events": evs, "options": {}}
        direction = model.direction_read(feed)
        meta = {"is_fixture": False, "up": 1, "down": 4, "denominator": 5, "summary_line": "3 new developments",
                "notes": [], "stamp": ["14 Dec 2026 12:00 SGT"], "footer": ["INFORMATION ONLY"], "direction": direction}
        markup = web.sheet_html([], meta)
        self.assertIn("BEARISH LEAN", markup)
        self.assertIn('color:#FB7185', markup)
        self.assertIn("3 new developments", markup)
        joined = "\n".join(events.links_messages(feed, carded(evs), NOW))
        self.assertIn("DIRECTION · BEARISH LEAN", joined)

    def test_a_hostile_verdict_cannot_reach_the_markup(self):
        hostile = {"text": "DIRECTION · <b>x</b> · 2 BEARISH ▼", "verdict": "<b>x</b>", "balance": "negative",
                   "counts": {"positive": 0, "negative": 2, "other": 1}}
        markup = web.sheet_html([], {"is_fixture": False, "up": 0, "down": 2, "denominator": 2,
                                     "summary_line": "3 new events", "notes": [], "stamp": [""],
                                     "footer": [""], "direction": hostile})
        self.assertNotIn("<script>", markup)
        self.assertIn("&lt;b&gt;x&lt;/b&gt;", markup)

    def test_the_pillow_header_carries_the_same_read(self):
        feed = fixture(9)
        read = model.direction_read(feed)
        self.assertEqual(read["verdict"], "MIXED")
        feed["briefing"] = synthesis(feed, (0, 1))
        result = render.render_feed(feed, Path(self.enterContext(tempfile.TemporaryDirectory())),
                                    render_options={"engine": "pillow"})
        self.assertIn("DIRECTION · MIXED", visible_text(result))

    def test_the_verdict_row_sits_inside_each_card(self):
        card = {"direction": "NEGATIVE", "tickers": ["$NVDA"], "headline": "head", "impact": "why",
                "source": "CNBC · 10 Dec 21:00 SGT", "badge": None, "accent": None,
                "direction_line": render._direction_statement("NEGATIVE", social=False, explained=False)}
        markup = web.sheet_html([card], {"is_fixture": False, "up": 0, "down": 1, "denominator": 1,
                                         "summary_line": "1 new event", "notes": [], "stamp": [""], "footer": [""]})
        self.assertIn('<span class="lb">DIRECTION</span><b style="color:#F43F5E">▼ BEARISH — '
                      'a classification rule matched the captured claim; not a forecast</b>', markup)
        hostile = dict(card, direction_line='</b><script>alert(1)</script>')
        escaped = web.sheet_html([hostile], {"is_fixture": False, "up": 0, "down": 1, "denominator": 1,
                                             "summary_line": "", "notes": [], "stamp": [""], "footer": [""]})
        self.assertNotIn("<script>", escaped)
        self.assertIn("&lt;/b&gt;&lt;script&gt;", escaped)
        self.assertIn("● WATCH — the captured claim does not support a price direction",
                      render._direction_statement("UNKNOWN", social=False, explained=False))
        self.assertIn("● WATCH — no direction supported",
                      render._direction_statement("UNKNOWN", social=False, explained=True))
        self.assertIn("classified, not verified", render._direction_statement("POSITIVE", social=True, explained=False))

    def test_the_pillow_card_row_names_the_basis_not_a_forecast(self):
        feed = fixture(3)
        feed["briefing"] = synthesis(feed, (0, 1))
        result = render.render_feed(feed, Path(self.enterContext(tempfile.TemporaryDirectory())),
                                    render_options={"engine": "pillow"})
        text = " ".join(visible_text(result).split())
        self.assertIn("MIXED — a classification rule matched the captured claim; not a forecast", text)
        roles = [block["role"] for block in result["pages"][0]["blocks"]]
        self.assertIn("briefing_direction", roles)
        self.assertIn("BEARISH", Path(result["report_path"]).read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
