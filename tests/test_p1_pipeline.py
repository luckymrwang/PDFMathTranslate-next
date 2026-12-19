from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pymupdf
from babeldoc import _rust_il
from pdf2zh_next.config.model import SettingsModel
from pdf2zh_next.glossary_support import GlossaryTerm
from pdf2zh_next.glossary_support import infer_glossary_category
from pdf2zh_next.glossary_support import protect_glossary_terms
from pdf2zh_next.glossary_support import restore_glossary_terms
from pdf2zh_next.glossary_support import target_in_text
from pdf2zh_next.page_quality import assess_pdf_quality
from pdf2zh_next.terminology_quality import assess_terminology_quality
from pdf2zh_next.translator.base_translator import BaseTranslator
from pdf2zh_next.translator.term_extraction import ResilientTermTranslator
from pdf2zh_next.translator.translator_impl import azure as azure_module
from pdf2zh_next.translator.translator_impl.azure import AzureTranslator
from pdf2zh_next.translator.utils import get_term_translator


def _make_pdf(path: Path, pages: list[str]) -> None:
    doc = pymupdf.open()
    for text in pages:
        page = doc.new_page(width=600, height=800)
        fontname = (
            "china-s"
            if any("\u3400" <= char <= "\u9fff" for char in text)
            else "helv"
        )
        page.insert_textbox(
            pymupdf.Rect(50, 50, 550, 750),
            text,
            fontname=fontname,
            fontsize=12,
        )
    doc.save(path)
    doc.close()


class _EchoPlaceholderTranslator(BaseTranslator):
    name = "fake"

    def __init__(self, settings):
        super().__init__(
            settings,
            SimpleNamespace(wait=lambda *_args, **_kwargs: None),
        )
        self.calls: list[str] = []

    def do_translate(self, text, rate_limit_params: dict | None = None):
        self.calls.append(text)
        return text.replace("opened", "开了").replace("is a competitor", "是竞争对手")


class _FakeTermModel:
    def __init__(self, responses, model="fake-term"):
        self.responses = list(responses)
        self.calls: list[str] = []
        self.model = model
        self.token_count = SimpleNamespace(value=0)
        self.prompt_token_count = SimpleNamespace(value=0)
        self.completion_token_count = SimpleNamespace(value=0)
        self.cache_hit_prompt_token_count = SimpleNamespace(value=0)

    def llm_translate(self, text, rate_limit_params=None):
        del rate_limit_params
        self.calls.append(text)
        self.token_count.value += 10
        self.prompt_token_count.value += 7
        self.completion_token_count.value += 3
        response = self.responses.pop(0) if self.responses else "[]"
        if isinstance(response, Exception):
            raise response
        return response


