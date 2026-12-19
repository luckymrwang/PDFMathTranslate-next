from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import tempfile
from pathlib import Path
from typing import Any

from babeldoc.glossary import Glossary

from pdf2zh_next.config.model import SettingsModel
from pdf2zh_next.glossary_support import GlossaryTerm
from pdf2zh_next.glossary_support import infer_glossary_category
from pdf2zh_next.high_level import do_translate_async_stream
from pdf2zh_next.p0_pipeline import _copy_pages_as_pdf
from pdf2zh_next.p0_pipeline import _merge_retried_pages
from pdf2zh_next.page_quality import assess_pdf_quality
from pdf2zh_next.table_normalizer import normalize_tables_in_pdf
from pdf2zh_next.terminology_quality import assess_terminology_quality


def _build_engine_settings(
    *,
    engine: str,
    api_key: str | None,
    base_url: str | None,
    model: str | None,
) -> dict[str, Any]:
    engine_name = engine.strip().lower()
    if engine_name in {"bing", "bing_web"}:
        return {"translate_engine_type": "Bing"}
    if engine_name == "openai":
        settings: dict[str, Any] = {
            "translate_engine_type": "OpenAI",
            "openai_api_key": api_key or os.environ.get("OPENAI_API_KEY"),
            "openai_model": model
            or os.environ.get("OPENAI_MODEL")
            or "gpt-5.6-luna",
            "openai_timeout": "300",
        }
        resolved_base = base_url or os.environ.get("OPENAI_BASE_URL")
        if resolved_base:
            settings["openai_base_url"] = resolved_base
        return settings
    if engine_name == "deepseek":
        settings = {
            "translate_engine_type": "DeepSeek",
            "deepseek_api_key": api_key or os.environ.get("DEEPSEEK_API_KEY"),
            "deepseek_model": model
            or os.environ.get("DEEPSEEK_MODEL")
            or "deepseek-chat",
            "deepseek_thinking_mode": "disabled",
        }
        resolved_base = base_url or os.environ.get("DEEPSEEK_BASE_URL")
        if resolved_base:
            settings["deepseek_base_url"] = resolved_base
        return settings
    if engine_name == "azure":
        settings = {
            "translate_engine_type": "Azure",
            "azure_api_key": api_key or os.environ.get("AZURE_TRANSLATOR_KEY"),
            "azure_endpoint": base_url
            or os.environ.get("AZURE_TRANSLATOR_ENDPOINT")
            or "https://api.cognitive.microsofttranslator.com",
            "azure_region": model
            or os.environ.get("AZURE_TRANSLATOR_REGION")
            or "global",
            "azure_fallback_bing": True,
        }
        fallback_key = os.environ.get("AZURE_FALLBACK_API_KEY")
        if fallback_key:
            settings["azure_fallback_openai_base_url"] = os.environ.get(
                "AZURE_FALLBACK_BASE_URL"
            )
            settings["azure_fallback_openai_api_key"] = fallback_key
            settings["azure_fallback_openai_model"] = os.environ.get(
                "AZURE_FALLBACK_MODEL",
                "workbuddy-ai/hy4flash-free",
            )
        return settings
    raise ValueError(f"unsupported engine: {engine}")


def _build_settings(
    *,
    engine_settings: dict[str, Any],
    glossary_csv: Path | None,
    term_engine: dict[str, Any] | None,
    fallback_term_engine: dict[str, Any] | None = None,
    lang_in: str,
    lang_out: str,
    output_dir: Path,
    qps: int,
    ignore_cache: bool = False,
) -> SettingsModel:
    settings = SettingsModel(
        translate_engine_settings=engine_settings,
        term_extraction_engine_settings=term_engine,
        term_extraction_fallback_engine_settings=fallback_term_engine,
    )
    settings.translation.lang_in = lang_in
    settings.translation.lang_out = lang_out
    settings.translation.output = str(output_dir)
    settings.translation.qps = qps
    settings.translation.ignore_cache = ignore_cache
    settings.translation.min_text_length = 2
    settings.translation.glossaries = str(glossary_csv) if glossary_csv else None
    settings.translation.no_auto_extract_glossary = glossary_csv is not None
    settings.translation.save_auto_extracted_glossary = True
    settings.pdf.no_dual = True
    settings.pdf.no_mono = False
    settings.pdf.watermark_output_mode = "no_watermark"
    settings.pdf.skip_image_translation = True
    settings.pdf.translate_table_text = True
    return settings


