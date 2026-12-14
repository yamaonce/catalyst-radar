"""Promoter-channel layer (reference: promoter-channel-v1).

Every payload here is a labelled test fixture: no promoted token is real, no figure was
measured, and nothing in this file may reach a publisher.
"""

import copy
import io
import json
import tempfile
import unittest
import urllib.error
from contextlib import redirect_stdout
from datetime import datetime, timezone
from email.message import Message
from pathlib import Path
from unittest.mock import patch

from radar import promo, render
from radar.cli import main
from radar.model import FeedError, briefing_copy, iso, select_alerts, story_mix, validate_events, validate_feed
from radar.sources import SOURCES, collect, fetch, normalize, parse_telegram
from radar.storage import ROOT, read_json, write_json

NOW = datetime(2026, 12, 7, 15, 0, tzinfo=timezone.utc)
LABEL = "TEST FIXTURE — NOT MARKET DATA"
RSS = ('<rss><channel><item><title>NVDA raises revenue outlook</title><description>{label}</description>'
       '<link>https://example.com/outlook</link><guid>outlook-1</guid>'
       '<pubDate>Sun, 06 Dec 2026 21:00:00 +0000</pubDate></item></channel></rss>').encode()

LISTING = ("🔥 $GLITCHDOGE New Trending on Solana | Age: 12m | MC: $18.4K | 🔝 $62.8K | vLiq: $4.2K "
           "| Hodls: 41 | Bundles: 3 46% | Fake: $0.0 [ 12% ] | Security: ⚠️ | Entry Signal: 0.05 SOL "
           "| Join Premium for every call — " + LABEL)
LEADER = ("Top Early Trending in the last 24h: $NVDA • 3.2X • $GLITCHDOGE • 5.1X • $MOONSTEP — "
          "called in Premium, best performing signals. " + LABEL)
MULTIPLE = "$MOONSTEP is up 4.8X from $6.4K -> $47K in 3 hours | Entry Signal in Premium | " + LABEL
BANNER = "Channel banner: welcome, turn on notifications and share the link. " + LABEL

POSTS = ((LISTING, "2026-12-07T13:20:00Z"), (LEADER, "2026-12-07T13:35:00Z"),
         (MULTIPLE, "2026-12-07T13:50:00Z"), (BANNER, "2026-12-07T14:05:00Z"))


def telegram_html(posts):
    parts = []
    for index, (text, stamp) in enumerate(posts, start=1):
        body = text.replace("&", "&amp;").replace("<", "&lt;")
        parts.append('<div class="tgme_widget_message" data-post="solearlytrending/%d">'
                     '<div class="tgme_widget_message_text">%s</div>'
                     '<a><time datetime="%s"></time></a></div>' % (index, body, stamp))
    return "".join(parts).encode()


class PostShapeTests(unittest.TestCase):
    def test_invisible_bidi_marks_and_broken_arrows_are_normalised(self):
        self.assertEqual(promo.clean("‮$MOON⁦ is up 2X ‏from $1K —> $2K"), "$MOON is up 2X from $1K -> $2K")

    def test_a_new_listing_keeps_the_channels_own_claimed_figures(self):
        parsed = promo.parse_post(LISTING)
        self.assertEqual(parsed["form"], "NEW_LISTING")
        self.assertEqual(parsed["token"], "$GLITCHDOGE")
        self.assertEqual(parsed["age"], "12m")
        self.assertEqual((parsed["claimed_market_cap"], parsed["claimed_peak"], parsed["claimed_liquidity"]),
                         (18400, 62800, 4200))
        self.assertEqual((parsed["claimed_holders"], parsed["claimed_bundle_count"],
                          parsed["claimed_bundle_concentration_pct"], parsed["claimed_fake_supply_pct"]),
                         (41, 3, 46.0, 12.0))
        self.assertEqual(parsed["security_flag"], "WARNING")
        self.assertEqual((parsed["entry_language"], parsed["premium_upsell"]), (True, True))

    def test_a_leaderboard_row_is_one_token_with_the_channels_own_multiple(self):
        parsed = promo.parse_post(LEADER)
        self.assertEqual(parsed["form"], "LEADERBOARD")
        self.assertEqual(parsed["tokens"], [{"token": "NVDA", "claimed_multiple": "3.2X"},
                                            {"token": "GLITCHDOGE", "claimed_multiple": "5.1X"},
                                            {"token": "MOONSTEP", "claimed_multiple": None}])
        self.assertTrue(parsed["premium_upsell"])

    def test_a_multiplier_claim_keeps_the_stated_from_and_to(self):
        parsed = promo.parse_post(MULTIPLE)
        self.assertEqual(parsed["form"], "MULTIPLE_CLAIM")
        self.assertEqual((parsed["token"], parsed["claimed_multiple"]), ("MOONSTEP", "4.8X"))
        self.assertEqual((parsed["claimed_from"], parsed["claimed_to"]), (6400, 47000))

    def test_a_post_with_no_promoter_shape_is_recorded_unanalysed(self):
        self.assertIsNone(promo.parse_post(BANNER))
        self.assertIsNone(promo.parse_post(""))

    def test_markers_are_captured_phrases_never_invented_labels(self):
        found = promo.markers(LISTING)
        self.assertEqual(found, ["Entry Signal", "Join Premium"])
        self.assertTrue(all(phrase in LISTING for phrase in found))
        self.assertEqual(promo.markers(BANNER), [])


