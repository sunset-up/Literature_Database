from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from tests.fixtures.marker.build_minimal_pdf import build_minimal_pdf
from tests.fixtures.zotero.build_fixture import build_zotero_db
from tests.support.release import build_release_subprocess_env, require_release_runtime

pytestmark = [pytest.mark.e2e, pytest.mark.marker, pytest.mark.release]


def _events(result: subprocess.CompletedProcess[str]) -> list[dict[str, object]]:
    return [json.loads(line) for line in result.stdout.splitlines()]


def test_real_cli_marker_pipeline_converts_then_skips(tmp_path: Path) -> None:
    require_release_runtime()

    db = build_zotero_db(tmp_path / "zotero.sqlite")
    data_dir = tmp_path / "Zotero Data"
    with sqlite3.connect(db) as connection:
        connection.execute(
            "UPDATE itemAttachments SET path = ? WHERE itemID = ?",
            ("storage:release-fixture.pdf", 3),
        )
    build_minimal_pdf(
        data_dir / "storage" / "PDF23456" / "release-fixture.pdf"
    )
    vault = tmp_path / "Release Vault"
    vault.mkdir()
    env = build_release_subprocess_env(
        os.environ,
        isolation_root=tmp_path / "pipeline-platformdirs",
    )
    env.update(
        {
            "LITERATURE_PIPELINE_ZOTERO_DB": str(db),
            "LITERATURE_PIPELINE_ZOTERO_DATA_DIR": str(data_dir),
        }
    )
    command = [
        sys.executable,
        "-m",
        "literature_pipeline",
        "convert",
        "--item-key",
        "ABCD2345",
        "--vault",
        str(vault),
    ]

    first = subprocess.run(
        command, check=True, capture_output=True, text=True, encoding="utf-8", env=env
    )
    assert any(row["event"] == "item_succeeded" for row in _events(first))
    generated = vault / "_items" / "ABCD2345" / "generated"
    article = generated / "article.md"
    assert article.is_file()
    assert (generated / "assets").is_dir()
    assert (generated / "manifest.json").is_file()
    assert not (generated / "generated").exists()
    first_hash = hashlib.sha256(article.read_bytes()).hexdigest()

    second = subprocess.run(
        command, check=True, capture_output=True, text=True, encoding="utf-8", env=env
    )
    assert any(row["event"] == "item_skipped" for row in _events(second))
    assert hashlib.sha256(article.read_bytes()).hexdigest() == first_hash
    state_root = Path(env["LITERATURE_PIPELINE_STATE_ROOT"])
    log_root = Path(env["LITERATURE_PIPELINE_LOG_ROOT"])
    temp_root = Path(env["LITERATURE_PIPELINE_TEMP_ROOT"])
    assert (log_root / "literature-pipeline.log").is_file()
    assert any((state_root / "model-fingerprints").rglob("*.json"))
    assert temp_root.is_dir()