async def _run_translation_capture(
    settings: SettingsModel,
    input_pdf: Path,
) -> tuple[Path, dict[str, Any]]:
    result_path: Path | None = None
    finish_event: dict[str, Any] = {}
    async for event in do_translate_async_stream(settings, input_pdf):
        if event["type"] == "error":
            raise RuntimeError(event.get("error", "translation failed"))
        if event["type"] == "finish":
            finish_event = event
            result = event["translate_result"]
            result_path = result.mono_pdf_path or result.dual_pdf_path
            if result_path is None:
                raise RuntimeError("translation finished without an output PDF")
            break
    if result_path is None:
        raise RuntimeError("translation did not produce a result")
    return Path(result_path), finish_event


def _retranslate_pages(
    normalized_source: Path,
    pages: list[int],
    *,
    engine_settings: dict[str, Any],
    glossary_csv: Path | None,
    term_engine: dict[str, Any] | None,
    fallback_term_engine: dict[str, Any] | None = None,
    lang_in: str,
    lang_out: str,
    qps: int,
    work_dir: Path,
) -> tuple[Path, dict[str, Any]]:
    subset_pdf = work_dir / "retry-source.pdf"
    _copy_pages_as_pdf(normalized_source, pages, subset_pdf)
    retry_output_dir = work_dir / "retry-output"
    retry_output_dir.mkdir(parents=True, exist_ok=True)
    settings = _build_settings(
        engine_settings=engine_settings,
        glossary_csv=glossary_csv,
        term_engine=term_engine,
        fallback_term_engine=fallback_term_engine,
        lang_in=lang_in,
        lang_out=lang_out,
        output_dir=retry_output_dir,
        qps=qps,
        ignore_cache=True,
    )
    settings.translation.no_auto_extract_glossary = True
    return asyncio.run(_run_translation_capture(settings, subset_pdf))


