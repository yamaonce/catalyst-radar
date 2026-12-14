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
    for alert in feed.get("alerts", ()):
        counts[section(alert)] += 1
    counts["directional"] = counts["positive"] + counts["negative"]
    return counts


def direction_read(feed: dict, up: str = "▲", down: str = "▼") -> dict:
    """One plain bullish/bearish line built from the classified story mix.

    The counts say how many captured stories a classification rule matched, never what the
    market will do. The verdict word describes only that classified subset, so thin coverage
    stays visible instead of reading as conviction; a zero denominator is unassessed coverage,
    not a bearish tape. ``up``/``down`` are the font-safe arrow glyphs for the Pillow renderer,
    which would otherwise print a code-point placeholder.
    """
    mix = story_mix(feed)
    total = mix["positive"] + mix["negative"] + mix["other"]
    if mix["directional"]:
        balance = ("positive" if mix["positive"] > mix["negative"]
                   else "negative" if mix["negative"] > mix["positive"] else "mixed")
        verdict = {"positive": "BULLISH LEAN", "negative": "BEARISH LEAN", "mixed": "MIXED"}[balance]
        text = (f"DIRECTION · {verdict} · {mix['positive']} BULLISH {up} · {mix['negative']} BEARISH {down}"
                f" of {total} non-social stories · {mix['other']} unassessed, mixed or neutral"
                " · classified story mix, not a forecast")
    else:
        balance, verdict = "neutral", "NO CLASSIFIED DIRECTION"
        text = (f"DIRECTION · {verdict} · 0 BULLISH {up} · 0 BEARISH {down} of {total} non-social stories"
                " · all unassessed, mixed or neutral · quiet coverage, not a bearish signal")
    return {"text": text, "verdict": verdict, "balance": balance, "counts": dict(mix)}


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
    elif alert.get("selection", {}).get("kind") == "TOKEN_PROMOTION":
        reason = "PROMOTIONAL_TOKEN_CHANNEL"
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
        a.get("selection", {}).get("kind") in {"MARKET_STUDY", "TOKEN_PROMOTION"},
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
        effective.update({key: value for key, value in limits.items() if key in effective})
    if "events" in feed:
        # One event per card: the lead article represents the event and the rest stay in the report.
        from .events import display_events
        alerts_by_id = {alert["story_id"]: alert for alert in feed["alerts"]}
        selected = {key: [] for key in effective}
        for event in display_events(feed, limits):
            bucket = selected.get(event["section"])
            if bucket is not None and len(bucket) < effective[event["section"]]:
                bucket.append(alerts_by_id[event["lead_story_id"]])
        return selected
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


