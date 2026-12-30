from __future__ import annotations

import uuid
from pathlib import Path

from core.schemas import AuditEvent, BrandProfile, ContentItem, EngagementItem, _now_utc
from checks.rules import run_all_checks
from pipeline.generator import normalize_hashtags
from storage import store
from storage.store import _connect, _db, _row_to_content_dict


# ── exception ─────────────────────────────────────────────────────────────────

class WorkflowError(ValueError):
    """Raised when a state transition is blocked or invalid."""


# ── private fetch helpers (no raw SQL exposed to callers) ─────────────────────

def _get_content_item(item_id: str, db_path: str | None) -> ContentItem:
    """Fetch a single ContentItem by id; raise WorkflowError if not found."""
    conn = _connect(_db(db_path))
    try:
        row = conn.execute(
            "SELECT * FROM content_items WHERE id = ?", (item_id,)
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        raise WorkflowError(f"ContentItem '{item_id}' not found.")
    return ContentItem.model_validate(_row_to_content_dict(dict(row)))


def _get_engagement_item(engagement_id: str, db_path: str | None) -> EngagementItem:
    """Fetch a single EngagementItem by id; raise WorkflowError if not found."""
    conn = _connect(_db(db_path))
    try:
        row = conn.execute(
            "SELECT * FROM engagement_items WHERE id = ?", (engagement_id,)
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        raise WorkflowError(f"EngagementItem '{engagement_id}' not found.")
    return EngagementItem.model_validate(dict(row))


# ── audit helper ──────────────────────────────────────────────────────────────

def record_audit(
    entity_type: str,
    entity_id: str,
    action: str,
    *,
    actor: str = "human",
    result: str = "ok",
    details: dict | None = None,
    db_path: str | Path | None = None,
) -> AuditEvent:
    """
    Construct an AuditEvent and persist it via store.log_audit.
    result must be one of the AuditResult literals: 'ok', 'blocked', 'failed'.
    """
    event = AuditEvent(
        id=str(uuid.uuid4()),
        actor=actor,
        action=action,
        object_type=entity_type,
        object_id=entity_id,
        result=result,  # type: ignore[arg-type]
        details=details or {},
    )
    store.log_audit(event, db_path=str(db_path) if db_path is not None else None)
    return event


# ── content item transitions ──────────────────────────────────────────────────

def edit_draft(
    item_id: str,
    brand: BrandProfile,
    *,
    caption: str | None = None,
    hashtags: list[str] | None = None,
    creative_brief: str | None = None,
    licensing_confirmed: bool | None = None,
    actor: str = "human",
    db_path: str | Path | None = None,
) -> ContentItem:
    """
    Apply edits to a ContentItem, reset status to 'draft', re-run all checks,
    persist, and write an AuditEvent.
    """
    db_str = str(db_path) if db_path is not None else None
    item = _get_content_item(item_id, db_str)

    changes: dict = {
        "status": "draft",
        "rejection_reason": None,   # clear any prior rejection when re-opening
    }
    if caption is not None:
        changes["caption"] = caption
    if hashtags is not None:
        changes["hashtags"] = normalize_hashtags(hashtags)
    if creative_brief is not None:
        changes["creative_brief"] = creative_brief
    if licensing_confirmed is not None:
        changes["licensing_confirmed"] = licensing_confirmed

    # Apply changes to an in-memory copy to run checks against the new state
    updated = item.model_copy(update=changes)
    passed, violations = run_all_checks(updated, brand)
    changes["checklist_passed"] = passed
    changes["checklist_violations"] = violations

    result_item = store.update_content(item_id, changes, db_path=db_str)

    record_audit(
        "content_item", item_id, "edit_draft",
        actor=actor,
        result="ok",
        details={"fields_changed": [k for k in changes if k not in ("status", "rejection_reason",
                                                                      "checklist_passed",
                                                                      "checklist_violations")],
                 "checklist_passed": passed},
        db_path=db_path,
    )
    return result_item


def approve_item(
    item_id: str,
    brand: BrandProfile,
    *,
    actor: str = "human",
    db_path: str | Path | None = None,
) -> ContentItem:
    """
    Re-run checks fresh, block approval if any fail (audit + raise WorkflowError),
    otherwise set status='approved' and audit.
    """
    db_str = str(db_path) if db_path is not None else None
    item = _get_content_item(item_id, db_str)

    passed, violations = run_all_checks(item, brand)

    # Always persist the fresh checklist result
    store.update_content(
        item_id,
        {"checklist_passed": passed, "checklist_violations": violations},
        db_path=db_str,
    )

    if not passed:
        record_audit(
            "content_item", item_id, "approve_item",
            actor=actor,
            result="blocked",
            details={"violations": violations},
            db_path=db_path,
        )
        raise WorkflowError(
            f"Approval blocked — checklist failed with {len(violations)} violation(s): "
            + "; ".join(violations)
        )

    result_item = store.update_content(
        item_id,
        {
            "status": "approved",
            "approval_by": actor,
            "approval_at": _now_utc(),
        },
        db_path=db_str,
    )
    record_audit(
        "content_item", item_id, "approve_item",
        actor=actor,
        result="ok",
        details={},
        db_path=db_path,
    )
    return result_item


def reject_item(
    item_id: str,
    reason: str,
    *,
    actor: str = "human",
    db_path: str | Path | None = None,
) -> ContentItem:
    """
    Set status='rejected' with a mandatory non-empty reason, persist, and audit.
    """
    if not reason.strip():
        raise WorkflowError("Rejection reason must not be empty.")

    db_str = str(db_path) if db_path is not None else None
    _get_content_item(item_id, db_str)  # existence check

    result_item = store.update_content(
        item_id,
        {"status": "rejected", "rejection_reason": reason},
        db_path=db_str,
    )
    record_audit(
        "content_item", item_id, "reject_item",
        actor=actor,
        result="ok",
        details={"reason": reason},
        db_path=db_path,
    )
    return result_item


# ── engagement reply transitions ──────────────────────────────────────────────

def approve_reply(
    engagement_id: str,
    *,
    edited_reply: str | None = None,
    approve: bool = True,
    reason: str | None = None,
    actor: str = "human",
    db_path: str | Path | None = None,
) -> EngagementItem:
    """
    Approve or reject a pending engagement reply.
    Never auto-sends; only updates reply_status and optionally the reply text.
    Requires a non-empty reason when rejecting.
    """
    db_str = str(db_path) if db_path is not None else None
    item = _get_engagement_item(engagement_id, db_str)

    if not approve:
        if not (reason and reason.strip()):
            raise WorkflowError("A non-empty reason is required when rejecting a reply.")
        new_status = "rejected"
    else:
        new_status = "approved"

    updated = item.model_copy(update={
        "reply_status": new_status,
        "approved_by": actor,
        **({"suggested_reply": edited_reply} if edited_reply is not None else {}),
    })

    store.upsert_engagement(updated, db_path=db_str)

    record_audit(
        "engagement_item", engagement_id,
        "approve_reply" if approve else "reject_reply",
        actor=actor,
        result="ok",
        details={
            "reply_status": new_status,
            **({"reason": reason} if reason else {}),
            **({"reply_edited": True} if edited_reply is not None else {}),
        },
        db_path=db_path,
    )
    return updated



