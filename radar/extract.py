"""Deterministic content-type classification and fact extraction from captured text.

The content type describes what kind of capture this is (a filing, a release, an opinion …) and
stays separate from the event layer's update status: a newly published opinion is not a new
factual event. Facts copy exact passages from the captured text; a value that is not stated
stays missing and is never estimated, and a prior reading is never labelled consensus.
"""
from __future__ import annotations

import re

REFERENCE = "fact-extraction-v1"
CONTENT_TYPES = ("ECONOMIC_RELEASE", "EARNINGS_FILING", "OFFICIAL_ANNOUNCEMENT", "OPINION",
                 "RETROSPECTIVE", "UNVERIFIED_CLAIM", "CRYPTO_INCIDENT", "UPGRADE", "FACTUAL_NEWS")
NOTE = ("Deterministic passage extraction from captured text; unstated values stay missing and "
        "no detail is ever generated from a headline alone.")

ECONOMIC_SOURCES = {"fed", "bea", "boe", "fdic", "bls_jobs", "bls_latest", "bls_cpi", "bls_ppi"}
CRYPTO_SYMBOLS = {"BTC", "ETH", "COIN"}
PERIODIC_FORMS = {"10-Q", "10-K", "10-Q/A", "10-K/A"}

MONTHS = r"(?:January|February|March|April|May|June|July|August|September|October|November|December)"
MONEY = r"(?:US)?\$[\d][\d,]*(?:\.\d+)?\s?(?:billion|million|trillion|bn|mn)?"
PCT = r"\d+(?:\.\d+)?%"
FIGURE = r"(?:" + MONEY + r"|" + PCT + r")"
PERIOD = (r"\b(?:Q[1-4](?:\s?FY?\s?\d{2,4})?|(?:first|second|third|fourth)(?:[- ]quarter)?(?: of| in)?(?: fiscal)?(?: year)? ?\d{0,4}"
          r"|fiscal (?:year|quarter) ?\d{0,4}|the (?:three|six|nine|twelve) months ended[^.;]{0,40})\b")
EARNINGS_PATTERN = (r"\b(?:Q[1-4]\s?(?:FY)?\d{2,4}?\s?(?:earnings|results|revenue)|quarterly (?:earnings|results)"
                    r"|reports? (?:first|second|third|fourth)[ -]quarter|(?:full.year|annual) (?:earnings|results)|files? (?:a )?10-[QK])\b")
ECONOMIC_PATTERN = (r"\b(?:CPI|PPI|PCE|GDP|nonfarm payrolls?|payrolls? report|unemployment rate|consumer prices?"
                    r"|producer prices?|retail sales|jobless claims|FOMC|rate (?:decision|hike|cut)|employment situation)\b")
UPGRADE_PATTERN = r"\b(?:hard fork|network upgrade|protocol upgrade|EIP-\d+|BIP-\d+|fork activation|mainnet (?:launch|activation)|goes? live)\b"
INCIDENT_PATTERN = r"\b(?:exploit\w*|hack\w*|breach\w*|stolen|theft|outage|incident|vulnerabilit\w+|de-?peg\w*|attack\w*|drained)\b"
RETRO_PATTERN = r"\b(?:last (?:week|month|year)|earlier this (?:year|month|week)|recap\b|what happened|looking back|in hindsight|year in review)\b"
ATTRIBUTION = r"\b(?:analysts?|economists?|consensus|estimates?|estimated|expected|forecasts?|polled|surveyed|survey|LSEG|FactSet|Refinitiv)\b"
PRIOR = r"\b(?:previous|prior|revised|revision|up from|down from|earlier (?:reading|estimate)|compared with|a month (?:ago|earlier)|from a year (?:ago|earlier)|was)\b"


