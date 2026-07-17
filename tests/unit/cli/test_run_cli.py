from __future__ import annotations

import json
import os
from contextlib import redirect_stdout
from datetime import UTC, datetime
from io import StringIO
from pathlib import Path

import pytest

from literature_pipeline.cli import dependencies
from literature_pipeline.cli.app import TASK_COMMANDS, app, run_cli
from literature_pipeline.conversion.orchestrator import ItemOutcome
from literature_pipeline.domain.contracts import ReleaseResult
from literature_pipeline.domain.errors import ErrorCode, ErrorProblem, PipelineError
from literature_pipeline.protocol.output import ProtocolOutput
from literature_pipeline.protocol.queries import ListItemsResponse
from literature_pipeline.protocol.session import RunContext


def invoke(args: list[str]) -> tuple[int, str]:
    stream = StringIO()
    code = run_cli(
        args,
        ProtocolOutput(stream),
        RunContext(run_id="test-run", started_at=datetime.now(UTC)),
    )
    return code, stream.getvalue()


def test_all_nine_commands_are_registered() -> None:
    assert {command.name for command in app.registered_commands} == {
        "list-items",
        "inspect-item",
        "doctor",
        "convert",
        "convert-batch",
        "refresh-metadata",
        "init-notes",
        "verify",
        "clean-temp",
    }
    assert {
        "convert",
        "convert-batch",
        "refresh-metadata",
        "init-notes",
        "verify",
        "clean-temp",
    } == TASK_COMMANDS


@pytest.mark.parametrize(
    "args",
    [
        [],
        ["convert", "--item-key", "ABCD2345"],
        ["convert", "--vault", ".", "--item-key", "bad"],
        ["list-items", "--limit", "0"],
        ["list-items", "--limit", "201"],
        ["verify", "--vault", ".", "--all", "--item-key", "ABCD2345"],
        ["doctor", "--vault", ".", "--rehash-models"],
        ["list-items", "--unknown"],
    ],
)
def test_parameter_errors_are_structured(args: list[str]) -> None:
    code, stdout = invoke(args)
    assert code == 2
    if args and args[0] in TASK_COMMANDS:
        rows = [json.loads(line) for line in stdout.splitlines()]
        assert [row["event"] for row in rows] == ["run_started", "run_failed"]
        payload = rows[-1]
    else:
        payload = json.loads(stdout)
    assert payload["error"]["code"] == "INVALID_REQUEST"
    assert "Usage" not in stdout
    assert "Traceback" not in stdout


def test_unexpected_exception_is_redacted_protocol_error(monkeypatch) -> None:
    monkeypatch.setattr(
        dependencies, "build_repository", lambda: (_ for _ in ()).throw(RuntimeError("probe"))
    )
    code, stdout = invoke(["list-items"])
    assert code == 1
    payload = json.loads(stdout)
    assert payload["error"]["code"] == "INTERNAL_ERROR"
    assert "probe" not in stdout


@pytest.mark.parametrize(
    ("args", "dependency"),
    [
        (["list-items"], "build_repository"),
        (["convert", "--item-key", "ABCD2345", "--vault", "."], "build_lock"),
    ],
)
def test_arbitrary_system_exit_is_internal_protocol_failure(
    monkeypatch, args: list[str], dependency: str
) -> None:
    monkeypatch.setattr(
        dependencies,
        dependency,
        lambda: (_ for _ in ()).throw(SystemExit(7)),
    )

    code, stdout = invoke(args)

    rows = [json.loads(line) for line in stdout.splitlines()]
    assert code == 1
    assert rows[-1]["error"]["code"] == "INTERNAL_ERROR"
    if args[0] == "convert":
        assert [row["event"] for row in rows] == ["run_started", "run_failed"]


@pytest.mark.parametrize(
    ("args", "dependency"),
    [
        (["list-items"], "build_repository"),
        (["convert", "--item-key", "ABCD2345", "--vault", "."], "build_lock"),
    ],
)
def test_completion_lookalike_environment_never_whitelists_dependency_system_exit(
    monkeypatch, args: list[str], dependency: str
) -> None:
    monkeypatch.setenv("NOT_LITERATURE_PIPELINE_COMPLETE", "complete_powershell")
    monkeypatch.delenv("_LITERATURE_PIPELINE_COMPLETE", raising=False)
    monkeypatch.setattr(
        dependencies,
        dependency,
        lambda: (_ for _ in ()).throw(SystemExit(9)),
    )

    code, stdout = invoke(args)

    rows = [json.loads(line) for line in stdout.splitlines()]
    assert code == 1
    assert rows[-1]["error"]["code"] == "INTERNAL_ERROR"
    if args[0] == "convert":
        assert [row["event"] for row in rows] == ["run_started", "run_failed"]


