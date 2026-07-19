from __future__ import annotations

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from literature_pipeline.cli.dependencies import (
    LegacyManifestCompatibility,
    ProductionVerificationCallbacks,
    VerificationRepairService,
    _DoctorMarker,
    verify_item,
)
from literature_pipeline.conversion.marker_adapter import MarkerRuntimeInspector
from literature_pipeline.conversion.orchestrator import ItemOutcome
from literature_pipeline.conversion.source_snapshot import snapshot_source_pdf, stat_identity
from literature_pipeline.diagnostics.verifier import RepairDecision, VerificationSnapshot
from literature_pipeline.domain.errors import PipelineError
from literature_pipeline.domain.models import (
    ItemMetadata,
    MarkerRuntimeDescriptor,
    ModelRoot,
    ResolvedAttachment,
    SelectedAttachment,
    SourceSnapshot,
)
from literature_pipeline.locking.write_lock import SimpleWriteLock
from literature_pipeline.vault.frontmatter import metadata_fingerprint
from literature_pipeline.vault.manifest import ManifestStore
from tests.unit.vault.test_manifest import manifest


def snapshot(**updates: object) -> VerificationSnapshot:
    values: dict[str, object] = {
        "manifest_valid": True,
        "article_hash_matches": True,
        "body_hash_matches": True,
        "resources_valid": True,
        "metadata_current": True,
        "manifest_migration_required": False,
        "transaction_certain": True,
        "multiple_backups": False,
        "source_matches": True,
        "recovery_required": False,
    }
    values.update(updates)
    return VerificationSnapshot(**values)


def populate_marker_cache(root: Path, *, omit: Path | None = None) -> None:
    for relative in MarkerRuntimeInspector.REQUIRED_CACHE_ROOTS.values():
        model = root / relative
        model.mkdir(parents=True, exist_ok=True)
        files = ["config.json", "model.safetensors"]
        (model / "manifest.json").write_text(json.dumps({"files": files}))
        for name in files:
            target = model / name
            if target != omit:
                target.write_bytes(b"content")


def test_runtime_inspector_detects_complete_preexisting_cache_without_loading(
    tmp_path: Path,
) -> None:
    populate_marker_cache(tmp_path)
    roots = MarkerRuntimeInspector(model_cache_root=tmp_path).cached_model_roots()
    assert roots is not None
    assert {root.root_id for root in roots} == set(
        MarkerRuntimeInspector.REQUIRED_CACHE_ROOTS
    )


def test_runtime_inspector_rejects_partial_or_stale_cache(tmp_path: Path) -> None:
    relative = next(iter(MarkerRuntimeInspector.REQUIRED_CACHE_ROOTS.values()))
    populate_marker_cache(tmp_path, omit=tmp_path / relative / "model.safetensors")
    assert MarkerRuntimeInspector(model_cache_root=tmp_path).cached_model_roots() is None


def test_doctor_models_present_is_cache_only(tmp_path: Path) -> None:
    populate_marker_cache(tmp_path)
    constructions: list[str] = []

    marker = _DoctorMarker(
        lambda: constructions.append("adapter") or SimpleNamespace(),
        MarkerRuntimeInspector(model_cache_root=tmp_path),
    )

    assert marker.models_present()
    assert constructions == []


def test_doctor_download_populates_cache_evidence_then_load_uses_workdir(
    tmp_path: Path,
) -> None:
    calls: list[object] = []
    relative = next(iter(MarkerRuntimeInspector.REQUIRED_CACHE_ROOTS.values()))
    populate_marker_cache(tmp_path, omit=tmp_path / relative / "model.safetensors")

    class Adapter:
        def runtime_descriptor(self) -> MarkerRuntimeDescriptor:
            calls.append("descriptor")
            populate_marker_cache(tmp_path)
            return MarkerRuntimeDescriptor(
                package_version="1",
                model_id="model",
                model_roots=(ModelRoot(root_id="layout", path=tmp_path),),
                effective_options={},
            )

        def identity(self, *, force_rehash: bool = False) -> object:
            calls.append(("identity", force_rehash))
            return object()

    marker = _DoctorMarker(Adapter, MarkerRuntimeInspector(model_cache_root=tmp_path))
    assert not marker.models_present()
    marker.download()
    assert marker.models_present()
    workdir = tmp_path / "diagnostic"
    workdir.mkdir()
    marker.load(force_rehash=True, workdir=workdir)
    assert calls == ["descriptor", ("identity", True)]


