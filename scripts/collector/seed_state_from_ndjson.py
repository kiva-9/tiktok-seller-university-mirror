#!/usr/bin/env python3
"""Seed resumable cursor state from an already captured live NDJSON file.

This does not ingest content. It lets a successful initial live capture inform
the next daily incremental run without re-fetching every unchanged detail page.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--seed", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    state: dict[str, dict[str, object]] = {}
    for line in args.seed.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        record = json.loads(line)
        key = "|".join(
            [
                record["market"],
                record["role"],
                record["contentType"],
                record["sourceId"],
            ]
        )
        state[key] = {
            "modifiedIso": record.get("sourceModifiedAt"),
            "title": record.get("title"),
            "fetchedAt": record.get("fetchedAt"),
        }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(state, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(f"Wrote {len(state)} cursor entries to {args.output}")


if __name__ == "__main__":
    main()
