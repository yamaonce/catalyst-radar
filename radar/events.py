"""One event per card: grouping, persistent history and update detection.

Grouping is deliberately conservative. Articles are folded into a single event only when they
name the same actor (or the same market-wide topic), share enough headline wording and were
published close together; anything uncertain stays separate. Repeated syndication of one
original report is recorded as article mentions inside a single event and never as independent
confirmation, because independence cannot be established from the capture.
"""

from __future__ import annotations

import re
from datetime import timedelta

from . import model

SCHEMA_VERSION = 1
REFERENCE = "event-grouping-v1"

EVIDENCE_STATES = {"PRIMARY_SOURCE", "MEDIA_REPORT", "UNVERIFIED_CLAIM"}
UPDATE_STATES = {"NEW_EVENT", "MEANINGFUL_UPDATE", "PUBLISHER_EDIT", "UNCHANGED", "BACKGROUND"}
RELATIONSHIPS = {"DIRECT", "INDIRECT", "MACRO", "NONE"}
DISPLAY_STATES = {"NEW_EVENT", "MEANINGFUL_UPDATE", "BACKGROUND", "SUPPRESSED"}

# Deterministic topic tags. Each needs matched evidence text; a tag never adds a company ticker.
TOPIC_TAGS = (
    ("CRYPTO", r"\b(?:bitcoin|btc|ether(?:eum)?|eth|crypto(?:currency)?|stablecoin|token|blockchain|defi)\b"),
    ("CYBERSECURITY", r"\b(?:cyber(?:attack|security|-attack)?|hack(?:ers?|ed|ing)?|ransomware|malware|breach|phishing|quantum(?:[- ]safe)?|encryption|vulnerabilit\w+|exploit)\b"),
    ("TRADE", r"\b(?:tariffs?|export controls?|trade (?:war|deal|restrictions?|barriers?|talks?|agreement)|sanctions?|embargo\w*|customs)\b"),
    ("RATES", r"\b(?:fomc|federal reserve|\bfed\b|interest rates?|policy rate|rate (?:cut|hike|decision|increase|decrease)s?|central bank|bank of england|\becb\b|treasury yields?)\b"),
    ("INFLATION", r"\b(?:inflation|\bcpi\b|\bppi\b|consumer prices?|producer prices?|core pce|cost of living)\b"),
    ("LABOUR", r"\b(?:jobs? (?:report|data|growth|loss)|nonfarm payrolls?|payrolls?|unemployment|jobless claims?|hiring|layoffs?)\b"),
    ("CHIPS", r"\b(?:semiconductors?|chips?|foundry|wafers?|\bgpu\b|ai accelerators?|lithograph\w+)\b"),
    ("ENERGY", r"\b(?:\boil\b|crude|natural gas|opec|tanker|refinery|electricity|power grid|uranium)\b"),
    ("GEOPOLITICS", r"\b(?:g20|summit|white house|\bxi\b|putin|nato|military|missile|nuclear)\b"),
)

CORRECTION = r"\b(?:corrects?|correction|retracts?|retraction|clarif\w+|revises?|revised|updates? (?:an )?earlier|previously reported)\b"
GUIDANCE_CHANGE = r"\b(?:raises?|raised|cuts?|cut|lowers?|lowered|lifts?|lifted|revises?|revised|withdraws?|withdrew)\b[^.;]{0,40}\b(?:guidance|outlook|forecast|estimate|projection|target)\b"
FIGURE = re.compile(r"(?:[$€£¥]\s?\d[\d,.]*\s?(?:bn|billion|mn|million|trillion|k|thousand)?"
                    r"|\d[\d,.]*\s?%|\b\d[\d,.]*\s?(?:basis points|bps|jobs|barrels|units|shares|million|billion)\b"
                    r"|\b(?:january|february|march|april|may|june|july|august|september|october|november|december)\s+\d{1,2}(?:,?\s?\d{4})?)", re.I)