class Container:
    def __init__(self) -> None:
        self.calls: list[object] = []
        self.attachments = SimpleNamespace(resolve=lambda key, attachment: object())

    def refresh_metadata(self, item_key: str, lock: object) -> ItemOutcome:
        self.calls.append(("metadata", item_key, lock))
        return ItemOutcome(kind="succeeded", item_key=item_key)

    def convert_one(
        self, item_key: str, lock: object, workdir: Path, *, force: bool
    ) -> ItemOutcome:
        self.calls.append(("full", item_key, lock, workdir, force))
        return ItemOutcome(kind="succeeded", item_key=item_key)

    def close(self) -> None:
        self.calls.append("close")


def test_repair_service_wires_migration_metadata_and_full_conversion(tmp_path: Path) -> None:
    container = Container()
    lock = object()
    marker_dir = tmp_path / "marker"
    workdir = SimpleNamespace(
        item_marker_dir=lambda key: marker_dir,
        cleanup=lambda: True,
    )
    migrations: list[tuple[Path, object]] = []
    service = VerificationRepairService(
        vault=tmp_path,
        lock=lock,
        run_id="run",
        container=container,
        workdir_factory=lambda: workdir,
        manifest_migrator=lambda item, identity: migrations.append((item, identity)),
    )
    item = tmp_path / "_items" / "ABCD2345"

    service.repair(RepairDecision.MIGRATE_MANIFEST, item, lock)
    service.repair(RepairDecision.METADATA_REFRESH, item, lock)
    service.repair(RepairDecision.FULL_CONVERSION, item, lock)

    assert migrations == [(item, lock)]
    assert container.calls == [
        ("metadata", "ABCD2345", lock),
        ("full", "ABCD2345", lock, marker_dir, True),
    ]
    assert service.cleanup()


def test_repair_service_source_availability_uses_resolver(tmp_path: Path) -> None:
    service = VerificationRepairService(
        vault=tmp_path,
        lock=object(),
        run_id="run",
        container=Container(),
        workdir_factory=lambda: SimpleNamespace(cleanup=lambda: True),
        manifest_migrator=lambda item, lock: None,
    )
    assert service.source_available(tmp_path / "_items" / "ABCD2345")


def test_repair_service_runs_verifier_classification_through_real_repairs(
    tmp_path: Path,
) -> None:
    item = tmp_path / "_items" / "ABCD2345"
    item.mkdir(parents=True)
    container = Container()
    lock = object()
    marker_dir = tmp_path / "marker"
    migrations: list[tuple[Path, object]] = []
    current = {"value": snapshot(manifest_migration_required=True)}

    def verifier_factory(**kwargs: object):
        from literature_pipeline.diagnostics.verifier import Verifier

        return Verifier(inspector=lambda _path: current["value"], **kwargs)

    service = VerificationRepairService(
        vault=tmp_path,
        lock=lock,
        run_id="run",
        container=container,
        workdir_factory=lambda: SimpleNamespace(
            item_marker_dir=lambda key: marker_dir, cleanup=lambda: True
        ),
        manifest_migrator=lambda path, identity: migrations.append((path, identity)),
        verifier_factory=verifier_factory,
    )

    assert service.verify("ABCD2345").decision is RepairDecision.MIGRATE_MANIFEST
    current["value"] = snapshot(article_hash_matches=False)
    assert service.verify("ABCD2345").decision is RepairDecision.METADATA_REFRESH
    current["value"] = snapshot(body_hash_matches=False)
    assert service.verify("ABCD2345").decision is RepairDecision.FULL_CONVERSION

    assert migrations == [(item, lock)]
    assert container.calls == [
        ("metadata", "ABCD2345", lock),
        ("full", "ABCD2345", lock, marker_dir, True),
    ]


