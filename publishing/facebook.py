from __future__ import annotations

import csv
import json
import os
import re
import time
from pathlib import Path
from typing import Mapping

import httpx

from core.schemas import ContentItem

# ── base URL ──────────────────────────────────────────────────────────────────

_BASE = "https://graph.facebook.com/v27.0"


# ── exceptions ────────────────────────────────────────────────────────────────

class FacebookAPIError(RuntimeError):
    """Non-2xx response or network failure from the Meta Graph API."""

    def __init__(self, message: str, *, status_code: int | None = None, error_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.error_code = error_code


class TokenExpiredError(FacebookAPIError):
    """Raised when Meta returns OAuth error code 190 (invalid/expired token)."""


# ── secret hygiene ────────────────────────────────────────────────────────────

def _redact_secret(text: str, token: str | None) -> str:
    """
    Replace the literal access token value and any access_token=... query
    parameter with [REDACTED] so secrets never appear in logs or errors.
    """
    if token:
        text = text.replace(token, "[REDACTED]")
    # Also scrub access_token= query-string fragments
    text = re.sub(r"access_token=[^&\s\"']+", "access_token=[REDACTED]", text)
    return text


# ── x-app-usage parser ────────────────────────────────────────────────────────

def parse_app_usage(headers: Mapping[str, str]) -> dict[str, int] | None:
    """
    Case-insensitively read the x-app-usage header and return integer metrics.
    Returns None if the header is absent or the JSON is malformed.
    """
    lower = {k.lower(): v for k, v in headers.items()}
    raw = lower.get("x-app-usage")
    if raw is None:
        return None
    try:
        parsed = json.loads(raw)
        return {k: int(v) for k, v in parsed.items()}
    except (json.JSONDecodeError, ValueError, TypeError):
        return None


# ── export bundle ─────────────────────────────────────────────────────────────

_EXPORT_COLS = [
    "id", "campaign_id", "post_format", "status", "scheduled_at",
    "caption", "hashtags", "creative_brief", "licensing_confirmed", "idempotency_key",
]


def export_bundle(
    items: list[ContentItem],
    *,
    out_dir: str | Path = "exports",
    bundle_name: str | None = None,
) -> dict[str, str]:
    """
    Write a UTF-8 JSON file and a UTF-8 CSV file for the given items.
    Returns {"json_path": ..., "csv_path": ...}.
    """
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)

    name = bundle_name or f"export_{int(time.time())}"
    json_path = out / f"{name}.json"
    csv_path = out / f"{name}.csv"

    rows: list[dict] = []
    for item in items:
        rows.append({
            "id": item.id,
            "campaign_id": item.campaign_id,
            "post_format": item.post_format,
            "status": item.status,
            "scheduled_at": item.scheduled_at or "",
            "caption": item.caption,
            "hashtags": item.hashtags,          # list in JSON
            "creative_brief": item.creative_brief,
            "licensing_confirmed": item.licensing_confirmed,
            "idempotency_key": item.idempotency_key,
        })

    json_path.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")

    with csv_path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=_EXPORT_COLS)
        writer.writeheader()
        for row in rows:
            csv_row = dict(row)
            csv_row["hashtags"] = " ".join(row["hashtags"])   # space-joined in CSV
            writer.writerow(csv_row)

    return {"json_path": str(json_path), "csv_path": str(csv_path)}


# ── live publish ──────────────────────────────────────────────────────────────

