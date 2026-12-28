from __future__ import annotations

import json
import os
import sqlite3
from typing import Any

from core.schemas import (
    AuditEvent, BrandProfile, Campaign, ContentItem,
    EngagementItem, MetricSnapshot, _now_utc,
)

# ── connection ────────────────────────────────────────────────────────────────

def _connect(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def _db(db_path: str | None) -> str:
    return db_path or os.environ.get("DB_PATH", "app.db")


# ── schema ────────────────────────────────────────────────────────────────────

_DDL = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS brand_profiles (
    id TEXT PRIMARY KEY,
    business_name TEXT NOT NULL,
    description TEXT NOT NULL,
    audience TEXT NOT NULL,
    products_services_json TEXT NOT NULL,
    tone TEXT NOT NULL,
    language TEXT NOT NULL DEFAULT 'en',
    prohibited_claims_json TEXT NOT NULL,
    connected_platform TEXT NOT NULL DEFAULT 'facebook_page',
    fb_page_id TEXT,
    fb_page_name TEXT,
    token_env_key TEXT DEFAULT 'FB_PAGE_ACCESS_TOKEN',
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS campaigns (
    id TEXT PRIMARY KEY,
    brand_id TEXT NOT NULL REFERENCES brand_profiles(id),
    name TEXT NOT NULL,
    objective TEXT NOT NULL CHECK (objective IN ('awareness','lead_gen','product_education','event_promotion')),
    audience TEXT NOT NULL,
    start_date TEXT NOT NULL,
    end_date TEXT NOT NULL,
    themes_json TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('draft','active','completed')),
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS content_items (
    id TEXT PRIMARY KEY,
    campaign_id TEXT NOT NULL REFERENCES campaigns(id),
    brand_id TEXT NOT NULL REFERENCES brand_profiles(id),
    platform TEXT NOT NULL DEFAULT 'facebook_page',
    post_format TEXT NOT NULL CHECK (post_format IN ('text','photo','reel','video')),
    theme TEXT NOT NULL,
    caption TEXT NOT NULL,
    hashtags_json TEXT NOT NULL,
    creative_brief TEXT NOT NULL,
    asset_ref TEXT,
    licensing_confirmed INTEGER NOT NULL DEFAULT 0,
    scheduled_at TEXT,
    status TEXT NOT NULL CHECK (status IN ('draft','approved','rejected','scheduled','published','exported','failed')),
    checklist_passed INTEGER NOT NULL DEFAULT 0,
    checklist_violations_json TEXT NOT NULL DEFAULT '[]',
    approval_by TEXT,
    approval_at TEXT,
    rejection_reason TEXT,
    idempotency_key TEXT UNIQUE NOT NULL,
    fb_composite_post_id TEXT,
    api_version TEXT NOT NULL DEFAULT 'v27.0',
    last_error TEXT,
    retry_count INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS engagement_items (
    id TEXT PRIMARY KEY,
    content_item_id TEXT REFERENCES content_items(id),
    fb_composite_post_id TEXT,
    platform_comment_id TEXT UNIQUE,
    comment_text TEXT NOT NULL,
    classification TEXT CHECK (classification IN ('praise','question','buying_intent','complaint','spam','risk')),
    priority TEXT CHECK (priority IN ('low','medium','high')),
    suggested_reply TEXT,
    reply_status TEXT NOT NULL DEFAULT 'pending_approval'
        CHECK (reply_status IN ('pending_approval','approved','rejected','sent','exported')),
    approved_by TEXT,
    data_source TEXT NOT NULL CHECK (data_source IN ('official_api','sample_demo')),
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS metric_snapshots (
    id TEXT PRIMARY KEY,
    content_item_id TEXT REFERENCES content_items(id),
    fb_composite_post_id TEXT NOT NULL,
    metric_name TEXT NOT NULL,
    metric_value REAL NOT NULL,
    api_version TEXT NOT NULL DEFAULT 'v27.0',
    data_source TEXT NOT NULL CHECK (data_source IN ('official_api','synthetic_demo')),
    captured_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS audit_events (
    id TEXT PRIMARY KEY,
    actor TEXT NOT NULL,
    action TEXT NOT NULL,
    object_type TEXT NOT NULL,
    object_id TEXT NOT NULL,
    result TEXT NOT NULL CHECK (result IN ('ok','blocked','failed')),
    details_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);

CREATE TRIGGER IF NOT EXISTS audit_events_no_update
BEFORE UPDATE ON audit_events
BEGIN
    SELECT RAISE(ABORT, 'audit_events is append-only');
END;

CREATE TRIGGER IF NOT EXISTS audit_events_no_delete
BEFORE DELETE ON audit_events
BEGIN
    SELECT RAISE(ABORT, 'audit_events is append-only');
END;
"""


def init_db(db_path: str | None = None) -> None:
    conn = _connect(_db(db_path))
    try:
        conn.executescript(_DDL)
        conn.commit()
    finally:
        conn.close()


# ── brand_profiles ────────────────────────────────────────────────────────────

def save_brand(brand: BrandProfile, db_path: str | None = None) -> None:
    conn = _connect(_db(db_path))
    try:
        conn.execute(
            """
            INSERT INTO brand_profiles
                (id, business_name, description, audience, products_services_json,
                 tone, language, prohibited_claims_json, connected_platform,
                 fb_page_id, fb_page_name, token_env_key, updated_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(id) DO UPDATE SET
                business_name        = excluded.business_name,
                description          = excluded.description,
                audience             = excluded.audience,
                products_services_json = excluded.products_services_json,
                tone                 = excluded.tone,
                language             = excluded.language,
                prohibited_claims_json = excluded.prohibited_claims_json,
                connected_platform   = excluded.connected_platform,
                fb_page_id           = excluded.fb_page_id,
                fb_page_name         = excluded.fb_page_name,
                token_env_key        = excluded.token_env_key,
                updated_at           = excluded.updated_at
            """,
            (
                brand.id, brand.business_name, brand.description, brand.audience,
                json.dumps([p.model_dump() for p in brand.products_services]),
                brand.tone, brand.language,
                json.dumps(brand.prohibited_claims),
                brand.connected_platform, brand.fb_page_id, brand.fb_page_name,
                brand.token_env_key, brand.updated_at,
            ),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def get_brand(brand_id: str, db_path: str | None = None) -> BrandProfile | None:
    conn = _connect(_db(db_path))
    try:
        row = conn.execute(
            "SELECT * FROM brand_profiles WHERE id = ?", (brand_id,)
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        return None
    d = dict(row)
    d["products_services"] = json.loads(d.pop("products_services_json"))
    d["prohibited_claims"] = json.loads(d.pop("prohibited_claims_json"))
    return BrandProfile.model_validate(d)


# ── campaigns ─────────────────────────────────────────────────────────────────

def create_campaign(campaign: Campaign, db_path: str | None = None) -> None:
    conn = _connect(_db(db_path))
    try:
        conn.execute(
            """
            INSERT INTO campaigns
                (id, brand_id, name, objective, audience, start_date, end_date,
                 themes_json, status, created_at)
            VALUES (?,?,?,?,?,?,?,?,?,?)
            """,
            (
                campaign.id, campaign.brand_id, campaign.name, campaign.objective,
                campaign.audience, campaign.start_date, campaign.end_date,
                json.dumps(campaign.themes), campaign.status, campaign.created_at,
            ),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def list_campaigns(brand_id: str, db_path: str | None = None) -> list[Campaign]:
    conn = _connect(_db(db_path))
    try:
        rows = conn.execute(
            "SELECT * FROM campaigns WHERE brand_id = ? ORDER BY created_at", (brand_id,)
        ).fetchall()
    finally:
        conn.close()
    result = []
    for row in rows:
        d = dict(row)
        d["themes"] = json.loads(d.pop("themes_json"))
        result.append(Campaign.model_validate(d))
    return result


# ── content_items ─────────────────────────────────────────────────────────────

def save_content_items(items: list[ContentItem], db_path: str | None = None) -> None:
    conn = _connect(_db(db_path))
    try:
        conn.executemany(
            """
            INSERT INTO content_items
                (id, campaign_id, brand_id, platform, post_format, theme, caption,
                 hashtags_json, creative_brief, asset_ref, licensing_confirmed,
                 scheduled_at, status, checklist_passed, checklist_violations_json,
                 approval_by, approval_at, rejection_reason, idempotency_key,
                 fb_composite_post_id, api_version, last_error, retry_count,
                 created_at, updated_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            [_content_to_row(i) for i in items],
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _content_to_row(i: ContentItem) -> tuple:
    return (
        i.id, i.campaign_id, i.brand_id, i.platform, i.post_format, i.theme,
        i.caption, json.dumps(i.hashtags), i.creative_brief, i.asset_ref,
        int(i.licensing_confirmed), i.scheduled_at, i.status,
        int(i.checklist_passed), json.dumps(i.checklist_violations),
        i.approval_by, i.approval_at, i.rejection_reason, i.idempotency_key,
        i.fb_composite_post_id, i.api_version, i.last_error, i.retry_count,
        i.created_at, i.updated_at,
    )


_CONTENT_MUTABLE = {
    "platform", "post_format", "theme", "caption", "hashtags", "creative_brief",
    "asset_ref", "licensing_confirmed", "scheduled_at", "status", "checklist_passed",
    "checklist_violations", "approval_by", "approval_at", "rejection_reason",
    "fb_composite_post_id", "api_version", "last_error", "retry_count",
}

# DB column name for fields stored as JSON
_JSON_FIELDS = {"hashtags": "hashtags_json", "checklist_violations": "checklist_violations_json"}


def update_content(item_id: str, changes: dict[str, Any], db_path: str | None = None) -> ContentItem:
    unknown = set(changes) - _CONTENT_MUTABLE
    if unknown:
        raise ValueError(f"Unknown or immutable fields: {unknown}")

    conn = _connect(_db(db_path))
    try:
        row = conn.execute("SELECT * FROM content_items WHERE id = ?", (item_id,)).fetchone()
        if row is None:
            raise KeyError(f"ContentItem {item_id!r} not found")

        current = _row_to_content_dict(dict(row))
        current.update(changes)
        current["updated_at"] = _now_utc()

        validated = ContentItem.model_validate(current)

        set_clauses = []
        params: list[Any] = []
        for field, col in _JSON_FIELDS.items():
            if field in changes:
                set_clauses.append(f"{col} = ?")
                params.append(json.dumps(getattr(validated, field)))
        for field in _CONTENT_MUTABLE - set(_JSON_FIELDS):
            if field in changes or field == "updated_at":
                col = field
                val = getattr(validated, field)
                if isinstance(val, bool):
                    val = int(val)
                set_clauses.append(f"{col} = ?")
                params.append(val)
        # always write updated_at
        if "updated_at = ?" not in set_clauses:
            set_clauses.append("updated_at = ?")
            params.append(validated.updated_at)

        params.append(item_id)
        conn.execute(
            f"UPDATE content_items SET {', '.join(set_clauses)} WHERE id = ?", params
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    return validated


def _row_to_content_dict(d: dict) -> dict:
    d["hashtags"] = json.loads(d.pop("hashtags_json"))
    d["checklist_violations"] = json.loads(d.pop("checklist_violations_json"))
    return d


def list_content_items(campaign_id: str, db_path: str | None = None) -> list[ContentItem]:
    conn = _connect(_db(db_path))
    try:
        rows = conn.execute(
            "SELECT * FROM content_items WHERE campaign_id = ? ORDER BY created_at",
            (campaign_id,),
        ).fetchall()
    finally:
        conn.close()
    return [ContentItem.model_validate(_row_to_content_dict(dict(r))) for r in rows]


# ── engagement_items ──────────────────────────────────────────────────────────

def upsert_engagement(item: EngagementItem, db_path: str | None = None) -> None:
    conn = _connect(_db(db_path))
    try:
        conn.execute(
            """
            INSERT INTO engagement_items
                (id, content_item_id, fb_composite_post_id, platform_comment_id,
                 comment_text, classification, priority, suggested_reply,
                 reply_status, approved_by, data_source, created_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(platform_comment_id) DO UPDATE SET
                classification   = excluded.classification,
                priority         = excluded.priority,
                suggested_reply  = excluded.suggested_reply,
                reply_status     = excluded.reply_status,
                approved_by      = excluded.approved_by
            """,
            (
                item.id, item.content_item_id, item.fb_composite_post_id,
                item.platform_comment_id, item.comment_text, item.classification,
                item.priority, item.suggested_reply, item.reply_status,
                item.approved_by, item.data_source, item.created_at,
            ),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def list_engagement(
    fb_composite_post_id: str | None = None,
    db_path: str | None = None,
) -> list[EngagementItem]:
    conn = _connect(_db(db_path))
    try:
        if fb_composite_post_id:
            rows = conn.execute(
                "SELECT * FROM engagement_items WHERE fb_composite_post_id = ? ORDER BY created_at",
                (fb_composite_post_id,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM engagement_items ORDER BY created_at"
            ).fetchall()
    finally:
        conn.close()
    return [EngagementItem.model_validate(dict(r)) for r in rows]


# ── metric_snapshots ──────────────────────────────────────────────────────────

def save_metrics(snapshots: list[MetricSnapshot], db_path: str | None = None) -> None:
    conn = _connect(_db(db_path))
    try:
        conn.executemany(
            """
            INSERT INTO metric_snapshots
                (id, content_item_id, fb_composite_post_id, metric_name,
                 metric_value, api_version, data_source, captured_at)
            VALUES (?,?,?,?,?,?,?,?)
            """,
            [
                (s.id, s.content_item_id, s.fb_composite_post_id, s.metric_name,
                 s.metric_value, s.api_version, s.data_source, s.captured_at)
                for s in snapshots
            ],
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def query_metrics(
    fb_composite_post_id: str | None = None,
    db_path: str | None = None,
) -> list[MetricSnapshot]:
    conn = _connect(_db(db_path))
    try:
        if fb_composite_post_id:
            rows = conn.execute(
                "SELECT * FROM metric_snapshots WHERE fb_composite_post_id = ? ORDER BY captured_at",
                (fb_composite_post_id,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM metric_snapshots ORDER BY captured_at"
            ).fetchall()
    finally:
        conn.close()
    return [MetricSnapshot.model_validate(dict(r)) for r in rows]


# ── audit_events ──────────────────────────────────────────────────────────────

def log_audit(event: AuditEvent, db_path: str | None = None) -> None:
    conn = _connect(_db(db_path))
    try:
        conn.execute(
            """
            INSERT INTO audit_events
                (id, actor, action, object_type, object_id, result, details_json, created_at)
            VALUES (?,?,?,?,?,?,?,?)
            """,
            (
                event.id, event.actor, event.action, event.object_type,
                event.object_id, event.result,
                json.dumps(event.details), event.created_at,
            ),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def list_audit(db_path: str | None = None) -> list[AuditEvent]:
    conn = _connect(_db(db_path))
    try:
        rows = conn.execute(
            "SELECT * FROM audit_events ORDER BY created_at"
        ).fetchall()
    finally:
        conn.close()
    result = []
    for row in rows:
        d = dict(row)
        d["details"] = json.loads(d.pop("details_json"))
        result.append(AuditEvent.model_validate(d))
    return result
