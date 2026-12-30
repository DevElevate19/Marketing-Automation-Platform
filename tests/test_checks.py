from __future__ import annotations

import json
import uuid
from pathlib import Path

import pytest

from core.schemas import BrandProfile, Campaign, ContentItem, EngagementItem
from checks.rules import (
    check_catalog_prices_and_offers,
    check_licensing_flag,
    check_platform_limits,
    check_prohibited_claims,
    run_all_checks,
)
from checks.workflow import WorkflowError, approve_item, approve_reply, edit_draft, reject_item
from storage.store import (
    create_campaign,
    init_db,
    list_audit,
    list_content_items,
    save_brand,
    save_content_items,
    upsert_engagement,
)

DEMO_BRAND = Path(__file__).parent.parent / "data" / "demo" / "brand_profile.json"


# ── fixtures ──────────────────────────────────────────────────────────────────

@pytest.fixture()
def brand() -> BrandProfile:
    return BrandProfile.model_validate(
        json.loads(DEMO_BRAND.read_text(encoding="utf-8"))
    )


@pytest.fixture()
def campaign(brand: BrandProfile) -> Campaign:
    return Campaign(
        id="camp_checks_01",
        brand_id=brand.id,
        name="Checks Test Campaign",
        objective="awareness",
        audience=brand.audience,
        start_date="2027-03-01",
        end_date="2027-03-31",
        themes=["product_spotlight"],
    )


@pytest.fixture()
def db(tmp_path: Path) -> str:
    path = str(tmp_path / "test.db")
    init_db(path)
    return path


def _make_item(
    brand: BrandProfile,
    campaign: Campaign,
    *,
    caption: str = "Enjoy our Classic Masala Chai Tin at Rs 349. ☕",
    hashtags: list[str] | None = None,
    licensing_confirmed: bool = True,
    suffix: str = "",
) -> ContentItem:
    return ContentItem(
        id=f"cnt_{uuid.uuid4().hex[:12]}",
        campaign_id=campaign.id,
        brand_id=brand.id,
        post_format="photo",
        theme="product_spotlight",
        caption=caption,
        hashtags=hashtags or ["#MasalaChai", "#ChaiLovers"],
        creative_brief="Flat-lay of the tin on a wooden surface.",
        licensing_confirmed=licensing_confirmed,
        idempotency_key=f"camp_checks_01__slot1__{uuid.uuid4().hex[:8]}{suffix}",
    )


def _seed(item: ContentItem, brand: BrandProfile, campaign: Campaign, db: str) -> None:
    """Persist brand, campaign, and item so FK constraints are satisfied."""
    save_brand(brand, db)
    create_campaign(campaign, db)
    save_content_items([item], db_path=db)


# ── check_prohibited_claims ───────────────────────────────────────────────────

def test_prohibited_claim_detected(brand: BrandProfile) -> None:
    violations = check_prohibited_claims(
        "This chai cures headaches or cold instantly!", brand
    )
    assert len(violations) == 1
    assert "cures headaches or cold" in violations[0]


def test_no_prohibited_claim(brand: BrandProfile) -> None:
    assert check_prohibited_claims("Great chai for your morning ritual.", brand) == []


def test_prohibited_claim_case_insensitive(brand: BrandProfile) -> None:
    violations = check_prohibited_claims("DOCTOR RECOMMENDED chai blend.", brand)
    assert any("doctor recommended" in v.lower() for v in violations)


# ── check_catalog_prices_and_offers ──────────────────────────────────────────

def test_valid_catalog_price_passes(brand: BrandProfile) -> None:
    assert check_catalog_prices_and_offers("Get it for Rs 349 only.", brand) == []


def test_wrong_price_flagged(brand: BrandProfile) -> None:
    violations = check_catalog_prices_and_offers("Only ₹199 today!", brand)
    assert len(violations) == 1
    assert "199" in violations[0]


def test_rs_dot_wrong_price_flagged(brand: BrandProfile) -> None:
    violations = check_catalog_prices_and_offers("Special price Rs. 999!", brand)
    assert any("999" in v for v in violations)


def test_discount_claim_flagged(brand: BrandProfile) -> None:
    violations = check_catalog_prices_and_offers("Get 50% off today!", brand)
    assert any("50% off" in v.lower() or "discount" in v.lower() or "50%" in v for v in violations)


def test_multiple_prices_one_wrong(brand: BrandProfile) -> None:
    # Rs 349 is valid, Rs 100 is not
    violations = check_catalog_prices_and_offers(
        "Classic Tin Rs 349 or Mini Pack Rs 100.", brand
    )
    assert len(violations) == 1
    assert "100" in violations[0]


# ── check_platform_limits ─────────────────────────────────────────────────────

