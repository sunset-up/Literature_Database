import hashlib
import json
from pathlib import Path

import pytest

from literature_pipeline.domain.errors import ErrorCode, WarningCode
from literature_pipeline.vault._directory_handle import ParentDirectoryHandle
from literature_pipeline.vault.frontmatter import split_article
from literature_pipeline.vault.generated_validator import GeneratedOutputValidator
from literature_pipeline.vault.manifest import ManifestStore
from tests.unit.vault.test_manifest import manifest


def _tree(tmp_path: Path, body: bytes = b"![x](assets/image-0001.png)\n"):
    generated = tmp_path / "generated"
    assets = generated / "assets"
    assets.mkdir(parents=True)
    article = b"---\ntitle: T\n---\n\n" + body
    (generated / "article.md").write_bytes(article)
    (assets / "image-0001.png").write_bytes(b"png")
    value = manifest().model_copy(
        update={
            "outputs": manifest().outputs.model_copy(
                update={
                    "article_sha256": hashlib.sha256(article).hexdigest(),
                    "body_sha256": hashlib.sha256(body).hexdigest(),
                    "asset_count": 1,
                }
            )
        }
    )
    (generated / "manifest.json").write_bytes(ManifestStore().serialize(value))
    return generated, value


def test_validator_accepts_complete_tree_and_has_unique_public_responsibility(
    tmp_path: Path,
) -> None:
    generated, value = _tree(tmp_path)
    validator = GeneratedOutputValidator()
    assert {name for name in dir(validator) if not name.startswith("_")} == {"validate"}
    assert validator.validate(generated, value).valid is True
    assert split_article((generated / "article.md").read_bytes()).body.startswith(b"![x]")


@pytest.mark.parametrize(
    ("mutation", "code"),
    [
        ("article", ErrorCode.ARTICLE_HASH_MISMATCH),
        ("body_manifest", ErrorCode.BODY_HASH_MISMATCH),
        ("missing", ErrorCode.MARKER_OUTPUT_INVALID),
        ("unsafe", ErrorCode.MARKER_OUTPUT_INVALID),
    ],
)
def test_validator_rejects_hash_missing_and_unsafe_references(
    tmp_path: Path, mutation: str, code: ErrorCode
) -> None:
    generated, value = _tree(tmp_path)
    if mutation == "article":
        (generated / "article.md").write_bytes((generated / "article.md").read_bytes() + b"x")
    elif mutation == "body_manifest":
        value = value.model_copy(
            update={"outputs": value.outputs.model_copy(update={"body_sha256": "0" * 64})}
        )
        (generated / "manifest.json").write_bytes(ManifestStore().serialize(value))
    elif mutation == "missing":
        (generated / "assets" / "image-0001.png").unlink()
    else:
        body = b"![x](../outside.png)\n"
        article = b"---\ntitle: T\n---\n\n" + body
        (generated / "article.md").write_bytes(article)
        value = value.model_copy(
            update={
                "outputs": value.outputs.model_copy(
                    update={
                        "article_sha256": hashlib.sha256(article).hexdigest(),
                        "body_sha256": hashlib.sha256(body).hexdigest(),
                    }
                )
            }
        )
        (generated / "manifest.json").write_bytes(ManifestStore().serialize(value))
    result = GeneratedOutputValidator().validate(generated, value)
    assert result.valid is False
    assert result.error is not None and result.error.code is code


def test_validator_warns_for_orphan_and_external_assets(tmp_path: Path) -> None:
    body = b"![x](assets/image-0001.png)\n\n![web](https://example.test/x.png)\n"
    generated, value = _tree(tmp_path, body)
    (generated / "assets" / "orphan.png").write_bytes(b"orphan")
    value = value.model_copy(
        update={
            "outputs": value.outputs.model_copy(update={"asset_count": 2}),
            "converter": value.converter.model_copy(
                update={"external_image_policy": "allow_with_warning"}
            ),
        }
    )
    (generated / "manifest.json").write_bytes(ManifestStore().serialize(value))
    result = GeneratedOutputValidator().validate(generated, value)
    assert result.valid is True
    assert {warning.code for warning in result.warnings} == {
        WarningCode.ORPHAN_ASSET_FOUND,
        WarningCode.EXTERNAL_ASSET_REFERENCE,
    }


def test_validator_rejects_asset_symlink_or_reparse(tmp_path: Path, monkeypatch) -> None:
    generated, value = _tree(tmp_path)
    original = ParentDirectoryHandle.read_bytes

    def flagged(handle: ParentDirectoryHandle, name: str) -> bytes:
        if name == "image-0001.png":
            raise OSError("asset is a reparse point")
        return original(handle, name)

    monkeypatch.setattr(ParentDirectoryHandle, "read_bytes", flagged)
    result = GeneratedOutputValidator().validate(generated, value)
    assert result.valid is False
    assert result.error is not None and result.error.code is ErrorCode.MARKER_OUTPUT_INVALID


