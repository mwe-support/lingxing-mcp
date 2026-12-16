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
from lib.lingxing_openapi.finance_settlement import ORDER_DETAIL_PLATFORMS, PLATFORMS, FinanceSettlementScope, StoreKey


def merge_catalog(
    existing: dict[StoreKey, str], directory: dict[StoreKey, str], platforms: set[str],
) -> dict[StoreKey, str]:
    selected = {key: label for key, label in directory.items() if key[0] in platforms}
    if {key[0] for key in selected} != platforms:
        raise ValueError("Expected at least one verified shop on each selected platform")
    if any(key in existing and existing[key] != label for key, label in selected.items()):
        raise ValueError("An existing shop identity was renamed; verify it separately")
    merged = {**existing, **selected}
    if len(set(merged.values())) != len(merged):
        raise ValueError("A new identity conflicts with an existing pinned name")
    return merged


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True, help="New private file; do not point at running configuration.")
    parser.add_argument("--extend-existing", type=Path, help="Preserve these identities and add selected platforms.")
    parser.add_argument("--platform", action="append", choices=ORDER_DETAIL_PLATFORMS,
                        help="Platform to add; repeat when extending the existing file.")
    args = parser.parse_args()
    if bool(args.extend_existing) != bool(args.platform):
        parser.error("--extend-existing and --platform must be supplied together")
    if args.output.exists():
        parser.error("output already exists")
    scope = FinanceSettlementScope(LingxingOpenAPIClient(), args.extend_existing or args.output)
    if not scope.refresh_directory() or scope.directory is None:
        return 1
    platforms = {ORDER_DETAIL_PLATFORMS[name] for name in (args.platform or PLATFORMS)}
    try:
        existing = scope._read_pins() if args.extend_existing else {}
        directory = merge_catalog(existing, scope.directory[1], platforms)
    except (AttributeError, KeyError, OSError, OverflowError, RecursionError, TypeError, ValueError):
        print("Unable to verify the selected shops against the previous identity file.", file=sys.stderr)
        return 1
    counts = Counter(key[0] for key in directory)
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
    print(json.dumps({"ok": True, "counts_by_platform": {name: counts[code] for name, code in ORDER_DETAIL_PLATFORMS.items() if code in counts},
                      "added_count": len(directory) - len(existing)}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
