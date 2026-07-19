from __future__ import annotations

import json
import logging
import sys
from pathlib import Path

from literature_pipeline.cli import dependencies
from literature_pipeline.config import Settings
from literature_pipeline.domain.models import ModelRoot
from literature_pipeline.logging_config import configure_logging


def _reject_fallback(_name: str) -> Path:
    raise AssertionError("platformdirs fallback was used despite explicit roots")


def main() -> None:
    vault = Path(sys.argv[1]).resolve(strict=True)
    settings = Settings(_env_file=None)
    dependencies.platformdirs.user_state_path = _reject_fallback
    import literature_pipeline.logging_config as logging_config

    logging_config.platformdirs.user_log_path = _reject_fallback
    configure_logging(settings)
    logging.getLogger("literature_pipeline").warning("runtime root probe")

    locks = dependencies.build_lock(settings)
    lock = locks.acquire(vault, "runtime-root-probe", "convert")
    workdir = dependencies.create_marker_workdir(
        "runtime-root-probe", lock, settings
    )
    adapter = dependencies._marker_adapter(settings)
    model_root = settings.state_root / "probe-model"  # type: ignore[operator]
    model_root.mkdir(parents=True)
    (model_root / "weights.bin").write_bytes(b"root-probe")
    adapter._fingerprints.resolve(  # type: ignore[attr-defined]
        "runtime-root-probe",
        (ModelRoot(root_id="probe", path=model_root),),
    )
    fingerprint_path = next(
        path
        for path in settings.state_root.rglob("*.json")  # type: ignore[union-attr]
        if "model-fingerprints" in path.parts
    )
    payload = {
        "lock_path": str(lock.lock_path),
        "workdir": str(workdir.root),
        "fingerprint_path": str(fingerprint_path),
        "log_path": str(settings.log_root / "literature-pipeline.log"),  # type: ignore[operator]
    }
    workdir.cleanup()
    locks.release(lock)
    payload["lock_released"] = not lock.lock_path.exists()
    print(json.dumps(payload, ensure_ascii=False))


if __name__ == "__main__":
    main()
