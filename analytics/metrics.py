from __future__ import annotations

import json
import os
import uuid
from pathlib import Path

import httpx

from core.schemas import ContentItem, MetricSnapshot
from publishing.facebook import _redact_secret
from storage import store

# ── base URL ──────────────────────────────────────────────────────────────────

_BASE = "https://graph.facebook.com/v27.0"

# ── metric constants ──────────────────────────────────────────────────────────

ACTIVE_POST_METRICS = (
    "post_media_view",
    "post_total_media_view_unique",
    "post_reactions_by_type_total",
    "post_activity_by_action_type",
)

DEPRECATED_METRICS = (
    "page_impressions",
    "post_impressions",
    "page_fans",
    "page_impressions_unique",
    "post_impressions_unique",
    "total_video_consumption_rate",
)


def validate_metric_names(metrics: list[str] | tuple[str, ...]) -> None:
    """Raise ValueError if any deprecated metric name is requested."""
    bad = [m for m in metrics if m in DEPRECATED_METRICS]
    if bad:
        raise ValueError(
            f"Deprecated metric(s) requested: {bad}. "
            f"Use active metrics instead: {list(ACTIVE_POST_METRICS)}"
        )


# ── metric ingest ─────────────────────────────────────────────────────────────

def ingest_metrics(
    source: str = "sample",
    *,
    sample_path: str | Path = "data/demo/sample_metrics.json",
    post_ids: list[str] | None = None,
    metrics: tuple[str, ...] = ACTIVE_POST_METRICS,
    access_token: str | None = None,
    http_get=None,
    timeout: float = 15.0,
    db_path: str | Path | None = None,
) -> list[MetricSnapshot]:
    """
    Ingest metric snapshots from sample JSON or live Meta Insights API.

    source='sample': reads sample_path, maps post_id → fb_composite_post_id,
                     tags data_source='synthetic_demo', persists via save_metrics.
    source='live':   validates metric names FIRST (raises ValueError on deprecated),
                     then queries GET /{post_id}/insights?metric=... for each post_id.
                     Tags data_source='official_api'.
                     If Meta returns empty data (common on Pages < 100 likes), returns []
                     cleanly — this is expected behaviour, not an error.
    """
    db_str = str(db_path) if db_path is not None else None

    if source == "sample":
        raw_list = json.loads(Path(sample_path).read_text(encoding="utf-8"))
        snapshots: list[MetricSnapshot] = []
        for raw in raw_list:
            snap = MetricSnapshot(
                id=str(uuid.uuid4()),
                fb_composite_post_id=raw["post_id"],
                metric_name=raw["metric_name"],
                metric_value=float(raw["metric_value"]),
                data_source="synthetic_demo",
                captured_at=raw["captured_at"],
            )
            snapshots.append(snap)
        store.save_metrics(snapshots, db_path=db_str)
        return snapshots

    if source == "live":
        validate_metric_names(metrics)   # raises ValueError before any HTTP call

        if not post_ids:
            raise ValueError("post_ids is required for source='live'.")

        tok = access_token or os.getenv("FB_PAGE_ACCESS_TOKEN", "")
        _http = http_get if http_get is not None else httpx.get
        metric_str = ",".join(metrics)
        all_snaps: list[MetricSnapshot] = []

        for post_id in post_ids:
            url = f"{_BASE}/{post_id}/insights"
            params = {"metric": metric_str, "access_token": tok}
            try:
                resp = _http(url, params=params, timeout=timeout)
            except Exception as exc:
                raise RuntimeError(
                    _redact_secret(f"Network error fetching insights: {exc}", tok)
                ) from exc
            if not (200 <= resp.status_code < 300):
                raise RuntimeError(
                    _redact_secret(
                        f"Meta Insights API HTTP {resp.status_code}: {resp.text[:200]}", tok
                    )
                )
            data = resp.json().get("data", [])
            # Empty data is normal for Pages with < 100 likes — return [] cleanly
            if not data:
                continue
            for entry in data:
                snap = MetricSnapshot(
                    id=str(uuid.uuid4()),
                    fb_composite_post_id=post_id,
                    metric_name=entry.get("name", ""),
                    metric_value=float(entry.get("values", [{}])[0].get("value", 0)),
                    data_source="official_api",
                    captured_at=entry.get("values", [{}])[0].get("end_time", ""),
                )
                all_snaps.append(snap)

        if all_snaps:
            store.save_metrics(all_snaps, db_path=db_str)
        return all_snaps

    raise ValueError(f"Unknown source={source!r}. Valid values: 'sample', 'live'.")


# ── KPI computation ───────────────────────────────────────────────────────────

