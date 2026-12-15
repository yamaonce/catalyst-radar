from __future__ import annotations

import copy
import json
import re
import time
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
    purpose: str = ""
    user_agent: str | None = None
    accept: str | None = None
    promoter: bool = False


CREDIBILITY_TIERS = {
    "WIRE": "Named newsroom or official publisher with editorial accountability.",
    "AGGREGATOR": "Fast republication channel; attribution and independence not established.",
    "RUMOR": "Unverified participant posts; treat as claims, not facts.",
}


# The SEC asks public-API clients to identify themselves with a contact; this exact agent
# measured HTTP 200 on data.sec.gov and efts.sec.gov on 2026-12-14 from this machine.
SEC_USER_AGENT = "CatalystRadar/1.0 (information-only research; contact yama@example.com)"

EDGAR_CIKS = (
    ("NVDA", "NVIDIA", "0001045810"), ("TSLA", "Tesla", "0001318605"), ("AAPL", "Apple", "0000320193"),
    ("MSFT", "Microsoft", "0000789019"), ("AMZN", "Amazon", "0001018724"), ("META", "Meta Platforms", "0001326801"),
    ("AMD", "AMD", "0000002488"), ("GOOGL", "Alphabet", "0001652044"), ("AVGO", "Broadcom", "0001730168"),
    ("TSM", "TSMC", "0001046179"), ("COIN", "Coinbase", "0001679788"),
)

