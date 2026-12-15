"""HTML/CSS sheet rendered to 2x PNG pages by headless Chrome.

Only local files and inline CSS are used: captured text is escaped, no remote resource is
fetched, and no script runs, so untrusted headlines cannot reach the network or the shell.
Cards are never split across pages: a card that does not fit moves whole to the next page.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import tempfile
from html import escape
from pathlib import Path

from PIL import Image, ImageChops

from . import model

CSS_WIDTH = 540
SCALE = 2
BOTTOM_PAD = 40
BACKGROUND = (6, 13, 31)
ACCENT = {"POSITIVE": "#10B981", "NEGATIVE": "#F43F5E", "MIXED": "#A78BFA", "UNKNOWN": "#38BDF8"}
SOCIAL_ACCENT = "#F59E0B"
LABEL = {"POSITIVE": "▲ BULLISH", "NEGATIVE": "▼ BEARISH", "MIXED": "◆ MIXED", "UNKNOWN": "● WATCH"}
BROWSERS = (
    "google-chrome", "google-chrome-stable", "chromium", "chromium-browser",
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
    "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
)
# The answers come before the audit trail: what is new, who it touches, how it could reach a
# number, what is still open, what to check. ``happened`` and ``unknown`` are the pre-research keys
# that a card without an event layer still carries.
SECTIONS = (("new_fact", "NEW FACT", ("happened",)), ("affected", "WHO IT TOUCHES", ()),
            ("mechanism", "HOW IT REACHES A NUMBER", ()), ("impact", "WHY IT MAY MATTER", ()),
            ("gap", "STILL UNKNOWN", ("unknown", "uncertainty")), ("next_check", "CHECK NEXT", ("watch_next",)))
CSS = """
:root { color-scheme: dark; }
* { box-sizing: border-box; }
body { margin: 0; width: 540px; background: #060D1F; color: #F8FAFC;
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "Helvetica Neue", Arial, sans-serif;
  -webkit-font-smoothing: antialiased; }
