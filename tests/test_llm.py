from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest

from adapters.llm import (
    LLMError,
    LLMQuotaError,
    LLMValidationError,
    _strip_fences,
    _validate,
    generate_json,
)
from core.schemas import CalendarPlan, DraftPost


# ── helpers ───────────────────────────────────────────────────────────────────

def _noop_sleep(_: float) -> None:
    pass


# ── mock provider ─────────────────────────────────────────────────────────────

def test_mock_calendar_plan() -> None:
    plan = generate_json("sys", "user", CalendarPlan, provider="mock")
    assert isinstance(plan, CalendarPlan)
    assert len(plan.slots) >= 5
    for slot in plan.slots:
        assert slot.post_format in {"text", "photo", "reel", "video"}
        assert slot.scheduled_date >= "2027-01-01"


def test_mock_draft_post() -> None:
    draft = generate_json("sys", "user", DraftPost, provider="mock")
    assert isinstance(draft, DraftPost)
    assert draft.caption
    assert isinstance(draft.hashtags, list)
    assert draft.creative_brief
    # must not contain any prohibited claims from the demo brand
    prohibited = [
        "cures headaches", "weight loss", "certified organic",
        "lowest price", "doctor recommended",
    ]
    combined = (draft.caption + draft.creative_brief).lower()
    for claim in prohibited:
        assert claim not in combined, f"Mock draft contains prohibited claim: {claim!r}"


def test_mock_unsupported_schema_raises() -> None:
    from pydantic import BaseModel

    class Unsupported(BaseModel):
        x: int

    with pytest.raises(NotImplementedError, match="Unsupported"):
        generate_json("sys", "user", Unsupported, provider="mock")


# ── fence stripping ───────────────────────────────────────────────────────────

def test_strip_fences_json_block() -> None:
    raw = '```json\n{"caption": "hi", "hashtags": [], "creative_brief": "ok"}\n```'
    result = _strip_fences(raw)
    assert result.startswith("{")


def test_strip_fences_plain_block() -> None:
    raw = '```\n{"caption": "hi", "hashtags": [], "creative_brief": "ok"}\n```'
    assert _strip_fences(raw).startswith("{")


def test_strip_fences_no_fence_unchanged() -> None:
    raw = '{"caption": "hi", "hashtags": [], "creative_brief": "ok"}'
    assert _strip_fences(raw) == raw


def test_malformed_json_raises_validation_error() -> None:
    with pytest.raises(LLMValidationError):
        _validate("not valid json {{", DraftPost)


def test_wrong_schema_raises_validation_error() -> None:
    # valid JSON but wrong shape for DraftPost
    with pytest.raises(LLMValidationError):
        _validate('{"slots": []}', DraftPost)


# ── unknown provider ──────────────────────────────────────────────────────────

def test_unknown_provider_raises_llm_error() -> None:
    with pytest.raises(LLMError, match="Unknown LLM_PROVIDER"):
        generate_json("sys", "user", DraftPost, provider="banana")


# ── gemini retry + success ────────────────────────────────────────────────────

def test_gemini_retries_then_succeeds(monkeypatch: pytest.MonkeyPatch) -> None:
    """First two calls raise a 429-like error; third call succeeds."""
    good_json = json.dumps({
        "caption": "Chai time!",
        "hashtags": ["#chai"],
        "creative_brief": "Warm flat-lay of the tin.",
    })

    call_count = 0

    def fake_generate(*_args, **_kwargs):
        nonlocal call_count
        call_count += 1
        if call_count < 3:
            raise Exception("429 quota exceeded")
        mock_resp = MagicMock()
        mock_resp.text = good_json
        return mock_resp

    fake_client = MagicMock()
    fake_client.models.generate_content.side_effect = fake_generate

    monkeypatch.setenv("LLM_PROVIDER", "gemini")
    monkeypatch.setenv("GEMINI_API_KEY", "fake-key")
    monkeypatch.setenv("OPENROUTER_API_KEY", "")

    with patch("adapters.llm.genai" if False else "google.genai.Client", return_value=fake_client):
        # Patch at the import site inside the function
        import google.genai as _genai_mod
        original_client = _genai_mod.Client
        _genai_mod.Client = lambda **_kw: fake_client  # type: ignore[assignment]
        try:
            draft = generate_json("sys", "user", DraftPost, provider="gemini",
                                  max_retries=3, sleep_fn=_noop_sleep)
        finally:
            _genai_mod.Client = original_client  # type: ignore[assignment]

    assert isinstance(draft, DraftPost)
    assert call_count == 3


