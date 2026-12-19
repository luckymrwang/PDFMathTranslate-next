from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import tempfile
from pathlib import Path
from typing import Any

import pymupdf

from pdf2zh_next.config.model import SettingsModel
from pdf2zh_next.high_level import do_translate_async_stream
from pdf2zh_next.page_quality import assess_pdf_quality
from pdf2zh_next.table_normalizer import normalize_tables_in_pdf


def _copy_pages_as_pdf(source_pdf: Path, pages: list[int], output_pdf: Path) -> None:
    source = pymupdf.open(source_pdf)
    target = pymupdf.open()
    try:
        for page_number in pages:
            target.insert_pdf(source, from_page=page_number - 1, to_page=page_number - 1)
        target.save(output_pdf, garbage=3, deflate=True)
    finally:
        source.close()
        target.close()


def _merge_retried_pages(
    initial_pdf: Path,
    retried_pdf: Path,
    original_pages: list[int],
    output_pdf: Path,
) -> None:
    initial = pymupdf.open(initial_pdf)
    retried = pymupdf.open(retried_pdf)
    merged = pymupdf.open()
    page_map = {
        original_page: index for index, original_page in enumerate(original_pages)
    }
    try:
        for index in range(initial.page_count):
            page_number = index + 1
            if page_number in page_map:
                retry_index = page_map[page_number]
                merged.insert_pdf(
                    retried, from_page=retry_index, to_page=retry_index
                )
            else:
                merged.insert_pdf(initial, from_page=index, to_page=index)
        merged.save(output_pdf, garbage=3, deflate=True)
    finally:
        initial.close()
        retried.close()
        merged.close()


def _build_retry_settings(
    *,
    engine: str,
    lang_in: str,
    lang_out: str,
    output_dir: Path,
    qps: int,
    api_key: str | None = None,
    base_url: str | None = None,
    model: str | None = None,
) -> SettingsModel:
    engine_name = engine.strip().lower()
    if engine_name == "deepseek":
        key = api_key or os.environ.get("DEEPSEEK_API_KEY")
        engine_settings: dict[str, Any] = {
            "translate_engine_type": "DeepSeek",
            "deepseek_api_key": key,
            "deepseek_model": model
            or os.environ.get("DEEPSEEK_MODEL")
            or "deepseek-chat",
            "deepseek_thinking_mode": "disabled",
        }
        resolved_base = base_url or os.environ.get("DEEPSEEK_BASE_URL")
        if resolved_base:
            engine_settings["deepseek_base_url"] = resolved_base
    elif engine_name == "openai":
        key = api_key or os.environ.get("OPENAI_API_KEY")
        engine_settings = {
            "translate_engine_type": "OpenAI",
            "openai_api_key": key,
            "openai_model": model
            or os.environ.get("OPENAI_MODEL")
            or "gpt-4o-mini",
        }
        resolved_base = base_url or os.environ.get("OPENAI_BASE_URL")
        if resolved_base:
            engine_settings["openai_base_url"] = resolved_base
    else:
        raise ValueError(f"unsupported retry engine: {engine}")

    settings = SettingsModel(translate_engine_settings=engine_settings)
    settings.translation.lang_in = lang_in
    settings.translation.lang_out = lang_out
    settings.translation.output = str(output_dir)
    settings.translation.qps = qps
    settings.translation.min_text_length = 2
    settings.translation.no_auto_extract_glossary = True
    settings.pdf.no_dual = True
    settings.pdf.no_mono = False
    settings.pdf.watermark_output_mode = "no_watermark"
    settings.pdf.skip_image_translation = True
    return settings


async def _run_translation(settings: SettingsModel, input_pdf: Path) -> Path:
    result_path: Path | None = None
    async for event in do_translate_async_stream(settings, input_pdf):
        if event["type"] == "error":
            raise RuntimeError(event.get("error", "translation failed"))
        if event["type"] == "finish":
            result = event["translate_result"]
            result_path = result.mono_pdf_path or result.dual_pdf_path
            if result_path is None:
                raise RuntimeError("translation finished without an output PDF")
            break
    if result_path is None:
        raise RuntimeError("translation did not produce a result")
    return Path(result_path)


def _retranslate_pages(
    normalized_source: Path,
    pages: list[int],
    *,
    engine: str,
    lang_in: str,
    lang_out: str,
    qps: int,
    work_dir: Path,
    api_key: str | None = None,
    base_url: str | None = None,
    model: str | None = None,
) -> Path:
    subset_pdf = work_dir / "retry-source.pdf"
    _copy_pages_as_pdf(normalized_source, pages, subset_pdf)
    retry_output_dir = work_dir / "retry-output"
    retry_output_dir.mkdir(parents=True, exist_ok=True)
    settings = _build_retry_settings(
        engine=engine,
        lang_in=lang_in,
        lang_out=lang_out,
        output_dir=retry_output_dir,
        qps=qps,
        api_key=api_key,
        base_url=base_url,
        model=model,
    )
    return asyncio.run(_run_translation(settings, subset_pdf))


