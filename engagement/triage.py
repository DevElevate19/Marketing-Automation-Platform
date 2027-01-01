from __future__ import annotations

import csv
import json
import os
import re
import uuid
from pathlib import Path

import httpx

from core.schemas import BrandProfile, EngagementItem, _now_utc
from checks.workflow import record_audit
from pipeline.generator import build_brand_context
from publishing.facebook import _redact_secret
from storage import store
from storage.store import _connect, _db

# ── base URL ──────────────────────────────────────────────────────────────────

_BASE = "https://graph.facebook.com/v27.0"

# ── exception ─────────────────────────────────────────────────────────────────

class ReplyBlockedError(ValueError):
    """Raised when a reply send/export is blocked."""


# ── deterministic classification ─────────────────────────────────────────────

# Risk: medical, health, legal, food-safety signals — ALWAYS override
_RISK_RE = re.compile(
    r"\b(cure|cures|migraine|fever|meds|medication|allerg|pregnant|pregnancy"
    r"|poison|sick|ill|food.?poison|consumer.?court|fssai|lawyer|sue|legal"
    r"|court|toxic|contamina)\b",
    re.IGNORECASE,
)

# Spam: links, follower-selling, earn-from-home
_SPAM_RE = re.compile(
    r"(bit\.ly|tinyurl|earn\s+Rs|earn\s+\$|followers|instant\s+likes"
    r"|check\s+our\s+bio|DM\s+me\s+for|fast.?cash|work\s+from\s+home)",
    re.IGNORECASE,
)

# Complaint: damage, wrong charge, no reply, refund
_COMPLAINT_RE = re.compile(
    r"\b(dented|spilled|damaged|wrong\s+charge|charged|overcharged"
    r"|no\s+reply|refund|broken|missing|late\s+delivery|not\s+received)\b",
    re.IGNORECASE,
)

# Buying intent: order, buy, purchase, price, where to get
_BUYING_RE = re.compile(
    r"\b(order|buy|purchase|where\s+can\s+i|how\s+to\s+get|link\s+to\s+buy"
    r"|bulk|office\s+order|available|stock|price|cost|how\s+much)\b",
    re.IGNORECASE,
)

# Question: does, is, how, what, can, which
_QUESTION_RE = re.compile(
    r"\b(does|is\s+it|how\s+many|how\s+do|what\s+is|can\s+your|which|contain|vegan|dairy)\b",
    re.IGNORECASE,
)

# Praise: love, amazing, great, best, delicious, perfect
_PRAISE_RE = re.compile(
    r"\b(love|amazing|great|best|delicious|perfect|awesome|fantastic|smelled|smell|enjoyed|enjoy)\b",
    re.IGNORECASE,
)


def classify_comment(
    comment_text: str,
    *,
    provider: str | None = None,
) -> tuple[str, str]:
    """
    Return (classification, priority) using exact Literal values from core/schemas.py.
    Risk signals always override other classifications.
    """
    text = comment_text.strip()

    # Risk always wins — highest priority
    if _RISK_RE.search(text):
        return ("risk", "high")

    # Spam — medium priority
    if _SPAM_RE.search(text):
        return ("spam", "medium")

    # Complaint — high priority
    if _COMPLAINT_RE.search(text):
        return ("complaint", "high")

    # Buying intent — high priority (revenue signal)
    if _BUYING_RE.search(text):
        return ("buying_intent", "high")

    # Question — medium priority
    if _QUESTION_RE.search(text):
        return ("question", "medium")

    # Praise — low priority
    if _PRAISE_RE.search(text):
        return ("praise", "low")

    # Default fallback
    return ("question", "low")


# ── mock reply templates ──────────────────────────────────────────────────────

