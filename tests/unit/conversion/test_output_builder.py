from datetime import UTC, datetime
from pathlib import Path

import pytest

from literature_pipeline.conversion.markdown import MarkerMarkdownNormalizer
from literature_pipeline.conversion.output_builder import OutputBuilder, sha256_bytes
from literature_pipeline.domain.errors import ErrorCode, PipelineError, WarningCode
from literature_pipeline.domain.models import (
    ConverterIdentity,
    ExternalImagePolicy,
    ItemMetadata,
    MarkerAsset,
    MarkerResult,
    SelectedAttachment,
    SourceFileIdentity,
    SourceSnapshot,
)


def _metadata() -> ItemMetadata:
    return ItemMetadata(
        item_key="ABCD2345",
        title="Title",
        authors=("A", "B"),
        year="2026",
        publication="Journal",
        doi="10.1/example",
        collection_keys=("CLLC2345",),
        collection_paths=("研究/中文",),
    )


def _attachment(tmp_path: Path) -> SelectedAttachment:
    return SelectedAttachment(
        parent_item_key="ABCD2345",
        attachment_key="EFGH6789",
        title="PDF",
        content_type="application/pdf",
        stored_filename="paper.pdf",
        attachment_kind="stored",
        is_primary_full_text=True,
        accessible=True,
        source_path=tmp_path / "paper.pdf",
        source_identity=SourceFileIdentity(device=1, inode=2, size=10, mtime_ns=20),
        selection_reason="preferred_full_text_pdf",
    )


def _identity(policy: ExternalImagePolicy) -> ConverterIdentity:
    marker = "1" if policy is ExternalImagePolicy.REJECT else "2"
    return ConverterIdentity(
        engine="marker",
        package_version="1.10.2",
        model_id="model",
        model_revision="cache-sha256:" + "a" * 64,
        config_hash=marker * 64,
        markdown_normalizer_version=1,
        asset_normalizer_version=1,
        frontmatter_schema_version=1,
        output_schema_version=1,
        external_image_policy=policy,
        fingerprint_sha256=marker * 64,
    )


def _result() -> MarkerResult:
    return MarkerResult(
        markdown=(
            "![one](zeta.png)\n\n"
            "![repeat](zeta.png)\n\n"
            '<img alt="two" src="图 片.png">\n\n'
            "![[assets/same.png|same]]\n\n"
            "![web](https://example.test/a.png)\n"
        ),
        metadata={},
        images=(
            MarkerAsset(original_name="zeta.png", content=b"PNG-Z", source_index=3),
            MarkerAsset(original_name="same.png", content=b"PNG-S", source_index=2),
            MarkerAsset(original_name="same.png", content=b"PNG-S", source_index=1),
            MarkerAsset(original_name="图 片.png", content=b"PNG-C", source_index=0),
        ),
    )


def test_output_builder_is_byte_deterministic_and_propagates_warning(tmp_path: Path) -> None:
    policy = ExternalImagePolicy.ALLOW_WITH_WARNING
    builder = OutputBuilder(MarkerMarkdownNormalizer(policy))
    context = dict(
        metadata=_metadata(),
        attachment=_attachment(tmp_path),
        identity=_identity(policy),
        source=SourceSnapshot(size=10, mtime_ns=20, sha256="b" * 64),
        converted_at=datetime(2026, 7, 10, 11, tzinfo=UTC),
    )
    first = builder.prepare(marker_result=_result(), **context)
    second = builder.prepare(marker_result=_result(), **context)
    assert first.article_bytes == second.article_bytes
    assert first.assets == second.assets
    assert first.manifest == second.manifest
    assert first.manifest.outputs.article_sha256 == sha256_bytes(first.article_bytes)
    assert first.manifest.outputs.asset_count == len(first.assets) == 3
    assert first.manifest.outputs.body_sha256 == sha256_bytes(
        first.article_bytes.split(b"---\n\n", 1)[1]
    )
    assert [asset.original_name for asset in first.assets] == [
        "image-0001.png",
        "image-0002.png",
        "image-0003.png",
    ]
    assert first.warnings[0].code is WarningCode.EXTERNAL_ASSET_REFERENCE
    assert not (tmp_path / "_items").exists()


def test_output_builder_uses_exact_frontmatter_body_separator(tmp_path: Path) -> None:
    policy = ExternalImagePolicy.REJECT
    builder = OutputBuilder(MarkerMarkdownNormalizer(policy))
    result = MarkerResult(markdown="Body", metadata={}, images=())
    prepared = builder.prepare(
        result,
        _metadata(),
        _attachment(tmp_path),
        _identity(policy),
        SourceSnapshot(size=10, mtime_ns=20, sha256="b" * 64),
        datetime(2026, 7, 10, 11, tzinfo=UTC),
    )
    closing = prepared.article_bytes.index(b"\n---\n") + len(b"\n---\n")
    assert prepared.article_bytes[closing : closing + 2] == b"\nB"
    assert prepared.article_bytes[closing - 1 : closing + 1] == b"\n\n"


def test_ambiguous_normalized_asset_names_fail_closed(tmp_path: Path) -> None:
    policy = ExternalImagePolicy.REJECT
    builder = OutputBuilder(MarkerMarkdownNormalizer(policy))
    result = MarkerResult(
        markdown="![x](folder/x.png)",
        metadata={},
        images=(
            MarkerAsset(original_name="folder\\x.png", content=b"one", source_index=0),
            MarkerAsset(original_name="folder/x.png", content=b"two", source_index=1),
        ),
    )
    with pytest.raises(PipelineError) as exc_info:
        builder.prepare(
            result,
            _metadata(),
            _attachment(tmp_path),
            _identity(policy),
            SourceSnapshot(size=10, mtime_ns=20, sha256="b" * 64),
            datetime(2026, 7, 10, 11, tzinfo=UTC),
        )
    assert exc_info.value.problem.code is ErrorCode.AMBIGUOUS_ASSET_REFERENCE


def test_output_builder_rejects_attachment_owned_by_another_item(tmp_path: Path) -> None:
    policy = ExternalImagePolicy.REJECT
    attachment = _attachment(tmp_path).model_copy(update={"parent_item_key": "IJKL2345"})
    with pytest.raises(PipelineError) as exc_info:
        OutputBuilder(MarkerMarkdownNormalizer(policy)).prepare(
            MarkerResult(markdown="Body", metadata={}, images=()),
            _metadata(),
            attachment,
            _identity(policy),
            SourceSnapshot(size=10, mtime_ns=20, sha256="b" * 64),
            datetime(2026, 7, 10, 11, tzinfo=UTC),
        )
    assert exc_info.value.problem.code is ErrorCode.INVALID_REQUEST
