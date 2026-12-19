from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from dataclasses import asdict
from dataclasses import dataclass
from typing import Any

_WHITESPACE = re.compile(r"\s+")
_TOKEN_PATTERN = re.compile(
    r"Z[\s\-_]*X[\s\-_]*T[\s\-_]*E[\s\-_]*R[\s\-_]*M[\s\-_]*0*(\d+)[\s\-_]*Z[\s\-_]*X",
    re.IGNORECASE,
)
_GLOSSARY_PLACEHOLDER = "ZXTERM{index:04d}ZX"
_CJK_BOUNDARY_SPACE = re.compile(
    r"(?<=[\u3400-\u9fff])\s+(?=[\u3400-\u9fff])"
)
_LATIN_TOKEN = re.compile(r"[A-Za-z][A-Za-z0-9'’-]*")
_ENTITY_SUFFIXES = {
    "company",
    "corporation",
    "group",
    "inc",
    "limited",
    "ltd",
    "university",
    "college",
}
_UPPERCASE_STOPWORDS = {
    "AND",
    "FOR",
    "IN",
    "OF",
    "ON",
    "THE",
    "TO",
    "WITH",
}


@dataclass(frozen=True)
class GlossaryTerm:
    source: str
    target: str
    category: str = "term"
    confidence: str = "high"
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class GlossaryRestoreResult:
    text: str
    restored: int
    missing: list[GlossaryTerm]


def normalize_source_term(source: str) -> str:
    normalized = unicodedata.normalize("NFKC", source)
    return _WHITESPACE.sub(" ", normalized).strip().lower()


def normalize_target_term(target: str) -> str:
    normalized = unicodedata.normalize("NFKC", target)
    return _WHITESPACE.sub(" ", normalized).strip().lower()


def infer_glossary_category(source: str, target: str) -> str:
    normalized_source = _WHITESPACE.sub(" ", source).strip()
    normalized_target = _WHITESPACE.sub(" ", target).strip()
    tokens = _LATIN_TOKEN.findall(normalized_source)
    if not tokens:
        return "term"

    if normalized_source.lower() == normalized_target.lower():
        return "proper_noun"

    if any(re.search(r"[a-z][A-Z]", token) for token in tokens):
        return "proper_noun"

    if len(tokens) == 1 and tokens[0].isupper() and 2 <= len(tokens[0]) <= 8:
        return "acronym"

    if (
        len(tokens) >= 2
        and all(token.isupper() and len(token) <= 6 for token in tokens)
        and not any(token in _UPPERCASE_STOPWORDS for token in tokens)
    ):
        return "acronym"

    if (
        len(tokens) == 1
        and tokens[0][0].isupper()
        and not re.search(r"\d", normalized_source)
    ):
        return "proper_noun"

    if len(tokens) >= 2 and tokens[-1].lower() in _ENTITY_SUFFIXES:
        return "organization"

    if normalized_source.startswith("The ") and len(tokens) <= 4:
        return "organization"

    if "&" in normalized_source:
        return "brand"

    return "term"


def dedupe_glossary_terms(
    terms: list[GlossaryTerm],
    *,
    preferred: list[GlossaryTerm] | None = None,
) -> list[GlossaryTerm]:
    result: list[GlossaryTerm] = []
    seen: set[str] = set()
    for term in [*(preferred or []), *terms]:
        source = _WHITESPACE.sub(" ", term.source).strip()
        target = _WHITESPACE.sub(" ", term.target).strip()
        key = normalize_source_term(source)
        if not source or not target or key in seen:
            continue
        seen.add(key)
        result.append(
            GlossaryTerm(
                source=source,
                target=target,
                category=term.category or "term",
                confidence=term.confidence or "high",
                note=term.note or "",
            )
        )
    return result


def _term_regex_parts(source: str) -> str:
    pieces: list[str] = []
    for raw_token in _WHITESPACE.split(source.strip()):
        if not raw_token:
            continue
        if raw_token.lower() == "&":
            pieces.append(r"(?:&|and)")
            continue
        subparts = [part for part in re.split(r"[\-–—]+", raw_token) if part]
        escaped = r"[\s\-–—]*".join(re.escape(part) for part in subparts)
        pieces.append(escaped)
    return r"[\s\-–—]*".join(pieces)


def compile_term_pattern(source: str) -> re.Pattern[str]:
    normalized_source = unicodedata.normalize("NFKC", source).strip()
    body = _term_regex_parts(normalized_source)
    prefix = r"(?<![A-Za-z0-9])"
    suffix = r"(?![A-Za-z0-9])"
    if " " in normalized_source:
        prefix = r"(?:(?<![A-Za-z])|(?<=\bin)|(?<=\bor))"
    if not body:
        return re.compile(r"(?!)")
    return re.compile(
        rf"{prefix}{body}{suffix}",
        re.IGNORECASE,
    )


def target_in_text(text: str, target: str) -> bool:
    normalized_text = _WHITESPACE.sub(
        " ",
        unicodedata.normalize("NFKC", text),
    )
    normalized_target = _WHITESPACE.sub(
        " ",
        unicodedata.normalize("NFKC", target),
    ).strip()
    if not normalized_target:
        return False
    if re.search(r"[\u3400-\u9fff]", normalized_target):
        compact_text = re.sub(r"\s+", "", normalized_text).lower()
        compact_target = re.sub(r"\s+", "", normalized_target).lower()
        return compact_target in compact_text
    return bool(
        re.search(
            rf"(?<![A-Za-z0-9]){re.escape(normalized_target)}(?![A-Za-z0-9])",
            normalized_text,
            re.IGNORECASE,
        )
    )


def protect_glossary_terms(
    text: str,
    terms: list[GlossaryTerm],
) -> tuple[str, list[tuple[str, GlossaryTerm]]]:
    protected = text
    replacements: list[tuple[str, GlossaryTerm]] = []
    next_index = 0

    for entry in sorted(
        dedupe_glossary_terms(terms),
        key=lambda item: len(item.source),
        reverse=True,
    ):
        pattern = compile_term_pattern(entry.source)

        def replace_match(
            _match: re.Match[str],
            term_entry: GlossaryTerm = entry,
        ) -> str:
            nonlocal next_index
            next_index += 1
            token = _GLOSSARY_PLACEHOLDER.format(index=next_index)
            replacements.append((token, term_entry))
            return token

        protected = pattern.sub(replace_match, protected)

    return protected, replacements


def restore_glossary_terms(
    text: str,
    replacements: list[tuple[str, GlossaryTerm]],
) -> GlossaryRestoreResult:
    token_to_term = {token.upper(): term for token, term in replacements}
    found: set[str] = set()

    def replace_token(match: re.Match[str]) -> str:
        index = int(match.group(1))
        token = _GLOSSARY_PLACEHOLDER.format(index=index)
        term = token_to_term.get(token.upper())
        if term is None:
            return match.group(0)
        found.add(token.upper())
        return term.target

    restored_text = _TOKEN_PATTERN.sub(replace_token, text)
    restored_text = _CJK_BOUNDARY_SPACE.sub("", restored_text)
    missing = [
        term
        for token, term in replacements
        if token.upper() not in found
        and not target_in_text(restored_text, term.target)
    ]
    return GlossaryRestoreResult(
        text=restored_text,
        restored=len(found),
        missing=missing,
    )


def glossary_fingerprint(terms: list[GlossaryTerm]) -> str:
    payload = [
        {
            "source": normalize_source_term(term.source),
            "target": normalize_target_term(term.target),
        }
        for term in dedupe_glossary_terms(terms)
    ]
    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()[:16]
