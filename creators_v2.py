"""Creators v2 + Free blur helpers (pure functions, no DB). Used by main.py.

Rule of thumb from the blur research (work/launch/blur_research.md): show the signal, lock the answer.
Everything here runs on the server; a locked value is never sent, only a placeholder or a coarse bucket."""
from __future__ import annotations

import math
import os
from typing import Optional


def flag(name: str) -> bool:
    """Read at call time so a Render env change + restart (or a test) flips it without code changes."""
    return os.getenv(name, "false").strip().lower() in ("1", "true", "yes", "on")


def creators_v2_enabled() -> bool:
    return flag("CREATORS_V2_ENABLED")


def free_blur_enabled() -> bool:
    return flag("FREE_BLUR_ENABLED")


# ---------------------------------------------------------------- unlock offer (env-configurable)
def unlock_variant_id() -> str:
    return (os.getenv("LS_UNLOCK_VARIANT_ID") or "").strip()


def unlock_product_ids() -> list[str]:
    return [x.strip() for x in (os.getenv("LS_UNLOCK_PRODUCT_ID") or "").split(",") if x.strip()]


def unlock_price_label() -> str:
    return (os.getenv("UNLOCK_PRICE_LABEL") or "$1").strip()


def unlock_pack_size() -> int:
    try:
        return max(1, min(100, int(os.getenv("UNLOCK_PACK_SIZE") or "1")))
    except ValueError:
        return 1


def unlock_kind() -> str:
    k = (os.getenv("UNLOCK_KIND") or "all").strip().lower()
    return k if k in ("creators", "suppliers", "all") else "all"


def is_unlock_item(variant_id, product_id=None) -> bool:
    v = str(variant_id or "").strip()
    if v and v == unlock_variant_id():
        return True
    p = str(product_id or "").strip()
    return bool(p) and p in unlock_product_ids()


def unlock_offer() -> dict:
    """What the UI shows on the unlock button. available=False hides the button (no variant configured)."""
    n = unlock_pack_size()
    return {
        "available": bool(unlock_variant_id()) and (free_blur_enabled() or creators_v2_enabled()),
        "price_label": unlock_price_label(),
        "pack_size": n,
        "kind": unlock_kind(),
        "label": (f"Unlock this product for {unlock_price_label()}" if n == 1
                  else f"Get {n} product unlocks for {unlock_price_label()}"),
    }


def kind_covers(have: str, need: str) -> bool:
    return have == "all" or have == need


# ---------------------------------------------------------------- masking
def mask_email(email: Optional[str]) -> Optional[str]:
    """"jane.doe@gmail.com" -> "j***@gmail.com". Domain kept (it's the signal: gmail vs an agency)."""
    if not email or "@" not in email:
        return None
    local, _, domain = email.strip().lower().partition("@")
    if not local or not domain:
        return None
    return f"{local[0]}***@{domain}"


def mask_handle(handle: Optional[str]) -> Optional[str]:
    """"kenzifigard" -> "ke•••••rd": enough to feel real, not enough to search for."""
    h = (handle or "").strip().lstrip("@")
    if not h:
        return None
    if len(h) <= 3:
        return h[0] + "••"
    keep = 2 if len(h) >= 6 else 1
    return h[:keep] + "•" * max(3, len(h) - keep * 2) + h[-keep:]


def round_count(n) -> Optional[int]:
    """Round to 2 significant figures (412,900 -> 410,000). Signal stays, the exact number doesn't."""
    try:
        v = float(n)
    except (TypeError, ValueError):
        return None
    if v <= 0:
        return 0
    digits = int(math.floor(math.log10(v))) + 1
    step = 10 ** max(0, digits - 2)
    return int(round(v / step) * step)


_BUCKETS = [(1_000_000, "$1M+"), (250_000, "$250K+"), (100_000, "$100K+"), (50_000, "$50K+"),
            (10_000, "$10K+"), (5_000, "$5K+"), (1_000, "$1K+"), (0, "Under $1K")]


def gmv_bucket(v) -> Optional[str]:
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    for floor, label in _BUCKETS:
        if x >= floor:
            return label
    return None


# ---------------------------------------------------------------- products: GMV blur
FREE_GMV_VISIBLE = 3

# Allow-list (2026-12-03): a blurred row keeps ONLY these columns; every other key is sent as null.
# A deny-list failed open whenever the importer added a column, and the inputs of the momentum score
# (creator_count, creator_conversion_pct, rating, ...) plus the exact score let anyone solve for
# revenue within ~7%. Add a column here only if it cannot reveal revenue, units or the score.
PRODUCT_FREE_COLUMNS = frozenset({
    "id", "tiktok_product_id", "product_name", "category", "tiktok_price", "price_min", "price_max",
    "thumbnail_url", "image_storage_url", "tiktok_product_url", "shop_name", "trend_phase",
    "gmv_growth_pct", "growth_source", "launch_date", "data_start_date", "data_end_date", "window_days",
    "gmv_7d_estimated", "commission_rate", "is_active", "first_seen_at", "created_at", "scraped_at",
    "virality_band",
})

# Score bands: the same cut points as /products/tier (hot 80+, rising 65-79, watch 50-64, pass <50).
_BANDS = [(80, "80+"), (65, "65-79"), (50, "50-64")]


def virality_band(score) -> Optional[str]:
    try:
        s = float(score)
    except (TypeError, ValueError):
        return None
    for floor, label in _BANDS:
        if s >= floor:
            return label
    return "<50"


