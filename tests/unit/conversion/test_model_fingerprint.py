import json
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from literature_pipeline.conversion.model_fingerprint import ModelFingerprintCache
from literature_pipeline.domain.errors import ErrorCode, PipelineError
from literature_pipeline.domain.models import ModelRoot


def test_second_resolve_reuses_cached_file_hashes(tmp_path: Path, mocker) -> None:
    model = tmp_path / "model"
    model.mkdir()
    (model / "config.json").write_text("{}", encoding="utf-8")
    (model / "model.safetensors").write_bytes(b"weights")
    cache = ModelFingerprintCache(tmp_path / "state")
    roots = (ModelRoot(root_id="layout", path=model),)
    first = cache.resolve("marker-model", roots)
    spy = mocker.spy(cache, "_hash_file")
    second = cache.resolve("marker-model", roots)
    assert second == first
    spy.assert_not_called()


def test_changed_file_only_rehashes_that_file(tmp_path: Path, mocker) -> None:
    model = tmp_path / "model"
    model.mkdir()
    config = model / "config.json"
    weights = model / "model.safetensors"
    config.write_text("{}", encoding="utf-8")
    weights.write_bytes(b"weights")
    cache = ModelFingerprintCache(tmp_path / "state")
    roots = (ModelRoot(root_id="layout", path=model),)
    cache.resolve("marker-model", roots)
    config.write_text('{"revision":2}', encoding="utf-8")
    spy = mocker.spy(cache, "_hash_file")
    cache.resolve("marker-model", roots)
    assert [call.args[0].name for call in spy.call_args_list] == ["config.json"]


def test_metadata_only_touch_rehashes_but_preserves_content_fingerprint(
    tmp_path: Path, mocker
) -> None:
    model = tmp_path / "model"
    model.mkdir()
    config = model / "config.json"
    config.write_text("{}", encoding="utf-8")
    cache = ModelFingerprintCache(tmp_path / "state")
    roots = (ModelRoot(root_id="layout", path=model),)
    first = cache.resolve("marker-model", roots)
    value = config.stat()
    os.utime(config, ns=(value.st_atime_ns, value.st_mtime_ns + 1_000_000_000))
    spy = mocker.spy(cache, "_hash_file")
    second = cache.resolve("marker-model", roots)
    assert second == first
    assert spy.call_args.args[0] == config


def test_same_bytes_replacement_rehashes_but_preserves_content_fingerprint(
    tmp_path: Path, mocker
) -> None:
    model = tmp_path / "model"
    model.mkdir()
    config = model / "config.json"
    config.write_text("{}", encoding="utf-8")
    cache = ModelFingerprintCache(tmp_path / "state")
    roots = (ModelRoot(root_id="layout", path=model),)
    first = cache.resolve("marker-model", roots)
    config.unlink()
    config.write_text("{}", encoding="utf-8")
    spy = mocker.spy(cache, "_hash_file")
    second = cache.resolve("marker-model", roots)
    assert second == first
    assert spy.call_args.args[0] == config


def test_same_relative_path_in_two_roots_does_not_collide(tmp_path: Path, mocker) -> None:
    layout = tmp_path / "layout"
    recognition = tmp_path / "recognition"
    layout.mkdir()
    recognition.mkdir()
    (layout / "config.json").write_text('{"model":"layout"}', encoding="utf-8")
    (recognition / "config.json").write_text('{"model":"recognition"}', encoding="utf-8")
    roots = (
        ModelRoot(root_id="layout", path=layout),
        ModelRoot(root_id="recognition", path=recognition),
    )
    cache = ModelFingerprintCache(tmp_path / "state")
    first = cache.resolve("marker-model", roots)
    (layout / "config.json").write_text('{"model":"layout-v2"}', encoding="utf-8")
    spy = mocker.spy(cache, "_hash_file")
    second = cache.resolve("marker-model", roots)
    assert first != second
    assert [call.args[0] for call in spy.call_args_list] == [layout / "config.json"]


def test_root_id_changes_aggregate(tmp_path: Path) -> None:
    model = tmp_path / "model"
    model.mkdir()
    (model / "config.json").write_text("{}", encoding="utf-8")
    cache = ModelFingerprintCache(tmp_path / "state")
    first = cache.resolve("marker-model", (ModelRoot(root_id="layout", path=model),))
    second = cache.resolve("marker-model", (ModelRoot(root_id="recognition", path=model),))
    assert first != second