def validate_events(block: dict, feed: dict) -> dict:
    """Events are a grouping over the same captured stories; they may not add claims."""
    _require(isinstance(block, dict) and block.get("schema_version") == 1, "INVALID_EVENT_BLOCK")
    _require(isinstance(block.get("reference"), str) and bool(block["reference"]), "EVENT_REFERENCE_REQUIRED")
    timestamp(block.get("assessed_at"))
    options = block.get("options")
    _require(isinstance(options, dict) and type(options.get("max_cards")) is int and options["max_cards"] >= 1, "INVALID_EVENT_OPTIONS")
    _require(isinstance(options.get("windows_minutes"), dict) and options["windows_minutes"]
             and all(type(value) is int and value >= 1 for value in options["windows_minutes"].values()), "INVALID_EVENT_WINDOWS")
    alerts = {alert["story_id"]: alert for alert in feed["alerts"]}
    events = block.get("events")
    _require(isinstance(events, list), "EVENTS_REQUIRED")
    counts = block.get("counts")
    _require(isinstance(counts, dict), "EVENT_COUNTS_REQUIRED")
    for key in ("events", "article_mentions", "visible_events", "new_events", "meaningful_updates",
                "publisher_edits", "unchanged", "background", "suppressed", "unverified_claims", "direct_watchlist"):
        _require(type(counts.get(key)) is int and counts[key] >= 0, "INVALID_EVENT_COUNT_" + key.upper())
    _require(counts["events"] == len(events), "EVENT_COUNT_MISMATCH")
    excluded = counts.get("promoter_posts_excluded", 0)
    _require(type(excluded) is int and excluded >= 0, "INVALID_EVENT_COUNT_PROMOTER_POSTS_EXCLUDED")
    _require(counts["article_mentions"] == len(feed["alerts"]) - excluded, "EVENT_MENTION_COUNT_MISMATCH")
    _require(isinstance(block.get("summary_line"), str) and bool(block["summary_line"].strip()), "EVENT_SUMMARY_REQUIRED")
    seen, claimed = set(), set()
    for event in events:
        _require(isinstance(event, dict), "INVALID_EVENT")
        _require(isinstance(event.get("event_id"), str) and bool(event["event_id"]) and event["event_id"] not in seen, "DUPLICATE_EVENT_ID")
        seen.add(event["event_id"])
        _require(event.get("evidence_status") in {"PRIMARY_SOURCE", "MEDIA_REPORT", "UNVERIFIED_CLAIM"}, "INVALID_EVENT_EVIDENCE")
        _require(event.get("update_status") in {"NEW_EVENT", "MEANINGFUL_UPDATE", "PUBLISHER_EDIT", "UNCHANGED", "BACKGROUND"}, "INVALID_EVENT_UPDATE_STATUS")
        _require(event.get("display_state") in {"NEW_EVENT", "MEANINGFUL_UPDATE", "BACKGROUND", "SUPPRESSED"}, "INVALID_EVENT_DISPLAY_STATE")
        _require(event.get("relationship") in {"DIRECT", "INDIRECT", "MACRO", "NONE"}, "INVALID_EVENT_RELATIONSHIP")
        _require(event.get("potential_impact") in IMPACTS, "INVALID_EVENT_IMPACT")
        _require(event.get("section") in {"positive", "negative", "other", "social"}, "INVALID_EVENT_SECTION")
        for field in ("headline", "summary", "evidence_basis", "relationship_basis", "selection_reason",
                      "confirmation_note", "grouping_reference", "article_mentions_note"):
            _require(isinstance(event.get(field), str) and bool(event[field].strip()), "EVENT_TEXT_REQUIRED_" + field.upper())
        story_ids = event.get("story_ids")
        _require(isinstance(story_ids, list) and bool(story_ids) and all(key in alerts for key in story_ids), "EVENT_STORY_UNKNOWN")
        _require(event.get("lead_story_id") in story_ids, "EVENT_LEAD_NOT_A_MEMBER")
        _require(type(event.get("article_count")) is int and event["article_count"] == len(set(story_ids)), "EVENT_ARTICLE_COUNT_MISMATCH")
        _require(not claimed & set(story_ids), "EVENT_STORY_CLAIMED_TWICE")
        claimed.update(story_ids)
        lead = alerts[event["lead_story_id"]]
        _require(event["headline"] == lead["headline"] and event["summary"] == lead["summary"], "EVENT_TEXT_NOT_CAPTURED")
        _require(event["potential_impact"] == lead["potential_impact"], "EVENT_IMPACT_NOT_CAPTURED")
        _require(event["section"] == section(lead), "EVENT_SECTION_MISMATCH")
        allowed = {symbol for key in story_ids for symbol in alerts[key]["symbols"]}
        exposed = {symbol for key in story_ids for entry in (alerts[key].get("topic_exposure") or {}).values()
                   for symbol in entry.get("symbols") or []}
        _require(isinstance(event.get("symbols"), list) and all(symbol in allowed for symbol in event["symbols"]), "EVENT_SYMBOL_NOT_CAPTURED")
        _require(isinstance(event.get("indirect_symbols"), list) and all(symbol in allowed | exposed for symbol in event["indirect_symbols"]), "EVENT_INDIRECT_SYMBOL_NOT_CAPTURED")
        _require(not set(event["symbols"]) & set(event["indirect_symbols"]), "EVENT_SYMBOL_BOTH_DIRECT_AND_INDIRECT")
        _require(isinstance(event.get("topics"), list) and all(isinstance(tag, str) and tag for tag in event["topics"]), "INVALID_EVENT_TOPICS")
        _require(type(event.get("independent_confirmation")) is bool and event["independent_confirmation"] is False, "EVENT_CONFIRMATION_NOT_ESTABLISHED")
        changes = event.get("what_changed")
        _require(isinstance(changes, list) and bool(changes) and all(isinstance(c, str) and bool(c.strip()) for c in changes), "EVENT_CHANGE_EXPLANATION_REQUIRED")
        sources = event.get("sources")
        _require(isinstance(sources, list) and len(sources) == len(set(story_ids)), "EVENT_SOURCES_REQUIRED")
        for source in sources:
            _require(isinstance(source, dict) and source.get("story_id") in story_ids and isinstance(source.get("name"), str)
                     and bool(source["name"]) and safe_url(source.get("url")), "INVALID_EVENT_SOURCE")
            if source.get("published_at") is not None:
                timestamp(source["published_at"])
        _require(isinstance(event.get("kept_separate"), list), "EVENT_SEPARATIONS_REQUIRED")
        if "newly_discovered" in event:
            _require(type(event["newly_discovered"]) is bool, "INVALID_EVENT_DISCOVERY_FLAG")
            if event["newly_discovered"]:
                _require(isinstance(event.get("discovery_note"), str) and bool(event["discovery_note"].strip()), "EVENT_DISCOVERY_NOTE_REQUIRED")
        if "content_type" in event:
            _require(isinstance(event["content_type"], str) and bool(event["content_type"].strip()), "INVALID_EVENT_CONTENT_TYPE")
        for field in ("published_at", "earliest_published_at", "event_time"):
            if event.get(field) is not None:
                timestamp(event[field])
        for field in ("first_observed_at", "last_update_at", "assessed_at"):
            timestamp(event.get(field))
        _require(event.get("event_time") is None or isinstance(event.get("event_time_basis"), str), "EVENT_TIME_BASIS_REQUIRED")
        age = event.get("age_minutes")
        _require(age is None or (type(age) is int and age >= 0), "INVALID_EVENT_AGE")
        if age is None:
            _require(event.get("published_at") is None, "EVENT_AGE_REQUIRED_WITH_PUBLICATION")
    return block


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
            _require(isinstance(selection, dict) and selection.get("kind") in {"MARKET_STUDY", "COMMENTARY", "REPORTED_NEWS", "TOKEN_PROMOTION"}, "INVALID_SELECTION_EVIDENCE")
            _require(isinstance(selection.get("headline_symbols"), list) and all(isinstance(s, str) and s in alert["symbols"] for s in selection["headline_symbols"]), "INVALID_HEADLINE_SYMBOLS")
            _require(isinstance(selection.get("reference"), str) and bool(selection["reference"]), "SELECTION_REFERENCE_REQUIRED")
            _require(isinstance(selection.get("evidence"), list) and all(isinstance(e, str) and bool(e) and e in evidence_text for e in selection["evidence"]), "INVALID_SELECTION_EVIDENCE")
            basis = selection.get("ticker_basis")
            _require(basis is None, "TOPIC_TICKERS_NO_LONGER_ASSIGNED")
        exposure = alert.get("topic_exposure")
        if exposure is not None:
            _require(isinstance(exposure, dict), "INVALID_TOPIC_EXPOSURE")
            for topic, entry in exposure.items():
                _require(isinstance(topic, str) and bool(topic) and isinstance(entry, dict)
                         and isinstance(entry.get("symbols"), list) and bool(entry["symbols"])
                         and all(isinstance(s, str) and re.fullmatch(r"[A-Z0-9][A-Z0-9.\-]{0,14}", s) for s in entry["symbols"])
                         and isinstance(entry.get("evidence"), str) and bool(entry["evidence"]) and entry["evidence"] in evidence_text
                         and isinstance(entry.get("explanation"), str) and bool(entry["explanation"].strip())
                         and isinstance(entry.get("reference"), str) and bool(entry["reference"].strip()), "INVALID_TOPIC_EXPOSURE")
                _require(not set(entry["symbols"]) & set(selection.get("headline_symbols") or []), "TOPIC_EXPOSURE_DUPLICATES_NAMED_SYMBOL")
        tags = alert.get("topics")
        if tags is not None:
            _require(isinstance(tags, dict) and all(isinstance(key, str) and bool(key) and isinstance(value, str)
                                                    and bool(value) and value in evidence_text for key, value in tags.items()), "TOPIC_TAG_EVIDENCE_REQUIRED")
        if "credibility" in alert:
            credibility = alert["credibility"]
            _require(isinstance(credibility, dict) and credibility.get("tier") in CREDIBILITY_TIERS
                     and isinstance(credibility.get("reference"), str) and bool(credibility["reference"].strip())
                     and isinstance(credibility.get("basis"), str) and bool(credibility["basis"].strip()), "INVALID_CREDIBILITY_TIER")
        content = alert.get("content")
        if content is not None:
            _require(isinstance(content, dict) and content.get("access_level") in {"FULL_TEXT", "PREVIEW_ONLY", "HEADLINE_ONLY", "FAILED"}, "INVALID_CONTENT_ACCESS_LEVEL")
            if content.get("retrieved_at") is not None:
                timestamp(content["retrieved_at"])
            _require(content.get("canonical_url") is None or (safe_url(content["canonical_url"]) and str(content["canonical_url"]).startswith("https://")), "INVALID_CANONICAL_URL")
            for field in ("reason", "article_excerpt", "publisher_hint", "reference"):
                _require(content.get(field) is None or isinstance(content[field], str), "INVALID_CONTENT_FIELD_" + field.upper())
        extraction = alert.get("extraction")
        if extraction is not None:
            _require(isinstance(extraction, dict) and isinstance(extraction.get("content_type"), str) and bool(extraction["content_type"].strip()), "INVALID_EXTRACTION_TYPE")
            _require(isinstance(extraction.get("content_type_basis"), str) and bool(extraction["content_type_basis"].strip()), "EXTRACTION_BASIS_REQUIRED")
            facts = extraction.get("facts")
            _require(isinstance(facts, list), "EXTRACTION_FACTS_REQUIRED")
            pool = "\n".join(filter(None, (alert["headline"], alert["summary"], alert["full_text"], (content or {}).get("article_excerpt"))))
            for fact in facts:
                _require(isinstance(fact, dict) and isinstance(fact.get("field"), str) and bool(fact["field"].strip())
                         and isinstance(fact.get("passage"), str) and bool(fact["passage"].strip()) and fact["passage"] in pool
                         and (fact.get("value") is None or isinstance(fact["value"], str)), "EXTRACTION_FACT_PASSAGE_NOT_CAPTURED")
        for field in ("filing_form", "filing_items"):
            _require(alert.get(field) is None or (isinstance(alert[field], str) and bool(alert[field])), "INVALID_" + field.upper())
        manual = alert.get("manual_access")
        if manual is not None:
            _require(isinstance(manual, dict) and manual.get("kind") in {"TEXT", "URL", "PDF"}, "INVALID_MANUAL_ACCESS")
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
    market = feed.get("market_context")
    if market is not None:
        _require(isinstance(market, dict) and market.get("status") in {"OK", "UNAVAILABLE", "DISABLED"}, "INVALID_MARKET_CONTEXT")
        if market["status"] == "OK":
            timestamp(market.get("fetched_at"))
            _require(isinstance(market.get("provider"), str) and bool(market["provider"]), "MARKET_PROVIDER_REQUIRED")
            _require(isinstance(market.get("instruments"), list), "MARKET_INSTRUMENTS_REQUIRED")
            for instrument in market["instruments"]:
                _require(isinstance(instrument, dict) and isinstance(instrument.get("symbol"), str) and bool(instrument["symbol"])
                         and (instrument.get("price_usd") is None or isinstance(instrument["price_usd"], (int, float)))
                         and (instrument.get("change_24h_pct") is None or isinstance(instrument["change_24h_pct"], (int, float)))
                         and (instrument.get("volume_24h_usd") is None or isinstance(instrument["volume_24h_usd"], (int, float))),
                         "INVALID_MARKET_INSTRUMENT")
    access = feed.get("content_access")
    if access is not None:
        _require(isinstance(access, dict) and isinstance(access.get("levels"), dict)
                 and all(type(value) is int and value >= 0 for value in access["levels"].values()), "INVALID_CONTENT_ACCESS")
    channels = feed.get("promoter_channels")
    if channels is not None:
        _require(isinstance(channels, list), "INVALID_PROMOTER_CHANNELS")
        for block in channels:
            _require(isinstance(block, dict), "INVALID_PROMOTER_CHANNEL")
            for key in ("source_id", "channel", "url", "reference"):
                _require(isinstance(block.get(key), str) and bool(block[key]), "PROMOTER_FIELD_REQUIRED")
            _require(block["reference"] == "promoter-channel-v1", "UNSUPPORTED_PROMOTER_REFERENCE")
            counts = [block.get(key) for key in ("captured_posts", "parsed_posts", "unparsed_posts")]
            _require(all(type(value) is int and value >= 0 for value in counts)
                     and counts[1] + counts[2] == counts[0], "INVALID_PROMOTER_POST_COUNTS")
            promoted = [alert for alert in feed.get("alerts", ())
                        if alert.get("source_id") == block["source_id"]
                        and (alert.get("selection") or {}).get("kind") == "TOKEN_PROMOTION"]
            _require(len(promoted) == counts[0], "PROMOTER_CAPTURE_COUNT_MISMATCH")
            rows = block.get("tokens")
            _require(isinstance(rows, list) and type(block.get("distinct_tokens")) is int
                     and len(rows) + block.get("tokens_truncated", 0) == block["distinct_tokens"],
                     "INVALID_PROMOTER_TOKEN_ROWS")
            for row in rows:
                _require(isinstance(row, dict) and isinstance(row.get("token"), str) and bool(row["token"])
                         and type(row.get("posts")) is int and row["posts"] > 0, "INVALID_PROMOTER_TOKEN_ROW")
            _require(isinstance(block.get("notes"), list)
                     and any("not a list of tokens to buy" in note for note in block["notes"]),
                     "PROMOTER_NOT_RECOMMENDATION_NOTE_REQUIRED")
    if "events" in feed:
        validate_events(feed["events"], feed)
    if "briefing" in feed:
        from .briefing import validate
        validate(feed["briefing"], feed)
    return feed
