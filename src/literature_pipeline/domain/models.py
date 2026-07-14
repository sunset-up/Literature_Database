from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


ZoteroKey = Annotated[
    str,
    StringConstraints(pattern=r"^[23456789ABCDEFGHIJKLMNPQRSTUVWXYZ]{8}$"),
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
