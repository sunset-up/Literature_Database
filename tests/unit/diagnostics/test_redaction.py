from pathlib import Path

import pytest

from literature_pipeline.diagnostics.redaction import redact_sensitive_paths


def test_redacts_all_known_sensitive_absolute_paths_with_stable_placeholders() -> None:
    text = " | ".join(
        [
            "C:/Users/研究 User",
            "D:/我的 Vault/文献库",
            "C:/Users/研究 User/Zotero/zotero.sqlite",
            "C:/Users/研究 User/Zotero",
            "D:/论文 空间/研究.pdf",
            "C:/Miniconda Env/python.exe",
            "C:/Users/研究 User/.cache/huggingface",
        ]
    )

    redacted = redact_sensitive_paths(
        text,
        user_home=Path("C:/Users/研究 User"),
        vault=Path("D:/我的 Vault/文献库"),
        zotero_db=Path("C:/Users/研究 User/Zotero/zotero.sqlite"),
        zotero_data_dir=Path("C:/Users/研究 User/Zotero"),
        pdf=Path("D:/论文 空间/研究.pdf"),
        python_executable=Path("C:/Miniconda Env/python.exe"),
        model_cache=Path("C:/Users/研究 User/.cache/huggingface"),
    )

    assert redacted == " | ".join(
        [
            "<USER_HOME>",
            "<VAULT>",
            "<ZOTERO_DB>",
            "<ZOTERO_DATA_DIR>",
            "<PDF>",
            "<PYTHON_EXECUTABLE>",
            "<MODEL_CACHE>",
        ]
    )


def test_redaction_handles_windows_case_and_both_separators() -> None:
    text = r"c:\USERS\NAME\Zotero\zotero.sqlite and C:/users/name/zotero/ZOTERO.SQLITE"

    redacted = redact_sensitive_paths(
        text,
        zotero_db=Path("C:/Users/Name/Zotero/zotero.sqlite"),
    )

    assert redacted == "<ZOTERO_DB> and <ZOTERO_DB>"


def test_redaction_recognizes_posix_absolute_path_on_windows() -> None:
    redacted = redact_sensitive_paths(
        "source=/home/researcher/论文/研究.pdf",
        pdf=Path("/home/researcher/论文/研究.pdf"),
    )

    assert redacted == "source=<PDF>"


def test_redaction_consumes_full_unc_root() -> None:
    redacted = redact_sensitive_paths(
        r"vault=\\server\research share\文献库",
        vault=Path(r"\\server\research share\文献库"),
    )

    assert redacted == "vault=<VAULT>"


@pytest.mark.parametrize("continuation", ["2", "_extra", "-more"])
def test_redaction_requires_a_path_component_boundary(continuation: str) -> None:
    text = f"C:/Users/Name{continuation}/report.txt"

    assert redact_sensitive_paths(text, user_home=Path("C:/Users/Name")) == text


@pytest.mark.parametrize("terminator", [".", "!", "?", ">"])
def test_redaction_accepts_ordinary_punctuation_terminators(terminator: str) -> None:
    text = f"home=C:/Users/Name{terminator}"

    redacted = redact_sensitive_paths(text, user_home=Path("C:/Users/Name"))

    assert redacted == f"home=<USER_HOME>{terminator}"


def test_redaction_accepts_quote_terminators_in_diagnostic_text() -> None:
    text = """{"pdf":"C:/Docs/研究.pdf"} pdf='C:/Docs/研究.pdf'"""

    redacted = redact_sensitive_paths(text, pdf=Path("C:/Docs/研究.pdf"))

    assert redacted == """{"pdf":"<PDF>"} pdf='<PDF>'"""


def test_redaction_matches_mixed_separators() -> None:
    redacted = redact_sensitive_paths(
        r"C:\Users/Name\Zotero/zotero.sqlite",
        zotero_db=Path("C:/Users/Name/Zotero/zotero.sqlite"),
    )

    assert redacted == "<ZOTERO_DB>"


def test_redaction_prefers_longest_overlapping_known_path() -> None:
    redacted = redact_sensitive_paths(
        "C:/Tools/docs/研究.pdf",
        python_executable=Path("C:/Tools"),
        pdf=Path("C:/Tools/docs/研究.pdf"),
    )

    assert redacted == "<PDF>"


def test_diagnostic_export_can_be_redacted_repeatedly() -> None:
    first = redact_sensitive_paths(
        "PDF: D:/论文 空间/研究.pdf",
        pdf=Path("D:/论文 空间/研究.pdf"),
    )

    assert redact_sensitive_paths(
        first,
        pdf=Path("D:/论文 空间/研究.pdf"),
    ) == first


def test_redaction_does_not_scan_unrelated_secrets() -> None:
    text = "token=leave-this-value-alone"

    assert redact_sensitive_paths(text) == text
