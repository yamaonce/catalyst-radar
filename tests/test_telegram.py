"""Isolated TEST FIXTURE — NOT MARKET DATA; every network path is mocked."""
from __future__ import annotations

import copy
import hashlib
import io
import json
import struct
import tempfile
import unittest
import urllib.error
import uuid
import zlib
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch

from radar import events, model, storage, telegram

LABEL = "TEST FIXTURE — NOT MARKET DATA"
TOKEN = "123456:TEST_FIXTURE_NOT_A_REAL_BOT_TOKEN"
CHAT = -100123456
ENV = {"TELEGRAM_BOT_TOKEN": TOKEN, "TELEGRAM_CHAT_ID": str(CHAT), "TELEGRAM_PUBLISH_ENABLED": "true"}
ROOT = Path(__file__).resolve().parents[1]


def png(width=1080, height=1350):
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
    pixels = (b"\0" + b"\x05\x0c\x1b" * width) * height
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + chunk(b"tEXt", b"Description\0" + LABEL.encode("utf-8"))
            + chunk(b"IDAT", zlib.compress(pixels)) + chunk(b"IEND", b""))


def fixture_feed(now, stories=1):
    stamp = model.iso(now)
    alerts = []
    for number in range(stories):
        alerts.append({
            "alert_id": f"test-alert-{number}", "story_id": f"test-story-{number}", "origin_ref": f"test-origin-{number}",
            "symbols": [], "headline": LABEL, "summary": LABEL, "full_text": LABEL + " 中文 source text",
            "source_name": LABEL, "source_type": "NEWS", "source_url": "https://example.invalid/test-only",
            "published_at": stamp, "first_observed_at": stamp, "provenance": "UNVERIFIED",
            "verification_state": "UNCHECKED", "verification_refs": [], "potential_impact": "UNKNOWN",
            "impact_explanation": LABEL, "classification": {"method": "NONE"}, "members": [f"test-origin-{number}"],
            "provenance_chain": {"page_publisher": LABEL, "collected_from": LABEL, "collected_from_id": "test-source",
                                 "collected_via": "registered feed endpoint", "origin_claimed": None,
                                 "origin_state": "NOT_STATED", "syndicated": False, "note": LABEL,
                                 "reference": "provenance-chain-v1"},
        })
    return {
        "schema_version": 1, "mode": "INFORMATION_ONLY", "is_fixture": True, "fixture_label": LABEL,
        "feed_id": "test-feed-" + uuid.uuid4().hex, "generated_at": stamp,
        "coverage": {"start": model.iso(now - timedelta(hours=1)), "end": stamp, "completeness": "BOUNDED_SAMPLE"},
        "collection": {"status": "OK", "sources": [{"name": LABEL, "status": "OK", "records_scanned": stories,
                                                       "attempted_at": stamp, "last_success_at": stamp}]},
        "counts": {"raw_records_scanned": stories, "unique_stories": stories, "displayed_stories": stories, "omitted_stories": 0},
        "freshness": {"state": "CURRENT", "max_age_minutes": 60, "age_seconds": 0, "assessed_at": stamp},
        "alerts": alerts,
    }


def message(kind="photo", message_id=11, chat=CHAT):
    result = {"message_id": message_id, "chat": {"id": chat}}
    if kind == "text":
        result["text"] = "CATALYST RADAR test message"
        return {"ok": True, "result": result}
    media = {"file_id": "TEST_FIXTURE_FILE", "file_unique_id": "TEST_FIXTURE_UNIQUE"}
    if kind == "photo":
        result[kind] = [{**media, "width": 1080, "height": 1350}]
    else:
        result[kind] = {**media, "file_name": "catalyst_brief.md"}
    return {"ok": True, "result": result}


class FakeTransport:
    def __init__(self, uploads=(), *, bot_id=123456, chat=CHAT):
        self.uploads = list(uploads)
        self.bot_id, self.chat = bot_id, chat
        self.calls = []
        self.before_upload = None

    def __call__(self, method, fields, file=None):
        self.calls.append((method, copy.deepcopy(fields), file))
        if method == "getMe":
            return {"ok": True, "result": {"id": self.bot_id, "is_bot": True}}
        if method == "getChat":
            return {"ok": True, "result": {"id": self.chat}}
        if self.before_upload:
            self.before_upload(method, fields, file)
        response = self.uploads.pop(0) if self.uploads else message(
            "text" if method == "sendMessage" else "photo" if method == "sendPhoto" else "document")
        if isinstance(response, BaseException):
            raise response
        return response

    @property
    def sends(self):
        return [call for call in self.calls if call[0] in {"sendPhoto", "sendDocument"}]