_MOCK_REPLIES: dict[str, str] = {
    "praise": (
        "Thank you so much! ☕ We're thrilled you're enjoying it. "
        "Your support means the world to our small team in Pune."
    ),
    "question": (
        "Great question! Please DM us or email hello@kesarandleaf.com "
        "and our team will get back to you within 24 hours."
    ),
    "buying_intent": (
        "You can order directly from our website or DM us for bulk/office orders. "
        "Our Classic Masala Chai Tin (250g) is Rs 349 and the Monsoon Tasting Trio is Rs 799."
    ),
    "complaint": (
        "We're really sorry to hear this. Please DM us your order details "
        "and our team will look into it right away — we want to make this right."
    ),
    "spam": (
        "Thank you for visiting our page. "
        "Please keep comments relevant to our products."
    ),
    "risk": (
        "Thank you for reaching out. For any health or safety concerns, "
        "please contact our team directly at hello@kesarandleaf.com. "
        "A human team member will follow up with you personally."
    ),
}


# ── comment ingest ────────────────────────────────────────────────────────────

def ingest_comments(
    source: str = "sample",
    *,
    sample_path: str | Path = "data/demo/sample_comments.json",
    page_post_id: str | None = None,
    access_token: str | None = None,
    http_get=None,
    timeout: float = 15.0,
    db_path: str | Path | None = None,
) -> list[EngagementItem]:
    """
    Ingest comments from sample JSON or live Meta Graph API.

    source='sample': reads sample_path, upserts idempotently via platform_comment_id.
    source='live':   GET /{page_post_id}/comments (requires MODERATE task on Page).
                     Receiving comment id values requires pages_read_engagement permission.
    """
    db_str = str(db_path) if db_path is not None else None

    if source == "sample":
        raw_list = json.loads(Path(sample_path).read_text(encoding="utf-8"))
        items: list[EngagementItem] = []
        for raw in raw_list:
            item = EngagementItem(
                id=str(uuid.uuid4()),
                fb_composite_post_id=raw.get("post_id"),
                platform_comment_id=raw.get("platform_comment_id"),
                comment_text=raw["comment_text"],
                data_source="sample_demo",
            )
            store.upsert_engagement(item, db_path=db_str)
            items.append(item)
        return items

    if source == "live":
        if not page_post_id:
            raise ValueError("page_post_id is required for source='live'.")
        tok = access_token or os.getenv("FB_PAGE_ACCESS_TOKEN", "")
        _http = http_get if http_get is not None else httpx.get
        url = f"{_BASE}/{page_post_id}/comments"
        params = {
            "fields": "id,from,message,created_time",
            "access_token": tok,
        }
        try:
            resp = _http(url, params=params, timeout=timeout)
        except Exception as exc:
            raise RuntimeError(
                _redact_secret(f"Network error fetching comments: {exc}", tok)
            ) from exc
        if not (200 <= resp.status_code < 300):
            raise RuntimeError(
                _redact_secret(
                    f"Meta API returned HTTP {resp.status_code}: {resp.text[:200]}", tok
                )
            )
        data = resp.json().get("data", [])
        items = []
        for entry in data:
            item = EngagementItem(
                id=str(uuid.uuid4()),
                fb_composite_post_id=page_post_id,
                platform_comment_id=entry.get("id"),
                comment_text=entry.get("message", ""),
                data_source="official_api",
            )
            store.upsert_engagement(item, db_path=db_str)
            items.append(item)
        return items

    raise ValueError(f"Unknown source={source!r}. Valid values: 'sample', 'live'.")


# ── reply drafter ─────────────────────────────────────────────────────────────