def legacy_fixture(tmp_path: Path) -> tuple[Path, bytes, object]:
    generated = tmp_path / "_items" / "ABCD2345" / "generated"
    (generated / "assets").mkdir(parents=True)
    article = (
        "---\n"
        "zotero_item_key: ABCD2345\n"
        "zotero_attachment_key: EFGH6789\n"
        f"source_sha256: {'a' * 64}\n"
        "---\n\nbody\n"
    ).encode()
    (generated / "article.md").write_bytes(article)
    current = manifest().model_copy(
        update={
            "outputs": manifest().outputs.model_copy(
                update={
                    "article_sha256": hashlib.sha256(article).hexdigest(),
                    "body_sha256": hashlib.sha256(b"body\n").hexdigest(),
                    "asset_count": 0,
                }
            )
        }
    )
    payload = current.model_dump(mode="json")
    payload["schema_version"] = 0
    raw = (json.dumps(payload, separators=(",", ":")) + "\n").encode()
    (generated / "manifest.json").write_bytes(raw)
    return generated, raw, current


def test_supported_legacy_manifest_validates_without_adopting_disk_hashes(
    tmp_path: Path,
) -> None:
    generated, raw, current = legacy_fixture(tmp_path)
    compatibility = LegacyManifestCompatibility()
    assert compatibility.probe(raw)
    assert compatibility.validate_output(generated, raw)
    assert compatibility.candidate(raw) == current

    (generated / "article.md").write_bytes(b"changed")
    assert not compatibility.validate_output(generated, raw)


def test_unsupported_or_corrupt_legacy_manifest_is_never_migrated(tmp_path: Path) -> None:
    compatibility = LegacyManifestCompatibility()
    for raw in (b"{}", b'{"schema_version":2}', b"not-json"):
        assert not compatibility.probe(raw)
        assert not compatibility.validate_output(tmp_path, raw)


def test_production_metadata_classifier_uses_raw_item_and_repository(tmp_path: Path) -> None:
    generated = tmp_path / "_items" / "ABCD2345" / "generated"
    generated.mkdir(parents=True)
    metadata = ItemMetadata(
        item_key="ABCD2345",
        title="Title",
        authors=("Author",),
        year="2026",
        publication=None,
        doi=None,
        collection_keys=(),
        collection_paths=(),
    )
    current = manifest().model_copy(
        update={
            "metadata": manifest().metadata.model_copy(
                update={"fingerprint": metadata_fingerprint(metadata)}
            )
        }
    )
    (generated / "manifest.json").write_bytes(ManifestStore().serialize(current))
    container = SimpleNamespace(
        repository=SimpleNamespace(get_item=lambda key: metadata),
        attachments=SimpleNamespace(),
    )
    callbacks = ProductionVerificationCallbacks(container=container)
    assert callbacks.metadata_current(generated.parent, current)

    drifted = metadata.model_copy(update={"title": "Changed"})
    container.repository.get_item = lambda key: drifted
    assert not callbacks.metadata_current(generated.parent, current)


def test_production_source_classifier_compares_attachment_and_full_snapshot(
    tmp_path: Path,
) -> None:
    generated = tmp_path / "_items" / "ABCD2345" / "generated"
    generated.mkdir(parents=True)
    current = manifest()
    (generated / "manifest.json").write_bytes(ManifestStore().serialize(current))
    selected = SimpleNamespace(
        attachment_key=current.item.attachment_item_key,
        source_path=tmp_path / "paper.pdf",
    )
    resolved = SimpleNamespace(attachment=selected)
    requested: list[tuple[str, str | None]] = []
    container = SimpleNamespace(
        repository=SimpleNamespace(),
        attachments=SimpleNamespace(
            resolve=lambda key, attachment: requested.append((key, attachment)) or resolved
        ),
    )
    callbacks = ProductionVerificationCallbacks(
        container=container,
        snapshotter=lambda path, attachment: current.source,
    )
    assert callbacks.source_available(generated.parent)
    assert callbacks.source_matches(generated.parent, current)
    assert requested == [
        ("ABCD2345", "EFGH6789"),
        ("ABCD2345", "EFGH6789"),
    ]

    callbacks = ProductionVerificationCallbacks(
        container=container,
        snapshotter=lambda path, attachment: SourceSnapshot(
            size=current.source.size + 1,
            mtime_ns=current.source.mtime_ns,
            sha256=current.source.sha256,
        ),
    )
    assert not callbacks.source_matches(generated.parent, current)


