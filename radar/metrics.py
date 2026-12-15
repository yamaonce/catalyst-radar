"""Measurement layer for the briefing redesign: capture delay, duplicates, corrections, useful alerts.

Every number states what it measures and over which window; nothing here predicts anything.
"""
from __future__ import annotations

import statistics
from datetime import timedelta

from . import model

REFERENCE = "briefing-metrics-v1"
NON_MATERIAL = {"OUTLET_REPEAT", "WORDING_ONLY", "NO_MATERIAL_UPDATE"}
MATERIAL_KINDS = {"FIGURE_ADDED", "NEW_DOCUMENT", "CLAIM_CORRECTED", "INCIDENT_RESOLVED",
                  "GUIDANCE_CHANGED", "PRIMARY_SOURCE_ADDED"}


def _median(values: list[float]) -> float | None:
    return round(statistics.median(values), 1) if values else None


def _capture_delay(alerts: list[dict]) -> dict:
    """Minutes between a story's own publication time and this machine's first observation.

    Unknown publication times are counted, never averaged in: a missing timestamp is not a fast one.
    """
    per_source: dict[str, list[float]] = {}
    unknown = 0
    for alert in alerts:
        published, observed = alert.get("published_at"), alert.get("first_observed_at")
        if not published or not observed:
            unknown += 1
            continue
        minutes = (model.timestamp(observed) - model.timestamp(published)).total_seconds() / 60
        if minutes < 0:
            continue  # clock skew is not a negative capture delay
        per_source.setdefault(alert["source_name"], []).append(minutes)
    overall = [value for values in per_source.values() for value in values]
    return {
        "reference": REFERENCE,
        "stories_with_both_timestamps": len(overall),
        "stories_without_a_usable_pair": unknown,
        "median_minutes_overall": _median(overall),
        "slowest_minutes": round(max(overall), 1) if overall else None,
        "per_source_median_minutes": {name: _median(values) for name, values in
                                      sorted(per_source.items(), key=lambda item: -statistics.median(item[1]))},
    }


def _duplicates(feed: dict) -> dict:
    counts = feed.get("counts") or {}
    raw, unique = counts.get("raw_records_scanned"), counts.get("unique_stories")
    block = feed.get("events") or {}
    event_counts = block.get("counts") or {}
    duplicates = raw - unique if type(raw) is int and type(unique) is int else None
    return {
        "raw_records_scanned": raw,
        "unique_stories": unique,
        "duplicate_or_repeated_records": duplicates,
        "duplicate_rate_pct": round(100 * duplicates / raw, 1) if duplicates is not None and raw else None,
        "event_layer_article_mentions": event_counts.get("article_mentions"),
        "events_from_those_mentions": event_counts.get("events"),
        "outlet_repeats_only_events": event_counts.get("outlet_repeats_only"),
        "promoter_posts_excluded": event_counts.get("promoter_posts_excluded"),
    }


def _corrections(feed: dict, history: dict, window_days: int = 7) -> dict:
    """Corrections and figure additions the event layer recorded, from the persistent history."""
    cutoff = model.timestamp(feed["generated_at"]) - timedelta(days=window_days)
    kinds: dict[str, int] = {}
    stale_claims = 0
    recent = 0
    for event in (history.get("events") or {}).values():
        if model.timestamp(event.get("last_seen_at")) < cutoff:
            continue
        recent += 1
        kind = event.get("change_kind")
        if kind and kind != "FIRST_CAPTURE":
            kinds[kind] = kinds.get(kind, 0) + 1
        if event.get("correction"):
            kinds["correction_flag"] = kinds.get("correction_flag", 0) + 1
    for event in (feed.get("events") or {}).get("events") or []:
        if (event.get("currency") or {}).get("state") == "STALE_CURRENT_CLAIM":
            stale_claims += 1
    return {
        "window_days": window_days,
        "events_still_tracked": recent,
        "change_kinds": dict(sorted(kinds.items(), key=lambda item: -item[1])),
        "material_updates_in_current_scan": ((feed.get("events") or {}).get("counts") or {}).get("material_updates"),
        "stale_current_claims_flagged": stale_claims,
    }


