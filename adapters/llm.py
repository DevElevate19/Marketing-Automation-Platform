from __future__ import annotations

import json
import os
import re
import time
from typing import Callable, TypeVar

import httpx
from dotenv import load_dotenv
from pydantic import BaseModel, ValidationError

from core.schemas import CalendarPlan, DraftPost

# ── exceptions ────────────────────────────────────────────────────────────────

class LLMError(Exception):
    """Base error for all LLM adapter failures."""


class LLMQuotaError(LLMError):
    """Raised when all providers are exhausted or rate-limited."""


class LLMValidationError(LLMError):
    """Raised when the model response cannot be parsed into the target schema."""


# ── types ─────────────────────────────────────────────────────────────────────

T = TypeVar("T", bound=BaseModel)


# ── helpers ───────────────────────────────────────────────────────────────────

def _strip_fences(text: str) -> str:
    """Remove optional ```json ... ``` or ``` ... ``` markdown code fences."""
    return re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip(), flags=re.DOTALL)


def _validate(raw: str, schema: type[T]) -> T:
    """Parse JSON string into schema; raise LLMValidationError on any failure."""
    try:
        return schema.model_validate_json(_strip_fences(raw))
    except (ValidationError, ValueError) as exc:
        raise LLMValidationError(f"Response did not match {schema.__name__}: {exc}") from exc


def _cfg() -> dict[str, str]:
    """Load .env without overriding already-set env vars, return relevant keys."""
    load_dotenv(override=False)

    def _e(key: str, default: str) -> str:
        """Return stripped env value, falling back to default when blank/whitespace."""
        return os.environ.get(key, "").strip() or default

    return {
        "provider":         _e("LLM_PROVIDER",     "gemini"),
        "gemini_key":       os.environ.get("GEMINI_API_KEY", "").strip(),
        "gemini_model":     _e("GEMINI_MODEL",      "gemini-3.5-flash-lite"),
        "openrouter_key":   os.environ.get("OPENROUTER_API_KEY", "").strip(),
        "openrouter_model": _e("OPENROUTER_MODEL",  "mistralai/mistral-7b-instruct:free"),
    }


def _redact(text: str, cfg: dict[str, str]) -> str:
    """Replace non-empty API key values with [REDACTED] in error message text."""
    for key in ("gemini_key", "openrouter_key"):
        value = cfg.get(key, "")
        if value:
            text = text.replace(value, "[REDACTED]")
    return text


# ── mock provider ─────────────────────────────────────────────────────────────

_MOCK_SLOTS: list[dict] = [
    {"theme": "product_spotlight",  "post_format": "photo", "scheduled_date": "2027-02-03", "brief": "Showcase the Classic Masala Chai Tin with a warm kitchen flat-lay."},
    {"theme": "faq_education",      "post_format": "text",  "scheduled_date": "2027-02-05", "brief": "Answer top 3 brewing questions for the Kesar Elaichi Premix."},
    {"theme": "behind_the_scenes",  "post_format": "reel",  "scheduled_date": "2027-02-07", "brief": "15-second reel of weekly whole-spice roasting at the Pune facility."},
    {"theme": "offer_promo",        "post_format": "photo", "scheduled_date": "2027-02-10", "brief": "Highlight the Monsoon Tasting Trio as a gifting option; show all three tins."},
    {"theme": "community_poll",     "post_format": "text",  "scheduled_date": "2027-02-12", "brief": "Poll: morning masala chai vs. evening adrak kadak — which is your ritual?"},
]

_MOCK_DRAFT = {
    "caption": "Your morning ritual, perfected. Our Classic Masala Chai Tin brings whole-spice warmth to every cup — no syrups, no shortcuts. ☕",
    "hashtags": ["#KesarAndLeaf", "#MasalaChai", "#ChaiLovers", "#HomeBrew", "#PuneChai"],
    "creative_brief": "Flat-lay of the 250g tin on a wooden surface with loose spices scattered around. Warm, natural light. No text overlay needed.",
}


def _mock(schema: type[T]) -> T:
    """Return a deterministic, offline response for supported LLM schemas."""
    if schema is CalendarPlan:
        return schema.model_validate({"slots": _MOCK_SLOTS})  # type: ignore[return-value]
    if schema is DraftPost:
        return schema.model_validate(_MOCK_DRAFT)  # type: ignore[return-value]
    raise NotImplementedError(
        f"Mock provider has no canned response for schema '{schema.__name__}'. "
        "Add a fixture in adapters/llm.py or use LLM_PROVIDER=gemini."
    )


# ── gemini provider ───────────────────────────────────────────────────────────

