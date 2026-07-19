from pathlib import Path


def test_package_module_entry_delegates_to_cli_main() -> None:
    entry = Path(__file__).parents[3] / "src" / "literature_pipeline" / "__main__.py"
    assert "from literature_pipeline.cli.app import main" in entry.read_text(encoding="utf-8")
