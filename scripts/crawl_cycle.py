#!/usr/bin/env python3
"""Two-hour SpiderNet URL crawler. State is committed to Linkdb between runs."""
from __future__ import annotations
import concurrent.futures as cf
import datetime as dt
import hashlib
import html
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import random
import re
import sys
import time
import threading
from urllib.parse import urljoin, urlsplit, urlunsplit, parse_qsl, urlencode
from urllib.robotparser import RobotFileParser

import requests

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"
DAILY = DATA / "daily"
FULL = ROOT / "link" / "data" / "full.json"
QUEUE = DATA / "crawl_queue.txt"
SEEN = DATA / "seen_urls.txt"
CRAWLED = DATA / "crawled_urls.txt"
UA = "SpiderNetBot/1.0 (+https://spidernet.aweconnect.dpdns.org/)"
MAX_BODY = 900_000
MAX_LINKS = 80
WORKERS = max(2, min(12, int(os.getenv("CRAWL_WORKERS", "8"))))
HOST_STATE_LOCK = threading.Lock()
HOST_LOCKS: dict[str, threading.Lock] = {}
HOST_LAST_REQUEST: dict[str, float] = {}
BUDGET = int(os.getenv("CRAWL_SECONDS", "6900"))
TRACKING = {"fbclid", "gclid", "dclid", "mc_cid", "mc_eid", "ref_src"}

def normalize(raw: str, base: str | None = None) -> str | None:
    try:
        u = urlsplit(urljoin(base or "", raw.strip()))
        scheme = u.scheme.lower()
        if scheme not in ("http", "https") or not u.hostname or u.username or u.password:
            return None
        host = u.hostname.encode("idna").decode("ascii").lower()
        if host == "localhost" or host.endswith((".local", ".localhost")):
            return None
        if re.match(r"^(127\.|10\.|192\.168\.|169\.254\.|0\.)", host) or re.match(r"^172\.(1[6-9]|2\d|3[01])\.", host):
            return None
        port = u.port
        netloc = host if not port or (scheme == "http" and port == 80) or (scheme == "https" and port == 443) else f"{host}:{port}"
        path = re.sub(r"/{2,}", "/", u.path or "/")
        query = [(k, v) for k, v in parse_qsl(u.query, keep_blank_values=True) if k.lower() not in TRACKING and not k.lower().startswith("utm_")]
        query.sort()
        result = urlunsplit((scheme, netloc, path, urlencode(query, doseq=True), ""))
        return result[:2048] if len(result) < 2048 else None
    except Exception:
        return None

class PageParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.links, self.title_parts, self.desc = [], [], ""
        self.in_title = False
    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag.lower() == "a" and a.get("href") and len(self.links) < MAX_LINKS:
            self.links.append(a["href"])
        if tag.lower() == "title":
            self.in_title = True
        if tag.lower() == "meta" and a.get("name", "").lower() == "description":
            self.desc = a.get("content", "")[:700]
    def handle_endtag(self, tag):
        if tag.lower() == "title":
            self.in_title = False
    def handle_data(self, data):
        if self.in_title and len("".join(self.title_parts)) < 500:
            self.title_parts.append(data)

def read_set(path: Path) -> set[str]:
    if not path.exists():
        return set()
    return {x.strip() for x in path.read_text(encoding="utf-8").splitlines() if x.strip()}

def write_set(path: Path, values: set[str]):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(x + "\n" for x in sorted(values)), encoding="utf-8")

def seed_urls(existing: dict[str, dict]) -> list[str]:
    seeds = set(existing)
    # Add a broad starter set from the public Tranco top-sites list on first runs.
    if not CRAWLED.exists() or CRAWLED.stat().st_size < 100:
        try:
            r = requests.get("https://tranco-list.eu/top-1m.csv.zip", headers={"User-Agent": UA}, timeout=45)
            r.raise_for_status()
            import zipfile, io
            with zipfile.ZipFile(io.BytesIO(r.content)) as z:
                name = z.namelist()[0]
                for line in z.open(name):
                    try:
                        domain = line.decode("utf-8", "ignore").strip().split(",")[-1].strip()
                        if domain and " " not in domain:
                            seeds.add("https://" + domain + "/")
                        if len(seeds) >= 1200:
                            break
                    except Exception:
                        continue
        except Exception as e:
            print(f"Tranco seed list unavailable; continuing with stored seeds: {e}", flush=True)
    return sorted(seeds)

