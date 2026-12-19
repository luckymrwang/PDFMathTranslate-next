from __future__ import annotations

import re
from dataclasses import asdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pymupdf

_HYPHEN_LINE_BREAK = re.compile(r"(?<=\w)-\s*\n\s*(?=\w)")
_WHITESPACE = re.compile(r"\s+")


@dataclass
class CellRewrite:
    page: int
    table_index: int
    mode: str
    row: int
    col: int
    bbox: tuple[float, float, float, float]
    original_text: str
    normalized_text: str


def _normalize_text(text: str) -> str:
    text = text.replace("\u00ad", "")
    text = _HYPHEN_LINE_BREAK.sub("", text)
    return _WHITESPACE.sub(" ", text).strip()


def _extract_lines(page: pymupdf.Page, rect: pymupdf.Rect) -> list[tuple[pymupdf.Rect, str]]:
    lines: list[tuple[pymupdf.Rect, str]] = []
    text_dict = page.get_text("dict", clip=rect)
    for block in text_dict.get("blocks", []):
        if block.get("type") != 0:
            continue
        for line in block.get("lines", []):
            text = "".join(span.get("text", "") for span in line.get("spans", []))
            text = _normalize_text(text)
            if not text:
                continue
            box = pymupdf.Rect(line["bbox"])
            if box.y1 <= rect.y0 or box.y0 >= rect.y1:
                continue
            lines.append((box, text))
    lines.sort(key=lambda item: (item[0].y0, item[0].x0))
    return lines


def _unique_cell_rects(table: Any) -> list[tuple[int, int, pymupdf.Rect]]:
    seen: set[tuple[int, int, int, int]] = set()
    cells: list[tuple[int, int, pymupdf.Rect]] = []
    for row_index, row in enumerate(table.rows):
        for col_index, cell in enumerate(row.cells):
            if cell is None:
                continue
            rect = pymupdf.Rect(cell)
            if rect.is_empty or rect.width < 2 or rect.height < 2:
                continue
            key = (
                round(rect.x0),
                round(rect.y0),
                round(rect.x1),
                round(rect.y1),
            )
            if key in seen:
                continue
            seen.add(key)
            cells.append((row_index, col_index, rect))
    return cells


def _horizontal_lines_below(
    page: pymupdf.Page, table_rect: pymupdf.Rect
) -> list[float]:
    lines: list[float] = []
    min_width = max(120.0, table_rect.width * 0.5)
    for drawing in page.get_drawings():
        rect = drawing["rect"]
        if rect.width < min_width or rect.height > 2:
            continue
        if rect.y0 > table_rect.y1 + 2:
            lines.append((rect.y0 + rect.y1) / 2)
    return sorted(lines)


def _continuation_region(
    page: pymupdf.Page, table: Any
) -> tuple[pymupdf.Rect, list[pymupdf.Rect]] | None:
    """Find the unbordered body below a one-row continuation header."""
    if table.row_count != 1 or table.col_count < 2:
        return None
    header_rect = pymupdf.Rect(table.bbox)
    column_cells = table.rows[0].cells
    columns = [
        pymupdf.Rect(cell)
        for cell in column_cells
        if cell is not None and pymupdf.Rect(cell).width >= 2
    ]
    if len(columns) < 2:
        return None
    lines_below = _horizontal_lines_below(page, header_rect)
    if not lines_below:
        return None
    body_bottom = lines_below[0]
    if body_bottom - header_rect.y1 < 6:
        return None
    body_rect = pymupdf.Rect(
        header_rect.x0,
        header_rect.y1 + 1,
        header_rect.x1,
        body_bottom,
    )
    return body_rect, columns


def _gap_center(
    lines: list[tuple[int, pymupdf.Rect, str]], y_low: float, y_high: float
) -> float:
    spans = sorted(
        (rect.y0, rect.y1)
        for _, rect, _ in lines
        if rect.y1 > y_low and rect.y0 < y_high
    )
    best_gap = 0.0
    best_center = (y_low + y_high) / 2
    cursor = y_low
    for start, end in spans:
        if start > cursor:
            gap = start - cursor
            if gap > best_gap:
                best_gap = gap
                best_center = (cursor + start) / 2
        cursor = max(cursor, end)
    if y_high > cursor and y_high - cursor > best_gap:
        best_center = (cursor + y_high) / 2
    return best_center


