"""Unresolved Telegram batches require owner reconciliation, never automatic replay."""
from __future__ import annotations

import copy
import hashlib
import json
import math
import re
import struct
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zlib
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import model, storage
from .net import tls_context

PHOTO_LIMIT = 10_000_000
DOCUMENT_LIMIT = 50_000_000
NOTICE_COOLDOWN_SECONDS = 12 * 3600
_sleep = time.sleep
_HASH = re.compile(r"[0-9a-f]{64}")
_MANIFEST_KEYS = ("status", "run_id", "feed_id", "content_id", "output_dir", "pages", "report_path", "report_sha256",
                  "is_fixture", "fixture", "input_status", "coverage", "freshness")
_RECEIPT_STATES = {"NOT_ATTEMPTED", "PENDING", "SENT", "API_REJECTED", "RATE_LIMITED", "DELIVERY_UNKNOWN"}


class _Reject(Exception):
    def __init__(self, status, reason):
        self.status, self.reason = status, reason


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _result(status, reason=None, **fields):
    return {"status": status, "pages": [], **({"reason": reason} if reason else {}), **fields}


def _positive_int(value):
    return type(value) is int and value > 0


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _now():
    return datetime.now(timezone.utc)


def _configuration(environ, *, sending=False):
    if not isinstance(environ, dict):
        raise _Reject("NOT_CONFIGURED", "TELEGRAM_CONFIGURATION_REQUIRED")
    token, chat = environ.get("TELEGRAM_BOT_TOKEN"), environ.get("TELEGRAM_CHAT_ID")
    if not isinstance(token, str) or not re.fullmatch(r"[1-9][0-9]*:[A-Za-z0-9_-]+", token):
        raise _Reject("NOT_CONFIGURED", "VALID_BOT_TOKEN_REQUIRED")
    if type(chat) is int:
        chat = str(chat)
    if not isinstance(chat, str) or not re.fullmatch(r"-?[1-9][0-9]*", chat) or len(chat) > 20:
        raise _Reject("NOT_CONFIGURED", "NUMERIC_CHAT_ID_REQUIRED")
    if sending and environ.get("TELEGRAM_PUBLISH_ENABLED") != "true":
        raise _Reject("NOT_ENABLED", "EXPLICIT_PUBLISH_ENABLE_REQUIRED")
    return token, int(chat)


