from pathlib import Path
from unittest.mock import Mock

from literature_pipeline.config import Settings
from literature_pipeline.diagnostics.doctor import Doctor
from literature_pipeline.domain.contracts import LockInspection, LockProcessState
from tests.fixtures.zotero.build_fixture import build_zotero_db


def test_public_doctor_reports_supported_real_zotero_schema(tmp_path: Path) -> None:
    database = build_zotero_db(tmp_path / "zotero.sqlite")
    data_dir = tmp_path / "Zotero Data"
    data_dir.mkdir()
    vault = tmp_path / "Vault"
    vault.mkdir()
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
        log_dir=tmp_path / "logs",
        logging_initializer=lambda _settings: (),
    )
    result = doctor.run(vault=vault)
    sqlite_check = next(check for check in result.checks if check.name == "zotero-sqlite")
    assert sqlite_check.ok is True
    assert sqlite_check.code is None