class TermExtractionResilienceTest(unittest.TestCase):
    def test_primary_success_does_not_call_fallback(self):
        primary = _FakeTermModel(
            ['[{"src": "Mixue", "tgt": "蜜雪冰城"}]'],
            model="primary",
        )
        fallback = _FakeTermModel([], model="fallback")
        translator = ResilientTermTranslator(primary, fallback)

        output = translator.llm_translate("extract terms")

        self.assertIn("Mixue", output)
        self.assertEqual(len(primary.calls), 1)
        self.assertEqual(fallback.calls, [])
        self.assertEqual(translator.token_count.value, 10)
        self.assertEqual(
            translator.diagnostics(auto_extract_enabled=True)["status"],
            "ok",
        )

    def test_primary_failure_switches_to_fallback_for_rest_of_order(self):
        primary = _FakeTermModel(
            [RuntimeError("primary unavailable")],
            model="primary",
        )
        fallback = _FakeTermModel(
            [
                '[{"src": "Mixue", "tgt": "蜜雪冰城"}]',
                '[{"src": "Goodme", "tgt": "古茗"}]',
            ],
            model="fallback",
        )
        translator = ResilientTermTranslator(primary, fallback)

        first = translator.llm_translate("first chunk")
        second = translator.llm_translate("second chunk")

        self.assertIn("蜜雪冰城", first)
        self.assertIn("古茗", second)
        self.assertEqual(len(primary.calls), 1)
        self.assertEqual(len(fallback.calls), 2)
        diagnostics = translator.diagnostics(auto_extract_enabled=True)
        self.assertEqual(diagnostics["status"], "fallback")
        self.assertEqual(diagnostics["primary_failures"], 1)

    def test_both_models_fail_returns_empty_terms_without_raising(self):
        primary = _FakeTermModel([RuntimeError("primary down")], model="primary")
        fallback = _FakeTermModel([RuntimeError("fallback down")], model="fallback")
        translator = ResilientTermTranslator(primary, fallback)

        self.assertEqual(translator.llm_translate("first chunk"), "[]")
        self.assertEqual(translator.llm_translate("second chunk"), "[]")

        self.assertEqual(len(primary.calls), 1)
        self.assertEqual(len(fallback.calls), 1)
        diagnostics = translator.diagnostics(auto_extract_enabled=True)
        self.assertEqual(diagnostics["status"], "skipped")
        self.assertEqual(diagnostics["skipped_requests"], 2)

    def test_invalid_primary_json_tries_fallback(self):
        primary = _FakeTermModel(["not json"], model="primary")
        fallback = _FakeTermModel(
            ['[{"src": "Mixue", "tgt": "蜜雪冰城"}]'],
            model="fallback",
        )
        translator = ResilientTermTranslator(primary, fallback)

        output = translator.llm_translate("extract terms")

        self.assertIn("蜜雪冰城", output)
        self.assertEqual(len(fallback.calls), 1)

    def test_shared_main_token_usage_excludes_fallback_model_tokens(self):
        primary = _FakeTermModel(
            [RuntimeError("primary unavailable")],
            model="primary",
        )
        fallback = _FakeTermModel(
            ['[{"src": "Mixue", "tgt": "蜜雪冰城"}]'],
            model="fallback",
        )
        translator = ResilientTermTranslator(
            primary,
            fallback,
            main_translator=primary,
        )

        translator.llm_translate("extract terms")

        self.assertEqual(translator.token_count.value, 20)
        self.assertEqual(translator.shared_main_usage()["total"], 10)

    def test_both_term_models_unavailable_skips_babeldoc_extraction(self):
        settings = SettingsModel(
            translate_engine_settings={"translate_engine_type": "Bing"},
            term_extraction_engine_settings={
                "translate_engine_type": "OpenAI",
                "openai_api_key": "primary-key",
                "openai_model": "primary",
            },
            term_extraction_fallback_engine_settings={
                "translate_engine_type": "OpenAI",
                "openai_api_key": "fallback-key",
                "openai_model": "fallback",
            },
        )
        settings.validate_settings()
        with patch(
            "pdf2zh_next.translator.utils._create_translator_instance",
            side_effect=RuntimeError("network unavailable"),
        ) as create:
            translator = get_term_translator(settings)

        self.assertIsInstance(translator, ResilientTermTranslator)
        self.assertFalse(translator.should_auto_extract)
        self.assertEqual(create.call_count, 2)
        self.assertEqual(translator.llm_translate("term prompt"), "[]")
        diagnostics = translator.diagnostics(auto_extract_enabled=False)
        self.assertEqual(diagnostics["status"], "skipped")
        self.assertEqual(len(diagnostics["errors"]), 2)

    def test_primary_startup_failure_starts_on_fallback(self):
        settings = SettingsModel(
            translate_engine_settings={"translate_engine_type": "Bing"},
            term_extraction_engine_settings={
                "translate_engine_type": "OpenAI",
                "openai_api_key": "primary-key",
                "openai_model": "primary",
            },
            term_extraction_fallback_engine_settings={
                "translate_engine_type": "OpenAI",
                "openai_api_key": "fallback-key",
                "openai_model": "fallback",
            },
        )
        settings.validate_settings()
        fallback = _FakeTermModel(
            ['[{"src": "Mixue", "tgt": "蜜雪冰城"}]'],
            model="fallback",
        )
        with patch(
            "pdf2zh_next.translator.utils._create_translator_instance",
            side_effect=[RuntimeError("primary unavailable"), (fallback, None, None)],
        ) as create:
            translator = get_term_translator(settings)

        output = translator.llm_translate("term prompt")

        self.assertIn("蜜雪冰城", output)
        self.assertEqual(create.call_count, 2)
        self.assertTrue(translator.should_auto_extract)
        diagnostics = translator.diagnostics(auto_extract_enabled=True)
        self.assertEqual(diagnostics["status"], "fallback")
        self.assertEqual(diagnostics["active_backend"], "fallback")
        self.assertEqual(diagnostics["active_model"], "fallback")
        self.assertEqual(diagnostics["primary_attempts"], 0)
        self.assertEqual(diagnostics["fallback_attempts"], 1)
        self.assertEqual(len(diagnostics["errors"]), 1)