def test_repair_service_passes_recorded_non_default_attachment_to_both_repairs(
    tmp_path: Path,
) -> None:
    calls: list[object] = []

    class MultiPdfContainer(Container):
        def refresh_metadata(
            self, item_key: str, lock: object, *, attachment_key: str | None = None
        ) -> ItemOutcome:
            calls.append(("metadata", attachment_key))
            return ItemOutcome(kind="succeeded", item_key=item_key)

        def convert_one(
            self,
            item_key: str,
            lock: object,
            workdir: Path,
            *,
            attachment_key: str | None = None,
            force: bool,
        ) -> ItemOutcome:
            calls.append(("full", attachment_key, force))
            return ItemOutcome(kind="succeeded", item_key=item_key)

    callbacks = SimpleNamespace(
        recorded_attachment_key=lambda item: "EFGH6789",
        source_available=lambda item: True,
    )
    lock = object()
    service = VerificationRepairService(
        vault=tmp_path,
        lock=lock,
        run_id="run",
        container=MultiPdfContainer(),
        workdir_factory=lambda: SimpleNamespace(
            item_marker_dir=lambda key: tmp_path / "marker", cleanup=lambda: True
        ),
        manifest_migrator=lambda item, identity: None,
        callbacks=callbacks,
    )
    item = tmp_path / "_items" / "ABCD2345"

    service.repair(RepairDecision.METADATA_REFRESH, item, lock)
    service.repair(RepairDecision.FULL_CONVERSION, item, lock)

    assert calls == [
        ("metadata", "EFGH6789"),
        ("full", "EFGH6789", True),
    ]


class ProductionContainer:
    def __init__(
        self,
        metadata: ItemMetadata,
        resolved: ResolvedAttachment | None = None,
    ) -> None:
        self.calls: list[object] = []
        self.repository = SimpleNamespace(get_item=lambda key: metadata)
        self.attachments = SimpleNamespace(resolve=lambda key, attachment: resolved)

    def refresh_metadata(
        self, item_key: str, lock: object, *, attachment_key: str | None = None
    ) -> ItemOutcome:
        self.calls.append(("metadata", item_key, attachment_key))
        return ItemOutcome(kind="succeeded", item_key=item_key)

    def convert_one(
        self,
        item_key: str,
        lock: object,
        workdir: Path,
        *,
        attachment_key: str | None = None,
        force: bool,
    ) -> ItemOutcome:
        self.calls.append(("full", item_key, attachment_key, force))
        return ItemOutcome(kind="succeeded", item_key=item_key)

    def close(self) -> None:
        pass