def test_empty_caption_flagged() -> None:
    violations = check_platform_limits("", ["#Chai"])
    assert any("empty" in v.lower() for v in violations)


def test_too_many_hashtags_flagged() -> None:
    tags = [f"#tag{i}" for i in range(11)]
    violations = check_platform_limits("Good caption.", tags)
    assert any("hashtag" in v.lower() for v in violations)


def test_hashtag_missing_hash_flagged() -> None:
    violations = check_platform_limits("Good caption.", ["NoHash"])
    assert any("NoHash" in v for v in violations)


def test_hashtag_with_spaces_flagged() -> None:
    violations = check_platform_limits("Good caption.", ["#Bad Tag"])
    assert any("spaces" in v.lower() for v in violations)


def test_valid_caption_and_hashtags_pass() -> None:
    assert check_platform_limits("Nice caption.", ["#Chai", "#India"]) == []


# ── check_licensing_flag ──────────────────────────────────────────────────────

def test_licensing_not_confirmed_flagged(brand: BrandProfile, campaign: Campaign) -> None:
    item = _make_item(brand, campaign, licensing_confirmed=False)
    violations = check_licensing_flag(item)
    assert len(violations) == 1
    assert "licensing" in violations[0].lower()


def test_licensing_confirmed_passes(brand: BrandProfile, campaign: Campaign) -> None:
    item = _make_item(brand, campaign, licensing_confirmed=True)
    assert check_licensing_flag(item) == []


# ── run_all_checks ────────────────────────────────────────────────────────────

def test_clean_draft_passes_all_checks(brand: BrandProfile, campaign: Campaign) -> None:
    item = _make_item(brand, campaign)
    passed, violations = run_all_checks(item, brand)
    assert passed is True
    assert violations == []


def test_prohibited_claim_fails_all_checks(brand: BrandProfile, campaign: Campaign) -> None:
    item = _make_item(brand, campaign, caption="This chai is doctor recommended!")
    passed, violations = run_all_checks(item, brand)
    assert passed is False
    assert any("doctor recommended" in v.lower() for v in violations)


def test_wrong_price_fails_all_checks(brand: BrandProfile, campaign: Campaign) -> None:
    item = _make_item(brand, campaign, caption="Buy now for Rs 199!")
    passed, violations = run_all_checks(item, brand)
    assert passed is False
    assert any("199" in v for v in violations)


def test_unlicensed_fails_all_checks(brand: BrandProfile, campaign: Campaign) -> None:
    item = _make_item(brand, campaign, licensing_confirmed=False)
    passed, violations = run_all_checks(item, brand)
    assert passed is False
    assert any("licensing" in v.lower() for v in violations)


# ── approve_item ──────────────────────────────────────────────────────────────

def test_approve_clean_item_succeeds(
    brand: BrandProfile, campaign: Campaign, db: str
) -> None:
    item = _make_item(brand, campaign)
    _seed(item, brand, campaign, db)

    approved = approve_item(item.id, brand, db_path=db)

    assert approved.status == "approved"
    assert approved.checklist_passed is True
    assert approved.approval_by == "human"

    # AuditEvent written with result='ok'
    events = list_audit(db)
    assert any(e.action == "approve_item" and e.result == "ok" for e in events)


def test_approve_prohibited_claim_blocked(
    brand: BrandProfile, campaign: Campaign, db: str
) -> None:
    item = _make_item(
        brand, campaign,
        caption="This chai is doctor recommended!",
        suffix="b",
    )
    _seed(item, brand, campaign, db)

    with pytest.raises(WorkflowError, match="doctor recommended"):
        approve_item(item.id, brand, db_path=db)

    # Status must remain draft
    [stored] = list_content_items(campaign.id, db)
    assert stored.status == "draft"

    # Blocked AuditEvent written
    events = list_audit(db)
    assert any(e.action == "approve_item" and e.result == "blocked" for e in events)


def test_approve_wrong_price_blocked(
    brand: BrandProfile, campaign: Campaign, db: str
) -> None:
    item = _make_item(brand, campaign, caption="Only ₹199 today!", suffix="c")
    _seed(item, brand, campaign, db)

    with pytest.raises(WorkflowError):
        approve_item(item.id, brand, db_path=db)


def test_approve_discount_claim_blocked(
    brand: BrandProfile, campaign: Campaign, db: str
) -> None:
    item = _make_item(brand, campaign, caption="Get 50% off today!", suffix="d")
    _seed(item, brand, campaign, db)

    with pytest.raises(WorkflowError):
        approve_item(item.id, brand, db_path=db)


def test_approve_unlicensed_blocked(
    brand: BrandProfile, campaign: Campaign, db: str
) -> None:
    item = _make_item(brand, campaign, licensing_confirmed=False, suffix="e")
    _seed(item, brand, campaign, db)

    with pytest.raises(WorkflowError, match="licensing"):
        approve_item(item.id, brand, db_path=db)


