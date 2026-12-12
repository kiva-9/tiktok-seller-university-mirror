#!/usr/bin/env python3
"""Run the production live capture and ingestion loop for BR, NL and PL.

Required environment:
  INGEST_URL   e.g. https://tiktok-academy-evidence.kiva-9.chatgpt.site
  INGEST_TOKEN project-level ingestion credential
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
from pathlib import Path
from uuid import uuid4

import requests

from collect import Collector, MARKET_CONFIG
from import_seed import upload

ROOT = Path(__file__).resolve().parents[2]


def sync_market(market: str, output_dir: Path, url: str, token: str, delay: float) -> None:
    if market not in MARKET_CONFIG:
        raise ValueError(f"Unsupported market {market}")
    cursor = output_dir / f"sync-{market.lower()}.state.json"
    # Actions persists cursors even on workflow failure. Only promote an acknowledged snapshot.
    with tempfile.TemporaryDirectory(dir=output_dir) as staging:
        candidate = Path(staging) / cursor.name
        seed = Path(staging) / "capture.ndjson"
        if cursor.exists():
            shutil.copyfile(cursor, candidate)
        collector = Collector(delay=delay)
        collector.collect_sources([market], "all", seed, candidate)
        totals = upload(seed, url, token, batch_size=6)
        complete = not collector.errors and bool(collector.seen)
        exclusions = list(collector.excluded.values())
        response = requests.post(
            f"{url.rstrip('/')}/api/v1/admin/sync",
            headers={"x-ingest-token": token},
            json={"batchId": f"scan_{uuid4().hex}", "markets": [market],
                  "counts": {**totals, "captureErrors": len(collector.errors),
                             "outsideMarket": exclusions.count("outsideMarket"),
                             "emptyListing": exclusions.count("emptyListing")},
                  "seenIds": sorted(collector.seen), "complete": complete},
            timeout=90,
        )
        response.raise_for_status()
        result = response.json()
        if result.get("markets") != [market] or not isinstance(result.get("complete"), bool):
            raise RuntimeError(f"{market}: invalid manifest acknowledgement")
        missing = set(result.get("missingIds", []))
        if missing and candidate.exists():
            state = json.loads(candidate.read_text(encoding="utf-8"))
            state = {key: row for key, row in state.items() if key.split("|")[-1] not in missing}
            candidate.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        if candidate.exists():
            candidate.replace(cursor)
        if not complete or missing or result.get("complete") is not True:
            raise RuntimeError(f"{market}: incomplete capture, {len(missing)} missing records. {collector.errors[:8]}")
        print(f"{market}: confirmed {len(collector.seen)} listed documents", flush=True)


def main() -> None:
    ingest_url = os.getenv("INGEST_URL")
    token = os.getenv("INGEST_TOKEN")
    if not ingest_url or not token:
        raise SystemExit("INGEST_URL and INGEST_TOKEN are required.")
    output_dir = Path(os.getenv("SYNC_OUTPUT_DIR", ROOT / "work"))
    output_dir.mkdir(parents=True, exist_ok=True)
    delay = os.getenv("CAPTURE_DELAY_SECONDS", "0.65")
    markets = [item.strip().upper() for item in os.getenv("MARKETS", "BR,NL,PL").split(",") if item.strip()]
    failures = []
    for market in dict.fromkeys(markets):
        try:
            sync_market(market, output_dir, ingest_url, token, float(delay))
        except Exception as error:
            failures.append(market)
            print(f"Sync failed for {market}: {error}", flush=True)
    headers = {
        "content-type": "application/json",
        "x-ingest-token": token,
    }
    indexed = 0
    for attempt in range(400):
        response = requests.post(
            f"{ingest_url.rstrip('/')}/api/v1/admin/reindex",
            headers=headers, json={}, timeout=180,
        )
        response.raise_for_status()
        processed = int(response.json()["processed"])
        if not processed:
            break
        indexed += processed
        if attempt % 10 == 0:
            print(f"Reindexed {indexed} documents", flush=True)
    print(f"Index maintenance: {indexed} documents", flush=True)
    max_embedding_batches = int(os.getenv("EMBEDDING_BACKFILL_BATCHES", "600"))
    embedding_batch_size = int(os.getenv("EMBEDDING_BATCH_SIZE", "48"))
    for attempt in range(1, max_embedding_batches + 1):
        response = requests.post(
            f"{ingest_url.rstrip('/')}/api/v1/admin/embeddings",
            headers=headers,
            json={"limit": embedding_batch_size},
            timeout=180,
        )
        if response.status_code in (429, 503):
            print(
                f"Embedding backfill paused after {attempt - 1} batches: "
                f"{response.json().get('reason', 'provider or budget unavailable')}",
                flush=True,
            )
            break
        response.raise_for_status()
        result = response.json()
        print(
            f"Embedding batch {attempt}: processed={result.get('processed')} "
            f"pending={result.get('pending')} usage={result.get('usage')}",
            flush=True,
        )
        if not result.get("processed"):
            break
    if failures:
        raise SystemExit(f"Incomplete markets: {', '.join(failures)}")


if __name__ == "__main__":
    main()
