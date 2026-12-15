import copy
import unittest

from radar import events, model
from radar.model import FeedError

from .test_render import LABEL, fixture

STAMP = "2026-12-07T14:00:00+00:00"
NOW = model.timestamp(STAMP)

BASE = fixture(1)["alerts"][0]


def story(story_id, headline, summary=None, **overrides):
    """A labelled fixture story; nothing here is market data."""
    alert = copy.deepcopy(BASE)
    alert.update({
        "alert_id": "fixture-" + story_id, "story_id": story_id, "origin_ref": "origin-" + story_id,
        "headline": headline,
        "summary": summary if summary is not None else "%s: %s" % (LABEL, headline),
        "full_text": "%s\n%s\n%s" % (LABEL, headline, summary or headline),
        "source_url": "https://example.invalid/fixture/" + story_id,
        "published_at": STAMP, "first_observed_at": STAMP,
        "scope": "SYMBOL", "symbols": [], "topics": {},
        "selection": {"headline_symbols": [], "publisher_entity": None, "ticker_basis": None},
    })
    alert.update(overrides)
    return alert


def feed_of(alerts):
    feed = fixture(1)
    feed["alerts"] = alerts
    feed["counts"]["unique_stories"] = len(alerts)
    return feed


def build(alerts, history=None, now=NOW, config=None):
    block, history_out = events.build(feed_of(alerts), config or {}, history or {}, now)
    return block, history_out


def named(story_id, symbol, headline, **overrides):
    selection = {"headline_symbols": [symbol], "publisher_entity": None, "ticker_basis": None}
    return story(story_id, headline, symbols=[symbol], selection=selection, **overrides)


class GroupingTests(unittest.TestCase):
    def test_unrelated_stories_never_share_a_card(self):
        block, _ = build([
            named("india", "NVDA", "Nvidia opens a new design centre in India"),
            named("buyback", "NVDA", "Nvidia completes its approved share repurchase programme"),
            story("bitcoin", "Bitcoin liquidations top one billion dollars in a single session"),
        ])
        self.assertEqual(block["counts"]["events"], 3)
        self.assertEqual([event["article_count"] for event in block["events"]], [1, 1, 1])
        self.assertEqual(len({event["event_id"] for event in block["events"]}), 3)

    def test_one_report_repeated_by_outlets_is_one_event_and_not_confirmed(self):
        headline = "Nvidia confirms a supply constraint for its newest accelerator"
        block, _ = build([
            named("wire", "NVDA", headline, source_name="Fixture wire"),
            named("copy", "NVDA", headline, source_name="Fixture aggregator",
                  source_url="https://example.invalid/fixture/copy"),
        ])
        self.assertEqual(block["counts"]["events"], 1)
        event = block["events"][0]
        self.assertEqual(event["article_count"], 2)
        self.assertEqual(block["counts"]["article_mentions"], 2)
        self.assertFalse(event["independent_confirmation"])
        self.assertIn("not independent confirmation", event["confirmation_note"])
        self.assertEqual(sorted(source["name"] for source in event["sources"]),
                         ["Fixture aggregator", "Fixture wire"])
        self.assertEqual(sorted(source["story_id"] for source in event["sources"]), ["copy", "wire"])

    def test_a_social_post_about_a_wire_story_stays_a_separate_event(self):
        headline = "Nvidia confirms a supply constraint for its newest accelerator"
        block, _ = build([
            named("wire", "NVDA", headline),
            named("post", "NVDA", headline, source_type="SOCIAL", provenance="SOCIAL_RUMOUR"),
        ])
        self.assertEqual(block["counts"]["events"], 2)
        self.assertEqual({event["section"] for event in block["events"]}, {"positive", "social"})

    def test_an_unverifiable_pair_is_recorded_as_kept_separate(self):
        block, _ = build([
            named("first", "NVDA", "Nvidia confirms a supply constraint for its newest accelerator"),
            named("second", "NVDA", "Nvidia chip demand stays strong into next year"),
        ])
        self.assertEqual(block["counts"]["events"], 2)
        separations = [entry for event in block["events"] for entry in event["kept_separate"]]
        self.assertTrue(separations)
        self.assertEqual(separations[0]["kept_separate"], "WORDING_TOO_DIFFERENT")


