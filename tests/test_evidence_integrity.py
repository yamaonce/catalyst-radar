"""Regression cases for the evidence-integrity spec.

Every story here is a labelled fixture built on `tests.test_render.fixture`; nothing in this file is
market data, and no case may contact a network or a delivery channel. Each test names the defect it
exists to keep out, so a future simplification has to argue with it explicitly.
"""

import copy
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from radar import events, model, render
from radar.events import _clip, capture_pool

from .test_briefing import synthesis
from .test_events import NOW, build, feed_of, named as named_story, story as raw_story
from .test_render import LABEL, fixture


def labelled(alert):
    """`test_events.story()` keeps selection minimal; a feed that must validate needs its selection kind."""
    alert["selection"] = {**(alert.get("selection") or {}), "kind": "REPORTED_NEWS", "evidence": [],
                          "reference": "briefing-selection-v1"}
    return alert


def story(*args, **kwargs):
    return labelled(raw_story(*args, **kwargs))


def named(*args, **kwargs):
    return labelled(named_story(*args, **kwargs))


def with_events(alerts, history=None, config=None):
    """A feed carrying its own event block, which is how `cli` and the renderer see it."""
    feed = feed_of(alerts)
    block, _ = events.build(feed, config or {}, history or {}, NOW)
    feed["events"] = block
    return feed


class EventIdentityTests(unittest.TestCase):
    def test_the_same_company_with_two_developments_stays_two_cards(self):
        block, _ = build([
            named("outage", "NVDA", "Nvidia reports a fab outage that halts accelerator output"),
            named("buyback", "NVDA", "Nvidia completes a four billion dollar share repurchase"),
        ])
        self.assertEqual(block["counts"]["events"], 2)
        self.assertEqual(sorted(event["lead_story_id"] for event in block["events"]), ["buyback", "outage"])
        for event in block["events"]:
            self.assertEqual(event["article_count"], 1)
        self.assertNotIn(block["events"][0]["research"]["new_fact"], block["events"][1]["research"]["new_fact"])

    def test_a_shared_theme_cannot_move_facts_between_developments(self):
        chain = {"page_publisher": "Fixture wire", "collected_from": "Fixture wire", "collected_from_id": "wire",
                 "collected_via": "registered feed endpoint", "origin_claimed": None, "origin_state": "NOT_STATED",
                 "syndicated": False, "reference": "provenance-chain-v1", "note": "fixture"}
        first = story("tariff", "US tariff action widens on imported chips",
                      "The United States widened tariff action on imported chips.", topics={"TRADE": "chip friction"})
        second = story("licence", "A chipmaker files an export licence renewal",
                       "A chipmaker filed an export licence renewal with the commerce department.",
                       topics={"TRADE": "chip friction"})
        for alert in (first, second):
            alert["provenance_chain"] = chain
        block, _ = build([first, second])
        self.assertEqual(block["counts"]["events"], 2, "a shared topic tag is not an identity")
        for event in block["events"]:
            lead_id = event["lead_story_id"]
            pool = " ".join(capture_pool(next(a for a in [first, second] if a["story_id"] == lead_id)).split())
            self.assertIn(" ".join(event["research"]["new_fact"].split()), pool)
            self.assertEqual(event["research"]["new_fact_story_id"], lead_id)

    def test_a_macro_release_cannot_inherit_an_incident_unknown(self):
        macro = story("ppi", "US producer prices rise 1.4 percent in November",
                      "Producer prices rose 1.4 percent in November, the labour department said.",
                      scope="MARKET_WIDE")
        # The word exists in the capture, but far from the claim the story is actually about.
        macro["full_text"] = "\n".join([LABEL, macro["headline"], macro["summary"],
                                        "An earlier section of this release describes a 2019 port outage.",
                                        "Shipping disruptions from that outage have since been resolved."])
        block, _ = build([macro])
        event = block["events"][0]
        for key in ("materiality_gap", "next_check"):
            self.assertNotIn("outage", (event["research"][key] or "").lower())
        self.assertEqual(event["card_review"]["state"], "PASS")