class GlossaryProtectionTest(unittest.TestCase):
    def test_restores_brand_names_around_any_engine(self):
        terms = [
            GlossaryTerm("Mixue Ice-Cream & Tea", "蜜雪冰城", "brand"),
            GlossaryTerm("Mixue", "蜜雪冰城", "brand"),
            GlossaryTerm("Goodme", "古茗", "brand"),
        ]
        source = "Mixue Ice-Cream & Tea opened stores. Goodme is a competitor."
        protected, replacements = protect_glossary_terms(source, terms)
        self.assertNotIn("Mixue", protected)
        self.assertNotIn("Goodme", protected)

        restored = restore_glossary_terms(
            protected.replace("opened", "开了").replace(
                "is a competitor", "是竞争对手"
            ),
            replacements,
        )
        self.assertEqual(restored.missing, [])
        self.assertIn("蜜雪冰城开了", restored.text)
        self.assertIn("古茗是竞争对手", restored.text)

    def test_protects_terms_glued_by_layout_style_boundaries(self):
        terms = [
            GlossaryTerm("Higher National Diploma", "高等国家文凭", "product"),
            GlossaryTerm("unit economics", "单位经济效益", "technical"),
            GlossaryTerm("The Paper", "澎湃新闻", "organization"),
        ]
        protected, replacements = protect_glossary_terms(
            "Level 5Higher National Diploma inBusiness. "
            "A change inunit economics orThePaper report.",
            terms,
        )
        self.assertNotIn("Higher", protected)
        self.assertNotIn("unit", protected)
        self.assertNotIn("ThePaper", protected)
        self.assertEqual(len(replacements), 3)

    def test_base_translator_applies_glossary_for_non_llm_engines(self):
        settings = SimpleNamespace(
            translation=SimpleNamespace(
                lang_in="en",
                lang_out="zh",
                ignore_cache=True,
            )
        )
        translator = _EchoPlaceholderTranslator(settings)
        translator.set_glossary_terms(
            [
                GlossaryTerm("Mixue Ice-Cream & Tea", "蜜雪冰城", "brand"),
                GlossaryTerm("Goodme", "古茗", "brand"),
            ]
        )
        output = translator.translate(
            "Mixue Ice-Cream & Tea opened stores. Goodme is a competitor."
        )
        self.assertIn("蜜雪冰城开了", output)
        self.assertIn("古茗是竞争对手", output)
        self.assertNotIn("Mixue", translator.calls[0])
        usage = translator.engine_usage_snapshot()
        self.assertEqual(usage["usage"], {"fake": 1})
        self.assertEqual(usage["glossary_unresolved"], 0)

    def test_llm_preserves_native_prompt(self):
        settings = SimpleNamespace(
            translation=SimpleNamespace(
                lang_in="en",
                lang_out="zh",
                ignore_cache=True,
            )
        )
        translator = _EchoPlaceholderTranslator(settings)
        translator.set_glossary_terms(
            [GlossaryTerm("Mixue Ice-Cream & Tea", "蜜雪冰城", "brand")]
        )
        seen: list[str] = []

        def fake_llm(text, rate_limit_params=None):
            del rate_limit_params
            seen.append(text)
            return "蜜雪冰城开了新店。"

        translator.do_llm_translate = fake_llm
        output = translator.llm_translate(
            "Translate to zh: Mixue Ice-Cream & Tea opened stores."
        )
        self.assertEqual(seen, ["Translate to zh: Mixue Ice-Cream & Tea opened stores."])
        self.assertEqual(output, "蜜雪冰城开了新店。")
        usage = translator.engine_usage_snapshot()
        self.assertEqual(usage["usage"], {"fake": 1})


