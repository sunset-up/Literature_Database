from __future__ import annotations

import os
import sys
import tempfile
import types
from datetime import UTC, datetime
from io import BytesIO
from pathlib import Path

import psutil
import pytest
from PIL import Image

from literature_pipeline.conversion.marker_adapter import (
    VERIFIED_MARKER_WORKDIR_FIELDS,
    MarkerAdapter,
    MarkerRuntimeInspector,
    build_converter_identity,
    extract_marker_rendered,
)
from literature_pipeline.conversion.model_fingerprint import ModelFingerprintCache
from literature_pipeline.conversion.temp_workdir import TempWorkdir
from literature_pipeline.domain.contracts import LockIdentity, TempWorkdirKind
from literature_pipeline.domain.errors import ErrorCode, PipelineError
from literature_pipeline.domain.models import (
    ExternalImagePolicy,
    MarkerRuntimeDescriptor,
    ModelRoot,
)


def _lock(tmp_path: Path, run_id: str = "run-1") -> LockIdentity:
    return LockIdentity(
        vault=tmp_path / "vault",
        lock_path=tmp_path / "lock.json",
        run_id=run_id,
        pid=os.getpid(),
        process_started_at=datetime.fromtimestamp(psutil.Process().create_time(), UTC),
    )


def test_only_probed_marker_output_dir_is_routed() -> None:
    assert VERIFIED_MARKER_WORKDIR_FIELDS == ("output_dir",)


def _descriptor(tmp_path: Path) -> MarkerRuntimeDescriptor:
    model = tmp_path / "model"
    model.mkdir(exist_ok=True)
    (model / "config.json").write_text("{}", encoding="utf-8")
    return MarkerRuntimeDescriptor(
        package_version="test",
        model_id="marker-runtime:test",
        model_roots=(ModelRoot(root_id="layout", path=model),),
        effective_options={"output_format": "markdown"},
    )


def _raster_bytes(format: str) -> bytes:
    stream = BytesIO()
    Image.new("RGB", (2, 1), (10, 20, 30)).save(stream, format=format)
    return stream.getvalue()


def test_adapter_loads_converter_once_for_batch(mocker, tmp_path: Path) -> None:
    converter = mocker.Mock(return_value=object())
    factory = mocker.Mock(return_value=converter)
    extractor = mocker.Mock(return_value=("# Paper", {}, {"image.png": _raster_bytes("PNG")}))
    inspector = mocker.Mock()
    adapter = MarkerAdapter(
        options={"output_format": "markdown"},
        runtime_inspector=inspector,
        fingerprint_cache=ModelFingerprintCache(tmp_path / "state"),
        converter_factory=factory,
        output_extractor=extractor,
        runtime_descriptor_factory=lambda: _descriptor(tmp_path),
    )
    pdf = tmp_path / "paper.pdf"
    pdf.write_bytes(b"fixture")
    run = TempWorkdir.create(
        "run-1", _lock(tmp_path), kind=TempWorkdirKind.MARKER_WORKDIR, temp_root=tmp_path
    )

    first = adapter.convert(pdf, run.item_marker_dir("ABCD2345"))
    second = adapter.convert(pdf, run.item_marker_dir("EFGH6789"))

    assert factory.call_count == 1
    assert extractor.call_count == 2
    assert first.images[0].original_name == "image.png"
    assert second.images == first.images
    inspector.describe.assert_not_called()


def test_identity_inspects_and_hashes_only_once(mocker, tmp_path: Path) -> None:
    descriptor = _descriptor(tmp_path)
    inspector = mocker.Mock()
    inspector.describe.return_value = descriptor
    fingerprints = mocker.Mock()
    fingerprints.resolve.return_value = "cache-sha256:" + "a" * 64
    adapter = MarkerAdapter(
        options=descriptor.effective_options,
        runtime_inspector=inspector,
        fingerprint_cache=fingerprints,
        converter_factory=mocker.Mock(return_value=mocker.Mock()),
        output_extractor=mocker.Mock(),
        artifacts_factory=lambda: {"layout": object()},
        package_version_factory=lambda: "test",
    )

    first = adapter.identity()
    second = adapter.identity()

    assert first == second
    inspector.describe.assert_called_once()
    fingerprints.resolve.assert_called_once_with(
        descriptor.model_id, descriptor.model_roots, force_rehash=False
    )


