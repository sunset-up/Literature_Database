from __future__ import annotations

import hashlib
import re
import unicodedata
from collections.abc import Callable
from pathlib import PurePosixPath, PureWindowsPath
from urllib.parse import unquote, urlsplit

from bs4 import BeautifulSoup
from markdown_it import MarkdownIt
from markdown_it.rules_inline import StateInline
from markdown_it.token import Token

from literature_pipeline.domain.base import StrictModel
from literature_pipeline.domain.errors import (
    ErrorCode,
    ErrorProblem,
    PipelineError,
    WarningCode,
    WarningProblem,
)
from literature_pipeline.domain.models import ExternalImagePolicy, MarkerAsset


class NormalizedMarkdown(StrictModel):
    markdown: str
    body_bytes: bytes
    assets: tuple[MarkerAsset, ...]
    missing_assets: tuple[str, ...]
    warnings: tuple[WarningProblem, ...]


def _unsafe_reference() -> PipelineError:
    return PipelineError(
        ErrorProblem(
            code=ErrorCode.MARKER_OUTPUT_INVALID,
            message="Markdown contains an unsafe local asset reference.",
            suggestion="Remove absolute, file://, query-bearing, or escaping asset references.",
            retryable=False,
        )
    )


class MarkerMarkdownNormalizer:
    def __init__(self, external_image_policy: ExternalImagePolicy) -> None:
        self._policy = external_image_policy

    def normalize(self, markdown: str, assets: tuple[MarkerAsset, ...]) -> NormalizedMarkdown:
        try:
            canonical_assets, asset_targets = self._canonicalize_assets(assets)
        except ValueError as exc:
            raise _unsafe_reference() from exc
        missing: set[str] = set()
        external: set[str] = set()

        def normalize_target(target: str) -> str:
            decoded_target = unquote(target)
            parsed = urlsplit(decoded_target)
            scheme = parsed.scheme.lower()
            if scheme in {"http", "https"}:
                if self._policy is ExternalImagePolicy.REJECT:
                    raise _unsafe_reference()
                external.add(decoded_target)
                return decoded_target
            if scheme or parsed.netloc or parsed.query:
                raise _unsafe_reference()
            decoded = parsed.path.replace("\\", "/")
            path = PurePosixPath(decoded)
            if (
                not decoded
                or decoded.startswith("/")
                or PureWindowsPath(decoded).is_absolute()
                or any(part == ".." for part in path.parts)
            ):
                raise _unsafe_reference()
            normalized = path.as_posix()
            if normalized.startswith("./"):
                normalized = normalized[2:]
            lookup = normalized.removeprefix("assets/")
            canonical = asset_targets.get(lookup)
            if canonical is None:
                missing_target = f"assets/{lookup}"
                missing.add(missing_target)
                return missing_target
            return canonical

        parser = MarkdownIt("commonmark")
        # Parse all image destinations so the pipeline, rather than markdown-it's
        # presentation-oriented URL filter, owns the security decision.
        parser.validateLink = lambda _url: True  # type: ignore[assignment]
        parser.inline.ruler.before("image", "obsidian_image", self._obsidian_rule)
        tokens = parser.parse(markdown)
        for token in tokens:
            self._normalize_token(token, normalize_target)
            for child in token.children or []:
                self._normalize_token(child, normalize_target)
        rendered = _MarkdownTokenRenderer().render(tokens)
        warnings = tuple(
            WarningProblem(
                code=WarningCode.EXTERNAL_ASSET_REFERENCE,
                message=f"Markdown retains an external image reference: {target}",
                suggestion=(
                    "Download the image into the generated assets directory for offline use."
                ),
            )
            for target in sorted(external)
        )
        return NormalizedMarkdown(
            markdown=rendered,
            body_bytes=rendered.encode("utf-8"),
            assets=canonical_assets,
            missing_assets=tuple(sorted(missing)),
            warnings=warnings,
        )

    @staticmethod
    def _asset_name(value: str) -> str:
        decoded = unicodedata.normalize("NFC", unquote(value).replace("\\", "/"))
        path = PurePosixPath(decoded)
        if not decoded or path.is_absolute() or any(part == ".." for part in path.parts):
            raise ValueError("Marker asset name must be a safe relative path")
        return path.as_posix().removeprefix("assets/")

    @classmethod
    def _canonicalize_assets(
        cls, assets: tuple[MarkerAsset, ...]
    ) -> tuple[tuple[MarkerAsset, ...], dict[str, str]]:
        entries = [
            (
                cls._asset_name(asset.original_name),
                hashlib.sha256(asset.content).hexdigest(),
                asset.source_index,
                asset,
            )
            for asset in assets
        ]
        digests_by_name: dict[str, set[str]] = {}
        for normalized_name, digest, _source_index, _asset in entries:
            digests_by_name.setdefault(normalized_name, set()).add(digest)
        if any(len(digests) > 1 for digests in digests_by_name.values()):
            raise PipelineError(
                ErrorProblem(
                    code=ErrorCode.AMBIGUOUS_ASSET_REFERENCE,
                    message="Marker returned ambiguous assets with the same normalized name.",
                    suggestion="Regenerate the PDF output with unique image names.",
                    retryable=False,
                )
            )
        entries.sort(key=lambda value: (value[0], value[1], value[2]))
        unique: list[tuple[str, str, int, MarkerAsset]] = []
        seen: set[tuple[str, str]] = set()
        for entry in entries:
            identity = (entry[0], entry[1])
            if identity not in seen:
                seen.add(identity)
                unique.append(entry)
        canonical_assets: list[MarkerAsset] = []
        targets: dict[str, str] = {}
        for index, (normalized_name, _digest, source_index, asset) in enumerate(unique, start=1):
            canonical_name = f"image-{index:04}.png"
            canonical_assets.append(
                MarkerAsset(
                    original_name=canonical_name,
                    content=asset.content,
                    source_index=source_index,
                )
            )
            targets[normalized_name] = f"assets/{canonical_name}"
        return tuple(canonical_assets), targets

    @classmethod
    def _normalize_token(cls, token: Token, normalize_target: Callable[[str], str]) -> None:
        if token.type == "image":
            source = token.attrGet("src")
            if isinstance(source, str):
                token.attrSet("src", normalize_target(source))
        elif token.type in {"html_inline", "html_block"}:
            soup = BeautifulSoup(token.content, "html.parser")
            changed = False
            for image in soup.find_all("img"):
                html_source = image.get("src")
                if not isinstance(html_source, str):
                    continue
                alt = image.get("alt")
                normalized_source = normalize_target(html_source)
                replacement = f"![{alt if isinstance(alt, str) else ''}]({normalized_source})"
                image.replace_with(replacement)
                changed = True
            if changed:
                token.content = str(soup)

    @staticmethod
    def _obsidian_rule(state: StateInline, silent: bool) -> bool:
        start = state.pos
        if not state.src.startswith("![[", start):
            return False
        end = state.src.find("]]", start + 3)
        if end < 0:
            return False
        raw = state.src[start + 3 : end]
        target, separator, alt = raw.partition("|")
        if not target:
            return False
        if not silent:
            token = state.push("image", "img", 0)
            token.attrSet("src", target)
            token.content = alt if separator else ""
            token.children = [Token("text", "", 0, content=token.content)]
        state.pos = end + 2
        return True


