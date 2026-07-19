from datetime import UTC, datetime
from io import TextIOBase
from typing import Literal, TypedDict

from literature_pipeline.domain.errors import ErrorProblem, WarningProblem
from literature_pipeline.domain.models import ZoteroKey
from literature_pipeline.protocol.events import (
    CleanTempDetails,
    CleanTempRunCompleted,
    CleanTempSummary,
    EventBase,
    ItemFailed,
    ItemIdentity,
    ItemRunCompleted,
    ItemRunSummary,
    ItemSkipped,
    ItemStarted,
    ItemSucceeded,
    RunFailed,
    RunStarted,
)


class _EventFields(TypedDict):
    protocol_version: Literal[1]
    run_id: str
    sequence: int
    timestamp: datetime


class JsonlWriter:
    def __init__(self, stream: TextIOBase, run_id: str) -> None:
        self._stream = stream
        self._run_id = run_id
        self._sequence = 0
        self._poisoned = False

    @property
    def run_id(self) -> str:
        return self._run_id

    def _common(self) -> _EventFields:
        if self._poisoned:
            raise RuntimeError("JSONL writer is unusable after stream I/O failure")
        return {
            "protocol_version": 1,
            "run_id": self._run_id,
            "sequence": self._sequence + 1,
            "timestamp": datetime.now(UTC),
        }

    def _emit(self, event: EventBase) -> None:
        row = event.model_dump_json(exclude_defaults=False) + "\n"
        try:
            self._stream.write(row)
            self._stream.flush()
        except Exception:
            self._poisoned = True
            raise
        self._sequence = event.sequence

    def run_started(self) -> None:
        self._emit(RunStarted(**self._common(), event="run_started"))

    def item_started(self, item_key: ZoteroKey) -> None:
        self._emit(
            ItemStarted(
                **self._common(), event="item_started", item=ItemIdentity(item_key=item_key)
            )
        )

    def item_succeeded(self, item_key: ZoteroKey, warnings: list[WarningProblem]) -> None:
        self._emit(
            ItemSucceeded(
                **self._common(),
                event="item_succeeded",
                item=ItemIdentity(item_key=item_key),
                warnings=warnings,
            )
        )

    def item_skipped(
        self, item_key: ZoteroKey, reason: str, warnings: list[WarningProblem]
    ) -> None:
        self._emit(
            ItemSkipped(
                **self._common(),
                event="item_skipped",
                item=ItemIdentity(item_key=item_key),
                reason=reason,
                warnings=warnings,
            )
        )

    def item_failed(self, item_key: ZoteroKey, problem: ErrorProblem) -> None:
        self._emit(
            ItemFailed(
                **self._common(),
                event="item_failed",
                item=ItemIdentity(item_key=item_key),
                error=problem,
            )
        )

    def item_run_completed(self, summary: ItemRunSummary) -> None:
        self._emit(
            ItemRunCompleted(
                **self._common(),
                event="run_completed",
                result_kind="item_summary",
                summary=summary,
            )
        )

    def clean_temp_run_completed(
        self, summary: CleanTempSummary, details: CleanTempDetails
    ) -> None:
        self._emit(
            CleanTempRunCompleted(
                **self._common(),
                event="run_completed",
                result_kind="clean_temp_summary",
                summary=summary,
                details=details,
            )
        )

    def run_failed(self, problem: ErrorProblem) -> None:
        self._emit(RunFailed(**self._common(), event="run_failed", error=problem))
