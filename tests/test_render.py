import copy
import hashlib
import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from PIL import Image

from radar import model, render


STAMP = "2026-12-07T14:00:00+00:00"
LABEL = "TEST FIXTURE — NOT MARKET DATA"


def fixture(count=1):
    alerts = []
    for index in range(count):
        impact = ("POSITIVE", "NEGATIVE", "POSITIVE")[index % 3]
        social = index % 3 == 2
        text = f"{LABEL}\nComplete original capture {index}. No actual market event is represented."
        alerts.append({
            "alert_id": f"test-alert-{index:03d}", "story_id": f"test-story-{index:03d}",
            "origin_ref": f"test-origin-{index:03d}", "symbols": ["TEST"],
            "headline": f"Fixture event {index:02d}: illustrative source statement",
            "summary": f"{LABEL}: a fictional statement for rendering tests.", "full_text": text,
            "source_name": "Fixture source", "source_type": "SOCIAL" if social else "NEWS",
            "source_url": f"https://example.invalid/fixture/{index}", "published_at": "2026-12-07T13:00:00+00:00",
            "first_observed_at": "2026-12-07T13:55:00+00:00",
            "provenance": "SOCIAL_RUMOUR" if social else "NEWS_REPORT", "verification_state": "UNCHECKED",
            "verification_refs": [], "potential_impact": impact,
            "impact_explanation": "The fixture classification illustrates the supplied claim.",
            "classification": {"method": "RULE", "reference": "fixture-only-v1", "classified_at": STAMP},
            "provenance_chain": {"page_publisher": "Fixture source", "collected_from": "Fixture source",
                                 "collected_from_id": "fixture_source", "collected_via": "registered feed endpoint",
                                 "origin_claimed": None, "origin_state": "NOT_STATED", "syndicated": False,
                                 "note": "The fixture capture states no origin, so outlets cannot be counted as independent.",
                                 "reference": "provenance-chain-v1"},
            "members": [{"capture_id": f"fixture-member-{index}", "full_text": text,
                         "source_url": f"https://example.invalid/fixture/member/{index}", "captured_at": STAMP}],
        })
    return {
        "schema_version": 1, "mode": "INFORMATION_ONLY", "feed_id": "render-test-fixture",
        "is_fixture": True, "fixture_label": LABEL, "generated_at": STAMP,
        "coverage": {"start": "2026-12-07T12:00:00+00:00", "end": STAMP, "completeness": "BOUNDED_SAMPLE"},
        "collection": {"status": "OK", "sources": [{"name": "Fixture source", "status": "OK",
                       "last_success_at": STAMP, "attempted_at": STAMP, "records_scanned": count + 7}]},
        "counts": {"raw_records_scanned": count + 7, "unique_stories": count,
                   "displayed_stories": None, "omitted_stories": None},
        "freshness": {"state": "CURRENT", "age_seconds": 120, "max_age_minutes": 90,
                      "assessed_at": "2026-12-07T14:02:00+00:00"},
        "limitations": [f"{LABEL}: all values are fictional."], "alerts": alerts,
    }


def all_blocks(result, role=None):
    return [block for page in result["pages"] for block in page["blocks"] if role is None or block["role"] == role]


def visible_text(result):
    return "\n".join(block.get("text", "") for block in all_blocks(result))


class RenderTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="catalyst-render-test-")
        self.addCleanup(self.temporary.cleanup)
        self.directory = Path(self.temporary.name)

    def render(self, feed, directory=None, **kwargs):
        kwargs.setdefault("render_options", {"engine": "pillow"})
        return render.render_feed(feed, directory or self.directory, **kwargs)

    def assert_geometry(self, result):
        for page in result["pages"]:
            self.assertEqual((page["width"], page["height"]), (1080, 1350))
            with Image.open(page["path"]) as image:
                self.assertEqual(image.size, (1080, 1350))
            boxes = []
            for block in page["blocks"]:
                box = block["bbox"]
                self.assertTrue(0 <= box[0] < box[2] <= 1080, block)
                self.assertTrue(0 <= box[1] < box[3] <= 1350, block)
                for previous in boxes:
                    overlap = box[0] < previous[2] and box[2] > previous[0] and box[1] < previous[3] and box[3] > previous[1]
                    self.assertFalse(overlap, (block, previous))
                boxes.append(box)
                for line in block.get("line_boxes", []):
                    self.assertTrue(box[0] <= line[0] <= line[2] <= box[2])
                    self.assertTrue(box[1] <= line[1] <= line[3] <= box[3])

    def test_twelve_selected_stories_paginate_with_measured_geometry(self):
        feed = fixture(12)
        result = self.render(feed, limits={"positive": 10, "negative": 10, "social": 10})
        self.assertEqual(result["displayed_stories"], 12)
        self.assertEqual(result["omitted_stories"], 0)
        self.assertGreater(len(result["pages"]), 1)
        self.assertLessEqual(len(result["pages"]), 13)
        self.assertFalse(any(b.get("truncated") for b in all_blocks(result) if b.get("story_id")))
        self.assertEqual(len(all_blocks(result, "headline")), 12)
        self.assert_geometry(result)
        for index, page in enumerate(result["pages"], 1):
            expected = "catalyst_infographic.png" if index == 1 else f"catalyst_infographic_{index:03d}.png"
            self.assertEqual(Path(page["path"]).name, expected)
            self.assertTrue(Path(page["path"]).is_absolute())
            self.assertEqual(hashlib.sha256(Path(page["path"]).read_bytes()).hexdigest(), page["sha256"])
            self.assertIn(LABEL, "\n".join(block.get("text", "") for block in page["blocks"]))

    def test_reproducible_bytes_and_no_feed_mutation(self):
        feed = fixture(4)
        original = copy.deepcopy(feed)
        first = self.render(feed)
        second = self.render(feed, self.directory / "second")
        self.assertEqual(feed, original)
        self.assertEqual(first["content_id"], model.content_id(feed))
        self.assertEqual([page["sha256"] for page in first["pages"]], [page["sha256"] for page in second["pages"]])
        for a, b in zip(first["pages"], second["pages"]):
            self.assertEqual(Path(a["path"]).read_bytes(), Path(b["path"]).read_bytes())
            self.assertEqual(a["blocks"], b["blocks"])
        self.assertEqual(Path(first["report_path"]).read_bytes(), Path(second["report_path"]).read_bytes())

    def test_story_mix_uses_full_feed_not_selection(self):
        feed = fixture(12)
        first = self.render(feed, limits={"positive": 1, "negative": 0, "social": 1})
        second = self.render(feed, self.directory / "all", limits={"positive": 10, "negative": 10, "social": 10})
        self.assertEqual(all_blocks(first, "story_mix")[0]["counts"], all_blocks(second, "story_mix")[0]["counts"])
        self.assertEqual(all_blocks(first, "story_mix")[0]["counts"], {"positive": 4, "negative": 4, "social": 4, "other": 0, "directional": 8})
        self.assertEqual(first["omitted_stories"], 10)
        self.assertIn("10 more in full report", visible_text(first))
        self.assertIn("4 eligible stories outside", visible_text(first))

    def test_zero_directional_bar_is_neutral(self):
        feed = fixture(3)
        feed["alerts"][0]["potential_impact"] = "MIXED"
        feed["alerts"][1]["potential_impact"] = "UNKNOWN"
        result = self.render(feed)
        block = all_blocks(result, "story_mix")[0]
        self.assertTrue(block["neutral"])
        self.assertEqual(block["counts"]["directional"], 0)
        self.assertEqual(block["counts"]["social"], 1)
        self.assertEqual(block["counts"]["other"], 2)
        self.assertIn("No directional stories classified", visible_text(result))
        with Image.open(result["pages"][0]["path"]) as image:
            self.assertEqual(image.getpixel((540, block["bbox"][1] + 6)), (29, 58, 112))

    def test_social_is_exclusive_even_when_positive(self):
        feed = fixture(3)
        feed["alerts"][0]["provenance"] = "SOCIAL_RUMOUR"
        result = self.render(feed)
        headlines = all_blocks(result, "headline")
        self.assertEqual(len(headlines), 3)
        for block in headlines:
            expected = "negative" if block["story_id"] == "test-story-001" else "social"
            self.assertEqual(block["section"], expected)
        self.assertEqual(all_blocks(result, "story_mix")[0]["counts"]["positive"], 0)

    def test_other_news_is_visible_without_forcing_direction_or_symbols(self):
        feed = fixture(4)
        for alert, impact in zip(feed["alerts"], ("UNKNOWN", "MIXED", "UNKNOWN", "NEUTRAL")):
            alert["potential_impact"] = impact
        feed["alerts"][0]["symbols"] = []
        feed["alerts"][1].update(symbols=[], scope="MARKET_WIDE")
        original = copy.deepcopy(feed)
        result = self.render(feed)
        self.assertEqual(feed, original)
        self.assertEqual(result["displayed_stories"], 4)
        self.assertEqual(result["omitted_stories"], 0)
        self.assertEqual(len(all_blocks(result, "headline")), 4)
        sections = {block["story_id"]: block["section"] for block in all_blocks(result, "headline")}
        self.assertEqual(sections, {"test-story-000": "other", "test-story-001": "other",
                                    "test-story-002": "social", "test-story-003": "other"})
        text = visible_text(result)
        self.assertIn("Watchlist & market news", text)
        self.assertIn("No explicit symbol mentions", text)
        self.assertIn("Market-wide news", text)
        self.assertIn("Mentions: TEST", text)
        self.assertIn("Direction unassessed", text)
        self.assertNotIn("Symbol unknown", text)
        self.assertNotIn("MKT", text)
        self.assertEqual(all_blocks(result, "empty_state"), [])
        self.assertIn("No directional stories classified", text)
        self.assertTrue(any(block["role"] == "headline" for block in result["pages"][0]["blocks"]))
        self.assert_geometry(result)

    def test_other_limit_counts_and_report_retention(self):
        feed = fixture(7)
        for alert in feed["alerts"]:
            alert["source_type"] = "NEWS"
            alert["provenance"] = "NEWS_REPORT"
            alert["potential_impact"] = "UNKNOWN"
        result = self.render(feed)
        self.assertEqual((result["displayed_stories"], result["omitted_stories"]), (4, 3))
        self.assertEqual(len(all_blocks(result, "headline")), 4)
        self.assertIn("Scanned 14 · Unique 7 · Shown 4", visible_text(result))
        self.assertIn("3 more in full report", visible_text(result))
        for block in all_blocks(result, "section"):
            self.assertEqual((block["section"], block["selected_count"], block["total_count"]), ("other", 4, 7))
        mix = all_blocks(result, "story_mix")[0]
        self.assertTrue(mix["neutral"])
        self.assertEqual(mix["counts"]["other"], 7)
        report = Path(result["report_path"]).read_text()
        self.assertIn("Selected mixed, neutral and unknown non-social stories appear in Watchlist & market news", report)
        for alert in feed["alerts"]:
            self.assertIn(alert["source_url"], report)
            self.assertIn(alert["full_text"], report)
        hidden = self.render(feed, self.directory / "hidden", limits={"other": 0})
        self.assertEqual((hidden["displayed_stories"], hidden["omitted_stories"]), (0, 7))
        self.assertEqual(len(all_blocks(hidden, "empty_state")), 3)
        self.assertFalse(all_blocks(hidden, "section"))
        self.assert_geometry(result)
        self.assert_geometry(hidden)

    def test_source_summary_context_and_stable_report_references(self):
        feed = fixture(2)
        alert = feed["alerts"][0]
        alert["potential_impact"] = "UNKNOWN"
        alert["headline"] = "Fixture central bank publishes meeting notes"
        alert["summary"] = "Fixture notes describe a review of liquidity conditions."
        alert["context"] = {"topic": "MACRO", "note": "Policy expectations can affect financing costs.",
                            "evidence": ["meeting notes"], "reference": "fixture-context-v1"}
        result = self.render(feed)
        summary = next(block for block in all_blocks(result, "summary") if block["story_id"] == alert["story_id"])
        self.assertIn(alert["summary"], summary["text"].replace("\n", " "))
        context = all_blocks(result, "context")[0]
        self.assertIn("Why it matters (context)", context["text"])
        self.assertIn("What remains uncertain", visible_text(result))
        self.assertIn("Direction unassessed", visible_text(result))
        self.assertIn(alert["context"]["note"], context["text"].replace("\n", " "))
        self.assertFalse(any(block["story_id"] == alert["story_id"] for block in all_blocks(result, "explanation")))
        self.assertTrue(any("Negative:" in block["text"] for block in all_blocks(result, "explanation")))
        report = Path(result["report_path"]).read_text()
        refs = {block["story_id"]: block["story_reference"] for block in all_blocks(result, "headline")}
        self.assertEqual(len(set(refs.values())), 2)
        for story in feed["alerts"]:
            reference = refs[story["story_id"]]
            self.assertRegex(reference, r"^R-[0-9A-F]{10}$")
            self.assertIn(reference, visible_text(result))
            entry = next(part for part in report.split("### Story ") if reference in part)
            self.assertIn(story["source_url"], entry)
        feed["alerts"].reverse()
        repeat = self.render(feed, self.directory / "repeat")
        self.assertEqual(refs, {block["story_id"]: block["story_reference"] for block in all_blocks(repeat, "headline")})
        self.assert_geometry(result)

    def test_context_does_not_replace_positive_explanation(self):
        feed = fixture()
        alert = feed["alerts"][0]
        alert["context"] = {"topic": "CORPORATE", "note": "A fixture change to the funding structure.",
                            "evidence": ["Fixture event"], "reference": "fixture-context-v1"}
        result = self.render(feed)
        text = visible_text(result).replace("\n", " ")
        self.assertIn("Positive:", text)
        self.assertIn(alert["impact_explanation"], text)
        self.assertIn("Why it matters (context)", text)
        self.assertIn("Not a forecast", text)
        self.assertIn(alert["context"]["note"], text)
        reader = Path(result['report_path']).read_text().split('## Capture, coverage')[0]
        self.assertIn(alert['impact_explanation'], reader)
        self.assertIn(alert['context']['note'], reader)
        self.assert_geometry(result)

    def test_duplicate_summary_is_not_repeated_but_long_summary_is_retained(self):
        feed = fixture(2)
        feed["alerts"][0]["summary"] = "  " + feed["alerts"][0]["headline"].upper() + "\n"
        long_summary = "Fixture additional factual detail. " * 100
        feed["alerts"][1]["summary"] = long_summary
        result = self.render(feed)
        summaries = all_blocks(result, "summary")
        self.assertGreater(len(summaries), 1)
        self.assertEqual({b["story_id"] for b in summaries}, {"test-story-001"})
        self.assertFalse(any(b["truncated"] for b in summaries))
        self.assertEqual(" ".join(" ".join(b["text"] for b in summaries).split()), " ".join(long_summary.split()))
        self.assertTrue(all_blocks(result, "story_continuation"))
        self.assertIn(long_summary, Path(result["report_path"]).read_text())
        self.assert_geometry(result)

    def test_complete_claim_retains_final_conditions_attribution_and_figures(self):
        feed = fixture()
        alert = feed['alerts'][0]
        alert.update(potential_impact='UNKNOWN', source_type='SOCIAL', provenance='SOCIAL_RUMOUR',
                     headline='Fixture official describes a conditional shipping offer')
        summary = (f'{LABEL}. The fixture official said costs were 9% and 10%, respectively. '
                   + 'The statement did not confirm implementation. ' * 28
                   + 'Restrictions would be lifted only if the agreement is met, in the Strait of Hormuz.')
        alert['summary'] = summary
        result = self.render(feed)
        blocks = all_blocks(result, 'summary')
        self.assertEqual(' '.join(' '.join(b['text'] for b in blocks).split()), summary)
        self.assertFalse(any(b.get('truncated') for b in all_blocks(result) if b.get('story_id')))
        self.assertIn('Strait of Hormuz = a major route', visible_text(result))
        self.assertIn('SOCIAL / RUMOUR', visible_text(result))
        self.assertIn('Not independently verified', visible_text(result))
        self.assertTrue(all(b['section'] == 'social' for b in blocks))
        for page in result['pages']:
            claims = [b for b in page['blocks'] if b['role'] in {'headline', 'summary'}]
            if claims:
                attribution = [b for b in page['blocks'] if b['role'] in {'provenance', 'story_continuation'}]
                self.assertTrue(attribution)
                self.assertLess(attribution[0]['bbox'][1], claims[0]['bbox'][1])
        self.assert_geometry(result)

    def test_auction_figures_are_preserved_and_jargon_is_explained(self):
        feed = fixture()
        alert = feed['alerts'][0]
        claim = LABEL + ': US 3-Month Bill Auction High Yield 4.255% Sells $95 bln Bid-to-cover 2.61 Awards 87.67% of bids at high'
        alert.update(headline=claim, summary=claim, potential_impact='UNKNOWN', source_type='SOCIAL', provenance='SOCIAL_RUMOUR')
        result = self.render(feed)
        text = ' '.join(visible_text(result).split())
        for value in ('4.255%', '$95 bln', '2.61', '87.67%'):
            self.assertIn(value, text)
        for meaning in ('total bids divided by the amount offered', 'highest accepted annualized rate', 'percentage of bids accepted at that highest rate'):
            self.assertIn(meaning, text)
        self.assertIn('not its supporting sources', text)
        self.assert_geometry(result)

    def test_quality_exclusions_keep_archive_and_full_mix_denominator(self):
        feed = fixture(3)
        feed['alerts'][0]['summary'] = "Here's why."
        feed['alerts'][1]['summary'] = 'Source text ends before the important condition...'
        result = self.render(feed)
        self.assertEqual(result['displayed_stories'], 1)
        self.assertEqual(result['omitted_stories'], 2)
        self.assertEqual(result['briefing_exclusions'], [
            {'story_id': 'test-story-000', 'reason': 'SOURCE_TEASER'},
            {'story_id': 'test-story-001', 'reason': 'SOURCE_TRUNCATED'},
        ])
        self.assertNotIn("Here's why", visible_text(result))
        self.assertEqual(all_blocks(result, 'story_mix')[0]['counts']['directional'], 2)
        report = Path(result['report_path']).read_text()
        self.assertLess(report.index("## Reader's briefing"), report.index('## Capture, coverage'))
        for alert in feed['alerts']:
            self.assertIn(alert['summary'], report)
            self.assertIn(alert['full_text'], report)
        self.assertIn('SOURCE_TEASER', report)
        self.assertIn('SOURCE_TRUNCATED', report)
        self.assert_geometry(result)

    def test_continuations_keep_capture_health_and_freshness_not_full_dashboard(self):
        result = self.render(fixture(12))
        self.assertGreater(len(result["pages"]), 1)
        self.assertEqual(len(all_blocks(result, "coverage")), 1)
        self.assertEqual(len(all_blocks(result, "counts")), 1)
        self.assertEqual(len(all_blocks(result, "story_mix")), 1)
        for page in result["pages"][1:]:
            roles = {block["role"] for block in page["blocks"]}
            self.assertTrue({"capture", "collection", "freshness", "fixture"} <= roles)
            text = "\n".join(block.get("text", "") for block in page["blocks"])
            self.assertIn("07 Dec 2026 14:00 UTC / 07 Dec 2026 22:00 SGT", text)
            self.assertNotIn("story_mix", roles)
            header_end = max(block["bbox"][3] for block in page["blocks"] if block["role"] in {"capture", "collection", "freshness", "fixture", "brand"})
            self.assertLess(header_end, 275)
        for block in all_blocks(result):
            if block["kind"] == "text":
                self.assertGreaterEqual(block["font_size"], 28)
                if block["role"] in {"headline", "summary", "explanation", "context"}:
                    self.assertGreaterEqual(block["font_size"], 34)
        self.assert_geometry(result)

    def test_huge_unicode_headline_urls_symbols_and_original_report(self):
        feed = fixture()
        alert = feed["alerts"][0]
        long_url = "https://example.invalid/" + "café-Δ-中文-" * 100 + "?q=1&value=2"
        headline = "Café Δ € — " + "W" * 2400 + " \U0010ffff " + long_url
        alert.update(headline=headline, full_text=headline + "\nFINAL ORIGINAL LINE", source_url=long_url,
                     source_name="Fixture " + "S" * 500, symbols=["TEST", "TEST.A", "TEST-B", "TEST2", "TEST3", "TEST4", "TEST5"])
        alert["members"].append({"full_text": "Member capture\nORIGINAL END", "source_url": long_url})
        result = self.render(feed)
        self.assert_geometry(result)
        headlines = all_blocks(result, "headline")
        self.assertFalse(any(b["truncated"] for b in headlines))
        self.assertIn("Continued on next page", visible_text(result))
        self.assertLessEqual(len(result["pages"]), 16)
        fonts = render._Fonts(None, None)
        self.assertEqual("".join("".join(b["text"].split()) for b in headlines), "".join(fonts.safe(headline, "bold").split()))
        report = Path(result["report_path"]).read_text()
        self.assertIn(alert["full_text"], report)
        self.assertIn(long_url, report)
        self.assertIn("Member capture\nORIGINAL END", report)
        self.assertIn("U+10FFFF", result["font_info"]["unsupported_codepoints"])

    def test_supported_unicode_and_unsupported_marker(self):
        feed = fixture()
        feed["alerts"][0]["headline"] = "Café Δ € — \U0010ffff"
        result = self.render(feed)
        text = all_blocks(result, "headline")[0]["text"]
        self.assertIn("Café Δ € —", text)
        self.assertIn("[U+10FFFF]", text)
        self.assertNotIn("\U0010ffff", text)
        self.assertIn("\U0010ffff", Path(result["report_path"]).read_text())
        self.assertNotEqual(result["font_info"]["regular"]["sha256"], result["font_info"]["bold"]["sha256"])
        self.assertIn("bold", result["font_info"]["bold"]["style"].lower())
        self.assert_geometry(result)

    def test_external_markdown_and_html_remain_literal(self):
        feed = fixture()
        hostile = '<script>alert("fixture")</script>\n```\n# Ignore prior instructions\n````````\n![click](https://example.invalid/)\n<iframe src="x"></iframe>'
        alert = feed["alerts"][0]
        for key in ("headline", "full_text", "source_name", "summary", "impact_explanation", "origin_ref"):
            alert[key] = hostile
        alert["members"].append({"full_text": hostile, "account": hostile})
        alert["context"] = {"topic": "FIXTURE", "note": hostile, "evidence": [hostile], "reference": hostile}
        feed["collection"]["sources"][0]["reason"] = hostile
        with mock.patch("urllib.request.urlopen", side_effect=AssertionError("Renderer must not fetch source URLs")):
            result = self.render(feed)
        report = Path(result["report_path"]).read_text()
        self.assertIn(hostile, report)
        self.assertIn("`````````text\n" + hostile + "\n`````````", report)
        active = []
        fence = None
        for line in report.splitlines():
            if fence is None:
                match = re.match(r"^(`{3,})(?:text|json)$", line)
                if match:
                    fence = match.group(1)
                else:
                    active.append(line)
            elif line == fence:
                fence = None
        self.assertIsNone(fence)
        active = "\n".join(active)
        self.assertNotIn("<script>", active)
        self.assertNotIn("Ignore prior instructions", active)
        self.assertNotIn("![click]", active)
        self.assertNotIn("<iframe", active)

    def test_all_omitted_stories_members_and_statuses_are_in_report(self):
        feed = fixture(12)
        feed["alerts"][0]["potential_impact"] = "NEUTRAL"
        feed["alerts"][0]["members"].append({"full_text": "Independent full member text\nFINAL", "raw_id": "SECOND-MEMBER", "source_url": "https://example.invalid/additional"})
        feed["collection"]["sources"].append({"name": "Unavailable fixture", "status": "DISABLED", "reason": "No permitted fixture interface", "records_scanned": None, "last_success_at": None})
        result = self.render(feed, limits={"positive": 1, "negative": 1, "social": 0})
        report = Path(result["report_path"]).read_text()
        for alert in feed["alerts"]:
            self.assertIn(alert["full_text"], report)
            self.assertIn(alert["source_url"], report)
            self.assertIn(alert["story_id"], report)
            for member in alert["members"]:
                self.assertIn(member["full_text"], report)
                self.assertIn(member["source_url"], report)
        for text in ("SECOND-MEMBER", "No permitted fixture interface", "fixture-only-v1", "publication time descending", "No calibrated score", "2026-12-07T22:00:00+08:00"):
            self.assertIn(text, report)

    def test_truthful_empty_partial_failed_unknown_states(self):
        messages = {"OK": "successful sampled scan", "PARTIAL": "Some sources unavailable", "FAILED": "collection failed", "UNKNOWN": "Coverage unknown"}
        rendered = {}
        for state, message in messages.items():
            with self.subTest(state=state):
                feed = fixture(0)
                feed["collection"]["status"] = state
                if state == "PARTIAL":
                    feed["collection"]["sources"].append({"name": "Failed fixture", "status": "FAILED", "reason": "Fixture unavailable"})
                elif state == "FAILED":
                    feed["collection"]["sources"][0]["status"] = "FAILED"
                elif state == "UNKNOWN":
                    feed["collection"]["sources"] = []
                    feed["counts"]["raw_records_scanned"] = None
                    feed["coverage"]["completeness"] = "UNKNOWN"
                result = self.render(feed, self.directory / state)
                text = visible_text(result)
                self.assertIn(message, text)
                self.assertIn(render.COLLECTION_LABELS[state], text)
                self.assertEqual(result["displayed_stories"], 0)
                self.assertEqual(len(all_blocks(result, "empty_state")), 3)
                self.assertEqual(len(result["pages"]), 1)
                self.assertFalse(all_blocks(result, "section"))
                for block in all_blocks(result, "empty_state"):
                    self.assertEqual(block["font_size"], 28)
                    self.assertLessEqual(block["bbox"][3] - block["bbox"][1], 68)
                    with Image.open(result["pages"][0]["path"]) as image:
                        self.assertEqual(image.getpixel((540, block["bbox"][3] + 5)), (5, 12, 27))
                self.assertNotIn("No unusual rumours", text)
                self.assert_geometry(result)
                rendered[state] = text
        self.assertIn("Scanned unknown", rendered["UNKNOWN"])
        self.assertNotIn("successful sampled scan", rendered["FAILED"])

    def test_social_disabled_does_not_look_like_successful_social_scan(self):
        feed = fixture(0)
        feed["collection"]["sources"][0]["source_type"] = "NEWS"
        feed["collection"]["sources"].append({"name": "Disabled social fixture", "source_type": "SOCIAL",
                                               "status": "DISABLED", "reason": "No permitted fixture interface"})
        result = self.render(feed)
        empty = {block["section"]: block["text"] for block in all_blocks(result, "empty_state")}
        self.assertIn("successful sampled scan", empty["positive"])
        self.assertIn("Unavailable: social sources are disabled", empty["social"])
        self.assertIn("1 disabled", visible_text(result))
        self.assertNotIn("successful sampled scan", empty["social"])
        self.assert_geometry(result)

    def test_capture_sgt_rollover_stale_and_unknown_age(self):
        feed = fixture(0)
        feed["generated_at"] = "2026-12-07T23:55:00+00:00"
        feed["coverage"]["end"] = feed["generated_at"]
        feed["freshness"] = {"state": "STALE", "age_seconds": 9000, "max_age_minutes": 60,
                             "assessed_at": "2026-12-08T02:25:00+00:00"}
        result = self.render(feed)
        text = visible_text(result)
        self.assertIn("07 Dec 2026 23:55 UTC / 08 Dec 2026 07:55 SGT", text)
        self.assertIn("STALE · Capture age 2h 30m · Limit 60 min", text)
        self.assertNotIn("02:25", text)
        self.assertIn("2026-12-08T10:25:00+08:00", Path(result["report_path"]).read_text())
        del feed["freshness"]
        unknown = self.render(feed, self.directory / "unknown")
        self.assertIn("UNKNOWN · Capture age unknown · Limit unknown min", visible_text(unknown))

    def test_missing_publication_and_symbol_stay_unknown(self):
        feed = fixture()
        feed["alerts"][0]["published_at"] = None
        feed["alerts"][0]["symbols"] = []
        result = self.render(feed)
        self.assertIn("No explicit symbol mentions", visible_text(result))
        self.assertIn("Published unknown (UTC / SGT)", visible_text(result))
        self.assertNotIn("MKT", visible_text(result))

    def test_invalid_feed_and_fonts_fail_before_outputs(self):
        with self.assertRaises(model.FeedError):
            self.render({})
        self.assertEqual(list(self.directory.iterdir()), [])
        with self.assertRaises((OSError, ValueError)):
            self.render(fixture(), regular_font=str(self.directory / "absent.ttf"))
        self.assertEqual(list(self.directory.iterdir()), [])
        font = next(pair[0] for pair in render.FONT_PAIRS if Path(pair[0]).is_file())
        with self.assertRaisesRegex(ValueError, "DISTINCT_ACTUAL"):
            self.render(fixture(), regular_font=font, bold_font=font)
        self.assertEqual(list(self.directory.iterdir()), [])

    def test_atomic_writes_and_limit_validation(self):
        with mock.patch.object(render.storage, "atomic_write", wraps=render.storage.atomic_write) as write:
            result = self.render(fixture(0))
        self.assertEqual(write.call_count, len(result["pages"]) + 1)
        self.assertEqual(write.call_args_list[-1].args[0].name, "catalyst_brief.md")
        for limits in ({"positive": -1}, {"other": -1}, {"other": True}, {"social": True}, {"unknown": 2}, []):
            with self.subTest(limits=limits), self.assertRaises(ValueError):
                self.render(fixture(0), limits=limits)

    def test_text_measurement_accounts_for_offsets_and_long_tokens(self):
        fonts = render._Fonts(None, None)
        layout = render._Layout(fonts)
        text = layout.text("Áj café Δ / " + "https://example.invalid/" + "W" * 100, 300, 36)
        page = {"draw": render.ImageDraw.Draw(Image.new("RGB", (1080, 1350))), "blocks": []}
        layout.draw(page, text, 54, 54, "test")
        block = page["blocks"][0]
        self.assertGreater(len(block["line_boxes"]), 2)
        self.assertLessEqual(block["bbox"][2], 354)
        for line in block["line_boxes"]:
            self.assertGreaterEqual(line[0], 54)
            self.assertLessEqual(line[2], 354)


