"""HTTP API for pdf2zh_next, wrapping `do_translate_async_stream`.

A thin, mostly-stateless FastAPI service intended to sit behind a business
gateway (e.g. a Go service handling WeChat auth, OSS, billing and queueing).

Flow:
    POST   /v1/translate            upload a PDF + settings  -> {"id": ...}
    GET    /v1/translate/{id}/stream live progress via SSE (Server-Sent Events)
    GET    /v1/translate/{id}        poll current status (for non-SSE clients)
    GET    /v1/translate/{id}/mono   download monolingual result PDF
    GET    /v1/translate/{id}/dual   download bilingual result PDF
    DELETE /v1/translate/{id}        cancel a running task / clean up
    GET    /health                   liveness probe

The service keeps task state in memory, so a single task's stream/poll/download
requests must reach the same worker. For multi-worker horizontal scaling, put a
queue (Redis/MQ) and shared object storage in the gateway layer and treat each
Python worker as a stateless unit.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import shutil
import sys
import tempfile
import time
import uuid
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from dataclasses import field
from pathlib import Path
from typing import Any
from typing import Literal

from fastapi import FastAPI
from fastapi import Form
from fastapi import Header
from fastapi import HTTPException
from fastapi import UploadFile
from fastapi.responses import FileResponse
from fastapi.responses import Response
from pydantic import BaseModel
from pydantic import Field
from sse_starlette.sse import EventSourceResponse

from pdf2zh_next.config.model import SettingsModel
from pdf2zh_next.high_level import do_translate_async_stream

logger = logging.getLogger(__name__)

# --- configuration (overridable via environment) -------------------------------

WORK_DIR = Path(os.environ.get("PDF2ZH_WORK_DIR", tempfile.gettempdir()) ) / "pdf2zh_api"
MAX_CONCURRENT = int(os.environ.get("PDF2ZH_MAX_CONCURRENT", "2"))
TASK_TTL_SECONDS = int(os.environ.get("PDF2ZH_TASK_TTL", str(2 * 60 * 60)))
UPLOAD_CHUNK_SIZE = 1 << 20  # 1 MiB

# Translation tuning defaults, overridable via environment. A value of 0 (or an
# empty env var) means "unset". max_pages_per_part only splits documents larger
# than it, and BabelDOC rejects values below 50, so leave it unset by default.
DEFAULT_QPS = int(os.environ.get("PDF2ZH_QPS", "4"))
DEFAULT_POOL_MAX_WORKERS = int(os.environ.get("PDF2ZH_POOL_MAX_WORKERS", "4")) or None
DEFAULT_MAX_PAGES_PER_PART = int(os.environ.get("PDF2ZH_MAX_PAGES_PER_PART", "0")) or None
DEFAULT_NO_MONO = os.environ.get("PDF2ZH_NO_MONO", "true").lower() in (
    "1",
    "true",
    "yes",
    "on",
)
# A round that leaves paragraphs untranslated is never delivered. By default the
# gateway owns the durable retry schedule; successful paragraphs are already in
# the persistent translation cache, so its next task only sends missing
# paragraphs. Standalone deployments can enable short in-process rounds here.
INCOMPLETE_RETRIES = max(
    0, int(os.environ.get("PDF2ZH_INCOMPLETE_RETRIES", "0"))
)
INCOMPLETE_RETRY_DELAY = max(
    0.0, float(os.environ.get("PDF2ZH_INCOMPLETE_RETRY_DELAY", "60"))
)
INCOMPLETE_TRANSLATION = "incomplete_translation"

_SENTINEL = object()  # marks end of an SSE stream


# --- request / response models -------------------------------------------------


class TranslateRequest(BaseModel):
    """Translation parameters sent alongside the uploaded PDF.

    `translate_engine_settings` is passed straight to `SettingsModel` and
    validated against its discriminated union, e.g.:
        {"translate_engine_type": "Google"}
        {"translate_engine_type": "OpenAI", "openai_api_key": "sk-...",
         "openai_model": "gpt-4o-mini"}
    """

    lang_in: str = Field(default="en")
    lang_out: str = Field(default="zh")
    qps: int = Field(default=DEFAULT_QPS)
    pages: str | None = Field(default=None)
    only_include_translated_page: bool = Field(default=False)
    no_mono: bool = Field(default=DEFAULT_NO_MONO)
    no_dual: bool = Field(default=False)
    max_pages_per_part: int | None = Field(default=DEFAULT_MAX_PAGES_PER_PART)
    pool_max_workers: int | None = Field(default=DEFAULT_POOL_MAX_WORKERS)
    skip_image_translation: bool = Field(default=True)
    translate_table_text: bool = Field(default=False)
    # Paragraphs shorter than this are left untranslated. None picks a value from
    # lang_in, see _default_min_text_length.
    min_text_length: int | None = Field(default=None, ge=0)
    watermark_output_mode: Literal["watermarked", "no_watermark", "both"] = Field(
        default="no_watermark"
    )
    term_extraction_engine_settings: dict[str, Any] | None = None
    term_extraction_fallback_engine_settings: dict[str, Any] | None = None
    translate_engine_settings: dict[str, Any] = Field(
        default_factory=lambda: {"translate_engine_type": "Google"}
    )


# --- in-memory task store ------------------------------------------------------


@dataclass
class TaskState:
    task_id: str
    input_path: Path
    output_dir: Path
    created_at: float = field(default_factory=time.time)
    status: str = "queued"  # queued | running | finished | error | cancelled
    stage: str = ""
    progress: float = 0.0  # 0-100 overall progress
    error: str | None = None
    error_type: str | None = None
    mono_path: Path | None = None
    dual_path: Path | None = None
    total_seconds: float | None = None
    token_usage: dict[str, Any] = field(default_factory=dict)
    engine_usage: dict[str, Any] = field(default_factory=dict)
    dynamic_glossary: dict[str, Any] = field(default_factory=dict)
    # Paragraphs the translator failed on, left in the source language.
    untranslated_paragraphs: int = 0
    done: bool = False
    history: list[dict[str, Any]] = field(default_factory=list)
    subscribers: set[asyncio.Queue] = field(default_factory=set)
    worker: asyncio.Task | None = None
    # The scan verdict flagged the PDF: it goes to the scan worker, not to BabelDOC.
    scanned: bool = False

    def publish(self, event: dict[str, Any]) -> None:
        """Record an event and fan it out to all live SSE subscribers.

        Runs without awaits, so it is atomic on the event loop.
        """
        self.history.append(event)
        for q in self.subscribers:
            q.put_nowait(event)

    def subscribe(self) -> asyncio.Queue:
        """Return a queue pre-filled with history, then live events."""
        q: asyncio.Queue = asyncio.Queue()
        for event in self.history:
            q.put_nowait(event)
        if self.done:
            q.put_nowait(_SENTINEL)
        else:
            self.subscribers.add(q)
        return q

    def finish_stream(self) -> None:
        self.done = True
        for q in self.subscribers:
            q.put_nowait(_SENTINEL)
        self.subscribers.clear()


_tasks: dict[str, TaskState] = {}
_semaphore: asyncio.Semaphore | None = None


def _get_semaphore() -> asyncio.Semaphore:
    global _semaphore
    if _semaphore is None:
        _semaphore = asyncio.Semaphore(MAX_CONCURRENT)
    return _semaphore


# --- settings construction -----------------------------------------------------

# BabelDOC skips paragraphs under 5 characters. That suits Latin scripts, where
# such fragments are mostly abbreviations a translator gets wrong out of context
# ("No." -> "不。"), but 2-4 Chinese, Japanese or Korean characters are whole
# words: invoice and form tables (居民，项目名称，数 量) stayed untranslated.
# One character stays skipped: vertical labels are split into single characters.
CJK_MIN_TEXT_LENGTH = 2
DEFAULT_MIN_TEXT_LENGTH = 5
_CJK_LANGS = ("zh", "ja", "ko")


def _default_min_text_length(lang_in: str) -> int:
    base = (lang_in or "").strip().lower().replace("_", "-").split("-")[0]
    return CJK_MIN_TEXT_LENGTH if base in _CJK_LANGS else DEFAULT_MIN_TEXT_LENGTH


def _build_settings(req: TranslateRequest, output_dir: Path) -> SettingsModel:
    settings = SettingsModel(
        translate_engine_settings=req.translate_engine_settings,
        term_extraction_engine_settings=req.term_extraction_engine_settings,
        term_extraction_fallback_engine_settings=(
            req.term_extraction_fallback_engine_settings
        ),
    )
    settings.translation.lang_in = req.lang_in
    settings.translation.lang_out = req.lang_out
    settings.translation.min_text_length = (
        req.min_text_length
        if req.min_text_length is not None
        else _default_min_text_length(req.lang_in)
    )
    settings.translation.qps = req.qps
    settings.translation.pool_max_workers = req.pool_max_workers
    settings.translation.output = str(output_dir)
    settings.pdf.pages = req.pages
    settings.pdf.only_include_translated_page = req.only_include_translated_page
    settings.pdf.max_pages_per_part = req.max_pages_per_part
    settings.pdf.no_mono = req.no_mono
    settings.pdf.no_dual = req.no_dual
    settings.pdf.skip_image_translation = req.skip_image_translation
    settings.pdf.translate_table_text = req.translate_table_text
    settings.pdf.watermark_output_mode = req.watermark_output_mode
    return settings


# BabelDOC emits English stage names; surface Chinese labels to clients.
_STAGE_ZH = {
    "Parse PDF and Create Intermediate Representation": "解析 PDF",
    "DetectScannedFile": "检测扫描件",
    "Parse Page Layout": "识别页面版面",
    "Parse Paragraphs": "识别段落",
    "Parse Formulas and Styles": "识别公式与样式",
    "Parse Table": "识别表格",
    "Remove Char Descent": "处理字符基线",
    "Automatic Term Extraction": "自动提取术语",
    "Translate Paragraphs": "翻译段落",
    "Typesetting": "排版",
    "Add Fonts": "嵌入字体",
    "Subset font": "字体子集化",
    "Generate drawing instructions": "生成绘制指令",
    "Add Debug Information": "添加调试信息",
    "Save PDF": "保存 PDF",
}


def _serialize_event(event: dict[str, Any], task: TaskState) -> dict[str, Any]:
    """Convert a babeldoc event into a JSON-safe dict and update task state."""
    etype = event.get("type")

    if etype in ("progress_start", "progress_update", "progress_end"):
        stage = _STAGE_ZH.get(event.get("stage"), event.get("stage"))
        task.status = "running"
        task.stage = stage
        task.progress = float(event.get("overall_progress", task.progress))
        return {
            "type": etype,
            "stage": stage,
            "overall_progress": event.get("overall_progress"),
            "part_index": event.get("part_index"),
            "total_parts": event.get("total_parts"),
            "stage_current": event.get("stage_current"),
            "stage_total": event.get("stage_total"),
        }

    if etype == "finish":
        result = event.get("translate_result")
        mono = getattr(result, "mono_pdf_path", None)
        dual = getattr(result, "dual_pdf_path", None)
        task.mono_path = Path(mono) if mono else None
        task.dual_path = Path(dual) if dual else None
        task.total_seconds = getattr(result, "total_seconds", None)
        task.token_usage = event.get("token_usage", {}) or {}
        task.engine_usage = event.get("engine_usage", {}) or {}
        task.dynamic_glossary = event.get("dynamic_glossary", {}) or {}
        task.untranslated_paragraphs = int(event.get("untranslated_paragraphs") or 0)
        task.status = "finished"
        task.progress = 100.0
        return {
            "type": "finish",
            "total_seconds": task.total_seconds,
            "mono_url": f"/v1/translate/{task.task_id}/mono" if mono else None,
            "dual_url": f"/v1/translate/{task.task_id}/dual" if dual else None,
            "token_usage": task.token_usage,
            "engine_usage": task.engine_usage,
            "dynamic_glossary": task.dynamic_glossary,
            "untranslated_paragraphs": task.untranslated_paragraphs,
        }

    if etype == "error":
        task.status = "error"
        task.error = str(event.get("error", "Unknown error"))
        task.error_type = event.get("error_type", "UnknownError")
        if "generated by BabelDOC" in task.error:
            task.error_type = ALREADY_TRANSLATED
            task.error = "该文件已是翻译后的译文 PDF，请上传原始文档"
        elif task.error_type == "DocumentTooComplexError":
            task.error_type = DOCUMENT_TOO_COMPLEX
            task.error = "该 PDF 结构过于复杂，超出解析安全上限，无法翻译"
        elif task.error_type == "ScannedPDFDetectedError":
            task.error_type = SCANNED_PDF
            task.error = "该 PDF 是扫描件（页面是图片），无法直接翻译文字"
        return {
            "type": "error",
            "error": task.error,
            "error_type": task.error_type,
            "details": event.get("details", ""),
        }

    # Unknown event type: pass through best-effort.
    return {"type": etype or "unknown"}


async def _log_page_quality(task: TaskState, settings: SettingsModel, result: Any) -> None:
    translation = settings.translation
    if translation.lang_in.lower() != "en" or translation.lang_out.lower() not in (
        "zh", "zh-cn", "zh-tw", "zh-hans", "zh-hant",
    ):
        return
    limit = "0"
    if settings.pdf.pages:
        selected = re.fullmatch(r"1-([1-9][0-9]*)", settings.pdf.pages)
        if not selected:
            return
        limit = selected.group(1)
    mono = getattr(result, "mono_pdf_path", None)
    output = mono or getattr(result, "dual_pdf_path", None)
    if not output:
        return
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "pdf2zh_next.page_quality",
        str(task.input_path), str(output), "mono" if mono else "dual", limit,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        stdout, _ = await asyncio.wait_for(process.communicate(), timeout=10)
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    if process.returncode:
        raise RuntimeError("Page quality worker failed")
    report = json.loads(stdout.splitlines()[-1])
    if report["issues"]:
        logger.warning("page_quality task=%s report=%s", task.task_id, report)
    else:
        logger.info("page_quality task=%s pages=%d", task.task_id, report["pages"])


async def _run_translation(task: TaskState, settings: SettingsModel) -> None:
    """Drive do_translate_async_stream and publish serialized events."""
    if task.scanned:
        # BabelDOC 0.8 translates some scans itself (an OCR layer under the page image),
        # so its own check can no longer be trusted to hand them to the scan worker.
        task.publish(_serialize_event({
            "type": "error",
            "error": "scanned PDF",
            "error_type": "ScannedPDFDetectedError",
        }, task))
        task.finish_stream()
        return
    sem = _get_semaphore()
    task.status = "running"
    try:
        base_output = Path(settings.translation.output or task.output_dir)
        for attempt in range(INCOMPLETE_RETRIES + 1):
            attempt_output = (
                base_output
                if attempt == 0
                else base_output / f"retry-{attempt + 1}"
            )
            attempt_output.mkdir(parents=True, exist_ok=True)
            settings.translation.output = str(attempt_output)
            missing = 0
            terminal = False
            stream = None
            try:
                async with sem:
                    stream = do_translate_async_stream(settings, task.input_path)
                    try:
                        async for event in stream:
                            event_type = event.get("type")
                            if event_type == "finish":
                                missing = int(
                                    event.get("untranslated_paragraphs") or 0
                                )
                                if missing > 0:
                                    # Let the translation subprocess finish and
                                    # close its pipe before starting the next round.
                                    continue
                                try:
                                    await _log_page_quality(
                                        task, settings, event.get("translate_result")
                                    )
                                except Exception as error:
                                    logger.warning(
                                        "page_quality skipped task=%s reason=%s",
                                        task.task_id,
                                        type(error).__name__,
                                    )
                            task.publish(_serialize_event(event, task))
                            if event_type == "finish":
                                terminal = True
                                continue
                            if event_type == "error":
                                terminal = True
                                break
                    finally:
                        if stream is not None:
                            await stream.aclose()
            except asyncio.CancelledError:
                task.status = "cancelled"
                task.publish(
                    {
                        "type": "error",
                        "error": "cancelled",
                        "error_type": "Cancelled",
                        "details": "",
                    }
                )
                raise
            except Exception as e:  # noqa: BLE001 - surface any failure to the client
                logger.exception("translation task %s failed", task.task_id)
                task.status = "error"
                task.error = str(e)
                task.error_type = e.__class__.__name__
                task.publish(
                    {
                        "type": "error",
                        "error": task.error,
                        "error_type": task.error_type,
                        "details": "",
                    }
                )
                return
            if terminal:
                return
            if missing <= 0:
                task.status = "error"
                task.error = "Translation ended without a result"
                task.error_type = "MissingResult"
                task.publish(
                    {
                        "type": "error",
                        "error": task.error,
                        "error_type": task.error_type,
                        "details": "",
                    }
                )
                return
            task.mono_path = None
            task.dual_path = None
            task.untranslated_paragraphs = missing
            if attempt >= INCOMPLETE_RETRIES:
                task.publish(
                    _serialize_event(
                        {
                            "type": "error",
                            "error": (
                                f"仍有 {missing} 个段落未翻译，"
                                "本任务不会交付不完整译文"
                            ),
                            "error_type": INCOMPLETE_TRANSLATION,
                            "details": "",
                        },
                        task,
                    )
                )
                return
            delay = INCOMPLETE_RETRY_DELAY * (2**attempt)
            logger.warning(
                "translation task %s has %d untranslated paragraphs; "
                "retrying missing paragraphs in %.0f seconds (%d/%d)",
                task.task_id,
                missing,
                delay,
                attempt + 1,
                INCOMPLETE_RETRIES,
            )
            task.publish(
                _serialize_event(
                    {
                        "type": "progress_update",
                        "stage": "正在翻译文档，请稍候",
                        "overall_progress": task.progress,
                    },
                    task,
                )
            )
            if delay > 0:
                await asyncio.sleep(delay)
    finally:
        task.finish_stream()


# --- FastAPI app ---------------------------------------------------------------


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    WORK_DIR.mkdir(parents=True, exist_ok=True)
    # Task state is in memory, so task dirs left by a previous process are orphans.
    for child in WORK_DIR.iterdir():
        if child.is_dir() and re.fullmatch(r"[0-9a-f]{32}", child.name):
            shutil.rmtree(child, ignore_errors=True)
    _get_semaphore()
    cleanup = asyncio.create_task(_cleanup_loop())
    try:
        yield
    finally:
        cleanup.cancel()


app = FastAPI(title="pdf2zh_next HTTP API", version="1.0.0", lifespan=_lifespan)


def _azure_status() -> dict[str, Any]:
    """Whether the Azure engine is serving or has fallen back to Bing (see azure.py)."""
    try:
        from pdf2zh_next.translator.translator_impl.azure import fallback_status

        return fallback_status()
    except Exception:  # health must answer even if the engine cannot be imported
        return {"state": "ok"}


@app.get("/health")
async def health() -> dict[str, Any]:
    return {
        "status": "ok",
        "active_tasks": sum(1 for t in _tasks.values() if not t.done),
        "total_tasks": len(_tasks),
        "max_concurrent": MAX_CONCURRENT,
        "azure": _azure_status(),
    }


async def _create_translation(
    file: UploadFile,
    data: str = Form(default="{}"),
) -> dict[str, str]:
    """Upload a PDF and start a translation task.

    `data` is a JSON string of `TranslateRequest`.
    Returns the task id for subsequent streaming / polling / download.
    """
    try:
        req = TranslateRequest.model_validate_json(data)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=422, detail=f"invalid data: {e}") from e

    if not (file.filename or "").lower().endswith(".pdf"):
        raise HTTPException(status_code=400, detail="only PDF files are supported")

    task_id = uuid.uuid4().hex
    task_dir = WORK_DIR / task_id
    output_dir = task_dir / "output"
    output_dir.mkdir(parents=True, exist_ok=True)
    input_path = task_dir / "input.pdf"

    size = 0
    with input_path.open("wb") as f:
        while chunk := await file.read(UPLOAD_CHUNK_SIZE):
            size += len(chunk)
            f.write(chunk)
    if size == 0:
        shutil.rmtree(task_dir, ignore_errors=True)
        raise HTTPException(status_code=400, detail="empty file")

    try:
        already_translated = await asyncio.to_thread(_is_translated_output, str(input_path))
    except Exception:  # noqa: BLE001
        already_translated = False  # unreadable files are reported by the translation itself
    if already_translated:
        shutil.rmtree(task_dir, ignore_errors=True)
        raise HTTPException(status_code=422, detail=ALREADY_TRANSLATED)

    try:
        settings = _build_settings(req, output_dir)
    except Exception as e:  # noqa: BLE001
        shutil.rmtree(task_dir, ignore_errors=True)
        raise HTTPException(status_code=422, detail=f"invalid settings: {e}") from e

    # BabelDOC's own scan check is skipped; the verdict the quote used decides.
    try:
        scanned = await asyncio.to_thread(_is_scanned_pdf, input_path)
    except Exception:  # noqa: BLE001 - unreadable files are reported by the translation itself
        scanned = True
    settings.pdf.skip_scanned_detection = True

    task = TaskState(task_id=task_id, input_path=input_path, output_dir=output_dir, scanned=scanned)
    _tasks[task_id] = task
    task.worker = asyncio.create_task(_run_translation(task, settings))

    return {"id": task_id}


_paid_submit_lock: asyncio.Lock | None = None
_engine_checks: dict[str, asyncio.Task] = {}
_engine_checked_at: dict[str, float] = {}

ALREADY_TRANSLATED = "already_translated"
# BabelDOC rejected the PDF for exceeding its parser resource limits; retries cannot help.
DOCUMENT_TOO_COMPLEX = "document_too_complex"


# BabelDOC found no text to translate: it saw a scan ("Scanned PDF detected") or
# extracted no paragraphs from an image-only PDF. Retries cannot help.
SCANNED_PDF = "scanned_pdf"

# A page counts as text when it has this many visible characters and deleting
# them changes at least _TEXT_PIXEL_SHARE of its rendered pixels.
_MIN_TEXT_CHARS = 20
_TEXT_PIXEL_SHARE = 0.0005
# Pages are compared at 72 dpi like BabelDOC, scaled down beyond this many pixels.
_SCAN_PIXEL_BUDGET = 2_000_000


def _is_scanned_pdf(path: str | Path, sample_size: int = 20) -> bool:
    """True when nearly every sampled non-blank page has no visible text.

    This is the single scan verdict: inspection quotes with it, and translation
    turns BabelDOC's own scan detection off for every PDF it does not flag, so a
    PDF sold as text is never aborted halfway. BabelDOC's check compares each
    page with and without its text and calls the page a scan when the two look
    alike (SSIM > 0.95), which also rejects posters, brochures and slides whose
    few lines of real text cover a small share of the page.

    A page has visible text when deleting its text changes how it renders.
    That leaves out what a reader cannot see and BabelDOC cannot replace in
    place: a transparent tracking code stamped by exam sites, an OCR layer in
    render mode 3, or OCR text hidden under the page image. Blank pages count
    neither way.
    """
    import pymupdf

    with pymupdf.open(path) as source, pymupdf.open(path) as stripped:
        pages = source.page_count
        step = max(1, pages // sample_size)
        content = text = 0
        for index in list(range(0, pages, step))[:sample_size]:
            verdict = _page_text_verdict(source[index], stripped[index])
            if verdict is None:
                continue
            content += 1
            text += verdict
        return bool(content > 0 and (content - text) / content >= 0.8)


def _page_text_verdict(page: Any, scratch: Any) -> bool | None:
    """True for a page with visible text, False for a scan-like one, None if blank.

    `scratch` is the same page in a second copy of the document; its text is deleted.
    """
    import numpy as np
    import pymupdf

    area = page.rect.width * page.rect.height
    zoom = min(1.0, (_SCAN_PIXEL_BUDGET / area) ** 0.5) if area > 0 else 1.0
    matrix = pymupdf.Matrix(zoom, zoom)

    def render(target: Any) -> Any:
        pixmap = target.get_pixmap(matrix=matrix, colorspace=pymupdf.csGRAY, alpha=False)
        return np.frombuffer(pixmap.samples, np.uint8).astype(np.int16)

    before = render(page)
    if before.size == 0 or int(np.count_nonzero(before < 250)) < before.size * 0.001:
        return None
    if _visible_text_chars(page) < _MIN_TEXT_CHARS:
        return False
    try:
        scratch.add_redact_annot(scratch.rect, fill=False)
        scratch.apply_redactions(
            images=pymupdf.PDF_REDACT_IMAGE_NONE,
            graphics=pymupdf.PDF_REDACT_LINE_ART_NONE,
            text=pymupdf.PDF_REDACT_TEXT_REMOVE,
        )
        after = render(scratch)
    except Exception:  # noqa: BLE001 - an odd page must not block the quote
        logger.warning("scan check could not strip page %d text", page.number, exc_info=True)
        return True
    if after.shape != before.shape:
        return True
    changed = int(np.count_nonzero(np.abs(before - after) > 40))
    return changed >= before.size * _TEXT_PIXEL_SHARE


def _is_unreadable_char(char: str) -> bool:
    """Control, replacement and private-use codes: what a font without a Unicode map yields."""
    code = ord(char)
    return code < 32 or 0x7F <= code < 0xA0 or code == 0xFFFD or 0xE000 <= code <= 0xF8FF


def _visible_text_chars(page: Any) -> int:
    """Readable non-blank characters, leaving out invisible text and garbled font codes.

    Fonts without a ToUnicode map extract as control characters. BabelDOC aborts
    such a document ("too many CID chars") and OCR is the only way to read it, so a
    page whose text is mostly unreadable counts as having none.
    """
    total = unreadable = 0
    for span in page.get_texttrace():
        if span.get("opacity", 1) <= 0 or span.get("type") == 3:
            continue
        for char in span.get("chars", ()):
            text = chr(char[0])
            if text.isspace():
                continue
            total += 1
            unreadable += _is_unreadable_char(text)
    return 0 if unreadable * 2 > total else total - unreadable


# Mirrors babeldoc.format.pdf.high_level.check_metadata, which refuses its own output.
def _is_babeldoc_producer(metadata: dict[str, Any] | None) -> bool:
    producer = (metadata or {}).get("producer") or ""
    return "BabelDOC" in producer and "Translation_generated_by_AI" in producer


def _is_translated_output(path: str) -> bool:
    import pymupdf

    with pymupdf.open(path) as document:
        return _is_babeldoc_producer(document.metadata)


async def _check_engine(request: TranslateRequest) -> None:
    # Cache only successful checks; concurrent callers share the same probe.
    from pdf2zh_next.translator import get_translator

    settings = _build_settings(request, WORK_DIR)
    key = hashlib.sha256(json.dumps(
        request.translate_engine_settings, sort_keys=True
    ).encode()).hexdigest()
    if time.monotonic() - _engine_checked_at.get(key, float("-inf")) < 300:
        return
    task = _engine_checks.get(key)
    if task is None:
        async def probe():
            try:
                # Engines such as DeepSeek are only usable after validate_settings()
                # transforms them into an OpenAI-compatible config.
                await asyncio.to_thread(settings.validate_settings)
                await asyncio.to_thread(get_translator, settings)
                _engine_checked_at[key] = time.monotonic()
                if len(_engine_checked_at) > 128:
                    oldest = min(_engine_checked_at, key=_engine_checked_at.get)
                    del _engine_checked_at[oldest]
            finally:
                _engine_checks.pop(key, None)
        task = asyncio.create_task(probe())
        # Retrieve exceptions even when a prewarm client disconnects.
        task.add_done_callback(lambda done: done.exception() if not done.cancelled() else None)
        _engine_checks[key] = task
    await asyncio.shield(task)


@app.post("/v1/engine/check")
async def check_engine(request: TranslateRequest) -> dict[str, bool]:
    try:
        await _check_engine(request)
    except Exception as error:
        raise HTTPException(status_code=503, detail="translation engine unavailable") from error
    return {"ready": True}


@app.post("/v1/pdf/inspect")
async def inspect_pdf(file: UploadFile, data: str = Form(default="{}")) -> dict[str, Any]:
    """Server-side page count for pricing; never trust a client's quantity."""
    if not (file.filename or "").lower().endswith(".pdf"):
        raise HTTPException(status_code=400, detail="only PDF files are supported")
    with tempfile.NamedTemporaryFile(suffix=".pdf") as tmp:
        size = 0
        while chunk := await file.read(UPLOAD_CHUNK_SIZE):
            size += len(chunk)
            if size > 50 * 1024 * 1024:
                raise HTTPException(status_code=413, detail="PDF exceeds 50 MB")
            tmp.write(chunk)
        tmp.flush()

        def count_pages():
            import pymupdf

            try:
                with pymupdf.open(tmp.name) as document:
                    if not document.is_pdf or document.needs_pass:
                        raise ValueError("encrypted or invalid PDF")
                    pages = document.page_count
                    if not 1 <= pages <= 1000:
                        raise ValueError("PDF must contain 1 to 1000 pages")
                    already_translated = _is_babeldoc_producer(document.metadata)
                return pages, already_translated, _is_scanned_pdf(tmp.name)
            except Exception as error:
                raise HTTPException(status_code=422, detail="cannot inspect PDF") from error

        pages, already_translated, scanned = await asyncio.to_thread(count_pages)
        if already_translated:
            raise HTTPException(status_code=422, detail=ALREADY_TRANSLATED)
        if data != "{}":
            # Payment quotes must not sell a translation with an unavailable
            # engine. A minimal Hello health check validates credentials first.
            try:
                request = TranslateRequest.model_validate_json(data)
                await _check_engine(request)
            except Exception as error:
                raise HTTPException(status_code=503, detail="translation engine unavailable") from error
        # Scans are flagged, not refused: the order still goes through and is
        # finished manually if the automatic translation cannot read it.
        return {"page_count": pages, "scanned": scanned}