def robots_allowed(url: str, cache: dict[str, RobotFileParser]) -> bool:
    p = urlsplit(url)
    origin = f"{p.scheme}://{p.netloc}"
    if origin not in cache:
        rp = RobotFileParser()
        rp.set_url(origin + "/robots.txt")
        try:
            response = requests.get(rp.url, headers={"User-Agent": UA}, timeout=8)
            if response.status_code in (401, 403):
                rp.parse(["User-agent: *", "Disallow: /"])
            elif response.status_code == 200:
                rp.parse(response.text[:100_000].splitlines())
            else:
                rp.parse(["User-agent: *", "Disallow:"])
        except Exception:
            rp.parse(["User-agent: *", "Disallow: /"])
        cache[origin] = rp
    return cache[origin].can_fetch(UA, url)

def fetch_page(url: str, robots_cache: dict[str, RobotFileParser]):
    try:
        parsed = urlsplit(url)
        origin = f"{parsed.scheme}://{parsed.netloc}"
        with HOST_STATE_LOCK:
            host_lock = HOST_LOCKS.setdefault(origin, threading.Lock())
        with host_lock:
            if not robots_allowed(url, robots_cache):
                return {"url": url, "blocked": True, "links": []}
            rp = robots_cache.get(origin)
            delay = max(1.0, float((rp.crawl_delay(UA) if rp else None) or 1.0))
            wait = delay - (time.monotonic() - HOST_LAST_REQUEST.get(origin, 0.0))
            if wait > 0:
                time.sleep(wait)
            HOST_LAST_REQUEST[origin] = time.monotonic()
            response = requests.get(url, headers={"User-Agent": UA, "Accept": "text/html,application/xhtml+xml"}, timeout=(8, 18), allow_redirects=False, stream=True)
        if 300 <= response.status_code < 400:
            target = normalize(response.headers.get("location", ""), url)
            return {"url": url, "redirect": True, "links": [target] if target else []}
        if response.status_code >= 400:
            return {"url": url, "error": f"HTTP {response.status_code}", "links": []}
        if "text/html" not in response.headers.get("content-type", "").lower() and "xhtml" not in response.headers.get("content-type", "").lower():
            return {"url": url, "non_html": True, "links": []}
        chunks, size = [], 0
        for chunk in response.iter_content(32_768):
            if not chunk:
                continue
            size += len(chunk)
            if size > MAX_BODY:
                break
            chunks.append(chunk)
        raw = b"".join(chunks)
        encoding = response.encoding or "utf-8"
        source = raw.decode(encoding, "replace")
        parser = PageParser()
        parser.feed(source)
        final_url = normalize(response.url) or url
        links = sorted({v for x in parser.links if (v := normalize(x, final_url))})
        title = html.unescape(" ".join(" ".join(parser.title_parts).split()))[:400]
        desc = html.unescape(" ".join(parser.desc.split()))[:700]
        return {"url": final_url, "title": title, "description": desc, "domain": urlsplit(final_url).hostname or "", "links": links, "status_code": response.status_code}
    except Exception as e:
        return {"url": url, "error": str(e)[:220], "links": []}

