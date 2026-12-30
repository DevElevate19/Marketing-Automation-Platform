from __future__ import annotations

import re

from core.schemas import BrandProfile, ContentItem

# ── prohibited claims ─────────────────────────────────────────────────────────

def check_prohibited_claims(caption: str, brand: BrandProfile) -> list[str]:
    """
    Return a violation string for every prohibited claim phrase found in caption.
    Matching is case-insensitive and collapses runs of whitespace/punctuation so
    minor formatting differences don't create false negatives.
    """
    # Normalise caption: lowercase, collapse whitespace
    normalised = re.sub(r"\s+", " ", caption.lower())
    violations: list[str] = []
    for claim in brand.prohibited_claims:
        needle = re.sub(r"\s+", " ", claim.lower())
        if needle in normalised:
            violations.append(f"Prohibited claim detected: '{claim}'")
    return violations


# ── catalog prices & discount claims ─────────────────────────────────────────

# Matches: ₹349, Rs 349, Rs. 349, INR 349, ₹1,299  (with optional comma separators)
_PRICE_RE = re.compile(
    r"(?:₹|Rs\.?\s*|INR\s*)([\d,]+(?:\.\d+)?)",
    re.IGNORECASE,
)

# Ungrounded discount / offer patterns
_DISCOUNT_RE = re.compile(
    r"\b(\d+\s*%\s*off|flat\s+(?:₹|Rs\.?\s*|INR\s*)[\d,]+\s*off"
    r"|buy\s+\d+\s+get\s+\d+|bogo|free\s+shipping)\b",
    re.IGNORECASE,
)


def _parse_amount(raw: str) -> float:
    """Strip commas and convert to float."""
    return float(raw.replace(",", ""))


def check_catalog_prices_and_offers(caption: str, brand: BrandProfile) -> list[str]:
    """
    Flag any INR price in caption that is not in the brand's product catalogue,
    and flag ungrounded discount/offer language.
    """
    catalog_prices = {p.price_inr for p in brand.products_services}
    catalog_notes = " ".join(p.notes.lower() for p in brand.products_services)
    violations: list[str] = []

    for match in _PRICE_RE.finditer(caption):
        amount = _parse_amount(match.group(1))
        if amount not in catalog_prices:
            sorted_prices = sorted(int(p) if p == int(p) else p for p in catalog_prices)
            violations.append(
                f"Ungrounded INR price {match.group(0).strip()} not in brand catalog "
                f"{sorted_prices}"
            )

    for match in _DISCOUNT_RE.finditer(caption):
        phrase = match.group(0).strip().lower()
        # Allow if the exact phrase appears in product notes
        if phrase not in catalog_notes:
            violations.append(
                f"Ungrounded discount/offer claim detected: '{match.group(0).strip()}'"
            )

    return violations


# ── platform limits ───────────────────────────────────────────────────────────

_CAPTION_MAX_CHARS = 5_000
_HASHTAG_MAX_COUNT = 10


def check_platform_limits(
    caption: str,
    hashtags: list[str],
    post_format: str = "text",
) -> list[str]:
    """
    Enforce Facebook Page content limits:
    - Caption must be non-empty and ≤ 5,000 characters.
    - At most 10 hashtags.
    - Every hashtag must start with '#' and contain no spaces.
    """
    violations: list[str] = []

    if not caption.strip():
        violations.append("Caption must not be empty.")

    if len(caption) > _CAPTION_MAX_CHARS:
        violations.append(
            f"Caption exceeds {_CAPTION_MAX_CHARS} characters "
            f"({len(caption)} chars)."
        )

    if len(hashtags) > _HASHTAG_MAX_COUNT:
        violations.append(
            f"Too many hashtags: {len(hashtags)} (max {_HASHTAG_MAX_COUNT})."
        )

    for tag in hashtags:
        if not tag.startswith("#"):
            violations.append(f"Hashtag missing leading '#': '{tag}'")
        elif " " in tag:
            violations.append(f"Hashtag contains spaces: '{tag}'")

    return violations


# ── licensing flag ────────────────────────────────────────────────────────────

def check_licensing_flag(item: ContentItem) -> list[str]:
    """
    Return a violation if the human has not confirmed asset licensing.
    """
    if not item.licensing_confirmed:
        return [
            "Asset licensing not confirmed. "
            "A human must review and confirm licensing before approval."
        ]
    return []


# ── combined runner ───────────────────────────────────────────────────────────

def run_all_checks(
    item: ContentItem,
    brand: BrandProfile,
) -> tuple[bool, list[str]]:
    """
    Run all four rule checks and return (passed, violations).
    passed is True only when violations is empty.
    """
    violations: list[str] = []
    violations += check_prohibited_claims(item.caption, brand)
    violations += check_catalog_prices_and_offers(item.caption, brand)
    violations += check_platform_limits(item.caption, item.hashtags, item.post_format)
    violations += check_licensing_flag(item)
    return (len(violations) == 0, violations)
