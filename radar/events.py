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
RESOLVED = r"\b(?:resolved|restored|fixed|back up|fully recovered|declined to comment no longer|incident (?:is )?(?:closed|over)|outage (?:end|resolv)\w*)\b"
NEW_DOCUMENT = r"\b(?:files? (?:an? )?8-?k|filed (?:with|a)|publish\w+ (?:the )?(?:results|statement|release)|releases? (?:a )?(?:statement|report|data)|announc\w+)\b"
FIGURE = re.compile(r"(?:[$€£¥]\s?\d[\d,.]*\s?(?:bn|billion|mn|million|trillion|k|thousand)?"
                    r"|\d[\d,.]*\s?%|\b\d[\d,.]*\s?(?:basis points|bps|jobs|barrels|units|shares)\b"
                    # A multiplier or a bare count is a concrete figure even when no currency sign leads it:
                    # "12 times" in a headline must not read as "no concrete figures" two lines lower.
                    r"|\b\d+(?:\.\d+)?\s?(?:x|×|times)\b"
                    r"|\b\d[\d,.]*\s?(?:million|billion|thousand|percentage points)\b"
                    # Wire and statistical-agency copy spells the unit out; "1.4 percent" is the same
                    # kind of quantity as "1.4%" and must not disappear from the figure list.
                    r"|\b\d[\d,.]*\s?percent(?:age)?\b"
                    r"|\b\d[\d,.]*\s?(?:hours?|hrs?|days?|weeks?|months?|years?)\b"
                    r"|\b\d+(?:st|nd|rd|th) (?:time|quarter|year|day)\b"
                    # A counted thing ("2 tankers") and a hedged amount ("about $4 billion") are figures too,
                    # and each answers a different question than a currency total or a percentage.
                    r"|\b\d[\d,.]*\s+(?:tankers?|ships?|vessels?|flights?|people|users?|customers?|accounts?|"
                    r"wallets?|records?|files?|companies|workers|employees|countries?|states?|cities?|attacks?|"
                    r"devices?|stations?|positions?|deals?|lawsuits?|regulators?|projects?|sites?|bids?)\b"
                    r"|\b(?:about|approximately|roughly|nearly|around|more than|less than|over|under|~)\s+\$?\d[\d,.]*"
                    r"|\$?\d[\d,.]*\s?[–—-]\s?\$?\d[\d,.]*"
                    r"|\b\d[\d,.]*(?:bn|b|k|m|million|billion)?\s+(?:to|–|—)\s+\$?\d[\d,.]*(?:bn|b|k|m|million|billion)?\b"
                    r"|\b(?:january|february|march|april|may|june|july|august|september|october|november|december)\s+\d{1,2}(?:,?\s?\d{4})?)", re.I)
# Ordered: the first pattern that matches the captured token names it, so a percentage point never
# reads as a percent and a basis point never reads as either.
FIGURE_KINDS = (("BASIS_POINT", r"\b(?:basis points?|bps)\b"),
                ("PERCENTAGE_POINT", r"percentage point"),
                ("MULTIPLE", r"\b\d+(?:\.\d+)?\s?(?:x|×|times)\b"),
                ("RANGE", r"[–—-]|\s(?:to)\s"),
                ("APPROXIMATE", r"\b(?:about|approximately|roughly|nearly|around|more than|less than|over|under|~)\b"),
                ("PERCENT", r"(?:%|\bpercent(?:age)?\b)"),
                ("MONEY", r"[$€£¥]"),
                ("DURATION", r"\b(?:hours?|hrs?|days?|weeks?|months?|years?)\b"),
                ("DATE", r"\b(?:january|february|march|april|may|june|july|august|september|october|november|december)\b"),
                ("COUNT", r"\b(?:jobs|barrels|units|shares|million|billion|thousand|"
                          r"tankers?|ships?|vessels?|flights?|people|users?|customers?|accounts?|wallets?|records?|"
                          r"files?|companies|workers|employees|countries?|states?|cities?|attacks?|devices?|"
                          r"stations?|positions?|deals?|lawsuits?|regulators?|projects?|sites?|bids?)\b"))
DATE_WITH_YEAR = re.compile(r"\b(?:19|20)\d{2}\b")
ATTRIBUTION = r"\b(?:analysts?|economists?|consensus|estimates?|estimated|expected|forecasts?|polled|surveyed|survey|LSEG|FactSet|Refinitiv|company (?:said|statement)|spokes(?:person|man)|CEO|CFO)\b"
ONGOING_CLAIM = r"\b(?:still|remains?|not (?:resolved|fixed|over|clear)|no ?t resolved|ongoing|unresolved|has ?n[o']t (?:been )?(?:resolved|fixed|restored)|to this day|as of (?:now|today)|is not? (?:over|clear|fixed))\b"
QUESTION_HEAD = r"^(?:how|what|why|should|could|can|will|would|is|are|do|does|did|which|when|where)\b"
COMMENTARY_MARK = r"\b(?:opinion|analysis|commentary|editorial|column|guest (?:post|essay)|letter to the editor|worth watching|should (?:buy|sell|invest)|my (?:pick|take)|here['’]s why)\b"
RETROSPECTIVE_MARK = r"\b(?:recap|looking back|year in review|what happened|rewind|archive|throwback|lessons from)\b"
# Headline wording that asks rather than reports: a question is not a completed development.
COMMENTARY_TYPES = {"OPINION", "RETROSPECTIVE"}
# Widening the figure scan changes what `facts` returns. History written before this reference
# carries an incomparable figure list, so a re-scan must not read as a new development.
FACTS_REFERENCE = "figures-v2"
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
RANK_WEIGHTS = {"NEW_FACT": 30, "WATCHLIST": 25, "CONSEQUENCE": 20, "EVIDENCE": 15, "FRESHNESS": 10, "MOVED": 10}
DEFAULTS = {
    "max_cards": 5,
    "background_cards": 2,
    "group_min_overlap": 0.5,
    "group_corroborated_overlap": 0.34,
    "group_strict_overlap": 0.7,
    "group_max_hours": 36,
    "history_days": 30,
    "currency_hours": 12,
    # How recently a first-carried capture must have been published to be called a new development.
    "novelty_hours": 12,
    "fresh_rank_minutes": 720,
    "direction_min_classified": model.DEFAULT_DIRECTION_MIN_CLASSIFIED,
    "direction_min_share_pct": model.DEFAULT_DIRECTION_MIN_SHARE_PCT,
    "rank_weights": dict(RANK_WEIGHTS),
    "windows_minutes": {"NEW_EVENT": 720, "MEANINGFUL_UPDATE": 720, "BACKGROUND": 2880},
    # Off by default: when nothing carded is a real development, one status text replaces the repeat
    # send instead of the images. The owner chose two briefings over silence on 2026-12-13, so this
    # only changes what is sent, never whether the slot reports.
    "material_gate": False,
}
PROVENANCE_STRENGTH = {"PRIMARY_SOURCE": 0, "NEWS_REPORT": 1, "UNVERIFIED": 2, "SOCIAL_RUMOUR": 3}
FAR_FUTURE = "9999-12-31T00:00:00+00:00"


def options(config: dict) -> dict:
    effective = {key: (dict(value) if isinstance(value, dict) else value) for key, value in DEFAULTS.items()}
    for key, value in ((config or {}).get("events") or {}).items():
        if key in {"windows_minutes", "rank_weights"} and isinstance(value, dict):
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


def capture_pool(alert: dict) -> str:
    """Every captured string for this story, in the same order validation checks substrings."""
    content = alert.get("content") or {}
    return "\n".join(filter(None, (alert["headline"], alert["summary"], alert.get("full_text"),
                                   content.get("article_excerpt"))))


def sentences(text: str) -> list[str]:
    return [part.strip() for part in re.split(r"(?<=[.!?])\s+", text or "") if part.strip()]


def _figure_kind(value: str, passage: str) -> tuple[str, str]:
    """The kind of quantity a captured token is, plus how precisely the capture states it.

    A bare "January 18" is a calendar date whose year the capture never gives; labelling it the same
    kind as "$5.3 million" invites the reader to treat an undated figure as a measured amount.
    """
    for kind, pattern in FIGURE_KINDS:
        # A duration unit elsewhere in the sentence is not this figure's unit: "5,400 workers ... for 90
        # days" would otherwise label the headcount a duration, because both figures share a passage.
        follows_value = (kind == "DURATION"
                         and re.search(re.escape(value) + r"\s+(?:hours?|hrs?|days?|weeks?|months?|years?)\b",
                                       passage, re.I))
        if re.search(pattern, value, re.I) or follows_value:
            precision = "STATED"
            if kind == "DATE":
                precision = "YEAR_STATED" if DATE_WITH_YEAR.search(value) else "YEAR_NOT_STATED"
            elif kind in {"RANGE", "APPROXIMATE"}:
                precision = "BOUNDED"
            return kind, precision
    return "FIGURE", "STATED"


