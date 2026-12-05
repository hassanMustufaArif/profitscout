#!/usr/bin/env python3
"""
Weekly creators-per-product fetch (Creators v2).

For the newest hot products (score 80+) it asks the Apify actor lergassy~tiktok-shop-sales-tracker
which creators sell each product, then keeps the top N per product by promo views.

Usage
  python scripts/fetch_product_creators.py --dry-run                 # cost estimate only, spends nothing
  python scripts/fetch_product_creators.py --csv-only                # run the actor, write CSV/JSON/SQL files only
  python scripts/fetch_product_creators.py --write                   # run the actor and upsert into Supabase
  python scripts/fetch_product_creators.py --product-ids 1729...,1732... --csv-only
  python scripts/fetch_product_creators.py --raw-in raw.json --csv-only   # re-parse a saved run, no Apify call

Exit codes
  0 ok, 2 the Apify run did not end SUCCEEDED (nothing written to the DB), 3 Apify unreachable / deadline.

Options
  --limit N                   products per run when picking from the DB (default 25)
  --creators-per-product N    creators kept per product (default 10)
  --budget USD                hard spend cap for the Apify run (maxTotalChargeUsd, default 1.00)
  --stale-days N              re-fetch products whose creators are older than this (default 30)
  --out DIR                   output folder (default ./creators_out/<UTC timestamp>)

Env
  APIFY_TOKEN                 Apify API token (Console > Settings > API & Integrations)
  SUPABASE_URL, SUPABASE_KEY  only for picking products from the DB and for --write

What --write does (never anything else)
  creators:          upsert by tiktok_handle. New handles are inserted. For handles that already exist,
                     only columns that are NULL today are filled, and Kalodata metrics (gmv_total,
                     video_gmv, live_gmv, avg_views, engagement_rate, conversion_rate, item_sold,
                     products_promoted, ...) are never written at all.
  product_creators:  upsert by (tiktok_product_id, tiktok_handle).
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import re
import sys
import time
from datetime import datetime, timezone

API = "https://api.apify.com/v2"
ACTOR = "lergassy~tiktok-shop-sales-tracker"
PRICE_PER_ROW = 0.0032          # Apify FREE tier, product and creator rows (checked 2026-12-02)
HOT_MIN_SCORE = 80
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}")

PRODUCT_CREATOR_COLS = ["product_id", "handle", "followers", "promo_videos", "promo_views", "best_video_url",
                        "best_video_views", "last_posted", "earns_commission", "email", "profile_url"]
# product_creators.csv is uploaded as a GitHub Actions artifact (creators.yml): never put emails in it.
# Emails stay in raw.json / seed.json / seed.sql, which are not uploaded.
ARTIFACT_CSV_COLS = [c for c in PRODUCT_CREATOR_COLS if c not in ("email", "contact_email")]

TERMINAL_OK = "SUCCEEDED"
DEFAULT_DEADLINE_MINUTES = 50          # below the workflow's 60-minute job timeout
HTTP_RETRIES = 4

# Columns this job owns on `creators`. Kalodata metrics are deliberately absent.
CREATOR_FILL_COLS = ("tiktok_handle", "username", "creator_name", "followers", "video_count", "profile_url",
                     "tiktok_url", "contact_email", "earns_commission", "source", "last_fetched_at")
KALODATA_METRICS = ("gmv_total", "video_gmv", "live_gmv", "avg_views", "engagement_rate", "conversion_rate",
                    "item_sold", "products_promoted", "product_count", "avg_unit_price", "new_followers",
                    "data_end_date", "creator_type", "niche", "category")
ALWAYS_REFRESH = ("last_fetched_at",)     # bookkeeping, safe to move forward on every run


# ---------------------------------------------------------------- parsing (pure, tested offline)
def num(v):
    try:
        if v is None or v == "":
            return None
        return float(v)
    except (TypeError, ValueError):
        return None


def as_int(v):
    n = num(v)
    return int(n) if n is not None else None


def clean_email(raw) -> str | None:
    """Trim stray punctuation ("-opaw1621@gmail.com." -> "opaw1621@gmail.com"), lowercase, validate."""
    if not raw or not isinstance(raw, str):
        return None
    m = EMAIL_RE.search(raw.strip())
    if not m:
        return None
    e = m.group(0).strip(" -_.,;:'\"()[]<>").lower()
    return e if EMAIL_RE.fullmatch(e) else None


def email_of(row: dict) -> str | None:
    emails = row.get("emails")
    if isinstance(emails, list):
        for e in emails:
            c = clean_email(e)
            if c:
                return c
    for k in ("email", "bioEmail", "contactEmail"):
        c = clean_email(row.get(k))
        if c:
            return c
    return clean_email(row.get("bio") or "")


def _product_ids(row: dict) -> set[str]:
    ids = set()
    for p in row.get("promotedProducts") or []:
        pid = p.get("productId") if isinstance(p, dict) else p
        if pid:
            ids.add(str(pid))
    for v in row.get("promoVideos") or []:
        if isinstance(v, dict) and v.get("productId"):
            ids.add(str(v["productId"]))
    return ids


def creator_rows(items: list, wanted: set[str] | None = None) -> list[dict]:
    """One row per (product, creator) from the actor's dataset. `wanted` limits to the products we asked for."""
    out, seen = [], set()
    for r in items or []:
        if not isinstance(r, dict) or str(r.get("type")) != "creator":
            continue
        handle = str(r.get("username") or "").strip().lstrip("@").lower()
        if not handle:
            continue
        pids = _product_ids(r)
        if wanted is not None:
            pids &= wanted
        for pid in sorted(pids):
            if (pid, handle) in seen:
                continue
            seen.add((pid, handle))
            vids = [v for v in r.get("promoVideos") or []
                    if isinstance(v, dict) and str(v.get("productId") or pid) == pid]
            best = max(vids, key=lambda v: num(v.get("views")) or 0) if vids else None
            last = max((str(v.get("uploadedAt")) for v in vids if v.get("uploadedAt")), default=None)
            own_views = sum(num(v.get("views")) or 0 for v in vids) if vids else None
            out.append({
                "product_id": pid,
                "handle": handle,
                "nickname": r.get("nickname"),
                "followers": as_int(r.get("followers")),
                "video_count": as_int(r.get("videos")),
                # promoVideos per product when the actor lists them, else the creator-level totals
                "promo_videos": len(vids) if vids else as_int(r.get("promoVideoCount")),
                "promo_views": as_int(own_views) if vids else as_int(r.get("promoViews")),
                "best_video_url": (best or {}).get("url"),
                "best_video_views": as_int((best or {}).get("views")),
                "last_posted": last,
                "earns_commission": r.get("earnsCommission") if isinstance(r.get("earnsCommission"), bool) else None,
                "email": email_of(r),
                "profile_url": r.get("profileUrl") or f"https://www.tiktok.com/@{handle}",
            })
    return out


