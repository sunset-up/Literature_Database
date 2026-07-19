from __future__ import annotations

from pathlib import Path

import pytest

from tests.support import fake_cli


def _checkout(root: Path) -> Path:
    (root / "tests" / "support").mkdir(parents=True)
    (root / "src" / "literature_pipeline").mkdir(parents=True)
    (root / "pyproject.toml").write_text("[project]\nname='fixture'\n", encoding="utf-8")
    module = root / "tests" / "support" / "fake_cli.py"
    module.write_text("# fixture\n", encoding="utf-8")
    return module


def test_fake_cli_guard_accepts_only_matching_trusted_checkout(tmp_path: Path) -> None:
    root = tmp_path / "checkout"
    module = _checkout(root)
    assert fake_cli.require_repository_checkout(module, root, install_roots=()) == root


@pytest.mark.parametrize("missing", ["pyproject.toml", "src/literature_pipeline"])
def test_fake_cli_guard_requires_repository_markers(tmp_path: Path, missing: str) -> None:
    root = tmp_path / "checkout"
    module = _checkout(root)
    target = root / missing
    if target.is_dir():
        target.rmdir()
    else:
        target.unlink()
    with pytest.raises(SystemExit, match="trusted source checkout required"):
        fake_cli.require_repository_checkout(module, root, install_roots=())


def test_fake_cli_guard_rejects_module_under_simulated_site_packages(tmp_path: Path) -> None:
    installed_root = tmp_path / "site-packages"
    module = _checkout(installed_root)
    with pytest.raises(SystemExit, match="trusted source checkout required"):
        fake_cli.require_repository_checkout(
            module,
            installed_root,
            install_roots=(installed_root,),
        )


def test_fake_cli_guard_rejects_non_repository_cwd_with_stable_text(tmp_path: Path) -> None:
    root = tmp_path / "checkout"
    module = _checkout(root)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    with pytest.raises(SystemExit) as exc:
        fake_cli.require_repository_checkout(module, elsewhere, install_roots=())
    assert str(exc.value) == fake_cli.FAKE_CLI_GUARD_MESSAGE


def test_fake_temp_root_is_required_and_never_falls_back_to_general_tmp(
    tmp_path: Path,
) -> None:
    general_tmp = tmp_path / "user-temp"
    fake_tmp = tmp_path / "fake-temp"
    with pytest.raises(SystemExit, match="FAKE_TEMP_ROOT is required"):
        fake_cli.require_fake_temp_root({"TMP": str(general_tmp)})
    assert fake_cli.require_fake_temp_root(
        {
            "TMP": str(general_tmp),
            "TEMP": str(general_tmp),
            "LITERATURE_PIPELINE_FAKE_TEMP_ROOT": str(fake_tmp),
        }
    ) == fake_tmp
