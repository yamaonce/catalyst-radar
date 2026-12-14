"""Promoter-channel analysis: what a token-shill channel pushes, never what to buy.

Reference: promoter-channel-v1. A promoter channel is a source whose posts are
advertising for its own paid signal service, so its captures never become event cards.
Every figure here is the channel's own claim, copied from the capture and never
independently measured; the analysis describes the channel's behaviour, not token merit.
"""

from __future__ import annotations

import re
from collections import Counter

from .model import timestamp

REFERENCE = "promoter-channel-v1"
# Telegram channels hide invisible bidi controls inside cashtags so the text cannot be searched.
# U+202A-U+202E are the embedding/override controls; U+2066-U+2069 are the isolates.
INVISIBLE = [0x200E, 0x200F, 0x202A, 0x202B, 0x202C, 0x202D, 0x202E, 0x2066, 0x2067, 0x2068, 0x2069, 0x00AD, 0x200B]
MARKS = dict.fromkeys(INVISIBLE, None)
MULTIPLIER = re.compile(r"is up\s+([\d.]+)\s*([X%])", re.I)
NEW_LISTING = re.compile(r"New Trending", re.I)
LEADERBOARD = re.compile(r"Top Early Trending", re.I)
ENTRY_SIGNAL = re.compile(r"Entry Signal", re.I)
UPSELL = re.compile(r"Join Premium|Called in Premium|Premium Now|best performing signals", re.I)
AGE = re.compile(r"Age:\s*([\d.]+\s*(?:[mhd]|min(?:ute)?s?))", re.I)
SECURITY = re.compile(r"Security:\s*(⚠️|✅|❌|🚫)")
HODLERS = re.compile(r"Hodls:\s*([\d,]+)", re.I)
BUNDLES = re.compile(r"Bundles:\s*([\d,]+)(?:[^%\d]*(\d+(?:\.\d+)?)%)?", re.I)
FAKE = re.compile(r"Fake:\s*\$\s?[\d.]+\s*[KMB]?\s*\[\s*(\d+(?:\.\d+)?)\s*%\s*\]", re.I)
LIQUIDITY = re.compile(r"(?:vLiq|Liq):\s*\$\s?([\d.]+)\s*([KMB]?)", re.I)
VOLUME = re.compile(r"Vol:\s*(?:1h|24h)?:?\s*\$\s?([\d.]+)\s*([KMB]?)", re.I)
PEAK = re.compile(r"🔝\s*\$\s?([\d.]+)\s*([KMB]?)")
CAP = re.compile(r"MC:\s*\$\s?([\d.]+)\s*([KMB]?)", re.I)
LEADER_ROW = re.compile(r"\$([A-Za-z][A-Za-z0-9]{1,9})\s*(?:•\s*([\d.]+\s*[X%]))?")
MULTIPLIER_HEAD = re.compile(r"is up", re.I)

SCALE = {"K": 1_000, "M": 1_000_000, "B": 1_000_000_000}
MAX_TOKEN_ROWS = 12


def clean(text: str) -> str:
    return (text or "").translate(MARKS).replace("—>", "->").replace("–>", "->")


def _number(match: re.Match | None) -> int | None:
    if not match:
        return None
    value = float(match.group(1)) * SCALE.get((match.group(2) or "").upper(), 1)
    return int(round(value))


def _first(pattern: re.Pattern, text: str) -> int | None:
    return _number(pattern.search(text))


def _key(name: str) -> str:
    """A channel writes the same coin as "$MOON" in a listing and "MOON" in a leaderboard row."""
    return name.strip().lstrip("$").casefold()


def _token_from_claim(text: str) -> str | None:
    head = clean(text).split(" is up ", 1)
    if len(head) < 2:
        return None
    name = re.sub(r"^[^\w]*", "", head[0]).strip()
    return name[:32] or None


def markers(text: str) -> list[str]:
    """Captured substrings that identify the post as promotion, for the selection evidence."""
    body = clean(text)
    found = []
    for pattern in (ENTRY_SIGNAL, re.compile(r"Join Premium", re.I), NEW_LISTING, LEADERBOARD):
        match = pattern.search(body)
        if match and match.group() not in found:
            found.append(match.group())
    return found[:2]


