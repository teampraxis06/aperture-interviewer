"""
api/llm_api.py
Thin LLM client abstraction with an ordered provider chain
(cerebras / groq / groq2 / gemini / openrouter) — both are OpenAI-compatible APIs with generous free
tiers, so the rest of the app only ever calls `LLMClient`, never a vendor
SDK directly.

Trimmed 2026-07: this used to also support Gemini and OpenAI as
selectable providers. Removed to cut dead code + unused dependencies
(google-generativeai, the extra openai-key path) since this project
only ever ran on Cerebras/Groq. If you want Gemini or OpenAI back, the
per-provider methods are simple to re-add.
"""
import asyncio
import json
import re
import time
from typing import Any, Dict, List, Optional

from config import config
from utils.logger import get_logger

logger = get_logger("llm")

LLM_TIMEOUT_SECONDS = config.LLM_TIMEOUT_SECONDS

_QUOTA_ERROR_MARKERS = (
    "429", "quota", "rate limit", "rate_limit", "resourceexhausted",
    "resource_exhausted", "exceeded your current quota",
)


def _is_quota_error(exc: Exception) -> bool:
    text = str(exc).lower()
    return any(marker in text for marker in _QUOTA_ERROR_MARKERS)


class _ProviderBreaker:
    """Module-level (process-wide) circuit breaker per provider.

    Without this, every single question/evaluation call during an
    interview would re-attempt a provider whose daily quota is already
    exhausted, burning LLM_TIMEOUT_SECONDS (or a fast-fail round trip)
    on every turn for no benefit. Once a provider fails with a
    quota-shaped error LLM_QUOTA_BREAKER_THRESHOLD times in a row, calls
    to it are skipped outright (instant LLMError) for
    LLM_QUOTA_BREAKER_SECONDS, so the caller falls straight through to
    the fallback provider or the canned/neutral response instead of
    waiting.
    """

    def __init__(self) -> None:
        self._consecutive_failures: Dict[str, int] = {}
        self._open_until: Dict[str, float] = {}

    def is_open(self, provider: str) -> bool:
        until = self._open_until.get(provider)
        return bool(until and time.monotonic() < until)

    def record_success(self, provider: str) -> None:
        self._consecutive_failures[provider] = 0
        self._open_until.pop(provider, None)

    def record_failure(self, provider: str, exc: Exception) -> None:
        if not _is_quota_error(exc):
            return
        count = self._consecutive_failures.get(provider, 0) + 1
        self._consecutive_failures[provider] = count
        if count >= config.LLM_QUOTA_BREAKER_THRESHOLD:
            self._open_until[provider] = time.monotonic() + config.LLM_QUOTA_BREAKER_SECONDS
            logger.error(
                "LLM provider '%s' hit a quota/rate-limit error %d times in a row; "
                "pausing calls to it for %ds (falling back instead) rather than "
                "continuing to retry a doomed provider.",
                provider, count, config.LLM_QUOTA_BREAKER_SECONDS,
            )


_breaker = _ProviderBreaker()


class LLMError(Exception):
    """Raised when the LLM call fails or returns unusable content."""


def _provider_specs() -> Dict[str, Dict[str, str]]:
    """name -> {key, base_url, model}. A provider is usable only if key and
    model are both non-empty."""
    return {
        "cerebras": {"key": config.CEREBRAS_API_KEY, "base_url": config.CEREBRAS_BASE_URL, "model": config.CEREBRAS_MODEL},
        "groq": {"key": config.GROQ_API_KEY, "base_url": config.GROQ_BASE_URL, "model": config.GROQ_MODEL},
        "groq2": {"key": config.GROQ_API_KEY, "base_url": config.GROQ_BASE_URL, "model": config.GROQ_MODEL_2},
        "gemini": {"key": config.GEMINI_API_KEY, "base_url": config.GEMINI_BASE_URL, "model": config.GEMINI_MODEL},
        "openrouter": {"key": config.OPENROUTER_API_KEY, "base_url": config.OPENROUTER_BASE_URL, "model": config.OPENROUTER_MODEL},
    }


def parse_chain(primary: str, fallbacks: str) -> List[str]:
    """Ordered, de-duplicated provider names: primary first, then fallbacks."""
    names = [primary] + [p for p in (fallbacks or "").split(",")]
    chain: List[str] = []
    for name in names:
        name = name.strip().lower()
        if name and name not in chain:
            chain.append(name)
    return chain