def _multipart(fields, file):
    boundary = "radar-" + uuid.uuid4().hex
    body = bytearray()
    for key, value in fields.items():
        body.extend((f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n{value}\r\n').encode("utf-8"))
    body.extend((f'--{boundary}\r\nContent-Disposition: form-data; name="{file["field"]}"; '
                 f'filename="{file["filename"]}"\r\nContent-Type: {file["content_type"]}\r\n\r\n').encode("ascii"))
    body.extend(file["data"])
    body.extend(f"\r\n--{boundary}--\r\n".encode("ascii"))
    return bytes(body), "multipart/form-data; boundary=" + boundary


class _HTTPTransport:
    def __init__(self, token):
        self._token = token
        self._opener = urllib.request.build_opener(_NoRedirect(), urllib.request.HTTPSHandler(context=tls_context()))

    def __call__(self, method, fields, file=None):
        # Never accept a feed URL, redirect, alternate API host, or method name.
        if method not in {"getMe", "getChat", "sendPhoto", "sendDocument", "sendMessage"}:
            raise _Reject("DELIVERY_UNKNOWN", "INVALID_API_METHOD")
        if file is None:
            data = urllib.parse.urlencode(fields).encode("utf-8")
            content_type = "application/x-www-form-urlencoded; charset=utf-8"
        else:
            data, content_type = _multipart(fields, file)
        request = urllib.request.Request(
            "https://api.telegram.org/bot" + self._token + "/" + method,
            data=data, headers={"Content-Type": content_type}, method="POST",
        )
        try:
            try:
                response = self._opener.open(request, timeout=30)
            except urllib.error.HTTPError as error:
                if not 400 <= error.code < 500 or error.code in {408, 499}:
                    error.close()
                    raise _Reject("DELIVERY_UNKNOWN", "HTTP_OUTCOME_UNCERTAIN") from None
                response = error
            with response:
                code = response.getcode()
                if not (200 <= code < 300 or 400 <= code < 500):
                    raise _Reject("DELIVERY_UNKNOWN", "HTTP_OUTCOME_UNCERTAIN")
                raw = response.read(1_000_001)
            if len(raw) > 1_000_000:
                raise _Reject("DELIVERY_UNKNOWN", "INVALID_API_RESPONSE")
            decoded = json.loads(raw)
            # A contradictory HTTP error and ok=true is not a delivery receipt.
            if code >= 400 and (not isinstance(decoded, dict) or decoded.get("ok") is not False):
                raise _Reject("DELIVERY_UNKNOWN", "INVALID_API_RESPONSE")
            return decoded
        except _Reject:
            raise
        except Exception:
            # urllib errors can include the complete token-bearing request URL.
            raise _Reject("DELIVERY_UNKNOWN", "TRANSPORT_OUTCOME_UNCERTAIN") from None


def _call(transport, method, fields, file=None):
    try:
        response = transport(method, fields, file=file)
    except Exception:
        return {"status": "DELIVERY_UNKNOWN", "reason": "TRANSPORT_OUTCOME_UNCERTAIN"}
    if not isinstance(response, dict):
        return {"status": "DELIVERY_UNKNOWN", "reason": "INVALID_API_RESPONSE"}
    if response.get("ok") is True and isinstance(response.get("result"), dict):
        return {"status": "OK", "result": response["result"]}
    code = response.get("error_code")
    if response.get("ok") is False and type(code) is int and 400 <= code < 500 and code not in {408, 499}:
        if code == 429:
            result = {"status": "RATE_LIMITED", "reason": "EXPLICIT_API_RATE_LIMIT"}
            parameters = response.get("parameters")
            delay = parameters.get("retry_after") if isinstance(parameters, dict) else None
            if type(delay) is int and delay >= 0:
                result["retry_after"] = delay
            return result
        return {"status": "API_REJECTED", "reason": "EXPLICIT_API_REJECTION"}
    return {"status": "DELIVERY_UNKNOWN", "reason": "INVALID_API_RESPONSE"}


def _read_call(transport, method, fields):
    for attempt in range(2):
        outcome = _call(transport, method, fields)
        delay = outcome.get("retry_after")
        if outcome["status"] == "RATE_LIMITED" and attempt == 0 and type(delay) is int and delay <= 5:
            _sleep(delay)
            continue
        return outcome


def _verify(token, chat, transport):
    identity = _read_call(transport, "getMe", {})
    if identity["status"] != "OK":
        return _result("READ_CHECK_FAILED" if identity["status"] == "DELIVERY_UNKNOWN" else identity["status"],
                       identity["reason"])
    bot = identity["result"]
    if not _positive_int(bot.get("id")) or bot.get("is_bot") is not True or str(bot["id"]) != token.split(":", 1)[0]:
        return _result("READ_CHECK_FAILED", "INVALID_BOT_IDENTITY")
    destination = _read_call(transport, "getChat", {"chat_id": chat})
    if destination["status"] != "OK":
        return _result("READ_CHECK_FAILED" if destination["status"] == "DELIVERY_UNKNOWN" else destination["status"],
                       destination["reason"])
    received = destination["result"].get("id")
    if type(received) is not int or received != chat:
        return _result("DESTINATION_MISMATCH", "CONFIGURED_DESTINATION_NOT_CONFIRMED")
    return _result("VERIFIED_READ_ONLY", "WRITE_PERMISSION_NOT_VERIFIED", bot_id=bot["id"], chat_id=chat,
                   destination_key=model.digest({"bot_id": bot["id"], "chat_id": chat}))


def check_destination(environ: dict, *, transport=None) -> dict:
    """Use only getMe/getChat; publishing need not be enabled for these reads."""
    try:
        token, chat = _configuration(environ)
        return _verify(token, chat, transport if transport is not None else _HTTPTransport(token))
    except _Reject as error:
        return _result(error.status, error.reason)
    except Exception:
        return _result("READ_CHECK_FAILED", "READ_CHECK_UNAVAILABLE")


def _eligible(feed):
    try:
        model.validate_feed(feed)
    except Exception:
        raise _Reject("INVALID_FEED", "FEED_VALIDATION_FAILED") from None
    if feed["is_fixture"] or feed.get("fixture"):
        raise _Reject("REFUSED_FIXTURE", "FIXTURE_PUBLICATION_FORBIDDEN")
    if feed["collection"]["status"] not in {"OK", "PARTIAL"}:
        raise _Reject("COLLECTION_BLOCKED", "SUCCESSFUL_COLLECTION_REQUIRED")
    freshness = feed.get("freshness")
    if not isinstance(freshness, dict) or freshness.get("state") == "UNKNOWN":
        raise _Reject("FRESHNESS_UNKNOWN", "CURRENT_FRESHNESS_POLICY_REQUIRED")
    if freshness.get("state") != "CURRENT":
        raise _Reject("STALE", "FEED_OUTSIDE_FRESHNESS_POLICY")
    minutes = freshness.get("max_age_minutes")
    if type(minutes) not in {int, float} or not math.isfinite(minutes) or minutes <= 0:
        raise _Reject("FRESHNESS_UNKNOWN", "CURRENT_FRESHNESS_POLICY_REQUIRED")
    age = (_now() - model.timestamp(feed["generated_at"])).total_seconds()
    if age < -5:
        raise _Reject("INVALID_FEED", "FUTURE_CAPTURE_TIMESTAMP")
    if age > minutes * 60:
        raise _Reject("STALE", "WALL_CLOCK_FRESHNESS_EXCEEDED")


def _current_manifest(manifest, root):
    try:
        current = storage.read_json(root / "manifest.json")
        if not isinstance(current, dict) or any(current.get(key) != manifest.get(key) for key in _MANIFEST_KEYS):
            raise ValueError
        if root.parent.name == "runs":
            # Archived success cannot authorize sending after a newer run.
            pointer = storage.read_json(root.parent.parent / "manifest.json")
            if (not isinstance(pointer, dict) or pointer.get("status") not in {"STARTED", "RENDERED"}
                    or pointer.get("run_id") != manifest["run_id"] or pointer.get("output_dir") != manifest["output_dir"]):
                raise ValueError
            if pointer["status"] == "RENDERED" and any(pointer.get(key) != manifest.get(key) for key in _MANIFEST_KEYS):
                raise ValueError
    except Exception:
        raise _Reject("MANIFEST_REJECTED", "CURRENT_RENDER_NOT_CONFIRMED") from None


def _artifact(root, value, expected, limit):
    if not isinstance(value, str) or not isinstance(expected, str) or not _HASH.fullmatch(expected):
        raise _Reject("MANIFEST_REJECTED", "INVALID_ARTIFACT_METADATA")
    try:
        candidate = Path(value)
        if not candidate.is_absolute():
            candidate = root / candidate
        candidate = candidate.resolve(strict=True)
        if not candidate.is_relative_to(root) or not candidate.is_file():
            raise ValueError
        with candidate.open("rb") as stream:
            data = stream.read(limit + 1)
    except Exception:
        raise _Reject("MANIFEST_REJECTED", "ARTIFACT_PATH_NOT_ALLOWED") from None
    if not data or len(data) > limit:
        raise _Reject("MANIFEST_REJECTED", "ARTIFACT_SIZE_LIMIT")
    if _sha(data) != expected:
        raise _Reject("MANIFEST_REJECTED", "ARTIFACT_DIGEST_MISMATCH")
    return candidate, data


def _png_dimensions(data):
    # Check the actual PNG, not just dimensions asserted by an untrusted manifest.
    if data[:8] != b"\x89PNG\r\n\x1a\n" or data[8:16] != b"\x00\x00\x00\rIHDR":
        raise _Reject("MANIFEST_REJECTED", "INVALID_PNG")
    offset, has_image, dimensions = 8, False, None
    while offset + 12 <= len(data):
        length = struct.unpack(">I", data[offset:offset + 4])[0]
        end = offset + 12 + length
        if end > len(data):
            break
        kind, payload = data[offset + 4:offset + 8], data[offset + 8:end - 4]
        if zlib.crc32(kind + payload) & 0xFFFFFFFF != struct.unpack(">I", data[end - 4:end])[0]:
            break
        if kind == b"IHDR":
            if dimensions is not None or length != 13:
                break
            dimensions = struct.unpack(">II", payload[:8])
        if kind == b"IDAT":
            has_image = True
        if kind == b"IEND":
            if length == 0 and end == len(data) and has_image and dimensions:
                return dimensions
            break
        offset = end
    raise _Reject("MANIFEST_REJECTED", "INVALID_PNG")


def _artifacts(feed, manifest):
    if not isinstance(manifest, dict) or manifest.get("status") != "RENDERED":
        raise _Reject("MANIFEST_REJECTED", "SUCCESSFUL_CURRENT_RENDER_REQUIRED")
    if (not isinstance(manifest.get("run_id"), str) or not manifest["run_id"]
            or manifest.get("feed_id") != feed["feed_id"] or manifest.get("content_id") != model.content_id(feed)):
        raise _Reject("MANIFEST_REJECTED", "RENDER_ID_MISMATCH")
    if manifest.get("is_fixture") or manifest.get("fixture"):
        raise _Reject("REFUSED_FIXTURE", "FIXTURE_PUBLICATION_FORBIDDEN")
    for key, expected in (("input_status", feed["collection"]["status"]), ("coverage", feed["coverage"]),
                          ("freshness", feed.get("freshness"))):
        if key in manifest and manifest[key] != expected:
            raise _Reject("MANIFEST_REJECTED", "RENDER_INPUT_METADATA_MISMATCH")
    try:
        value = manifest["output_dir"]
        if not isinstance(value, str) or not Path(value).is_absolute():
            raise ValueError
        root = Path(value).resolve(strict=True)
        if not root.is_dir():
            raise ValueError
    except Exception:
        raise _Reject("MANIFEST_REJECTED", "ABSOLUTE_OUTPUT_DIRECTORY_REQUIRED") from None
    _current_manifest(manifest, root)
    pages = manifest.get("pages")
    if not isinstance(pages, list) or not pages:
        raise _Reject("MANIFEST_REJECTED", "RENDERED_PAGES_REQUIRED")
    files, paths = [], set()
    for page in pages:
        if (not isinstance(page, dict) or type(page.get("width")) is not int or type(page.get("height")) is not int
                or page["width"] != model.PAGE_WIDTH
                or not model.PAGE_MIN_HEIGHT <= page["height"] <= model.PAGE_MAX_HEIGHT):
            raise _Reject("MANIFEST_REJECTED", "PAGE_DIMENSIONS_MISMATCH")
        path, data = _artifact(root, page.get("path"), page.get("sha256"), PHOTO_LIMIT)
        width, height = _png_dimensions(data)
        if ((width, height) != (page["width"], page["height"]) or width + height > 10000
                or min(width, height) <= 0 or max(width, height) / min(width, height) > 20):
            raise _Reject("MANIFEST_REJECTED", "PAGE_DIMENSIONS_MISMATCH")
        if path in paths:
            raise _Reject("MANIFEST_REJECTED", "DUPLICATE_ARTIFACT_PATH")
        paths.add(path)
        files.append({"field": "photo", "filename": "catalyst.png", "content_type": "image/png", "data": data})
    report_path, report = _artifact(root, manifest.get("report_path"), manifest.get("report_sha256"), DOCUMENT_LIMIT)
    if report_path in paths:
        raise _Reject("MANIFEST_REJECTED", "DUPLICATE_ARTIFACT_PATH")
    return root, files, {"field": "document", "filename": "catalyst_brief.md", "content_type": "text/markdown; charset=utf-8", "data": report}


def _message(outcome, chat, kind):
    if outcome["status"] != "OK":
        return outcome
    message = outcome["result"]
    destination = message.get("chat")
    valid = (_positive_int(message.get("message_id")) and isinstance(destination, dict)
             and type(destination.get("id")) is int and destination["id"] == chat)
    if kind == "text":
        text = message.get("text")
        if not valid or not isinstance(text, str) or not text.strip():
            return {"status": "DELIVERY_UNKNOWN", "reason": "MESSAGE_IDENTITY_NOT_CONFIRMED"}
        return {"status": "SENT", "message_id": message["message_id"], "file_identity_hash": model.digest(text[:64])}
    media = message.get(kind)
    if kind == "photo":
        media = media[-1] if isinstance(media, list) and media else None
        valid = valid and isinstance(media, dict) and _positive_int(media.get("width")) and _positive_int(media.get("height"))
    valid = valid and isinstance(media, dict)
    if valid:
        valid = all(isinstance(media.get(key), str) and bool(media[key]) for key in ("file_id", "file_unique_id"))
    if not valid:
        return {"status": "DELIVERY_UNKNOWN", "reason": "MESSAGE_IDENTITY_NOT_CONFIRMED"}
    return {"status": "SENT", "message_id": message["message_id"], "file_identity_hash": model.digest(media["file_unique_id"])}


def _load_state(path):
    try:
        state = storage.read_json(path) if path.exists() else {"schema_version": 1, "destinations": {}}
        if not isinstance(state, dict) or state.get("schema_version") != 1 or not isinstance(state.get("destinations"), dict):
            raise ValueError
        for key, destination in state["destinations"].items():
            if not _HASH.fullmatch(key) or type(destination["has_success"]) is not bool:
                raise ValueError
            if not isinstance(destination["sent_stories"], dict) or not isinstance(destination["batches"], list):
                raise ValueError
            if any(not _HASH.fullmatch(k) or not _HASH.fullmatch(v) for k, v in destination["sent_stories"].items()):
                raise ValueError
            for batch in destination["batches"]:
                if batch["status"] not in _RECEIPT_STATES | {"PARTIAL"} or not isinstance(batch["pages"], list) or not batch["pages"]:
                    raise ValueError
                if isinstance(batch.get("links"), dict):
                    batch["links"] = [batch["links"]]  # single-message batches from before event-boundary splitting
                if batch.get("links") is not None and not isinstance(batch["links"], list):
                    raise ValueError
                receipts = batch["pages"] + ([batch["report"]] if batch.get("report") else []) + list(batch.get("links") or [])
                for receipt in receipts:
                    if receipt["status"] not in _RECEIPT_STATES or not _HASH.fullmatch(receipt["sha256"]):
                        raise ValueError
                    if receipt["status"] == "SENT" and not _positive_int(receipt["message_id"]):
                        raise ValueError
                if batch["status"] == "SENT" and any(r["status"] != "SENT" for r in receipts):
                    raise ValueError
        return state
    except Exception:
        raise _Reject("STATE_ERROR", "DELIVERY_STATE_INVALID_OWNER_REVIEW_REQUIRED") from None


def _batch_result(batch, *, status=None, reason=None, **extra):
    fields = {"pages": copy.deepcopy(batch["pages"]), "content_id": batch["content_id"], "batch_id": batch["batch_id"]}
    if batch.get("report"):
        fields["report"] = copy.deepcopy(batch["report"])
    if batch.get("links"):
        fields["links"] = copy.deepcopy(batch["links"])
    if batch.get("status_notice"):
        fields["status_notice"] = copy.deepcopy(batch["status_notice"])
    return _result(status or batch["status"], reason, **fields, **extra)


def _carded_selection(feed: dict, manifest: dict) -> list[dict]:
    """Exactly the cards the sheet drew, in sheet order, read from the render audit.

    The previous path rebuilt the list from ``display_events`` here, so the identifiers in the text
    message could drift from the identifiers on the images. The manifest entries are what the
    renderer actually drew; the event layer is only the fallback for older manifests.
    """
    entries = [entry for entry in ((manifest.get("renderer") or {}).get("entries") or [])
               if not entry.get("kind") and entry.get("card_id") and entry.get("anchor") and entry.get("event_ids")]
    if not entries:
        from .events import cards as event_cards
        return event_cards(feed)
    titles = {event["event_id"]: event["headline"] for event in (feed.get("events") or {}).get("events", [])}
    return [{"card_id": entry["card_id"], "anchor": entry["anchor"], "event_ids": entry["event_ids"],
             "title": next((titles[key] for key in entry["event_ids"] if key in titles), "")}
            for entry in entries]


NON_MATERIAL_CHANGES = {"OUTLET_REPEAT", "WORDING_ONLY", "NO_MATERIAL_UPDATE"}


def _material_change(feed: dict) -> bool:
    """True when a carded event is a new development or a real change, not a re-wording."""
    return any(event["display_state"] in {"NEW_EVENT", "MEANINGFUL_UPDATE"}
               and event.get("change_kind") not in NON_MATERIAL_CHANGES
               for event in (feed.get("events") or {}).get("events", []))


def _no_change_text(feed: dict) -> str:
    assessed = (feed.get("freshness") or {}).get("assessed_at") or feed["generated_at"]
    stamp = model.timestamp(assessed).astimezone(SGT).strftime("%d %b %H:%M SGT")
    return ("CATALYST RADAR — NO MATERIAL CHANGE\n"
            f"Scanned {stamp} SGT. Every carded development is unchanged since the last briefing"
            " (re-wordings and repeat coverage only).\n"
            "The full images from the previous briefing still stand; this text replaces a repeat send.\n"
            "Information only, not investment advice.")


def _status_text(feed: dict) -> str | None:
    """The separate collection-status message: which sources failed or were blocked, and when each last worked.

    Kept out of the images so a reader who wants the news is not reading plumbing.
    """
    sources = (feed.get("collection") or {}).get("sources") or []
    trouble = [source for source in sources if source["status"] in {"FAILED", "DENIED_BY_ORIGIN"}]
    if not trouble:
        return None
    lines = ["CATALYST RADAR — COLLECTION STATUS", "Information only."]
    for source in trouble:
        label = "blocked by the source's own edge policy" if source["status"] == "DENIED_BY_ORIGIN" else "failed"
        lines.append(f"- {source.get('id') or source.get('name') or 'unnamed source'}: {label}"
                     + (f" ({source['reason']})" if source.get("reason") else ""))
        if source.get("last_success_at"):
            when = model.timestamp(source["last_success_at"]).astimezone(SGT).strftime("%d %b %H:%M SGT")
            lines.append(f"  · last succeeded {when}")
    return "\n".join(lines)


def _publish_locked(feed, manifest, root, files, report, state_path, chat, scope, transport, include_report):
    state = _load_state(state_path)
    destination = state["destinations"].setdefault(scope, {"has_success": False, "sent_stories": {}, "batches": []})
    for batch in destination["batches"]:
        if batch["status"] == "SENT":
            continue
        if isinstance(batch.get("links"), dict):
            batch["links"] = [batch["links"]]
        receipts = batch["pages"] + ([batch["report"]] if batch.get("report") else []) + list(batch.get("links") or [])
        uncertain = any(r["status"] in {"PENDING", "DELIVERY_UNKNOWN"} for r in receipts)
        if uncertain:
            for receipt in receipts:
                if receipt["status"] == "PENDING":
                    receipt.update(status="DELIVERY_UNKNOWN", reason="INTERRUPTED_UPLOAD_OWNER_REVIEW_REQUIRED")
            batch["status"] = "DELIVERY_UNKNOWN"
            storage.write_json(state_path, state)
        return _batch_result(batch, status="DELIVERY_UNKNOWN" if uncertain else "OWNER_REVIEW_REQUIRED",
                             reason="UNRESOLVED_BATCH_NO_AUTOMATIC_RESEND", blocked=True)
    stories = {model.digest(a["story_id"]): model.digest(model.material_alert(a)) for a in feed["alerts"]}
    from .briefing import material
    briefing_id = model.digest(material(feed["briefing"])) if "briefing" in feed else None
    if destination["has_success"] and destination.get("last_briefing_id") == briefing_id and all(destination["sent_stories"].get(key) == value for key, value in stories.items()):
        return _result("SKIPPED_NO_CHANGE", "NO_NEW_OR_CHANGED_MATERIAL_CONTENT", content_id=model.content_id(feed))
    # Owner option (events.options.material_gate): when the capture changed but nothing carded is a
    # real development, one short status text goes out instead of repeating the images. The chat is
    # never silent — the slot still reports — it just does not re-send unchanged cards.
    gate = bool(((feed.get("events") or {}).get("options") or {}).get("material_gate"))
    gated = gate and destination["has_success"] and not _material_change(feed)
    batch = {
        "batch_id": model.digest({key: manifest.get(key) for key in _MANIFEST_KEYS}),
        "run_id_hash": model.digest(manifest["run_id"]), "content_id": model.content_id(feed),
        "created_at": model.iso(_now()), "status": "NOT_ATTEMPTED",
        "pages": [] if gated else [{"page": index + 1, "sha256": _sha(file["data"]), "status": "NOT_ATTEMPTED", "attempts": 0}
                                   for index, file in enumerate(files)],
    }
    if gated:
        batch["gate"] = "NO_MATERIAL_CHANGE"
        parts = [_no_change_text(feed)]
        jobs = []
    else:
        jobs = list(zip(batch["pages"], files))
        if include_report:
            batch["report"] = {"sha256": _sha(report["data"]), "status": "NOT_ATTEMPTED", "attempts": 0}
            jobs.append((batch["report"], report))
        if (feed.get("events") or {}).get("events"):
            # An image cannot carry a clickable link, so the same events go out as text messages
            # split at event boundaries against one report timestamp shared with the images.
            from .events import links_messages
            reference = model.timestamp((feed.get("freshness") or {}).get("assessed_at") or feed["generated_at"])
            # Exactly the cards the sheet drew, so the text links and the image cards cannot drift apart.
            parts = links_messages(feed, _carded_selection(feed, manifest), reference)
        else:
            parts = []
        notice = _status_text(feed)
        if notice:
            parts = parts + [notice]
    if parts:
        batch["links"] = [{"sha256": _sha(part.encode("utf-8")), "status": "NOT_ATTEMPTED", "attempts": 0} for part in parts]
        jobs.extend(zip(batch["links"], [{"field": "text", "data": part} for part in parts]))
    destination["batches"].append(batch)
    attempted_upload = False
    try:
        for receipt, file in jobs:
            for attempt in range(2):
                # Recheck eligibility/currentness even during a multi-page send.
                _eligible(feed)
                _current_manifest(manifest, root)
                receipt.update(status="PENDING", attempts=receipt["attempts"] + 1)
                batch["status"] = "PENDING"
                storage.write_json(state_path, state)  # Durable BEFORE a request may be accepted.
                attempted_upload = True
                if file["field"] == "text":
                    fields = {"chat_id": chat, "text": file["data"][:4096], "disable_web_page_preview": True}
                    outcome = _message(_call(transport, "sendMessage", fields), chat, "text")
                else:
                    caption = (f"Market Catalyst Radar | Information only | Page {receipt['page']}/{len(files)}"
                               if file["field"] == "photo" else "Market Catalyst Radar | Information-only full report")
                    fields = {"chat_id": chat, "caption": caption[:1024]}
                    method = "sendPhoto" if file["field"] == "photo" else "sendDocument"
                    outcome = _message(_call(transport, method, fields, file), chat, file["field"])
                receipt.pop("reason", None)
                receipt.pop("retry_after", None)
                receipt.update(outcome)
                batch["status"] = ("DELIVERY_UNKNOWN" if outcome["status"] == "DELIVERY_UNKNOWN" else
                                   "PARTIAL" if any(r["status"] == "SENT" for r, _ in jobs) else outcome["status"])
                storage.write_json(state_path, state)
                delay = outcome.get("retry_after")
                if outcome["status"] == "RATE_LIMITED" and attempt == 0 and type(delay) is int and delay <= 5:
                    _sleep(delay)
                    continue
                break
            if receipt["status"] != "SENT":
                return _batch_result(batch, reason="OWNER_REVIEW_REQUIRED_NO_AUTOMATIC_RESEND")
        destination["sent_stories"].update(stories)
        destination["has_success"] = True
        destination["last_content_id"] = batch["content_id"]
        destination["last_briefing_id"] = briefing_id
        batch["status"] = "SENT"
        if gated:
            batch["gate_sent"] = True  # The next unchanged slot dedupes instead of repeating the notice.
        storage.write_json(state_path, state)
        return _batch_result(batch)
    except _Reject as error:
        # A new render/stale policy mid-batch must not undo already sent pages.
        if any(r["status"] != "NOT_ATTEMPTED" for r, _ in jobs):
            batch["status"] = "PARTIAL"
            storage.write_json(state_path, state)
            return _batch_result(batch, reason=error.reason)
        return _result(error.status, error.reason)
    except Exception:
        # The last durable pending receipt protects the next run if a post-send
        # persistence failure occurs. Never include exception text in results.
        return _batch_result(batch, status="DELIVERY_UNKNOWN" if attempted_upload else "STATE_ERROR",
                             reason="DELIVERY_STATE_UNAVAILABLE_OWNER_REVIEW_REQUIRED")


def publish(feed: dict, manifest: dict, state_dir: Path, environ: dict, *, include_report=False, transport=None) -> dict:
    """Publish current verified artifacts without replaying unresolved batches."""
    try:
        token, chat = _configuration(environ, sending=True)
        _eligible(feed)
        root, files, report = _artifacts(feed, manifest)
        sender = transport if transport is not None else _HTTPTransport(token)
        verified = _verify(token, chat, sender)
        if verified["status"] != "VERIFIED_READ_ONLY":
            return verified
        state_dir = Path(state_dir).resolve()
        with storage.run_lock(state_dir / "delivery.lock"):
            return _publish_locked(feed, manifest, root, files, report, state_dir / "delivery.json",
                                   chat, verified["destination_key"], sender, include_report)
    except _Reject as error:
        return _result(error.status, error.reason)
    except Exception:
        return _result("STATE_ERROR", "DELIVERY_STATE_UNAVAILABLE_OWNER_REVIEW_REQUIRED")


SGT = timezone(timedelta(hours=8))


def _notice_text(reason, moment):
    return ("CATALYST RADAR — NOT PUBLISHED\n"
            f"No briefing reached this chat for {moment:%Y-%m-%d %H:%M} SGT.\n"
            f"Reason: {reason}\n"
            "Nothing was sent, so any briefing above this line is older than today.")


def notify_failure(state_dir: Path, environ: dict, reason: str, *, transport=None) -> dict:
    """Report a hard pipeline failure so silence never means the automation is broken."""
    try:
        if not isinstance(reason, str) or not re.fullmatch(r"[A-Z0-9_]{1,64}", reason):
            return _result("NOT_SENT", "INVALID_NOTICE_REASON")
        token, chat = _configuration(environ, sending=True)
        state_dir = Path(state_dir).resolve()
        path = state_dir / "notice.json"
        with storage.run_lock(state_dir / "notice.lock"):
            try:
                prior = storage.read_json(path) if path.exists() else {}
            except Exception:
                prior = {}
            at = prior.get("sent_at") if isinstance(prior, dict) else None
            try:
                elapsed = (_now() - model.timestamp(at)).total_seconds() if isinstance(at, str) else None
            except Exception:
                elapsed = None
            if isinstance(prior, dict) and prior.get("reason") == reason and elapsed is not None and elapsed < NOTICE_COOLDOWN_SECONDS:
                return _result("SKIPPED_COOLDOWN", "SAME_REASON_WITHIN_COOLDOWN")
            sender = transport if transport is not None else _HTTPTransport(token)
            verified = _verify(token, chat, sender)
            if verified["status"] != "VERIFIED_READ_ONLY":
                return verified
            moment = _now().astimezone(SGT)
            outcome = _call(sender, "sendMessage", {"chat_id": chat, "text": _notice_text(reason, moment)})
            if outcome["status"] != "OK":
                # An unresolved notice is never retried automatically; a later run reports its own state.
                return _result(outcome["status"], outcome.get("reason"))
            message = outcome["result"]
            if not _positive_int(message.get("message_id")) or message.get("chat", {}).get("id") != chat:
                return _result("DELIVERY_UNKNOWN", "NOTICE_RECEIPT_INCOMPLETE")
            storage.write_json(path, {"reason": reason, "sent_at": model.iso(_now()), "message_id": message["message_id"]})
            return _result("SENT", "NOTICE_DELIVERED", message_id=message["message_id"], stage_reason=reason)
    except _Reject as error:
        return _result(error.status, error.reason)
    except Exception:
        return _result("STATE_ERROR", "NOTICE_STATE_UNAVAILABLE")