def compute_kpis(
    campaign_id: str | None = None,
    *,
    source_filter: str | None = None,
    db_path: str | Path | None = None,
) -> dict:
    """
    Compute reach, engagement, and format/theme breakdowns from saved MetricSnapshots.

    NOTE: daily *_unique metrics (e.g. post_total_media_view_unique) must NOT be
    summed across multiple days in live multi-day reports — unique counts are not
    additive. This dashboard sums them only for synthetic/demo data comparisons.

    Returns: total_views, total_unique_viewers, total_engagements, engagement_rate,
             by_format, by_theme, top_format, bottom_format, top_theme, bottom_theme,
             data_sources, mixed_sources, row_count, notes.
    """
    db_str = str(db_path) if db_path is not None else None
    all_snaps = store.query_metrics(db_path=db_str)

    if source_filter:
        all_snaps = [s for s in all_snaps if s.data_source == source_filter]

    if not all_snaps:
        return {
            "total_views": 0,
            "total_unique_viewers": 0,
            "total_engagements": 0,
            "engagement_rate": 0.0,
            "by_format": {},
            "by_theme": {},
            "top_format": None,
            "bottom_format": None,
            "top_theme": None,
            "bottom_theme": None,
            "data_sources": [],
            "mixed_sources": False,
            "row_count": 0,
            "notes": "No metric data found. Ingest sample or live metrics first.",
        }

    # Build post_id → (format, theme) lookup from sample_metrics.json structure
    # For live data, format/theme may not be available — default to "unknown"
    _post_meta: dict[str, dict[str, str]] = {}
    try:
        raw_list = json.loads(
            (Path("data/demo/sample_metrics.json")).read_text(encoding="utf-8")
        )
        for r in raw_list:
            _post_meta[r["post_id"]] = {
                "format": r.get("format", "unknown"),
                "theme": r.get("theme", "unknown"),
            }
    except Exception:
        pass

    # Aggregate
    total_views = 0.0
    total_unique = 0.0
    total_eng = 0.0
    by_format: dict[str, dict[str, float]] = {}
    by_theme: dict[str, dict[str, float]] = {}
    data_sources: set[str] = set()

    for snap in all_snaps:
        data_sources.add(snap.data_source)
        meta = _post_meta.get(snap.fb_composite_post_id, {"format": "unknown", "theme": "unknown"})
        fmt = meta["format"]
        thm = meta["theme"]

        if snap.metric_name == "post_media_view":
            total_views += snap.metric_value
            by_format.setdefault(fmt, {"views": 0.0, "unique": 0.0, "engagements": 0.0})
            by_format[fmt]["views"] += snap.metric_value
            by_theme.setdefault(thm, {"views": 0.0, "unique": 0.0, "engagements": 0.0})
            by_theme[thm]["views"] += snap.metric_value

        elif snap.metric_name == "post_total_media_view_unique":
            total_unique += snap.metric_value
            by_format.setdefault(fmt, {"views": 0.0, "unique": 0.0, "engagements": 0.0})
            by_format[fmt]["unique"] += snap.metric_value
            by_theme.setdefault(thm, {"views": 0.0, "unique": 0.0, "engagements": 0.0})
            by_theme[thm]["unique"] += snap.metric_value

        elif snap.metric_name == "post_engagements":
            total_eng += snap.metric_value
            by_format.setdefault(fmt, {"views": 0.0, "unique": 0.0, "engagements": 0.0})
            by_format[fmt]["engagements"] += snap.metric_value
            by_theme.setdefault(thm, {"views": 0.0, "unique": 0.0, "engagements": 0.0})
            by_theme[thm]["engagements"] += snap.metric_value

    eng_rate = round(total_eng / total_views, 4) if total_views > 0 else 0.0

    # Rank by engagement rate per format/theme
    def _eng_rate(d: dict[str, float]) -> float:
        return d["engagements"] / d["views"] if d["views"] > 0 else 0.0

    top_format = max(by_format, key=lambda k: _eng_rate(by_format[k])) if by_format else None
    bottom_format = min(by_format, key=lambda k: _eng_rate(by_format[k])) if by_format else None
    top_theme = max(by_theme, key=lambda k: _eng_rate(by_theme[k])) if by_theme else None
    bottom_theme = min(by_theme, key=lambda k: _eng_rate(by_theme[k])) if by_theme else None

    sources_list = sorted(data_sources)
    mixed = len(data_sources) > 1 and source_filter is None

    return {
        "total_views": int(total_views),
        "total_unique_viewers": int(total_unique),
        "total_engagements": int(total_eng),
        "engagement_rate": eng_rate,
        "by_format": by_format,
        "by_theme": by_theme,
        "top_format": top_format,
        "bottom_format": bottom_format,
        "top_theme": top_theme,
        "bottom_theme": bottom_theme,
        "data_sources": sources_list,
        "mixed_sources": mixed,
        "row_count": len(all_snaps),
        "notes": (
            "WARNING: post_total_media_view_unique values are NOT additive across days. "
            "Do not sum unique-viewer counts across multiple days in live reports."
        ),
    }