STOP = {
    "the", "and", "for", "with", "from", "that", "this", "these", "those", "are", "was", "were", "been", "has", "have",
    "had", "will", "would", "could", "should", "may", "might", "after", "before", "into", "over", "under", "about",
    "says", "said", "say", "report", "reports", "reported", "reportedly", "new", "more", "most", "its", "their", "his",
    "her", "our", "your", "them", "than", "then", "what", "when", "where", "which", "while", "why", "how", "who",
    "not", "but", "all", "any", "can", "cannot", "does", "did", "doing", "get", "gets", "got", "just", "now", "out",
    "up", "down", "off", "only", "some", "such", "via", "per", "live", "update", "updates", "latest", "breaking",
    "watch", "here", "there", "you", "she", "him", "one", "two", "first", "second", "third", "next", "last", "year",
    "years", "day", "days", "week", "weeks", "month", "months", "quarter", "share", "shares", "stock", "stocks",
    "market", "markets", "company", "companies", "investors", "analysts", "price", "prices", "close", "closes",
}
DEFAULTS = {
    "max_cards": 5,
    "background_cards": 2,
    "group_min_overlap": 0.5,
    "group_corroborated_overlap": 0.34,
    "group_strict_overlap": 0.7,
    "group_max_hours": 36,
    "history_days": 30,
    "windows_minutes": {"NEW_EVENT": 720, "MEANINGFUL_UPDATE": 720, "BACKGROUND": 2880},
}
PROVENANCE_STRENGTH = {"PRIMARY_SOURCE": 0, "NEWS_REPORT": 1, "UNVERIFIED": 2, "SOCIAL_RUMOUR": 3}
FAR_FUTURE = "9999-12-31T00:00:00+00:00"


def options(config: dict) -> dict:
    effective = {key: (dict(value) if isinstance(value, dict) else value) for key, value in DEFAULTS.items()}
    for key, value in ((config or {}).get("events") or {}).items():
        if key == "windows_minutes" and isinstance(value, dict):
            effective[key] = {**effective[key], **value}
        elif key in effective:
            effective[key] = value
    return effective


def _words(text: str) -> set[str]:
    return {word for word in re.findall(r"[a-z0-9$%]+", (text or "").lower()) if len(word) > 2 and word not in STOP}


def _overlap(left: set[str], right: set[str]) -> float:
    if not left or not right:
        return 0.0
    return len(left & right) / len(left | right)


def _published(alert: dict):
    return model.timestamp(alert["published_at"]) if alert.get("published_at") else None


def topics(alert: dict) -> dict:
    """Deterministic topic tags with the matched evidence; a tag is never a company ticker."""
    text = alert["headline"] + "\n" + alert["summary"]
    found = {}
    for tag, pattern in TOPIC_TAGS:
        match = re.search(pattern, text, re.I)
        if match:
            found[tag] = match.group()
    return found


def signature(alert: dict) -> dict:
    """The grouping key: who the story is about, what kind of development it is, and its wording."""
    named = list(dict.fromkeys(alert.get("selection", {}).get("headline_symbols") or []))
    publisher = (alert.get("selection", {}).get("publisher_entity") or {}).get("symbol")
    if publisher and publisher not in named:
        named.append(publisher)
    tags = alert.get("topics") or topics(alert)
    rule = (alert.get("classification", {}).get("reference") or "").split("/")[-1].split("+")[0]
    if named:
        key = "NAMED:" + ",".join(named)
    elif alert.get("scope") == "MARKET_WIDE" or rule:
        key = "MACRO:" + (rule or "policy")
    elif tags:
        key = "TOPIC:" + ",".join(sorted(tags)[:2])
    else:
        key = "UNSCOPED"
    words = _words(alert["headline"])
    core = tuple(sorted(words)[:8])
    return {"key": key, "actor": named, "topics": sorted(tags), "rule": rule or None, "words": words, "core": core,
            "candidate_id": model.digest({"key": key, "core": list(core), "section": model.section(alert)})[:16]}


