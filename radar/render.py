from __future__ import annotations

import hashlib
import io
import json
import math
import re
import struct
import unicodedata
from dataclasses import dataclass
from datetime import timezone
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from . import briefing, events, model, storage, web

WIDTH, HEIGHT = model.PAGE_WIDTH, model.SOURCE_PAGE_HEIGHT
MARGIN, INNER_WIDTH, CONTENT_BOTTOM = 54, 972, 1210
PALETTE = {
    "page": "#050C1B", "panel": "#0A162D", "border": "#1D3A70",
    "text": "#F1F5F9", "secondary": "#B5C4DC", "accent": "#38BDF8",
    "positive": "#34D399", "negative": "#FB7185", "social": "#FBBF24",
    "slate": "#E2E8F0", "muted": "#94A3B8", "chip": "#10233F", "chip_edge": "#1D3A70",
}
CARD_PER_PAGE, CARD_PAD, CARD_GAP = 3, 22, 20
MIN_SPLIT_ROWS = 4
COLLECTION_LABELS = {"OK": "Scan complete", "PARTIAL": "Some sources failed",
                     "FAILED": "Scan failed", "UNKNOWN": "Scan coverage unknown"}
CHIP_PAD_X, CHIP_GAP, CHIP_H = 13, 10, 36
FOOTER_RULE, FOOTER_LINES = 118, (100, 58)
CARD_CONTENT_BOTTOM = HEIGHT - FOOTER_RULE - 40
CONTINUATION_STRIP = 42
CARD_TYPE = {"ticker": 26, "badge": 24, "credibility": 22, "title": 40, "fact": 28, "field": 24, "stamp": 22}
CARD_GAPS = {"title": 16, "fact": 6, "fact_first": 10, "field": 12, "field_first": 16, "stamp": 12}
SECTIONS = {
    "positive": "Potential positive catalysts",
    "negative": "Potential negative catalysts",
    "other": "Watchlist & market news",
    "social": "Social mentions",
}
DEFAULT_LIMITS = {"positive": 4, "negative": 4, "other": 4, "social": 3, "events": 5, "background": 2}
FONT_PAIRS = (
    ("/System/Library/Fonts/Supplemental/Arial.ttf", "/System/Library/Fonts/Supplemental/Arial Bold.ttf"),
    ("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"),
    ("/usr/share/fonts/dejavu-sans-fonts/DejaVuSans.ttf", "/usr/share/fonts/dejavu-sans-fonts/DejaVuSans-Bold.ttf"),
)


def _cmap(path: Path) -> set[int]:
    data = path.read_bytes()
    table_count = struct.unpack_from(">H", data, 4)[0]
    cmap = None
    for index in range(table_count):
        tag, _, offset, _ = struct.unpack_from(">4sIII", data, 12 + index * 16)
        if tag == b"cmap":
            cmap = offset
            break
    if cmap is None:
        raise ValueError("FONT_UNICODE_CMAP_REQUIRED")
    supported = set()
    for index in range(struct.unpack_from(">H", data, cmap + 2)[0]):
        platform, encoding, offset = struct.unpack_from(">HHI", data, cmap + 4 + index * 8)
        if platform != 0 and not (platform == 3 and encoding in {1, 10}):
            continue
        base = cmap + offset
        fmt = struct.unpack_from(">H", data, base)[0]
        if fmt in {12, 13}:
            count = struct.unpack_from(">I", data, base + 12)[0]
            for group in range(count):
                first, last, glyph = struct.unpack_from(">III", data, base + 16 + group * 12)
                if last > 0x10FFFF:
                    raise ValueError("INVALID_FONT_CMAP")
                if fmt == 13 and not glyph:
                    continue
                supported.update(range(first + (glyph == 0), last + 1))
        elif fmt == 4:
            count = struct.unpack_from(">H", data, base + 6)[0] // 2
            ends = base + 14
            starts = ends + count * 2 + 2
            deltas = starts + count * 2
            offsets = deltas + count * 2
            for segment in range(count):
                first = struct.unpack_from(">H", data, starts + segment * 2)[0]
                last = struct.unpack_from(">H", data, ends + segment * 2)[0]
                delta = struct.unpack_from(">h", data, deltas + segment * 2)[0]
                jump = struct.unpack_from(">H", data, offsets + segment * 2)[0]
                for codepoint in range(first, min(last + 1, 0xFFFF)):
                    if jump:
                        address = offsets + segment * 2 + jump + (codepoint - first) * 2
                        glyph = struct.unpack_from(">H", data, address)[0]
                        glyph = (glyph + delta) & 0xFFFF if glyph else 0
                    else:
                        glyph = (codepoint + delta) & 0xFFFF
                    if glyph:
                        supported.add(codepoint)
    if not set(range(32, 127)).issubset(supported):
        raise ValueError("FONT_ASCII_GLYPHS_REQUIRED")
    return supported


