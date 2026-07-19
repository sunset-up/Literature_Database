from __future__ import annotations

import json
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Literal

from pydantic import field_serializer, field_validator

from literature_pipeline.domain.base import StrictModel
from literature_pipeline.domain.errors import ErrorCode, ErrorProblem, PipelineError
from literature_pipeline.domain.models import SelectionReason, SourceSnapshot, ZoteroKey


def _invalid_manifest() -> PipelineError:
    return PipelineError(
        ErrorProblem(
            code=ErrorCode.MARKER_OUTPUT_INVALID,
            message="Manifest is invalid.",
            suggestion="Regenerate the generated output.",
            retryable=False,
        )
    )


def _sha256(value: str) -> str:
    normalized = value.lower()
    if len(normalized) != 64 or any(
        character not in "0123456789abcdef" for character in normalized
    ):
        raise ValueError("expected SHA-256 digest")
    return normalized


class CollectionEntry(StrictModel):
    collection_key: ZoteroKey
    path: tuple[str, ...]


class ManifestItem(StrictModel):
    item_key: ZoteroKey
    attachment_item_key: ZoteroKey
    selection_reason: SelectionReason


class ManifestMetadata(StrictModel):
    fingerprint: str
    collections: tuple[CollectionEntry, ...]

    _validate_fingerprint = field_validator("fingerprint")(_sha256)


class ConverterManifest(StrictModel):
    engine: str
    package_version: str
    model_id: str
    model_revision: str
    config_hash: str
    markdown_normalizer_version: int
    asset_normalizer_version: int
    frontmatter_schema_version: int
    output_schema_version: int
    external_image_policy: Literal["reject", "allow_with_warning"]
    fingerprint_sha256: str

    _validate_config_hash = field_validator("config_hash")(_sha256)
    _validate_fingerprint = field_validator("fingerprint_sha256")(_sha256)


class ManifestOutputs(StrictModel):
    article_sha256: str
    body_sha256: str
    asset_count: int

    _validate_article_hash = field_validator("article_sha256")(_sha256)
    _validate_body_hash = field_validator("body_sha256")(_sha256)

    @field_validator("asset_count")
    @classmethod
    def validate_asset_count(cls, value: int) -> int:
        if value < 0:
            raise ValueError("asset_count must be non-negative")
        return value


class Manifest(StrictModel):
    schema_version: Literal[1]
    pipeline_version: str
    item: ManifestItem
    source: SourceSnapshot
    metadata: ManifestMetadata
    converter: ConverterManifest
    outputs: ManifestOutputs
    status: Literal["success"]
    converted_at: datetime
    metadata_refreshed_at: datetime | None = None

    @field_validator("converted_at", "metadata_refreshed_at")
    @classmethod
    def validate_timestamp(cls, value: datetime | None) -> datetime | None:
        if value is not None and (value.tzinfo is None or value.utcoffset() is None):
            raise ValueError("manifest timestamps must be timezone-aware")
        if value is None:
            return None
        return value.astimezone(UTC).replace(microsecond=0)

    @field_serializer("converted_at", "metadata_refreshed_at")
    def serialize_timestamp(self, value: datetime | None) -> str | None:
        if value is None:
            return None
        normalized = value.astimezone(UTC).replace(microsecond=0)
        return normalized.isoformat().replace("+00:00", "Z")


class LegacyManifestV0(StrictModel):
    schema_version: Literal[0]
    pipeline_version: str
    item: ManifestItem
    source: SourceSnapshot
    metadata: ManifestMetadata
    converter: ConverterManifest
    outputs: ManifestOutputs
    status: Literal["success"]
    converted_at: datetime
    metadata_refreshed_at: datetime | None = None

    @field_validator("converted_at", "metadata_refreshed_at")
    @classmethod
    def validate_timestamp(cls, value: datetime | None) -> datetime | None:
        if value is not None and (value.tzinfo is None or value.utcoffset() is None):
            raise ValueError("legacy manifest timestamps must be timezone-aware")
        return None if value is None else value.astimezone(UTC).replace(microsecond=0)

    def migrate(self) -> Manifest:
        payload = self.model_dump(mode="python")
        payload["schema_version"] = 1
        return Manifest.model_validate(payload)


class IncrementalDecision(StrEnum):
    FULL_CONVERSION = "full_conversion"
    METADATA_REFRESH = "metadata_refresh"
    SKIP = "skip"
    REPORT_ONLY = "report_only"


def decide_incremental(
    *,
    manifest: Manifest,
    attachment_item_key: str,
    source_sha256: str,
    converter_fingerprint: str,
    metadata_fingerprint: str,
    article_valid: bool,
    body_valid: bool,
    resources_valid: bool,
    force: bool = False,
    report_only: bool = False,
) -> IncrementalDecision:
    output_valid = article_valid and body_valid and resources_valid
    if report_only:
        return IncrementalDecision.REPORT_ONLY
    if force or not output_valid:
        return IncrementalDecision.FULL_CONVERSION
    if (
        attachment_item_key != manifest.item.attachment_item_key
        or source_sha256 != manifest.source.sha256
        or converter_fingerprint != manifest.converter.fingerprint_sha256
    ):
        return IncrementalDecision.FULL_CONVERSION
    if metadata_fingerprint != manifest.metadata.fingerprint:
        return IncrementalDecision.METADATA_REFRESH
    return IncrementalDecision.SKIP


class ManifestStore:
    def load(self, generated_dir: Path) -> Manifest:
        try:
            raw = (generated_dir / "manifest.json").read_bytes()
            return Manifest.model_validate_json(raw)
        except PipelineError:
            raise
        except (OSError, UnicodeError, ValueError) as exc:
            raise _invalid_manifest() from exc

    def serialize(self, manifest: Manifest) -> bytes:
        try:
            self.validate_manifest(manifest)
            payload = manifest.model_dump(mode="json", exclude_none=True)
            return (json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode(
                "utf-8"
            )
        except PipelineError:
            raise
        except (UnicodeError, TypeError, ValueError) as exc:
            raise _invalid_manifest() from exc

    def validate_manifest(self, manifest: Manifest) -> None:
        try:
            Manifest.model_validate_json(manifest.model_dump_json())
        except ValueError as exc:
            raise _invalid_manifest() from exc
