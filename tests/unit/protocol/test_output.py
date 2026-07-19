import json
import os
from contextlib import redirect_stdout
from io import StringIO

import pytest

from literature_pipeline.domain.errors import ErrorCode, ErrorProblem
from literature_pipeline.protocol.output import ProtocolOutput
from literature_pipeline.protocol.queries import QueryErrorResponse


def query_error() -> QueryErrorResponse:
    return QueryErrorResponse(
        protocol_version=1,
        error=ErrorProblem(
            code=ErrorCode.INVALID_CURSOR,
            message="m",
            suggestion="s",
            retryable=False,
        ),
    )


def test_write_json_emits_one_lf_terminated_document_and_flushes() -> None:
    stream = StringIO(newline="")
    output = ProtocolOutput(stream)
    output.write_json(query_error())
    raw = stream.getvalue()
    assert raw.endswith("\n") and not raw.endswith("\n\n") and "\r\n" not in raw
    assert json.loads(raw)["protocol_version"] == 1


def test_output_rejects_use_after_close() -> None:
    stream = StringIO()
    output = ProtocolOutput(stream)
    output.close()
    with pytest.raises(ValueError):
        output.write_json(query_error())
    with pytest.raises(ValueError):
        output.create_jsonl_writer("run")


def test_create_writer_shares_stream_without_closing_it() -> None:
    stream = StringIO()
    output = ProtocolOutput(stream)
    writer = output.create_jsonl_writer("run")
    writer.run_started()
    assert json.loads(stream.getvalue())["event"] == "run_started"


def test_stdout_fd_duplication_isolates_protocol_from_later_fd_redirection() -> None:
    saved_stdout = os.dup(1)
    protocol_read, protocol_write = os.pipe()
    redirected_read, redirected_write = os.pipe()
    output: ProtocolOutput | None = None
    try:
        os.dup2(protocol_write, 1)
        os.close(protocol_write)
        output = ProtocolOutput.from_stdout_fd()
        os.dup2(redirected_write, 1)
        os.close(redirected_write)

        os.write(1, b"noise\n")
        output.write_json(query_error())
        output.close()
        output = None
        os.dup2(saved_stdout, 1)

        protocol_bytes = os.read(protocol_read, 4096)
        redirected_bytes = os.read(redirected_read, 4096)
        assert b"noise" not in protocol_bytes
        assert redirected_bytes == b"noise\n"
        assert protocol_bytes.endswith(b"\n") and b"\r\n" not in protocol_bytes
        assert json.loads(protocol_bytes)["error"]["code"] == "INVALID_CURSOR"
    finally:
        if output is not None:
            output.close()
        os.dup2(saved_stdout, 1)
        os.close(saved_stdout)
        os.close(protocol_read)
        os.close(redirected_read)


def test_stdout_fd_duplication_ignores_later_sys_stdout_rebinding() -> None:
    saved_stdout = os.dup(1)
    protocol_read, protocol_write = os.pipe()
    output: ProtocolOutput | None = None
    try:
        os.dup2(protocol_write, 1)
        os.close(protocol_write)
        output = ProtocolOutput.from_stdout_fd()
        os.dup2(saved_stdout, 1)

        rebound = StringIO()
        with redirect_stdout(rebound):
            print("human output")
            output.write_json(query_error())
        output.close()
        output = None

        protocol_bytes = os.read(protocol_read, 4096)
        assert rebound.getvalue() == "human output\n"
        assert b"human output" not in protocol_bytes
        assert json.loads(protocol_bytes)["protocol_version"] == 1
    finally:
        if output is not None:
            output.close()
        os.dup2(saved_stdout, 1)
        os.close(saved_stdout)
        os.close(protocol_read)