# ── gemini persistent quota, no openrouter key → LLMQuotaError ───────────────

def test_gemini_quota_no_openrouter_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_PROVIDER", "gemini")
    monkeypatch.setenv("GEMINI_API_KEY", "fake-key")
    monkeypatch.setenv("OPENROUTER_API_KEY", "")

    def always_429(*_a, **_kw):
        raise Exception("429 rate limit")

    fake_client = MagicMock()
    fake_client.models.generate_content.side_effect = always_429

    import google.genai as _genai_mod
    original_client = _genai_mod.Client
    _genai_mod.Client = lambda **_kw: fake_client  # type: ignore[assignment]
    try:
        with pytest.raises(LLMQuotaError) as exc_info:
            generate_json("sys", "user", DraftPost, provider="gemini",
                          max_retries=2, sleep_fn=_noop_sleep)
    finally:
        _genai_mod.Client = original_client  # type: ignore[assignment]

    # must not leak the fake key value in the error message
    assert "fake-key" not in str(exc_info.value)
    assert "mock" in str(exc_info.value).lower()


# ── gemini uses response_json_schema, not response_schema ────────────────────

def test_gemini_uses_response_json_schema(monkeypatch: pytest.MonkeyPatch) -> None:
    """GenerateContentConfig must receive response_json_schema (a dict) and
    must NOT receive response_schema, for both DraftPost and CalendarPlan."""
    captured: list[dict] = []

    def fake_generate(*_args, **_kwargs):
        # capture the config kwarg passed to generate_content
        config = _kwargs.get("config") or (_args[2] if len(_args) > 2 else None)
        captured.append({
            "has_response_json_schema": hasattr(config, "response_json_schema"),
            "response_json_schema":     getattr(config, "response_json_schema", None),
            "has_response_schema":      hasattr(config, "response_schema"),
            "response_schema":          getattr(config, "response_schema", None),
        })
        raise Exception("429 quota")  # force exit after first capture

    fake_client = MagicMock()
    fake_client.models.generate_content.side_effect = fake_generate

    monkeypatch.setenv("GEMINI_API_KEY", "fake-key")
    monkeypatch.setenv("OPENROUTER_API_KEY", "")

    import google.genai as _genai_mod
    original_client = _genai_mod.Client
    _genai_mod.Client = lambda **_kw: fake_client  # type: ignore[assignment]
    try:
        for schema in (DraftPost, CalendarPlan):
            captured.clear()
            with pytest.raises((LLMQuotaError, LLMError)):
                generate_json("sys", "user", schema, provider="gemini",
                              max_retries=1, sleep_fn=_noop_sleep)

            assert captured, "generate_content was never called"
            info = captured[0]

            # response_json_schema must be the plain dict from model_json_schema()
            assert info["has_response_json_schema"], \
                f"{schema.__name__}: response_json_schema not set on config"
            assert info["response_json_schema"] == schema.model_json_schema(), \
                f"{schema.__name__}: response_json_schema value mismatch"

            # response_schema must NOT be set (or be None/falsy)
            assert not info["response_schema"], \
                f"{schema.__name__}: response_schema must not be passed to Gemini"

            # CalendarPlan schema must contain $defs (nested model) — proves we
            # are sending the full JSON Schema dict, not a stripped proto object
            if schema is CalendarPlan:
                assert "$defs" in info["response_json_schema"], \
                    "CalendarPlan JSON Schema must contain $defs for CalendarSlot"
    finally:
        _genai_mod.Client = original_client  # type: ignore[assignment]



