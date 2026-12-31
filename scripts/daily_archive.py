#!/usr/bin/env python3
"""Upload the completed UTC-day SpiderNet URL delta to Internet Archive."""
from __future__ import annotations
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
from internetarchive import upload

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"
DAILY = DATA / "daily"
COLLECTION = os.getenv("IA_COLLECTION", "aweone")

def main():
    access, secret = os.getenv("IA_ACCESS_KEY"), os.getenv("IA_SECRET_KEY")
    if not access or not secret:
        raise RuntimeError("Missing IA_ACCESS_KEY or IA_SECRET_KEY GitHub Actions secrets")
    # At 20:00 UTC it is already 00:00 on the next date in Yerevan.
    local_now = dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=4)
    archive_date = (local_now.date() - dt.timedelta(days=1) if local_now.hour == 0 else local_now.date()).isoformat()
    delta = DAILY / f"{archive_date}.jsonl"
    if not delta.exists():
        delta.write_text("", encoding="utf-8")
    content = delta.read_bytes()
    digest = hashlib.sha256(content).hexdigest()
    count = sum(1 for x in content.splitlines() if x.strip())
    manifest = DAILY / f"{archive_date}.manifest.json"
    details = {
        "date_yerevan": archive_date,
        "finalized_at_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
        "new_unique_urls": count,
        "file": delta.name,
        "bytes": len(content),
        "sha256": digest,
        "archive_item": f"spidernet-links-{archive_date}",
        "collection": COLLECTION,
    }
    manifest.write_text(json.dumps(details, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    item = f"spidernet-links-{archive_date}"
    files = [str(manifest)]
    if count:
        files.insert(0, str(delta))
    responses = upload(
        item, files, access_key=access, secret_key=secret,
        metadata={
            "mediatype": "data", "collection": COLLECTION,
            "title": f"SpiderNet daily URL archive — {archive_date}",
            "description": f"Daily deduplicated URL discoveries. {count} new URLs. SHA-256: {digest}",
            "creator": "SpiderNet", "subject": ["web crawl", "URL index", "web archive", "SpiderNet"],
        }, retries=5, retries_sleep=30,
    )
    failures = [r for r in responses if not r.ok]
    if failures:
        raise RuntimeError("Internet Archive upload failed: " + "; ".join(f"{r.status_code} {r.text[:200]}" for r in failures))
    print(f"Uploaded {count} URLs to https://archive.org/details/{item} (collection: {COLLECTION})")

if __name__ == "__main__":
    main()