@app.post("/v1/pdf/render")
async def render_pdf_page(file: UploadFile, data: str = Form(default="{}")) -> Response:
    """Renders one page as a JPEG result preview; the gateway enforces ownership."""
    try:
        options = json.loads(data)
        page = int(options.get("page", 1))
        width = int(options.get("width", 720))
    except (ValueError, TypeError, AttributeError) as error:
        raise HTTPException(status_code=400, detail="invalid render options") from error
    if not 1 <= page <= 1000 or not 200 <= width <= 1600:
        raise HTTPException(status_code=400, detail="invalid render options")
    with tempfile.NamedTemporaryFile(suffix=".pdf") as tmp:
        size = 0
        while chunk := await file.read(UPLOAD_CHUNK_SIZE):
            size += len(chunk)
            if size > 100 * 1024 * 1024:
                raise HTTPException(status_code=413, detail="PDF too large")
            tmp.write(chunk)
        tmp.flush()

        def render():
            import pymupdf

            try:
                with pymupdf.open(tmp.name) as document:
                    if not document.is_pdf or document.needs_pass or page > document.page_count:
                        raise ValueError("page unavailable")
                    target = document[page - 1]
                    zoom = width / target.rect.width
                    pixmap = target.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), alpha=False)
                    return pixmap.tobytes("jpg", jpg_quality=80)
            except Exception as error:
                raise HTTPException(status_code=422, detail="cannot render PDF") from error

        image = await asyncio.to_thread(render)
    return Response(content=image, media_type="image/jpeg")