class UpdateDetectionTests(unittest.TestCase):
    def test_a_repeated_scan_reports_unchanged_instead_of_a_new_event(self):
        alerts = [named("wire", "NVDA", "Nvidia confirms a supply constraint for its newest accelerator"),
                  story("macro", "Federal Reserve holds its policy rate steady")]
        first, history = build(alerts)
        self.assertEqual(first["counts"]["new_events"], 2)
        second, history = build(alerts, history)
        self.assertEqual(second["counts"]["new_events"], 0)
        self.assertEqual(second["counts"]["unchanged"], 2)
        self.assertEqual(second["counts"]["publisher_edits"], 0)
        self.assertEqual([event["display_state"] for event in second["events"]], ["SUPPRESSED", "SUPPRESSED"])
        third, _ = build(alerts, history)
        self.assertEqual(third["counts"]["unchanged"], 2)

    def test_history_survives_a_change_in_story_order(self):
        alerts = [named("a", "NVDA", "Nvidia confirms a supply constraint for its newest accelerator"),
                  named("b", "AMD", "AMD raises its data centre outlook"),
                  story("c", "Oil prices fall as inventories build")]
        first, history = build(alerts)
        second, _ = build(list(reversed(alerts)), history)
        self.assertEqual(second["counts"]["unchanged"], 3)
        self.assertEqual(second["counts"]["publisher_edits"], 0)
        self.assertEqual({event["event_id"] for event in first["events"]},
                         {event["event_id"] for event in second["events"]})

    def test_a_new_figure_in_the_capture_is_a_meaningful_update(self):
        alert = named("wire", "NVDA", "Nvidia confirms a supply constraint for its newest accelerator")
        _, history = build([alert])
        developed = copy.deepcopy(alert)
        developed["full_text"] += "\nNvidia now expects 4.2 billion dollars of affected revenue, about 18% of the quarter."
        block, _ = build([developed], history)
        event = block["events"][0]
        self.assertEqual(event["update_status"], "MEANINGFUL_UPDATE")
        self.assertEqual(event["display_state"], "MEANINGFUL_UPDATE")
        self.assertEqual(block["counts"]["meaningful_updates"], 1)
        self.assertIn("4.2 billion", event["what_changed"][0])

    def test_an_extra_outlet_is_not_a_new_event(self):
        headline = "Nvidia confirms a supply constraint for its newest accelerator"
        _, history = build([named("wire", "NVDA", headline)])
        block, _ = build([named("wire", "NVDA", headline),
                          named("later", "NVDA", headline, source_name="Fixture second outlet")], history)
        event = block["events"][0]
        self.assertEqual(block["counts"]["events"], 1)
        self.assertEqual(block["counts"]["new_events"], 0)
        self.assertNotEqual(event["update_status"], "NEW_EVENT")
        self.assertEqual(event["article_count"], 2)
        self.assertIn("not independent confirmation", event["confirmation_note"])

    def test_a_new_article_about_a_different_event_stays_new(self):
        _, history = build([named("wire", "NVDA", "Nvidia confirms a supply constraint for its newest accelerator")])
        block, _ = build([named("wire", "NVDA", "Nvidia confirms a supply constraint for its newest accelerator"),
                          named("other", "NVDA", "Nvidia starts a new robotics partnership")], history)
        self.assertEqual(block["counts"]["events"], 2)
        self.assertEqual(block["counts"]["new_events"], 1)


class EvidenceAndAgeTests(unittest.TestCase):
    def test_an_unverified_claim_keeps_its_status(self):
        block, _ = build([story("rumour", "Nvidia is said to be cutting prices", source_type="SOCIAL",
                                provenance="SOCIAL_RUMOUR", source_name="Fixture social")])
        event = block["events"][0]
        self.assertEqual(event["evidence_status"], "UNVERIFIED_CLAIM")
        self.assertIn("do not confirm it", event["evidence_basis"])
        self.assertEqual(block["counts"]["unverified_claims"], 1)
        self.assertNotIn("BULLISH", block["summary_line"])

    def test_an_official_publisher_establishes_the_announcement_only(self):
        block, _ = build([story("ir", "Nvidia announces its fourth quarter results", provenance="PRIMARY_SOURCE",
                                source_name="Fixture newsroom")])
        event = block["events"][0]
        self.assertEqual(event["evidence_status"], "PRIMARY_SOURCE")
        self.assertIn("not independent proof", event["evidence_basis"])

    def test_an_old_story_fetched_today_keeps_its_original_age(self):
        block, _ = build([story("old", "A long running investigation continues",
                                published_at="2026-12-06T10:00:00+00:00", first_observed_at=STAMP)])
        event = block["events"][0]
        self.assertEqual(event["age_minutes"], 1680)
        self.assertEqual(event["display_state"], "BACKGROUND")
        self.assertEqual(events.age_text(event, NOW), "Published 1d ago")
        self.assertEqual(event["first_observed_at"], STAMP)

    def test_a_missing_publication_time_is_said_plainly(self):
        block, _ = build([story("undated", "An undated capture with no publication time", published_at=None)])
        event = block["events"][0]
        self.assertIsNone(event["age_minutes"])
        self.assertEqual(events.age_text(event, NOW), "Publication time unknown")

    def test_the_summary_line_uses_actual_counts_and_allows_a_quiet_briefing(self):
        block, _ = build([named("wire", "NVDA", "Nvidia confirms a supply constraint for its newest accelerator")])
        self.assertEqual(block["summary_line"], "1 new development")
        _, history = build([named("wire", "NVDA", "Nvidia confirms a supply constraint for its newest accelerator")])
        quiet, _ = build([named("wire", "NVDA", "Nvidia confirms a supply constraint for its newest accelerator")], history)
        self.assertIn("unchanged", quiet["summary_line"])
        self.assertNotIn("new event", quiet["summary_line"])


