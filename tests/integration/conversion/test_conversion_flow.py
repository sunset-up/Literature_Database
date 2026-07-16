from __future__ import annotations

import hashlib
import os
from datetime import UTC, datetime
from pathlib import Path

import pytest

from literature_pipeline.conversion.markdown import MarkerMarkdownNormalizer
from literature_pipeline.conversion.orchestrator import ConversionOrchestrator
from literature_pipeline.conversion.output_builder import OutputBuilder
from literature_pipeline.domain.contracts import (
    ConvertRequest,
    JournalState,
    LockIdentity,
    RefreshRequest,
    TransactionOperation,
)
from literature_pipeline.domain.errors import ErrorCode, ErrorProblem, PipelineError
from literature_pipeline.domain.models import (
    ConverterIdentity,
    ExternalImagePolicy,
    ItemMetadata,
    MarkerResult,
    ResolvedAttachment,
    SelectedAttachment,
    SourceFileIdentity,
)
from literature_pipeline.locking.write_lock import SimpleWriteLock
from literature_pipeline.vault.exporter import VaultExporter
from literature_pipeline.vault.generated_validator import GeneratedOutputValidator
from literature_pipeline.vault.manifest import ManifestStore
from literature_pipeline.vault.metadata_sync import MetadataSynchronizer
from literature_pipeline.vault.notes import initialize_notes_after_commit
from literature_pipeline.vault.paths import item_directory
from literature_pipeline.vault.transaction import Journal, TransactionManager

KEY = "ABCD2345"
ATTACHMENT = "BCDE3456"
NOW = datetime(2026, 7, 15, 8, 0, tzinfo=UTC)


class _Locks:
    def assert_owned(self, lock: LockIdentity, vault: Path) -> None:
        assert lock.vault == vault.resolve(strict=True)
        TransactionManager()._verify_lock(lock)


class _Paths:
    def item_dir(self, vault: Path, item_key: str) -> Path:
        return item_directory(vault, item_key)


class _Attachments:
    def __init__(self, pdf: Path) -> None:
        self.pdf = pdf
        self.calls = 0

    def resolve(self, item_key: str, attachment_key: str | None) -> ResolvedAttachment:
        self.calls += 1
        assert item_key == KEY
        assert attachment_key is None
        stat = self.pdf.stat()
        return ResolvedAttachment(
            attachment=SelectedAttachment(
                parent_item_key=KEY,
                attachment_key=ATTACHMENT,
                title="PDF",
                content_type="application/pdf",
                stored_filename=self.pdf.name,
                attachment_kind="stored",
                is_primary_full_text=True,
                accessible=True,
                source_path=self.pdf,
                source_identity=SourceFileIdentity(
                    device=stat.st_dev,
                    inode=stat.st_ino,
                    size=stat.st_size,
                    mtime_ns=stat.st_mtime_ns,
                ),
                selection_reason="only_stored_pdf",
            ),
            warnings=(),
        )


class _Repository:
    def __init__(self) -> None:
        self.title = "First title"

    def get_item(self, item_key: str) -> ItemMetadata:
        assert item_key == KEY
        return ItemMetadata(
            item_key=KEY,
            title=self.title,
            authors=("Author",),
            year="2026",
            publication="Journal",
            doi=None,
            collection_keys=(),
            collection_paths=(),
        )


class _Converter:
    def __init__(self) -> None:
        self.convert_calls: list[tuple[Path, Path]] = []
        self.identity_calls = 0
        self.failure: PipelineError | None = None

    def identity(self) -> ConverterIdentity:
        self.identity_calls += 1
        return ConverterIdentity(
            engine="marker",
            package_version="1.0",
            model_id="fixture-model",
            model_revision="1" * 64,
            config_hash="2" * 64,
            markdown_normalizer_version=1,
            asset_normalizer_version=1,
            frontmatter_schema_version=1,
            output_schema_version=1,
            external_image_policy=ExternalImagePolicy.ALLOW_WITH_WARNING,
            fingerprint_sha256="3" * 64,
        )

    def convert(self, pdf_path: Path, workdir: Path) -> MarkerResult:
        if self.failure is not None:
            raise self.failure
        self.convert_calls.append((pdf_path, workdir))
        return MarkerResult(markdown="# Converted\n", metadata={}, images=())


