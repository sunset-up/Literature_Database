from __future__ import annotations

import os
import site
import sysconfig
from collections.abc import Mapping
from contextlib import suppress
from pathlib import Path

from literature_pipeline.cli import dependencies
from literature_pipeline.conversion.temp_workdir import TempWorkdir
from literature_pipeline.domain.contracts import TempWorkdirKind
from literature_pipeline.locking.write_lock import SimpleWriteLock
from tests.support.fakes import build_fake_container

FAKE_CLI_GUARD_MESSAGE = (
    "fake CLI is only available from the repository test root "
    "(trusted source checkout required)"
)
FAKE_TEMP_ROOT_MESSAGE = "LITERATURE_PIPELINE_FAKE_TEMP_ROOT is required for repository fake CLI"


def _installed_python_roots() -> tuple[Path, ...]:
    values: list[str] = []
    with suppress(AttributeError):
        values.extend(site.getsitepackages())
    user_site = site.getusersitepackages()
    values.extend([user_site] if isinstance(user_site, str) else user_site)
    paths = sysconfig.get_paths()
    values.extend(paths[name] for name in ("purelib", "platlib") if paths.get(name))
    return tuple(Path(value).resolve() for value in values)


def require_repository_checkout(
    module_file: Path,
    cwd: Path,
    *,
    install_roots: tuple[Path, ...] | None = None,
) -> Path:
    try:
        module = module_file.resolve(strict=True)
        current = cwd.resolve(strict=True)
        repository_root = module.parents[2]
        roots = _installed_python_roots() if install_roots is None else install_roots
        installed = tuple(root.resolve() for root in roots)
        trusted_layout = (
            module.parent == repository_root / "tests" / "support"
            and (repository_root / "pyproject.toml").is_file()
            and (repository_root / "src" / "literature_pipeline").is_dir()
        )
        installed_module = any(
            module == root or module.is_relative_to(root) for root in installed
        )
    except (IndexError, OSError, RuntimeError, ValueError) as exc:
        raise SystemExit(FAKE_CLI_GUARD_MESSAGE) from exc
    if current != repository_root or not trusted_layout or installed_module:
        raise SystemExit(FAKE_CLI_GUARD_MESSAGE)
    return repository_root


def require_fake_temp_root(environ: Mapping[str, str]) -> Path:
    value = environ.get("LITERATURE_PIPELINE_FAKE_TEMP_ROOT")
    if not value:
        raise SystemExit(FAKE_TEMP_ROOT_MESSAGE)
    return Path(value)


def main() -> None:
    require_repository_checkout(Path(__file__), Path.cwd())
    lock_root = Path(os.environ["LITERATURE_PIPELINE_FAKE_LOCK_ROOT"])
    temp_root = require_fake_temp_root(os.environ)
    dependencies.build_container = build_fake_container
    dependencies.build_lock = lambda: SimpleWriteLock(lock_root)
    dependencies.create_marker_workdir = lambda run_id, lock: TempWorkdir.create(
        run_id,
        lock,
        TempWorkdirKind.MARKER_WORKDIR,
        temp_root=temp_root,
    )
    from literature_pipeline.cli.app import main as production_main

    production_main()


if __name__ == "__main__":
    main()
