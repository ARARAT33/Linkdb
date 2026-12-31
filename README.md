# SpiderNet LinkDB

Permanent, versioned URL archive for SpiderNet. This repository stores daily **new-link deltas**, a deduplication ledger, and upload manifests. It is separate from the crawler's temporary Cloudflare D1 queue and Backblaze B2 page-body staging area.

## Data flow

1. The GitHub Actions job checks SpiderNet's public `/api/links` endpoint every 15 minutes.
2. It normalizes URLs, removes duplicates, and compares them with `data/seen_urls.txt`.
3. Only previously unseen URLs are written to `data/daily/YYYY-MM-DD.jsonl`. `data/index.json` lists the dated files and URL counts so the SpiderNet website can read the archive directly from GitHub.
4. The daily delta is uploaded as a separate dated Internet Archive item and assigned to the `aweone` collection.
5. The GitHub commit, daily manifest and index provide a versioned secondary copy. The same daily URL delta and manifest are uploaded to Internet Archive.

The job does not delete older daily files. It may append new records to the current day's JSONL file and refresh that day's manifest. Re-running is deduplicated by the URL ledger.

## Required GitHub Actions secrets

Set these in **Settings → Secrets and variables → Actions**:

- `IA_ACCESS_KEY` — Internet Archive IAS3 access key.
- `IA_SECRET_KEY` — Internet Archive IAS3 secret key.

No credentials belong in this repository.

## Target

- SpiderNet API: https://spidernet.araratavetisyan777999.workers.dev
- Internet Archive collection target: https://archive.org/details/aweone
- Daily workflow: `.github/workflows/daily-archive.yml`

Note: `/details/aweone` identifies an Internet Archive item. The workflow creates one dated item per day (for example `spidernet-links-2026-12-31`) and assigns it to the `aweone` collection. Internet Archive must recognize `aweone` as a valid collection and the account must have permission to add items.

## Deduplication

The ledger uses normalized HTTP(S) URLs and SHA-256 hashes. URL normalization removes fragments and common tracking parameters, lowercases the host, removes default ports, and normalizes the root/trailing slash. It does not merge arbitrary query strings that may identify different pages.

The crawler's own D1 unique constraints remain the first-line queue/index deduplicator; this repository is the long-term daily-export ledger.