class _Fonts:
    def __init__(self, regular: str | None, bold: str | None):
        default = next((pair for pair in FONT_PAIRS if all(Path(p).is_file() for p in pair)), None)
        if (not regular or not bold) and default is None:
            raise ValueError("TRUETYPE_REGULAR_AND_BOLD_FONTS_REQUIRED")
        self.paths = {"regular": Path(regular or default[0]).resolve(), "bold": Path(bold or default[1]).resolve()}
        self.cache = {}
        self.supported = {}
        self.replaced = set()
        self.info = {"glyph_policy": "Unsupported glyphs/control characters appear as [U+XXXX]; original report text is preserved."}
        for role, path in self.paths.items():
            font = self.get(role, 28)
            family, style = font.getname()
            self.supported[role] = _cmap(path)
            self.info[role] = {"path": str(path), "family": family, "style": style, "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
        if self.info["regular"]["sha256"] == self.info["bold"]["sha256"] or not any(weight in self.info["bold"]["style"].lower() for weight in ("bold", "black", "heavy", "demi")):
            raise ValueError("DISTINCT_ACTUAL_REGULAR_AND_BOLD_FONTS_REQUIRED")
        if any(weight in self.info["regular"]["style"].lower() for weight in ("bold", "black", "heavy", "demi")):
            raise ValueError("REGULAR_FONT_MUST_HAVE_REGULAR_WEIGHT")

    def get(self, role: str, size: int):
        key = role, size
        if key not in self.cache:
            self.cache[key] = ImageFont.truetype(str(self.paths[role]), size, layout_engine=ImageFont.Layout.BASIC)
        return self.cache[key]

    def safe(self, text: str, role: str) -> str:
        result = []
        for char in str(text):
            if char in "\n\r\t":
                result.append(" ")
            elif ord(char) in self.supported[role] and unicodedata.category(char) not in {"Cc", "Cf", "Cs"}:
                result.append(char)
            else:
                label = f"U+{ord(char):04X}"
                self.replaced.add(label)
                result.append(f"[{label}]")
        return " ".join("".join(result).split())

    def manifest(self) -> dict:
        return {**self.info, "unsupported_codepoints": sorted(self.replaced)}


@dataclass
class _Text:
    lines: list[str]
    boxes: list[tuple]
    size: int
    role: str
    color: str
    height: int
    step: int
    truncated: bool


class _Layout:
    def __init__(self, fonts: _Fonts):
        self.fonts = fonts
        self.measure = ImageDraw.Draw(Image.new("RGB", (1, 1)))

    def text(self, value, width, size=28, role="regular", color="secondary", max_lines=None) -> _Text:
        font = self.fonts.get(role, size)
        value = self.fonts.safe(str(value), role)

        def fits(text):
            box = self.measure.textbbox((0, 0), text, font=font)
            return max(box[2] - box[0], self.measure.textlength(text, font=font)) <= width

        lines, current, truncated = [], "", False
        for word in value.split():
            candidate = f"{current} {word}" if current else word
            if fits(candidate):
                current = candidate
                continue
            if current:
                lines.append(current)
                current = ""
            while word and not fits(word):
                low, high = 1, len(word)
                while low < high:
                    mid = (low + high + 1) // 2
                    if fits(word[:mid]):
                        low = mid
                    else:
                        high = mid - 1
                if not fits(word[:low]):
                    raise ValueError("TEXT_REGION_TOO_NARROW")
                lines.append(word[:low])
                word = word[low:]
                if max_lines and len(lines) > max_lines:
                    break
            current = word
            if max_lines and len(lines) >= max_lines:
                truncated = bool(current) or len(lines) > max_lines
                break
        if current:
            lines.append(current)
        if max_lines and (len(lines) > max_lines or truncated):
            lines = lines[:max_lines]
            suffix = " ..."
            while lines[-1] and not fits(lines[-1] + suffix):
                lines[-1] = lines[-1][:-1]
            lines[-1] = lines[-1].rstrip() + suffix
            truncated = True
        boxes = [self.measure.textbbox((0, 0), line, font=font) for line in lines]
        step = max([math.ceil(size * 1.2)] + [box[3] - box[1] + 5 for box in boxes])
        height = (len(lines) - 1) * step + (boxes[-1][3] - boxes[-1][1]) if lines else 0
        return _Text(lines, boxes, size, role, color, height, step, truncated)

    def draw(self, page, block: _Text, x, y, label, **metadata):
        if not block.lines:
            return
        font = self.fonts.get(block.role, block.size)
        draw = page["draw"]
        limit = page.get("height", HEIGHT)
        line_boxes = []
        for index, (line, box) in enumerate(zip(block.lines, block.boxes)):
            left, top, right, bottom = box
            line_y = y + index * block.step
            draw.text((x - left, line_y - top), line, font=font, fill=PALETTE[block.color])
            line_boxes.append([x, line_y, x + right - left, line_y + bottom - top])
        bbox = [x, y, max(box[2] for box in line_boxes), y + block.height]
        if not (0 <= bbox[0] <= bbox[2] <= WIDTH and 0 <= bbox[1] <= bbox[3] <= limit):
            raise ValueError("TEXT_OUTSIDE_CANVAS")
        page["blocks"].append({"kind": "text", "role": label, "bbox": bbox, "line_boxes": line_boxes,
                               "font_size": block.size, "font_role": block.role, "text": "\n".join(block.lines),
                               "truncated": block.truncated, **metadata})


def _time(value, zone=timezone.utc, year=True):
    if value is None:
        return "unknown"
    return model.timestamp(value).astimezone(zone).strftime("%d %b %Y %H:%M" if year else "%d %b %H:%M")


def _dual(value, year=True):
    if value is None:
        return "unknown (UTC / SGT)"
    return f"{_time(value, year=year)} UTC / {_time(value, model.SGT, year)} SGT"


def _count(value):
    return "unknown" if value is None else str(value)


def _freshness(feed, plain=False):
    fresh = feed.get("freshness") or {}
    age = fresh.get("age_seconds")
    age_text = "unknown" if age is None else f"{age // 3600}h {(age % 3600) // 60}m" if age >= 3600 else f"{age // 60}m {age % 60}s"
    policy = fresh.get("max_age_minutes")
    if plain:
        state = {"CURRENT": "Recent", "STALE": "Old: needs a new scan", "UNKNOWN": "Age not checked"}[fresh.get("state", "UNKNOWN")]
        collected = "Collection time unknown" if age is None else f"Collected {age_text} ago"
        limit = "Age limit unknown" if policy is None else f"Age limit {policy} min"
        return f"{state} · {collected} · {limit}"
    return f"{fresh.get('state', 'UNKNOWN')} · Capture age {age_text} · Limit {_count(policy)} min"


def _new_page(layout, feed, mix, displayed, omitted, first):
    image = Image.new("RGB", (WIDTH, HEIGHT), PALETTE["page"])
    page = {"image": image, "draw": ImageDraw.Draw(image), "blocks": [], "height": HEIGHT}
    page["draw"].rectangle((MARGIN, 24, MARGIN + 80, 29), fill=PALETTE["accent"])
    y = 43

    def line(text, label, size=28, role="regular", color="secondary", gap=8, max_lines=2):
        nonlocal y
        block = layout.text(text, INNER_WIDTH, size, role, color, max_lines)
        layout.draw(page, block, MARGIN, y, label)
        y += block.height + gap

    if feed["is_fixture"]:
        line(model.FIXTURE_LABEL, "fixture", color="social", role="bold", gap=12)
    line("Market Catalyst Radar", "brand", 48 if first else 34, "bold", "text", 12)
    line(f"Capture {_dual(feed['generated_at'], True)}", "capture")
    coverage = feed["coverage"]
    if first:
        line(f"Window UTC  {_time(coverage['start'])} — {_time(coverage['end'])}", "coverage")
    state = feed["collection"]["status"]
    active = [s for s in feed["collection"]["sources"] if s["status"] not in model.NON_FAILING_SOURCE_STATES]
    denied = sum(s["status"] == "DENIED_BY_ORIGIN" for s in feed["collection"]["sources"])
    disabled = len(feed["collection"]["sources"]) - len(active) - denied
    successful = sum(s["status"] == "OK" for s in active)
    sample = "Bounded sample" if coverage["completeness"] == "BOUNDED_SAMPLE" else "Coverage unknown"
    source_status = (f"Sources {successful}/{len(active)} OK" + (f" · {disabled} disabled" if disabled else "")
                     + (f" · {denied} blocked" if denied else ""))
    line(f"{COLLECTION_LABELS[state]} · {source_status}", "collection", color="accent" if state == "OK" else "social")
    if first:
        # A count alone hides which publisher went dark, so the sheet names it and says when it last worked.
        gap_sources, gap_labels, _ = _unread_sources(feed)
        if gap_sources:
            line("NOT READ: " + " · ".join(gap_labels[:2])
                 + (" · +%d more in the report" % (len(gap_labels) - 2) if len(gap_labels) > 2 else ""),
                 "source_gap", color="social")
    if first:
        line(f"{sample} · Scanned {_count(feed['counts']['raw_records_scanned'])} · Unique {len(feed['alerts'])} · Shown {displayed}", "counts")
    line(_freshness(feed), "freshness", color="social" if (feed.get("freshness") or {}).get("state") != "CURRENT" else "secondary", gap=14)
    if first:
        line("Classified story mix · Not market sentiment", "mix_title", role="bold", color="text", gap=12)
        bar_y = y
        page["draw"].rounded_rectangle((MARGIN, bar_y, WIDTH - MARGIN, bar_y + 12), radius=6, fill=PALETTE["border"])
        if mix["directional"]:
            positive_width = round(INNER_WIDTH * mix["positive"] / mix["directional"])
            if positive_width:
                page["draw"].rectangle((MARGIN, bar_y, MARGIN + positive_width - 1, bar_y + 12), fill=PALETTE["positive"])
            if positive_width < INNER_WIDTH:
                page["draw"].rectangle((MARGIN + positive_width, bar_y, WIDTH - MARGIN, bar_y + 12), fill=PALETTE["negative"])
        page["blocks"].append({"kind": "bar", "role": "story_mix", "bbox": [MARGIN, bar_y, WIDTH - MARGIN, bar_y + 12], "counts": dict(mix), "neutral": not mix["directional"]})
        y += 24
        label = f"{mix['positive']} positive / {mix['negative']} negative · Non-social only" if mix["directional"] else "No directional stories classified"
        line(label, "mix_denominator", gap=10)
        line(f"Excluded: {mix['social']} social · {mix['other']} mixed / neutral / unknown", "mix_excluded", gap=10)
        excluded = sum(model.briefing_copy(a)["exclusion_reason"] is not None for a in feed["alerts"])
        if excluded:
            line(f"{excluded} captures excluded by quality checks · Kept in report", "briefing_exclusions", gap=10)
    page["y"] = y + 12
    return page


def _story_reference(alert):
    # A display identifier, never a source-supplied path or executable link.
    return "R-" + hashlib.sha256(alert["story_id"].encode("utf-8")).hexdigest()[:10].upper()


GLOSSARY = (
    (r"\bvaluation\b", "Valuation = the value assigned to a business when negotiating a deal."),
    (r"\bHormuz\b", "Strait of Hormuz = a major route for oil shipments from the Persian Gulf."),
    (r"\bNY Fed\b", "NY Fed = Federal Reserve Bank of New York."),
    (r"(?<!NY )\bFed\b", "Fed = the US central bank."),
    (r"\bFOMC\b", "FOMC = the Fed's interest-rate policy committee."),
    (r"\bbln\b", "bln = billion."),
    (r"\bbid[- ]to[- ]cover\b", "Bid-to-cover = total bids divided by the amount offered."),
    (r"\bauction high yield\b", "Auction high yield = the highest accepted annualized rate."),
    (r"\bawards.{0,35}bids at high\b", "Awards at high = the percentage of bids accepted at that highest rate."),
    (r"\bbasis points?\b", "100 basis points = one percentage point."),
    (r"\bbuyback\b", "Buyback = a company purchasing its own shares."),
    (r"\b(?:stock|share|equity) warrants?\b", "Stock warrant = a right to buy new company shares under specified terms."),
)


def _card(layout, alert):
    width = INNER_WIDTH - 44
    copy = model.briefing_copy(alert)
    provenance = {"PRIMARY_SOURCE": "PRIMARY SOURCE", "NEWS_REPORT": "NEWS REPORT", "SOCIAL_RUMOUR": "SOCIAL / RUMOUR", "UNVERIFIED": "UNVERIFIED"}[alert["provenance"]]
    if model.section(alert) == "social":
        provenance = "SOCIAL / RUMOUR"
    checked = alert["verification_state"] == "CORROBORATED"
    symbols = "Mentions: " + " · ".join(alert["symbols"]) if alert["symbols"] else "No explicit symbol mentions"
    if not alert["symbols"] and alert.get("scope") == "MARKET_WIDE":
        symbols = "Market-wide news"
    fields = [
        ("symbols", f"{_story_reference(alert)} · {symbols}", 28, "bold", "accent"),
        ("provenance", f"{provenance} · {alert['source_name']}", 28, "regular", "secondary"),
        ("publication", f"Published {_dual(alert['published_at'])}", 28, "regular", "secondary"),
        ("fact_label", "WHAT HAPPENED · SOURCE CLAIM", 28, "bold", "accent"),
        ("headline", copy["headline"], 36, "bold", "text"),
    ]
    if copy["summary"]:
        fields.append(("summary", copy["summary"], 34, "regular", "text"))
    context = alert.get("context", {})
    impact = alert["potential_impact"]
    if impact != "UNKNOWN":
        fields.append(("explanation", f"Why it matters · {impact.title()}: {alert['impact_explanation']}", 34, "regular", "text"))
    if context.get("note"):
        fields.append(("context", f"Why it matters (context): {context['note']}", 34, "regular", "text"))
    elif impact == "UNKNOWN":
        fields.append(("context", "Why it matters: The captured text does not establish a specific business or market effect.", 34, "regular", "text"))
    terms = [meaning for pattern, meaning in GLOSSARY if re.search(pattern, copy["headline"] + " " + copy["summary"], re.I)]
    if terms:
        fields.append(("glossary", "Plain English: " + " ".join(terms), 34, "regular", "secondary"))
    uncertainty = context.get("uncertainty", "This source claim alone does not establish the eventual business or market effect.")
    if copy["detail_state"] == "HEADLINE_ONLY":
        uncertainty = "Only a headline was supplied; underlying detail was not captured. " + uncertainty
    elif copy["detail_state"] == "SOCIAL_POST":
        uncertainty = "Only the social post was captured, not its supporting sources. " + uncertainty
    fields.append(("uncertainty", "What remains uncertain: " + uncertainty, 34, "regular", "text"))
    direction = "Direction unassessed" if impact == "UNKNOWN" else f"Potential impact: {impact.title()} · Not a forecast"
    fields.extend([
        ("direction", direction, 28, "bold", "secondary"),
        ("verification", "Corroboration references recorded" if checked else "Not independently verified", 28, "regular", "secondary"),
    ])
    if alert["published_at"] is None:
        fields.append(("observation", f"First seen {_dual(alert['first_observed_at'])}", 28, "regular", "secondary"))
    blocks = [(name, layout.text(value, width, size, role, color)) for name, value, size, role, color in fields]
    return blocks, sum(block.height + 10 for _, block in blocks) + 26


def _glyph(fonts, role, char, fallback):
    return char if ord(char) in fonts.supported[role] else fallback


def _card_marks(fonts):
    return {"POSITIVE": (_glyph(fonts, "bold", "▲", "+"), "positive", "BULLISH"),
            "NEGATIVE": (_glyph(fonts, "bold", "▼", "-"), "negative", "BEARISH"),
            "MIXED": (_glyph(fonts, "bold", "◆", "±"), "social", "MIXED"),
            "WATCH": (_glyph(fonts, "bold", "◆", "♦"), "accent", "WATCH")}


def _item_story_ids(item) -> list[str]:
    """Quoted evidence references, or the story list an internally generated card already carries."""
    return briefing.story_ids(item) or list(item.get("story_ids") or [])


def _item_section(item, alerts) -> str:
    sections = {model.section(alerts[key]) for key in _item_story_ids(item) if key in alerts}
    return next(iter(sections)) if len(sections) == 1 else "other"


def _item_direction(item, alerts, marks):
    impacts = {alerts[key]["potential_impact"] for key in _item_story_ids(item)}
    state = ("POSITIVE" if impacts == {"POSITIVE"} else "NEGATIVE" if impacts == {"NEGATIVE"}
             else "MIXED" if impacts == {"POSITIVE", "NEGATIVE"} else "WATCH")
    marker, color, label = marks[state]
    return state, marker, color, label


PROVENANCE_STRENGTH = {"PRIMARY_SOURCE": 0, "NEWS_REPORT": 1, "UNVERIFIED": 2, "SOCIAL_RUMOUR": 3}


def _item_credibility(item, alerts, tally=None):
    ids = _item_story_ids(item)
    if any(model.section(alerts[key]) == "social" for key in ids):
        state, color = "SOCIAL / RUMOUR", "social"
    else:
        best = min(PROVENANCE_STRENGTH[alerts[key]["provenance"]] for key in ids)
        state, color = {0: ("OFFICIAL", "positive"), 1: ("REPORTED", "accent")}.get(best, ("UNVERIFIED", "social"))
    if tally:
        publisher = tally["tag"]
    else:
        ordered = sorted(ids, key=lambda key: (PROVENANCE_STRENGTH[alerts[key]["provenance"]], key))
        names = list(dict.fromkeys(alerts[key]["source_name"] for key in ordered))
        publisher = names[0] if len(names) == 1 else f"{names[0]} +{len(names) - 1}"
    return f"{state} · {publisher}", color


def _briefing_order(feed, alerts):
    items = feed["briefing"]["items"]

    def rank(index_item):
        index, item = index_item
        section = _item_section(item, alerts)
        return (1 if section == "social" else 0, 0 if item["priority"] == "LEAD" else 1, index)
    return [item for _, item in sorted(enumerate(items), key=rank)]


def _gate_split(ordered, cards):
    """Split authored themes into the ones the card selection kept and the ones its gate removed.

    A theme whose events were all withheld by `card-gate-v1` has no entry in any links message, so drawing
    it anyway would put a card on the sheet that the briefing's own source list never names.
    """
    kept = {tuple(card["story_ids"]) for card in cards}
    drawn = [item for item in ordered if tuple(_item_story_ids(item)) in kept]
    return drawn, [item for item in ordered if tuple(_item_story_ids(item)) not in kept]


def _chip(layout, text, size, role, color, edge):
    block = layout.text(text, INNER_WIDTH, size, role, color)
    if len(block.lines) > 1:
        raise ValueError("BRIEFING_CHIP_TEXT_TOO_LONG")
    box = block.boxes[0]
    return {"block": block, "label": " ".join(block.lines), "width": box[2] - box[0], "height": box[3] - box[1],
            "color": color, "edge": edge}


def _chip_rows(layout, chips, width):
    rows, row, x = [], [], 0
    for chip in chips:
        total = chip["width"] + CHIP_PAD_X * 2
        gap = CHIP_GAP if row else 0
        if row and x + gap + total > width:
            rows.append(row)
            row, x, gap = [], 0, 0
        row.append(chip)
        x += gap + total
    if row:
        rows.append(row)
    return rows


def _field(layout, label, value, width, size=26, label_color="accent", body_color="slate"):
    head = layout.text(label, width, size, "bold", label_color)
    if len(head.lines) > 1:
        raise ValueError("BRIEFING_LABEL_TOO_LONG")
    head_width = head.boxes[0][2] - head.boxes[0][0]
    body = layout.text(value, max(width - head_width - 10, 220), size, "regular", body_color)
    return {"head": head, "body": body, "head_width": head_width, "height": max(head.height, body.height)}


def _briefing_card(layout, item, alerts, marks, feed=None, selection=None, explained=False):
    inner = INNER_WIDTH - 2 * CARD_PAD
    state, marker, direction_color, direction_label = _item_direction(item, alerts, marks)
    social = _item_section(item, alerts) == "social"
    _, by_story = _event_lookups(feed or {})
    ids = _item_story_ids(item)
    event = next((by_story[key] for key in ids if key in by_story), None)
    fields = _event_fields(event, alerts[ids[0]] if ids and ids[0] in alerts else None,
                           model.timestamp(feed["generated_at"]) if feed else None)
    credibility, credibility_color = _item_credibility(item, alerts, fields.get("outlets"))
    card_id, anchor = (selection or {}).get("card_id"), (selection or {}).get("anchor")
    # A label the links message does not carry would send a reader looking for a section that never exists.
    card_label = "[%s · %s]" % (card_id, anchor) if card_id and anchor else "[NO LINK ENTRY]"
    cashtags, scope_labels, _ = _card_pills(alerts, ids)
    ticker_chips = [_chip(layout, text, CARD_TYPE["ticker"], "bold", "text", "accent") for text in cashtags]
    # A category label is not a security, so it never wears the cashtag treatment.
    ticker_chips += [_chip(layout, text, CARD_TYPE["ticker"], "bold", "secondary", "chip_edge") for text in scope_labels]
    if not ticker_chips:
        ticker_chips = [_chip(layout, "SOCIAL POST" if social else "NO NAMED TICKER",
                              CARD_TYPE["ticker"], "bold", "secondary", "chip_edge")]
    chips = _chip_rows(layout, ticker_chips
                       + [_chip(layout, f"{marker} {direction_label}", CARD_TYPE["badge"], "bold", direction_color, direction_color),
                           _chip(layout, credibility, CARD_TYPE["credibility"], "regular", credibility_color, "chip_edge")], inner)
    def text_row(label, block, gap):
        return {"kind": "text", "label": label, "block": block, "gap": gap, "height": block.height}

    rows = [{"kind": "chips", "rows": chips, "gap": 0, "height": len(chips) * (CHIP_H + 8) - 8},
            text_row("briefing_title", layout.text(item["title"], inner, CARD_TYPE["title"], "bold", "text"), CARD_GAPS["title"])]
    # The first card of a kind explains its read; later ones of the same kind carry the short line,
    # because repeating the caveat on every card is what made the sheet read as filler.
    if state == "WATCH":
        direction_text = (f"{marker} {direction_label} — no direction supported" if explained else
                          f"{marker} {direction_label} — the captured claim does not support a price direction")
    else:
        basis = ("classification of the captured text" if explained else _direction_basis(social))
        direction_text = f"{marker} {direction_label} — {basis}; not a forecast"
    rows.append(text_row("briefing_direction", layout.text(direction_text, inner, CARD_TYPE["fact"], "regular", direction_color),
                         CARD_GAPS["fact_first"]))
    answers = [("NEW FACT", fields.get("new_fact") or (item["facts"][0]["text"] if item["facts"] else None), "text"),
               ("WHO IT TOUCHES", fields.get("affected"), "accent"),
               ("HOW IT REACHES A NUMBER", fields.get("mechanism"), "slate"),
               ("WHY IT MAY MATTER", item["why_it_matters"], "accent"),
               ("STILL UNKNOWN", fields.get("gap") or item["uncertainty"], "social"),
               ("CHECK NEXT", _check_next(item, fields), "text")]
    for index, (label, value, color) in enumerate(a for a in answers if a[1]):
        gap = CARD_GAPS["field_first"] if index == 0 else CARD_GAPS["field"]
        field = _field(layout, label, value, inner, size=CARD_TYPE["field"], label_color=color)
        rows.append({"kind": "field", "label": "briefing_field", "gap": gap, "height": field["height"], "field": field})
    stamp_parts = [card_label, fields.get("timestamps") or "timestamps not recorded",
                   "%d captured report%s" % (len(ids), "" if len(ids) == 1 else "s")]
    stamp = layout.text(" · ".join(part for part in stamp_parts if part),
                        inner, CARD_TYPE["stamp"], "regular", "muted")
    rows.append(text_row("briefing_stamp", stamp, CARD_GAPS["stamp"]))
    if fields.get("rank"):
        rows.append(text_row("briefing_rank", layout.text(fields["rank"], inner, CARD_TYPE["stamp"], "regular", "secondary"), 6))
    return {"rows": rows, "height": CARD_PAD + _rows_height(rows) + CARD_PAD, "direction": direction_color,
            "state": state, "lead": item["priority"] == "LEAD", "social": social,
            "briefing_id": "B-" + model.digest(item)[:10].upper(), "evidence_story_ids": ids, "item": item}


def _rows_height(rows):
    return sum(row["height"] + row["gap"] for row in rows) - rows[0]["gap"]


def _frame_height(card, start, stop):
    rows = card["rows"][start:stop]
    if not rows:
        return 0
    return _rows_height(rows) + 2 * CARD_PAD + (CONTINUATION_STRIP if start else 0)


def _paint_frame(layout, page, card, top, rows, continued):
    left, right = MARGIN, WIDTH - MARGIN
    height = _rows_height(rows) + 2 * CARD_PAD + (CONTINUATION_STRIP if continued else 0)
    trace = {"briefing_id": card["briefing_id"], "section": "social" if card["social"] else "news",
             "priority": card["item"]["priority"]}
    page["draw"].rounded_rectangle((left, top, right, top + height), radius=16, fill=PALETTE["panel"],
                                   outline=PALETTE["border"], width=2)
    page["draw"].rounded_rectangle((left, top + 18, left + (7 if card["lead"] else 4), top + height - 18),
                                   radius=3, fill=PALETTE[card["direction"]])
    y = top + CARD_PAD
    if continued:
        block = layout.text(f"{card['briefing_id']} · Continued from the previous page", INNER_WIDTH - 2 * CARD_PAD,
                            22, "bold", "accent")
        layout.draw(page, block, left + CARD_PAD, y, "briefing_continuation", **trace)
        y += CONTINUATION_STRIP
    for row in rows:
        y += row["gap"]
        if row["kind"] == "chips":
            for chips in row["rows"]:
                x = left + CARD_PAD
                for index, chip in enumerate(chips):
                    box = [x, y, x + chip["width"] + 2 * CHIP_PAD_X, y + CHIP_H]
                    page["draw"].rounded_rectangle(box, radius=10, fill=PALETTE["chip"], outline=PALETTE[chip["edge"]], width=2)
                    page["blocks"].append({"kind": "chip", "role": "briefing_chip", "bbox": box, "label": chip["label"],
                                           "font_size": chip["block"].size, "font_role": chip["block"].role,
                                           "truncated": False, **trace})
                    layout.draw(page, chip["block"], x + CHIP_PAD_X, y + (CHIP_H - chip["block"].height) // 2,
                                "briefing_ticker" if index == 0 else "briefing_badge", **trace)
                    x = box[2] + CHIP_GAP
                y += CHIP_H + 8
            continue
        if row["kind"] == "text":
            layout.draw(page, row["block"], left + CARD_PAD, y, row["label"], **trace)
            y += row["height"]
            continue
        field = row["field"]
        layout.draw(page, field["head"], left + CARD_PAD, y, row["label"], **trace)
        layout.draw(page, field["body"], left + CARD_PAD + field["head_width"] + 10, y, row["label"] + "_body", **trace)
        y += row["height"]
    return top + height


def _slice_text(block, start, end):
    lines, boxes = block.lines[start:end], block.boxes[start:end]
    height = (len(lines) - 1) * block.step + boxes[-1][3] - boxes[-1][1]
    return _Text(lines, boxes, block.size, block.role, block.color, height, block.step, False)


def _tally_segments(marks, cards):
    counts = {state: sum(card["state"] == state for card in cards) for state in marks}
    states = ["POSITIVE", "NEGATIVE"] + (["MIXED"] if counts["MIXED"] else []) + ["WATCH"]
    return [(f"{counts[state]} {marks[state][2].title()} {marks[state][0]}", marks[state][1]) for state in states]


def _unread_sources(feed):
    """Sources this scan tried and could not read, with the last time each one worked.

    A disabled source was never attempted, so it stays out of the read fraction; a source the origin
    refused was attempted, so it counts as not read.
    """
    registered = feed["collection"]["sources"]
    attempted = [source for source in registered if source["status"] != "DISABLED"]
    unread = [source for source in attempted if source["status"] in {"FAILED", "DENIED_BY_ORIGIN"}]

    def label(source):
        last = source.get("last_success_at")
        return "%s (%s%s)" % (source["name"], source.get("reason") or source["status"],
                              " · last ok " + _time(last, model.SGT) + " SGT" if last else " · never succeeded")
    return unread, [label(source) for source in unread], len(attempted)


def _header_notes(feed, name_sources=False):
    notes = []
    state = (feed.get("freshness") or {}).get("state", "UNKNOWN")
    if state != "CURRENT":
        notes.append(_freshness(feed, plain=True).split(" · ")[0])
    collection = feed["collection"]["status"]
    if collection == "PARTIAL":
        notes.append("Some sources failed to read")
    elif collection == "FAILED":
        notes.append("Collection failed · themes may be incomplete")
    elif collection != "OK":
        notes.append("Source coverage unknown")
    # A scan can be healthy overall and still be blind on one publisher: that gap belongs above the
    # cards, not only in a footer line nobody reads, and it is never reported as success.
    blocked = [source for source in feed["collection"]["sources"] if source["status"] == "DENIED_BY_ORIGIN"]
    if blocked and collection == "OK":
        notes.append("%d source%s blocked by its own origin — coverage gap, not a quiet day" % (
            len(blocked), "" if len(blocked) == 1 else "s"))
    if name_sources:
        # The Pillow sheet has no footer detail line, so the header carries what the browser puts there.
        unread, labels, attempted = _unread_sources(feed)
        if unread:
            notes.append("%d/%d sources read · NOT READ: %s%s" % (
                attempted - len(unread), attempted, " · ".join(labels[:2]),
                " · +%d more in the report" % (len(labels) - 2) if len(labels) > 2 else ""))
    return notes


def _header_blocks(layout, feed, segments, notes, first):
    blocks = []
    y = 44
    if feed["is_fixture"]:
        block = layout.text(model.FIXTURE_LABEL, INNER_WIDTH, 26, "bold", "social")
        blocks.append({"block": block, "label": "fixture", "x": MARGIN, "y": y})
        y += block.height + 14
    if not first:
        block = layout.text("Market Catalyst Radar · continued", INNER_WIDTH, 28, "bold", "secondary")
        blocks.append({"block": block, "label": "brand", "x": MARGIN, "y": y})
        return blocks, y + block.height + 22
    brand = layout.text("MARKET CATALYST RADAR", 640, 36, "bold", "text")
    stamp = layout.text(_time(feed["generated_at"], model.SGT, True) + " SGT", INNER_WIDTH - 640, 24, "regular", "muted")
    blocks.append({"block": brand, "label": "brand", "x": MARGIN, "y": y})
    blocks.append({"block": stamp, "label": "capture_time", "x": WIDTH - MARGIN - (stamp.boxes[0][2] - stamp.boxes[0][0]), "y": y + 8})
    y += max(brand.height, stamp.height + 8) + 18
    x = MARGIN
    for index, (text, color) in enumerate(segments):
        if index:
            sep = layout.text("  ·  ", 200, 26, "regular", "muted")
            blocks.append({"block": sep, "label": "tally", "x": x, "y": y})
            x += sep.boxes[0][2] - sep.boxes[0][0]
        block = layout.text(text, INNER_WIDTH, 28, "bold", color)
        blocks.append({"block": block, "label": "tally", "x": x, "y": y})
        x += block.boxes[0][2] - block.boxes[0][0]
    y += 38
    marks = _card_marks(layout.fonts)
    read = model.direction_read(feed, marks["POSITIVE"][0], marks["NEGATIVE"][0])
    color = {"positive": "positive", "negative": "negative", "mixed": "accent"}.get(read["balance"], "secondary")
    block = layout.text(read["text"], INNER_WIDTH, 22, "bold", color)
    blocks.append({"block": block, "label": "direction", "x": MARGIN, "y": y, "counts": read["counts"],
                   "verdict": read["verdict"], "balance": read["balance"]})
    y += block.height + 12
    for note in notes:
        block = layout.text(note, INNER_WIDTH, 24, "bold", "social", 2)
        blocks.append({"block": block, "label": "warning", "x": MARGIN, "y": y})
        y += block.height + 8
    return blocks, y + 14


def _blank_page(height):
    image = Image.new("RGB", (WIDTH, height), PALETTE["page"])
    return {"image": image, "draw": ImageDraw.Draw(image), "blocks": [], "height": height}


def _plan_briefing_pages(cards, top_first, top_rest):
    pages, page, cursor = [], {"items": [], "starts": 0, "bottom": top_first}, top_first

    def close(next_top):
        nonlocal page, cursor
        page["bottom"] = cursor
        pages.append(page)
        page = {"items": [], "starts": 0}
        cursor = next_top

    for card in cards:
        rows, start = card["rows"], 0
        while start < len(rows):
            continued = start > 0
            if page["starts"] >= CARD_PER_PAGE and page["items"]:
                close(top_rest)
            while True:
                gap = CARD_GAP if page["items"] else 0
                head = 0 if continued or card.get("heading") is None else card["heading"].height + 12
                avail = CARD_CONTENT_BOTTOM - cursor - gap - head
                stop = len(rows)
                height = _frame_height(card, start, stop)
                if height > avail:
                    stop = next((end for end in range(len(rows) - 1, start, -1) if _frame_height(card, start, end) <= avail), start)
                    if stop - start < MIN_SPLIT_ROWS:
                        stop = start
                    if stop > start:
                        height = _frame_height(card, start, stop)
                    elif page["items"]:
                        close(top_rest)
                        continue
                    else:
                        raise ValueError("BRIEFING_TEXT_CANNOT_FIT")
                page["items"].append((card, start, stop, head, cursor + gap))
                cursor += gap + head + height
                break
            if not continued:
                page["starts"] += 1
            start = stop
    page["bottom"] = cursor
    pages.append(page)
    return pages


def _render_briefing_pages(layout, fonts, feed, output_dir, omitted):
    marks = _card_marks(fonts)
    alerts = {alert["story_id"]: alert for alert in feed["alerts"]}
    listed = (feed.get("events") or {}).get("events") or []
    # Same selection, numbering and gate as the browser sheet, so a card label means one thing
    # whichever engine drew the page, and a theme the gate removed is drawn by neither.
    selection = events.cards(feed) if listed else []
    anchors = {key: card for card in selection for key in card["story_ids"]}
    cards, told = [], set()
    ordered = list(_briefing_order(feed, alerts))
    if listed:
        ordered, _ = _gate_split(ordered, selection)
    for item in ordered:
        ids = _item_story_ids(item)
        pick = next((anchors[key] for key in ids if key in anchors), None)
        social = _item_section(item, alerts) == "social"
        state = _item_direction(item, alerts, marks)[0]
        key = "%s:%s" % (state, "social" if social else "news")
        cards.append(_briefing_card(layout, item, alerts, marks, feed, pick or {}, key in told))
        told.add(key)
    social = [card for card in cards if card["social"]]
    if social and len(social) < len(cards):
        social[0]["heading"] = layout.text("Online posts — not confirmed", INNER_WIDTH, 26, "bold", "social")
    notes = _header_notes(feed, name_sources=True)
    first_header = _header_blocks(layout, feed, _tally_segments(marks, cards), notes, True)
    rest_header = _header_blocks(layout, feed, [], notes, False)
    plan = _plan_briefing_pages(cards, first_header[1], rest_header[1])
    result = []
    for index, page in enumerate(plan, 1):
        height = min(HEIGHT, page["bottom"] + 40 + FOOTER_RULE)
        image = _blank_page(height)
        image["draw"].rectangle((MARGIN, 24, MARGIN + 80, 29), fill=PALETTE["accent"])
        for spec in (first_header if index == 1 else rest_header)[0]:
            layout.draw(image, spec["block"], spec["x"], spec["y"], spec["label"])
        for card, start, stop, head, y in page["items"]:
            if head:
                layout.draw(image, card["heading"], MARGIN, y, "section", section="social")
            _paint_frame(layout, image, card, y + head, card["rows"][start:stop], start > 0)
        image["draw"].line((MARGIN, height - FOOTER_RULE, WIDTH - MARGIN, height - FOOTER_RULE), fill=PALETTE["border"], width=2)
        if index == 1:
            # One archive pointer per briefing; later pages keep only the page stamp.
            reference = layout.text(f"{omitted} other {'story' if omitted == 1 else 'stories'} in the full report", INNER_WIDTH, 28, color="secondary")
            layout.draw(image, reference, MARGIN, height - FOOTER_LINES[0], "report_reference")
        stamp = layout.text(f"INFORMATION ONLY   /   PAGE {index:02d} OF {len(plan):02d}", INNER_WIDTH, 28, "bold", "accent")
        layout.draw(image, stamp, MARGIN, height - FOOTER_LINES[1], "page_number")
        buffer = io.BytesIO()
        image["image"].save(buffer, format="PNG", optimize=False, compress_level=9)
        filename = "catalyst_infographic.png" if index == 1 else f"catalyst_infographic_{index:03d}.png"
        result.append({"path": Path(output_dir) / filename, "data": buffer.getvalue(), "blocks": image["blocks"], "height": height})
    return result


def _empty_message(feed, key, total):
    if total:
        usable = sum(model.section(a) == key and model.briefing_copy(a)["exclusion_reason"] is None for a in feed["alerts"])
        if not usable:
            return f"{total} captures lack usable briefing detail; retained in the report."
        return f"{usable} eligible stories outside the display limit. See full report."
    status = feed["collection"]["status"]
    sources = feed["collection"]["sources"]
    relevant_types = {"SOCIAL"} if key == "social" else {"NEWS", "PRIMARY"}
    relevant = [source for source in sources if source.get("source_type") in relevant_types]
    kind = "Social" if key == "social" else "Non-social"
    denied = [source["name"] for source in relevant if source["status"] == "DENIED_BY_ORIGIN"]
    denied_note = (" " + ", ".join(denied) + " denied this network at its own edge policy, so that coverage is absent here."
                   if denied else "")
    if status in {"OK", "PARTIAL"} and any(source.get("source_type") for source in sources):
        if not relevant:
            return f"{kind} source coverage is unknown. No absence claim is possible."
        available = [source for source in relevant if source["status"] not in model.NON_FAILING_SOURCE_STATES]
        if not available:
            if denied:
                return ("Unavailable: " + ", ".join(denied) + " refused this network at their own edge policy. "
                        "No absence claim is possible.")
            return f"Unavailable: {kind.lower()} sources are disabled. No absence claim is possible."
        if not any(source["status"] == "OK" for source in available):
            return f"Unavailable: {kind.lower()} source captures failed or are unknown."
    if status == "OK":
        return "No matching stories in this successful sampled scan." + denied_note
    if status == "PARTIAL":
        return "No captured matches. Some sources unavailable; coverage is partial." + denied_note
    if status == "FAILED":
        return "Unavailable: collection failed. An empty section is not evidence of no news."
    return "Coverage unknown. No reliable absence claim is possible."


def _fence(value, language="text"):
    text = str(value)
    longest = max((len(match.group()) for match in re.finditer(r"`+", text)), default=0)
    delimiter = "`" * max(3, longest + 1)
    return f"{delimiter}{language}\n{text}" + ("" if text.endswith("\n") else "\n") + f"{delimiter}\n"


def _json(value):
    return _fence(json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False), "json")