def test_runtime_descriptor_is_captured_before_converter_mutates_artifacts(
    tmp_path: Path,
) -> None:
    model = tmp_path / "model"
    model.mkdir()
    (model / "config.json").write_text("{}", encoding="utf-8")

    class Config:
        _name_or_path = str(model)
        _commit_hash = "commit-1"

    class Artifact:
        config: object = Config()

    artifact = Artifact()

    def build_converter():
        artifact.config = object()
        return lambda _path: object()

    adapter = MarkerAdapter(
        options={"output_format": "markdown"},
        runtime_inspector=MarkerRuntimeInspector(),
        fingerprint_cache=ModelFingerprintCache(tmp_path / "state"),
        converter_factory=build_converter,
        output_extractor=lambda _value: ("# Paper", {}, {}),
        artifacts_factory=lambda: {"layout_model": artifact},
        package_version_factory=lambda: "1.10.2",
    )
    identity = adapter.identity()
    assert identity.model_id.startswith("marker-runtime:")
    assert artifact.config.__class__ is object


def test_force_rehash_reuses_runtime_but_refreshes_fingerprint(mocker, tmp_path: Path) -> None:
    descriptor = _descriptor(tmp_path)
    fingerprints = mocker.Mock()
    fingerprints.resolve.side_effect = ["cache-sha256:" + "a" * 64, "cache-sha256:" + "b" * 64]
    adapter = MarkerAdapter(
        options=descriptor.effective_options,
        runtime_inspector=mocker.Mock(describe=mocker.Mock(return_value=descriptor)),
        fingerprint_cache=fingerprints,
        converter_factory=mocker.Mock(return_value=mocker.Mock()),
        output_extractor=mocker.Mock(),
        artifacts_factory=lambda: {},
        package_version_factory=lambda: "test",
    )
    assert adapter.identity() != adapter.identity(force_rehash=True)
    assert fingerprints.resolve.call_count == 2


def test_runtime_inspector_builds_path_free_stable_model_id(tmp_path: Path) -> None:
    first = tmp_path / "one"
    second = tmp_path / "two"
    first.mkdir()
    second.mkdir()

    class Config:
        def __init__(self, path: Path, commit: str) -> None:
            self._name_or_path = str(path)
            self._commit_hash = commit

    class Artifact:
        def __init__(self, path: Path, commit: str) -> None:
            self.config = Config(path, commit)

    descriptor = MarkerRuntimeInspector().describe(
        artifacts={"zeta": Artifact(second, "rev-2"), "alpha": Artifact(first, "rev-1")},
        package_version="1.10.2",
        effective_options={"output_format": "markdown"},
    )
    assert descriptor.model_id.startswith("marker-runtime:")
    assert str(tmp_path) not in descriptor.model_id
    assert [root.root_id for root in descriptor.model_roots] == ["alpha", "zeta"]


def test_runtime_inspector_supports_surya_foundation_predictor_shape(tmp_path: Path) -> None:
    model_root = tmp_path / "foundation"
    model_root.mkdir()

    class Config:
        _name_or_path = str(model_root)
        _commit_hash = "commit-1"

    class Model:
        config = Config()

    class Foundation:
        model = Model()

    class Artifact:
        foundation_predictor = Foundation()

    descriptor = MarkerRuntimeInspector().describe(
        artifacts={"layout_model": Artifact()}, package_version="1.10.2", effective_options={}
    )
    assert descriptor.model_roots == (ModelRoot(root_id="layout_model", path=model_root),)


def test_real_marker_extractor_maps_extension_to_rendered_metadata() -> None:
    class Rendered:
        def __init__(self) -> None:
            self.metadata = {"page_count": 1}

    images = {"figure.png": object()}
    result = extract_marker_rendered(Rendered(), lambda _rendered: ("# Paper", "md", images))
    assert result == ("# Paper", {"page_count": 1}, images)


