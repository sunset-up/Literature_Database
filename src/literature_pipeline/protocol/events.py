import re
from datetime import UTC, datetime
from typing import Annotated, Literal

from pydantic import BeforeValidator, Field, PlainSerializer, model_validator

from literature_pipeline.domain.errors import ErrorProblem, WarningProblem
from literature_pipeline.domain.models import StrictModel, ZoteroKey

_WIRE_TIMESTAMP = re.compile(
    r"^\d{4}-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])T([01]\d|2[0-3]):[0-5]\d:[0-5]\dZ$"
)


def _parse_wire_timestamp(value: object) -> datetime:
    if isinstance(value, str):
        if _WIRE_TIMESTAMP.fullmatch(value) is None:
            raise ValueError("timestamp must use YYYY-MM-DDTHH:MM:SSZ")
        try:
            return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
        except ValueError as error:
            raise ValueError("timestamp contains an invalid calendar date") from error
    if isinstance(value, datetime):
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("timestamp must be timezone-aware")
        return value.astimezone(UTC)
    raise ValueError("timestamp must be a wire timestamp or aware datetime")


def _serialize_wire_timestamp(value: datetime) -> str:
    return value.astimezone(UTC).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


WireTimestamp = Annotated[
    datetime,
    BeforeValidator(_parse_wire_timestamp),
    PlainSerializer(_serialize_wire_timestamp, return_type=str),
]


class EventBase(StrictModel):
    protocol_version: Literal[1]
    run_id: str
    sequence: Annotated[int, Field(gt=0)]
    timestamp: WireTimestamp


class ItemIdentity(StrictModel):
    item_key: ZoteroKey


class RunStarted(EventBase):
    event: Literal["run_started"]


class ItemStarted(EventBase):
    event: Literal["item_started"]
    item: ItemIdentity


class ItemSucceeded(EventBase):
    event: Literal["item_succeeded"]
    item: ItemIdentity
    warnings: list[WarningProblem]


class ItemSkipped(EventBase):
    event: Literal["item_skipped"]
    item: ItemIdentity
    reason: str
    warnings: list[WarningProblem]


class ItemFailed(EventBase):
    event: Literal["item_failed"]
    item: ItemIdentity
    error: ErrorProblem


class ItemRunSummary(StrictModel):
    total: Annotated[int, Field(ge=0)]
    succeeded: Annotated[int, Field(ge=0)]
    succeeded_with_warnings: Annotated[int, Field(ge=0)]
    skipped: Annotated[int, Field(ge=0)]
    skipped_with_warnings: Annotated[int, Field(ge=0)]
    failed: Annotated[int, Field(ge=0)]

    @model_validator(mode="after")
    def validate_total(self) -> "ItemRunSummary":
        subtotal = (
            self.succeeded
            + self.succeeded_with_warnings
            + self.skipped
            + self.skipped_with_warnings
            + self.failed
        )
        if subtotal != self.total:
            raise ValueError("item result counts must sum to total")
        return self


class CleanTempSummary(StrictModel):
    deleted_count: Annotated[int, Field(ge=0)]
    skipped_active_count: Annotated[int, Field(ge=0)]
    skipped_uncertain_count: Annotated[int, Field(ge=0)]
    failed_count: Annotated[int, Field(ge=0)]


class CleanTempDetails(StrictModel):
    deleted: list[str]
    skipped_active: list[str]
    skipped_uncertain: list[str]
    errors: list[ErrorProblem]


class ItemRunCompleted(EventBase):
    event: Literal["run_completed"]
    result_kind: Literal["item_summary"]
    summary: ItemRunSummary


class CleanTempRunCompleted(EventBase):
    event: Literal["run_completed"]
    result_kind: Literal["clean_temp_summary"]
    summary: CleanTempSummary
    details: CleanTempDetails


class RunFailed(EventBase):
    event: Literal["run_failed"]
    error: ErrorProblem


RunCompletion = Annotated[
    ItemRunCompleted | CleanTempRunCompleted,
    Field(discriminator="result_kind"),
]
TaskEvent = (
    RunStarted
    | ItemStarted
    | ItemSucceeded
    | ItemSkipped
    | ItemFailed
    | RunCompletion
    | RunFailed
)