def test_validator_ignores_image_syntax_inside_code_block(tmp_path: Path) -> None:
    body = b"```md\n![not](../escape.png)\n```\n"
    generated, value = _tree(tmp_path, body)
    result = GeneratedOutputValidator().validate(generated, value)
    assert result.valid is True
    assert result.warnings[0].code is WarningCode.ORPHAN_ASSET_FOUND


def test_validator_parses_html_image_reference(tmp_path: Path) -> None:
    body = b'<img src="assets/image-0001.png" alt="x">\n'
    generated, value = _tree(tmp_path, body)
    assert GeneratedOutputValidator().validate(generated, value).valid is True


def test_validator_rejects_invalid_frontmatter_even_when_hashes_match(tmp_path: Path) -> None:
    generated, value = _tree(tmp_path)
    body = b"Body\n"
    article = b"not-frontmatter\n\n" + body
    (generated / "article.md").write_bytes(article)
    value = value.model_copy(
        update={
            "outputs": value.outputs.model_copy(
                update={
                    "article_sha256": hashlib.sha256(article).hexdigest(),
                    "body_sha256": hashlib.sha256(body).hexdigest(),
                }
            )
        }
    )
    (generated / "manifest.json").write_bytes(ManifestStore().serialize(value))
    result = GeneratedOutputValidator().validate(generated, value)
    assert result.valid is False
    assert result.error is not None
    assert result.error.code is ErrorCode.FRONTMATTER_PARSE_FAILED


@pytest.mark.parametrize(
    "payload",
    [
        b"{",
        b"not-json",
        ManifestStore().serialize(
            manifest().model_copy(
                update={
                    "outputs": manifest().outputs.model_copy(update={"asset_count": 99})
                }
            )
        ),
        json.dumps(manifest().model_dump(mode="json"), indent=2, default=str).encode("utf-8"),
    ],
)
def test_validator_rejects_corrupt_different_or_noncanonical_disk_manifest(
    tmp_path: Path, payload: bytes
) -> None:
    generated, value = _tree(tmp_path)
    (generated / "manifest.json").write_bytes(payload)
    result = GeneratedOutputValidator().validate(generated, value)
    assert result.valid is False
    assert result.error is not None
    assert result.error.code is ErrorCode.MARKER_OUTPUT_INVALID


def test_validator_never_reopens_article_or_manifest_by_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    generated, value = _tree(tmp_path)
    original = Path.read_bytes

    def reject_reopen(path: Path) -> bytes:
        if path.parent == generated and path.name in {"article.md", "manifest.json"}:
            raise AssertionError("unsafe pathname reopen")
        return original(path)

    monkeypatch.setattr(Path, "read_bytes", reject_reopen)
    assert GeneratedOutputValidator().validate(generated, value).valid is True


def test_validator_uses_anchored_assets_directory_and_asset_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    generated, value = _tree(tmp_path)
    original_open_child = ParentDirectoryHandle.open_child
    original_read = ParentDirectoryHandle.read_bytes
    opened: list[str] = []
    read: list[str] = []

    def track_open(handle: ParentDirectoryHandle, name: str) -> ParentDirectoryHandle:
        opened.append(name)
        return original_open_child(handle, name)

    def track_read(handle: ParentDirectoryHandle, name: str) -> bytes:
        read.append(name)
        return original_read(handle, name)

    monkeypatch.setattr(ParentDirectoryHandle, "open_child", track_open)
    monkeypatch.setattr(ParentDirectoryHandle, "read_bytes", track_read)
    assert GeneratedOutputValidator().validate(generated, value).valid is True
    assert opened == ["assets"]
    assert read == ["article.md", "manifest.json", "image-0001.png"]


@pytest.mark.parametrize("component", ["article.md", "manifest.json", "assets", "asset"])
def test_validator_fails_closed_when_component_identity_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, component: str
) -> None:
    generated, value = _tree(tmp_path)
    original_read = ParentDirectoryHandle.read_bytes
    original_open = ParentDirectoryHandle.open_child

    def changed_read(handle: ParentDirectoryHandle, name: str) -> bytes:
        payload = original_read(handle, name)
        expected = "image-0001.png" if component == "asset" else component
        if name == expected:
            raise OSError(f"{component} identity changed after read")
        return payload

    def changed_open(handle: ParentDirectoryHandle, name: str) -> ParentDirectoryHandle:
        child = original_open(handle, name)
        if component == "assets" and name == "assets":
            child.close()
            raise OSError("assets identity changed after open")
        return child

    monkeypatch.setattr(ParentDirectoryHandle, "read_bytes", changed_read)
    monkeypatch.setattr(ParentDirectoryHandle, "open_child", changed_open)
    result = GeneratedOutputValidator().validate(generated, value)
    assert result.valid is False
    assert result.error is not None
    assert result.error.code is ErrorCode.MARKER_OUTPUT_INVALID
