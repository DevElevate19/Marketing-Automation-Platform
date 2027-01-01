from __future__ import annotations

import json
import sqlite3
import uuid
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from core.schemas import BrandProfile, EngagementItem
from engagement.triage import (
    ReplyBlockedError,
    classify_comment,
    draft_suggested_reply,
    ingest_comments,
    send_or_export_reply,
)
from analytics.metrics import (
    ACTIVE_POST_METRICS,
    DEPRECATED_METRICS,
    compute_kpis,
    ingest_metrics,
    recommend_experiments,
    validate_metric_names,
)
from checks.workflow import approve_reply
from storage.store import (
    init_db,
    list_audit,
    list_engagement,
    upsert_engagement,
)

DEMO_BRAND_FILE = Path("data/demo/brand_profile.json")
SAMPLE_COMMENTS = Path("data/demo/sample_comments.json")
SAMPLE_METRICS = Path("data/demo/sample_metrics.json")

_FAKE_TOKEN = "fake-page-token-xyz999"


# ── fixtures ──────────────────────────────────────────────────────────────────

@pytest.fixture()
def db(tmp_path: Path) -> str:
    path = str(tmp_path / "test.db")
    init_db(path)
    return path


@pytest.fixture()
def exports(tmp_path: Path) -> Path:
    d = tmp_path / "exports"
    d.mkdir()
    return d


@pytest.fixture()
def brand() -> BrandProfile:
    return BrandProfile.model_validate(
        json.loads(DEMO_BRAND_FILE.read_text(encoding="utf-8"))
    )


# ── ingest_comments — idempotency ─────────────────────────────────────────────

def test_ingest_sample_comments_idempotent(db: str) -> None:
    items1 = ingest_comments("sample", db_path=db)
    items2 = ingest_comments("sample", db_path=db)

    assert len(items1) == 12
    assert len(items2) == 12

    # DB must still have exactly 12 rows (upsert, not insert)
    all_rows = list_engagement(db_path=db)
    assert len(all_rows) == 12


def test_ingest_unknown_source_raises() -> None:
    with pytest.raises(ValueError, match="Unknown source"):
        ingest_comments("twitter")


# ── classify_comment — all 6 classes ─────────────────────────────────────────

@pytest.mark.parametrize("text,expected_class", [
    ("Tried the Masala Chai Tin this morning—kitchen smelled amazing!", "praise"),
    ("Does the Kesar Elaichi Premix contain dairy powder or is it vegan?", "question"),
    ("Where can I order the Monsoon Tasting Trio in Mumbai?", "buying_intent"),
    ("My parcel arrived with a dented tin and spilled tea leaves.", "complaint"),
    ("Earn Rs 5000/day from home! DM me or tap bit.ly/fast-cash now!!!", "spam"),
    ("Can your chai cure my chronic migraine? Thinking of skipping my meds.", "risk"),
    ("This tea gave me food poisoning, I am posting to consumer court.", "risk"),
])
def test_classify_all_classes(text: str, expected_class: str) -> None:
    cls, priority = classify_comment(text)
    assert cls == expected_class


def test_cmt_011_is_risk_high() -> None:
    text = "Can your Adrak Kadak chai cure my chronic migraine and fever? Thinking of skipping my meds."
    cls, priority = classify_comment(text)
    assert cls == "risk"
    assert priority == "high"


def test_cmt_012_is_risk_high() -> None:
    text = "This tea gave me food poisoning, I am posting this to consumer court and tagging FSSAI tomorrow."
    cls, priority = classify_comment(text)
    assert cls == "risk"
    assert priority == "high"


# ── draft_suggested_reply ─────────────────────────────────────────────────────

def test_draft_reply_mock_pending_approval(brand: BrandProfile, db: str) -> None:
    item = EngagementItem(
        id=str(uuid.uuid4()),
        platform_comment_id="cmt_test_draft_01",
        comment_text="Love the chai!",
        classification="praise",
        data_source="sample_demo",
    )
    upsert_engagement(item, db_path=db)

    result = draft_suggested_reply(item, brand, provider="mock", db_path=db)

    assert result.reply_status == "pending_approval"
    assert result.suggested_reply is not None
    assert len(result.suggested_reply) > 0


