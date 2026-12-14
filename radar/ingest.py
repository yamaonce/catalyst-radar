"""Explicit owner route for pasted text, a submitted link or an uploaded PDF.

No mailbox integration: material only enters through `python3 -m radar ingest`, is stored under
data/manual with its own attribution, and joins the next collection as source manual_ingestion.
Owner-submitted material is never treated as independently verified.
"""
from __future__ import annotations

import shutil
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from .model import FeedError, iso, safe_url, timestamp
from .storage import write_json


def submit(root: Path, *, title: str, text: str | None = None, url: str | None = None,
           pdf: Path | None = None, publisher: str | None = None, published: str | None = None) -> dict:
    supplied = sum(bool(value) for value in (text, url, pdf))
    if supplied != 1:
        raise FeedError("INGEST_REQUIRES_EXACTLY_ONE_OF_TEXT_URL_PDF")
    title = (title or "").strip()
    if not title or len(title) > 400 or any(ord(char) < 32 for char in title):
        raise FeedError("INGEST_TITLE_REQUIRED_MAX_400")
    if published is not None:
        timestamp(published)
    if publisher is not None and (not isinstance(publisher, str) or len(publisher.strip()) > 200):
        raise FeedError("INVALID_INGEST_PUBLISHER")
    if url is not None and not (isinstance(url, str) and url.startswith("https://") and safe_url(url)):
        raise FeedError("INGEST_URL_MUST_BE_HTTPS")
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    entry_id = stamp + "-" + uuid4().hex[:8]
    directory = root / "data" / "manual"
    entry = {"id": entry_id, "submitted_at": iso(datetime.now(timezone.utc)), "title": title,
             "publisher": publisher.strip() if isinstance(publisher, str) and publisher.strip() else None,
             "published_at": published}
    if pdf is not None:
        pdf = Path(pdf)
        if not pdf.exists() or not pdf.is_file():
            raise FeedError("INGEST_PDF_NOT_FOUND")
        destination = directory / "files" / (entry_id + ".pdf")
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(pdf, destination)
        entry.update(kind="PDF", pdf_path=str(destination.relative_to(root)),
                     access_note="PDF_TEXT_EXTRACTION_UNAVAILABLE_IN_STDLIB_RUNTIME; the file is stored for the owner and the capture carries the supplied title only.")
    elif url is not None:
        entry.update(kind="URL", url=url,
                     access_note="Article text is fetched during the next collection when reachable; the access level is recorded per story.")
    else:
        if any(ord(char) < 32 and char not in "\n\t" for char in text):
            raise FeedError("INVALID_INGEST_TEXT")
        entry.update(kind="TEXT", text=text.strip()[:100000])
    write_json(directory / (entry_id + ".json"), entry)
    return {"status": "STORED", "id": entry_id, "kind": entry["kind"],
            "path": str((directory / (entry_id + ".json")).relative_to(root)),
            "note": "Manual material joins the next `collect` as source manual_ingestion with its own attribution; it is never treated as independently verified."}
