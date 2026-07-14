from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest
from pydantic import ValidationError

from literature_pipeline.domain.errors import ErrorCode, PipelineError
from literature_pipeline.vault.manifest import (
    CollectionEntry,
    ConverterManifest,
    IncrementalDecision,
    Manifest,
    ManifestItem,
    ManifestMetadata,
    ManifestOutputs,
    ManifestStore,
    decide_incremental,
)


def manifest() -> Manifest:
    return Manifest(
        schema_version=1,
        pipeline_version="0.1.0",
        item=ManifestItem(
            item_key="ABCD2345",
            attachment_item_key="EFGH6789",
            selection_reason="preferred_full_text_pdf",
        ),
        source={"size": 10, "mtime_ns": 20, "sha256": "a" * 64},
        metadata=ManifestMetadata(
            fingerprint="b" * 64,
            collections=(CollectionEntry(collection_key="CLLC2345", path=("A", "B")),),
        ),
        converter=ConverterManifest(
            engine="marker",
            package_version="1.10.2",
            model_id="marker-runtime:x",
            model_revision="cache-sha256:" + "c" * 64,
            config_hash="d" * 64,
            markdown_normalizer_version=1,
            asset_normalizer_version=1,
            frontmatter_schema_version=1,
            output_schema_version=1,
            external_image_policy="reject",
            fingerprint_sha256="e" * 64,
        ),
        outputs=ManifestOutputs(article_sha256="f" * 64, body_sha256="1" * 64, asset_count=1),
        status="success",
        converted_at=datetime(2026, 7, 10, 11, tzinfo=UTC),
        metadata_refreshed_at=None,
    )


def test_manifest_schema_is_strict_and_serialization_is_stable() -> None:
    store = ManifestStore()
    raw = store.serialize(manifest())
    assert raw.endswith(b"\n")
    assert store.serialize(manifest()) == raw
    with pytest.raises(ValidationError):
        Manifest.model_validate({**manifest().model_dump(mode="json"), "unexpected": True})


def test_manifest_timestamps_serialize_as_exact_utc_seconds_and_roundtrip() -> None:
    store = ManifestStore()
    offset = timezone(timedelta(hours=5, minutes=30))
    value = manifest().model_copy(
        update={
            "converted_at": datetime(2026, 7, 10, 16, 30, 1, 999999, tzinfo=offset),
            "metadata_refreshed_at": datetime(
                2026, 7, 10, 17, 30, 2, 123456, tzinfo=offset
            ),
        }
    )
    raw = store.serialize(value)
    assert b'"converted_at":"2026-07-10T11:00:01Z"' in raw
    assert b'"metadata_refreshed_at":"2026-07-10T12:00:02Z"' in raw
    loaded = Manifest.model_validate_json(raw)
    assert loaded.converted_at == datetime(2026, 7, 10, 11, 0, 1, tzinfo=UTC)
    assert loaded.metadata_refreshed_at == datetime(2026, 7, 10, 12, 0, 2, tzinfo=UTC)


def test_load_only_reads_manifest_json(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    generated = tmp_path / "generated"
    generated.mkdir()
    (generated / "manifest.json").write_bytes(ManifestStore().serialize(manifest()))
    (generated / "article.md").write_text("secret body", encoding="utf-8")
    (generated / "assets").mkdir()
    original = Path.read_bytes
    touched: list[Path] = []

    def tracked(path: Path) -> bytes:
        touched.append(path)
        return original(path)

    monkeypatch.setattr(Path, "read_bytes", tracked)
    assert ManifestStore().load(generated) == manifest()
    assert touched == [generated / "manifest.json"]
    public = {name for name in dir(ManifestStore) if not name.startswith("_")}
    assert public == {"load", "serialize", "validate_manifest"}


@pytest.mark.parametrize("payload", [b"not json", b"{}", b'{"schema_version":2}'])
def test_load_maps_native_parse_and_schema_errors(tmp_path: Path, payload: bytes) -> None:
    generated = tmp_path / "generated"
    generated.mkdir()
    (generated / "manifest.json").write_bytes(payload)
    with pytest.raises(PipelineError) as exc_info:
        ManifestStore().load(generated)
    assert exc_info.value.problem.code == ErrorCode.MARKER_OUTPUT_INVALID


@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        ({"force": True}, IncrementalDecision.FULL_CONVERSION),
        ({"source_sha256": "0" * 64}, IncrementalDecision.FULL_CONVERSION),
        ({"attachment_item_key": "IJKL2345"}, IncrementalDecision.FULL_CONVERSION),
        ({"converter_fingerprint": "0" * 64}, IncrementalDecision.FULL_CONVERSION),
        ({"metadata_fingerprint": "0" * 64}, IncrementalDecision.METADATA_REFRESH),
        ({"article_valid": False}, IncrementalDecision.FULL_CONVERSION),
        ({"body_valid": False}, IncrementalDecision.FULL_CONVERSION),
        ({"resources_valid": False}, IncrementalDecision.FULL_CONVERSION),
        ({"report_only": True, "article_valid": False}, IncrementalDecision.REPORT_ONLY),
        ({}, IncrementalDecision.SKIP),
    ],
)
def test_incremental_decision_table(
    changes: dict[str, object], expected: IncrementalDecision
) -> None:
    values: dict[str, object] = {
        "manifest": manifest(),
        "attachment_item_key": "EFGH6789",
        "source_sha256": "a" * 64,
        "converter_fingerprint": "e" * 64,
        "metadata_fingerprint": "b" * 64,
        "article_valid": True,
        "body_valid": True,
        "resources_valid": True,
        "force": False,
        "report_only": False,
    }
    values.update(changes)
    assert decide_incremental(**values) is expected
    assert set(IncrementalDecision) == {
        IncrementalDecision.FULL_CONVERSION,
        IncrementalDecision.METADATA_REFRESH,
        IncrementalDecision.SKIP,
        IncrementalDecision.REPORT_ONLY,
    }
