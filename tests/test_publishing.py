from __future__ import annotations

import csv
import json
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from core.schemas import BrandProfile, Campaign, ContentItem
from publishing.facebook import (
    FacebookAPIError,
    TokenExpiredError,
    export_bundle,
    parse_app_usage,
    publish_live_v27,
)
from publishing.scheduler import (
    PublishBlockedError,
    check_idempotency,
    ensure_publishable,
    parse_utc_timestamp,
    schedule_or_publish,
    validate_schedule_window,
)
from storage.store import (
    create_campaign,
    init_db,
    list_audit,
    list_content_items,
    save_brand,
    save_content_items,
)

# ── constants ─────────────────────────────────────────────────────────────────

_NOW = datetime(2027, 2, 1, 12, 0, 0, tzinfo=timezone.utc)
_FAKE_TOKEN = "fake-page-token-abc123"
_FAKE_PAGE_ID = "111222333"


# ── helpers ───────────────────────────────────────────────────────────────────

def _noop_sleep(_: float) -> None:
    pass


def _make_brand() -> BrandProfile:
    return BrandProfile(
        id="brand_pub_01",
        business_name="Chai Co.",
        description="Chai brand.",
        audience="Chai lovers.",
        products_services=[
            {"name": "Classic Tin", "price_inr": 349, "notes": ""},
        ],
        tone="Warm.",
        prohibited_claims=["cures headaches or cold"],
    )


def _make_campaign(brand: BrandProfile) -> Campaign:
    return Campaign(
        id="camp_pub_01",
        brand_id=brand.id,
        name="Pub Test",
        objective="awareness",
        audience=brand.audience,
        start_date="2027-02-01",
        end_date="2027-02-28",
        themes=["product_spotlight"],
    )


def _make_item(
    brand: BrandProfile,
    campaign: Campaign,
    *,
    status: str = "approved",
    caption: str = "Enjoy our Classic Tin at Rs 349. ☕",
    licensing_confirmed: bool = True,
    scheduled_at: str = "2027-02-01T14:00:00Z",
    post_format: str = "photo",
    suffix: str = "",
) -> ContentItem:
    return ContentItem(
        id=f"cnt_{uuid.uuid4().hex[:12]}",
        campaign_id=campaign.id,
        brand_id=brand.id,
        post_format=post_format,  # type: ignore[arg-type]
        theme="product_spotlight",
        caption=caption,
        hashtags=["#Chai"],
        creative_brief="Flat-lay of the tin.",
        licensing_confirmed=licensing_confirmed,
        scheduled_at=scheduled_at,
        status=status,  # type: ignore[arg-type]
        checklist_passed=True,
        checklist_violations=[],
        idempotency_key=f"camp_pub_01__slot1__{uuid.uuid4().hex[:8]}{suffix}",
    )


def _seed(
    item: ContentItem,
    brand: BrandProfile,
    campaign: Campaign,
    db: str,
) -> None:
    save_brand(brand, db)
    create_campaign(campaign, db)
    save_content_items([item], db_path=db)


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
    return _make_brand()


@pytest.fixture()
def campaign(brand: BrandProfile) -> Campaign:
    return _make_campaign(brand)


# ── parse_utc_timestamp ───────────────────────────────────────────────────────

def test_parse_utc_z_suffix() -> None:
    ts = parse_utc_timestamp("2027-02-01T14:00:00Z")
    assert isinstance(ts, int)
    assert ts == int(datetime(2027, 2, 1, 14, 0, 0, tzinfo=timezone.utc).timestamp())


def test_parse_naive_treated_as_utc() -> None:
    ts_naive = parse_utc_timestamp("2027-02-01T14:00:00")
    ts_utc = parse_utc_timestamp("2027-02-01T14:00:00Z")
    assert ts_naive == ts_utc


def test_parse_malformed_raises() -> None:
    with pytest.raises(PublishBlockedError, match="ISO-8601"):
        parse_utc_timestamp("not-a-date")


# ── validate_schedule_window ──────────────────────────────────────────────────

def test_window_5min_ahead_blocked() -> None:
    soon = _NOW + timedelta(minutes=5)
    with pytest.raises(PublishBlockedError, match="minimum"):
        validate_schedule_window(soon.strftime("%Y-%m-%dT%H:%M:%SZ"), now=_NOW)