class PublisherTests(unittest.TestCase):
    def setUp(self):
        # Even an accidental default transport cannot access the network. Checking
        # call counts catches attempts even when the publisher sanitizes errors.
        self.network_guards = []
        for target in ("urllib.request.urlopen", "urllib.request.OpenerDirector.open", "socket.create_connection", "socket.socket.connect"):
            guard = patch(target, side_effect=AssertionError("UNMOCKED_NETWORK_FORBIDDEN"))
            mock = guard.start()
            self.network_guards.append(mock)
            self.addCleanup(guard.stop)
        self.temp = tempfile.TemporaryDirectory(prefix="telegram-test-", dir=ROOT / "tests")
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)
        self.output = self.directory / "reports"
        self.output.mkdir()
        self.state_dir = self.directory / "state"
        self.now = datetime.now(timezone.utc).replace(microsecond=0)
        self.clock = patch.object(telegram, "_now", return_value=self.now)
        self.clock.start()
        self.addCleanup(self.clock.stop)
        self.sleep = patch.object(telegram, "_sleep")
        self.sleep_mock = self.sleep.start()
        self.addCleanup(self.sleep.stop)
        self.feed = fixture_feed(self.now)
        # Strip this flag ONLY in these mocked-transport tests. Conspicuous
        # fixture labels remain in every fake story/report/image.
        self.feed["is_fixture"] = False
        self.manifest = self.render(self.feed)
        self.fake = FakeTransport()

    def tearDown(self):
        for guard in self.network_guards:
            guard.assert_not_called()

    def render(self, feed, pages=1):
        metadata = []
        for number in range(pages):
            path = self.output / f"test-fixture-{number}.png"
            data = png()
            path.write_bytes(data)
            metadata.append({"path": str(path), "width": 1080, "height": 1350, "sha256": hashlib.sha256(data).hexdigest()})
        report = self.output / "test-fixture.txt"
        report.write_text(LABEL + "\n" + json.dumps(feed, ensure_ascii=False), encoding="utf-8")
        manifest = {"status": "RENDERED", "run_id": uuid.uuid4().hex, "feed_id": feed["feed_id"],
                    "content_id": model.content_id(feed), "output_dir": str(self.output), "pages": metadata,
                    "report_path": str(report), "report_sha256": hashlib.sha256(report.read_bytes()).hexdigest()}
        storage.write_json(self.output / "manifest.json", manifest)
        return manifest

    def send(self, **kwargs):
        return telegram.publish(self.feed, self.manifest, self.state_dir, ENV, transport=self.fake, **kwargs)

    def state(self):
        return storage.read_json(self.state_dir / "delivery.json")

    def destination(self):
        return next(iter(self.state()["destinations"].values()))

    def persist_manifest(self):
        storage.write_json(self.output / "manifest.json", self.manifest)

    def test_missing_credentials_never_network(self):
        for env in ({}, {"TELEGRAM_BOT_TOKEN": TOKEN}, {"TELEGRAM_CHAT_ID": str(CHAT)}):
            with self.subTest(env_keys=list(env)):
                self.assertEqual(telegram.check_destination(env)["status"], "NOT_CONFIGURED")
                result = telegram.publish(self.feed, self.manifest, self.state_dir, env)
                self.assertEqual(result["status"], "NOT_CONFIGURED")

    def test_numeric_destination_and_explicit_enable_required(self):
        for chat in ("@someone", "https://example.invalid", "0", True, "-0", "0123"):
            with self.subTest(chat=chat):
                result = telegram.check_destination({**ENV, "TELEGRAM_CHAT_ID": chat}, transport=self.fake)
                self.assertEqual(result["status"], "NOT_CONFIGURED")
        for enabled in (None, "false", True, "TRUE"):
            result = telegram.publish(self.feed, self.manifest, self.state_dir, {**ENV, "TELEGRAM_PUBLISH_ENABLED": enabled}, transport=self.fake)
            self.assertEqual(result["status"], "NOT_ENABLED")
        self.assertFalse(self.fake.calls)

    def test_read_only_verification_does_not_require_enable_or_claim_write_permission(self):
        result = telegram.check_destination({**ENV, "TELEGRAM_PUBLISH_ENABLED": "false"}, transport=self.fake)
        self.assertEqual(result["status"], "VERIFIED_READ_ONLY")
        self.assertEqual(result["reason"], "WRITE_PERMISSION_NOT_VERIFIED")
        self.assertEqual([call[0] for call in self.fake.calls], ["getMe", "getChat"])
        self.assertEqual(self.fake.calls[1][1], {"chat_id": CHAT})
        self.assertNotIn(TOKEN, json.dumps(result))

    def test_invalid_bot_identity_is_not_verified(self):
        for identity in ({"id": 123456, "is_bot": False}, {"id": 0, "is_bot": True}, {"id": True, "is_bot": True},
                         {"id": 999999, "is_bot": True}, {"is_bot": True}):
            fake = Mock(return_value={"ok": True, "result": identity})
            self.assertEqual(telegram.check_destination(ENV, transport=fake)["status"], "READ_CHECK_FAILED")
            fake.assert_called_once()

    def test_read_destination_mismatch_blocks_upload(self):
        self.fake = FakeTransport(chat=CHAT - 1)
        self.assertEqual(self.send()["status"], "DESTINATION_MISMATCH")
        self.assertFalse(self.fake.sends)

    def test_fixture_and_alias_refused_before_network(self):
        for field in ("is_fixture", "fixture"):
            feed = copy.deepcopy(self.feed)
            feed[field] = True
            result = telegram.publish(feed, self.manifest, self.state_dir, ENV, transport=self.fake)
            self.assertEqual(result["status"], "REFUSED_FIXTURE")
        self.assertFalse(self.fake.calls)

    def test_changed_agent_synthesis_is_material_and_must_match_render(self):
        from radar.briefing import evidence_id
        self.feed['briefing'] = {
            'schema_version': 2, 'method': 'QODER', 'feed_id': self.feed['feed_id'],
            'evidence_id': evidence_id(self.feed), 'is_fixture': False, 'created_at': model.iso(self.now),
            'items': [{'title': 'Fixture briefing', 'facts': [{'text': LABEL, 'evidence': [
                {'story_id': self.feed['alerts'][0]['story_id'], 'quote': self.feed['alerts'][0]['full_text']}]}],
                'priority': 'WATCH', 'why_selected': 'Fictional selection reasoning only.',
                'watch_next': 'Check fictional test evidence.',
                'why_it_matters': 'Fictional test context only.', 'uncertainty': 'Not actual market data.'}]
        }
        self.manifest = self.render(self.feed)
        self.assertEqual(self.send()['status'], 'SENT')
        self.assertEqual(self.send()['status'], 'SKIPPED_NO_CHANGE')
        self.feed['briefing']['items'][0]['uncertainty'] = 'Revised fictional test explanation only.'
        self.assertEqual(self.send()['status'], 'MANIFEST_REJECTED')
        self.manifest = self.render(self.feed)
        self.assertEqual(self.send()['status'], 'SENT')
        self.assertEqual(self.send()['status'], 'SKIPPED_NO_CHANGE')

    def test_collection_failed_unknown_missing_or_malformed_refused(self):
        for status in ("FAILED", "UNKNOWN", None):
            feed = copy.deepcopy(self.feed)
            if status is None:
                feed.pop("collection")
            else:
                feed["collection"]["status"] = status
                feed["collection"]["sources"] = [] if status == "UNKNOWN" else [{"name": LABEL, "status": "FAILED", "records_scanned": None}]
            result = telegram.publish(feed, self.manifest, self.state_dir, ENV, transport=self.fake)
            self.assertIn(result["status"], {"INVALID_FEED", "COLLECTION_BLOCKED"})
        for feed in (None, {}, {"token": TOKEN}):
            self.assertEqual(telegram.publish(feed, self.manifest, self.state_dir, ENV, transport=self.fake)["status"], "INVALID_FEED")
        self.assertFalse(self.fake.calls)

    def test_stale_unknown_and_invalid_policy_refused(self):
        for freshness in (None, {"state": "UNKNOWN", "assessed_at": model.iso(self.now)},
                          {"state": "STALE", "assessed_at": model.iso(self.now)},
                          *({"state": "CURRENT", "assessed_at": model.iso(self.now), "max_age_minutes": age}
                            for age in (None, 0, -1, True, "60", float("nan"), float("inf")))):
            self.feed["freshness"] = freshness
            self.assertIn(self.send()["status"], {"STALE", "FRESHNESS_UNKNOWN"})
        self.assertFalse(self.fake.calls)

    def test_wall_clock_rejects_old_feed_even_with_current_flag(self):
        with patch.object(telegram, "_now", return_value=self.now + timedelta(minutes=61)):
            result = self.send()
        self.assertEqual(result["status"], "STALE")
        self.assertEqual(result["reason"], "WALL_CLOCK_FRESHNESS_EXCEEDED")
        self.assertFalse(self.fake.calls)

    def test_future_generated_timestamp_is_refused(self):
        self.feed["generated_at"] = model.iso(self.now + timedelta(minutes=1))
        self.assertEqual(self.send()["status"], "INVALID_FEED")
        self.assertFalse(self.fake.calls)

    def test_sends_valid_photos_and_optional_report_with_safe_metadata(self):
        self.manifest = self.render(self.feed, pages=2)
        result = self.send(include_report=True)
        self.assertEqual(result["status"], "SENT")
        self.assertEqual([r["status"] for r in result["pages"]], ["SENT", "SENT"])
        self.assertEqual(result["report"]["status"], "SENT")
        self.assertEqual([c[0] for c in self.fake.sends], ["sendPhoto", "sendPhoto", "sendDocument"])
        for method, fields, file in self.fake.sends:
            self.assertEqual(fields["chat_id"], CHAT)
            self.assertLessEqual(len(fields["caption"]), 1024)
            self.assertNotIn(LABEL, fields["caption"])
            self.assertNotIn("parse_mode", fields)
            self.assertIsInstance(file["data"], bytes)
            self.assertIn(file["filename"], {"catalyst.png", "catalyst_brief.md"})
        state = self.state()
        self.assertNotIn(TOKEN, json.dumps(state))
        self.assertNotIn(str(CHAT), json.dumps(state))
        self.assertNotIn("TEST_FIXTURE_UNIQUE", json.dumps(state))
        self.assertTrue(self.destination()["has_success"])

    def test_pending_state_is_durable_before_each_attempt(self):
        self.manifest = self.render(self.feed, pages=2)
        self.fake = FakeTransport([{"ok": False, "error_code": 429, "parameters": {"retry_after": 1}}, message(), message()])
        observed = []
        def check(method, fields, file):
            batch = self.destination()["batches"][-1]
            self.assertEqual(batch["status"], "PENDING")
            self.assertEqual(sum(r["status"] == "PENDING" for r in batch["pages"]), 1)
            observed.append(copy.deepcopy(batch["pages"]))
        self.fake.before_upload = check
        self.assertEqual(self.send()["status"], "SENT")
        self.assertEqual(len(observed), 3)
        self.assertEqual(observed[1][0]["attempts"], 2)
        self.assertEqual(observed[2][0]["status"], "SENT")

    def test_api_rejection_is_recorded_without_description_or_token(self):
        self.fake = FakeTransport([{"ok": False, "error_code": 403, "description": "https://api.telegram.org/bot" + TOKEN}])
        result = self.send()
        self.assertEqual(result["status"], "API_REJECTED")
        self.assertEqual(result["pages"][0]["status"], "API_REJECTED")
        self.assertNotIn(TOKEN, json.dumps(result) + json.dumps(self.state()))
        self.assertEqual(self.send()["status"], "OWNER_REVIEW_REQUIRED")
        self.assertEqual(len(self.fake.sends), 1)

    def test_invalid_json_timeout_and_server_errors_are_unknown_not_retried(self):
        for index, response in enumerate((ValueError("INVALID_JSON " + TOKEN), TimeoutError("url/" + TOKEN),
                                           {"ok": False, "error_code": 500, "description": TOKEN},
                                           {"ok": False, "error_code": 408, "description": TOKEN},
                                           {"ok": False, "error_code": 499, "description": TOKEN}, None,
                                           {"ok": "true", "result": {}}, {"ok": True, "result": {}},
                                           {"ok": False}, {"ok": True, "result": {"message_id": True}})):
            with self.subTest(index=index):
                state = self.directory / f"uncertain-{index}"
                fake = FakeTransport([response])
                result = telegram.publish(self.feed, self.manifest, state, ENV, transport=fake)
                self.assertEqual(result["status"], "DELIVERY_UNKNOWN")
                repeated = telegram.publish(self.feed, self.manifest, state, ENV, transport=fake)
                self.assertEqual(repeated["status"], "DELIVERY_UNKNOWN")
                self.assertTrue(repeated["blocked"])
                self.assertEqual(len(fake.sends), 1)
                self.assertNotIn(TOKEN, json.dumps(result) + (state / "delivery.json").read_text())
        self.sleep_mock.assert_not_called()

    def test_message_identity_requires_chat_message_and_media(self):
        malformed = [message(chat=CHAT - 1), message(message_id=0), message(message_id=True), message(kind="document")]
        missing_unique = message()
        del missing_unique["result"]["photo"][0]["file_unique_id"]
        malformed.append(missing_unique)
        for index, response in enumerate(malformed):
            fake = FakeTransport([response])
            result = telegram.publish(self.feed, self.manifest, self.directory / f"identity-{index}", ENV, transport=fake)
            self.assertEqual(result["status"], "DELIVERY_UNKNOWN")
            self.assertNotIn("message_id", result["pages"][0])

    def test_document_identity_is_required(self):
        self.fake = FakeTransport([message(), message()])
        result = self.send(include_report=True)
        self.assertEqual(result["status"], "DELIVERY_UNKNOWN")
        self.assertEqual(result["pages"][0]["status"], "SENT")
        self.assertEqual(result["report"]["status"], "DELIVERY_UNKNOWN")

    def test_explicit_429_one_bounded_retry(self):
        self.fake = FakeTransport([{"ok": False, "error_code": 429, "parameters": {"retry_after": 5}}, message()])
        result = self.send()
        self.assertEqual(result["status"], "SENT")
        self.assertEqual(result["pages"][0]["attempts"], 2)
        self.assertEqual(len(self.fake.sends), 2)
        self.sleep_mock.assert_called_once_with(5)

    def test_long_or_missing_429_delay_is_recorded_without_sleep(self):
        for index, delay in enumerate((6, 1000, None, -1, True, "1")):
            response = {"ok": False, "error_code": 429, "parameters": {"retry_after": delay}}
            fake = FakeTransport([response])
            result = telegram.publish(self.feed, self.manifest, self.directory / f"rate-{index}", ENV, transport=fake)
            self.assertEqual(result["status"], "RATE_LIMITED")
            self.assertEqual(len(fake.sends), 1)
        self.sleep_mock.assert_not_called()

    def test_second_429_does_not_retry_again(self):
        rate = {"ok": False, "error_code": 429, "parameters": {"retry_after": 0}}
        self.fake = FakeTransport([rate, rate, message()])
        result = self.send()
        self.assertEqual(result["status"], "RATE_LIMITED")
        self.assertEqual(len(self.fake.sends), 2)
        self.sleep_mock.assert_called_once_with(0)

    def test_partial_batch_retains_sent_page_and_blocks_changed_content(self):
        self.manifest = self.render(self.feed, pages=3)
        self.fake = FakeTransport([message(), {"ok": False, "error_code": 400, "description": TOKEN}])
        result = self.send()
        self.assertEqual(result["status"], "PARTIAL")
        self.assertEqual([r["status"] for r in result["pages"]], ["SENT", "API_REJECTED", "NOT_ATTEMPTED"])
        self.feed["alerts"][0]["full_text"] += " material test update"
        self.manifest = self.render(self.feed)
        repeated = self.send()
        self.assertEqual(repeated["status"], "OWNER_REVIEW_REQUIRED")
        self.assertEqual(repeated["pages"][0]["message_id"], 11)
        self.assertEqual(len(self.fake.sends), 2)

    def test_partial_timeout_is_unknown_and_blocks_all_subsequent_content(self):
        self.manifest = self.render(self.feed, pages=3)
        self.fake = FakeTransport([message(), TimeoutError(TOKEN)])
        result = self.send()
        self.assertEqual(result["status"], "DELIVERY_UNKNOWN")
        self.assertEqual([r["status"] for r in result["pages"]], ["SENT", "DELIVERY_UNKNOWN", "NOT_ATTEMPTED"])
        self.feed["alerts"][0]["summary"] += " changed test material"
        self.manifest = self.render(self.feed)
        self.assertEqual(self.send()["status"], "DELIVERY_UNKNOWN")
        self.assertEqual(len(self.fake.sends), 2)

    def test_crash_after_possible_acceptance_leaves_pending_and_never_resends(self):
        self.fake = FakeTransport([KeyboardInterrupt()])
        with self.assertRaises(KeyboardInterrupt):
            self.send()
        self.assertEqual(self.destination()["batches"][0]["pages"][0]["status"], "PENDING")
        self.fake = FakeTransport()
        result = self.send()
        self.assertEqual(result["status"], "DELIVERY_UNKNOWN")
        self.assertEqual(result["pages"][0]["status"], "DELIVERY_UNKNOWN")
        self.assertFalse(self.fake.sends)

    def test_state_write_failure_before_upload_sends_nothing(self):
        with patch.object(storage, "write_json", side_effect=OSError("secret " + TOKEN)):
            result = self.send()
        self.assertEqual(result["status"], "STATE_ERROR")
        self.assertNotIn(TOKEN, json.dumps(result))
        self.assertFalse(self.fake.sends)

    def test_state_write_failure_after_upload_retains_pending(self):
        actual = storage.write_json
        writes = []
        def fail_after_pending(path, value):
            writes.append(path)
            if len(writes) == 2:
                raise OSError(TOKEN)
            return actual(path, value)
        with patch.object(storage, "write_json", side_effect=fail_after_pending):
            result = self.send()
        self.assertEqual(result["status"], "DELIVERY_UNKNOWN")
        self.assertEqual(self.destination()["batches"][0]["pages"][0]["status"], "PENDING")
        self.assertEqual(self.send()["status"], "DELIVERY_UNKNOWN")
        self.assertEqual(len(self.fake.sends), 1)

    def test_material_dedup_ignores_generation_and_observation_timestamp(self):
        self.assertEqual(self.send()["status"], "SENT")
        self.feed["generated_at"] = model.iso(self.now + timedelta(seconds=2))
        self.feed["alerts"][0]["first_observed_at"] = self.feed["generated_at"]
        self.feed["feed_id"] = "test-next-feed"
        self.manifest = self.render(self.feed)
        self.assertEqual(self.send()["status"], "SKIPPED_NO_CHANGE")
        self.assertEqual(len(self.fake.sends), 1)

    def test_story_reordering_and_rolling_coverage_do_not_trigger_resend(self):
        self.feed = fixture_feed(self.now, stories=3)
        self.feed["is_fixture"] = False
        self.manifest = self.render(self.feed)
        self.assertEqual(self.send()["status"], "SENT")
        self.feed["alerts"].reverse()
        self.manifest = self.render(self.feed)
        self.assertEqual(self.send()["status"], "SKIPPED_NO_CHANGE")
        self.feed["alerts"].pop()
        self.feed["counts"].update(unique_stories=2, displayed_stories=2)
        self.manifest = self.render(self.feed)
        self.assertEqual(self.send()["status"], "SKIPPED_NO_CHANGE")
        self.assertEqual(len(self.fake.sends), 1)
        self.assertEqual(len(self.destination()["sent_stories"]), 3)

    def test_material_correction_and_new_story_are_sent(self):
        self.assertEqual(self.send()["status"], "SENT")
        self.feed["alerts"][0]["full_text"] += " corrected test material"
        self.manifest = self.render(self.feed)
        self.assertEqual(self.send()["status"], "SENT")
        self.feed["alerts"].append(fixture_feed(self.now, stories=2)["alerts"][1])
        self.feed["counts"].update(unique_stories=2, displayed_stories=2)
        self.manifest = self.render(self.feed)
        self.assertEqual(self.send()["status"], "SENT")
        self.assertEqual(len(self.fake.sends), 3)

    def test_successful_empty_scan_is_sent_once_then_deduplicated(self):
        self.feed = fixture_feed(self.now, stories=0)
        self.feed["is_fixture"] = False
        self.manifest = self.render(self.feed)
        self.assertEqual(self.send()["status"], "SENT")
        self.feed["generated_at"] = model.iso(self.now + timedelta(seconds=1))
        self.manifest = self.render(self.feed)
        self.assertEqual(self.send()["status"], "SKIPPED_NO_CHANGE")
        self.assertEqual(len(self.fake.sends), 1)

    def test_destination_scoped_dedup_and_token_rotation(self):
        self.assertEqual(self.send()["status"], "SENT")
        rotated = {**ENV, "TELEGRAM_BOT_TOKEN": "123456:TEST_FIXTURE_ROTATED_SECRET"}
        result = telegram.publish(self.feed, self.manifest, self.state_dir, rotated, transport=self.fake)
        self.assertEqual(result["status"], "SKIPPED_NO_CHANGE")
        result = telegram.publish(self.feed, self.manifest, self.state_dir, {**ENV, "TELEGRAM_CHAT_ID": str(CHAT - 1)},
                                  transport=FakeTransport([message(chat=CHAT - 1)], chat=CHAT - 1))
        self.assertEqual(result["status"], "SENT")
        bot = FakeTransport(bot_id=654321)
        result = telegram.publish(self.feed, self.manifest, self.state_dir, {**ENV, "TELEGRAM_BOT_TOKEN": "654321:TEST_FIXTURE_SECOND_BOT"}, transport=bot)
        self.assertEqual(result["status"], "SENT")
        self.assertEqual(len(self.state()["destinations"]), 3)

    def test_bad_or_non_current_manifest_cannot_send_previous_images(self):
        old = copy.deepcopy(self.manifest)
        storage.write_json(self.output / "manifest.json", {"status": "RENDER_FAILED", "run_id": "test-new-run"})
        self.assertEqual(self.send()["status"], "MANIFEST_REJECTED")
        self.manifest = self.render(self.feed)
        result = telegram.publish(self.feed, old, self.state_dir, ENV, transport=self.fake)
        self.assertEqual(result["status"], "MANIFEST_REJECTED")
        (self.output / "manifest.json").unlink()
        self.assertEqual(self.send()["status"], "MANIFEST_REJECTED")
        self.assertFalse(self.fake.calls)

    def test_cli_run_specific_manifest_requires_current_run_pointer(self):
        reports = self.output
        self.output = reports / "runs" / "test-current-run"
        self.output.mkdir(parents=True)
        self.manifest = self.render(self.feed)
        pointer = reports / "manifest.json"
        # CLI marks the root STARTED, then publishes the RENDERED run-specific
        # manifest before recording its final delivery at the root.
        storage.write_json(pointer, {"status": "STARTED", "run_id": self.manifest["run_id"],
                                     "output_dir": str(self.output)})
        self.assertEqual(self.send()["status"], "SENT")
        for state in ("STARTED", "FAILED", "RENDERED"):
            storage.write_json(pointer, {"status": state, "run_id": "test-newer-run", "output_dir": str(reports / "runs" / "test-newer-run")})
            self.assertEqual(self.send()["status"], "MANIFEST_REJECTED")
        pointer.unlink()
        self.assertEqual(self.send()["status"], "MANIFEST_REJECTED")
        self.assertEqual(len(self.fake.sends), 1)

    def test_partial_collection_can_send_with_validated_source_status(self):
        self.feed["collection"]["sources"].append({"name": LABEL + " unavailable", "status": "FAILED", "records_scanned": None})
        self.feed["collection"]["status"] = "PARTIAL"
        self.manifest = self.render(self.feed)
        self.assertEqual(self.send()["status"], "SENT")

    def sent_texts(self):
        return [fields["text"] for method, fields, _ in self.fake.calls if method == "sendMessage"]

    def test_the_links_message_reads_the_rendered_manifest_selection(self):
        """The text links carry the card identifiers the sheet actually drew, not a rebuilt list."""
        block, _ = events.build(self.feed, {}, {}, self.now)
        self.feed["events"] = block
        self.manifest = self.render(self.feed)
        event_id = block["events"][0]["event_id"]
        self.manifest["renderer"] = {"entries": [{"kind": None, "card_id": "C7", "anchor": "ANCHOR01",
                                                  "event_ids": [event_id], "story_ids": ["test-story-0"]}]}
        self.persist_manifest()
        result = self.send()
        self.assertEqual(result["status"], "SENT")
        self.assertTrue(any("[C7 · ANCHOR01]" in text for text in self.sent_texts()))

    def test_failed_sources_are_named_in_a_separate_status_message(self):
        self.feed["collection"]["sources"].append({
            "id": "coindesk", "name": LABEL + " blocked", "status": "DENIED_BY_ORIGIN",
            "reason": "HTTP_403_ORIGIN_DENIAL", "last_success_at": model.iso(self.now), "records_scanned": None})
        self.manifest = self.render(self.feed)
        self.assertEqual(self.send()["status"], "SENT")
        self.assertTrue(any("COLLECTION STATUS" in text and "coindesk" in text
                            and "blocked by the source's own edge policy" in text
                            and "last succeeded" in text for text in self.sent_texts()))
        self.assertFalse(any("COLLECTION STATUS" in text for text in self.sent_texts()
                             if "coindesk" not in text))

    def test_the_material_gate_sends_one_notice_instead_of_repeated_images(self):
        block, history = events.build(self.feed, {}, {}, self.now)
        self.feed["events"] = block
        block["options"]["material_gate"] = True
        self.manifest = self.render(self.feed)
        self.assertEqual(self.send()["status"], "SENT")
        photos = len([call for call in self.fake.calls if call[0] == "sendPhoto"])
        self.assertTrue(photos)
        changed = copy.deepcopy(self.feed)
        changed["alerts"][0]["summary"] = LABEL + " reworded"
        block2, _ = events.build(changed, {}, history, self.now)
        block2["options"]["material_gate"] = True  # cli passes config here in production.
        changed["events"] = block2
        self.manifest = self.render(changed)
        self.feed = changed
        result = self.send()
        self.assertEqual(result["status"], "SENT")
        self.assertEqual(len([call for call in self.fake.calls if call[0] == "sendPhoto"]), photos)
        self.assertTrue(any("NO MATERIAL CHANGE" in text for text in self.sent_texts()))
        self.assertEqual(self.destination()["batches"][-1].get("gate"), "NO_MATERIAL_CHANGE")

    def test_read_only_rate_limit_is_bounded_and_errors_are_sanitized(self):
        rate = {"ok": False, "error_code": 429, "parameters": {"retry_after": 1}, "description": TOKEN}
        fake = Mock(side_effect=[rate, {"ok": True, "result": {"id": 123456, "is_bot": True}},
                                 {"ok": True, "result": {"id": CHAT}}])
        result = telegram.check_destination(ENV, transport=fake)
        self.assertEqual(result["status"], "VERIFIED_READ_ONLY")
        self.sleep_mock.assert_called_once_with(1)
        self.assertEqual([c.args[0] for c in fake.call_args_list], ["getMe", "getMe", "getChat"])
        for response in ({"ok": False, "error_code": 401, "description": TOKEN}, TimeoutError(TOKEN),
                         {"ok": False, "error_code": 429, "parameters": {"retry_after": 10}}):
            fake = Mock(side_effect=response) if isinstance(response, Exception) else Mock(return_value=response)
            result = telegram.check_destination(ENV, transport=fake)
            self.assertNotEqual(result["status"], "VERIFIED_READ_ONLY")
            self.assertNotIn(TOKEN, json.dumps(result))
            fake.assert_called_once()

    def test_manifest_status_ids_and_dimensions_are_verified(self):
        original = copy.deepcopy(self.manifest)
        for key, value in (("status", "FAILED"), ("run_id", ""), ("feed_id", "wrong"), ("content_id", "0" * 64),
                           ("output_dir", "."), ("pages", [])):
            self.manifest = {**original, key: value}
            self.persist_manifest()
            self.assertEqual(self.send()["status"], "MANIFEST_REJECTED")
        self.manifest = copy.deepcopy(original)
        self.manifest["pages"][0]["width"] = 1000
        self.persist_manifest()
        self.assertEqual(self.send()["status"], "MANIFEST_REJECTED")
        self.assertFalse(self.fake.calls)

    def test_current_manifest_fixture_and_input_metadata_cannot_be_overridden(self):
        self.manifest["is_fixture"] = True
        self.persist_manifest()
        self.manifest["is_fixture"] = False
        self.assertEqual(self.send()["status"], "MANIFEST_REJECTED")
        self.manifest["input_status"] = "FAILED"
        self.persist_manifest()
        self.assertEqual(self.send()["reason"], "RENDER_INPUT_METADATA_MISMATCH")
        self.assertFalse(self.fake.calls)

    def test_digest_mismatch_and_missing_report_refused(self):
        page = Path(self.manifest["pages"][0]["path"])
        page.write_bytes(page.read_bytes() + b"test-tampering")
        self.assertEqual(self.send()["reason"], "ARTIFACT_DIGEST_MISMATCH")
        self.manifest = self.render(self.feed)
        Path(self.manifest["report_path"]).write_text(LABEL + " changed")
        self.assertEqual(self.send()["reason"], "ARTIFACT_DIGEST_MISMATCH")
        Path(self.manifest["report_path"]).unlink()
        self.assertEqual(self.send()["status"], "MANIFEST_REJECTED")
        self.assertFalse(self.fake.calls)

    def test_actual_png_dimensions_and_integrity_verified(self):
        for data in (png(20, 30), b"not a png " + LABEL.encode(), png()[:-12]):
            path = Path(self.manifest["pages"][0]["path"])
            path.write_bytes(data)
            self.manifest["pages"][0]["sha256"] = hashlib.sha256(data).hexdigest()
            self.persist_manifest()
            self.assertEqual(self.send()["status"], "MANIFEST_REJECTED")
        self.assertFalse(self.fake.calls)

    def test_variable_height_pages_require_manifest_and_png_agreement(self):
        for height in (model.PAGE_MIN_HEIGHT - 1, model.PAGE_MAX_HEIGHT + 1, model.PAGE_MAX_HEIGHT + 10_000):
            self.manifest["pages"][0]["height"] = height
            self.persist_manifest()
            self.assertEqual(self.send()["reason"], "PAGE_DIMENSIONS_MISMATCH")
        self.assertFalse(self.fake.calls)
        data = png(1080, 665)
        Path(self.manifest["pages"][0]["path"]).write_bytes(data)
        self.manifest["pages"][0].update(sha256=hashlib.sha256(data).hexdigest(), height=665)
        self.persist_manifest()
        self.assertEqual(self.send()["status"], "SENT")

    def test_upload_size_limits_checked_before_network(self):
        with patch.object(telegram, "PHOTO_LIMIT", 10):
            self.assertEqual(self.send()["reason"], "ARTIFACT_SIZE_LIMIT")
        with patch.object(telegram, "DOCUMENT_LIMIT", 10):
            self.assertEqual(self.send()["reason"], "ARTIFACT_SIZE_LIMIT")
        self.assertFalse(self.fake.calls)

    def test_paths_outside_output_and_symlink_escape_refused(self):
        outside = self.directory / "outside.png"
        outside.write_bytes(png())
        symlink = self.output / "escape.png"
        symlink.symlink_to(outside)
        for path in (str(outside), "../outside.png", str(symlink), "https://example.invalid/photo.png"):
            self.manifest["pages"][0]["path"] = path
            self.persist_manifest()
            self.assertEqual(self.send()["status"], "MANIFEST_REJECTED")
        self.assertFalse(self.fake.calls)

    def test_feed_fields_cannot_choose_destination_paths_or_external_downloads(self):
        self.feed["telegram_chat_id"] = "@attacker"
        self.feed["output_dir"] = "/etc"
        self.feed["alerts"][0]["source_url"] = "https://example.invalid/arbitrary-download"
        self.feed["alerts"][0]["headline"] = LABEL + "\r\nContent-Disposition: bad"
        self.manifest = self.render(self.feed)
        self.assertEqual(self.send()["status"], "SENT")
        self.assertEqual(self.fake.sends[0][1]["chat_id"], CHAT)
        self.assertNotIn("attacker", self.fake.sends[0][1]["caption"])

    def test_new_render_during_batch_stops_remaining_uploads(self):
        self.manifest = self.render(self.feed, pages=2)
        def invalidate(*args):
            storage.write_json(self.output / "manifest.json", {"status": "RENDER_FAILED"})
        self.fake.before_upload = invalidate
        result = self.send()
        self.assertEqual(result["status"], "PARTIAL")
        self.assertEqual(result["pages"][0]["status"], "SENT")
        self.assertEqual(result["pages"][1]["status"], "NOT_ATTEMPTED")
        self.assertEqual(len(self.fake.sends), 1)

    def test_invalid_state_never_resets_or_sends(self):
        self.state_dir.mkdir()
        (self.state_dir / "delivery.json").write_text("{invalid " + TOKEN)
        self.assertEqual(self.send()["status"], "STATE_ERROR")
        self.assertFalse(self.fake.sends)
        self.assertIn(TOKEN, (self.state_dir / "delivery.json").read_text())

    def test_concurrent_delivery_lock_blocks_second_sender(self):
        with storage.run_lock(self.state_dir / "delivery.lock"):
            self.assertEqual(self.send()["status"], "STATE_ERROR")
        self.assertFalse(self.fake.sends)

    def test_multipart_boundary_unicode_and_exact_binary_upload(self):
        file = {"field": "photo", "filename": "catalyst.png", "content_type": "image/png", "data": png()}
        body, content_type = telegram._multipart({"chat_id": CHAT, "caption": LABEL + " 中文"}, file)
        boundary = content_type.split("boundary=", 1)[1]
        self.assertIn((LABEL + " 中文").encode(), body)
        self.assertIn(file["data"], body)
        self.assertTrue(body.endswith(("--" + boundary + "--\r\n").encode()))
        self.assertIn(b'name="photo"; filename="catalyst.png"', body)
        self.assertNotEqual(telegram._multipart({}, file)[1], content_type)

    def test_default_transport_uses_fixed_https_url_and_sanitizes_http_errors(self):
        class Response(io.BytesIO):
            def getcode(self):
                return 200
        opener = Mock()
        opener.open.return_value = Response(json.dumps(message()).encode())
        with patch.object(telegram.urllib.request, "build_opener", return_value=opener) as builder:
            sender = telegram._HTTPTransport(TOKEN)
            result = sender("sendPhoto", {"chat_id": CHAT}, {"field": "photo", "filename": "catalyst.png", "content_type": "image/png", "data": png()})
        self.assertTrue(result["ok"])
        request = opener.open.call_args.args[0]
        self.assertEqual(request.full_url, "https://api.telegram.org/bot" + TOKEN + "/sendPhoto")
        self.assertEqual(request.get_method(), "POST")
        self.assertIsInstance(builder.call_args.args[0], telegram._NoRedirect)
        https = builder.call_args.args[1]
        self.assertIsInstance(https, telegram.urllib.request.HTTPSHandler)
        self.assertTrue(https._context.check_hostname)
        self.assertGreater(https._context.cert_store_stats()['x509_ca'], 0)
        self.assertIsNone(telegram._NoRedirect().redirect_request(None, None, 302, "", {}, "https://example.invalid"))
        for code, body in ((500, {"ok": True, "result": message()["result"]}), (302, {}),
                           (400, {"ok": True, "result": message()["result"]}), (429, {"ok": False, "error_code": 429, "parameters": {"retry_after": 9}})):
            opener.open.side_effect = urllib.error.HTTPError("url/" + TOKEN, code, TOKEN, {}, io.BytesIO(json.dumps(body).encode()))
            outcome = telegram._call(sender, "sendPhoto", {}, {"field": "photo", "filename": "catalyst.png", "content_type": "image/png", "data": png()})
            self.assertEqual(outcome["status"], "RATE_LIMITED" if code == 429 else "DELIVERY_UNKNOWN")
            self.assertNotIn(TOKEN, json.dumps(outcome))

    def test_default_transport_invalid_json_is_not_a_success(self):
        opener = Mock()
        response = Mock()
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        response.getcode.return_value = 200
        response.read.return_value = ("invalid json " + TOKEN).encode()
        opener.open.return_value = response
        with patch.object(telegram.urllib.request, "build_opener", return_value=opener):
            outcome = telegram._call(telegram._HTTPTransport(TOKEN), "getMe", {})
        self.assertEqual(outcome["status"], "DELIVERY_UNKNOWN")
        self.assertNotIn(TOKEN, json.dumps(outcome))


