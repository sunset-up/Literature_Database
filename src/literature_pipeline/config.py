import json
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class MarkerOptions(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    output_format: Literal["markdown"] = "markdown"
    force_ocr: bool = False
    strip_existing_ocr: bool = False
    redo_inline_math: bool = False
    disable_image_extraction: bool = False
    paginate_output: bool = False


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="LITERATURE_PIPELINE_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="forbid",
    )

    zotero_db: Path | None = None
    zotero_data_dir: Path | None = None
    output_root: Path = Path("文献库")
    state_root: Path | None = None
    log_root: Path | None = None
    temp_root: Path | None = None
    log_level: str = "INFO"
    marker_options_json: str = '{"output_format":"markdown"}'
    allow_external_images: bool = True
    log_max_bytes: int = Field(default=5 * 1024 * 1024, gt=0)
    log_backup_count: int = Field(default=3, ge=1, le=20)
    log_retention_days: int = Field(default=14, ge=1, le=365)

    @field_validator("output_root", mode="before")
    @classmethod
    def reject_empty_output_root(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip():
            raise ValueError("output_root must not be empty")
        return value

    @field_validator("log_level", mode="before")
    @classmethod
    def normalize_log_level(cls, value: object) -> str:
        if not isinstance(value, str):
            raise ValueError("log_level must be a supported level name")
        normalized = value.strip().upper()
        if normalized not in {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}:
            raise ValueError("log_level must be DEBUG, INFO, WARNING, ERROR, or CRITICAL")
        return normalized

    @field_validator("marker_options_json")
    @classmethod
    def normalize_marker_options(cls, value: str) -> str:
        try:
            options = MarkerOptions.model_validate(json.loads(value))
        except (json.JSONDecodeError, ValidationError) as exc:
            raise ValueError("marker_options_json must contain valid Marker options") from exc
        return json.dumps(
            options.model_dump(),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