def top_per_product(rows: list[dict], n: int = 10) -> list[dict]:
    """Top n creators per product by promo views (then followers, then handle for a stable order)."""
    by: dict[str, list] = {}
    for r in rows:
        by.setdefault(r["product_id"], []).append(r)
    out = []
    for pid in sorted(by):
        group = sorted(by[pid], key=lambda r: (-(r.get("promo_views") or 0), -(r.get("followers") or 0), r["handle"]))
        out.extend(group[:n])
    return out


def not_found(items: list) -> list[str]:
    return [str(i.get("input") or i.get("url")) for i in items or []
            if isinstance(i, dict) and str(i.get("type")) == "notice" and i.get("kind") == "not-found"]


def estimate_cost(n_products: int, per_product: int) -> float:
    return round(PRICE_PER_ROW * n_products * (1 + per_product), 4)


def actor_input(product_ids: list[str], per_product: int) -> dict:
    """Stage-3 input of trend_pipeline.py, creators only (no reviews, no sales tracking)."""
    return {
        "startUrls": [{"url": f"https://shop.tiktok.com/us/pdp/{pid}"} for pid in product_ids],
        "bestSellers": False, "maxProductsPerSource": 1, "productDetails": False,
        "includeCreators": True, "creatorProfiles": True, "maxCreatorsPerProduct": per_product,
        "maxReviewsPerProduct": 0, "trackSales": False,
    }