class LLMClient:
    """
    Provider-agnostic LLM client with an ordered fallback chain.

    config.LLM_PROVIDER is tried first, then each name in
    config.LLM_FALLBACK_PROVIDER (comma-separated). Every provider here is
    OpenAI-compatible, so one code path serves all of them.

    Usage:
        client = LLMClient()
        text = await client.generate("Write a question about recursion.")
        data = await client.generate_json("Return JSON with fields a, b.")
    """

    _SUPPORTED = tuple(_provider_specs().keys())

    def __init__(self, provider: Optional[str] = None):
        self.provider = (provider or config.LLM_PROVIDER).lower()
        self.chain = parse_chain(self.provider, config.LLM_FALLBACK_PROVIDER)
        self._clients: Dict[str, Any] = {}
        for name in self.chain:
            self._init_client(name)

    def _init_client(self, provider: str) -> None:
        spec = _provider_specs().get(provider)
        if spec is None:
            raise LLMError(
                f"Unsupported LLM provider: {provider}. Supported: {', '.join(self._SUPPORTED)}."
            )
        if not spec["key"] or not spec["model"]:
            logger.warning("LLM provider '%s' is missing its API key or model; it will be skipped.", provider)
            return
        try:
            from openai import OpenAI  # every provider here is OpenAI-compatible

            self._clients[provider] = OpenAI(api_key=spec["key"], base_url=spec["base_url"])
        except ImportError:
            logger.error("openai package not installed (required for all LLM providers).")

    async def generate(self, prompt: str, system: Optional[str] = None, temperature: float = 0.7) -> str:
        """Generate text, trying each provider in the chain in order. Each one
        has a hard timeout and a quota circuit breaker, so an exhausted
        provider is skipped instantly instead of slowing every turn."""
        last_exc: Optional[LLMError] = None
        for idx, name in enumerate(self.chain):
            try:
                return await self._generate_via(name, prompt, system, temperature)
            except LLMError as exc:
                last_exc = exc
                nxt = self.chain[idx + 1] if idx + 1 < len(self.chain) else None
                if nxt:
                    logger.warning("LLM provider '%s' failed (%s); trying '%s'.", name, exc, nxt)
        raise last_exc or LLMError("No LLM providers configured.")

    async def _generate_via(
        self, provider: str, prompt: str, system: Optional[str], temperature: float
    ) -> str:
        if _breaker.is_open(provider):
            raise LLMError(f"LLM provider '{provider}' is temporarily paused after repeated quota errors.")
        if provider not in self._clients:
            raise LLMError(f"LLM provider '{provider}' is not configured (missing key/model).")
        try:
            text = await asyncio.wait_for(
                self._call(provider, prompt, system, temperature), timeout=LLM_TIMEOUT_SECONDS
            )
            _breaker.record_success(provider)
            return text
        except asyncio.TimeoutError as exc:
            logger.error("LLM generate() via '%s' timed out after %ds", provider, LLM_TIMEOUT_SECONDS)
            err = LLMError(f"LLM call to '{provider}' timed out after {LLM_TIMEOUT_SECONDS}s")
            _breaker.record_failure(provider, err)
            raise err from exc
        except Exception as exc:  # noqa: BLE001
            logger.error("LLM generate() via '%s' failed: %s", provider, exc)
            _breaker.record_failure(provider, exc)
            raise LLMError(str(exc)) from exc

    async def _call(self, provider: str, prompt: str, system: Optional[str], temperature: float) -> str:
        client = self._clients[provider]
        model = _provider_specs()[provider]["model"]
        messages: List[Dict[str, str]] = []
        if system:
            messages.append({"role": "system", "content": system})
        messages.append({"role": "user", "content": prompt})

        def _blocking_call():
            return client.chat.completions.create(model=model, messages=messages, temperature=temperature)

        loop = asyncio.get_event_loop()
        response = await loop.run_in_executor(None, _blocking_call)
        content = response.choices[0].message.content
        if not content:
            raise LLMError(f"Empty response from {provider}.")
        return content

    async def generate_json(self, prompt: str, system: Optional[str] = None, temperature: float = 0.3) -> Dict[str, Any]:
        """Generate a response and parse it as JSON, stripping markdown fences if present."""
        full_prompt = (
            prompt
            + "\n\nRespond with ONLY valid JSON. No markdown fences, no commentary, no preamble."
        )
        raw = await self.generate(full_prompt, system=system, temperature=temperature)
        return self._parse_json(raw)

    @staticmethod
    def _parse_json(raw: str) -> Dict[str, Any]:
        cleaned = re.sub(r"^```(json)?|```$", "", raw.strip(), flags=re.MULTILINE).strip()
        try:
            return json.loads(cleaned)
        except json.JSONDecodeError:
            match = re.search(r"\{.*\}", cleaned, re.DOTALL)
            if match:
                try:
                    return json.loads(match.group(0))
                except json.JSONDecodeError as exc:
                    raise LLMError(f"Could not parse LLM JSON output: {exc}") from exc
            raise LLMError("LLM did not return parseable JSON.")