def _figure_state(passage: str) -> str:
    """Whether the capture states a figure as something that happened or as a forward claim.

    A target, a forecast and an estimate are not observed outcomes, so a card may not present
    "plans $8 billion" beside "$8 billion spent" as the same kind of fact.
    """
    if re.search(r"\b(?:target\w*|forecast\w*|estimat\w+|expect\w+|project\w+|goal|plans? to|intends? to|"
                 r"guidance|propos\w+|aims? to|could reach|would be)\b", passage, re.I):
        return "FORWARD_CLAIM"
    if re.search(r"\b(?:said|according to|reports?|alleged|claims?|reportedly|sources|people familiar)\b", passage, re.I):
        return "ATTRIBUTED_CLAIM"
    return "STATED_AS_FACT"


def figure_facts(alert: dict) -> list[dict]:
    """Concrete captured figures with their kind, their sentence and who the capture credits.

    A figure is only ever copied from the capture; an unstated attribution stays UNSTATED rather
    than being inferred from the outlet's usual sourcing.
    """
    pool = capture_pool(alert)
    found, seen = [], set()
    for match in FIGURE.finditer(pool):
        value = " ".join(match.group().split())
        if value in seen:
            continue
        seen.add(value)
        passage = next((sentence for sentence in sentences(pool) if value in " ".join(sentence.split())), match.group())
        attribution = re.search(ATTRIBUTION, passage, re.I)
        text = " ".join(passage.split())
        if value not in text[:300]:
            # A figure deep inside a long sentence would be cut out by the 300-char cap, leaving
            # a stored passage that no longer contains its own value; centre the window on it.
            start = max(0, text.find(value) - 150)
            if start:
                space = text.find(" ", start)
                if space != -1:
                    start = space + 1
            window = text[start:start + 300]
            text = ("…" if start else "") + window + ("…" if start + len(window) < len(text) else "")
        else:
            text = text[:300]
        kind, precision = _figure_kind(value, passage)
        found.append({"value": value, "kind": kind, "precision": precision,
                      "state": _figure_state(passage),
                      "attribution": attribution.group().title() if attribution else "UNSTATED",
                      "passage": text})
        if len(found) >= 8:
            break
    return found


def facts(alert: dict) -> list[str]:
    """Concrete figures captured anywhere in the story, headline included.

    Used to tell a real development from a wording edit. The old scan read only ``full_text``, so a
    figure printed in a headline counted as absent and the card contradicted its own evidence note.
    """
    return [fact["value"] for fact in figure_facts(alert)][:12]


def development_state(event: dict, lead: dict) -> tuple[str, str, str]:
    """What kind of thing this capture is, kept off the evidence axis and off the direction axis.

    A newly collected article is not automatically a new market development: commentary, a look
    back and a question headline are all new to the scan without reporting anything happening.
    """
    headline, summary = lead["headline"], lead["summary"]
    text = headline + "\n" + summary
    content_type = event.get("content_type") or ""
    if re.search(QUESTION_HEAD, headline.strip(), re.I) and (headline.strip().endswith("?") or not re.search(r"\b(?:said|files?|raises?|cuts?|announc\w+|report\w+)\b", headline, re.I)):
        return "QUESTION", "QUESTION RAISED", "The captured headline asks rather than reports a completed action"
    if content_type in COMMENTARY_TYPES or re.search(COMMENTARY_MARK, text, re.I):
        return ("COMMENTARY", "OPINION / ANALYSIS",
                "Capture matched the commentary or retrospective patterns; an argument is not a completed event")
    if event["evidence_status"] == "UNVERIFIED_CLAIM":
        return ("CLAIM", "UNVERIFIED CLAIM", "Only unverified carriers hold this; no primary document or report captured")
    status = event["update_status"]
    if status == "NEW_EVENT":
        # Being first seen here is a fact about our collector, not about the world. A capture that
        # predates the fresh window by hours or days cannot be called a new development on that basis.
        if event.get("newly_discovered"):
            return ("NEWLY_DISCOVERED", "NEWLY DISCOVERED HERE",
                    event.get("discovery_basis") or "First scan carrying this; the underlying novelty is not established")
        return ("NEW_DEVELOPMENT", "NEW DEVELOPMENT",
                "Published inside the novelty window and first carried by this scan")
    if status == "MEANINGFUL_UPDATE":
        return ("UPDATE", "UPDATE", "The capture carries a change since the last scan: " + "; ".join(event["what_changed"])[:120])
    if status == "PUBLISHER_EDIT":
        return ("MINOR_EDIT", "WORDING CHANGE", "Publisher reworded the capture; no new figure, document or correction")
    if status == "BACKGROUND":
        return ("BACKGROUND", "BACKGROUND", "Older than the fresh window, kept as labelled context")
    return ("REPEAT", "NO MATERIAL CHANGE", "Same captured claims and figures as the previous scan")


