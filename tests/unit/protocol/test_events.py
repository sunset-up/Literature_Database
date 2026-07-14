import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from pydantic import TypeAdapter, ValidationError

from literature_pipeline.protocol.events import RunStarted, TaskEvent

EXAMPLES = Path(__file__).parents[3] / "docs" / "protocol-v1-examples"


@pytest.mark.parametrize(
    "filename", ["item-task.jsonl", "clean-temp-task.jsonl", "task-unexpected-failure.jsonl"]
)
def test_canonical_event_streams_parse_and_reserialize(filename: str) -> None:
    adapter = TypeAdapter(TaskEvent)
    lines = (EXAMPLES / filename).read_text(encoding="utf-8").splitlines()
    parsed = [adapter.validate_json(line) for line in lines]
    assert [event.sequence for event in parsed] == list(range(1, len(parsed) + 1))
    assert len({event.run_id for event in parsed}) == 1
    assert adapter.dump_python(parsed[-1], mode="json")["event"] in {"run_completed", "run_failed"}

    active_item: str | None = None
    terminal = False
    for index, event in enumerate(parsed):
        assert not terminal
        if event.event == "run_started":
            assert index == 0
        elif event.event == "item_started":
            assert active_item is None
            active_item = event.item.item_key
        elif event.event in {"item_succeeded", "item_skipped", "item_failed"}:
            assert active_item == event.item.item_key
            active_item = None
        elif event.event == "run_completed":
            assert active_item is None
            terminal = True
        elif event.event == "run_failed":
            terminal = True
    assert terminal


@pytest.mark.parametrize(
    "timestamp",
    [
        "2026-02-29T00:00:00Z",
        "2026-01-01T24:00:00Z",
        "2026-01-01T00:00:00.1Z",
        "2026-01-01T08:00:00+08:00",
    ],
)
def test_wire_timestamp_rejects_invalid_wire_strings(timestamp: str) -> None:
    with pytest.raises(ValidationError):
        RunStarted(
            protocol_version=1,
            run_id="run",
            sequence=1,
            event="run_started",
            timestamp=timestamp,
        )


def test_wire_timestamp_rejects_naive_and_normalizes_aware_datetime() -> None:
    with pytest.raises(ValidationError):
        RunStarted(
            protocol_version=1,
            run_id="run",
            sequence=1,
            event="run_started",
            timestamp=datetime(2026, 1, 1),
        )
    event = RunStarted(
        protocol_version=1,
        run_id="run",
        sequence=1,
        event="run_started",
        timestamp=datetime(2026, 1, 1, 8, tzinfo=timezone(timedelta(hours=8))),
    )
    assert json.loads(event.model_dump_json())["timestamp"] == "2026-01-01T00:00:00Z"


def test_events_reject_extra_fields_and_nonpositive_sequence() -> None:
    with pytest.raises(ValidationError):
        RunStarted(
            protocol_version=1,
            run_id="run",
            sequence=0,
            event="run_started",
            timestamp="2026-01-01T00:00:00Z",
        )
    with pytest.raises(ValidationError):
        RunStarted(
            protocol_version=1,
            run_id="run",
            sequence=1,
            event="run_started",
            timestamp="2026-01-01T00:00:00Z",
            extra=True,
        )


@pytest.mark.parametrize("missing", ["protocol_version", "event"])
def test_event_common_wire_fields_are_required(missing: str) -> None:
    payload = {
        "protocol_version": 1,
        "run_id": "run",
        "sequence": 1,
        "event": "run_started",
        "timestamp": "2026-01-01T00:00:00Z",
    }
    del payload[missing]
    with pytest.raises(ValidationError):
        RunStarted.model_validate(payload)