def run_p1_pipeline(
    source_pdf: str | Path,
    output_pdf: str | Path,
    *,
    report_path: str | Path | None = None,
    work_dir: str | Path | None = None,
    engine: str = "bing",
    model: str | None = None,
    api_key: str | None = None,
    base_url: str | None = None,
    glossary_model: str | None = None,
    glossary_api_key: str | None = None,
    glossary_base_url: str | None = None,
    glossary_fallback_model: str | None = None,
    glossary_fallback_api_key: str | None = None,
    glossary_fallback_base_url: str | None = None,
    lang_in: str = "en",
    lang_out: str = "zh",
    qps: int = 4,
) -> dict[str, Any]:
    source_path = Path(source_pdf).resolve()
    output_path = Path(output_pdf).resolve()
    work_path = (
        Path(work_dir).resolve()
        if work_dir is not None
        else Path(tempfile.mkdtemp(prefix="pdf2zh-p1-"))
    )
    work_path.mkdir(parents=True, exist_ok=True)

    normalized_source = work_path / "normalized-source.pdf"
    table_report = normalize_tables_in_pdf(source_path, normalized_source)
    table_pages = set(table_report["pages_with_tables"])

    engine_settings = _build_engine_settings(
        engine=engine,
        api_key=api_key,
        base_url=base_url,
        model=model,
    )
    term_engine = (
        _build_engine_settings(
            engine="openai",
            api_key=glossary_api_key,
            base_url=glossary_base_url,
            model=glossary_model,
        )
        if glossary_model else None
    )
    fallback_term_engine = (
        _build_engine_settings(
            engine="openai",
            api_key=glossary_fallback_api_key,
            base_url=glossary_fallback_base_url,
            model=glossary_fallback_model,
        )
        if glossary_fallback_model else None
    )
    initial_output_dir = work_path / "initial-output"
    initial_output_dir.mkdir(parents=True, exist_ok=True)
    initial_settings = _build_settings(
        engine_settings=engine_settings,
        glossary_csv=None,
        term_engine=term_engine,
        fallback_term_engine=fallback_term_engine,
        lang_in=lang_in,
        lang_out=lang_out,
        output_dir=initial_output_dir,
        qps=qps,
    )
    initial_pdf, initial_event = asyncio.run(
        _run_translation_capture(initial_settings, normalized_source)
    )

    glossary_csv = initial_event["translate_result"].auto_extracted_glossary_path
    glossary_report = initial_event.get("dynamic_glossary") or {}
    glossary_terms = []
    if glossary_csv:
        native = Glossary.from_csv(Path(glossary_csv), lang_out)
        glossary_terms = [
            GlossaryTerm(
                entry.source,
                entry.target,
                category=infer_glossary_category(entry.source, entry.target),
            )
            for entry in native.entries
        ]
    elif glossary_report.get("count"):
        raise RuntimeError("BabelDOC did not export the extracted glossary")
    initial_page_quality = assess_pdf_quality(
        source_path,
        initial_pdf,
        table_pages=table_pages,
        normalized_pages=table_pages,
        require_normalized_tables=True,
    )
    initial_terminology_quality = assess_terminology_quality(
        normalized_source,
        initial_pdf,
        glossary_terms,
    )
    retry_pages = sorted(
        set(initial_page_quality["retry_pages"])
        | set(initial_terminology_quality["retry_pages"])
    )

    retry_event: dict[str, Any] = {}
    if retry_pages:
        retried_pdf, retry_event = _retranslate_pages(
            normalized_source,
            retry_pages,
            engine_settings=engine_settings,
            glossary_csv=glossary_csv,
            term_engine=term_engine,
            fallback_term_engine=fallback_term_engine,
            lang_in=lang_in,
            lang_out=lang_out,
            qps=qps,
            work_dir=work_path,
        )
        _merge_retried_pages(
            initial_pdf,
            retried_pdf,
            retry_pages,
            output_path,
        )
        retried_pdf_path: str | None = str(retried_pdf)
    else:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(initial_pdf, output_path)
        retried_pdf_path = None

    final_page_quality = assess_pdf_quality(
        source_path,
        output_path,
        table_pages=table_pages,
        normalized_pages=table_pages,
        require_normalized_tables=True,
    )
    final_terminology_quality = assess_terminology_quality(
        normalized_source,
        output_path,
        glossary_terms,
    )

    report: dict[str, Any] = {
        "source_pdf": str(source_path),
        "output_pdf": str(output_path),
        "work_dir": str(work_path),
        "normalized_source_pdf": str(normalized_source),
        "requested_engine": engine,
        "requested_model": model,
        "engine_usage": {
            "initial": initial_event.get("engine_usage", {}),
            "retry": retry_event.get("engine_usage", {}),
        },
        "table_pages": sorted(table_pages),
        "table_normalization": table_report,
        "dynamic_glossary": {
            **glossary_report,
            "csv_path": str(glossary_csv) if glossary_csv else None,
        },
        "glossary_terms": [term.to_dict() for term in glossary_terms],
        "initial_page_quality": initial_page_quality,
        "initial_terminology_quality": initial_terminology_quality,
        "retried_pages": retry_pages,
        "retried_pdf": retried_pdf_path,
        "final_page_quality": final_page_quality,
        "final_terminology_quality": final_terminology_quality,
    }
    if report_path is not None:
        report_file = Path(report_path)
        report_file.parent.mkdir(parents=True, exist_ok=True)
        report_file.write_text(
            json.dumps(report, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    return report


def main() -> None:
    parser = argparse.ArgumentParser(
        description="P1 translation pipeline: dynamic glossary, all-engine terminology, QA and retry"
    )
    parser.add_argument("source_pdf")
    parser.add_argument("output_pdf")
    parser.add_argument("--report", dest="report_path")
    parser.add_argument("--work-dir")
    parser.add_argument("--engine", default="bing")
    parser.add_argument("--model")
    parser.add_argument("--api-key")
    parser.add_argument("--base-url")
    parser.add_argument("--glossary-model")
    parser.add_argument("--glossary-api-key")
    parser.add_argument("--glossary-base-url")
    parser.add_argument("--glossary-fallback-model")
    parser.add_argument("--glossary-fallback-api-key")
    parser.add_argument("--glossary-fallback-base-url")
    parser.add_argument("--lang-in", default="en")
    parser.add_argument("--lang-out", default="zh")
    parser.add_argument("--qps", type=int, default=4)
    args = parser.parse_args()
    report = run_p1_pipeline(
        args.source_pdf,
        args.output_pdf,
        report_path=args.report_path,
        work_dir=args.work_dir,
        engine=args.engine,
        model=args.model,
        api_key=args.api_key,
        base_url=args.base_url,
        glossary_model=args.glossary_model,
        glossary_api_key=args.glossary_api_key,
        glossary_base_url=args.glossary_base_url,
        glossary_fallback_model=args.glossary_fallback_model,
        glossary_fallback_api_key=args.glossary_fallback_api_key,
        glossary_fallback_base_url=args.glossary_fallback_base_url,
        lang_in=args.lang_in,
        lang_out=args.lang_out,
        qps=args.qps,
    )
    print(
        json.dumps(
            {
                "output_pdf": report["output_pdf"],
                "requested_engine": report["requested_engine"],
                "requested_model": report["requested_model"],
                "glossary_count": report["dynamic_glossary"].get("count", 0),
                "retried_pages": report["retried_pages"],
                "final_page_issues": report["final_page_quality"]["retry_pages"],
                "final_terminology_issues": report["final_terminology_quality"][
                    "retry_pages"
                ],
                "engine_usage": report["engine_usage"],
            },
            ensure_ascii=False,
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
