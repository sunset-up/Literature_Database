from pathlib import Path

from tests.fixtures.marker.build_minimal_pdf import build_minimal_pdf


def test_minimal_pdf_contains_an_embedded_raster_image(tmp_path: Path) -> None:
    pdf = build_minimal_pdf(tmp_path / "fixture.pdf")
    content = pdf.read_bytes()
    assert content.startswith(b"%PDF-")
    assert b"/Subtype /Image" in content
    assert len(content) > 2_000