_BASE_SOURCES = (
    Source("fed", "Federal Reserve", "https://www.federalreserve.gov/feeds/press_all.xml", "PRIMARY", scope="MARKET_WIDE", tier="WIRE",
           purpose="Official policy releases and press statements from the US central bank."),
    Source("bea", "Bureau of Economic Analysis", "https://apps.bea.gov/rss/rss.xml", "PRIMARY", scope="MARKET_WIDE", tier="WIRE",
           accept="*/*",
           purpose="Official GDP, income and PCE releases. Measured 2026-12-15: this URL answers HTTP 406 to the narrower feed "
                   "Accept header and 200 with 51 records to Accept: */* (urllib's own default), so the old disablement was "
                   "content negotiation at the publisher, not a dead feed or an access block."),
    Source("bls_jobs", "Bureau of Labor Statistics / employment", "https://www.bls.gov/feed/empsit.rss", "PRIMARY", scope="MARKET_WIDE", tier="WIRE",
           purpose="Official employment-situation releases, separate from price data."),
    Source("yahoo_finance", "Yahoo Finance RSS", "https://feeds.finance.yahoo.com/rss/2.0/headline?s=NVDA,TSLA,AAPL,MSFT,AMZN,META,AMD,GOOGL,SPY,QQQ,AVGO,TSM,COIN&region=US&lang=en-US", "NEWS", tier="WIRE",
           purpose="Discovery channel carrying other outlets' watchlist articles; the article publisher is stored separately."),
    Source("cnbc", "CNBC / top news", "https://www.cnbc.com/id/100003114/device/rss/rss.html", "NEWS", tier="WIRE",
           purpose="Market and company news discovery."),
    Source("bbc_business", "BBC Business", "https://feeds.bbci.co.uk/news/business/rss.xml", "NEWS", tier="WIRE",
           purpose="Independent non-US business coverage for macro and company developments."),
    Source("guardian_business", "Guardian / US business", "https://www.theguardian.com/us/business/rss", "NEWS", tier="WIRE",
           purpose="Independent non-US business coverage for macro and company developments."),
    Source("coindesk", "CoinDesk", "https://www.coindesk.com/arc/outboundfeeds/rss/", "NEWS", tier="WIRE",
           purpose="Crypto market and incident news discovery."),
    Source("cointelegraph", "Cointelegraph", "https://cointelegraph.com/rss", "NEWS", tier="WIRE",
           purpose="Crypto market, upgrade and incident news discovery."),
    Source("decrypt", "Decrypt", "https://decrypt.co/feed", "NEWS", tier="WIRE",
           purpose="Crypto market, upgrade and incident news discovery."),
    Source("boe", "Bank of England", "https://www.bankofengland.co.uk/rss/news", "PRIMARY", scope="MARKET_WIDE", tier="WIRE",
           purpose="Official UK policy releases relevant to global rates."),
    Source("fdic", "FDIC / official press releases", "https://public.govdelivery.com/topics/USFDIC_26/feed.rss", "PRIMARY", tier="WIRE",
           purpose="Official US banking-regulator announcements."),
    Source("bls_latest", "Bureau of Labor Statistics / latest releases", "https://www.bls.gov/feed/bls_latest.rss", "PRIMARY", scope="MARKET_WIDE", tier="WIRE",
           purpose="All official BLS releases as published."),
    Source("bls_cpi", "Bureau of Labor Statistics / consumer prices (CPI)", "https://www.bls.gov/feed/cpi.rss", "PRIMARY", scope="MARKET_WIDE", tier="WIRE",
           purpose="Official consumer-price releases, separate from employment data."),
    Source("bls_ppi", "Bureau of Labor Statistics / producer prices (PPI)", "https://www.bls.gov/feed/ppi.rss", "PRIMARY", scope="MARKET_WIDE", tier="WIRE",
           purpose="Official producer-price releases, separate from employment data."),
    Source("nvidia_newsroom", "NVIDIA newsroom (company-published)", "https://nvidianews.nvidia.com/rss.xml", "PRIMARY", tier="WIRE", owner="NVDA",
           purpose="NVDA's own announcements; establishes the announcement, not every claim inside it."),
    Source("apple_newsroom", "Apple Newsroom (company-published)", "https://www.apple.com/newsroom/rss-feed.rss", "PRIMARY", tier="WIRE", owner="AAPL",
           purpose="AAPL's own announcements."),
    Source("tesla_ir", "Tesla investor relations (company-published)", "https://ir.tesla.com/rss.xml", "PRIMARY", tier="WIRE", owner="TSLA",
           purpose="TSLA's own investor announcements."),
    Source("amazon_news", "Amazon news (company-published)", "https://www.aboutamazon.com/rss/feed.rss", "PRIMARY", tier="WIRE", owner="AMZN",
           purpose="AMZN's own announcements."),
    Source("meta_newsroom", "Meta Newsroom (company-published)", "https://about.fb.com/news/feed/", "PRIMARY", tier="WIRE", owner="META",
           purpose="META's own announcements."),
    Source("google_blog", "Google/Alphabet blog", "https://blog.google/rss/", "NEWS", tier="WIRE", owner="GOOGL",
           purpose="GOOGL product and corporate posts, from the RSS link the blog advertises itself; measured HTTP 200 with 20 "
                   "records on 2026-12-15. The earlier /feed/ path served HTML, so 0 records parsed and the source was disabled."),
    Source("coinbase_blog", "Coinbase blog", "https://blog.coinbase.com/feed", "NEWS", tier="WIRE", owner="COIN",
           purpose="COIN product and corporate posts."),
    Source("msft_news", "Microsoft news (company-published)", "https://news.microsoft.com/feed/", "PRIMARY", tier="WIRE", owner="MSFT",
           purpose="MSFT's own announcements; measured HTTP 200 on 2026-12-14."),
    Source("eth_blog", "Ethereum Foundation Blog", "https://blog.ethereum.org/feed.xml", "PRIMARY", tier="WIRE", owner="ETH",
           purpose="Official Ethereum protocol announcements, upgrade schedules and post-incident statements; measured HTTP 200 on 2026-12-14."),
    Source("amd_pr", "AMD newsroom (company-published)", "https://ir.amd.com/news-events/press-releases/rss", "PRIMARY",
           tier="WIRE", owner="AMD",
           purpose="AMD's own press releases, read from the RSS link published on its own press-release page; measured HTTP 200 "
                   "with 10 records on 2026-12-15, replacing the dead ir.amd.com/rss/news_rss.aspx guess."),
    Source("avgo_pr", "Broadcom investor news (company-published)", "https://investors.broadcom.com/rss/news-releases.xml", "PRIMARY",
           tier="WIRE", owner="AVGO",
           purpose="AVGO's own press releases, from the feed listed on its investor RSS page; measured HTTP 200 with 10 records "
                   "on 2026-12-15, replacing the 403/404 /rss/news guess."),
    Source("eia_tie", "US Energy Information Administration / Today in Energy", "https://www.eia.gov/rss/todayinenergy.xml", "PRIMARY",
           scope="MARKET_WIDE", tier="WIRE", accept="*/*",
           purpose="Official energy supply, refinery, inventory and price analysis. The origin answers HTTP 406 to the narrower "
                   "feed Accept header and 200 to Accept: */* (urllib's own default), which is content negotiation with the "
                   "publisher's stated format list, not an access control; measured 18 records on 2026-12-15."),
    Source("telegram_walter", "Telegram @WalterBloomberg", "https://t.me/s/WalterBloomberg", "SOCIAL", "telegram", tier="AGGREGATOR",
           purpose="Fast headline reposts; a channel name is not verification."),
    Source("telegram_watcherguru", "Telegram @watcherguru", "https://t.me/s/watcherguru", "SOCIAL", "telegram", tier="AGGREGATOR",
           purpose="Fast headline reposts; a channel name is not verification."),
    Source("telegram_financialjuice", "Telegram @FinancialJuice", "https://t.me/s/FinancialJuice", "SOCIAL", "telegram", tier="AGGREGATOR",
           purpose="Fast headline reposts; a channel name is not verification."),
    Source("telegram_solearlytrending", "Telegram @solearlytrending (Solana Early Trending)",
           "https://t.me/s/solearlytrending", "SOCIAL", "telegram", tier="RUMOR", promoter=True,
           purpose="Token-promotion channel pushing new micro-cap Solana listings and its own paid signal service. "
                   "Public preview measured HTTP 200 with 20 posts on 2026-12-14. Analysed as promotional pressure "
                   "under promoter-channel-v1: never an event card, ticker pill or recommendation."),
    Source("telegram_livesquaw", "Telegram @livesquaw", "https://t.me/s/livesquaw", "SOCIAL", "telegram", tier="AGGREGATOR",
           purpose="Fast headline reposts; a channel name is not verification."),
    Source("manual_ingestion", "Owner-submitted material", "", "NEWS", parser="manual", tier="AGGREGATOR",
           purpose="Explicit owner route for pasted text, a submitted link or a stored PDF; nothing is fetched from a mailbox and material is attributed, never treated as independently verified.",
           window_limited="Manual submissions are read from data/manual; no network fetch is made for them."),
)