# ---------------------------------------------------------------- DB rows (pure)
def creator_record(r: dict, now_iso: str) -> dict:
    return {
        "tiktok_handle": r["handle"], "username": r["handle"], "creator_name": r.get("nickname"),
        "followers": r.get("followers"), "video_count": r.get("video_count"),
        "profile_url": r.get("profile_url"), "tiktok_url": r.get("profile_url"),
        "contact_email": r.get("email"), "earns_commission": r.get("earns_commission"),
        "source": "apify_lergassy", "last_fetched_at": now_iso,
    }


def merge_fill_nulls(existing: dict | None, new: dict) -> dict:
    """What to write for one creator: everything for a new handle; for an existing one only columns that
    are NULL today (plus last_fetched_at). Kalodata metrics are never part of the write."""
    new = {k: v for k, v in new.items() if k in CREATOR_FILL_COLS and k not in KALODATA_METRICS}
    if existing is None:
        return {k: v for k, v in new.items() if v is not None}
    out = {"tiktok_handle": new["tiktok_handle"]}
    for k, v in new.items():
        if v is None or k == "tiktok_handle":
            continue
        if k in ALWAYS_REFRESH or existing.get(k) in (None, ""):
            out[k] = v
    return out


def product_creator_record(r: dict, now_iso: str) -> dict:
    return {
        "tiktok_product_id": r["product_id"], "tiktok_handle": r["handle"],
        "followers": r.get("followers"), "promo_videos": r.get("promo_videos"),
        "promo_views": r.get("promo_views"), "best_video_url": r.get("best_video_url"),
        "best_video_views": r.get("best_video_views"), "last_posted": r.get("last_posted"),
        "earns_commission": r.get("earns_commission"), "source": "apify_lergassy", "last_fetched_at": now_iso,
    }


def _sql(v) -> str:
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return repr(v)
    return "'" + str(v).replace("'", "''") + "'"


def seed_sql(rows: list[dict], now_iso: str) -> str:
    """Upsert SQL the user can paste into the Supabase SQL editor AFTER the migration.
    creators: fill-nulls only (coalesce keeps every value already stored). product_creators: replace."""
    lines = ["-- Creators v2 seed. Run migration 20261202_creators_v2.sql first.", "begin;"]
    by_handle: dict[str, dict] = {}
    for r in rows:
        by_handle.setdefault(r["handle"], creator_record(r, now_iso))
    cols = ["tiktok_handle", "username", "creator_name", "followers", "video_count", "profile_url", "tiktok_url",
            "contact_email", "earns_commission", "source", "last_fetched_at"]
    for c in by_handle.values():
        vals = ", ".join(_sql(c.get(k)) for k in cols)
        sets = ", ".join(f"{k} = coalesce(creators.{k}, excluded.{k})" for k in cols if k not in ("tiktok_handle", "last_fetched_at"))
        lines.append(f"insert into public.creators ({', '.join(cols)}) values ({vals}) "
                     f"on conflict (tiktok_handle) do update set {sets}, last_fetched_at = excluded.last_fetched_at;")
    pcols = ["tiktok_product_id", "tiktok_handle", "followers", "promo_videos", "promo_views", "best_video_url",
             "best_video_views", "last_posted", "earns_commission", "source", "last_fetched_at"]
    for r in rows:
        rec = product_creator_record(r, now_iso)
        vals = ", ".join(_sql(rec.get(k)) for k in pcols)
        sets = ", ".join(f"{k} = excluded.{k}" for k in pcols[2:])
        lines.append(f"insert into public.product_creators ({', '.join(pcols)}) values ({vals}) "
                     f"on conflict (tiktok_product_id, tiktok_handle) do update set {sets};")
    lines.append("commit;")
    return "\n".join(lines) + "\n"


