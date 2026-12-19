import importlib
import logging

from pdf2zh_next.config.model import SettingsModel
from pdf2zh_next.config.translate_engine_model import (
    NOT_SUPPORTED_TRANSLATION_ENGINE_SETTING_TYPE,
)
from pdf2zh_next.config.translate_engine_model import TRANSLATION_ENGINE_METADATA
from pdf2zh_next.config.translate_engine_model import TranslateEngineSettingError
from pdf2zh_next.translator.base_rate_limiter import BaseRateLimiter
from pdf2zh_next.translator.base_translator import BaseTranslator
from pdf2zh_next.translator.rate_limiter.qps_rate_limiter import QPSRateLimiter
from pdf2zh_next.translator.term_extraction import ResilientTermTranslator

logger = logging.getLogger(__name__)


def get_rate_limiter(qps: int | None) -> BaseRateLimiter | None:
    """Create rate limiter based on qps value."""
    if qps and qps > 0:
        return QPSRateLimiter(qps)
    return None


def _create_translator_instance(
    settings: SettingsModel,
    translator_config,
    rate_limiter: BaseRateLimiter | None,
) -> (BaseTranslator, int | None, int | None):
    """Create translator instance from translator_config.

    Args:
        settings: Global settings model.
        translator_config: Concrete translation engine settings instance.
        rate_limiter: Rate limiter for this translator.
    """
    if isinstance(translator_config, NOT_SUPPORTED_TRANSLATION_ENGINE_SETTING_TYPE):
        raise TranslateEngineSettingError(
            f"{translator_config.translate_engine_type} is not supported, Please use other translator!"
        )

    for metadata in TRANSLATION_ENGINE_METADATA:
        if isinstance(translator_config, metadata.setting_model_type):
            translate_engine_type = metadata.translate_engine_type
            logger.info(f"Using {translate_engine_type} translator")
            model_name = f"pdf2zh_next.translator.translator_impl.{translate_engine_type.lower()}"
            module = importlib.import_module(model_name)

            temp_settings = settings.model_copy()
            temp_settings.translate_engine_settings = translator_config
            translator = getattr(module, f"{translate_engine_type}Translator")(
                temp_settings, rate_limiter
            )
            recommended_qps = None
            recommended_pool_max_workers = None
            if getattr(translator, "pdf2zh_next_recommended_qps", None):
                recommended_qps = translator.pdf2zh_next_recommended_qps
            if getattr(translator, "pdf2zh_next_recommended_pool_max_workers", None):
                recommended_pool_max_workers = (
                    translator.pdf2zh_next_recommended_pool_max_workers
                )

            # Health check: perform a short translation ignoring cache to validate translator availability
            translator.translate("Hello", ignore_cache=True)
            if hasattr(translator, "reset_engine_usage_stats"):
                translator.reset_engine_usage_stats()
            return translator, recommended_qps, recommended_pool_max_workers

    raise ValueError("No translator found")


def get_translator(settings: SettingsModel) -> BaseTranslator:
    """Get main translator instance according to translate_engine_settings."""
    translator_config = settings.translate_engine_settings
    rate_limiter = get_rate_limiter(settings.translation.qps)
    translator, recommended_qps, recommended_pool_max_workers = (
        _create_translator_instance(
            settings=settings,
            translator_config=translator_config,
            rate_limiter=rate_limiter,
        )
    )
    if recommended_qps:
        settings.translation.qps = recommended_qps
        logger.info(f"Updated qps to {recommended_qps}")
    if recommended_pool_max_workers:
        settings.translation.pool_max_workers = recommended_pool_max_workers
        logger.info(f"Updated pool max workers to {recommended_pool_max_workers}")
    return translator


def get_term_translator(
    settings: SettingsModel,
    *,
    primary_override: BaseTranslator | None = None,
) -> BaseTranslator | ResilientTermTranslator | None:
    """Get term-extraction translator instance if configured.

    This translator uses a potentially different engine and separate rate limit
    from the main translation engine.
    """
    primary_config = settings.term_extraction_engine_settings
    fallback_config = settings.term_extraction_fallback_engine_settings
    if primary_config is None and fallback_config is None and primary_override is None:
        return None

    # Prefer dedicated term_qps, fallback to main qps when not set
    term_qps = settings.translation.term_qps or settings.translation.qps
    startup_errors: list[str] = []

    def create_backend(config, label: str):
        if config is None:
            return None
        nonlocal term_qps
        try:
            translator, recommended_qps, recommended_pool_max_workers = (
                _create_translator_instance(
                    settings=settings,
                    translator_config=config,
                    rate_limiter=get_rate_limiter(term_qps),
                )
            )
        except Exception as error:
            message = " ".join(str(error).split())[:240]
            startup_errors.append(f"{label}:{type(error).__name__}: {message}")
            logger.warning(
                "%s term extraction model unavailable: %s",
                label.capitalize(),
                error,
            )
            return None
        if recommended_qps:
            term_qps = recommended_qps
            settings.translation.term_qps = recommended_qps
            logger.info(f"Updated term qps to {recommended_qps}")
        if recommended_pool_max_workers:
            settings.translation.term_pool_max_workers = (
                recommended_pool_max_workers
            )
            logger.info(
                f"Updated term pool max workers to {recommended_pool_max_workers}"
            )
        return translator

    primary = primary_override or create_backend(primary_config, "primary")
    fallback = create_backend(fallback_config, "fallback")
    return ResilientTermTranslator(
        primary,
        fallback,
        main_translator=primary_override,
        startup_errors=startup_errors,
    )
