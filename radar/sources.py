from __future__ import annotations

import copy
import re
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlsplit

from .model import NON_FAILING_SOURCE_STATES, assess_freshness, digest, iso, safe_url, select_alerts, timestamp, validate_feed
from . import events
from .net import tls_context
from .storage import atomic_write, read_json, write_json


@dataclass(frozen=True)
class Source:
    id: str
    name: str
    url: str
    kind: str
    parser: str = "rss"
    scope: str = "SYMBOL_OR_UNKNOWN"
    tier: str = ""
    owner: str = ""
    window_limited: str = "Feed exposes only its most recent items; older releases are not retrievable here."


CREDIBILITY_TIERS = {
    "WIRE": "Named newsroom or official publisher with editorial accountability.",
    "AGGREGATOR": "Fast republication channel; attribution and independence not established.",
    "RUMOR": "Unverified participant posts; treat as claims, not facts.",
}


SOURCES = {source.id: source for source in (
    Source("fed", "Federal Reserve", "https://www.federalreserve.gov/feeds/press_all.xml", "PRIMARY", scope="MARKET_WIDE", tier="WIRE"),
    Source("bea", "Bureau of Economic Analysis", "https://apps.bea.gov/rss/rss.xml", "PRIMARY", scope="MARKET_WIDE", tier="WIRE"),
    Source("bls_jobs", "Bureau of Labor Statistics / employment", "https://www.bls.gov/feed/empsit.rss", "PRIMARY", scope="MARKET_WIDE", tier="WIRE"),
    Source("yahoo_finance", "Yahoo Finance RSS", "https://feeds.finance.yahoo.com/rss/2.0/headline?s=NVDA,TSLA,AAPL,MSFT,AMZN,META,AMD,GOOGL,SPY,QQQ,AVGO,TSM,COIN&region=US&lang=en-US", "NEWS", tier="WIRE"),
    Source("cnbc", "CNBC / top news", "https://www.cnbc.com/id/100003114/device/rss/rss.html", "NEWS", tier="WIRE"),
    Source("bbc_business", "BBC Business", "https://feeds.bbci.co.uk/news/business/rss.xml", "NEWS", tier="WIRE"),
    Source("guardian_business", "Guardian / US business", "https://www.theguardian.com/us/business/rss", "NEWS", tier="WIRE"),
    Source("coindesk", "CoinDesk", "https://www.coindesk.com/arc/outboundfeeds/rss/", "NEWS", tier="WIRE"),
    Source("cointelegraph", "Cointelegraph", "https://cointelegraph.com/rss", "NEWS", tier="WIRE"),
    Source("decrypt", "Decrypt", "https://decrypt.co/feed", "NEWS", tier="WIRE"),
    Source("boe", "Bank of England", "https://www.bankofengland.co.uk/rss/news", "PRIMARY", scope="MARKET_WIDE", tier="WIRE"),
    Source("fdic", "FDIC / official press releases", "https://public.govdelivery.com/topics/USFDIC_26/feed.rss", "PRIMARY", tier="WIRE"),
    Source("bls_latest", "Bureau of Labor Statistics / latest releases", "https://www.bls.gov/feed/bls_latest.rss", "PRIMARY", scope="MARKET_WIDE", tier="WIRE"),
    Source("bls_cpi", "Bureau of Labor Statistics / consumer prices (CPI)", "https://www.bls.gov/feed/cpi.rss", "PRIMARY", scope="MARKET_WIDE", tier="WIRE"),
    Source("bls_ppi", "Bureau of Labor Statistics / producer prices (PPI)", "https://www.bls.gov/feed/ppi.rss", "PRIMARY", scope="MARKET_WIDE", tier="WIRE"),
    Source("nvidia_newsroom", "NVIDIA newsroom (company-published)", "https://nvidianews.nvidia.com/rss.xml", "PRIMARY", tier="WIRE", owner="NVDA"),
    Source("apple_newsroom", "Apple Newsroom (company-published)", "https://www.apple.com/newsroom/rss-feed.rss", "PRIMARY", tier="WIRE", owner="AAPL"),
    Source("tesla_ir", "Tesla investor relations (company-published)", "https://ir.tesla.com/rss.xml", "PRIMARY", tier="WIRE", owner="TSLA"),
    Source("amazon_news", "Amazon news (company-published)", "https://www.aboutamazon.com/rss/feed.rss", "PRIMARY", tier="WIRE", owner="AMZN"),
    Source("meta_newsroom", "Meta Newsroom (company-published)", "https://about.fb.com/news/feed/", "PRIMARY", tier="WIRE", owner="META"),
    Source("google_blog", "Google/Alphabet blog", "https://blog.google/feed/", "NEWS", tier="WIRE", owner="GOOGL"),
    Source("coinbase_blog", "Coinbase blog", "https://blog.coinbase.com/feed", "NEWS", tier="WIRE", owner="COIN"),
    Source("telegram_walter", "Telegram @WalterBloomberg", "https://t.me/s/WalterBloomberg", "SOCIAL", "telegram", tier="AGGREGATOR"),
    Source("telegram_watcherguru", "Telegram @watcherguru", "https://t.me/s/watcherguru", "SOCIAL", "telegram", tier="AGGREGATOR"),
    Source("telegram_financialjuice", "Telegram @FinancialJuice", "https://t.me/s/FinancialJuice", "SOCIAL", "telegram", tier="AGGREGATOR"),
    Source("telegram_livesquaw", "Telegram @livesquaw", "https://t.me/s/livesquaw", "SOCIAL", "telegram", tier="AGGREGATOR"),
)}
DISABLED = {
    "sec_edgar": "Disabled: measured 2026-12-13 from this machine and from the cloud sandbox, every public EDGAR endpoint "
                 "(browse-edgar, data.sec.gov, efts.sec.gov full-text search) returned HTTP 403 from Server: AkamaiGHost with an identical "
                 "4818-byte HTML body even when the SEC-required identifying User-Agent was sent. That is an edge/network block, not a "
                 "missing API key, so no SEC filing coverage is claimed and no access route is bypassed.",
    "x": "Disabled: no authorized X API access configured; no scraping or paid subscription added.",
    "reddit": "Disabled: no authorized Reddit data interface configured.",
    "stocktwits": "Disabled: no supported authenticated data interface configured.",
    "paid_wires": "Disabled: no direct Reuters/Bloomberg licensed feed; reposts are not wire access.",
}
ALIASES = {
    "NVDA": ("nvidia",), "TSLA": ("tesla",), "AAPL": ("apple",), "MSFT": ("microsoft",),
    "AMZN": ("amazon",), "META": ("meta platforms", "facebook"), "AMD": ("advanced micro devices",),
    "GOOGL": ("alphabet", "google"), "SPY": ("spdr s&p 500",), "QQQ": ("invesco qqq",),
    "BTC": ("bitcoin",), "ETH": ("ethereum",), "AVGO": ("broadcom",), "TSM": ("tsmc",),
    "COIN": ("coinbase",),
}
TOPIC_EXPOSURE = (
    ("china_tech_friction",
     r"\b(?:china|chinese|beijing)\b[^.;]{0,90}\b(?:us|u\.s\.|united states|washington|america|american|export|chip|chips|semiconductor|tech|tariff|tariffs|sanction|restrictions?|bills?)\b"
     r"|\b(?:us|u\.s\.|export controls?|chip|chips|semiconductor|tech|tariff|tariffs|sanctions?|restrictions?)\b[^.;]{0,90}\b(?:china|chinese|beijing)\b",
     ("NVDA", "AMD"),
     "The story is about US-China technology friction, not about this company. These watchlist names are recorded as possible "
     "indirect exposure because they sell into the affected supply chain; the capture does not name them."),
)
EXPOSURE_REFERENCE = "topic-exposure-v1"
MAX_BYTES = 3_000_000