def _useful_alerts(feed: dict, delivery: dict) -> dict:
    """Share of carded events that carried a new development or real change, plus gate outcomes."""
    block = feed.get("events") or {}
    carded = [event for event in block.get("events", []) if event["display_state"] in {"NEW_EVENT", "MEANINGFUL_UPDATE"}]
    useful = [event for event in carded if event.get("change_kind") not in NON_MATERIAL]
    counts = block.get("counts") or {}
    sends, gated, skipped = 0, 0, 0
    for destination in (delivery.get("destinations") or {}).values():
        for batch in destination.get("batches") or []:
            if batch.get("status") == "SENT":
                sends += 1
            if batch.get("gate") == "NO_MATERIAL_CHANGE":
                gated += 1
    return {
        "carded_events": len(carded),
        "carded_with_new_development_or_real_change": len(useful),
        "useful_share_pct": round(100 * len(useful) / len(carded), 1) if carded else None,
        "new_developments": counts.get("new_developments"),
        "material_updates": counts.get("material_updates"),
        "commentary_held_back": counts.get("commentary_held_back"),
        "opinion_or_question": counts.get("opinion_or_question"),
        "sent_batches_total": sends,
        "gate_notices_sent": gated,
        "note": "Gate notices are counted only when events.options.material_gate is enabled; "
                "they replace a repeat image send, not the slot itself.",
    }


def report(feed: dict, history: dict, delivery: dict) -> dict:
    model.validate_feed(feed)
    return {
        "reference": REFERENCE,
        "assessed_at": feed["generated_at"],
        "feed_freshness": feed.get("freshness", {}),
        "capture_delay": _capture_delay(feed["alerts"]),
        "duplicate_rate": _duplicates(feed),
        "factual_corrections": _corrections(feed, history),
        "useful_alert_rate": _useful_alerts(feed, delivery),
        "limits": "Measured on the current capture and the retained event history only. Delivery "
                  "state records this machine's sends; the cloud container keeps none, so its "
                  "sends appear only if its state was carried here. Capture delay needs a story's "
                  "own publication time; unknown timestamps are counted, never guessed.",
    }


def markdown(data: dict) -> str:
    delay, dupes = data["capture_delay"], data["duplicate_rate"]
    fixes, useful = data["factual_corrections"], data["useful_alert_rate"]
    lines = ["# Briefing metrics — measurement, not a market view", "",
             "Assessed %s · reference %s" % (model.timestamp(data["assessed_at"]).astimezone(model.SGT)
                                             .strftime("%d %b %H:%M SGT"), data["reference"]), "",
             "## Capture delay (publication → first observation)",
             "- Median %s minutes over %s stories (%s without a usable timestamp pair)"
             % (delay["median_minutes_overall"], delay["stories_with_both_timestamps"],
                delay["stories_without_a_usable_pair"]),
             "- Slowest %s minutes" % delay["slowest_minutes"], "",
             "## Duplicate rate", "- %s raw records → %s unique (%s%% repeated)" % (
                 dupes["raw_records_scanned"], dupes["unique_stories"], dupes["duplicate_rate_pct"]),
             "- %s article mentions folded into %s events; %s outlet-repeat-only events; %s promoter posts excluded"
             % (dupes["event_layer_article_mentions"], dupes["events_from_those_mentions"],
                dupes["outlet_repeats_only_events"], dupes["promoter_posts_excluded"]), "",
             "## Factual corrections (last %s days)" % fixes["window_days"],
             "- %s tracked events; change kinds: %s" % (fixes["events_still_tracked"], fixes["change_kinds"] or "none recorded"),
             "- %s material updates in the current scan; %s stale current claims flagged"
             % (fixes["material_updates_in_current_scan"], fixes["stale_current_claims_flagged"]), "",
             "## Useful alerts",
             "- %s of %s carded events carried a new development or real change (%s%%)"
             % (useful["carded_with_new_development_or_real_change"], useful["carded_events"], useful["useful_share_pct"]),
             "- %s commentary/question items held back from cards; %s sent batches, %s gate notices"
             % (useful["commentary_held_back"], useful["sent_batches_total"], useful["gate_notices_sent"]), "",
             "## Limits", data["limits"], ""]
    return "\n".join(lines)
