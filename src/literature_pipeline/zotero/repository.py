import base64
import binascii
import json
import re
import sqlite3
from datetime import UTC, datetime
from pathlib import Path, PurePath
from typing import Any, Literal

from pydantic import TypeAdapter, ValidationError

from literature_pipeline.domain.errors import ErrorCode, ErrorProblem, PipelineError
from literature_pipeline.domain.models import AttachmentCandidate, ItemMetadata, ZoteroKey
from literature_pipeline.protocol.events import WireTimestamp
from literature_pipeline.protocol.queries import ListItem, ListItemsResponse
from literature_pipeline.zotero.schema import (
    ATTACHMENTS_SQL,
    COLLECTION_MEMBERSHIPS_SQL,
    COLLECTIONS_SQL,
    GET_ITEM_SQL,
    ITEM_EXISTS_SQL,
    LIST_ITEMS_SQL,
    ZoteroSchemaMapper,
)

_ZOTERO_KEY = TypeAdapter(ZoteroKey)
_WIRE_TIMESTAMP = TypeAdapter(WireTimestamp)
_YEAR = re.compile(r"(?<!\d)(\d{4})(?!\d)")
_ZOTERO_TIMESTAMP_FORMAT = "%Y-%m-%d %H:%M:%S"
_WIRE_TIMESTAMP_FORMAT = "%Y-%m-%dT%H:%M:%SZ"


def _problem(
    code: ErrorCode,
    message: str,
    suggestion: str,
    *,
    retryable: bool,
) -> PipelineError:
    return PipelineError(
        ErrorProblem(
            code=code,
            message=message,
            suggestion=suggestion,
            retryable=retryable,
        )
    )