.sheet { width: 540px; padding: 26px 20px 30px; }
.masthead { display: flex; align-items: flex-start; justify-content: space-between; gap: 12px; }
.brand { font-size: 15px; font-weight: 800; letter-spacing: .16em; line-height: 1.2; }
.rule { width: 46px; height: 4px; border-radius: 2px; background: #38BDF8; margin-top: 8px; }
.stamp { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-size: 12px; color: #A8B6CE; text-align: right; line-height: 1.5; }
.fixture { margin-top: 14px; border: 1px solid #F59E0B; border-radius: 8px; padding: 7px 10px;
  color: #FBBF24; font-size: 11px; font-weight: 700; letter-spacing: .1em; }
.summary { margin-top: 18px; }
.summary-line { font-size: 16px; font-weight: 800; line-height: 1.3; color: #F8FAFC; }
.summary-dir { margin-top: 7px; font-size: 11px; font-weight: 700; letter-spacing: .04em; color: #A8B6CE; }
.summary-dir b { font-weight: 800; }
.split { margin-top: 18px; }
.split-head { display: flex; justify-content: space-between; align-items: baseline;
  font-size: 11px; font-weight: 700; letter-spacing: .12em; }
.split-track { display: flex; gap: 3px; height: 8px; margin-top: 7px; border-radius: 999px;
  overflow: hidden; background: #0B1730; border: 1px solid #16294F; }
.split-track i { display: block; height: 100%; }
.masthead.slim { align-items: center; }
.masthead.slim .brand { font-size: 11px; letter-spacing: .14em; }
.masthead.slim .stamp { font-size: 10px; }
.notes { margin-top: 12px; }
.note { font-size: 11px; font-weight: 700; color: #FBBF24; letter-spacing: .04em; margin-top: 4px; }
.cards { margin-top: 18px; display: flex; flex-direction: column; gap: 12px; }
.card { background: #0D1B38; border: 1px solid #1E3A6E; border-left: 4px solid #38BDF8;
  border-radius: 14px; padding: 14px 15px 15px; }
.row { display: flex; align-items: center; gap: 7px; flex-wrap: wrap; }
.tk { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 11.5px;
  font-weight: 700; letter-spacing: .06em; padding: 3px 7px; border-radius: 6px; color: #7DD3FC;
  background: rgba(56,189,248,.10); border: 1px solid rgba(56,189,248,.34); }
.sc { font-size: 10px; font-weight: 700; letter-spacing: .1em; padding: 3px 7px; border-radius: 6px;
  color: #93A7C7; background: #0B1730; border: 1px dashed #2C4A80; }
.badge { font-size: 11px; font-weight: 800; letter-spacing: .1em; padding: 4px 8px; border-radius: 6px; }
.src { margin-left: auto; font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-size: 12px; color: #CBD5E1; letter-spacing: .02em; }
.hl { margin: 11px 0 0; font-size: 18px; font-weight: 700; line-height: 1.26; color: #F8FAFC; }
.im { margin: 9px 0 0; font-size: 14px; line-height: 1.45; color: #CBD5E1; }
.lb { display: block; font-size: 10px; font-weight: 800; letter-spacing: .13em; color: #92A6C6;
  margin-bottom: 3px; }
.meta { display: flex; flex-wrap: wrap; gap: 6px; align-items: center; margin-top: 11px;
  padding-top: 10px; border-top: 1px solid #12234A; }
.age { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 12px;
  font-weight: 700; color: #E2E8F0; }
.chip { font-size: 10.5px; font-weight: 700; letter-spacing: .06em; color: #B4C1D8;
  border: 1px solid #1E3A6E; border-radius: 999px; padding: 2px 7px; background: #0B1730; }
.cnt { margin-left: auto; font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-size: 11px; color: #8CA0C0; }
.cid { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 11px;
  font-weight: 700; letter-spacing: .06em; color: #7DD3FC; background: rgba(56,189,248,.08);
  border: 1px solid rgba(56,189,248,.30); border-radius: 6px; padding: 2px 6px; }
.times { margin: 7px 0 0; font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-size: 10.5px; line-height: 1.5; color: #8296B7; letter-spacing: .01em; }
.rank { margin: 6px 0 0; font-size: 10.5px; font-weight: 700; letter-spacing: .03em; color: #93A7C7;
  border-left: 2px solid #1E3A6E; padding-left: 7px; line-height: 1.45; }
.rowline { background: #0B1730; border: 1px solid #16294F; border-radius: 10px;
  padding: 8px 11px 9px; display: flex; flex-direction: column; gap: 3px; }
.rowline .rl-label { font-size: 9.5px; font-weight: 800; letter-spacing: .12em; color: #8FA6C9; }
.rowline.unverified .rl-label { color: #FBBF24; }
.rowline .rl-head { font-size: 13px; font-weight: 600; line-height: 1.35; color: #E6EDF7; }
.rowline .rl-src { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-size: 10.5px; color: #93A7C7; }
.foot { margin-top: 18px; padding-top: 12px; border-top: 1px solid #12234A;
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 11px;
  color: #A8B6CE; line-height: 1.6; }
"""


def browser_path() -> Path | None:
    for candidate in BROWSERS:
        found = shutil.which(candidate) or (candidate if candidate.startswith("/") else None)
        if found and Path(found).is_file():
            return Path(found)
    return None


HEX_COLOR = re.compile(r"#[0-9A-Fa-f]{6}")


def _accent(card: dict) -> str:
    declared = card.get("accent")
    if isinstance(declared, str) and HEX_COLOR.fullmatch(declared):
        return declared
    return ACCENT.get(card.get("direction"), ACCENT["UNKNOWN"])


def _card_html(card: dict) -> str:
    if card.get("kind") in {"digest", "unverified"}:
        return ('<div class="rowline ' + card["kind"] + '"><span class="rl-label">' + escape(card["label"]) + "</span>"
                '<span class="rl-head">' + escape(card["headline"]) + "</span>"
                '<span class="rl-src">' + escape(card["source"]) + "</span></div>")
    accent = _accent(card)
    # A cashtag is a claim about a named company; a topic label is a claim about the subject. They are
    # drawn with different type and a dashed border so a reader cannot mistake one for the other.
    pills = "".join('<span class="tk">' + escape(ticker) + "</span>" for ticker in card["tickers"])
    pills += "".join('<span class="sc">' + escape(tag) + "</span>" for tag in card.get("scope_tags") or [])
    badge = ('<span class="badge" style="color:' + accent + ";background:" + accent + "1F;border:1px solid "
             + accent + '66">' + escape(card.get("badge") or LABEL[card["direction"]]) + "</span>")
    parts = ['<article class="card" style="border-left-color:' + accent + '">',
             '<div class="row">' + pills + badge + '<span class="src">' + escape(card["source"]) + "</span></div>",
             '<h2 class="hl">' + escape(card["headline"]) + "</h2>"]
    if card.get("direction_line"):
        colour = ACCENT.get(card.get("direction"), ACCENT["UNKNOWN"])
        parts.append('<p class="im"><span class="lb">DIRECTION</span><b style="color:' + colour + '">'
                     + escape(card["direction_line"]) + "</b></p>")
    for key, label, fallbacks in SECTIONS:
        value = next((card.get(name) for name in (key,) + fallbacks
                      if isinstance(card.get(name), str) and card[name].strip()), None)
        if value:
            parts.append('<p class="im"><span class="lb">' + label + "</span>" + escape(value.strip()) + "</p>")
    ident = ("%s · %s" % (card["card_id"], card["anchor"])) if card.get("card_id") and card.get("anchor") else None
    meta = (['<span class="cid">' + escape(ident) + "</span>"] if ident else [])
    meta += ['<span class="age">' + escape(card["age"]) + "</span>"] if card.get("age") else []
    meta += ['<span class="chip">' + escape(chip) + "</span>" for chip in card.get("chips") or [] if chip]
    if card.get("count"):
        meta.append('<span class="cnt">' + escape(card["count"]) + "</span>")
    if meta:
        parts.append('<div class="meta">' + "".join(meta) + "</div>")
    if card.get("timestamps"):
        parts.append('<p class="times">' + escape(card["timestamps"]) + "</p>")
    if card.get("rank"):
        parts.append('<p class="rank">' + escape(card["rank"]) + "</p>")
    parts.append("</article>")
    return "".join(parts)


DIRECTION_COLOR = {"positive": "#34D399", "negative": "#FB7185", "mixed": "#A78BFA", "neutral": "#A8B6CE"}


def _direction_html(meta: dict) -> str:
    """The header's one-line bullish/bearish read, with only the verdict word coloured."""

    direction = meta.get("direction") or {}
    text, verdict = direction.get("text"), direction.get("verdict")
    if not text or not verdict or verdict not in text:
        return ""
    head, _, remainder = text.partition(verdict)
    colour = DIRECTION_COLOR.get(direction.get("balance"), "#A8B6CE")
    return ('<div class="summary-dir">' + escape(head) + '<b style="color:' + colour + '">'
            + escape(verdict) + "</b>" + escape(remainder) + "</div>")


def sheet_html(cards: list[dict], meta: dict, css_width: int = CSS_WIDTH, slim: bool = False) -> str:
    if slim:
        head = ""
    elif meta.get("summary_line"):
        head = ('<section class="summary"><div class="summary-line">' + escape(meta["summary_line"]) + "</div>"
                + _direction_html(meta) + "</section>")
    else:
        up, down, denominator = meta["up"], meta["down"], meta["denominator"]
        segments = ['<i style="flex:' + str(up) + ';background:#10B981"></i>',
                    '<i style="flex:' + str(down) + ';background:#F43F5E"></i>']
        if denominator > up + down:
            segments.append('<i style="flex:' + str(denominator - up - down) + ';background:#16294F"></i>')
        track = ('<div class="split-track">'
                 + ("".join(segments) if denominator else '<i style="flex:1;background:#16294F"></i>') + "</div>")
        head = ('<section class="split"><div class="split-head">'
                + '<span style="color:#34D399">' + str(up) + " BULLISH ▲</span>"
                + '<span style="color:#FB7185">' + str(down) + " BEARISH ▼</span></div>" + track
                + _direction_html(meta) + "</section>")
    fixture = '<div class="fixture">' + escape(model.FIXTURE_LABEL) + "</div>" if meta.get("is_fixture") else ""
    notes = "" if slim else "".join('<div class="note">' + escape(note) + "</div>" for note in meta.get("notes", []))
    stamp = "".join("<div>" + escape(line) + "</div>" for line in meta["stamp"])
    # One footer per briefing, on the page that opens it; continuation pages carry the slim masthead only.
    foot = "".join("<div>" + escape(line) + "</div>" for line in meta["footer"]) if not slim else ""
    if slim:
        masthead = ('<div class="masthead slim"><div class="brand">MARKET CATALYST RADAR</div>'
                    '<div class="stamp">' + stamp + "</div></div>")
    else:
        masthead = ("<div class=\"masthead\"><div><div class=\"brand\">MARKET CATALYST RADAR</div>"
                    "<div class=\"rule\"></div></div>" + '<div class="stamp">' + stamp + "</div></div>")
    return ('<!doctype html><html lang="en"><head><meta charset="utf-8">'
            '<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; style-src \'unsafe-inline\'">'
            "<title>Market Catalyst Radar</title><style>" + CSS + f"body,.sheet{{width:{css_width}px}}</style></head>"
            "<body><div class=\"sheet\">"
            + masthead + fixture + head
            + ('<div class="notes">' + notes + "</div>" if notes else "")
            + '<div class="cards">' + "".join(_card_html(card) for card in cards) + "</div>"
            + '<div class="foot">' + foot + "</div></div></body></html>")


def _shoot(binary: Path, source: Path, target: Path, profile: Path, css_width: int, css_height: int, scale: int) -> None:
    command = [str(binary), "--headless=new", "--disable-gpu", "--hide-scrollbars", "--no-first-run",
               "--no-default-browser-check", "--disable-extensions", "--disable-background-networking",
               "--disable-remote-fonts", f"--force-device-scale-factor={scale}",
               f"--window-size={css_width},{css_height}", "--default-background-color=FF060D1F",
               f"--user-data-dir={profile}", f"--screenshot={target}", source.as_uri()]
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        # Chrome cannot build its user-namespace sandbox as root, and a small
        # /dev/shm kills the renderer; both are container-only conditions.
        command[1:1] = ["--no-sandbox", "--disable-dev-shm-usage"]
    try:
        finished = subprocess.run(command, capture_output=True, timeout=120, check=False)
    except (OSError, subprocess.SubprocessError) as error:
        raise RuntimeError("BROWSER_SCREENSHOT_FAILED") from error
    if finished.returncode != 0 or not target.is_file() or not target.stat().st_size:
        raise RuntimeError("BROWSER_SCREENSHOT_FAILED")


def _measure(path: Path) -> tuple[int, int]:
    with Image.open(path) as image:
        flat = image.convert("RGB")
        box = ImageChops.difference(flat, Image.new("RGB", flat.size, BACKGROUND)).getbbox()
        return flat.width, (box[3] if box else 0)


def _page_names(index: int) -> tuple[str, str]:
    if index == 0:
        return "catalyst_infographic.png", "catalyst_sheet.html"
    return "catalyst_infographic_p%d.png" % (index + 1), "catalyst_sheet_p%d.html" % (index + 1)


def _render_page(cards: list[dict], meta: dict, output_dir: Path, index: int, binary: Path, profile: Path,
                 css_width: int, scale: int) -> dict | None:
    """Render one page; None means these cards do not fit and the caller must take fewer."""
    image_name, markup_name = _page_names(index)
    markup = sheet_html(cards, meta, css_width, slim=index > 0)
    sheet_path = output_dir / markup_name
    sheet_path.write_text(markup, encoding="utf-8")
    target = output_dir / image_name
    css_height = model.PAGE_MAX_HEIGHT // scale
    _shoot(binary, sheet_path, target, profile, css_width, css_height, scale)
    width, inked = _measure(target)
    if width != css_width * scale:
        raise RuntimeError("BROWSER_SHEET_WIDTH_MISMATCH")
    height = inked + BOTTOM_PAD * scale
    if inked >= css_height * scale or not model.PAGE_MIN_HEIGHT <= height <= model.PAGE_MAX_HEIGHT:
        return None
    with Image.open(target) as image:
        image.convert("RGB").crop((0, 0, width, height)).save(target, format="PNG", optimize=False, compress_level=9)
    data = target.read_bytes()
    return {"path": target, "data": data, "width": width, "height": height, "blocks": [],
            "card_index": list(range(len(cards))),
            "engine": {"name": "headless-chrome", "binary": str(binary), "css_width": css_width, "scale": scale,
                       "page": index + 1, "cards": len(cards), "css_height": css_height, "inked_bottom": inked,
                       "clipping_detected": False, "markup": str(sheet_path),
                       "markup_sha256": hashlib.sha256(markup.encode()).hexdigest(),
                       "fonts": "browser-resolved system sans and monospace"}}


def render_pages(cards: list[dict], meta: dict, output_dir: Path, binary: Path | None = None,
                 css_width: int = CSS_WIDTH, scale: int = SCALE) -> list[dict]:
    """Paginate whole cards: a card that does not fit starts the next page instead of being cut."""
    if not cards:
        raise ValueError("WEB_REQUIRES_AT_LEAST_ONE_CARD")
    if type(css_width) is not int or type(scale) is not int or not 320 <= css_width <= 1200 or not 1 <= scale <= 4:
        raise ValueError("INVALID_SHEET_DIMENSIONS")
    binary = binary or browser_path()
    if binary is None:
        raise RuntimeError("NO_BROWSER_BINARY")
    output_dir = Path(output_dir).resolve()
    pages, offset = [], 0
    profile = Path(tempfile.mkdtemp(prefix="radar-chrome-"))
    try:
        while offset < len(cards):
            remaining = len(cards) - offset
            for take in range(remaining, 0, -1):
                payload = _render_page(cards[offset:offset + take], meta, output_dir, len(pages), binary, profile,
                                       css_width, scale)
                if payload is not None:
                    payload["card_index"] = list(range(offset, offset + take))
                    pages.append(payload)
                    offset += take
                    break
            else:
                # A single card taller than a page: publish a concise card and keep detail in the report.
                card = dict(cards[offset])
                for key in ("happened", "unknown"):
                    card.pop(key, None)
                impact = card.get("impact") or ""
                card["impact"] = " ".join(impact.split()[:16]) + (" …" if len(impact.split()) > 16 else "")
                card["count"] = "Condensed to fit one page · full text in catalyst_brief.md"
                payload = _render_page([card], meta, output_dir, len(pages), binary, profile, css_width, scale)
                if payload is None:
                    raise RuntimeError("BROWSER_SHEET_OVERFLOW")
                payload["card_index"] = [offset]
                pages.append(payload)
                offset += 1
    finally:
        shutil.rmtree(profile, ignore_errors=True)
    return pages


def render_sheet(cards: list[dict], meta: dict, output_dir: Path, binary: Path | None = None,
                 css_width: int = CSS_WIDTH, scale: int = SCALE) -> dict:
    if not cards:
        raise ValueError("WEB_REQUIRES_AT_LEAST_ONE_CARD")
    if type(css_width) is not int or type(scale) is not int or not 320 <= css_width <= 1200 or not 1 <= scale <= 4:
        raise ValueError("INVALID_SHEET_DIMENSIONS")
    binary = binary or browser_path()
    if binary is None:
        raise RuntimeError("NO_BROWSER_BINARY")
    output_dir = Path(output_dir).resolve()
    profile = Path(tempfile.mkdtemp(prefix="radar-chrome-"))
    try:
        payload = _render_page(cards, meta, output_dir, 0, binary, profile, css_width, scale)
    finally:
        shutil.rmtree(profile, ignore_errors=True)
    if payload is None:
        raise RuntimeError("BROWSER_SHEET_OVERFLOW")
    return payload