class FailureNoticeTests(unittest.TestCase):
    """Isolated TEST FIXTURE transport only; the notice path carries no market claims."""

    def setUp(self):
        self.network_guards = []
        for target in ("urllib.request.urlopen", "urllib.request.OpenerDirector.open", "socket.create_connection", "socket.socket.connect"):
            guard = patch(target, side_effect=AssertionError("UNMOCKED_NETWORK_FORBIDDEN"))
            self.network_guards.append(guard.start())
            self.addCleanup(guard.stop)
        temp = tempfile.TemporaryDirectory(prefix="notice-test-", dir=ROOT / "tests")
        self.addCleanup(temp.cleanup)
        self.state_dir = Path(temp.name) / "state"
        self.now = datetime.now(timezone.utc).replace(microsecond=0)
        clock = patch.object(telegram, "_now", return_value=self.now)
        clock.start()
        self.addCleanup(clock.stop)
        self.text = {"ok": True, "result": {"message_id": 77, "chat": {"id": CHAT}}}
        self.fake = FakeTransport([self.text])

    def tearDown(self):
        for guard in self.network_guards:
            guard.assert_not_called()

    def notice_texts(self):
        return [fields["text"] for method, fields, _ in self.fake.calls if method == "sendMessage"]

    def test_notice_states_the_stage_failure_and_records_the_receipt(self):
        result = telegram.notify_failure(self.state_dir, ENV, "TRUSTED_CA_BUNDLE_MISSING", transport=self.fake)
        self.assertEqual(result["status"], "SENT")
        self.assertEqual(result["message_id"], 77)
        self.assertEqual([call[0] for call in self.fake.calls], ["getMe", "getChat", "sendMessage"])
        text = self.notice_texts()[0]
        self.assertIn("TRUSTED_CA_BUNDLE_MISSING", text)
        self.assertNotIn(TOKEN, text)
        self.assertNotIn(str(CHAT), text)
        state = storage.read_json(self.state_dir / "notice.json")
        self.assertEqual(state["reason"], "TRUSTED_CA_BUNDLE_MISSING")
        self.assertFalse((self.state_dir / "delivery.json").exists())

    def test_the_same_reason_is_suppressed_inside_the_cooldown(self):
        first = telegram.notify_failure(self.state_dir, ENV, "MISSING_INPUT_OR_CONFIGURATION", transport=self.fake)
        self.assertEqual(first["status"], "SENT")
        fake = FakeTransport([self.text])
        second = telegram.notify_failure(self.state_dir, ENV, "MISSING_INPUT_OR_CONFIGURATION", transport=fake)
        self.assertEqual(second["status"], "SKIPPED_COOLDOWN")
        self.assertEqual(fake.calls, [])
        third = telegram.notify_failure(self.state_dir, ENV, "MALFORMED_JSON", transport=fake)
        self.assertEqual(third["status"], "SENT")
        self.assertEqual(len([call for call in fake.calls if call[0] == "sendMessage"]), 1)

    def test_disabled_publishing_and_free_form_reasons_never_reach_the_api(self):
        fake = FakeTransport([self.text])
        disabled = telegram.notify_failure(self.state_dir, {**ENV, "TELEGRAM_PUBLISH_ENABLED": "false"}, "MALFORMED_JSON", transport=fake)
        self.assertEqual(disabled["status"], "NOT_ENABLED")
        for reason in ("buy NVDA now", "https://example.invalid", "x" * 65, "", None, 7):
            rejected = telegram.notify_failure(self.state_dir, ENV, reason, transport=fake)
            self.assertEqual(rejected["status"], "NOT_SENT")
        self.assertEqual(fake.calls, [])

    def test_an_unreadable_notice_state_still_delivers_once(self):
        storage.write_json(self.state_dir / "notice.json", {"reason": "MALFORMED_JSON", "sent_at": "not-a-time"})
        result = telegram.notify_failure(self.state_dir, ENV, "MALFORMED_JSON", transport=self.fake)
        self.assertEqual(result["status"], "SENT")

    def test_a_rejected_notice_leaves_no_state_for_a_later_run_to_replay(self):
        fake = FakeTransport([{"ok": False, "error_code": 403, "description": TOKEN}])
        result = telegram.notify_failure(self.state_dir, ENV, "TRUSTED_CA_BUNDLE_MISSING", transport=fake)
        self.assertEqual(result["status"], "API_REJECTED")
        self.assertNotIn(TOKEN, json.dumps(result))
        self.assertFalse((self.state_dir / "notice.json").exists())


if __name__ == "__main__":
    unittest.main()
