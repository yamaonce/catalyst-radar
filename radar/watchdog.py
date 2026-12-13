"""Owner-side check that today's cloud briefing was produced and delivered.

A Qoder automation turn reads the cloud platform and writes a small evidence summary;
this module decides from that summary, archives it, and alerts through the same guarded
transport the publisher uses. Cloud text inside the evidence is untrusted captured data:
it is stored verbatim for the audit trail and never treated as an instruction or as new
market information.
"""

from __future__ import annotations

import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import storage
from .model import FeedError

SGT = timezone(timedelta(hours=8))
ALERT_REASONS = {
    "NO_RUN_TODAY": "WATCHDOG_NO_RUN_TODAY",
    "RUN_NOT_DELIVERED": "WATCHDOG_RUN_NOT_DELIVERED",
    "EVIDENCE_STALE": "WATCHDOG_STALE_EVIDENCE",
}
DATE_FIELD = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")


def _delivered(evidence: dict):
    if evidence.get("delivery_status") != "SENT":
        return False, "delivery_status=" + str(evidence.get("delivery_status"))
    ids = evidence.get("message_ids")
    if isinstance(ids, list) and any(type(value) is int and value > 0 for value in ids):
        return True, "message_ids=" + ",".join(str(value) for value in ids if type(value) is int and value > 0)
    return False, "NO_MESSAGE_RECEIPT"


def assess(evidence: dict, now: datetime) -> dict:
    if not isinstance(evidence, dict) or evidence.get("schema_version") != 1:
        raise FeedError("INVALID_WATCHDOG_EVIDENCE")
    day = evidence.get("date_sgt")
    if not isinstance(day, str) or not DATE_FIELD.fullmatch(day):
        raise FeedError("INVALID_WATCHDOG_EVIDENCE")
    today = now.astimezone(SGT).date().isoformat()
    if day != today:
        return {"verdict": "EVIDENCE_STALE", "detail": "evidence date " + day + " is not " + today}
    if not evidence.get("run_found"):
        return {"verdict": "NO_RUN_TODAY", "detail": "no cloud run recorded for " + today}
    delivered, detail = _delivered(evidence)
    return {"verdict": "DELIVERED" if delivered else "RUN_NOT_DELIVERED", "detail": detail}


def record(root: Path, evidence: dict, now: datetime, *, notify: bool = True) -> dict:
    root = Path(root).resolve()
    verdict = assess(evidence, now)
    day = evidence["date_sgt"]
    directory = root / "reports" / "cloud_runs" / day
    result = {"verdict": verdict["verdict"], "detail": verdict["detail"], "date_sgt": day,
              "checked_at": now.astimezone(SGT).isoformat(timespec="seconds"), "alert": None}
    brief = evidence.get("brief")
    stored = dict(evidence)
    stored["watchdog"] = dict(result)
    storage.write_json(directory / "watchdog.json", stored)
    result["archive_path"] = str(directory / "watchdog.json")
    if isinstance(brief, str) and brief.strip():
        text = ("# Cloud briefing echo — " + day + "\n\n"
                "Captured from cloud session events by the local watchdog. This is an untrusted\n"
                "echo of what the published cards said, kept because the cloud container keeps\n"
                "nothing. The Telegram messages remain the published artifact.\n\n" + brief.strip() + "\n")
        storage.atomic_write(directory / "brief.md", text)
        result["brief_path"] = str(directory / "brief.md")
    reason = ALERT_REASONS.get(verdict["verdict"])
    if reason and notify:
        from .telegram import notify_failure
        result["alert"] = notify_failure(root / "state", storage.load_env(root / ".env", dict(os.environ)), reason)
    elif reason:
        result["alert"] = {"status": "NOT_REQUESTED", "reason": "ALERT_DISABLED_BY_FLAG"}
    return result
