from __future__ import annotations

import copy
import hashlib
import json
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

IMPACTS = {"POSITIVE", "NEGATIVE", "MIXED", "NEUTRAL", "UNKNOWN"}
COLLECTION_STATES = {"OK", "PARTIAL", "FAILED", "UNKNOWN"}
SOURCE_STATES = {"OK", "FAILED", "DISABLED", "DENIED_BY_ORIGIN", "UNKNOWN"}
# Neither of these is evidence that the scan broke: one is owner configuration, the other is the
# publisher's own edge policy answering this network. Both stay out of the collection-state
# denominator so a known block cannot masquerade as a failure, and neither counts as coverage.
NON_FAILING_SOURCE_STATES = {"DISABLED", "DENIED_BY_ORIGIN"}
PROVENANCE = {"PRIMARY_SOURCE", "NEWS_REPORT", "SOCIAL_RUMOUR", "UNVERIFIED"}
CREDIBILITY_TIERS = {"WIRE", "AGGREGATOR", "RUMOR"}
FIXTURE_LABEL = "TEST FIXTURE — NOT MARKET DATA"
PAGE_WIDTH = 1080
PAGE_MIN_HEIGHT, PAGE_MAX_HEIGHT = 480, 2400
SOURCE_PAGE_HEIGHT = 1350
SGT = timezone(timedelta(hours=8), "SGT")


class FeedError(ValueError):
    pass


def iso(value: datetime) -> str:
    if value.tzinfo is None:
        raise FeedError("TIMESTAMP_TIMEZONE_REQUIRED")
    return value.astimezone(timezone.utc).isoformat(timespec="seconds")