@app.post("/v1/translate")
async def create_translation(
    file: UploadFile,
    data: str = Form(default="{}"),
    idempotency_key: str | None = Header(default=None, alias="X-Idempotency-Key"),
) -> dict[str, str]:
    if not idempotency_key:
        return await _create_translation(file, data)
    if len(idempotency_key) > 100:
        raise HTTPException(status_code=400, detail="invalid idempotency key")
    global _paid_submit_lock
    if _paid_submit_lock is None:
        _paid_submit_lock = asyncio.Lock()
    async with _paid_submit_lock:
        key_hash = hashlib.sha256(idempotency_key.encode()).hexdigest()
        directory = WORK_DIR / "idempotency"
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        marker = directory / (key_hash + ".json")
        if marker.exists():
            task_id = json.loads(marker.read_text())["id"]
            if task_id not in _tasks:
                # Paid jobs cannot silently run twice after a worker restart.
                raise HTTPException(status_code=409, detail="previous paid task requires recovery")
            return {"id": task_id}
        result = await _create_translation(file, data)
        temp_name = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", dir=directory, delete=False) as tmp:
                temp_name = tmp.name
                json.dump(result, tmp)
                tmp.flush()
                os.fsync(tmp.fileno())
            Path(temp_name).replace(marker)
        except Exception:
            if temp_name:
                Path(temp_name).unlink(missing_ok=True)
            task = _tasks.pop(result["id"])
            task.worker.cancel()
            shutil.rmtree(task.input_path.parent, ignore_errors=True)
            raise
        return result


