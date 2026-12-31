#!/usr/bin/env python3
"""Fetch SpiderNet URLs, deduplicate, save a daily delta, and upload it to IA."""
from __future__ import annotations
import datetime as dt
import hashlib
import json
import os
import re
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode

import requests
from internetarchive import upload

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"
DAILY = DATA / "daily"
RUN_DATA = ROOT / "run" / "data"
FULL_DATA = ROOT / "link" / "data"
FULL_FILE = FULL_DATA / "full.json"
LEDGER = DATA / "seen_urls.txt"
HASHES = DATA / "seen_hashes.txt"
API = os.environ.get("SPIDERNET_API", "https://spidernet.araratavetisyan777999.workers.dev").rstrip("/")
IA_COLLECTION = os.environ.get("IA_COLLECTION", "aweone")
TRACKING = {"fbclid", "gclid", "dclid", "mc_cid", "mc_eid", "ref_src"}
SESSION = requests.Session()
SESSION.headers.update({"User-Agent": "SpiderNet-LinkDB-Archive/1.0 (+https://github.com/ARARAT33/Linkdb)"})

def normalize(raw: str) -> str | None:
    try:
        p = urlsplit(raw.strip())
        if p.scheme.lower() not in ("http", "https") or not p.hostname or p.username or p.password:
            return None
        host = p.hostname.encode("idna").decode("ascii").lower()
        port = p.port
        netloc = host if not port or (p.scheme.lower() == "http" and port == 80) or (p.scheme.lower() == "https" and port == 443) else f"{host}:{port}"
        path = re.sub(r"/{2,}", "/", p.path or "/")
        if path != "/":
            path = path.rstrip("/")
        query = [(k, v) for k, v in parse_qsl(p.query, keep_blank_values=True) if k.lower() not in TRACKING and not k.lower().startswith("utm_")]
        query.sort()
        return urlunsplit((p.scheme.lower(), netloc, path, urlencode(query, doseq=True), ""))
    except Exception:
        return None

def read_lines(path: Path) -> set[str]:
    if not path.exists():
        return set()
    with path.open(encoding="utf-8") as f:
        return {line.strip() for line in f if line.strip()}

def fetch_all() -> list[str]:
    out, offset, limit = [], 0, 100
    while True:
        response = SESSION.get(f"{API}/api/links", params={"limit": limit, "offset": offset}, timeout=60)
        response.raise_for_status()
        payload = response.json()
        batch = payload.get("links") or []
        if not isinstance(batch, list):
            raise RuntimeError("SpiderNet API returned an unexpected links field")
        out.extend(str(x.get("url", "")) for x in batch if isinstance(x, dict))
        if len(batch) < limit:
            break
        offset += len(batch)
        if offset > 10_000_000:
            raise RuntimeError("Safety stop: API pagination exceeded 10 million records")
        time.sleep(0.2)
    return out

