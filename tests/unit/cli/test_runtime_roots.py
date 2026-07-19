from __future__ import annotations

from pathlib import Path

import pytest

from literature_pipeline.cli import dependencies
from literature_pipeline.config import Settings


def _root_settings(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Settings:
    monkeypatch.setenv("LITERATURE_PIPELINE_STATE_ROOT", str(tmp_path / "state"))
    monkeypatch.setenv("LITERATURE_PIPELINE_LOG_ROOT", str(tmp_path / "logs"))
    monkeypatch.setenv("LITERATURE_PIPELINE_TEMP_ROOT", str(tmp_path / "temp"))
    return Settings(_env_file=None)


def test_lock_and_marker_workdir_use_explicit_runtime_roots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _root_settings(monkeypatch, tmp_path)
    vault = tmp_path / "vault"
    vault.mkdir()
    locks = dependencies.build_lock(settings)
    lock = locks.acquire(vault, "root-probe", "convert")
    try:
        assert settings.state_root is not None
        assert lock.lock_path.is_relative_to(settings.state_root)
        workdir = dependencies.create_marker_workdir("root-probe", lock, settings)
        try:
            assert settings.temp_root is not None
            assert workdir.root.is_relative_to(settings.temp_root)
        finally:
            workdir.cleanup()
    finally:
        locks.release(lock)


def test_doctor_receives_one_settings_root_set(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _root_settings(monkeypatch, tmp_path)
    monkeypatch.setattr(dependencies, "load_settings", lambda: settings)
    doctor = dependencies.build_doctor()
    assert doctor._log_dir == settings.log_root
    assert doctor._temp_root == settings.temp_root
    assert settings.state_root is not None
    assert doctor._write_lock._lock_dir.is_relative_to(settings.state_root)


def test_state_root_helper_uses_explicit_root_without_platformdirs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _root_settings(monkeypatch, tmp_path)
    monkeypatch.setattr(
        dependencies.platformdirs,
        "user_state_path",
        lambda _name: (_ for _ in ()).throw(AssertionError("platformdirs fallback")),
    )
    assert dependencies._state_root(settings) == settings.state_root