def classify(alert: dict) -> tuple[str, str]:
    headline = alert["headline"]
    form = alert.get("filing_form")
    if alert["provenance"] == "SOCIAL_RUMOUR":
        return "UNVERIFIED_CLAIM", "Social-channel post; the carrier is not a verified publisher"
    if form:
        if form in PERIODIC_FORMS:
            return "EARNINGS_FILING", "SEC Form %s is a periodic financial report filed by the company" % form
        if "2.02" in (alert.get("filing_items") or ""):
            return "EARNINGS_FILING", "SEC 8-K Item 2.02 is a results-of-operations disclosure"
        return "OFFICIAL_ANNOUNCEMENT", "SEC Form %s filed with the SEC by the company itself" % form
    if alert["source_id"] in ECONOMIC_SOURCES:
        return "ECONOMIC_RELEASE", "%s is an official statistical or policy publisher" % alert["source_name"]
    if (alert.get("selection") or {}).get("kind") == "COMMENTARY":
        return "OPINION", "Capture matched the commentary patterns; an argument is not a completed event"
    if re.search(UPGRADE_PATTERN, headline, re.I):
        return "UPGRADE", "Headline describes a protocol/network upgrade step"
    if re.search(INCIDENT_PATTERN, headline, re.I):
        if set(alert["symbols"]) & CRYPTO_SYMBOLS or re.search(r"\b(?:crypto|token|blockchain|onchain|on-chain|wallet|DeFi|ethereum|bitcoin)\b", headline, re.I):
            return "CRYPTO_INCIDENT", "Headline describes an incident affecting a crypto project or venue"
        return "FACTUAL_NEWS", "Headline describes an incident or security event outside the crypto watchlist scope"
    if re.search(RETRO_PATTERN, headline, re.I):
        return "RETROSPECTIVE", "Headline looks back at earlier developments rather than reporting a new one"
    if re.search(EARNINGS_PATTERN, headline, re.I):
        return "EARNINGS_FILING", "Headline reports periodic results"
    if re.search(ECONOMIC_PATTERN, headline, re.I):
        return "ECONOMIC_RELEASE", "Headline names an economic indicator release"
    if alert["provenance"] == "PRIMARY_SOURCE":
        return "OFFICIAL_ANNOUNCEMENT", "Company or official published endpoint"
    return "FACTUAL_NEWS", "Reported news with no more specific type marker"


def _sentences(text: str) -> list[str]:
    return [part.strip() for part in re.split(r"(?<=[.!?])\s+", text) if part.strip()]


def _fact(field: str, pattern: str, text: str, *, cap: int = 200) -> dict | None:
    match = re.search(pattern, text, re.I)
    if not match:
        return None
    passage = next((sentence for sentence in _sentences(text) if match.group() in sentence), match.group())
    return {"field": field, "value": " ".join(match.group().split())[:cap], "passage": passage[:600]}


def _estimate_facts(text: str) -> list[dict]:
    """Consensus only when an estimate is attributed in the same captured sentence; priors stay priors."""
    facts = []
    for sentence in _sentences(text):
        figure = re.search(FIGURE, sentence)
        if not figure:
            continue
        if re.search(PRIOR, sentence, re.I):
            field = "previous_or_revised_value"
        elif re.search(ATTRIBUTION, sentence, re.I):
            field = "attributed_estimate"
        else:
            continue
        facts.append({"field": field, "value": figure.group(), "passage": sentence[:600]})
        if len(facts) >= 3:
            break
    return facts


def _earnings(alert: dict, text: str) -> list[dict]:
    facts = [_fact("reporting_period", PERIOD, text),
             _fact("reported_figure", r"\b(?:revenue|net revenue|net sales|sales|net income|operating income|adjusted (?:revenue|income|EPS)|earnings per share|EPS)\b[^.;]{0,80}?" + FIGURE, text, cap=160),
             _fact("accounting_basis", r"\b(?:non-GAAP|GAAP|unaudited|IFRS)\b", text, cap=40),
             _fact("guidance_statement", r"\b(?:guidance|outlook|expects?|anticipates?|forecasts?)\b[^.;]{0,140}", text, cap=160),
             _fact("management_statement", r"\b(?:said the (?:company|CEO|CFO)|CEO|CFO|chief (?:executive|financial) (?:officer|director))\b[^.;]{0,140}", text, cap=160)]
    return [fact for fact in facts if fact] + _estimate_facts(text)