class TimestampTests(unittest.TestCase):
    def test_first_observed_survives_a_rerun_of_the_same_capture(self):
        alerts = [named("wire", "NVDA", "Nvidia confirms a supply constraint for its newest accelerator")]
        first, history = build(alerts, now=NOW)
        observed = first["events"][0]["first_observed_at"]
        later = model.timestamp("2026-12-07T18:00:00+00:00")
        second, _ = build(alerts, history=history, now=later)
        event = second["events"][0]
        self.assertEqual(event["first_observed_at"], observed)
        self.assertNotEqual(event["first_observed_at"], model.iso(later))
        self.assertEqual(event["update_status"], "UNCHANGED")
        self.assertNotEqual(event["development_state"], "NEW_DEVELOPMENT")

    def test_an_unstated_publisher_update_is_never_borrowed_from_publication(self):
        alert = named("wire", "NVDA", "Nvidia confirms a supply constraint for its newest accelerator")
        self.assertNotIn("publisher_updated_at", alert)
        event = build([alert])[0]["events"][0]
        self.assertIsNone(event["publisher_updated_at"])
        line = events.timestamps_line(event)
        self.assertIn("PUBLISHER UPDATE NOT STATED", line)
        self.assertNotIn("%s · PUBLISHER UPDATE %s" % (event["published_at"], event["published_at"]), line)

    def test_a_card_stamps_the_newest_report_and_keeps_each_source_time(self):
        early = named("early", "NVDA", "Nvidia confirms a supply constraint for its newest accelerator",
                      published_at="2026-12-07T10:00:00+00:00", source_name="Fixture wire")
        late = copy.deepcopy(early)
        late.update(story_id="late", alert_id="fixture-late", origin_ref="origin-late",
                    source_name="Fixture syndicator", source_url="https://example.invalid/fixture/late",
                    published_at="2026-12-07T13:00:00+00:00", published_at_basis="RSS:pubDate")
        event = build([early, late])[0]["events"][0]
        self.assertEqual(event["published_at"], "2026-12-07T13:00:00+00:00")
        self.assertEqual(event["published_at_basis"], "RSS:pubDate")
        self.assertEqual(sorted((source["story_id"], source["published_at"]) for source in event["sources"]),
                         [("early", "2026-12-07T10:00:00+00:00"), ("late", "2026-12-07T13:00:00+00:00")])
        self.assertEqual(event["research"]["new_fact_story_id"], event["lead_story_id"])


class ProvenanceTests(unittest.TestCase):
    def test_a_credited_origin_is_kept_without_claiming_its_report_was_captured(self):
        alert = named("reprint", "NVDA", "Nvidia supply constraint persists, according to the Financial Times")
        alert["provenance_chain"] = {"page_publisher": "Fixture syndicator", "collected_from": "Fixture syndicator",
                                     "collected_from_id": "syndicator", "collected_via": "registered feed endpoint",
                                     "origin_claimed": "Financial Times", "origin_state": "STATED",
                                     "syndicated": True, "reference": "provenance-chain-v1", "note": "fixture"}
        event = build([alert])[0]["events"][0]
        tally = event["outlets"]
        self.assertEqual(tally["origins"], ["Financial Times"])
        self.assertEqual(tally["origin_state"], "STATED")
        self.assertEqual(tally["origin_captured"], "NO")
        # One credited origin, however many copies carried it, is one named origin — not independence.
        self.assertEqual(tally["independence_state"], "SINGLE_NAMED_ORIGIN")
        self.assertEqual(tally["outlet_count"], 1)
        self.assertIn("only the copy that credits Financial Times was captured", event["research"]["materiality_gap"])
        self.assertIn("the credited origin's own report was not captured", event["confirmation_note"])

    def test_repeat_coverage_from_one_origin_is_not_independence(self):
        headline = "Nvidia confirms a supply constraint for its newest accelerator"
        chain = {"page_publisher": "Fixture wire", "collected_from": "Fixture wire", "collected_from_id": "wire",
                 "collected_via": "registered feed endpoint", "origin_claimed": "Reuters", "origin_state": "STATED",
                 "syndicated": True, "reference": "provenance-chain-v1", "note": "fixture"}
        first = named("a", "NVDA", headline, source_name="Fixture syndicator A")
        second = named("b", "NVDA", headline, source_name="Fixture syndicator B")
        for alert in (first, second):
            alert["provenance_chain"] = copy.deepcopy(chain)
        event = build([first, second])[0]["events"][0]
        self.assertEqual(event["outlets"]["reports_captured"], 2)
        self.assertEqual(event["outlets"]["independent_origins"], 1)
        self.assertEqual(event["outlets"]["independence_state"], "SINGLE_NAMED_ORIGIN")
        self.assertFalse(event["independent_confirmation"])


    def test_a_feed_stamp_ahead_of_our_observation_is_disclosed_not_withheld(self):
        alert = named("wire", "NVDA", "Nvidia confirms a supply constraint for its newest accelerator",
                      published_at="2026-12-07T15:00:00+00:00", first_observed_at="2026-12-07T14:00:00+00:00")
        event = build([alert], now=model.timestamp("2026-12-07T16:00:00+00:00"))[0]["events"][0]
        self.assertIn("OBSERVED_BEFORE_PUBLICATION", event["time_flags"])
        self.assertEqual(event["card_review"]["state"], "PASS")
        self.assertIn("IMPRECISE_PUBLICATION_TIME", event["card_review"]["reasons"])

    def test_a_publication_stamp_that_cannot_be_true_withholds_the_card(self):
        alert = named("wire", "NVDA", "Nvidia confirms a supply constraint for its newest accelerator",
                      published_at="2026-12-07T18:00:00+00:00")
        event = build([alert])[0]["events"][0]
        self.assertIn("PUBLICATION_IN_THE_FUTURE", event["time_flags"])
        self.assertEqual(event["card_review"]["state"], "WITHHELD")
        self.assertIn("IMPOSSIBLE_TIMESTAMP_ORDER", event["card_review"]["reasons"])


