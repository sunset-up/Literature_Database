import logging
import os
import sys
from collections.abc import Iterator
from contextlib import suppress
from logging.handlers import RotatingFileHandler
from pathlib import Path

import pytest

from literature_pipeline.config import Settings
from literature_pipeline.domain.errors import WarningCode
from literature_pipeline.logging_config import configure_logging


@pytest.fixture(autouse=True)
def restore_literature_pipeline_logger() -> Iterator[None]:
    logger = logging.getLogger("literature_pipeline")
    original_handlers = tuple(logger.handlers)
    original_level = logger.level
    original_propagate = logger.propagate
    yield
    for handler in tuple(logger.handlers):
        if handler not in original_handlers:
            logger.removeHandler(handler)
            with suppress(Exception):
                handler.close()
    logger.handlers[:] = original_handlers
    logger.setLevel(original_level)
    logger.propagate = original_propagate


@pytest.fixture
def isolated_log_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    monkeypatch.setattr(
        "literature_pipeline.logging_config.platformdirs.user_log_path",
        lambda _name: tmp_path,
    )
    return tmp_path


def test_logging_uses_rotating_file_and_stderr_only(isolated_log_dir: Path) -> None:
    settings = Settings(log_max_bytes=12345, log_backup_count=7)

    assert configure_logging(settings) == ()

    handlers = logging.getLogger("literature_pipeline").handlers
    file_handler = next(handler for handler in handlers if isinstance(handler, RotatingFileHandler))
    stream_handlers = [
        handler
        for handler in handlers
        if isinstance(handler, logging.StreamHandler)
        and not isinstance(handler, RotatingFileHandler)
    ]
    assert Path(file_handler.baseFilename) == isolated_log_dir / "literature-pipeline.log"
    assert file_handler.maxBytes == 12345
    assert file_handler.backupCount == 7
    assert [handler.stream for handler in stream_handlers] == [sys.stderr]
    assert all(getattr(handler, "stream", None) is not sys.stdout for handler in handlers)


def test_logging_explicit_root_does_not_consult_platformdirs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log_root = tmp_path / "explicit-logs"
    monkeypatch.setattr(
        "literature_pipeline.logging_config.platformdirs.user_log_path",
        lambda _name: (_ for _ in ()).throw(AssertionError("platformdirs fallback")),
    )
    assert configure_logging(Settings(log_root=log_root)) == ()
    assert (log_root / "literature-pipeline.log").is_file()


def test_logging_removes_expired_rotated_application_logs(
    isolated_log_dir: Path,
) -> None:
    expired = isolated_log_dir / "literature-pipeline.log.1"
    current = isolated_log_dir / "literature-pipeline.log.2"
    unrelated = isolated_log_dir / "another-application.log.1"
    for path in (expired, current, unrelated):
        path.write_text("log", encoding="utf-8")
    now = 2_000_000_000
    os.utime(expired, (now - 10 * 86400, now - 10 * 86400))
    os.utime(current, (now, now))
    os.utime(unrelated, (now - 10 * 86400, now - 10 * 86400))

    configure_logging(Settings(log_retention_days=5), now=now)

    assert not expired.exists()
    assert current.exists()
    assert unrelated.exists()


def test_logging_retention_ignores_non_numeric_application_log_suffix(
    isolated_log_dir: Path,
) -> None:
    rotated = isolated_log_dir / "literature-pipeline.log.1"
    audit = isolated_log_dir / "literature-pipeline.log.audit"
    for path in (rotated, audit):
        path.write_text("log", encoding="utf-8")
    now = 2_000_000_000
    old = now - 10 * 86400
    for path in (rotated, audit):
        os.utime(path, (old, old))

    configure_logging(Settings(log_retention_days=5), now=now)

    assert not rotated.exists()
    assert audit.exists()


def test_logging_retention_ignores_non_ascii_decimal_suffix(isolated_log_dir: Path) -> None:
    rotated = isolated_log_dir / "literature-pipeline.log.\u0661"
    rotated.write_text("log", encoding="utf-8")
    now = 2_000_000_000
    old = now - 10 * 86400
    os.utime(rotated, (old, old))

    configure_logging(Settings(log_retention_days=5), now=now)

    assert rotated.exists()