def current_output_fixture(
    tmp_path: Path, *, metadata_matches: bool, source_matches: bool
) -> tuple[Path, ProductionContainer, object]:
    vault = tmp_path / "vault"
    generated = vault / "_items" / "ABCD2345" / "generated"
    (generated / "assets").mkdir(parents=True)
    pdf = tmp_path / "paper.pdf"
    pdf.write_bytes(b"%PDF-source")
    selected = SelectedAttachment(
        parent_item_key="ABCD2345",
        attachment_key="EFGH6789",
        title="PDF",
        content_type="application/pdf",
        stored_filename="paper.pdf",
        attachment_kind="stored",
        is_primary_full_text=True,
        accessible=True,
        source_path=pdf,
        source_identity=stat_identity(pdf),
        selection_reason="preferred_full_text_pdf",
    )
    resolved = ResolvedAttachment(attachment=selected, warnings=())
    source = snapshot_source_pdf(pdf, selected)
    metadata = ItemMetadata(
        item_key="ABCD2345",
        title="Current",
        authors=("Author",),
        year="2026",
        publication=None,
        doi=None,
        collection_keys=(),
        collection_paths=(),
    )
    recorded_source = (
        source
        if source_matches
        else source.model_copy(update={"size": source.size + 1})
    )
    recorded_metadata = metadata_fingerprint(metadata) if metadata_matches else "b" * 64
    article = (
        "---\n"
        "zotero_item_key: ABCD2345\n"
        "zotero_attachment_key: EFGH6789\n"
        f"source_sha256: {recorded_source.sha256}\n"
        "---\n\nbody\n"
    ).encode()
    (generated / "article.md").write_bytes(article)
    current = manifest().model_copy(
        update={
            "source": recorded_source,
            "metadata": manifest().metadata.model_copy(
                update={"fingerprint": recorded_metadata}
            ),
            "outputs": manifest().outputs.model_copy(
                update={
                    "article_sha256": hashlib.sha256(article).hexdigest(),
                    "body_sha256": hashlib.sha256(b"body\n").hexdigest(),
                    "asset_count": 0,
                }
            ),
        }
    )
    (generated / "manifest.json").write_bytes(ManifestStore().serialize(current))
    return vault, ProductionContainer(metadata, resolved), current


def test_verify_item_routes_metadata_and_source_drift_through_production_callbacks(
    monkeypatch, tmp_path: Path
) -> None:
    for metadata_matches, source_matches, expected in (
        (False, True, "metadata"),
        (True, False, "full"),
    ):
        root = tmp_path / expected
        vault, container, _manifest = current_output_fixture(
            root,
            metadata_matches=metadata_matches,
            source_matches=source_matches,
        )
        lock = SimpleNamespace(run_id=f"run-{expected}")
        monkeypatch.setattr(
            "literature_pipeline.cli.dependencies.build_container",
            lambda current=container: current,
        )
        monkeypatch.setattr(
            "literature_pipeline.cli.dependencies.create_marker_workdir",
            lambda run_id, identity, current=root: SimpleNamespace(
                item_marker_dir=lambda key: current / "marker",
                cleanup=lambda: True,
            ),
        )
        verify_item(vault, "ABCD2345", repair=True, lock=lock)
        assert container.calls[0][0] == expected
        assert container.calls[0][2] == "EFGH6789"


def test_verify_item_migrates_only_supported_legacy_manifest(monkeypatch, tmp_path: Path) -> None:
    generated, raw, _current = legacy_fixture(tmp_path / "supported")
    vault = generated.parents[2]
    container = ProductionContainer(
        ItemMetadata(
            item_key="ABCD2345",
            title="Current",
            authors=(),
            year=None,
            publication=None,
            doi=None,
            collection_keys=(),
            collection_paths=(),
        )
    )
    monkeypatch.setattr(
        "literature_pipeline.cli.dependencies.build_container", lambda: container
    )
    lock_service = SimpleWriteLock(tmp_path / "state")
    lock = lock_service.acquire(vault, "legacy-run", "verify --repair")
    try:
        verify_item(vault, "ABCD2345", repair=True, lock=lock)
    finally:
        lock_service.release(lock)
    assert ManifestStore().load(generated).schema_version == 1
    assert ManifestStore().load(generated).item.attachment_item_key == "EFGH6789"
    assert (generated / "manifest.json").read_bytes() != raw

    unsupported = tmp_path / "unsupported" / "_items" / "ABCD2345" / "generated"
    (unsupported / "assets").mkdir(parents=True)
    (unsupported / "manifest.json").write_bytes(b'{"schema_version":9}')
    before = (unsupported / "manifest.json").read_bytes()
    with pytest.raises(PipelineError):
        verify_item(
            unsupported.parents[2],
            "ABCD2345",
            repair=True,
            lock=SimpleNamespace(run_id="unsupported-run"),
        )
    assert (unsupported / "manifest.json").read_bytes() == before