class TerminologyQualityTest(unittest.TestCase):
    def test_infers_strict_categories_from_babeldoc_terms(self):
        self.assertEqual(infer_glossary_category("Mixue", "蜜雪冰城"), "proper_noun")
        self.assertEqual(
            infer_glossary_category("Mixue Group", "蜜雪集团"),
            "organization",
        )
        self.assertEqual(
            infer_glossary_category("The Paper", "澎湃新闻"),
            "organization",
        )
        self.assertEqual(
            infer_glossary_category("Liu Jinkai", "Liu Jinkai"),
            "proper_noun",
        )
        self.assertEqual(infer_glossary_category("BTEC", "BTEC"), "proper_noun")
        self.assertEqual(
            infer_glossary_category("company reports", "公司报告"),
            "term",
        )
        self.assertEqual(
            infer_glossary_category("price", "价格"),
            "term",
        )
        self.assertEqual(infer_glossary_category("Part 2", "第二部分"), "term")
        self.assertEqual(infer_glossary_category("Jun 2026", "2026 年 6 月"), "term")

    def test_flags_literal_brand_translation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source.pdf"
            good = root / "good.pdf"
            bad = root / "bad.pdf"
            _make_pdf(
                source,
                ["Mixue Ice-Cream & Tea opened stores. Goodme is a competitor."],
            )
            _make_pdf(good, ["蜜雪冰城开了门店。古茗是竞争对手。"])
            _make_pdf(bad, ["Mixue 冰淇淋与茶开了门店。古茗是竞争对手。"])
            terms = [
                GlossaryTerm("Mixue Ice-Cream & Tea", "蜜雪冰城", "brand"),
                GlossaryTerm("Goodme", "古茗", "brand"),
            ]
            good_report = assess_terminology_quality(source, good, terms)
            bad_report = assess_terminology_quality(source, bad, terms)
            self.assertEqual(good_report["retry_pages"], [])
            self.assertEqual(bad_report["retry_pages"], [1])
            self.assertEqual(
                bad_report["issues"][0]["reason"],
                "missing_glossary_target",
            )

    def test_compatibility_ideograph_matches_target(self):
        self.assertTrue(target_in_text("从规模到质量", "从规模到质量"))

    def test_short_brand_inside_longer_term_is_not_double_checked(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source.pdf"
            translated = root / "translated.pdf"
            _make_pdf(source, ["Mixue Group reported growth."])
            _make_pdf(translated, ["蜜雪集团报告了增长。"])
            report = assess_terminology_quality(
                source,
                translated,
                [
                    GlossaryTerm("Mixue", "蜜雪冰城", "brand"),
                    GlossaryTerm("Mixue Group", "蜜雪集团", "organization"),
                ],
            )
            self.assertEqual(report["retry_pages"], [])

    def test_generic_terms_are_review_only_but_proper_names_retry(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source.pdf"
            translated = root / "translated.pdf"
            _make_pdf(
                source,
                ["Change leadership supports unit economics and The Paper."],
            )
            _make_pdf(translated, ["变革领导支持单位经济，论文报道。"])
            report = assess_terminology_quality(
                source,
                translated,
                [
                    GlossaryTerm("Change Leadership", "变革领导", "technical"),
                    GlossaryTerm("unit economics", "单位经济效益", "technical"),
                    GlossaryTerm("The Paper", "澎湃新闻", "organization"),
                ],
            )
            self.assertEqual(report["retry_pages"], [1])
            self.assertEqual(
                {issue["source"] for issue in report["issues"]},
                {"unit economics", "The Paper"},
            )


class _FakeResponse:
    def __init__(self, status=200, payload=None, text=""):
        self.status_code = status
        self._payload = payload
        self.text = text

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(str(self.status_code))


class OrderLevelEngineLockTest(unittest.TestCase):
    def test_fallback_term_settings_are_validated_and_preserved(self):
        settings = SettingsModel(
            translate_engine_settings={"translate_engine_type": "Bing"},
            term_extraction_engine_settings={
                "translate_engine_type": "OpenAI",
                "openai_api_key": "primary-key",
                "openai_model": "primary",
            },
            term_extraction_fallback_engine_settings={
                "translate_engine_type": "OpenAI",
                "openai_api_key": "fallback-key",
                "openai_model": "fallback",
            },
        )
        settings.validate_settings()
        self.assertEqual(
            settings.term_extraction_engine_settings.openai_model,
            "primary",
        )
        self.assertEqual(
            settings.term_extraction_fallback_engine_settings.openai_model,
            "fallback",
        )

    def test_429_locks_same_order_even_after_global_block_expires(self):
        engine = SimpleNamespace(
            azure_endpoint="https://azure.test/",
            azure_api_key="secret",
            azure_region="global",
            azure_fallback_bing=True,
            azure_fallback_openai_base_url=None,
            azure_fallback_openai_api_key=None,
            azure_fallback_openai_model=None,
        )
        settings = SimpleNamespace(
            translation=SimpleNamespace(
                lang_in="en",
                lang_out="zh",
                ignore_cache=True,
            ),
            translate_engine_settings=engine,
        )
        azure_module._reset_block()
        translator = AzureTranslator(settings, None)
        responses = [
            _FakeResponse(status=429),
            _FakeResponse(
                payload=[{"translations": [{"text": "azure-again"}]}]
            ),
        ]
        azure_calls = []

        def post(*_args, **_kwargs):
            azure_calls.append(1)
            return responses.pop(0)

        translator.session.post = post
        translator._fallback = lambda: SimpleNamespace(
            do_translate=lambda _text: "fallback"
        )

        self.assertEqual(translator.do_translate("first"), "fallback")
        azure_module._reset_block()
        self.assertEqual(translator.do_translate("second"), "fallback")
        self.assertEqual(len(azure_calls), 1)
        snapshot = translator.engine_usage_snapshot()
        self.assertEqual(snapshot["usage"].get("bing_web"), 2)
        self.assertEqual(snapshot["engine_lock"]["reason"], "azure_429")

    def test_native_context_is_read_after_extraction(self):
        settings = SettingsModel(translate_engine_settings={"translate_engine_type": "Bing"})
        settings.translation.ignore_cache = True
        translator = _EchoPlaceholderTranslator(settings)
        config = SimpleNamespace(shared_context_cross_split_part=None)
        translator.bind_glossary_config(config)
        context = _rust_il.SharedContextCrossSplitPart([])
        config.shared_context_cross_split_part = context
        context.add_raw_extracted_term_pair("Mixue", "蜜雪冰城")
        context.finalize_auto_extracted_glossary()
        self.assertIn("蜜雪冰城", translator.translate("Mixue opened stores."))

    def test_bing_with_native_term_engine(self):
        settings = SettingsModel(
            translate_engine_settings={"translate_engine_type": "Bing"},
            term_extraction_engine_settings={
                "translate_engine_type": "OpenAI",
                "openai_api_key": "test",
                "openai_model": "test",
            },
        )
        settings.validate_settings()
        self.assertFalse(settings.translation.no_auto_extract_glossary)

    def test_bing_requires_separate_term_engine(self):
        settings = SettingsModel(
            translate_engine_settings={"translate_engine_type": "Bing"}
        )
        settings.validate_settings()
        self.assertTrue(settings.translation.no_auto_extract_glossary)
        self.assertIsNone(settings.term_extraction_engine_settings)

    def test_bing_product_reuses_fallback_model_for_term_extraction(self):
        settings = SettingsModel(
            translate_engine_settings={
                "translate_engine_type": "Azure",
                "azure_api_key": "azure-key",
                "azure_endpoint": "https://azure.test",
                "azure_region": "global",
                "azure_fallback_bing": True,
                "azure_fallback_openai_base_url": "https://model.test/v1",
                "azure_fallback_openai_api_key": "model-key",
                "azure_fallback_openai_model": "workbuddy-ai/hy4flash-free",
            }
        )

        settings.validate_settings()

        self.assertFalse(settings.translation.no_auto_extract_glossary)
        self.assertEqual(
            settings.term_extraction_engine_settings.translate_engine_type,
            "OpenAI",
        )
        self.assertEqual(
            settings.term_extraction_engine_settings.openai_model,
            "workbuddy-ai/hy4flash-free",
        )
        self.assertEqual(
            settings.term_extraction_engine_settings.openai_base_url,
            "https://model.test/v1",
        )
        self.assertIsNone(settings.term_extraction_fallback_engine_settings)

    def test_bing_order_uses_explicit_hy4flash_term_engine(self):
        settings = SettingsModel(
            translate_engine_settings={"translate_engine_type": "Bing"},
            term_extraction_engine_settings={
                "translate_engine_type": "OpenAI",
                "openai_api_key": "model-key",
                "openai_base_url": "https://model.test/v1",
                "openai_model": "workbuddy-ai/hy4flash-free",
            },
        )

        settings.validate_settings()

        self.assertFalse(settings.translation.no_auto_extract_glossary)
        self.assertEqual(
            settings.term_extraction_engine_settings.openai_model,
            "workbuddy-ai/hy4flash-free",
        )


class PageAndTerminologyIntegrationTest(unittest.TestCase):
    def test_clean_pdf_passes_both_quality_gates(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source.pdf"
            translated = root / "translated.pdf"
            _make_pdf(source, ["Mixue Ice-Cream & Tea opened stores."])
            _make_pdf(translated, ["蜜雪冰城开了门店。"])
            terms = [
                GlossaryTerm("Mixue Ice-Cream & Tea", "蜜雪冰城", "brand"),
            ]
            page_report = assess_pdf_quality(source, translated)
            terminology_report = assess_terminology_quality(
                source,
                translated,
                terms,
            )
            self.assertEqual(page_report["retry_pages"], [])
            self.assertEqual(terminology_report["retry_pages"], [])


if __name__ == "__main__":
    unittest.main()
