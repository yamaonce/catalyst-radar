import copy
import hashlib
import io
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from radar import briefing, cli, model, render, storage, telegram
from tests.test_render import LABEL, STAMP, all_blocks, fixture, visible_text
from tests.test_telegram import ENV, FakeTransport


def synthesis(feed, indices=(0,)):
    return {
        "schema_version": 2, "method": "QODER", "feed_id": feed["feed_id"],
        "evidence_id": briefing.evidence_id(feed), "is_fixture": feed["is_fixture"],
        **({"fixture_label": LABEL} if feed["is_fixture"] else {}), "created_at": STAMP,
        "items": [{"title": "Fixture reports describe an uncertain event",
                   "priority": "WATCH", "why_selected": "A fictional event tests editorial selection, not market importance.",
                   "watch_next": "Check the fictional evidence for the test outcome.",
                   "facts": [{"text": LABEL + ": fixture publishers describe a fictional event.",
                              "evidence": [{"story_id": feed["alerts"][i]["story_id"], "quote": feed["alerts"][i]["summary"]} for i in indices]}],
                   "why_it_matters": "This is a test of concise explanation, not real market information.",
                   "uncertainty": "No actual event or market effect is represented."}],
    }


class BriefingTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch("urllib.request.OpenerDirector.open", side_effect=AssertionError("TEST NETWORK FORBIDDEN")))
        self.feed = fixture(3)
        self.feed["briefing"] = synthesis(self.feed, (0, 1))

    def render(self, feed, directory=None, **kwargs):
        kwargs.setdefault("render_options", {"engine": "pillow"})
        return render.render_feed(feed, directory or self.root, **kwargs)

    def rejected(self, code):
        with self.assertRaisesRegex(model.FeedError, code):
            model.validate_feed(self.feed)

    def test_exact_evidence_binding_and_packet_do_not_mutate_capture(self):
        original = copy.deepcopy(self.feed)
        model.validate_feed(self.feed)
        packet = briefing.packet(self.feed)
        self.assertTrue(packet["is_fixture"])
        self.assertEqual(packet["evidence_id"], self.feed["briefing"]["evidence_id"])
        self.assertEqual(len(packet["candidates"]), 3)
        self.assertEqual(self.feed, original)
        self.assertEqual(briefing.item_section(self.feed["briefing"]["items"][0], {a["story_id"]: a for a in self.feed["alerts"]}), "other")

    def test_capture_content_and_source_metadata_changes_invalidate_synthesis(self):
        for field in ("headline", "summary", "full_text", "source_name", "origin_ref"):
            with self.subTest(field=field):
                altered = copy.deepcopy(self.feed)
                altered["alerts"][0][field] += " changed"
                with self.assertRaisesRegex(model.FeedError, "BRIEFING_EVIDENCE_MISMATCH"):
                    model.validate_feed(altered)
        self.feed["feed_id"] = "different-capture"
        self.rejected("BRIEFING_EVIDENCE_MISMATCH")

    def test_unknown_story_and_invented_quote_are_rejected(self):
        ref = self.feed["briefing"]["items"][0]["facts"][0]["evidence"][0]
        ref["story_id"] = "invented-story"
        self.rejected("BRIEFING_UNKNOWN_STORY")
        ref["story_id"] = self.feed["alerts"][0]["story_id"]
        ref["quote"] = "An invented claim not in the capture."
        self.rejected("BRIEFING_QUOTE_NOT_CAPTURED")

    def test_social_cannot_be_laundered_into_news(self):
        self.feed["briefing"] = synthesis(self.feed, (0, 2))
        self.rejected("BRIEFING_SOCIAL_MIXED_WITH_NEWS")
        self.feed["briefing"] = synthesis(self.feed, (2,))
        model.validate_feed(self.feed)
        item = self.feed["briefing"]["items"][0]
        self.assertEqual(briefing.item_section(item, {a["story_id"]: a for a in self.feed["alerts"]}), "social")

    def test_repeated_stories_do_not_create_more_themes(self):
        items = self.feed["briefing"]["items"]
        items.append(copy.deepcopy(items[0]))
        self.rejected("BRIEFING_REPEATED_STORY")

    def test_quality_exclusions_cannot_be_overridden_by_agent(self):
        self.feed["alerts"][0]["summary"] = "Here's why."
        self.feed["briefing"] = synthesis(self.feed)
        self.rejected("BRIEFING_EXCLUDED_SOURCE")

    def test_briefing_fixture_marker_and_fields_are_strict(self):
        self.feed["briefing"]["is_fixture"] = False
        self.rejected("BRIEFING_FIXTURE_MISMATCH")
        self.feed["briefing"]["is_fixture"] = True
        self.feed["briefing"]["destination"] = "not-authorized"
        self.rejected("INVALID_BRIEFING_FIELDS")

    def test_word_limits_missing_quotes_and_control_characters(self):
        original = copy.deepcopy(self.feed["briefing"])
        for mutate, code in (
            (lambda item: item.update(title="word " * 13), "BRIEFING_TEXT_LIMIT"),
            (lambda item: item.update(uncertainty="contains\na newline"), "BRIEFING_CONTROL_CHARACTER"),
            (lambda item: item["facts"][0].update(evidence=[]), "BRIEFING_CITATIONS_REQUIRED"),
            (lambda item: item["facts"][0].update(text="word " * 56), "BRIEFING_TEXT_LIMIT"),
        ):
            with self.subTest(code=code):
                self.feed["briefing"] = copy.deepcopy(original)
                mutate(self.feed["briefing"]["items"][0])
                self.rejected(code)

    def test_editorial_assessment_is_required_and_bounded(self):
        original = copy.deepcopy(self.feed["briefing"])
        for key in ("priority", "why_selected", "watch_next"):
            with self.subTest(missing=key):
                self.feed["briefing"] = copy.deepcopy(original)
                self.feed["briefing"]["items"][0].pop(key)
                self.rejected("INVALID_BRIEFING_ITEM")
        for key in ("why_selected", "watch_next"):
            for value in ("", "   ", "word " * 26, "two\nlines", None):
                with self.subTest(field=key, value=value):
                    self.feed["briefing"] = copy.deepcopy(original)
                    self.feed["briefing"]["items"][0][key] = value
                    self.rejected("BRIEFING_CONTROL_CHARACTER" if value == "two\nlines" else "BRIEFING_TEXT_LIMIT")
        for value in ("BUY", "BACKGROUND", "", None, []):
            with self.subTest(priority=value):
                self.feed["briefing"] = copy.deepcopy(original)
                self.feed["briefing"]["items"][0]["priority"] = value
                self.rejected("INVALID_BRIEFING_PRIORITY")

    def test_old_copy_only_contract_is_not_accepted(self):
        self.feed["briefing"]["schema_version"] = 1
        self.rejected("INVALID_BRIEFING_METHOD")

    def test_social_cannot_be_promoted_to_lead(self):
        self.feed["briefing"] = synthesis(self.feed, (2,))
        self.feed["briefing"]["items"][0]["priority"] = "LEAD"
        self.rejected("BRIEFING_SOCIAL_REQUIRES_WATCH")

    def test_editorial_text_counts_toward_item_and_briefing_limits(self):
        self.feed["briefing"] = synthesis(self.feed, (0,))
        item = self.feed["briefing"]["items"][0]
        item.update(title="title " * 12, why_it_matters="context " * 35, uncertainty="unknown " * 40,
                    why_selected="reason " * 25, watch_next="checkpoint " * 25)
        self.rejected("BRIEFING_ITEM_TOO_LONG")
        self.feed = fixture(6)
        self.feed["briefing"] = synthesis(self.feed)
        items = []
        for index in range(6):
            item = synthesis(self.feed, (index,))["items"][0]
            item.update(why_selected="reason " * 25, watch_next="checkpoint " * 25)
            items.append(item)
        self.feed["briefing"]["items"] = items
        self.rejected("BRIEFING_TOO_LONG")

    def test_editorial_judgements_are_recorded_and_change_material_identity(self):
        original_id = model.content_id(self.feed)
        item = self.feed["briefing"]["items"][0]
        item["priority"] = "LEAD"
        self.assertNotEqual(model.content_id(self.feed), original_id)
        result = self.render(self.feed)
        text = " ".join(visible_text(result).split())
        self.assertTrue(all_blocks(result, "briefing_title"))
        self.assertTrue(all(block["priority"] == "LEAD" for block in all_blocks(result) if block.get("briefing_id")))
        for label, key in (("WHY IT MAY MATTER", "why_it_matters"), ("CHECK NEXT", "watch_next"), ("STILL UNKNOWN", "uncertainty")):
            self.assertIn(label + " " + item[key], text)
        self.assertNotIn("Why included:", text)
        report = Path(result["report_path"]).read_text()
        self.assertIn("Editorial priority — not a trading signal", report)
        self.assertIn("Structural validation cannot prove", report)
        for key in ("why_selected", "watch_next"):
            self.assertIn(item[key], report)
            changed = copy.deepcopy(self.feed)
            changed["briefing"]["items"][0][key] = "A different fictional editorial assessment."
            self.assertNotEqual(model.content_id(changed), model.content_id(self.feed))

    def test_evidence_packet_includes_observation_without_claiming_novelty(self):
        packet = briefing.packet(self.feed)
        alerts = {a["story_id"]: a for a in self.feed["alerts"]}
        for candidate in packet["candidates"]:
            self.assertEqual(candidate["first_observed_at"], alerts[candidate["story_id"]]["first_observed_at"])
        self.assertIn("do not prove new events", packet["instructions"])

    def test_timestamp_cannot_predate_evidence(self):
        self.feed["briefing"]["created_at"] = "2026-12-07T13:59:59+00:00"
        self.rejected("BRIEFING_PREDATES_CAPTURE")

    def test_synthesis_is_material_but_authoring_timestamp_is_not(self):
        first = model.content_id(self.feed)
        self.feed["briefing"]["created_at"] = "2026-12-07T14:01:00+00:00"
        self.assertEqual(first, model.content_id(self.feed))
        self.feed["briefing"]["items"][0]["uncertainty"] = "The fixture outcome remains fictional."
        self.assertNotEqual(first, model.content_id(self.feed))

    def assert_briefing_geometry(self, result):
        for page in result["pages"]:
            self.assertEqual(page["width"], model.PAGE_WIDTH)
            self.assertTrue(model.PAGE_MIN_HEIGHT <= page["height"] <= model.PAGE_MAX_HEIGHT, page["height"])
            with Image.open(page["path"]) as image:
                self.assertEqual(image.size, (page["width"], page["height"]))
            self.assertEqual(hashlib.sha256(Path(page["path"]).read_bytes()).hexdigest(), page["sha256"])
            cards, texts, chips = [], [], []
            for block in page["blocks"]:
                self.assertFalse(block.get("truncated", False))
                box = block["bbox"]
                self.assertTrue(0 <= box[0] < box[2] <= page["width"] and 0 <= box[1] < box[3] <= page["height"], block)
                for line in block.get("line_boxes", []):
                    self.assertTrue(box[0] <= line[0] <= line[2] <= box[2] and box[1] <= line[1] <= line[3] <= box[3], block)
                if block["kind"] == "chip":
                    chips.append(box)
                else:
                    for previous in texts:
                        overlap = box[0] < previous[2] and box[2] > previous[0] and box[1] < previous[3] and box[3] > previous[1]
                        self.assertFalse(overlap, (block, previous))
                    for chip in chips:
                        inside = box[0] < chip[2] and box[2] > chip[0] and box[1] < chip[3] and box[3] > chip[1]
                        self.assertFalse(inside and not (chip[0] <= box[0] and box[2] <= chip[2]
                                                         and chip[1] <= box[1] and box[3] <= chip[3]), (block, chip))
                    texts.append(box)
                if block.get("briefing_id"):
                    cards.append(box[3])
            self.assertTrue(cards)
            unused = page["height"] - render.FOOTER_RULE - (max(cards) + render.CARD_PAD)
            self.assertTrue(0 <= unused <= 60, unused)

    def test_render_condenses_without_destroying_captures_or_claiming_confirmation(self):
        original = copy.deepcopy(self.feed)
        result = self.render(self.feed)
        self.assertEqual(self.feed, original)
        self.assertEqual(result["displayed_stories"], 2)
        self.assertEqual(result["omitted_stories"], 1)
        text = visible_text(result)
        self.assertIn("MARKET CATALYST RADAR", text)
        self.assertIn("STILL UNKNOWN", text)
        self.assertIn("other story in the full report", text)
        self.assertIn("INFORMATION ONLY", text)
        for dropped in ("Age limit", "Collected ", "Read 1 of", "B-", "Qoder summary"):
            self.assertNotIn(dropped, text)
        self.assertFalse(all_blocks(result, "headline"))
        self.assertEqual(len(all_blocks(result, "briefing_title")), 1)
        report = Path(result["report_path"]).read_text()
        self.assertLess(report.index("## Concise briefing"), report.index("## Reader's briefing"))
        self.assertIn("Qoder selects up to six evidence-linked themes", report)
        self.assertIn("B- theme reference", report)
        self.assertNotIn("Each image card carries a stable R- story reference", report)
        for alert in self.feed["alerts"]:
            self.assertIn(alert["full_text"], report)
            self.assertIn(alert["source_url"], report)
        self.assert_briefing_geometry(result)

    def test_social_synthesis_is_marked_on_every_card(self):
        self.feed["briefing"] = synthesis(self.feed, (2,))
        result = self.render(self.feed)
        text = " ".join(visible_text(result).split())
        self.assertIn("SOCIAL / RUMOUR · Fixture source", text)
        self.assertTrue(all(b["section"] == "social" and b["priority"] == "WATCH"
                            for b in all_blocks(result, "briefing_title")))
        self.assertTrue(all(b["section"] == "social" for b in all_blocks(result) if b.get("briefing_id")))
        self.assert_briefing_geometry(result)

    def test_source_and_omission_counts_use_correct_singular_and_plural(self):
        text = " ".join(visible_text(self.render(self.feed)).split())
        self.assertIn("· 2 captured reports", text)
        self.assertIn("1 other story in the full report", text)
        self.feed["briefing"] = synthesis(self.feed, (0,))
        text = " ".join(visible_text(self.render(self.feed)).split())
        self.assertIn("· 1 captured report", text)
        self.assertIn("2 other stories in the full report", text)
        for typo in ("1 captured reports", "2 other story in"):
            self.assertNotIn(typo, text)

    def test_six_themes_pack_three_cards_per_dynamic_height_page(self):
        feed = fixture(6)
        feed["briefing"] = synthesis(feed, (0,))
        feed["briefing"]["items"] = []
        for index in range(6):
            item = synthesis(feed, (index,))["items"][0]
            item.update(title=f"Fixture theme {index} reported", facts=[{**item["facts"][0], "text": f"{LABEL}: short claim {index}."}],
                        why_it_matters="Short consequence.", watch_next="Short checkpoint.", uncertainty="Short caveat.")
            feed["briefing"]["items"].append(item)
        result = self.render(feed)
        self.assertEqual(len(result["pages"]), 3)
        seen = set()
        for page in result["pages"]:
            self.assertLess(page["height"], model.PAGE_MAX_HEIGHT)
            titles = [b for b in page["blocks"] if b["role"] == "briefing_title"]
            self.assertLessEqual(len(titles), 3)
            page_ids = {b["briefing_id"] for b in page["blocks"] if b.get("briefing_id")}
            self.assertEqual(len(page_ids & {b["briefing_id"] for b in titles if b.get("briefing_id")}), len(titles))
            self.assertFalse(page_ids - seen - {b["briefing_id"] for b in titles if b.get("briefing_id")})
            seen |= page_ids
        self.assertEqual(len(all_blocks(result, "briefing_title")), 6)
        self.assert_briefing_geometry(result)

    def maxed_item(self, feed, index):
        item = synthesis(feed, (index,))["items"][0]
        item.update(title=" ".join(f"headline{value}" for value in range(12)), why_selected=" ".join(["reason"] * 20),
                    why_it_matters=" ".join(["consequence"] * 20), watch_next=" ".join(["checkpoint"] * 7),
                    uncertainty=" ".join(["unknown"] * 6))
        item["facts"] = [{"text": " ".join(["claim"] * 55), "evidence": item["facts"][0]["evidence"]}]
        return item

    def test_tall_cards_split_only_when_a_frame_stays_useful(self):
        feed = fixture(3)
        items = [self.maxed_item(feed, 0), self.maxed_item(feed, 1)]
        draft = synthesis(feed, (0,))
        feed["briefing"] = {key: value for key, value in draft.items() if key != "items"}
        feed["briefing"]["items"] = items
        result = self.render(feed)
        self.assertEqual(len(result["pages"]), 2)
        self.assert_briefing_geometry(result)
        for page in result["pages"]:
            for card_id in {block["briefing_id"] for block in page["blocks"] if block.get("briefing_id")}:
                blocks = [block for block in page["blocks"] if block.get("briefing_id") == card_id]
                rows = len({block["bbox"][1] for block in blocks})
                if any(block["role"] == "briefing_continuation" for block in blocks):
                    self.assertGreaterEqual(rows, render.MIN_SPLIT_ROWS)
                if all(block["role"] != "briefing_stamp" for block in blocks):
                    self.assertGreaterEqual(rows, render.MIN_SPLIT_ROWS)
        rendered = " ".join(visible_text(result).split())
        for item in items:
            for key in ("title", "why_it_matters", "watch_next", "uncertainty"):
                self.assertIn(" ".join(item[key].split()), rendered)
            self.assertIn(" ".join(item["facts"][0]["text"].split()), rendered)

    def test_plain_freshness_keeps_old_and_unknown_distinct(self):
        self.assertIn("Recent", render._freshness(self.feed, plain=True))
        old = copy.deepcopy(self.feed)
        old["freshness"]["state"] = "STALE"
        self.assertIn("Old: needs a new scan", render._freshness(old, plain=True))
        self.assertNotIn("Recent", render._freshness(old, plain=True))
        unknown = render._freshness({}, plain=True)
        self.assertEqual(unknown, "Age not checked · Collection time unknown · Age limit unknown")
        self.assertNotIn("unknown ago", unknown)

    def test_plain_collection_labels_preserve_failure_states(self):
        for state, label in (("OK", "Scan complete"), ("PARTIAL", "Some sources failed"),
                             ("FAILED", "Scan failed"), ("UNKNOWN", "Scan coverage unknown")):
            with self.subTest(state=state):
                feed = copy.deepcopy(self.feed)
                feed["collection"]["status"] = state
                layout = render._Layout(render._Fonts(None, None))
                page = render._new_page(layout, feed, model.story_mix(feed), 2, 1, True)
                collection = next(block["text"] for block in page["blocks"] if block["role"] == "collection")
                self.assertIn(label, collection)
                if state != "OK":
                    self.assertNotIn("Scan complete", collection)

    def test_explicit_handoff_missing_or_wrong_file_fails_without_old_image(self):
        storage.write_json(self.root / "config.json", storage.read_json(storage.ROOT / "config.json"))
        raw = copy.deepcopy(self.feed)
        draft = raw.pop("briefing")
        storage.write_json(self.root / "data" / "catalyst_feed.json", raw)
        storage.write_json(self.root / "data" / "agent_briefing.json", draft)
        path = self.root / "data" / "agent_briefing.json"
        result, code = cli.run_pipeline(self.root, harvest=False, briefing_path=path, as_of=model.timestamp(STAMP))
        self.assertEqual(code, 0)
        self.assertEqual(storage.read_json(Path(result["output_dir"]) / "input.json")["briefing"], draft)
        self.assertEqual(storage.read_json(self.root / "data" / "catalyst_feed.json"), raw)
        draft["feed_id"] = "wrong-capture"
        storage.write_json(path, draft)
        result, code = cli.run_pipeline(self.root, harvest=False, briefing_path=path)
        self.assertEqual((code, result["status"], result["pages"], result["error"]), (1, "FAILED", [], "BRIEFING_EVIDENCE_MISMATCH"))
        result, code = cli.run_pipeline(self.root, harvest=False, briefing_path=self.root / "missing.json")
        self.assertEqual((code, result["status"], result["pages"]), (1, "FAILED", []))

    def test_packet_command_labels_unwritten_synthesis(self):
        storage.write_json(self.root / "data" / "catalyst_feed.json", self.feed)
        output = io.StringIO()
        with redirect_stdout(output):
            code = cli.main(["--root", str(self.root), "briefing-input"])
        self.assertEqual(code, 0)
        self.assertIn("NOT_YET_WRITTEN", output.getvalue())
        self.assertEqual(storage.read_json(self.root / "data" / "briefing_input.json")["evidence_id"], briefing.evidence_id(self.feed))

    def test_fixture_synthesis_still_cannot_publish(self):
        transport = FakeTransport()
        result = telegram.publish(self.feed, {}, self.root / "state", ENV, transport=transport)
        self.assertEqual(result["status"], "REFUSED_FIXTURE")
        self.assertEqual(transport.calls, [])