def test_runtime_inspector_resolves_huggingface_repo_from_offline_cache(tmp_path: Path) -> None:
    snapshot = tmp_path / "models--org--layout" / "snapshots" / "commit-1"
    snapshot.mkdir(parents=True)

    class Config:
        _name_or_path = "org/layout-model"
        _commit_hash = "commit-1"

    class Artifact:
        config = Config()

    calls: list[tuple[str, str]] = []

    def resolve(repo_id: str, commit: str) -> Path | None:
        calls.append((repo_id, commit))
        return snapshot

    descriptor = MarkerRuntimeInspector(cache_resolver=resolve).describe(
        artifacts={"layout": Artifact()},
        package_version="1.10.2",
        effective_options={},
    )
    assert calls == [("org/layout-model", "commit-1")]
    assert descriptor.model_roots == (ModelRoot(root_id="layout", path=snapshot),)
    assert "org/layout-model" not in descriptor.model_id


def test_runtime_inspector_never_resolves_repo_without_commit() -> None:
    class Config:
        _name_or_path = "org/layout-model"
        _commit_hash = None

    class Artifact:
        config = Config()

    with pytest.raises(PipelineError) as exc_info:
        MarkerRuntimeInspector(cache_resolver=lambda *_args: None).describe(
            artifacts={"layout": Artifact()}, package_version="1.10.2", effective_options={}
        )
    assert exc_info.value.problem.code == ErrorCode.MODEL_IDENTITY_UNAVAILABLE


def test_default_huggingface_cache_failure_is_a_cache_miss(monkeypatch) -> None:
    module = types.ModuleType("huggingface_hub")

    class CacheCorruption(Exception):
        pass

    def fail_scan() -> object:
        raise CacheCorruption("private cache detail")

    module.scan_cache_dir = fail_scan  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "huggingface_hub", module)

    class Config:
        _name_or_path = "org/layout-model"
        _commit_hash = "commit-1"

    class Artifact:
        config = Config()

    with pytest.raises(PipelineError) as exc_info:
        MarkerRuntimeInspector().describe(
            artifacts={"layout": Artifact()}, package_version="1.10.2", effective_options={}
        )
    assert exc_info.value.problem.code == ErrorCode.MODEL_IDENTITY_UNAVAILABLE
    assert "private cache detail" not in exc_info.value.problem.message


def test_controlled_workdir_rejects_owner_run_mismatch(tmp_path: Path) -> None:
    run = TempWorkdir.create("run-1", _lock(tmp_path), TempWorkdirKind.MARKER_WORKDIR, tmp_path)
    marker = run.item_marker_dir("ABCD2345")
    owner_path = run.root / ".owner.json"
    owner_path.write_text(
        owner_path.read_text(encoding="utf-8").replace('"run_id":"run-1"', '"run_id":"other"'),
        encoding="utf-8",
    )
    with pytest.raises(PipelineError) as exc_info:
        MarkerAdapter._require_controlled_item_workdir(marker)
    assert exc_info.value.problem.code == ErrorCode.MARKER_OUTPUT_INVALID


def test_converter_identity_is_canonical_and_policy_sensitive(tmp_path: Path) -> None:
    descriptor = _descriptor(tmp_path)
    first = build_converter_identity(
        descriptor,
        "cache-sha256:" + "a" * 64,
        options={"b": 2, "a": 1},
        external_image_policy=ExternalImagePolicy.REJECT,
    )
    reordered = build_converter_identity(
        descriptor,
        "cache-sha256:" + "a" * 64,
        options={"a": 1, "b": 2},
        external_image_policy=ExternalImagePolicy.REJECT,
    )
    allowed = build_converter_identity(
        descriptor,
        "cache-sha256:" + "a" * 64,
        options={"a": 1, "b": 2},
        external_image_policy=ExternalImagePolicy.ALLOW_WITH_WARNING,
    )
    assert first == reordered
    assert first.config_hash != allowed.config_hash
    assert first.fingerprint_sha256 != allowed.fingerprint_sha256


def test_converter_identity_changes_for_nested_option_value(tmp_path: Path) -> None:
    descriptor = _descriptor(tmp_path)
    first = build_converter_identity(
        descriptor,
        "cache-sha256:" + "a" * 64,
        options={"ocr": {"languages": ["en"]}},
    )
    changed = build_converter_identity(
        descriptor,
        "cache-sha256:" + "a" * 64,
        options={"ocr": {"languages": ["zh"]}},
    )
    assert first.config_hash != changed.config_hash
    assert first.fingerprint_sha256 != changed.fingerprint_sha256


