from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from pathlib import Path

from literature_pipeline.conversion.output_builder import PreparedOutput
from literature_pipeline.domain.errors import ErrorCode, ErrorProblem, PipelineError
from literature_pipeline.domain.models import ItemMetadata, MarkerAsset, SourceSnapshot
from literature_pipeline.vault._directory_handle import ParentDirectoryHandle
from literature_pipeline.vault.frontmatter import (
    build_frontmatter,
    metadata_fingerprint,
    serialize_frontmatter,
    split_article,
)
from literature_pipeline.vault.manifest import CollectionEntry, Manifest, ManifestStore


def _body_changed() -> PipelineError:
    return PipelineError(
        ErrorProblem(
            code=ErrorCode.METADATA_REFRESH_BODY_CHANGED,
            message="Metadata refresh would authenticate a changed article body.",
            suggestion="Run a full conversion or restore the generated article.",
            retryable=False,
        )
    )


def _invalid_generated(message: str) -> PipelineError:
    return PipelineError(
        ErrorProblem(
            code=ErrorCode.MARKER_OUTPUT_INVALID,
            message=message,
            suggestion="Run a full conversion for this item.",
            retryable=False,
        )
    )


def _ownership_mismatch() -> PipelineError:
    return PipelineError(
        ErrorProblem(
            code=ErrorCode.INVALID_REQUEST,
            message="Metadata ownership does not match the generated item.",
            suggestion="Refresh metadata for the generated Zotero item key.",
            retryable=False,
        )
    )


class MetadataSynchronizer:
    def __init__(self, manifests: ManifestStore | None = None) -> None:
        self._manifests = manifests or ManifestStore()

    def prepare(
        self,
        generated_dir: Path,
        metadata: ItemMetadata,
        source: SourceSnapshot,
        refreshed_at: datetime,
    ) -> PreparedOutput:
        try:
            with ParentDirectoryHandle.open(generated_dir) as root_handle:
                root_handle.verify_path(generated_dir)
                manifest_bytes = root_handle.read_bytes("manifest.json")
                root_handle.verify_path(generated_dir)
                manifest = self._parse_canonical_manifest(manifest_bytes)
                article = root_handle.read_bytes("article.md")
                root_handle.verify_path(generated_dir)
                assets_path = generated_dir / "assets"
                with root_handle.open_child("assets") as assets_handle:
                    assets_handle.verify_path(assets_path)
                    names = assets_handle.list_names()
                    assets_handle.verify_path(assets_path)
                    assets = tuple(
                        MarkerAsset(
                            original_name=name,
                            content=assets_handle.read_bytes(name),
                            source_index=index,
                        )
                        for index, name in enumerate(names)
                    )
                    assets_handle.verify_path(assets_path)
                root_handle.verify_path(generated_dir)
        except PipelineError:
            raise
        except (OSError, RuntimeError, UnicodeError, ValueError) as exc:
            raise _invalid_generated("Generated output is unavailable or unsafe.") from exc
        if metadata.item_key != manifest.item.item_key:
            raise _ownership_mismatch()
        parts = split_article(article)
        if (
            parts.frontmatter.get("zotero_item_key") != manifest.item.item_key
            or parts.frontmatter.get("zotero_attachment_key")
            != manifest.item.attachment_item_key
        ):
            raise _invalid_generated("Generated frontmatter ownership is inconsistent.")
        body_hash = hashlib.sha256(parts.body).hexdigest()
        if body_hash != manifest.outputs.body_sha256:
            raise _body_changed()
        fields = build_frontmatter(
            metadata,
            attachment_key=manifest.item.attachment_item_key,
            source_sha256=source.sha256,
            converted_at=manifest.converted_at,
            metadata_refreshed_at=refreshed_at,
        )
        article = serialize_frontmatter(fields) + b"\n" + parts.body
        updated = manifest.model_copy(
            update={
                "source": source,
                "metadata": manifest.metadata.model_copy(
                    update={
                        "fingerprint": metadata_fingerprint(metadata),
                        "collections": tuple(
                            CollectionEntry(
                                collection_key=key,
                                path=tuple(part for part in path.split("/") if part),
                            )
                            for key, path in sorted(
                                zip(
                                    metadata.collection_keys,
                                    metadata.collection_paths,
                                    strict=True,
                                )
                            )
                        ),
                    }
                ),
                "outputs": manifest.outputs.model_copy(
                    update={
                        "article_sha256": hashlib.sha256(article).hexdigest(),
                        "body_sha256": body_hash,
                        "asset_count": len(assets),
                    }
                ),
                "metadata_refreshed_at": refreshed_at.astimezone(UTC).replace(microsecond=0),
            }
        )
        return PreparedOutput(article_bytes=article, assets=assets, manifest=updated, warnings=())

    def _parse_canonical_manifest(self, payload: bytes) -> Manifest:
        try:
            manifest = Manifest.model_validate_json(payload)
            if self._manifests.serialize(manifest) != payload:
                raise ValueError("manifest is not canonical")
            return manifest
        except (UnicodeError, ValueError) as exc:
            raise _invalid_generated("Generated manifest is invalid or noncanonical.") from exc
