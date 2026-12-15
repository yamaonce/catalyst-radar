from __future__ import annotations

import copy
import hashlib
import json
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

IMPACTS = {"POSITIVE", "NEGATIVE", "MIXED", "NEUTRAL", "UNKNOWN"}
# Analysis completion is a dimension of its own, kept apart from the direction it refused to name.
ANALYSIS_STATES = {"NOT_ANALYSED", "INSUFFICIENT_EVIDENCE", "MIXED", "NEUTRAL", "DIRECTIONAL"}
FIGURE_KINDS = {"MONEY", "PERCENT", "PERCENTAGE_POINT", "BASIS_POINT", "COUNT", "DURATION", "DATE",
                "MULTIPLE", "RANGE", "APPROXIMATE"}
FIGURE_PRECISIONS = {"STATED", "BOUNDED", "YEAR_STATED", "YEAR_NOT_STATED"}
FIGURE_STATES = {"STATED_AS_FACT", "ATTRIBUTED_CLAIM", "FORWARD_CLAIM"}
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
# One classified story cannot describe a news environment. Below either floor the header reads
# INCONCLUSIVE with the reason; the owner can widen or narrow the bar in config.json.
DEFAULT_DIRECTION_MIN_CLASSIFIED = 5
DEFAULT_DIRECTION_MIN_SHARE_PCT = 5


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


def direction_counts(feed: dict) -> dict:
    """Five separate non-social tallies: a MIXED story is not neutral and neither is an unassessed one.

    ``classified`` counts only the one-way stories a lean may describe; MIXED is reported apart because
    it names conflicting evidence, not a direction. Social posts are counted apart because their
    classification says the post was classified, not that the claim is true.
    """
    counts = {"bullish": 0, "bearish": 0, "mixed": 0, "neutral": 0, "unassessed": 0,
              "insufficient_evidence": 0, "social": 0}
    for alert in feed.get("alerts", ()):
        if section(alert) == "social":
            counts["social"] += 1
            continue
        impact = alert["potential_impact"]
        if impact in {"POSITIVE", "NEGATIVE", "MIXED", "NEUTRAL"}:
            counts[{"POSITIVE": "bullish", "NEGATIVE": "bearish", "MIXED": "mixed", "NEUTRAL": "neutral"}[impact]] += 1
        # A hedged claim that was assessed and refused a direction is a different fact from a headline
        # no rule ever matched; the second must not be relabelled as coverage just to shrink a tally.
        elif alert.get("analysis_state") == "INSUFFICIENT_EVIDENCE":
            counts["insufficient_evidence"] += 1
        else:
            counts["unassessed"] += 1
    counts["news"] = (counts["bullish"] + counts["bearish"] + counts["mixed"] + counts["neutral"]
                      + counts["unassessed"] + counts["insufficient_evidence"])
    counts["classified"] = counts["bullish"] + counts["bearish"]
    return counts


