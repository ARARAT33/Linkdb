#!/usr/bin/env python3
"""Create a ZIP of the complete data/c/links tree and upload it to Internet Archive."""
from __future__ import annotations
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import zipfile
from internetarchive import upload

ROOT=Path(__file__).resolve().parents[1]
LINKS=ROOT/"data"/"c"/"links"
MANIFESTS=ROOT/"data"/"archive-manifests"
COLLECTION=os.getenv("IA_COLLECTION","aweone")

def main():
    access,secret=os.getenv("IA_ACCESS_KEY"),os.getenv("IA_SECRET_KEY")
    if not access or not secret: raise RuntimeError("Missing IA_ACCESS_KEY or IA_SECRET_KEY GitHub Actions secrets")
    if not LINKS.exists(): raise RuntimeError("data/c/links does not exist; refusing to upload an empty archive")
    now=dt.datetime.now(dt.timezone.utc); date=now.date().isoformat()
    item=f"spidernet-complete-links-{date}"
    out=ROOT/f"spidernet-links-{date}.zip"
    files=sorted(p for p in LINKS.rglob("*") if p.is_file())
    if not files: raise RuntimeError("data/c/links is empty; refusing to upload an empty archive")
    digest=hashlib.sha256(); total=0
    with zipfile.ZipFile(out,"w",compression=zipfile.ZIP_DEFLATED,compresslevel=6,allowZip64=True) as z:
        for path in files:
            arc=path.relative_to(ROOT).as_posix()
            z.write(path,arc)
    # Verify the completed ZIP before computing its checksum or uploading it.
    with zipfile.ZipFile(out,"r") as archive:
        bad_member=archive.testzip()
        if bad_member is not None:
            raise RuntimeError(f"ZIP integrity check failed at {bad_member}")
        if len(archive.namelist()) != len(files):
            raise RuntimeError("ZIP file count does not match the source directory")
    with out.open("rb") as f:
        for chunk in iter(lambda:f.read(1024*1024),b""):
            digest.update(chunk); total+=len(chunk)
    details={"date_utc":date,"created_at_utc":now.isoformat(),"source_directory":"data/c/links","file":out.name,
             "files_included":len(files),"zip_bytes":total,"zip_sha256":digest.hexdigest(),"archive_item":item,
             "collection":COLLECTION,"scope":"complete data/c/links directory"}
    MANIFESTS.mkdir(parents=True,exist_ok=True)
    manifest=MANIFESTS/f"{date}.json"
    manifest.write_text(json.dumps(details,ensure_ascii=False,indent=2)+"\n",encoding="utf-8")
    responses=upload(item,[str(out),str(manifest)],access_key=access,secret_key=secret,
        metadata={"mediatype":"data","collection":COLLECTION,"title":f"SpiderNet complete links snapshot — {date}",
        "description":f"ZIP of the complete data/c/links directory. {len(files)} files. SHA-256: {digest.hexdigest()}",
        "creator":"SpiderNet","subject":["web crawl","URL index","SpiderNet","JSONL"]},retries=5,retries_sleep=30)
    failures=[r for r in responses if not r.ok]
    if failures: raise RuntimeError("Internet Archive upload failed: "+"; ".join(f"{r.status_code} {r.text[:200]}" for r in failures))
    print(f"Uploaded complete {LINKS} snapshot: {out.name}, {len(files)} files, {total} bytes")

if __name__=="__main__": main()