def write_outputs(folder: str, raw: dict, rows: list[dict], now_iso: str) -> dict:
    os.makedirs(folder, exist_ok=True)
    with open(os.path.join(folder, "raw.json"), "w", encoding="utf-8") as f:
        json.dump(raw, f, ensure_ascii=False, indent=1)
    with open(os.path.join(folder, "product_creators.csv"), "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=ARTIFACT_CSV_COLS, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    seed = {"generated_at": now_iso,
            "creators": list({r["handle"]: creator_record(r, now_iso) for r in rows}.values()),
            "product_creators": [product_creator_record(r, now_iso) for r in rows]}
    with open(os.path.join(folder, "seed.json"), "w", encoding="utf-8") as f:
        json.dump(seed, f, ensure_ascii=False, indent=1)
    with open(os.path.join(folder, "seed.sql"), "w", encoding="utf-8") as f:
        f.write(seed_sql(rows, now_iso))
    return {"products": len({r["product_id"] for r in rows}), "rows": len(rows),
            "creators": len(seed["creators"]), "with_email": sum(1 for r in rows if r.get("email"))}


# ---------------------------------------------------------------- Apify + Supabase (I/O)
class ApifyError(Exception):
    """Apify could not be reached / answered garbage after every retry, or the deadline passed."""


def _request_json(c, method: str, url: str, deadline: float, retries: int = HTTP_RETRIES,
                  sleep=time.sleep, **kw) -> dict:
    """One Apify call with retry + exponential backoff on network errors, 429 and 5xx, and on a non-JSON
    body. 4xx (other than 429) is final. Never sleeps past the overall deadline."""
    import httpx
    last = "no attempt"
    for attempt in range(retries + 1):
        if time.monotonic() >= deadline:
            raise ApifyError(f"deadline reached ({last})")
        try:
            r = c.request(method, url, **kw)
            if r.status_code == 429 or r.status_code >= 500:
                last = f"HTTP {r.status_code}"
            elif r.status_code >= 400:
                raise ApifyError(f"HTTP {r.status_code} from {url.split('?')[0]}")
            else:
                return r.json()
        except (httpx.HTTPError, ValueError) as e:
            last = type(e).__name__
        if attempt < retries:
            sleep(min(2 ** attempt * 2, max(0.0, deadline - time.monotonic())))
    raise ApifyError(f"gave up after {retries + 1} attempts ({last})")


def run_actor(token: str, product_ids: list[str], per_product: int, budget: float, log=print,
              deadline_minutes: float = DEFAULT_DEADLINE_MINUTES, client=None, sleep=time.sleep) -> dict:
    """Start the actor, poll until it finishes or the overall deadline passes, then read its dataset.
    The returned run.status is Apify's final status; the caller only writes to the DB on SUCCEEDED.
    The dataset is read only for SUCCEEDED runs (an ABORTED / TIMED-OUT / FAILED run may be partial)."""
    import httpx
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    deadline = time.monotonic() + deadline_minutes * 60
    c = client or httpx.Client(timeout=httpx.Timeout(120, connect=20), headers=headers,
                               transport=httpx.HTTPTransport(retries=2))
    try:
        run = _request_json(c, "POST", f"{API}/acts/{ACTOR}/runs", deadline, sleep=sleep,
                            params={"maxTotalChargeUsd": round(budget, 2)},
                            json=actor_input(product_ids, per_product))["data"]
        log(f"Apify run {run['id']} started (cap ${budget:.2f})")
        t0 = time.time()
        while run.get("status") in ("READY", "RUNNING"):
            if time.monotonic() >= deadline:
                log(f"  deadline of {deadline_minutes:g} min reached; aborting run {run['id']}")
                try:
                    c.post(f"{API}/actor-runs/{run['id']}/abort")
                except Exception:
                    pass
                run = dict(run, status="TIMED-OUT")
                break
            wait = int(max(1, min(60, deadline - time.monotonic())))
            run = _request_json(c, "GET", f"{API}/actor-runs/{run['id']}", deadline, sleep=sleep,
                                params={"waitForFinish": wait})["data"]
            log(f"  {run['status']} after {int(time.time() - t0)}s")
        items = []
        if run.get("status") == TERMINAL_OK:
            items = _request_json(c, "GET", f"{API}/datasets/{run['defaultDatasetId']}/items", deadline,
                                  sleep=sleep, params={"clean": "true", "format": "json"})
    finally:
        if client is None:
            c.close()
    meta = {k: run.get(k) for k in ("id", "status", "usageTotalUsd", "chargedEventCounts", "startedAt", "finishedAt")}
    return {"run": meta, "input_product_ids": product_ids, "items": items if isinstance(items, list) else []}


