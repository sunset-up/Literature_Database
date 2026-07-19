from pathlib import Path
from unittest.mock import Mock

import pytest

from literature_pipeline.config import Settings
from literature_pipeline.conversion.temp_workdir import TempWorkdir, TempWorkdirOwner
from literature_pipeline.diagnostics.doctor import Doctor
from literature_pipeline.domain.contracts import (
    LockInspection,
    LockProcessState,
    StaleLockClearResult,
    StaleLockStatus,
    StaleLockSuccessCode,
    TempWorkdirKind,
)
from literature_pipeline.domain.errors import (
    ErrorCode,
    PipelineError,
    WarningCode,
    WarningProblem,
)
from tests.fixtures.zotero.build_fixture import build_zotero_db


def _doctor(marker: Mock, write_lock: Mock) -> Doctor:
    checks = {
        name: (lambda: None)
        for name in (
            "runtime",
            "zotero-sqlite",
            "zotero-data-dir",
            "vault",
            "disk-space",
            "write-lock",
            "transaction-residues",
            "log-directory",
        )
    }
    return Doctor(
        marker=marker,
        write_lock=write_lock,
        basic_checks=checks,
        logging_initializer=lambda _settings: (),
    )


def test_basic_doctor_never_loads_or_downloads_marker() -> None:
    marker = Mock()
    doctor = _doctor(marker, Mock())

    result = doctor.run(full=False, allow_model_download=False, rehash_models=False)

    assert result.ok is True
    assert {check.name for check in result.checks} >= {
        "marker-import",
        "zotero-sqlite",
        "transaction-residues",
    }
    marker.load.assert_not_called()
    marker.download.assert_not_called()


def test_full_without_cached_models_reports_download_required() -> None:
    marker = Mock()
    marker.models_present.return_value = False
    doctor = _doctor(marker, Mock())

    result = doctor.run(full=True, allow_model_download=False, rehash_models=False)

    check = next(row for row in result.checks if row.name == "marker-models")
    assert result.ok is False
    assert check.ok is False
    assert check.code is ErrorCode.MARKER_MODEL_DOWNLOAD_REQUIRED
    marker.download.assert_not_called()
    marker.load.assert_not_called()


def test_authorized_full_downloads_then_loads_and_rehashes() -> None:
    marker = Mock()
    marker.models_present.side_effect = [False, True]
    doctor = _doctor(marker, Mock())

    result = doctor.run(full=True, allow_model_download=True, rehash_models=True)

    assert result.ok is True
    marker.download.assert_called_once_with()
    marker.load.assert_called_once()
    assert marker.load.call_args.kwargs["force_rehash"] is True


def test_download_failure_is_a_failed_check() -> None:
    marker = Mock()
    marker.models_present.return_value = False
    marker.download.side_effect = OSError("private cache path")
    doctor = _doctor(marker, Mock())

    result = doctor.run(full=True, allow_model_download=True, rehash_models=False)

    check = next(row for row in result.checks if row.name == "marker-models")
    assert check.code is ErrorCode.MARKER_MODEL_DOWNLOAD_FAILED
    assert "private cache path" not in check.message


def test_rehash_requires_full() -> None:
    with pytest.raises(PipelineError) as exc_info:
        _doctor(Mock(), Mock()).run(full=False, allow_model_download=False, rehash_models=True)

    assert exc_info.value.problem.code is ErrorCode.INVALID_REQUEST


def test_model_download_requires_full() -> None:
    with pytest.raises(PipelineError) as exc_info:
        _doctor(Mock(), Mock()).run(full=False, allow_model_download=True, rehash_models=False)

    assert exc_info.value.problem.code is ErrorCode.INVALID_REQUEST


def test_clear_stale_lock_delegates_and_maps_result(tmp_path: Path) -> None:
    write_lock = Mock()
    write_lock.clear_stale.return_value = StaleLockClearResult(
        status=StaleLockStatus.STALE_LOCK_CLEARED,
        code=StaleLockSuccessCode.STALE_WRITE_LOCK_CLEARED,
    )
    doctor = _doctor(Mock(), write_lock)

    result = doctor.run(
        vault=tmp_path,
        full=False,
        allow_model_download=False,
        rehash_models=False,
        clear_stale_lock=True,
    )

    write_lock.clear_stale.assert_called_once_with(tmp_path)
    check = next(row for row in result.checks if row.name == "clear-stale-lock")
    assert check.ok is True