def run_p0_pipeline(
    source_pdf: str | Path,
    initial_translated_pdf: str | Path,
    output_pdf: str | Path,
    *,
    report_path: str | Path | None = None,
    work_dir: str | Path | None = None,
    retry_engine: str = "deepseek",
    lang_in: str = "en",
    lang_out: str = "zh",
    qps: int = 4,
    retry_api_key: str | None = None,
    retry_base_url: str | None = None,
    retry_model: str | None = None,
    initial_is_normalized: bool = False,
    require_normalized_tables: bool = True,
) -> dict[str, Any]:
    source_path = Path(source_pdf).resolve()
    initial_path = Path(initial_translated_pdf).resolve()
    output_path = Path(output_pdf).resolve()
    work_path = (
        Path(work_dir).resolve()
        if work_dir is not None
        else Path(tempfile.mkdtemp(prefix="pdf2zh-p0-"))
    )
    work_path.mkdir(parents=True, exist_ok=True)

    normalized_source = work_path / "normalized-source.pdf"
    table_report = normalize_tables_in_pdf(source_path, normalized_source)
    table_pages = set(table_report["pages_with_tables"])

    initial_quality = assess_pdf_quality(
        source_path,
        initial_path,
        table_pages=table_pages,
        normalized_pages=table_pages if initial_is_normalized else set(),
        require_normalized_tables=require_normalized_tables,
    )
    retry_pages = initial_quality["retry_pages"]

    if retry_pages:
        retried_pdf = _retranslate_pages(
            normalized_source,
            retry_pages,
            engine=retry_engine,
            lang_in=lang_in,
            lang_out=lang_out,
            qps=qps,
            work_dir=work_path,
            api_key=retry_api_key,
            base_url=retry_base_url,
            model=retry_model,
        )
        _merge_retried_pages(initial_path, retried_pdf, retry_pages, output_path)
        retried_pdf_path: str | None = str(retried_pdf)
    else:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(initial_path, output_path)
        retried_pdf_path = None

    final_quality = assess_pdf_quality(
        source_path,
        output_path,
        table_pages=table_pages,
        normalized_pages=table_pages,
        require_normalized_tables=require_normalized_tables,
    )
    report: dict[str, Any] = {
        "source_pdf": str(source_path),
        "initial_translated_pdf": str(initial_path),
        "output_pdf": str(output_path),
        "work_dir": str(work_path),
        "normalized_source_pdf": str(normalized_source),
        "retry_engine": retry_engine,
        "table_pages": sorted(table_pages),
        "table_normalization": table_report,
        "initial_quality": initial_quality,
        "retried_pages": retry_pages,
        "retried_pdf": retried_pdf_path,
        "final_quality": final_quality,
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
        description="P0 translation quality pipeline: table normalization, page QA and retry"
    )
    parser.add_argument("source_pdf")
    parser.add_argument("initial_translated_pdf")
    parser.add_argument("output_pdf")
    parser.add_argument("--report", dest="report_path")
    parser.add_argument("--work-dir")
    parser.add_argument("--retry-engine", default="deepseek")
    parser.add_argument("--lang-in", default="en")
    parser.add_argument("--lang-out", default="zh")
    parser.add_argument("--qps", type=int, default=4)
    parser.add_argument("--retry-api-key")
    parser.add_argument("--retry-base-url")
    parser.add_argument("--retry-model")
    parser.add_argument("--initial-is-normalized", action="store_true")
    parser.add_argument(
        "--allow-unnormalized-tables",
        action="store_true",
        help="Disable the table normalization gate for the initial translation",
    )
    args = parser.parse_args()
    report = run_p0_pipeline(
        args.source_pdf,
        args.initial_translated_pdf,
        args.output_pdf,
        report_path=args.report_path,
        work_dir=args.work_dir,
        retry_engine=args.retry_engine,
        lang_in=args.lang_in,
        lang_out=args.lang_out,
        qps=args.qps,
        retry_api_key=args.retry_api_key,
        retry_base_url=args.retry_base_url,
        retry_model=args.retry_model,
        initial_is_normalized=args.initial_is_normalized,
        require_normalized_tables=not args.allow_unnormalized_tables,
    )
    print(
        json.dumps(
            {
                "output_pdf": report["output_pdf"],
                "table_pages": report["table_pages"],
                "retried_pages": report["retried_pages"],
                "retry_review_pages": report["initial_quality"]["review_pages"],
                "final_retry_pages": report["final_quality"]["retry_pages"],
                "final_review_pages": report["final_quality"]["review_pages"],
            },
            ensure_ascii=False,
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