def _time_inventory(value, path="feed"):
    result = []
    if isinstance(value, dict):
        for key, item in value.items():
            result.extend(_time_inventory(item, f"{path}.{key}"))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            result.extend(_time_inventory(item, f"{path}[{index}]"))
    elif isinstance(value, str) and re.match(r"^\d{4}-\d\d-\d\dT", value):
        try:
            timestamp = model.timestamp(value)
        except model.FeedError:
            pass
        else:
            result.append(f"{path}\n  UTC {timestamp.isoformat()}\n  SGT {timestamp.astimezone(model.SGT).isoformat()}")
    return result


def _money(value) -> str:
    if value is None:
        return "—"
    for threshold, suffix in ((1_000_000_000, "B"), (1_000_000, "M"), (1_000, "K")):
        if value >= threshold:
            return "$%s%s" % ("%g" % round(value / threshold, 1), suffix)
    return "$%d" % value


def _promo_markdown(blocks: list[dict]) -> list[str]:
    parts = []
    for block in blocks:
        forms, span = block.get("forms") or {}, (block.get("window") or {}).get("span_minutes")
        caps, security = block.get("claimed_market_cap_range") or {}, block.get("security_flags") or {}
        parts.append("## Promoter-channel pressure — %s\n" % block["channel"])
        parts.append("Captured from a channel that advertises its own paid signal service. Every figure below is the "
                     "channel's own claim copied from its posts, never independently measured, and this radar cannot "
                     "confirm the tokens exist, are liquid or traded at the stated values. This is promotional-pressure "
                     "monitoring, not a list of tokens to buy: no entry point, target or recommendation is stated or "
                     "implied, and these posts are excluded from event cards, ticker pills and the directional mix.\n")
        parts.append("- %s posts%s · %s distinct tokens · %s\n" % (
            block["parsed_posts"], (" across %s minutes (%s/hour)" % (span, block["posts_per_hour"])) if span else "",
            block["distinct_tokens"], " · ".join("%s %s" % (count, form.lower().replace("_", " "))
                                                 for form, count in sorted(forms.items()))))
        parts.append("- %s of %s posts carry entry-signal language · %s advertise the paid tier\n" % (
            block["entry_language_posts"], block["parsed_posts"], block["upsell_posts"]))
        if caps:
            parts.append("- claimed market caps %s–%s · security flags on new listings: %s warning, %s claimed clean, "
                         "%s unstated\n" % (_money(caps["min"]), _money(caps["max"]), security.get("warning", 0),
                                            security.get("claimed_clean", 0), security.get("unstated", 0)))
        bundles = [row["claimed_bundle_concentration_pct"] for row in block["tokens"]
                   if row.get("claimed_bundle_concentration_pct") is not None]
        if bundles:
            parts.append("- highest claimed bundle concentration %s%% of supply (a few wallets holding most of a "
                         "new token is a standard rug/dump marker, not proof of one)\n" % max(bundles))
        parts.append("- watchlist overlap: %s\n" % (", ".join(block["watchlist_overlap"])
                                                    if block["watchlist_overlap"] else "none of these tokens is on the watchlist"))
        if block["tokens"]:
            rows = ["| Token | Posts | Claimed cap | Claimed liq | Holders | Bundle % | Security |",
                    "|---|---|---|---|---|---|---|"]
            for row in block["tokens"]:
                rows.append("| %s | %s | %s | %s | %s | %s | %s |" % (
                    row["token"], row["posts"], _money(row.get("claimed_market_cap")),
                    _money(row.get("claimed_liquidity")), row.get("claimed_holders") or "—",
                    row.get("claimed_bundle_concentration_pct") if row.get("claimed_bundle_concentration_pct") is not None else "—",
                    {"WARNING": "⚠️ claimed risky", "CLAIMED_CLEAN": "✅ claimed clean"}.get(
                        row.get("security_flag") or "", "not stated")))
            parts.append("\n" + "\n".join(rows) + "\n")
        if block.get("tokens_truncated"):
            parts.append("\n%s further promoted tokens are in the capture archive below.\n" % block["tokens_truncated"])
        if block.get("unparsed_posts"):
            parts.append("\n%s captured posts matched no known promoter post shape and are kept unanalysed in the "
                         "archive; that is an analysis limit, not evidence they were clean.\n" % block["unparsed_posts"])
    return parts


