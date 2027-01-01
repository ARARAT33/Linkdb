# SpiderNet LinkDB

GitHub-backed crawl storage and daily public-web archive for SpiderNet. Crawling and archiving run through GitHub Actions. The existing repository layout is retained; crawl output is stored per run under `data/c/links/`.

## Crawl schedule

- Workflow: `.github/workflows/spidernet-cycle.yml`
- Runs every 2 hours (UTC cron `0 */2 * * *`).
- Each cycle crawls for up to 110 minutes, then saves per-run JSONL parts, a manifest, the shared index and crawler state.
- Transient request failures are returned to the pending queue for a later cycle. Robots-denied and non-HTML pages are recorded as processed and are not repeatedly fetched.
- The crawler identifies itself as SpiderNetBot, respects robots.txt, applies a per-host request interval, limits response size, and indexes HTML pages only.

## Data layout

- `data/c/links/<run-id>/part-*.jsonl` — immutable URL records collected during an individual crawl.
- `data/c/links/<run-id>/manifest.json` — run metrics and the list of JSONL parts.
- `data/c/links/legacy-before-chunking/` — preserved legacy records migrated into size-limited parts.
- `data/index.json` — combined index of all crawl runs and their part paths.
- `data/last_crawl.json` — latest crawl summary.
- `data/crawl_queue.txt` — pending URLs.
- `data/seen_urls.txt` and `data/crawled_urls.txt` — discovery and crawl-state ledgers.

The public index is the manifest-based `data/index.json` plus the JSONL parts referenced by it. This repository does not recreate or overwrite the old `link/data/full.json` file.

## Automatic integrity checks and repair

`scripts/healthcheck.py` runs before and after crawling and before archiving. It checks Python syntax, JSON metadata, every JSONL record under `data/`, and all part paths referenced by `data/index.json`.

The `--repair` option can rebuild a missing or invalid `data/index.json` from existing crawl manifests and the legacy migration marker. It also removes only malformed lines from the queue, URL and hash ledgers while preserving valid entries. Malformed URLs already present in the immutable legacy migration parts are reported as warnings and left untouched to preserve the original archive. It does not delete, rewrite, or regenerate crawl records. If a source data part is missing or corrupt, the check fails visibly rather than silently discarding or inventing data.

Both workflows retry rejected Git pushes by fetching and rebasing on the latest branch. If a real content conflict remains, the workflow stops rather than overwriting remote data.

## Daily complete archive

- Workflow: `.github/workflows/daily-archive.yml`
- Runs daily at 08:00 UTC.
- Creates a ZIP containing the complete `data/c/links/` directory and uploads it to Internet Archive.
- The ZIP includes all run folders, manifests, legacy parts and migration marker present at archive time.
- The archive manifest records the ZIP size, file count and SHA-256 checksum.

Required GitHub Actions secrets:

- `IA_ACCESS_KEY` — Internet Archive IAS3 access key.
- `IA_SECRET_KEY` — Internet Archive IAS3 secret key.

The collection is configured as `aweone`. No credentials are stored in source files.

## Manual operation

Use GitHub → Actions → **SpiderNet two-hour crawl cycles** → **Run workflow** to start a crawl cycle, or **SpiderNet daily complete links ZIP** → **Run workflow** to create and upload a complete archive.