def _queue_position(task: TaskState) -> int | None:
    """1-based place in the waiting line (1 = next to run); None unless queued.

    _tasks keeps insertion order and the semaphore wakes waiters first-in first-out,
    so the queued tasks created before this one are exactly the ones ahead of it.
    """
    if task.status != "queued" or task.done:
        return None
    ahead = 0
    for other in _tasks.values():
        if other is task:
            break
        if other.status == "queued" and not other.done:
            ahead += 1
    return ahead + 1


def _require_task(task_id: str) -> TaskState:
    task = _tasks.get(task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="task not found")
    return task


@app.get("/v1/translate/{task_id}")
async def get_status(task_id: str) -> dict[str, Any]:
    task = _require_task(task_id)
    return {
        "id": task.task_id,
        "state": task.status,
        "queue_position": _queue_position(task),
        "stage": task.stage,
        "progress": task.progress,
        "error": task.error,
        "error_type": task.error_type,
        "total_seconds": task.total_seconds,
        "token_usage": task.token_usage,
        "engine_usage": task.engine_usage,
        "dynamic_glossary": task.dynamic_glossary,
        "untranslated_paragraphs": task.untranslated_paragraphs,
        "mono_url": f"/v1/translate/{task.task_id}/mono" if task.mono_path else None,
        "dual_url": f"/v1/translate/{task.task_id}/dual" if task.dual_path else None,
    }


