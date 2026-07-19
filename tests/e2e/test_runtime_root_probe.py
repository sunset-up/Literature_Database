from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from tests.support.release import build_release_subprocess_env


def test_production_runtime_roots_are_effective_in_subprocess(tmp_path: Path) -> None:
    isolation = tmp_path / "isolation"
    vault = tmp_path / "vault"
    vault.mkdir()
    env = build_release_subprocess_env(os.environ, isolation_root=isolation)
    result = subprocess.run(
        [sys.executable, "-m", "tests.support.runtime_root_probe", str(vault)],
        cwd=Path(__file__).resolve().parents[2],
        env=env,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    payload = json.loads(result.stdout)
    state_root = isolation / "pipeline-state"
    log_root = isolation / "pipeline-logs"
    temp_root = isolation / "pipeline-temp"
    assert Path(payload["lock_path"]).is_relative_to(state_root)
    assert Path(payload["fingerprint_path"]).is_relative_to(state_root)
    assert Path(payload["log_path"]) == log_root / "literature-pipeline.log"
    assert Path(payload["workdir"]).is_relative_to(temp_root)
    assert Path(payload["fingerprint_path"]).is_file()
    assert Path(payload["log_path"]).is_file()
    assert payload["lock_released"] is True