def _call_gemini(
    system_prompt: str,
    user_prompt: str,
    schema: type[T],
    cfg: dict[str, str],
    max_retries: int,
    sleep_fn: Callable[[float], None],
) -> T:
    """Call Gemini with structured JSON output; exponential backoff on 429."""
    from google import genai  # type: ignore[import-untyped]
    from google.genai import types  # type: ignore[import-untyped]

    if not cfg["gemini_key"]:
        raise LLMError("GEMINI_API_KEY is not set. Add it to .env or switch to LLM_PROVIDER=mock.")

    client = genai.Client(api_key=cfg["gemini_key"])
    delay = 2.0

    for attempt in range(1, max_retries + 1):
        try:
            response = client.models.generate_content(
                model=cfg["gemini_model"],
                contents=user_prompt,
                config=types.GenerateContentConfig(
                    system_instruction=system_prompt,
                    response_mime_type="application/json",
                    response_json_schema=schema.model_json_schema(),
                ),
            )
            if response.text is None:
                raise LLMValidationError("Gemini returned an empty response (response.text is None).")
            return _validate(response.text, schema)

        except LLMValidationError:
            raise

        except Exception as exc:
            msg = str(exc)
            msg_lower = msg.lower()
            is_quota = (
                "429" in msg
                or "resource_exhausted" in msg_lower
                or "quota" in msg_lower
                or "rate limit" in msg_lower
                or "rate_limit" in msg_lower
            )
            is_transient = isinstance(exc, (ConnectionError, TimeoutError))
            if (is_quota or is_transient) and attempt < max_retries:
                sleep_fn(delay)
                delay *= 2
                continue
            if is_quota:
                raise LLMQuotaError(
                    _redact(
                        f"Gemini quota exhausted after {max_retries} attempts. "
                        "Set OPENROUTER_API_KEY for automatic fallback, or use LLM_PROVIDER=mock.",
                        cfg,
                    )
                ) from exc
            raise LLMError(_redact(f"Gemini error: {exc}", cfg)) from exc

    # unreachable, but satisfies type checker
    raise LLMQuotaError("Gemini retries exceeded.")  # pragma: no cover


# ── openrouter provider ───────────────────────────────────────────────────────

def _call_openrouter(
    system_prompt: str,
    user_prompt: str,
    schema: type[T],
    cfg: dict[str, str],
    max_retries: int,
    sleep_fn: Callable[[float], None],
) -> T:
    """Call OpenRouter chat completions; exponential backoff on 429."""
    if not cfg["openrouter_key"]:
        raise LLMError(
            "OPENROUTER_API_KEY is not set. Add it to .env or use LLM_PROVIDER=mock."
        )

    schema_hint = json.dumps(schema.model_json_schema(), indent=2)
    augmented_system = (
        f"{system_prompt}\n\n"
        f"Respond with valid JSON that strictly matches this JSON Schema:\n{schema_hint}"
    )

    headers = {
        "Authorization": f"Bearer {cfg['openrouter_key']}",
        "Content-Type": "application/json",
    }
    payload = {
        "model": cfg["openrouter_model"],
        "messages": [
            {"role": "system", "content": augmented_system},
            {"role": "user",   "content": user_prompt},
        ],
    }

    delay = 2.0
    for attempt in range(1, max_retries + 1):
        try:
            resp = httpx.post(
                "https://openrouter.ai/api/v1/chat/completions",
                headers=headers,
                json=payload,
                timeout=30.0,
            )
            if resp.status_code == 429:
                if attempt < max_retries:
                    sleep_fn(delay)
                    delay *= 2
                    continue
                raise LLMQuotaError(
                    f"OpenRouter quota exhausted after {max_retries} attempts. "
                    "Use LLM_PROVIDER=mock for offline operation."
                )
            resp.raise_for_status()
            body = resp.json()
            try:
                raw = body["choices"][0]["message"]["content"]
            except (KeyError, IndexError, TypeError) as exc:
                raise LLMValidationError(
                    f"OpenRouter response missing choices[0].message.content: {exc}"
                ) from exc
            if not isinstance(raw, str):
                raise LLMValidationError(
                    f"OpenRouter content field is not a string: {type(raw).__name__}"
                )
            return _validate(raw, schema)

        except (LLMQuotaError, LLMValidationError):
            raise
        except httpx.TimeoutException as exc:
            if attempt < max_retries:
                sleep_fn(delay)
                delay *= 2
                continue
            raise LLMError(f"OpenRouter timed out after {max_retries} attempts.") from exc
        except Exception as exc:
            raise LLMError(_redact(f"OpenRouter error: {exc}", cfg)) from exc

    raise LLMQuotaError("OpenRouter retries exceeded.")  # pragma: no cover


# ── public entry point ────────────────────────────────────────────────────────

def generate_json(
    system_prompt: str,
    user_prompt: str,
    schema: type[T],
    *,
    provider: str | None = None,
    max_retries: int = 3,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> T:
    """
    Generate structured JSON from an LLM and validate it against `schema`.

    Provider resolution order:
      1. `provider` argument (explicit override)
      2. LLM_PROVIDER env var (default: "gemini")

    Gemini quota fallback: if Gemini raises LLMQuotaError AND OPENROUTER_API_KEY
    is set, automatically retries via OpenRouter. Otherwise re-raises.
    """
    cfg = _cfg()
    resolved = (provider or cfg["provider"]).lower()

    if resolved == "mock":
        return _mock(schema)

    if resolved == "gemini":
        try:
            return _call_gemini(system_prompt, user_prompt, schema, cfg, max_retries, sleep_fn)
        except LLMQuotaError:
            if cfg["openrouter_key"]:
                return _call_openrouter(system_prompt, user_prompt, schema, cfg, max_retries, sleep_fn)
            raise

    if resolved == "openrouter":
        return _call_openrouter(system_prompt, user_prompt, schema, cfg, max_retries, sleep_fn)

    raise LLMError(
        f"Unknown LLM_PROVIDER={resolved!r}. Valid values: 'gemini', 'openrouter', 'mock'."
    )
