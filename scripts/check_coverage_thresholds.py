from __future__ import annotations

import json
import sys
from pathlib import Path

THRESHOLDS = {"transaction.py": 90.0, "write_lock.py": 90.0, "verifier.py": 90.0}


def main(report_path: Path) -> int:
    files = json.loads(report_path.read_text(encoding="utf-8"))["files"]
    failures: list[str] = []
    for suffix, minimum in THRESHOLDS.items():
        matches = [data for name, data in files.items() if Path(name).name == suffix]
        if len(matches) != 1:
            failures.append(f"{suffix}: expected one coverage entry, found {len(matches)}")
            continue
        actual = float(matches[0]["summary"]["percent_covered"])
        if actual < minimum:
            failures.append(f"{suffix}: {actual:.2f}% < {minimum:.2f}%")
    if failures:
        print("\n".join(failures), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(Path(sys.argv[1])))