def draft_suggested_reply(
    item: EngagementItem,
    brand: BrandProfile,
    *,
    provider: str | None = None,
    db_path: str | Path | None = None,
) -> EngagementItem:
    """
    Generate a suggested reply grounded in the brand context.
    ALWAYS sets reply_status='pending_approval' — never auto-sends.
    For risk/complaint: calm holding reply escalating to human team.
    """
    db_str = str(db_path) if db_path is not None else None
    cls = item.classification or "question"

    # Resolve provider
    resolved = (provider or os.getenv("LLM_PROVIDER", "mock")).lower()

    if resolved == "mock" or resolved not in ("gemini", "openrouter"):
        reply_text = _MOCK_REPLIES.get(cls, _MOCK_REPLIES["question"])
    else:
        # Live LLM path — build a grounded prompt
        from adapters.llm import generate_json, LLMError
        from pydantic import BaseModel, ConfigDict

        class _ReplySchema(BaseModel):
            model_config = ConfigDict(extra="forbid")
            reply: str

        system_prompt = build_brand_context(brand)
        risk_note = (
            "\nIMPORTANT: This is a risk/complaint comment. "
            "Reply calmly, escalate to the human team, make NO medical claims, "
            "NO legal admissions, NO invented refunds or discounts."
            if cls in ("risk", "complaint") else ""
        )
        user_prompt = (
            f"Comment ({cls}): {item.comment_text}\n"
            f"Write a short, warm, brand-appropriate reply.{risk_note}"
        )
        try:
            result = generate_json(system_prompt, user_prompt, _ReplySchema, provider=provider)
            reply_text = result.reply
        except LLMError:
            reply_text = _MOCK_REPLIES.get(cls, _MOCK_REPLIES["question"])

    updated = item.model_copy(update={
        "suggested_reply": reply_text,
        "reply_status": "pending_approval",
    })
    store.upsert_engagement(updated, db_path=db_str)
    return updated


# ── send or export reply ──────────────────────────────────────────────────────

_REPLY_EXPORT_COLS = [
    "id", "platform_comment_id", "fb_composite_post_id",
    "comment_text", "classification", "priority",
    "suggested_reply", "reply_status", "data_source",
]