def test_window_31_days_ahead_blocked_feed() -> None:
    far = _NOW + timedelta(days=31)
    with pytest.raises(PublishBlockedError, match="maximum"):
        validate_schedule_window(far.strftime("%Y-%m-%dT%H:%M:%SZ"), "photo", now=_NOW)


def test_window_29_5_days_ahead_blocked_reel() -> None:
    far = _NOW + timedelta(days=29, hours=12)
    with pytest.raises(PublishBlockedError, match="maximum"):
        validate_schedule_window(far.strftime("%Y-%m-%dT%H:%M:%SZ"), "reel", now=_NOW)


def test_window_2_hours_ahead_passes() -> None:
    target = _NOW + timedelta(hours=2)
    ts = validate_schedule_window(target.strftime("%Y-%m-%dT%H:%M:%SZ"), now=_NOW)
    assert ts == int(target.timestamp())


def test_window_naive_timestamp_treated_as_utc() -> None:
    target = _NOW + timedelta(hours=2)
    naive_str = target.strftime("%Y-%m-%dT%H:%M:%S")   # no Z
    ts = validate_schedule_window(naive_str, now=_NOW)
    assert ts == int(target.timestamp())


# ── check_idempotency ─────────────────────────────────────────────────────────

def test_idempotency_already_exported_raises(brand: BrandProfile, campaign: Campaign) -> None:
    item = _make_item(brand, campaign, status="exported")
    with pytest.raises(PublishBlockedError, match="already in status"):
        check_idempotency(item, [item])


def test_idempotency_duplicate_key_raises(brand: BrandProfile, campaign: Campaign) -> None:
    key = f"camp_pub_01__slot1__{uuid.uuid4().hex[:8]}"
    item1 = _make_item(brand, campaign, status="approved")
    item1 = item1.model_copy(update={"idempotency_key": key})
    item2 = _make_item(brand, campaign, status="exported")
    item2 = item2.model_copy(update={"idempotency_key": key})
    with pytest.raises(PublishBlockedError, match="Duplicate idempotency_key"):
        check_idempotency(item1, [item1, item2])


def test_idempotency_clean_passes(brand: BrandProfile, campaign: Campaign) -> None:
    item = _make_item(brand, campaign, status="approved")
    check_idempotency(item, [item])   # no exception


# ── ensure_publishable gates ──────────────────────────────────────────────────

def test_gate1_draft_blocked(brand: BrandProfile, campaign: Campaign) -> None:
    item = _make_item(brand, campaign, status="draft")
    with pytest.raises(PublishBlockedError, match="status="):
        ensure_publishable(item, brand, [item], now=_NOW)


def test_gate1_rejected_blocked(brand: BrandProfile, campaign: Campaign) -> None:
    item = _make_item(brand, campaign, status="rejected")
    with pytest.raises(PublishBlockedError, match="status="):
        ensure_publishable(item, brand, [item], now=_NOW)


def test_gate2_prohibited_claim_blocked(brand: BrandProfile, campaign: Campaign) -> None:
    item = _make_item(
        brand, campaign,
        caption="This chai cures headaches or cold!",
        status="approved",
    )
    with pytest.raises(PublishBlockedError, match="content checks"):
        ensure_publishable(item, brand, [item], now=_NOW)


def test_gate2_unlicensed_blocked(brand: BrandProfile, campaign: Campaign) -> None:
    item = _make_item(brand, campaign, status="approved", licensing_confirmed=False)
    with pytest.raises(PublishBlockedError, match="content checks"):
        ensure_publishable(item, brand, [item], now=_NOW)


