#!/usr/bin/env python3
"""SpiderNet two-hour crawler. Each run writes immutable, size-limited JSONL parts."""
from __future__ import annotations
import concurrent.futures as cf
import datetime as dt
import hashlib
import html
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import re
import threading
import time
from urllib.parse import urljoin, urlsplit, urlunsplit, parse_qsl, urlencode, quote
from urllib.robotparser import RobotFileParser
import requests

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"
LINKS = DATA / "c" / "links"
FULL = ROOT / "link" / "data" / "full.json"
QUEUE, SEEN, CRAWLED = DATA / "crawl_queue.txt", DATA / "seen_urls.txt", DATA / "crawled_urls.txt"
UA = "SpiderNetBot/1.0 (+https://spidernet.aweconnect.dpdns.org/)"
MAX_BODY, MAX_LINKS, PART_LIMIT = 900_000, 80, 40 * 1024 * 1024
WORKERS = max(2, min(12, int(os.getenv("CRAWL_WORKERS", "8"))))
BUDGET = int(os.getenv("CRAWL_SECONDS", "6600"))
LOCK = threading.Lock()
HOST_LOCKS, HOST_LAST = {}, {}
TRACKING = {"fbclid", "gclid", "dclid", "mc_cid", "mc_eid", "ref_src"}

def normalize(raw, base=None):
    try:
        u = urlsplit(urljoin(base or "", raw.strip()))
        scheme = u.scheme.lower()
        if scheme not in ("http", "https") or not u.hostname or u.username or u.password: return None
        host = u.hostname.encode("idna").decode("ascii").lower()
        if host == "localhost" or host.endswith((".local", ".localhost")): return None
        if re.match(r"^(127\.|10\.|192\.168\.|169\.254\.|0\.)", host) or re.match(r"^172\.(1[6-9]|2\d|3[01])\.", host): return None
        port = u.port
        netloc = host if not port or (scheme == "http" and port == 80) or (scheme == "https" and port == 443) else f"{host}:{port}"
        query = sorted((k,v) for k,v in parse_qsl(u.query, keep_blank_values=True) if k.lower() not in TRACKING and not k.lower().startswith("utm_"))
        path = quote(re.sub(r"/{2,}", "/", u.path or "/"), safe="/%:@!$&'()*+,;=-._~")
        result = urlunsplit((scheme, netloc, path, urlencode(query, doseq=True), ""))
        return result if len(result) < 2048 else None
    except Exception: return None

class Parser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True); self.links=[]; self.title=[]; self.desc=""; self.in_title=False
    def handle_starttag(self, tag, attrs):
        a=dict(attrs)
        if tag.lower()=="a" and a.get("href") and len(self.links)<MAX_LINKS: self.links.append(a["href"])
        if tag.lower()=="title": self.in_title=True
        if tag.lower()=="meta" and a.get("name","").lower()=="description": self.desc=a.get("content","")[:700]
    def handle_endtag(self, tag):
        if tag.lower()=="title": self.in_title=False
    def handle_data(self, data):
        if self.in_title and len("".join(self.title))<500: self.title.append(data)

def read_set(path):
    return {x.strip() for x in path.read_text(encoding="utf-8").splitlines() if x.strip()} if path.exists() else set()
def atomic_write_text(path, content):
    path.parent.mkdir(parents=True,exist_ok=True)
    temporary=path.with_name(path.name+".tmp")
    temporary.write_text(content,encoding="utf-8")
    os.replace(temporary,path)

def write_set(path, values):
    atomic_write_text(path,"".join(x+"\n" for x in sorted(values)))

def robots_allowed(url, cache):
    p=urlsplit(url); origin=f"{p.scheme}://{p.netloc}"
    if origin not in cache:
        rp=RobotFileParser(); rp.set_url(origin+"/robots.txt")
        try:
            r=requests.get(rp.url,headers={"User-Agent":UA},timeout=8)
            if r.status_code in (401,403): rp.parse(["User-agent: *","Disallow: /"])
            elif r.status_code==200: rp.parse(r.text[:100000].splitlines())
            else: rp.parse(["User-agent: *","Disallow:"])
        except Exception: rp.parse(["User-agent: *","Disallow: /"])
        cache[origin]=rp
    return cache[origin].can_fetch(UA,url)

