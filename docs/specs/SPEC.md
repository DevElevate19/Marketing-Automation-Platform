# SPEC.md — AI-Powered Marketing & Social Media Automation MVP

## 1. Project Overview
- **Problem Statement:** IGPT Applied AI Club Hackathon — PS 03 (AI-Powered Marketing & Social Media Automation)
- **Submission Deadline:** January 5, 2027
- **Goal:** Working single-platform, human-in-the-loop end-to-end MVP for a small business (brand profile → campaign → 5+ post content calendar → editable drafts → checklist → human approval → schedule/publish or export → comment triage → performance dashboard + audit log) at **$0 operating cost**.
- **Architecture Style:** Lean modular monolith in Python 3.13 + SQLite + Streamlit UI (no `content_gen/` legacy folder, no vector DB in MVP).

## 2. Locked Platform & API Rules
- **Selected Platform:** Facebook Pages only (`META_GRAPH_VERSION=v27.0`, launched Nov 4, 2026)
- **Access Mode:** Development Mode / Standard Access (own test Page only; no App Review or Business Verification required for app-role users).
- **Required Permissions:** `pages_show_list`, `business_management`, `pages_manage_posts`, `pages_read_engagement`, `pages_manage_engagement`.
- **Publishing Modes (`PUBLISH_MODE`):**
  - `export` (default / fallback): Platform-ready JSON + CSV bundle containing captions, hashtags, creative briefs, asset checklist, and target schedule times.
  - `live`: Official Graph API `v27.0` calls using `FB_PAGE_ID` and non-expiring `FB_PAGE_ACCESS_TOKEN` loaded strictly from `.env`.
- **Key Endpoints (`https://graph.facebook.com/v27.0`):**
  - Publish / schedule post: `POST /{page-id}/feed` (`message`, optional `link`, optional `published=false` + integer UTC `scheduled_publish_time`). Returns composite ID `{page-id}_{post-id}`.
  - Photos: `POST /{page-id}/photos` (up to 10 MB; attach unpublished photos via `attached_media[i]={"media_fbid": id}`).
  - Reels: `POST /{page-id}/video_reels` (MP4, 9:16, 3–90s, min 720p, cap 30 Reels/24h).
  - Scheduling window (enforced in code): **10 minutes to 30 days** ahead (29 days max for Reels).
  - AI disclosure (optional on edit endpoints): `is_ai_generated` boolean (`POST /{post-id}` or `POST /{page-post-id}` for posts created by this app).
  - Read comments: `GET /{object-id}/comments?fields=from,message&filter=stream`
  - Reply to comment: `POST /{object-id}/comments` with `message` using the **Page token** (never User token).
- **Active Insights Metrics (do NOT use deprecated metrics):**
  - Use: `page_total_media_view_unique`, `post_total_media_view_unique`, `page_media_view`, `post_media_view`, `page_follows` (and `post_engagements` for synthetic demo records).
  - Deprecated / excluded: `page_impressions*`, `post_impressions*`, `page_fans*`, `total_video_consumption_rate`.
- **Rate Limits & Error Handling:**
  - Respect `x-app-usage` JSON header; throttle proactively and apply exponential backoff on HTTP `429` (codes `4` app-level, `32` / `80001` Page-level).
  - Treat HTTP `400` error code `190` as an invalid/expired token and surface a clear fallback prompt to switch to `PUBLISH_MODE=export`.
- **Hard Platform Limits:** Cannot post to personal profiles (deprecated 2018) or Groups (removed Apr 2024); cannot edit posts not created by this app.

## 3. Free ($0) LLM Stack
- **Primary:** Gemini API via `google-genai` SDK (`LLM_PROVIDER=gemini`, `GEMINI_MODEL=gemini-3.5-flash-lite` for dev/testing; `gemini-3.8-flash` optional for showcase runs).
- **Backup #1:** OpenRouter `:free` models via `OPENROUTER_API_KEY` (20 RPM / 50 RPD unfunded).
- **Offline Fallback:** `LLM_PROVIDER=mock` deterministic generator so the live demo works without Wi-Fi or quota.
- **Data Rule:** Use **synthetic/demo brand data only** on free-tier LLM endpoints (no real customer PII).

## 4. Environment Variables (`.env`, gitignored)
```env
LLM_PROVIDER=gemini
GEMINI_API_KEY=
GEMINI_MODEL=gemini-3.5-flash-lite
OPENROUTER_API_KEY=
FB_PAGE_ID=
FB_PAGE_ACCESS_TOKEN=
META_GRAPH_VERSION=v27.0
PUBLISH_MODE=export
DB_PATH=app.db
```
- `.env.example` keeps the same keys with blank values and is safe to commit.
- Never hardcode secrets or store raw tokens in SQLite.

## 5. SQLite Data Layer (6 Core Entities)
Enable `PRAGMA foreign_keys = ON;`. Store `products_services`, `prohibited_claims`, `themes`, `hashtags`, `checklist_violations`, and `details` as JSON strings mapped to Pydantic v2 types in `core/schemas.py`.