def test_force_rehash_reads_every_file(tmp_path: Path, mocker) -> None:
    model = tmp_path / "model"
    model.mkdir()
    (model / "config.json").write_text("{}", encoding="utf-8")
    cache = ModelFingerprintCache(tmp_path / "state")
    roots = (ModelRoot(root_id="layout", path=model),)
    cache.resolve("marker-model", roots)
    spy = mocker.spy(cache, "_hash_file")
    cache.resolve("marker-model", roots, force_rehash=True)
    assert spy.call_count == 1


def test_file_change_during_hash_retries_from_fresh_metadata(tmp_path: Path, mocker) -> None:
    model = tmp_path / "model"
    model.mkdir()
    config = model / "config.json"
    config.write_text("{}", encoding="utf-8")
    cache = ModelFingerprintCache(tmp_path / "state")
    original = cache._hash_file
    calls = 0

    def change_once(path: Path, root_path: Path) -> str:
        nonlocal calls
        calls += 1
        digest = original(path, root_path)
        if calls == 1:
            path.write_text('{"revision":2}', encoding="utf-8")
        return digest

    mocker.patch.object(cache, "_hash_file", side_effect=change_once)
    result = cache.resolve("marker-model", (ModelRoot(root_id="layout", path=model),))
    assert result.startswith("cache-sha256:")
    assert calls == 2


def test_second_file_change_during_hash_maps_to_structured_error(tmp_path: Path, mocker) -> None:
    model = tmp_path / "model"
    model.mkdir()
    config = model / "config.json"
    config.write_text("{}", encoding="utf-8")
    cache = ModelFingerprintCache(tmp_path / "state")
    original = cache._hash_file
    calls = 0

    def always_change(path: Path, root_path: Path) -> str:
        nonlocal calls
        calls += 1
        digest = original(path, root_path)
        path.write_text(f'{{"revision":{calls}}}', encoding="utf-8")
        return digest

    mocker.patch.object(cache, "_hash_file", side_effect=always_change)
    with pytest.raises(PipelineError) as exc_info:
        cache.resolve("marker-model", (ModelRoot(root_id="layout", path=model),))
    assert exc_info.value.problem.code == ErrorCode.CONVERTER_FINGERPRINT_INVALID
    assert calls == 2


def test_corrupt_cache_is_rebuilt(tmp_path: Path) -> None:
    model = tmp_path / "model"
    model.mkdir()
    (model / "config.json").write_text("{}", encoding="utf-8")
    cache = ModelFingerprintCache(tmp_path / "state")
    roots = (ModelRoot(root_id="layout", path=model),)
    expected = cache.resolve("marker-model", roots)
    cache_file = next((tmp_path / "state" / "model-fingerprints" / "v1").glob("*.json"))
    cache_file.write_text('{"aggregate_sha256":"untrusted"}', encoding="utf-8")
    assert cache.resolve("marker-model", roots) == expected
    assert json.loads(cache_file.read_text(encoding="utf-8"))["schema_version"] == 1


def test_cache_write_uses_fsync_and_replace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    model = tmp_path / "model"
    model.mkdir()
    (model / "config.json").write_text("{}", encoding="utf-8")
    calls: list[str] = []
    original_fsync = os.fsync
    original_replace = os.replace

    def fsync(fd: int) -> None:
        calls.append("fsync")
        original_fsync(fd)

    def replace(source: Path, target: Path) -> None:
        calls.append("replace")
        original_replace(source, target)

    monkeypatch.setattr(os, "fsync", fsync)
    monkeypatch.setattr(os, "replace", replace)
    ModelFingerprintCache(tmp_path / "state").resolve(
        "marker-model", (ModelRoot(root_id="layout", path=model),)
    )
    assert calls[-2:] == ["fsync", "replace"]


