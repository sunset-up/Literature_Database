import base64
import hashlib
import json
import sqlite3
from pathlib import Path, PurePosixPath, PureWindowsPath

import pytest

from literature_pipeline.domain.errors import ErrorCode, PipelineError
from literature_pipeline.domain.models import AttachmentCandidate, ItemMetadata
from literature_pipeline.zotero.repository import (
    ZoteroRepository,
    decode_cursor,
    encode_cursor,
    file_uri,
)
from tests.fixtures.zotero.build_fixture import build_zotero_db


def _sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def test_repository_opens_database_query_only_without_changing_file(tmp_path) -> None:
    database = build_zotero_db(tmp_path / "zotero.sqlite")
    before = _sha256(database)

    with ZoteroRepository(database) as repository:
        assert repository.connection.execute("PRAGMA query_only").fetchone()[0] == 1
        assert repository.connection.execute("PRAGMA busy_timeout").fetchone()[0] == 3000
        with pytest.raises(sqlite3.OperationalError):
            repository.connection.execute("DELETE FROM items")

    assert _sha256(database) == before


def test_keyset_cursor_orders_equal_timestamps_by_item_key(tmp_path) -> None:
    with ZoteroRepository(build_zotero_db(tmp_path / "zotero.sqlite")) as repository:
        first = repository.list_items(limit=1)
        assert first.next_cursor is not None
        second = repository.list_items(limit=1, cursor=first.next_cursor)

    assert [first.items[0].item_key, second.items[0].item_key] == [
        "ABCD2345",
        "EFGH6789",
    ]
    assert second.next_cursor is None
    assert first.items[0].date_modified.isoformat() == "2026-07-10T10:00:00+00:00"
    assert decode_cursor(first.next_cursor)[0] == "2026-07-10T10:00:00Z"


def test_list_items_maps_metadata_creators_and_stored_convertibility(tmp_path) -> None:
    with ZoteroRepository(build_zotero_db(tmp_path / "zotero.sqlite")) as repository:
        response = repository.list_items(limit=10)

    first, second = response.items
    assert first.title == "A 中文 Study #1"
    assert first.creators == ["Ada Lovelace", "OpenAI Research"]
    assert first.year == "2024"
    assert first.has_convertible_pdf is True
    assert second.has_convertible_pdf is False


def test_list_items_supports_query_collection_and_convertible_filters(tmp_path) -> None:
    with ZoteroRepository(build_zotero_db(tmp_path / "zotero.sqlite")) as repository:
        query = repository.list_items(limit=10, query="中文")
        collection = repository.list_items(limit=10, collection_key="CLL23456")
        child_collection = repository.list_items(limit=10, collection_key="SUBC2345")
        convertible = repository.list_items(limit=10, has_convertible_pdf=True)
        linked_only = repository.list_items(limit=10, has_convertible_pdf=False)

    assert [item.item_key for item in query.items] == ["ABCD2345"]
    assert [item.item_key for item in collection.items] == ["ABCD2345"]
    assert [item.item_key for item in child_collection.items] == ["ABCD2345", "EFGH6789"]
    assert [item.item_key for item in convertible.items] == ["ABCD2345"]
    assert [item.item_key for item in linked_only.items] == ["EFGH6789"]


def test_attachment_query_returns_strict_candidates_without_choosing_default(tmp_path) -> None:
    with ZoteroRepository(build_zotero_db(tmp_path / "zotero.sqlite")) as repository:
        stored = repository.list_pdf_attachments("ABCD2345")
        linked = repository.list_pdf_attachments("EFGH6789")

    assert all(isinstance(candidate, AttachmentCandidate) for candidate in stored + linked)
    assert [candidate.attachment_key for candidate in stored] == ["PDF23456", "PDF23457"]
    assert stored[0].title == "Publisher Full Text"
    assert stored[0].stored_filename == "paper #1?.pdf"
    assert stored[0].attachment_kind == "stored"
    assert stored[0].is_primary_full_text is True
    assert stored[0].accessible is True
    assert linked[0].attachment_kind == "linked"
    assert linked[0].stored_filename is None
    assert linked[0].is_primary_full_text is True
    assert linked[0].accessible is True