def sb_client():
    from supabase import create_client
    url, key = os.getenv("SUPABASE_URL"), os.getenv("SUPABASE_KEY")
    if not url or not key:
        raise SystemExit("Set SUPABASE_URL and SUPABASE_KEY (service role) to pick products from the DB or to --write.")
    return create_client(url, key)


def pick_products(sb, limit: int, stale_days: int) -> list[str]:
    """Newest hot products (score 80+) without creators, or whose creators are older than stale_days."""
    rows = (sb.table("tiktok_products").select("tiktok_product_id, virality_score, data_end_date")
            .eq("is_active", True).gte("virality_score", HOT_MIN_SCORE)
            .order("data_end_date", desc=True).order("virality_score", desc=True).limit(500).execute().data or [])
    ids = [str(r["tiktok_product_id"]) for r in rows if r.get("tiktok_product_id")]
    fresh: set[str] = set()
    try:
        cutoff = datetime.now(timezone.utc).timestamp() - stale_days * 86400
        cutoff_iso = datetime.fromtimestamp(cutoff, timezone.utc).isoformat()
        for i in range(0, len(ids), 100):
            got = (sb.table("product_creators").select("tiktok_product_id").in_("tiktok_product_id", ids[i:i + 100])
                   .gte("last_fetched_at", cutoff_iso).execute().data or [])
            fresh |= {str(g["tiktok_product_id"]) for g in got}
    except Exception as e:     # migration not run yet: treat everything as stale
        print(f"note: could not read product_creators.last_fetched_at ({type(e).__name__}); fetching all")
    return [i for i in ids if i not in fresh][:limit]


def _same_keys(rows: list[dict]) -> list[list[dict]]:
    """Group rows by their key set: one bulk upsert per group never NULLs a column a row didn't send."""
    groups: dict[tuple, list] = {}
    for r in rows:
        groups.setdefault(tuple(sorted(r)), []).append(r)
    return list(groups.values())