def _events_markdown(feed) -> list[str]:
    """Every event in the layer, carded or not, with the evidence a card row compresses."""
    listed = (feed.get("events") or {}).get("events") or []
    if not listed:
        return []
    cards = {event_id: card for card in events.cards(feed) for event_id in card["event_ids"]}
    parts = ["## Event layer — one entry per underlying development\n",
             "Grouping folds repeat coverage of one development into a single entry; syndicated copies are article "
             "mentions inside it, never independent confirmation. Direction, evidence and relationship describe the "
             "captured claim, not a verified market outcome.\n"]
    for event in listed:
        card = cards.get(event["event_id"])
        parts.append("### %s — %s\n" % ("%s · %s" % (card["card_id"], card["anchor"]) if card else "not carded",
                                        event["headline"]))
        parts.append(_json({"development_state": event.get("development_state"), "update_status": event.get("update_status"),
                            "display_state": event.get("display_state"), "change_kind": event.get("change_kind"),
                            "evidence_status": event.get("evidence_status"), "relationship": event.get("relationship"),
                            "possible_impact": event.get("potential_impact"), "section": event.get("section"),
                            "symbols": event.get("symbols"), "indirect_symbols": event.get("indirect_symbols"),
                            "topics": event.get("topics"), "age": event.get("age_text"),
                            "published_at_basis": event.get("published_at_basis"),
                            "published_at_precision": event.get("published_at_precision"),
                            "publisher_updated_at": event.get("publisher_updated_at") or "NOT STATED",
                            "included_in_brief_at": event.get("included_in_brief_at"),
                            "time_flags": event.get("time_flags"), "analysis_state": event.get("analysis_state"),
                            "card_review": (event.get("card_review") or {}).get("reasons") or []}))
        for change in event.get("what_changed") or []:
            parts.append("- What changed: %s\n" % change)
        research = event.get("research") or {}
        labels = (("new_fact", "NEW FACT"), ("affected", "WHO IT TOUCHES"), ("mechanism", "HOW IT REACHES A NUMBER"),
                  ("materiality_gap", "STILL UNKNOWN"), ("next_check", "CHECK NEXT"))
        for key, label in labels:
            if research.get(key):
                parts.append("- %s: %s\n" % (label, research[key]))
        if research:
            parts.append("- Claim binding: rows above come from record %s of event %s; mechanism evidence from %s\n"
                         % (research.get("new_fact_story_id"), event["event_id"],
                            ", ".join(research.get("mechanism_story_ids") or []) or "no matched line"))
        reason = (event.get("materiality") or {}).get("reason")
        if reason:
            parts.append("- %s\n" % reason)
        parts.append("- %s\n" % events.timestamps_line(event))
        basis = (event.get("evidence_basis"), event.get("relationship_basis"), event.get("confirmation_note"))
        for note in basis:
            if note:
                parts.append("- %s\n" % note)
        outlets = event.get("outlets") or {}
        if outlets.get("outlets"):
            parts.append("- Outlet chain: %s (%s, %s)\n" % (", ".join(outlets["outlets"]), outlets.get("tag"),
                                                            outlets.get("origin_state")))
        for member in event.get("sources") or []:
            alert = (feed.get("alerts") and
                     next((a for a in feed["alerts"] if a["story_id"] == member.get("story_id")), None)) or {}
            chain = alert.get("provenance_chain") or {}
            if chain:
                parts.append("- Chain for %s: page publisher %s → collected from %s → origin credited %s\n"
                             % (member.get("story_id"), chain.get("page_publisher"), chain.get("collected_from"),
                                chain.get("origin_claimed") or "none stated"))
        figures = event.get("figures") or []
        if figures:
            parts.append("- Captured figures: %s\n" % "; ".join(
                "%s (%s, credited %s)" % (fact["value"], fact["kind"].lower(), fact["attribution"].lower())
                for fact in figures))
    withheld = (feed.get("events") or {}).get("withheld") or []
    if withheld:
        parts.append("\n## Cards withheld by the evidence gate\n\n"
                     "The gate only checks that a card is traceable to its own capture, so a withheld card is a "
                     "presentation failure, not a judgement that the news is false. The development stays in the "
                     "list above with its evidence.\n")
        for entry in withheld:
            parts.append("- %s (%s): %s\n" % (entry["headline"], entry["event_id"], ", ".join(entry["reasons"]) or "no reason recorded"))
    return parts


