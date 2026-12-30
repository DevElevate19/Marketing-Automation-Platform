from __future__ import annotations

import json
from pathlib import Path

import pytest

from core.schemas import BrandProfile, Campaign, CalendarPlan, ContentItem
from pipeline.generator import (
    build_brand_context,
    generate_content_plan,
    generate_drafts_for_plan,
    normalize_hashtags,
)
from storage.store import create_campaign, init_db, list_content_items, save_brand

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
        id="camp_test_01",
        brand_id=brand.id,
        name="February Chai Launch",
        objective="awareness",
        audience=brand.audience,
        start_date="2027-02-01",
        end_date="2027-02-28",
        themes=["product_spotlight", "behind_the_scenes", "community_poll"],
    )


@pytest.fixture()
def db(tmp_path: Path) -> str:
    path = str(tmp_path / "test.db")
    init_db(path)
    return path


# ── normalize_hashtags ────────────────────────────────────────────────────────

def test_normalize_adds_hash() -> None:
    assert normalize_hashtags(["MasalaChai"]) == ["#MasalaChai"]


def test_normalize_strips_whitespace() -> None:
    assert normalize_hashtags(["  #Chai  "]) == ["#Chai"]


def test_normalize_removes_internal_spaces() -> None:
    assert normalize_hashtags(["Masala Chai"]) == ["#MasalaChai"]


def test_normalize_deduplicates_case_insensitively() -> None:
    result = normalize_hashtags(["#Chai", "#chai", "#CHAI", "#HomeBrew"])
    assert result == ["#Chai", "#HomeBrew"]


def test_normalize_drops_empty_and_punctuation_only() -> None:
    result = normalize_hashtags(["", "  ", "###", "...", "#ValidTag"])
    assert result == ["#ValidTag"]


def test_normalize_strips_multiple_leading_hashes() -> None:
    assert normalize_hashtags(["##DoublePound"]) == ["#DoublePound"]


def test_normalize_preserves_order() -> None:
    tags = ["Alpha", "Beta", "Gamma"]
    result = normalize_hashtags(tags)
    assert result == ["#Alpha", "#Beta", "#Gamma"]


# ── build_brand_context ───────────────────────────────────────────────────────

def test_brand_context_contains_business_name(brand: BrandProfile) -> None:
    ctx = build_brand_context(brand)
    assert brand.business_name in ctx


def test_brand_context_contains_all_prices(brand: BrandProfile) -> None:
    ctx = build_brand_context(brand)
    for product in brand.products_services:
        price_str = str(int(product.price_inr))
        assert price_str in ctx, f"Price {price_str} for '{product.name}' not found in context"


def test_brand_context_contains_all_prohibited_claims(brand: BrandProfile) -> None:
    ctx = build_brand_context(brand)
    for claim in brand.prohibited_claims:
        assert claim in ctx, f"Prohibited claim '{claim}' not found in context"


def test_brand_context_does_not_hardcode_brand_name() -> None:
    """Context must be built from the model, not hardcoded strings."""
    custom = BrandProfile(
        id="brand_custom_01",
        business_name="Spice Route Teas",
        description="Premium loose-leaf teas from Darjeeling.",
        audience="Tea enthusiasts aged 25-45.",
        products_services=[],
        tone="Elegant and refined.",
        prohibited_claims=["miracle cure"],
    )
    ctx = build_brand_context(custom)
    assert "Spice Route Teas" in ctx
    assert "Kesar" not in ctx  # must not bleed in hardcoded text


# ── generate_content_plan ─────────────────────────────────────────────────────

def test_generate_content_plan_rejects_num_posts_below_5(
    brand: BrandProfile, campaign: Campaign
) -> None:
    with pytest.raises(ValueError, match="num_posts"):
        generate_content_plan(brand, campaign, num_posts=3, provider="mock")


def test_generate_content_plan_mock_returns_calendar(
    brand: BrandProfile, campaign: Campaign
) -> None:
    plan = generate_content_plan(brand, campaign, provider="mock")
    assert isinstance(plan, CalendarPlan)
    assert len(plan.slots) >= 5
    for slot in plan.slots:
        assert slot.post_format in {"text", "photo", "reel", "video"}
        assert slot.scheduled_date  # non-empty date string


# ── generate_drafts_for_plan (end-to-end offline) ─────────────────────────────

def test_generate_drafts_end_to_end(
    brand: BrandProfile, campaign: Campaign, db: str
) -> None:
    # Persist brand + campaign so FK constraints are satisfied
    save_brand(brand, db)
    create_campaign(campaign, db)

    plan = generate_content_plan(brand, campaign, provider="mock")
    items = generate_drafts_for_plan(
        brand, campaign, plan, db_path=db, provider="mock", persist=True
    )

    # Correct count
    assert len(items) == len(plan.slots)

    # All are ContentItem instances with correct defaults
    for item in items:
        assert isinstance(item, ContentItem)
        assert item.status == "draft"
        assert item.checklist_passed is False
        assert item.checklist_violations == []
        assert item.licensing_confirmed is False
        assert item.campaign_id == campaign.id
        assert item.brand_id == brand.id
        assert item.post_format in {"text", "photo", "reel", "video"}
        assert item.scheduled_at is not None
        assert "T" in item.scheduled_at          # full ISO-8601 timestamp
        assert item.idempotency_key.startswith(campaign.id)
        # hashtags all start with #
        for tag in item.hashtags:
            assert tag.startswith("#"), f"Hashtag missing #: {tag!r}"

    # Idempotency keys are unique within the batch
    keys = [i.idempotency_key for i in items]
    assert len(keys) == len(set(keys)), "Idempotency keys must be unique"

    # Persisted to DB — list_content_items returns the same count
    db_items = list_content_items(campaign.id, db)
    assert len(db_items) == len(items)


def test_generate_drafts_persist_false_does_not_write_db(
    brand: BrandProfile, campaign: Campaign, db: str
) -> None:
    save_brand(brand, db)
    create_campaign(campaign, db)

    plan = generate_content_plan(brand, campaign, provider="mock")
    generate_drafts_for_plan(
        brand, campaign, plan, db_path=db, provider="mock", persist=False
    )

    assert list_content_items(campaign.id, db) == []
