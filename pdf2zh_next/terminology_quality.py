from __future__ import annotations

import re
import unicodedata
from dataclasses import asdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pymupdf

from pdf2zh_next.glossary_support import GlossaryTerm
from pdf2zh_next.glossary_support import compile_term_pattern
from pdf2zh_next.glossary_support import normalize_source_term
from pdf2zh_next.glossary_support import target_in_text

_URL_PATTERN = re.compile(r"(?i)https?://\S+|www\.\S+")
_STRICT_RETRY_CATEGORIES = {
    "acronym",
    "brand",
    "company",
    "model",
    "native",
    "organization",
    "person",
    "product",
    "proper_noun",
}


@dataclass
class TerminologyIssue:
    page: int
    source: str
    expected: str
    category: str
    reason: str
    severity: str


@dataclass
class PageTerminologyQuality:
    page: int
    status: str
    checked_terms: int
    matched_terms: int
    issues: list[TerminologyIssue]


def _clean_page_text(text: str) -> str:
    cleaned = _URL_PATTERN.sub(" ", text)
    return unicodedata.normalize("NFKC", cleaned)


def _term_has_uncovered_occurrence(
    term: GlossaryTerm,
    own_matches: list[tuple[int, int]],
    occurring_terms: list[tuple[GlossaryTerm, list[tuple[int, int]]]],
) -> bool:
    """Ignore a short term when it only appears inside a longer glossary term."""
    normalized_term = normalize_source_term(term.source)
    containing_spans: list[tuple[int, int]] = []
    for other, other_matches in occurring_terms:
        if len(other.source) <= len(term.source):
            continue
        if normalized_term not in normalize_source_term(other.source):
            continue
        containing_spans.extend(other_matches)

    for start, end in own_matches:
        covered = any(
            other_start <= start and end <= other_end
            for other_start, other_end in containing_spans
        )
        if not covered:
            return True
    return False


def evaluate_page_terminology(
    source_text: str,
    translated_text: str,
    *,
    page: int,
    terms: list[GlossaryTerm],
) -> PageTerminologyQuality:
    cleaned_source = _clean_page_text(source_text)
    issues: list[TerminologyIssue] = []
    checked = 0
    matched = 0

    occurring_terms: list[tuple[GlossaryTerm, list[tuple[int, int]]]] = []
    for term in terms:
        matches = [
            (match.start(), match.end())
            for match in compile_term_pattern(term.source).finditer(cleaned_source)
        ]
        if matches:
            occurring_terms.append((term, matches))

    for term, own_matches in occurring_terms:
        if not _term_has_uncovered_occurrence(
            term,
            own_matches,
            occurring_terms,
        ):
            continue
        checked += 1
        if target_in_text(translated_text, term.target):
            matched += 1
            continue
        issues.append(
            TerminologyIssue(
                page=page,
                source=term.source,
                expected=term.target,
                category=term.category,
                reason="missing_glossary_target",
                severity=(
                    "retry"
                    if term.category.strip().lower() in _STRICT_RETRY_CATEGORIES
                    else "review"
                ),
            )
        )

    status = "ok"
    if any(issue.severity == "retry" for issue in issues):
        status = "retry"
    elif issues:
        status = "review"
    return PageTerminologyQuality(
        page=page,
        status=status,
        checked_terms=checked,
        matched_terms=matched,
        issues=issues,
    )


def assess_terminology_quality(
    source_pdf: str | Path,
    translated_pdf: str | Path,
    terms: list[GlossaryTerm],
) -> dict[str, Any]:
    source_doc = pymupdf.open(Path(source_pdf))
    translated_doc = pymupdf.open(Path(translated_pdf))
    pages: list[PageTerminologyQuality] = []
    try:
        for index in range(source_doc.page_count):
            page_number = index + 1
            source_text = source_doc[index].get_text()
            if index >= translated_doc.page_count:
                pages.append(
                    PageTerminologyQuality(
                        page=page_number,
                        status="retry",
                        checked_terms=0,
                        matched_terms=0,
                        issues=[],
                    )
                )
                continue
            translated_text = translated_doc[index].get_text()
            pages.append(
                evaluate_page_terminology(
                    source_text,
                    translated_text,
                    page=page_number,
                    terms=terms,
                )
            )
    finally:
        source_doc.close()
        translated_doc.close()

    issues = [
        issue
        for page_result in pages
        for issue in page_result.issues
    ]
    return {
        "source_pdf": str(source_pdf),
        "translated_pdf": str(translated_pdf),
        "processed_pages": len(pages),
        "glossary_term_count": len(terms),
        "checked_terms": sum(page.checked_terms for page in pages),
        "matched_terms": sum(page.matched_terms for page in pages),
        "retry_pages": [page.page for page in pages if page.status == "retry"],
        "review_pages": [page.page for page in pages if page.status == "review"],
        "ok_pages": [page.page for page in pages if page.status == "ok"],
        "issue_count": len(issues),
        "issues": [asdict(issue) for issue in issues],
        "pages": [asdict(page) for page in pages],
    }