class QuantityTests(unittest.TestCase):
    def figures(self, summary):
        alert = story("quant", "A utility reports its quarterly figures", summary)
        return build([alert])[0]["events"][0]["figures"]

    @staticmethod
    def kind_of(figures, token):
        return next(fact["kind"] for fact in figures if token in fact["value"])

    def test_money_percent_points_basis_points_counts_durations_dates_multiples_are_distinct(self):
        figures = self.figures(
            "Capital spending was $5.3 million, up 1.4 percent, a rise of 20 percentage points after "
            "15 basis points, across 5,400 workers, for 90 days, at a 12x multiple, ending January 18.")
        self.assertEqual(self.kind_of(figures, "5.3 million"), "MONEY")
        self.assertEqual(self.kind_of(figures, "1.4 percent"), "PERCENT")
        self.assertEqual(self.kind_of(figures, "percentage points"), "PERCENTAGE_POINT")
        self.assertEqual(self.kind_of(figures, "basis points"), "BASIS_POINT")
        self.assertEqual(self.kind_of(figures, "5,400"), "COUNT")
        self.assertEqual(self.kind_of(figures, "90 days"), "DURATION")
        self.assertEqual(self.kind_of(figures, "12x"), "MULTIPLE")
        date = next(fact for fact in figures if fact["kind"] == "DATE")
        self.assertEqual(date["value"], "January 18")
        self.assertEqual(date["precision"], "YEAR_NOT_STATED")

    def test_a_reported_target_is_never_stored_as_an_observed_outcome(self):
        figures = self.figures("The company is targeting 40 billion dollars of revenue next year, "
                               "according to its chief executive.")
        self.assertTrue(figures)
        for fact in figures:
            self.assertEqual(fact["state"], "FORWARD_CLAIM")


