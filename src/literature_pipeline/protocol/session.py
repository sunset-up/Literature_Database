from datetime import datetime

from literature_pipeline.domain.errors import ErrorProblem, WarningProblem
from literature_pipeline.domain.models import StrictModel, ZoteroKey
from literature_pipeline.protocol.events import CleanTempDetails, CleanTempSummary, ItemRunSummary
from literature_pipeline.protocol.writer import JsonlWriter


class RunContext(StrictModel):
    run_id: str
    started_at: datetime

    def model_post_init(self, __context: object) -> None:
        if self.started_at.tzinfo is None or self.started_at.utcoffset() is None:
            raise ValueError("started_at must be timezone-aware")


class TaskProtocolSession:
    def __init__(self, writer: JsonlWriter, run_context: RunContext) -> None:
        if writer.run_id != run_context.run_id:
            raise ValueError("writer and run context run_id must match")
        self._writer = writer
        self._run_context = run_context
        self._started = False
        self._terminal_emitted = False
        self._active_item: str | None = None
        self._terminal_items: set[str] = set()

    @property
    def started(self) -> bool:
        return self._started

    @property
    def terminal_emitted(self) -> bool:
        return self._terminal_emitted

    def _require_running(self) -> None:
        if not self._started:
            raise RuntimeError("task session has not started")
        if self._terminal_emitted:
            raise RuntimeError("task session already emitted a terminal event")

    def start(self) -> None:
        if self._started:
            raise RuntimeError("task session already started")
        if self._terminal_emitted:
            raise RuntimeError("task session already emitted a terminal event")
        self._writer.run_started()
        self._started = True

    def start_item(self, item_key: ZoteroKey) -> None:
        self._require_running()
        if self._active_item is not None:
            raise RuntimeError("an item is already active")
        if item_key in self._terminal_items:
            raise RuntimeError("item already emitted a terminal event")
        self._writer.item_started(item_key)
        self._active_item = item_key

    def _finish_item(self, item_key: ZoteroKey) -> None:
        self._require_running()
        if self._active_item != item_key:
            raise RuntimeError("item is not active")

    def _record_item_terminal(self, item_key: ZoteroKey) -> None:
        self._terminal_items.add(item_key)
        self._active_item = None

    def succeed_item(self, item_key: ZoteroKey, warnings: tuple[WarningProblem, ...]) -> None:
        self._finish_item(item_key)
        self._writer.item_succeeded(item_key, list(warnings))
        self._record_item_terminal(item_key)

    def skip_item(
        self, item_key: ZoteroKey, reason: str, warnings: tuple[WarningProblem, ...]
    ) -> None:
        self._finish_item(item_key)
        self._writer.item_skipped(item_key, reason, list(warnings))
        self._record_item_terminal(item_key)

    def fail_item(self, item_key: ZoteroKey, problem: ErrorProblem) -> None:
        self._finish_item(item_key)
        self._writer.item_failed(item_key, problem)
        self._record_item_terminal(item_key)

    def _complete(self) -> None:
        self._require_running()
        if self._active_item is not None:
            raise RuntimeError("cannot complete while an item is active")

    def complete_item(self, summary: ItemRunSummary) -> None:
        self._complete()
        self._writer.item_run_completed(summary)
        self._terminal_emitted = True

    def complete_clean_temp(
        self, summary: CleanTempSummary, details: CleanTempDetails
    ) -> None:
        self._complete()
        self._writer.clean_temp_run_completed(summary, details)
        self._terminal_emitted = True

    def fail_run(self, problem: ErrorProblem) -> None:
        if self._terminal_emitted:
            raise RuntimeError("task session already emitted a terminal event")
        if not self._started:
            self.start()
        self._writer.run_failed(problem)
        self._terminal_emitted = True
