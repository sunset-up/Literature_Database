import pytest
from markdown_it import MarkdownIt

from literature_pipeline.conversion.markdown import MarkerMarkdownNormalizer
from literature_pipeline.domain.errors import ErrorCode, PipelineError, WarningCode
from literature_pipeline.domain.models import ExternalImagePolicy, MarkerAsset


def test_code_fence_image_syntax_is_ignored() -> None:
    result = MarkerMarkdownNormalizer(ExternalImagePolicy.REJECT).normalize(
        "```md\n![x](../escape.png)\n```", ()
    )
    assert "![x](../escape.png)" in result.markdown


def test_html_and_obsidian_images_become_canonical_markdown() -> None:
    result = MarkerMarkdownNormalizer(ExternalImagePolicy.REJECT).normalize(
        '<img src="assets/a%20b.png">\n![[assets/a b.png]]',
        (MarkerAsset(original_name="a b.png", content=b"png", source_index=0),),
    )
    assert result.markdown.count("![") == 2
    assert result.missing_assets == ()
    assert result.body_bytes == result.markdown.encode("utf-8")
    assert "<img" not in result.markdown
    assert "<p>" not in result.markdown


def test_ordinary_markdown_remains_markdown_not_html() -> None:
    source = (
        "# Heading\n\nA **bold** and *emphasized* [link](https://example.test).\n\n"
        "- first\n- second\n\n```python\nprint('x')\n```\n"
    )
    result = MarkerMarkdownNormalizer(ExternalImagePolicy.REJECT).normalize(source, ())
    assert "# Heading" in result.markdown
    assert "**bold**" in result.markdown
    assert "*emphasized*" in result.markdown
    assert "[link](https://example.test)" in result.markdown
    assert "- first" in result.markdown
    assert "```python" in result.markdown
    assert "<h1>" not in result.markdown
    assert "<p>" not in result.markdown


def test_renderer_preserves_escapes_nested_lists_blockquote_links_and_code() -> None:
    source = (
        r"Escaped \*literal\* and [link](https://example.test)."
        "\n\n"
        "> Quoted `code`.\n\n"
        "- outer\n  - inner\n\n"
        "```text\n*fence literal*\n```\n"
    )
    result = MarkerMarkdownNormalizer(ExternalImagePolicy.REJECT).normalize(source, ())
    assert r"\*literal\*" in result.markdown
    assert "[link](https://example.test)" in result.markdown
    assert "> Quoted `code`." in result.markdown
    assert "- outer" in result.markdown
    assert "  - inner" in result.markdown
    assert "```text\n*fence literal*\n```" in result.markdown
    reparsed = MarkdownIt("commonmark").parse(result.markdown)
    token_types = [token.type for token in reparsed]
    child_types = [child.type for token in reparsed for child in (token.children or [])]
    assert token_types.count("blockquote_open") == 1
    assert token_types.count("bullet_list_open") == 2
    assert token_types.count("fence") == 1
    assert child_types.count("link_open") == 1
    assert "em_open" not in child_types


@pytest.mark.parametrize(
    ("source", "literal"),
    [
        (r"\# literal heading", "# literal heading"),
        (r"\- literal hyphen", "- literal hyphen"),
        (r"\+ literal plus", "+ literal plus"),
        (r"\> literal quote", "> literal quote"),
        (r"1\. literal ordered item", "1. literal ordered item"),
    ],
)
def test_renderer_keeps_escaped_block_markers_literal(source: str, literal: str) -> None:
    result = MarkerMarkdownNormalizer(ExternalImagePolicy.REJECT).normalize(source, ())

    reparsed = MarkdownIt("commonmark").parse(result.markdown)

    assert reparsed[0].type == "paragraph_open"
    assert reparsed[1].children is not None
    assert [child.type for child in reparsed[1].children] == ["text"]
    assert reparsed[1].children[0].content == literal


def test_assets_are_sorted_deduplicated_and_rewritten_deterministically() -> None:
    first = MarkerAsset(original_name="z.png", content=b"z", source_index=2)
    duplicate = MarkerAsset(original_name="a b.png", content=b"a", source_index=3)
    preferred = MarkerAsset(original_name="assets/a%20b.png", content=b"a", source_index=1)
    source = "![a](assets/a%20b.png)\n<img src='z.png'>\n![[assets/a b.png]]"
    normalizer = MarkerMarkdownNormalizer(ExternalImagePolicy.REJECT)
    result = normalizer.normalize(source, (first, duplicate, preferred))
    reordered = normalizer.normalize(source, (preferred, first, duplicate))
    assert result == reordered
    assert [asset.original_name for asset in result.assets] == [
        "image-0001.png",
        "image-0002.png",
    ]
    assert [asset.content for asset in result.assets] == [b"a", b"z"]
    assert result.markdown.count("assets/image-0001.png") == 2
    assert result.markdown.count("assets/image-0002.png") == 1