def same_event(left: dict, right: dict, options_: dict) -> tuple[bool, str]:
    """True only when both articles describe the same underlying development."""
    if model.section(left["alert"]) != model.section(right["alert"]):
        return False, "SEPARATE_SOCIAL_FROM_NEWS"
    if left["signature"]["key"] != right["signature"]["key"]:
        actors = (set(left["signature"]["actor"]), set(right["signature"]["actor"]))
        # One outlet naming more companies than another is not by itself a different event.
        if not (left["signature"]["key"].startswith("NAMED:") and right["signature"]["key"].startswith("NAMED:")
                and all(actors[0]) and (actors[0] <= actors[1] or actors[1] <= actors[0])):
            return False, "DIFFERENT_ACTOR_OR_TOPIC"
    if left["signature"]["rule"] and right["signature"]["rule"] and left["signature"]["rule"] != right["signature"]["rule"]:
        return False, "DIFFERENT_DEVELOPMENT_TYPE"
    overlap = _overlap(left["signature"]["words"], right["signature"]["words"])
    if left["signature"]["actor"]:
        corroborated = bool(set(left["signature"]["topics"]) & set(right["signature"]["topics"])) or (
            left["signature"]["rule"] and left["signature"]["rule"] == right["signature"]["rule"])
        threshold = options_["group_corroborated_overlap"] if corroborated else options_["group_min_overlap"]
    else:
        threshold = options_["group_strict_overlap"]
    if overlap < threshold:
        return False, "WORDING_TOO_DIFFERENT"
    first, second = _published(left["alert"]), _published(right["alert"])
    if first and second and abs((first - second).total_seconds()) > options_["group_max_hours"] * 3600:
        return False, "PUBLICATION_TOO_FAR_APART"
    return True, "SAME_ACTOR_AND_DEVELOPMENT"


def _lead(members: list[dict]) -> dict:
    """The article that represents the event: strongest provenance, then earliest known publication."""
    return min(members, key=lambda alert: (PROVENANCE_STRENGTH.get(alert["provenance"], 3),
                                           _published(alert) or model.timestamp(FAR_FUTURE), alert["story_id"]))


def facts(alert: dict) -> list[str]:
    """Concrete figures captured in the text; used to tell a real development from a wording edit."""
    seen = []
    for match in FIGURE.finditer(alert.get("full_text") or ""):
        value = " ".join(match.group().split())
        if value not in seen:
            seen.append(value)
    return seen[:12]


def group(alerts: list[dict], options_: dict) -> list[dict]:
    signed = [{"alert": alert, "signature": signature(alert)} for alert in alerts]
    events = []
    for entry in signed:
        placed = False
        for event in events:
            matched, reason = same_event(event["representative"], entry, options_)
            if matched:
                event["members"].append(entry)
                placed = True
                break
            # Only genuinely ambiguous pairs are worth recording: same subject, different wording.
            if reason == "WORDING_TOO_DIFFERENT" and len(event["separations"]) < 6:
                event["separations"].append({"story_id": entry["alert"]["story_id"],
                                             "kept_separate": reason,
                                             "overlap": round(_overlap(event["representative"]["signature"]["words"],
                                                                       entry["signature"]["words"]), 3)})
        if not placed:
            events.append({"representative": entry, "members": [entry], "separations": []})
    return events


def _stable_id(candidate: dict, known: dict, index: dict, options_: dict) -> str:
    """Reuse a known event id when the same development returns with a different lead article."""
    if candidate["candidate_id"] in known:
        return candidate["candidate_id"]
    for entry in index.get(candidate["key"], []):
        if _overlap(candidate["words"], set(entry.get("words", []))) >= options_["group_strict_overlap"]:
            return entry["event_id"]
    return candidate["candidate_id"]


def _changes(previous: dict, current: dict, members: list[dict]) -> tuple[str, list[str]]:
    changes = []
    fresh = [fact for fact in current["facts"] if fact not in set(previous.get("facts") or [])]
    if fresh:
        changes.append("New figures in the capture: " + ", ".join(fresh[:4]))
    primary_joined = [name for name in current["primary_sources"] if name not in set(previous.get("primary_sources") or [])]
    outlets_joined = [name for name in current["source_names"] if name not in set(previous.get("source_names") or [])]
    if primary_joined:
        changes.append("An official publisher now carries this event: " + ", ".join(primary_joined)[:120])
    elif outlets_joined:
        changes.append("Additional outlets published it: " + ", ".join(outlets_joined)[:120]
                       + " — repetition is not independent confirmation")
    if current["correction"] and not previous.get("correction"):
        changes.append("The capture states a correction, clarification or revision")
    if current["guidance_change"] and not previous.get("guidance_change"):
        changes.append("Revised guidance or outlook reported")
    if not changes:
        extra = current["article_count"] - int(previous.get("article_count") or 0)
        if extra > 0:
            changes.append("%d more article(s) captured; no new figures, official source or correction" % extra)
        else:
            return "PUBLISHER_EDIT", ["Wording changed in the capture; no new figures, official source or correction"]
    meaningful = bool(fresh or primary_joined or current["correction"] or current["guidance_change"])
    return ("MEANINGFUL_UPDATE" if meaningful else "PUBLISHER_EDIT"), changes