def currency_check(event: dict, lead: dict, now, options_: dict) -> dict | None:
    """Flag a capture that asserts a current state from a stale publication.

    "The fallout is not resolved" is a claim about right now. An older disruption report cannot
    establish it, so the card must quote the article's own as-of time instead of restating it.
    """
    pool = capture_pool(lead)
    match = re.search(ONGOING_CLAIM, pool, re.I)
    if not match:
        return None
    published = _published(lead)
    hours = max(0, int((now - published).total_seconds() // 3600)) if published else None
    window = options_.get("currency_hours", 12)
    stale = hours is not None and hours >= window
    return {"phrase": " ".join(match.group().split()), "hours_since_publication": hours,
            "state": "STALE_CURRENT_CLAIM" if stale else "CURRENT_CLAIM",
            "note": ("The capture asserts an ongoing state but was published %sh ago; that wording is the article's as of "
                     "its publication, not a confirmed present condition." % hours) if stale else
                    "The capture asserts an ongoing state close to its publication time; still not independently confirmed."}


def outlet_tally(members: list[dict]) -> dict:
    """The one outlet count that a card and its evidence note must both read from.

    Three separate tallies used to disagree on screen: the source tag counted distinct publisher
    display names, the Pillow credibility line counted registered feed names, and the evidence note
    counted a single event's members. Every reader-facing count now comes from here.

    The three counts answer different questions and are deliberately not merged: how many reports
    were captured, how many publishers printed them, and how many independent origins that implies
    — the last of which is usually UNKNOWN, because a reprint rarely says so on its own.
    """
    tier_rank = {"WIRE": 0, "AGGREGATOR": 1, "RUMOR": 2}

    def rank(alert):
        return tier_rank.get((alert.get("credibility") or {}).get("tier"), 1)

    def norm(name):
        return re.sub(r"\b(?:inc|llc|ltd|plc|corp|co|news|media|group)\b", "",
                      re.sub(r"[^a-z0-9 ]", "", (name or "").casefold())).strip()

    ordered = sorted(members, key=lambda alert: (rank(alert), alert.get("publisher") or alert["source_name"], alert["story_id"]))
    outlets = list(dict.fromkeys((alert.get("publisher") or alert["source_name"]) for alert in ordered))
    stated = list(dict.fromkeys((alert.get("provenance_chain") or {}).get("origin_claimed") for alert in ordered
                                if (alert.get("provenance_chain") or {}).get("origin_claimed")))
    untraced = [alert for alert in ordered if not (alert.get("provenance_chain") or {}).get("origin_claimed")]
    origin_state = ("STATED" if not untraced else ("MIXED" if stated else "NOT_STATED"))
    feed_names = list(dict.fromkeys(alert.get("discovery_channel") or alert["source_name"] for alert in ordered))
    # Was the credited origin's own report among what we captured? Crediting the Financial Times
    # while holding only the reprint that credits it is not the same position as holding the FT page.
    captured_pages = {norm(alert.get("publisher")) for alert in ordered} | {norm(alert["source_name"]) for alert in ordered}
    if not stated:
        origin_captured = "NOT_STATED"
    elif any(norm(origin) in captured_pages or any(norm(origin) in page or page in norm(origin)
                                                for page in captured_pages if page) for origin in stated):
        origin_captured = "YES"
    else:
        origin_captured = "NO"
    # Independence is established only when every report names its own origin and those origins differ.
    independent = len({norm(origin) for origin in stated}) if stated and not untraced else None
    if len(outlets) > 1:
        extra = len(outlets) - 1
        tag = "%s +%d %s" % (outlets[0], extra, "outlet" if extra == 1 else "outlets")
    else:
        tag = outlets[0] if outlets else "source not named"
    return {"outlets": outlets, "outlet_count": len(outlets), "origins": stated, "origin_state": origin_state,
            "reports_captured": len(members), "independent_origins": independent,
            "independence_state": "ESTABLISHED" if independent is not None and independent > 1 else
                                  ("SINGLE_NAMED_ORIGIN" if independent == 1 else "UNKNOWN"),
            "origin_captured": origin_captured,
            "collection_feeds": feed_names, "tag": tag,
            "strongest_tier": min((rank(alert) for alert in ordered), default=1),
            "reference": "outlet-tally-v2"}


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


def _changes(previous: dict, current: dict, members: list[dict]) -> tuple[str, list[str], str]:
    """What actually moved since the last scan, and the single change kind that names it.

    ``OUTLET_REPEAT`` is deliberately not a material change: an additional copy of the same claim is
    not an additional fact, so a story that only gains reprints cannot raise an alert.
    """
    changes = []
    comparable = previous.get("facts_reference") == FACTS_REFERENCE
    fresh = [fact for fact in current["facts"] if fact not in set(previous.get("facts") or [])] if comparable else []
    primary_joined = [name for name in current["primary_sources"] if name not in set(previous.get("primary_sources") or [])]
    outlets_joined = [name for name in current["source_names"] if name not in set(previous.get("source_names") or [])]
    correction_now = bool(current["correction"] and not previous.get("correction"))
    guidance_now = bool(current["guidance_change"] and not previous.get("guidance_change"))
    resolved_now = bool(current["resolved"] and not previous.get("resolved"))
    document_now = bool(current["new_document"] and not previous.get("new_document"))
    if fresh:
        changes.append("New figures in the capture: " + ", ".join(fresh[:4]))
    if document_now:
        changes.append("A new primary document or release appears in the capture")
    if correction_now:
        changes.append("The capture states a correction, clarification or revision")
    if resolved_now:
        changes.append("The capture states that the incident is resolved or restored")
    if guidance_now:
        changes.append("Revised guidance or outlook reported")
    if primary_joined:
        changes.append("An official publisher now carries this event: " + ", ".join(primary_joined)[:120])
    if outlets_joined and not (fresh or document_now or correction_now or resolved_now or guidance_now or primary_joined):
        changes.append("Additional outlets published it: " + ", ".join(outlets_joined)[:120]
                       + " — repetition is not independent confirmation")
        kind = "OUTLET_REPEAT"
    else:
        kind = ("FIGURE_ADDED" if fresh else
                "NEW_DOCUMENT" if document_now else
                "CLAIM_CORRECTED" if correction_now else
                "INCIDENT_RESOLVED" if resolved_now else
                "GUIDANCE_CHANGED" if guidance_now else
                "PRIMARY_SOURCE_ADDED" if primary_joined else "WORDING_ONLY")
    if kind == "WORDING_ONLY" and len(changes) == 1:
        kind = "OUTLET_REPEAT" if changes[0].startswith("Additional outlets") else "WORDING_ONLY"
    if kind not in {"OUTLET_REPEAT", "WORDING_ONLY"}:
        return "MEANINGFUL_UPDATE", changes, kind
    extra = current["article_count"] - int(previous.get("article_count") or 0)
    if not changes:
        return ("PUBLISHER_EDIT",
                ["%d more article(s) captured; no new figure, document or correction" % extra] if extra > 0 else
                ["Wording changed in the capture; no new figure, document or correction"], kind)
    return "PUBLISHER_EDIT", changes, kind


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


def _unknown_note(evidence: str, members: list[dict], figures: list[dict], tally: dict) -> str:
    """Name exactly which evidence is missing, from the same outlet list the card tag displays.

    The note used to count one event's members while the tag counted the card's stories, so a card
    could read "247wallst.com +1" above a note saying "Single outlet (CNBC)". Both read ``tally`` now.
    """
    outlets = tally["outlets"]
    names = ", ".join(outlets[:3]) + (" …" if len(outlets) > 3 else "")
    plural = "outlet" if len(outlets) == 1 else "outlets"
    if evidence == "UNVERIFIED_CLAIM":
        note = "Unverified claim carried by %d %s (%s); no primary document or second report captured" % (len(outlets), plural, names)
    elif evidence == "PRIMARY_SOURCE":
        note = ("%d %s, including the company's own endpoint (%s): that establishes what was announced, not that the "
                "outcome is positive or that every claim inside it is verified" % (len(outlets), plural, names))
    elif len(outlets) > 1:
        note = "%d captured %s (%s), %d article mention(s); reprinting one report is not independent confirmation" % (
            len(outlets), plural, names, len(members))
    else:
        note = "Single captured outlet (%s); no primary source or corroborating report captured" % names
    if tally["origin_state"] == "NOT_STATED" and len(outlets) > 1:
        note += "; the capture does not state who originated this, so these outlets may share one origin"
    elif tally["origin_state"] == "STATED" and len(tally["origins"]) == 1 and len(outlets) > 1:
        note += "; all captured outlets credit one origin (%s)" % tally["origins"][0]
    # The three counts are stated apart because they mean different things: reports printed is not
    # publishers is not independent origins, and the last one is usually unknowable from a reprint.
    if tally["independence_state"] == "UNKNOWN":
        note += "; independence UNKNOWN — %d captured report(s) from %d distinct publisher(s)" % (
            tally["reports_captured"], len(outlets))
    elif tally["independence_state"] == "ESTABLISHED":
        note += "; %d named origins that differ, each captured" % tally["independent_origins"]
    if tally["origin_captured"] == "NO":
        note += "; the credited origin's own report was not captured, only the copy that credits it"
    if figures:
        note += "; concrete figures captured: " + ", ".join(
            "%s (%s%s)" % (fact["value"], fact["kind"].lower(),
                           "" if fact["attribution"] == "UNSTATED" else ", credited to " + fact["attribution"].lower())
            for fact in figures[:3])
    else:
        note += "; no concrete figure appears anywhere in the capture, headline included"
    return note + "."


# Each line names a line of a business or a market that the captured wording actually touches, with
# the phrase that earned it. SECURITY and MARKET_FLOWS are separate from OPERATIONS because a breach
# and a liquidation print reach a company through different channels than a factory halt does.
MECHANISM_PATTERNS = (
    ("SECURITY", r"\b(?:breach\w*|exploit\w*|vulnerabilit\w+|CVE-\d+-\d+|ransomware|malware|data (?:was )?exposed|"
                 r"leaked records?|records? (?:were )?(?:exposed|leaked|stolen)|unauthorized access|credentials?\b[^.;]{0,30}"
                 r"(?:rotated|stolen|reset|exposed)|hack\w+ed|cyberattack)\b"),
    ("OPERATIONS", r"\b(?:outage|outages|disrupt\w+|shutdown|shut down|halt\w*|production (?:halt|resum)\w*|supply chain|"
                   r"deliveries|recall\w*|downtime|went (?:down|offline)|knocked (?:down|offline)|strike|delay\w*)\b"),
    ("REVENUE", r"\b(?:revenue|net sales|orders?|demand|shipment?s?|bookings?|subscriptions?|advertis\w+|licens\w+ (?:fees?|revenue))\b"),
    ("COSTS", r"\b(?:costs?|margins?|expenses?|write-?downs?|impairment|charges?|price cuts?|inflation-adjusted costs?)\b"),
    # "debt" alone is not a financing event: a bond maturity, a refinancing and a debt load are
    # different actions, and the pattern requires an action beside the instrument.
    ("FINANCING", r"\b(?:buyback|repurchase|dividend|capital raise|dilution|(?:issu\w+|offering|refinanc\w+|repay\w*|"
                  r"restructur\w+|default\w*|retire\w*|swap|maturit\w+|raise\w*|cut\w*|increase\w*|reduce\w*)"
                  r"[^.;]{0,40}\b(?:debt|bonds?|loans?|credit facility|notes?)\b|"
                  r"\b(?:debt|bonds?|loans?|credit facility|notes?)\b[^.;]{0,40}\b(?:issu\w+|offering|refinanc\w+|"
                  r"repay\w*|maturit\w+|swap|default\w*|restructuring)\b)\b"),
    ("HOLDINGS", r"\b(?:treasur\w+ (?:strategy|company|position)?|stak\w+|accumulat\w+|holdings?\b[^.;]{0,30}\b(?:supply|eth|btc|"
                 r"bitcoin|ether|tokens?)\b|(?:of|the) supply\b|dormant wallets?|wallet\w*[^.;]{0,25}(?:move|transfer)|"
                 r"(?:bought|purchased|sold|trimmed|added|doubled)\b[^.;]{0,30}\b(?:shares|tokens|ETH|BTC|ether|bitcoin)\b)\b"),
    ("MARKET_FLOWS", r"\b(?:liquidations?|open interest|inflows?|outflows?|ETF (?:flows?|demand|debut|approval)|positioning|"
                     r"short (?:interest|squeez\w*)|margin calls?|futures\b[^.;]{0,25}(?:rise|fall|slid)|slips below|breaks below|"
                     r"selloff|sell-off|rall(?:y|ies|ed|ying))\b"),
    ("POLICY_DATA", r"\b(?:rulemak\w+|final rule|proposed rule|consent decree|settlement|subpoena|hearing|testimony|"
                    r"antitrust|lawsuit|litigation|ruling|fine|penalt\w+|sanction\w*|tariffs?|export controls?|"
                    r"\bCPI\b|\bPPI\b|payrolls?|GDP|auction|rate (?:decision|cut|hike)|legislation|bill passes?|regulat\w+)\b"),
    ("GUIDANCE", r"\b(?:guidance|outlook|forecast\w*|projection\w*|target\w*\s+(?:for|of)|raises? (?:its )?estimate|"
                 r"cuts (?:its )?estimate)\b"),
)
NOT_STATED = "NOT_STATED_IN_CAPTURE"


def mechanisms(alerts: list[dict]) -> list[dict]:
    """Which financial or operational line the captured wording touches, with its own evidence.

    An empty list now means the capture names no line at all; it used to mean "none of five
    narrow keyword sets matched", which was untrue of most security, holdings and flow stories.
    Each entry names the stored record its evidence came from: a mechanism a sibling article supplies
    is still that article's claim, so the binding has to travel with it.
    """
    found = []
    for alert in alerts:
        pool = capture_pool(alert)
        for name, pattern in MECHANISM_PATTERNS:
            match = re.search(pattern, pool, re.I)
            if match and name not in {entry["name"] for entry in found}:
                found.append({"name": name, "evidence": " ".join(match.group().split())[:80],
                              "story_id": alert["story_id"]})
    return found


# Incident wording that belongs to this development, quoted from where the story is actually told.
INCIDENT_WORD = re.compile(r"\b(?:outage|outages|disrupt\w+|incident|breach\w*|hack\w*|exploit\w*|went (?:down|offline)|"
                           r"taken down|knocked (?:down|offline)|offline|downtime|de-?peg\w*)\b", re.I)
# The capture's own admission that something is not established is the most specific gap available.
NON_DISCLOSURE = re.compile(r"\b(?:did not (?:respond|reply|say|disclose|immediately|return)|declined to (?:comment|respond)|"
                            r"not (?:yet )?(?:disclosed|specified|clear|available|confirmed|immediately known)|"
                            r"(?:it remains|remains|still) (?:unclear|unknown)|unclear whether|no (?:immediate )?(?:comment|response|details)|"
                            r"could not be (?:confirmed|reached)|was not immediately|refused to say|unknown whether|"
                            r"investigating whether|still (?:investigating|determining))\b", re.I)
REPORTED_QUALIFIER = re.compile(r"\b(?:reportedly|alleged\w*|claims?|accus\w+|suspect\w*|investigation|according to|"
                                r"says|said|sources|unconfirmed|purported\w*|reports)\b", re.I)
HEDGE_WORD = re.compile(r"\b(?:may|might|could|possibly|appears?|reportedly|alleged|claims?|if\b|would|unclear|whether|"
                        r"not confirmed|unverified|sources|purported|said)\b", re.I)
LEDE_WINDOW = 5


def incident_evidence(event: dict, lead: dict) -> str | None:
    """Matched incident wording from the headline, the summary or the first sentences of the lede.

    A macro release that mentions a shipping delay deep in its body used to inherit the outage
    questions of a genuine incident card, which is how a PPI story ended up asking about a status page.
    """
    text = "\n".join(filter(None, (lead["headline"], lead["summary"],
                                   " ".join(sentences(lead.get("full_text") or "")[:LEDE_WINDOW]))))
    match = INCIDENT_WORD.search(text)
    return " ".join(match.group().split()) if match else None


def _actor(event: dict, lead: dict) -> str:
    """The name a reader would search for: the headline ticker, the publisher entity, or the outlet."""
    if event.get("symbols"):
        return event["symbols"][0]
    entity = (lead.get("selection", {}).get("publisher_entity") or {}).get("symbol")
    if entity:
        return entity
    return (lead.get("publisher") or lead["source_name"]).split(".com")[0].replace("-", " ").strip().title() or "the publisher"


def open_items(event: dict, lead: dict, mechanisms_: list[dict]) -> list[str]:
    """Up to two gaps that belong to this development, each anchored in its own capture.

    The previous version listed every missing field a story could have had — amount, units, services,
    duration, impact — which repeated the same paragraph across most cards and taught the reader
    nothing about this one. A meaningful mechanism is recognised without a dollar figure.
    """
    names = {entry["name"] for entry in mechanisms_}
    figures = event.get("figures") or []
    text = capture_pool(lead)
    tally = event.get("outlets") or {}
    gaps = []
    undisclosed = NON_DISCLOSURE.search(text)
    if undisclosed:
        clause = next((sentence for sentence in sentences(text)
                       if undisclosed.group().lower() in " ".join(sentence.split()).lower()), undisclosed.group())
        gaps.append("the capture itself leaves it open — %s" % " ".join(clause.split())[:150])
    incident = incident_evidence(event, lead)
    if incident and not re.search(RESOLVED, text, re.I):
        gaps.append("whether the %s is still active and how far it reached: the capture names no scope, "
                    "duration or affected services" % incident.lower())
    if tally.get("origin_state") == "NOT_STATED" and tally.get("outlet_count", 0) > 1:
        gaps.append("who first reported it: %d captured outlets carry the claim and none credits an origin, "
                    "so they may trace to one report" % tally["outlet_count"])
    elif not tally.get("origins") and event["evidence_status"] != "PRIMARY_SOURCE":
        gaps.append("no named author or origin in the capture, so the claim rests on this one page")
    if tally.get("origin_captured") == "NO":
        gaps.append("only the copy that credits %s was captured, not that origin's own report"
                    % ", ".join(tally["origins"][:1]))
    if not figures and not mechanisms_:
        gaps.append("the capture states no amount and names no business or market line, so the size of the effect "
                    "is unknown rather than small")
    if event["relationship"] == "NONE":
        gaps.append("no watchlist company or market-wide scope is established here, only a subject match")
    if (lead.get("content") or {}).get("access_level") in {"HEADLINE_ONLY", "FAILED"}:
        gaps.append("only the headline was captured, so the body may qualify what the title states")
    return gaps[:2]


def next_check(event: dict, lead: dict, mechanisms_: list[dict]) -> str:
    """One concrete artifact or measurement that would settle this card, named for this event."""
    names = {entry["name"] for entry in mechanisms_}
    actor = _actor(event, lead)
    content_type = event.get("content_type")
    incident = incident_evidence(event, lead)
    if "SECURITY" in names or (incident and re.search(r"\b(?:breach|hack\w*|exploit\w*|stolen|exposed|credentials)\b", lead["headline"], re.I)):
        return ("%s's security advisory or status update stating what was accessed, how much of it, "
                "and whether customer keys, funds or records were affected." % actor)
    if incident:
        return ("%s's incident update or the regulator's notice stating whether it is resolved, its duration "
                "and the services affected." % actor)
    if content_type == "EARNINGS_FILING":
        return ("%s's filed report and its guidance table, which carries the actual period figures behind this headline." % actor)
    if content_type == "ECONOMIC_RELEASE":
        return ("%s's next publication of this indicator, with the actual reading set against the attributed estimate." % actor)
    if "HOLDINGS" in names:
        return ("%s's next holding disclosure or the on-chain transfer itself, which would show whether the streak continued." % actor)
    if "MARKET_FLOWS" in names or content_type == "CRYPTO_INCIDENT":
        return ("The next flow or liquidation print from the venue reporting it, plus a price series stamped with the same times.")
    if "FINANCING" in names:
        return ("%s's filing or press release with the terms: size, timing, price and any stated use of proceeds." % actor)
    if "POLICY_DATA" in names or "GUIDANCE" in names:
        return ("The docket entry, agency statement or %s filing that describes the action and any stated exposure." % actor)
    if content_type == "UPGRADE":
        return ("The activation block or epoch, or a client release confirming it went live.")
    if event["evidence_status"] == "UNVERIFIED_CLAIM":
        return ("A primary document, or a second outlet reporting the claim from its own reporting rather than a reprint.")
    if content_type == "OFFICIAL_ANNOUNCEMENT":
        return ("%s's own follow-up release or filing confirming terms, timing and financial effect." % actor)
    if event["relationship"] == "DIRECT":
        return ("%s's next statement, filing or dated release that names the figures behind this claim." % actor)
    return "A dated primary document naming the same figures, rather than another outlet repeating them."


ABBREVIATION_END = re.compile(r"(?:\b[A-Za-z]\.)+$")


def _clip(text: str, limit: int) -> tuple[str, bool]:
    """Cut on a sentence boundary, or a word boundary, and report that something was cut.

    Card rows used to be sliced at a fixed character count, which produced NEW FACT lines ending
    "targeting dozens of U.S." and "the cryptocur": an essential fact cut mid-sentence.
    """
    text = " ".join((text or "").split())
    if len(text) <= limit:
        return text, False
    head = text[:limit]
    parts = [part.strip() for part in re.split(r"(?<=[.!?])\s+", head) if part.strip()]
    # "U.S." ends with a period without ending a sentence, which used to let a row stop mid-claim and
    # still print without an ellipsis.
    if len(parts) > 1 and len(parts[0]) >= int(limit * 0.4) and not ABBREVIATION_END.search(parts[0]):
        return parts[0], True
    cut = head.rsplit(" ", 1)[0].rstrip(" ,;:—–-") if " " in head else head.rstrip(" ,;:—–-")
    return cut + "…", True


def research(event: dict, lead: dict, mechanisms_: list[dict]) -> dict:
    """The five research questions a card must answer, each built only from captured text."""
    # The NEW FACT row states the development's captured claim, whatever the update status says:
    # "no change since the last scan" is a status, not a fact, and never a NEW FACT row.
    summary_parts = sentences(lead["summary"])
    headline_parts = sentences(lead["headline"])
    candidate = (summary_parts or headline_parts or [lead["headline"]])[0]
    # A hedge that only the headline carries must survive onto the card: "reportedly" is the
    # difference between a claim and a finding, and the summary sentence is where it gets dropped.
    qualifier = REPORTED_QUALIFIER.search(headline_parts[0]) if headline_parts else None
    if qualifier and not REPORTED_QUALIFIER.search(candidate) and headline_parts:
        candidate = headline_parts[0]
    new_fact, clipped = _clip(candidate, 230)
    gaps = open_items(event, lead, mechanisms_)
    return {
        "new_fact": new_fact,
        "fact_clipped": clipped,
        "qualifier": " ".join(qualifier.group().split()) if qualifier else None,
        "affected": _clip(event["relationship_basis"], 200)[0],
        "mechanism": ("; ".join("%s — the capture says \"%s\"" % (entry["name"].title(), entry["evidence"])
                                for entry in mechanisms_[:3]) if mechanisms_ else
                      NOT_STATED + ": the captured text names no security, operational, revenue, cost, financing, "
                      "holdings, market-flow, policy or guidance line it would reach"),
        "materiality_gap": " ".join(gaps) if gaps else "Nothing further is missing from the capture itself.",
        "next_check": next_check(event, lead, mechanisms_),
        # Claim-level binding: the row a card shows is traceable to the record it was read out of.
        "new_fact_story_id": lead["story_id"],
        "mechanism_story_ids": [entry["story_id"] for entry in mechanisms_[:3]],
        "reference": "research-fields-v2",
    }


def materiality(event: dict, options_: dict) -> dict:
    """A transparent rank over six named criteria, so the reason travels with the card."""
    figures = event.get("figures") or []
    kind = event.get("change_kind") or "FIRST_CAPTURE"
    mechanisms_ = event.get("mechanisms") or []
    # A named mechanism plus any captured quantity is specific: an outage duration or a tanker count
    # carries consequence that a dollar figure alone would not have found.
    specific = bool([fact for fact in figures if fact["kind"] != "DATE"]) and bool(mechanisms_)
    outlets = event.get("outlets") or {}
    evidence_strong = event["evidence_status"] == "PRIMARY_SOURCE" or (
        outlets.get("independence_state") == "ESTABLISHED")
    age = event.get("age_minutes")
    weights = options_.get("rank_weights", RANK_WEIGHTS)
    new_fact_phrase = {"GUIDANCE_CHANGED": "new guidance figure", "FIGURE_ADDED": "new figure in the capture",
                       "NEW_DOCUMENT": "new primary document", "CLAIM_CORRECTED": "corrected claim",
                       "INCIDENT_RESOLVED": "incident stated as resolved",
                       "FIRST_CAPTURE": "development published inside the novelty window"}.get(kind, kind.replace("_", " ").lower())
    criteria = [
        ("NEW_FACT", "new factual development", event["development_state"] in {"NEW_DEVELOPMENT", "UPDATE"},
         new_fact_phrase if event["development_state"] in {"NEW_DEVELOPMENT", "UPDATE"}
         else "commentary or question, not a development"),
        ("WATCHLIST", "direct watchlist relevance", event["relationship"] == "DIRECT",
         "names " + ", ".join(event["symbols"][:2]) if event["symbols"] else event["relationship"].lower() + " only"),
        ("CONSEQUENCE", "specific consequence", specific,
         "quantified figure plus a named financial or operational line" if specific
         else "no quantified consequence in the capture"),
        ("EVIDENCE", "primary or corroborated evidence", evidence_strong,
         "company or official endpoint captured" if event["evidence_status"] == "PRIMARY_SOURCE" else
         ("%d captured outlets" % outlets.get("outlet_count", 0)) if evidence_strong else "single uncaptioned report"),
        ("FRESHNESS", "recent development", age is not None and age <= options_.get("fresh_rank_minutes", 720),
         "within the fresh window" if age is not None and age <= options_.get("fresh_rank_minutes", 720) else
         "older than the fresh window" if age is not None else "publication time unknown"),
        ("MOVED", "changed since the last brief", kind not in {"OUTLET_REPEAT", "WORDING_ONLY", "NO_MATERIAL_UPDATE"},
         kind.replace("_", " ").lower() if kind not in {"OUTLET_REPEAT", "WORDING_ONLY", "NO_MATERIAL_UPDATE"}
         else "no material change since the last brief"),
    ]
    met = [entry for entry in criteria if entry[2]]
    weights_ = {**RANK_WEIGHTS, **(options_.get("rank_weights") or {})}
    score = sum(weights_[entry[0]] for entry in met)
    return {"score": score, "criteria": [{"code": code, "label": label, "met": passed, "basis": basis}
                                         for code, label, passed, basis in criteria],
            "met": [entry[0] for entry in met],
            "reason": "Prioritised: " + ", ".join(entry[3] if entry[0] in {"NEW_FACT", "WATCHLIST", "EVIDENCE"} else entry[1].lower()
                                                  for entry in met) if met else "Prioritised on capture order only: no ranking criterion was met",
            "reference": "materiality-rank-v2"}


def _time_flags(published, earliest, observed, publisher_updated, record_change, now, source: dict) -> list[str]:
    """Timestamp facts a reviewer must see, kept separate from the values themselves.

    Dates reach us in different shapes: a feed that states only a day, a feed whose only date is an
    ``updated`` field, a publisher clock running slightly ahead. Each is honest to display once it is
    named, and impossible orderings must never be displayed as an age.
    """
    flags = []
    if published is None:
        flags.append("PUBLICATION_TIME_NOT_STATED")
    else:
        if published > now + timedelta(minutes=15):
            flags.append("PUBLICATION_IN_THE_FUTURE")
        if "updated" in (source.get("published_at_basis") or "").casefold():
            flags.append("PUBLICATION_TAKEN_FROM_FEED_UPDATED_FIELD")
        if (source.get("published_at_precision") or "") == "DATE_ONLY":
            flags.append("PUBLICATION_DATE_ONLY")
        if (source.get("published_at_timezone") or "NOT_STATED") != "STATED":
            flags.append("PUBLICATION_TIMEZONE_NOT_STATED")
    if earliest and observed and observed < earliest - timedelta(minutes=5):
        flags.append("OBSERVED_BEFORE_PUBLICATION")
    if publisher_updated and published and publisher_updated < published:
        flags.append("PUBLISHER_UPDATE_BEFORE_PUBLICATION")
    if record_change and published and record_change < published:
        flags.append("RECORD_UPDATE_BEFORE_PUBLICATION")
    return flags


def card_review(event: dict, lead: dict, pools: dict | None = None) -> dict:
    """Deterministic structural gate run before a card may reach a PNG or the source message.

    These checks prove that a card is internally consistent with its own capture. They cannot prove
    the news is true: a well-formed card built on a false report still passes, and only the captured
    source, not this gate, speaks for the claim. Quoted source wording is checked for traceability,
    not for the causal verbs the journalist chose; our own rows are checked for both.
    """
    from . import briefing
    pool = " ".join(capture_pool(lead).split())
    research_ = event.get("research") or {}
    reasons = []
    fact = research_.get("new_fact") or ""
    # A clipped row is allowed to stop short; an unmarked row must be the capture's own words.
    if fact and fact != "…":
        probe = fact[:-1] if fact.endswith("…") else fact
        if " ".join(probe.split()) not in pool:
            reasons.append("NEW_FACT_NOT_CAPTURED")
    incident = incident_evidence(event, lead)
    for key in ("materiality_gap", "next_check"):
        line = research_.get(key) or ""
        if re.search(r"\b(?:outage|disruption|status page|status-page|incident|resolved)\b", line, re.I) and not incident:
            reasons.append("CARD_%s_NOT_THIS_EVENT" % key.upper())
    # Every mechanism the card names must be traceable to the words that earned it, in the record it is
    # bound to; the NOT_STATED row is our own sentence and deliberately lists the lines it could not find.
    for entry in event.get("mechanisms") or []:
        evidence = (entry.get("evidence") or "").strip()
        if entry.get("story_id") not in event["story_ids"]:
            reasons.append("MECHANISM_STORY_NOT_IN_EVENT")
        origin = " ".join((pools or {}).get(entry.get("story_id"), pool).split()).casefold()
        if evidence and evidence.casefold() not in origin:
            reasons.append("MECHANISM_NOT_IN_CAPTURE")
    for line in (research_.get("next_check", ""), event.get("impact_explanation", "")):
        for sentence in re.split(r"(?<=[.!?])\s+", line or ""):
            if re.search(briefing.CAUSATION, sentence, re.I) and not re.search(briefing.CAUSATION_HEDGE, sentence, re.I):
                reasons.append("UNSUPPORTED_CAUSATION_CLAIM")
                break
    headline = event.get("headline") or ""
    alleged = re.search(r"\b(?:alleged|reportedly|claims?|suspected|purported|unconfirmed)\b", headline, re.I)
    if alleged and fact and not re.search(r"\b(?:alleged|reportedly|claims?|suspected|purported|unconfirmed|said|says|according to)\b",
                                          fact, re.I):
        reasons.append("QUALIFIER_LOST")
    tally = event.get("outlets") or {}
    if tally.get("reports_captured") != event["article_count"] or len(event["sources"]) != event["article_count"]:
        reasons.append("SOURCE_COUNT_MISMATCH")
    # The tag on screen and the note under it are read as one claim, so they are checked against each other.
    shown = re.search(r"\+(\d+) outlet", tally.get("tag") or "")
    if tally.get("outlets") and (int(shown.group(1)) + 1 if shown else 1) != tally.get("outlet_count"):
        reasons.append("OUTLET_TAG_MISMATCH")
    if event.get("newly_discovered") and event.get("development_state") == "NEW_DEVELOPMENT":
        reasons.append("NOVELTY_OVERCLAIMED")
    if event.get("change_kind") not in {None, "FIRST_CAPTURE", "NO_MATERIAL_UPDATE"} and event.get("update_status") == "NEW_EVENT":
        reasons.append("MATERIAL_CHANGE_WITHOUT_COMPARISON")
    # Only a publication stamp that cannot be true is a reason to withhold. Seeing a story minutes
    # before its own publish stamp, or a feed whose update stamp predates it, is ordinary clock and CMS
    # behaviour; those are disclosed on the card, because withholding on them silences real news.
    blocking = {"PUBLICATION_IN_THE_FUTURE"}
    for flag in event.get("time_flags") or []:
        if flag in blocking:
            reasons.append("IMPOSSIBLE_TIMESTAMP_ORDER")
        elif flag in {"PUBLICATION_DATE_ONLY", "PUBLICATION_TAKEN_FROM_FEED_UPDATED_FIELD",
                      "PUBLISHER_UPDATE_BEFORE_PUBLICATION", "OBSERVED_BEFORE_PUBLICATION",
                      "RECORD_UPDATE_BEFORE_PUBLICATION"}:
            reasons.append("IMPRECISE_PUBLICATION_TIME")
    return {"state": "WITHHELD" if set(reasons) - {"IMPRECISE_PUBLICATION_TIME"} else "PASS",
            "reasons": sorted(set(reasons)), "reference": "card-gate-v1"}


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
            "article_count": len(members), "facts_reference": FACTS_REFERENCE,
            "facts": sorted({fact for alert in members for fact in facts(alert)}),
            "source_names": sorted({alert["source_name"] for alert in members}),
            "primary_sources": sorted({alert["source_name"] for alert in members if alert["provenance"] == "PRIMARY_SOURCE"}),
            "correction": any(re.search(CORRECTION, capture_pool(alert), re.I) for alert in members),
            "guidance_change": any(re.search(GUIDANCE_CHANGE, capture_pool(alert), re.I) for alert in members),
            "resolved": any(re.search(RESOLVED, capture_pool(alert), re.I) for alert in members),
            "new_document": any(re.search(NEW_DOCUMENT, capture_pool(alert), re.I) for alert in members),
            "content_id": model.digest([lead["headline"], lead["summary"]]),
        }
        figures = []
        for alert in members:
            for fact in figure_facts(alert):
                if fact["value"] not in {seen["value"] for seen in figures}:
                    figures.append(fact)
        figures = figures[:8]
        tally = outlet_tally(members)
        snapshot["event_id"] = _stable_id(snapshot, known, index, options_)
        while any(other["event_id"] == snapshot["event_id"] for other in built):
            # A wire story and a social post about it can share wording while staying separate events.
            snapshot["event_id"] = model.digest(snapshot["event_id"] + snapshot["key"])[:16]
        previous = known.get(snapshot["event_id"])
        # The publication stamp is read from the member that carries the newest stated time, so its
        # basis, precision and zone always describe the value displayed rather than an arbitrary member.
        dated = [(time, alert) for alert in members if (time := _published(alert))]
        latest = max(dated, key=lambda pair: pair[0])[1] if dated else None
        newest = max(published) if published else None
        if previous is None:
            status, changes, kind, first_seen = ("NEW_EVENT", ["First scan carrying this development"],
                                                 "FIRST_CAPTURE", min(observed))
            record_change = min(observed)
        elif previous.get("content_id") == snapshot["content_id"] and (
                previous.get("facts_reference") != FACTS_REFERENCE
                or list(previous.get("facts") or []) == snapshot["facts"]):
            status, changes, kind = "UNCHANGED", ["No change in the captured claims or figures since the last scan"], "NO_MATERIAL_UPDATE"
            first_seen = model.timestamp(previous["first_seen_at"])
            record_change = model.timestamp(previous.get("record_changed_at") or previous["last_seen_at"])
        else:
            status, changes, kind = _changes(previous, snapshot, members)
            first_seen = model.timestamp(previous["first_seen_at"])
            record_change = model.timestamp(previous.get("record_changed_at") or previous["last_seen_at"])
        if status == "MEANINGFUL_UPDATE":
            record_change = now
        # Our record changing and the publisher updating are different facts. Only an explicit
        # publisher date counts as the second one; publication time is never used as its stand-in.
        stated = sorted({alert["publisher_updated_basis"] for alert in members if alert.get("publisher_updated_at")})
        publisher_updates = [model.timestamp(alert["publisher_updated_at"]) for alert in members
                             if alert.get("publisher_updated_at")]
        publisher_updated = max(publisher_updates) if publisher_updates else None
        # Discovery is about our collector; novelty is about the world. A capture published well
        # before this scan cannot be called a new development just because we had not seen it.
        late = previous is None and (newest is None or newest < now - timedelta(hours=options_["novelty_hours"]))
        discovery_basis = (
            "The capture states no publication time, so this scan cannot show the development was new"
            if previous is None and newest is None else
            "First scan carrying it, but it was published %s, outside the %dh novelty window"
            % (age_text({"published_at": model.iso(newest)}, now).lower().replace("published ", ""),
               options_["novelty_hours"]) if late else None)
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
            "change_kind": kind,
            "published_at": model.iso(newest) if newest else None,
            "earliest_published_at": model.iso(min(published)) if published else None,
            # An older capture stored before the stamp fields existed keeps its time and reports the
            # provenance as UNSPECIFIED; only a capture with no time at all may claim NOT_STATED.
            "published_at_basis": (latest or {}).get("published_at_basis") or ("SOURCE_UNSPECIFIED" if newest else "NOT_STATED"),
            "published_at_precision": (latest or {}).get("published_at_precision") if (latest or {}).get("published_at_precision")
                                      in {"MINUTE", "DATE_ONLY"} else ("UNSPECIFIED" if newest else "NOT_STATED"),
            "published_at_timezone": (latest or {}).get("published_at_timezone") or ("SOURCE_UNSPECIFIED" if newest else "NOT_STATED"),
            "publisher_updated_at": model.iso(publisher_updated) if publisher_updated else None,
            "publisher_updated_basis": "+".join(stated) if publisher_updated else "NOT_STATED",
            "event_time": None, "event_time_basis": "NOT_STATED_IN_CAPTURE",
            "first_observed_at": model.iso(first_seen), "last_update_at": model.iso(record_change),
            "record_changed_at": model.iso(record_change),
            "included_in_brief_at": model.iso(now) if display != "SUPPRESSED" else None,
            "time_flags": _time_flags(newest, min(published) if published else None, first_seen, publisher_updated,
                                       record_change, now, latest or {}),
            "generated_at": feed["generated_at"], "assessed_at": model.iso(now),
            "age_minutes": age_minutes, "fresh_window_minutes": fresh_window,
            "sources": [{"name": alert["source_name"], "publisher": alert.get("publisher") or alert["source_name"],
                         "url": alert["source_url"], "story_id": alert["story_id"],
                         "source_type": alert["source_type"], "published_at": alert["published_at"],
                         "provenance": alert["provenance"], "chain": alert.get("provenance_chain") or {},
                         "detail_state": model.briefing_copy(alert)["detail_state"]} for alert in members],
            "independent_confirmation": False,
            "confirmation_note": _unknown_note(evidence, members, figures, tally),
            "outlets": tally, "figures": figures,
            "limited_access": any(model.briefing_copy(alert)["detail_state"] in {"HEADLINE_ONLY", "SOCIAL_POST"} for alert in members),
            "kept_separate": entry["separations"], "grouping_reference": REFERENCE,
        }
        event["content_type"] = (lead.get("extraction") or {}).get("content_type") or "FACTUAL_NEWS"
        event["analysis_state"] = lead.get("analysis_state") or "NOT_ANALYSED"
        # Discovery is about our collector; novelty is about the world. A late capture is labelled
        # here so the state below can never call it a new development on collection evidence alone.
        event["newly_discovered"] = bool(late)
        if late:
            event["discovery_basis"] = discovery_basis
            event["discovery_note"] = ("First scan seeing this development, but the story itself is %s: newly discovered here, "
                                       "not newly happened." % age_text(event, now).lower())
        state, label, state_basis = development_state(event, lead)
        event["development_state"], event["reader_status"], event["status_basis"] = state, label, state_basis
        event["currency"] = currency_check(event, lead, now, options_)
        event["mechanisms"] = mechanisms(members)
        event["research"] = research(event, lead, event["mechanisms"])
        event["materiality"] = materiality(event, options_)
        event["card_review"] = card_review(event, lead, {alert["story_id"]: " ".join(capture_pool(alert).split())
                                                         for alert in members})
        if event["content_type"] == "OPINION" and status == "NEW_EVENT":
            event["what_changed"] = changes + ["Opinion/analysis published; a new argument is not a new factual development"]
        if state in {"COMMENTARY", "QUESTION"} and event["display_state"] in {"NEW_EVENT", "MEANINGFUL_UPDATE"}:
            # Newly collected is not newly happened: commentary and questions keep their capture
            # facts and their report entry, but they never take an alert card away from a development.
            event["display_state"] = "BACKGROUND"
            event["demoted_from"] = status
        event["selection_reason"] = selection_reason(event, now)
        built.append(event)
        # Keyed by event id: `built` is sorted before the history is written, so a positional pair would mis-align.
        snapshots[snapshot["event_id"]] = {key: (sorted(value) if isinstance(value, (set, frozenset)) else value)
                                           for key, value in snapshot.items()}
    built.sort(key=lambda item: (item["display_state"] == "SUPPRESSED", item["section"] == "social",
                                 -(item["materiality"] or {}).get("score", 0),
                                 0 if item["relationship"] == "DIRECT" else 1,
                                 0 if item["development_state"] in {"NEW_DEVELOPMENT", "UPDATE"} else 1,
                                 -(model.timestamp(item["published_at"]).timestamp() if item["published_at"] else 0),
                                 item["event_id"]))
    visible = [event for event in built if event["display_state"] != "SUPPRESSED"]
    withheld = [{"event_id": event["event_id"], "headline": event["headline"],
                 "story_ids": list(event["story_ids"]),
                 "reasons": (event["card_review"] or {}).get("reasons") or []}
                for event in built if not card_allowed(event)]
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
        "newly_discovered": sum(bool(event.get("newly_discovered")) for event in built),
        "cards_withheld": len(withheld),
        "unverified_claims": sum(event["evidence_status"] == "UNVERIFIED_CLAIM" for event in visible),
        "direct_watchlist": sum(event["relationship"] == "DIRECT" for event in visible),
        # Volume is not news. These two lines are the difference the reader is asking about: how many
        # developments actually happened versus how many articles merely arrived in this scan.
        "new_developments": sum(event["development_state"] == "NEW_DEVELOPMENT" and event["display_state"] != "SUPPRESSED"
                                for event in built),
        "material_updates": sum(event["change_kind"] in {"FIGURE_ADDED", "NEW_DOCUMENT", "CLAIM_CORRECTED",
                                                         "INCIDENT_RESOLVED", "GUIDANCE_CHANGED", "PRIMARY_SOURCE_ADDED"}
                                for event in built),
        "commentary_held_back": sum(event.get("demoted_from") is not None for event in built),
        "opinion_or_question": sum(event["development_state"] in {"COMMENTARY", "QUESTION"} for event in built),
        "outlet_repeats_only": sum(event["change_kind"] in {"OUTLET_REPEAT", "WORDING_ONLY"} for event in built),
    }
    block = {"schema_version": SCHEMA_VERSION, "reference": REFERENCE, "assessed_at": model.iso(now),
             "options": options_, "counts": counts, "summary_line": summary_line(counts),
             "withheld": withheld, "events": built}
    return block, _history(built, snapshots, known, now, options_)


