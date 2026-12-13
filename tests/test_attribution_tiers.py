"""Publisher-vs-channel attribution, selection tiers and sheet header behaviour."""

import unittest
from types import SimpleNamespace

from radar import events, render, sources, web


class PublisherAttributionTests(unittest.TestCase):
    def test_aggregator_feed_keeps_the_article_publisher_separate(self):
        source = SimpleNamespace(kind="NEWS", name="Yahoo Finance RSS")
        record = {"source_url": "https://www.thestreet.com/technology/some-article?.tsrc=rss"}
        self.assertEqual(sources.publisher_name(record, source), "TheStreet")

    def test_primary_endpoint_is_its_own_publisher(self):
        source = SimpleNamespace(kind="PRIMARY", name="NVIDIA Newsroom")
        record = {"source_url": "https://nvidianews.nvidia.com/news/x"}
        self.assertEqual(sources.publisher_name(record, source), "NVIDIA Newsroom")

    def test_telegram_publisher_is_the_handle(self):
        source = SimpleNamespace(kind="SOCIAL", name="Telegram @watcherguru")
        record = {"source_url": "https://t.me/WatcherGuru/16748"}
        self.assertEqual(sources.publisher_name(record, source), "@WatcherGuru")

    def test_card_source_tag_shows_the_publisher_not_the_channel(self):
        alert = {"credibility": {"tier": "WIRE"}, "published_at": None,
                 "publisher": "TheStreet", "source_name": "Yahoo Finance RSS"}
        self.assertTrue(render._card_source({"s": alert}, ["s"]).startswith("TheStreet"))


class UnknownNoteTests(unittest.TestCase):
    def member(self, publisher):
        return {"source_name": "channel", "publisher": publisher}

    def test_unverified_claim_names_its_carrier(self):
        note = events._unknown_note("UNVERIFIED_CLAIM", [self.member("@watcherguru")], True)
        self.assertIn("@watcherguru", note)
        self.assertIn("no primary document or second report captured", note)

    def test_single_outlet_report_names_the_missing_corroboration(self):
        note = events._unknown_note("MEDIA_REPORT", [self.member("CoinDesk")], False)
        self.assertIn("Single outlet (CoinDesk)", note)
        self.assertIn("no concrete figures", note)

    def test_primary_source_note_limits_what_it_proves(self):
        note = events._unknown_note("PRIMARY_SOURCE", [self.member("NVIDIA Newsroom")], True)
        self.assertIn("not independently verified", note)


class TierRowTests(unittest.TestCase):
    def event(self, event_id, display, evidence, url, headline):
        return {"event_id": event_id, "lead_story_id": event_id + "-lead", "headline": headline,
                "display_state": display, "evidence_status": evidence,
                "sources": [{"name": "channel", "publisher": "Outlet-" + event_id, "url": url}],
                "published_at": "2026-12-13T10:00:00+00:00"}

    def feed(self, events_list):
        return {"generated_at": "2026-12-13T12:00:00+00:00",
                "events": {"events": events_list},
                "alerts": []}

    def test_background_and_opinion_rows_are_labelled_digest(self):
        feed = self.feed([self.event("a", "BACKGROUND", "MEDIA_REPORT", "https://x.com/n", "Older story"),
                          self.event("b", "NEW_EVENT", "MEDIA_REPORT", "https://x.com/opinion/n", "Opinion")])
        alerts = {event["lead_story_id"]: {} for event in feed["events"]["events"]}
        rows = render._tier_rows(feed, alerts, set())
        self.assertEqual([row["label"] for row in rows], ["OLDER CONTEXT", "ANALYSIS / OPINION"])
        self.assertEqual({row["kind"] for row in rows}, {"digest"})

    def test_unverified_claim_row_keeps_its_own_tier(self):
        feed = self.feed([self.event("a", "NEW_EVENT", "UNVERIFIED_CLAIM", "https://t.me/x/1", "Claim")])
        alerts = {event["lead_story_id"]: {} for event in feed["events"]["events"]}
        rows = render._tier_rows(feed, alerts, set())
        self.assertEqual([(row["kind"], row["label"]) for row in rows], [("unverified", "UNVERIFIED CLAIM")])

    def test_shown_stories_and_caps(self):
        listed = [self.event("e%d" % i, "BACKGROUND", "MEDIA_REPORT", "https://x.com/n", "H%d" % i) for i in range(6)]
        feed = self.feed(listed)
        alerts = {event["lead_story_id"]: {} for event in listed}
        rows = render._tier_rows(feed, alerts, {listed[0]["lead_story_id"]})
        self.assertEqual(len(rows), 4)
        self.assertNotIn(listed[0]["lead_story_id"], [row["story_ids"][0] for row in rows])


class SheetHeaderTests(unittest.TestCase):
    META = {"is_fixture": False, "up": 0, "down": 0, "denominator": 0,
            "summary_line": "1 new event", "notes": [], "stamp": ["x SGT"], "footer": ["y"]}

    def test_continuation_header_is_slim_and_drops_the_summary(self):
        markup = web.sheet_html([], self.META, slim=True)
        self.assertIn('masthead slim', markup)
        self.assertNotIn('<section class="summary">', markup)

    def test_first_page_keeps_the_summary_and_no_directional_bar_line(self):
        markup = web.sheet_html([], self.META)
        self.assertIn('<section class="summary">', markup)
        self.assertNotIn("directional evidence bar", markup)
        self.assertNotIn("summary-note", markup)


if __name__ == "__main__":
    unittest.main()
