#!/usr/bin/env python3
"""Upload a collected NDJSON seed to the Site ingestion endpoint in batches."""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

import requests


def batches(path: Path, size: int):
    batch: list[dict] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        batch.append(json.loads(line))
        if len(batch) >= size:
            yield batch
            batch = []
    if batch:
        yield batch


def upload(seed: Path, url: str, token: str, batch_size: int = 20, start_batch: int = 1) -> dict[str, int]:
    if batch_size <= 0 or start_batch <= 0:
        raise ValueError("Batch size and first batch number must be positive")
    endpoint = f"{url.rstrip('/')}/api/v1/admin/ingest"
    totals = {"received": 0, "added": 0, "revised": 0, "unchanged": 0, "metadataOnly": 0, "failed": 0, "chunks": 0}
    for index, records in enumerate(batches(seed, batch_size), start=1):
        if index < start_batch:
            continue
        batch_id = f"seed_{time.strftime('%Y%m%d_%H%M%S')}_{index:04d}"
        response = requests.post(
            endpoint,
            headers={"content-type": "application/json", "x-ingest-token": token},
            json={"batchId": batch_id, "documents": records},
            timeout=180,
        )
        print(f"Batch {index}: HTTP {response.status_code}", flush=True)
        if not response.ok:
            print(response.text[:2000], file=sys.stderr)
            response.raise_for_status()
        payload = response.json()
        if (payload.get("status") != "succeeded" or payload.get("failed") != 0
                or payload.get("received") != len(records)
                or sum(payload.get(key, 0) for key in ("added", "revised", "metadataOnly", "unchanged")) != len(records)):
            raise RuntimeError(f"Batch {index} incomplete. {payload.get('errors', [])[:3]}")
        for key in totals:
            totals[key] += int(payload.get(key) or 0)
        print(
            "  "
            + " ".join(
                f"{key}={payload.get(key, 0)}"
                for key in ("added", "revised", "unchanged", "failed", "chunks")
            ),
            flush=True,
        )
        time.sleep(0.15)
    print("TOTAL", totals)
    return totals


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--seed", type=Path, default=Path("work/seed.ndjson"))
    parser.add_argument("--url", default=os.getenv("INGEST_URL", "http://127.0.0.1:5173"))
    parser.add_argument("--batch-size", type=int, default=20)
    parser.add_argument("--token", default=os.getenv("INGEST_TOKEN"))
    parser.add_argument("--start-batch", type=int, default=1)
    parser.add_argument("--clear-on-success", action="store_true")
    parser.add_argument("--finalize-markets", default="")
    args = parser.parse_args()

    if not args.seed.exists():
        raise SystemExit(f"Seed does not exist: {args.seed}")
    if not args.token:
        raise SystemExit("Set INGEST_TOKEN or pass --token.")

    totals = upload(args.seed, args.url, args.token, args.batch_size, args.start_batch)
    if totals["failed"] == 0 and args.finalize_markets:
        response = requests.post(
            f"{args.url.rstrip('/')}/api/v1/admin/sync",
            headers={"content-type": "application/json", "x-ingest-token": args.token},
            json={
                "batchId": f"finalize_{time.strftime('%Y%m%d_%H%M%S')}",
                "markets": [
                    item.strip().upper()
                    for item in args.finalize_markets.split(",")
                    if item.strip()
                ],
                "counts": totals,
            },
            timeout=60,
        )
        response.raise_for_status()
        print("FINALIZED", response.json())
    if args.clear_on_success:
        args.seed.write_text("", encoding="utf-8")
        print(f"Cleared successfully imported seed: {args.seed}")


if __name__ == "__main__":
    main()
