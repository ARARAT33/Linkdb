# SpiderNet LinkDB

GitHub-backed URL index and daily public-web archive for SpiderNet. The crawler runs entirely in GitHub Actions; no Cloudflare Worker, D1 database, or Backblaze bucket is required.

## Crawl schedule

- Workflow: `.github/workflows/spidernet-cycle.yml`
- Runs every 2 hours (UTC cron `0 */2 * * *`; this is also every 2 hours in Yerevan, Armenia).
- Each cycle crawls for up to 110 minutes, then commits its queue, deduplication ledger, crawl ledger, metrics and updated public index.
- The 22:00 Yerevan cycle finishes near midnight and uploads the completed Yerevan calendar day's URL delta to Internet Archive at 00:00 Yerevan time (20:00 UTC).
- GitHub may delay scheduled workflow starts during high load, so the midnight upload is best-effort around 00:00 rather than a hard real-time guarantee.

The crawler starts from the existing URL index and, on its first run, supplements it with the top 1,200 domains from the public Tranco list. It follows discovered links, normalizes and deduplicates URLs, stores pending work in `data/crawl_queue.txt`, records completed URLs in `data/crawled_urls.txt`, and stores the deduplication ledger in `data/seen_urls.txt`. It identifies itself as SpiderNetBot, respects each site's robots.txt rules, applies a minimum per-host request interval, and only indexes HTML pages.

## Public index

- `link/data/full.json` — full public URL index consumed by the SpiderNet website.
- `data/daily/YYYY-MM-DD.jsonl` — URLs newly discovered during each Yerevan calendar day.
- `data/last_crawl.json` — latest cycle's summary statistics.
- `data/crawl_queue.txt` — URLs waiting to be crawled.
- `data/seen_urls.txt` and `data/crawled_urls.txt` — deduplication and crawl-state ledgers.

The website is deployed from the `ARARAT33/Spidernet` repository and reads `link/data/full.json` and `data/last_crawl.json` directly from this repository's raw GitHub URLs.

## Internet Archive

At the end of each Yerevan day, the workflow uploads the daily JSONL delta and its checksum manifest to a dated Internet Archive item named `spidernet-links-YYYY-MM-DD`, in the `aweone` collection.

Required GitHub Actions secrets in this repository:

- `IA_ACCESS_KEY` — Internet Archive IAS3 access key.
- `IA_SECRET_KEY` — Internet Archive IAS3 secret key.

No credentials are stored in source files. The manual `daily-archive.yml` workflow can be used to retry the current day's upload.

## Running manually

Use GitHub → Actions → **SpiderNet two-hour crawl cycles** → **Run workflow**. Manual runs execute one crawl cycle but do not trigger the midnight Internet Archive upload.