def test_help_version_and_completion_remain_human_readable() -> None:
    for args in (["--help"], ["--version"], ["--show-completion", "powershell"]):
        code, stdout = invoke(list(args))
        assert code == 0
        assert stdout == ""


def invoke_isolated(args: list[str]) -> tuple[int, str, str, str]:
    saved_stdout = os.dup(1)
    protocol_read, protocol_write = os.pipe()
    native_read, native_write = os.pipe()
    output = None
    rebound = StringIO()
    try:
        os.dup2(protocol_write, 1)
        os.close(protocol_write)
        output = ProtocolOutput.from_stdout_fd()
        os.dup2(native_write, 1)
        os.close(native_write)
        with redirect_stdout(rebound):
            print("python noise")
            os.write(1, b"native noise\n")
            code = run_cli(
                args,
                output,
                RunContext(run_id="isolated-run", started_at=datetime.now(UTC)),
            )
        output.close()
        output = None
        os.dup2(saved_stdout, 1)
        protocol = os.read(protocol_read, 65536).decode("utf-8")
        native = os.read(native_read, 65536).decode("utf-8")
        return code, protocol, rebound.getvalue(), native
    finally:
        if output is not None:
            output.close()
        os.dup2(saved_stdout, 1)
        os.close(saved_stdout)
        os.close(protocol_read)
        os.close(native_read)


class IsolatedRepository:
    def list_items(self, **kwargs: object) -> ListItemsResponse:
        return ListItemsResponse(protocol_version=1, items=[], next_cursor=None)

    def close(self) -> None:
        pass


class IsolatedLock:
    def acquire(self, vault: Path, run_id: str, command: str) -> object:
        return object()

    def release(self, lock: object) -> ReleaseResult:
        return ReleaseResult(released=True)


class IsolatedContainer:
    def convert_one(
        self, item_key: str, lock: object, workdir: Path, **kwargs: object
    ) -> ItemOutcome:
        return ItemOutcome(kind="succeeded", item_key=item_key)

    def close(self) -> None:
        pass


def assert_isolated(result: tuple[int, str, str, str]) -> tuple[int, str]:
    code, protocol, python_stdout, native_stdout = result
    assert python_stdout == "python noise\n"
    assert native_stdout == "native noise\n"
    assert "noise" not in protocol
    assert "Usage" not in protocol
    assert "Traceback" not in protocol
    return code, protocol


def test_protocol_isolation_for_query_and_jsonl_success(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(dependencies, "build_repository", IsolatedRepository)
    code, protocol = assert_isolated(invoke_isolated(["list-items"]))
    assert code == 0
    assert json.loads(protocol)["protocol_version"] == 1

    monkeypatch.setattr(dependencies, "build_lock", IsolatedLock)
    monkeypatch.setattr(dependencies, "build_container", IsolatedContainer)
    monkeypatch.setattr(
        dependencies,
        "create_marker_workdir",
        lambda *args, **kwargs: type(
            "Workdir",
            (),
            {
                "item_marker_dir": lambda self, key: tmp_path / key / "marker",
                "cleanup": lambda self: True,
            },
        )(),
    )
    code, protocol = assert_isolated(
        invoke_isolated(
            ["convert", "--item-key", "ABCD2345", "--vault", str(tmp_path)]
        )
    )
    assert code == 0
    assert [json.loads(line)["event"] for line in protocol.splitlines()] == [
        "run_started",
        "item_started",
        "item_succeeded",
        "run_completed",
    ]


@pytest.mark.parametrize(
    ("kind", "args", "expected_code", "error_code"),
    [
        ("pipeline", ["list-items"], 2, "INVALID_CURSOR"),
        ("internal", ["list-items"], 1, "INTERNAL_ERROR"),
        ("argument", ["list-items", "--limit", "0"], 2, "INVALID_REQUEST"),
        (
            "task-pipeline",
            [
                "convert",
                "--item-key",
                "ABCD2345",
                "--attachment-key",
                "bad",
                "--vault",
                ".",
            ],
            2,
            "INVALID_REQUEST",
        ),
    ],
)
def test_protocol_isolation_for_all_error_classes(
    monkeypatch,
    kind: str,
    args: list[str],
    expected_code: int,
    error_code: str,
) -> None:
    if kind == "pipeline":
        problem = ErrorProblem(
            code=ErrorCode.INVALID_CURSOR,
            message="invalid cursor",
            suggestion="restart",
            retryable=False,
        )
        monkeypatch.setattr(
            dependencies,
            "build_repository",
            lambda: (_ for _ in ()).throw(PipelineError(problem)),
        )
    elif kind == "internal":
        monkeypatch.setattr(
            dependencies,
            "build_repository",
            lambda: (_ for _ in ()).throw(RuntimeError("probe")),
        )
    code, protocol = assert_isolated(invoke_isolated(args))
    rows = [json.loads(line) for line in protocol.splitlines()]
    assert code == expected_code
    assert rows[-1]["error"]["code"] == error_code
