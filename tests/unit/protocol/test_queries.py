import json
from pathlib import Path

import pytest
from pydantic import TypeAdapter, ValidationError

from literature_pipeline.protocol.events import TaskEvent
from literature_pipeline.protocol.queries import (
    BatchRequest,
    DoctorResponse,
    InspectItemResponse,
    ListItemsResponse,
    QueryErrorResponse,
)

EXAMPLES = Path(__file__).parents[3] / "docs" / "protocol-v1-examples"


@pytest.mark.parametrize(
    ("filename", "model"),
    [
        ("batch-request.json", BatchRequest),
        ("doctor-check-failed.json", DoctorResponse),
        ("inspect-item-success.json", InspectItemResponse),
        ("list-items-success.json", ListItemsResponse),
        ("query-error.json", QueryErrorResponse),
    ],
)
def test_canonical_query_examples_parse(filename: str, model: type[object]) -> None:
    parser = TypeAdapter(model)
    parser.validate_json((EXAMPLES / filename).read_text(encoding="utf-8"))


def test_query_models_reject_extra_missing_and_wrong_nullable_fields() -> None:
    payload = json.loads((EXAMPLES / "list-items-success.json").read_text(encoding="utf-8"))
    payload["extra"] = True
    with pytest.raises(ValidationError):
        ListItemsResponse.model_validate(payload)
    del payload["extra"]
    del payload["next_cursor"]
    with pytest.raises(ValidationError):
        ListItemsResponse.model_validate(payload)
    payload["next_cursor"] = 3
    with pytest.raises(ValidationError):
        ListItemsResponse.model_validate(payload)


@pytest.mark.parametrize(
    ("ok", "checks"),
    [
        (False, []),
        (
            True,
            [
                {
                    "name": "x",
                    "ok": False,
                    "code": None,
                    "message": "m",
                    "suggestion": None,
                }
            ],
        ),
    ],
)
def test_doctor_ok_matches_all_checks(ok: bool, checks: list[dict[str, object]]) -> None:
    with pytest.raises(ValidationError):
        DoctorResponse(protocol_version=1, ok=ok, checks=checks)


def test_query_error_is_not_a_task_event() -> None:
    raw = (EXAMPLES / "query-error.json").read_text(encoding="utf-8")
    QueryErrorResponse.model_validate_json(raw)
    with pytest.raises(ValidationError):
        TypeAdapter(TaskEvent).validate_json(raw)