@pytest.mark.parametrize(("metadata_path", "expected"), [(None, False), ("", False)])
def test_attachment_accessibility_only_reflects_usable_path_metadata(
    tmp_path, metadata_path, expected
) -> None:
    database = build_zotero_db(tmp_path / "zotero.sqlite")
    connection = sqlite3.connect(database)
    connection.execute("UPDATE itemAttachments SET path = ? WHERE itemID = 3", (metadata_path,))
    connection.commit()
    connection.close()

    with ZoteroRepository(database) as repository:
        candidate = repository.list_pdf_attachments("ABCD2345")[0]

    assert candidate.accessible is expected


def test_nonempty_attachment_path_is_metadata_accessible_without_filesystem_probe(tmp_path) -> None:
    database = build_zotero_db(tmp_path / "zotero.sqlite")
    assert not (tmp_path / "storage" / "PDF23456" / "paper #1?.pdf").exists()
    with ZoteroRepository(database) as repository:
        candidate = repository.list_pdf_attachments("ABCD2345")[0]
    assert candidate.accessible is True


def test_attachment_query_missing_item_maps_to_item_not_found(tmp_path) -> None:
    with (
        ZoteroRepository(build_zotero_db(tmp_path / "zotero.sqlite")) as repository,
        pytest.raises(PipelineError) as exc_info,
    ):
        repository.list_pdf_attachments("MISS2345")
    assert exc_info.value.problem.code == ErrorCode.ITEM_NOT_FOUND


def test_get_item_returns_full_metadata_and_hierarchical_collections(tmp_path) -> None:
    with ZoteroRepository(build_zotero_db(tmp_path / "zotero.sqlite")) as repository:
        first = repository.get_item("ABCD2345")
        second = repository.get_item("EFGH6789")

    assert isinstance(first, ItemMetadata)
    assert first.item_key == "ABCD2345"
    assert first.title == "A 中文 Study #1"
    assert first.authors == ("Ada Lovelace", "OpenAI Research")
    assert first.year == "2024"
    assert first.publication == "Journal: 数据 Science"
    assert first.doi == "10.1234/example.2024.001"
    assert first.collection_keys == ("CLL23456", "SUBC2345")
    assert first.collection_paths == ("Research", "Research/子集合")
    assert second.authors == ()
    assert second.publication is None
    assert second.doi is None
    assert second.collection_keys == ("SUBC2345",)
    assert second.collection_paths == ("Research/子集合",)


def test_get_item_missing_maps_to_item_not_found(tmp_path) -> None:
    with (
        ZoteroRepository(build_zotero_db(tmp_path / "zotero.sqlite")) as repository,
        pytest.raises(PipelineError) as exc_info,
    ):
        repository.get_item("MISS2345")
    assert exc_info.value.problem.code == ErrorCode.ITEM_NOT_FOUND


def test_duplicate_collection_membership_is_deduplicated(tmp_path) -> None:
    database = build_zotero_db(tmp_path / "zotero.sqlite")
    connection = sqlite3.connect(database)
    connection.execute("INSERT INTO collectionItems VALUES (?, ?)", (2, 1))
    connection.commit()
    connection.close()
    with ZoteroRepository(database) as repository:
        metadata = repository.get_item("ABCD2345")
    assert metadata.collection_keys == ("CLL23456", "SUBC2345")
    assert metadata.collection_paths == ("Research", "Research/子集合")