def blur_product(p: dict) -> dict:
    """Copy of a product row for a locked (Free) view: only PRODUCT_FREE_COLUMNS keep their value, the
    exact virality_score becomes a band, revenue becomes a coarse bucket."""
    rev = p.get("revenue_window") if p.get("revenue_window") is not None else p.get("gmv_7d")
    band = p.get("virality_band") or virality_band(p.get("virality_score"))
    out = {k: (v if k in PRODUCT_FREE_COLUMNS else None) for k, v in p.items()}
    out["virality_score"] = None
    out["virality_band"] = band
    out["gmv_locked"] = True
    out["gmv_bucket"] = gmv_bucket(rev)
    return out


def blur_list(rows: list, visible: int = FREE_GMV_VISIBLE, unlocked_ids: set | None = None) -> list:
    """Free list: GMV on the first `visible` rows (server order), blurred after that, except products
    this user unlocked. Returns copies; the shared cache is never modified."""
    unlocked_ids = unlocked_ids or set()
    out = []
    for i, r in enumerate(rows):
        if i < visible or str(r.get("id")) in unlocked_ids:
            out.append(dict(r, gmv_locked=False, virality_band=r.get("virality_band") or virality_band(r.get("virality_score"))))
        else:
            out.append(blur_product(r))
    return out


# ---------------------------------------------------------------- creators
def lock_creator(c: dict, partial: bool) -> dict:
    """Free view of one creator. partial=True (the first 2 teaser rows): masked handle, rounded
    followers, masked email, views visible. partial=False: only whether an email exists."""
    has_email = bool(c.get("email"))
    base = {"locked": True, "has_email": has_email, "email": None, "best_video_url": None,
            "profile_url": None, "handle": None, "followers": None, "email_masked": None,
            "promo_views": None, "best_video_views": None, "promo_videos": None, "last_posted": None,
            "earns_commission": c.get("earns_commission"), "match": c.get("match")}
    if partial:
        base.update({
            "handle": mask_handle(c.get("handle")),
            "followers": round_count(c.get("followers")),
            "email_masked": mask_email(c.get("email")) if has_email else None,
            # research: video views visible, the top video link locked
            "promo_views": round_count(c.get("promo_views")),
            "best_video_views": round_count(c.get("best_video_views")),
            "promo_videos": c.get("promo_videos"),
        })
    return base


# Kalodata aggregate columns of the global /creators list that identify nobody (no handle, name, link
# or contact). Everything else in a creators row is dropped for Free.
CREATOR_LIST_FREE_COLUMNS = ("id", "creator_type", "niche", "category", "engagement_rate", "avg_views",
                             "gmv_total", "video_gmv", "live_gmv", "products_promoted", "product_count",
                             "conversion_rate", "data_end_date")


def lock_list_creator(row: dict, partial: bool) -> dict:
    """Free view of one row of the global /creators list (creators table). Same rules as the per-product
    list (lock_creator): the first rows get a masked handle / rounded followers / masked email, the rest
    only "has an email". tiktok_handle, username, creator_name, profile_url, tiktok_url, best_video_url
    and contact_email are never sent unmasked."""
    email = row.get("contact_email")
    email = email if email and email != "null" else None
    handle = str(row.get("tiktok_handle") or row.get("username") or "").strip().lstrip("@")
    locked = lock_creator({"handle": handle, "email": email, "followers": row.get("followers"),
                           "promo_views": row.get("avg_views")}, partial)
    out = {k: row.get(k) for k in CREATOR_LIST_FREE_COLUMNS if k in row}
    out.update(locked)
    out.update({"tiktok_handle": locked["handle"], "username": locked["handle"], "creator_name": None,
                "tiktok_url": None, "contact_locked": True})
    out.pop("match", None)
    return out


def open_creator(c: dict) -> dict:
    return dict(c, locked=False, has_email=bool(c.get("email")),
                email_masked=mask_email(c.get("email")) if c.get("email") else None)


def gate_creators(rows: list, full: bool, partial_rows: int = 2) -> list:
    if full:
        return [open_creator(r) for r in rows]
    return [lock_creator(r, i < partial_rows) for i, r in enumerate(rows)]


# ---------------------------------------------------------------- suppliers teaser
def margin_label(pct: float) -> str:
    return "High" if pct >= 30 else "Medium" if pct >= 15 else "Low"


def margin_range(margins: list) -> Optional[dict]:
    """Margins -> a 5-point-wide (at least) range: [38.2, 44.9] -> 35–45%. Never the exact figure."""
    ms = [float(m) for m in margins if m is not None]
    if not ms:
        return None
    lo = int(math.floor(min(ms) / 5) * 5)
    hi = int(math.ceil(max(ms) / 5) * 5)
    if hi - lo < 5:
        hi = lo + 5
    mid = (min(ms) + max(ms)) / 2
    return {"low": lo, "high": hi, "label": margin_label(mid), "text": f"{lo}–{hi}%"}


def similar_score(c: dict) -> float:
    return float(c.get("gmv_total") or 0)


def leaf_category(cat: Optional[str]) -> str:
    parts = [s.strip() for s in str(cat or "").split(">") if s.strip()]
    return parts[-1] if parts else ""


def in_price_band(creator_price, product_price, low=0.5, high=2.0) -> bool:
    """Unknown prices pass (the band only removes clear mismatches)."""
    try:
        cp, pp = float(creator_price), float(product_price)
    except (TypeError, ValueError):
        return True
    if cp <= 0 or pp <= 0:
        return True
    return pp * low <= cp <= pp * high
