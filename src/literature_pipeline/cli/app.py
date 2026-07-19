from __future__ import annotations

import logging
import os
import sys
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime

import click
import typer
from typer import _click as typer_click

from literature_pipeline.domain.errors import ErrorCode, ErrorProblem, PipelineError
from literature_pipeline.protocol.output import ProtocolOutput
from literature_pipeline.protocol.queries import QueryErrorResponse
from literature_pipeline.protocol.session import RunContext, TaskProtocolSession

_VERSION = "0.1.0"

app = typer.Typer(no_args_is_help=False, add_completion=True)

TASK_COMMANDS = frozenset(
    {"convert", "convert-batch", "refresh-metadata", "init-notes", "verify", "clean-temp"}
)


@dataclass(frozen=True)
class CliContext:
    protocol_output: ProtocolOutput
    run: RunContext
    task_session: TaskProtocolSession | None


def _version_callback(value: bool) -> None:
    if value:
        typer.echo(f"literature-pipeline {_VERSION}")
        raise typer.Exit()


@app.callback(invoke_without_command=True)
def root(
    version: bool = typer.Option(
        False,
        "--version",
        callback=_version_callback,
        is_eager=True,
        help="Show the application version and exit.",
    ),
) -> None:
    del version


def build_task_session_if_task(
    command: str,
    protocol_output: ProtocolOutput,
    run_context: RunContext,
) -> TaskProtocolSession | None:
    if command not in TASK_COMMANDS:
        return None
    return TaskProtocolSession(
        protocol_output.create_jsonl_writer(run_context.run_id), run_context
    )


def _problem(code: ErrorCode, message: str, suggestion: str) -> ErrorProblem:
    return ErrorProblem(
        code=code,
        message=message,
        suggestion=suggestion,
        retryable=False,
    )


def _write_problem(
    output: ProtocolOutput,
    session: TaskProtocolSession | None,
    problem: ErrorProblem,
) -> None:
    if session is not None:
        if not session.terminal_emitted:
            session.fail_run(problem)
        return
    output.write_json(QueryErrorResponse(protocol_version=1, error=problem))


def _is_intentional_human_exit(args: list[str]) -> bool:
    human_flags = {
        "--help",
        "-h",
        "--version",
        "--show-completion",
        "--install-completion",
    }
    if any(value in human_flags for value in args):
        return True
    return bool(os.getenv("_LITERATURE_PIPELINE_COMPLETE"))


def _write_unexpected_failure(
    protocol_output: ProtocolOutput,
    task_session: TaskProtocolSession | None,
) -> int:
    logging.getLogger("literature_pipeline").exception("Unexpected command failure.")
    _write_problem(
        protocol_output,
        task_session,
        _problem(
            ErrorCode.INTERNAL_ERROR,
            "Unexpected command failure.",
            "Inspect the diagnostic log and export a redacted diagnostic bundle.",
        ),
    )
    return 1


def run_cli(
    args: list[str],
    protocol_output: ProtocolOutput,
    run_context: RunContext,
) -> int:
    command = args[0] if args else ""
    task_session = build_task_session_if_task(command, protocol_output, run_context)
    context = CliContext(protocol_output, run_context, task_session)
    try:
        if not args:
            raise click.UsageError("Missing command.")
        result = app(
            args=args,
            prog_name="literature-pipeline",
            standalone_mode=False,
            obj=context,
        )
        return result if type(result) is int else 0
    except (click.exceptions.Exit, typer_click.exceptions.Exit) as exc:
        return exc.exit_code
    except SystemExit as exc:
        if _is_intentional_human_exit(args):
            return int(exc.code or 0)
        return _write_unexpected_failure(protocol_output, task_session)
    except PipelineError as exc:
        _write_problem(protocol_output, task_session, exc.problem)
        return 2
    except (click.ClickException, typer_click.ClickException) as exc:
        _write_problem(
            protocol_output,
            task_session,
            _problem(
                ErrorCode.INVALID_REQUEST,
                exc.format_message(),
                "Check the command arguments.",
            ),
        )
        return 2
    except Exception:
        return _write_unexpected_failure(protocol_output, task_session)


def main() -> None:
    protocol_output = ProtocolOutput.from_stdout_fd()
    run_context = RunContext(
        run_id=str(uuid.uuid4()),
        started_at=datetime.now(UTC),
    )
    try:
        exit_code = run_cli(sys.argv[1:], protocol_output, run_context)
    finally:
        protocol_output.close()
    raise SystemExit(exit_code)


from literature_pipeline.cli.query_commands import register_query_commands  # noqa: E402
from literature_pipeline.cli.task_commands import register_task_commands  # noqa: E402

register_query_commands(app)
register_task_commands(app)