class SourceError(ValueError):
    pass


class OriginDenied(SourceError):
    """The publisher's own edge policy answered "deny" to this network.

    Recorded as a coverage boundary rather than a scan failure, and only when the response
    labels itself as a mitigation: no retry, no alternate header, no proxy and no alternate
    route is ever attempted here.
    """

    def __init__(self, code: int, marker: str):
        super().__init__("HTTP_%d_ORIGIN_DENIAL" % code)
        self.code = code
        self.marker = marker


# Only an origin that names its own block qualifies. A bare 403 stays an ordinary failure,
# because an unlabelled refusal is not evidence about network reputation.
DENIAL_MARKER = "x-vercel-mitigated"


class AllowedRedirect(urllib.request.HTTPRedirectHandler):
    def __init__(self, host: str):
        self.host = host

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        parts = urlsplit(newurl)
        if parts.scheme != "https" or parts.hostname != self.host or parts.username:
            raise SourceError("REDIRECT_OUTSIDE_REGISTERED_HOST")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def fetch(source: Source) -> bytes:
    if SOURCES.get(source.id) != source:
        raise SourceError("UNREGISTERED_SOURCE")
    opener = urllib.request.build_opener(AllowedRedirect(urlsplit(source.url).hostname), urllib.request.HTTPSHandler(context=tls_context()))
    # The UA+Accept pair is load-bearing: bls.gov's Akamai edge answers 403 to the bare "CatalystRadar/1.0"
    # agent but 200 to this exact request, measured 2026-12-14 from this machine and from the cloud sandbox.
    request = urllib.request.Request(source.url, headers={"User-Agent": "CatalystRadar/1.0 (information-only public-feed reader)", "Accept": "application/rss+xml, application/atom+xml, text/html, application/xml;q=0.9"})
    try:
        with opener.open(request, timeout=15) as response:
            payload = response.read(MAX_BYTES + 1)
    except urllib.error.HTTPError as error:
        marker = error.headers.get(DENIAL_MARKER) if error.headers else None
        if error.code in (403, 429) and marker:
            raise OriginDenied(error.code, marker)
        raise
    if len(payload) > MAX_BYTES:
        raise SourceError("SOURCE_RESPONSE_TOO_LARGE")
    return payload


