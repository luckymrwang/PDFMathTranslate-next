import logging
import re
import threading
import time

import requests
from pdf2zh_next.config.model import SettingsModel
from pdf2zh_next.translator.base_rate_limiter import BaseRateLimiter
from pdf2zh_next.translator.base_translator import BaseTranslator
from tenacity import before_sleep_log
from tenacity import retry
from tenacity import retry_if_exception
from tenacity import stop_after_attempt
from tenacity import wait_exponential
from tenacity import wait_random

logger = logging.getLogger(__name__)


# The page parameters (ig/iid/token) stay valid for a while, so one fetch serves many
# paragraphs instead of one extra GET per paragraph.
BING_SID_TTL = 300
BING_TIMEOUT = (10, 30)


class BingForbiddenError(Exception):
    """Bing's web endpoint rejected this translation round with HTTP 403."""


_bing_forbidden = threading.Event()


def _is_bing_forbidden() -> bool:
    return _bing_forbidden.is_set()


def _block_bing_round() -> None:
    _bing_forbidden.set()


def reset_bing_block() -> None:
    """Allow Bing requests again when a new translation round starts."""
    _bing_forbidden.clear()


def _retry_bing_error(error: Exception) -> bool:
    return not isinstance(error, BingForbiddenError)


class BingTranslator(BaseTranslator):
    # https://github.com/immersive-translate/old-immersive-translate/blob/6df13da22664bea2f51efe5db64c63aca59c4e79/src/background/translationService.js
    name = "bing"
    lang_map = {"zh": "zh-Hans", "zh-cn": "zh-Hans", "zh-tw": "zh-Hant", "auto": "en"}

    def __init__(
        self,
        settings: SettingsModel,
        rate_limiter: BaseRateLimiter,
    ):
        super().__init__(settings, rate_limiter)
        # Translations cached before long text was split are truncated; a new key skips them.
        self.add_cache_impact_parameters("split_chars", BING_MAX_CHARS)
        self.session = requests.Session()
        self._sid = None
        self._sid_at = 0.0
        self._sid_lock = threading.Lock()
        self.endpoint = "https://www.bing.com/translator"
        self.headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",  # noqa: E501
            "Accept-Language": "en-US,en;q=0.9",
        }

    def find_sid(self):
        # No custom headers here: the page parameters are only accepted by the POST
        # below when they were fetched this way.
        response = self.session.get(self.endpoint, timeout=BING_TIMEOUT)
        if response.status_code == 403:
            _block_bing_round()
            raise BingForbiddenError("Bing translator page returned HTTP 403")
        response.raise_for_status()
        url = response.url[:-10]
        ig = re.findall(r"\"ig\":\"(.*?)\"", response.text)[0]
        iid = re.findall(r"data-iid=\"(.*?)\"", response.text)[-1]
        key, token = re.findall(
            r"params_AbusePreventionHelper\s=\s\[(.*?),\"(.*?)\",", response.text
        )[0]
        return url, ig, iid, key, token

    def _get_sid(self):
        """Return cached page parameters, refreshing them when stale or dropped."""
        with self._sid_lock:
            if self._sid is None or time.monotonic() - self._sid_at > BING_SID_TTL:
                self._sid = self.find_sid()
                self._sid_at = time.monotonic()
            return self._sid

    def _drop_sid(self):
        with self._sid_lock:
            self._sid = None

    def do_translate(self, text, rate_limit_params: dict = None):
        if _is_bing_forbidden():
            raise BingForbiddenError("Bing web fallback is blocked for this round")
        # Bing accepts at most 1000 characters; translate long paragraphs in pieces
        # instead of truncating them, which silently dropped the rest of the text.
        chunks = _split_text(text, BING_MAX_CHARS)
        if len(chunks) == 1:
            return self._translate_chunk(text)
        joiner = "" if self.lang_out.lower().startswith(("zh", "ja", "ko")) else " "
        return joiner.join(self._translate_chunk(chunk) for chunk in chunks)

    # Connection resets may clear, but a 403 is a round-level rejection. Retrying every
    # paragraph afterwards only amplifies the block and wastes the whole task.
    @retry(
        retry=retry_if_exception(_retry_bing_error),
        stop=stop_after_attempt(8),
        wait=wait_exponential(multiplier=2, min=2, max=60) + wait_random(0, 3),
        before_sleep=before_sleep_log(logger, logging.WARNING),
        reraise=True,
    )
    def _translate_chunk(self, text):
        if _is_bing_forbidden():
            raise BingForbiddenError("Bing web fallback is blocked for this round")
        try:
            url, ig, iid, key, token = self._get_sid()
            # Another worker may have received a 403 while this one was waiting for
            # the session parameters. Do not start a new Bing request after that.
            if _is_bing_forbidden():
                raise BingForbiddenError("Bing web fallback is blocked for this round")
            response = self.session.post(
                f"{url}ttranslatev3?isVertical=1&IG={ig}&IID={iid}",
                data={
                    "fromLang": self.lang_in,
                    "to": self.lang_out,
                    "text": text,
                    "token": token,
                    "key": key,
                    "tryFetchingGenderDebiasedTranslations": "true",
                },
                headers={
                    **self.headers,
                    "Accept": "*/*",
                    "Origin": "https://www.bing.com",
                    "Referer": self.endpoint,
                },
                timeout=BING_TIMEOUT,
            )
            if response.status_code == 403:
                self._drop_sid()
                _block_bing_round()
                raise BingForbiddenError(
                    "Bing web fallback returned HTTP 403; stopped this round"
                )
            response.raise_for_status()
            payload = response.json()
            if isinstance(payload, dict) and str(payload.get("statusCode")) == "403":
                self._drop_sid()
                _block_bing_round()
                raise BingForbiddenError(
                    "Bing web fallback rejected the request with status 403; "
                    "stopped this round"
                )
            return payload[0]["translations"][0]["text"]
        except Exception:
            # An expired token answers {"statusCode":400}; a reset connection may mean a
            # dead page too. Either way the next attempt fetches fresh parameters.
            self._drop_sid()
            raise


BING_MAX_CHARS = 1000
# A sentence with its own trailing punctuation and whitespace, so pieces rejoin to the exact text.
_SENTENCE = re.compile(r".+?(?:[.!?;]+(?:\s+|$)|[。！？；]+\s*|\n+|$)", re.S)


def _split_text(text: str, limit: int) -> list[str]:
    """Split text into pieces of at most `limit` characters, preferring sentence ends."""
    if len(text) <= limit:
        return [text]
    chunks, current = [], ""
    for sentence in _SENTENCE.findall(text):
        while len(sentence) > limit:
            # A single sentence longer than the limit: cut at the last space before it.
            if current:
                chunks.append(current)
                current = ""
            cut = sentence.rfind(" ", 0, limit)
            cut = cut + 1 if cut > 0 else limit
            chunks.append(sentence[:cut])
            sentence = sentence[cut:]
        if len(current) + len(sentence) <= limit:
            current += sentence
        else:
            chunks.append(current)
            current = sentence
    if current:
        chunks.append(current)
    return [chunk.strip() for chunk in chunks if chunk.strip()]
