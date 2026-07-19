from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from tests.fixtures.zotero.build_fixture import build_zotero_db

pytestmark = pytest.mark.e2e


def _pdf(path: Path, label: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(f"%PDF-1.4\n% fake e2e source {label}\n%%EOF\n".encode())


@pytest.fixture
def e2e_workspace(tmp_path: Path) -> dict[str, Path | dict[str, str]]:
    db = build_zotero_db(tmp_path / "zotero.sqlite")
    data = tmp_path / "Zotero Data"
    with sqlite3.connect(db) as connection:
        connection.execute(
            "UPDATE itemAttachments SET path = ? WHERE itemID = ?",
            ("storage:paper one.pdf", 3),
        )
        connection.execute(
            "INSERT INTO items VALUES (?, ?, ?, ?)",
            (6, 2, "IJKL2345", "2026-07-10 10:04:00"),
        )
        connection.execute(
            "INSERT INTO itemData VALUES (?, ?, ?)",
            (6, 1, 3),
        )
        connection.execute(
            "INSERT INTO itemAttachments VALUES (?, ?, ?, ?, ?)",
            (6, 2, 0, "application/pdf", "storage:second.pdf"),
        )
    _pdf(data / "storage" / "PDF23456" / "paper one.pdf", "one")
    _pdf(data / "storage" / "IJKL2345" / "second.pdf", "two")
    vault = tmp_path / "Vault 中文 space"
    vault.mkdir()
    state = tmp_path / "fake-state.json"
    fake_temp = tmp_path / "fake-temp"
    general_temp = tmp_path / "user-temp-must-remain-unused"
    env = os.environ.copy()
    env.update(
        {
            "LITERATURE_PIPELINE_ZOTERO_DB": str(db),
            "LITERATURE_PIPELINE_ZOTERO_DATA_DIR": str(data),
            "LITERATURE_PIPELINE_FAKE_STATE": str(state),
            "LITERATURE_PIPELINE_FAKE_RUNTIME_ROOT": str(tmp_path / "runtime"),
            "LITERATURE_PIPELINE_FAKE_LOCK_ROOT": str(tmp_path / "locks"),
            "LITERATURE_PIPELINE_FAKE_TEMP_ROOT": str(fake_temp),
            "HF_HOME": str(tmp_path / "model-cache" / "huggingface"),
            "XDG_CACHE_HOME": str(tmp_path / "model-cache" / "xdg"),
            "TORCH_HOME": str(tmp_path / "model-cache" / "torch"),
            "TMP": str(general_temp),
            "TEMP": str(general_temp),
        }
    )
    return {
        "vault": vault,
        "state": state,
        "env": env,
        "fake_temp": fake_temp,
        "general_temp": general_temp,
    }


def _run(workspace: dict[str, Path | dict[str, str]], *args: str) -> list[dict[str, object]]:
    result = subprocess.run(
        [sys.executable, "-m", "tests.support.fake_cli", *args],
        cwd=Path(__file__).resolve().parents[2],
        env=workspace["env"],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert result.stderr == ""
    return [json.loads(line) for line in result.stdout.splitlines()]


def test_fake_subprocess_convert_then_skip(
    e2e_workspace: dict[str, Path | dict[str, str]],
) -> None:
    vault = e2e_workspace["vault"]
    assert isinstance(vault, Path)
    args = ("convert", "--item-key", "ABCD2345", "--vault", str(vault))
    first = _run(e2e_workspace, *args)
    assert any(row["event"] == "item_succeeded" for row in first)
    article = vault / "_items" / "ABCD2345" / "generated" / "article.md"
    first_hash = hashlib.sha256(article.read_bytes()).hexdigest()

    second = _run(e2e_workspace, *args)
    assert any(row["event"] == "item_skipped" for row in second)
    assert hashlib.sha256(article.read_bytes()).hexdigest() == first_hash
    assert not (vault / "_items" / "ABCD2345" / "generated" / "generated").exists()


def test_fake_batch_reuses_factory_and_isolates_workdirs(
    e2e_workspace: dict[str, Path | dict[str, str]], tmp_path: Path
) -> None:
    vault = e2e_workspace["vault"]
    state_path = e2e_workspace["state"]
    fake_temp = e2e_workspace["fake_temp"]
    general_temp = e2e_workspace["general_temp"]
    assert isinstance(vault, Path)
    assert isinstance(state_path, Path)
    assert isinstance(fake_temp, Path)
    assert isinstance(general_temp, Path)
    request = tmp_path / "batch.json"
    request.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "items": [{"item_key": "ABCD2345"}, {"item_key": "EFGH6789"}],
            }
        ),
        encoding="utf-8",
    )
    rows = _run(
        e2e_workspace,
        "convert-batch",
        "--request-file",
        str(request),
        "--vault",
        str(vault),
    )
    assert [row["event"] for row in rows].count("item_succeeded") == 2
    state = json.loads(state_path.read_text(encoding="utf-8"))
    run_id = next(str(row["run_id"]) for row in rows if row["event"] == "run_started")
    assert state["factory_calls"] == 1
    assert state["marker_imported"] is False
    workdirs = [Path(value) for value in state["workdirs"]]
    assert len(workdirs) == 2 and workdirs[0] != workdirs[1]
    assert all(path.name == "marker" for path in workdirs)
    assert all(not path.is_relative_to(vault) for path in workdirs)
    assert all(path.is_relative_to(fake_temp) for path in workdirs)
    assert {path.parent.name for path in workdirs} == {"ABCD2345", "EFGH6789"}
    assert {path.parent.parent.name for path in workdirs} == {run_id}
    assert not (tmp_path / "model-cache").exists()
    assert not general_temp.exists()


def test_fake_cli_rejects_non_repository_cwd(tmp_path: Path) -> None:
    repository_root = Path(__file__).resolve().parents[2]
    env = os.environ.copy()
    env["PYTHONPATH"] = str(repository_root)
    result = subprocess.run(
        [sys.executable, "-m", "tests.support.fake_cli", "--version"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert result.returncode != 0
    assert "repository test root" in result.stderr
