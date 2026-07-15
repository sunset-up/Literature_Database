from __future__ import annotations

import hashlib
from datetime import datetime

from literature_pipeline import __version__
from literature_pipeline.conversion.markdown import MarkerMarkdownNormalizer
from literature_pipeline.domain.base import StrictModel
from literature_pipeline.domain.errors import ErrorCode, ErrorProblem, PipelineError, WarningProblem
from literature_pipeline.domain.models import (
    ConverterIdentity,
    ItemMetadata,
    MarkerAsset,
    MarkerResult,
    SelectedAttachment,
    SourceSnapshot,
)
from literature_pipeline.vault.frontmatter import (
    build_frontmatter,
    metadata_fingerprint,
    serialize_frontmatter,
)
from literature_pipeline.vault.manifest import (
    CollectionEntry,
    ConverterManifest,
    Manifest,
    ManifestItem,
    ManifestMetadata,
    ManifestOutputs,
)


def sha256_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


class PreparedOutput(StrictModel):
    article_bytes: bytes
    assets: tuple[MarkerAsset, ...]
    manifest: Manifest
    warnings: tuple[WarningProblem, ...]


class OutputBuilder:
    def __init__(self, markdown: MarkerMarkdownNormalizer) -> None:
        self._markdown = markdown

    def prepare(
        self,
        marker_result: MarkerResult,
        metadata: ItemMetadata,
        attachment: SelectedAttachment,
        identity: ConverterIdentity,
        source: SourceSnapshot,
        converted_at: datetime,
    ) -> PreparedOutput:
        if attachment.parent_item_key != metadata.item_key:
            raise PipelineError(
                ErrorProblem(
                    code=ErrorCode.INVALID_REQUEST,
                    message="Attachment ownership does not match item metadata.",
                    suggestion="Resolve an attachment belonging to the requested Zotero item.",
                    retryable=False,
                )
            )
        normalized = self._markdown.normalize(marker_result.markdown, marker_result.images)
        frontmatter = build_frontmatter(
            metadata,
            attachment_key=attachment.attachment_key,
            source_sha256=source.sha256,
            converted_at=converted_at,
        )
        article_bytes = serialize_frontmatter(frontmatter) + b"\n" + normalized.body_bytes
        manifest = Manifest(
            schema_version=1,
            pipeline_version=__version__,
            item=ManifestItem(
                item_key=metadata.item_key,
                attachment_item_key=attachment.attachment_key,
                selection_reason=attachment.selection_reason,
            ),
            source=source,
            metadata=ManifestMetadata(
                fingerprint=metadata_fingerprint(metadata),
                collections=tuple(
                    CollectionEntry(
                        collection_key=key,
                        path=tuple(part for part in path.split("/") if part),
                    )
                    for key, path in sorted(
                        zip(metadata.collection_keys, metadata.collection_paths, strict=True)
                    )
                ),
            ),
            converter=ConverterManifest.model_validate(identity.model_dump(mode="json")),
            outputs=ManifestOutputs(
                article_sha256=sha256_bytes(article_bytes),
                body_sha256=sha256_bytes(normalized.body_bytes),
                asset_count=len(normalized.assets),
            ),
            status="success",
            converted_at=converted_at,
        )
        return PreparedOutput(
            article_bytes=article_bytes,
            assets=normalized.assets,
            manifest=manifest,
            warnings=normalized.warnings,
        )