def _report(feed, selected, mix, fonts, limits, displayed, omitted):
    parts = ["# Market Catalyst Radar\n", "Information only. No recommendations, orders, price targets or probability forecast.\n",
             model.direction_read(feed)["text"] + "\n",
             "The verdict counts only stories a classification rule matched; it is not a forecast and not market-wide sentiment.\n"]
    if feed["is_fixture"]:
        parts.append(f"**{model.FIXTURE_LABEL}**\n")
    if "briefing" in feed:
        alerts_by_id = {alert["story_id"]: alert for alert in feed["alerts"]}
        card_numbers = {"B-" + model.digest(item)[:10].upper(): index
                        for index, item in enumerate(_briefing_order(feed, alerts_by_id), 1)}
        parts.extend(["## Concise briefing — Qoder synthesis\n", "Agent-written paraphrases of captured source claims, not independently verified facts. Context is explanatory, not a price forecast. Exact quotes and the original captures follow. Quote matching verifies traceability, not whether a paraphrase is correct. Multiple reports do not prove independent confirmation.\n"])
        for item in feed["briefing"]["items"]:
            reference = "B-" + model.digest(item)[:10].upper()
            parts.extend([f"### {reference} — Card {card_numbers[reference]} — {SECTIONS[briefing.item_section(item, alerts_by_id)]}\n", _fence(item["title"])])
            for fact in item["facts"]:
                parts.extend(["#### What happened — attributed claim\n", _fence(fact["text"])])
            parts.extend(["#### Editorial priority — not a trading signal\n", _fence(item["priority"]),
                          "#### Why included — Qoder judgement\n", _fence(item["why_selected"]),
                          "#### What could change — Qoder analysis\n", _fence(item["why_it_matters"]),
                          "#### Watch next — evidence checkpoint\n", _fence(item["watch_next"]),
                          "#### Still unclear\n", _fence(item["uncertainty"])])
        parts.append("## Synthesis evidence and attribution\n")
        for item in feed["briefing"]["items"]:
            reference = "B-" + model.digest(item)[:10].upper()
            parts.append(f"### {reference} — Card {card_numbers[reference]}\n")
            for fact in item["facts"]:
                for ref in fact["evidence"]:
                    alert = alerts_by_id[ref["story_id"]]
                    parts.extend([f"#### Evidence — {_story_reference(alert)}\n", _fence(ref["quote"]),
                                  _json({"story_id": alert["story_id"], "source": alert["source_name"], "url": alert["source_url"], "published": _dual(alert["published_at"]), "provenance": alert["provenance"]})])
    if feed.get("events"):
        parts.extend(_events_markdown(feed))
    parts.extend(["## Reader's briefing\n", "The selected source records below retain the complete captured headline and summary, followed by explanatory context and limits. Feed/post text is not necessarily the full article. Missing details are not invented.\n"])
    exclusions = [{"story_id": a["story_id"], "reason": model.briefing_copy(a)["exclusion_reason"]} for a in feed["alerts"] if model.briefing_copy(a)["exclusion_reason"]]
    alerts_by_id = {alert["story_id"]: alert for alert in feed["alerts"]}
    events_by_id = {event["event_id"]: event for event in (feed.get("events") or {}).get("events") or []}
    story_events = {story: event for event in events_by_id.values() for story in event["story_ids"]}
    for key, alerts in selected.items():
        for alert in alerts:
            copy = model.briefing_copy(alert)
            context = alert.get("context", {})
            terms = [meaning for pattern, meaning in GLOSSARY if re.search(pattern, copy["headline"] + " " + copy["summary"], re.I)]
            why = ((alert["impact_explanation"] + "\n\n" if alert["potential_impact"] != "UNKNOWN" and context.get("note") else "")
                   + context.get("note", ""))
            event = story_events.get(alert["story_id"])
            unknown = ({"HEADLINE_ONLY": "Only a headline was supplied; underlying detail was not captured. ",
                        "SOCIAL_POST": "Only the social post was captured, not its supporting sources. "}.get(copy["detail_state"], "")
                       + (event["confirmation_note"] if event else
                          context.get("uncertainty", "This claim alone does not establish the eventual business or market effect.")))
            parts.extend([f"### {_story_reference(alert)} — {SECTIONS[key]}\n",
                          "#### What happened — source claim\n", _fence(copy["headline"] + ("\n\n" + copy["summary"] if copy["summary"] else "")),
                          *(["#### Why it matters — context, not a forecast\n", _fence(why)] if why.strip() else []),
                          *(["#### Plain English\n", _fence(" ".join(terms))] if terms else []),
                          "#### What remains uncertain\n",
                          _fence(unknown),
                          _json({"source": alert["source_name"], "provenance": alert["provenance"], "verification": alert["verification_state"],
                                 "published": _dual(alert["published_at"]), "source_url": alert["source_url"], "potential_impact": alert["potential_impact"]})])
    tier_rows = _tier_rows(feed, alerts_by_id, {alert["story_id"] for alerts in selected.values() for alert in alerts})
    digest = [row for row in tier_rows if row["kind"] == "digest"]
    unverified = [row for row in tier_rows if row["kind"] == "unverified"]
    if digest:
        parts.extend(["## Background digest — analysis, opinion and older context\n",
                      "Listed rather than carded: context, commentary and older reporting, each labelled by kind. Complete text is in the archive below.\n"])
        parts.extend(["- **%s** %s — %s\n" % (row["label"], row["headline"], row["source"]) for row in digest])
    if unverified:
        parts.extend(["## Unverified claims — attribution and the missing evidence\n",
                      "Each claim keeps its carrier and names exactly which evidence is absent. Repetition does not confirm it.\n"])
        parts.extend(["- %s — %s · %s\n" % (row["headline"], row["source"], events_by_id[row["event_id"]]["confirmation_note"])
                      for row in unverified])
    if feed.get("promoter_channels"):
        parts.extend(_promo_markdown(feed["promoter_channels"]))
    parts.extend(["## Captures not suitable for a standalone briefing\n", _json(exclusions),
                  "These records remain in the complete capture archive below; exclusion does not mean that no news occurred.\n"])
    parts.extend([
        "## Capture, coverage and selection\n",
        _json({key: value for key, value in feed.items() if key not in {"alerts", "collection"}}),
        _json({"content_id": model.content_id(feed), "display_limits": limits, "displayed_stories": displayed,
               "omitted_stories": omitted, "full_feed_story_mix": mix}),
        "The classified-story mix denominator is positive plus negative **non-social** deduplicated stories in the complete feed, before display selection. Social and mixed/neutral/unknown stories are excluded. This is not market-wide sentiment or a forecast. A zero denominator is neutral.\n",
        "## Ranking and interpretation convention\n",
        ("Qoder selects up to six evidence-linked themes from the captured candidates. Every theme requires an editorial priority, a reason for inclusion, a possible consequence and an evidence checkpoint. LEAD and WATCH rank attention, not price direction, truth or confidence. Structural validation cannot prove that the reasoning is sound or the story is worthwhile; those require editorial review. The image selection contains the original records cited by those themes, rather than applying the default per-section source-card limits. Combining related reports into a theme does not change source records, classifications or deduplication, and does not establish independent confirmation. No calibrated score, materiality estimate or probability is invented.\n" if "briefing" in feed else
         "Image event cards are selected by the materiality rank over the event layer (materiality-rank-v1): a new factual development outranks commentary, direct watchlist relevance outranks topic exposure, specific captured financial or operational consequences outrank general claims, primary-source or multi-outlet evidence outranks a single unverified claim, a fresh underlying development outranks an older one re-captured today, and a meaningful change since the last briefing outranks a repeat. The card's Prioritised line names which criteria fired; ties fall back to recency. Display limits still cap how many cards an image shows, and the full event layer stays in this report either way. This ranks attention, not price direction, truth or confidence. Per-section source lists below use model.ranked: market-study promotions last, explicit headline symbols or evidenced market-wide scope preferred, then reported news over commentary, publication time descending (unknown time uses epoch zero), PRIMARY_SOURCE provenance and story_id ascending. Watchlist/market news and social selection prefer distinct company/topic groups before filling remaining slots; this is display diversity, not deduplication. No calibrated score, materiality estimate or probability is invented: the materiality rank is a transparent ordering of named criteria, not a measured impact estimate. Deduplication and update evidence are retained in origin/member records; the renderer does not regroup or reclassify them.\n"),
        "Social/rumour stories appear exclusively in Social mentions, even with a directional interpretation. Selected mixed, neutral and unknown non-social stories appear in Watchlist & market news without forcing a direction; the remainder stay in this report. Classification method and reference are reproduced for each story. Optional context notes explain topic relevance, not a directional forecast. Symbols are explicit source mentions, not asserted causal targets. PRIMARY SOURCE describes provenance, not certainty of a price effect; verification is separate and its references are retained. No social spike or trend is inferred from missing measurements.\n",
        ("Each card below carries a stable B- theme reference and the Card number shown by image order (Card 1 is the first card on the first image). Synthesis evidence maps it to R- source-story references, exact captured quotes, source URLs and publication dates. Complete source text and member captures remain below; no URL is fetched by the renderer.\n" if "briefing" in feed else "Each image card carries a stable R- story reference. Find that reference below for the complete source text, source URL and member captures; no URL is fetched by the renderer.\n"),
        "## Retrieval access and content types\n",
        _json([{"story": _story_reference(alert),
                "access_level": (alert.get("content") or {}).get("access_level"),
                "access_reason": (alert.get("content") or {}).get("reason"),
                "canonical_url": (alert.get("content") or {}).get("canonical_url"),
                "publisher_hint": (alert.get("content") or {}).get("publisher_hint"),
                "content_type": (alert.get("extraction") or {}).get("content_type"),
                "content_type_basis": (alert.get("extraction") or {}).get("content_type_basis")}
               for alert in feed["alerts"] if alert.get("content") or alert.get("extraction")]),
        "Access level records what was actually retrieved per story; FAILED and HEADLINE_ONLY stories keep exactly what the feed captured and say so. Content type describes the kind of capture, not whether the underlying event is new.\n",
        "## Source statuses and collection evidence\n", _json(feed["collection"]),
        "## Limitations\n", _json(feed.get("limitations", [])),
        "Collection is a bounded sample, not exhaustive market coverage. Unknown counts and unavailable timestamps remain unknown. Capture age is assessed by the caller under the recorded freshness policy; a recent capture does not imply a recent publication. The renderer does not reassess age or substitute a new clock time.\n",
        _fence(_freshness(feed)),
    ])
    state = feed["collection"]["status"]
    parts.append({"OK": "The enabled sampled sources completed successfully; empty sections indicate no captured matching stories, not no market news.\n",
                  "PARTIAL": "Some sources were unavailable. Empty sections cannot establish absence of stories.\n",
                  "FAILED": "Collection failed. This is an unavailable-data briefing, not a successful no-news scan.\n",
                  "UNKNOWN": "Collection coverage is unknown. No absence claim is supported.\n"}[state])
    parts.extend([
        (f"{displayed} source records inform {len(feed['briefing']['items'])} agent-written themes; {omitted} records are not cited in those themes. Images contain concise paraphrases, not the complete original source text. All {len(feed['alerts'])} records and all member captures remain below.\n" if "briefing" in feed else f"{omitted} stories are not displayed in images because of briefing-quality checks, section eligibility or configured display limits; all {len(feed['alerts'])} stories and all member captures are retained below. Selected headline and summary text is preserved across image continuations without ellipsis clipping. It is the complete captured feed/post text for those fields, not a claim of full-article access.\n"),
        "### Text safety and font coverage\n",
        "All external text, source URLs, account names and metadata are inert literal data in dynamically delimited code fences, not instructions or active HTML/Markdown. No stored link is fetched. The original Unicode text is preserved here. Unsupported image glyphs and control characters use visible [U+XXXX] labels rather than missing-glyph boxes or silent removal. Image whitespace is normalised; source whitespace is retained below.\n",
        _json(fonts),
        "## Timestamps in UTC and SGT\n", _fence("\n".join(_time_inventory(feed))),
        "## Searchable archive — complete stories and member captures\n",
    ])
    selected_ids = {alert["story_id"] for alerts in selected.values() for alert in alerts}
    for index, alert in enumerate(model.ranked(feed["alerts"]), 1):
        key = model.section(alert)
        parts.append(f"### Story {index:03d} — {_story_reference(alert)} — {SECTIONS[key]}\n")
        parts.append(("Cited in the image synthesis; original text below.\n" if "briefing" in feed else "Displayed in images.\n") if alert["story_id"] in selected_ids else "Full-report only.\n")
        for field, heading in (("headline", "Headline"), ("summary", "Source summary (not independently verified)"), ("impact_explanation", "Supplied impact explanation"), ("full_text", "Complete captured text — not necessarily a full article")):
            parts.extend([f"#### {heading}\n", _fence(alert[field])])
        parts.extend(["#### Provenance, source URL, classification and all remaining metadata\n",
                      _json({key: value for key, value in alert.items() if key not in {"headline", "summary", "impact_explanation", "full_text", "members"}})])
        for member_index, member in enumerate(alert["members"], 1):
            parts.extend([f"#### Member capture {member_index:03d}\n", _json(member)])
            if isinstance(member, dict) and isinstance(member.get("full_text"), str):
                parts.append(_fence(member["full_text"]))
    return "\n".join(parts)


