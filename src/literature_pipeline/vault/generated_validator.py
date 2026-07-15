from __future__ import annotations

import hashlib
from pathlib import Path, PurePosixPath, PureWindowsPath
from urllib.parse import unquote, urlsplit

from bs4 import BeautifulSoup
from markdown_it import MarkdownIt
from markdown_it.token import Token

from literature_pipeline.domain.contracts import ValidationResult
from literature_pipeline.domain.errors import (
    ErrorCode,
    ErrorProblem,
    PipelineError,
    WarningCode,
    WarningProblem,
)
from literature_pipeline.vault._directory_handle import ParentDirectoryHandle
from literature_pipeline.vault.frontmatter import split_article
from literature_pipeline.vault.manifest import Manifest, ManifestStore


def _invalid(code: ErrorCode, message: str) -> ValidationResult:
    return ValidationResult(
        valid=False,
        error=ErrorProblem(
            code=code,
            message=message,
            suggestion="Regenerate the generated output before promotion.",
            retryable=False,
        ),
    )


class GeneratedOutputValidator:
    def validate(self, generated_dir: Path, manifest: Manifest) -> ValidationResult:
        try:
            with ParentDirectoryHandle.open(generated_dir) as root_handle:
                root_handle.verify_path(generated_dir)
                article = root_handle.read_bytes("article.md")
                root_handle.verify_path(generated_dir)
                disk_manifest_bytes = root_handle.read_bytes("manifest.json")
                root_handle.verify_path(generated_dir)
                disk_manifest = Manifest.model_validate_json(disk_manifest_bytes)
                canonical_manifest = ManifestStore().serialize(manifest)
                if disk_manifest != manifest or disk_manifest_bytes != canonical_manifest:
                    return _invalid(
                        ErrorCode.MARKER_OUTPUT_INVALID,
                        "On-disk manifest does not exactly match the supplied manifest.",
                    )
                assets_path = generated_dir / "assets"
                with root_handle.open_child("assets") as assets_handle:
                    assets_handle.verify_path(assets_path)
                    asset_names = assets_handle.list_names()
                    assets_handle.verify_path(assets_path)
                    for name in asset_names:
                        assets_handle.read_bytes(name)
                        assets_handle.verify_path(assets_path)
                root_handle.verify_path(generated_dir)
            if hashlib.sha256(article).hexdigest() != manifest.outputs.article_sha256:
                return _invalid(
                    ErrorCode.ARTICLE_HASH_MISMATCH, "Article hash does not match manifest."
                )
            parts = split_article(article)
            if hashlib.sha256(parts.body).hexdigest() != manifest.outputs.body_sha256:
                return _invalid(
                    ErrorCode.BODY_HASH_MISMATCH, "Article body hash does not match manifest."
                )
            assets = set(asset_names)
            if len(assets) != manifest.outputs.asset_count:
                return _invalid(
                    ErrorCode.MARKER_OUTPUT_INVALID, "Asset count does not match manifest."
                )
            local, external, unsafe = self._references(parts.body.decode("utf-8"))
            if unsafe:
                return _invalid(
                    ErrorCode.MARKER_OUTPUT_INVALID, "Markdown contains unsafe asset references."
                )
            referenced: set[str] = set()
            for reference in local:
                name = reference.removeprefix("assets/")
                if name not in assets:
                    return _invalid(
                        ErrorCode.MARKER_OUTPUT_INVALID, "Markdown references a missing asset."
                    )
                referenced.add(name)
            warnings: list[WarningProblem] = []
            if external:
                if manifest.converter.external_image_policy == "reject":
                    return _invalid(
                        ErrorCode.MARKER_OUTPUT_INVALID, "External images are rejected by policy."
                    )
                for reference in sorted(external):
                    warnings.append(
                        WarningProblem(
                            code=WarningCode.EXTERNAL_ASSET_REFERENCE,
                            message=f"Markdown retains an external image reference: {reference}",
                            suggestion="Download the image into generated assets for offline use.",
                        )
                    )
            for name in sorted(assets - referenced):
                warnings.append(
                    WarningProblem(
                        code=WarningCode.ORPHAN_ASSET_FOUND,
                        message=f"Generated asset is not referenced: assets/{name}",
                        suggestion="Review the conversion output before removing orphan assets.",
                    )
                )
            return ValidationResult(valid=True, warnings=tuple(warnings))
        except (OSError, RuntimeError, UnicodeError, ValueError, PipelineError) as exc:
            if isinstance(exc, PipelineError):
                return ValidationResult(valid=False, error=exc.problem)
            return _invalid(
                ErrorCode.MARKER_OUTPUT_INVALID, "Generated output is unavailable or unsafe."
            )

    @classmethod
    def _references(cls, markdown: str) -> tuple[set[str], set[str], set[str]]:
        local: set[str] = set()
        external: set[str] = set()
        unsafe: set[str] = set()
        parser = MarkdownIt("commonmark")
        parser.validateLink = lambda _url: True  # type: ignore[assignment]
        for token in parser.parse(markdown):
            cls._collect(token, local, external, unsafe)
            for child in token.children or []:
                cls._collect(child, local, external, unsafe)
        return local, external, unsafe

    @classmethod
    def _collect(cls, token: Token, local: set[str], external: set[str], unsafe: set[str]) -> None:
        targets: list[str] = []
        if token.type == "image":
            source = token.attrGet("src")
            if isinstance(source, str):
                targets.append(source)
        elif token.type in {"html_inline", "html_block"}:
            targets.extend(
                str(image.get("src"))
                for image in BeautifulSoup(token.content, "html.parser").find_all("img")
                if isinstance(image.get("src"), str)
            )
        for target in targets:
            decoded = unquote(target)
            parsed = urlsplit(decoded)
            if parsed.scheme.lower() in {"http", "https"}:
                external.add(decoded)
                continue
            path_text = parsed.path.replace("\\", "/")
            path = PurePosixPath(path_text)
            if (
                parsed.scheme
                or parsed.netloc
                or parsed.query
                or not path_text
                or path.is_absolute()
                or PureWindowsPath(path_text).is_absolute()
                or any(part == ".." for part in path.parts)
                or len(path.parts) != 2
                or path.parts[0] != "assets"
            ):
                unsafe.add(decoded)
            else:
                local.add(path.as_posix())