def test_adapter_encodes_pillow_like_images_as_deterministic_png(mocker, tmp_path: Path) -> None:
    descriptor = _descriptor(tmp_path)

    class RecordedImage:
        def __init__(self) -> None:
            self.calls: list[tuple[str, bool, int]] = []

        def save(
            self,
            stream: BytesIO,
            *,
            format: str,
            optimize: bool,
            compress_level: int,
        ) -> None:
            self.calls.append((format, optimize, compress_level))
            Image.new("RGB", (1, 1), (10, 20, 30)).save(stream, format=format)

    image = RecordedImage()
    adapter = MarkerAdapter(
        options=descriptor.effective_options,
        runtime_inspector=mocker.Mock(),
        fingerprint_cache=mocker.Mock(),
        converter_factory=lambda: lambda _path: object(),
        output_extractor=lambda _value: ("# Paper", {}, {"figure": image}),
        runtime_descriptor_factory=lambda: descriptor,
    )
    pdf = tmp_path / "paper.pdf"
    pdf.write_bytes(b"fixture")
    run = TempWorkdir.create("run-1", _lock(tmp_path), TempWorkdirKind.MARKER_WORKDIR, tmp_path)
    result = adapter.convert(pdf, run.item_marker_dir("ABCD2345"))
    assert result.images[0].content.startswith(b"\x89PNG\r\n\x1a\n")
    assert image.calls == [("PNG", False, 9)]


def test_adapter_reencodes_arbitrary_image_bytes_as_png(mocker, tmp_path: Path) -> None:
    descriptor = _descriptor(tmp_path)
    adapter = MarkerAdapter(
        options=descriptor.effective_options,
        runtime_inspector=mocker.Mock(),
        fingerprint_cache=mocker.Mock(),
        converter_factory=lambda: lambda _path: object(),
        output_extractor=lambda _value: (
            "# Paper",
            {},
            {"figure.jpg": _raster_bytes("JPEG")},
        ),
        runtime_descriptor_factory=lambda: descriptor,
    )
    pdf = tmp_path / "paper.pdf"
    pdf.write_bytes(b"fixture")
    run = TempWorkdir.create("run-1", _lock(tmp_path), TempWorkdirKind.MARKER_WORKDIR, tmp_path)

    content = adapter.convert(pdf, run.item_marker_dir("ABCD2345")).images[0].content

    assert content.startswith(b"\x89PNG\r\n\x1a\n")
    with Image.open(BytesIO(content)) as image:
        image.load()
        assert image.format == "PNG"


def test_adapter_rejects_invalid_image_bytes(mocker, tmp_path: Path) -> None:
    descriptor = _descriptor(tmp_path)
    adapter = MarkerAdapter(
        options=descriptor.effective_options,
        runtime_inspector=mocker.Mock(),
        fingerprint_cache=mocker.Mock(),
        converter_factory=lambda: lambda _path: object(),
        output_extractor=lambda _value: ("# Paper", {}, {"figure.png": b"not-an-image"}),
        runtime_descriptor_factory=lambda: descriptor,
    )
    pdf = tmp_path / "paper.pdf"
    pdf.write_bytes(b"fixture")
    run = TempWorkdir.create("run-1", _lock(tmp_path), TempWorkdirKind.MARKER_WORKDIR, tmp_path)

    with pytest.raises(PipelineError) as exc_info:
        adapter.convert(pdf, run.item_marker_dir("ABCD2345"))

    assert exc_info.value.problem.code == ErrorCode.MARKER_OUTPUT_INVALID


def test_adapter_rejects_unsupported_image_output(mocker, tmp_path: Path) -> None:
    descriptor = _descriptor(tmp_path)
    adapter = MarkerAdapter(
        options=descriptor.effective_options,
        runtime_inspector=mocker.Mock(),
        fingerprint_cache=mocker.Mock(),
        converter_factory=lambda: lambda _path: object(),
        output_extractor=lambda _value: ("# Paper", {}, {"figure": object()}),
        runtime_descriptor_factory=lambda: descriptor,
    )
    pdf = tmp_path / "paper.pdf"
    pdf.write_bytes(b"fixture")
    run = TempWorkdir.create("run-1", _lock(tmp_path), TempWorkdirKind.MARKER_WORKDIR, tmp_path)
    with pytest.raises(PipelineError) as exc_info:
        adapter.convert(pdf, run.item_marker_dir("ABCD2345"))
    assert exc_info.value.problem.code == ErrorCode.MARKER_OUTPUT_INVALID