def evidence_status(members: list[dict]) -> tuple[str, str]:
    """Evidence class of the event, kept separate from any directional reading."""
    kinds = {alert["provenance"] for alert in members}
    if "PRIMARY_SOURCE" in kinds:
        return ("PRIMARY_SOURCE",
                "An official publisher endpoint announced this. That establishes the announcement, not independent proof of every claim inside it.")
    if kinds <= {"SOCIAL_RUMOUR", "UNVERIFIED"}:
        return ("UNVERIFIED_CLAIM",
                "Only social or unverified channels carry this. Other accounts repeating it do not confirm it.")
    return ("MEDIA_REPORT",
            "A newsroom published this report. That is neither unverified chatter nor an official announcement.")


def relationship(members: list[dict]) -> tuple[str, str]:
    named = list(dict.fromkeys(symbol for alert in members for symbol in (alert.get("selection", {}).get("headline_symbols") or [])))
    if named:
        return "DIRECT", "Named in a captured headline: " + ", ".join(named)
    publisher = list(dict.fromkeys(symbol for symbol in (
        (alert.get("selection", {}).get("publisher_entity") or {}).get("symbol") for alert in members) if symbol))
    if publisher:
        return "DIRECT", "Carried by the company's own published endpoint: " + ", ".join(publisher)
    exposure = [entry for alert in members for entry in (alert.get("topic_exposure") or {}).values()]
    if exposure:
        return "INDIRECT", "Topic exposure only, no company named: " + "; ".join(dict.fromkeys(
            entry.get("explanation", "") for entry in exposure))[:200]
    body = sorted({symbol for alert in members for symbol in alert["symbols"]} - set(named))
    if body:
        return "INDIRECT", "Appears in the captured body text only, not in a headline: " + ", ".join(body)
    if any(alert.get("scope") == "MARKET_WIDE" for alert in members):
        return "MACRO", "Market-wide policy or data event with no single watchlist company named."
    return "NONE", "No watchlist company is named here or supported by an established mapping."


def _unknown_note(evidence: str, members: list[dict], has_figures: bool) -> str:
    """Name exactly which evidence is missing, instead of a generic 'nothing corroborates' line."""
    names = ", ".join(sorted({member.get("publisher") or member["source_name"] for member in members}))
    if evidence == "UNVERIFIED_CLAIM":
        note = "Unverified claim carried only by %s; no primary document or second report captured" % names
    elif evidence == "PRIMARY_SOURCE":
        note = "The official endpoint establishes the announcement; the claims inside it are not independently verified"
    elif len(members) > 1:
        note = "%d article mentions; syndication of one original report is not independent confirmation" % len(members)
    else:
        note = "Single outlet (%s); no primary source or corroborating report captured" % names
    if not has_figures:
        note += "; no concrete figures in the captured text"
    return note + "."


