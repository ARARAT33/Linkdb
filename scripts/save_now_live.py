#!/usr/bin/env python3
"""Submit live crawler discoveries to Internet Archive with conservative pacing."""
from __future__ import annotations
import datetime as dt
import json
import os
from pathlib import Path
import time
import requests

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data" / "save_now"
RESULTS = DATA / "results.jsonl"
PENDING = DATA / "pending.txt"
BASE = "https://web.archive.org"
POLL_TRIES = 4
POLL_SECONDS = 5
SUBMIT_GAP_SECONDS = 4
MAX_PER_RUN = max(1, min(250, int(os.getenv("SAVE_NOW_LIMIT", "250"))))

def read_recorded():
    recorded = set()
    if RESULTS.exists():
        with RESULTS.open("r", encoding="utf-8") as stream:
            for line in stream:
                try:
                    row = json.loads(line)
                    status = row.get("status", "")
                    if row.get("url") and status not in {"rate_limited", "rejected", "error", "failed"}:
                        recorded.add(row["url"])
                except Exception:
                    continue
    return recorded

def write_pending(urls):
    PENDING.parent.mkdir(parents=True, exist_ok=True)
    temp = PENDING.with_suffix(".tmp")
    temp.write_text("".join(url + "\n" for url in dict.fromkeys(urls)), encoding="utf-8")
    os.replace(temp, PENDING)

def wayback_history(url):
    return "https://web.archive.org/web/*/" + url

def main():
    run_id = os.getenv("GITHUB_RUN_ID")
    attempt = os.getenv("GITHUB_RUN_ATTEMPT", "1")
    if not run_id:
        raise RuntimeError("GITHUB_RUN_ID is required.")
    run_dir = ROOT / "data" / "c" / "links" / (run_id + "-" + attempt)
    feed = run_dir / "save-now-candidates.jsonl"
    finished = run_dir / "crawl.finished"
    access = os.getenv("IA_ACCESS_KEY", "").strip()
    secret = os.getenv("IA_SECRET_KEY", "").strip()
    if not access or not secret:
        raise RuntimeError("Missing IA_ACCESS_KEY / IA_SECRET_KEY GitHub Actions secrets.")
    session = requests.Session()
    session.headers.update({
        "Authorization": "LOW " + access + ":" + secret,
        "Accept": "application/json",
        "User-Agent": "SpiderNetSaveNow/1.1 (+https://github.com/ARARAT33/Linkdb)",
    })
    DATA.mkdir(parents=True, exist_ok=True)
    recorded = read_recorded()
    queued = set()
    queue = []
    if PENDING.exists():
        for url in PENDING.read_text(encoding="utf-8").splitlines():
            url = url.strip()
            if url and url not in recorded and url not in queued:
                queue.append(url)
                queued.add(url)
    feed_position = 0
    attempted = 0
    print("Live Save Now worker started for crawl " + run_id + "-" + attempt + "; previous pending=" + str(len(queue)), flush=True)

    def collect_new():
        nonlocal feed_position
        if not feed.exists():
            return
        with feed.open("r", encoding="utf-8") as stream:
            stream.seek(feed_position)
            while True:
                line = stream.readline()
                if not line:
                    break
                feed_position = stream.tell()
                try:
                    url = json.loads(line).get("url", "").strip()
                except Exception:
                    continue
                if url and url not in recorded and url not in queued:
                    queue.append(url)
                    queued.add(url)

    def save_one(url):
        row = {
            "url": url,
            "submitted_at_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
            "status": "unknown",
            "job_id": None,
            "archive_url": None,
            "wayback_url": wayback_history(url),
            "run_id": run_id + "-" + attempt,
        }
        try:
            response = session.post(
                BASE + "/save",
                data={"url": url, "capture_outlinks": "0", "capture_all": "0", "skip_first_archive": "1"},
                timeout=(15, 45),
            )
            row["http_status"] = response.status_code
            if response.status_code == 429:
                row["status"] = "rate_limited"
                row["error"] = "Internet Archive rate limit; URL remains queued for a later cycle."
                return row
            if not response.ok:
                row["status"] = "rejected"
                row["error"] = "Save Page Now returned HTTP " + str(response.status_code) + ": " + response.text[:220]
                return row
            try:
                payload = response.json()
            except Exception:
                payload = {}
            row["job_id"] = payload.get("job_id") or payload.get("jobId")
            row["response"] = payload
            row["status"] = payload.get("status") or ("submitted" if row["job_id"] else "accepted")
            if row["job_id"]:
                for _ in range(POLL_TRIES):
                    time.sleep(POLL_SECONDS)
                    check = session.get(BASE + "/save/status/" + str(row["job_id"]), timeout=(10, 20))
                    if not check.ok:
                        continue
                    try:
                        state = check.json()
                    except Exception:
                        continue
                    row["status_response"] = state
                    state_text = str(state.get("status", "")).lower()
                    if state_text in {"success", "completed", "complete", "done"}:
                        row["status"] = "archived"
                        candidate = state.get("archive_url") or state.get("archived_url")
                        if isinstance(candidate, str) and "web.archive.org/web/" in candidate:
                            row["archive_url"] = candidate
                        break
                    if state_text in {"failed", "error"}:
                        row["status"] = "failed"
                        break
        except requests.Timeout:
            row["status"] = "unknown"
            row["error"] = "Request timed out; outcome may be unknown. Do not blindly resubmit."
        except Exception as exc:
            row["status"] = "error"
            row["error"] = str(exc)[:240]
        return row

    with RESULTS.open("a", encoding="utf-8") as output:
        while True:
            collect_new()
            if queue and attempted < MAX_PER_RUN:
                url = queue.pop(0)
                queued.discard(url)
                row = save_one(url)
                output.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")
                output.flush()
                status = row["status"]
                if status in {"submitted", "accepted", "archived", "unknown"}:
                    recorded.add(url)
                elif status == "rate_limited":
                    queue.insert(0, url)
                    queued.add(url)
                    write_pending(queue)
                    print("Save Now rate limited; preserving the remaining queue for the next cycle.", flush=True)
                    time.sleep(60)
                    break
                elif status in {"error", "failed"}:
                    # Defer transient/failed captures to a later two-hour cycle; do not loop on one URL now.
                    recorded.add(url)
                    queue.append(url)
                    queued.add(url)
                attempted += 1
                print("Live Save Now " + str(attempted) + "/" + str(MAX_PER_RUN) + ": " + status + " " + url, flush=True)
                write_pending(queue)
                if attempted < MAX_PER_RUN:
                    time.sleep(SUBMIT_GAP_SECONDS)
                continue
            if finished.exists():
                collect_new()
                if not queue or attempted >= MAX_PER_RUN:
                    break
            time.sleep(5)

    write_pending(queue)
    print("Live Save Now finished: attempted=" + str(attempted) + ", still queued=" + str(len(queue)) + ". Remaining URLs will be handled in a later two-hour cycle.", flush=True)

if __name__ == "__main__":
    main()