TIER_ORDER = ("WIRE", "AGGREGATOR", "RUMOR")
TIER_TAG = {"AGGREGATOR": "UNCONFIRMED", "RUMOR": "RUMOR"}
DEFAULT_RENDER = {"engine": "auto", "cards": 5, "css_width": web.CSS_WIDTH, "scale": web.SCALE}


SHORT_PUBLISHER = {"Yahoo Finance": "Yahoo", "Guardian Business": "Guardian", "Bank of England": "BoE"}


def _publisher(name: str) -> str:
    base = (name.split(" / ")[0] or name).replace(" RSS", "").strip()
    base = re.sub(r"^Telegram\s+", "", base)
    return SHORT_PUBLISHER.get(base, base)


def _alert_tier(alert: dict) -> str:
    tier = alert.get("credibility", {}).get("tier")
    if tier in TIER_ORDER:
        return tier
    return "RUMOR" if model.section(alert) == "social" else "WIRE"


def _direct_symbols(alert: dict) -> set[str]:
    selection = alert.get("selection", {})
    direct = set(selection.get("headline_symbols") or [])
    publisher = (selection.get("publisher_entity") or {}).get("symbol")
    if publisher:
        direct.add(publisher)
    return direct


def _card_pills(alerts: dict, ids: list[str]) -> tuple[list[str], list[str], list[str]]:
    """Cashtags and category labels are different claims, so they are built as two separate lists.

    ``$NVDA`` says a company named this headline. ``MARKET-WIDE`` and ``#STABLECOINS`` say what the
    story is about; they are not securities and must not wear the same treatment. Symbols that appear
    only in the body, or only through a stated topic, are reported as indirect exposure and never
    become a cashtag.
    """
    named, tags, macro, indirect = {}, set(), False, set()
    for key in ids:
        alert = alerts[key]
        direct = _direct_symbols(alert)
        for symbol in alert.get("selection", {}).get("headline_symbols") or []:
            named.setdefault(symbol, 0)
        publisher = (alert.get("selection", {}).get("publisher_entity") or {}).get("symbol")
        if publisher:
            named.setdefault(publisher, 1)
        macro = macro or alert.get("scope") == "MARKET_WIDE"
        tags.update((alert.get("topics") or {}).keys())
        indirect |= set(alert["symbols"]) - direct
        for entry in (alert.get("topic_exposure") or {}).values():
            indirect |= set(entry["symbols"])
    cashtags = ["$" + symbol for symbol in sorted(named, key=lambda item: (named[item], item))][:3]
    scope = (["MARKET-WIDE"] if macro else []) + ["#" + tag.title().replace("_", " ") for tag in sorted(tags)][:1]
    return cashtags, scope[:2], sorted(indirect)


def _card_direction(alerts: dict, ids: list[str]) -> str:
    impacts = {alerts[key]["potential_impact"] for key in ids} - {"UNKNOWN"}
    if impacts == {"POSITIVE"}:
        return "POSITIVE"
    if impacts == {"NEGATIVE"}:
        return "NEGATIVE"
    if impacts == {"POSITIVE", "NEGATIVE"}:
        return "MIXED"
    return "UNKNOWN"


def _card_source(alerts: dict, ids: list[str], tally: dict | None = None) -> str:
    """The card's source tag, counted from the same outlet tally the evidence note and links use.

    It used to be a fourth independent "+N" computed from the card's own story list, which is how a
    card could read "247wallst.com +1" above a note that said "Single outlet (CNBC)".
    """
    best = min(TIER_ORDER.index(_alert_tier(alerts[key])) for key in ids)
    group = sorted((key for key in ids if TIER_ORDER.index(_alert_tier(alerts[key])) == best),
                   key=lambda key: (alerts[key]["published_at"] or "", key), reverse=True)
    tier = _alert_tier(alerts[group[0]])
    if tally:
        publisher = tally["tag"]
    else:
        names = list(dict.fromkeys(alerts[key].get("publisher") or _publisher(alerts[key]["source_name"]) for key in group))
        publisher = names[0] + (f" +{len(names) - 1}" if len(names) > 1 else "")
    if tier != "WIRE":
        return f"{TIER_TAG[tier]} · {publisher}"
    newest = alerts[group[0]]["published_at"]
    return f"{publisher} · {_time(newest, model.SGT, False)} SGT" if newest else publisher


def _direction_basis(social: bool) -> str:
    """What a card's bullish/bearish statement actually rests on, stated inside the card."""
    return "the captured post was classified, not verified" if social else "a classification rule matched the captured claim"


MARK = {"POSITIVE": "▲ BULLISH", "NEGATIVE": "▼ BEARISH", "MIXED": "◆ MIXED", "UNKNOWN": "● WATCH"}


def _direction_statement(direction: str, social: bool, explained: bool) -> str:
    """The card's own read, spelled out once per sheet and kept to a badge-length line afterwards.

    The owner asked for the verdict inside every card, so the badge always carries it; repeating the
    whole caveat on every WATCH card is what made the sheets read as filler, so only the first card
    of a kind explains itself.
    """
    marker = MARK[direction]
    if direction == "UNKNOWN":
        return (marker + " — no direction supported" if explained
                else marker + " — the captured claim does not support a price direction")
    if explained:
        return f"{marker} — classification of the captured text; not a forecast"
    return f"{marker} — {_direction_basis(social)}; not a forecast"


def _card_badge(alerts: dict, ids: list[str], social: bool) -> tuple[str, str | None, str | None]:
    """Return the badge direction plus an explicit badge and accent override for social cards."""
    direction = _card_direction(alerts, ids)
    if not social:
        return direction, None, None
    ordered = sorted(ids, key=lambda key: (TIER_ORDER.index(_alert_tier(alerts[key])), key))
    return direction, "RUMOR" if _alert_tier(alerts[ordered[0]]) == "RUMOR" else "UNVERIFIED", web.SOCIAL_ACCENT


def _event_lookups(feed: dict) -> tuple[dict, dict]:
    listed = (feed.get("events") or {}).get("events") or []
    return ({event["lead_story_id"]: event for event in listed},
            {story: event for event in listed for story in event["story_ids"]})


def _sentences(text: str, count: int = 2) -> str | None:
    parts = [part.strip() for part in re.split(r"(?<=[.!?])\s+", (text or "").strip()) if part.strip()]
    return " ".join(parts[:count]) or None


CHECK_NEXT_PLACEHOLDER = "See the source links"


def _check_next(item, fields) -> str | None:
    """The specific authored next check wins; the deterministic one replaces only the placeholder."""
    authored = (item.get("watch_next") or "").strip()
    if authored and CHECK_NEXT_PLACEHOLDER not in authored:
        return authored
    return fields.get("next_check") or (authored or None)


