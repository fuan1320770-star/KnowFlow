"""Generate small, synthetic knowledge-base documents for the V2 walkthrough."""
from pathlib import Path

from docx import Document
from pptx import Presentation
from pptx.util import Inches


ROOT = Path(__file__).parent


def write_markdown() -> None:
    (ROOT / 'product-requirements.md').write_text(
        "# Atlas Search Product Requirements\n\n"
        "## Goal\nEnable employees to answer policy and product questions with cited enterprise knowledge.\n\n"
        "## Acceptance criteria\n- Answers include source citations.\n- Unauthorized documents are excluded before retrieval.\n- Connector changes are visible within five minutes.\n",
        encoding='utf-8',
    )
    (ROOT / 'security-policy.txt').write_text(
        "Atlas Security Policy\n\nRestricted documents require tenant, role, or group authorization. "
        "Every knowledge-base query is retained in the retrieval audit log.\n",
        encoding='utf-8',
    )


def write_docx() -> None:
    document = Document()
    document.add_heading('Platform Technical Specification', level=1)
    document.add_paragraph('The retrieval service combines BM25, vector recall, RRF, and optional reranking.')
    document.add_heading('Service objectives', level=2)
    table = document.add_table(rows=3, cols=2)
    table.rows[0].cells[0].text = 'Metric'
    table.rows[0].cells[1].text = 'Target'
    table.rows[1].cells[0].text = 'Sync latency'
    table.rows[1].cells[1].text = 'Five minutes'
    table.rows[2].cells[0].text = 'Audit retention'
    table.rows[2].cells[1].text = 'Enabled'
    document.save(ROOT / 'platform-specification.docx')


def write_pptx() -> None:
    presentation = Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[1])
    slide.shapes.title.text = 'Knowledge Base V2 Roadmap'
    slide.placeholders[1].text = 'Ingest, retrieve, evaluate, and observe enterprise knowledge.'
    table = slide.shapes.add_table(3, 2, Inches(1), Inches(3), Inches(6), Inches(1.5)).table
    table.cell(0, 0).text = 'Phase'
    table.cell(0, 1).text = 'Outcome'
    table.cell(1, 0).text = 'P0'
    table.cell(1, 1).text = 'Cited Hybrid RAG'
    table.cell(2, 0).text = 'P1'
    table.cell(2, 1).text = 'Evaluation and connectors'
    presentation.save(ROOT / 'v2-roadmap.pptx')


if __name__ == '__main__':
    ROOT.mkdir(parents=True, exist_ok=True)
    write_markdown()
    write_docx()
    write_pptx()
    print(ROOT)