@pytest.mark.parametrize(
    "mutation",
    [
        "UPDATE collections SET parentCollectionID = 999 WHERE collectionID = 2",
        "UPDATE collections SET parentCollectionID = 2 WHERE collectionID = 1",
    ],
)
def test_invalid_collection_ancestry_maps_to_stable_pipeline_error(tmp_path, mutation) -> None:
    database = build_zotero_db(tmp_path / "zotero.sqlite")
    connection = sqlite3.connect(database)
    connection.execute(mutation)
    connection.commit()
    connection.close()
    with ZoteroRepository(database) as repository, pytest.raises(PipelineError) as exc_info:
        repository.get_item("ABCD2345")
    assert exc_info.value.problem.code == ErrorCode.ZOTERO_DB_UNREADABLE


def test_invalid_real_zotero_timestamp_maps_to_stable_pipeline_error(tmp_path) -> None:
    database = build_zotero_db(tmp_path / "zotero.sqlite")
    connection = sqlite3.connect(database)
    connection.execute("UPDATE items SET dateModified = '2026-99-99 99:99:99' WHERE itemID = 1")
    connection.commit()
    connection.close()
    with ZoteroRepository(database) as repository, pytest.raises(PipelineError) as exc_info:
        repository.list_items(limit=10)
    assert exc_info.value.problem.code == ErrorCode.ZOTERO_DB_UNREADABLE


@pytest.mark.parametrize("limit", [0, -1, 201, True, 1.0, "1"])
def test_limit_outside_strict_integer_range_maps_to_invalid_request(tmp_path, limit) -> None:
    with (
        ZoteroRepository(build_zotero_db(tmp_path / "zotero.sqlite")) as repository,
        pytest.raises(PipelineError) as exc_info,
    ):
        repository.list_items(limit=limit)
    assert exc_info.value.problem.code == ErrorCode.INVALID_REQUEST


def test_convertible_filter_rejects_non_boolean_value(tmp_path) -> None:
    with (
        ZoteroRepository(build_zotero_db(tmp_path / "zotero.sqlite")) as repository,
        pytest.raises(PipelineError) as exc_info,
    ):
        repository.list_items(has_convertible_pdf=1)  # type: ignore[arg-type]
    assert exc_info.value.problem.code == ErrorCode.INVALID_REQUEST


def test_cursor_round_trip_is_canonical_and_validates_zotero_key() -> None:
    value = encode_cursor("2026-07-10T10:00:00Z", "ABCD2345")
    raw = base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
    assert raw == (
        b'{"cursor_version":1,"date_modified":"2026-07-10T10:00:00Z",'
        b'"item_key":"ABCD2345"}'
    )
    assert decode_cursor(value) == ("2026-07-10T10:00:00Z", "ABCD2345")


@pytest.mark.parametrize(
    "value",
    [
        "not-base64!",
        base64.urlsafe_b64encode(b"not-json").decode(),
        base64.urlsafe_b64encode(b"[]").decode(),
        base64.urlsafe_b64encode(
            json.dumps(
                {
                    "cursor_version": 2,
                    "date_modified": "2026-01-01T00:00:00Z",
                    "item_key": "ABCD2345",
                }
            ).encode()
        ).decode(),
        base64.urlsafe_b64encode(
            json.dumps(
                {"cursor_version": 1, "date_modified": 123, "item_key": "ABCD2345"}
            ).encode()
        ).decode(),
        base64.urlsafe_b64encode(
            json.dumps(
                {"cursor_version": 1, "date_modified": "2026-01-01T00:00:00Z", "item_key": 123}
            ).encode()
        ).decode(),
        base64.urlsafe_b64encode(
            json.dumps(
                {"cursor_version": 1, "date_modified": "bad", "item_key": "ABCD2345"}
            ).encode()
        ).decode(),
        base64.urlsafe_b64encode(
            json.dumps(
                {
                    "cursor_version": 1,
                    "date_modified": "2026-01-01T00:00:00Z",
                    "item_key": "bad-key",
                }
            ).encode()
        ).decode(),
    ],
)
def test_invalid_cursor_never_stringifies_malformed_values(value) -> None:
    with pytest.raises(PipelineError) as exc_info:
        decode_cursor(value)
    assert exc_info.value.problem.code == ErrorCode.INVALID_CURSOR


