from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from io import StringIO

import pytest

from literature_pipeline.cli import dependencies
from literature_pipeline.cli.app import run_cli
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


class Repository:
    def __init__(self) -> None:
        self.closed = False

    def list_items(self, **kwargs: object) -> ListItemsResponse:
        assert kwargs["limit"] == 1
        return ListItemsResponse(protocol_version=1, items=[], next_cursor=None)

    def list_pdf_attachments(self, item_key: str) -> tuple[object, ...]:
        assert item_key == "ABCD2345"
        return ()

    def close(self) -> None:
        self.closed = True


class CloseFailureRepository(Repository):
    def close(self) -> None:
        raise RuntimeError("close probe")


def test_list_items_outputs_exactly_one_json_document(monkeypatch) -> None:
    repository = Repository()
    monkeypatch.setattr(dependencies, "build_repository", lambda: repository)

    code, stdout = invoke(["list-items", "--limit", "1"])

    assert code == 0
    assert json.loads(stdout) == {"protocol_version": 1, "items": [], "next_cursor": None}
    assert stdout.count("\n") == 1
    assert repository.closed


def test_query_pipeline_error_is_one_stable_json_error(monkeypatch) -> None:
    error = PipelineError(
        ErrorProblem(
            code=ErrorCode.INVALID_CURSOR,
            message="Cursor is invalid or incompatible.",
            suggestion="Restart pagination without a cursor.",
            retryable=False,
        )
    )
    monkeypatch.setattr(dependencies, "build_repository", lambda: (_ for _ in ()).throw(error))

    code, stdout = invoke(["list-items", "--cursor", "not-base64"])

    assert code == 2
    assert json.loads(stdout)["error"]["code"] == "INVALID_CURSOR"
    assert "Usage" not in stdout
    assert "Traceback" not in stdout


def test_inspect_item_serializes_candidate_selection(monkeypatch) -> None:
    repository = Repository()
    monkeypatch.setattr(dependencies, "build_repository", lambda: repository)

    code, stdout = invoke(["inspect-item", "--item-key", "ABCD2345"])

    assert code == 0
    payload = json.loads(stdout)
    assert payload == {"protocol_version": 1, "item_key": "ABCD2345", "pdf_candidates": []}


@pytest.mark.parametrize(
    "args", [["list-items", "--limit", "1"], ["inspect-item", "--item-key", "ABCD2345"]]
)
def test_query_close_failure_publishes_only_error(monkeypatch, args: list[str]) -> None:
    monkeypatch.setattr(dependencies, "build_repository", CloseFailureRepository)

    code, stdout = invoke(args)

    assert code == 1
    payload = json.loads(stdout)
    assert payload["error"]["code"] == "INTERNAL_ERROR"
    assert stdout.count("\n") == 1


def test_doctor_outputs_one_json_document(monkeypatch, tmp_path) -> None:
    class FakeDoctor:
        def run(self, **kwargs: object) -> object:
            from literature_pipeline.protocol.queries import DoctorResponse

            assert kwargs["vault"] == tmp_path
            return DoctorResponse(protocol_version=1, ok=True, checks=[])

    monkeypatch.setattr(dependencies, "build_doctor", lambda: FakeDoctor())
    code, stdout = invoke(["doctor", "--vault", str(tmp_path)])
    assert code == 0
    assert json.loads(stdout) == {"protocol_version": 1, "ok": True, "checks": []}


def test_settings_validation_summary_does_not_echo_secret_or_absolute_path(
    monkeypatch,
) -> None:
    secret = r"C:\private\api-key-123"
    monkeypatch.setenv("LITERATURE_PIPELINE_LOG_LEVEL", secret)

    with pytest.raises(PipelineError) as caught:
        dependencies.load_settings()

    assert caught.value.problem.code is ErrorCode.INVALID_REQUEST
    assert "log_level" in caught.value.problem.message
    assert secret not in caught.value.problem.message


def test_run_cli_keeps_protocol_on_original_fd_when_fd1_is_redirected(
    monkeypatch,
) -> None:
    repository = Repository()
    monkeypatch.setattr(dependencies, "build_repository", lambda: repository)
    saved_stdout = os.dup(1)
    protocol_read, protocol_write = os.pipe()
    noise_read, noise_write = os.pipe()
    output = None
    try:
        os.dup2(protocol_write, 1)
        os.close(protocol_write)
        output = ProtocolOutput.from_stdout_fd()
        os.dup2(noise_write, 1)
        os.close(noise_write)
        os.write(1, b"native noise\n")

        code = run_cli(
            ["list-items", "--limit", "1"],
            output,
            RunContext(run_id="fd-run", started_at=datetime.now(UTC)),
        )
        output.close()
        output = None
        os.dup2(saved_stdout, 1)

        protocol = os.read(protocol_read, 4096)
        noise = os.read(noise_read, 4096)
        assert code == 0
        assert json.loads(protocol)["protocol_version"] == 1
        assert b"native noise" not in protocol
        assert noise == b"native noise\n"
    finally:
        if output is not None:
            output.close()
        os.dup2(saved_stdout, 1)
        os.close(saved_stdout)
        os.close(protocol_read)
        os.close(noise_read)
