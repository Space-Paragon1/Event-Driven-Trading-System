"""Turn coverage.py's JSON report into a shields.io endpoint badge.

    pytest --cov --cov-report=json:coverage.json
    python tools/coverage_badge.py coverage.json docs/coverage.json

CI publishes the badge with the docs site, and the README's coverage badge
reads it from there.
"""

from __future__ import annotations

import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

COLORS = ((95, "brightgreen"), (90, "green"), (80, "yellowgreen"), (70, "yellow"), (0, "red"))


def badge(percent: float) -> dict[str, Any]:
    color = next(c for floor, c in COLORS if percent >= floor)
    return {"schemaVersion": 1, "label": "coverage", "message": f"{percent:.1f}%", "color": color}


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 2:
        print("usage: coverage_badge.py COVERAGE_JSON BADGE_JSON", file=sys.stderr)
        return 2
    report = json.loads(Path(args[0]).read_text(encoding="utf-8"))
    result = badge(report["totals"]["percent_covered"])
    Path(args[1]).write_text(json.dumps(result) + "\n", encoding="utf-8")
    print(f"coverage {result['message']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
