#!/usr/bin/env python3
"""Create a compressed full SpiderNet snapshot and mirror it to GitHub + Internet Archive."""
from __future__ import annotations
import datetime as dt
import gzip
import hashlib
import json
import os
import sys
from pathlib import Path

import requests
from internetarchive import upload

ROOT = Path(__file__).resolve().parents[1]
SNAPSHOTS = ROOT / "data" / "snapshots"
API = os.environ.get("SPIDERNET_API", "https://spidernet.araratavetisyan777999.workers.dev").rstrip("/")
COLLECTION = os.environ.get("IA_COLLECTION", "aweone")
PART_BYTES = 20 * 1024 * 1024

def main() -> int:
    access = os.environ.get("IA_ACCESS_KEY")
    secret = os.environ.get("IA_SECRET_KEY")
    if not access or not secret:
        raise RuntimeError("Missing IA_ACCESS_KEY or IA_SECRET_KEY GitHub Actions secrets")
    date = dt.datetime.now(dt.timezone.utc).date().isoformat()
    folder = SNAPSHOTS / date
    folder.mkdir(parents=True, exist_ok=True)
    archive = folder / "spidernet-full.jsonl.gz"
    digest = hashlib.sha256()
    records = pages = queued = 0
    session = requests.Session()
    session.headers.update({"User-Agent": "SpiderNet-Full-Archive/1.0"})
    with session.get(API + "/api/export/full", stream=True, timeout=(30, 600)) as response:
        response.raise_for_status()
        parser = json.JSONDecoder()
        utf8 = __import__("codecs").getincrementaldecoder("utf-8")()
        buffer = ""
        with archive.open("wb") as raw_file:
            with gzip.GzipFile(fileobj=raw_file, mode="wb", compresslevel=6, mtime=0) as compressed:
                def consume(final: bool = False) -> None:
                    nonlocal buffer, records, pages, queued
                    while True:
                        buffer = buffer.lstrip()
                        if buffer.startswith(r"\n"):
                            buffer = buffer[2:]
                            continue
                        if not buffer:
                            return
                        try:
                            row, end = parser.raw_decode(buffer)
                        except json.JSONDecodeError:
                            if final:
                                raise RuntimeError("Full export ended with incomplete or invalid JSON data")
                            return
                        buffer = buffer[end:]
                        line = (json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
                        digest.update(line)
                        compressed.write(line)
                        records += 1
                        if row.get("type") == "page":
                            pages += 1
                        elif row.get("type") == "queued":
                            queued += 1
                for chunk in response.iter_content(chunk_size=128 * 1024):
                    if chunk:
                        buffer += utf8.decode(chunk)
                        consume()
                buffer += utf8.decode(b"", final=True)
                consume(final=True)
    size = archive.stat().st_size
    if records == 0:
        raise RuntimeError("Full export returned zero records; refusing to replace an archive")
    parts = []
    with archive.open("rb") as source:
        part_number = 1
        while chunk := source.read(PART_BYTES):
            name = f"spidernet-full-{date}.part{part_number:03d}"
            path = folder / name
            path.write_bytes(chunk)
            parts.append({"file": name, "bytes": len(chunk), "sha256": hashlib.sha256(chunk).hexdigest()})
            part_number += 1
    archive.unlink()
    manifest_data = {
        "date_utc": date,
        "format": "NDJSON compressed with gzip; concatenate parts in numeric order to reconstruct",
        "records": records,
        "pages": pages,
        "queued_urls": queued,
        "uncompressed_sha256": digest.hexdigest(),
        "compressed_bytes": size,
        "parts": parts,
        "internet_archive_item": f"spidernet-full-{date}",
        "collection": COLLECTION,
    }
    manifest = folder / "manifest.json"
    manifest.write_text(json.dumps(manifest_data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    index_entries = []
    for path in sorted(SNAPSHOTS.glob("*/manifest.json"), reverse=True):
        try:
            m = json.loads(path.read_text(encoding="utf-8"))
            index_entries.append({"date": m["date_utc"], "folder": path.parent.name, "records": m["records"], "pages": m["pages"], "queued_urls": m["queued_urls"], "compressed_bytes": m["compressed_bytes"], "item": m["internet_archive_item"], "parts": len(m["parts"])})
        except (OSError, ValueError, KeyError, TypeError):
            continue
    (SNAPSHOTS / "index.json").write_text(json.dumps({"generated_at_utc": dt.datetime.now(dt.timezone.utc).isoformat(), "snapshots": index_entries}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    files = [str(folder / p["file"]) for p in parts] + [str(manifest)]
    item = f"spidernet-full-{date}"
    responses = upload(
        item,
        files,
        access_key=access,
        secret_key=secret,
        metadata={
            "mediatype": "data",
            "collection": COLLECTION,
            "title": f"SpiderNet full database snapshot — {date}",
            "description": f"Compressed full NDJSON export: {pages} crawled pages and {queued} queued URLs. Reassemble numbered parts in order, then decompress gzip. SHA-256 of uncompressed NDJSON: {digest.hexdigest()}",
            "creator": "SpiderNet",
            "subject": ["SpiderNet", "web crawler", "URL index", "web archive", "NDJSON"],
        },
        retries=5,
        retries_sleep=30,
    )
    failures = [r for r in responses if not r.ok]
    if failures:
        raise RuntimeError("Internet Archive upload failed: " + "; ".join(f"{r.status_code} {r.text[:200]}" for r in failures))
    print(json.dumps({"item": item, "pages": pages, "queued": queued, "records": records, "compressed_bytes": size, "parts": len(parts), "sha256": digest.hexdigest()}))
    return 0

if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        raise