def test_cursor_rejects_non_string_input() -> None:
    with pytest.raises(PipelineError) as exc_info:
        decode_cursor(123)  # type: ignore[arg-type]
    assert exc_info.value.problem.code == ErrorCode.INVALID_CURSOR


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        (
            PureWindowsPath("C:/Zotero 数据/db #1?100%.sqlite"),
            "file:///C:/Zotero%20%E6%95%B0%E6%8D%AE/db%20%231%3F100%25.sqlite",
        ),
        (
            PurePosixPath("/tmp/Zotero 数据/db #1?100%.sqlite"),
            "file:///tmp/Zotero%20%E6%95%B0%E6%8D%AE/db%20%231%3F100%25.sqlite",
        ),
    ],
)
def test_file_uri_encodes_cross_platform_pure_paths(path, expected) -> None:
    assert file_uri(path) == expected


def test_file_uri_rejects_relative_path() -> None:
    with pytest.raises(PipelineError) as exc_info:
        file_uri(PurePosixPath("relative/zotero.sqlite"))
    assert exc_info.value.problem.code == ErrorCode.ZOTERO_DB_UNREADABLE


def test_missing_database_maps_to_not_found(tmp_path) -> None:
    with pytest.raises(PipelineError) as exc_info:
        ZoteroRepository(tmp_path / "missing.sqlite")
    assert exc_info.value.problem.code == ErrorCode.ZOTERO_DB_NOT_FOUND


def test_missing_schema_maps_to_unsupported_schema(tmp_path) -> None:
    database = tmp_path / "empty.sqlite"
    sqlite3.connect(database).close()
    with pytest.raises(PipelineError) as exc_info:
        ZoteroRepository(database)
    assert exc_info.value.problem.code == ErrorCode.UNSUPPORTED_ZOTERO_SCHEMA


def test_missing_required_column_maps_to_unsupported_schema(tmp_path) -> None:
    database = build_zotero_db(tmp_path / "zotero.sqlite")
    connection = sqlite3.connect(database)
    connection.execute("ALTER TABLE items DROP COLUMN dateModified")
    connection.close()
    with pytest.raises(PipelineError) as exc_info:
        ZoteroRepository(database)
    assert exc_info.value.problem.code == ErrorCode.UNSUPPORTED_ZOTERO_SCHEMA


def test_invalid_database_values_map_to_stable_pipeline_error(tmp_path) -> None:
    database = build_zotero_db(tmp_path / "zotero.sqlite")
    connection = sqlite3.connect(database)
    connection.execute("UPDATE items SET key = 'bad-key' WHERE itemID = 1")
    connection.commit()
    connection.close()
    with ZoteroRepository(database) as repository, pytest.raises(PipelineError) as exc_info:
        repository.list_items(limit=10)
    assert exc_info.value.problem.code == ErrorCode.ZOTERO_DB_UNREADABLE


def test_invalid_attachment_identity_maps_to_stable_pipeline_error(tmp_path) -> None:
    database = build_zotero_db(tmp_path / "zotero.sqlite")
    connection = sqlite3.connect(database)
    connection.execute("UPDATE items SET key = 'bad-key' WHERE itemID = 3")
    connection.commit()
    connection.close()
    with ZoteroRepository(database) as repository, pytest.raises(PipelineError) as exc_info:
        repository.list_pdf_attachments("ABCD2345")
    assert exc_info.value.problem.code == ErrorCode.ZOTERO_DB_UNREADABLE


def test_sqlite_operational_error_maps_to_stable_pipeline_error(tmp_path) -> None:
    with ZoteroRepository(build_zotero_db(tmp_path / "zotero.sqlite")) as repository:
        repository.connection.close()
        with pytest.raises(PipelineError) as exc_info:
            repository.list_items(limit=10)
    assert exc_info.value.problem.code == ErrorCode.ZOTERO_DB_UNREADABLE