def _continuation_cells(
    page: pymupdf.Page,
    body_rect: pymupdf.Rect,
    columns: list[pymupdf.Rect],
) -> list[tuple[int, int, pymupdf.Rect, str]]:
    items: list[tuple[int, pymupdf.Rect, str]] = []
    for col_index, column in enumerate(columns):
        clip = pymupdf.Rect(column.x0, body_rect.y0, column.x1, body_rect.y1)
        for rect, text in _extract_lines(page, clip):
            if rect.y0 < body_rect.y0 - 1 or rect.y1 > body_rect.y1 + 1:
                continue
            items.append((col_index, rect, text))

    first_column = sorted(
        [(rect, text) for col, rect, text in items if col == 0],
        key=lambda item: item[0].y0,
    )
    anchors: list[list[float]] = []
    for rect, _ in first_column:
        if not anchors or rect.y0 - anchors[-1][1] > 8:
            anchors.append([rect.y0, rect.y1])
        else:
            anchors[-1][1] = max(anchors[-1][1], rect.y1)

    if not anchors:
        # If the first column is empty, keep the entire body as one row.
        anchors = [[body_rect.y0, body_rect.y1]]

    bounds = [body_rect.y0]
    for index in range(len(anchors) - 1):
        bounds.append(_gap_center(items, anchors[index][0], anchors[index + 1][0]))
    bounds.append(body_rect.y1)

    cells: list[tuple[int, int, pymupdf.Rect, str]] = []
    for row_index in range(len(anchors)):
        y0 = bounds[row_index]
        y1 = bounds[row_index + 1]
        if y1 - y0 < 2:
            continue
        for col_index, column in enumerate(columns):
            parts = [
                text
                for col, rect, text in sorted(items, key=lambda item: item[1].y0)
                if col == col_index and y0 <= (rect.y0 + rect.y1) / 2 < y1
            ]
            if not parts:
                continue
            text = _normalize_text(" ".join(parts))
            if text:
                cells.append(
                    (
                        row_index,
                        col_index,
                        pymupdf.Rect(column.x0, y0, column.x1, y1),
                        text,
                    )
                )
    return cells


def _register_font(text: str) -> str:
    if all(ord(char) < 256 for char in text):
        return "helv"
    return "china-s"


def _insert_text_in_rect(
    page: pymupdf.Page, rect: pymupdf.Rect, text: str
) -> float:
    padding = min(2.5, max(0.4, min(rect.width, rect.height) * 0.04))
    inner = pymupdf.Rect(
        rect.x0 + padding,
        rect.y0 + padding,
        rect.x1 - padding,
        rect.y1 - padding,
    )
    if inner.is_empty:
        return -1.0
    font_name = _register_font(text)
    max_size = min(10.0, max(4.0, inner.height * 0.72))
    size = max_size
    while size >= 3.5:
        remaining = page.insert_textbox(
            inner,
            text,
            fontname=font_name,
            fontsize=size,
            lineheight=1.08,
        )
        if remaining >= 0:
            return size
        size -= 0.5
    page.insert_text(
        (inner.x0, inner.y0 + 4.0),
        text,
        fontname=font_name,
        fontsize=4.0,
    )
    return -1.0


def _apply_rewrites(page: pymupdf.Page, rewrites: list[CellRewrite]) -> None:
    if not rewrites:
        return
    for rewrite in rewrites:
        rect = pymupdf.Rect(rewrite.bbox)
        page.add_redact_annot(rect, fill=False)
    page.apply_redactions(
        images=pymupdf.PDF_REDACT_IMAGE_NONE,
        graphics=pymupdf.PDF_REDACT_LINE_ART_NONE,
        text=pymupdf.PDF_REDACT_TEXT_REMOVE,
    )
    for rewrite in rewrites:
        _insert_text_in_rect(page, pymupdf.Rect(rewrite.bbox), rewrite.normalized_text)