def test_third_party_python_and_native_stdout_are_redirected(mocker, tmp_path: Path, capfd) -> None:
    descriptor = _descriptor(tmp_path)

    def noisy_converter(_path: str) -> object:
        print("python-noise")
        os.write(1, b"native-noise\n")
        return object()

    adapter = MarkerAdapter(
        options=descriptor.effective_options,
        runtime_inspector=mocker.Mock(),
        fingerprint_cache=mocker.Mock(),
        converter_factory=lambda: noisy_converter,
        output_extractor=lambda _value: ("# Paper", {}, {}),
        runtime_descriptor_factory=lambda: descriptor,
    )
    pdf = tmp_path / "paper.pdf"
    pdf.write_bytes(b"fixture")
    run = TempWorkdir.create(
        "run-1", _lock(tmp_path), kind=TempWorkdirKind.MARKER_WORKDIR, temp_root=tmp_path
    )
    adapter.convert(pdf, run.item_marker_dir("ABCD2345"))
    stdout, stderr = capfd.readouterr()
    assert stdout == ""
    assert "python-noise" in stderr
    assert "native-noise" in stderr


def test_verified_marker_output_dir_is_item_scoped_and_restored(mocker, tmp_path: Path) -> None:
    descriptor = _descriptor(tmp_path)

    class Converter:
        def __init__(self) -> None:
            self.config: dict[str, object] = {"output_dir": "original"}
            self.seen: Path | None = None

        def __call__(self, _path: str) -> object:
            self.seen = Path(str(self.config["output_dir"]))
            assert self.seen.is_dir()
            assert Path.cwd().is_relative_to(self.seen.parent)
            return object()

    converter = Converter()
    adapter = MarkerAdapter(
        options=descriptor.effective_options,
        runtime_inspector=mocker.Mock(),
        fingerprint_cache=mocker.Mock(),
        converter_factory=lambda: converter,
        output_extractor=lambda _value: ("# Paper", {}, {}),
        runtime_descriptor_factory=lambda: descriptor,
    )
    pdf = tmp_path / "paper.pdf"
    pdf.write_bytes(b"fixture")
    run = TempWorkdir.create("run-1", _lock(tmp_path), TempWorkdirKind.MARKER_WORKDIR, tmp_path)
    marker_dir = run.item_marker_dir("ABCD2345")
    adapter.convert(pdf, marker_dir)
    assert converter.seen == marker_dir / "output"
    assert converter.config["output_dir"] == "original"


def test_workdir_state_is_restored_even_when_restoring_cwd_fails(
    monkeypatch, tmp_path: Path
) -> None:
    previous_cwd = Path.cwd()
    workdir = tmp_path / "marker"
    workdir.mkdir()
    converter = types.SimpleNamespace(config={"output_dir": "original-output"})
    monkeypatch.setenv("TMP", "original-tmp")
    monkeypatch.delenv("TEMP", raising=False)
    monkeypatch.setenv("TMPDIR", "original-tmpdir")
    monkeypatch.setattr(tempfile, "tempdir", "original-tempdir")
    original_chdir = os.chdir

    def fail_restoring_cwd(path: str | os.PathLike[str]) -> None:
        if Path(path) == previous_cwd:
            raise OSError("cannot restore cwd")
        original_chdir(path)

    monkeypatch.setattr(os, "chdir", fail_restoring_cwd)
    try:
        with (
            pytest.raises(OSError, match="cannot restore cwd"),
            MarkerAdapter._marker_workdir_guard(workdir, converter),
        ):
            assert tempfile.tempdir == str(workdir)
            assert converter.config["output_dir"] == str(workdir / "output")

        assert tempfile.tempdir == "original-tempdir"
        assert converter.config["output_dir"] == "original-output"
        assert os.environ["TMP"] == "original-tmp"
        assert "TEMP" not in os.environ
        assert os.environ["TMPDIR"] == "original-tmpdir"
    finally:
        original_chdir(previous_cwd)
