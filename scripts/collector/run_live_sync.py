#!/usr/bin/env python3
"""Run the production live capture and ingestion loop for BR, NL and PL.

Required environment:
  INGEST_URL   e.g. https://tiktok-academy-evidence.kiva-9.chatgpt.site
  INGEST_TOKEN project-level ingestion credential

Optional:
  SITES_DAILY_INGEST_BUDGET maximum documents emitted per market and run.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parents[2]
COLLECTOR = ROOT / "scripts" / "collector" / "collect.py"
IMPORTER = ROOT / "scripts" / "collector" / "import_seed.py"


def run(command: list[str], env: dict[str, str] | None = None) -> None:
    print("+", " ".join(command), flush=True)
    subprocess.run(command, cwd=ROOT, env=env, check=True)


def main() -> None:
    ingest_url = os.getenv("INGEST_URL")
    token = os.getenv("INGEST_TOKEN")
    if not ingest_url or not token:
        raise SystemExit("INGEST_URL and INGEST_TOKEN are required.")
    output_dir = Path(os.getenv("SYNC_OUTPUT_DIR", ROOT / "work"))
    output_dir.mkdir(parents=True, exist_ok=True)
    delay = os.getenv("CAPTURE_DELAY_SECONDS", "0.65")
    markets = [item.strip().upper() for item in os.getenv("MARKETS", "BR,NL,PL").split(",") if item.strip()]
    for market in markets:
        seed = output_dir / f"sync-{market.lower()}.ndjson"
        run(
            [
                sys.executable,
                str(COLLECTOR),
                "--markets",
                market,
                "--mode",
                "all",
                "--delay",
                delay,
                "--output",
                str(seed),
            ]
        )
        if seed.exists() and seed.stat().st_size > 0:
            run(
                [
                    sys.executable,
                    str(IMPORTER),
                    "--seed",
                    str(seed),
                    "--url",
                    ingest_url,
                    "--batch-size",
                    "20",
                    "--clear-on-success",
                    "--finalize-markets",
                    market,
                ],
                env={**os.environ, "INGEST_TOKEN": token},
            )
        else:
            print(f"{market}: no new or changed documents", flush=True)
    headers = {
        "content-type": "application/json",
        "x-ingest-token": token,
    }
    max_embedding_batches = int(os.getenv("EMBEDDING_BACKFILL_BATCHES", "120"))
    embedding_batch_size = int(os.getenv("EMBEDDING_BATCH_SIZE", "100"))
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


if __name__ == "__main__":
    main()
