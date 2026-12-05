"""SEO blog (2026-12-03): public /blog/posts, /blog/posts/{slug}, /sitemap.xml and the structured,
quality-gated autopilot. Offline: fake Supabase; Groq, OpenAI, IndexNow and the deploy hook mocked."""
from __future__ import annotations

import json
import os
import re
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone

import pytest

import test_security as ts  # noqa: F401  (env + fake Supabase before importing main)
from test_security import DB, client, main

import autopilot as ap

NOW = datetime(2026, 12, 3, 9, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    DB.reset()
    main.limiter.reset()
    for k in ("GROQ_API_KEY", "OPENAI_API_KEY", "INDEXNOW_KEY", "CF_PAGES_DEPLOY_HOOK", "BLOG_AUTOPILOT_STATUS",
              "BLOG_GHOST_MIRROR", "BLOG_SITEMAP_DELAY_MINUTES"):
        monkeypatch.delenv(k, raising=False)
    yield


def _iso(dt):
    return dt.isoformat()


def seed_posts():
    now = datetime.now(timezone.utc)
    DB.tables["blog_posts"] = [
        {"slug": "live-post", "title": "Live", "status": "published", "redirect_to": None,
         "published_at": _iso(now - timedelta(days=2)), "updated_at": _iso(now - timedelta(days=1)),
         "category_tag": "fees", "content_markdown": "## Hi\nBody", "faq_json": [{"q": "a", "a": "b"}]},
        {"slug": "fresh-post", "title": "Fresh", "status": "published", "redirect_to": None,
         "published_at": _iso(now - timedelta(minutes=5)), "updated_at": _iso(now - timedelta(minutes=5)),
         "category_tag": "sourcing", "content_markdown": "x", "faq_json": []},
        {"slug": "draft-post", "title": "Draft", "status": "draft", "redirect_to": None,
         "published_at": None, "content_markdown": "x"},
        {"slug": "merged-post", "title": "Merged", "status": "published", "redirect_to": "live-post",
         "published_at": _iso(now - timedelta(days=9)), "content_markdown": "x"},
        {"slug": "future-post", "title": "Later", "status": "published", "redirect_to": None,
         "published_at": _iso(now + timedelta(days=1)), "content_markdown": "x"},
    ]


# ---------------------------------------------------------------- endpoints
def test_list_returns_only_published_live_posts_without_bodies():
    seed_posts()
    r = client.get("/blog/posts")
    assert r.status_code == 200
    slugs = [p["slug"] for p in r.json()["posts"]]
    assert slugs == ["fresh-post", "live-post"]          # newest first; no draft/merged/future
    assert "content_markdown" not in r.json()["posts"][0]
    assert "max-age" in r.headers["cache-control"]


def test_list_filters_by_category_and_needs_no_api_key():
    seed_posts()
    r = client.get("/blog/posts?category=fees")
    assert [p["slug"] for p in r.json()["posts"]] == ["live-post"]


def test_single_post_and_hidden_posts_404():
    seed_posts()
    r = client.get("/blog/posts/live-post")
    assert r.status_code == 200
    assert r.json()["post"]["content_markdown"].startswith("## Hi")
    assert r.json()["post"]["faq_json"] == [{"q": "a", "a": "b"}]
    for slug in ("draft-post", "merged-post", "future-post", "nope", "Bad_Slug"):
        assert client.get(f"/blog/posts/{slug}").status_code == 404


def test_blog_endpoints_503_when_db_fails():
    DB.fail_tables["blog_posts"] = "boom"
    assert client.get("/blog/posts").status_code == 503
    assert client.get("/blog/posts/live-post").status_code == 503


def test_sitemap_lists_static_routes_and_settled_posts_only():
    seed_posts()
    r = client.get("/sitemap.xml")
    assert r.status_code == 200 and r.headers["content-type"].startswith("application/xml")
    root = ET.fromstring(r.text)
    ns = {"s": "http://www.sitemaps.org/schemas/sitemap/0.9"}
    locs = [u.find("s:loc", ns).text for u in root.findall("s:url", ns)]
    assert "https://tikprofitpro.shop/" in locs
    assert "https://tikprofitpro.shop/tools/tiktok-shop-profit-calculator/" in locs
    assert "https://tikprofitpro.shop/blog/live-post/" in locs
    # fresh post is inside the deploy delay; drafts, merged and future posts never appear
    for s in ("fresh-post", "draft-post", "merged-post", "future-post"):
        assert f"https://tikprofitpro.shop/blog/{s}/" not in locs
    for u in root.findall("s:url", ns):
        assert u.find("s:lastmod", ns) is not None and u.find("s:priority", ns) is not None


def test_sitemap_survives_db_failure():
    DB.fail_tables["blog_posts"] = "boom"
    r = client.get("/sitemap.xml")
    assert r.status_code == 200 and "https://tikprofitpro.shop/pricing/" in r.text


def test_publish_blog_post_route_still_registered():
    paths = {getattr(rt, "path", None) for rt in main.app.routes}
    assert {"/publish-blog-post", "/generate-blog-post", "/blog/posts", "/blog/posts/{slug}", "/sitemap.xml"} <= paths


# ---------------------------------------------------------------- autopilot
FACTS = ap.build_facts([{"product_name": "Magnesium Complex", "category": "Health", "tiktok_price": 24.99}])


def good_post(**over):
    para = ("Sellers should compare the real cost of each order before they scale, because fees, shipping and "
            "creator commission all come out of the same sale and small differences add up fast. ")
    sections = []
    for i, h in enumerate(["What the fee is", "How to model it", "What to do next"]):
        sections.append(f"## {h}\n\n{para}{para}\n\n### Detail {i}\n\n{para}\n\n" + (para * 6) + "\n")
    body = (
        "Short answer: the referral fee is 6% for most categories, and refunds cost up to $5 per SKU.\n\n"
        + "\n".join(sections)
        + "\n| Item | Rate |\n| --- | --- |\n| Referral fee | 6% |\n| Jewelry | 5% |\n\n"
        "Check your numbers in the [profit calculator](https://tikprofitpro.shop/tools/tiktok-shop-profit-calculator/), "
        "browse [trending products](https://tikprofitpro.shop/products/) and read [pricing](/pricing/). "
        "A product at $24.99 is a good test case. In 2026 this still applies.\n"
    )
    post = {
        "title": "TikTok Shop Refund Administration Fee: How It Works",
        "slug": "tiktok-shop-refund-administration-fee",
        "meta_description": ("The TikTok Shop refund administration fee explained: what TikTok keeps when you "
                             "refund an order, the $5 cap per SKU and how it changes your margin."),
        "target_keyword": "tiktok shop refund administration fee",
        "category_tag": "fees",
        "content_markdown": body,
        "faq_json": [{"q": f"Question {i}?", "a": "A short, complete answer."} for i in range(5)],
    }
    post.update(over)
    return post


def test_good_post_fixture_is_valid():
    p = good_post()
    assert 50 <= len(p["title"]) <= 60, len(p["title"])
    assert 145 <= len(p["meta_description"]) <= 155, len(p["meta_description"])
    assert ap.validate_post(p, FACTS, set(), 2026) == []


@pytest.mark.parametrize("over,needle", [
    ({"title": "Too short"}, "title must be 50-60"),
    ({"meta_description": "short"}, "meta_description"),
    ({"slug": "Not A Slug"}, "slug must be kebab-case"),
    ({"faq_json": [{"q": "a", "a": "b"}]}, "exactly 5"),
    ({"content_markdown": "## A\n\nshort"}, "at least"),
])
def test_validation_rejects_bad_fields(over, needle):
    errs = ap.validate_post(good_post(**over), FACTS, set(), 2026)
    assert any(needle in e for e in errs), errs


def test_validation_rejects_dead_links_old_years_and_invented_numbers():
    p = good_post()
    p["content_markdown"] += ("\nSee [old](https://tikprofitpro.shop/profit-calculator) and "
                              "[blog](https://blog.tikprofitpro.shop/x/). Back in 2024 sales rose 37% to $1,234.\n")
    errs = " | ".join(ap.validate_post(p, FACTS, set(), 2026))
    assert "does not exist" in errs and "subdomain" in errs
    assert "2024" in errs
    assert "37%" in errs and "$1,234" in errs


def test_validation_needs_three_internal_links_including_required():
    body = good_post()["content_markdown"].replace("https://tikprofitpro.shop/products/", "https://example.com/")
    errs = " | ".join(ap.validate_post(good_post(content_markdown=body), FACTS, set(), 2026))
    assert "/products/" in errs and "at least 3 distinct internal links" in errs


def test_slug_collision_rejected():
    errs = ap.validate_post(good_post(), FACTS, {"tiktok-shop-refund-administration-fee"}, 2026)
    assert any("already exists" in e for e in errs)


class FakeResp:
    def __init__(self, status, body=None):
        self.status_code, self._body = status, body or {}

    def json(self):
        return self._body


def chat(content):
    return FakeResp(200, {"choices": [{"message": {"content": content}}]})


def test_generate_retries_once_on_invalid_json_then_succeeds(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "g")
    answers = [chat("not json {"), chat(json.dumps(good_post()))]
    prompts = []

    def fake_post(url, headers=None, json=None, timeout=None):
        prompts.append(json["messages"][-1]["content"])
        assert url == ap.GROQ_URL and json["response_format"] == {"type": "json_object"}
        return answers.pop(0)

    monkeypatch.setattr(ap.requests, "post", fake_post)
    post = ap.generate_post("tiktok shop refund administration fee", "fees", FACTS, set(), 2026)
    assert post["slug"] == "tiktok-shop-refund-administration-fee" and post["_provider"] == "groq"
    assert len(prompts) == 2 and "invalid JSON" in prompts[1]


def test_generate_gives_up_after_one_retry(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "g")
    calls = []
    monkeypatch.setattr(ap.requests, "post", lambda *a, **k: calls.append(1) or chat(json.dumps(good_post(title="x"))))
    with pytest.raises(ap.GenerationError):
        ap.generate_post("kw", "fees", FACTS, set(), 2026)
    assert len(calls) == 2


def test_openai_fallback_when_groq_fails(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "g")
    monkeypatch.setenv("OPENAI_API_KEY", "o")
    seen = []

    def fake_post(url, headers=None, json=None, timeout=None):
        seen.append((url, json["model"]))
        return FakeResp(500) if url == ap.GROQ_URL else chat('{"ok": 1}')

    monkeypatch.setattr(ap.requests, "post", fake_post)
    text, provider = ap.call_llm("p")
    assert provider == "openai" and seen[1] == (ap.OPENAI_URL, "gpt-4o-mini")


def test_no_provider_raises(monkeypatch):
    with pytest.raises(ap.GenerationError):
        ap.call_llm("p")


def test_indexnow_noop_without_key(monkeypatch):
    monkeypatch.setattr(ap.requests, "post", lambda *a, **k: pytest.fail("must not call IndexNow"))
    assert ap.ping_indexnow("https://tikprofitpro.shop/blog/x/") is False


def test_indexnow_payload_targets_main_host(monkeypatch):
    monkeypatch.setenv("INDEXNOW_KEY", "abc12345key")
    sent = {}
    monkeypatch.setattr(ap.requests, "post", lambda url, json=None, timeout=None: sent.update(url=url, json=json) or FakeResp(202))
    assert ap.ping_indexnow("https://tikprofitpro.shop/blog/x/") is True
    assert sent["url"] == ap.INDEXNOW_URL
    assert sent["json"] == {"host": "tikprofitpro.shop", "key": "abc12345key",
                            "keyLocation": "https://tikprofitpro.shop/abc12345key.txt",
                            "urlList": ["https://tikprofitpro.shop/blog/x/"]}


def _llm_ok(monkeypatch, extra=None):
    monkeypatch.setenv("GROQ_API_KEY", "g")
    calls = []

    def fake_post(url, headers=None, json=None, timeout=None):
        calls.append(url)
        if url == ap.GROQ_URL:
            return chat(__import__("json").dumps(good_post()))
        return FakeResp(202)

    monkeypatch.setattr(ap.requests, "post", fake_post)
    return calls


def test_run_saves_a_draft_by_default_and_pings_nothing(monkeypatch):
    calls = _llm_ok(monkeypatch)
    monkeypatch.setenv("INDEXNOW_KEY", "abc12345key")
    DB.tables["tiktok_products"] = [{"product_name": "Magnesium Complex", "category": "Health",
                                     "tiktok_price": 24.99, "virality_score": 90, "is_active": True}]
    out = ap.run(sb=main.supabase, now=NOW, sleep=lambda s: None)
    assert out["status"] == "draft"
    row = DB.tables["blog_posts"][0]
    assert row["status"] == "draft" and row["published_at"] is None and len(row["faq_json"]) == 5
    assert ap.INDEXNOW_URL not in calls


def test_run_published_triggers_deploy_then_indexnow(monkeypatch):
    calls = _llm_ok(monkeypatch)
    monkeypatch.setenv("BLOG_AUTOPILOT_STATUS", "published")
    monkeypatch.setenv("INDEXNOW_KEY", "abc12345key")
    monkeypatch.setenv("CF_PAGES_DEPLOY_HOOK", "https://api.cloudflare.com/hook/x")
    DB.tables["tiktok_products"] = [{"product_name": "Magnesium Complex", "category": "Health",
                                     "tiktok_price": 24.99, "virality_score": 90, "is_active": True}]
    slept = []
    out = ap.run(sb=main.supabase, now=NOW, sleep=slept.append)
    assert out["status"] == "published" and out["indexnow"] is True
    assert calls.index("https://api.cloudflare.com/hook/x") < calls.index(ap.INDEXNOW_URL)
    assert slept == [300]
    assert DB.tables["blog_posts"][0]["published_at"].startswith("2026-12-03")


def test_run_skips_when_a_post_exists_today(monkeypatch):
    monkeypatch.setattr(ap.requests, "post", lambda *a, **k: pytest.fail("no generation"))
    DB.tables["blog_posts"] = [{"slug": "x", "target_keyword": "y", "created_at": "2026-12-03T01:00:00+00:00"}]
    assert ap.run(sb=main.supabase, now=NOW)["reason"] == "already_posted_today"


def test_run_uses_next_unused_keyword(monkeypatch):
    DB.tables["blog_posts"] = [{"slug": "x", "target_keyword": ap.KEYWORDS[0][0], "created_at": "2026-12-01T01:00:00+00:00"}]
    assert ap.next_keyword(DB.tables["blog_posts"]) == ap.KEYWORDS[1]


def test_migration_is_idempotent_text():
    sql = open(os.path.join(os.path.dirname(os.path.dirname(__file__)), "supabase", "migrations",
                            "20261203_seo_blog.sql")).read().lower()
    assert "create table if not exists public.blog_posts" in sql
    for col in ("meta_description", "target_keyword", "category_tag", "faq_json", "content_markdown", "redirect_to"):
        assert re.search(rf"add column if not exists {col}\b", sql), col
    assert "enable row level security" in sql
