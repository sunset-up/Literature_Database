from __future__ import annotations

import json
import logging
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Annotated, Protocol, cast

import typer
from pydantic import TypeAdapter, ValidationError

from literature_pipeline.cli import dependencies
from literature_pipeline.conversion.orchestrator import ItemOutcome
from literature_pipeline.conversion.outcome_reporting import OutcomeAccounting
from literature_pipeline.domain.errors import (
    ErrorCode,
    ErrorProblem,
    PipelineError,
    WarningProblem,
)
from literature_pipeline.domain.models import ZoteroKey
from literature_pipeline.protocol.queries import BatchRequest
from literature_pipeline.protocol.session import RunContext, TaskProtocolSession

_KEY = TypeAdapter(ZoteroKey)


class _CliContext(Protocol):
    run: RunContext
    task_session: TaskProtocolSession | None


def _invalid_request(message: str) -> PipelineError:
    return PipelineError(
        ErrorProblem(
            code=ErrorCode.INVALID_REQUEST,
            message=message,
            suggestion="Check the command arguments and request file.",
            retryable=False,
        )
    )


def _session(ctx: typer.Context) -> tuple[_CliContext, TaskProtocolSession]:
    cli = cast(_CliContext | None, ctx.obj)
    if cli is None or cli.task_session is None:
        raise RuntimeError("task protocol session is unavailable")
    return cli, cli.task_session


def _key(value: str) -> ZoteroKey:
    try:
        return _KEY.validate_python(value)
    except ValidationError as exc:
        raise _invalid_request("Zotero item or attachment key is invalid.") from exc


def _batch_request(path: Path) -> BatchRequest:
    try:
        return BatchRequest.model_validate_json(path.read_bytes())
    except (OSError, UnicodeError, ValueError, ValidationError, json.JSONDecodeError) as exc:
        raise _invalid_request(
            "Request file is unreadable or does not match schema version 1."
        ) from exc


def _process_items(
    session: TaskProtocolSession,
    items: Iterable[tuple[ZoteroKey, ZoteroKey | None]],
    operation: Callable[[ZoteroKey, ZoteroKey | None], ItemOutcome],
) -> OutcomeAccounting:
    accounting = OutcomeAccounting()
    for item_key, attachment_key in items:
        session.start_item(item_key)
        try:
            outcome = operation(item_key, attachment_key)
        except PipelineError as exc:
            accounting.record_failed(session, item_key, exc.problem)
        else:
            accounting.record(session, outcome)
    return accounting


def _release_and_complete(
    session: TaskProtocolSession,
    accounting: OutcomeAccounting,
    lock_service: object,
    lock: object,
) -> None:
    if not accounting.complete_after_release(
        session,
        lambda: lock_service.release(lock),  # type: ignore[attr-defined]
        on_release_warning=_record_release_warning,
    ):
        raise typer.Exit(2)


def _record_release_warning(warning: WarningProblem) -> None:
    logging.getLogger("literature_pipeline").warning("%s", warning.message)


def _release_after_error(lock_service: object, lock: object, original: BaseException) -> None:
    release = lock_service.release(lock)  # type: ignore[attr-defined]
    if not release.released:
        assert release.error is not None
        raise PipelineError(release.error) from original
    if release.warning is not None:
        logging.getLogger("literature_pipeline").warning("%s", release.warning.message)


def _close_container(container: object | None) -> None:
    if container is None:
        return
    try:
        container.close()  # type: ignore[attr-defined]
    except Exception:
        logging.getLogger("literature_pipeline").exception(
            "Conversion container cleanup failed."
        )


def _cleanup_workdir(workdir: object | None) -> bool:
    if workdir is None:
        return True
    try:
        cleaned = workdir.cleanup()  # type: ignore[attr-defined]
    except Exception:
        logging.getLogger("literature_pipeline").exception(
            "Run work directory cleanup is pending."
        )
        return False
    if not cleaned:
        logging.getLogger("literature_pipeline").warning(
            "Run work directory cleanup is pending."
        )
    return bool(cleaned)


def _conversion_task(
    cli: object,
    session: TaskProtocolSession,
    command: str,
    vault: Path,
    items: tuple[tuple[ZoteroKey, ZoteroKey | None], ...],
    *,
    force: bool,
    refresh_only: bool,
) -> None:
    session.start()
    lock_service = dependencies.build_lock()
    lock = lock_service.acquire(vault, cli.run.run_id, command)  # type: ignore[attr-defined]
    workdir = None
    container = None
    try:
        container = dependencies.build_container()
        dependencies.bind_container_vault(container, vault)
        if not refresh_only:
            workdir = dependencies.create_marker_workdir(cli.run.run_id, lock)  # type: ignore[attr-defined]

        def operation(item_key: ZoteroKey, attachment_key: ZoteroKey | None) -> ItemOutcome:
            assert container is not None
            if refresh_only:
                return container.refresh_metadata(
                    item_key, lock, attachment_key=attachment_key
                )
            assert workdir is not None
            marker_dir = workdir.item_marker_dir(item_key)
            return container.convert_one(
                item_key,
                lock,
                marker_dir,
                attachment_key=attachment_key,
                force=force,
            )

        accounting = _process_items(session, items, operation)
    except BaseException as original:
        _close_container(container)
        _cleanup_workdir(workdir)
        _release_after_error(lock_service, lock, original)
        raise
    _close_container(container)
    _cleanup_workdir(workdir)
    _release_and_complete(session, accounting, lock_service, lock)