```sql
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
```

*Demo-data mapping note:* `post_id` in `data/demo/sample_comments.json` and `data/demo/sample_metrics.json` maps to `fb_composite_post_id`, with `content_item_id` left `NULL` when not tied to a generated draft.

## 6. Target Repository Layout (`Marketing-Automation_2\`)
```text
Marketing-Automation_2\
├── .env                  # local secrets (gitignored)
├── .env.example          # blank template (committed)
├── .gitignore            # .env, *.db, __pycache__/
├── requirements.txt
├── app.py                # Streamlit UI (6 tabs matching PS 3 user journey)
├── README.md
├── docs\
│   ├── specs\SPEC.md
│   └── eval_report.md
├── data\demo\
│   ├── brand_profile.json
│   ├── sample_comments.json
│   └── sample_metrics.json
├── core\schemas.py       # Pydantic v2 models + LLM structured schemas
├── storage\store.py      # SQLite init, CRUD, append-only audit triggers
├── adapters\llm.py       # Gemini + OpenRouter + mock fallback + 429 retry
├── pipeline\generator.py # Brand grounding -> >=5 slot calendar -> draft posts
├── checks\rules.py       # Banned claims, catalog prices, limits, licensing flag
├── checks\workflow.py    # Edit / approve / reject transitions + audit logging
├── publishing\scheduler.py  # Approved-only guard, 10m-30d window, idempotency
├── publishing\facebook.py   # Live Graph API v27.0 + JSON/CSV export bundle
├── engagement\triage.py  # Comment ingest, 6-class triage, pending-approval replies
├── analytics\metrics.py  # Snapshot ingest, KPIs, next-experiment recommendations
└── tests\
    ├── test_storage.py
    └── test_mvp.py
```

## 7. Core End-to-End Workflow (8 PS 3 Steps)
1. **Brand Profile:** Capture business description, audience, products/services with exact prices, tone, language, prohibited claims, and optional Facebook Page link.
2. **Campaign Setup:** Objective (`awareness`, `lead_gen`, `product_education`, `event_promotion`), audience, dates, themes.
3. **Content Plan:** AI proposes **at least 5 post slots** (theme, format, scheduled date, brief); user can edit before generating/approving.
4. **Content Creation:** Generate editable captions, hashtags, and creative briefs grounded in `BrandProfile`.
5. **Validation & Human Approval:**
   - Automated checks: prohibited claims, ungrounded prices/numbers vs. catalog, platform character/hashtag limits, licensing confirmation flag.
   - Any edit resets status to `draft` and re-runs checks.
   - Approval (`draft` → `approved` / `rejected`) blocked when checklist fails; every transition writes an `AuditEvent`.
6. **Schedule / Publish / Export:** Only `approved` items may be scheduled (10m–30d window) or published/exported. Retries check `idempotency_key` to prevent duplicate posts.
7. **Engagement Triage:** Ingest sample comments or live Page comments, classify (`praise`, `question`, `buying_intent`, `complaint`, `spam`, `risk`) + priority, draft a suggested reply saved strictly as `pending_approval`. Never auto-send replies.
8. **Performance Dashboard & Audit Log:** Summarize reach/views (`post_media_view`, `post_total_media_view_unique`) and engagement (`post_engagements`), highlight best/worst formats & themes, suggest 2–3 grounded next experiments (no virality guarantees), and display the append-only audit trail.

## 8. Out of Scope for MVP (Do Not Build Before Jan 5)
- Live integrations for X, Instagram, or YouTube.
- Auto-liking, auto-following, fake views, spam, or artificial engagement.
- Autonomous posting or replying without human approval.
- Guaranteeing reach, virality, or lead conversion.
- Vector RAG / `pgvector` / PostgreSQL migrations / Alembic.
- Multimodal video repurposing (MuSA / REGen / FFmpeg cutting), C2PA signing, Bayesian MMM (Meridian), competitor scraping, or webhook mTLS hosting (document all as future roadmap items in `README.md`).

## 9. Required Tests & Hackathon Deliverables
- **Pytest checks (`tests/test_storage.py` & `tests/test_mvp.py`):**
  1. Brand save/load round-trip from `data/demo/brand_profile.json`.
  2. Idempotent comment upsert on `platform_comment_id`.
  3. `UPDATE` and `DELETE` on `audit_events` raise `sqlite3.IntegrityError`.
  4. Draft containing a prohibited claim fails checklist and blocks approval.
  5. Draft citing a wrong/ungrounded catalog price fails checklist.
  6. Scheduling or publishing an unapproved (`draft`) item is blocked.
  7. Duplicate `idempotency_key` retry does not double-publish.
- **Submission Deliverables (by Jan 5, 2027):** Working local Streamlit demo, simple architecture diagram, `README.md` (setup, `.env.example`, known limitations), safe `data/demo/` dataset, `docs/eval_report.md` (inputs, outputs, failure cases, checks), and 5–7 minute live demo + pitch deck.