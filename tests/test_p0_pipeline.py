from __future__ import annotations

import re
import tempfile
import unittest
from pathlib import Path

import pymupdf

from pdf2zh_next.page_quality import assess_pdf_quality
from pdf2zh_next.table_normalizer import normalize_tables_in_pdf


def _make_pdf(path: Path, pages: list[str]) -> None:
    doc = pymupdf.open()
    for text in pages:
        page = doc.new_page(width=600, height=800)
        page.insert_textbox(
            pymupdf.Rect(50, 50, 550, 750),
            text,
            fontname="helv",
            fontsize=12,
        )
    doc.save(path)
    doc.close()


def _make_table_pdf(path: Path) -> None:
    doc = pymupdf.open()
    page = doc.new_page(width=500, height=300)
    x0, x1, x2 = 50.0, 220.0, 420.0
    y0, y1, y2 = 50.0, 130.0, 230.0
    for x in (x0, x1, x2):
        page.draw_line((x, y0), (x, y2))
    for y in (y0, y1, y2):
        page.draw_line((x0, y), (x2, y))
    page.insert_text((60, 75), "P1 Review a range of")
    page.insert_text((60, 95), "contemporary examples of")
    page.insert_text((60, 115), "organisational change.")
    page.insert_text((230, 75), "M1 Analyse drivers")
    page.insert_text((230, 95), "for change and their")
    page.insert_text((230, 115), "impact on business.")
    doc.save(path)
    doc.close()


class TableNormalizerTest(unittest.TestCase):
    def test_aggregates_table_cell_lines_before_translation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source.pdf"
            output = root / "normalized.pdf"
            _make_table_pdf(source)
            report = normalize_tables_in_pdf(source, output)
            self.assertEqual(report["pages_with_tables"], [1])
            self.assertGreaterEqual(report["cells_rewritten"], 2)

            doc = pymupdf.open(output)
            try:
                text = doc[0].get_text()
            finally:
                doc.close()
            text = re.sub(r"\s+", " ", text)
            self.assertIn("P1 Review a range of contemporary examples of", text)
            self.assertIn("M1 Analyse drivers for change", text)


class PageQualityTest(unittest.TestCase):
    def test_flags_high_residual_english_and_unnormalized_table(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source.pdf"
            translated = root / "translated.pdf"
            _make_pdf(
                source,
                [
                    "The different types and drivers of change in business operations.",
                    "Another normal paragraph about leadership and management change.",
                ],
            )
            _make_pdf(
                translated,
                [
                    "不同类型 different drivers 变革 business operations。",
                    "另一段关于领导和组织变革的中文内容。",
                ],
            )
            report = assess_pdf_quality(
                source,
                translated,
                table_pages={2},
                normalized_pages=set(),
            )
            by_page = {item["page"]: item for item in report["pages"]}
            self.assertEqual(by_page[1]["status"], "retry")
            self.assertIn("residual_english_high", by_page[1]["reasons"])
            self.assertEqual(by_page[2]["status"], "retry")
            self.assertIn("table_not_normalized", by_page[2]["reasons"])

    def test_accepts_clean_translation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source.pdf"
            translated = root / "translated.pdf"
            _make_pdf(
                source,
                ["The organisation changed its operational model."],
            )
            _make_pdf(
                translated,
                ["该组织调整了其运营模式。"],
            )
            report = assess_pdf_quality(source, translated)
            self.assertEqual(report["pages"][0]["status"], "ok")
            self.assertEqual(report["retry_pages"], [])


if __name__ == "__main__":
    unittest.main()
