from __future__ import annotations

from collections.abc import Callable

from literature_pipeline.conversion.orchestrator import ItemOutcome
from literature_pipeline.domain.contracts import ReleaseResult
from literature_pipeline.domain.errors import ErrorProblem, PipelineError, WarningProblem
from literature_pipeline.domain.models import ZoteroKey
from literature_pipeline.protocol.events import ItemRunSummary
from literature_pipeline.protocol.session import TaskProtocolSession


class OutcomeAccounting:
    def __init__(self) -> None:
        self._succeeded = 0
        self._succeeded_with_warnings = 0
        self._skipped = 0
        self._skipped_with_warnings = 0
        self._failed = 0

    def record(self, session: TaskProtocolSession, outcome: ItemOutcome) -> None:
        if outcome.kind == "succeeded":
            session.succeed_item(outcome.item_key, outcome.warnings)
            if outcome.warnings:
                self._succeeded_with_warnings += 1
            else:
                self._succeeded += 1
            return
        assert outcome.reason is not None
        session.skip_item(outcome.item_key, outcome.reason, outcome.warnings)
        if outcome.warnings:
            self._skipped_with_warnings += 1
        else:
            self._skipped += 1

    def record_failed(
        self,
        session: TaskProtocolSession,
        item_key: ZoteroKey,
        problem: ErrorProblem,
    ) -> None:
        session.fail_item(item_key, problem)
        self._failed += 1

    def summary(self) -> ItemRunSummary:
        total = (
            self._succeeded
            + self._succeeded_with_warnings
            + self._skipped
            + self._skipped_with_warnings
            + self._failed
        )
        return ItemRunSummary(
            total=total,
            succeeded=self._succeeded,
            succeeded_with_warnings=self._succeeded_with_warnings,
            skipped=self._skipped,
            skipped_with_warnings=self._skipped_with_warnings,
            failed=self._failed,
        )

    def complete_after_release(
        self,
        session: TaskProtocolSession,
        release: Callable[[], ReleaseResult],
        *,
        on_release_warning: Callable[[WarningProblem], None] | None = None,
    ) -> bool:
        try:
            result = release()
        except PipelineError as exc:
            session.fail_run(exc.problem)
            return False
        if not result.released:
            assert result.error is not None
            session.fail_run(result.error)
            return False
        if result.warning is not None:
            if on_release_warning is None:
                raise RuntimeError("release warning requires an operational evidence sink")
            on_release_warning(result.warning)
        session.complete_item(self.summary())
        return True