class _Clock:
    def now(self) -> datetime:
        return NOW


def _orchestrator(
    pdf: Path, repository: _Repository, converter: _Converter
) -> ConversionOrchestrator:
    return ConversionOrchestrator(
        locks=_Locks(),
        paths=_Paths(),
        transactions=TransactionManager(),
        attachments=_Attachments(pdf),
        repository=repository,
        converter=converter,
        manifests=ManifestStore(),
        output_builder=OutputBuilder(
            MarkerMarkdownNormalizer(ExternalImagePolicy.ALLOW_WITH_WARNING)
        ),
        metadata_sync=MetadataSynchronizer(),
        exporter=VaultExporter(),
        generated_validator=GeneratedOutputValidator(),
        clock=_Clock(),
        notes_initializer=initialize_notes_after_commit,
    )


def _tree_hash(root: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(row for row in root.rglob("*") if row.is_file()):
        digest.update(path.relative_to(root).as_posix().encode())
        digest.update(path.read_bytes())
    return digest.hexdigest()


def _pipeline_error(code: ErrorCode) -> PipelineError:
    return PipelineError(
        ErrorProblem(code=code, message=code.value, suggestion="repair", retryable=False)
    )


def _workdir(tmp_path: Path, parent: str = "work") -> Path:
    value = tmp_path / parent / KEY
    value.mkdir(parents=True)
    return value


def test_real_full_skip_and_metadata_refresh_flow(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    pdf = tmp_path / "source.pdf"
    pdf.write_bytes(b"%PDF-real-coordinator-fixture")
    lock = SimpleWriteLock(tmp_path / "state").acquire(vault, "run-1", "convert")
    repository = _Repository()
    converter = _Converter()
    orchestrator = _orchestrator(pdf, repository, converter)
    workdir = _workdir(tmp_path, "run-workdir")

    first = orchestrator.convert_one(
        ConvertRequest(item_key=KEY, vault=vault), lock, workdir
    )
    generated = vault / "_items" / KEY / "generated"
    first_manifest = ManifestStore().load(generated)
    first_body = (generated / "article.md").read_bytes().split(b"\n---\n\n", 1)[1]

    second = orchestrator.convert_one(
        ConvertRequest(item_key=KEY, vault=vault), lock, workdir
    )
    repository.title = "Updated title"
    refreshed = orchestrator.convert_one(
        ConvertRequest(item_key=KEY, vault=vault), lock, workdir
    )
    final_manifest = ManifestStore().load(generated)
    final_body = (generated / "article.md").read_bytes().split(b"\n---\n\n", 1)[1]
    original_stat = pdf.stat()
    changed = b"%PDF-REAL-coordinator-fixture"
    assert len(changed) == original_stat.st_size
    pdf.write_bytes(changed)
    os.utime(pdf, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns))
    changed_result = orchestrator.convert_one(
        ConvertRequest(item_key=KEY, vault=vault), lock, workdir
    )

    assert first.kind == "succeeded"
    assert second.kind == "skipped"
    assert refreshed.kind == "succeeded"
    assert changed_result.kind == "succeeded"
    assert len(converter.convert_calls) == 2
    assert converter.convert_calls[0] == (workdir / "source.pdf", workdir)
    assert first_body == final_body
    assert final_manifest.converted_at == first_manifest.converted_at
    assert final_manifest.metadata_refreshed_at == NOW
    assert not (vault / "_items" / KEY / ".transaction.json").exists()


def test_explicit_refresh_restores_real_backup_moved_transaction_first(
    tmp_path: Path,
) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    pdf = tmp_path / "source.pdf"
    pdf.write_bytes(b"%PDF-recovery-fixture")
    lock = SimpleWriteLock(tmp_path / "state").acquire(vault, "run-1", "convert")
    repository = _Repository()
    converter = _Converter()
    orchestrator = _orchestrator(pdf, repository, converter)
    workdir = _workdir(tmp_path, "run-workdir")
    orchestrator.convert_one(
        ConvertRequest(item_key=KEY, vault=vault), lock, workdir
    )
    item = vault / "_items" / KEY
    generated = item / "generated"
    backup = item / ".backup-run-1"
    staging = item / ".staging-run-1"
    generated.replace(backup)
    staging.mkdir()
    journal = Journal(
        run_id="run-1",
        operation=TransactionOperation.METADATA_REFRESH,
        state=JournalState.BACKUP_MOVED,
        staging_dir=staging.name,
        backup_dir=backup.name,
        had_previous_generated=True,
    )
    TransactionManager()._write_journal(item / ".transaction.json", journal)
    repository.title = "Recovered title"

    outcome = orchestrator.refresh_metadata(
        RefreshRequest(item_key=KEY, vault=vault), lock
    )

    refreshed = ManifestStore().load(generated)
    assert outcome.kind == "succeeded"
    assert refreshed.metadata_refreshed_at == NOW
    assert converter.identity_calls == 1
    assert len(converter.convert_calls) == 1
    assert not backup.exists()
    assert not staging.exists()
    assert not (item / ".transaction.json").exists()


@pytest.mark.parametrize(
    "corruption",
    ["manifest", "frontmatter", "body", "article", "asset"],
)
def test_real_output_corruption_never_skips(
    tmp_path: Path, corruption: str
) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    pdf = tmp_path / "source.pdf"
    pdf.write_bytes(b"%PDF-corruption-fixture")
    lock = SimpleWriteLock(tmp_path / "state").acquire(vault, "run-1", "convert")
    repository = _Repository()
    converter = _Converter()
    orchestrator = _orchestrator(pdf, repository, converter)
    workdir = _workdir(tmp_path)
    orchestrator.convert_one(ConvertRequest(item_key=KEY, vault=vault), lock, workdir)
    generated = vault / "_items" / KEY / "generated"
    article = generated / "article.md"
    manifest_path = generated / "manifest.json"
    if corruption == "manifest":
        manifest_path.write_bytes(b"{")
    elif corruption == "frontmatter":
        article.write_bytes(b"not-frontmatter\n")
    elif corruption == "body":
        article.write_bytes(article.read_bytes() + b"changed-body")
    elif corruption == "article":
        article.write_bytes(b"changed-prefix" + article.read_bytes())
    else:
        (generated / "assets" / "unexpected.png").write_bytes(b"not-an-asset")

    outcome = orchestrator.convert_one(
        ConvertRequest(item_key=KEY, vault=vault), lock, workdir
    )

    assert outcome.kind == "succeeded"
    assert len(converter.convert_calls) == 2
    repaired = ManifestStore().load(generated)
    assert GeneratedOutputValidator().validate(generated, repaired).valid is True


def test_marker_failure_preserves_real_existing_generated_and_has_no_journal(
    tmp_path: Path,
) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    pdf = tmp_path / "source.pdf"
    pdf.write_bytes(b"%PDF-marker-failure")
    lock = SimpleWriteLock(tmp_path / "state").acquire(vault, "run-1", "convert")
    converter = _Converter()
    orchestrator = _orchestrator(pdf, _Repository(), converter)
    workdir = _workdir(tmp_path)
    orchestrator.convert_one(ConvertRequest(item_key=KEY, vault=vault), lock, workdir)
    item = vault / "_items" / KEY
    before = _tree_hash(item / "generated")
    converter.failure = _pipeline_error(ErrorCode.MARKER_CONVERSION_FAILED)

    with pytest.raises(PipelineError) as exc_info:
        orchestrator.convert_one(
            ConvertRequest(item_key=KEY, vault=vault, force=True), lock, workdir
        )

    assert exc_info.value.problem.code is ErrorCode.MARKER_CONVERSION_FAILED
    assert _tree_hash(item / "generated") == before
    assert not (item / ".transaction.json").exists()
    assert not list(item.glob(".staging-*"))


def test_real_post_begin_failure_retains_journal_and_staging(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    pdf = tmp_path / "source.pdf"
    pdf.write_bytes(b"%PDF-post-begin")
    lock = SimpleWriteLock(tmp_path / "state").acquire(vault, "run-1", "convert")
    orchestrator = _orchestrator(pdf, _Repository(), _Converter())
    real_exporter = VaultExporter()

    class FailingExporter:
        def write_staging(self, handle, prepared, owned_lock) -> None:
            real_exporter.write_staging(handle, prepared, owned_lock)
            raise _pipeline_error(ErrorCode.OUTPUT_ROOT_NOT_WRITABLE)

    orchestrator.exporter = FailingExporter()
    workdir = _workdir(tmp_path)
    with pytest.raises(PipelineError):
        orchestrator.convert_one(
            ConvertRequest(item_key=KEY, vault=vault), lock, workdir
        )
    item = vault / "_items" / KEY
    assert (item / ".transaction.json").is_file()
    assert (item / ".staging-run-1").is_dir()


def test_completed_invalid_with_inaccessible_source_retains_manual_recovery_evidence(
    tmp_path: Path,
) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    pdf = tmp_path / "source.pdf"
    pdf.write_bytes(b"%PDF-completed-invalid")
    lock = SimpleWriteLock(tmp_path / "state").acquire(vault, "run-1", "convert")
    converter = _Converter()
    orchestrator = _orchestrator(pdf, _Repository(), converter)
    workdir = _workdir(tmp_path)
    orchestrator.convert_one(ConvertRequest(item_key=KEY, vault=vault), lock, workdir)
    item = vault / "_items" / KEY
    (item / "generated" / "article.md").write_bytes(b"corrupt")
    journal = Journal(
        run_id="run-1",
        operation=TransactionOperation.FULL_CONVERSION,
        state=JournalState.COMPLETED,
        staging_dir=".staging-run-1",
        backup_dir=None,
        had_previous_generated=False,
    )
    TransactionManager()._write_journal(item / ".transaction.json", journal)

    class Inaccessible:
        def resolve(self, *_args):
            raise _pipeline_error(ErrorCode.PDF_ATTACHMENT_NOT_ACCESSIBLE)

    orchestrator.attachments = Inaccessible()
    with pytest.raises(PipelineError) as exc_info:
        orchestrator.convert_one(ConvertRequest(item_key=KEY, vault=vault), lock, workdir)
    assert exc_info.value.problem.code is ErrorCode.TRANSACTION_RECOVERY_REQUIRED
    assert (item / ".transaction.json").is_file()
    assert len(converter.convert_calls) == 1


def test_explicit_refresh_rejects_real_same_bytes_after_mtime_identity_change(
    tmp_path: Path,
) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    pdf = tmp_path / "source.pdf"
    pdf.write_bytes(b"%PDF-identity-change")
    lock = SimpleWriteLock(tmp_path / "state").acquire(vault, "run-1", "convert")
    converter = _Converter()
    orchestrator = _orchestrator(pdf, _Repository(), converter)
    workdir = _workdir(tmp_path)
    orchestrator.convert_one(ConvertRequest(item_key=KEY, vault=vault), lock, workdir)
    value = pdf.stat()
    os.utime(pdf, ns=(value.st_atime_ns, value.st_mtime_ns + 1_000_000))

    with pytest.raises(PipelineError) as exc_info:
        orchestrator.refresh_metadata(
            RefreshRequest(item_key=KEY, vault=vault), lock
        )

    assert exc_info.value.problem.code is ErrorCode.ATTACHMENT_IDENTITY_CHANGED
    assert len(converter.convert_calls) == 1


def test_symlink_corruption_never_skips_when_supported(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    pdf = tmp_path / "source.pdf"
    pdf.write_bytes(b"%PDF-symlink-corruption")
    lock = SimpleWriteLock(tmp_path / "state").acquire(vault, "run-1", "convert")
    converter = _Converter()
    orchestrator = _orchestrator(pdf, _Repository(), converter)
    workdir = _workdir(tmp_path)
    orchestrator.convert_one(ConvertRequest(item_key=KEY, vault=vault), lock, workdir)
    article = vault / "_items" / KEY / "generated" / "article.md"
    outside = tmp_path / "outside.md"
    outside.write_bytes(article.read_bytes())
    article.unlink()
    try:
        article.symlink_to(outside)
    except OSError as exc:
        pytest.skip(f"file symlinks unavailable: {exc}")

    outcome = orchestrator.convert_one(
        ConvertRequest(item_key=KEY, vault=vault), lock, workdir
    )
    assert outcome.kind == "succeeded"
    assert len(converter.convert_calls) == 2
    assert not article.is_symlink()
