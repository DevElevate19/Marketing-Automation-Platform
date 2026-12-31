from __future__ import annotations

import os
import time
from datetime import datetime, timezone
from pathlib import Path

from core.schemas import BrandProfile, ContentItem
from checks.rules import run_all_checks
from checks.workflow import record_audit
from publishing.facebook import (
    FacebookAPIError, TokenExpiredError,
    export_bundle, publish_live_v27,
)
from storage import store
from storage.store import _connect, _db, _row_to_content_dict

# ── exception ─────────────────────────────────────────────────────────────────

class PublishBlockedError(ValueError):
    """Raised when a publish or export transition is blocked."""


# ── timestamp helpers ─────────────────────────────────────────────────────────

def parse_utc_timestamp(value: str) -> int:
    """
    Parse an ISO-8601 string (with or without Z / offset) into a UTC Unix
    integer timestamp.  Naive datetimes are assumed UTC.
    Raises PublishBlockedError on malformed input.
    """
    s = value.strip().replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(s)
    except ValueError as exc:
        raise PublishBlockedError(
            f"Cannot parse scheduled_at as ISO-8601: {value!r} — {exc}"
        ) from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp())


# ── scheduling window ─────────────────────────────────────────────────────────

_MIN_LEAD_SECS = 600           # 10 minutes
_MAX_LEAD_SECS_DEFAULT = 30 * 24 * 3600   # 30 days
_MAX_LEAD_SECS_REEL = 29 * 24 * 3600      # 29 days (Reels cap)


def validate_schedule_window(
    scheduled_at: str,
    post_format: str = "text",
    *,
    now: datetime | None = None,
) -> int:
    """
    Validate that scheduled_at falls within Meta's allowed future window.
    Returns the validated integer UTC Unix timestamp.
    Raises PublishBlockedError if outside the window.
    """
    if scheduled_at is None:
        raise PublishBlockedError("scheduled_at is required for window validation.")

    ts = parse_utc_timestamp(scheduled_at)
    ref = now if now is not None else datetime.now(timezone.utc)
    now_ts = int(ref.timestamp())

    lead = ts - now_ts
    max_lead = _MAX_LEAD_SECS_REEL if post_format == "reel" else _MAX_LEAD_SECS_DEFAULT

    if lead < _MIN_LEAD_SECS:
        raise PublishBlockedError(
            f"scheduled_at is only {lead}s ahead (minimum {_MIN_LEAD_SECS}s / 10 minutes). "
            f"Push the schedule forward."
        )
    if lead > max_lead:
        days = max_lead // 86400
        raise PublishBlockedError(
            f"scheduled_at is {lead}s ahead (maximum {max_lead}s / {days} days for "
            f"post_format={post_format!r}). Move the schedule closer."
        )
    return ts


# ── idempotency guard ─────────────────────────────────────────────────────────

_SENT_STATUSES = {"exported", "scheduled", "published"}


def check_idempotency(item: ContentItem, all_items: list[ContentItem]) -> None:
    """
    Raise PublishBlockedError if the item itself is already in a sent state,
    or if another item shares its idempotency_key and is in a sent state.
    """
    if item.status in _SENT_STATUSES:
        raise PublishBlockedError(
            f"Item {item.id!r} is already in status={item.status!r}. "
            "Duplicate publish prevented by idempotency guard."
        )
    for other in all_items:
        if other.id == item.id:
            continue
        if other.idempotency_key == item.idempotency_key and other.status in _SENT_STATUSES:
            raise PublishBlockedError(
                f"Duplicate idempotency_key {item.idempotency_key!r} already "
                f"sent (item {other.id!r}, status={other.status!r})."
            )


# ── publishability gate ───────────────────────────────────────────────────────

def ensure_publishable(
    item: ContentItem,
    brand: BrandProfile,
    all_items: list[ContentItem],
    *,
    now: datetime | None = None,
    enforce_window: bool = True,
) -> int | None:
    """
    Run all four publish gates in order:
      1. status must be 'approved'
      2. run_all_checks fresh (never trust stored checklist_passed)
      3. idempotency guard
      4. scheduling window (when enforce_window=True)

    Returns the validated UTC Unix timestamp (int) or None when enforce_window=False.
    Raises PublishBlockedError on any failure.
    """
    # Gate 1 — status
    if item.status != "approved":
        raise PublishBlockedError(
            f"Item {item.id!r} has status={item.status!r}. "
            "Only 'approved' items may be published or exported."
        )

    # Gate 2 — fresh rule checks
    passed, violations = run_all_checks(item, brand)
    if not passed:
        raise PublishBlockedError(
            f"Item {item.id!r} failed content checks: " + "; ".join(violations)
        )

    # Gate 3 — idempotency
    check_idempotency(item, all_items)

    # Gate 4 — scheduling window
    if enforce_window:
        if not item.scheduled_at:
            raise PublishBlockedError(
                f"Item {item.id!r} has no scheduled_at. "
                "Set a future UTC timestamp before publishing."
            )
        return validate_schedule_window(item.scheduled_at, item.post_format, now=now)

    return None


