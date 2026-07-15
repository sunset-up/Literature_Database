from enum import StrEnum
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field, StringConstraints, field_validator

from literature_pipeline.domain.base import StrictModel as StrictModel
from literature_pipeline.domain.errors import WarningProblem

ZoteroKey = Annotated[
    str,
    StringConstraints(pattern=r"^[23456789ABCDEFGHIJKLMNPQRSTUVWXYZ]{8}$"),
]

SelectionReason = Literal[
    "preferred_full_text_pdf",
    "only_stored_pdf",
    "deterministic_pdf_ranking",
    "explicit_attachment_override",
]


class AttachmentCandidate(StrictModel):
    """Zotero attachment metadata; accessible only means usable path metadata exists.

    Filesystem existence, real-path containment, and readability are deliberately
    validated later by the attachment resolver.
    """

    parent_item_key: ZoteroKey
    attachment_key: ZoteroKey
    title: str | None
    content_type: str | None
    stored_filename: str | None
    attachment_kind: Literal["stored", "linked"]
    is_primary_full_text: bool
    accessible: bool


class SourceFileIdentity(StrictModel):
    """Identity captured from the same open handle used to validate PDF magic."""

    device: int
    inode: int
    size: Annotated[int, Field(ge=0)]
    mtime_ns: Annotated[int, Field(ge=0)]


class SelectedAttachment(AttachmentCandidate):
    """A validated path whose identity must be rechecked by source snapshotting."""

    source_path: Path
    source_identity: SourceFileIdentity
    selection_reason: SelectionReason


class ResolvedAttachment(StrictModel):
    attachment: SelectedAttachment
    warnings: tuple[WarningProblem, ...]


class ItemMetadata(StrictModel):
    item_key: ZoteroKey
    title: str
    authors: tuple[str, ...]
    year: str | None
    publication: str | None
    doi: str | None
    collection_keys: tuple[ZoteroKey, ...]
    collection_paths: tuple[str, ...]


class SourceSnapshot(StrictModel):
    size: Annotated[int, Field(ge=0)]
    mtime_ns: Annotated[int, Field(ge=0)]
    sha256: str

    @field_validator("sha256")
    @classmethod
    def validate_sha256(cls, value: str) -> str:
        normalized = value.lower()
        if len(normalized) != 64 or any(
            character not in "0123456789abcdef" for character in normalized
        ):
            raise ValueError("sha256 must contain exactly 64 hexadecimal characters")
        return normalized


class ModelRoot(StrictModel):
    root_id: str
    path: Path

    @field_validator("root_id")
    @classmethod
    def validate_root_id(cls, value: str) -> str:
        if not value or value.strip() != value:
            raise ValueError("root_id must be a non-empty stable identifier")
        return value


class ExternalImagePolicy(StrEnum):
    REJECT = "reject"
    ALLOW_WITH_WARNING = "allow_with_warning"


class MarkerAsset(StrictModel):
    original_name: str
    content: bytes
    source_index: Annotated[int, Field(ge=0)]


class MarkerResult(StrictModel):
    markdown: str
    metadata: dict[str, object]
    images: tuple[MarkerAsset, ...]


class MarkerRuntimeDescriptor(StrictModel):
    package_version: str
    model_id: str
    model_roots: tuple[ModelRoot, ...]
    effective_options: dict[str, object]


class ConverterIdentity(StrictModel):
    engine: Literal["marker"]
    package_version: str
    model_id: str
    model_revision: str
    config_hash: str
    markdown_normalizer_version: Literal[1]
    asset_normalizer_version: Literal[1]
    frontmatter_schema_version: Literal[1]
    output_schema_version: Literal[1]
    external_image_policy: ExternalImagePolicy
    fingerprint_sha256: str

    @field_validator("config_hash", "fingerprint_sha256")
    @classmethod
    def validate_digest(cls, value: str) -> str:
        normalized = value.lower()
        if len(normalized) != 64 or any(
            character not in "0123456789abcdef" for character in normalized
        ):
            raise ValueError("expected SHA-256 digest")
        return normalized
