from __future__ import annotations

import json
import logging
import re
import threading
from typing import Any

logger = logging.getLogger(__name__)

_JSON_FENCE = re.compile(r"^```(?:json)?\s*(.*?)\s*```$", re.DOTALL | re.IGNORECASE)


class _Counter:
    def __init__(self) -> None:
        self.value = 0
        self._lock = threading.Lock()

    def inc(self, value: int) -> None:
        if value <= 0:
            return
        with self._lock:
            self.value += int(value)


def _counter_value(translator: Any, name: str) -> int:
    counter = getattr(translator, name, None)
    value = getattr(counter, "value", 0)
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _normalize_term_response(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("empty term extraction response")
    stripped = value.strip()
    fenced = _JSON_FENCE.match(stripped)
    if fenced:
        stripped = fenced.group(1).strip()
    parsed = json.loads(stripped)
    if not isinstance(parsed, list):
        raise ValueError("term extraction response must be a JSON array")
    normalized = []
    for item in parsed:
        if not isinstance(item, dict):
            raise ValueError("term extraction array item must be an object")
        source = item.get("src", item.get("source"))
        target = item.get("tgt", item.get("target"))
        if not isinstance(source, str) or not isinstance(target, str):
            raise ValueError("term extraction item requires src and tgt strings")
        normalized.append({"src": source, "tgt": target})
    return json.dumps(normalized, ensure_ascii=False)


class ResilientTermTranslator:
    """Route BabelDOC's native term-extraction calls across two LLM backends."""

    name = "term_router"

    def __init__(
        self,
        primary: Any | None,
        fallback: Any | None = None,
        *,
        main_translator: Any | None = None,
        startup_errors: list[str] | None = None,
    ) -> None:
        self.primary = primary
        self.fallback = fallback
        self.main_translator = main_translator
        self._lock = threading.Lock()
        self._mode = (
            "primary" if primary is not None else "fallback" if fallback else "exhausted"
        )
        self._attempts = {"primary": 0, "fallback": 0}
        self._failures = {"primary": 0, "fallback": 0}
        self._backend_usage = {
            "primary": {
                "total": 0,
                "prompt": 0,
                "completion": 0,
                "cache_hit_prompt": 0,
            },
            "fallback": {
                "total": 0,
                "prompt": 0,
                "completion": 0,
                "cache_hit_prompt": 0,
            },
        }
        self._skipped_responses = 0
        self._errors = list(startup_errors or [])
        self.token_count = _Counter()
        self.prompt_token_count = _Counter()
        self.completion_token_count = _Counter()
        self.cache_hit_prompt_token_count = _Counter()

    @property
    def model(self) -> str | None:
        for backend in (self.primary, self.fallback):
            model = getattr(backend, "model", None)
            if model:
                return str(model)
        return None

    @property
    def should_auto_extract(self) -> bool:
        with self._lock:
            return self._mode != "exhausted"

    def _record_error(self, backend_name: str, error: Exception) -> None:
        message = " ".join(str(error).split())[:240]
        entry = f"{backend_name}:{type(error).__name__}: {message}"
        with self._lock:
            self._failures[backend_name] += 1
            self._errors.append(entry)
            self._errors = self._errors[-8:]

    def _switch_after_failure(self, backend_name: str) -> str:
        with self._lock:
            if backend_name == "primary" and self._mode == "primary":
                self._mode = "fallback" if self.fallback is not None else "exhausted"
            elif backend_name == "fallback" and self._mode == "fallback":
                self._mode = "exhausted"
            return self._mode

    def _add_usage_delta(
        self,
        backend_name: str,
        backend: Any,
        before: dict[str, int],
    ) -> None:
        counters = {
            "token_count": self.token_count,
            "prompt_token_count": self.prompt_token_count,
            "completion_token_count": self.completion_token_count,
            "cache_hit_prompt_token_count": self.cache_hit_prompt_token_count,
        }
        usage_keys = {
            "token_count": "total",
            "prompt_token_count": "prompt",
            "completion_token_count": "completion",
            "cache_hit_prompt_token_count": "cache_hit_prompt",
        }
        for name, counter in counters.items():
            delta = max(0, _counter_value(backend, name) - before[name])
            counter.inc(delta)
            if delta:
                with self._lock:
                    self._backend_usage[backend_name][usage_keys[name]] += delta

    def _call_llm_backend(
        self,
        backend_name: str,
        backend: Any,
        text: str,
        rate_limit_params: dict[str, Any] | None,
    ) -> str:
        names = (
            "token_count",
            "prompt_token_count",
            "completion_token_count",
            "cache_hit_prompt_token_count",
        )
        before = {name: _counter_value(backend, name) for name in names}
        try:
            try:
                raw = backend.llm_translate(
                    text,
                    rate_limit_params=rate_limit_params,
                )
            except TypeError as error:
                if "unexpected keyword" not in str(error):
                    raise
                raw = backend.llm_translate(text)
            return _normalize_term_response(raw)
        finally:
            self._add_usage_delta(backend_name, backend, before)

    def llm_translate(
        self,
        text: str,
        rate_limit_params: dict[str, Any] | None = None,
    ) -> str:
        with self._lock:
            mode = self._mode

        if mode == "primary" and self.primary is not None:
            with self._lock:
                self._attempts["primary"] += 1
            try:
                return self._call_llm_backend(
                    "primary",
                    self.primary,
                    text,
                    rate_limit_params,
                )
            except Exception as error:
                logger.warning(
                    "Primary term extraction model failed; switching to fallback: %s",
                    error,
                )
                self._record_error("primary", error)
                mode = self._switch_after_failure("primary")

        if mode == "fallback" and self.fallback is not None:
            with self._lock:
                self._attempts["fallback"] += 1
            try:
                return self._call_llm_backend(
                    "fallback",
                    self.fallback,
                    text,
                    rate_limit_params,
                )
            except Exception as error:
                logger.warning(
                    "Fallback term extraction model failed; skipping remaining terms: %s",
                    error,
                )
                self._record_error("fallback", error)
                self._switch_after_failure("fallback")

        with self._lock:
            self._skipped_responses += 1
        return "[]"

    def translate(
        self,
        text: str,
        ignore_cache: bool = False,
        rate_limit_params: dict[str, Any] | None = None,
    ) -> str:
        del ignore_cache
        for backend in (self.primary, self.fallback):
            if backend is None:
                continue
            try:
                return backend.translate(
                    text,
                    rate_limit_params=rate_limit_params,
                )
            except Exception as error:
                self._record_error(
                    "primary" if backend is self.primary else "fallback",
                    error,
                )
        return text

    def do_llm_translate(
        self,
        text: str | None,
        rate_limit_params: dict[str, Any] | None = None,
    ) -> str | None:
        if text is None:
            return None
        return self.llm_translate(text, rate_limit_params)

    def __getattr__(self, name: str) -> Any:
        for backend in (self.primary, self.fallback):
            if backend is not None:
                return getattr(backend, name)
        raise AttributeError(name)

    def diagnostics(self, *, auto_extract_enabled: bool) -> dict[str, Any]:
        with self._lock:
            mode = self._mode
            errors = list(self._errors)
            attempts = dict(self._attempts)
            failures = dict(self._failures)
            skipped_responses = self._skipped_responses
        if not auto_extract_enabled:
            status = "skipped" if not self.should_auto_extract else "disabled"
        elif not self.should_auto_extract:
            status = "skipped"
        elif mode == "fallback":
            status = "fallback"
        elif mode == "exhausted":
            status = "skipped"
        elif sum(self._attempts.values()) > 0:
            status = "ok"
        else:
            status = "idle"
        active_backend = mode if mode != "exhausted" else None
        active_translator = (
            self.primary
            if mode == "primary"
            else self.fallback
            if mode == "fallback"
            else None
        )
        active_model = getattr(active_translator, "model", None)
        return {
            "status": status,
            "active_backend": active_backend,
            "active_model": str(active_model) if active_model else None,
            "primary_attempts": attempts["primary"],
            "fallback_attempts": attempts["fallback"],
            "primary_failures": failures["primary"],
            "fallback_failures": failures["fallback"],
            "skipped_requests": skipped_responses,
            "errors": errors,
        }

    def shared_main_usage(self) -> dict[str, int] | None:
        if self.main_translator is None:
            return None
        with self._lock:
            if self.main_translator is self.primary:
                return dict(self._backend_usage["primary"])
            if self.main_translator is self.fallback:
                return dict(self._backend_usage["fallback"])
        return None

    def reset_engine_usage_stats(self) -> None:
        for backend in (self.primary, self.fallback):
            if backend is not None and hasattr(backend, "reset_engine_usage_stats"):
                backend.reset_engine_usage_stats()
        self.token_count.value = 0
        self.prompt_token_count.value = 0
        self.completion_token_count.value = 0
        self.cache_hit_prompt_token_count.value = 0
        for usage in self._backend_usage.values():
            for key in usage:
                usage[key] = 0

    def __str__(self) -> str:
        return f"term_router({self.model or 'unavailable'})"