def main():
    DATA.mkdir(exist_ok=True); DAILY.mkdir(parents=True, exist_ok=True); FULL.parent.mkdir(parents=True, exist_ok=True)
    old = {}
    if FULL.exists():
        try:
            payload = json.loads(FULL.read_text(encoding="utf-8"))
            old = {x["url"]: x for x in payload.get("urls", []) if isinstance(x, dict) and x.get("url")}
        except Exception:
            old = {}
    seen, crawled = read_set(SEEN), read_set(CRAWLED)
    queue = [x for x in read_set(QUEUE) if x not in crawled]
    if not queue:
        queue = [x for x in seed_urls(old) if x not in crawled]
    if not queue:
        raise RuntimeError("No crawl seeds available")
    now_utc = dt.datetime.now(dt.timezone.utc)
    utc_today = now_utc.date().isoformat()
    today = (now_utc + dt.timedelta(hours=4)).date().isoformat()
    delta_path = DAILY / f"{today}.jsonl"
    new_rows = {}
    for seed in queue:
        if seed not in seen:
            seen.add(seed)
            new_rows[seed] = {
                "url": seed,
                "url_sha256": hashlib.sha256(seed.encode()).hexdigest(),
                "discovered_date_utc": utc_today,
                "discovered_date_yerevan": today,
                "source": "Tranco seed / SpiderNet",
            }
    robots_cache = {}
    deadline = time.monotonic() + BUDGET
    attempted = succeeded = 0
    discovered = len(new_rows)
    print(f"Starting crawl: queue={len(queue)} workers={WORKERS} budget={BUDGET}s", flush=True)
    with cf.ThreadPoolExecutor(max_workers=WORKERS) as pool:
        while queue and time.monotonic() < deadline:
            batch, queue = queue[:WORKERS * 3], queue[WORKERS * 3:]
            futures = [pool.submit(fetch_page, u, robots_cache) for u in batch]
            for future in cf.as_completed(futures):
                row = future.result()
                attempted += 1
                url = row["url"]
                crawled.add(url)
                if row.get("error"):
                    continue
                if row.get("blocked") or row.get("non_html"):
                    continue
                succeeded += 1
                for link in row.get("links", []):
                    if link not in seen:
                        seen.add(link); queue.append(link); discovered += 1
                        new_rows[link] = {
                            "url": link,
                            "url_sha256": hashlib.sha256(link.encode()).hexdigest(),
                            "discovered_date_utc": utc_today,
                            "discovered_date_yerevan": today,
                            "source": "SpiderNet GitHub Actions",
                        }
                if url not in old:
                    old[url] = {
                        "url": url,
                        "url_sha256": hashlib.sha256(url.encode()).hexdigest(),
                        "discovered_date_utc": utc_today,
                        "discovered_date_yerevan": today,
                        "source": "SpiderNet GitHub Actions",
                        "domain": row.get("domain", ""),
                        "title": row.get("title", ""),
                        "description": row.get("description", ""),
                    }
                if attempted % 100 == 0:
                    print(f"Progress: fetched={attempted} html={succeeded} new_links={discovered} queue={len(queue)}", flush=True)
            # Keep remaining URLs even if a time budget is reached mid-batch.
            if time.monotonic() >= deadline:
                queue = batch[len(futures):] + queue
                break
    # Add all URLs found during this cycle to the full master index.
    for url, row in new_rows.items():
        old.setdefault(url, row)
    with delta_path.open("a", encoding="utf-8") as f:
        for url in sorted(new_rows):
            f.write(json.dumps(new_rows[url], ensure_ascii=False, sort_keys=True) + "\n")
    write_set(SEEN, seen)
    write_set(CRAWLED, crawled)
    write_set(QUEUE, set(queue))
    full_rows = sorted(old.values(), key=lambda x: x.get("url", ""))
    FULL.write_text(json.dumps({
        "generated_at_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
        "total_urls": len(full_rows),
        "urls": full_rows,
    }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"Cycle finished: attempted={attempted} successful_html={succeeded} newly_discovered={len(new_rows)} pending_queue={len(queue)} total_index={len(full_rows)}", flush=True)
    summary = {
        "date_yerevan": today, "generated_at_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
        "attempted": attempted, "successful_html": succeeded, "new_urls": len(new_rows),
        "pending_queue": len(queue), "total_urls": len(full_rows)
    }
    (DATA / "last_crawl.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")

if __name__ == "__main__":
    main()