def test_native_failures_map_to_converter_fingerprint_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    model = tmp_path / "model"
    model.mkdir()
    (model / "config.json").write_text("{}", encoding="utf-8")

    def fail(path: Path, root_path: Path) -> str:
        raise PermissionError("private path")

    cache = ModelFingerprintCache(tmp_path / "state")
    monkeypatch.setattr(cache, "_hash_file", fail)
    with pytest.raises(PipelineError) as exc_info:
        cache.resolve("marker-model", (ModelRoot(root_id="layout", path=model),))
    assert exc_info.value.problem.code == ErrorCode.CONVERTER_FINGERPRINT_INVALID
    assert "private path" not in exc_info.value.problem.message


def test_missing_model_id_maps_to_model_identity_error(tmp_path: Path) -> None:
    with pytest.raises(PipelineError) as exc_info:
        ModelFingerprintCache(tmp_path / "state").resolve("", ())
    assert exc_info.value.problem.code == ErrorCode.MODEL_IDENTITY_UNAVAILABLE


@pytest.mark.parametrize("create_empty_root", [False, True])
def test_empty_model_set_is_rejected(tmp_path: Path, create_empty_root: bool) -> None:
    roots: tuple[ModelRoot, ...] = ()
    if create_empty_root:
        model = tmp_path / "model"
        model.mkdir()
        roots = (ModelRoot(root_id="layout", path=model),)
    with pytest.raises(PipelineError) as exc_info:
        ModelFingerprintCache(tmp_path / "state").resolve("marker-model", roots)
    assert exc_info.value.problem.code == ErrorCode.CONVERTER_FINGERPRINT_INVALID


def test_concurrent_writers_use_independent_temp_files(tmp_path: Path, monkeypatch) -> None:
    model = tmp_path / "model"
    model.mkdir()
    (model / "config.json").write_text("{}", encoding="utf-8")
    roots = (ModelRoot(root_id="layout", path=model),)
    state = tmp_path / "state"
    barrier = threading.Barrier(2)
    original_replace = os.replace
    temporary_names: list[Path] = []
    lock = threading.Lock()
    replace_lock = threading.Lock()

    def interleaved_replace(source: Path, target: Path) -> None:
        with lock:
            temporary_names.append(Path(source))
        barrier.wait(timeout=5)
        with replace_lock:
            original_replace(source, target)

    monkeypatch.setattr(os, "replace", interleaved_replace)
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [
            pool.submit(ModelFingerprintCache(state).resolve, "marker-model", roots)
            for _ in range(2)
        ]
        results = [future.result(timeout=10) for future in futures]
    assert results[0] == results[1]
    assert len(set(temporary_names)) == 2
    monkeypatch.undo()
    assert ModelFingerprintCache(state).resolve("marker-model", roots) == results[0]


def test_failed_atomic_replace_removes_only_own_temp_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    model = tmp_path / "model"
    model.mkdir()
    (model / "config.json").write_text("{}", encoding="utf-8")
    state = tmp_path / "state"

    def fail_replace(source: Path, target: Path) -> None:
        raise PermissionError("replace denied")

    monkeypatch.setattr(os, "replace", fail_replace)
    with pytest.raises(PipelineError):
        ModelFingerprintCache(state).resolve(
            "marker-model", (ModelRoot(root_id="layout", path=model),)
        )
    cache_dir = state / "model-fingerprints" / "v1"
    assert list(cache_dir.glob("*.tmp")) == []


def test_hash_rechecks_containment_after_scan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    model = tmp_path / "model"
    model.mkdir()
    config = model / "config.json"
    config.write_text("{}", encoding="utf-8")
    outside = tmp_path / "outside.json"
    outside.write_text("{}", encoding="utf-8")
    cache = ModelFingerprintCache(tmp_path / "state")
    original_resolve = Path.resolve
    config_resolves = 0

    def swap_after_scan(path: Path, strict: bool = False) -> Path:
        nonlocal config_resolves
        resolved = original_resolve(path, strict=strict)
        if path == config:
            config_resolves += 1
            if config_resolves > 1:
                return outside
        return resolved

    monkeypatch.setattr(Path, "resolve", swap_after_scan)
    with pytest.raises(PipelineError) as exc_info:
        cache.resolve("marker-model", (ModelRoot(root_id="layout", path=model),))
    assert exc_info.value.problem.code == ErrorCode.CONVERTER_FINGERPRINT_INVALID