def test_gate4_window_blocked(brand: BrandProfile, campaign: Campaign) -> None:
    soon = (_NOW + timedelta(minutes=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
    item = _make_item(brand, campaign, scheduled_at=soon)
    with pytest.raises(PublishBlockedError, match="minimum"):
        ensure_publishable(item, brand, [item], now=_NOW)


def test_ensure_publishable_passes_returns_ts(brand: BrandProfile, campaign: Campaign) -> None:
    target = _NOW + timedelta(hours=2)
    item = _make_item(brand, campaign, scheduled_at=target.strftime("%Y-%m-%dT%H:%M:%SZ"))
    ts = ensure_publishable(item, brand, [item], now=_NOW)
    assert ts == int(target.timestamp())


# ── export_bundle ─────────────────────────────────────────────────────────────

def test_export_bundle_creates_json_and_csv(
    brand: BrandProfile, campaign: Campaign, exports: Path
) -> None:
    item = _make_item(brand, campaign)
    paths = export_bundle([item], out_dir=exports, bundle_name="test_bundle")

    json_path = Path(paths["json_path"])
    csv_path = Path(paths["csv_path"])

    assert json_path.exists()
    assert csv_path.exists()

    data = json.loads(json_path.read_text(encoding="utf-8"))
    assert len(data) == 1
    assert data[0]["caption"] == item.caption
    assert data[0]["idempotency_key"] == item.idempotency_key
    assert isinstance(data[0]["hashtags"], list)

    with csv_path.open(encoding="utf-8", newline="") as fh:
        rows = list(csv.DictReader(fh))
    assert len(rows) == 1
    assert rows[0]["caption"] == item.caption
    assert rows[0]["idempotency_key"] == item.idempotency_key
    assert " ".join(item.hashtags) == rows[0]["hashtags"]


# ── schedule_or_publish — export mode ────────────────────────────────────────

def test_export_mode_creates_files_and_audits(
    brand: BrandProfile, campaign: Campaign, db: str, exports: Path
) -> None:
    item = _make_item(brand, campaign)
    _seed(item, brand, campaign, db)

    result = schedule_or_publish(
        item.id, brand,
        mode="export",
        export_dir=exports,
        now=_NOW,
        db_path=db,
    )

    assert result["mode"] == "export"
    assert Path(result["json_path"]).exists()
    assert Path(result["csv_path"]).exists()

    # Status updated to 'exported'
    [stored] = list_content_items(campaign.id, db)
    assert stored.status == "exported"

    # Audit event written with result='ok'
    events = list_audit(db)
    assert any(e.action == "schedule_or_publish" and e.result == "ok" for e in events)


def test_export_mode_draft_blocked_and_audited(
    brand: BrandProfile, campaign: Campaign, db: str, exports: Path
) -> None:
    item = _make_item(brand, campaign, status="draft")
    _seed(item, brand, campaign, db)

    with pytest.raises(PublishBlockedError):
        schedule_or_publish(
            item.id, brand,
            mode="export",
            export_dir=exports,
            now=_NOW,
            db_path=db,
        )

    # No export file created
    assert not any(exports.iterdir())

    # Blocked audit event written
    events = list_audit(db)
    assert any(e.action == "schedule_or_publish" and e.result == "blocked" for e in events)


def test_export_mode_approved_but_prohibited_claim_blocked(
    brand: BrandProfile, campaign: Campaign, db: str, exports: Path
) -> None:
    """Item forced to 'approved' in DB but containing a prohibited claim is still blocked."""
    item = _make_item(
        brand, campaign,
        caption="This chai cures headaches or cold!",
        status="approved",
    )
    _seed(item, brand, campaign, db)

    with pytest.raises(PublishBlockedError, match="content checks"):
        schedule_or_publish(
            item.id, brand,
            mode="export",
            export_dir=exports,
            now=_NOW,
            db_path=db,
        )


def test_export_mode_approved_but_unlicensed_blocked(
    brand: BrandProfile, campaign: Campaign, db: str, exports: Path
) -> None:
    item = _make_item(brand, campaign, status="approved", licensing_confirmed=False)
    _seed(item, brand, campaign, db)

    with pytest.raises(PublishBlockedError, match="content checks"):
        schedule_or_publish(
            item.id, brand,
            mode="export",
            export_dir=exports,
            now=_NOW,
            db_path=db,
        )


def test_duplicate_idempotency_key_blocked(
    brand: BrandProfile, campaign: Campaign, db: str, exports: Path
) -> None:
    """An item already in 'exported' status is blocked by the self-check in
    check_idempotency (item.status in _SENT_STATUSES), which is the same guard
    that prevents double-publishing a duplicate idempotency_key."""
    item = _make_item(brand, campaign, status="approved", suffix="dup")

    save_brand(brand, db)
    create_campaign(campaign, db)
    save_content_items([item], db_path=db)

    # First publish succeeds and sets status to 'exported'
    result = schedule_or_publish(
        item.id, brand,
        mode="export",
        export_dir=exports,
        now=_NOW,
        db_path=db,
    )
    assert result["mode"] == "export"

    # Second attempt on the same item must be blocked (idempotency self-check)
    with pytest.raises(PublishBlockedError, match="status=\'exported\'|already in status"):
        schedule_or_publish(
            item.id, brand,
            mode="export",
            export_dir=exports,
            now=_NOW,
            db_path=db,
        )

    events = list_audit(db)
    assert any(e.result == "blocked" for e in events)


# ── schedule_or_publish — live mode (mocked HTTP) ────────────────────────────

def _mock_resp(status_code: int, body: dict, headers: dict | None = None) -> MagicMock:
    resp = MagicMock()
    resp.status_code = status_code
    resp.json.return_value = body
    resp.text = json.dumps(body)
    resp.headers = headers or {}
    return resp


def test_live_feed_post_hits_feed_endpoint(
    brand: BrandProfile, campaign: Campaign, db: str, exports: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FB_PAGE_ID", _FAKE_PAGE_ID)
    monkeypatch.setenv("FB_PAGE_ACCESS_TOKEN", _FAKE_TOKEN)

    target = _NOW + timedelta(hours=2)
    item = _make_item(brand, campaign, scheduled_at=target.strftime("%Y-%m-%dT%H:%M:%SZ"))
    _seed(item, brand, campaign, db)

    calls: list[tuple] = []

    def fake_post(url, *, data=None, timeout=None, **kw):
        calls.append((url, data))
        return _mock_resp(200, {"id": f"{_FAKE_PAGE_ID}_99999"})

    result = schedule_or_publish(
        item.id, brand,
        mode="live",
        export_dir=exports,
        now=_NOW,
        db_path=db,
        http_post=fake_post,
        sleep_fn=_noop_sleep,
    )

    assert len(calls) == 1
    url, payload = calls[0]
    assert f"/{_FAKE_PAGE_ID}/feed" in url
    assert payload.get("published") == "false"
    assert "scheduled_publish_time" in payload
    assert int(payload["scheduled_publish_time"]) == int(target.timestamp())
    assert result["mode"] == "live"

    [stored] = list_content_items(campaign.id, db)
    assert stored.status == "scheduled"


def test_live_usage_warning_at_82_pct(
    brand: BrandProfile, campaign: Campaign, db: str, exports: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FB_PAGE_ID", _FAKE_PAGE_ID)
    monkeypatch.setenv("FB_PAGE_ACCESS_TOKEN", _FAKE_TOKEN)

    target = _NOW + timedelta(hours=2)
    item = _make_item(brand, campaign, scheduled_at=target.strftime("%Y-%m-%dT%H:%M:%SZ"))
    _seed(item, brand, campaign, db)

    usage_header = json.dumps({"call_count": 82, "total_cputime": 40, "total_time": 50})

    def fake_post(url, *, data=None, timeout=None, **kw):
        return _mock_resp(200, {"id": "111_222"}, headers={"x-app-usage": usage_header})

    result = schedule_or_publish(
        item.id, brand,
        mode="live",
        export_dir=exports,
        now=_NOW,
        db_path=db,
        http_post=fake_post,
        sleep_fn=_noop_sleep,
    )

    assert result.get("usage_warning") is not None
    assert "82" in result["usage_warning"]


def test_live_429_retries_then_succeeds(
    brand: BrandProfile, campaign: Campaign, db: str, exports: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FB_PAGE_ID", _FAKE_PAGE_ID)
    monkeypatch.setenv("FB_PAGE_ACCESS_TOKEN", _FAKE_TOKEN)

    target = _NOW + timedelta(hours=2)
    item = _make_item(brand, campaign, scheduled_at=target.strftime("%Y-%m-%dT%H:%M:%SZ"))
    _seed(item, brand, campaign, db)

    call_count = 0
    sleep_calls: list[float] = []

    def fake_post(url, *, data=None, timeout=None, **kw):
        nonlocal call_count
        call_count += 1
        if call_count < 3:
            return _mock_resp(429, {"error": "rate limited"})
        return _mock_resp(200, {"id": "111_777"})

    def counting_sleep(secs: float) -> None:
        sleep_calls.append(secs)

    result = schedule_or_publish(
        item.id, brand,
        mode="live",
        export_dir=exports,
        now=_NOW,
        db_path=db,
        http_post=fake_post,
        sleep_fn=counting_sleep,
    )

    assert call_count == 3
    assert len(sleep_calls) == 2   # slept twice before the third attempt
    assert result["mode"] == "live"


def test_live_token_expired_190_falls_back_to_export(
    brand: BrandProfile, campaign: Campaign, db: str, exports: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FB_PAGE_ID", _FAKE_PAGE_ID)
    monkeypatch.setenv("FB_PAGE_ACCESS_TOKEN", _FAKE_TOKEN)

    target = _NOW + timedelta(hours=2)
    item = _make_item(brand, campaign, scheduled_at=target.strftime("%Y-%m-%dT%H:%M:%SZ"))
    _seed(item, brand, campaign, db)

    call_count = 0

    def fake_post(url, *, data=None, timeout=None, **kw):
        nonlocal call_count
        call_count += 1
        return _mock_resp(400, {"error": {"code": 190, "message": "Invalid OAuth token"}})

    result = schedule_or_publish(
        item.id, brand,
        mode="live",
        export_dir=exports,
        now=_NOW,
        db_path=db,
        http_post=fake_post,
        sleep_fn=_noop_sleep,
    )

    # Exactly 1 HTTP call — no retry on 190
    assert call_count == 1

    # Fell back to export
    assert result["mode"] == "export_fallback"
    assert Path(result["json_path"]).exists()
    assert Path(result["csv_path"]).exists()

    # Status set to 'exported'
    [stored] = list_content_items(campaign.id, db)
    assert stored.status == "exported"

    # Audit event written
    events = list_audit(db)
    assert any(e.action == "schedule_or_publish" and e.result == "ok" for e in events)

    # Token must NOT appear anywhere in result dict, files, or audit rows
    result_str = json.dumps(result)
    assert _FAKE_TOKEN not in result_str

    json_content = Path(result["json_path"]).read_text(encoding="utf-8")
    assert _FAKE_TOKEN not in json_content

    for event in events:
        assert _FAKE_TOKEN not in json.dumps(event.details)


def test_live_non_190_error_redacts_token(
    brand: BrandProfile, campaign: Campaign, db: str, exports: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FB_PAGE_ID", _FAKE_PAGE_ID)
    monkeypatch.setenv("FB_PAGE_ACCESS_TOKEN", _FAKE_TOKEN)

    target = _NOW + timedelta(hours=2)
    item = _make_item(brand, campaign, scheduled_at=target.strftime("%Y-%m-%dT%H:%M:%SZ"))
    _seed(item, brand, campaign, db)

    def fake_post(url, *, data=None, timeout=None, **kw):
        return _mock_resp(500, {"error": {"message": f"Server error token={_FAKE_TOKEN}"}})

    with pytest.raises(FacebookAPIError) as exc_info:
        schedule_or_publish(
            item.id, brand,
            mode="live",
            export_dir=exports,
            now=_NOW,
            db_path=db,
            http_post=fake_post,
            sleep_fn=_noop_sleep,
        )

    assert _FAKE_TOKEN not in str(exc_info.value)

    events = list_audit(db)
    assert any(e.result == "failed" for e in events)


# ── parse_app_usage ───────────────────────────────────────────────────────────

def test_parse_app_usage_valid() -> None:
    headers = {"x-app-usage": '{"call_count": 10, "total_cputime": 5, "total_time": 8}'}
    result = parse_app_usage(headers)
    assert result == {"call_count": 10, "total_cputime": 5, "total_time": 8}


def test_parse_app_usage_case_insensitive() -> None:
    headers = {"X-App-Usage": '{"call_count": 20}'}
    result = parse_app_usage(headers)
    assert result == {"call_count": 20}


def test_parse_app_usage_missing_returns_none() -> None:
    assert parse_app_usage({}) is None


def test_parse_app_usage_malformed_returns_none() -> None:
    assert parse_app_usage({"x-app-usage": "not-json"}) is None


# ── unknown mode ──────────────────────────────────────────────────────────────

def test_unknown_mode_raises(
    brand: BrandProfile, campaign: Campaign, db: str, exports: Path
) -> None:
    item = _make_item(brand, campaign)
    _seed(item, brand, campaign, db)

    with pytest.raises(PublishBlockedError, match="Unknown PUBLISH_MODE"):
        schedule_or_publish(
            item.id, brand,
            mode="ftp",
            export_dir=exports,
            now=_NOW,
            db_path=db,
        )