class TickerAccuracyTests(unittest.TestCase):
    def test_topic_derived_tickers_are_rejected_by_validation(self):
        feed = fixture(1)
        feed["alerts"][0]["selection"] = {"kind": "REPORTED_NEWS", "headline_symbols": [], "reference": "selection-v1",
                                          "evidence": ["Fixture event 00"],
                                          "ticker_basis": {"NVDA": "US chip export controls"}}
        with self.assertRaisesRegex(ValueError, "TOPIC_TICKERS_NO_LONGER_ASSIGNED"):
            model.validate_feed(feed)

    def test_topic_exposure_is_labelled_indirect_and_never_a_named_symbol(self):
        alert = story("friction", "US chip export controls tighten again")
        alert["topic_exposure"] = {"china_tech_friction": {
            "symbols": ["AMD"], "evidence": "US chip export controls",
            "explanation": "Possible indirect exposure only; the capture does not name AMD.",
            "reference": "topic-exposure-v1"}}
        block, _ = build([alert])
        event = block["events"][0]
        self.assertEqual(event["symbols"], [])
        self.assertEqual(event["indirect_symbols"], ["AMD"])
        self.assertEqual(event["relationship"], "INDIRECT")
        self.assertIn("does not name AMD", event["relationship_basis"])

    def test_an_exposed_symbol_validates_as_indirect_but_never_as_direct(self):
        # Measured live on 2026-12-14: an exposure-derived indirect tag is legitimate, so the
        # validator must accept it, while a ticker the capture never names must stay rejected.
        alert = story("friction", "US chip export controls tighten again")
        alert["topic_exposure"] = {"china_tech_friction": {
            "symbols": ["AMD"], "evidence": "US chip export controls",
            "explanation": "Possible indirect exposure only; the capture does not name AMD.",
            "reference": "topic-exposure-v1"}}
        feed = feed_of([alert])
        block, _ = events.build(feed, {}, {}, NOW)
        feed["events"] = block
        model.validate_events(block, feed)
        block["events"][0]["symbols"] = ["AMD"]
        with self.assertRaisesRegex(FeedError, "EVENT_SYMBOL_NOT_CAPTURED"):
            model.validate_events(block, feed)
        block["events"][0]["symbols"] = []
        block["events"][0]["indirect_symbols"] = ["INVENTED"]
        with self.assertRaisesRegex(FeedError, "EVENT_INDIRECT_SYMBOL_NOT_CAPTURED"):
            model.validate_events(block, feed)

    def test_a_company_own_feed_tags_that_company_directly(self):
        alert = story("ownfeed", "A quarterly results release from the company newsroom",
                      provenance="PRIMARY_SOURCE", source_name="Fixture newsroom")
        alert["selection"]["publisher_entity"] = {"symbol": "NVDA", "basis": "Published by the company itself.",
                                                 "reference": "publisher-entity-mapping-v1"}
        block, _ = build([alert])
        event = block["events"][0]
        self.assertEqual(event["indirect_symbols"], [])
        self.assertEqual(event["relationship"], "DIRECT")
        self.assertEqual(block["counts"]["direct_watchlist"], 1)

    def test_a_macro_story_is_not_given_a_watchlist_ticker(self):
        block, _ = build([story("rates", "Federal Reserve holds its policy rate steady", scope="MARKET_WIDE")])
        event = block["events"][0]
        self.assertEqual(event["symbols"], [])
        self.assertEqual(event["relationship"], "MACRO")


class LinksMessageTests(unittest.TestCase):
    def feed_with_events(self, alerts):
        feed = feed_of(alerts)
        feed["events"], _ = events.build(feed, {}, {}, NOW)
        return feed

    def test_the_links_message_carries_card_ids_and_clickable_sources(self):
        feed = self.feed_with_events([named("wire", "NVDA", "Nvidia confirms a supply constraint")])
        message = events.links_message(feed, events.cards(feed), NOW)
        anchor = feed["events"]["events"][0]["event_id"][:8].upper()
        self.assertIn("C1 · " + anchor, message)
        self.assertIn("https://example.invalid/fixture/wire", message)
        self.assertIn("PUBLISHED ", message)
        self.assertIn("FIRST CAPTURED ", message)
        self.assertLessEqual(len(message), 4096)

    def test_a_card_identifier_appears_in_both_the_card_and_the_links(self):
        # The defect this guards: images carried a briefing hash while the text message listed
        # display_events under an unrelated identifier, so no card could be traced to its links.
        feed = self.feed_with_events([named("wire", "NVDA", "Nvidia confirms a supply constraint")])
        cards = events.cards(feed)
        message = events.links_message(feed, cards, NOW)
        self.assertEqual(cards[0]["card_id"], "C1")
        self.assertIn("[%s · %s]" % (cards[0]["card_id"], cards[0]["anchor"]), message)

    def test_a_captured_url_is_never_followed_or_rewritten(self):
        alert = story("odd", "A capture with an awkward link",
                      source_url="https://example.invalid/a?b=1&c=<script>")
        feed = self.feed_with_events([alert])
        message = events.links_message(feed, events.cards(feed), NOW)
        self.assertIn(alert["source_url"], message)


if __name__ == "__main__":
    unittest.main()