class DigestTests(unittest.TestCase):
    def setUp(self):
        captured = iso(NOW)
        records = parse_telegram(telegram_html(POSTS))
        self.source = SOURCES["telegram_solearlytrending"]
        self.alerts = [normalize(record, self.source, captured, ["NVDA", "TSLA"], {}) for record in records]

    def test_a_promoter_source_is_normalised_as_token_promotion_with_captured_evidence(self):
        for alert in self.alerts:
            self.assertEqual(alert["selection"]["kind"], "TOKEN_PROMOTION")
            self.assertEqual(alert["selection"]["reference"], "promoter-channel-v1")
            self.assertTrue(all(phrase in alert["headline"] + "\n" + alert["summary"]
                                for phrase in alert["selection"]["evidence"]))
        self.assertEqual([a["potential_impact"] for a in self.alerts], ["UNKNOWN"] * 4)

    def test_an_ordinary_social_channel_is_not_labelled_as_promotion(self):
        record = parse_telegram(b'<div class="tgme_widget_message" data-post="watcherguru/9">'
                                b'<div class="tgme_widget_message_text">NVDA gains after the outlook</div>'
                                b'<a><time datetime="2026-12-07T14:00:00Z"></time></a></div>')[0]
        alert = normalize(record, SOURCES["telegram_watcherguru"], iso(NOW), ["NVDA"], {})
        self.assertNotEqual(alert["selection"]["kind"], "TOKEN_PROMOTION")

    def test_the_digest_counts_pressure_without_naming_anything_to_buy(self):
        block = promo.digest(self.alerts, ["NVDA", "TSLA"], {self.source.id: self.source.url})[0]
        self.assertEqual(block["source_id"], "telegram_solearlytrending")
        self.assertEqual(block["reference"], "promoter-channel-v1")
        self.assertEqual((block["captured_posts"], block["parsed_posts"], block["unparsed_posts"]), (4, 3, 1))
        self.assertEqual(block["forms"], {"LEADERBOARD": 1, "MULTIPLE_CLAIM": 1, "NEW_LISTING": 1})
        self.assertEqual(block["entry_language_posts"], 2)
        self.assertEqual(block["upsell_posts"], 2)
        self.assertEqual(block["security_flags"], {"warning": 1, "claimed_clean": 0, "unstated": 2})
        self.assertEqual(block["claimed_market_cap_range"], {"min": 18400, "max": 18400, "unit": "USD"})
        self.assertEqual(block["window"]["span_minutes"], 30)
        self.assertEqual(block["posts_per_hour"], 6.0)
        self.assertEqual(block["watchlist_overlap"], ["NVDA"])

    def test_one_coin_written_two_ways_counts_once(self):
        block = promo.digest(self.alerts, [], {self.source.id: self.source.url})[0]
        glitch = [row for row in block["tokens"] if "litch" in row["token"].casefold()]
        self.assertEqual(len(glitch), 1)
        self.assertEqual((glitch[0]["posts"], glitch[0]["forms"]), (2, {"LEADERBOARD": 1, "NEW_LISTING": 1}))
        self.assertEqual(block["distinct_tokens"], len(block["tokens"]) + block["tokens_truncated"])

    def test_the_digest_carries_its_own_limits_as_notes(self):
        block = promo.digest(self.alerts, [], {self.source.id: self.source.url})[0]
        self.assertTrue(any("not a list of tokens to buy" in note for note in block["notes"]))
        self.assertTrue(any("channel's own claim" in note for note in block["notes"]))

    def test_a_long_promoter_burst_is_counted_and_row_truncated(self):
        posts = [("🔥 $COIN%02d New Trending on Solana | MC: $%d.4K | Security: ⚠️ | Entry Signal | Join Premium — "
                  % (index, index) + LABEL, "2026-12-07T13:%02d:00Z") for index in range(15)]
        alerts = [normalize(record, self.source, iso(NOW), [], {})
                  for record in parse_telegram(telegram_html(posts))]
        block = promo.digest(alerts, [], {self.source.id: self.source.url})[0]
        self.assertEqual((block["captured_posts"], block["distinct_tokens"]), (15, 15))
        self.assertEqual(len(block["tokens"]), promo.MAX_TOKEN_ROWS)
        self.assertEqual(block["tokens_truncated"], 15 - promo.MAX_TOKEN_ROWS)


class CollectionWiringTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.config = read_json(ROOT / "config.json")
        self.config["source_ids"] = ["fed", "telegram_solearlytrending"]
        write_json(self.root / "config.json", self.config)
        self.enterContext(patch("urllib.request.OpenerDirector.open", side_effect=AssertionError("TEST NETWORK FORBIDDEN")))
        payloads = {"fed": RSS, "telegram_solearlytrending": telegram_html(POSTS)}
        self.feed = collect(self.root, self.config, fetcher=lambda source: payloads[source.id], now=NOW)
        self.feed["is_fixture"], self.feed["fixture_label"] = True, LABEL

    def test_promoter_posts_never_become_cards_pills_or_directional_count(self):
        block = self.feed["promoter_channels"][0]
        self.assertEqual(block["source_id"], "telegram_solearlytrending")
        self.assertEqual(self.feed["events"]["counts"]["promoter_posts_excluded"], 4)
        self.assertEqual(self.feed["events"]["counts"]["article_mentions"], 1)
        self.assertNotIn("solearlytrending", json.dumps(self.feed["events"]["summary_line"]))
        self.assertEqual(story_mix(self.feed), {"positive": 1, "negative": 0, "social": 4, "other": 0, "directional": 1})
        selected = select_alerts(self.feed, self.config["limits"])
        self.assertEqual([alert["source_id"] for bucket in selected.values() for alert in bucket], ["fed"])
        for alert in self.feed["alerts"]:
            if alert["source_id"] == "telegram_solearlytrending":
                self.assertEqual(briefing_copy(alert)["exclusion_reason"], "PROMOTIONAL_TOKEN_CHANNEL")
        validate_feed(self.feed)

    def test_a_fabricated_digest_is_rejected(self):
        for mutate, reason in ((lambda block: block.update(captured_posts=99, parsed_posts=99, unparsed_posts=0),
                                "PROMOTER_CAPTURE_COUNT_MISMATCH"),
                               (lambda block: block.update(reference="something-else"), "UNSUPPORTED_PROMOTER_REFERENCE"),
                               (lambda block: block.update(notes=["friendly note"]),
                                "PROMOTER_NOT_RECOMMENDATION_NOTE_REQUIRED"),
                               (lambda block: block.update(tokens=[], tokens_truncated=0), "INVALID_PROMOTER_TOKEN_ROWS"),
                               (lambda block: block.update(unparsed_posts=0), "INVALID_PROMOTER_POST_COUNTS")):
            feed = copy.deepcopy(self.feed)
            mutate(feed["promoter_channels"][0])
            with self.assertRaisesRegex(FeedError, reason):
                validate_feed(feed)

    def test_the_report_documents_pressure_and_states_its_own_limits(self):
        section = "\n".join(render._promo_markdown(self.feed["promoter_channels"]))
        self.assertTrue(section.startswith("## Promoter-channel pressure — Telegram @solearlytrending"), section[:80])
        self.assertIn("$18.4K", section)
        self.assertIn("not a list of tokens to buy", section)
        self.assertIn("| Token | Posts |", section)
        self.assertIn("| GLITCHDOGE | 2 |", section)
        self.assertIn("watchlist overlap: NVDA", section)
        self.assertIn("1 captured posts matched no known promoter post shape", section)


