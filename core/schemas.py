from __future__ import annotations

from datetime import datetime, timezone
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


# ── helpers ──────────────────────────────────────────────────────────────────

def _now_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


_base_cfg = ConfigDict(str_strip_whitespace=True)


# ── domain models ─────────────────────────────────────────────────────────────

class ProductItem(BaseModel):
    model_config = _base_cfg

    name: str
    price_inr: float
    notes: str = ""


class BrandProfile(BaseModel):
    model_config = _base_cfg

    id: str
    business_name: str
    description: str
    audience: str
    products_services: list[ProductItem]
    tone: str
    language: str = "en"
    prohibited_claims: list[str]
    connected_platform: str = "facebook_page"
    fb_page_id: str | None = None
    fb_page_name: str | None = None
    token_env_key: str = "FB_PAGE_ACCESS_TOKEN"
    updated_at: str = Field(default_factory=_now_utc)


CampaignObjective = Literal["awareness", "lead_gen", "product_education", "event_promotion"]
CampaignStatus = Literal["draft", "active", "completed"]


class Campaign(BaseModel):
    model_config = _base_cfg

    id: str
    brand_id: str
    name: str
    objective: CampaignObjective
    audience: str
    start_date: str
    end_date: str
    themes: list[str]
    status: CampaignStatus = "draft"
    created_at: str = Field(default_factory=_now_utc)


PostFormat = Literal["text", "photo", "reel", "video"]
ContentStatus = Literal["draft", "approved", "rejected", "scheduled", "published", "exported", "failed"]


class ContentItem(BaseModel):
    model_config = _base_cfg

    id: str
    campaign_id: str
    brand_id: str
    platform: str = "facebook_page"
    post_format: PostFormat
    theme: str
    caption: str
    hashtags: list[str]
    creative_brief: str
    asset_ref: str | None = None
    licensing_confirmed: bool = False
    scheduled_at: str | None = None
    status: ContentStatus = "draft"
    checklist_passed: bool = False
    checklist_violations: list[str] = Field(default_factory=list)
    approval_by: str | None = None
    approval_at: str | None = None
    rejection_reason: str | None = None
    idempotency_key: str
    fb_composite_post_id: str | None = None
    api_version: str = "v27.0"
    last_error: str | None = None
    retry_count: int = 0
    created_at: str = Field(default_factory=_now_utc)
    updated_at: str = Field(default_factory=_now_utc)


CommentClass = Literal["praise", "question", "buying_intent", "complaint", "spam", "risk"]
Priority = Literal["low", "medium", "high"]
ReplyStatus = Literal["pending_approval", "approved", "rejected", "sent", "exported"]
DataSourceEngagement = Literal["official_api", "sample_demo"]


class EngagementItem(BaseModel):
    model_config = _base_cfg

    id: str
    content_item_id: str | None = None
    fb_composite_post_id: str | None = None
    platform_comment_id: str | None = None
    comment_text: str
    classification: CommentClass | None = None
    priority: Priority | None = None
    suggested_reply: str | None = None
    reply_status: ReplyStatus = "pending_approval"
    approved_by: str | None = None
    data_source: DataSourceEngagement
    created_at: str = Field(default_factory=_now_utc)


DataSourceMetric = Literal["official_api", "synthetic_demo"]


class MetricSnapshot(BaseModel):
    model_config = _base_cfg

    id: str
    content_item_id: str | None = None
    fb_composite_post_id: str
    metric_name: str
    metric_value: float
    api_version: str = "v27.0"
    data_source: DataSourceMetric
    captured_at: str


AuditResult = Literal["ok", "blocked", "failed"]


class AuditEvent(BaseModel):
    model_config = _base_cfg

    id: str
    actor: str
    action: str
    object_type: str
    object_id: str
    result: AuditResult
    details: dict = Field(default_factory=dict)
    created_at: str = Field(default_factory=_now_utc)


# ── LLM structured output schemas ─────────────────────────────────────────────

_llm_cfg = ConfigDict(str_strip_whitespace=True, extra="forbid")


class CalendarSlot(BaseModel):
    model_config = _llm_cfg

    theme: str
    post_format: PostFormat
    scheduled_date: str          # ISO-8601 date string, e.g. "2027-01-10"
    brief: str


class CalendarPlan(BaseModel):
    model_config = _llm_cfg

    slots: Annotated[list[CalendarSlot], Field(min_length=5)]


class DraftPost(BaseModel):
    model_config = _llm_cfg

    caption: str
    hashtags: list[str]
    creative_brief: str