def build(feed: dict, config: dict, history: dict, now) -> tuple[dict, dict]:
    """Group the feed's stories into events and compare them with the persistent history."""
    options_ = options(config)
    known = dict((history or {}).get("events") or {})
    index = dict((history or {}).get("index") or {})
    built, snapshots = [], {}
    # Promoter-channel posts are advertising, not developments: they never enter the event
    # history, so a channel's repeated "up 5X" posts cannot crowd real news out of it.
    grouped = [alert for alert in feed["alerts"]
               if (alert.get("selection") or {}).get("kind") != "TOKEN_PROMOTION"]
    for entry in group(grouped, options_):
        members = [member["alert"] for member in entry["members"]]
        lead = _lead(members)
        signature_ = entry["representative"]["signature"]
        published = [time for time in (_published(alert) for alert in members) if time]
        observed = [model.timestamp(alert["first_observed_at"]) for alert in members]
        snapshot = {
            "candidate_id": signature_["candidate_id"], "key": signature_["key"], "words": signature_["words"],
            "article_count": len(members),
            "facts": sorted({fact for alert in members for fact in facts(alert)}),
            "source_names": sorted({alert["source_name"] for alert in members}),
            "primary_sources": sorted({alert["source_name"] for alert in members if alert["provenance"] == "PRIMARY_SOURCE"}),
            "correction": any(re.search(CORRECTION, alert["headline"] + "\n" + alert["summary"], re.I) for alert in members),
            "guidance_change": any(re.search(GUIDANCE_CHANGE, alert["headline"] + "\n" + alert["summary"], re.I) for alert in members),
            "content_id": model.digest([lead["headline"], lead["summary"]]),
        }
        snapshot["event_id"] = _stable_id(snapshot, known, index, options_)
        while any(other["event_id"] == snapshot["event_id"] for other in built):
            # A wire story and a social post about it can share wording while staying separate events.
            snapshot["event_id"] = model.digest(snapshot["event_id"] + snapshot["key"])[:16]
        previous = known.get(snapshot["event_id"])
        newest = max(published) if published else None
        if previous is None:
            status, changes, first_seen = "NEW_EVENT", ["First scan in which this development appears"], min(observed)
        elif previous.get("content_id") == snapshot["content_id"] and list(previous.get("facts") or []) == snapshot["facts"]:
            status, changes = "UNCHANGED", ["No change in the captured claims or figures since the last scan"]
            first_seen = model.timestamp(previous["first_seen_at"])
        else:
            status, changes = _changes(previous, snapshot, members)
            first_seen = model.timestamp(previous["first_seen_at"])
        last_update = (newest or now) if status == "MEANINGFUL_UPDATE" else (
            max(model.timestamp(previous["last_update_at"]), newest or first_seen)
            if previous and previous.get("last_update_at") else (newest or first_seen))
        evidence, evidence_basis = evidence_status(members)
        relation, relation_basis = relationship(members)
        windows = options_["windows_minutes"]
        age_minutes = max(0, int((now - newest).total_seconds() // 60)) if newest else None
        fresh_window = windows.get(status, windows["NEW_EVENT"])
        too_old = age_minutes is not None and age_minutes > fresh_window
        beyond_background = age_minutes is not None and age_minutes > windows["BACKGROUND"]
        if status in {"UNCHANGED", "PUBLISHER_EDIT"} or beyond_background:
            display = "SUPPRESSED"
        elif too_old:
            display = "BACKGROUND"
        else:
            display = status
        named = sorted({symbol for alert in members for symbol in (alert.get("selection", {}).get("headline_symbols") or [])}
                       | {symbol for symbol in ((alert.get("selection", {}).get("publisher_entity") or {}).get("symbol")
                                                for alert in members) if symbol})
        indirect = {symbol for alert in members for symbol in alert["symbols"]}
        indirect |= {symbol for alert in members for entry in (alert.get("topic_exposure") or {}).values()
                     for symbol in entry.get("symbols") or []}
        event = {
            "event_id": snapshot["event_id"], "lead_story_id": lead["story_id"],
            "story_ids": sorted(alert["story_id"] for alert in members),
            "article_count": len(members), "article_mentions_note":
                "%d article mention(s) folded into 1 event" % len(members) if len(members) > 1 else "1 article mention",
            "headline": lead["headline"], "summary": lead["summary"],
            "symbols": named,
            "indirect_symbols": sorted(indirect - set(named)),
            "topics": sorted({tag for alert in members for tag in (alert.get("topics") or topics(alert))}),
            "section": model.section(lead), "priority_lead": bool(named) or lead["potential_impact"] in {"POSITIVE", "NEGATIVE"},
            "potential_impact": lead["potential_impact"], "impact_explanation": lead["impact_explanation"],
            "classification_reference": lead.get("classification", {}).get("reference"),
            "evidence_status": evidence, "evidence_basis": evidence_basis,
            "relationship": relation, "relationship_basis": relation_basis,
            "update_status": status, "display_state": display, "what_changed": changes,
            "published_at": model.iso(newest) if newest else None,
            "earliest_published_at": model.iso(min(published)) if published else None,
            "event_time": None, "event_time_basis": "NOT_STATED_IN_CAPTURE",
            "first_observed_at": model.iso(first_seen), "last_update_at": model.iso(last_update),
            "generated_at": feed["generated_at"], "assessed_at": model.iso(now),
            "age_minutes": age_minutes, "fresh_window_minutes": fresh_window,
            "sources": [{"name": alert["source_name"], "publisher": alert.get("publisher") or alert["source_name"],
                         "url": alert["source_url"], "story_id": alert["story_id"],
                         "source_type": alert["source_type"], "published_at": alert["published_at"],
                         "provenance": alert["provenance"],
                         "detail_state": model.briefing_copy(alert)["detail_state"]} for alert in members],
            "independent_confirmation": False,
            "confirmation_note": _unknown_note(evidence, members, bool(snapshot.get("facts"))),
            "limited_access": any(model.briefing_copy(alert)["detail_state"] in {"HEADLINE_ONLY", "SOCIAL_POST"} for alert in members),
            "kept_separate": entry["separations"], "grouping_reference": REFERENCE,
        }
        event["content_type"] = (lead.get("extraction") or {}).get("content_type") or "FACTUAL_NEWS"
        if event["content_type"] == "OPINION" and status == "NEW_EVENT":
            event["what_changed"] = changes + ["Opinion/analysis published; a new argument is not a new factual development"]
        late = previous is None and newest is not None and newest < now - timedelta(hours=24)
        event["newly_discovered"] = bool(late)
        if late:
            event["discovery_note"] = ("First scan seeing this development, but the story itself is %s: newly discovered here, "
                                       "not newly happened." % age_text(event, now).lower())
        event["selection_reason"] = selection_reason(event, now)
        built.append(event)
        # Keyed by event id: `built` is sorted before the history is written, so a positional pair would mis-align.
        snapshots[snapshot["event_id"]] = {key: (sorted(value) if isinstance(value, (set, frozenset)) else value)
                                           for key, value in snapshot.items()}
    built.sort(key=lambda item: (item["display_state"] == "SUPPRESSED", item["section"] == "social",
                                 0 if item["relationship"] == "DIRECT" else 1,
                                 0 if item["update_status"] in {"NEW_EVENT", "MEANINGFUL_UPDATE"} else 1,
                                 -(model.timestamp(item["published_at"]).timestamp() if item["published_at"] else 0),
                                 item["event_id"]))
    visible = [event for event in built if event["display_state"] != "SUPPRESSED"]
    counts = {
        "events": len(built), "article_mentions": len(grouped),
        "promoter_posts_excluded": len(feed["alerts"]) - len(grouped),
        "visible_events": len(visible),
        "new_events": sum(event["display_state"] == "NEW_EVENT" for event in built),
        "meaningful_updates": sum(event["display_state"] == "MEANINGFUL_UPDATE" for event in built),
        "publisher_edits": sum(event["update_status"] == "PUBLISHER_EDIT" for event in built),
        "unchanged": sum(event["update_status"] == "UNCHANGED" for event in built),
        "background": sum(event["display_state"] == "BACKGROUND" for event in built),
        "suppressed": sum(event["display_state"] == "SUPPRESSED" for event in built),
        "unverified_claims": sum(event["evidence_status"] == "UNVERIFIED_CLAIM" for event in visible),
        "direct_watchlist": sum(event["relationship"] == "DIRECT" for event in visible),
    }
    block = {"schema_version": SCHEMA_VERSION, "reference": REFERENCE, "assessed_at": model.iso(now),
             "options": options_, "counts": counts, "summary_line": summary_line(counts), "events": built}
    return block, _history(built, snapshots, known, now, options_)


def _history(built: list[dict], snapshots: dict, known: dict, now, options_: dict) -> dict:
    cutoff = now - timedelta(days=options_["history_days"])
    events = {}
    for event in built:
        snapshot = snapshots[event["event_id"]]
        events[event["event_id"]] = {
            "event_id": event["event_id"], "signature_key": snapshot["key"], "words": sorted(snapshot["words"])[:40],
            "headline": event["headline"], "first_seen_at": event["first_observed_at"], "last_seen_at": model.iso(now),
            "last_update_at": event["last_update_at"], "content_id": snapshot["content_id"], "facts": snapshot["facts"],
            "article_count": event["article_count"], "source_names": snapshot["source_names"],
            "primary_sources": snapshot["primary_sources"], "correction": snapshot["correction"],
            "guidance_change": snapshot["guidance_change"], "update_status": event["update_status"],
            "display_state": event["display_state"], "what_changed": event["what_changed"],
            "published_at": event["published_at"],
        }
    for key, entry in known.items():
        if key not in events and model.timestamp(entry["last_seen_at"]) >= cutoff:
            events[key] = entry
    index = {}
    for entry in events.values():
        index.setdefault(entry["signature_key"], []).append({"event_id": entry["event_id"], "words": entry["words"]})
    return {"schema_version": SCHEMA_VERSION, "updated_at": model.iso(now), "events": events, "index": index}


def summary_line(counts: dict) -> str:
    parts = []
    if counts["new_events"]:
        parts.append("%d new %s" % (counts["new_events"], "event" if counts["new_events"] == 1 else "events"))
    if counts["meaningful_updates"]:
        parts.append("%d meaningful %s" % (counts["meaningful_updates"], "update" if counts["meaningful_updates"] == 1 else "updates"))
    if counts["unverified_claims"]:
        parts.append("%d unverified %s" % (counts["unverified_claims"], "claim" if counts["unverified_claims"] == 1 else "claims"))
    if counts["background"]:
        parts.append("%d older background %s" % (counts["background"], "item" if counts["background"] == 1 else "items"))
    if counts["suppressed"]:
        parts.append("%d unchanged repeat%s suppressed" % (counts["suppressed"], "" if counts["suppressed"] == 1 else "s"))
    return " · ".join(parts) or "No new events in this scan"


def age_text(event: dict, now) -> str:
    if not event.get("published_at"):
        return "Publication time unknown"
    minutes = max(0, int((now - model.timestamp(event["published_at"])).total_seconds() // 60))
    if minutes < 1:
        return "Published just now"
    if minutes < 60:
        return "Published %dm ago" % minutes
    hours = minutes // 60
    if hours < 24:
        return "Published %dh ago" % hours
    return "Published %dd ago" % (hours // 24)


def selection_reason(event: dict, now) -> str:
    parts = [event["update_status"].replace("_", " ").title()]
    if event["relationship"] == "DIRECT":
        parts.append("names " + ", ".join(event["symbols"][:3]))
    elif event["relationship"] == "INDIRECT":
        parts.append("indirect exposure only")
    elif event["relationship"] == "MACRO":
        parts.append("market-wide")
    else:
        parts.append("no watchlist name")
    parts.append(event["evidence_status"].replace("_", " ").title())
    parts.append(age_text(event, now).lower())
    if event["article_count"] > 1:
        parts.append("%d articles" % event["article_count"])
    if event["display_state"] == "BACKGROUND":
        parts.append("older than the fresh window, kept as labelled background")
    return " · ".join(parts)


def display_events(feed: dict, limits: dict | None = None) -> list[dict]:
    """The cards for this briefing: live events first, then a clearly labelled background section."""
    block = feed.get("events") or {}
    options_ = block.get("options") or options({})
    events = block.get("events", [])
    maximum = (limits or {}).get("events", options_["max_cards"])
    background = (limits or {}).get("background", options_["background_cards"])
    live = [event for event in events if event["display_state"] in {"NEW_EVENT", "MEANINGFUL_UPDATE"}
            and event.get("content_type") != "OPINION"]
    older = [event for event in events if event["display_state"] == "BACKGROUND"]
    chosen = live[:maximum]
    if len(chosen) < maximum and older:
        chosen.extend(older[:max(0, min(background, maximum - len(chosen)))])
    return chosen


def deterministic_items(feed: dict, limits: dict | None = None) -> list[dict]:
    """Card text built only from captured evidence, for runs without an agent synthesis."""
    items = []
    for event in display_events(feed, limits):
        lead = next(alert for alert in feed["alerts"] if alert["story_id"] == event["lead_story_id"])
        captured = model.briefing_copy(lead)
        what = captured["summary"] or captured["headline"]
        if captured["detail_state"] in {"HEADLINE_ONLY", "SOCIAL_POST"}:
            what = ("Only a headline was captured, not the article body: " + captured["headline"])
        relevance = (lead["impact_explanation"] if lead["potential_impact"] != "UNKNOWN"
                     else lead.get("context", {}).get("note") or "No directional reading is supported by this capture.")
        unknown = lead.get("context", {}).get("uncertainty") or (
            "The capture does not establish the eventual business or market effect."
            if captured["detail_state"] == "SOURCE_SUMMARY" else
            "Underlying detail was not captured; nothing beyond this text is established.")
        items.append({"title": captured["headline"][:120], "priority": "LEAD" if event["priority_lead"] else "WATCH",
                      "why_selected": event["selection_reason"], "facts": [{"text": what[:600], "evidence": []}],
                      "why_it_matters": relevance[:300], "watch_next": "See the source links in the text message and report.",
                      "uncertainty": unknown[:300], "event_id": event["event_id"], "story_ids": event["story_ids"],
                      "method": "RULE", "what_changed": event["what_changed"], "age": event.get("age_text")})
    return items


def _links_block(position: int, event: dict, now) -> str:
    lines = ["%d. [%s] %s" % (position, event["event_id"].upper()[:8], event["headline"][:180]),
             "   %s | %s | %s | %s" % (event["update_status"].replace("_", " ").title(),
                                        event["evidence_status"].replace("_", " ").title(),
                                        event["relationship"], age_text(event, now))]
    if event.get("newly_discovered"):
        lines.append("   " + event.get("discovery_note", "Newly discovered here, not newly happened."))
    if event["update_status"] == "MEANINGFUL_UPDATE" and event.get("what_changed"):
        lines.append("   Changed: " + "; ".join(event["what_changed"])[:280])
    lines.append("   " + event["confirmation_note"])
    for source in event["sources"]:
        stamp = (model.timestamp(source["published_at"]).astimezone(model.SGT).strftime("%d %b %H:%M")
                 if source["published_at"] else "publication time unknown")
        lines.append("   - %s (%s SGT): %s" % (source["name"], stamp, source["url"] or "no link captured"))
    return "\n".join(lines)


def links_messages(feed: dict, events: list[dict], now, limit: int = 3900) -> list[str]:
    """Clickable source links split at event boundaries, because an image cannot carry a link.

    Every displayed event and every captured link is delivered: messages are packed below the
    Telegram text limit and continue with a labelled header instead of truncating anything away.
    """
    header = ("Market Catalyst Radar — sources for the cards above\n"
              + model.direction_read(feed)["text"] + "\n"
              "Information only, not investment advice. Each link is the captured publisher page.")
    if not events:
        return []
    blocks = [_links_block(position, event, now) for position, event in enumerate(events, 1)]
    continuation = header + " (continued)"
    messages, current = [], header
    for block in blocks:
        piece = block
        while piece:
            if len(current + "\n\n" + piece) <= limit:
                current += "\n\n" + piece
                piece = ""
                break
            if current not in (header, continuation):
                messages.append(current)
                current = continuation
                continue
            keep = piece
            while len(current + "\n\n" + keep) > limit and "\n" in keep:
                keep = keep.rsplit("\n", 1)[0]
            room = max(1, limit - len(current) - 3)
            if len(keep) > room:
                keep = keep[:room].rsplit(" ", 1)[0] or piece[:room]
            current += "\n\n" + keep
            messages.append(current)
            current = continuation
            piece = piece[len(keep):].lstrip("\n")
    messages.append(current)
    if len(messages) > 1:
        total = len(messages)
        messages = [text + "\n[Source list part %d of %d]" % (index + 1, total) for index, text in enumerate(messages)]
    return messages


def links_message(feed: dict, events: list[dict], now) -> str:
    """Single-text form kept for inspection and tests; publishing uses links_messages."""
    return "\n\n".join(links_messages(feed, events, now))