@app.get("/v1/translate/{task_id}/stream")
async def stream_status(task_id: str) -> EventSourceResponse:
    task = _require_task(task_id)

    async def event_generator() -> AsyncGenerator[dict[str, str], None]:
        q = task.subscribe()
        try:
            while True:
                event = await q.get()
                if event is _SENTINEL:
                    break
                yield {"data": json.dumps(event, ensure_ascii=False)}
        finally:
            task.subscribers.discard(q)

    return EventSourceResponse(event_generator())


@app.get("/v1/translate/{task_id}/mono")
async def download_mono(task_id: str) -> FileResponse:
    task = _require_task(task_id)
    if not task.mono_path or not task.mono_path.exists():
        raise HTTPException(status_code=404, detail="mono PDF not available")
    return FileResponse(
        task.mono_path, media_type="application/pdf",
        filename=f"{task_id}-mono.pdf",
    )


@app.get("/v1/translate/{task_id}/dual")
async def download_dual(task_id: str) -> FileResponse:
    task = _require_task(task_id)
    if not task.dual_path or not task.dual_path.exists():
        raise HTTPException(status_code=404, detail="dual PDF not available")
    return FileResponse(
        task.dual_path, media_type="application/pdf",
        filename=f"{task_id}-dual.pdf",
    )