def main() -> int:
    access, secret = os.environ.get("IA_ACCESS_KEY"), os.environ.get("IA_SECRET_KEY")
    if not access or not secret:
        raise RuntimeError("Missing IA_ACCESS_KEY or IA_SECRET_KEY GitHub Actions secret")
    DATA.mkdir(parents=True, exist_ok=True)
    DAILY.mkdir(parents=True, exist_ok=True)
    seen = read_lines(LEDGER)
    known_hashes = read_lines(HASHES)
    normalized = set()
    all_raw = fetch_all()
    for raw in all_raw:
        url = normalize(raw)
        if url and url not in seen:
            normalized.add(url)
    new_urls = sorted(normalized)
    date = dt.datetime.now(dt.timezone.utc).date().isoformat()
    delta = DAILY / f"{date}.jsonl"
    manifest = DAILY / f"{date}.manifest.json"
    if delta.exists():
        # Idempotency: never replace a prior daily archive with an empty/partial rerun.
        prior = [json.loads(x)["url"] for x in delta.read_text(encoding="utf-8").splitlines() if x.strip()]
        new_urls = sorted(set(new_urls) - set(prior))
    records = []
    for url in new_urls:
        digest = hashlib.sha256(url.encode("utf-8")).hexdigest()
        if digest not in known_hashes:
            records.append({"url": url, "url_sha256": digest, "discovered_date_utc": date, "source": "SpiderNet"})
    # Keep an immutable result file for every GitHub Actions run.
    RUN_DATA.mkdir(parents=True, exist_ok=True)
    run_id = os.environ.get("GITHUB_RUN_ID") or dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    run_attempt = os.environ.get("GITHUB_RUN_ATTEMPT", "1")
    run_file = RUN_DATA / f"{run_id}-{run_attempt}.jsonl"
    run_records = []
    for raw in all_raw:
        url = normalize(raw)
        if url:
            run_records.append({
                "url": url,
                "url_sha256": hashlib.sha256(url.encode("utf-8")).hexdigest(),
                "discovered_date_utc": date,
                "source": "SpiderNet",
            })
    run_records = sorted({row["url"]: row for row in run_records}.values(), key=lambda row: row["url"])
    with run_file.open("w", encoding="utf-8") as f:
        for row in run_records:
            f.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")

    # Rebuild the public master index from the previous master, daily shards and live crawler API.
    FULL_DATA.mkdir(parents=True, exist_ok=True)
    full_by_url = {}
    if FULL_FILE.exists():
        try:
            previous = json.loads(FULL_FILE.read_text(encoding="utf-8"))
            for row in previous.get("urls", []):
                if isinstance(row, dict) and row.get("url"):
                    full_by_url[row["url"]] = row
        except (OSError, ValueError, TypeError):
            pass
    for shard in sorted(DAILY.glob("*.jsonl")):
        try:
            for line in shard.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    row = json.loads(line)
                    if row.get("url"):
                        full_by_url[row["url"]] = row
        except (OSError, ValueError, TypeError):
            continue
    for raw in all_raw:
        url = normalize(raw)
        if url and url not in full_by_url:
            full_by_url[url] = {
                "url": url,
                "url_sha256": hashlib.sha256(url.encode("utf-8")).hexdigest(),
                "discovered_date_utc": date,
                "source": "SpiderNet",
            }
    for row in records:
        full_by_url[row["url"]] = row
    full_rows = sorted(full_by_url.values(), key=lambda row: row.get("url", ""))
    full_payload = {
        "generated_at_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
        "total_urls": len(full_rows),
        "urls": full_rows,
    }
    FULL_FILE.write_text(json.dumps(full_payload, ensure_ascii=False, separators=(",", ":")) + "\n", encoding="utf-8")
    print(f"Run result: {run_file.relative_to(ROOT)} ({len(run_records)} observed URLs)")
    print(f"Master index: {FULL_FILE.relative_to(ROOT)} ({len(full_rows)} total URLs)")

    if not records:
        print("No new unique URLs in this run; master index refreshed.")
        return 0
    with delta.open("a", encoding="utf-8") as f:
        for row in records:
            f.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")
    daily_count = sum(1 for line in delta.open(encoding="utf-8") if line.strip())
    all_seen = seen | {r["url"] for r in records}
    all_hashes = known_hashes | {r["url_sha256"] for r in records}
    LEDGER.write_text("".join(x + "\n" for x in sorted(all_seen)), encoding="utf-8")
    HASHES.write_text("".join(x + "\n" for x in sorted(all_hashes)), encoding="utf-8")
    content = delta.read_bytes()
    manifest_data = {
        "date_utc": date,
        "new_unique_urls": daily_count,
        "file": delta.name,
        "bytes": len(content),
        "sha256": hashlib.sha256(content).hexdigest(),
        "archive_item": f"spidernet-links-{date}",
        "collection": IA_COLLECTION,
    }
    manifest.write_text(json.dumps(manifest_data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    index_files = []
    for manifest_path in sorted(DAILY.glob("*.manifest.json"), reverse=True):
        try:
            entry = json.loads(manifest_path.read_text(encoding="utf-8"))
            index_files.append({"date": entry["date_utc"], "file": entry["file"], "count": int(entry["new_unique_urls"]), "bytes": int(entry["bytes"]), "sha256": entry["sha256"]})
        except (OSError, ValueError, KeyError, TypeError):
            continue
    index_data = {"generated_at_utc": dt.datetime.now(dt.timezone.utc).isoformat(), "total_urls": sum(x["count"] for x in index_files), "files": index_files}
    (DATA / "index.json").write_text(json.dumps(index_data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    # Upload only the daily delta and its manifest to the existing Internet Archive item.
    daily_item = f"spidernet-links-{date}"
    responses = upload(
        daily_item,
        [str(delta), str(manifest)],
        access_key=access,
        secret_key=secret,
        metadata={
            "mediatype": "data",
            "collection": IA_COLLECTION,
            "title": f"SpiderNet newly discovered URLs — {date}",
            "description": f"Daily deduplicated URL delta from SpiderNet. {len(records)} unique URLs. SHA-256: {manifest_data['sha256']}",
            "creator": "SpiderNet",
            "subject": ["web crawl", "URL index", "web archive", "SpiderNet"],
        },
        retries=5,
        retries_sleep=30,
    )
    failures = [r for r in responses if not r.ok]
    if failures:
        raise RuntimeError("Internet Archive upload failed: " + "; ".join(f"{r.status_code} {r.text[:200]}" for r in failures))
    print(f"Uploaded {len(records)} unique URLs to https://archive.org/details/{daily_item} (collection: {IA_COLLECTION})")
    print(f"Daily delta SHA-256: {manifest_data['sha256']}")
    return 0

if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        raise