def register_task_commands(app: typer.Typer) -> None:
    @app.command("convert")
    def convert(
        ctx: typer.Context,
        item_key: Annotated[str, typer.Option("--item-key")],
        vault: Annotated[Path, typer.Option("--vault")],
        attachment_key: Annotated[str | None, typer.Option("--attachment-key")] = None,
        force: Annotated[bool, typer.Option("--force")] = False,
    ) -> None:
        cli, session = _session(ctx)
        _conversion_task(
            cli,
            session,
            "convert",
            vault,
            ((_key(item_key), None if attachment_key is None else _key(attachment_key)),),
            force=force,
            refresh_only=False,
        )

    @app.command("convert-batch")
    def convert_batch(
        ctx: typer.Context,
        request_file: Annotated[Path, typer.Option("--request-file")],
        vault: Annotated[Path, typer.Option("--vault")],
        force: Annotated[bool, typer.Option("--force")] = False,
    ) -> None:
        cli, session = _session(ctx)
        request = _batch_request(request_file)
        _conversion_task(
            cli,
            session,
            "convert-batch",
            vault,
            tuple((row.item_key, row.attachment_key) for row in request.items),
            force=force,
            refresh_only=False,
        )

    @app.command("refresh-metadata")
    def refresh_metadata(
        ctx: typer.Context,
        request_file: Annotated[Path, typer.Option("--request-file")],
        vault: Annotated[Path, typer.Option("--vault")],
    ) -> None:
        cli, session = _session(ctx)
        request = _batch_request(request_file)
        _conversion_task(
            cli,
            session,
            "refresh-metadata",
            vault,
            tuple((row.item_key, row.attachment_key) for row in request.items),
            force=False,
            refresh_only=True,
        )

    @app.command("init-notes")
    def init_notes(
        ctx: typer.Context,
        item_key: Annotated[str, typer.Option("--item-key")],
        vault: Annotated[Path, typer.Option("--vault")],
    ) -> None:
        cli, session = _session(ctx)
        key = _key(item_key)
        session.start()
        locks = dependencies.build_lock()
        lock = locks.acquire(vault, cli.run.run_id, "init-notes")
        try:
            accounting = _process_items(
                session,
                ((key, None),),
                lambda current, _attachment: dependencies.initialize_notes(
                    vault, current, lock
                ),
            )
        except BaseException as original:
            _release_after_error(locks, lock, original)
            raise
        _release_and_complete(session, accounting, locks, lock)

    @app.command("verify")
    def verify(
        ctx: typer.Context,
        vault: Annotated[Path, typer.Option("--vault")],
        item_key: Annotated[str | None, typer.Option("--item-key")] = None,
        all_items: Annotated[bool, typer.Option("--all")] = False,
        repair: Annotated[bool, typer.Option("--repair")] = False,
    ) -> None:
        if (item_key is None) == (not all_items):
            raise _invalid_request("Choose exactly one of --item-key or --all.")
        cli, session = _session(ctx)
        keys = dependencies.list_vault_item_keys(vault) if all_items else (_key(item_key or ""),)
        session.start()
        locks = dependencies.build_lock() if repair else None
        lock = None if locks is None else locks.acquire(vault, cli.run.run_id, "verify --repair")
        try:
            accounting = _process_items(
                session,
                tuple((key, None) for key in keys),
                lambda current, _attachment: dependencies.verify_item(
                    vault, current, repair=repair, lock=lock
                ),
            )
        except BaseException as original:
            if locks is not None:
                _release_after_error(locks, lock, original)
            raise
        if locks is None:
            session.complete_item(accounting.summary())
        else:
            _release_and_complete(session, accounting, locks, lock)

    @app.command("clean-temp")
    def clean_temp(
        ctx: typer.Context,
        vault: Annotated[Path, typer.Option("--vault")],
    ) -> None:
        cli, session = _session(ctx)
        session.start()
        locks = dependencies.build_lock()
        lock = locks.acquire(vault, cli.run.run_id, "clean-temp")
        try:
            summary, details = dependencies.clean_temp(vault, lock)
        except BaseException as original:
            _release_after_error(locks, lock, original)
            raise
        release = locks.release(lock)
        if not release.released:
            assert release.error is not None
            session.fail_run(release.error)
            raise typer.Exit(2)
        if release.warning is not None:
            _record_release_warning(release.warning)
        session.complete_clean_temp(summary, details)
