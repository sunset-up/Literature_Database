from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import yaml  # type: ignore[import-untyped]

from literature_pipeline.domain.errors import ErrorCode, ErrorProblem, PipelineError
from literature_pipeline.domain.models import ItemMetadata


@dataclass(frozen=True)
class ArticleParts:
    frontmatter: dict[str, object]
    body: bytes


@dataclass(frozen=True)
class FrontmatterSourceField:
    source_name: str
    output_name: str
    normalize: Callable[[Any], Any]


def _identity(value: Any) -> Any:
    return value


def _authors(value: Any) -> list[object]:
    return list(value)


def _sorted_list(value: Any) -> list[object]:
    return sorted(value)


def _doi(value: Any) -> Any:
    return value.strip() if isinstance(value, str) else value


FRONTMATTER_SOURCE_FIELDS: tuple[FrontmatterSourceField, ...] = (
    FrontmatterSourceField("title", "title", _identity),
    FrontmatterSourceField("authors", "authors", _authors),
    FrontmatterSourceField("year", "year", _identity),
    FrontmatterSourceField("publication", "publication", _identity),
    FrontmatterSourceField("doi", "doi", _doi),
    FrontmatterSourceField("collection_keys", "zotero_collection_keys", _sorted_list),
    FrontmatterSourceField("collection_paths", "zotero_collections", _sorted_list),
)


def _problem() -> PipelineError:
    return PipelineError(
        ErrorProblem(
            code=ErrorCode.FRONTMATTER_PARSE_FAILED,
            message="Article frontmatter is invalid.",
            suggestion="Regenerate the article or repair its YAML frontmatter.",
            retryable=False,
        )
    )


def _wire_timestamp(value: datetime) -> str:
    if value.tzinfo is None or value.utcoffset() is None:
        raise _problem()
    utc = value.astimezone(UTC).replace(microsecond=0)
    return utc.isoformat().replace("+00:00", "Z")


def metadata_fingerprint_payload(metadata: ItemMetadata) -> dict[str, object]:
    payload: dict[str, object] = {}
    for spec in FRONTMATTER_SOURCE_FIELDS:
        value = spec.normalize(getattr(metadata, spec.source_name))
        if value is not None:
            payload[spec.output_name] = value
    return payload


def metadata_fingerprint(metadata: ItemMetadata) -> str:
    canonical = json.dumps(
        metadata_fingerprint_payload(metadata),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def build_frontmatter(
    metadata: ItemMetadata,
    *,
    attachment_key: str,
    source_sha256: str,
    converted_at: datetime,
    metadata_refreshed_at: datetime | None = None,
) -> dict[str, object]:
    source = metadata_fingerprint_payload(metadata)
    fields: dict[str, object] = {}
    for name in ("title", "authors", "year", "publication", "doi"):
        if name in source:
            fields[name] = source[name]
    fields["zotero_item_key"] = metadata.item_key
    fields["zotero_attachment_key"] = attachment_key
    fields["zotero_uri"] = f"zotero://select/library/items/{metadata.item_key}"
    fields["source_sha256"] = source_sha256
    for name in ("zotero_collection_keys", "zotero_collections"):
        if name in source:
            fields[name] = source[name]
    fields["converted_at"] = _wire_timestamp(converted_at)
    if metadata_refreshed_at is not None:
        fields["metadata_refreshed_at"] = _wire_timestamp(metadata_refreshed_at)
    return fields


def serialize_frontmatter(fields: Mapping[str, object]) -> bytes:
    try:
        yaml_text = str(
            yaml.safe_dump(
                dict(fields),
                sort_keys=False,
                allow_unicode=True,
                default_flow_style=False,
            )
        ).replace("\r\n", "\n").replace("\r", "\n")
        yaml_text = yaml_text.rstrip("\n") + "\n"
        return ("---\n" + yaml_text + "---\n").encode("utf-8")
    except (UnicodeError, yaml.YAMLError, TypeError, ValueError) as exc:
        raise _problem() from exc


def split_article(article: bytes) -> ArticleParts:
    try:
        normalized = (
            article.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n").encode("utf-8")
        )
        if not normalized.startswith(b"---\n"):
            raise ValueError("missing opening delimiter")
        closing = normalized.find(b"\n---\n", 4)
        if closing < 0:
            raise ValueError("missing closing delimiter")
        loaded: Any = yaml.safe_load(normalized[4:closing].decode("utf-8"))
        if not isinstance(loaded, dict):
            raise ValueError("frontmatter must be a mapping")
        remainder = normalized[closing + len(b"\n---\n") :]
        if not remainder.startswith(b"\n"):
            raise ValueError("missing article body separator")
        body = remainder[1:]
        return ArticleParts(frontmatter=dict(loaded), body=body)
    except PipelineError:
        raise
    except (UnicodeError, yaml.YAMLError, TypeError, ValueError) as exc:
        raise _problem() from exc


def replace_frontmatter(article: bytes, fields: Mapping[str, object]) -> bytes:
    parts = split_article(article)
    return serialize_frontmatter(fields) + b"\n" + parts.body
