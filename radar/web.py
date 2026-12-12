"""HTML/CSS sheet rendered to a 2x PNG by headless Chrome.

Only local files and inline CSS are used: captured text is escaped, no remote resource is
fetched, and no script runs, so untrusted headlines cannot reach the network or the shell.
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
  font-size: 11px; color: #64748B; text-align: right; line-height: 1.5; }
.fixture { margin-top: 14px; border: 1px solid #F59E0B; border-radius: 8px; padding: 7px 10px;
  color: #FBBF24; font-size: 11px; font-weight: 700; letter-spacing: .1em; }
.split { margin-top: 18px; }
.split-head { display: flex; justify-content: space-between; align-items: baseline;
  font-size: 11px; font-weight: 700; letter-spacing: .12em; }
.split-track { display: flex; gap: 3px; height: 8px; margin-top: 7px; border-radius: 999px;
  overflow: hidden; background: #0B1730; border: 1px solid #16294F; }
.split-track i { display: block; height: 100%; }
.split-note { margin-top: 6px; font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-size: 10px; color: #55688A; }
.notes { margin-top: 12px; }
.note { font-size: 11px; font-weight: 700; color: #FBBF24; letter-spacing: .04em; margin-top: 4px; }
.cards { margin-top: 18px; display: flex; flex-direction: column; gap: 12px; }
.card { background: #0D1B38; border: 1px solid #1E3A6E; border-left: 4px solid #38BDF8;
  border-radius: 14px; padding: 13px 15px 14px; }
.row { display: flex; align-items: center; gap: 7px; flex-wrap: wrap; }
.tk { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 11px;
  font-weight: 700; letter-spacing: .06em; padding: 3px 7px; border-radius: 6px; color: #7DD3FC;
  background: rgba(56,189,248,.10); border: 1px solid rgba(56,189,248,.34); }
.badge { font-size: 11px; font-weight: 800; letter-spacing: .1em; padding: 4px 8px; border-radius: 6px; }
.src { margin-left: auto; font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-size: 10.5px; color: #64748B; letter-spacing: .02em; }
.hl { margin: 10px 0 0; font-size: 18px; font-weight: 700; line-height: 1.24; color: #F8FAFC; }
.im { margin: 6px 0 0; font-size: 14px; line-height: 1.45; color: #94A3B8; }
.foot { margin-top: 18px; padding-top: 12px; border-top: 1px solid #12234A;
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 10.5px;
  color: #4F6486; line-height: 1.6; }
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
    accent = _accent(card)
    pills = "".join('<span class="tk">' + escape(ticker) + "</span>" for ticker in card["tickers"])
    badge = ('<span class="badge" style="color:' + accent + ";background:" + accent + "1F;border:1px solid "
             + accent + '66">' + escape(card.get("badge") or LABEL[card["direction"]]) + "</span>")
    return ('<article class="card" style="border-left-color:' + accent + '">'
            + '<div class="row">' + pills + badge + '<span class="src">' + escape(card["source"]) + "</span></div>"
            + '<h2 class="hl">' + escape(card["headline"]) + "</h2>"
            + '<p class="im">' + escape(card["impact"]) + "</p></article>")


def sheet_html(cards: list[dict], meta: dict, css_width: int = CSS_WIDTH) -> str:
    up, down, denominator = meta["up"], meta["down"], meta["denominator"]
    segments = ['<i style="flex:' + str(up) + ';background:#10B981"></i>',
                '<i style="flex:' + str(down) + ';background:#F43F5E"></i>']
    if denominator > up + down:
        segments.append('<i style="flex:' + str(denominator - up - down) + ';background:#16294F"></i>')
    track = '<div class="split-track">' + ("".join(segments) if denominator else '<i style="flex:1;background:#16294F"></i>') + "</div>"
    split = ('<section class="split"><div class="split-head">'
             + '<span style="color:#34D399">' + str(up) + " BULLISH ▲</span>"
             + '<span style="color:#FB7185">' + str(down) + " BEARISH ▼</span></div>" + track
             + '<div class="split-note">' + escape(meta["split_note"]) + "</div></section>")
    fixture = '<div class="fixture">' + escape(model.FIXTURE_LABEL) + "</div>" if meta.get("is_fixture") else ""
    notes = "".join('<div class="note">' + escape(note) + "</div>" for note in meta.get("notes", []))
    stamp = "".join("<div>" + escape(line) + "</div>" for line in meta["stamp"])
    foot = "".join("<div>" + escape(line) + "</div>" for line in meta["footer"])
    return ('<!doctype html><html lang="en"><head><meta charset="utf-8">'
            '<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; style-src \'unsafe-inline\'">'
            "<title>Market Catalyst Radar</title><style>" + CSS + f"body,.sheet{{width:{css_width}px}}</style></head>"
            "<body><div class=\"sheet\">"
            "<div class=\"masthead\"><div><div class=\"brand\">MARKET CATALYST RADAR</div><div class=\"rule\"></div></div>"
            '<div class="stamp">' + stamp + "</div></div>" + fixture + split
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
    markup = sheet_html(cards, meta, css_width)
    sheet_path = output_dir / "catalyst_sheet.html"
    sheet_path.write_text(markup, encoding="utf-8")
    target = output_dir / "catalyst_infographic.png"
    css_height = model.PAGE_MAX_HEIGHT // scale
    profile = Path(tempfile.mkdtemp(prefix="radar-chrome-"))
    try:
        _shoot(binary, sheet_path, target, profile, css_width, css_height, scale)
        width, inked = _measure(target)
        height = inked + BOTTOM_PAD * scale
        if width != css_width * scale:
            raise RuntimeError("BROWSER_SHEET_WIDTH_MISMATCH")
        if inked >= css_height * scale:
            raise RuntimeError("BROWSER_SHEET_OVERFLOW")
        if not model.PAGE_MIN_HEIGHT <= height <= model.PAGE_MAX_HEIGHT:
            raise RuntimeError("BROWSER_SHEET_HEIGHT_OUT_OF_BOUNDS")
        with Image.open(target) as image:
            image.convert("RGB").crop((0, 0, width, height)).save(target, format="PNG", optimize=False, compress_level=9)
    finally:
        shutil.rmtree(profile, ignore_errors=True)
    data = target.read_bytes()
    return {"path": target, "data": data, "width": width, "height": height, "blocks": [],
            "engine": {"name": "headless-chrome", "binary": str(binary), "css_width": css_width, "scale": scale,
                       "css_height": css_height, "inked_bottom": inked, "clipping_detected": False,
                       "markup": str(sheet_path), "markup_sha256": hashlib.sha256(markup.encode()).hexdigest(),
                       "fonts": "browser-resolved system sans and monospace"}}
