from __future__ import annotations

from pathlib import Path

import pytest

from literature_pipeline.domain.errors import WarningCode
from literature_pipeline.locking.write_lock import SimpleWriteLock
from literature_pipeline.vault._directory_handle import ParentDirectoryHandle
from literature_pipeline.vault.notes import (
    initialize_notes_after_commit,
    initialize_notes_explicitly,
)


@pytest.fixture
def notes_case(tmp_path: Path):
    vault = tmp_path / "vault"
    vault.mkdir()
    item = vault / "_items" / "ABCD2345"
    item.mkdir(parents=True)
    lock = SimpleWriteLock(tmp_path / "state").acquire(vault, "r1", "convert")
    return item, lock


def test_first_successful_conversion_creates_notes_once(notes_case) -> None:
    item, lock = notes_case

    result = initialize_notes_after_commit(
        item,
        "ABCD2345",
        lock,
        full_conversion_committed=True,
        had_historical_success_manifest=False,
    )

    assert result.created is True
    assert result.warnings == ()
    assert (item / "notes.md").read_bytes() == (
        "---\nzotero_item_key: ABCD2345\n---\n\n# \u6211\u7684\u7b14\u8bb0\n".encode()
    )


def test_notes_creation_failure_is_only_a_post_commit_warning(
    notes_case, monkeypatch: pytest.MonkeyPatch
) -> None:
    item, lock = notes_case
    (item / "generated").mkdir()
    (item / "generated" / "committed").write_bytes(b"stable")

    def fail_create(*_args: object, **_kwargs: object) -> None:
        raise OSError("read only")

    monkeypatch.setattr(ParentDirectoryHandle, "atomic_replace_bytes", fail_create)
    result = initialize_notes_after_commit(
        item,
        "ABCD2345",
        lock,
        full_conversion_committed=True,
        had_historical_success_manifest=False,
    )

    assert result.created is False
    assert [warning.code for warning in result.warnings] == [
        WarningCode.NOTES_INITIALIZATION_FAILED
    ]
    assert (item / "generated" / "committed").read_bytes() == b"stable"


def test_lock_replacement_immediately_before_publish_prevents_notes_creation(
    notes_case, monkeypatch: pytest.MonkeyPatch
) -> None:
    item, lock = notes_case
    original = ParentDirectoryHandle.atomic_replace_bytes

    def replace_lock_before_publish(
        handle: ParentDirectoryHandle,
        name: str,
        payload: bytes,
        *,
        replace: bool = True,
        pre_publish=None,
    ) -> None:
        assert name == "notes.md"

        def race() -> None:
            lock.lock_path.unlink()
            lock.lock_path.write_bytes(b"{}")
            assert pre_publish is not None
            pre_publish()

        original(
            handle,
            name,
            payload,
            replace=replace,
            pre_publish=race,
        )

    monkeypatch.setattr(
        ParentDirectoryHandle, "atomic_replace_bytes", replace_lock_before_publish
    )

    result = initialize_notes_after_commit(
        item,
        "ABCD2345",
        lock,
        full_conversion_committed=True,
        had_historical_success_manifest=False,
    )

    assert result.created is False
    assert [warning.code for warning in result.warnings] == [
        WarningCode.NOTES_INITIALIZATION_FAILED
    ]
    assert not (item / "notes.md").exists()
    assert not any(path.name.startswith(".notes.md.") for path in item.iterdir())


def test_force_conversion_never_overwrites_user_edited_notes(notes_case) -> None:
    item, lock = notes_case
    (item / "notes.md").write_text("\u7528\u6237\u5185\u5bb9", encoding="utf-8")

    result = initialize_notes_after_commit(
        item,
        "ABCD2345",
        lock,
        full_conversion_committed=True,
        had_historical_success_manifest=True,
    )

    assert result.created is False
    assert result.warnings == ()
    assert (item / "notes.md").read_text(encoding="utf-8") == "\u7528\u6237\u5185\u5bb9"


@pytest.mark.parametrize(
    ("full_conversion_committed", "had_historical_success_manifest"),
    [
        (True, True),  # ordinary conversion after a deleted historical notes file
        (False, True),  # metadata refresh does not call the ownership initializer
        (True, True),  # force conversion has the same historical-success guard
    ],
    ids=["ordinary-conversion", "metadata-refresh", "force-conversion"],
)
def test_deleted_notes_are_not_recreated_by_automatic_flows(
    notes_case,
    full_conversion_committed: bool,
    had_historical_success_manifest: bool,
) -> None:
    item, lock = notes_case

    result = initialize_notes_after_commit(
        item,
        "ABCD2345",
        lock,
        full_conversion_committed=full_conversion_committed,
        had_historical_success_manifest=had_historical_success_manifest,
    )

    assert result.created is False
    assert result.warnings == ()
    assert not (item / "notes.md").exists()


def test_init_notes_explicitly_recreates_deleted_notes(notes_case) -> None:
    item, lock = notes_case

    result = initialize_notes_explicitly(item, "ABCD2345", lock)

    assert result.created is True
    assert result.warnings == ()
    assert (item / "notes.md").is_file()


def test_init_notes_explicitly_never_overwrites_existing_notes(notes_case) -> None:
    item, lock = notes_case
    (item / "notes.md").write_bytes(b"owned-by-user")

    result = initialize_notes_explicitly(item, "ABCD2345", lock)

    assert result.created is False
    assert result.warnings == ()
    assert (item / "notes.md").read_bytes() == b"owned-by-user"
