import os

import pytest
from huggingface_hub.errors import LocalEntryNotFoundError


class OfflineModelUnavailable(RuntimeError):
    pass


def load_marker_artifacts_cache_first(
    monkeypatch: pytest.MonkeyPatch,
) -> dict[str, object]:
    allow_download = os.getenv("LITERATURE_PIPELINE_ALLOW_MODEL_DOWNLOAD") == "1"
    if not allow_download:
        monkeypatch.setenv("HF_HUB_OFFLINE", "1")
        monkeypatch.setenv("TRANSFORMERS_OFFLINE", "1")
        from surya.common import s3

        def reject_download(*_args: object, **_kwargs: object) -> None:
            raise OfflineModelUnavailable

        monkeypatch.setattr(s3, "download_directory", reject_download)
    from marker.models import create_model_dict

    try:
        return create_model_dict()
    except (OfflineModelUnavailable, LocalEntryNotFoundError):
        if not allow_download:
            pytest.skip("Marker model artifacts are unavailable in the offline cache")
        raise