class SelectionParityTests(unittest.TestCase):
    def test_the_images_and_the_source_message_carry_the_same_cards(self):
        alerts = [named("a", "NVDA", "Nvidia confirms a supply constraint for its newest accelerator"),
                  named("b", "AAPL", "Apple raises its annual outlook for services revenue"),
                  story("macro", "US producer prices rise 1.4 percent in November",
                        "Producer prices rose 1.4 percent in November, the labour department said.",
                        scope="MARKET_WIDE")]
        feed = with_events(alerts)
        cards = events.cards(feed)
        self.assertTrue(cards)
        message = "\n".join(events.links_messages(feed, cards, NOW))
        for card in cards:
            self.assertIn("[%s · %s]" % (card["card_id"], card["anchor"]), message)
        carded = {event_id for card in cards for event_id in card["event_ids"]}
        for event in feed["events"]["events"]:
            self.assertEqual(event["event_id"] in carded, event["event_id"] not in
                             {entry["event_id"] for entry in feed["events"]["withheld"]})
        self.assertNotIn("not carded", message)

    def test_an_untraceable_card_is_withheld_without_blocking_a_valid_one(self):
        good = named("good", "NVDA", "Nvidia confirms a supply constraint for its newest accelerator")
        bad = named("bad", "AAPL", "Apple raises its annual outlook for services revenue")
        original = capture_pool

        def tampered(alert):
            return "nothing that matches the card rows" if alert["story_id"] == "bad" else original(alert)

        with mock.patch.object(events, "capture_pool", side_effect=tampered):
            block, _ = build([good, bad])
        self.assertEqual(block["counts"]["cards_withheld"], 1)
        self.assertEqual(block["withheld"][0]["event_id"],
                         next(event["event_id"] for event in block["events"] if event["lead_story_id"] == "bad"))
        self.assertIn("NEW_FACT_NOT_CAPTURED", block["withheld"][0]["reasons"])
        feed = feed_of([good, bad])
        feed["events"] = block
        survivors = events.cards(feed)
        self.assertTrue(survivors)
        self.assertNotIn("bad", {event_id for card in survivors for event_id in card["event_ids"]})
        model.validate_feed(feed)
        # The archive has to say what the gate removed, or a withheld card is invisible after the run.
        with tempfile.TemporaryDirectory(prefix="catalyst-withheld-") as directory:
            result = render.render_feed(feed, Path(directory), render_options={"engine": "pillow"})
            report = Path(result["report_path"]).read_text()
        self.assertIn("Cards withheld by the evidence gate", report)
        self.assertIn("NEW_FACT_NOT_CAPTURED", report)
        self.assertIn("Apple raises its annual outlook", report)

    def test_no_card_is_drawn_for_an_empty_capture(self):
        feed = with_events([])
        self.assertEqual(feed["events"]["counts"]["events"], 0)
        self.assertEqual(events.cards(feed), [])
        self.assertEqual(events.links_messages(feed, [], NOW), [])
        self.assertIn("No new developments", feed["events"]["summary_line"])
        with tempfile.TemporaryDirectory(prefix="catalyst-empty-") as directory:
            result = render.render_feed(feed, Path(directory), render_options={"engine": "pillow"})
        text = "\n".join(block.get("text", "") for page in result["pages"] for block in page["blocks"])
        self.assertIn("No", text)
        self.assertNotIn("NEW FACT", text)
        self.assertEqual([card for page in result["pages"] for card in page.get("cards") or []], [])


