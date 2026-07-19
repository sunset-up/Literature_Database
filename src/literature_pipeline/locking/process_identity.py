from __future__ import annotations

import os
from datetime import UTC, datetime

import psutil  # type: ignore[import-untyped]
from pydantic import field_serializer, field_validator

from literature_pipeline.domain.base import StrictModel
from literature_pipeline.domain.errors import ErrorCode, ErrorProblem, PipelineError


class ProcessIdentity(StrictModel):
    pid: int
    started_at: datetime

    @field_validator("started_at")
    @classmethod
    def normalize_started_at(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("process start time must be timezone-aware")
        return value.astimezone(UTC)

    @field_serializer("started_at")
    def serialize_started_at(self, value: datetime) -> str:
        return value.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def current_process_identity(pid: int | None = None) -> ProcessIdentity:
    target = os.getpid() if pid is None else pid
    try:
        started = datetime.fromtimestamp(psutil.Process(target).create_time(), tz=UTC)
    except (psutil.Error, OSError, OverflowError, ValueError) as exc:
        raise PipelineError(
            ErrorProblem(
                code=ErrorCode.PROCESS_IDENTITY_UNAVAILABLE,
                message="Process start identity is unavailable.",
                suggestion="Inspect the write lock manually before clearing it.",
                retryable=False,
            )
        ) from exc
    return ProcessIdentity(pid=target, started_at=started)
