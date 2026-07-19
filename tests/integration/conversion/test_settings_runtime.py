from __future__ import annotations

import logging
import sqlite3
from logging.handlers import RotatingFileHandler
from pathlib import Path

import pytest

from literature_pipeline.cli.dependencies import build_conversion_container
from literature_pipeline.config import Settings
from literature_pipeline.conversion.marker_adapter import build_converter_identity
from literature_pipeline.domain.errors import ErrorCode, PipelineError, WarningCode
from literature_pipeline.domain.models import (
    ConverterIdentity,
    ExternalImagePolicy,
    MarkerResult,
    MarkerRuntimeDescriptor,
)
from literature_pipeline.locking.write_lock import SimpleWriteLock
from literature_pipeline.logging_config import configure_logging
from literature_pipeline.vault.paths import item_directory
from tests.fixtures.zotero.build_fixture import build_zotero_db


def _fixture_paths(tmp_path: Path) -> tuple[Path, Path]:
    database = build_zotero_db(tmp_path / "zotero.sqlite")
    with sqlite3.connect(database) as connection:
        connection.execute(
            "UPDATE itemAttachments SET path = ? WHERE itemID = 3",
            ("storage:paper.pdf",),
        )
        connection.commit()
    data_dir = tmp_path / "zotero-data"
    pdf = data_dir / "storage" / "PDF23456" / "paper.pdf"
    pdf.parent.mkdir(parents=True)
    pdf.write_bytes(b"%PDF-settings-fixture")
    return database, data_dir