def fetch_page(url, cache):
    try:
        p=urlsplit(url); origin=f"{p.scheme}://{p.netloc}"
        with LOCK: host_lock=HOST_LOCKS.setdefault(origin,threading.Lock())
        with host_lock:
            if not robots_allowed(url,cache):
                return {"url":url,"blocked":True,"links":[]}
            rp=cache[origin]
            delay=max(1.0,float(rp.crawl_delay(UA) or 1.0))
            wait=delay-(time.monotonic()-HOST_LAST.get(origin,0.0))
            if wait>0:
                time.sleep(wait)
            # Keep the lock until the request starts and response headers arrive.
            HOST_LAST[origin]=time.monotonic()
            response=requests.get(url,headers={"User-Agent":UA,"Accept":"text/html,application/xhtml+xml"},
                                  timeout=(8,18),allow_redirects=False,stream=True)
        with response:
            if 300<=response.status_code<400:
                target=normalize(response.headers.get("location",""),url)
                return {"url":url,"redirect":True,"links":[target] if target else []}
            if response.status_code>=400:
                return {"url":url,"error":f"HTTP {response.status_code}","links":[]}
            content_type=response.headers.get("content-type","").lower()
            if "text/html" not in content_type and "xhtml" not in content_type:
                return {"url":url,"non_html":True,"links":[]}
            chunks=[]; size=0
            for chunk in response.iter_content(32768):
                if not chunk: continue
                size+=len(chunk)
                if size>MAX_BODY: break
                chunks.append(chunk)
            parser=Parser()
            parser.feed(b"".join(chunks).decode(response.encoding or "utf-8","replace"))
            final=normalize(response.url) or url
            links=sorted({v for x in parser.links if (v:=normalize(x,final))})
            return {"url":final,"title":html.unescape(" ".join(" ".join(parser.title).split()))[:400],
                    "description":html.unescape(" ".join(parser.desc.split()))[:700],
                    "domain":urlsplit(final).hostname or "","links":links,"status_code":response.status_code}
    except Exception as e: return {"url":url,"error":str(e)[:220],"links":[]}

def write_run_parts(run_dir, rows):
    run_dir.mkdir(parents=True,exist_ok=True); parts=[]; current=[]; size=0; number=1
    for row in rows:
        line=(json.dumps(row,ensure_ascii=False,sort_keys=True,separators=(",",":"))+"\n").encode("utf-8")
        if current and size+len(line)>PART_LIMIT:
            path=run_dir/f"part-{number:04d}.jsonl"; path.write_bytes(b"".join(current)); parts.append(path.relative_to(ROOT).as_posix())
            number+=1; current=[]; size=0
        current.append(line); size+=len(line)
    if current:
        path=run_dir/f"part-{number:04d}.jsonl"; path.write_bytes(b"".join(current)); parts.append(path.relative_to(ROOT).as_posix())
    return parts

def migrate_legacy():
    """Preserve old master and prior JSONL crawl data inside the new per-run tree."""
    marker=LINKS/"legacy-migration.done"
    if marker.exists(): return None
    collected={}
    if FULL.exists():
        payload=json.loads(FULL.read_text(encoding="utf-8"))
        for row in payload.get("urls",[]):
            if isinstance(row,dict) and row.get("url"): collected[row["url"]]=row
    for folder in (DATA/"daily",ROOT/"run"/"data"):
        if folder.exists():
            for path in sorted(folder.glob("*.jsonl")):
                with path.open("r",encoding="utf-8",errors="replace") as stream:
                    for line in stream:
                        try:
                            row=json.loads(line)
                            if isinstance(row,dict) and row.get("url"): collected.setdefault(row["url"],row)
                        except json.JSONDecodeError:
                            continue
    if not collected and not FULL.exists(): return None
    rows=sorted(collected.values(),key=lambda x:x["url"])
    run_dir=LINKS/"legacy-before-chunking"
    parts=write_run_parts(run_dir,rows)
    marker.write_text(json.dumps({"source":["link/data/full.json","data/daily/*.jsonl","run/data/*.jsonl"],"records":len(rows),"parts":parts},indent=2)+"\n",encoding="utf-8")
    if FULL.exists(): FULL.unlink()
    print(f"Migrated legacy data: {len(rows)} unique records into {len(parts)} parts",flush=True)
    return {"parts":parts,"records":len(rows)}