def test_gemini_generate_word_raises_llm_error_not_quota(monkeypatch: pytest.MonkeyPatch) -> None:
    """An error message containing 'generate' must NOT be treated as a quota error."""
    call_count = 0

    def raises_generate_error(*_a, **_kw):
        nonlocal call_count
        call_count += 1
        raise Exception("Failed to generate content: internal model error")

    fake_client = MagicMock()
    fake_client.models.generate_content.side_effect = raises_generate_error

    monkeypatch.setenv("GEMINI_API_KEY", "fake-key")
    monkeypatch.setenv("OPENROUTER_API_KEY", "")

    import google.genai as _genai_mod
    original_client = _genai_mod.Client
    _genai_mod.Client = lambda **_kw: fake_client  # type: ignore[assignment]
    try:
        with pytest.raises(LLMError) as exc_info:
            generate_json("sys", "user", DraftPost, provider="gemini",
                          max_retries=3, sleep_fn=_noop_sleep)
    finally:
        _genai_mod.Client = original_client  # type: ignore[assignment]

    assert not isinstance(exc_info.value, LLMQuotaError), "must not be LLMQuotaError"
    assert call_count == 1, "must not retry on non-quota errors"


# ── gemini None response.text → LLMValidationError ───────────────────────────

def test_gemini_none_response_text_raises_validation_error(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_resp = MagicMock()
    fake_resp.text = None

    fake_client = MagicMock()
    fake_client.models.generate_content.return_value = fake_resp

    monkeypatch.setenv("GEMINI_API_KEY", "fake-key")
    monkeypatch.setenv("OPENROUTER_API_KEY", "")

    import google.genai as _genai_mod
    original_client = _genai_mod.Client
    _genai_mod.Client = lambda **_kw: fake_client  # type: ignore[assignment]
    try:
        with pytest.raises(LLMValidationError, match="empty response"):
            generate_json("sys", "user", DraftPost, provider="gemini",
                          max_retries=1, sleep_fn=_noop_sleep)
    finally:
        _genai_mod.Client = original_client  # type: ignore[assignment]


# ── openrouter missing content field → LLMValidationError ────────────────────

def test_openrouter_missing_content_raises_validation_error(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_resp = MagicMock()
    fake_resp.status_code = 200
    fake_resp.json.return_value = {"choices": [{}]}   # no "message" key
    fake_resp.raise_for_status = MagicMock()

    monkeypatch.setenv("OPENROUTER_API_KEY", "fake-or-key")

    with patch("httpx.post", return_value=fake_resp):
        with pytest.raises(LLMValidationError, match="choices"):
            generate_json("sys", "user", DraftPost, provider="openrouter",
                          max_retries=1, sleep_fn=_noop_sleep)


# ── _cfg() strips whitespace / blank env vars fall back to defaults ───────────

def test_cfg_blank_env_vars_use_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    from adapters.llm import _cfg
    monkeypatch.setenv("LLM_PROVIDER", "   ")
    monkeypatch.setenv("GEMINI_MODEL", "")
    monkeypatch.setenv("OPENROUTER_API_KEY", "  ")
    cfg = _cfg()
    assert cfg["provider"] == "gemini"
    assert cfg["gemini_model"] == "gemini-3.5-flash-lite"
    assert cfg["openrouter_key"] == ""   # blank stays blank (no default for keys)



def test_gemini_quota_falls_back_to_openrouter(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_PROVIDER", "gemini")
    monkeypatch.setenv("GEMINI_API_KEY", "fake-gemini-key")
    monkeypatch.setenv("OPENROUTER_API_KEY", "fake-or-key")

    good_json = json.dumps({
        "caption": "Spice it up!",
        "hashtags": ["#adrak"],
        "creative_brief": "Close-up of ginger pieces next to the refill pack.",
    })

    # Gemini always 429s
    def always_429(*_a, **_kw):
        raise Exception("429 quota")

    fake_gemini_client = MagicMock()
    fake_gemini_client.models.generate_content.side_effect = always_429

    # OpenRouter returns a good response
    fake_or_response = MagicMock()
    fake_or_response.status_code = 200
    fake_or_response.json.return_value = {
        "choices": [{"message": {"content": good_json}}]
    }
    fake_or_response.raise_for_status = MagicMock()

    import google.genai as _genai_mod
    original_client = _genai_mod.Client
    _genai_mod.Client = lambda **_kw: fake_gemini_client  # type: ignore[assignment]
    try:
        with patch("httpx.post", return_value=fake_or_response):
            draft = generate_json("sys", "user", DraftPost, provider="gemini",
                                  max_retries=2, sleep_fn=_noop_sleep)
    finally:
        _genai_mod.Client = original_client  # type: ignore[assignment]

    assert isinstance(draft, DraftPost)
    assert draft.caption == "Spice it up!"