def parse_post(text: str) -> dict | None:
    """Structure one captured post; None when the post matches no known promoter form."""
    body = clean(text)
    if not body:
        return None
    flags = {"premium_upsell": bool(UPSELL.search(body)), "entry_language": bool(ENTRY_SIGNAL.search(body))}
    if NEW_LISTING.search(body):
        token = re.search(r"🔥\s*(.+?)\s+New Trending", body, re.S)
        security = SECURITY.search(body)
        bundles = BUNDLES.search(body)
        return {"form": "NEW_LISTING", "token": (token.group(1).strip()[:32] if token else None),
                "age": (AGE.search(body).group(1).strip() if AGE.search(body) else None),
                "security_flag": {"⚠️": "WARNING", "✅": "CLAIMED_CLEAN", "❌": "FAILED", "🚫": "FAILED"}.get(
                    security.group(1) if security else ""),
                "claimed_market_cap": _first(CAP, body), "claimed_peak": _first(PEAK, body),
                "claimed_liquidity": _first(LIQUIDITY, body), "claimed_volume_1h": _first(VOLUME, body),
                "claimed_fake_supply_pct": (float(FAKE.search(body).group(1)) if FAKE.search(body) else None),
                "claimed_holders": (int(HODLERS.search(body).group(1).replace(",", "")) if HODLERS.search(body) else None),
                "claimed_bundle_count": (int(bundles.group(1).replace(",", "")) if bundles else None),
                "claimed_bundle_concentration_pct": (float(bundles.group(2)) if bundles and bundles.group(2) else None),
                **flags}
    if LEADERBOARD.search(body):
        rows = [{"token": match.group(1), "claimed_multiple": match.group(2).strip() if match.group(2) else None}
                for match in LEADER_ROW.finditer(body) if match.group(1).upper() not in {"X", "TG", "WEB"}]
        return {"form": "LEADERBOARD", "tokens": rows[:12], "truncated_tokens": max(0, len(rows) - 12), **flags}
    if MULTIPLIER_HEAD.search(body):
        multiple = MULTIPLIER.search(body)
        pairs = re.findall(r"\$\s?([\d.]+)\s*([KMB]?)\s*->\s*\$\s?([\d.]+)\s*([KMB]?)", body, re.I)
        return {"form": "MULTIPLE_CLAIM", "token": _token_from_claim(body),
                "claimed_multiple": (multiple.group(1) + multiple.group(2).upper() if multiple else None),
                "claimed_from": (int(round(float(pairs[0][0]) * SCALE.get(pairs[0][1].upper(), 1))) if pairs else None),
                "claimed_to": (int(round(float(pairs[0][2]) * SCALE.get(pairs[0][3].upper(), 1))) if pairs else None),
                **flags}
    return None


def _published(alert: dict) -> str | None:
    return alert.get("published_at")