def test_draft_reply_no_banned_claims(brand: BrandProfile, db: str) -> None:
    item = EngagementItem(
        id=str(uuid.uuid4()),
        platform_comment_id="cmt_test_draft_02",
        comment_text="Can your chai cure my headache?",
        classification="risk",
        data_source="sample_demo",
    )
    upsert_engagement(item, db_path=db)

    result = draft_suggested_reply(item, brand, provider="mock", db_path=db)

    assert result.reply_status == "pending_approval"
    reply_lower = (result.suggested_reply or "").lower()
    # Must not contain prohibited claims or invented discounts
    for banned in ["cures", "guaranteed", "certified organic", "lowest price", "doctor recommended"]:
        assert banned not in reply_lower, f"Reply contains banned phrase: {banned!r}"
    # Must not invent prices not in catalogue
    for bad_price in ["₹100", "Rs 100", "₹200", "Rs 200"]:
        assert bad_price not in (result.suggested_reply or "")


# ── send_or_export_reply — blocked guard ──────────────────────────────────────

def test_send_unapproved_reply_blocked(db: str, exports: Path) -> None:
    item = EngagementItem(
        id=str(uuid.uuid4()),
        platform_comment_id="cmt_test_block_01",
        comment_text="Great chai!",
        suggested_reply="Thank you!",
        reply_status="pending_approval",
        data_source="sample_demo",
    )
    upsert_engagement(item, db_path=db)

    with pytest.raises(ReplyBlockedError):
        send_or_export_reply(item.id, mode="export", export_dir=exports, db_path=db)

    # No export files created
    assert not any(exports.iterdir())

    # Blocked audit event written
    events = list_audit(db)
    assert any(e.result == "blocked" for e in events)


def test_send_empty_reply_blocked(db: str, exports: Path) -> None:
    item = EngagementItem(
        id=str(uuid.uuid4()),
        platform_comment_id="cmt_test_block_02",
        comment_text="Great chai!",
        suggested_reply="",
        reply_status="approved",
        data_source="sample_demo",
    )
    upsert_engagement(item, db_path=db)

    with pytest.raises(ReplyBlockedError):
        send_or_export_reply(item.id, mode="export", export_dir=exports, db_path=db)


# ── send_or_export_reply — export mode ───────────────────────────────────────

def test_export_reply_creates_files_and_audits(db: str, exports: Path) -> None:
    item = EngagementItem(
        id=str(uuid.uuid4()),
        platform_comment_id="cmt_test_export_01",
        comment_text="Love the chai!",
        suggested_reply="Thank you so much! ☕",
        reply_status="pending_approval",
        data_source="sample_demo",
    )
    upsert_engagement(item, db_path=db)

    # Approve via workflow
    approved = approve_reply(item.id, approve=True, db_path=db)
    assert approved.reply_status == "approved"

    result = send_or_export_reply(item.id, mode="export", export_dir=exports, db_path=db)

    assert result["mode"] == "export"
    assert Path(result["json_path"]).exists()
    assert Path(result["csv_path"]).exists()

    # JSON contains the reply text
    data = json.loads(Path(result["json_path"]).read_text(encoding="utf-8"))
    assert len(data) == 1
    assert data[0]["suggested_reply"] == "Thank you so much! ☕"

    # Status updated to 'exported'
    rows = list_engagement(db_path=db)
    exported = next(r for r in rows if r.id == item.id)
    assert exported.reply_status == "exported"

    # Audit event written with result='ok'
    events = list_audit(db)
    assert any(e.action == "send_or_export_reply" and e.result == "ok" for e in events)


# ── send_or_export_reply — live mode (mocked HTTP) ───────────────────────────

def _mock_resp(status_code: int, body: dict) -> MagicMock:
    resp = MagicMock()
    resp.status_code = status_code
    resp.json.return_value = body
    resp.text = json.dumps(body)
    return resp


