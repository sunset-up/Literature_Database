from pathlib import Path

import pytest
from pydantic import ValidationError

from literature_pipeline.config import MarkerOptions, Settings


def test_cli_values_override_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LITERATURE_PIPELINE_OUTPUT_ROOT", "环境目录")

    settings = Settings(output_root="命令目录")

    assert settings.output_root == Path("命令目录")


def test_output_root_defaults_to_literature_library() -> None:
    assert Settings().output_root == Path("文献库")


@pytest.mark.parametrize("value", ["", "  ", "\t\r\n"])
def test_settings_reject_empty_output_root(value: str) -> None:
    with pytest.raises(ValidationError, match="output_root"):
        Settings(output_root=value)


def test_settings_read_plugin_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LITERATURE_PIPELINE_ZOTERO_DB", "C:/Zotero/zotero.sqlite")
    monkeypatch.setenv("LITERATURE_PIPELINE_ZOTERO_DATA_DIR", "C:/Zotero")
    monkeypatch.setenv("LITERATURE_PIPELINE_OUTPUT_ROOT", "环境文献库")
    monkeypatch.setenv("LITERATURE_PIPELINE_LOG_LEVEL", "DEBUG")
    monkeypatch.setenv("LITERATURE_PIPELINE_MARKER_OPTIONS_JSON", '{"force_ocr":true}')
    monkeypatch.setenv("LITERATURE_PIPELINE_ALLOW_EXTERNAL_IMAGES", "false")
    monkeypatch.setenv("LITERATURE_PIPELINE_LOG_MAX_BYTES", "1048576")
    monkeypatch.setenv("LITERATURE_PIPELINE_LOG_BACKUP_COUNT", "7")
    monkeypatch.setenv("LITERATURE_PIPELINE_LOG_RETENTION_DAYS", "30")

    settings = Settings()

    assert settings.zotero_db == Path("C:/Zotero/zotero.sqlite")
    assert settings.zotero_data_dir == Path("C:/Zotero")
    assert settings.output_root == Path("环境文献库")
    assert settings.log_level == "DEBUG"
    assert settings.marker_options_json == (
        '{"disable_image_extraction":false,"force_ocr":true,"output_format":"markdown",'
        '"paginate_output":false,"redo_inline_math":false,"strip_existing_ocr":false}'
    )
    assert settings.allow_external_images is False
    assert settings.log_max_bytes == 1048576
    assert settings.log_backup_count == 7
    assert settings.log_retention_days == 30


def test_settings_read_explicit_runtime_roots(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LITERATURE_PIPELINE_STATE_ROOT", "isolated-state")
    monkeypatch.setenv("LITERATURE_PIPELINE_LOG_ROOT", "isolated-logs")
    monkeypatch.setenv("LITERATURE_PIPELINE_TEMP_ROOT", "isolated-temp")
    settings = Settings(_env_file=None)
    assert settings.state_root == Path("isolated-state")
    assert settings.log_root == Path("isolated-logs")
    assert settings.temp_root == Path("isolated-temp")


def test_settings_read_utf8_dotenv_from_current_directory(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.delenv("LITERATURE_PIPELINE_OUTPUT_ROOT", raising=False)
    monkeypatch.delenv("LITERATURE_PIPELINE_LOG_LEVEL", raising=False)
    (tmp_path / ".env").write_text(
        "LITERATURE_PIPELINE_OUTPUT_ROOT=dotenv 文献库\n"
        "LITERATURE_PIPELINE_LOG_LEVEL=debug\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)

    settings = Settings()

    assert settings.output_root == Path("dotenv 文献库")
    assert settings.log_level == "DEBUG"


def test_marker_options_are_canonical_json() -> None:
    first = Settings(marker_options_json='{"force_ocr":true,"output_format":"markdown"}')
    second = Settings(marker_options_json='{"output_format":"markdown", "force_ocr": true}')

    assert first.marker_options_json == second.marker_options_json


@pytest.mark.parametrize("value", ["debug", " INFO ", "Warning", "error", "critical"])
def test_log_level_is_normalized_to_supported_uppercase(value: str) -> None:
    assert Settings(log_level=value).log_level in {
        "DEBUG",
        "INFO",
        "WARNING",
        "ERROR",
        "CRITICAL",
    }


@pytest.mark.parametrize("value", ["", "trace", "warn", "10"])
def test_log_level_rejects_unsupported_values(value: str) -> None:
    with pytest.raises(ValidationError, match="log_level"):
        Settings(log_level=value)


@pytest.mark.parametrize(
    "value",
    [
        "not-json",
        "[]",
        '{"output_format":"html"}',
        '{"unknown":true}',
        '{"force_ocr":"true"}',
    ],
)
def test_marker_options_reject_invalid_or_non_strict_json(value: str) -> None:
    with pytest.raises(ValidationError, match="marker_options_json"):
        Settings(marker_options_json=value)


def test_marker_options_expose_only_frozen_fields() -> None:
    options = MarkerOptions(
        output_format="markdown",
        force_ocr=True,
        strip_existing_ocr=True,
        redo_inline_math=True,
        disable_image_extraction=True,
        paginate_output=True,
    )

    assert all(options.model_dump().values())


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("log_max_bytes", 0),
        ("log_backup_count", 0),
        ("log_backup_count", 21),
        ("log_retention_days", 0),
        ("log_retention_days", 366),
    ],
)
def test_settings_reject_out_of_range_logging_values(field: str, value: int) -> None:
    with pytest.raises(ValidationError):
        Settings(**{field: value})  # type: ignore[arg-type]