# ── edit_draft resets status ──────────────────────────────────────────────────

def test_edit_approved_item_resets_to_draft(
    brand: BrandProfile, campaign: Campaign, db: str
) -> None:
    item = _make_item(brand, campaign, suffix="f")
    _seed(item, brand, campaign, db)

    # Approve it first
    approve_item(item.id, brand, db_path=db)
    [stored] = list_content_items(campaign.id, db)
    assert stored.status == "approved"

    # Edit with a banned claim — must reset to draft and fail checklist
    edited = edit_draft(
        item.id, brand,
        caption="This chai is doctor recommended!",
        db_path=db,
    )
    assert edited.status == "draft"
    assert edited.checklist_passed is False
    assert any("doctor recommended" in v.lower() for v in edited.checklist_violations)


def test_edit_clears_rejection_reason(
    brand: BrandProfile, campaign: Campaign, db: str
) -> None:
    item = _make_item(brand, campaign, suffix="g")
    _seed(item, brand, campaign, db)

    reject_item(item.id, "Not on brand.", db_path=db)
    [stored] = list_content_items(campaign.id, db)
    assert stored.status == "rejected"

    edited = edit_draft(item.id, brand, caption="Enjoy our Classic Masala Chai Tin at Rs 349.", db_path=db)
    assert edited.status == "draft"
    assert edited.rejection_reason is None


# ── reject_item ───────────────────────────────────────────────────────────────

def test_reject_blank_reason_raises(
    brand: BrandProfile, campaign: Campaign, db: str
) -> None:
    item = _make_item(brand, campaign, suffix="h")
    _seed(item, brand, campaign, db)

    with pytest.raises(WorkflowError, match="empty"):
        reject_item(item.id, "   ", db_path=db)


def test_reject_valid_reason_sets_status(
    brand: BrandProfile, campaign: Campaign, db: str
) -> None:
    item = _make_item(brand, campaign, suffix="i")
    _seed(item, brand, campaign, db)

    rejected = reject_item(item.id, "Caption too long.", db_path=db)
    assert rejected.status == "rejected"
    assert rejected.rejection_reason == "Caption too long."

    events = list_audit(db)
    assert any(e.action == "reject_item" and e.result == "ok" for e in events)


# ── approve_reply ─────────────────────────────────────────────────────────────

def _make_engagement(campaign: Campaign) -> EngagementItem:
    return EngagementItem(
        id=str(uuid.uuid4()),
        platform_comment_id=f"cmt_{uuid.uuid4().hex[:8]}",
        comment_text="Love the chai!",
        suggested_reply="Thank you so much!",
        data_source="sample_demo",
    )


def test_approve_reply_sets_approved_status(
    brand: BrandProfile, campaign: Campaign, db: str
) -> None:
    save_brand(brand, db)
    create_campaign(campaign, db)
    eng = _make_engagement(campaign)
    upsert_engagement(eng, db_path=db)

    result = approve_reply(eng.id, approve=True, db_path=db)
    assert result.reply_status == "approved"
    assert result.approved_by == "human"

    events = list_audit(db)
    assert any(e.action == "approve_reply" and e.result == "ok" for e in events)


def test_reject_reply_requires_reason(
    brand: BrandProfile, campaign: Campaign, db: str
) -> None:
    save_brand(brand, db)
    create_campaign(campaign, db)
    eng = _make_engagement(campaign)
    upsert_engagement(eng, db_path=db)

    with pytest.raises(WorkflowError, match="reason"):
        approve_reply(eng.id, approve=False, db_path=db)


def test_reject_reply_with_reason_succeeds(
    brand: BrandProfile, campaign: Campaign, db: str
) -> None:
    save_brand(brand, db)
    create_campaign(campaign, db)
    eng = _make_engagement(campaign)
    upsert_engagement(eng, db_path=db)

    result = approve_reply(eng.id, approve=False, reason="Too informal.", db_path=db)
    assert result.reply_status == "rejected"

    events = list_audit(db)
    assert any(e.action == "reject_reply" and e.result == "ok" for e in events)


def test_approve_reply_with_edited_text(
    brand: BrandProfile, campaign: Campaign, db: str
) -> None:
    save_brand(brand, db)
    create_campaign(campaign, db)
    eng = _make_engagement(campaign)
    upsert_engagement(eng, db_path=db)

    result = approve_reply(
        eng.id, approve=True,
        edited_reply="We're so glad you enjoyed it! ☕",
        db_path=db,
    )
    assert result.reply_status == "approved"
    assert result.suggested_reply == "We're so glad you enjoyed it! ☕"
