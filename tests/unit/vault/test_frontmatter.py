from datetime import UTC, datetime

import pytest

from literature_pipeline.domain.errors import ErrorCode, PipelineError
from literature_pipeline.domain.models import ItemMetadata
from literature_pipeline.vault.frontmatter import (
    FRONTMATTER_SOURCE_FIELDS,
    build_frontmatter,
    metadata_fingerprint,
    metadata_fingerprint_payload,
    replace_frontmatter,
    serialize_frontmatter,
    split_article,
)


def metadata(**changes: object) -> ItemMetadata:
    values: dict[str, object] = {
        "item_key": "ABCD2345",
        "title": '中文: "标题"\n第二行',
        "authors": ("Author B", "Author A"),
        "year": "2024",
        "publication": None,
        "doi": " 10.1234/example ",
        "collection_keys": ("CLLC2345", "CLLC6789"),
        "collection_paths": ("炼钢/泡沫渣", "A/B"),
    }
    values.update(changes)
    return ItemMetadata.model_validate(values)


def test_replace_frontmatter_preserves_body_bytes() -> None:
    article = b"---\ntitle: Old\n---\n\nBody\n\n"
    before = split_article(article).body
    updated = replace_frontmatter(article, {"title": "中文: 标题", "authors": ["A"]})
    after = split_article(updated).body
    assert after == before
    assert updated.startswith(b"---\n")


@pytest.mark.parametrize("body", [b"Body\n", b"", b"\nBody\n"])
def test_serialized_frontmatter_has_exact_body_separator(body: bytes) -> None:
    frontmatter_bytes = serialize_frontmatter({"title": "Paper"})
    article_bytes = frontmatter_bytes + b"\n" + body
    assert frontmatter_bytes.endswith(b"---\n")
    assert split_article(article_bytes).body == body
    if body == b"Body\n":
        assert b"---\n\nBody\n" in article_bytes
        assert b"---\n\n\nBody\n" not in article_bytes


@pytest.mark.parametrize(
    "article",
    [
        b"Body only",
        b"---\ntitle: broken",
        b"---\n: bad: yaml\n---\n\nBody",
        b"---\ntitle: Paper\n---\nBody",
    ],
)
def test_missing_or_broken_frontmatter_fails(article: bytes) -> None:
    with pytest.raises(PipelineError) as exc_info:
        split_article(article)
    assert exc_info.value.problem.code == ErrorCode.FRONTMATTER_PARSE_FAILED


def test_empty_body_requires_and_accepts_exact_separator_lf() -> None:
    assert split_article(b"---\ntitle: Paper\n---\n\n").body == b""


def test_windows_newlines_are_normalized_without_changing_owned_body_bytes() -> None:
    parts = split_article(b"---\r\ntitle: Old\r\n---\r\n\r\nBody\r\n")
    assert parts.body == b"Body\n"


def test_frontmatter_and_fingerprint_share_one_field_mapping() -> None:
    item = metadata()
    fields = build_frontmatter(
        item,
        attachment_key="EFGH6789",
        source_sha256="a" * 64,
        converted_at=datetime(2026, 7, 10, 11, tzinfo=UTC),
    )
    payload = metadata_fingerprint_payload(item)
    mapped_output_names = {spec.output_name for spec in FRONTMATTER_SOURCE_FIELDS}
    assert set(payload).issubset(mapped_output_names)
    assert set(payload).issubset(fields)
    assert {name for name in mapped_output_names if fields.get(name) is not None} == set(payload)
    assert fields["authors"] == ["Author B", "Author A"]
    assert fields["doi"] == "10.1234/example"
    assert "publication" not in fields
    assert fields["zotero_collection_keys"] == ["CLLC2345", "CLLC6789"]
    assert fields["zotero_collections"] == ["A/B", "炼钢/泡沫渣"]
    assert {spec.source_name for spec in FRONTMATTER_SOURCE_FIELDS} == (
        set(ItemMetadata.model_fields) - {"item_key"}
    )


def test_collection_order_is_canonical_but_author_order_is_significant() -> None:
    first = metadata()
    reordered_collections = metadata(
        collection_keys=("CLLC6789", "CLLC2345"),
        collection_paths=("A/B", "炼钢/泡沫渣"),
    )
    reordered_authors = metadata(authors=("Author A", "Author B"))
    assert metadata_fingerprint(first) == metadata_fingerprint(reordered_collections)
    assert metadata_fingerprint(first) != metadata_fingerprint(reordered_authors)


def test_serialization_is_stable_utf8_lf_and_omits_none() -> None:
    fields = build_frontmatter(
        metadata(),
        attachment_key="EFGH6789",
        source_sha256="a" * 64,
        converted_at=datetime(2026, 7, 10, 11, tzinfo=UTC),
    )
    first = serialize_frontmatter(fields)
    second = serialize_frontmatter(fields)
    assert first == second
    assert b"\r" not in first
    assert "中文" in first.decode("utf-8")
    assert b"publication:" not in first
    assert first.index(b"title:") < first.index(b"authors:") < first.index(b"year:")