def direction_read(feed: dict, up: str = "▲", down: str = "▼") -> dict:
    """One plain bullish/bearish line, withheld when too few stories carry a one-way classification.

    The counts say how many captured stories a classification rule matched, never what the market
    will do. Measured on the 2026-12-14 brief: one bearish story out of 118 printed "BEARISH LEAN".
    Below either floor the verdict reads ``INCONCLUSIVE`` with the reason that produced it, and a zero
    denominator reads as quiet coverage, never as bearish. ``up``/``down`` are the font-safe arrow
    glyphs for the Pillow renderer, which would otherwise print a code-point placeholder.
    """
    counts = direction_counts(feed)
    options = ((feed.get("events") or {}).get("options") or {})
    floor = options.get("direction_min_classified", DEFAULT_DIRECTION_MIN_CLASSIFIED)
    share = options.get("direction_min_share_pct", DEFAULT_DIRECTION_MIN_SHARE_PCT)
    total, directional = counts["news"], counts["classified"]
    unassessed = counts["unassessed"] + counts["insufficient_evidence"]
    detail = f"{counts['unassessed']} unassessed, {counts['insufficient_evidence']} assessed without a direction"
    body = (f"{counts['bullish']} BULLISH {up} · {counts['bearish']} BEARISH {down}"
            f" · {counts['mixed']} MIXED · {counts['neutral']} NEUTRAL · {unassessed} UNASSESSED ({detail}) of {total} non-social")
    if not directional:
        return {"text": f"DIRECTION · INCONCLUSIVE · {body} · no story carries a one-way classification,"
                        " which is quiet coverage, not a bearish signal",
                "verdict": "INCONCLUSIVE", "balance": "neutral", "counts": dict(counts),
                "basis": "NO_ONE_WAY_CLASSIFIED", "reason": "no captured story was classified bullish or bearish"}
    balance = ("positive" if counts["bullish"] > counts["bearish"]
               else "negative" if counts["bearish"] > counts["bullish"] else "mixed")
    pct = round(100 * directional / total) if total else 0
    if directional < floor:
        verdict, basis = "INCONCLUSIVE", "TOO_FEW_CLASSIFIED"
        reason = f"only {directional} classified {'story' if directional == 1 else 'stories'} against a floor of {floor}"
    elif total and pct < share:
        verdict, basis = "INCONCLUSIVE", "THIN_CLASSIFIED_SHARE"
        reason = f"classified stories are {pct}% of the capture, below the {share}% floor"
    else:
        basis = "MAJORITY_DIRECTION" if balance != "mixed" else "SPLIT_DIRECTION"
        verdict = {"positive": "BULLISH LEAN", "negative": "BEARISH LEAN", "mixed": "MIXED"}[balance]
        reason = f"{directional} classified stories ({pct}% of the capture) support this lean"
    return {"text": f"DIRECTION · {verdict} · {body} · {reason} · classified story mix, not a forecast",
            "verdict": verdict, "balance": balance, "counts": dict(counts), "basis": basis, "reason": reason}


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
                "publisher_edits", "unchanged", "background", "suppressed", "unverified_claims", "direct_watchlist",
                "new_developments", "material_updates", "commentary_held_back", "opinion_or_question",
                "outlet_repeats_only", "newly_discovered", "cards_withheld"):
        _require(type(counts.get(key)) is int and counts[key] >= 0, "INVALID_EVENT_COUNT_" + key.upper())
    _require(counts["events"] == len(events), "EVENT_COUNT_MISMATCH")
    excluded = counts.get("promoter_posts_excluded", 0)
    _require(type(excluded) is int and excluded >= 0, "INVALID_EVENT_COUNT_PROMOTER_POSTS_EXCLUDED")
    _require(counts["article_mentions"] == len(feed["alerts"]) - excluded, "EVENT_MENTION_COUNT_MISMATCH")
    _require(isinstance(block.get("summary_line"), str) and bool(block["summary_line"].strip()), "EVENT_SUMMARY_REQUIRED")
    withheld = block.get("withheld")
    _require(isinstance(withheld, list), "EVENT_WITHHELD_LIST_REQUIRED")
    _require(type(counts.get("cards_withheld")) is int and counts["cards_withheld"] == len(withheld), "EVENT_WITHHELD_COUNT_MISMATCH")
    withheld_ids = set()
    for entry in withheld:
        _require(isinstance(entry, dict) and isinstance(entry.get("event_id"), str) and bool(entry["event_id"])
                 and isinstance(entry.get("headline"), str) and bool(entry["headline"].strip())
                 and isinstance(entry.get("reasons"), list) and entry["reasons"]
                 and all(isinstance(reason, str) and reason.strip() for reason in entry["reasons"]), "INVALID_EVENT_WITHHOLDAL")
        withheld_ids.add(entry["event_id"])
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
        _require(event.get("change_kind") in {"FIRST_CAPTURE", "FIGURE_ADDED", "NEW_DOCUMENT", "CLAIM_CORRECTED",
                                             "INCIDENT_RESOLVED", "GUIDANCE_CHANGED", "PRIMARY_SOURCE_ADDED",
                                             "OUTLET_REPEAT", "WORDING_ONLY", "NO_MATERIAL_UPDATE"}, "INVALID_EVENT_CHANGE_KIND")
        _require(event.get("development_state") in {"NEW_DEVELOPMENT", "UPDATE", "NEWLY_DISCOVERED", "MINOR_EDIT",
                                                    "BACKGROUND", "REPEAT", "COMMENTARY", "QUESTION", "CLAIM"},
                 "INVALID_EVENT_DEVELOPMENT_STATE")
        # Discovery is never allowed to read as novelty: a capture first seen here outside the novelty
        # window must carry the state that says so, plus the note that explains it.
        if event.get("newly_discovered"):
            _require(event["development_state"] != "NEW_DEVELOPMENT", "EVENT_DISCOVERY_PRESENTED_AS_NOVELTY")
        if event["development_state"] == "NEWLY_DISCOVERED":
            _require(event.get("newly_discovered") is True, "EVENT_NOVELTY_STATE_WITHOUT_DISCOVERY")
        for field in ("reader_status", "status_basis"):
            _require(isinstance(event.get(field), str) and bool(event[field].strip()), "EVENT_TEXT_REQUIRED_" + field.upper())
        outlets = event.get("outlets")
        _require(isinstance(outlets, dict) and isinstance(outlets.get("outlets"), list) and outlets["outlets"]
                 and type(outlets.get("outlet_count")) is int and outlets["outlet_count"] == len(set(outlets["outlets"]))
                 and outlets.get("origin_state") in {"STATED", "MIXED", "NOT_STATED"}
                 and isinstance(outlets.get("tag"), str) and bool(outlets["tag"])
                 and outlets.get("reference") == "outlet-tally-v2"
                 and type(outlets.get("reports_captured")) is int and outlets["reports_captured"] >= 1
                 and outlets.get("independence_state") in {"ESTABLISHED", "SINGLE_NAMED_ORIGIN", "UNKNOWN"}
                 and (outlets.get("independent_origins") is None or type(outlets.get("independent_origins")) is int)
                 and outlets.get("origin_captured") in {"YES", "NO", "NOT_STATED"}
                 and isinstance(outlets.get("collection_feeds"), list) and outlets["collection_feeds"], "INVALID_EVENT_OUTLETS")
        note = event.get("confirmation_note", "")
        # The card tag and the evidence note may not disagree: both are checked against one tally.
        _require(str(outlets["outlet_count"]) in note or outlets["outlet_count"] == 1 and "Single captured outlet" in note,
                 "EVENT_NOTE_OUTLET_COUNT_NOT_DISCLOSED")
        _require(outlets["outlets"][0] in note, "EVENT_NOTE_OUTLET_NOT_NAMED")
        figures = event.get("figures")
        _require(isinstance(figures, list), "EVENT_FIGURES_REQUIRED")
        figure_pool = "\n".join(filter(None, (event["headline"], event["summary"])))
        for fact in figures:
            _require(isinstance(fact, dict) and isinstance(fact.get("value"), str) and bool(fact["value"])
                     and fact.get("kind") in FIGURE_KINDS and fact.get("precision") in FIGURE_PRECISIONS
                     and fact.get("state") in FIGURE_STATES
                     and isinstance(fact.get("attribution"), str) and bool(fact["attribution"])
                     and isinstance(fact.get("passage"), str) and fact["value"] in fact["passage"], "INVALID_EVENT_FIGURE")
        if figures:
            _require("concrete figures captured" in note, "EVENT_NOTE_FIGURES_NOT_DISCLOSED")
            _require(figures[0]["value"] in note, "EVENT_NOTE_FIGURE_NOT_NAMED")
        else:
            _require("no concrete figure appears" in note, "EVENT_NOTE_FIGURE_ABSENT")
        research = event.get("research")
        _require(isinstance(research, dict) and research.get("reference") == "research-fields-v2"
                 and all(isinstance(research.get(key), str) and bool(research[key].strip())
                         for key in ("new_fact", "affected", "mechanism", "materiality_gap", "next_check")), "INVALID_EVENT_RESEARCH")
        # Claim-level binding: each visible row names the stored record it was read out of, so a title
        # from one article can never deliver an unknown or a mechanism borrowed from another.
        _require(research.get("new_fact_story_id") == event.get("lead_story_id")
                 and research["new_fact_story_id"] in story_ids, "EVENT_FACT_STORY_NOT_BOUND")
        _require(isinstance(research.get("mechanism_story_ids"), list)
                 and set(research["mechanism_story_ids"]) <= set(story_ids), "EVENT_MECHANISM_STORY_NOT_BOUND")
        rank = event.get("materiality")
        _require(isinstance(rank, dict) and rank.get("reference") == "materiality-rank-v2"
                 and type(rank.get("score")) is int and rank["score"] >= 0
                 and isinstance(rank.get("criteria"), list) and len(rank["criteria"]) == 6
                 and all(isinstance(row, dict) and isinstance(row.get("code"), str) and type(row.get("met")) is bool
                         and isinstance(row.get("basis"), str) and bool(row["basis"].strip()) for row in rank["criteria"])
                 and isinstance(rank.get("reason"), str) and rank["reason"].startswith("Prioritised"), "INVALID_EVENT_MATERIALITY")
        currency = event.get("currency")
        _require(currency is None or (isinstance(currency, dict) and currency.get("state") in {"CURRENT_CLAIM", "STALE_CURRENT_CLAIM"}
                                      and isinstance(currency.get("phrase"), str) and currency["phrase"]
                                      and isinstance(currency.get("note"), str) and currency["note"]), "INVALID_EVENT_CURRENCY")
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
        for field in ("first_observed_at", "last_update_at", "record_changed_at", "assessed_at"):
            timestamp(event.get(field))
        # A publisher revision is only ever an explicit one; the publication time may not stand in for it,
        # because that is what made every card claim an update that nobody stated.
        if event.get("publisher_updated_at") is not None:
            timestamp(event["publisher_updated_at"])
            _require(isinstance(event.get("publisher_updated_basis"), str)
                     and event["publisher_updated_basis"] != "NOT_STATED", "EVENT_PUBLISHER_UPDATE_BASIS_REQUIRED")
            # A stated update time earlier than the publication time is a real feed shape (draft
            # timestamp versus publish time), not a corruption: it must be disclosed, not refused.
            if event["publisher_updated_at"] < event.get("published_at", event["publisher_updated_at"]):
                _require("PUBLISHER_UPDATE_BEFORE_PUBLICATION" in (event.get("time_flags") or []),
                         "EVENT_PUBLISHER_UPDATE_ORDER_NOT_DISCLOSED")
        basis = event.get("published_at_basis")
        _require(isinstance(basis, str) and bool(basis.strip()), "EVENT_PUBLICATION_BASIS_REQUIRED")
        _require(isinstance(event.get("published_at"), str) == (basis != "NOT_STATED"), "EVENT_PUBLICATION_BASIS_ORPHANED")
        _require(event.get("published_at_precision") in {"MINUTE", "DATE_ONLY", "UNSPECIFIED", "NOT_STATED"},
                 "EVENT_PUBLICATION_PRECISION_INVALID")
        _require(event.get("published_at_timezone") in {"STATED", "NOT_STATED", "SOURCE_UNSPECIFIED", "ASSUMED_US_EASTERN"},
                 "EVENT_PUBLICATION_TIMEZONE_INVALID")
        _require(event.get("included_in_brief_at") is None or timestamp(event["included_in_brief_at"]),
                 "INVALID_EVENT_BRIEF_TIME")
        _require(isinstance(event.get("time_flags"), list)
                 and all(isinstance(flag, str) and flag.strip() for flag in event["time_flags"]), "INVALID_EVENT_TIME_FLAGS")
        _require(event.get("analysis_state") in ANALYSIS_STATES, "INVALID_EVENT_ANALYSIS_STATE")
        _require(event["analysis_state"] == lead.get("analysis_state", "NOT_ANALYSED"), "EVENT_ANALYSIS_STATE_NOT_CAPTURED")
        review = event.get("card_review")
        _require(isinstance(review, dict) and review.get("reference") == "card-gate-v1"
                 and review.get("state") in {"PASS", "WITHHELD"} and isinstance(review.get("reasons"), list)
                 and all(isinstance(reason, str) and reason.strip() for reason in review["reasons"])
                 and (review["state"] == "PASS") == (not review["reasons"] or set(review["reasons"]) == {"IMPRECISE_PUBLICATION_TIME"}),
                 "INVALID_EVENT_CARD_REVIEW")
        _require((event["event_id"] in withheld_ids) == (review["state"] == "WITHHELD"), "EVENT_WITHHELD_STATE_MISMATCH")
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
        chain = alert.get("provenance_chain")
        _require(isinstance(chain, dict) and isinstance(chain.get("page_publisher"), str) and chain["page_publisher"].strip()
                 and isinstance(chain.get("collected_from"), str) and chain["collected_from"].strip()
                 and isinstance(chain.get("collected_from_id"), str) and chain["collected_from_id"].strip()
                 and chain.get("origin_state") in {"STATED", "NOT_STATED"} and type(chain.get("syndicated")) is bool
                 and chain.get("reference") == "provenance-chain-v1"
                 and isinstance(chain.get("note"), str) and bool(chain["note"].strip())
                 and (chain.get("origin_claimed") is None or (isinstance(chain["origin_claimed"], str)
                      and chain["origin_claimed"] in alert["headline"] + "\n" + alert["summary"] + "\n" + alert["full_text"]))
                 and (chain.get("origin_state") == "STATED") == (chain.get("origin_claimed") is not None),
                 "INVALID_PROVENANCE_CHAIN")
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