def _history(built: list[dict], snapshots: dict, known: dict, now, options_: dict) -> dict:
    cutoff = now - timedelta(days=options_["history_days"])
    events = {}
    for event in built:
        snapshot = snapshots[event["event_id"]]
        events[event["event_id"]] = {
            "event_id": event["event_id"], "signature_key": snapshot["key"], "words": sorted(snapshot["words"])[:40],
            "headline": event["headline"], "first_seen_at": event["first_observed_at"], "last_seen_at": model.iso(now),
            "last_update_at": event["last_update_at"], "record_changed_at": event["record_changed_at"],
            "content_id": snapshot["content_id"], "facts": snapshot["facts"],
            "facts_reference": snapshot["facts_reference"], "change_kind": event["change_kind"],
            "development_state": event["development_state"],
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
    """The header counts developments, not articles, and names what was deliberately held back."""
    def plural(value, one, many):
        return "%d %s" % (value, one if value == 1 else many)
    parts = []
    if counts.get("new_developments", counts["new_events"]):
        parts.append(plural(counts.get("new_developments", counts["new_events"]), "new development", "new developments"))
    if counts.get("material_updates"):
        parts.append(plural(counts["material_updates"], "material update", "material updates"))
    if counts["unverified_claims"]:
        parts.append(plural(counts["unverified_claims"], "unverified claim", "unverified claims"))
    if counts["background"]:
        parts.append(plural(counts["background"], "older context item", "older context items"))
    if counts.get("commentary_held_back"):
        parts.append("%d opinion/question kept out of the cards" % counts["commentary_held_back"])
    if counts.get("outlet_repeats_only"):
        parts.append(plural(counts["outlet_repeats_only"], "reprint or wording change", "reprints or wording changes"))
    if counts["suppressed"]:
        parts.append("%d unchanged repeat%s suppressed" % (counts["suppressed"], "" if counts["suppressed"] == 1 else "s"))
    if counts.get("cards_withheld"):
        # The gate is a claim about our own evidence, never about the news being false; the header says so.
        parts.append("%d card%s withheld by the evidence gate" % (
            counts["cards_withheld"], "" if counts["cards_withheld"] == 1 else "s"))
    return " · ".join(parts) or "No new developments in this scan"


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


def card_allowed(event: dict) -> bool:
    """A gated event keeps its history and report entry but never reaches a PNG or a link card."""

    return (event.get("card_review") or {}).get("state") != "WITHHELD"


def display_events(feed: dict, limits: dict | None = None) -> list[dict]:
    """The carded events, in rank order: material developments first, labelled background after."""
    block = feed.get("events") or {}
    options_ = block.get("options") or options({})
    events = block.get("events", [])
    maximum = (limits or {}).get("events", options_["max_cards"])
    background = (limits or {}).get("background", options_["background_cards"])
    quiet = {"COMMENTARY", "QUESTION"}
    live = [event for event in events if event["display_state"] in {"NEW_EVENT", "MEANINGFUL_UPDATE"}
            and event.get("development_state", "NEW_DEVELOPMENT") not in quiet and card_allowed(event)]
    # An argument or an open question earns a labelled digest row, never a card face — including
    # when its own age already reads BACKGROUND, which is otherwise a promotable state.
    older = [event for event in events if event["display_state"] == "BACKGROUND"
             and event.get("development_state", "NEW_DEVELOPMENT") not in quiet and card_allowed(event)]
    chosen = live[:maximum]
    if len(chosen) < maximum and older:
        chosen.extend(older[:max(0, min(background, maximum - len(chosen)))])
    return chosen


def cards(feed: dict, limits: dict | None = None) -> list[dict]:
    """The one card selection that both the images and the Telegram link messages read from.

    Previously the images could come from an agent briefing's themes while the text message listed
    ``display_events`` independently, so the identifiers on screen matched nothing in the links.
    Every card now carries a stable anchor, and every link is emitted under the card it belongs to.
    """
    listed = (feed.get("events") or {}).get("events") or []
    by_story = {story: event for event in listed for story in event["story_ids"]}
    all_events = {event["event_id"]: event for event in listed}
    if "briefing" in feed:
        from .briefing import item_section, story_ids
        alerts = {alert["story_id"]: alert for alert in feed.get("alerts", [])}
        # The same order the sheet draws, so C1 on screen is C1 in the links message.
        order = [(1 if item_section(item, alerts) == "social" else 0,
                  0 if item.get("priority") == "LEAD" else 1, index)
                 for index, item in enumerate(feed["briefing"]["items"])]
        entries = []
        for index in sorted(range(len(feed["briefing"]["items"])), key=lambda i: order[i]):
            item = feed["briefing"]["items"][index]
            ids = list(dict.fromkeys(story_ids(item)))
            event_ids = list(dict.fromkeys(by_story[key]["event_id"] for key in ids if key in by_story))
            # The gate binds the sheet and the links message: a theme keeps the events that passed and
            # loses the ones that did not, and only disappears when nothing it rests on survives.
            survivors = [key for key in event_ids if card_allowed(all_events[key])]
            if event_ids and not survivors:
                continue
            entries.append({"ids": ids, "event_ids": survivors, "title": item["title"],
                            "social": any(by_story[key]["section"] == "social" for key in ids if key in by_story)})
    else:
        entries = [{"ids": [event["lead_story_id"]], "event_ids": [event["event_id"]], "title": event["headline"],
                    "social": event["section"] == "social"} for event in display_events(feed, limits)]
    out = []
    for index, entry in enumerate(entries, 1):
        anchor = (entry["event_ids"][0][:8].upper() if entry["event_ids"]
                  else model.digest(entry["ids"])[:8].upper())
        out.append({"card_id": "C%d" % index, "anchor": anchor, "event_ids": entry["event_ids"],
                    "story_ids": entry["ids"], "lead_story_id": entry["ids"][0] if entry["ids"] else None,
                    "title": entry["title"], "social": entry["social"],
                    "materiality": (by_story.get(entry["ids"][0], {}).get("materiality") or {}).get("score")
                                   if entry["ids"] else None,
                    "reference": "card-selection-v1"})
    return out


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


def _stamp(value, precision: str = "MINUTE") -> str:
    """Name the moment and, when the source only stated a day, say so instead of inventing a minute."""
    if not value:
        return "NOT STATED"
    local = model.timestamp(value).astimezone(model.SGT)
    return local.strftime("%d %b %H:%M SGT") if precision != "DATE_ONLY" else local.strftime("%d %b (date only)")


def timestamps_line(event: dict) -> str:
    """Every time a card rests on, each one named, because they answer different questions.

    Our record changing and the publisher updating stay separate clauses; a publisher update nobody
    stated prints as NOT STATED rather than quietly borrowing the publication time.
    """
    return ("PUBLISHED %s · FIRST CAPTURED %s · OUR RECORD UPDATED %s · PUBLISHER UPDATE %s"
            % (_stamp(event.get("published_at"), event.get("published_at_precision") or "MINUTE"),
               _stamp(event.get("first_observed_at")), _stamp(event.get("last_update_at")),
               _stamp(event.get("publisher_updated_at"))))


def _links_block(card: dict, by_id: dict, now) -> str:
    lines = ["[%s · %s] %s" % (card["card_id"], card["anchor"],
                               (by_id[card["event_ids"][0]]["headline"] if card["event_ids"] else card["title"])[:180])]
    for event in (by_id[key] for key in card["event_ids"]):
        lines.append("   %s | %s | %s | %s" % (event["reader_status"], event["evidence_status"].replace("_", " ").title(),
                                              event["relationship"], age_text(event, now)))
        lines.append("   " + timestamps_line(event))
        if event.get("newly_discovered"):
            lines.append("   " + event.get("discovery_note", "Newly discovered here, not newly happened."))
        if event.get("currency", {}) and event["currency"]["state"] == "STALE_CURRENT_CLAIM":
            lines.append("   CAUTION: " + event["currency"]["note"])
        if event.get("what_changed"):
            lines.append("   Changed: " + "; ".join(event["what_changed"])[:280])
        outlets = event.get("outlets") or {}
        lines.append("   Outlets: %d (%s) · origin %s" % (
            outlets.get("outlet_count", 0), ", ".join(outlets.get("outlets", [])[:3]),
            ("stated as " + ", ".join(outlets.get("origins", []))) if outlets.get("origin_state") == "STATED"
            else "not stated in the capture" if outlets.get("origin_state") == "NOT_STATED"
            else "stated for some captures only"))
        lines.append("   " + event["confirmation_note"])
        for source in event["sources"]:
            chain = source.get("chain") or {}
            trail = " · collected from %s" % chain.get("collected_from", source["name"]) if chain.get("collected_from") else ""
            stamp = _stamp(source["published_at"]) if source.get("published_at") else "publication time unknown"
            lines.append("   - %s (%s)%s: %s" % (source.get("publisher") or source["name"], stamp,
                                                 trail, source["url"] or "no link captured"))
    return "\n".join(lines)


def links_messages(feed: dict, cards_: list[dict], now, limit: int = 3900) -> list[str]:
    """Clickable source links split at card boundaries, because an image cannot carry a link.

    The cards and this text are built from one selection, so every identifier on screen appears here
    with the same anchor. Messages pack below the Telegram text limit and continue with a labelled
    header instead of truncating anything away.
    """
    by_id = {event["event_id"]: event for event in (feed.get("events") or {}).get("events", [])}
    header = ("Market Catalyst Radar — sources for the cards above\n"
              + model.direction_read(feed)["text"] + "\n"
              "Information only, not investment advice. Each link is the captured publisher page.")
    if not cards_:
        return []
    blocks = [_links_block(card, by_id, now) for card in cards_]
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


def links_message(feed: dict, cards_: list[dict], now) -> str:
    """Single-text form kept for inspection and tests; publishing uses links_messages."""
    return "\n\n".join(links_messages(feed, cards_, now))
