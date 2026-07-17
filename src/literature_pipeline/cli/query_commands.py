from __future__ import annotations

import logging
from pathlib import Path
from typing import Annotated

import typer

from literature_pipeline.cli import dependencies
from literature_pipeline.protocol.queries import InspectItemResponse, PdfCandidate
from literature_pipeline.zotero.attachments import (
    choose_default,
    derive_selection_reason,
    discover_all_pdf_candidates,
)


def _context(ctx: typer.Context) -> object:
    if ctx.obj is None:
        raise RuntimeError("CLI protocol context is unavailable")
    return ctx.obj


def _close_after_failure(repository: object) -> None:
    try:
        repository.close()  # type: ignore[attr-defined]
    except Exception:
        logging.getLogger("literature_pipeline").exception(
            "Query repository cleanup failed after command failure."
        )


def register_query_commands(app: typer.Typer) -> None:
    @app.command("list-items")
    def list_items(
        ctx: typer.Context,
        query: Annotated[str | None, typer.Option("--query")] = None,
        collection_key: Annotated[str | None, typer.Option("--collection-key")] = None,
        has_convertible_pdf: Annotated[
            bool | None, typer.Option("--has-convertible-pdf")
        ] = None,
        limit: Annotated[int, typer.Option("--limit", min=1, max=200)] = 50,
        cursor: Annotated[str | None, typer.Option("--cursor")] = None,
    ) -> None:
        cli = _context(ctx)
        repository = dependencies.build_repository()
        try:
            response = repository.list_items(
                query=query,
                collection_key=collection_key,
                has_convertible_pdf=has_convertible_pdf,
                limit=limit,
                cursor=cursor,
            )
        except BaseException:
            _close_after_failure(repository)
            raise
        repository.close()
        cli.protocol_output.write_json(response)  # type: ignore[attr-defined]

    @app.command("inspect-item")
    def inspect_item(
        ctx: typer.Context,
        item_key: Annotated[str, typer.Option("--item-key")],
    ) -> None:
        cli = _context(ctx)
        repository = dependencies.build_repository()
        try:
            candidates = discover_all_pdf_candidates(
                repository.list_pdf_attachments(item_key)
            )
            selected = choose_default(candidates)
            response = InspectItemResponse(
                protocol_version=1,
                item_key=item_key,
                pdf_candidates=[
                    PdfCandidate(
                        attachment_item_key=candidate.attachment_key,
                        title=candidate.title,
                        filename=candidate.stored_filename,
                        attachment_kind=candidate.attachment_kind,
                        selected_by_default=candidate == selected,
                        selection_reason=(
                            derive_selection_reason(candidates, candidate)
                            if candidate == selected
                            else None
                        ),
                    )
                    for candidate in candidates
                ],
            )
        except BaseException:
            _close_after_failure(repository)
            raise
        repository.close()
        cli.protocol_output.write_json(response)  # type: ignore[attr-defined]

    @app.command("doctor")
    def doctor(
        ctx: typer.Context,
        vault: Annotated[Path, typer.Option("--vault")],
        full: Annotated[bool, typer.Option("--full")] = False,
        allow_model_download: Annotated[
            bool, typer.Option("--allow-model-download")
        ] = False,
        rehash_models: Annotated[bool, typer.Option("--rehash-models")] = False,
        clear_stale_lock: Annotated[
            bool, typer.Option("--clear-stale-lock")
        ] = False,
    ) -> None:
        cli = _context(ctx)
        response = dependencies.build_doctor().run(
            vault=vault,
            full=full,
            allow_model_download=allow_model_download,
            rehash_models=rehash_models,
            clear_stale_lock=clear_stale_lock,
        )
        cli.protocol_output.write_json(response)  # type: ignore[attr-defined]