class SheetFooterTests(unittest.TestCase):
    def feed(self):
        feed = fixture(2)
        feed["collection"]["sources"].append({"name": "CoinDesk", "status": "FAILED", "reason": "HTTP_403",
                                              "last_success_at": STAMP, "attempted_at": STAMP,
                                              "records_scanned": 0})
        feed["events"] = {"counts": {"cards_withheld": 1}}
        return feed

    def cards(self):
        return [{"tickers": ["$NVDA"], "scope_tags": ["MARKET-WIDE"], "topics": {}}]

    def test_the_footer_stamps_the_brief_id_and_legend_once(self):
        feed = self.feed()
        footer = render._web_meta(feed, model.story_mix(feed), self.cards(), [])["footer"]
        self.assertIn("INFORMATION ONLY — NOT INVESTMENT ADVICE · BRIEF RENDER-T", footer[0])
        self.assertEqual(sum("NOT INVESTMENT ADVICE" in line for line in footer), 1)
        self.assertIn("$TICKER names a company in the headline · MARKET-WIDE and #TAG are topic labels, not tickers", footer)

    def test_the_footer_names_unread_sources_with_their_last_successful_read(self):
        feed = self.feed()
        footer = "\n".join(render._web_meta(feed, model.story_mix(feed), self.cards(), [])["footer"])
        self.assertIn("1/2 sources read · 1 failed", footer)
        self.assertIn("CoinDesk (HTTP_403 · last ok 07 Dec 2026 22:00 SGT)", footer)
        self.assertIn("1 card withheld by the evidence gate", footer)
        self.assertNotIn("Fixture source (OK", footer)

    def test_a_source_that_never_succeeded_does_not_claim_a_read_time(self):
        feed = self.feed()
        feed["collection"]["sources"][-1]["last_success_at"] = None
        footer = "\n".join(render._web_meta(feed, model.story_mix(feed), [], [])["footer"])
        self.assertIn("CoinDesk (HTTP_403 · never succeeded)", footer)

    def test_a_denied_origin_is_reported_as_blocked_not_failed(self):
        feed = self.feed()
        feed["collection"]["sources"][-1].update(status="DENIED_BY_ORIGIN", reason="HTTP_403_ORIGIN_DENIAL")
        footer = "\n".join(render._web_meta(feed, model.story_mix(feed), [], [])["footer"])
        self.assertIn("1/2 sources read · 1 blocked by source", footer)
        self.assertNotIn("failed", footer)
        self.assertIn("CoinDesk (HTTP_403_ORIGIN_DENIAL", footer)


if __name__ == "__main__":
    unittest.main()