class _MarkdownTokenRenderer:
    def __init__(self) -> None:
        self._links: list[tuple[str, str | None]] = []
        self._lists: list[tuple[str, int]] = []

    def render(self, tokens: list[Token]) -> str:
        output: list[str] = []
        for token in tokens:
            self._render_block(token, output)
        return "".join(output).rstrip() + "\n"

    def _render_block(self, token: Token, output: list[str]) -> None:
        kind = token.type
        if kind == "inline":
            output.append(self._render_inline(token.children or []))
        elif kind == "heading_open":
            output.append(f"{token.markup or '#'} ")
        elif kind == "heading_close":
            output.append("\n\n")
        elif kind == "paragraph_close":
            output.append("\n" if self._lists else "\n\n")
        elif kind == "fence":
            fence = token.markup or "```"
            info = token.info.strip()
            content = token.content
            output.append(f"{fence}{info}\n{content}")
            if content and not content.endswith("\n"):
                output.append("\n")
            output.append(f"{fence}\n\n")
        elif kind == "code_block":
            output.append("".join(f"    {line}" for line in token.content.splitlines(True)))
            output.append("\n")
        elif kind == "bullet_list_open":
            self._lists.append(("bullet", 1))
        elif kind == "ordered_list_open":
            start = token.attrGet("start")
            self._lists.append(("ordered", int(start) if isinstance(start, str) else 1))
        elif kind in {"bullet_list_close", "ordered_list_close"}:
            self._lists.pop()
            output.append("\n")
        elif kind == "list_item_open":
            list_kind, counter = self._lists[-1]
            prefix = "- " if list_kind == "bullet" else f"{counter}. "
            output.append("  " * (len(self._lists) - 1) + prefix)
            if list_kind == "ordered":
                self._lists[-1] = (list_kind, counter + 1)
        elif kind == "list_item_close":
            if not output or not output[-1].endswith("\n"):
                output.append("\n")
        elif kind == "blockquote_open":
            output.append("> ")
        elif kind == "blockquote_close":
            output.append("\n")
        elif kind == "hr":
            output.append(f"{token.markup or '---'}\n\n")
        elif kind in {"html_inline", "html_block"}:
            output.append(token.content)
            if kind == "html_block" and not token.content.endswith("\n"):
                output.append("\n")
        elif token.content:
            output.append(token.content)

    def _render_inline(self, tokens: list[Token]) -> str:
        output: list[str] = []
        for token in tokens:
            kind = token.type
            if kind == "text":
                output.append(self._escape_text(token.content))
            elif kind == "softbreak":
                output.append("\n")
            elif kind == "hardbreak":
                output.append("  \n")
            elif kind == "code_inline":
                markup = token.markup or "`"
                output.append(f"{markup}{token.content}{markup}")
            elif kind in {"em_open", "em_close", "strong_open", "strong_close"}:
                output.append(token.markup)
            elif kind == "link_open":
                href = token.attrGet("href")
                title = token.attrGet("title")
                self._links.append(
                    (
                        href if isinstance(href, str) else "",
                        title if isinstance(title, str) else None,
                    )
                )
                output.append("[")
            elif kind == "link_close":
                href, title = self._links.pop()
                suffix = f' "{title}"' if title is not None else ""
                output.append(f"]({href}{suffix})")
            elif kind == "image":
                source = token.attrGet("src")
                alt = self._render_inline(token.children or [])
                output.append(f"![{alt}]({source if isinstance(source, str) else ''})")
            elif kind == "html_inline" or token.content:
                output.append(token.content)
        return "".join(output)

    @staticmethod
    def _escape_text(value: str) -> str:
        escaped = value.replace("\\", "\\\\")
        for character in ("`", "*", "_", "[", "]"):
            escaped = escaped.replace(character, f"\\{character}")
        escaped = re.sub(
            r"(?m)^([ \t]{0,3})(#{1,6}(?=[ \t]|$)|[+-](?=[ \t]|$)|>)",
            r"\1\\\2",
            escaped,
        )
        escaped = re.sub(
            r"(?m)^([ \t]{0,3}\d{1,9})([.)])(?=[ \t]|$)",
            r"\1\\\2",
            escaped,
        )
        return escaped
