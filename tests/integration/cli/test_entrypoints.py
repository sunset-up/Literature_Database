from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[3]
CONSOLE = (
    Path(sys.executable).parent
    / ("Scripts/literature-pipeline.exe" if sys.platform == "win32" else "bin/literature-pipeline")
)


@pytest.mark.parametrize("suffix", [["--help"], ["--version"]])
def test_console_and_module_help_version_are_equivalent(suffix: list[str]) -> None:
    commands = [
        [str(CONSOLE), *suffix],
        [sys.executable, "-m", "literature_pipeline", *suffix],
    ]
    results = [
        subprocess.run(command, cwd=ROOT, capture_output=True, text=True, check=False)
        for command in commands
    ]
    assert [result.returncode for result in results] == [0, 0]
    assert all(result.stdout.strip() for result in results)
    if suffix == ["--help"]:
        for name in (
            "list-items",
            "inspect-item",
            "doctor",
            "convert",
            "convert-batch",
            "refresh-metadata",
            "init-notes",
            "verify",
            "clean-temp",
        ):
            assert all(name in result.stdout for result in results)
    else:
        assert results[0].stdout == results[1].stdout


def test_real_probe_wraps_unexpected_exception_without_traceback_on_stdout() -> None:
    result = subprocess.run(
        [
            sys.executable,
            str(ROOT / "tests" / "support" / "entrypoint_probe.py"),
            "list-items",
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 1
    assert '"code":"INTERNAL_ERROR"' in result.stdout
    assert "probe" not in result.stdout
    assert "Traceback" not in result.stdout


@pytest.mark.parametrize(
    ("suffix", "expected_events"),
    [
        (["list-items"], [None]),
        (
            ["convert", "--item-key", "ABCD2345", "--vault", "."],
            ["run_started", "run_failed"],
        ),
    ],
)
def test_real_probe_wraps_query_and_task_unexpected_failures(
    suffix: list[str], expected_events: list[str | None]
) -> None:
    result = subprocess.run(
        [
            sys.executable,
            str(ROOT / "tests" / "support" / "entrypoint_probe.py"),
            *suffix,
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    rows = [json.loads(line) for line in result.stdout.splitlines()]
    assert result.returncode == 1
    assert [row.get("event") for row in rows] == expected_events
    assert rows[-1]["error"]["code"] == "INTERNAL_ERROR"
    assert "probe" not in result.stdout
    assert "Traceback" not in result.stdout


@pytest.mark.parametrize(
    ("suffix", "events"),
    [
        (["list-items"], [None]),
        (
            ["convert", "--item-key", "ABCD2345", "--vault", "."],
            ["run_started", "run_failed"],
        ),
    ],
)
def test_real_probe_treats_arbitrary_system_exit_as_internal_error(
    suffix: list[str], events: list[str | None]
) -> None:
    environment = os.environ.copy()
    environment["LITERATURE_PIPELINE_TEST_PROBE_SYSTEM_EXIT"] = "1"
    result = subprocess.run(
        [
            sys.executable,
            str(ROOT / "tests" / "support" / "entrypoint_probe.py"),
            *suffix,
        ],
        cwd=ROOT,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    rows = [json.loads(line) for line in result.stdout.splitlines()]
    assert result.returncode == 1
    assert [row.get("event") for row in rows] == events
    assert rows[-1]["error"]["code"] == "INTERNAL_ERROR"


def test_completion_is_human_readable_for_both_real_entrypoints() -> None:
    commands = [
        [str(CONSOLE), "--show-completion", "powershell"],
        [sys.executable, "-m", "literature_pipeline", "--show-completion", "powershell"],
    ]
    results = [
        subprocess.run(command, cwd=ROOT, capture_output=True, text=True, check=False)
        for command in commands
    ]
    assert [result.returncode for result in results] == [0, 0]
    assert all("Register-ArgumentCompleter" in result.stdout for result in results)
    assert results[0].stdout == results[1].stdout
    assert "_PYTHON _M" not in results[1].stdout
    assert "$Env:_LITERATURE_PIPELINE_COMPLETE" in results[1].stdout


def test_damaged_request_matches_both_real_entrypoints(tmp_path: Path) -> None:
    request = tmp_path / "damaged.json"
    request.write_text("{")
    suffix = [
        "convert-batch",
        "--request-file",
        str(request),
        "--vault",
        str(tmp_path),
    ]
    results = [
        subprocess.run(command, cwd=ROOT, capture_output=True, text=True, check=False)
        for command in (
            [str(CONSOLE), *suffix],
            [sys.executable, "-m", "literature_pipeline", *suffix],
        )
    ]
    assert [result.returncode for result in results] == [2, 2]
    for result in results:
        rows = [json.loads(line) for line in result.stdout.splitlines()]
        assert [row["event"] for row in rows] == ["run_started", "run_failed"]
        assert rows[-1]["error"]["code"] == "INVALID_REQUEST"


def test_query_pipeline_error_matches_both_real_entrypoints(tmp_path: Path) -> None:
    suffix = ["doctor", "--vault", str(tmp_path), "--rehash-models"]
    results = [
        subprocess.run(command, cwd=ROOT, capture_output=True, text=True, check=False)
        for command in (
            [str(CONSOLE), *suffix],
            [sys.executable, "-m", "literature_pipeline", *suffix],
        )
    ]
    assert [result.returncode for result in results] == [2, 2]
    assert [json.loads(result.stdout)["error"]["code"] for result in results] == [
        "INVALID_REQUEST",
        "INVALID_REQUEST",
    ]


@pytest.mark.parametrize(
    ("suffix", "task"),
    [
        (["list-items", "--limit", "0"], False),
        (["list-items", "--unknown"], False),
        (["convert", "--item-key", "ABCD2345"], True),
        (
            [
                "convert",
                "--item-key",
                "ABCD2345",
                "--attachment-key",
                "bad",
                "--vault",
                ".",
            ],
            True,
        ),
    ],
)
def test_operational_argument_errors_match_both_real_entrypoints(
    suffix: list[str], task: bool
) -> None:
    commands = [
        [str(CONSOLE), *suffix],
        [sys.executable, "-m", "literature_pipeline", *suffix],
    ]
    results = [
        subprocess.run(command, cwd=ROOT, capture_output=True, text=True, check=False)
        for command in commands
    ]
    assert [result.returncode for result in results] == [2, 2]
    parsed = [
        [json.loads(line) for line in result.stdout.splitlines()] for result in results
    ]
    if not task:
        assert parsed[0] == parsed[1]
    for result in results:
        rows = [json.loads(line) for line in result.stdout.splitlines()]
        assert rows[-1]["error"]["code"] == "INVALID_REQUEST"
        assert [row.get("event") for row in rows] == (
            ["run_started", "run_failed"] if task else [None]
        )
        assert "Usage" not in result.stdout
        assert "Traceback" not in result.stdout
    if task:
        assert [[row["event"] for row in rows] for rows in parsed] == [
            ["run_started", "run_failed"],
            ["run_started", "run_failed"],
        ]
        assert parsed[0][-1]["error"] == parsed[1][-1]["error"]
