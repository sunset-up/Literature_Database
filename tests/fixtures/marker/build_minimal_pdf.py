from io import BytesIO
from pathlib import Path

from PIL import Image
from reportlab.lib import colors
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas
from reportlab.platypus import Table, TableStyle


def build_minimal_pdf(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    document = canvas.Canvas(str(path))
    document.drawString(72, 720, "Marker compatibility fixture")
    table = Table(
        [["Metric", "Value"], ["Pages", "1"], ["Figures", "1"]],
        colWidths=(90, 90),
        rowHeights=(20, 20, 20),
    )
    table.setStyle(
        TableStyle(
            [
                ("GRID", (0, 0), (-1, -1), 1, colors.black),
                ("BACKGROUND", (0, 0), (-1, 0), colors.lightgrey),
                ("ALIGN", (1, 1), (-1, -1), "CENTER"),
            ]
        )
    )
    table.wrapOn(document, 180, 60)
    table.drawOn(document, 72, 620)

    image = Image.new("RGB", (24, 24), color=(235, 245, 255))
    for index in range(24):
        image.putpixel((index, index), (20, 90, 180))
        image.putpixel((23 - index, index), (190, 45, 55))
    image_bytes = BytesIO()
    image.save(image_bytes, format="PNG")
    image_bytes.seek(0)
    document.drawImage(ImageReader(image_bytes), 72, 520, width=96, height=96)
    document.drawString(72, 500, "Figure 1. Embedded raster fixture")
    document.save()
    return path