def test_environment_settings_reach_test_local_runtime_container(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database, data_dir = _fixture_paths(tmp_path)
    output_root = tmp_path / "custom-output"
    output_root.mkdir()
    monkeypatch.setenv("LITERATURE_PIPELINE_ZOTERO_DB", str(database))
    monkeypatch.setenv("LITERATURE_PIPELINE_ZOTERO_DATA_DIR", str(data_dir))
    monkeypatch.setenv("LITERATURE_PIPELINE_OUTPUT_ROOT", str(output_root))
    monkeypatch.setenv(
        "LITERATURE_PIPELINE_MARKER_OPTIONS_JSON",
        '{"output_format":"markdown","force_ocr":false}',
    )
    monkeypatch.setenv("LITERATURE_PIPELINE_ALLOW_EXTERNAL_IMAGES", "true")
    first = build_conversion_container(
        Settings(_env_file=None), state_root=tmp_path / "state-first"
    )
    try:
        assert item_directory(first.settings.output_root, "ABCD2345") == (
            output_root / "_items" / "ABCD2345"
        )
        assert first.repository.get_item("ABCD2345").item_key == "ABCD2345"
        resolved = first.attachments.resolve("ABCD2345", None)
        assert resolved.attachment.source_path == (
            data_dir / "storage" / "PDF23456" / "paper.pdf"
        )
        allowed = first.normalizer.normalize(
            "![](https://example.test/image.png)\n", ()
        )
        assert [warning.code for warning in allowed.warnings] == [
            WarningCode.EXTERNAL_ASSET_REFERENCE
        ]
    finally:
        first.close()

    monkeypatch.setenv(
        "LITERATURE_PIPELINE_MARKER_OPTIONS_JSON",
        '{"output_format":"markdown","force_ocr":true}',
    )
    monkeypatch.setenv("LITERATURE_PIPELINE_ALLOW_EXTERNAL_IMAGES", "false")
    second = build_conversion_container(
        Settings(_env_file=None), state_root=tmp_path / "state-second"
    )
    try:
        descriptor = MarkerRuntimeDescriptor(
            package_version="1.0",
            model_id="settings-fixture-model",
            model_roots=(),
            effective_options=first.marker_options,
        )
        first_identity = build_converter_identity(
            descriptor,
            "1" * 64,
            options=first.marker_options,
            external_image_policy=ExternalImagePolicy.ALLOW_WITH_WARNING,
        )
        second_identity = build_converter_identity(
            descriptor,
            "1" * 64,
            options=second.marker_options,
            external_image_policy=ExternalImagePolicy.REJECT,
        )
        assert second_identity.fingerprint_sha256 != first_identity.fingerprint_sha256
        with pytest.raises(PipelineError) as exc_info:
            second.normalizer.normalize("![](https://example.test/image.png)\n", ())
        assert exc_info.value.problem.code is ErrorCode.MARKER_OUTPUT_INVALID
    finally:
        second.close()


def test_logging_rotation_settings_reach_real_handler(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log_dir = tmp_path / "logs"
    monkeypatch.setattr(
        "literature_pipeline.logging_config.platformdirs.user_log_path",
        lambda _name: log_dir,
    )
    monkeypatch.setenv("LITERATURE_PIPELINE_LOG_MAX_BYTES", "12345")
    monkeypatch.setenv("LITERATURE_PIPELINE_LOG_BACKUP_COUNT", "7")
    monkeypatch.setenv("LITERATURE_PIPELINE_LOG_RETENTION_DAYS", "5")
    settings = Settings(_env_file=None)

    warnings = configure_logging(settings)
    logger = logging.getLogger("literature_pipeline")
    rotating = next(
        handler for handler in logger.handlers if isinstance(handler, RotatingFileHandler)
    )
    try:
        assert warnings == ()
        assert rotating.maxBytes == 12345
        assert rotating.backupCount == 7
        assert settings.log_retention_days == 5
    finally:
        for handler in tuple(logger.handlers):
            logger.removeHandler(handler)
            handler.close()


def test_container_methods_bind_requests_to_configured_output_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database, data_dir = _fixture_paths(tmp_path)
    output_root = tmp_path / "configured-output"
    output_root.mkdir()
    other_cwd = tmp_path / "other-cwd"
    other_cwd.mkdir()
    monkeypatch.chdir(other_cwd)
    monkeypatch.setenv("LITERATURE_PIPELINE_ZOTERO_DB", str(database))
    monkeypatch.setenv("LITERATURE_PIPELINE_ZOTERO_DATA_DIR", str(data_dir))
    monkeypatch.setenv("LITERATURE_PIPELINE_OUTPUT_ROOT", str(output_root))
    monkeypatch.setattr(
        "literature_pipeline.logging_config.platformdirs.user_log_path",
        lambda _name: tmp_path / "logs",
    )
    container = build_conversion_container(
        Settings(_env_file=None), state_root=tmp_path / "state"
    )

    class FakeConverter:
        def identity(self) -> ConverterIdentity:
            return ConverterIdentity(
                engine="marker",
                package_version="1.0",
                model_id="fixture",
                model_revision="1" * 64,
                config_hash="2" * 64,
                markdown_normalizer_version=1,
                asset_normalizer_version=1,
                frontmatter_schema_version=1,
                output_schema_version=1,
                external_image_policy=ExternalImagePolicy.ALLOW_WITH_WARNING,
                fingerprint_sha256="3" * 64,
            )

        def convert(self, _pdf: Path, _workdir: Path) -> MarkerResult:
            return MarkerResult(markdown="# Bound output\n", metadata={}, images=())

    container.orchestrator.converter = FakeConverter()
    lock = SimpleWriteLock(tmp_path / "lock-state").acquire(
        output_root, "run-1", "convert"
    )
    workdir = tmp_path / "work" / "ABCD2345"
    workdir.mkdir(parents=True)
    try:
        converted = container.convert_one("ABCD2345", lock, workdir)
        refreshed = container.refresh_metadata("ABCD2345", lock)
        assert converted.kind == "succeeded"
        assert refreshed.kind == "succeeded"
        assert (output_root / "_items" / "ABCD2345" / "generated").is_dir()
        assert not (other_cwd / "文献库" / "_items" / "ABCD2345").exists()
    finally:
        container.close()
