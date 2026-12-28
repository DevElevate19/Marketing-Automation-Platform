from __future__ import annotations

import json
import sqlite3
import uuid
from pathlib import Path

import pytest

from core.schemas import AuditEvent, BrandProfile, EngagementItem
from storage.store import (
    get_brand,
    init_db,
    log_audit,
    save_brand,
    upsert_engagement,
)

DEMO_BRAND = Path(__file__).parent.parent / "data" / "demo" / "brand_profile.json"


@pytest.fixture()
def db(tmp_path: Path) -> str:
    path = str(tmp_path / "test.db")
    init_db(path)
    return path


# ── (a) brand round-trip ──────────────────────────────────────────────────────

def test_brand_roundtrip(db: str) -> None:
    raw = json.loads(DEMO_BRAND.read_text(encoding="utf-8"))
    brand = BrandProfile.model_validate(raw)
    save_brand(brand, db)

    loaded = get_brand(brand.id, db)
    assert loaded is not None
    assert loaded.business_name == brand.business_name
    assert [p.model_dump() for p in loaded.products_services] == [
        p.model_dump() for p in brand.products_services
    ]
    assert loaded.prohibited_claims == brand.prohibited_claims


# ── (b) idempotent upsert ─────────────────────────────────────────────────────

def test_upsert_engagement_idempotent(db: str) -> None:
    original_id = str(uuid.uuid4())
    item = EngagementItem(
        id=original_id,
        platform_comment_id="cmt_test_001",
        comment_text="Great chai!",
        data_source="sample_demo",
    )
    upsert_engagement(item, db)

    # second upsert with same platform_comment_id but updated suggested_reply
    item2 = EngagementItem(
        id=str(uuid.uuid4()),          # different id — must be ignored
        platform_comment_id="cmt_test_001",
        comment_text="Great chai!",
        suggested_reply="Thank you so much!",
        data_source="sample_demo",
    )
    upsert_engagement(item2, db)

    conn = sqlite3.connect(db)
    rows = conn.execute(
        "SELECT id, suggested_reply FROM engagement_items WHERE platform_comment_id = ?",
        ("cmt_test_001",),
    ).fetchall()
    conn.close()

    assert len(rows) == 1, "upsert must keep exactly 1 row"
    assert rows[0][0] == original_id, "original id must be preserved"
    assert rows[0][1] == "Thank you so much!", "mutable field must be updated"


# ── (c) audit_events append-only triggers ────────────────────────────────────

def test_audit_no_update(db: str) -> None:
    event = AuditEvent(
        id=str(uuid.uuid4()),
        actor="test",
        action="test_action",
        object_type="brand",
        object_id="brand_chai_01",
        result="ok",
    )
    log_audit(event, db)

    conn = sqlite3.connect(db)
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "UPDATE audit_events SET actor = 'hacker' WHERE id = ?", (event.id,)
        )
        conn.commit()
    conn.close()


def test_audit_no_delete(db: str) -> None:
    event = AuditEvent(
        id=str(uuid.uuid4()),
        actor="test",
        action="test_action",
        object_type="brand",
        object_id="brand_chai_01",
        result="ok",
    )
    log_audit(event, db)

    conn = sqlite3.connect(db)
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("DELETE FROM audit_events WHERE id = ?", (event.id,))
        conn.commit()
    conn.close()