class PlainText(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.hidden = 0

    def handle_starttag(self, tag, attrs):
        tag = tag.rsplit(":", 1)[-1]
        if tag in {"script", "style"}:
            self.hidden += 1
        if tag in {"br", "p", "div", "li", "section", "article", "tr", "td", "th", "h1", "h2", "h3"}:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        tag = tag.rsplit(":", 1)[-1]
        if tag in {"script", "style"}:
            self.hidden = max(0, self.hidden - 1)
        if tag in {"p", "div", "li", "section", "article", "tr", "h1", "h2", "h3"}:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def plain(value: str) -> str:
    parser = PlainText()
    parser.feed(value)
    return " ".join("".join(parser.parts).split())


def parse_date(value: str | None) -> str | None:
    if not value:
        return None
    try:
        return iso(timestamp(value))
    except ValueError:
        try:
            date = parsedate_to_datetime(value)
            return iso(date) if date.tzinfo is not None else None
        except (TypeError, ValueError, OverflowError):
            return None


def parse_rss(payload: bytes) -> list[dict]:
    if b"<!DOCTYPE" in payload.upper() or b"<!ENTITY" in payload.upper():
        raise SourceError("XML_ENTITY_DECLARATION_REFUSED")
    root = ET.fromstring(payload)
    local = lambda name: name.rsplit("}", 1)[-1]
    if local(root.tag) not in {"rss", "feed", "RDF"}:
        raise SourceError("NOT_A_NEWS_FEED")
    if local(root.tag) == "rss" and root.find("channel") is None:
        raise SourceError("RSS_CHANNEL_MISSING")
    records = []
    for entry in root.iter():
        if local(entry.tag) not in {"item", "entry"}:
            continue
        fields = {}
        links = []
        for child in entry:
            namespace = child.tag.split("}", 1)[0][1:] if child.tag.startswith("{") else ""
            if namespace not in {"", "http://www.w3.org/2005/Atom", "http://purl.org/rss/1.0/", "http://purl.org/rss/1.0/modules/content/", "http://purl.org/dc/elements/1.1/", "http://purl.org/dc/terms/"}:
                continue
            name = local(child.tag)
            if name in {"title", "encoded", "content", "description", "summary"} and len(child):
                value = ET.tostring(child, encoding="unicode")
            else:
                value = "".join(child.itertext()).strip()
            if name not in fields or (value.strip() and not namespace.startswith("http://purl.org/dc/")):
                fields[name] = value
            if name == "link":
                link = child.get("href") if child.get("rel", "alternate") == "alternate" else None
                if link or value:
                    links.append(link or value)
        title = plain(fields.get("title", ""))
        body = next((text for name in ("encoded", "content", "description", "summary") if (text := plain(fields.get(name, "")))), "")
        link = next((url for url in links if safe_url(url)), None)
        key = fields.get("guid") or fields.get("id") or link
        if not title and not body:
            records.append({"invalid": "NO_TEXT"})
            continue
        full_text = title + ("\n\n" + body if body and body != title else "")
        records.append({"key": key or "text:" + digest(full_text), "headline": title or body,
                        "full_text": full_text, "summary": body or title,
                        "source_url": link, "published_at": parse_date(fields.get("pubDate") or fields.get("published") or fields.get("updated") or fields.get("date")),
                        "origin_ref": link or key or "text:" + digest(full_text)})
    return records


class TelegramPreview(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.records = []
        self.current = None
        self.depth = 0
        self.text_depth = None
        self.parts = []
        self.hidden = 0

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "div":
            self.depth += 1
            if attrs.get("data-post") and "tgme_widget_message" in attrs.get("class", "").split():
                self.finish()
                self.current = {"key": attrs["data-post"], "published_at": None, "root_depth": self.depth}
            if self.current and "tgme_widget_message_text" in attrs.get("class", "").split():
                self.text_depth = self.depth
        if self.current and tag == "time" and attrs.get("datetime"):
            self.current["published_at"] = parse_date(attrs["datetime"])
        if self.text_depth and tag in {"script", "style"}:
            self.hidden += 1
        if self.text_depth and tag in {"br", "p", "div", "li", "section", "article", "tr", "td", "th", "h1", "h2", "h3"}:
            self.parts.append("\n")
        if self.current and tag == "a" and "tgme_widget_message_forwarded_from" in attrs.get("class", "").split():
            url = attrs.get("href")
            if url and re.fullmatch(r"https://t\.me/[A-Za-z0-9_]+/\d+", url):
                self.current["origin_ref"] = url

    def handle_endtag(self, tag):
        if tag in {"script", "style"}:
            self.hidden = max(0, self.hidden - 1)
        if self.text_depth and tag in {"p", "div", "li", "section", "article", "tr", "h1", "h2", "h3"}:
            self.parts.append("\n")
        if tag == "div":
            if self.text_depth == self.depth:
                self.text_depth = None
            if self.current and self.depth == self.current["root_depth"]:
                self.finish()
            self.depth -= 1

    def handle_data(self, data):
        if self.text_depth and not self.hidden:
            self.parts.append(data)

    def finish(self):
        if self.current:
            text = "".join(self.parts).strip()
            key = self.current["key"]
            if not re.fullmatch(r"[A-Za-z0-9_]+/\d+", key):
                self.records.append({"invalid": "INVALID_POST_ID"})
            elif text:
                url = "https://t.me/" + key
                self.records.append({"key": key, "headline": " ".join(text.split()), "summary": " ".join(text.split()),
                                     "full_text": text, "source_url": url, "published_at": self.current["published_at"],
                                     "origin_ref": self.current.get("origin_ref", url)})
            else:
                self.records.append({"invalid": "NO_TEXT_MEDIA_ONLY"})
        self.current, self.parts, self.text_depth, self.hidden = None, [], None, 0


def parse_telegram(payload: bytes) -> list[dict]:
    parser = TelegramPreview()
    parser.feed(payload.decode("utf-8"))
    parser.finish()
    if not parser.records:
        raise SourceError("NO_PUBLIC_MESSAGES_COVERAGE_UNKNOWN")
    return parser.records


def match_symbols(text: str, watchlist: list[str]) -> list[str]:
    found = set()
    for symbol in watchlist:
        if re.search(r"(?<![\w])\$?" + re.escape(symbol) + r"(?![\w])", text):
            found.add(symbol)
        if any(re.search(r"\b" + re.escape(alias) + r"\b", text, re.I) for alias in ALIASES.get(symbol, ())):
            found.add(symbol)
    return sorted(found)


def topic_exposure(text: str, watchlist: list[str], named: list[str]) -> dict:
    """Possible indirect exposure recorded as an explanation; it never adds a ticker to the story."""
    exposure = {}
    for topic, pattern, symbols, explanation in TOPIC_EXPOSURE:
        match = re.search(pattern, text, re.I)
        if not match:
            continue
        listed = [symbol for symbol in symbols if symbol in watchlist and symbol not in named]
        if listed:
            exposure[topic] = {"symbols": listed, "evidence": match.group(), "explanation": explanation,
                               "reference": EXPOSURE_REFERENCE}
    return exposure


HEDGE = r"\b(?:not|no|never|denies|denied|refutes?|may|might|could|would|if|rumou?r|reportedly|expected|anticipates?|plans?\s+to|allegedly|set\s+to|poised\s+to)\b|\?"

EVENT_RULES = (
    ("raised_outlook", "POSITIVE", r"\b(?:raises?|raised|boosts?|boosted)\s+(?:(?:its|full.year|annual|quarterly|revenue|profit|earnings)\s+){0,3}(?:guidance|outlook|forecast)\b", "A higher stated business outlook can support earnings expectations."),
    ("lowered_outlook", "NEGATIVE", r"\b(?:cuts?|cut|lowers?|lowered|slashes?|slashed)\s+(?:(?:its|full.year|annual|quarterly|revenue|profit|earnings)\s+){0,3}(?:guidance|outlook|forecast)\b", "A lower stated business outlook can weigh on earnings expectations."),
    ("buyback_authorized", "POSITIVE", r"\b(?:announces?|authorizes?|approves?)\s+(?:a\s+|new\s+|\$[\d.,]+\s*|billion\s+|million\s+){0,5}(?:share\s+repurchase|stock\s+repurchase|buyback)\b", "An authorized repurchase may support demand for shares; actual purchases are not assured."),
    ("bankruptcy_filing", "NEGATIVE", r"\b(?:files?|filed)\s+for\s+(?:chapter\s+11|bankruptcy)\b", "A bankruptcy filing may impair equity holders' claims."),
    ("dividend_increase", "POSITIVE", r"\b(?:raises?|increases?)\s+(?:its\s+|quarterly\s+|annual\s+){0,2}dividend\b", "A larger declared dividend may support shareholder distributions."),
    ("dividend_cut", "NEGATIVE", r"\b(?:cuts?|suspends?|eliminates?)\s+(?:its\s+|quarterly\s+|annual\s+){0,2}dividend\b", "Reduced shareholder distributions may weigh on investor expectations."),
    ("revenue_strength", "POSITIVE", r"\b(?:sales|revenue|earnings|profit|results|demand|bookings)\b[^.;]{0,45}\b(?:jumps?\w*|surge\w*|soar\w*|rocket\w*|climbs?\w*|rose|grew|beats?\w*|tops?\w*|record|accelerat\w+|up\s+\d)\b", "Reported revenue or earnings strength can support expectations for the business."),
    ("estimate_beat", "POSITIVE", r"\b(?:beats?|tops?|exceeds?|smashes?)\b[^.;]{0,30}\b(?:expectations?|estimates?|forecasts?|consensus|wall street|guidance)\b", "Results above stated consensus can reset earnings expectations."),
    ("rating_upgrade", "POSITIVE", r"\b(?:raises?|hikes?|lifts?|increases?)\b[^.;]{0,25}\b(?:price target|rating|target)\b|\b(?:upgrades?|upgraded)\b[^.;]{0,30}\b(?:to\s+(?:buy|overweight|outperform|neutral)|its\s+rating|the\s+rating|coverage)\b|\b(?:analysts?|broker(?:age)?|banks?)\b[^.;]{0,40}\b(?:upgrade|sees?\s+upgrade)\b", "A higher analyst rating or target reflects improved stated expectations, which is an opinion rather than a company result."),
    ("approval_or_order", "POSITIVE", r"\b(?:approves?|authorized|authorises?|clears?|greenlights?|wins?|secured?|receives?|gets?)\b[^.;]{0,45}\b(?:approval|contract|order|deal|licence|license|certification|clearance|award)\b", "An approved contract, order or licence can add expected business; terms and delivery are not assured."),
    ("estimate_miss", "NEGATIVE", r"\b(?:miss(?:es|ed)?|falls?\s+short|disappoint\w*)\b[^.;]{0,30}\b(?:expectations?|estimates?|forecasts?|consensus|guidance|targets?)\b", "Results below stated consensus can force earnings expectations down."),
    ("revenue_weakness", "NEGATIVE", r"\b(?:sales|revenue|earnings|profit|results|demand|bookings)\b[^.;]{0,45}\b(?:falls?|fell|drop\w*|declin\w+|slump\w*|plunge\w*|plunges?\w*|sinks?|sank|shrinks?\w*|down\s+\d)\b", "Reported revenue or earnings weakness can pressure expectations for the business."),
    ("legal_probe", "NEGATIVE", r"\b(?:investigat\w+|probes?\b|subpoena\w*|lawsuit|sued|indict\w+|fraud allegations?|regulatory action)\b", "A disclosed investigation or legal action can raise regulatory, legal and reputational costs; an allegation is not a finding."),
    ("trade_friction", "NEGATIVE", r"\btariffs?\b|\bexport controls?\b|\btrade restrictions?\b|\bembargo\w*|\bsanctions?\b|\bbans?\b|\bbanned\b|\bcrackdown\b", "Tariffs, bans and export controls can raise costs or remove sales, although scope and exemptions are often unsettled."),
    ("public_warning", "NEGATIVE", r"\bwarns?\b[^.;]{0,20}\b(?:of|about)\b[^.;]{0,45}\b(?:fines?|penalt\w+|losses|impairment|shortage|decline|slower|disruption|delays?|lawsuit|margins?|revenue|sales|demand|cash)\b"
     r"|\bwarnings?\b[^.;]{0,25}\b(?:over|about|on|of)\b[^.;]{0,45}\b(?:fines?|penalt\w+|losses|shortage|decline|disruption|lawsuit|tariffs?)\b"
     r"|\b(?:pulls?|pulled|withdraws?|withdrew|suspends?|suspended)\b[^.;]{0,20}\b(?:its|their|the)\b[^.;]{0,15}\bguidance\b"
     r"|\brisk factors?\b[^.;]{0,40}\b(?:material|significant|substantial)\b", "A stated warning or withdrawn outlook signals uncertainty about prior expectations."),
    ("job_reductions", "NEGATIVE", r"\blay(?:s|off|offs)\b|job cuts?|cuts?\s+\d[\d,]*\s*(?:jobs|roles|workers|staff)|workforce reduction|redundanc\w+", "Job reductions can lower costs but also signal weaker demand or cash pressure."),
)

PROPOSAL = r"\b(?:urging|urges|urged|calling\s+for|calls?\s+for|seeking|seeks|seek|asked|asks|ask|demanding|demands|demanded|wanted|wants|want|pressing|pressures|pressed|pushing|pushes|pushed|lobbying|lobbies|lobbied|pleading|pleads|pleaded)\b"
ACTOR_BLOCK = r"\b(?:rivals?|competitors?|peers?|suppliers?|customers?|makers?|vendors?|startups?|firms?|companies|banks?|funds?|founders?|executives?|directors?)\b"
ACTOR_WINDOW = 12


def _symbol_patterns(symbols: list[str]) -> list[re.Pattern]:
    entries = [entry for symbol in symbols for entry in (symbol, *ALIASES.get(symbol, ()))]
    return [re.compile(r"(?<![\w])\$?" + re.escape(entry) + r"(?![\w])", re.I) for entry in entries]


def _attributed(headline: str, start: int, patterns: list[re.Pattern]) -> bool:
    """True when a watchlist name governs the phrase rather than another actor named after it."""
    for pattern in patterns:
        for mention in pattern.finditer(headline):
            gap = headline[mention.end():start]
            if mention.end() <= start and len(gap.split()) <= ACTOR_WINDOW and not re.search(ACTOR_BLOCK, gap, re.I):
                return True
    return False


def _clause_prefix(text: str, start: int) -> str:
    """Return the same-clause text that precedes a matched phrase."""
    boundary = max((match.end() for match in re.finditer(r"[.;:!?]", text[:start])), default=-1)
    return text[boundary + 1:start]


MACRO_RULES = (
    ("policy_rate_hike", "NEGATIVE", r"\b(?:raises?|raised|hiked|lifts?|lifted|increases?|increased)\b[^.;]{0,35}\b(?:rates?|interest rate|borrowing cost|cost of credit)\b|\brate hike\b", "A higher policy rate raises borrowing costs, which typically weighs on growth-stock and crypto valuations."),
    ("policy_rate_cut", "POSITIVE", r"\b(?:cuts?|lowered|slashes?|slashed|reduced)\b[^.;]{0,35}\b(?:rates?|interest rate|borrowing cost)\b|\brate cut\b", "A lower policy rate reduces borrowing costs, which can support risk-asset valuations."),
    ("inflation_acceleration", "NEGATIVE", r"\binflation\b[^.;]{0,40}\b(?:rises?|rose|accelerat\w+|jumps?\w*|surges?\w*|above (?:expectations?|forecasts?))\b", "Faster inflation raises the odds of tighter policy and higher costs."),
    ("inflation_easing", "POSITIVE", r"\binflation\b[^.;]{0,40}\b(?:falls?|fell|cools?\w*|slows?\w*|eases?\w*|below (?:expectations?|forecasts?))\b", "Cooling inflation lowers the pressure for tighter policy."),
    ("trade_friction", "NEGATIVE", r"\btariffs?\b|\bexport controls?\b|\btrade (?:restrictions?|barriers?|war|deal)\b|\bsanctions?\b|\b(?:bans?|banned|blocks?|blocked|restricts?|restricted)\b[^.;]{0,40}\b(?:chips?|semiconductors?|exports?|imports?|sales|technology|tech|goods|products|software|equipment|shipments?)\b|\b(?:chips?|semiconductors?|exports?|imports?|technology|tech|sales)\b[^.;]{0,40}\b(?:banned?|blocked|restricted)\b", "Tariffs, bans and export controls can raise costs or remove sales across the exposed supply chain."),
)

CLASSIFICATION_REFERENCE = "directional-events-v2"


def _named_in_headline(headline: str, symbols: list[str]) -> list[re.Pattern]:
    return [pattern for pattern in _symbol_patterns(symbols) if pattern.search(headline)]


def classify(headline: str, symbols: list[str]) -> dict:
    base = {"potential_impact": "UNKNOWN", "impact_explanation": "The captured claim does not support a reliable price-direction assessment.",
            "classification": {"method": "NONE", "reference": None, "evidence": []}}
    if re.search(HEDGE, headline, re.I):
        return base
    # A company named only in the summary does not make the headline a company event.
    patterns = _named_in_headline(headline, symbols)
    rules = EVENT_RULES if patterns else MACRO_RULES
    hits = []
    for name, impact, pattern, explanation in rules:
        match = re.search(pattern, headline, re.I)
        if match is None or re.search(PROPOSAL, _clause_prefix(headline, match.start()), re.I):
            continue
        if patterns and not _attributed(headline, match.start(), patterns):
            continue
        hits.append((name, impact, match.group(), explanation))
    if not hits:
        return base
    directions = {hit[1] for hit in hits}
    return {"potential_impact": directions.pop() if len(directions) == 1 else "MIXED",
            "impact_explanation": " ".join(dict.fromkeys(hit[3] for hit in hits)),
            "classification": {"method": "RULE", "reference": CLASSIFICATION_REFERENCE + "/" + "+".join(hit[0] for hit in hits),
                               "evidence": [hit[2] for hit in hits]}}


CONTEXT_RULES = (
    ("corporate_deal", r"\b(?:merger|acquisition|takeover|acquires?|acquired)\b",
     "A merger combines businesses. Deal terms can change ownership and business plans; failed talks remove that possible combination.",
     "Talks are not a completed deal. This item alone does not establish the eventual business or share-price effect."),
    ("disclosure_governance", r"\b(?:misstatements?|investigations?|governance|accounting|scandals?|fraud)\b",
     "Questions about reporting or conduct can affect trust in a company's management and accounts.",
     "An investigation or allegation is not a finding of wrongdoing."),
    ("household_survey", r"\b(?:survey.{0,80}credit|credit.{0,80}survey)\b",
     "Credit access means being able to borrow money. Survey pessimism measures people's views, not confirmed loan rejections.",
     "Less confidence about borrowing does not by itself show that lenders have rejected more loans or that policy rates will change."),
    ("household_survey", r"\b(?:expectations?.{0,60}(?:job loss|jobless|unemployment)|survey.{0,60}(?:jobs?|jobless|unemployment|financial|spend)|(?:job loss|jobless|unemployment).{0,30}(?:expect|survey))\b",
     "Household expectations measure what people think will happen, not jobs actually lost. Job-security worries can affect spending.",
     "A survey is not a confirmed rise in unemployment or a decision to change interest rates."),
    ("treasury_bills", r"\b(?:[1-9]\d*[- ](?:month|year) bills?|Treasury bills?|bids.{0,40}bills?)\b",
     "Treasury bills are short-term US government debt. Bids are requests to buy that debt, not a change to the Fed's policy interest rate.",
     "A bid amount alone does not establish strong or weak demand; comparison with the auction size, other bids and prior results is needed."),
    ("rates_inflation", r"\b(?:FOMC|interest rates?|policy rates?|rate (?:decision|cut|hike|increase)s?|inflation|CPI)\b",
     "Interest rates affect borrowing costs. Inflation is the rise in prices that reduces what the same money can buy.",
     "A report or speech is not necessarily a rate change and does not establish a market direction."),
    ("crypto_security", r"\b(?:quantum|encryption|crypto hack|bitcoin hack)\b",
     "Cryptography protects digital information. Concerns about future quantum computers can affect confidence in that protection.",
     "A security opinion or proposed upgrade is not proof of a working attack or a completed fix."),
    ("capital_raising", r"\b(?:funding round|financing|capital raise|share offering|stock offering|(?:stock|share|equity) warrants?)\b",
     "New funding gives a business more money to operate or expand. New shares can also reduce existing owners' percentage stake.",
     "The effects depend on the funding terms; a larger funding amount does not by itself mean a better outcome for shareholders."),
    ("business_growth", r"\b(?:revenue|sales|earnings|growth rate|Azure|Copilot|cloud)\b",
     "Sales and product adoption help shape expectations for a business. Higher sales do not necessarily mean higher profits.",
     "Reported results and future forecasts are different; neither guarantees a share-price move."),
    ("energy_shipping", r"\b(?:oil|tanker|Hormuz|UKMTO)\b",
     "Oil supply and shipping costs feed into fuel prices and business expenses. Restrictions can delay deliveries.",
     "The reported action does not establish how much shipping or oil supply was affected. Proposed changes are not completed changes."),
)


def briefing_metadata(record: dict, watchlist: list[str]) -> dict:
    text = record["headline"] + "\n" + record["summary"]
    study = re.search(r"\b(?:Market Forecast to Grow|ResearchAndMarkets\.com|market (?:research )?report.{0,80}offering)\b", text, re.I)
    commentary = re.search(r"\b(?:why|how|week ahead)\b", record["headline"], re.I) or re.search(r"\b(?:analysts? (?:say|see|expect)|Wall Street.{0,40}sees|investor letter|hot takes|opinion|might|could|should|may have|thinks?|believes?|takes a closer look|examines|reacts to|prediction markets?)\b", text, re.I)
    marker = study or commentary
    result = {"selection": {"kind": "MARKET_STUDY" if study else "COMMENTARY" if commentary else "REPORTED_NEWS",
                            "headline_symbols": match_symbols(record["headline"], watchlist),
                            "reference": "briefing-selection-v1", "evidence": [marker.group()] if marker else []}}
    for evidence_text in (record["headline"], record["summary"]):
        for topic, pattern, note, uncertainty in CONTEXT_RULES:
            match = re.search(pattern, evidence_text, re.I)
            if match:
                result["context"] = {"topic": topic, "note": note, "uncertainty": uncertainty,
                                     "evidence": [match.group()], "reference": "topic-context-v2/" + topic}
                return result
    return result


PUBLISHER_BY_HOST = {
    "thestreet.com": "TheStreet", "fool.com": "The Motley Fool", "tikr.com": "TIKR",
    "cnbc.com": "CNBC", "coindesk.com": "CoinDesk", "reuters.com": "Reuters",
    "theguardian.com": "The Guardian", "bankofengland.co.uk": "Bank of England",
    "bls.gov": "U.S. Bureau of Labor Statistics", "sec.gov": "U.S. SEC EDGAR",
    "yahoo.com": "Yahoo Finance",
}


def publisher_name(record: dict, source: Source) -> str:
    """The outlet that wrote the story, kept separate from the feed that delivered it.

    Aggregator feeds (Yahoo Finance RSS) carry other outlets' articles, so the feed name
    is the discovery channel only; the article URL host names the publisher.
    """
    if source.kind == "PRIMARY":
        return source.name
    host = (urlsplit(record.get("source_url") or "").hostname or "").lower()
    host = host[4:] if host.startswith("www.") else host
    if host == "t.me":
        handle = (record.get("source_url") or "").rstrip("/").rsplit("/", 1)[0].rsplit("/", 1)[-1]
        return "@" + handle if handle else source.name
    return PUBLISHER_BY_HOST.get(host, host or source.name)


def normalize(record: dict, source: Source, captured: str, watchlist: list[str], observations: dict) -> dict:
    key = source.id + ":" + record["key"]
    first = observations.setdefault(key, captured)
    symbols = match_symbols(record["headline"] + "\n" + record["full_text"], watchlist)
    origin = record["origin_ref"]
    if not safe_url(origin):
        origin = source.id + ":" + origin
    result = {
        "alert_id": digest(key)[:24], "story_id": digest(origin)[:24], "origin_ref": origin,
        "symbols": symbols, "scope": source.scope if not symbols else "SYMBOL", "headline": record["headline"],
        "summary": record["summary"], "full_text": record["full_text"], "source_name": source.name,
        "publisher": publisher_name(record, source), "discovery_channel": source.name,
        "source_id": source.id, "source_type": source.kind, "source_url": record["source_url"],
        "published_at": record["published_at"], "first_observed_at": first,
        "provenance": {"PRIMARY": "PRIMARY_SOURCE", "NEWS": "NEWS_REPORT", "SOCIAL": "SOCIAL_RUMOUR"}[source.kind],
        "verification_state": "PROVENANCE_CHECKED" if source.kind == "PRIMARY" else "UNCHECKED",
        "verification_refs": [source.url] if source.kind == "PRIMARY" else [],
        "social_activity": None, "members": [{"source": source.name, "source_key": record["key"], "url": record["source_url"],
                                            "published_at": record["published_at"], "captured_at": captured, "full_text": record["full_text"]}],
        "dedup_evidence": "Exact declared origin/source identifier only; no independence inferred.",
    }
    result.update(classify(record["headline"], symbols))
    result.update(briefing_metadata(record, watchlist))
    result["credibility"] = {"tier": source.tier or ("WIRE" if source.kind != "SOCIAL" else "AGGREGATOR"),
                             "reference": "credibility-tiers-v1", "basis": source.name}
    named = result["selection"]["headline_symbols"]
    if source.owner and source.owner in watchlist:
        result["selection"]["publisher_entity"] = {
            "symbol": source.owner,
            "basis": "This feed is published by " + source.owner + " itself, so each item concerns that company.",
            "reference": "publisher-entity-mapping-v1"}
        if source.owner not in result["symbols"]:
            result["symbols"] = sorted(set(result["symbols"]) | {source.owner})
    exposure = topic_exposure(record["headline"] + "\n" + record["summary"], watchlist, named)
    if exposure:
        result["topic_exposure"] = exposure
    result["topics"] = events.topics(record)
    if not symbols and result.get("context", {}).get("topic") in {"rates_inflation", "household_survey", "treasury_bills", "energy_shipping"}:
        result["scope"] = "MARKET_WIDE"
    return result


def deduplicate(alerts: list[dict]) -> list[dict]:
    groups = {}
    for alert in alerts:
        key = alert["origin_ref"]
        if key not in groups:
            groups[key] = copy.deepcopy(alert)
            continue
        existing = groups[key]
        members = existing["members"] + alert["members"]
        first = min(existing["first_observed_at"], alert["first_observed_at"])
        priority = lambda item: (item["provenance"] == "PRIMARY_SOURCE", item["published_at"] or "", item["alert_id"])
        if priority(alert) > priority(existing):
            groups[key] = copy.deepcopy(alert)
        groups[key]["members"] = members
        groups[key]["first_observed_at"] = first
        groups[key]["dedup_evidence"] = "Same declared canonical origin; captures retained, not independent confirmations."
    return sorted(groups.values(), key=lambda a: a["story_id"])


def error_code(error: Exception) -> str:
    if isinstance(error, urllib.error.HTTPError):
        return "HTTP_" + str(error.code)
    if isinstance(error, (TimeoutError, urllib.error.URLError)):
        return "NETWORK_OR_TLS_FAILURE"
    if isinstance(error, ET.ParseError):
        return "MALFORMED_XML"
    if isinstance(error, UnicodeError):
        return "INVALID_TEXT_ENCODING"
    if isinstance(error, SourceError):
        return str(error)
    return "SOURCE_PARSE_FAILURE"


def collect(root: Path, config: dict, *, fetcher=fetch, now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    captured = iso(now)
    start = now - timedelta(hours=config["lookback_hours"])
    state_path = root / "state" / "collection.json"
    previous = read_json(state_path) if state_path.exists() else {"sources": {}, "observations": {}}
    observations = previous["observations"]
    statuses, alerts, raw_ids = [], [], []
    for source_id in config["source_ids"]:
        source = SOURCES[source_id]
        record = previous["sources"].get(source_id, {})
        last = record.get("last_success_at")
        failures = record.get("consecutive_failures", 0)
        status = {"id": source_id, "name": source.name, "source_type": source.kind, "status": "FAILED", "attempted_at": captured,
                  "last_success_at": last, "records_scanned": None, "matched_records": 0, "omitted_records": 0,
                  "reason": None, "transport": "NOT_FETCHED", "parse_status": "NOT_ATTEMPTED",
                  "consecutive_failures": failures, "window_limited": True, "window_note": source.window_limited,
                  "oldest_publication": None, "newest_publication": None, "coverage_gap": None,
                  "coverage": "Latest public feed/preview only; not a complete historical or market-wide scan."}
        try:
            payload = fetcher(source)
            status["transport"] = "FETCHED"
            raw_id = digest({"source": source_id, "payload_hex": payload.hex()})
            raw_ids.append(raw_id)
            suffix = ".html" if source.parser == "telegram" else ".xml"
            raw_path = root / "data" / "raw" / (source_id + "-" + raw_id[:20] + suffix)
            atomic_write(raw_path, payload)
            status["raw_capture"] = str(raw_path.relative_to(root))
            records = parse_telegram(payload) if source.parser == "telegram" else parse_rss(payload)
            status["parse_status"] = "PARSED"
            status["records_scanned"] = len(records)
            reasons = {}
            source_alerts = []
            for record_ in records:
                omission = record_.get("invalid")
                published = timestamp(record_["published_at"]) if record_.get("published_at") else None
                if published and published > now + timedelta(minutes=5):
                    omission = "FUTURE_SOURCE_TIMESTAMP"
                elif published and published < start:
                    omission = "OUTSIDE_REQUESTED_WINDOW"
                if omission:
                    reasons[omission] = reasons.get(omission, 0) + 1
                    continue
                alert = normalize(record_, source, captured, config["watchlist"], observations)
                source_alerts.append(alert)
            status.update(status="OK", last_success_at=captured, matched_records=len(source_alerts),
                          omitted_records=sum(reasons.values()), omission_reasons=reasons, consecutive_failures=0)
            status["oldest_publication"] = min((r["published_at"] for r in records if r.get("published_at")), default=None)
            status["newest_publication"] = max((r["published_at"] for r in records if r.get("published_at")), default=None)
            if last and not source_alerts:
                # A reachable feed with nothing in the window is healthy silence, not a broken source.
                status["coverage"] = ("Feed fetched and parsed, but no item carries a publication time inside the requested "
                                      "%d-hour window; newest item seen is %s. This is not evidence of a source failure."
                                      % (config["lookback_hours"], status["newest_publication"] or "unknown"))
            if last and timestamp(last) < now - timedelta(hours=config["lookback_hours"]):
                status["coverage_gap"] = ("No successful fetch between %s and %s. Because %s any release published only in that "
                                          "period and already rotated off the feed cannot be recovered here."
                                          % (last, captured, source.window_limited.lower()))
            alerts.extend(source_alerts)
        except OriginDenied as error:
            status.update(status="DENIED_BY_ORIGIN", reason=str(error), parse_status="NOT_ATTEMPTED",
                          consecutive_failures=failures + 1,
                          denial_detail="The publisher's edge policy returned HTTP %d naming %s for this network; "
                                        "one attempt, no retry, no header or route substitution." % (error.code, error.marker))
        except (OSError, ValueError, ET.ParseError) as error:
            status["reason"] = error_code(error)
            status["parse_status"] = "PARSE_FAILED" if status["transport"] == "FETCHED" else "NOT_ATTEMPTED"
            status["consecutive_failures"] = failures + 1
        statuses.append(status)
    for key, reason in DISABLED.items():
        statuses.append({"id": key, "name": key, "status": "DISABLED", "reason": reason, "records_scanned": None,
                         "last_success_at": None, "consecutive_failures": 0, "window_limited": None,
                         "coverage_gap": "Source is not fetched at all, so its coverage is entirely absent rather than partial."})
    for key, source in SOURCES.items():
        if key not in config["source_ids"]:
            last = previous["sources"].get(key, {})
            statuses.append({"id": key, "name": source.name, "source_type": source.kind, "status": "DISABLED",
                             "reason": config.get("disabled_source_reasons", {}).get(key, "Disabled in owner configuration."),
                             "records_scanned": None, "last_success_at": last.get("last_success_at"),
                             "consecutive_failures": 0, "window_limited": True, "window_note": source.window_limited,
                             "coverage_gap": "Source is not fetched, so its coverage is entirely absent rather than partial.",
                             "attempted_at": last.get("attempted_at")})
    active = [s for s in statuses if s["status"] not in NON_FAILING_SOURCE_STATES]
    ok = sum(s["status"] == "OK" for s in active)
    state = "UNKNOWN" if not active else ("OK" if ok == len(active) else "PARTIAL" if ok else "FAILED")
    unique = deduplicate(alerts)
    feed = {"schema_version": 1, "mode": "INFORMATION_ONLY", "is_fixture": False,
            "feed_id": digest({"raw": sorted(raw_ids), "start": iso(start), "end": captured})[:24], "generated_at": captured,
            "coverage": {"start": iso(start), "end": captured, "completeness": "BOUNDED_SAMPLE" if ok else "UNKNOWN",
                         "note": "Requested publication filter applied only to returned records; missing publication times remain unknown. See per-source actual publication ranges."},
            "collection": {"status": state, "sources": statuses},
            "counts": {"raw_records_scanned": sum(s["records_scanned"] or 0 for s in active) if all(s["records_scanned"] is not None for s in active) and active else None,
                       "known_records_scanned": sum(s["records_scanned"] or 0 for s in active), "unique_stories": len(unique), "displayed_stories": None, "omitted_stories": None},
            "alerts": unique,
            "limitations": ["Public feeds and preview pages are bounded samples, not continuous complete wire access.",
                            "Primary provenance confirms the fetched publisher endpoint, not a price effect or independent corroboration.",
                            "Classification uses directional-events-v2: an explicit event phrase plus a named watchlist company, or a named policy action when no company is in the headline. Negation, hedging and question headlines remain UNKNOWN.",
                            "Ticker pills come only from watchlist names printed in the captured text or from a company's own published feed (selection.publisher_entity). Topic-derived exposure stays in topic_exposure with its explanation and never becomes a ticker.",
                            "Events are grouped conservatively: articles join one event only when the same actor, the same kind of development and close wording all agree, so uncertain matches stay separate cards rather than one merged claim.",
                            "Repeated reporting is counted as article mentions, never as independent confirmation of a claim.",
                            "Credibility tiers describe the publisher channel (WIRE, AGGREGATOR, RUMOR), not whether a claim was fact-checked or independently confirmed.",
                            "Selection: market-study promotions last, direct headline symbols or known market-wide scope first, reported news before commentary, then publication recency, primary provenance and stable story ID.",
                            "News and social selection prefer distinct company/topic groups before filling remaining slots; this is display diversity, not proof of duplicate origins.",
                            "Topic context is a deterministic plain-English explanation with matched evidence and uncertainty notes, not verification or a directional prediction. No calibrated score or forecast.",
                            "Briefing selection excludes teaser-only, title-only, truncated, oversized and promotional market-study captures; all remain in the report with exclusion reasons. Selected captured headline/summary text is not clipped in images.",
                            "No social baseline is collected; mentions are not spikes, trends or early signals.",
                            "Exact-origin grouping does not prove that differently worded stories are independent."]}
    count = sum(len(group) for group in select_alerts(feed, config["limits"]).values())
    feed["counts"].update(displayed_stories=count, omitted_stories=len(unique) - count)
    feed = assess_freshness(feed, now, config["max_feed_age_minutes"])
    history_path = root / "state" / "events.json"
    history = read_json(history_path) if history_path.exists() else {}
    feed["events"], history_block = events.build(feed, config, history, now)
    write_json(history_path, history_block)
    validate_feed(feed)
    write_json(root / "data" / "catalyst_feed.json", feed)
    write_json(state_path, {"sources": {s["id"]: s for s in statuses}, "observations": observations})
    write_json(root / "data" / "source_status.json", {"checked_at": captured, "status": state, "sources": statuses})
    return feed
