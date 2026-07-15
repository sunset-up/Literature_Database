from literature_pipeline.domain.models import MarkerAsset, MarkerResult


def rendered_marker_result() -> MarkerResult:
    return MarkerResult(
        markdown="# Paper\n\n![figure](assets/figure.png)\n",
        metadata={"title": "Paper"},
        images=(MarkerAsset(original_name="figure.png", content=b"png", source_index=0),),
    )
