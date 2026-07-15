import importlib.metadata
import importlib.util
import inspect
import os
from datetime import UTC, datetime
from pathlib import Path

import psutil
import pytest

from literature_pipeline.conversion.marker_adapter import (
    VERIFIED_MARKER_WORKDIR_FIELDS,
    MarkerRuntimeInspector,
)
from literature_pipeline.conversion.temp_workdir import TempWorkdir
from literature_pipeline.domain.contracts import LockIdentity, TempWorkdirKind
from tests.fixtures.marker.build_minimal_pdf import build_minimal_pdf
from tests.marker.support import load_marker_artifacts_cache_first

pytestmark = pytest.mark.marker


def _lock(tmp_path: Path) -> LockIdentity:
    return LockIdentity(
        vault=tmp_path / "vault",
        lock_path=tmp_path / "write.lock",
        run_id="marker-compat",
        pid=os.getpid(),
        process_started_at=datetime.fromtimestamp(psutil.Process().create_time(), UTC),
    )


def test_marker_1102_public_api_and_cache_first_conversion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert VERIFIED_MARKER_WORKDIR_FIELDS == ("output_dir",)
    if importlib.util.find_spec("marker") is None:
        pytest.skip("marker-pdf is not installed")
    assert importlib.metadata.version("marker-pdf") == "1.10.2"
    from marker.config.parser import ConfigParser
    from marker.converters.pdf import PdfConverter
    from marker.output import text_from_rendered

    assert list(inspect.signature(PdfConverter).parameters) == [
        "artifact_dict",
        "processor_list",
        "renderer",
        "llm_service",
        "config",
    ]
    probe_output = tmp_path / "parser-output"
    parser = ConfigParser(
        {"output_format": "markdown", "output_dir": str(probe_output)}
    )
    config = parser.generate_config_dict()
    assert config["output_dir"] == str(probe_output)
    assert parser.get_renderer() == "marker.renderers.markdown.MarkdownRenderer"

    artifacts = load_marker_artifacts_cache_first(monkeypatch)
    assert artifacts
    inspector = MarkerRuntimeInspector()
    for artifact in artifacts.values():
        artifact_config = inspector._find_config(artifact)
        assert artifact_config is not None
        assert getattr(artifact_config, "_name_or_path", None)
        assert hasattr(artifact_config, "_commit_hash")

    pdf = build_minimal_pdf(tmp_path / "minimal.pdf")
    run = TempWorkdir.create(
        "marker-compat", _lock(tmp_path), TempWorkdirKind.MARKER_WORKDIR, tmp_path
    )
    marker_dir = run.item_marker_dir("ABCD2345")
    conversion_parser = ConfigParser(
        {"output_format": "markdown", "output_dir": str(marker_dir)}
    )
    created_output = Path(conversion_parser.get_output_folder(str(pdf))).resolve()
    assert created_output.is_relative_to(marker_dir.resolve())
    converter = PdfConverter(
        artifact_dict=artifacts,
        processor_list=conversion_parser.get_processors(),
        renderer=conversion_parser.get_renderer(),
        llm_service=conversion_parser.get_llm_service(),
        config=conversion_parser.generate_config_dict(),
    )
    rendered = converter(str(pdf))
    markdown, extension, images = text_from_rendered(rendered)
    assert extension == "md"
    assert markdown.strip()
    assert isinstance(images, dict)
    assert images
    assert all(
        isinstance(value, bytes) or callable(getattr(value, "save", None))
        for value in images.values()
    )
    assert all(
        path.resolve().is_relative_to(marker_dir.resolve())
        for path in marker_dir.rglob("*")
    )