def publish_live_v27(
    item: ContentItem,
    scheduled_unix: int | None,
    *,
    page_id: str | None = None,
    access_token: str | None = None,
    timeout: float = 15.0,
    max_retries: int = 3,
    http_post=None,
    sleep_fn=time.sleep,
    usage_warn_pct: int = 75,
) -> dict:
    """
    Publish or schedule a ContentItem via Meta Graph API v27.0.

    Feed/text/photo/video formats → POST /{page_id}/feed
    Reel format → POST /{page_id}/video_reels
      (Full Reels binary upload is multi-step in production; this MVP models
       the v27.0 scheduling payload contract only — a video asset URL or
       upload session would be required for a real Reel publish.)

    Returns a dict with platform_post_id, endpoint, app_usage, usage_warning,
    raw_id — never containing the access token.
    """
    _http = http_post if http_post is not None else httpx.post

    pid = page_id or os.getenv("FB_PAGE_ID", "")
    tok = access_token or os.getenv("FB_PAGE_ACCESS_TOKEN", "")

    if not pid:
        raise FacebookAPIError("FB_PAGE_ID is not set. Add it to .env.")
    if not tok:
        raise FacebookAPIError("FB_PAGE_ACCESS_TOKEN is not set. Add it to .env.")

    message = item.caption
    if item.hashtags:
        message = message + "\n" + " ".join(item.hashtags)

    is_reel = item.post_format == "reel"
    if is_reel:
        endpoint = f"{_BASE}/{pid}/video_reels"
        payload: dict = {
            "access_token": tok,
            "video_state": "SCHEDULED",
        }
        if scheduled_unix is not None:
            payload["scheduled_publish_time"] = str(scheduled_unix)
    else:
        endpoint = f"{_BASE}/{pid}/feed"
        payload = {
            "access_token": tok,
            "message": message,
        }
        if scheduled_unix is not None:
            payload["published"] = "false"
            payload["scheduled_publish_time"] = str(scheduled_unix)

    delay = 2.0
    last_exc: Exception | None = None

    for attempt in range(1, max_retries + 1):
        try:
            resp = _http(endpoint, data=payload, timeout=timeout)
        except Exception as exc:
            raise FacebookAPIError(
                _redact_secret(f"Network error calling Meta API: {exc}", tok)
            ) from exc

        # ── token expired (code 190) — stop immediately, no retry ─────────
        if resp.status_code == 400:
            try:
                body = resp.json()
                err_code = body.get("error", {}).get("code")
            except Exception:
                err_code = None
            if err_code == 190:
                raise TokenExpiredError(
                    _redact_secret(
                        "FB_PAGE_ACCESS_TOKEN is invalid or expired (error code 190). "
                        "Generate a new non-expiring Page token and update .env, "
                        "or switch to PUBLISH_MODE=export.",
                        tok,
                    ),
                    status_code=400,
                    error_code=190,
                )

        # ── rate-limited — exponential backoff ────────────────────────────
        if resp.status_code == 429:
            if attempt < max_retries:
                sleep_fn(2 ** attempt)
                delay *= 2
                last_exc = FacebookAPIError(
                    _redact_secret(f"Meta API rate-limited (429) on attempt {attempt}.", tok),
                    status_code=429,
                )
                continue
            raise FacebookAPIError(
                _redact_secret(
                    f"Meta API rate-limited after {max_retries} attempts.", tok
                ),
                status_code=429,
            )

        # ── other non-2xx ─────────────────────────────────────────────────
        if not (200 <= resp.status_code < 300):
            try:
                detail = resp.text[:300]
            except Exception:
                detail = "(unreadable)"
            raise FacebookAPIError(
                _redact_secret(
                    f"Meta API returned HTTP {resp.status_code}: {detail}", tok
                ),
                status_code=resp.status_code,
            )

        # ── success ───────────────────────────────────────────────────────
        try:
            body = resp.json()
        except Exception as exc:
            raise FacebookAPIError(
                _redact_secret(f"Meta API returned non-JSON body: {exc}", tok)
            ) from exc

        raw_id = body.get("id", "")
        app_usage = parse_app_usage(dict(resp.headers))

        usage_warning: str | None = None
        if app_usage:
            max_pct = max(app_usage.values(), default=0)
            if max_pct >= usage_warn_pct:
                usage_warning = (
                    f"x-app-usage at {max_pct}% — approaching Meta rate limit. "
                    "Consider slowing publish cadence."
                )

        return {
            "platform_post_id": raw_id,
            "endpoint": _redact_secret(endpoint, tok),
            "app_usage": app_usage,
            "usage_warning": usage_warning,
            "raw_id": raw_id,
        }

    # unreachable — loop always returns or raises
    raise FacebookAPIError("publish_live_v27: retries exceeded.")  # pragma: no cover


# ── AI-generated disclosure (opt-in) ─────────────────────────────────────────

def set_ai_generated_disclosure(
    post_id: str,
    is_ai_generated: bool = True,
    *,
    access_token: str | None = None,
    http_post=None,
    timeout: float = 15.0,
) -> dict:
    """
    Optionally tag a post as AI-generated via the post-edit endpoint.
    Must be called explicitly — never invoked automatically by publish_live_v27.
    """
    _http = http_post if http_post is not None else httpx.post
    tok = access_token or os.getenv("FB_PAGE_ACCESS_TOKEN", "")

    if not tok:
        raise FacebookAPIError("FB_PAGE_ACCESS_TOKEN is not set.")

    url = f"{_BASE}/{post_id}"
    payload = {"access_token": tok, "is_ai_generated": str(is_ai_generated).lower()}

    try:
        resp = _http(url, data=payload, timeout=timeout)
    except Exception as exc:
        raise FacebookAPIError(
            _redact_secret(f"Network error setting AI disclosure: {exc}", tok)
        ) from exc

    if not (200 <= resp.status_code < 300):
        raise FacebookAPIError(
            _redact_secret(
                f"AI disclosure failed HTTP {resp.status_code}: {resp.text[:200]}", tok
            ),
            status_code=resp.status_code,
        )

    return _redact_secret(str(resp.json()), tok) and resp.json()