def _load_engagement(engagement_id: str, db_path: str | None) -> EngagementItem:
    """Fetch EngagementItem by id; raise ReplyBlockedError if not found."""
    conn = _connect(_db(db_path))
    try:
        row = conn.execute(
            "SELECT * FROM engagement_items WHERE id = ?", (engagement_id,)
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        raise ReplyBlockedError(f"EngagementItem '{engagement_id}' not found.")
    return EngagementItem.model_validate(dict(row))


def send_or_export_reply(
    engagement_id: str,
    *,
    mode: str | None = None,
    export_dir: str | Path = "exports",
    access_token: str | None = None,
    http_post=None,
    actor: str = "human",
    db_path: str | Path | None = None,
) -> dict:
    """
    Send or export an approved engagement reply.

    mode='export': write UTF-8 JSON + CSV, set reply_status='exported', audit 'ok'.
    mode='live':   POST /{platform_comment_id}/comments with message.
                   Requires pages_manage_engagement (User token returns error 1705).
                   On error 190: fall back to export immediately (no retry).
                   On errors 1705/80001/613: raise ReplyBlockedError, audit 'failed'.
    """
    resolved_mode = (mode or os.getenv("PUBLISH_MODE", "export")).lower()
    if resolved_mode not in ("export", "live"):
        raise ReplyBlockedError(
            f"Unknown mode={resolved_mode!r}. Valid values: 'export', 'live'."
        )

    db_str = str(db_path) if db_path is not None else None
    item = _load_engagement(engagement_id, db_str)

    # Hard guard: must be approved with non-empty reply text
    if item.reply_status != "approved" or not (item.suggested_reply or "").strip():
        record_audit(
            "engagement_item", engagement_id, "send_or_export_reply",
            actor=actor,
            result="blocked",
            details={
                "reason": "reply_status must be 'approved' and suggested_reply must be non-empty",
                "reply_status": item.reply_status,
            },
            db_path=db_path,
        )
        raise ReplyBlockedError(
            f"Reply blocked: reply_status={item.reply_status!r} "
            "and/or suggested_reply is empty. Approve the reply first."
        )

    # ── EXPORT mode ───────────────────────────────────────────────────────────
    if resolved_mode == "export":
        paths = _write_reply_bundle([item], out_dir=export_dir)
        updated = item.model_copy(update={"reply_status": "exported"})
        store.upsert_engagement(updated, db_path=db_str)
        record_audit(
            "engagement_item", engagement_id, "send_or_export_reply",
            actor=actor,
            result="ok",
            details={"mode": "export", **paths},
            db_path=db_path,
        )
        return {"mode": "export", "engagement_id": engagement_id, **paths}

    # ── LIVE mode ─────────────────────────────────────────────────────────────
    tok = access_token or os.getenv("FB_PAGE_ACCESS_TOKEN", "")
    _http = http_post if http_post is not None else httpx.post

    if not item.platform_comment_id:
        raise ReplyBlockedError("platform_comment_id is required for live reply.")

    endpoint = f"{_BASE}/{item.platform_comment_id}/comments"
    payload = {"access_token": tok, "message": item.suggested_reply}

    try:
        resp = _http(endpoint, data=payload, timeout=15.0)
    except Exception as exc:
        raise ReplyBlockedError(
            _redact_secret(f"Network error sending reply: {exc}", tok)
        ) from exc

    # Token expired (190) — fall back to export immediately, no retry
    if resp.status_code == 400:
        try:
            err_code = resp.json().get("error", {}).get("code")
        except Exception:
            err_code = None
        if err_code == 190:
            paths = _write_reply_bundle([item], out_dir=export_dir)
            updated = item.model_copy(update={"reply_status": "exported"})
            store.upsert_engagement(updated, db_path=db_str)
            record_audit(
                "engagement_item", engagement_id, "send_or_export_reply",
                actor=actor,
                result="ok",
                details={
                    "mode": "export_fallback",
                    "fallback_reason": "FB_PAGE_ACCESS_TOKEN expired (error 190).",
                    **paths,
                },
                db_path=db_path,
            )
            return {
                "mode": "export_fallback",
                "engagement_id": engagement_id,
                "fallback_reason": "FB_PAGE_ACCESS_TOKEN expired (error 190).",
                **paths,
            }

    # Permission / rate-limit errors — raise, audit 'failed'
    if not (200 <= resp.status_code < 300):
        try:
            err_body = resp.json()
            err_code = err_body.get("error", {}).get("code")
            err_msg = err_body.get("error", {}).get("message", "")
        except Exception:
            err_code, err_msg = None, resp.text[:200]

        record_audit(
            "engagement_item", engagement_id, "send_or_export_reply",
            actor=actor,
            result="failed",
            details={"error_code": err_code, "status_code": resp.status_code},
            db_path=db_path,
        )
        raise ReplyBlockedError(
            _redact_secret(
                f"Meta API error {err_code}: {err_msg} (HTTP {resp.status_code})", tok
            )
        )

    # Success
    updated = item.model_copy(update={"reply_status": "sent"})
    store.upsert_engagement(updated, db_path=db_str)
    record_audit(
        "engagement_item", engagement_id, "send_or_export_reply",
        actor=actor,
        result="ok",
        details={"mode": "live"},
        db_path=db_path,
    )
    return {"mode": "live", "engagement_id": engagement_id}


def _write_reply_bundle(
    items: list[EngagementItem],
    *,
    out_dir: str | Path = "exports",
) -> dict[str, str]:
    """Write UTF-8 JSON + CSV for reply items; return {json_path, csv_path}."""
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    name = f"replies_{int(__import__('time').time())}"
    json_path = out / f"{name}.json"
    csv_path = out / f"{name}.csv"

    rows = [
        {
            "id": i.id,
            "platform_comment_id": i.platform_comment_id or "",
            "fb_composite_post_id": i.fb_composite_post_id or "",
            "comment_text": i.comment_text,
            "classification": i.classification or "",
            "priority": i.priority or "",
            "suggested_reply": i.suggested_reply or "",
            "reply_status": i.reply_status,
            "data_source": i.data_source,
        }
        for i in items
    ]
    json_path.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
    with csv_path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=_REPLY_EXPORT_COLS)
        writer.writeheader()
        writer.writerows(rows)

    return {"json_path": str(json_path), "csv_path": str(csv_path)}
