from __future__ import annotations

import hashlib
import io
import json
import os
import sys
import tempfile
from collections.abc import Callable, Iterator, Mapping, MutableMapping
from contextlib import contextmanager, suppress
from importlib.metadata import version
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, ClassVar, cast

import platformdirs
from PIL import Image

from literature_pipeline.conversion.model_fingerprint import ModelFingerprintCache
from literature_pipeline.conversion.temp_workdir import TempWorkdir
from literature_pipeline.domain.errors import ErrorCode, ErrorProblem, PipelineError
from literature_pipeline.domain.models import (
    ConverterIdentity,
    ExternalImagePolicy,
    MarkerAsset,
    MarkerResult,
    MarkerRuntimeDescriptor,
    ModelRoot,
)

_WORKDIR_CONFIG_TARGETS = {
    "output_dir": "output",
}
VERIFIED_MARKER_WORKDIR_FIELDS = tuple(_WORKDIR_CONFIG_TARGETS)


def _error(
    code: ErrorCode, message: str, suggestion: str, *, retryable: bool = True
) -> PipelineError:
    return PipelineError(
        ErrorProblem(code=code, message=message, suggestion=suggestion, retryable=retryable)
    )


def _canonical(value: object) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode(
        "utf-8"
    )


class MarkerRuntimeInspector:
    REQUIRED_CACHE_ROOTS: ClassVar[Mapping[str, Path]] = {
        "layout_model": Path("layout/2025_09_23"),
        "recognition_model": Path("text_recognition/2025_09_23"),
        "table_rec_model": Path("table_recognition/2025_02_18"),
        "detection_model": Path("text_detection/2025_05_07"),
        "ocr_error_model": Path("ocr_error_detection/2025_02_18"),
    }

    def __init__(
        self,
        cache_resolver: Callable[[str, str], Path | None] | None = None,
        *,
        model_cache_root: Path | None = None,
    ) -> None:
        self._cache_resolver = cache_resolver or self._resolve_huggingface_snapshot
        self._model_cache_root = model_cache_root or (
            Path(platformdirs.user_cache_path("datalab")) / "models"
        )

    def cached_model_roots(self) -> tuple[ModelRoot, ...] | None:
        roots: list[ModelRoot] = []
        for root_id, relative in self.REQUIRED_CACHE_ROOTS.items():
            root = self._model_cache_root / relative
            if not self._complete_s3_cache_root(root):
                return None
            roots.append(ModelRoot(root_id=root_id, path=root.resolve(strict=True)))
        return tuple(roots)

    @staticmethod
    def _complete_s3_cache_root(root: Path) -> bool:
        try:
            resolved = root.resolve(strict=True)
            manifest_path = resolved / "manifest.json"
            payload = json.loads(manifest_path.read_text(encoding="utf-8"))
            if not isinstance(payload, dict):
                return False
            files = payload.get("files")
            if not isinstance(files, list) or not files:
                return False
            names: set[str] = set()
            for value in files:
                if not isinstance(value, str) or not value or "\\" in value:
                    return False
                relative = PurePosixPath(value)
                if (
                    relative.is_absolute()
                    or PureWindowsPath(value).is_absolute()
                    or any(part in {"", ".", ".."} for part in relative.parts)
                ):
                    return False
                target = resolved.joinpath(*relative.parts)
                if target.resolve(strict=True).parent != resolved and not target.resolve(
                    strict=True
                ).is_relative_to(resolved):
                    return False
                if not target.is_file() or target.stat().st_size <= 0:
                    return False
                names.add(relative.as_posix())
            return {"config.json", "model.safetensors"}.issubset(names)
        except (OSError, RuntimeError, UnicodeError, ValueError, json.JSONDecodeError):
            return False

    def describe(
        self,
        *,
        artifacts: Mapping[str, object],
        package_version: str,
        effective_options: dict[str, object],
    ) -> MarkerRuntimeDescriptor:
        identities: list[dict[str, str | None]] = []
        roots: list[ModelRoot] = []
        for artifact_key in sorted(artifacts):
            artifact = artifacts[artifact_key]
            config = self._find_config(artifact)
            name = getattr(config, "_name_or_path", None)
            commit = getattr(config, "_commit_hash", None)
            if not isinstance(name, str) or not name:
                raise _error(
                    ErrorCode.MODEL_IDENTITY_UNAVAILABLE,
                    "Marker model identity is unavailable.",
                    "Run the Marker compatibility diagnostic.",
                )
            model_path = Path(name).expanduser()
            if model_path.exists():
                resolved = model_path.resolve(strict=True)
                identity_name = "local-cache"
            else:
                if not isinstance(commit, str) or not commit:
                    raise _error(
                        ErrorCode.MODEL_IDENTITY_UNAVAILABLE,
                        "Marker model commit identity is unavailable.",
                        "Finish model downloads and rerun the diagnostic.",
                    )
                cached = self._cache_resolver(name, commit)
                if cached is None:
                    raise _error(
                        ErrorCode.MODEL_IDENTITY_UNAVAILABLE,
                        "Marker model cache root is unavailable.",
                        "Finish model downloads and rerun the diagnostic.",
                    )
                resolved = cached.resolve(strict=True)
                identity_name = name
            roots.append(ModelRoot(root_id=artifact_key, path=resolved))
            identities.append(
                {
                    "artifact_key": artifact_key,
                    "repo_id_or_local_kind": identity_name,
                    "commit_hash_or_null": commit if isinstance(commit, str) else None,
                }
            )
        if not roots:
            raise _error(
                ErrorCode.MODEL_IDENTITY_UNAVAILABLE,
                "Marker model identity is unavailable.",
                "Run the Marker compatibility diagnostic.",
            )
        digest = hashlib.sha256(_canonical(identities)).hexdigest()
        return MarkerRuntimeDescriptor(
            package_version=package_version,
            model_id=f"marker-runtime:{digest}",
            model_roots=tuple(roots),
            effective_options=effective_options,
        )

    @staticmethod
    def _resolve_huggingface_snapshot(repo_id: str, commit: str) -> Path | None:
        try:
            from huggingface_hub import scan_cache_dir

            cache = scan_cache_dir()
            for repo in cache.repos:
                if repo.repo_id != repo_id:
                    continue
                for revision in repo.revisions:
                    if revision.commit_hash == commit:
                        return Path(revision.snapshot_path)
        except Exception:
            return None
        return None

    @staticmethod
    def _find_config(artifact: object) -> object | None:
        direct = cast(object | None, getattr(artifact, "config", None))
        if direct is not None:
            return direct
        model_config = cast(
            object | None, getattr(getattr(artifact, "model", None), "config", None)
        )
        if model_config is not None:
            return model_config
        foundation = getattr(artifact, "foundation_predictor", None)
        return cast(object | None, getattr(getattr(foundation, "model", None), "config", None))


