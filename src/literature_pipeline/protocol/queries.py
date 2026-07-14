from typing import Literal

from pydantic import model_validator

from literature_pipeline.domain.errors import ErrorCode, ErrorProblem
from literature_pipeline.domain.models import StrictModel, ZoteroKey
from literature_pipeline.protocol.events import WireTimestamp


class ListItem(StrictModel):
    item_key: ZoteroKey
    title: str | None
    creators: list[str]
    year: str | None
    date_modified: WireTimestamp
    has_convertible_pdf: bool


class ListItemsResponse(StrictModel):
    protocol_version: Literal[1]
    items: list[ListItem]
    next_cursor: str | None


class PdfCandidate(StrictModel):
    attachment_item_key: ZoteroKey
    title: str | None
    filename: str | None
    attachment_kind: Literal["stored", "linked"]
    selected_by_default: bool
    selection_reason: str | None

    @model_validator(mode="after")
    def linked_is_never_selected(self) -> "PdfCandidate":
        if self.attachment_kind == "linked" and self.selected_by_default:
            raise ValueError("linked attachment cannot be selected by default")
        return self


class InspectItemResponse(StrictModel):
    protocol_version: Literal[1]
    item_key: ZoteroKey
    pdf_candidates: list[PdfCandidate]


class DoctorCheck(StrictModel):
    name: str
    ok: bool
    code: ErrorCode | None
    message: str
    suggestion: str | None


class DoctorResponse(StrictModel):
    protocol_version: Literal[1]
    ok: bool
    checks: list[DoctorCheck]

    @model_validator(mode="after")
    def ok_matches_checks(self) -> "DoctorResponse":
        if self.ok != all(check.ok for check in self.checks):
            raise ValueError("doctor ok must match all checks")
        return self


class QueryErrorResponse(StrictModel):
    protocol_version: Literal[1]
    error: ErrorProblem


class BatchRequestItem(StrictModel):
    item_key: ZoteroKey
    attachment_key: ZoteroKey | None = None


class BatchRequest(StrictModel):
    schema_version: Literal[1]
    items: list[BatchRequestItem]