def write_db(sb, rows: list[dict], now_iso: str, log=print, chunk: int = 200) -> dict:
    """Bulk writes. creators: one lookup per 100 handles, then bulk upserts of the fill-nulls records
    (a new handle gets everything; an existing one only its NULL columns + last_fetched_at, so the
    upsert updates nothing else). product_creators: bulk upsert per (product, handle)."""
    first: dict[str, dict] = {}
    for r in rows:                                  # dict lookup, was next(...) per handle (O(n^2))
        first.setdefault(r["handle"], r)
    handles = sorted(first)
    existing: dict[str, dict] = {}
    for i in range(0, len(handles), 100):
        for e in sb.table("creators").select("*").in_("tiktok_handle", handles[i:i + 100]).execute().data or []:
            existing[str(e.get("tiktok_handle"))] = e
    writes, new_c, upd_c = [], 0, 0
    for h in handles:
        rec = merge_fill_nulls(existing.get(h), creator_record(first[h], now_iso))
        if h in existing:
            if len(rec) <= 1:                       # only the key: nothing to fill
                continue
            upd_c += 1
        else:
            new_c += 1
        writes.append(rec)
    for group in _same_keys(writes):
        for i in range(0, len(group), chunk):
            sb.table("creators").upsert(group[i:i + chunk], on_conflict="tiktok_handle").execute()
    pcs = [product_creator_record(r, now_iso) for r in rows]
    for i in range(0, len(pcs), chunk):
        sb.table("product_creators").upsert(pcs[i:i + chunk], on_conflict="tiktok_product_id,tiktok_handle").execute()
    log(f"DB: {new_c} new creators, {upd_c} existing creators filled, {len(pcs)} product_creators rows")
    return {"new_creators": new_c, "updated_creators": upd_c, "product_creators": len(pcs)}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--limit", type=int, default=25)
    ap.add_argument("--creators-per-product", type=int, default=10)
    ap.add_argument("--product-ids", default="", help="comma-separated TikTok product ids (skips the DB pick)")
    ap.add_argument("--budget", type=float, default=1.00)
    ap.add_argument("--stale-days", type=int, default=30)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--csv-only", action="store_true")
    ap.add_argument("--write", action="store_true")
    ap.add_argument("--raw-in", default="", help="parse a saved raw.json instead of calling Apify")
    ap.add_argument("--out", default="")
    ap.add_argument("--deadline-minutes", type=float, default=DEFAULT_DEADLINE_MINUTES,
                    help="give up (and abort the Apify run) after this many minutes")
    a = ap.parse_args(argv)
    if a.write and a.csv_only:
        ap.error("--write and --csv-only can't be used together")
    if not (0 < a.budget <= 5):
        ap.error("--budget must be between 0 and 5 USD")
    now_iso = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    out = a.out or os.path.join("creators_out", datetime.now(timezone.utc).strftime("%Y-%m-%d_%H%M"))

    if a.raw_in:
        raw = json.load(open(a.raw_in, encoding="utf-8"))
        ids = [str(x) for x in raw.get("input_product_ids") or []]
    else:
        ids = [x.strip() for x in a.product_ids.split(",") if x.strip()]
        if not ids:
            if a.dry_run and not os.getenv("SUPABASE_URL"):
                print(f"Dry run: up to {a.limit} products x {a.creators_per_product} creators "
                      f"≈ ${estimate_cost(a.limit, a.creators_per_product):.2f} (cap ${a.budget:.2f}).")
                return 0
            ids = pick_products(sb_client(), a.limit, a.stale_days)
        ids = ids[: a.limit] if not a.product_ids else ids
        est = estimate_cost(len(ids), a.creators_per_product)
        print(f"{len(ids)} products x up to {a.creators_per_product} creators ≈ ${est:.2f} "
              f"(hard cap ${a.budget:.2f}{'; the cap will stop it early' if est > a.budget else ''})")
        if a.dry_run or not ids:
            return 0
        token = os.getenv("APIFY_TOKEN")
        if not token:
            raise SystemExit("Set APIFY_TOKEN first (Apify Console > Settings > API & Integrations).")
        try:
            raw = run_actor(token, ids, a.creators_per_product, a.budget, deadline_minutes=a.deadline_minutes)
        except ApifyError as e:
            print(f"Apify failed: {e}. Nothing written.", file=sys.stderr)
            return 3

    wanted = set(ids) if ids else None
    rows = top_per_product(creator_rows(raw.get("items") or [], wanted), a.creators_per_product)
    stats = write_outputs(out, raw, rows, now_iso)
    missing = not_found(raw.get("items") or [])
    print(f"{stats['products']} products, {stats['creators']} creators ({stats['rows']} rows), "
          f"{stats['with_email']} rows with email. Not on TikTok Shop: {len(missing)}. Files in {out}")
    if (raw.get("run") or {}).get("usageTotalUsd") is not None:
        print(f"Apify cost: ${raw['run']['usageTotalUsd']}")
    status = (raw.get("run") or {}).get("status")
    if not a.raw_in and status != TERMINAL_OK:
        # ABORTED / TIMED-OUT / FAILED (or our deadline): the dataset may be partial, so never write it.
        print(f"Apify run ended {status}, not {TERMINAL_OK}: nothing written to the database.", file=sys.stderr)
        return 2
    if a.write:
        write_db(sb_client(), rows, now_iso)
    return 0


if __name__ == "__main__":
    sys.exit(main())