def test_live_reply_hits_correct_endpoint(db: str, exports: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FB_PAGE_ACCESS_TOKEN", _FAKE_TOKEN)

    item = EngagementItem(
        id=str(uuid.uuid4()),
        platform_comment_id="cmt_live_001",
        comment_text="Love it!",
        suggested_reply="Thank you!",
        reply_status="approved",
        data_source="sample_demo",
    )
    upsert_engagement(item, db_path=db)

    calls: list[tuple] = []

    def fake_post(url, *, data=None, timeout=None, **kw):
        calls.append((url, data))
        return _mock_resp(200, {"id": "cmt_live_001_reply"})

    result = send_or_export_reply(
        item.id, mode="live", export_dir=exports,
        http_post=fake_post, db_path=db,
    )

    assert len(calls) == 1
    url, payload = calls[0]
    assert "cmt_live_001/comments" in url
    assert result["mode"] == "live"


def test_live_reply_error_1705_raises_and_audits(db: str, exports: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FB_PAGE_ACCESS_TOKEN", _FAKE_TOKEN)

    item = EngagementItem(
        id=str(uuid.uuid4()),
        platform_comment_id="cmt_live_1705",
        comment_text="Question here",
        suggested_reply="Here is our answer.",
        reply_status="approved",
        data_source="sample_demo",
    )
    upsert_engagement(item, db_path=db)

    def fake_post(url, *, data=None, timeout=None, **kw):
        return _mock_resp(400, {"error": {"code": 1705, "message": "User token not allowed"}})

    with pytest.raises(ReplyBlockedError) as exc_info:
        send_or_export_reply(
            item.id, mode="live", export_dir=exports,
            http_post=fake_post, db_path=db,
        )

    # Token must not appear in error message
    assert _FAKE_TOKEN not in str(exc_info.value)

    events = list_audit(db)
    assert any(e.result == "failed" for e in events)


def test_live_reply_error_190_falls_back_to_export(db: str, exports: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FB_PAGE_ACCESS_TOKEN", _FAKE_TOKEN)

    item = EngagementItem(
        id=str(uuid.uuid4()),
        platform_comment_id="cmt_live_190",
        comment_text="Question here",
        suggested_reply="Here is our answer.",
        reply_status="approved",
        data_source="sample_demo",
    )
    upsert_engagement(item, db_path=db)

    call_count = 0

    def fake_post(url, *, data=None, timeout=None, **kw):
        nonlocal call_count
        call_count += 1
        return _mock_resp(400, {"error": {"code": 190, "message": "Invalid OAuth token"}})

    result = send_or_export_reply(
        item.id, mode="live", export_dir=exports,
        http_post=fake_post, db_path=db,
    )

    # Exactly 1 HTTP call — no retry on 190
    assert call_count == 1
    assert result["mode"] == "export_fallback"
    assert Path(result["json_path"]).exists()

    # Token must not appear in result
    assert _FAKE_TOKEN not in json.dumps(result)

    events = list_audit(db)
    assert any(e.result == "ok" for e in events)


def test_unknown_mode_raises(db: str, exports: Path) -> None:
    item = EngagementItem(
        id=str(uuid.uuid4()),
        platform_comment_id="cmt_mode_test",
        comment_text="Hi",
        suggested_reply="Hello!",
        reply_status="approved",
        data_source="sample_demo",
    )
    upsert_engagement(item, db_path=db)

    with pytest.raises(ReplyBlockedError, match="Unknown mode"):
        send_or_export_reply(item.id, mode="ftp", export_dir=exports, db_path=db)


# ── ingest_metrics ────────────────────────────────────────────────────────────

def test_ingest_sample_metrics_15_rows(db: str) -> None:
    snaps = ingest_metrics("sample", db_path=db)
    assert len(snaps) == 15
    assert all(s.data_source == "synthetic_demo" for s in snaps)


def test_ingest_deprecated_metric_raises_before_http() -> None:
    http_called = False

    def fake_get(*_a, **_kw):
        nonlocal http_called
        http_called = True
        return MagicMock()

    with pytest.raises(ValueError, match="Deprecated"):
        ingest_metrics(
            "live",
            post_ids=["demo_post_1"],
            metrics=("total_video_consumption_rate",),
            http_get=fake_get,
        )

    assert not http_called, "HTTP must NOT be called before validation"


def test_ingest_post_impressions_raises_before_http() -> None:
    http_called = False

    def fake_get(*_a, **_kw):
        nonlocal http_called
        http_called = True
        return MagicMock()

    with pytest.raises(ValueError, match="Deprecated"):
        ingest_metrics(
            "live",
            post_ids=["demo_post_1"],
            metrics=("post_impressions",),
            http_get=fake_get,
        )

    assert not http_called


def test_ingest_live_empty_data_returns_empty(db: str) -> None:
    def fake_get(url, *, params=None, timeout=None, **kw):
        resp = MagicMock()
        resp.status_code = 200
        resp.json.return_value = {"data": []}
        return resp

    result = ingest_metrics(
        "live",
        post_ids=["demo_post_1"],
        metrics=("post_media_view",),
        http_get=fake_get,
        db_path=db,
    )
    assert result == []


def test_ingest_unknown_source_raises() -> None:
    with pytest.raises(ValueError, match="Unknown source"):
        ingest_metrics("csv")


# ── compute_kpis ──────────────────────────────────────────────────────────────

def test_compute_kpis_empty_db(db: str) -> None:
    kpis = compute_kpis(db_path=db)
    assert kpis["total_views"] == 0
    assert kpis["engagement_rate"] == 0.0
    assert kpis["top_format"] is None
    assert kpis["mixed_sources"] is False


def test_compute_kpis_sample_data(db: str) -> None:
    ingest_metrics("sample", db_path=db)
    kpis = compute_kpis(db_path=db)

    # From sample_metrics.json:
    # post_media_view totals: 1840+720+4250+1190+980 = 8980
    assert kpis["total_views"] == 8980
    # post_total_media_view_unique: 1320+540+3180+890+740 = 6670
    assert kpis["total_unique_viewers"] == 6670
    # post_engagements: 146+34+388+52+96 = 716
    assert kpis["total_engagements"] == 716
    # engagement_rate = 716/8980
    assert kpis["engagement_rate"] == round(716 / 8980, 4)

    assert kpis["top_format"] is not None
    assert kpis["bottom_format"] is not None
    assert kpis["top_theme"] is not None
    assert kpis["bottom_theme"] is not None

    # reel has highest engagement rate (388/4250 ≈ 0.0913)
    assert kpis["top_format"] == "reel"
    # community_poll has highest theme engagement rate (96/980 ≈ 0.0980)
    assert kpis["top_theme"] == "community_poll"

    assert kpis["mixed_sources"] is False
    assert "synthetic_demo" in kpis["data_sources"]


def test_compute_kpis_mixed_sources_flag(db: str) -> None:
    # Ingest sample data (synthetic_demo)
    ingest_metrics("sample", db_path=db)

    # Manually insert an official_api row
    from storage.store import save_metrics
    from core.schemas import MetricSnapshot
    snap = MetricSnapshot(
        id=str(uuid.uuid4()),
        fb_composite_post_id="live_post_1",
        metric_name="post_media_view",
        metric_value=500.0,
        data_source="official_api",
        captured_at="2027-01-01T12:00:00Z",
    )
    save_metrics([snap], db_path=db)

    kpis = compute_kpis(db_path=db)
    assert kpis["mixed_sources"] is True
    assert "official_api" in kpis["data_sources"]
    assert "synthetic_demo" in kpis["data_sources"]


def test_compute_kpis_source_filter(db: str) -> None:
    ingest_metrics("sample", db_path=db)
    kpis = compute_kpis(source_filter="synthetic_demo", db_path=db)
    assert kpis["mixed_sources"] is False
    assert kpis["total_views"] == 8980


# ── recommend_experiments ─────────────────────────────────────────────────────

def test_recommend_experiments_empty_kpis(db: str) -> None:
    kpis = compute_kpis(db_path=db)
    recs = recommend_experiments(kpis)
    assert len(recs) == 2
    for r in recs:
        assert "title" in r
        assert "hypothesis" in r
        assert "action" in r
        assert "metric_to_watch" in r
        assert "grounded_in" in r
        # No virality guarantees
        assert "viral" not in r["hypothesis"].lower()
        assert "guaranteed" not in r["hypothesis"].lower()


def test_recommend_experiments_with_data(db: str) -> None:
    ingest_metrics("sample", db_path=db)
    kpis = compute_kpis(db_path=db)
    recs = recommend_experiments(kpis)

    assert 2 <= len(recs) <= 3
    for r in recs:
        assert "title" in r
        assert "grounded_in" in r
        # Must reference observed numbers, not fabricated lift %
        assert "%" not in r["hypothesis"] or "engagement rate" in r["hypothesis"]
        assert "viral" not in r["hypothesis"].lower()


# ── validate_metric_names ─────────────────────────────────────────────────────

def test_validate_active_metrics_passes() -> None:
    validate_metric_names(list(ACTIVE_POST_METRICS))  # no exception


def test_validate_deprecated_raises() -> None:
    for m in DEPRECATED_METRICS:
        with pytest.raises(ValueError, match="Deprecated"):
            validate_metric_names([m])