def timestamp(value: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            raise ValueError
        return parsed.astimezone(timezone.utc)
    except (AttributeError, TypeError, ValueError):
        raise FeedError("INVALID_AWARE_TIMESTAMP") from None


def digest(value) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def safe_url(value) -> bool:
    if value is None:
        return True
    if not isinstance(value, str) or any(ord(c) < 33 for c in value):
        return False
    try:
        parts = urlsplit(value)
        return parts.scheme in {"http", "https"} and bool(parts.hostname) and not parts.username and not parts.password
    except ValueError:
        return False


def section(alert: dict) -> str:
    if alert["source_type"] == "SOCIAL" or alert["provenance"] == "SOCIAL_RUMOUR":
        return "social"
    return {"POSITIVE": "positive", "NEGATIVE": "negative"}.get(alert["potential_impact"], "other")


def story_mix(feed: dict) -> dict:
    counts = dict.fromkeys(("positive", "negative", "social", "other"), 0)
    for alert in feed["alerts"]:
        counts[section(alert)] += 1
    counts["directional"] = counts["positive"] + counts["negative"]
    return counts


def briefing_copy(alert: dict) -> dict:
    def clean(value):
        text = " ".join(value.split())
        if section(alert) == "social":
            text = re.sub(r"\s*\|FJ\s*$", "", text)
            text = re.sub(r"\s*(?:[^\w\s]+\s*)?Source:\s*WG News Terminal\s*@WatcherGuru\s*$", "", text)
        return text.strip()

    headline, summary = clean(alert["headline"]), clean(alert["summary"])
    same = headline.casefold() == summary.casefold()
    reason = None
    if alert.get("selection", {}).get("kind") == "MARKET_STUDY":
        reason = "PROMOTIONAL_MARKET_STUDY"
    elif re.search(r"^(?:here['’]s (?:why|how)|here is (?:why|how)|(?:click|read|learn|find out|discover)\b)", summary, re.I):
        reason = "SOURCE_TEASER"
    elif len(summary.split()) <= 35 and re.search(r"\b(?:raises? a question|some (?:helpful )?advice|here['’]s what (?:to know|it means))\b", summary, re.I) and not re.search(r'[:"“”]|\d', summary):
        reason = "SOURCE_TEASER"
    elif same and (headline.endswith("?") or (len(headline.split()) < 18 and re.search(r"\b(?:report|update|preview|live coverage)\.?$", headline, re.I))):
        reason = "SOURCE_TITLE_ONLY"
    elif re.search(r"(?:\.{3}|…)\s*[\])]?$|\bContinue reading\s*\.?$", summary, re.I) or re.search(r"\b(?:[a-z]|the|an|and|or|but|with|including|because|of|for|to|at|in|on|by|than|that|which)$", summary):
        reason = "SOURCE_TRUNCATED"
    elif len(headline) + len(summary) > 16000:
        reason = "SOURCE_TOO_LONG_FOR_BRIEFING"
    return {"headline": headline, "summary": "" if same else summary,
            "detail_state": ("SOCIAL_POST" if section(alert) == "social" else "HEADLINE_ONLY") if same else "SOURCE_SUMMARY",
            "exclusion_reason": reason, "reference": "standalone-capture-v1"}


def ranked(alerts: list[dict]) -> list[dict]:
    return sorted(alerts, key=lambda a: (
        a.get("selection", {}).get("kind") == "MARKET_STUDY",
        not bool(a.get("selection", {}).get("headline_symbols", a["symbols"])) and a.get("scope") != "MARKET_WIDE",
        a.get("selection", {}).get("kind") == "COMMENTARY",
        -(timestamp(a["published_at"]).timestamp() if a["published_at"] else 0),
        a["provenance"] != "PRIMARY_SOURCE", a["story_id"],
    ))


def select_alerts(feed: dict, limits: dict | None = None) -> dict:
    if "briefing" in feed:
        from .briefing import story_ids
        cited = {key for item in feed["briefing"]["items"] for key in story_ids(item)}
        return {key: [a for a in feed["alerts"] if a["story_id"] in cited and section(a) == key]
                for key in ("positive", "negative", "other", "social")}
    effective = {"positive": 4, "negative": 4, "other": 4, "social": 3}
    if limits is not None:
        effective.update(limits)
    selected = {}
    for key, limit in effective.items():
        candidates = ranked([a for a in feed["alerts"] if section(a) == key and briefing_copy(a)["exclusion_reason"] is None])
        if key in {"other", "social"}:
            diverse, deferred, topics = [], [], set()
            for alert in candidates:
                topic = alert.get("context", {}).get("topic")
                group = (tuple(alert["symbols"]), topic) if topic and (alert["symbols"] or key == "social") else None
                if group and group in topics:
                    deferred.append(alert)
                else:
                    diverse.append(alert)
                    if group:
                        topics.add(group)
            candidates = diverse + deferred
        selected[key] = candidates[:limit]
    return selected


def material_alert(alert: dict) -> dict:
    material = {key: alert[key] for key in (
        "story_id", "symbols", "headline", "summary", "full_text", "source_name", "source_type",
        "source_url", "published_at", "provenance", "verification_state", "potential_impact",
        "impact_explanation", "classification", "origin_ref",
    )}
    material.update({key: alert[key] for key in ("context", "selection", "credibility") if key in alert})
    return material


def content_id(feed: dict) -> str:
    alerts = sorted((material_alert(a) for a in feed["alerts"]), key=lambda a: a["story_id"])
    if "briefing" in feed:
        from .briefing import material
        return digest({"alerts": alerts, "briefing": material(feed["briefing"])})
    return digest(alerts)


def assess_freshness(feed: dict, as_of: datetime, max_age_minutes: int | None) -> dict:
    result = copy.deepcopy(feed)
    age = max(0, int((as_of - timestamp(feed["generated_at"])).total_seconds()))
    result["freshness"] = {
        "assessed_at": iso(as_of), "age_seconds": age, "max_age_minutes": max_age_minutes,
        "state": "UNKNOWN" if max_age_minutes is None else ("STALE" if age > max_age_minutes * 60 else "CURRENT"),
    }
    return result


def _require(condition: bool, reason: str):
    if not condition:
        raise FeedError(reason)


def validate_feed(feed: dict) -> dict:
    _require(isinstance(feed, dict), "FEED_MUST_BE_OBJECT")
    _require(feed.get("schema_version") == 1 and feed.get("mode") == "INFORMATION_ONLY", "UNSUPPORTED_FEED_CONTRACT")
    _require(type(feed.get("is_fixture")) is bool, "FIXTURE_MARKER_REQUIRED")
    if feed["is_fixture"]:
        _require(feed.get("fixture_label") == FIXTURE_LABEL, "FIXTURE_LABEL_REQUIRED")
    _require(isinstance(feed.get("feed_id"), str) and bool(feed["feed_id"]), "FEED_ID_REQUIRED")
    generated = timestamp(feed.get("generated_at"))
    coverage = feed.get("coverage")
    _require(isinstance(coverage, dict), "COVERAGE_REQUIRED")
    start, end = timestamp(coverage.get("start")), timestamp(coverage.get("end"))
    _require(start <= end <= generated, "INVALID_COVERAGE_WINDOW")
    _require(coverage.get("completeness") in {"BOUNDED_SAMPLE", "UNKNOWN"}, "COVERAGE_COMPLETENESS_REQUIRED")
    collection = feed.get("collection")
    _require(isinstance(collection, dict) and collection.get("status") in COLLECTION_STATES, "INVALID_COLLECTION_STATE")
    sources = collection.get("sources")
    _require(isinstance(sources, list), "SOURCE_STATUS_REQUIRED")
    for source in sources:
        _require(isinstance(source, dict) and source.get("status") in SOURCE_STATES, "INVALID_SOURCE_STATE")
        _require(isinstance(source.get("name"), str), "SOURCE_NAME_REQUIRED")
        for field in ("last_success_at", "attempted_at"):
            if source.get(field) is not None:
                timestamp(source[field])
        count = source.get("records_scanned")
        _require(count is None or (type(count) is int and count >= 0), "INVALID_SOURCE_COUNT")
    active = [s for s in sources if s["status"] not in NON_FAILING_SOURCE_STATES]
    ok = sum(s["status"] == "OK" for s in active)
    expected = "UNKNOWN" if not active else ("OK" if ok == len(active) else "PARTIAL" if ok else "FAILED")
    _require(collection["status"] == expected, "COLLECTION_STATE_MISMATCH")
    alerts = feed.get("alerts")
    _require(isinstance(alerts, list), "ALERTS_REQUIRED")
    ids, stories = set(), set()
    for alert in alerts:
        _require(isinstance(alert, dict), "INVALID_ALERT")
        for field in ("alert_id", "story_id", "origin_ref", "headline", "summary", "full_text", "source_name", "impact_explanation"):
            _require(isinstance(alert.get(field), str) and bool(alert[field].strip()), "ALERT_TEXT_REQUIRED_" + field.upper())
        _require(alert["alert_id"] not in ids and alert["story_id"] not in stories, "DUPLICATE_STORY")
        ids.add(alert["alert_id"])
        stories.add(alert["story_id"])
        _require(alert.get("potential_impact") in IMPACTS, "INVALID_IMPACT_ENUM")
        _require(alert.get("provenance") in PROVENANCE, "INVALID_PROVENANCE")
        _require(alert.get("source_type") in {"PRIMARY", "NEWS", "SOCIAL"}, "INVALID_SOURCE_TYPE")
        _require(alert.get("verification_state") in {"UNCHECKED", "PROVENANCE_CHECKED", "CORROBORATED"}, "INVALID_VERIFICATION_STATE")
        _require(isinstance(alert.get("verification_refs"), list), "VERIFICATION_REFERENCES_REQUIRED")
        if alert["verification_state"] != "UNCHECKED":
            _require(bool(alert["verification_refs"]) and all(safe_url(u) and u for u in alert["verification_refs"]), "VERIFICATION_EVIDENCE_REQUIRED")
        _require(safe_url(alert.get("source_url")), "INVALID_SOURCE_URL")
        _require(isinstance(alert.get("symbols"), list) and all(isinstance(s, str) and re.fullmatch(r"[A-Z0-9][A-Z0-9.\-]{0,14}", s) for s in alert["symbols"]), "INVALID_SYMBOLS")
        observed = timestamp(alert.get("first_observed_at"))
        _require(observed <= generated + timedelta(seconds=5), "FUTURE_OBSERVATION")
        if alert.get("published_at") is not None:
            _require(timestamp(alert["published_at"]) <= generated + timedelta(minutes=5), "FUTURE_PUBLICATION")
        classification = alert.get("classification")
        _require(isinstance(classification, dict) and classification.get("method") in {"RULE", "QODER", "NONE"}, "CLASSIFICATION_PROVENANCE_REQUIRED")
        if alert["potential_impact"] != "UNKNOWN":
            _require(classification["method"] != "NONE" and bool(classification.get("reference")), "INTERPRETATION_EVIDENCE_REQUIRED")
        _require(isinstance(alert.get("members"), list) and bool(alert["members"]), "ORIGIN_MEMBERS_REQUIRED")
        evidence_text = alert["headline"] + "\n" + alert["summary"]
        if "context" in alert:
            context = alert["context"]
            _require(isinstance(context, dict) and all(isinstance(context.get(k), str) and context[k].strip() for k in ("topic", "note", "reference")), "INVALID_TOPIC_CONTEXT")
            _require(isinstance(context.get("evidence"), list) and bool(context["evidence"]) and all(isinstance(e, str) and bool(e) and e in evidence_text for e in context["evidence"]), "CONTEXT_EVIDENCE_REQUIRED")
            if "uncertainty" in context:
                _require(isinstance(context["uncertainty"], str) and bool(context["uncertainty"].strip()), "INVALID_CONTEXT_UNCERTAINTY")
        if "selection" in alert:
            selection = alert["selection"]
            _require(isinstance(selection, dict) and selection.get("kind") in {"MARKET_STUDY", "COMMENTARY", "REPORTED_NEWS"}, "INVALID_SELECTION_EVIDENCE")
            _require(isinstance(selection.get("headline_symbols"), list) and all(isinstance(s, str) and s in alert["symbols"] for s in selection["headline_symbols"]), "INVALID_HEADLINE_SYMBOLS")
            _require(isinstance(selection.get("reference"), str) and bool(selection["reference"]), "SELECTION_REFERENCE_REQUIRED")
            _require(isinstance(selection.get("evidence"), list) and all(isinstance(e, str) and bool(e) and e in evidence_text for e in selection["evidence"]), "INVALID_SELECTION_EVIDENCE")
            basis = selection.get("ticker_basis")
            if basis is not None:
                _require(isinstance(basis, dict) and isinstance(basis.get("inferred"), list)
                         and all(isinstance(s, str) and s in alert["symbols"] for s in basis["inferred"]) and bool(basis["inferred"]), "INVALID_TICKER_BASIS")
                topics = basis.get("topics")
                _require(isinstance(topics, dict) and topics and all(isinstance(v, str) and bool(v) and v in evidence_text for v in topics.values()), "TICKER_BASIS_EVIDENCE_REQUIRED")
        if "credibility" in alert:
            credibility = alert["credibility"]
            _require(isinstance(credibility, dict) and credibility.get("tier") in CREDIBILITY_TIERS
                     and isinstance(credibility.get("reference"), str) and bool(credibility["reference"].strip())
                     and isinstance(credibility.get("basis"), str) and bool(credibility["basis"].strip()), "INVALID_CREDIBILITY_TIER")
    counts = feed.get("counts")
    _require(isinstance(counts, dict), "COUNTS_REQUIRED")
    for key in ("raw_records_scanned", "unique_stories", "displayed_stories", "omitted_stories"):
        value = counts.get(key)
        _require(value is None or (type(value) is int and value >= 0), "INVALID_COUNT")
    _require(counts.get("unique_stories") == len(alerts), "STORY_COUNT_MISMATCH")
    if counts.get("displayed_stories") is not None:
        _require(type(counts.get("omitted_stories")) is int and counts["displayed_stories"] + counts["omitted_stories"] == len(alerts), "SELECTION_COUNT_MISMATCH")
    if feed.get("freshness") is not None:
        fresh = feed["freshness"]
        _require(isinstance(fresh, dict) and fresh.get("state") in {"CURRENT", "STALE", "UNKNOWN"}, "INVALID_FRESHNESS")
        timestamp(fresh.get("assessed_at"))
    if "briefing" in feed:
        from .briefing import validate
        validate(feed["briefing"], feed)
    return feed
