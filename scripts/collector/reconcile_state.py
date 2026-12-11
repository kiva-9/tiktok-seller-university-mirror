#!/usr/bin/env python3
"""Align cursor timestamps with directory-list modify_time values.

Detail payloads and list payloads can expose the same timestamp at different
precision. This pass only walks lists, so unchanged captured documents are
skipped correctly on the next incremental run without fetching every detail.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from collect import CONTENT_TYPES, ROLES, Collector


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--market", required=True, choices=["BR", "NL", "PL"])
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--seed", type=Path, required=True)
    parser.add_argument("--delay", type=float, default=0.35)
    args = parser.parse_args()

    captured = {
        "|".join(
            [
                record["market"],
                record["role"],
                record["contentType"],
                record["sourceId"],
            ]
        )
        for record in (
            json.loads(line)
            for line in args.seed.read_text(encoding="utf-8").splitlines()
            if line.strip()
        )
    }
    state: dict[str, dict[str, object]] = {}
    if args.state.exists():
        state = json.loads(args.state.read_text(encoding="utf-8"))

    collector = Collector(delay=args.delay)
    updated = 0
    missing = 0
    for role in ROLES:
        for content_type in CONTENT_TYPES:
            for leaf in collector.category_leaves(args.market, role, content_type):
                for article in collector.list_articles(
                    args.market, role, content_type, leaf["id"]
                ):
                    source_id = str(article.get("learning_id"))
                    key = "|".join(
                        [args.market, role, content_type, source_id]
                    )
                    if key not in captured:
                        missing += 1
                        continue
                    modified = article.get("modify_time")
                    state[key] = {
                        **state.get(key, {}),
                        "modified": modified,
                        "title": article.get("name"),
                    }
                    updated += 1
    args.state.write_text(
        json.dumps(state, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(
        f"{args.market}: aligned {updated} captured keys; "
        f"{missing} listed articles are not yet captured"
    )


if __name__ == "__main__":
    main()