def main():
    DATA.mkdir(exist_ok=True); LINKS.mkdir(parents=True,exist_ok=True)
    migrated=migrate_legacy()
    seen,crawled=read_set(SEEN),read_set(CRAWLED)
    queue=[x for x in read_set(QUEUE) if x not in crawled]
    if not queue:
        queue=sorted(seen-crawled)
    if not queue:
        # Bootstrap from a small set of widely used public domains.
        queue=[f"https://{d}/" for d in ("wikipedia.org","github.com","google.com","mozilla.org","python.org","w3.org","archive.org","cloudflare.com","ietf.org","stackoverflow.com") if f"https://{d}/" not in crawled]
    now=dt.datetime.now(dt.timezone.utc); date=now.date().isoformat()
    run_id=os.getenv("GITHUB_RUN_ID",now.strftime("%Y%m%dT%H%M%SZ"))+"-"+os.getenv("GITHUB_RUN_ATTEMPT","1")
    run_dir=LINKS/run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    live_candidates_path = run_dir / "save-now-candidates.jsonl"
    live_candidates_path.write_text("", encoding="utf-8")
    live_candidate_seen = set()
    new_rows={}
    for seed in queue:
        if seed not in seen:
            seen.add(seed); new_rows[seed]={"url":seed,"url_sha256":hashlib.sha256(seed.encode()).hexdigest(),"discovered_at_utc":now.isoformat(),"source":"SpiderNet seed"}
    cache={}; deadline=time.monotonic()+BUDGET; attempted=succeeded=0
    retry_later=set()
    print(f"Starting crawl: queue={len(queue)} workers={WORKERS} budget={BUDGET}s",flush=True)
    with cf.ThreadPoolExecutor(max_workers=WORKERS) as pool:
        while queue and time.monotonic()<deadline:
            batch,queue=queue[:WORKERS*3],queue[WORKERS*3:]
            futures=[pool.submit(fetch_page,u,cache) for u in batch]
            for future in cf.as_completed(futures):
                row=future.result(); attempted+=1; url=row["url"]
                # Retry transient failures in a later cycle instead of losing them.
                if row.get("error"):
                    retry_later.add(url)
                    continue
                crawled.add(url)
                if row.get("blocked") or row.get("non_html"): continue
                succeeded+=1
                for link in row.get("links",[]):
                    if link not in seen:
                        seen.add(link); queue.append(link)
                        new_rows[link]={"url":link,"url_sha256":hashlib.sha256(link.encode()).hexdigest(),"discovered_at_utc":now.isoformat(),"source":"SpiderNet crawl"}
                        if link not in live_candidate_seen:
                            with live_candidates_path.open("a", encoding="utf-8") as live_file:
                                live_file.write(json.dumps({"url": link}, ensure_ascii=False) + "\n")
                                live_file.flush()
                            live_candidate_seen.add(link)
                new_rows[url]={"url":url,"url_sha256":hashlib.sha256(url.encode()).hexdigest(),"discovered_at_utc":now.isoformat(),"source":"SpiderNet crawl","domain":row.get("domain",""),"title":row.get("title",""),"description":row.get("description","")}
                if row.get("domain") and row.get("status_code") and url not in live_candidate_seen:
                    with live_candidates_path.open("a", encoding="utf-8") as live_file:
                        live_file.write(json.dumps({"url": url}, ensure_ascii=False) + "\n")
                        live_file.flush()
                    live_candidate_seen.add(url)
                if attempted%100==0: print(f"Progress fetched={attempted} html={succeeded} new={len(new_rows)} pending={len(queue)}",flush=True)
    queue.extend(sorted(retry_later))
    rows=sorted(new_rows.values(),key=lambda x:x["url"])
    parts=write_run_parts(run_dir,rows)
    write_set(SEEN,seen); write_set(CRAWLED,crawled); write_set(QUEUE,set(queue))
    manifest={"run_id":run_id,"date_utc":date,"generated_at_utc":dt.datetime.now(dt.timezone.utc).isoformat(),"attempted":attempted,"successful_html":succeeded,"new_urls":len(rows),"pending_queue":len(queue),"parts":parts}
    atomic_write_text(run_dir/"manifest.json",json.dumps(manifest,ensure_ascii=False,indent=2)+"\n")
    index_path=DATA/"index.json"
    try: index=json.loads(index_path.read_text(encoding="utf-8")) if index_path.exists() else {}
    except Exception: index={}
    runs=index.get("runs",[])
    if migrated:
        runs.append({"run_id":"legacy-before-chunking","date_utc":"2027-01-01","new_urls":migrated["records"],"parts":migrated["parts"],"source":"migrated link/data/full.json"})
    runs.append(manifest)
    index={"format":"spidernet-jsonl-parts-v1","updated_at_utc":manifest["generated_at_utc"],"storage":"data/c/links/","runs":runs}
    atomic_write_text(index_path,json.dumps(index,ensure_ascii=False,indent=2)+"\n")
    summary={**manifest,"migrated_legacy_parts":(migrated or {}).get("parts",[])}
    atomic_write_text(DATA/"last_crawl.json",json.dumps(summary,ensure_ascii=False,indent=2)+"\n")
    print(f"Cycle finished: attempted={attempted} successful_html={succeeded} new_urls={len(rows)} parts={len(parts)} pending={len(queue)}",flush=True)

if __name__=="__main__": main()