def extract_marker_rendered(
    rendered: object,
    text_extractor: Callable[[object], tuple[str, str, Mapping[str, object]]],
) -> tuple[str, dict[str, object], Mapping[str, object]]:
    markdown, _extension, images = text_extractor(rendered)
    metadata = getattr(rendered, "metadata", None)
    if not isinstance(metadata, dict):
        raise _error(
            ErrorCode.MARKER_OUTPUT_INVALID,
            "Marker rendered metadata is invalid.",
            "Run the Marker compatibility diagnostic.",
            retryable=False,
        )
    return markdown, metadata, images


def build_converter_identity(
    descriptor: MarkerRuntimeDescriptor,
    model_revision: str,
    *,
    options: dict[str, object] | None = None,
    external_image_policy: ExternalImagePolicy = ExternalImagePolicy.ALLOW_WITH_WARNING,
) -> ConverterIdentity:
    effective_options = descriptor.effective_options if options is None else options
    config_payload = {
        "options": effective_options,
        "external_image_policy": external_image_policy.value,
    }
    config_hash = hashlib.sha256(_canonical(config_payload)).hexdigest()
    identity_payload = {
        "engine": "marker",
        "package_version": descriptor.package_version,
        "model_id": descriptor.model_id,
        "model_revision": model_revision,
        "options": effective_options,
        "markdown_normalizer_version": 1,
        "asset_normalizer_version": 1,
        "frontmatter_schema_version": 1,
        "output_schema_version": 1,
        "external_image_policy": external_image_policy.value,
    }
    return ConverterIdentity(
        engine="marker",
        package_version=descriptor.package_version,
        model_id=descriptor.model_id,
        model_revision=model_revision,
        config_hash=config_hash,
        markdown_normalizer_version=1,
        asset_normalizer_version=1,
        frontmatter_schema_version=1,
        output_schema_version=1,
        external_image_policy=external_image_policy,
        fingerprint_sha256=hashlib.sha256(_canonical(identity_payload)).hexdigest(),
    )


