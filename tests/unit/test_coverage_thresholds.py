from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "check_coverage_thresholds.py"


def _report(path: Path, values: dict[str, float]) -> Path:
    payload = {
        "files": {
            f"src/literature_pipeline/{name}": {"summary": {"percent_covered": value}}
            for name, value in values.items()
        }
    }
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def test_coverage_threshold_script_accepts_required_percentages(tmp_path: Path) -> None:
    report = _report(
        tmp_path / "coverage.json",
        {"transaction.py": 90.0, "write_lock.py": 91.0, "verifier.py": 100.0},
    )
    result = subprocess.run([sys.executable, str(SCRIPT), str(report)], capture_output=True)
    assert result.returncode == 0


def test_coverage_threshold_script_reports_low_missing_and_duplicate_files(
    tmp_path: Path,
) -> None:
    report = tmp_path / "coverage.json"
    report.write_text(
        json.dumps(
            {
                "files": {
                    "a/transaction.py": {"summary": {"percent_covered": 89.99}},
                    "a/write_lock.py": {"summary": {"percent_covered": 95.0}},
                    "b/write_lock.py": {"summary": {"percent_covered": 95.0}},
                }
            }
        ),
        encoding="utf-8",
    )
    result = subprocess.run(
        [sys.executable, str(SCRIPT), str(report)],
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert result.returncode == 1
    assert "transaction.py: 89.99% < 90.00%" in result.stderr
    assert "write_lock.py: expected one coverage entry, found 2" in result.stderr
    assert "verifier.py: expected one coverage entry, found 0" in result.stderr