def test_same_normalized_asset_name_with_different_content_is_ambiguous() -> None:
    assets = (
        MarkerAsset(original_name="a%20b.png", content=b"one", source_index=0),
        MarkerAsset(original_name="assets/a b.png", content=b"two", source_index=1),
    )
    with pytest.raises(PipelineError) as exc_info:
        MarkerMarkdownNormalizer(ExternalImagePolicy.REJECT).normalize(
            "![a](assets/a b.png)", assets
        )
    assert exc_info.value.problem.code == ErrorCode.AMBIGUOUS_ASSET_REFERENCE


@pytest.mark.parametrize(
    "target", ["../x.png", "C:/x.png", "C:\\x.png", "file:///tmp/x.png", "assets/x.png?q=1"]
)
def test_unsafe_local_targets_are_rejected(target: str) -> None:
    with pytest.raises(PipelineError) as exc_info:
        MarkerMarkdownNormalizer(ExternalImagePolicy.ALLOW_WITH_WARNING).normalize(
            f"![x]({target})", ()
        )
    assert exc_info.value.problem.code == ErrorCode.MARKER_OUTPUT_INVALID
    assert exc_info.value.problem.message == "Markdown contains an unsafe local asset reference."


@pytest.mark.parametrize(
    "target",
    [
        "file%3A///tmp/x.png",
        "assets/x.png%3Fdownload=1",
        "%43%3A/x.png",
        "assets/%2E%2E/x.png",
    ],
)
def test_percent_encoded_unsafe_targets_are_rejected_after_exactly_one_decode(
    target: str,
) -> None:
    with pytest.raises(PipelineError):
        MarkerMarkdownNormalizer(ExternalImagePolicy.REJECT).normalize(f"![x]({target})", ())


def test_target_is_not_percent_decoded_twice() -> None:
    result = MarkerMarkdownNormalizer(ExternalImagePolicy.REJECT).normalize(
        "![x](assets/%252E%252E/x.png)", ()
    )
    assert result.missing_assets == ("assets/%2E%2E/x.png",)


@pytest.mark.parametrize("target", ["https://example.test/a.png", "http://example.test/a.png"])
def test_external_image_policy_allow_and_reject(target: str) -> None:
    allowed = MarkerMarkdownNormalizer(ExternalImagePolicy.ALLOW_WITH_WARNING).normalize(
        f"![x]({target})", ()
    )
    assert allowed.warnings[0].code == WarningCode.EXTERNAL_ASSET_REFERENCE
    with pytest.raises(PipelineError) as exc_info:
        MarkerMarkdownNormalizer(ExternalImagePolicy.REJECT).normalize(f"![x]({target})", ())
    assert exc_info.value.problem.code == ErrorCode.MARKER_OUTPUT_INVALID


@pytest.mark.parametrize("policy", list(ExternalImagePolicy))
def test_file_url_is_always_rejected(policy: ExternalImagePolicy) -> None:
    with pytest.raises(PipelineError) as exc_info:
        MarkerMarkdownNormalizer(policy).normalize("![x](file:///tmp/x.png)", ())
    assert exc_info.value.problem.code == ErrorCode.MARKER_OUTPUT_INVALID


def test_fragment_is_removed_and_missing_assets_are_reported() -> None:
    result = MarkerMarkdownNormalizer(ExternalImagePolicy.REJECT).normalize(
        "![x](assets/missing.png#page=1)", ()
    )
    assert "assets/missing.png" in result.markdown
    assert "#page=1" not in result.markdown
    assert result.missing_assets == ("assets/missing.png",)


def test_unsafe_marker_asset_name_is_a_structured_output_error() -> None:
    with pytest.raises(PipelineError) as exc_info:
        MarkerMarkdownNormalizer(ExternalImagePolicy.REJECT).normalize(
            "# Paper",
            (MarkerAsset(original_name="../escape.png", content=b"png", source_index=0),),
        )
    assert exc_info.value.problem.code == ErrorCode.MARKER_OUTPUT_INVALID