def normalize_tables_in_pdf(
    input_pdf: str | Path,
    output_pdf: str | Path,
    *,
    pages: set[int] | None = None,
) -> dict[str, Any]:
    """Rewrite table cells as complete paragraphs before layout translation.

    The source PDF in this workflow often stores every visual line as an independent
    text block. BabelDOC consequently asks the translator to translate 1-3 word
    fragments, losing sentence context. This pre-pass aggregates each table cell into
    one text block while preserving the table's fills and borders.
    """
    input_path = Path(input_pdf)
    output_path = Path(output_pdf)
    doc = pymupdf.open(input_path)
    rewrites: list[CellRewrite] = []
    tables_report: list[dict[str, Any]] = []
    pages_with_tables: set[int] = set()
    pages_with_body_tables: set[int] = set()

    try:
        for page_index in range(doc.page_count):
            page_number = page_index + 1
            if pages is not None and page_number not in pages:
                continue
            page = doc[page_index]
            detected = page.find_tables().tables
            if not detected:
                continue
            page_rewrites: list[CellRewrite] = []
            for table_index, table in enumerate(detected):
                if table.col_count < 2:
                    continue
                table_rect = pymupdf.Rect(table.bbox)
                # A real continuation header is a shallow strip (about 17-42 pt in
                # this workflow). A one-row table with a tall cell already contains
                # the full cell text and must not absorb the prose below it.
                header_only = table.row_count == 1 and table_rect.height <= 80
                mode = "continuation" if header_only else "full"
                table_has_body = False

                if header_only:
                    header_cells = _unique_cell_rects(table)
                    for row_index, col_index, rect in header_cells:
                        original = _normalize_text(page.get_text("text", clip=rect))
                        if original:
                            page_rewrites.append(
                                CellRewrite(
                                    page=page_number,
                                    table_index=table_index,
                                    mode="header",
                                    row=row_index,
                                    col=col_index,
                                    bbox=tuple(rect),
                                    original_text=original,
                                    normalized_text=original,
                                )
                            )
                    continuation = _continuation_region(page, table)
                    if continuation is not None:
                        body_rect, columns = continuation
                        body_cells = _continuation_cells(page, body_rect, columns)
                        for row_index, col_index, rect, text in body_cells:
                            page_rewrites.append(
                                CellRewrite(
                                    page=page_number,
                                    table_index=table_index,
                                    mode="continuation_body",
                                    row=row_index,
                                    col=col_index,
                                    bbox=tuple(rect),
                                    original_text=text,
                                    normalized_text=text,
                                )
                            )
                            table_has_body = True
                else:
                    table_has_body = True
                    for row_index, col_index, rect in _unique_cell_rects(table):
                        original = _normalize_text(page.get_text("text", clip=rect))
                        if original:
                            page_rewrites.append(
                                CellRewrite(
                                    page=page_number,
                                    table_index=table_index,
                                    mode="full",
                                    row=row_index,
                                    col=col_index,
                                    bbox=tuple(rect),
                                    original_text=original,
                                    normalized_text=original,
                                )
                            )

                if page_rewrites:
                    pages_with_tables.add(page_number)
                if table_has_body:
                    pages_with_body_tables.add(page_number)
                tables_report.append(
                    {
                        "page": page_number,
                        "table_index": table_index,
                        "rows": table.row_count,
                        "cols": table.col_count,
                        "mode": mode,
                        "body_normalized": table_has_body,
                    }
                )

            _apply_rewrites(page, page_rewrites)
            rewrites.extend(page_rewrites)

        output_path.parent.mkdir(parents=True, exist_ok=True)
        doc.save(output_path, garbage=3, deflate=True)
    finally:
        doc.close()

    return {
        "input_pdf": str(input_path),
        "output_pdf": str(output_path),
        "pages_with_tables": sorted(pages_with_tables),
        "pages_with_body_tables": sorted(pages_with_body_tables),
        "cells_rewritten": len(rewrites),
        "tables": tables_report,
        "rewrites": [asdict(item) for item in rewrites],
    }