def _economic(alert: dict, text: str) -> list[dict]:
    facts = [_fact("indicator", ECONOMIC_PATTERN, text, cap=60),
             _fact("reference_period", r"\b(?:in|for|during|over) " + MONTHS + r"(?: \d{4})?\b|\b(?:first|second|third|fourth) quarter(?: of \d{4})?\b|\bin " + MONTHS + r"\b", text, cap=60),
             _fact("reported_figure", r"\b[^.;]{0,80}?" + FIGURE, text, cap=120),
             _fact("change_basis", r"\b(?:month-over-month|month over month|over the (?:12|twelve) months|year-over-year|year over year|annual(?:ised|ized) rate|from a month (?:ago|earlier)|from a year (?:ago|earlier)|seasonally adjusted annual rate)\b", text, cap=80),
             _fact("seasonal_adjustment", r"\b(?:seasonally adjusted|not seasonally adjusted)\b", text, cap=40)]
    return [fact for fact in facts if fact] + _estimate_facts(text)


def _announcement(alert: dict, text: str) -> list[dict]:
    facts = [_fact("amount", MONEY, text, cap=80),
             _fact("timing", r"\b(?:by (?:the end of )?(?:\d{4}|Q[1-4])|in (?:\d{4}|" + MONTHS + r")|next (?:year|quarter|month))\b", text, cap=80),
             _fact("condition", r"\b(?:subject to|pending|conditional(?: on)?|regulatory approval|shareholder approval|expected to close|if approved|antitrust)\b[^.;]{0,100}", text, cap=140)]
    status = None
    for value, pattern in (("COMPLETED", r"\b(?:complet\w+|clos\w+|finaliz\w+|acquir\w+|launch\w+|delivered)\b"),
                           ("AGREED", r"\b(?:agrees?d? (?:to )?|signed|signs?|to acquire|deal reached|contract awarded)\b"),
                           ("PROPOSED", r"\b(?:propos\w+|plans? to|seeks?|seeking|considering|negotiat\w+|explor\w+|in talks)\b")):
        match = re.search(pattern, alert["headline"], re.I) or re.search(pattern, text, re.I)
        if match:
            passage = next((sentence for sentence in _sentences(text) if match.group() in sentence), match.group())
            status = {"field": "commitment_status", "value": value, "passage": passage[:600]}
            break
    first = _sentences(text)
    if first:
        facts.append({"field": "action_statement", "value": first[0][:160], "passage": first[0][:600]})
    return [fact for fact in facts if fact] + ([status] if status else [])


def _incident(alert: dict, text: str) -> list[dict]:
    facts = [_fact("reported_impact", r"\b[^.;]{0,60}?" + FIGURE + r"[^.;]{0,40}", text, cap=160),
             _fact("mitigation", r"\b(?:paused?|frozen|froze|halted|halt\w*|patch\w*|recover\w*|blacklist\w*|reimburse\w*|upgrade[d]?|fix(?:ed|ing)?)\b[^.;]{0,100}", text, cap=140),
             _fact("unresolved", r"\b(?:unclear|unknown|investigat\w+|not yet|ongoing|looking into)\b[^.;]{0,100}", text, cap=140)]
    confirmed = re.search(r"\b(?:confirmed|we can confirm|official statement|verified)\b", text, re.I)
    if confirmed:
        passage = next((sentence for sentence in _sentences(text) if confirmed.group() in sentence), confirmed.group())
        facts.append({"field": "confirmation_status", "value": "CONFIRMED_BY_CAPTURED_STATEMENT", "passage": passage[:600]})
    else:
        facts.append({"field": "confirmation_status", "value": "REPORTED_NOT_CONFIRMED",
                      "passage": (_sentences(text) or [alert["headline"]])[0][:600]})
    return [fact for fact in facts if fact]


