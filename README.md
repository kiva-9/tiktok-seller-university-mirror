# TikTok Shop Academy Evidence — Online Sync

This repository no longer hosts the legacy Rspress mirror or GitHub Pages frontend.
It is the online GitHub Actions job that captures the official TikTok Shop Academy
directories for Brazil, the Netherlands and Poland and writes normalized evidence
records into the private Sites application.

- Application: <https://tiktok-academy-evidence.kiva-9.chatgpt.site>
- Markets: BR (pt-BR), NL (nl-NL), PL (pl-PL)
- Roles: Seller, Creator
- Content types: Policy Center, Courses, Feature Guides

## Schedule

`.github/workflows/academy-evidence-live-sync.yml` runs daily at **10:15
Asia/Shanghai** and can also be triggered manually. It requires these repository
secrets:

- `ACADEMY_INGEST_URL`
- `ACADEMY_INGEST_TOKEN`

The workflow walks live official category and pagination endpoints, fetches only
new or changed detail pages, validates Market / role / content-type / language,
and posts evidence to the Site ingestion API.

## Academy navigation

Each full market scan sends six ordered Academy trees to the existing sync
endpoint, covering both audiences and all three sections. A folder's `items`
mixes child folders and article source IDs in the original order. The root
and intermediate folders can contain articles, too. The collector paginates
article lists, keeps additional paths to the same article, and excludes
foreign-only listings and empty editor placeholders.

An unchanged article can move between folders without another body download.
The server checks that the union of article IDs matches the market manifest
and saves all six trees in the same transaction as the listing status.
Partial scans retain the previous trees. The collector checks for
`catalogStored: 6` on a complete scan before advancing the cursor. Deploy
the compatible Site before running this collector for the first time.

Incremental cursors are stored under `academy-sync/runtime/sync-*.state.json`.
Production runs stage NDJSON and cursor changes in a temporary directory.
The durable cursor advances only after the server acknowledges ingestion and the
market manifest. An unchanged scan still confirms listed IDs. Missing and failed
articles are retried without deleting old versions. A partial scan fails the job
after other markets have had a chance to sync.

The collector uses the article DOM for client-rendered pages only. GitHub runners
use installed Google Chrome. For local captures without Chrome, install the
Playwright browser with `python -m playwright install chromium`. Empty editor
placeholders and explicit foreign-only listings are counted separately and
rechecked next run. They cannot become evidence.

After capture the job calls the authenticated index maintenance and embedding
endpoints. The server can rebuild old chunks and reuse existing embedding vectors.
Unavailable embedding capacity does not invalidate the keyword index.

Run `python -m unittest discover -s tests` to check directory traversal, partial
responses, per-market manifests and cursor behavior without accessing live data.

## Manual run

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements-academy.txt

export INGEST_URL='https://tiktok-academy-evidence.kiva-9.chatgpt.site'
export INGEST_TOKEN='...'
export MARKETS='BR,NL,PL'
export SYNC_OUTPUT_DIR='academy-sync/runtime'
python scripts/collector/run_live_sync.py
```

## Legacy archive

The former Brazil-only Markdown mirror and Rspress GitHub Pages build are
preserved in the Git tag `legacy-br-mirror-20261211`. The production source of
record is now D1 behind the Sites application.

Original content copyright belongs to TikTok / TikTok Shop. This repository is
used only for private research and traceable citation.