class CardIdentityParityTests(unittest.TestCase):
    """A card label has to mean one thing on the image, in the manifest and in the links message."""

    def test_both_engines_label_a_card_with_the_id_the_links_message_headers_with(self):
        alerts = [named("a", "NVDA", "Nvidia confirms a supply constraint for its newest accelerator"),
                  named("b", "AAPL", "Apple raises its annual outlook for services revenue")]
        feed = with_events(alerts)
        # One snapshot, because adding a synthesis legitimately re-selects the cards: the themes the agent
        # wrote become the sheet, so the deterministic numbering no longer applies.
        feed["briefing"] = synthesis(feed, (0, 1))
        cards = events.cards(feed)
        self.assertTrue(cards)
        message = "\n".join(events.links_messages(feed, cards, NOW))
        drafts, _ = render._web_cards(feed, render.DEFAULT_LIMITS, 6)
        drawn = {(draft["card_id"], draft["anchor"]) for draft in drafts
                 if draft.get("card_id") and draft.get("anchor")}
        self.assertEqual(drawn, {(card["card_id"], card["anchor"]) for card in cards})
        for label in drawn:
            self.assertIn("[%s · %s]" % label, message)
        with tempfile.TemporaryDirectory(prefix="catalyst-label-") as directory:
            result = render.render_feed(feed, Path(directory), render_options={"engine": "pillow"})
        stamps = " ".join(block.get("text", "") for page in result["pages"] for block in page["blocks"]
                          if block.get("role") == "briefing_stamp")
        for label in drawn:
            self.assertIn("[%s · %s]" % label, stamps)

    def test_a_theme_built_only_on_withheld_evidence_is_drawn_by_neither_engine(self):
        alerts = [named("a", "NVDA", "Nvidia confirms a supply constraint for its newest accelerator"),
                  named("b", "AAPL", "Apple raises its annual outlook for services revenue")]
        original = capture_pool

        def tampered(alert):
            return "nothing that matches the card rows" if alert["story_id"] == "a" else original(alert)

        feed = feed_of(alerts)
        with mock.patch.object(events, "capture_pool", side_effect=tampered):
            block, _ = events.build(feed, {}, {}, NOW)
        feed["events"] = block
        self.assertEqual([entry["story_ids"] for entry in block["withheld"]], [["a"]])
        # The theme cites only the story the gate could not trace.
        index = next(position for position, alert in enumerate(feed["alerts"]) if alert["story_id"] == "a")
        feed["briefing"] = synthesis(feed, (index,))
        self.assertEqual(events.cards(feed), [])
        _, dropped = render._web_cards(feed, render.DEFAULT_LIMITS, 6)
        self.assertIn("EVENTS_WITHHELD_BY_GATE", [theme.get("reason") for theme in dropped])
        with tempfile.TemporaryDirectory(prefix="catalyst-gate-") as directory:
            result = render.render_feed(feed, Path(directory), render_options={"engine": "pillow"})
        drawn = " ".join(row.get("text", "") for page in result["pages"] for row in page["blocks"])
        self.assertNotIn(feed["briefing"]["items"][0]["title"], drawn)

    def test_the_manifest_block_record_names_both_identifiers_it_holds(self):
        alerts = [named("a", "NVDA", "Nvidia confirms a supply constraint for its newest accelerator")]
        feed = with_events(alerts)
        cards = events.cards(feed)
        fake = [{"engine": {"name": "fake"}, "card_index": [0], "path": Path("p.png"), "data": b"", "height": 1080}]
        with tempfile.TemporaryDirectory(prefix="catalyst-label-") as directory:
            with mock.patch.object(render.web, "render_pages", return_value=fake):
                payloads, audit = render._render_web_page(feed, Path(directory), dict(render.DEFAULT_LIMITS),
                                                           {"engine": "browser", "cards": 6, "css_width": 540, "scale": 2})
        # The briefing id and the selection id are different things; a manifest row that calls one by the
        # other's name makes an audit join a guess.
        self.assertEqual([entry["card_id"] for entry in audit["entries"] if entry["card_id"]],
                         [card["card_id"] for card in cards])
        block = payloads[0]["blocks"][0]
        self.assertEqual((block["card_id"], block["anchor"]), (cards[0]["card_id"], cards[0]["anchor"]))
        self.assertNotEqual(block["card_id"], block["briefing_id"])