def _event_fields(event: dict | None, alert: dict, generated) -> dict:
    """The card face: what the capture establishes, how it could matter, what is still open, what to check.

    Metadata sits under those answers, not above them, and the card identifier the reader sees here is
    the same identifier that heads the card's block in the Telegram source message.
    """
    from . import events as event_layer
    if not event or not alert:
        return {"event_id": None, "age": None, "timestamps": None, "chips": [], "happened": None,
                "unknown": None, "count": None, "new_fact": None, "affected": None, "mechanism": None,
                "gap": None, "next_check": None, "status": None, "currency": None, "card_id": None, "anchor": None}
    happened = _sentences(alert["summary"])
    if happened == _sentences(alert["headline"]):
        happened = None
    articles = event["article_count"]
    outlets = event.get("outlets") or {}
    research = event.get("research") or {}
    stated = bool(event.get("mechanisms"))
    chips = [event["reader_status"], "EVIDENCE · " + event["evidence_status"].replace("_", " "),
             "RELATIONSHIP · " + event["relationship"]]
    if articles > 1:
        chips.append("%d REPORTS" % articles)
    if event.get("change_kind") not in {None, "FIRST_CAPTURE"}:
        chips.append("CHANGE · " + event["change_kind"].replace("_", " "))
    if event.get("newly_discovered"):
        chips.append("NEWLY DISCOVERED HERE")
    return {"event_id": event["event_id"], "age": (event_layer.age_text(event, generated) if generated
                                                   else None),
            "timestamps": event_layer.timestamps_line(event), "chips": chips,
            "new_fact": research.get("new_fact"),
            # A direct hit needs no explanation of why the ticker is on the card; an indirect one does.
            "affected": research.get("affected") if event["relationship"] != "DIRECT" else None,
            # An empty mechanism row is the same sentence on most cards, so it earns its place only
            # when the capture actually names a revenue, cost, operational or financing line.
            "mechanism": research.get("mechanism") if stated else None,
            "gap": research.get("materiality_gap"),
            "next_check": research.get("next_check"), "status": event["reader_status"],
            "topics": event.get("topics") or [],
            "rank": (event.get("materiality") or {}).get("reason"),
            "currency": event.get("currency"), "outlets": outlets,
            "happened": happened, "unknown": event.get("confirmation_note"),
            "count": "%d captured report%s · 1 event" % (articles, "" if articles == 1 else "s")}


OPINION_PATHS = ("/opinion/", "/analysis/", "/investingclub/", "/blog/")


def _tier_rows(feed: dict, alerts: dict, shown: set[str]) -> list[dict]:
    """Selection tiers 2 and 3: a labelled background digest and an unverified-claim list.

    Rows are compact sheet units, so pagination moves them whole like cards; everything
    else stays in the report archive.
    """
    from . import events as event_layer
    generated = model.timestamp(feed["generated_at"])
    rows: list[dict] = []
    for event in (feed.get("events") or {}).get("events") or []:
        if event["lead_story_id"] in shown or event["lead_story_id"] not in alerts:
            continue
        if (alerts[event["lead_story_id"]].get("selection") or {}).get("kind") == "MARKET_STUDY":
            continue  # promotions earn neither a card nor a digest row
        url = (event["sources"][0]["url"] if event["sources"] else "") or ""
        state = event.get("development_state")
        opinion = state in {"COMMENTARY", "QUESTION"} or event.get("content_type") == "OPINION" or any(
            tag in url.lower() for tag in OPINION_PATHS)
        if state == "REPEAT" or event.get("change_kind") in {"OUTLET_REPEAT", "WORDING_ONLY"}:
            # "New copy" is a claim about what changed, so it is only made when something did: a second
            # outlet carried it, or the wording moved. A plain repeat says so and stops there.
            label = {"OUTLET_REPEAT": "SAME STORY, SECOND OUTLET", "WORDING_ONLY": "SAME STORY, NEW WORDING"}.get(
                event.get("change_kind"), "ALREADY BRIEFED, UNCHANGED")
            kind, cap = "digest", 4
        elif state == "QUESTION":
            kind, label, cap = "digest", "OPEN QUESTION", 4
        elif opinion:
            kind, label, cap = "digest", "ANALYSIS / OPINION", 4
        elif event["display_state"] == "BACKGROUND":
            kind, label, cap = "digest", "OLDER CONTEXT", 4
        elif event["evidence_status"] == "UNVERIFIED_CLAIM" and event["display_state"] != "SUPPRESSED":
            kind, label, cap = "unverified", "UNVERIFIED CLAIM", 3
        else:
            continue
        source = event["sources"][0] if event["sources"] else {}
        publisher = source.get("publisher") or source.get("name") or ""
        if sum(row["kind"] == kind for row in rows) >= cap:
            continue
        if sum(row.get("publisher") == publisher for row in rows) >= 2:
            continue  # one outlet must not own the digest
        age = event_layer.age_text(event, generated)
        rows.append({"kind": kind, "label": label, "social": False, "story_ids": [event["lead_story_id"]],
                     "briefing_id": ("D-" if kind == "digest" else "U-") + event["event_id"][:10].upper(),
                     "card_id": None, "anchor": None, "event_ids": [],
                     "priority": "BACKGROUND" if kind == "digest" else "UNVERIFIED",
                     "tickers": [], "scope_tags": [], "inferred_tickers": [], "direction": "UNKNOWN",
                     "headline": event["headline"], "impact": "", "publisher": publisher,
                     "source": (publisher + " · " + age) if publisher else age,
                     "event_id": event["event_id"], "age": age, "chips": [event["reader_status"]] if event.get("reader_status") else [],
                     "count": None})
        shown.add(event["lead_story_id"])
    return rows


def _web_cards(feed: dict, limits: dict, maximum: int) -> tuple[list[dict], list[dict]]:
    alerts = {alert["story_id"]: alert for alert in feed["alerts"]}
    by_lead, by_story = _event_lookups(feed)
    generated = model.timestamp(feed["generated_at"])
    listed = (feed.get("events") or {}).get("events") or []
    # One selection feeds both surfaces: the card face, its anchor and the Telegram link block.
    selection = events.cards(feed, limits) if listed else []
    anchors = {card["lead_story_id"]: card for card in selection}
    drafts = []
    told: set[str] = set()

    def statement(direction, social):
        """Explain each kind of read once per sheet; later cards of the same kind get the short line."""
        key = "%s:%s" % (direction, "social" if social else "news")
        already = key in told
        told.add(key)
        return _direction_statement(direction, social, already)

    if "briefing" in feed:
        ordered = list(_briefing_order(feed, alerts))
        # Without an event layer there is no gate to read, so the sheet keeps its own numbering.
        items, uncarded = _gate_split(ordered, selection) if listed else (ordered, [])
    elif listed:
        items, uncarded = events.deterministic_items(feed, limits), []
    else:
        items, uncarded = None, []
    if items is not None:
        for item in items:
            ids = _item_story_ids(item) or [item.get("event_id")]
            pills, scope, inferred = _card_pills(alerts, ids)
            social = _item_section(item, alerts) == "social"
            direction, badge, accent = _card_badge(alerts, ids, social)
            event = next((by_story[key] for key in ids if key in by_story), None)
            fields = _event_fields(event, alerts[ids[0]] if ids[0] in alerts else None, generated)
            fields["next_check"] = _check_next(item, fields)
            pick = anchors.get(ids[0]) if ids else None
            drafts.append({"briefing_id": "B-" + model.digest(item)[:10].upper(), "priority": item["priority"],
                           "card_id": (pick or {}).get("card_id"),
                           "anchor": (pick or {}).get("anchor"),
                           "event_ids": (pick or {}).get("event_ids") or ([fields["event_id"]] if fields.get("event_id") else []),
                           "story_ids": ids, "inferred_tickers": inferred, "social": social,
                           "tickers": pills, "scope_tags": scope, "direction": direction, "badge": badge, "accent": accent,
                           "direction_line": statement(direction, social),
                           "headline": item["title"], "impact": item["why_it_matters"],
                           "source": _card_source(alerts, ids, fields.get("outlets")),
                           "watch_next": item["watch_next"], "uncertainty": item["uncertainty"], **fields})
    else:
        selected = model.select_alerts(feed, limits)
        for key in ("positive", "negative", "other", "social"):
            for alert in selected[key]:
                ids = [alert["story_id"]]
                pills, scope, inferred = _card_pills(alerts, ids)
                social = model.section(alert) == "social"
                direction, badge, accent = _card_badge(alerts, ids, social)
                impact = alert["impact_explanation"] if alert["potential_impact"] != "UNKNOWN" else (
                    alert.get("context", {}).get("note") or alert["impact_explanation"])
                event = by_lead.get(alert["story_id"]) or by_story.get(alert["story_id"])
                drafts.append({"briefing_id": "S-" + alert["story_id"][:10].upper(), "priority": "LEAD" if key in {"positive", "negative"} else "WATCH",
                               "card_id": "C%d" % (len(drafts) + 1), "anchor": alert["story_id"][:8].upper(),
                               "event_ids": [event["event_id"]] if event else [],
                               "story_ids": ids, "inferred_tickers": inferred, "social": social,
                               "tickers": pills, "scope_tags": scope, "direction": direction,
                               "badge": badge, "accent": accent,
                               "direction_line": statement(direction, social),
                               "headline": alert["headline"],
                               "impact": impact, "source": _card_source(alerts, ids),
                               "watch_next": None, "uncertainty": None,
                               **_event_fields(event, alert, generated)})
    main, dropped = drafts[:maximum], drafts[maximum:]
    # A theme the gate removed is reported as withheld, not as a page that ran out of room.
    dropped = [{"briefing_id": "G-" + model.digest(item)[:10].upper(), "headline": item["title"],
                "reason": "EVENTS_WITHHELD_BY_GATE"} for item in uncarded] + dropped
    shown = {key for card in main for key in card["story_ids"]}
    return main + _tier_rows(feed, alerts, shown), dropped


def _web_meta(feed: dict, mix: dict, cards: list[dict], dropped: list[dict]) -> dict:
    generated = model.timestamp(feed["generated_at"])
    unread, labels, attempted = _unread_sources(feed)
    denied = sum(source["status"] == "DENIED_BY_ORIGIN" for source in unread)
    failed = len(unread) - denied
    denominator = mix["positive"] + mix["negative"]
    footer = ["INFORMATION ONLY — NOT INVESTMENT ADVICE · BRIEF " + str(feed.get("feed_id", ""))[:8].upper(),
              f"Captured {_time(feed['generated_at'], model.SGT)} SGT · {attempted - len(unread)}/{attempted} sources read"
              + (f" · {failed} failed" if failed else "")
              + (f" · {denied} blocked by source" if denied else ""),
              "$TICKER names a company in the headline · MARKET-WIDE and #TAG are topic labels, not tickers"]
    if unread:
        # A quiet gap is still a gap: the sheet names what it could not read and when it last could.
        footer.append("NOT READ: " + " · ".join(labels[:2]) + (" · +%d more in the report" % (len(labels) - 2) if len(labels) > 2 else ""))
    withheld = ((feed.get("events") or {}).get("counts") or {}).get("cards_withheld") or 0
    if withheld:
        footer.append("%d card%s withheld by the evidence gate — reasons in catalyst_brief.md" % (
            withheld, "" if withheld == 1 else "s"))
    if dropped:
        # A theme the evidence gate removed is a different fact from a sheet that ran out of room.
        gate = sum(1 for theme in dropped if theme.get("reason") == "EVENTS_WITHHELD_BY_GATE")
        room = len(dropped) - gate
        footer.append(" · ".join(filter(None, [
            "%d theme%s withheld by the evidence gate" % (gate, "" if gate == 1 else "s") if gate else "",
            "%d theme%s kept in the report only" % (room, "" if room == 1 else "s") if room else ""])))
    market = feed.get("market_context") or {}
    # A crypto tape line on a page about a chip factory or a jobs report is decoration, not context.
    crypto = any("CRYPTO" in (card.get("topics") or []) or "RATES" in (card.get("topics") or [])
                 for card in cards) or bool({"$BTC", "$ETH"} & {pill for card in cards for pill in card.get("tickers") or []})
    if market.get("status") == "OK" and crypto:
        bits = []
        for instrument in market.get("instruments") or []:
            price, change = instrument.get("price_usd"), instrument.get("change_24h_pct")
            if price is None:
                continue
            shown = f"{price:,.2f}" if abs(price) < 100 else f"{price:,.0f}"
            bits.append(f"{instrument['symbol']} ${shown}" + (f" ({change:+.1f}% 24h)" if change is not None else ""))
        if bits:
            footer.append("Context: " + " · ".join(bits) + f" · {market['provider']}, {_time(market['fetched_at'], model.SGT)} SGT — provider-aggregated with delay; not total market volume")
    footer.append("Full archive: catalyst_brief.md")
    return {"is_fixture": feed["is_fixture"], "up": mix["positive"], "down": mix["negative"], "denominator": denominator,
            "summary_line": (feed.get("events") or {}).get("summary_line"),
            "direction": model.direction_read(feed),
            "notes": _header_notes(feed),
            "stamp": [_time(feed["generated_at"], model.SGT) + " SGT", _time(feed["generated_at"]) + " UTC"],
            "footer": footer}