class MarkerAdapter:
    def __init__(
        self,
        options: dict[str, object],
        runtime_inspector: MarkerRuntimeInspector,
        fingerprint_cache: ModelFingerprintCache,
        converter_factory: Callable[[], Any] | None = None,
        output_extractor: (
            Callable[[Any], tuple[str, dict[str, object], Mapping[str, object]]] | None
        ) = None,
        runtime_descriptor_factory: Callable[[], MarkerRuntimeDescriptor] | None = None,
        artifacts_factory: Callable[[], Mapping[str, object]] | None = None,
        package_version_factory: Callable[[], str] | None = None,
        external_image_policy: ExternalImagePolicy = ExternalImagePolicy.ALLOW_WITH_WARNING,
    ) -> None:
        self._options = options
        self._runtime_inspector = runtime_inspector
        self._fingerprints = fingerprint_cache
        self._converter_factory = converter_factory
        self._output_extractor = output_extractor
        self._runtime_descriptor_factory = runtime_descriptor_factory
        self._artifacts_factory = artifacts_factory
        self._package_version_factory = package_version_factory or (lambda: version("marker-pdf"))
        self._external_image_policy = external_image_policy
        self._converter: Any | None = None
        self._runtime_descriptor: MarkerRuntimeDescriptor | None = None
        self._identity: ConverterIdentity | None = None

    def _load_runtime(self) -> None:
        if self._converter is not None:
            return
        try:
            with self._third_party_output_guard():
                artifacts: Mapping[str, object] | None = None
                if self._converter_factory is None:
                    from marker.config.parser import ConfigParser  # type: ignore[import-untyped]
                    from marker.converters.pdf import PdfConverter  # type: ignore[import-untyped]
                    from marker.models import create_model_dict  # type: ignore[import-untyped]
                    from marker.output import text_from_rendered  # type: ignore[import-untyped]

                    parser_options = dict(self._options)
                    parser_options.setdefault("output_dir", "__PIPELINE_ITEM_WORKDIR__")
                    parser = ConfigParser(parser_options)
                    artifacts = create_model_dict()
                    config = parser.generate_config_dict()
                    config.setdefault("output_dir", "__PIPELINE_ITEM_WORKDIR__")
                    self._converter_factory = lambda: PdfConverter(
                        config=config,
                        artifact_dict=artifacts,
                        processor_list=parser.get_processors(),
                        renderer=parser.get_renderer(),
                        llm_service=parser.get_llm_service(),
                    )
                    self._output_extractor = lambda rendered: extract_marker_rendered(
                        rendered, text_from_rendered
                    )
                elif self._runtime_descriptor_factory is None:
                    artifacts = (
                        self._artifacts_factory() if self._artifacts_factory is not None else {}
                    )
                if self._runtime_descriptor_factory is None:
                    assert artifacts is not None
                    self._runtime_descriptor = self._runtime_inspector.describe(
                        artifacts=artifacts,
                        package_version=self._package_version_factory(),
                        effective_options=self._options,
                    )
                self._converter = self._converter_factory()
                if self._runtime_descriptor_factory is not None:
                    self._runtime_descriptor = self._runtime_descriptor_factory()
        except ImportError as exc:
            raise _error(
                ErrorCode.MARKER_NOT_AVAILABLE,
                "Marker is not available.",
                "Install the Marker runtime dependency.",
            ) from exc
        except PipelineError:
            raise
        except Exception as exc:
            raise _error(
                ErrorCode.MARKER_MODEL_LOAD_FAILED,
                "Marker models could not be loaded.",
                "Run the Marker diagnostic and finish required model downloads.",
            ) from exc

    def identity(self, *, force_rehash: bool = False) -> ConverterIdentity:
        self._load_runtime()
        if self._runtime_descriptor is None:
            raise _error(
                ErrorCode.MODEL_IDENTITY_UNAVAILABLE,
                "Marker model identity is unavailable.",
                "Run the Marker compatibility diagnostic.",
            )
        if self._identity is not None and not force_rehash:
            return self._identity
        revision = self._fingerprints.resolve(
            self._runtime_descriptor.model_id,
            self._runtime_descriptor.model_roots,
            force_rehash=force_rehash,
        )
        self._identity = build_converter_identity(
            self._runtime_descriptor,
            revision,
            options=self._options,
            external_image_policy=self._external_image_policy,
        )
        return self._identity

    def runtime_descriptor(self) -> MarkerRuntimeDescriptor:
        self._load_runtime()
        if self._runtime_descriptor is None:
            raise _error(
                ErrorCode.MODEL_IDENTITY_UNAVAILABLE,
                "Marker model identity is unavailable.",
                "Run the Marker compatibility diagnostic.",
            )
        return self._runtime_descriptor

    def convert(self, pdf_path: Path, workdir: Path) -> MarkerResult:
        self._load_runtime()
        output_extractor = self._output_extractor
        converter = self._converter
        if output_extractor is None or converter is None:
            raise _error(
                ErrorCode.MARKER_OUTPUT_INVALID,
                "Marker output extractor is unavailable.",
                "Run the Marker compatibility diagnostic.",
                retryable=False,
            )
        try:
            controlled = self._require_controlled_item_workdir(workdir)
            with (
                self._third_party_output_guard(),
                self._marker_workdir_guard(controlled, converter),
            ):
                rendered = converter(str(pdf_path))
                markdown, metadata, images = output_extractor(rendered)
            encoded = self._encode_images(images)
            return MarkerResult(markdown=markdown, metadata=metadata, images=encoded)
        except PipelineError:
            raise
        except Exception as exc:
            raise _error(
                ErrorCode.MARKER_CONVERSION_FAILED,
                "Marker conversion failed.",
                "Inspect the diagnostic log and retry the conversion.",
            ) from exc

    @staticmethod
    def _encode_images(images: Mapping[str, object]) -> tuple[MarkerAsset, ...]:
        encoded: list[MarkerAsset] = []
        for index, (name, value) in enumerate(images.items()):
            if isinstance(value, bytes):
                source = io.BytesIO(value)
            else:
                save = getattr(value, "save", None)
                if not callable(save):
                    raise _error(
                        ErrorCode.MARKER_OUTPUT_INVALID,
                        "Marker returned an unsupported image value.",
                        "Run the Marker compatibility diagnostic.",
                        retryable=False,
                    )
                source = io.BytesIO()
                try:
                    save(source, format="PNG", optimize=False, compress_level=9)
                except Exception as exc:
                    raise _error(
                        ErrorCode.MARKER_OUTPUT_INVALID,
                        "Marker image could not be encoded as PNG.",
                        "Run the Marker compatibility diagnostic.",
                        retryable=False,
                    ) from exc
                source.seek(0)
            stream = io.BytesIO()
            try:
                with Image.open(source) as image:
                    image.load()
                    image.save(stream, format="PNG", optimize=False, compress_level=9)
            except Exception as exc:
                raise _error(
                    ErrorCode.MARKER_OUTPUT_INVALID,
                    "Marker image could not be encoded as PNG.",
                    "Run the Marker compatibility diagnostic.",
                    retryable=False,
                ) from exc
            content = stream.getvalue()
            encoded.append(MarkerAsset(original_name=name, content=content, source_index=index))
        return tuple(encoded)

    @staticmethod
    def _require_controlled_item_workdir(workdir: Path) -> Path:
        try:
            return TempWorkdir.validate_item_marker_dir(workdir)
        except (OSError, ValueError) as exc:
            raise _error(
                ErrorCode.MARKER_OUTPUT_INVALID,
                "Marker workdir is not controlled by the pipeline.",
                "Create item workdirs through TempWorkdir.",
                retryable=False,
            ) from exc

    @staticmethod
    @contextmanager
    def _marker_workdir_guard(workdir: Path, converter: object) -> Iterator[None]:
        variables = ("TMP", "TEMP", "TMPDIR")
        previous = {name: os.environ.get(name) for name in variables}
        previous_tempdir = tempfile.tempdir
        previous_cwd = Path.cwd()
        config = getattr(converter, "config", None)
        previous_config: dict[str, object] = {}
        try:
            if isinstance(config, MutableMapping):
                for field, target_name in _WORKDIR_CONFIG_TARGETS.items():
                    if field in config:
                        previous_config[field] = config[field]
                        target = workdir / target_name
                        target.mkdir(exist_ok=True)
                        config[field] = str(target)
            for name in variables:
                os.environ[name] = str(workdir)
            tempfile.tempdir = str(workdir)
            os.chdir(workdir)
            yield
        finally:
            try:
                os.chdir(previous_cwd)
            finally:
                try:
                    tempfile.tempdir = previous_tempdir
                finally:
                    try:
                        if isinstance(config, MutableMapping):
                            for field, value in previous_config.items():
                                config[field] = value
                    finally:
                        for name, value in previous.items():
                            if value is None:
                                os.environ.pop(name, None)
                            else:
                                os.environ[name] = value

    @staticmethod
    @contextmanager
    def _third_party_output_guard() -> Iterator[None]:
        original_stdout = sys.stdout
        duplicated_stdout: int | None = None
        try:
            with suppress(Exception):
                original_stdout.flush()
                sys.stderr.flush()
                duplicated_stdout = os.dup(1)
                os.dup2(2, 1)
            sys.stdout = sys.stderr
            yield
        finally:
            with suppress(Exception):
                sys.stderr.flush()
            sys.stdout = original_stdout
            if duplicated_stdout is not None:
                with suppress(OSError):
                    os.dup2(duplicated_stdout, 1)
                    os.close(duplicated_stdout)
