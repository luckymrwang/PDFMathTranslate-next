from __future__ import annotations

import json
import re
import sys
from dataclasses import asdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pymupdf

_URL_PATTERN = re.compile(
    r"(?i)(?:https?://\S+|(?:www\.)?[a-z0-9-]+\.(?:com|org|net|co\.uk|gov|edu)(?:\.\w+)*)"
)
_LATIN_WORD = re.compile(r"[A-Za-z][A-Za-z'-]{2,}")
_SINGLE_LETTER = re.compile(r"(?<![A-Za-z0-9])[A-Za-z](?![A-Za-z0-9])")
_INITIAL = re.compile(r"\b[A-Za-z]\.")
_CJK = re.compile(r"[\u4e00-\u9fff]")
_WHITESPACE = re.compile(r"\s+")


@dataclass
class PageQuality:
    page: int
    status: str
    reasons: list[str]
    metrics: dict[str, Any]


def _normalize_whitespace(text: str) -> str:
    return _WHITESPACE.sub(" ", text).strip().lower()


def _content_words(text: str, source_text: str = "") -> list[str]:
    """Return translatable Latin words while ignoring URLs, codes and proper names."""
    cleaned = _URL_PATTERN.sub(" ", text)
    source_normalized = _normalize_whitespace(source_text)
    preserved_names: set[str] = set()
    for raw_line in cleaned.splitlines():
        line = raw_line.strip()
        words = _LATIN_WORD.findall(line)
        if len(words) < 2:
            continue
        if not all(word[0].isupper() for word in words):
            continue
        if _normalize_whitespace(line) in source_normalized:
            preserved_names.update(word.lower() for word in words)

    result: list[str] = []
    for match in _LATIN_WORD.finditer(cleaned):
        word = match.group(0)
        if any(char.isdigit() for char in word):
            continue
        if len(word) <= 6 and word.isupper():
            continue
        lowered = word.lower()
        if lowered in preserved_names:
            continue
        result.append(lowered)
    return result


def _spaced_letter_lines(text: str) -> int:
    count = 0
    for line in text.splitlines():
        cleaned = _INITIAL.sub("", line)
        if len(_SINGLE_LETTER.findall(cleaned)) >= 2:
            count += 1
    return count


def evaluate_page_quality(
    source_text: str,
    translated_text: str,
    *,
    page: int,
    is_table_page: bool = False,
    normalized_table: bool = False,
    require_normalized_tables: bool = True,
    retry_residual_ratio: float = 0.25,
    review_residual_ratio: float = 0.15,
) -> PageQuality:
    source_words = _content_words(source_text)
    residual_words = _content_words(translated_text, source_text)
    residual_ratio = len(residual_words) / max(len(source_words), 1)
    target_cjk = len(_CJK.findall(translated_text))
    spaced_lines = _spaced_letter_lines(translated_text)

    reasons: list[str] = []
    status = "ok"

    if is_table_page and require_normalized_tables and not normalized_table:
        reasons.append("table_not_normalized")
        status = "retry"

    if source_words and not translated_text.strip():
        reasons.append("missing_target_text")
        status = "retry"
    elif len(source_words) >= 10 and target_cjk == 0:
        reasons.append("missing_target_language")
        status = "retry"
    elif residual_ratio >= retry_residual_ratio:
        reasons.append("residual_english_high")
        status = "retry"
    elif spaced_lines >= 5 and residual_ratio >= review_residual_ratio:
        reasons.append("split_letter_noise")
        status = "retry"
    elif residual_ratio >= review_residual_ratio:
        reasons.append("residual_english_moderate")
        if status == "ok":
            status = "review"

    return PageQuality(
        page=page,
        status=status,
        reasons=reasons,
        metrics={
            "source_word_count": len(source_words),
            "residual_word_count": len(residual_words),
            "residual_word_ratio": round(residual_ratio, 4),
            "target_cjk_chars": target_cjk,
            "spaced_letter_lines": spaced_lines,
            "table_page": is_table_page,
            "normalized_table": normalized_table,
        },
    )


def assess_pdf_quality(
    source_pdf: str | Path,
    translated_pdf: str | Path,
    *,
    table_pages: set[int] | None = None,
    normalized_pages: set[int] | None = None,
    dual: bool = False,
    page_limit: int | None = None,
    require_normalized_tables: bool = True,
    retry_residual_ratio: float = 0.25,
    review_residual_ratio: float = 0.15,
) -> dict[str, Any]:
    """Check every translated page for residual English and missing target text."""
    source_doc = pymupdf.open(Path(source_pdf))
    translated_doc = pymupdf.open(Path(translated_pdf))
    table_pages = table_pages or set()
    normalized_pages = normalized_pages or set()
    pages: list[PageQuality] = []
    try:
        count = source_doc.page_count
        if page_limit is not None:
            count = min(count, page_limit)
        for page_index in range(count):
            page_number = page_index + 1
            source_text = source_doc[page_index].get_text()
            if page_index >= translated_doc.page_count:
                pages.append(
                    PageQuality(
                        page=page_number,
                        status="retry",
                        reasons=["missing_page"],
                        metrics={},
                    )
                )
                continue
            target = translated_doc[page_index]
            clip = target.rect
            if dual:
                if abs(clip.width - 2 * source_doc[page_index].rect.width) > 2:
                    raise ValueError("Unexpected bilingual page layout")
                clip.x0 += clip.width / 2
            translated_text = target.get_text(clip=clip)
            pages.append(
                evaluate_page_quality(
                    source_text,
                    translated_text,
                    page=page_number,
                    is_table_page=page_number in table_pages,
                    normalized_table=page_number in normalized_pages,
                    require_normalized_tables=require_normalized_tables,
                    retry_residual_ratio=retry_residual_ratio,
                    review_residual_ratio=review_residual_ratio,
                )
            )
    finally:
        source_doc.close()
        translated_doc.close()

    retry_pages = [page.page for page in pages if page.status == "retry"]
    review_pages = [page.page for page in pages if page.status == "review"]
    return {
        "source_pdf": str(source_pdf),
        "translated_pdf": str(translated_pdf),
        "processed_pages": len(pages),
        "retry_pages": retry_pages,
        "review_pages": review_pages,
        "ok_pages": [page.page for page in pages if page.status == "ok"],
        "pages": [asdict(page) for page in pages],
    }


if __name__ == "__main__":
    source, output, layout, limit = sys.argv[1:]
    report = assess_pdf_quality(
        source, output, dual=layout == "dual", page_limit=int(limit) or None
    )
    issues = [
        {"page": item["page"], "reasons": item["reasons"]}
        for item in report["pages"]
        if item["reasons"]
    ]
    print(json.dumps({"pages": report["processed_pages"], "issues": issues}))