def _render_web_page(feed: dict, output_dir: Path, limits: dict, options: dict) -> tuple[list[dict], dict]:
    cards, dropped = _web_cards(feed, limits, options["cards"])
    if not cards:
        raise ValueError("NO_CARDS_TO_RENDER")
    payloads = web.render_pages(cards, _web_meta(feed, model.story_mix(feed), cards, dropped), output_dir,
                                css_width=options["css_width"], scale=options["scale"])
    audit = {"engine": payloads[0]["engine"]["name"], "cards": len(cards), "pages": len(payloads),
             "sheet": payloads[0]["engine"],
             "dropped_themes": [{"briefing_id": card["briefing_id"], "title": card["headline"],
                                 "reason": card.get("reason")} for card in dropped],
             "entries": [{"briefing_id": card["briefing_id"], "anchor": card.get("anchor"),
                          "card_id": card.get("card_id"), "event_ids": card.get("event_ids") or [],
                          "priority": card["priority"], "social": card["social"],
                          "kind": card.get("kind"), "tickers": card["tickers"],
                          "scope_tags": card.get("scope_tags") or [],
                          "inferred_tickers": card["inferred_tickers"],
                          "direction": card["direction"], "source_tag": card["source"], "story_ids": card["story_ids"],
                          "event_id": card.get("event_id"), "age": card.get("age")} for card in cards]}
    for payload in payloads:
        payload["blocks"] = [{"kind": cards[index].get("kind") or "card", "role": "web_card",
                              "briefing_id": cards[index]["briefing_id"],
                              "card_id": cards[index].get("card_id"), "anchor": cards[index].get("anchor"),
                              "section": "social" if cards[index]["social"] else "news",
                              "priority": cards[index]["priority"], "direction": cards[index]["direction"],
                              "tickers": cards[index]["tickers"], "headline": cards[index]["headline"],
                              "impact": cards[index]["impact"], "source": cards[index]["source"],
                              "event_id": cards[index].get("event_id"), "age": cards[index].get("age")}
                             for index in payload["card_index"]]
    return payloads, audit


def render_feed(feed: dict, output_dir: Path, *, limits: dict | None = None,
                regular_font: str | None = None, bold_font: str | None = None,
                render_options: dict | None = None) -> dict:
    model.validate_feed(feed)
    effective_limits = dict(DEFAULT_LIMITS)
    if limits is not None:
        if not isinstance(limits, dict) or set(limits) - set(DEFAULT_LIMITS):
            raise ValueError("INVALID_DISPLAY_LIMITS")
        effective_limits.update(limits)
    if any(type(value) is not int or value < 0 for value in effective_limits.values()):
        raise ValueError("INVALID_DISPLAY_LIMITS")
    options = dict(DEFAULT_RENDER)
    if render_options is not None:
        if not isinstance(render_options, dict) or set(render_options) - set(DEFAULT_RENDER):
            raise ValueError("INVALID_RENDER_OPTIONS")
        options.update(render_options)
    if options["engine"] not in {"auto", "browser", "pillow"} or type(options["cards"]) is not int or not 1 <= options["cards"] <= 6:
        raise ValueError("INVALID_RENDER_OPTIONS")
    if (any(type(options[key]) is not int for key in ("css_width", "scale")) or not 320 <= options["css_width"] <= 1200
            or not 1 <= options["scale"] <= 4 or options["css_width"] * options["scale"] != model.PAGE_WIDTH):
        raise ValueError("INVALID_RENDER_OPTIONS")
    selected = model.select_alerts(feed, effective_limits)
    mix = model.story_mix(feed)
    displayed = sum(len(alerts) for alerts in selected.values())
    omitted = len(feed["alerts"]) - displayed
    output_dir = Path(output_dir).resolve()
    payloads, audit, typefaces = None, None, None
    if options["engine"] != "pillow":
        try:
            payloads, audit = _render_web_page(feed, output_dir, effective_limits, options)
            typefaces = audit["sheet"]
        except (RuntimeError, ValueError, OSError) as error:
            if options["engine"] == "browser":
                raise
            reason = str(error)
            audit = {"fallback_reason": reason if re.fullmatch(r"[A-Z0-9_]+", reason) else type(error).__name__}
    if payloads is None:
        fonts = _Fonts(regular_font, bold_font)
        layout = _Layout(fonts)
        if "briefing" in feed:
            payloads = _render_briefing_pages(layout, fonts, feed, output_dir, omitted)
        else:
            payloads = _render_source_pages(layout, feed, mix, displayed, omitted, output_dir, selected)
        typefaces = fonts.manifest()
        audit = {"engine": "pillow", "cards": None, "sheet": None, "dropped_themes": [], "entries": [], **(audit or {})}
    report = _report(feed, selected, mix, typefaces, effective_limits, displayed, omitted)
    result_pages = []
    for page in payloads:
        storage.atomic_write(page["path"], page["data"])
        result_pages.append({"path": str(page["path"]), "width": page.get("width", WIDTH), "height": page["height"],
                             "sha256": hashlib.sha256(page["data"]).hexdigest(), "blocks": page["blocks"]})
    report_path = output_dir / "catalyst_brief.md"
    storage.atomic_write(report_path, report)
    return {"pages": result_pages, "report_path": str(report_path), "displayed_stories": displayed,
            "omitted_stories": omitted, "content_id": model.content_id(feed), "font_info": typefaces, "renderer": audit,
            "briefing_exclusions": [{"story_id": a["story_id"], "reason": model.briefing_copy(a)["exclusion_reason"]} for a in feed["alerts"] if model.briefing_copy(a)["exclusion_reason"]]}



def _render_source_pages(layout, feed, mix, displayed, omitted, output_dir, selected):
    pages = [_new_page(layout, feed, mix, displayed, omitted, True)]
    for key in ("positive", "negative", "other", "social"):
        alerts = selected[key]
        if not alerts:
            if key == "other" or (key in {"positive", "negative"} and displayed and not mix[key]):
                continue
            label = {"positive": "Positive", "negative": "Negative", "social": "Social"}[key]
            block = layout.text(f"{label} · {_empty_message(feed, key, mix[key])}", INNER_WIDTH - 22, 28)
            page = pages[-1]
            if page["y"] + block.height > CONTENT_BOTTOM:
                page = _new_page(layout, feed, mix, displayed, omitted, False)
                pages.append(page)
            y = page["y"]
            page["draw"].line((MARGIN, y, MARGIN, y + block.height), fill=PALETTE[key], width=3)
            layout.draw(page, block, MARGIN + 16, y, "empty_state", section=key, story_id=None)
            page["y"] += block.height + 16
            continue
        cards = [({"story_id": alert["story_id"], "story_reference": _story_reference(alert)}, *_card(layout, alert)) for alert in alerts]
        heading_text = f"{SECTIONS[key]} · {len(alerts)} of {mix[key]}"
        heading = layout.text(heading_text, INNER_WIDTH, 36, "bold", "text")
        for index, (metadata, blocks, height) in enumerate(cards):
            pending = list(blocks)
            part = 0
            while pending:
                page = pages[-1]
                need_heading = index == 0 or part > 0 or not any(b.get("section") == key for b in page["blocks"])
                heading_space = heading.height + 16 if need_heading else 0
                remaining = sum(b.height + 10 for _, b in pending) + 26
                has_story = any(b.get("story_id") for b in page["blocks"])
                if (has_story and page["y"] + heading_space + remaining > CONTENT_BOTTOM) or page["y"] + heading_space + 230 > CONTENT_BOTTOM:
                    if len(pages) >= 64:
                        raise ValueError("BRIEFING_PAGE_LIMIT_EXCEEDED")
                    page = _new_page(layout, feed, mix, displayed, omitted, False)
                    pages.append(page)
                    need_heading, heading_space = True, heading.height + 16
                if need_heading:
                    layout.draw(page, heading, MARGIN, page["y"], "section", section=key, continuation=index > 0 or part > 0,
                                selected_count=len(alerts), total_count=mix[key])
                    page["y"] += heading_space
                if part:
                    continued = layout.text(f"{metadata['story_reference']} · Continued · " + ("Same source claim"), INNER_WIDTH, 28, "bold", "accent")
                    layout.draw(page, continued, MARGIN, page["y"], "story_continuation", section=key, **metadata)
                    page["y"] += continued.height + 12
                capacity = CONTENT_BOTTOM - page["y"] - 26
                more = remaining > capacity + 26
                notice = layout.text("Continued on next page · Captured text preserved", INNER_WIDTH - 44, 28, color="accent")
                if more:
                    capacity -= notice.height + 20
                chunk, used = [], 0
                while pending:
                    label, block = pending[0]
                    if used + block.height + 10 <= capacity:
                        chunk.append(pending.pop(0))
                        used += block.height + 10
                        continue
                    if chunk and label not in {"headline", "summary"}:
                        break
                    count = 0
                    for end in range(1, len(block.lines) + 1):
                        candidate = _slice_text(block, 0, end)
                        if used + candidate.height + 10 <= capacity:
                            count = end
                        else:
                            break
                    if count:
                        piece = _slice_text(block, 0, count)
                        chunk.append((label, piece))
                        used += piece.height + 10
                        pending[0] = (label, _slice_text(block, count, len(block.lines)))
                    break
                if not chunk:
                    raise ValueError("BRIEFING_TEXT_CANNOT_FIT")
                if pending:
                    chunk.append(("continuation_notice", notice))
                    used += notice.height + 10
                y, height = page["y"], used + 26
                page["draw"].rounded_rectangle((MARGIN, y, WIDTH - MARGIN, y + height), radius=14, fill=PALETTE["panel"], outline=PALETTE["border"], width=2)
                color = PALETTE["accent"] if key == "other" else PALETTE[key]
                page["draw"].rounded_rectangle((MARGIN, y + 17, MARGIN + 4, y + height - 17), radius=2, fill=color)
                text_y = y + 18
                for label, block in chunk:
                    layout.draw(page, block, MARGIN + 22, text_y, label, section=key, card_part=part + 1, **metadata)
                    text_y += block.height + 10
                page["y"] += height + 19
                part += 1
        pages[-1]["y"] += 10
    payloads = []
    output_dir = Path(output_dir).resolve()
    for index, page in enumerate(pages, 1):
        page["draw"].line((MARGIN, 1232, WIDTH - MARGIN, 1232), fill=PALETTE["border"], width=2)
        footer = layout.text(f"{omitted} more in full report · catalyst_brief.md", INNER_WIDTH, 28, color="secondary")
        layout.draw(page, footer, MARGIN, 1250, "report_reference")
        footer = layout.text(f"INFORMATION ONLY   /   PAGE {index:02d} OF {len(pages):02d}", INNER_WIDTH, 28, "bold", "accent")
        layout.draw(page, footer, MARGIN, 1292, "page_number")
        buffer = io.BytesIO()
        page["image"].save(buffer, format="PNG", optimize=False, compress_level=9)
        filename = "catalyst_infographic.png" if index == 1 else f"catalyst_infographic_{index:03d}.png"
        payloads.append({"path": output_dir / filename, "data": buffer.getvalue(), "blocks": page["blocks"], "height": HEIGHT})
    return payloads

