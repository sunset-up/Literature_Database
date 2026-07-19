import logging
import sys
import time
from contextlib import suppress
from logging.handlers import RotatingFileHandler
from pathlib import Path

import platformdirs

from literature_pipeline.config import Settings
from literature_pipeline.domain.errors import WarningCode, WarningProblem

_LOGGER_NAME = "literature_pipeline"
_LOG_FILENAME = "literature-pipeline.log"
_LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s %(message)s"
_OWNED_HANDLER_ATTRIBUTE = "_literature_pipeline_owned"


def _warning() -> WarningProblem:
    return WarningProblem(
        code=WarningCode.LOG_WRITE_WARNING,
        message="Application logging could not be fully initialized.",
        suggestion="Check the application log directory permissions and available disk space.",
        retryable=False,
    )


def _remove_handlers(logger: logging.Logger) -> None:
    for handler in tuple(logger.handlers):
        if not getattr(handler, _OWNED_HANDLER_ATTRIBUTE, False):
            continue
        logger.removeHandler(handler)
        with suppress(Exception):
            handler.close()


def _mark_owned(handler: logging.Handler) -> None:
    setattr(handler, _OWNED_HANDLER_ATTRIBUTE, True)


def _remove_expired_rotated_logs(log_dir: Path, retention_days: int, now: float) -> None:
    cutoff = now - retention_days * 86400
    for path in log_dir.glob(f"{_LOG_FILENAME}.*"):
        suffix = path.name.removeprefix(f"{_LOG_FILENAME}.")
        if not suffix.isascii() or not suffix.isdecimal() or int(suffix) <= 0:
            continue
        if path.is_file() and path.stat().st_mtime < cutoff:
            path.unlink()


def configure_logging(
    settings: Settings,
    *,
    now: float | None = None,
) -> tuple[WarningProblem, ...]:
    logger = logging.getLogger(_LOGGER_NAME)
    _remove_handlers(logger)
    logger.setLevel(getattr(logging, settings.log_level.upper(), logging.INFO))
    logger.propagate = False

    formatter = logging.Formatter(_LOG_FORMAT)
    stderr_handler = logging.StreamHandler(sys.stderr)
    stderr_handler.setFormatter(formatter)
    _mark_owned(stderr_handler)
    logger.addHandler(stderr_handler)

    warnings: list[WarningProblem] = []
    try:
        log_dir = settings.log_root or Path(
            platformdirs.user_log_path("literature-pipeline")
        )
        log_dir.mkdir(parents=True, exist_ok=True)
        try:
            current_time = time.time() if now is None else now
            _remove_expired_rotated_logs(log_dir, settings.log_retention_days, current_time)
        except OSError:
            warnings.append(_warning())

        file_handler = RotatingFileHandler(
            log_dir / _LOG_FILENAME,
            maxBytes=settings.log_max_bytes,
            backupCount=settings.log_backup_count,
            encoding="utf-8",
        )
        file_handler.setFormatter(formatter)
        _mark_owned(file_handler)
        logger.addHandler(file_handler)
    except OSError:
        warnings.append(_warning())

    return (_warning(),) if warnings else ()
