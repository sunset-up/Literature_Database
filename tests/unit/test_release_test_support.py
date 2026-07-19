from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

from tests.support import release


def test_release_runtime_skips_only_without_authorization(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("LITERATURE_PIPELINE_ALLOW_MODEL_DOWNLOAD", raising=False)
    monkeypatch.setattr(importlib.util, "find_spec", lambda _name: None)
    with pytest.raises(pytest.skip.Exception, match="explicit model"):
        release.require_release_runtime()


def test_release_runtime_fails_when_authorized_but_marker_is_not_installed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LITERATURE_PIPELINE_ALLOW_MODEL_DOWNLOAD", "1")
    monkeypatch.setattr(importlib.util, "find_spec", lambda _name: None)
    with pytest.raises(pytest.fail.Exception, match=r"marker-pdf.*not installed"):
        release.require_release_runtime()


def test_release_runtime_accepts_authorized_installed_marker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LITERATURE_PIPELINE_ALLOW_MODEL_DOWNLOAD", "1")
    monkeypatch.setattr(importlib.util, "find_spec", lambda _name: object())
    release.require_release_runtime()


def test_release_child_environment_forces_utf8_and_isolates_platformdirs(
    tmp_path: Path,
) -> None:
    isolation_root = tmp_path / "pipeline-platformdirs"
    result = release.build_release_subprocess_env(
        {
            "PYTHONUTF8": "0",
            "PYTHONIOENCODING": "cp1252",
            "PYTHONLEGACYWINDOWSSTDIO": "1",
            "HF_HOME": "shared-authorized-model-cache",
            "MODEL_CACHE_DIR": "shared-authorized-surya-cache",
            "KEEP": "value",
        },
        isolation_root=isolation_root,
    )
    assert result["PYTHONUTF8"] == "1"
    assert result["PYTHONIOENCODING"] == "utf-8"
    assert result["PYTHONLEGACYWINDOWSSTDIO"] == "0"
    assert result["KEEP"] == "value"
    assert result["HF_HOME"] == "shared-authorized-model-cache"
    assert result["MODEL_CACHE_DIR"] == "shared-authorized-surya-cache"
    expected = {
        "LOCALAPPDATA": isolation_root / "local-app-data",
        "APPDATA": isolation_root / "roaming-app-data",
        "XDG_STATE_HOME": isolation_root / "xdg-state",
        "XDG_CACHE_HOME": isolation_root / "xdg-cache",
        "XDG_CONFIG_HOME": isolation_root / "xdg-config",
    }
    assert {name: result[name] for name in expected} == {
        name: str(path) for name, path in expected.items()
    }
    assert all(path.is_dir() for path in expected.values())
    assert len(set(result[name] for name in expected)) == len(expected)
    pipeline_roots = {
        "LITERATURE_PIPELINE_STATE_ROOT": isolation_root / "pipeline-state",
        "LITERATURE_PIPELINE_LOG_ROOT": isolation_root / "pipeline-logs",
        "LITERATURE_PIPELINE_TEMP_ROOT": isolation_root / "pipeline-temp",
    }
    assert {name: result[name] for name in pipeline_roots} == {
        name: str(path) for name, path in pipeline_roots.items()
    }
    assert all(path.is_dir() for path in pipeline_roots.values())


def test_release_environment_keeps_model_cache_outside_pipeline_isolation(
    tmp_path: Path,
) -> None:
    isolation_root = tmp_path / "pipeline-platformdirs"
    result = release.build_release_subprocess_env({}, isolation_root=isolation_root)
    assert not Path(result["MODEL_CACHE_DIR"]).is_relative_to(isolation_root)
    assert "HF_HOME" not in result
