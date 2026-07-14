import re
from pathlib import Path

_PLACEHOLDERS = (
    ("model_cache", "<MODEL_CACHE>"),
    ("python_executable", "<PYTHON_EXECUTABLE>"),
    ("zotero_db", "<ZOTERO_DB>"),
    ("pdf", "<PDF>"),
    ("vault", "<VAULT>"),
    ("zotero_data_dir", "<ZOTERO_DATA_DIR>"),
    ("user_home", "<USER_HOME>"),
)

_SEPARATOR = r"[\\/]+"
_BOUNDARY = r"(?![\w-])"


def _lexical_absolute_path(path: Path) -> tuple[str, re.Pattern[str]] | None:
    value = str(path)
    drive_match = re.match(r"^([A-Za-z]:)[\\/]+", value)
    unc_match = re.match(r"^[\\/]{2,}([^\\/]+)[\\/]+([^\\/]+)", value)
    if drive_match is not None:
        prefix = re.escape(drive_match.group(1)) + _SEPARATOR
        remainder = value[drive_match.end() :]
        normalized_root = drive_match.group(1).casefold() + "/"
    elif unc_match is not None:
        prefix = (
            r"[\\/]{2,}"
            + re.escape(unc_match.group(1))
            + _SEPARATOR
            + re.escape(unc_match.group(2))
        )
        remainder = value[unc_match.end() :].lstrip("\\/")
        if remainder:
            prefix += _SEPARATOR
        normalized_root = f"//{unc_match.group(1)}/{unc_match.group(2)}/".casefold()
    elif value.startswith(("/", "\\")):
        prefix = r"[\\/]+"
        remainder = value.lstrip("\\/")
        normalized_root = "/"
    else:
        return None

    parts = [part for part in re.split(_SEPARATOR, remainder) if part]
    suffix = _SEPARATOR.join(re.escape(part) for part in parts)
    pattern = prefix + (suffix if parts else "") + _BOUNDARY
    normalized = normalized_root + "/".join(part.casefold() for part in parts)
    return normalized, re.compile(pattern, flags=re.IGNORECASE)


def redact_sensitive_paths(
    text: str,
    *,
    user_home: Path | None = None,
    vault: Path | None = None,
    zotero_db: Path | None = None,
    zotero_data_dir: Path | None = None,
    pdf: Path | None = None,
    python_executable: Path | None = None,
    model_cache: Path | None = None,
) -> str:
    known_paths = {
        "user_home": user_home or Path.home(),
        "vault": vault,
        "zotero_db": zotero_db,
        "zotero_data_dir": zotero_data_dir,
        "pdf": pdf,
        "python_executable": python_executable,
        "model_cache": model_cache,
    }
    matches: list[tuple[int, re.Pattern[str], str]] = []
    for name, placeholder in _PLACEHOLDERS:
        path = known_paths[name]
        lexical_path = _lexical_absolute_path(path) if path is not None else None
        if lexical_path is not None:
            normalized, pattern = lexical_path
            matches.append((len(normalized), pattern, placeholder))

    redacted = text
    for _length, pattern, placeholder in sorted(matches, key=lambda match: match[0], reverse=True):
        redacted = pattern.sub(placeholder, redacted)
    return redacted
