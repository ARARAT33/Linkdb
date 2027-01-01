#!/usr/bin/env python3
"""Submit a small, controlled batch of freshly crawled pages to Internet Archive Save Page Now."""
from __future__ import annotations
import datetime as dt
import json
import os
from pathlib import Path
import time
import requests

ROOT = Path(__file__).resolve().parents[1]
LINKS = ROOT / "data" / "c" / "links"
OUT = ROOT / "data" / "save_now" / "results.jsonl"
BASE = "https://web.archive.org"

def read_results():
    seen = set()
    if OUT.exists():
        with OUT.open("r", encoding="utf-8") as f:
            for line in f:
                try:
                    row = json.loads(line)
                    if row.get("url") and row.get("status") not in {"rate_limited", "rejected", "error"}:
                        seen.add(row["url"])
                except Exception:
                    continue
    return seen

def archive_link(url):
    return "https://web.archive.org/web/*/" + url

def main():
    run_id = os.getenv("GITHUB_RUN_ID")
    attempt = os.getenv("GITHUB_RUN_ATTEMPT", "1")
    if not run_id:
        raise RuntimeError("GITHUB_RUN_ID is required; run this from the 1-minute GitHub Actions test.")
    run_dir = LINKS / f"{run_id}-{attempt}"
    manifest_path = run_dir / "manifest.json"
    if not manifest_path.is_file():
        raise RuntimeError(f"Missing crawl manifest: {manifest_path.relative_to(ROOT)}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    candidates = []
    for relative in manifest.get("parts", []):
        path = ROOT / relative
        if not path.is_file():
            continue
        with path.open("r", encoding="utf-8") as f:
            for line in f:
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    continue
                # Save successfully crawled HTML pages, not merely discovered outlinks.
                if row.get("source") == "SpiderNet crawl" and row.get("domain") and row.get("url"):
                    candidates.append(row["url"])
    unique = list(dict.fromkeys(candidates))
    already = read_results()
    todo = [u for u in unique if u not in already]
    limit = max(1, min(3, int(os.getenv("SAVE_NOW_LIMIT", "3"))))
    batch = todo[:limit]
    if not batch:
        print(f"Save Now test: no unsubmitted crawled HTML URLs in run {run_id}-{attempt}.")
        return

    access = os.getenv("IA_ACCESS_KEY", "").strip()
    secret = os.getenv("IA_SECRET_KEY", "").strip()
    if not access or not secret:
        raise RuntimeError("Missing IA_ACCESS_KEY / IA_SECRET_KEY. Configure the existing Internet Archive S3 secrets in GitHub Actions.")
    session = requests.Session()
    session.headers.update({
        "Authorization": f"LOW {access}:{secret}",
        "Accept": "application/json",
        "User-Agent": "SpiderNetSaveNow/1.0 (+https://github.com/ARARAT33/Linkdb)",
    })
    OUT.parent.mkdir(parents=True, exist_ok=True)
    now = dt.datetime.now(dt.timezone.utc).isoformat()
    completed = 0
    with OUT.open("a", encoding="utf-8") as output:
        for index, url in enumerate(batch):
            record = {
                "url": url, "submitted_at_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
                "status": "unknown", "job_id": None, "archive_url": None,
                "wayback_url": archive_link(url), "run_id": f"{run_id}-{attempt}",
            }
            try:
                response = session.post(
                    BASE + "/save",
                    data={"url": url, "capture_outlinks": "0", "capture_all": "0", "skip_first_archive": "1"},
                    timeout=(15, 45),
                )
                record["http_status"] = response.status_code
                if response.status_code == 429:
                    record["status"] = "rate_limited"
                    record["error"] = "Internet Archive rate limit; URL left for a later run."
                elif not response.ok:
                    record["status"] = "rejected"
                    record["error"] = f"Save Page Now returned HTTP {response.status_code}: {response.text[:240]}"
                else:
                    try:
                        payload = response.json()
                    except Exception:
                        payload = {}
                    record["job_id"] = payload.get("job_id") or payload.get("jobId")
                    record["status"] = payload.get("status") or ("submitted" if record["job_id"] else "accepted")
                    record["response"] = payload
                    # Keep a conservative "submitted" state until a status endpoint confirms capture.
                    if record["job_id"]:
                        for _ in range(6):
                            time.sleep(5)
                            check = session.get(BASE + "/save/status/" + str(record["job_id"]), timeout=(10, 20))
                            if not check.ok:
                                continue
                            try:
                                state = check.json()
                            except Exception:
                                continue
                            record["status_response"] = state
                            state_text = str(state.get("status", "")).lower()
                            if state_text in {"success", "completed", "complete", "done"}:
                                record["status"] = "archived"
                                candidate = state.get("archive_url") or state.get("archived_url")
                                if isinstance(candidate, str) and "web.archive.org/web/" in candidate:
                                    record["archive_url"] = candidate
                                break
                            if state_text in {"failed", "error"}:
                                record["status"] = "failed"
                                break
                if record["status"] in {"submitted", "accepted", "archived"}:
                    completed += 1
            except requests.Timeout as exc:
                # A timeout can occur after IA accepted the job; never auto-resubmit blindly.
                record["status"] = "unknown"
                record["error"] = "Request timed out; outcome may be unknown. Verify in Wayback before retrying."
            except Exception as exc:
                record["status"] = "error"
                record["error"] = str(exc)[:300]
            output.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")
            output.flush()
            print(f"Save Now {index + 1}/{len(batch)}: {record['status']} {url}", flush=True)
            # Stay comfortably below common authenticated request pacing.
            if index + 1 < len(batch):
                time.sleep(12)
    print(f"Save Now test finished: submitted/accepted/archived={completed}, attempted={len(batch)}, candidates={len(unique)}, already recorded={len(already)}.", flush=True)

if __name__ == "__main__":
    main()
