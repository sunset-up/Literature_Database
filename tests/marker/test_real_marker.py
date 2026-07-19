import importlib.util
import os
import tempfile
from datetime import UTC, datetime
from pathlib import Path

import psutil
import pytest

from literature_pipeline.conversion.marker_adapter import (
    MarkerAdapter,
    MarkerRuntimeInspector,
    extract_marker_rendered,
)
from literature_pipeline.conversion.model_fingerprint import ModelFingerprintCache
from literature_pipeline.conversion.temp_workdir import TempWorkdir
from literature_pipeline.domain.contracts import LockIdentity, TempWorkdirKind
from tests.fixtures.marker.build_minimal_pdf import build_minimal_pdf
from tests.marker.support import load_marker_artifacts_cache_first

pytestmark = pytest.mark.marker


def test_real_marker_converts_minimal_pdf_cache_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if importlib.util.find_spec("marker") is None:
        pytest.skip("marker-pdf is not installed")
    artifacts = load_marker_artifacts_cache_first(monkeypatch)
    from marker.config.parser import ConfigParser
    from marker.converters.pdf import PdfConverter
    from marker.output import text_from_rendered

    pdf = build_minimal_pdf(tmp_path / "minimal.pdf")
    assert pdf.read_bytes().startswith(b"%PDF-")
    lock = LockIdentity(
        vault=tmp_path / "vault",
        lock_path=tmp_path / "write.lock",
        run_id="marker-smoke",
        pid=os.getpid(),
        process_started_at=datetime.fromtimestamp(psutil.Process().create_time(), UTC),
    )
    run = TempWorkdir.create(
        "marker-smoke", lock, TempWorkdirKind.MARKER_WORKDIR, tmp_path
    )
    marker_dir = run.item_marker_dir("ABCD2345")
    parser = ConfigParser(
        {"output_format": "markdown", "output_dir": "__PIPELINE_ITEM_WORKDIR__"}
    )
    config = parser.generate_config_dict()
    adapter = MarkerAdapter(
        options={"output_format": "markdown"},
        runtime_inspector=MarkerRuntimeInspector(),
        fingerprint_cache=ModelFingerprintCache(tmp_path / "state"),
        converter_factory=lambda: PdfConverter(
            artifact_dict=artifacts,
            processor_list=parser.get_processors(),
            renderer=parser.get_renderer(),
            llm_service=parser.get_llm_service(),
            config=config,
        ),
        output_extractor=lambda rendered: extract_marker_rendered(
            rendered, text_from_rendered
        ),
        artifacts_factory=lambda: artifacts,
        package_version_factory=lambda: "1.10.2",
    )
    result = adapter.convert(pdf, marker_dir)
    assert result.markdown.strip()
    assert isinstance(result.metadata, dict)
    assert result.images
    assert all(isinstance(asset.content, bytes) for asset in result.images)
    forbidden = (str(pdf.resolve()), str(marker_dir.resolve()), tempfile.gettempdir())
    assert all(value.lower() not in result.markdown.lower() for value in forbidden)
    assert all(path.resolve().is_relative_to(run.root.resolve()) for path in run.root.rglob("*"))