# ── private item loader (no raw SQL in callers) ───────────────────────────────

def _load_item(item_id: str, db_path: str | None) -> ContentItem:
    """Fetch a ContentItem by id; raise PublishBlockedError if not found."""
    conn = _connect(_db(db_path))
    try:
        row = conn.execute(
            "SELECT * FROM content_items WHERE id = ?", (item_id,)
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        raise PublishBlockedError(f"ContentItem {item_id!r} not found.")
    return ContentItem.model_validate(_row_to_content_dict(dict(row)))


def _load_campaign_items(campaign_id: str, db_path: str | None) -> list[ContentItem]:
    """Return all ContentItems for a campaign (for idempotency cross-check)."""
    return store.list_content_items(campaign_id, db_path)


# ── main orchestrator ─────────────────────────────────────────────────────────

def schedule_or_publish(
    item_id: str,
    brand: BrandProfile,
    *,
    mode: str | None = None,
    export_dir: str | Path = "exports",
    now: datetime | None = None,
    enforce_window: bool = True,
    actor: str = "human",
    db_path: str | Path | None = None,
    http_post=None,
    sleep_fn=None,
) -> dict:
    """
    Orchestrate export or live publish for a single approved ContentItem.

    mode resolution: explicit argument → PUBLISH_MODE env var → 'export'
    Raises PublishBlockedError for any blocked transition (and logs 'blocked' audit).
    Raises FacebookAPIError for live API failures (and logs 'failed' audit).
    """
    resolved_mode = (mode or os.getenv("PUBLISH_MODE", "export")).lower()
    if resolved_mode not in ("export", "live"):
        raise PublishBlockedError(
            f"Unknown PUBLISH_MODE={resolved_mode!r}. Valid values: 'export', 'live'."
        )

    db_str = str(db_path) if db_path is not None else None
    _sleep = sleep_fn if sleep_fn is not None else time.sleep

    # Load item and all sibling items for idempotency check
    item = _load_item(item_id, db_str)
    all_items = _load_campaign_items(item.campaign_id, db_str)

    # Run all publish gates
    try:
        scheduled_unix = ensure_publishable(
            item, brand, all_items, now=now, enforce_window=enforce_window
        )
    except PublishBlockedError as exc:
        record_audit(
            "content_item", item_id, "schedule_or_publish",
            actor=actor,
            result="blocked",
            details={"reason": str(exc), "mode": resolved_mode},
            db_path=db_path,
        )
        raise

    # ── EXPORT mode ───────────────────────────────────────────────────────────
    if resolved_mode == "export":
        paths = export_bundle([item], out_dir=export_dir)
        store.update_content(item_id, {"status": "exported"}, db_path=db_str)
        record_audit(
            "content_item", item_id, "schedule_or_publish",
            actor=actor,
            result="ok",
            details={"mode": "export", **paths},
            db_path=db_path,
        )
        return {"mode": "export", "item_id": item_id, **paths}

    # ── LIVE mode ─────────────────────────────────────────────────────────────
    try:
        result = publish_live_v27(
            item,
            scheduled_unix,
            http_post=http_post,
            sleep_fn=_sleep,
        )
    except TokenExpiredError as exc:
        # Automatic fallback to export on code-190 token expiry
        paths = export_bundle([item], out_dir=export_dir)
        store.update_content(item_id, {"status": "exported"}, db_path=db_str)
        record_audit(
            "content_item", item_id, "schedule_or_publish",
            actor=actor,
            result="ok",
            details={
                "mode": "export_fallback",
                "fallback_reason": "FB_PAGE_ACCESS_TOKEN expired (error code 190). "
                                   "Automatically fell back to export.",
                **paths,
            },
            db_path=db_path,
        )
        return {
            "mode": "export_fallback",
            "item_id": item_id,
            "fallback_reason": "FB_PAGE_ACCESS_TOKEN expired (error code 190).",
            **paths,
        }

    except FacebookAPIError as exc:
        record_audit(
            "content_item", item_id, "schedule_or_publish",
            actor=actor,
            result="failed",
            details={"error": str(exc), "status_code": exc.status_code},
            db_path=db_path,
        )
        raise

    # ── live success ──────────────────────────────────────────────────────────
    new_status = "scheduled" if scheduled_unix else "published"
    status_changes: dict = {
        "status": new_status,
        "fb_composite_post_id": result.get("platform_post_id") or None,
    }
    store.update_content(item_id, status_changes, db_path=db_str)

    audit_details: dict = {"mode": "live", "platform_post_id": result.get("platform_post_id")}
    if result.get("usage_warning"):
        audit_details["usage_warning"] = result["usage_warning"]

    record_audit(
        "content_item", item_id, "schedule_or_publish",
        actor=actor,
        result="ok",
        details=audit_details,
        db_path=db_path,
    )
    return {"mode": "live", "item_id": item_id, **result}