_EDGAR_SOURCES = tuple(
    Source("edgar_" + symbol.lower(), "SEC EDGAR filings — %s (%s)" % (company, symbol),
           "https://data.sec.gov/submissions/CIK%s.json" % cik, "PRIMARY", parser="edgar",
           tier="WIRE", owner=symbol, user_agent=SEC_USER_AGENT,
           purpose="Official %s filings (8-K, 6-K, 10-Q, 10-K) read directly from SEC EDGAR; the filing itself rather than media coverage." % company,
           window_limited="The submissions JSON lists only the most recent filings block; older filings need the per-year index files, which are not read here.")
    for symbol, company, cik in EDGAR_CIKS
)

SOURCES = {source.id: source for source in (*_BASE_SOURCES, *_EDGAR_SOURCES)}
DISABLED = {
    "x": "Disabled: no authorized X API access configured; no scraping or paid subscription added.",
    "reddit": "Disabled: no authorized Reddit data interface configured.",
    "stocktwits": "Disabled: no supported authenticated data interface configured.",
    "paid_wires": "Disabled: no direct Reuters/Bloomberg licensed feed; reposts are not wire access.",
    "nasdaq_halts": "Disabled: measured 2026-12-14, https://www.nasdaqtrader.com/Trader.aspx?Symbol=NVDA returns HTTP 200 but serves a "
                    "'Page Not Available' notice; the halts/resumptions page has been removed and no replacement public endpoint was "
                    "verified, so no trading-halt coverage is claimed and no alternate route is probed.",
    "eia": "Superseded on 2026-12-15 by the registered eia_tie feed. The 2026-12-14 HTTP 406 was content negotiation, not a block: "
           "the same official https://www.eia.gov/rss/todayinenergy.xml answers HTTP 200 with 18 records when the request does not "
           "name a narrower Accept value. The EIA open-data API key remains an optional owner configuration.",
    "amd_ir": "Superseded on 2026-12-15 by the registered amd_pr feed. https://ir.amd.com/rss/news_rss.aspx was a guessed path and "
              "returns HTTP 404; the RSS link AMD publishes on its own press-release page works.",
    "tsmc_pr": "Disabled: no public feed exists for measurement. pr.tsmc.com advertises no RSS link on its newsroom or latest-news "
               "pages, and /english/rss, /english/rss/latest-news, /feed, /rss.xml, investor.tsmc.com/english/rss and "
               "www.tsmc.com/english/rss all returned HTTP 404 on 2026-12-15 (one request each, no path enumeration past that). "
               "TSMC coverage therefore comes from edgar_tsm (Form 6-K, including its monthly revenue reports), which is the "
               "company's own primary filing; no scraping of an RSS-less page and no proxy in front of the Cloudflare-protected "
               "press site is attempted.",
    "avgo_ir": "Superseded on 2026-12-15 by the registered avgo_pr feed. https://investors.broadcom.com/rss/news returned 403 then "
               "404 because it is not the real path; Broadcom lists /rss/news-releases.xml on its own RSS page.",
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


class SourceNotModified(SourceError):
    """The origin answered a conditional request with HTTP 304; the stored capture is still current."""

    def __init__(self):
        super().__init__("SOURCE_NOT_MODIFIED")


DEFAULT_USER_AGENT = "CatalystRadar/1.0 (information-only public-feed reader)"
DEFAULT_ACCEPT = "application/rss+xml, application/atom+xml, text/html, application/xml;q=0.9"
RETRY_STATUS = {429, 500, 502, 503, 504}
RETRY_DELAY_SECONDS = 2.0
# Measured 2026-12-14: federalreserve.gov's edge answers a conditional GET (If-None-Match from
# its own stored ETag) with HTTP 404 while the identical unconditional URL returns 200 RSS.
# Such a refusal says nothing about the resource, so the validators are dropped and the URL is
# refetched plainly once instead of the source being recorded as failed.
CONDITIONAL_REFUSAL = {404, 406, 410}


def fetch(source: Source, cache: dict | None = None, *, sleep=time.sleep) -> bytes:
    if SOURCES.get(source.id) != source:
        raise SourceError("UNREGISTERED_SOURCE")
    opener = urllib.request.build_opener(AllowedRedirect(urlsplit(source.url).hostname), urllib.request.HTTPSHandler(context=tls_context()))
    # The UA+Accept pair is load-bearing: bls.gov's Akamai edge answers 403 to the bare "CatalystRadar/1.0"
    # agent but 200 to this exact request, measured 2026-12-14 from this machine and from the cloud sandbox.
    headers = {"User-Agent": source.user_agent or DEFAULT_USER_AGENT,
               "Accept": "application/json" if source.parser == "edgar" else (source.accept or DEFAULT_ACCEPT)}
    entry = (cache or {}).get(source.url) or {}
    if entry.get("etag"):
        headers["If-None-Match"] = entry["etag"]
    if entry.get("last_modified"):
        headers["If-Modified-Since"] = entry["last_modified"]
    attempt = 0
    conditional = bool(entry.get("etag") or entry.get("last_modified"))
    refetched = False
    while True:
        request = urllib.request.Request(source.url, headers=headers)
        try:
            with opener.open(request, timeout=15) as response:
                payload = response.read(MAX_BYTES + 1)
                validators = {key: value for key, value in
                              (("etag", response.headers.get("ETag")), ("last_modified", response.headers.get("Last-Modified")))
                              if value}
        except urllib.error.HTTPError as error:
            marker = error.headers.get(DENIAL_MARKER) if error.headers else None
            if error.code in (403, 429) and marker:
                raise OriginDenied(error.code, marker)
            if error.code == 304:
                raise SourceNotModified()
            if conditional and not refetched and error.code in CONDITIONAL_REFUSAL:
                headers = {key: value for key, value in headers.items()
                           if key not in ("If-None-Match", "If-Modified-Since")}
                conditional, refetched = False, True
                continue
            # One bounded retry on transient transport trouble; an origin denial is never retried.
            if error.code in RETRY_STATUS and attempt == 0:
                retry_after = error.headers.get("Retry-After") if error.headers else None
                sleep(float(retry_after) if retry_after and retry_after.isdigit() and int(retry_after) <= 5 else RETRY_DELAY_SECONDS)
                attempt += 1
                continue
            raise
        except (TimeoutError, urllib.error.URLError):
            if attempt == 0:
                sleep(RETRY_DELAY_SECONDS)
                attempt += 1
                continue
            raise
        break
    if len(payload) > MAX_BYTES:
        raise SourceError("SOURCE_RESPONSE_TOO_LARGE")
    if cache is not None:
        cache[source.url] = {**validators, "fetched_at": iso(datetime.now(timezone.utc))}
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


PUBLISHED_FIELDS = ("published", "published_at", "pubDate", "publishedOn", "dc:date", "date")
UPDATED_FIELDS = ("updated", "modified", "updated_at", "lastBuildDate")
TIME_MARK = re.compile(r"(?:^|\s|T)\d{1,2}:\d{2}")
ZONE_MARK = re.compile(r"(?:Z|[+-]\d{2}:?\d{2}|\b(?:GMT|UTC|UT|EST|EDT|CST|CDT|MST|MDT|PST|PDT)\b)\s*$")
DAY_ONLY = re.compile(r"(?:\w{3,9},\s+)?(\d{1,2})\s+([A-Za-z]{3})[a-z]*\s+(\d{4})")
MONTHS = {name: index for index, name in enumerate(
    ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"), start=1)}

def parse_time(value: str) -> tuple[str | None, bool]:
    """Return the aware instant plus whether the source only stated a calendar day.

    A date with no clock time is real information and used to be thrown away as unparsable. It is now
    kept as that day at 00:00 UTC and labelled DATE_ONLY / timezone NOT_STATED, so the card can say
    "date only" instead of pretending the story had no publication time at all.
    """
    if not value:
        return None, False
    aware = parse_date(value)
    if aware:
        return aware, False
    try:
        naive = parsedate_to_datetime(value)
    except (TypeError, ValueError, OverflowError):
        try:
            naive = datetime.fromisoformat(value)
        except (AttributeError, TypeError, ValueError):
            day = DAY_ONLY.fullmatch(value.strip())
            if not day or MONTHS.get(day.group(2).title()) is None:
                return None, False
            naive = datetime(int(day.group(3)), MONTHS[day.group(2).title()], int(day.group(1)))
    if naive.tzinfo is not None:
        return iso(naive), False
    # A stated day with no clock time is kept as that day; a naive timestamp with a clock time is read
    # as UTC and carries timezone NOT_STATED so the card cannot present it as an exact local minute.
    return iso(naive.replace(tzinfo=timezone.utc)), not TIME_MARK.search(value)


def stamps(raw: dict, *, published_basis: str, updated_basis: str) -> dict:
    """Keep the publisher's own two times apart, and say how precisely each was stated.

    ``updated`` is not a publication time. An Atom feed that carries only ``updated`` used to have
    that value silently copied into ``published_at``, which made an edited story look freshly
    published; it is still the best available stand-in, so it is carried with a basis that names it.
    """

    def resolve(names, basis):
        for name in names:
            value = (raw.get(name) or "").strip()
            date, day_only = parse_time(value)
            if not date:
                continue
            return {"at": date, "basis": basis + ":" + name,
                    "precision": "DATE_ONLY" if day_only else ("MINUTE" if TIME_MARK.search(value) else "DATE_ONLY"),
                    "timezone": "STATED" if not day_only and ZONE_MARK.search(value) else "NOT_STATED"}
        return None

    stated = resolve(published_basis and PUBLISHED_FIELDS, published_basis)
    revision = resolve(UPDATED_FIELDS, updated_basis)
    if stated is None and revision is not None:
        stated = {"at": revision["at"], "basis": revision["basis"] + "_AS_PUBLISHED_STAND_IN",
                  "precision": revision["precision"], "timezone": revision["timezone"]}
    return {"published_at": (stated or {}).get("at"), "published_at_basis": (stated or {}).get("basis", "NOT_STATED"),
            "published_at_precision": (stated or {}).get("precision", "NOT_STATED"),
            "published_at_timezone": (stated or {}).get("timezone", "NOT_STATED"),
            "publisher_updated_at": (revision or {}).get("at"),
            "publisher_updated_basis": (revision or {}).get("basis", "NOT_STATED")}

def stamp_value(value: str | None, basis: str) -> dict:
    """One source-provided time, labelled with where it came from and how precisely it was stated."""
    text = (value or "").strip()
    date, day_only = parse_time(text)
    if not date:
        return {"published_at": None, "published_at_basis": "NOT_STATED", "published_at_precision": "NOT_STATED",
                "published_at_timezone": "NOT_STATED"}
    return {"published_at": date, "published_at_basis": basis + (":day_only" if day_only else ""),
            "published_at_precision": "DATE_ONLY" if day_only else "MINUTE",
            "published_at_timezone": "STATED" if not day_only and ZONE_MARK.search(text) else "NOT_STATED"}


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
                        "source_url": link, **stamps(fields, published_basis="RSS", updated_basis="RSS"),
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
            self.current.update(stamp_value(attrs["datetime"], "TELEGRAM_MESSAGE_TIME"))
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
                                     "published_at_basis": self.current.get("published_at_basis", "NOT_STATED"),
                                     "published_at_precision": self.current.get("published_at_precision", "NOT_STATED"),
                                     "published_at_timezone": self.current.get("published_at_timezone", "NOT_STATED"),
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


EDGAR_FORMS = {"8-K", "8-K/A", "6-K", "6-K/A", "10-Q", "10-Q/A", "10-K", "10-K/A"}
EARNINGS_ITEMS = "2.02"


def _edgar_stamps(filing_date, acceptance) -> dict:
    """Acceptance time and filing day are different claims; EDGAR gives both and states neither zone."""
    if acceptance:
        try:
            naive = datetime.fromisoformat(str(acceptance))
        except ValueError:
            naive = None
        if naive is not None:
            if naive.tzinfo is None:
                try:
                    from zoneinfo import ZoneInfo
                    naive = naive.replace(tzinfo=ZoneInfo("America/New_York"))
                except Exception:
                    # Fixed-offset fallback: US daylight time runs roughly mid-March to early November.
                    naive = naive.replace(tzinfo=timezone(timedelta(hours=-4 if 3 < naive.month < 11 else -5)))
            return {"published_at": iso(naive), "published_at_basis": "EDGAR_ACCEPTANCE_DATETIME",
                    "published_at_precision": "MINUTE", "published_at_timezone": "ASSUMED_US_EASTERN"}
    if filing_date and re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(filing_date)):
        # A filing day is a day, not a minute: midnight UTC is only a sortable stand-in, so it is labelled.
        return {"published_at": iso(datetime.fromisoformat(str(filing_date)).replace(tzinfo=timezone.utc)),
                "published_at_basis": "EDGAR_FILING_DATE", "published_at_precision": "DATE_ONLY",
                "published_at_timezone": "NOT_STATED"}
    return {"published_at": None, "published_at_basis": "NOT_STATED", "published_at_precision": "NOT_STATED",
            "published_at_timezone": "NOT_STATED"}


def parse_edgar(payload: bytes) -> list[dict]:
    """Records are built only from fields EDGAR supplies; nothing is inferred or filled in."""
    data = json.loads(payload)
    if not isinstance(data, dict):
        raise SourceError("EDGAR_SHAPE_UNEXPECTED")
    cik = str(data.get("cik") or "")
    recent = (data.get("filings") or {}).get("recent") or {}
    forms = recent.get("form") or []
    if not isinstance(forms, list) or not forms:
        raise SourceError("EDGAR_NO_FILINGS_BLOCK")
    columns = {name: (recent.get(name) or []) for name in
               ("accessionNumber", "filingDate", "reportDate", "acceptanceDateTime", "primaryDocument", "primaryDocDescription", "items")}
    records = []
    for index, form in enumerate(forms):
        column = lambda name: str(columns[name][index]) if index < len(columns[name]) and columns[name][index] is not None else ""
        if form not in EDGAR_FORMS:
            records.append({"invalid": "FORM_OUTSIDE_REQUESTED_SET"})
            continue
        accession, primary = column("accessionNumber"), column("primaryDocument")
        url = None
        if cik and primary and re.fullmatch(r"\d{10}-\d{2}-\d{6}", accession):
            url = "https://www.sec.gov/Archives/edgar/data/%s/%s/%s" % (cik, accession.replace("-", ""), primary)
        description = plain(column("primaryDocDescription")) or form
        items = column("items")
        headline = "%s filing — %s" % (form, description) if description != form else "%s filing submitted to the SEC" % form
        if items:
            headline += " (Items %s)" % items
        lines = ["Form: " + form,
                 "Filed: " + (column("filingDate") or "date not stated"),
                 "Accepted: " + (column("acceptanceDateTime") or "time not stated") + " (US Eastern as published by EDGAR)",
                 "Period of report: " + (column("reportDate") or "not stated")]
        if items:
            lines.append("Items: " + items)
        if url:
            lines.append("Primary document: " + url)
        records.append({"key": (accession or "row%d" % index) + ":" + form + ":" + primary,
                        "headline": headline[:400], "summary": headline[:400],
                        "full_text": headline + "\n\n" + "\n".join(lines),
                        "source_url": url,
                        **_edgar_stamps(column("filingDate"), column("acceptanceDateTime")),
                        "origin_ref": url or ("edgar:" + accession + ":" + form),
                        "form": form, "items": items})
    return records


def manual_records(root: Path) -> list[dict]:
    """Owner-submitted material from `radar ingest`; stored locally, never fetched from a mailbox."""
    directory = root / "data" / "manual"
    if not directory.exists():
        return []
    records = []
    for path in sorted(directory.glob("*.json")):
        try:
            data = read_json(path)
        except (OSError, ValueError, json.JSONDecodeError):
            continue
        if not isinstance(data, dict) or not isinstance(data.get("title"), str) or not data["title"].strip():
            continue
        title = " ".join(data["title"].split())[:400]
        url = data.get("url") if isinstance(data.get("url"), str) and data["url"].startswith("https://") and safe_url(data["url"]) else None
        text = data.get("text") if isinstance(data.get("text"), str) and data["text"].strip() else None
        kind = data.get("kind") or ("PDF" if data.get("pdf_path") else "URL" if url else "TEXT")
        if kind == "PDF":
            body = (title + "\n\nOwner-submitted PDF stored at " + str(data.get("pdf_path")) +
                    ". Text extraction is not available in the stdlib+Pillow runtime, so only the owner-supplied title is carried.")
        else:
            body = text or title
        records.append({"key": str(data.get("id") or path.stem), "headline": title,
                        "summary": title if not text else " ".join(text.split())[:2000],
                        "full_text": body, "source_url": url,
                        **stamp_value(data.get("published_at") if isinstance(data.get("published_at"), str) else None,
                                      "OWNER_SUPPLIED"),
                        "origin_ref": url or ("manual:" + str(data.get("id") or path.stem)),
                        "publisher_hint": data.get("publisher") if isinstance(data.get("publisher"), str) and data["publisher"].strip() else None,
                        "manual_access": {"kind": kind, "note": data.get("access_note")}})
    return records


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
    # Two UNKNOWNs are different facts and are kept apart: a headline that matches no event rule was
    # never put through an assessment, while a hedged or negated claim was assessed and refused one.
    # Counting the second kind as "unassessed" would let the unassessed tally shrink without any
    # classification actually happening.
    unassessed = {"potential_impact": "UNKNOWN", "analysis_state": "NOT_ANALYSED",
                  "impact_explanation": "No registered event rule matched the captured claim, so no direction was assessed.",
                  "classification": {"method": "NONE", "reference": None, "evidence": []}}
    assessed_empty = {"potential_impact": "UNKNOWN", "analysis_state": "INSUFFICIENT_EVIDENCE",
                      "impact_explanation": "The captured claim does not support a reliable price-direction assessment.",
                      "classification": {"method": "NONE", "reference": None, "evidence": []}}
    if re.search(HEDGE, headline, re.I):
        return assessed_empty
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
        return unassessed
    directions = {hit[1] for hit in hits}
    impact = directions.pop() if len(directions) == 1 else "MIXED"
    return {"potential_impact": impact,
            # Analysis completion is its own dimension: matching a rule as neutral or mixed is not the
            # same position as having assessed nothing, and neither one is a missing data point.
            "analysis_state": {"MIXED": "MIXED", "NEUTRAL": "NEUTRAL"}.get(impact, "DIRECTIONAL"),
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
    "news.microsoft.com": "Microsoft", "blogs.microsoft.com": "Microsoft",
    "blog.ethereum.org": "Ethereum Foundation", "ethereum.org": "Ethereum Foundation",
    "cointelegraph.com": "Cointelegraph", "decrypt.co": "Decrypt",
    "apple.com": "Apple", "aboutamazon.com": "Amazon", "about.fb.com": "Meta",
    "nvidianews.nvidia.com": "NVIDIA", "ir.tesla.com": "Tesla", "tesla.com": "Tesla",
    "amd.com": "AMD", "tsmc.com": "TSMC", "broadcom.com": "Broadcom",
    "federalreserve.gov": "Federal Reserve", "bea.gov": "Bureau of Economic Analysis",
}


def publisher_name(record: dict, source: Source) -> str:
    """The outlet that wrote the story, kept separate from the feed that delivered it.

    Aggregator feeds (Yahoo Finance RSS) carry other outlets' articles, so the feed name
    is the discovery channel only; the article URL host names the publisher.
    """
    if record.get("publisher_hint"):
        return record["publisher_hint"]
    if source.kind == "PRIMARY":
        return source.name
    host = (urlsplit(record.get("source_url") or "").hostname or "").lower()
    host = host[4:] if host.startswith("www.") else host
    if host == "t.me":
        handle = (record.get("source_url") or "").rstrip("/").rsplit("/", 1)[0].rsplit("/", 1)[-1]
        return "@" + handle if handle else source.name
    return PUBLISHER_BY_HOST.get(host, host or source.name)


ORIGIN_PATTERNS = (
    r"[([]\s*(Reuters|Associated Press|AP|AFP|Bloomberg|PA Media|DPA|Kyodo)\s*[)\]]",
    r"\b(Reuters|Bloomberg|Associated Press|AFP)\s+(?:reports?|says|said|told)\b",
    r"\bsource\s*[:\-]\s*([A-Za-z][A-Za-z0-9' .&-]{2,28})",
    r"\boriginally (?:published|posted)(?:\s+(?:by|at|on|here))?\s+([A-Za-z][A-Za-z0-9' .&-]{2,28})",
    r"\bwith (?:additional )?reporting (?:from|by)\s+([A-Za-z][A-Za-z0-9' .&-]{2,28})",
)


def origin_claimed(*texts: str) -> str | None:
    """The origin a capture credits by name, or None. Never inferred from the outlet's habits.

    Without an explicit byline the pipeline cannot know whether a page holds its own reporting or a
    reprint, and saying so is the point: two outlets carrying one unstated origin is not two sources.
    """
    for text in texts:
        for pattern in ORIGIN_PATTERNS:
            match = re.search(pattern, text or "", re.I)
            if match:
                value = " ".join((match.group(1) if match.lastindex else match.group()).split()).strip(" .,-—–'\"")
                return value if value and value.lower() not in {"the", "a", "an", "this", "their"} else None
    return None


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
        # Each time is stored with the claim it rests on: which field it came from, whether the source
        # stated a clock time and a zone, and whether a publisher revision was ever stated at all.
        "published_at_basis": record.get("published_at_basis") or "NOT_STATED",
        "published_at_precision": record.get("published_at_precision") or "NOT_STATED",
        "published_at_timezone": record.get("published_at_timezone") or "NOT_STATED",
        "publisher_updated_at": record.get("publisher_updated_at"),
        "publisher_updated_basis": record.get("publisher_updated_basis") or "NOT_STATED",
        "provenance": {"PRIMARY": "PRIMARY_SOURCE", "NEWS": "NEWS_REPORT", "SOCIAL": "SOCIAL_RUMOUR"}[source.kind],
        "verification_state": "PROVENANCE_CHECKED" if source.kind == "PRIMARY" else "UNCHECKED",
        "verification_refs": [source.url] if source.kind == "PRIMARY" else [],
        "social_activity": None, "members": [{"source": source.name, "source_key": record["key"], "url": record["source_url"],
                                            "published_at": record["published_at"], "captured_at": captured, "full_text": record["full_text"]}],
        "dedup_evidence": "Exact declared origin/source identifier only; no independence inferred.",
    }
    result.update(classify(record["headline"], symbols))
    result.update(briefing_metadata(record, watchlist))
    if source.promoter:
        from . import promo as _promo
        result["selection"]["kind"] = "TOKEN_PROMOTION"
        result["selection"]["evidence"] = _promo.markers(record["headline"] + "\n" + record["summary"])
        result["selection"]["reference"] = "promoter-channel-v1"
    if record.get("form"):
        result["filing_form"] = record["form"]
        if record.get("items"):
            result["filing_items"] = record["items"]
    if record.get("manual_access"):
        result["manual_access"] = record["manual_access"]
    origin = origin_claimed(record["headline"], record["summary"], record["full_text"])
    result["provenance_chain"] = {
        "page_publisher": result["publisher"], "collected_from": source.name, "collected_from_id": source.id,
        "collected_via": "registered feed endpoint", "origin_claimed": origin,
        "origin_state": "STATED" if origin else "NOT_STATED",
        "syndicated": bool(origin) and origin.casefold() not in result["publisher"].casefold(),
        "note": ("The capture credits an origin by name." if origin else
                 "The capture states no origin, so this page may hold its own reporting or a reprint; outlets "
                 "carrying it cannot be counted as independent sources."),
        "reference": "provenance-chain-v1"}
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
        # The earliest observation and any stated publisher revision survive whichever copy leads the group.
        revisions = [stamp for stamp in (groups[key].get("publisher_updated_at"), alert.get("publisher_updated_at")) if stamp]
        if revisions:
            groups[key]["publisher_updated_at"] = max(revisions)
        groups[key]["dedup_evidence"] = "Same declared canonical origin; captures retained, not independent confirmations."
    return sorted(groups.values(), key=lambda a: a["story_id"])


def error_code(error: Exception) -> str:
    if isinstance(error, urllib.error.HTTPError):
        return "HTTP_" + str(error.code)
    if isinstance(error, (TimeoutError, urllib.error.URLError)):
        return "NETWORK_OR_TLS_FAILURE"
    if isinstance(error, ET.ParseError):
        return "MALFORMED_XML"
    if isinstance(error, json.JSONDecodeError):
        return "MALFORMED_JSON"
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
    # Conditional-request cache and the optional live stages only run on real fetches; an
    # injected test fetcher keeps the pipeline fully deterministic and offline.
    live = fetcher is fetch
    cache_path = root / "state" / "http_cache.json"
    cache = read_json(cache_path) if (live and cache_path.exists()) else {}
    if not isinstance(cache, dict):
        cache = {}
    active_fetch = (lambda source: fetch(source, cache)) if live else fetcher
    statuses, alerts, raw_ids = [], [], []
    for source_id in config["source_ids"]:
        source = SOURCES[source_id]
        record = previous["sources"].get(source_id, {})
        last = record.get("last_success_at")
        failures = record.get("consecutive_failures", 0)
        status = {"id": source_id, "name": source.name, "source_type": source.kind, "status": "FAILED", "attempted_at": captured,
                  "purpose": source.purpose or None,
                  "last_success_at": last, "records_scanned": None, "matched_records": 0, "omitted_records": 0,
                  "reason": None, "transport": "NOT_FETCHED", "parse_status": "NOT_ATTEMPTED",
                  "consecutive_failures": failures, "window_limited": True, "window_note": source.window_limited,
                  "oldest_publication": None, "newest_publication": None, "coverage_gap": None,
                  "coverage": "Latest public feed/preview only; not a complete historical or market-wide scan."}
        try:
            if source.parser == "manual":
                records = manual_records(root)
                status["transport"] = "LOCAL_FILES"
            else:
                try:
                    payload = active_fetch(source)
                    status["transport"] = "FETCHED"
                except SourceNotModified:
                    capture_path = root / record["raw_capture"] if record.get("raw_capture") else None
                    if capture_path and capture_path.exists():
                        payload = capture_path.read_bytes()
                        status["transport"] = "NOT_MODIFIED"
                    elif live:
                        # Nothing stored to re-parse: drop the conditional headers and refetch in full
                        # rather than failing a source the origin just confirmed is unchanged.
                        cache.pop(source.url, None)
                        payload = fetch(source, cache)
                        status["transport"] = "FETCHED"
                    else:
                        raise SourceError("NOT_MODIFIED_WITHOUT_LOCAL_CAPTURE")
                raw_id = digest({"source": source_id, "payload_hex": payload.hex()})
                raw_ids.append(raw_id)
                suffix = ".html" if source.parser == "telegram" else ".json" if source.parser == "edgar" else ".xml"
                raw_path = root / "data" / "raw" / (source_id + "-" + raw_id[:20] + suffix)
                atomic_write(raw_path, payload)
                status["raw_capture"] = str(raw_path.relative_to(root))
                if source.parser == "telegram":
                    records = parse_telegram(payload)
                elif source.parser == "edgar":
                    records = parse_edgar(payload)
                else:
                    records = parse_rss(payload)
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
            if status["transport"] == "NOT_MODIFIED":
                status["coverage"] = ("Origin answered a conditional request with HTTP 304: unchanged since the last "
                                      "successful fetch, so the stored capture was re-parsed and no bytes were transferred.")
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
    from . import extract
    access_summary = None
    if live and (config.get("content") or {}).get("enabled"):
        from . import content
        access_summary = content.enrich(unique, config, root)
    extract.annotate_all(unique)
    from . import promo
    promo_blocks = promo.digest(unique, config["watchlist"], {entry.id: entry.url for entry in SOURCES.values()})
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
                            "Briefing selection excludes teaser-only, title-only, truncated, oversized, promotional market-study and token-promotion captures; all remain in the report with exclusion reasons. Selected captured headline/summary text is not clipped in images.",
                            "No social baseline is collected; mentions are not spikes, trends or early signals.",
                            "Promoter-channel captures (promoter-channel-v1) are advertising for the channel's own paid signal service: they never become event cards, ticker pills or directional counts. Their aggregated figures are the channel's self-reported claims, never independently measured, and the analysis describes promotional pressure rather than recommending any token.",
                            "Exact-origin grouping does not prove that differently worded stories are independent.",
                            "Article follow-through is bounded and best-effort: each story carries an access level (FULL_TEXT, PREVIEW_ONLY, HEADLINE_ONLY, FAILED) and no detailed summary is ever generated from a headline alone.",
                            "Fact extraction copies passages from the captured text; values that are not stated stay missing and are never estimated, and prior readings are never labelled consensus.",
                            "Market context, when present, is optional provider-aggregated crypto price data with its own delay; it is never total market volume and never a recommendation."]}
    if access_summary is not None:
        feed["content_access"] = access_summary
    if promo_blocks:
        feed["promoter_channels"] = promo_blocks
    if live:
        from . import market
        feed["market_context"] = market.snapshot(config, now)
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
    if live:
        write_json(cache_path, dict(sorted(cache.items())[-400:]))
    return feed


