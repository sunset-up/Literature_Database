from __future__ import annotations

import importlib.util
import os
from collections.abc import Mapping
from pathlib import Path

import platformdirs
import pytest


def require_release_runtime() -> None:
    if os.getenv("LITERATURE_PIPELINE_ALLOW_MODEL_DOWNLOAD") != "1":
        pytest.skip("release E2E requires explicit model download/cache authorization")
    if importlib.util.find_spec("marker") is None:
        pytest.fail("marker-pdf is not installed in the authorized release environment")


def build_release_subprocess_env(
    base: Mapping[str, str],
    *,
    isolation_root: Path,
) -> dict[str, str]:
    environment = dict(base)
    environment.setdefault(
        "MODEL_CACHE_DIR",
        str(Path(platformdirs.user_cache_path("datalab")) / "models"),
    )
    isolated = {
        "LOCALAPPDATA": isolation_root / "local-app-data",
        "APPDATA": isolation_root / "roaming-app-data",
        "XDG_STATE_HOME": isolation_root / "xdg-state",
        "XDG_CACHE_HOME": isolation_root / "xdg-cache",
        "XDG_CONFIG_HOME": isolation_root / "xdg-config",
        "LITERATURE_PIPELINE_STATE_ROOT": isolation_root / "pipeline-state",
        "LITERATURE_PIPELINE_LOG_ROOT": isolation_root / "pipeline-logs",
        "LITERATURE_PIPELINE_TEMP_ROOT": isolation_root / "pipeline-temp",
    }
    for path in isolated.values():
        path.mkdir(parents=True, exist_ok=True)
    environment.update(
        {
            "PYTHONUTF8": "1",
            "PYTHONIOENCODING": "utf-8",
            "PYTHONLEGACYWINDOWSSTDIO": "0",
            **{name: str(path) for name, path in isolated.items()},
        }
    )
    return environment