class PresentationTests(unittest.TestCase):
    def test_clipping_never_leaves_an_incomplete_word(self):
        text = ("The company said it is targeting dozens of U.S. data-centre customers before the end of "
                "the fiscal year while the cryptocurrency division continues to hire engineers in Singapore "
                "and Dublin under a newly approved budget envelope for research and development.")
        for limit in (60, 97, 140, 230):
            clipped, cut = _clip(text, limit)
            self.assertTrue(cut)
            self.assertTrue(text.startswith(clipped[:-1].rstrip()))
            self.assertTrue(clipped.endswith("…"))
            self.assertLessEqual(len(clipped), limit + 1)
            self.assertNotIn(clipped[-2], " ,;:—–-", "a clipped row must not end on dangling punctuation")
        whole, cut = _clip("A short sentence.", 230)
        self.assertEqual((whole, cut), ("A short sentence.", False))

    def test_a_digest_row_names_the_change_it_is_claiming(self):
        def event(story, **overrides):
            base = {"event_id": "evt" + story, "lead_story_id": story, "headline": "Headline " + story,
                    "story_ids": [story], "sources": [{"url": "https://example.invalid/" + story,
                                                       "publisher": "Fixture wire " + story, "name": "Fixture wire"}],
                    "development_state": "BACKGROUND", "change_kind": None, "display_state": "BACKGROUND",
                    "evidence_status": "MEDIA_REPORT", "reader_status": "BACKGROUND", "content_type": "NEWS"}
            return {**base, **overrides}

        alerts = {story: {"story_id": story, "selection": {"kind": "REPORTED_NEWS"}} for story in ("r", "o", "w")}
        feed = {"generated_at": NOW.isoformat(), "alerts": list(alerts.values()), "events": {"events": [
            event("r", development_state="REPEAT"), event("o", change_kind="OUTLET_REPEAT"),
            event("w", change_kind="WORDING_ONLY")]}}
        rows = render._tier_rows(feed, alerts, set())
        self.assertEqual([row["label"] for row in rows],
                         ["ALREADY BRIEFED, UNCHANGED", "SAME STORY, SECOND OUTLET", "SAME STORY, NEW WORDING"])

    def test_a_repeat_that_changed_nothing_never_reads_as_new_copy(self):
        # Built from the real layer: the same capture, seen two days apart, must not claim new copy.
        headline = "Nvidia confirms a supply constraint for its newest accelerator"
        early = model.timestamp("2026-12-05T22:00:00+00:00")
        alerts = [named("wire", "NVDA", headline, published_at=early.isoformat(), first_observed_at=early.isoformat())]
        _, history = build(alerts, now=early)
        block, _ = build(alerts, history=history, now=NOW)
        event = block["events"][0]
        self.assertEqual(event["development_state"], "REPEAT")
        feed = feed_of(alerts)
        feed["events"] = block
        rows = render._tier_rows(feed, {alert["story_id"]: alert for alert in alerts}, set())
        self.assertEqual([row["label"] for row in rows], ["ALREADY BRIEFED, UNCHANGED"])

    def test_the_pillow_header_names_the_sources_it_could_not_read(self):
        feed = {"freshness": {"state": "CURRENT"}, "collection": {"status": "OK", "sources": [
            {"name": "Fixture wire", "status": "OK"},
            {"name": "CoinDesk", "status": "DENIED_BY_ORIGIN", "reason": "HTTP_403_ORIGIN_DENIAL",
             "last_success_at": "2026-12-14T22:00:00+00:00"},
            {"name": "TSMC press", "status": "DISABLED"}]}}
        line = next(note for note in render._header_notes(feed, name_sources=True) if "NOT READ" in note)
        self.assertIn("1/2 sources read", line)
        self.assertIn("CoinDesk (HTTP_403_ORIGIN_DENIAL · last ok", line)
        # A source that was never attempted is a configuration fact, not a read failure.
        self.assertNotIn("TSMC", line)
        self.assertNotIn("NOT READ", " ".join(render._header_notes(feed)))

    def test_the_deterministic_sheet_names_the_source_that_went_dark(self):
        feed = fixture(3)
        feed["collection"]["status"] = "PARTIAL"
        feed["collection"]["sources"] = [
            {"name": "Fixture source", "status": "OK"},
            {"name": "CoinDesk", "status": "FAILED", "reason": "HTTP_500", "last_success_at": "2026-12-14T22:00:00+00:00"}]
        with tempfile.TemporaryDirectory(prefix="catalyst-gap-") as directory:
            result = render.render_feed(feed, Path(directory), render_options={"engine": "pillow"})
        text = " ".join(block.get("text", "") for page in result["pages"] for block in page["blocks"])
        self.assertIn("NOT READ: CoinDesk (HTTP_500 · last ok", text)
        self.assertIn("Sources 1/2 OK", text)

    def test_a_card_labels_a_topic_and_a_cashtag_differently(self):
        pills, scope, indirect = render._card_pills(
            {"x": {"story_id": "x", "symbols": ["NVDA"], "scope": "MARKET_WIDE",
                   "topics": {"STABLECOINS": "stablecoin regulation"},
                   "selection": {"headline_symbols": ["NVDA"], "publisher_entity": None, "ticker_basis": None}}},
            ["x"])
        self.assertEqual(pills, ["$NVDA"])
        self.assertEqual(scope, ["MARKET-WIDE", "#Stablecoins"])
        self.assertEqual(indirect, [])


if __name__ == "__main__":
    unittest.main()