# ── experiment recommendations ────────────────────────────────────────────────

def recommend_experiments(
    kpis: dict,
    content_items: list[ContentItem] | None = None,
) -> list[dict]:
    """
    Return 2–3 grounded experiment recommendations based on observed KPI numbers.
    Zero virality guarantees or fabricated lift percentages.
    """
    if kpis.get("row_count", 0) == 0:
        return [
            {
                "title": "Establish a baseline with sample data",
                "hypothesis": "Without real performance data, we cannot identify what works.",
                "action": "Run ingest_metrics(source='sample') to load demo data, "
                          "then re-run compute_kpis() to see format and theme breakdowns.",
                "metric_to_watch": "post_media_view, post_engagements",
                "grounded_in": "No data available yet.",
            },
            {
                "title": "Connect live Meta Insights",
                "hypothesis": "Live data will reveal actual audience behaviour on your Page.",
                "action": "Set FB_PAGE_ACCESS_TOKEN and FB_PAGE_ID in .env, "
                          "then call ingest_metrics(source='live', post_ids=[...]).",
                "metric_to_watch": "post_total_media_view_unique, post_engagements",
                "grounded_in": "No data available yet.",
            },
        ]

    top_fmt = kpis.get("top_format")
    bot_fmt = kpis.get("bottom_format")
    top_thm = kpis.get("top_theme")
    bot_thm = kpis.get("bottom_theme")
    eng_rate = kpis.get("engagement_rate", 0.0)
    total_views = kpis.get("total_views", 0)

    experiments: list[dict] = []

    if top_fmt and bot_fmt and top_fmt != bot_fmt:
        top_rate = round(
            kpis["by_format"][top_fmt]["engagements"] / kpis["by_format"][top_fmt]["views"], 4
        ) if kpis["by_format"][top_fmt]["views"] > 0 else 0.0
        bot_rate = round(
            kpis["by_format"][bot_fmt]["engagements"] / kpis["by_format"][bot_fmt]["views"], 4
        ) if kpis["by_format"][bot_fmt]["views"] > 0 else 0.0
        experiments.append({
            "title": f"Shift budget from '{bot_fmt}' toward '{top_fmt}' format",
            "hypothesis": (
                f"'{top_fmt}' posts achieved an engagement rate of {top_rate} "
                f"vs {bot_rate} for '{bot_fmt}'. "
                "Producing more of the higher-performing format may improve overall engagement."
            ),
            "action": (
                f"Plan 2 additional '{top_fmt}' posts in the next campaign "
                f"and reduce '{bot_fmt}' posts by 1."
            ),
            "metric_to_watch": "post_engagements / post_media_view",
            "grounded_in": f"Observed from {kpis['row_count']} metric rows in this dataset.",
        })

    if top_thm and bot_thm and top_thm != bot_thm:
        experiments.append({
            "title": f"Double down on '{top_thm}' theme content",
            "hypothesis": (
                f"'{top_thm}' theme outperformed '{bot_thm}' on engagement rate. "
                "Increasing content in the stronger theme may sustain audience interest."
            ),
            "action": (
                f"Add at least 2 '{top_thm}' slots to the next content calendar "
                f"and test a new angle within that theme."
            ),
            "metric_to_watch": "post_engagements",
            "grounded_in": f"Based on {kpis['row_count']} rows; overall engagement rate: {eng_rate}.",
        })

    # Always add a reach experiment if we have view data
    if total_views > 0:
        experiments.append({
            "title": "Test posting time variation",
            "hypothesis": (
                f"Current posts reached {total_views:,} total views. "
                "Shifting post times to early morning (7–9 AM IST) or evening (7–9 PM IST) "
                "may reach more of the target audience (young professionals, 20–35)."
            ),
            "action": (
                "Schedule 2 posts at 8 AM IST and 2 posts at 8 PM IST in the next sprint "
                "and compare post_media_view counts."
            ),
            "metric_to_watch": "post_media_view, post_total_media_view_unique",
            "grounded_in": f"Total views observed: {total_views:,}. No virality guarantee.",
        })

    return experiments[:3]
