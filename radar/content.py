"""Bounded article follow-through: RSS is discovery, the article itself is the content.

Every story records an access level. Nothing here ever generates a detailed summary from a
headline alone, and retrieved page text stays untrusted evidence — it is stored, not executed.
"""
from __future__ import annotations

import urllib.request
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlsplit

from .model import iso, ranked, safe_url
from .net import tls_context
from .sources import MAX_BYTES, AllowedRedirect, SourceError, error_code, plain

ACCESS_LEVELS = ("FULL_TEXT", "PREVIEW_ONLY", "HEADLINE_ONLY", "FAILED")
DEFAULTS = {"enabled": True, "max_stories": 20, "timeout_seconds": 10,
            "full_text_chars": 1200, "preview_chars": 300}
USER_AGENT = "CatalystRadar/1.0 (information-only article reader; one bounded fetch per story)"
REFERENCE = "content-access-v1"


class _Meta(HTMLParser):
    """Canonical URL and og:site_name only; the rest of the page is treated as plain text."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.canonical = None
        self.site_name = None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "link" and (attrs.get("rel") or "").lower() == "canonical" and attrs.get("href"):
            url = attrs["href"].strip()
            if self.canonical is None and url.startswith("https://") and safe_url(url):
                self.canonical = url
        if tag == "meta":
            key = (attrs.get("property") or attrs.get("name") or "").lower()
            if key == "og:site_name" and attrs.get("content") and self.site_name is None:
                self.site_name = " ".join(attrs["content"].split())[:120]


def fetch_article(url: str, timeout: int = 10) -> bytes:
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.hostname:
        raise SourceError("ARTICLE_URL_NOT_HTTPS")
    opener = urllib.request.build_opener(AllowedRedirect(parts.hostname), urllib.request.HTTPSHandler(context=tls_context()))
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "text/html,application/xhtml+xml"})
    with opener.open(request, timeout=timeout) as response:
        payload = response.read(MAX_BYTES + 1)
    if len(payload) > MAX_BYTES:
        raise SourceError("ARTICLE_RESPONSE_TOO_LARGE")
    return payload


def enrich(alerts: list[dict], config: dict, root: Path, *, fetcher=fetch_article) -> dict:
    """Attach an access-level record to every story; failures never abort the collection."""
    options = {**DEFAULTS, **(config.get("content") or {})}
    if not options.get("enabled"):
        return {"enabled": False, "levels": dict.fromkeys(ACCESS_LEVELS, 0), "budget": 0,
                "reference": REFERENCE, "note": "Article follow-through disabled in configuration."}
    budget = int(options["max_stories"])
    timeout = int(options["timeout_seconds"])
    levels = dict.fromkeys(ACCESS_LEVELS, 0)
    retrieved = iso(datetime.now(timezone.utc))
    # Budget follows selection order, so the stories most likely to be displayed are read first.
    for alert in ranked(alerts):
        entry = {"reference": REFERENCE, "retrieved_at": retrieved}
        if alert["source_type"] == "SOCIAL":
            entry.update(access_level="PREVIEW_ONLY",
                         reason="SOCIAL_POST_CAPTURED_AS_POSTED; the post is complete but the channel is not verification")
        elif (alert.get("manual_access") or {}).get("kind") == "PDF":
            entry.update(access_level="FAILED",
                         reason=(alert.get("manual_access") or {}).get("note") or "PDF_TEXT_EXTRACTION_UNAVAILABLE_IN_STDLIB_RUNTIME")
        elif not alert.get("source_url"):
            entry.update(access_level="HEADLINE_ONLY", reason="NO_ARTICLE_LINK_CAPTURED")
        elif budget <= 0:
            has_preview = bool(alert.get("summary")) and alert["summary"] != alert["headline"]
            entry.update(access_level="PREVIEW_ONLY" if has_preview else "HEADLINE_ONLY",
                         reason="FETCH_BUDGET_EXHAUSTED; the feed capture is all that was retrieved")
        else:
            budget -= 1
            try:
                payload = fetcher(alert["source_url"], timeout)
                try:
                    html = payload.decode("utf-8")
                except UnicodeDecodeError:
                    html = payload.decode("utf-8", errors="replace")
                meta = _Meta()
                meta.feed(html)
                text = plain(html)
                chars = len(text)
                level = ("FULL_TEXT" if chars >= int(options["full_text_chars"])
                         else "PREVIEW_ONLY" if chars >= int(options["preview_chars"]) else "HEADLINE_ONLY")
                entry.update(access_level=level, chars_captured=chars, article_excerpt=text[:2000])
                if level == "HEADLINE_ONLY":
                    entry["reason"] = "PAGE_RETURNED_ALMOST_NO_TEXT; paywall, script-rendered page or stub"
                if meta.canonical:
                    entry["canonical_url"] = meta.canonical
                if meta.site_name:
                    entry["publisher_hint"] = meta.site_name
            except Exception as error:
                entry.update(access_level="FAILED",
                             reason=error_code(error) if isinstance(error, (OSError, ValueError, SourceError)) else "ARTICLE_FETCH_FAILURE")
        levels[entry["access_level"]] += 1
        alert["content"] = entry
    return {"enabled": True, "levels": levels, "budget": int(options["max_stories"]), "reference": REFERENCE,
            "note": "Bounded best-effort article follow-through; FAILED or HEADLINE_ONLY stories keep exactly what the feed captured and say so."}