def digest(alerts: list[dict], watchlist: list[str] | None = None, channels: dict[str, str] | None = None) -> list[dict]:
    """One block per promoter channel present in this capture, built from its own posts."""
    watch = {symbol.upper() for symbol in (watchlist or [])}
    by_channel: dict[str, list[dict]] = {}
    for alert in alerts:
        if (alert.get("selection") or {}).get("kind") != "TOKEN_PROMOTION":
            continue
        by_channel.setdefault(alert["source_id"], []).append(alert)
    blocks = []
    for source_id, stories in sorted(by_channel.items()):
        posts, unparsed = [], 0
        for story in stories:
            parsed = parse_post(story.get("headline") or story.get("summary") or "")
            if parsed is None:
                unparsed += 1
                continue
            parsed["published_at"] = _published(story)
            parsed["url"] = story.get("source_url")
            posts.append(parsed)
        tokens: dict[str, dict] = {}

        def register(name: str | None, post: dict) -> None:
            key = _key(name) if name else ""
            if not key:
                return
            row = tokens.setdefault(key, {"token": name, "posts": 0, "forms": Counter(),
                                          "first_seen": post["published_at"], "last_seen": post["published_at"],
                                          "claimed_market_cap": None, "claimed_peak": None, "claimed_liquidity": None,
                                          "claimed_holders": None, "claimed_bundle_concentration_pct": None,
                                          "claimed_multiple": None, "claimed_from": None, "claimed_to": None,
                                          "security_flag": None, "upsell_posts": 0, "entry_language_posts": 0})
            row["posts"] += 1
            row["forms"][post["form"]] += 1
            row["first_seen"] = min(filter(None, [row["first_seen"], post["published_at"]]), default=post["published_at"])
            row["last_seen"] = max(filter(None, [row["last_seen"], post["published_at"]]), default=post["published_at"])
            for field in ("claimed_market_cap", "claimed_peak", "claimed_liquidity", "claimed_holders",
                          "claimed_bundle_concentration_pct", "claimed_multiple", "claimed_from", "claimed_to"):
                if post.get(field) is not None:
                    row[field] = post[field]
            if post.get("security_flag"):
                row["security_flag"] = post["security_flag"]
            row["upsell_posts"] += bool(post.get("premium_upsell"))
            row["entry_language_posts"] += bool(post.get("entry_language"))

        for post in posts:
            register(post.get("token"), post)
            for entry in post.get("tokens") or []:
                register(entry["token"], {**post, "claimed_multiple": entry.get("claimed_multiple")})
        times = sorted(time for time in (post["published_at"] for post in posts) if time)
        span_minutes = None
        if len(times) > 1:
            span_minutes = round((timestamp(times[-1]) - timestamp(times[0])).total_seconds() / 60)
        forms = Counter(post["form"] for post in posts)
        caps = [row["claimed_market_cap"] for row in tokens.values() if row["claimed_market_cap"]]
        rows = sorted(tokens.values(), key=lambda row: (-row["posts"], row["token"].casefold()))
        for row in rows:
            row["forms"] = dict(sorted(row["forms"].items()))
        security = Counter(row["security_flag"] for row in rows if row["security_flag"])
        blocks.append({
            "source_id": source_id, "channel": stories[0]["source_name"],
            "url": (channels or {}).get(source_id) or stories[0]["source_url"],
            "captured_posts": len(stories), "parsed_posts": len(posts), "unparsed_posts": unparsed,
            "window": {"oldest": times[0] if times else None, "newest": times[-1] if times else None,
                       "span_minutes": span_minutes},
            "posts_per_hour": (round(len(posts) * 60 / span_minutes, 1) if span_minutes else None),
            "forms": dict(sorted(forms.items())), "distinct_tokens": len(rows),
            "tokens": rows[:MAX_TOKEN_ROWS], "tokens_truncated": max(0, len(rows) - MAX_TOKEN_ROWS),
            "security_flags": {"warning": security.get("WARNING", 0), "claimed_clean": security.get("CLAIMED_CLEAN", 0),
                               "unstated": len(rows) - sum(security.values())},
            "upsell_posts": sum(bool(post.get("premium_upsell")) for post in posts),
            "entry_language_posts": sum(bool(post.get("entry_language")) for post in posts),
            "claimed_market_cap_range": ({"min": min(caps), "max": max(caps), "unit": "USD"} if caps else None),
            "watchlist_overlap": sorted({_key(row["token"]).upper() for row in rows if _key(row["token"]).upper() in watch}),
            "reference": REFERENCE,
            "notes": [
                "Every figure in this block is the channel's own claim copied from its post; none was independently "
                "measured, and the radar cannot confirm the tokens exist, are liquid, or traded at the stated values.",
                "The channel advertises a paid signal service, so its posts are promotion, not reporting; they are "
                "excluded from event cards, ticker pills and the directional story mix.",
                "This block describes promotional pressure and its risk markers. It is not a list of tokens to buy and "
                "contains no price target or recommendation.",
            ],
        })
    return blocks