def test_basic_check_failure_stays_inside_checks() -> None:
    marker = Mock()
    doctor = Doctor(
        marker=marker,
        write_lock=Mock(),
        basic_checks={"zotero-sqlite": lambda: ErrorCode.ZOTERO_DB_UNREADABLE},
    )

    result = doctor.run(full=False)

    assert result.ok is False
    assert result.checks[1].code is ErrorCode.ZOTERO_DB_UNREADABLE


def test_default_basic_doctor_exposes_every_required_check(tmp_path: Path) -> None:
    database = tmp_path / "zotero.sqlite"
    database.write_bytes(b"not a sqlite database")
    data_dir = tmp_path / "Zotero Data"
    data_dir.mkdir()
    vault = tmp_path / "Vault 文献"
    vault.mkdir()
    log_dir = tmp_path / "logs"
    write_lock = Mock()
    write_lock.inspect.return_value = LockInspection(
        exists=False,
        valid_metadata=False,
        process_state=LockProcessState.MISSING,
    )
    doctor = Doctor(
        marker=Mock(),
        write_lock=write_lock,
        settings=Settings(
            zotero_db=database,
            zotero_data_dir=data_dir,
            output_root=vault,
        ),
        log_dir=log_dir,
    )

    result = doctor.run(vault=vault)

    assert {check.name for check in result.checks} == {
        "marker-import",
        "runtime",
        "zotero-sqlite",
        "zotero-data-dir",
        "vault",
        "disk-space",
        "write-lock",
        "transaction-residues",
        "log-directory",
        "log-retention",
    }
    assert next(row for row in result.checks if row.name == "zotero-sqlite").code is (
        ErrorCode.ZOTERO_DB_UNREADABLE
    )
    write_lock.inspect.assert_called_once_with(vault)


def test_zotero_sqlite_check_accepts_real_supported_fixture(tmp_path: Path) -> None:
    database = build_zotero_db(tmp_path / "zotero.sqlite")
    doctor = Doctor(
        marker=Mock(),
        write_lock=Mock(),
        settings=Settings(zotero_db=database),
        basic_checks={},
    )
    assert doctor._zotero_sqlite_check() is None


def test_full_uses_owned_diagnostic_workdir_and_cleans_it(tmp_path: Path) -> None:
    marker = Mock()
    marker.models_present.return_value = True
    observed: list[Path] = []

    def load(*, force_rehash: bool, workdir: Path) -> None:
        assert force_rehash is False
        owner = TempWorkdirOwner.model_validate_json(
            (workdir / ".owner.json").read_bytes()
        )
        assert owner.kind is TempWorkdirKind.DIAGNOSTIC_WORKDIR
        observed.append(workdir)

    marker.load.side_effect = load
    doctor = Doctor(
        marker=marker,
        write_lock=Mock(),
        basic_checks={},
        temp_root=tmp_path,
        run_id=lambda: "doctor-run",
        logging_initializer=lambda _settings: (),
    )

    result = doctor.run(full=True)

    assert result.ok is True
    assert len(observed) == 1
    assert not observed[0].exists()


def test_full_cleanup_failure_retains_diagnostic_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    marker = Mock()
    marker.models_present.return_value = True
    monkeypatch.setattr(TempWorkdir, "cleanup", lambda _self: False)
    doctor = Doctor(
        marker=marker,
        write_lock=Mock(),
        basic_checks={},
        temp_root=tmp_path,
        run_id=lambda: "doctor-retained",
        logging_initializer=lambda _settings: (),
    )

    doctor.run(full=True)

    owner = tmp_path / "literature-pipeline" / "doctor-retained" / ".owner.json"
    assert owner.is_file()


def test_log_retention_warning_is_exposed_in_frozen_doctor_check() -> None:
    warning = WarningProblem(
        code=WarningCode.LOG_WRITE_WARNING,
        message="Log retention cleanup failed.",
        suggestion="Inspect log permissions.",
    )
    doctor = Doctor(
        marker=Mock(),
        write_lock=Mock(),
        basic_checks={},
        logging_initializer=lambda _settings: (warning,),
    )

    result = doctor.run()

    check = next(row for row in result.checks if row.name == "log-retention")
    assert check.ok is False
    assert "LOG_WRITE_WARNING" in check.message
