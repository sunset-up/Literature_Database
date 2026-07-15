import pytest

from tests.marker.support import load_marker_artifacts_cache_first

pytestmark = pytest.mark.marker


@pytest.mark.parametrize("failure", [RuntimeError("bug"), PermissionError("denied")])
def test_cache_first_loader_does_not_swallow_unclassified_failures(
    monkeypatch: pytest.MonkeyPatch, failure: Exception
) -> None:
    import marker.models

    monkeypatch.delenv("LITERATURE_PIPELINE_ALLOW_MODEL_DOWNLOAD", raising=False)
    monkeypatch.setattr(
        marker.models, "create_model_dict", lambda: (_ for _ in ()).throw(failure)
    )
    with pytest.raises(type(failure), match=str(failure)):
        load_marker_artifacts_cache_first(monkeypatch)
