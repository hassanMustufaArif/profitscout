"""
Public blog + sitemap endpoints for the main site (https://tikprofitpro.shop/blog/...).

    GET /blog/posts            published posts, newest first (no body); ?category=&limit=&offset=
    GET /blog/posts/{slug}     one published post with content_markdown and faq_json
    GET /sitemap.xml           static marketing routes + published posts, with lastmod and priority

Only rows with status = 'published', published_at in the past and redirect_to IS NULL are ever
returned, so drafts and consolidated (redirected) posts never reach readers or sitemaps.
No API key: these are public pages' data (the build-time prerender and crawlers read them).

Wire in main.py:
    from blog import build_blog_router
    app.include_router(build_blog_router(supabase))
"""
from __future__ import annotations

import logging
import os
import re
from datetime import datetime, timedelta, timezone
from xml.sax.saxutils import escape

from fastapi import APIRouter, HTTPException, Query, Request, Response

logger = logging.getLogger("tikprofitpro.blog")

SITE = "https://tikprofitpro.shop"
SLUG_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
LIST_COLUMNS = ("slug,title,meta_description,target_keyword,category_tag,feature_image,word_count,"
                "published_at,updated_at")
FULL_COLUMNS = LIST_COLUMNS + ",content_markdown,faq_json"

# Marketing routes the frontend prerenders (keep in step with tikprofitpro-v2 src/seo/routes.ts).
# The frontend's own build-time sitemap also lists the category calculators.
STATIC_ROUTES = [
    ("/", 1.0, "daily"),
    ("/pricing", 0.9, "monthly"),
    ("/tools", 0.8, "monthly"),
    ("/tools/tiktok-shop-profit-calculator", 0.9, "monthly"),
    ("/tools/tiktok-affiliate-commission-calculator", 0.8, "monthly"),
    ("/tools/tiktok-money-calculator", 0.8, "monthly"),
    ("/tools/tiktok-engagement-rate-calculator", 0.8, "monthly"),
    ("/reports/tiktok-shop-profit-benchmarks", 0.8, "monthly"),
    ("/blog", 0.8, "daily"),
    ("/suppliers", 0.6, "monthly"),
    ("/demo", 0.6, "monthly"),
    ("/tutorials", 0.6, "monthly"),
]

CACHE = "public, max-age=300, s-maxage=300"


def site_url(path: str) -> str:
    """Canonical form the host serves: trailing slash on every path except the root."""
    clean = path.rstrip("/")
    return f"{SITE}/" if not clean else f"{SITE}{clean}/"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _published(q):
    return (q.eq("status", "published")
             .is_("redirect_to", "null")
             .lte("published_at", _now().isoformat()))


def _sitemap_delay() -> timedelta:
    # A post becomes a real page only after the next frontend deploy; give that deploy time before a
    # post enters this sitemap so crawlers are not sent to a 404.
    try:
        return timedelta(minutes=max(0, int(os.getenv("BLOG_SITEMAP_DELAY_MINUTES", "30"))))
    except ValueError:
        return timedelta(minutes=30)


def build_blog_router(supabase, limiter=None, key_func=None) -> APIRouter:
    """limiter: the app's slowapi Limiter; key_func: its per-IP key (both optional, for tests)."""
    r = APIRouter()

    def list_posts(request: Request, response: Response, category: str | None = Query(None, max_length=60),
                   limit: int = Query(50, ge=1, le=500), offset: int = Query(0, ge=0, le=10_000)):
        try:
            q = _published(supabase.table("blog_posts").select(LIST_COLUMNS))
            if category:
                q = q.eq("category_tag", category)
            rows = q.order("published_at", desc=True).range(offset, offset + limit - 1).execute().data or []
        except Exception:
            logger.exception("GET /blog/posts failed")
            raise HTTPException(status_code=503, detail="Blog is unavailable right now")
        response.headers["Cache-Control"] = CACHE
        posts = [p for p in rows if SLUG_RE.match(str(p.get("slug") or ""))]
        return {"posts": posts, "limit": limit, "offset": offset}

    def get_post(request: Request, slug: str, response: Response):
        if not SLUG_RE.match(slug or "") or len(slug) > 120:
            raise HTTPException(status_code=404, detail="Post not found")
        try:
            rows = _published(supabase.table("blog_posts").select(FULL_COLUMNS)).eq("slug", slug).limit(1).execute().data or []
        except Exception:
            logger.exception("GET /blog/posts/%s failed", slug)
            raise HTTPException(status_code=503, detail="Blog is unavailable right now")
        if not rows:
            raise HTTPException(status_code=404, detail="Post not found")
        post = rows[0]
        if not isinstance(post.get("faq_json"), list):
            post["faq_json"] = []
        response.headers["Cache-Control"] = CACHE
        return {"post": post}

    def sitemap(request: Request):
        today = _now().date().isoformat()
        urls = [(site_url(p), today, f"{prio:.1f}", freq) for p, prio, freq in STATIC_ROUTES]
        try:
            cutoff = (_now() - _sitemap_delay()).isoformat()
            rows = (_published(supabase.table("blog_posts").select("slug,published_at,updated_at"))
                    .lte("published_at", cutoff).order("published_at", desc=True).limit(5000).execute().data or [])
        except Exception:
            logger.exception("GET /sitemap.xml: posts query failed; serving static routes only")
            rows = []
        for p in rows:
            slug = str(p.get("slug") or "")
            if not SLUG_RE.match(slug):
                continue
            lastmod = str(p.get("updated_at") or p.get("published_at") or today)[:10]
            urls.append((site_url(f"/blog/{slug}"), lastmod, "0.7", "monthly"))
        body = ['<?xml version="1.0" encoding="UTF-8"?>',
                '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">']
        body += [f"  <url><loc>{escape(loc)}</loc><lastmod>{lm}</lastmod><changefreq>{cf}</changefreq>"
                 f"<priority>{pr}</priority></url>" for loc, lm, pr, cf in urls]
        body.append("</urlset>")
        return Response("\n".join(body) + "\n", media_type="application/xml",
                        headers={"Cache-Control": "public, max-age=900"})

    if limiter is not None:
        kw = {"key_func": key_func} if key_func else {}
        list_posts = limiter.limit("120/minute", **kw)(list_posts)
        get_post = limiter.limit("120/minute", **kw)(get_post)
        sitemap = limiter.limit("60/minute", **kw)(sitemap)

    r.add_api_route("/blog/posts", list_posts, methods=["GET"])
    r.add_api_route("/blog/posts/{slug}", get_post, methods=["GET"])
    r.add_api_route("/sitemap.xml", sitemap, methods=["GET"])
    return r