def _upgrade(alert: dict, text: str) -> list[dict]:
    stage = None
    for value, pattern in (("ACTIVATED", r"\b(?:activated|went into effect|is live|now live|activated at epoch)\b"),
                           ("DEPLOYED", r"\b(?:deployed|released|rolled out|shipped|implemented)\b"),
                           ("APPROVED", r"\b(?:approved|passed|ratified|accepted|signalled|signaled)\b"),
                           ("PROPOSED", r"\b(?:propos\w+|draft|EIP-\d+|BIP-\d+|consideration|discussion)\b")):
        match = re.search(pattern, alert["headline"], re.I) or re.search(pattern, text, re.I)
        if match:
            passage = next((sentence for sentence in _sentences(text) if match.group() in sentence), match.group())
            stage = {"field": "upgrade_stage", "value": value, "passage": passage[:600]}
            break
    facts = [stage,
             _fact("scheduled_date", r"\b(?:on )?" + MONTHS + r" \d{1,2}(?:, \d{4})?\b|\bQ[1-4] \d{4}\b|\bepoch \d+\b|\bin " + MONTHS + r"(?: \d{4})?\b", text, cap=60),
             _fact("dependency", r"\b(?:depends on|requires|after the|following the|once the|prerequisite)\b[^.;]{0,120}", text, cap=160)]
    return [fact for fact in facts if fact]


def _opinion(alert: dict, text: str) -> list[dict]:
    sentences = _sentences(text)
    facts = []
    if sentences:
        facts.append({"field": "argument", "value": sentences[0][:160], "passage": sentences[0][:600]})
    evidence = next((sentence for sentence in sentences[1:] if re.search(FIGURE + r"|“|\"|said", sentence)), None)
    if evidence:
        facts.append({"field": "supporting_evidence", "value": evidence[:160], "passage": evidence[:600]})
    assumption = next((sentence for sentence in sentences if re.search(r"\b(?:if|assumes?|assuming|could|may|might|should|hinges on)\b", sentence, re.I)), None)
    if assumption:
        facts.append({"field": "stated_assumption", "value": assumption[:160], "passage": assumption[:600]})
    return facts


def _plain(alert: dict, text: str) -> list[dict]:
    sentences = _sentences(text)
    facts = [_fact("reported_figure", r"\b[^.;]{0,60}?" + FIGURE + r"[^.;]{0,40}", text, cap=160)]
    if sentences:
        facts.append({"field": "lead_statement", "value": sentences[0][:160], "passage": sentences[0][:600]})
    return [fact for fact in facts if fact]


FACT_RULES = {
    "EARNINGS_FILING": _earnings,
    "ECONOMIC_RELEASE": _economic,
    "OFFICIAL_ANNOUNCEMENT": _announcement,
    "CRYPTO_INCIDENT": _incident,
    "UPGRADE": _upgrade,
    "OPINION": _opinion,
    "RETROSPECTIVE": _plain,
    "UNVERIFIED_CLAIM": _plain,
    "FACTUAL_NEWS": _plain,
}


def annotate(alert: dict) -> dict:
    content = alert.get("content") or {}
    text = "\n".join(filter(None, (alert["headline"], alert["summary"], alert["full_text"], content.get("article_excerpt"))))
    content_type, basis = classify(alert)
    alert["extraction"] = {"content_type": content_type, "content_type_basis": basis,
                           "facts": FACT_RULES[content_type](alert, text)[:8],
                           "reference": REFERENCE, "note": NOTE}
    return alert["extraction"]


def annotate_all(alerts: list[dict]) -> dict:
    types = dict.fromkeys(CONTENT_TYPES, 0)
    for alert in alerts:
        types[annotate(alert)["content_type"]] += 1
    return types
