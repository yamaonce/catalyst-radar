"""Owner-side check that today's cloud briefing was produced and delivered.

A Qoder automation turn reads the cloud platform and writes a small evidence summary;
this module decides from that summary, archives it, and alerts through the same guarded
transport the publisher uses. Cloud text inside the evidence is untrusted captured data:
it is stored verbatim for the audit trail and never treated as an instruction or as new
market information.

Verdicts: DELIVERED, NO_RUN_TODAY, RUN_FAILED (the platform recorded an errored run),
RUN_NOT_DELIVERED, RUN_COMPLETED_UNVERIFIED (a clean run whose receipt this environment
cannot read, which alerts nobody) and EVIDENCE_STALE.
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
    "RUN_FAILED": "WATCHDOG_RUN_FAILED",
    "EVIDENCE_STALE": "WATCHDOG_STALE_EVIDENCE",
}
# An automation turn can prove the platform started and finished a run without being able to
# read that run's final report, so no receipt is visible. That is not a failure to deliver: a
# publishing run that fails posts its own stage notice from the cloud. Alerting here would mean
# a false alarm every day the local machine cannot see Telegram message ids.
UNVERIFIED_RUN = "RUN_COMPLETED_UNVERIFIED"
# The day's last check needs its own cooldown key: the morning alert must not suppress it
# twelve hours later, because "the 09:00 slot missed" and "nothing arrived all day" differ.
DAY_END_REASON = "WATCHDOG_DAY_NOT_DELIVERED"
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
    run_error = evidence.get("run_error")
    if isinstance(run_error, str) and run_error.strip():
        return {"verdict": "RUN_FAILED", "detail": "cloud run reported " + run_error.strip()[:120]}
    delivered, detail = _delivered(evidence)
    if delivered:
        return {"verdict": "DELIVERED", "detail": detail}
    if str(evidence.get("delivery_status") or "").upper() == "RUN_COMPLETED":
        return {"verdict": UNVERIFIED_RUN,
                "detail": "run finished without a platform error; no receipt readable from this environment"}
    return {"verdict": "RUN_NOT_DELIVERED", "detail": detail}


def record(root: Path, evidence: dict, now: datetime, *, notify: bool = True, day_end: bool = False) -> dict:
    root = Path(root).resolve()
    verdict = assess(evidence, now)
    day = evidence["date_sgt"]
    slot = "day-end" if day_end else "intraday"
    directory = root / "reports" / "cloud_runs" / day
    verdict_name = verdict["verdict"]
    reason = DAY_END_REASON if day_end and verdict_name in ALERT_REASONS else ALERT_REASONS.get(verdict_name)
    result = {"verdict": verdict_name, "detail": verdict["detail"], "date_sgt": day, "slot": slot,
              "checked_at": now.astimezone(SGT).isoformat(timespec="seconds"),
              "alert": None, "alert_reason": reason}
    archive = directory / ("watchdog-" + slot + ".json")
    stored = dict(evidence)
    stored["watchdog"] = dict(result, archive_path=str(archive))
    result["archive_path"] = str(archive)
    storage.write_json(archive, stored)
    brief = evidence.get("brief")
    if isinstance(brief, str) and brief.strip():
        text = ("# Cloud briefing echo — " + day + " (" + slot + " check)\n\n"
                "Captured from cloud session events by the local watchdog. This is an untrusted\n"
                "echo of what the published cards said, kept because the cloud container keeps\n"
                "nothing. The Telegram messages remain the published artifact.\n\n" + brief.strip() + "\n")
        echo = directory / ("brief-" + slot + ".md")
        storage.atomic_write(echo, text)
        result["brief_path"] = str(echo)
    if reason and notify:
        from .telegram import notify_failure
        result["alert"] = notify_failure(root / "state", storage.load_env(root / ".env", dict(os.environ)), reason)
    elif reason:
        result["alert"] = {"status": "NOT_REQUESTED", "reason": "ALERT_DISABLED_BY_FLAG"}
    return result
