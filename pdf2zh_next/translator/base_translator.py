import contextlib
import logging
import re
import threading
from abc import ABC
from abc import abstractmethod
from collections import Counter
from typing import Any

from pdf2zh_next.config.model import SettingsModel
from pdf2zh_next.glossary_support import GlossaryTerm
from pdf2zh_next.glossary_support import dedupe_glossary_terms
from pdf2zh_next.glossary_support import glossary_fingerprint
from pdf2zh_next.glossary_support import protect_glossary_terms
from pdf2zh_next.glossary_support import restore_glossary_terms
from pdf2zh_next.translator.base_rate_limiter import BaseRateLimiter
from pdf2zh_next.translator.cache import TranslationCache

logger = logging.getLogger(__name__)


class BaseTranslator(ABC):
    # Due to cache limitations, name should be within 20 characters.
    # cache.py: translate_engine = CharField(max_length=20)
    """translator 的基类，所有的 translator 的实现都需要继承"""

    name = "base"
    lang_map = {}

    def __init__(
        self,
        settings: SettingsModel,
        rate_limiter: BaseRateLimiter,
    ):
        """
        translator class initialization
        :param settings: runtime setting and configuration
        :param rate_limiter: LLM request rate control
        :return: None
        """
        self.ignore_cache = settings.translation.ignore_cache
        lang_in = self.lang_map.get(
            settings.translation.lang_in.lower(), settings.translation.lang_in
        )
        lang_out = self.lang_map.get(
            settings.translation.lang_out.lower(), settings.translation.lang_out
        )
        self.lang_in = lang_in
        self.lang_out = lang_out
        self.rate_limiter = rate_limiter

        self.cache = TranslationCache(
            self.name,
            {
                "lang_in": lang_in,
                "lang_out": lang_out,
            },
        )

        self.translate_call_count = 0
        self.translate_cache_call_count = 0
        # Texts whose last translate() call raised. BabelDOC keeps such a paragraph in
        # the source language, so this is the number of untranslated paragraphs; a
        # later successful call for the same text (a retry) clears it.
        self._failed_texts: set[str] = set()
        self._failed_lock = threading.Lock()
        self._glossary_terms: list[GlossaryTerm] = []
        self._glossary_config = None
        self.glossary_restore_count = 0
        self.glossary_unresolved_count = 0
        self._glossary_lock = threading.Lock()
        self._tracks_actual_engine = False
        self.actual_engine_usage: Counter[str] = Counter()
        self.engine_fallback_events: list[dict[str, Any]] = []
        self._engine_lock_snapshot: dict[str, Any] = {
            "locked": False,
            "reason": None,
        }
        self._engine_lock = threading.Lock()

    @property
    def untranslated_count(self) -> int:
        with self._failed_lock:
            return len(self._failed_texts)

    def _record_outcome(self, text, failed: bool) -> None:
        if not isinstance(text, str):
            return
        with self._failed_lock:
            if failed:
                self._failed_texts.add(text)
            else:
                self._failed_texts.discard(text)

    def set_glossary_terms(self, terms: list[GlossaryTerm]) -> None:
        """Apply the same document glossary to every translator implementation."""
        entries = dedupe_glossary_terms(terms)
        self._glossary_terms = entries
        self.add_cache_impact_parameters(
            "glossary",
            (
                f"{glossary_fingerprint(entries)}:match-v2"
                if entries
                else "none"
            ),
        )

    def bind_glossary_config(self, config):
        self._glossary_config = config

    def _active_terms(self, text):
        if self._glossary_config is None:
            return self._glossary_terms
        context = self._glossary_config.shared_context_cross_split_part
        return [
            GlossaryTerm(source, target)
            for glossary in context.get_glossaries()
            for source, target in glossary.get_active_entries_for_text(text)
        ]

    def record_actual_engine(
        self,
        engine: str,
        *,
        fallback_reason: str | None = None,
    ) -> None:
        with self._engine_lock:
            self.actual_engine_usage[engine] += 1
            if fallback_reason:
                self.engine_fallback_events.append(
                    {
                        "engine": engine,
                        "reason": fallback_reason,
                    }
                )

    def record_fallback_event(
        self,
        reason: str,
        *,
        engine: str | None = None,
    ) -> None:
        with self._engine_lock:
            self.engine_fallback_events.append(
                {
                    "engine": engine,
                    "reason": reason,
                }
            )

    def set_engine_lock_state(
        self,
        *,
        locked: bool,
        reason: str | None,
    ) -> None:
        with self._engine_lock:
            self._engine_lock_snapshot = {
                "locked": locked,
                "reason": reason,
            }

    def engine_usage_snapshot(self) -> dict[str, Any]:
        with self._engine_lock:
            fallback_events = list(self.engine_fallback_events)
            usage = dict(self.actual_engine_usage)
            lock_state = dict(self._engine_lock_snapshot)
        return {
            "usage": usage,
            "fallback_events": fallback_events,
            "engine_lock": lock_state,
            "glossary_restored": self.glossary_restore_count,
            "glossary_unresolved": self.glossary_unresolved_count,
        }

    def reset_engine_usage_stats(self) -> None:
        """Clear the constructor health-check call while keeping any engine lock."""
        with self._engine_lock:
            self.actual_engine_usage.clear()
            self.engine_fallback_events.clear()
        self.glossary_restore_count = 0
        self.glossary_unresolved_count = 0

    def _translate_with_glossary(self, text, rate_limit_params, terms):
        protected, replacements = protect_glossary_terms(text, terms)
        translated = self.do_translate(protected, rate_limit_params)
        restored = restore_glossary_terms(translated, replacements)
        with self._glossary_lock:
            self.glossary_restore_count += restored.restored
            self.glossary_unresolved_count += len(restored.missing)
        return restored.text

    def __del__(self):
        with contextlib.suppress(Exception):
            logger.info(
                f"{self.name} translate call count: {self.translate_call_count}"
            )
            logger.info(
                f"{self.name} translate cache call count: {self.translate_cache_call_count}",
            )

    def add_cache_impact_parameters(self, k: str, v):
        """
        Add parameters that affect the translation quality to distinguish the translation effects under different parameters.
        :param k: key
        :param v: value
        """
        self.cache.add_params(k, v)

    def translate(self, text, ignore_cache=False, rate_limit_params: dict = None):
        """
        Translate the text, and the other part should call this method.
        :param text: text to translate
        :return: translated text
        """
        try:
            translation = self._translate(text, ignore_cache, rate_limit_params)
        except Exception:
            self._record_outcome(text, failed=True)
            raise
        self._record_outcome(text, failed=False)
        return translation

    def _translate(self, text, ignore_cache, rate_limit_params):
        self.translate_call_count += 1
        terms = self._active_terms(text)
        cache_key = f"{glossary_fingerprint(terms)}:{text}" if terms else text
        if not (self.ignore_cache or ignore_cache):
            try:
                cache = self.cache.get(cache_key)
                if cache is not None:
                    self.translate_cache_call_count += 1
                    return cache
            except Exception as e:
                logger.debug(f"try get cache failed, ignore it: {e}")
        self.rate_limiter.wait(rate_limit_params)
        if terms:
            translation = self._translate_with_glossary(text, rate_limit_params, terms)
        else:
            translation = self.do_translate(text, rate_limit_params)
        if not self._tracks_actual_engine:
            self.record_actual_engine(self.name)
        if not (self.ignore_cache or ignore_cache):
            self.cache.set(cache_key, translation)
        return translation

    def llm_translate(self, text, ignore_cache=False, rate_limit_params: dict = None):
        """
        Translate the text, and the other part should call this method.
        :param text: text to translate
        :return: translated text
        """
        self.translate_call_count += 1
        if not (self.ignore_cache or ignore_cache):
            try:
                cache = self.cache.get(text)
                if cache is not None:
                    self.translate_cache_call_count += 1
                    return cache
            except Exception as e:
                logger.debug(f"try get cache failed, ignore it: {e}")
        self.rate_limiter.wait(rate_limit_params)
        translation = self.do_llm_translate(text, rate_limit_params)
        if not self._tracks_actual_engine:
            self.record_actual_engine(self.name)
        if not (self.ignore_cache or ignore_cache):
            self.cache.set(text, translation)
        return translation

    def do_llm_translate(self, text, rate_limit_params: dict = None):
        """
        Actual translate text, override this method
        :param text: text to translate
        :return: translated text
        """
        raise NotImplementedError

    @abstractmethod
    def do_translate(self, text, rate_limit_params: dict = None):
        """
        Actual translate text, override this method
        :param text: text to translate
        :return: translated text
        """
        logger.critical(
            f"Do not call BaseTranslator.do_translate. "
            f"Translator: {self}. "
            f"Text: {text}. ",
        )
        raise NotImplementedError

    def _remove_cot_content(self, content: str) -> str:
        """Remove text content with the thought chain from the chat response

        :param content: Non-streaming text content
        :return: Text without a thought chain
        """
        return re.sub(r"^<think>.+?</think>", "", content, count=1, flags=re.DOTALL)

    def __str__(self):
        """
        get translator's info
        """
        return f"{self.name} {self.lang_in} {self.lang_out} {self.model}"

    def get_formular_placeholder(self, placeholder_id: int):
        """
        get formular placeholder
        LLM translator use placeholder to skip the formular char
        :param placeholder_id: placeholder id
        :return formated placeholder and regex placeholder
        """
        return "{v" + str(placeholder_id) + "}", f"{{\\s*v\\s*{placeholder_id}\\s*}}"

    def get_rich_text_left_placeholder(self, placeholder_id: int):
        """
        get rich text placeholder
        :param placeholder_id: placeholder id
        :return the start label of rich text and regex start label
        """
        return (
            f"<style id='{placeholder_id}'>",
            f"<\\s*style\\s*id\\s*=\\s*'\\s*{placeholder_id}\\s*'\\s*>",
        )

    def get_rich_text_right_placeholder(self, placeholder_id: int):
        """
        get rich text placeholder
        :return the end label of rich text and regex end label
        """
        return "</style>", r"<\s*\/\s*style\s*>"

    def prompt(self, text):
        """
        concatent the prompt
        :param text: input text
        :return: the whole prompt for LLM translator
        """
        return [
            {
                "role": "user",
                "content": f"You are a professional,authentic machine translation engine.\n\n;; Treat next line as plain text input and translate it into {self.lang_out}, output translation ONLY. If translation is unnecessary (e.g. proper nouns, codes, {'{{1}}, etc. '}), return the original text. NO explanations. NO notes. Input:\n\n{text}",
            },
        ]