def test_logging_retention_honors_zero_timestamp(isolated_log_dir: Path) -> None:
    rotated = isolated_log_dir / "literature-pipeline.log.1"
    rotated.write_text("log", encoding="utf-8")
    os.utime(rotated, (1, 1))

    configure_logging(Settings(log_retention_days=1), now=0)

    assert rotated.exists()


def test_logging_rotates_records_and_respects_backup_count(isolated_log_dir: Path) -> None:
    configure_logging(Settings(log_max_bytes=100, log_backup_count=2))
    logger = logging.getLogger("literature_pipeline")

    for index in range(20):
        logger.info("record %s %s", index, "x" * 80)
    for handler in logger.handlers:
        handler.flush()

    assert (isolated_log_dir / "literature-pipeline.log.1").is_file()
    assert (isolated_log_dir / "literature-pipeline.log.2").is_file()
    assert not (isolated_log_dir / "literature-pipeline.log.3").exists()


def test_cleanup_failure_returns_nonblocking_warning(
    monkeypatch: pytest.MonkeyPatch,
    isolated_log_dir: Path,
) -> None:
    def fail_glob(_self: Path, _pattern: str) -> list[Path]:
        raise OSError("private absolute path")

    monkeypatch.setattr(Path, "glob", fail_glob)

    warnings = configure_logging(Settings())

    assert len(warnings) == 1
    assert warnings[0].code is WarningCode.LOG_WRITE_WARNING
    assert warnings[0].retryable is False


def test_log_directory_initialization_failure_keeps_stderr_only(
    monkeypatch: pytest.MonkeyPatch,
    isolated_log_dir: Path,
) -> None:
    def fail_mkdir(
        _self: Path,
        mode: int = 0o777,
        parents: bool = False,
        exist_ok: bool = False,
    ) -> None:
        del mode, parents, exist_ok
        raise OSError("log directory unavailable")

    monkeypatch.setattr(Path, "mkdir", fail_mkdir)

    warnings = configure_logging(Settings())

    assert len(warnings) == 1
    assert warnings[0].code is WarningCode.LOG_WRITE_WARNING
    assert warnings[0].retryable is False
    handlers = logging.getLogger("literature_pipeline").handlers
    assert len(handlers) == 1
    assert isinstance(handlers[0], logging.StreamHandler)
    assert not isinstance(handlers[0], RotatingFileHandler)
    assert handlers[0].stream is sys.stderr
    assert handlers[0].stream is not sys.stdout


def test_cleanup_and_file_initialization_failures_return_one_warning(
    monkeypatch: pytest.MonkeyPatch,
    isolated_log_dir: Path,
) -> None:
    def fail_glob(_self: Path, _pattern: str) -> list[Path]:
        raise OSError("cleanup unavailable")

    def fail_file_handler(*_args: object, **_kwargs: object) -> RotatingFileHandler:
        raise OSError("file logging unavailable")

    monkeypatch.setattr(Path, "glob", fail_glob)
    monkeypatch.setattr(
        "literature_pipeline.logging_config.RotatingFileHandler",
        fail_file_handler,
    )

    warnings = configure_logging(Settings())

    assert len(warnings) == 1
    assert warnings[0].code is WarningCode.LOG_WRITE_WARNING


def test_repeated_configuration_replaces_and_closes_handlers(
    isolated_log_dir: Path,
) -> None:
    configure_logging(Settings())
    logger = logging.getLogger("literature_pipeline")
    previous = tuple(logger.handlers)

    configure_logging(Settings())

    assert len(logger.handlers) == 2
    assert not any(handler in logger.handlers for handler in previous)
    assert all(
        not isinstance(handler, RotatingFileHandler) or handler.stream is None
        for handler in previous
    )


def test_reconfiguration_preserves_foreign_logger_handler(isolated_log_dir: Path) -> None:
    logger = logging.getLogger("literature_pipeline")
    foreign_handler = logging.NullHandler()
    logger.addHandler(foreign_handler)

    configure_logging(Settings())
    configure_logging(Settings())

    assert foreign_handler in logger.handlers
    assert foreign_handler._closed is False
