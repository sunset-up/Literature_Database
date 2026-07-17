from __future__ import annotations

import os
import runpy
from pathlib import Path

from literature_pipeline.cli import dependencies
from literature_pipeline.domain.contracts import ReleaseResult

root = Path(__file__).resolve().parents[2]
if not (root / "pyproject.toml").is_file():
    raise RuntimeError("entrypoint probe must load from the repository test root")

failure: BaseException = (
    SystemExit(7)
    if os.getenv("LITERATURE_PIPELINE_TEST_PROBE_SYSTEM_EXIT") == "1"
    else RuntimeError("probe")
)
dependencies.build_repository = lambda: (_ for _ in ()).throw(failure)
dependencies.build_container = lambda: (_ for _ in ()).throw(failure)


class ProbeLock:
    def acquire(self, vault: Path, run_id: str, command: str) -> object:
        return object()

    def release(self, lock: object) -> ReleaseResult:
        return ReleaseResult(released=True)


dependencies.build_lock = ProbeLock
runpy.run_module("literature_pipeline", run_name="__main__")
