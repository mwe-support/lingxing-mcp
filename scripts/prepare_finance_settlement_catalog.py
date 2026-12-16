#!/usr/bin/env python3
"""Build a non-authorizing store identity file from the complete Lingxing catalog."""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from lib.lingxing_openapi.client import LingxingOpenAPIClient
from lib.lingxing_openapi.finance_settlement import PLATFORMS, FinanceSettlementScope


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True, help="New private file; do not point at running configuration.")
    args = parser.parse_args()
    if args.output.exists():
        parser.error("output already exists")
    scope = FinanceSettlementScope(LingxingOpenAPIClient(), args.output)
    if not scope.refresh_directory() or scope.directory is None:
        return 1
    directory = scope.directory[1]
    counts = Counter(key[0] for key in directory)
    if set(counts) != set(PLATFORMS.values()):
        print("Expected at least one verified shop on each release platform.", file=sys.stderr)
        return 1
    pins = {
        "version": 1,
        "tenant_key": scope.tenant_key,
        "stores": [
            {"platform_code": platform, "store_id": store, "store_name": label}
            for (platform, store), label in sorted(directory.items())
        ],
    }
    with args.output.open("x", encoding="utf-8") as stream:
        json.dump(pins, stream, ensure_ascii=False, indent=2)
        stream.write("\n")
    print(json.dumps({"ok": True, "counts_by_platform": {name: counts[code] for name, code in PLATFORMS.items()}}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