@app.delete("/v1/translate/{task_id}")
async def cancel_task(task_id: str) -> dict[str, str]:
    task = _require_task(task_id)
    if task.worker and not task.worker.done():
        task.worker.cancel()
    _discard_task(task_id)
    return {"id": task_id, "state": "cancelled"}


def _discard_task(task_id: str) -> None:
    task = _tasks.pop(task_id, None)
    if task is None:
        return
    shutil.rmtree(task.output_dir.parent, ignore_errors=True)


async def _cleanup_loop() -> None:
    """Periodically drop finished tasks past their TTL and remove temp files."""
    while True:
        await asyncio.sleep(60)
        now = time.time()
        expired = [
            tid
            for tid, t in list(_tasks.items())
            if t.done and now - t.created_at > TASK_TTL_SECONDS
        ]
        for tid in expired:
            _discard_task(tid)


def run_server(host: str | None = None, port: int | None = None) -> None:
    """Entry point to launch the HTTP API with uvicorn (standalone)."""
    logging.basicConfig(level=logging.INFO)
    asyncio.run(serve(host, port))


async def serve(host: str | None = None, port: int | None = None) -> None:
    """Run the HTTP API inside the current event loop (embeddable)."""
    import uvicorn

    config = uvicorn.Config(
        app,
        # All interfaces by default for containers; deployments set PDF2ZH_API_HOST.
        host=host or os.environ.get("PDF2ZH_API_HOST", "0.0.0.0"),  # noqa: S104
        port=port or int(os.environ.get("PDF2ZH_API_PORT", "11008")),
    )
    await uvicorn.Server(config).serve()


if __name__ == "__main__":
    run_server()
