from __future__ import annotations

import base64
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

from literature_pipeline.cli import dependencies
from literature_pipeline.conversion.markdown import MarkerMarkdownNormalizer
from literature_pipeline.conversion.marker_adapter import MarkerAdapter
from literature_pipeline.conversion.orchestrator import ConversionOrchestrator
from literature_pipeline.conversion.output_builder import OutputBuilder
from literature_pipeline.domain.models import (
    ExternalImagePolicy,
    MarkerRuntimeDescriptor,
    ModelRoot,
)
from literature_pipeline.vault.exporter import VaultExporter
from literature_pipeline.vault.generated_validator import GeneratedOutputValidator
from literature_pipeline.vault.manifest import ManifestStore
from literature_pipeline.vault.metadata_sync import MetadataSynchronizer
from literature_pipeline.vault.notes import initialize_notes_after_commit
from literature_pipeline.vault.transaction import TransactionManager
from literature_pipeline.zotero.repository import ZoteroRepository

_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)


class FakeRuntimeInspector:
    def describe(self, **_kwargs: object) -> MarkerRuntimeDescriptor:
        raise AssertionError("the fake adapter must use its injected runtime descriptor")


class FakeFingerprintCache:
    def resolve(
        self,
        model_id: str,
        roots: tuple[ModelRoot, ...],
        force_rehash: bool = False,
    ) -> str:
        del force_rehash
        if model_id != "fake-marker-runtime" or len(roots) != 1:
            raise AssertionError("unexpected fake model identity")
        return "1" * 64


class FakeRenderedConverter:
    def __init__(self, state_path: Path) -> None:
        self._state_path = state_path
        self.config: dict[str, object] = {"output_dir": "__PIPELINE_ITEM_WORKDIR__"}

    def __call__(self, pdf_path: str) -> SimpleNamespace:
        workdir = Path.cwd().resolve(strict=True)
        source = Path(pdf_path).resolve(strict=True)
        if source != workdir / "source.pdf":
            raise AssertionError("fake converter did not receive the stable source copy")
        state = json.loads(self._state_path.read_text(encoding="utf-8"))
        state["workdirs"].append(str(workdir))
        state["marker_imported"] = any(
            name == "marker" or name.startswith("marker.") for name in sys.modules
        )
        self._state_path.write_text(
            json.dumps(state, ensure_ascii=False, sort_keys=True), encoding="utf-8"
        )
        return SimpleNamespace()


def _state_path() -> Path:
    value = os.environ.get("LITERATURE_PIPELINE_FAKE_STATE")
    if not value:
        raise RuntimeError("LITERATURE_PIPELINE_FAKE_STATE is required")
    return Path(value)


def build_fake_container() -> dependencies.ConversionContainer:
    settings = dependencies.load_settings()
    if settings.zotero_db is None or settings.zotero_data_dir is None:
        raise RuntimeError("fake CLI requires Zotero fixture settings")
    state_path = _state_path()
    state_path.write_text(
        json.dumps(
            {"factory_calls": 0, "marker_imported": False, "workdirs": []},
            sort_keys=True,
        ),
        encoding="utf-8",
    )
    runtime_root = Path(os.environ["LITERATURE_PIPELINE_FAKE_RUNTIME_ROOT"])
    runtime_root.mkdir(parents=True, exist_ok=True)

    def converter_factory() -> FakeRenderedConverter:
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["factory_calls"] += 1
        state_path.write_text(json.dumps(state, sort_keys=True), encoding="utf-8")
        return FakeRenderedConverter(state_path)

    descriptor = MarkerRuntimeDescriptor(
        package_version="1.10.2-fake",
        model_id="fake-marker-runtime",
        model_roots=(ModelRoot(root_id="fake", path=runtime_root),),
        effective_options={"output_format": "markdown"},
    )
    converter = MarkerAdapter(
        {"output_format": "markdown"},
        FakeRuntimeInspector(),  # type: ignore[arg-type]
        FakeFingerprintCache(),  # type: ignore[arg-type]
        converter_factory=converter_factory,
        output_extractor=lambda _rendered: (
            "# Deterministic fake\n\n![fixture](fixture.png)\n",
            {"source": "repository-fake"},
            {"fixture.png": _PNG},
        ),
        runtime_descriptor_factory=lambda: descriptor,
    )
    repository = ZoteroRepository(settings.zotero_db)
    attachments = dependencies.ZoteroAttachmentResolver(
        repository, settings.zotero_data_dir / "storage"
    )
    normalizer = MarkerMarkdownNormalizer(ExternalImagePolicy.ALLOW_WITH_WARNING)
    orchestrator = ConversionOrchestrator(
        locks=dependencies.ActiveLockAssertions(),
        paths=dependencies.VaultItemPaths(),
        transactions=TransactionManager(),
        attachments=attachments,
        repository=repository,
        converter=converter,
        manifests=ManifestStore(),
        output_builder=OutputBuilder(normalizer),
        metadata_sync=MetadataSynchronizer(),
        exporter=VaultExporter(),
        generated_validator=GeneratedOutputValidator(),
        clock=dependencies.SystemClock(),
        notes_initializer=initialize_notes_after_commit,
    )
    return dependencies.ConversionContainer(
        settings=settings,
        repository=repository,
        attachments=attachments,
        converter=converter,
        normalizer=normalizer,
        orchestrator=orchestrator,
        marker_options={"output_format": "markdown"},
        startup_warnings=(),
    )
