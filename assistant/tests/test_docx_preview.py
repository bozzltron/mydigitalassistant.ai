"""P3 · T3b: a .docx preview is escaped HTML with its structure kept."""

from __future__ import annotations

from io import BytesIO

from docx import Document

from assistant.backend.pipeline.files import docx_to_html


def _docx_bytes() -> bytes:
    doc = Document()
    doc.add_heading("Quarterly report", level=1)
    paragraph = doc.add_paragraph("Revenue ")
    paragraph.add_run("grew").bold = True
    doc.add_paragraph("First point", style="List Bullet")
    table = doc.add_table(rows=2, cols=2)
    table.cell(0, 0).text = "Region"
    table.cell(0, 1).text = "Sales"
    table.cell(1, 0).text = "North"
    table.cell(1, 1).text = "<north>"
    buffer = BytesIO()
    doc.save(buffer)
    return buffer.getvalue()


def test_docx_is_rendered_to_safe_html_with_structure():
    html = docx_to_html(_docx_bytes())

    assert "<h1>Quarterly report</h1>" in html
    assert "<strong>grew</strong>" in html
    assert "<ul><li>First point</li></ul>" in html
    assert "<table>" in html
    assert "<td>Sales</td>" in html
    # Document text is escaped, never trusted as markup.
    assert "<north>" not in html
    assert "&lt;north&gt;" in html


def test_a_broken_docx_returns_empty_rather_than_raising():
    assert docx_to_html(b"not a zip") == ""
