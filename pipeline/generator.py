from __future__ import annotations

import re
import uuid
from pathlib import Path

from adapters.llm import generate_json
from core.schemas import (
    BrandProfile, Campaign, CalendarPlan, ContentItem, DraftPost,
)
from storage.store import save_content_items


# ── hashtag normaliser ────────────────────────────────────────────────────────

def normalize_hashtags(tags: list[str]) -> list[str]:
    """
    Normalise a raw list of hashtag strings:
    - Strip surrounding whitespace and remove internal spaces.
    - Drop items that are empty or contain only punctuation after stripping.
    - Ensure exactly one leading '#'.
    - Deduplicate case-insensitively, preserving first-seen order.
    """
    seen: set[str] = set()
    result: list[str] = []
    for raw in tags:
        tag = raw.strip().replace(" ", "")
        tag = re.sub(r"^#+", "", tag)          # strip any existing leading #s
        if not tag or re.fullmatch(r"[^\w]+", tag):  # empty or punctuation-only
            continue
        tag = "#" + tag
        key = tag.lower()
        if key not in seen:
            seen.add(key)
            result.append(tag)
    return result


# ── brand context builder ─────────────────────────────────────────────────────

def build_brand_context(brand: BrandProfile) -> str:
    """
    Build a grounding system-prompt block from a BrandProfile.
    All values are read dynamically from the model — nothing is hardcoded.
    """
    products_block = "\n".join(
        f"  - {p.name}: Rs {int(p.price_inr) if p.price_inr == int(p.price_inr) else p.price_inr}"
        + (f" — {p.notes}" if p.notes else "")
        for p in brand.products_services
    )
    claims_block = "\n".join(f"  - {c}" for c in brand.prohibited_claims)

    return f"""You are a social media copywriter for {brand.business_name}.

BRAND DESCRIPTION:
{brand.description}

TARGET AUDIENCE:
{brand.audience}

TONE & STYLE:
{brand.tone}

LANGUAGE: {brand.language}

PRODUCT CATALOGUE (use ONLY these products and EXACT prices — do not invent discounts or uncatalogued items):
{products_block}

STRICTLY FORBIDDEN — never include any of the following claims, even indirectly:
{claims_block}

Additional hard rules:
- Do NOT invent INR prices not listed above.
- Do NOT make medical, health, or wellness cure claims.
- Do NOT guarantee reach, virality, or lead conversion.
- Do NOT reference competitor brands."""


# ── content plan generator ────────────────────────────────────────────────────

def generate_content_plan(
    brand: BrandProfile,
    campaign: Campaign,
    *,
    num_posts: int = 5,
    provider: str | None = None,
) -> CalendarPlan:
    """
    Ask the LLM to propose a CalendarPlan of at least `num_posts` slots
    grounded in the brand profile and campaign details.
    Raises ValueError if num_posts < 5 or if the LLM returns fewer slots.
    """
    if num_posts < 5:
        raise ValueError(f"num_posts must be >= 5, got {num_posts}.")

    system_prompt = build_brand_context(brand)

    themes_str = ", ".join(campaign.themes) if campaign.themes else "general"
    user_prompt = (
        f"Campaign: {campaign.name}\n"
        f"Objective: {campaign.objective}\n"
        f"Audience: {campaign.audience}\n"
        f"Dates: {campaign.start_date} to {campaign.end_date}\n"
        f"Themes: {themes_str}\n\n"
        f"Propose exactly {num_posts} post slots for this campaign. "
        f"Each slot must have: theme, post_format (text/photo/reel/video), "
        f"scheduled_date (ISO-8601 date between {campaign.start_date} and {campaign.end_date}), "
        f"and a one-sentence brief grounded in the brand catalogue above."
    )

    plan: CalendarPlan = generate_json(
        system_prompt, user_prompt, CalendarPlan, provider=provider
    )

    if len(plan.slots) < num_posts:
        raise ValueError(
            f"LLM returned {len(plan.slots)} slots but {num_posts} were requested."
        )
    return plan


# ── draft generator ───────────────────────────────────────────────────────────

def _slot_scheduled_at(date_str: str) -> str:
    """Convert a bare ISO-8601 date (YYYY-MM-DD) to a UTC timestamp string."""
    if "T" in date_str:
        return date_str  # already a full timestamp
    return f"{date_str}T09:00:00Z"


def generate_drafts_for_plan(
    brand: BrandProfile,
    campaign: Campaign,
    plan: CalendarPlan,
    *,
    db_path: str | Path | None = None,
    provider: str | None = None,
    persist: bool = True,
) -> list[ContentItem]:
    """
    Generate one DraftPost per CalendarSlot, map each into a ContentItem,
    normalise hashtags, and optionally persist the batch to SQLite.
    """
    system_prompt = build_brand_context(brand)
    # unique suffix shared across this batch so idempotency keys are stable
    batch_suffix = uuid.uuid4().hex[:8]

    items: list[ContentItem] = []
    for idx, slot in enumerate(plan.slots, start=1):
        user_prompt = (
            f"Campaign: {campaign.name} | Objective: {campaign.objective}\n"
            f"Slot {idx}: theme={slot.theme}, format={slot.post_format}, "
            f"date={slot.scheduled_date}\n"
            f"Brief: {slot.brief}\n\n"
            "Write a Facebook post caption, 3-7 relevant hashtags, and a one-sentence "
            "creative brief for the visual asset. Stay within the brand catalogue and rules above."
        )

        draft: DraftPost = generate_json(
            system_prompt, user_prompt, DraftPost, provider=provider
        )

        item = ContentItem(
            id=f"cnt_{uuid.uuid4().hex[:12]}",
            campaign_id=campaign.id,
            brand_id=brand.id,
            post_format=slot.post_format,
            theme=slot.theme,
            caption=draft.caption,
            hashtags=normalize_hashtags(draft.hashtags),
            creative_brief=draft.creative_brief,
            scheduled_at=_slot_scheduled_at(slot.scheduled_date),
            status="draft",
            checklist_passed=False,
            checklist_violations=[],
            licensing_confirmed=False,
            idempotency_key=f"{campaign.id}__slot{idx}__{batch_suffix}",
        )
        items.append(item)

    if persist:
        db_str = str(db_path) if db_path is not None else None
        save_content_items(items, db_path=db_str)

    return items