class ConditionalRequestTests(unittest.TestCase):
    def response(self, payload, **headers):
        class Reply:
            def __init__(self):
                self.headers = Message()
                for key, value in headers.items():
                    self.headers[key] = value

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def read(self, *_args):
                return payload

        return Reply()

    def opener(self, replies):
        """A stand-in OpenerDirector.open: an HTTPError entry is raised, anything else is returned."""
        seen = []

        def open_(request, *args, **kwargs):
            seen.append(request)
            reply = replies.pop(0)
            if isinstance(reply, urllib.error.HTTPError):
                raise reply
            return reply

        return seen, open_

    def refusal(self, code=404):
        return urllib.error.HTTPError(SOURCES["fed"].url, code, "Refused", Message(), io.BytesIO(b""))

    def test_a_conditional_refusal_refetches_without_the_validators_once(self):
        url = SOURCES["fed"].url
        seen, open_ = self.opener([self.refusal(), self.response(b"<rss/>")])
        with patch("urllib.request.OpenerDirector.open", side_effect=open_):
            payload = fetch(SOURCES["fed"], {url: {"etag": '"stale"', "last_modified": "old"}})
        self.assertEqual(payload, b"<rss/>")
        self.assertEqual(len(seen), 2)
        self.assertEqual(seen[0].get_header("If-none-match"), '"stale"')
        self.assertIsNone(seen[1].get_header("If-none-match"))
        self.assertIsNone(seen[1].get_header("If-modified-since"))

    def test_a_second_refusal_is_a_source_failure_not_a_retry_loop(self):
        url = SOURCES["fed"].url
        seen, open_ = self.opener([self.refusal(), self.refusal()])
        with patch("urllib.request.OpenerDirector.open", side_effect=open_), self.assertRaises(urllib.error.HTTPError):
            fetch(SOURCES["fed"], {url: {"etag": '"stale"'}})
        self.assertEqual(len(seen), 2)

    def test_an_unconditional_404_is_still_a_plain_failure(self):
        seen, open_ = self.opener([self.refusal()])
        with patch("urllib.request.OpenerDirector.open", side_effect=open_), self.assertRaises(urllib.error.HTTPError):
            fetch(SOURCES["fed"], {})
        self.assertEqual(len(seen), 1)

    def test_an_unlabelled_403_is_not_treated_as_an_origin_denial(self):
        # The drop-and-refetch path must not become a way around a publisher's edge policy:
        # a 403 without its denial marker stays the ordinary failure that it measured as.
        url = SOURCES["fed"].url
        seen, open_ = self.opener([self.refusal(403)])
        with patch("urllib.request.OpenerDirector.open", side_effect=open_), self.assertRaises(urllib.error.HTTPError):
            fetch(SOURCES["fed"], {url: {"etag": '"stale"'}})
        self.assertEqual(len(seen), 1)


class PromoCommandTests(unittest.TestCase):
    def test_the_command_reads_the_current_capture_and_prints_its_limits(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        config = read_json(ROOT / "config.json")
        config["source_ids"] = ["telegram_solearlytrending"]
        write_json(root / "config.json", config)
        feed = collect(root, config, fetcher=lambda source: telegram_html(POSTS), now=NOW)
        write_json(root / "data" / "catalyst_feed.json", feed)
        output = io.StringIO()
        with redirect_stdout(output):
            code = main(["--root", str(root), "promo"])
        printed = output.getvalue()
        self.assertEqual(code, 0)
        self.assertIn('"reference": "promoter-channel-v1"', printed)
        self.assertIn('"captured_posts": 4', printed)
        self.assertIn("note: Every figure in this block is the channel", printed)

    def test_a_capture_with_no_promoter_post_is_reported_as_silence(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        config = read_json(ROOT / "config.json")
        config["source_ids"] = ["fed"]
        write_json(root / "config.json", config)
        feed = collect(root, config, fetcher=lambda source: RSS, now=NOW)
        write_json(root / "data" / "catalyst_feed.json", feed)
        output = io.StringIO()
        with redirect_stdout(output):
            code = main(["--root", str(root), "promo"])
        self.assertEqual((code, json.loads(output.getvalue())["status"]), (0, "NO_PROMOTER_CAPTURE"))


if __name__ == "__main__":
    unittest.main()