def encode_cursor(date_modified: str, item_key: str) -> str:
    try:
        _WIRE_TIMESTAMP.validate_python(date_modified)
        _ZOTERO_KEY.validate_python(item_key)
    except ValidationError as exc:
        raise _invalid_cursor(exc) from exc
    payload = json.dumps(
        {
            "cursor_version": 1,
            "date_modified": date_modified,
            "item_key": item_key,
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")


def _invalid_cursor(cause: BaseException | None = None) -> PipelineError:
    del cause
    return _problem(
        ErrorCode.INVALID_CURSOR,
        "Cursor is invalid or incompatible.",
        "Restart pagination without a cursor.",
        retryable=False,
    )


def decode_cursor(value: str) -> tuple[str, str]:
    try:
        if not isinstance(value, str) or not value:
            raise ValueError("cursor must be a non-empty string")
        padded = value + "=" * (-len(value) % 4)
        decoded = base64.b64decode(padded, altchars=b"-_", validate=True)
        payload: Any = json.loads(decoded.decode("utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("cursor payload must be an object")
        if set(payload) != {"cursor_version", "date_modified", "item_key"}:
            raise ValueError("cursor fields differ")
        if type(payload["cursor_version"]) is not int or payload["cursor_version"] != 1:
            raise ValueError("cursor version differs")
        date_modified = payload["date_modified"]
        item_key = payload["item_key"]
        if not isinstance(date_modified, str) or not isinstance(item_key, str):
            raise ValueError("cursor values must be strings")
        _WIRE_TIMESTAMP.validate_python(date_modified)
        _ZOTERO_KEY.validate_python(item_key)
        return date_modified, item_key
    except (
        ValueError,
        TypeError,
        binascii.Error,
        UnicodeDecodeError,
        json.JSONDecodeError,
        ValidationError,
    ) as exc:
        raise _invalid_cursor(exc) from exc


def file_uri(path: PurePath) -> str:
    if not path.is_absolute():
        raise _problem(
            ErrorCode.ZOTERO_DB_UNREADABLE,
            "Zotero database path must be absolute.",
            "Select zotero.sqlite again.",
            retryable=False,
        )
    return path.as_uri()


def open_read_only(database: Path) -> sqlite3.Connection:
    try:
        resolved = database.resolve(strict=True)
    except FileNotFoundError as exc:
        raise _problem(
            ErrorCode.ZOTERO_DB_NOT_FOUND,
            "Zotero database was not found.",
            "Check the configured Zotero database path.",
            retryable=False,
        ) from exc
    except OSError as exc:
        raise _problem(
            ErrorCode.ZOTERO_DB_UNREADABLE,
            "Zotero database cannot be opened read-only.",
            "Check the configured database path and permissions.",
            retryable=True,
        ) from exc

    try:
        connection = sqlite3.connect(f"{file_uri(resolved)}?mode=ro", uri=True)
    except sqlite3.Error as exc:
        raise _problem(
            ErrorCode.ZOTERO_DB_UNREADABLE,
            "Zotero database cannot be opened read-only.",
            "Check the configured database path and permissions.",
            retryable=True,
        ) from exc
    try:
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA query_only = ON")
        connection.execute("PRAGMA busy_timeout = 3000")
        return connection
    except sqlite3.Error as exc:
        connection.close()
        raise _problem(
            ErrorCode.ZOTERO_DB_UNREADABLE,
            "Zotero database cannot be opened read-only.",
            "Check the configured database path and permissions.",
            retryable=True,
        ) from exc


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _parse_zotero_timestamp(value: object) -> datetime:
    if not isinstance(value, str):
        raise ValueError("Zotero dateModified must be text")
    return datetime.strptime(value, _ZOTERO_TIMESTAMP_FORMAT).replace(tzinfo=UTC)


def _cursor_date_to_zotero(value: str) -> str:
    parsed = _WIRE_TIMESTAMP.validate_python(value)
    return parsed.astimezone(UTC).strftime(_ZOTERO_TIMESTAMP_FORMAT)


def _zotero_date_to_wire(value: object) -> str:
    return _parse_zotero_timestamp(value).strftime(_WIRE_TIMESTAMP_FORMAT)


class ZoteroRepository:
    def __init__(
        self, database: Path, *, schema_mapper: ZoteroSchemaMapper | None = None
    ) -> None:
        self.connection = open_read_only(database)
        self._schema_mapper = schema_mapper or ZoteroSchemaMapper()
        try:
            self._validate_schema()
        except Exception:
            self.connection.close()
            raise

    def __enter__(self) -> "ZoteroRepository":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def close(self) -> None:
        self.connection.close()

    def _validate_schema(self) -> None:
        try:
            if self._schema_mapper.missing_requirements(self.connection):
                raise self._unsupported_schema()
        except PipelineError:
            raise
        except sqlite3.Error as exc:
            raise self._unreadable(exc) from exc

    @staticmethod
    def _unsupported_schema() -> PipelineError:
        return _problem(
            ErrorCode.UNSUPPORTED_ZOTERO_SCHEMA,
            "Zotero database schema is not supported.",
            "Update the application or select a supported Zotero database.",
            retryable=False,
        )

    @staticmethod
    def _unreadable(cause: BaseException | None = None) -> PipelineError:
        del cause
        return _problem(
            ErrorCode.ZOTERO_DB_UNREADABLE,
            "Zotero database query failed.",
            "Close other database tools and retry.",
            retryable=True,
        )

    def list_items(
        self,
        *,
        limit: int = 50,
        cursor: str | None = None,
        query: str | None = None,
        collection_key: str | None = None,
        has_convertible_pdf: bool | None = None,
    ) -> ListItemsResponse:
        if type(limit) is not int or not 1 <= limit <= 200:
            raise _problem(
                ErrorCode.INVALID_REQUEST,
                "Limit must be an integer between 1 and 200.",
                "Choose a limit from 1 through 200.",
                retryable=False,
            )
        if query is not None and not isinstance(query, str):
            raise self._invalid_request("Query must be a string.")
        if collection_key is not None:
            try:
                _ZOTERO_KEY.validate_python(collection_key)
            except ValidationError as exc:
                raise self._invalid_request("Collection key is invalid.") from exc
        if has_convertible_pdf is not None and type(has_convertible_pdf) is not bool:
            raise self._invalid_request("Convertible PDF filter must be boolean.")

        if cursor is None:
            cursor_date, cursor_key = None, None
        else:
            cursor_wire_date, cursor_key = decode_cursor(cursor)
            cursor_date = _cursor_date_to_zotero(cursor_wire_date)
        parameters: dict[str, object] = {
            "cursor_date": cursor_date,
            "cursor_key": cursor_key,
            "query_pattern": None if query is None else f"%{_escape_like(query)}%",
            "collection_key": collection_key,
            "convertible_filter": (
                None if has_convertible_pdf is None else int(has_convertible_pdf)
            ),
            "limit_plus_one": limit + 1,
        }
        try:
            rows = self.connection.execute(LIST_ITEMS_SQL, parameters).fetchall()
        except sqlite3.Error as exc:
            raise self._unreadable(exc) from exc

        has_more = len(rows) > limit
        selected_rows = rows[:limit]
        try:
            items = [self._list_item(row) for row in selected_rows]
            next_cursor = None
            if has_more and items:
                next_cursor = encode_cursor(
                    _zotero_date_to_wire(selected_rows[-1]["date_modified"]),
                    str(selected_rows[-1]["item_key"]),
                )
            return ListItemsResponse(protocol_version=1, items=items, next_cursor=next_cursor)
        except (PipelineError, ValidationError, ValueError) as exc:
            raise self._unreadable(exc) from exc

    @staticmethod
    def _invalid_request(message: str) -> PipelineError:
        return _problem(
            ErrorCode.INVALID_REQUEST,
            message,
            "Check the request parameters and retry.",
            retryable=False,
        )

    @staticmethod
    def _list_item(row: sqlite3.Row) -> ListItem:
        creator_value = row["creators"]
        creators = [] if creator_value is None else str(creator_value).split("\x1f")
        item_date = row["item_date"]
        year_match = None if item_date is None else _YEAR.search(str(item_date))
        return ListItem(
            item_key=str(row["item_key"]),
            title=None if row["title"] is None else str(row["title"]),
            creators=creators,
            year=None if year_match is None else year_match.group(1),
            date_modified=_parse_zotero_timestamp(row["date_modified"]),
            has_convertible_pdf=bool(row["has_convertible_pdf"]),
        )

    def get_item(self, item_key: str) -> ItemMetadata:
        self._validate_item_key(item_key)
        try:
            row = self.connection.execute(GET_ITEM_SQL, {"item_key": item_key}).fetchone()
            if row is None:
                raise self._item_not_found()
            collection_keys, collection_paths = self._collection_metadata(int(row["item_id"]))
            creator_value = row["creators"]
            authors = () if creator_value is None else tuple(str(creator_value).split("\x1f"))
            item_date = row["item_date"]
            year_match = None if item_date is None else _YEAR.search(str(item_date))
            publication = None if row["publication"] is None else str(row["publication"]).strip()
            doi = None if row["doi"] is None else str(row["doi"]).strip()
            return ItemMetadata(
                item_key=str(row["item_key"]),
                title="" if row["title"] is None else str(row["title"]),
                authors=authors,
                year=None if year_match is None else year_match.group(1),
                publication=publication or None,
                doi=doi or None,
                collection_keys=collection_keys,
                collection_paths=collection_paths,
            )
        except PipelineError:
            raise
        except (sqlite3.Error, TypeError, ValueError, ValidationError) as exc:
            raise self._unreadable(exc) from exc

    def _collection_metadata(self, item_id: int) -> tuple[tuple[str, ...], tuple[str, ...]]:
        collection_rows = self.connection.execute(COLLECTIONS_SQL).fetchall()
        membership_rows = self.connection.execute(
            COLLECTION_MEMBERSHIPS_SQL, {"item_id": item_id}
        ).fetchall()
        collections: dict[int, tuple[int | None, str, str]] = {}
        for row in collection_rows:
            collection_id = int(row["collectionID"])
            parent_value = row["parentCollectionID"]
            collections[collection_id] = (
                None if parent_value is None else int(parent_value),
                str(row["collectionName"]),
                str(row["key"]),
            )

        memberships = {int(row["collectionID"]) for row in membership_rows}
        entries: list[tuple[str, str]] = []
        for collection_id in memberships:
            current_id: int | None = collection_id
            visited: set[int] = set()
            path_parts: list[str] = []
            collection_key: str | None = None
            while current_id is not None:
                if current_id in visited:
                    raise ValueError("collection ancestry contains a cycle")
                visited.add(current_id)
                node = collections.get(current_id)
                if node is None:
                    raise ValueError("collection ancestry contains an orphan")
                parent_id, name, key = node
                if collection_key is None:
                    collection_key = key
                path_parts.append(name)
                current_id = parent_id
            if collection_key is None:
                raise ValueError("collection membership has no collection key")
            entries.append(("/".join(reversed(path_parts)), collection_key))

        entries.sort(key=lambda entry: (entry[0], entry[1]))
        return (
            tuple(collection_key for _, collection_key in entries),
            tuple(path for path, _ in entries),
        )

    def list_pdf_attachments(self, item_key: str) -> tuple[AttachmentCandidate, ...]:
        self._validate_item_key(item_key)
        try:
            exists = self.connection.execute(ITEM_EXISTS_SQL, {"item_key": item_key}).fetchone()
            if exists is None:
                raise self._item_not_found()
            rows = self.connection.execute(ATTACHMENTS_SQL, {"item_key": item_key}).fetchall()
        except PipelineError:
            raise
        except sqlite3.Error as exc:
            raise self._unreadable(exc) from exc
        try:
            return tuple(self._attachment_candidate(row) for row in rows)
        except (TypeError, ValueError, ValidationError) as exc:
            raise self._unreadable(exc) from exc

    @staticmethod
    def _attachment_candidate(row: sqlite3.Row) -> AttachmentCandidate:
        link_mode = int(row["link_mode"])
        kind: Literal["stored", "linked"] = "stored" if link_mode in (0, 1) else "linked"
        raw_path = None if row["attachment_path"] is None else str(row["attachment_path"])
        filename = None
        if kind == "stored" and raw_path is not None and raw_path.startswith("storage:"):
            filename = raw_path.removeprefix("storage:")
        title = None if row["title"] is None else str(row["title"])
        normalized_title = "" if title is None else title.casefold()
        return AttachmentCandidate(
            parent_item_key=_ZOTERO_KEY.validate_python(str(row["parent_item_key"])),
            attachment_key=_ZOTERO_KEY.validate_python(str(row["attachment_item_key"])),
            title=title,
            content_type=None if row["content_type"] is None else str(row["content_type"]),
            stored_filename=filename,
            attachment_kind=kind,
            is_primary_full_text="full text" in normalized_title,
            accessible=raw_path is not None and bool(raw_path.strip()),
        )

    @classmethod
    def _validate_item_key(cls, item_key: str) -> None:
        try:
            _ZOTERO_KEY.validate_python(item_key)
        except ValidationError as exc:
            raise cls._invalid_request("Item key is invalid.") from exc

    @staticmethod
    def _item_not_found() -> PipelineError:
        return _problem(
            ErrorCode.ITEM_NOT_FOUND,
            "Zotero item was not found.",
            "Refresh the library list and select the item again.",
            retryable=False,
        )