METHOD_BY_PARSER = {
    "rss": "RSS/Atom feed fetch over HTTPS",
    "telegram": "Telegram public web-preview fetch",
    "edgar": "SEC EDGAR submissions JSON fetch with the SEC-identifying User-Agent",
    "manual": "Owner-submitted files under data/manual; no network fetch",
}


def registry(root: Path, status: dict | None) -> dict:
    """Every registered endpoint with its purpose, collection method and latest measured state."""
    measured = {entry.get("id"): entry for entry in ((status or {}).get("sources") or []) if isinstance(entry, dict)}
    config_path = root / "config.json"
    enabled = set()
    if config_path.exists():
        try:
            enabled = set(read_json(config_path).get("source_ids") or [])
        except (OSError, ValueError):
            enabled = set()
    entries = []
    for source in SOURCES.values():
        entry = measured.get(source.id) or {}
        entries.append({"id": source.id, "name": source.name, "purpose": source.purpose or None,
                        "type": source.kind, "method": METHOD_BY_PARSER.get(source.parser, source.parser),
                        "endpoint": source.url or "local files", "enabled": source.id in enabled,
                        "last_status": entry.get("status"), "last_success_at": entry.get("last_success_at"),
                        "last_reason": entry.get("reason")})
    for key, reason in DISABLED.items():
        entries.append({"id": key, "name": key, "purpose": "No authorized or verified public interface",
                        "type": None, "method": "none", "endpoint": None, "enabled": False,
                        "last_status": "DISABLED", "last_success_at": None, "last_reason": reason})
    return {"checked_at": (status or {}).get("checked_at"), "sources": entries,
            "note": "Statuses are the latest measured scan from this machine; DISABLED entries carry their exact measured failure and are never bypassed."}
