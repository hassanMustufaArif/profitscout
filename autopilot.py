"""
TikProfitPro - Blog Autopilot (structured, quality-gated)
=========================================================
Writes at most ONE post per UTC day into the Supabase `blog_posts` table (migration
supabase/migrations/20261203_seo_blog.sql). The main site serves published posts at
https://tikprofitpro.shop/blog/<slug>/ (canonical); the old Ghost blog is no longer the target.

Flow
  1. Skip if a post was already created today (no extra volume).
  2. Pick the next unused keyword from KEYWORDS (a content calendar of evergreen topics that do not
     collide with the main site's primary keywords).
  3. Gather FACTS from real data only: trending products from `tiktok_products` plus TikTok Shop's
     published fee rules. The model may only use numbers that appear in FACTS.
  4. Ask GROQ_MODEL for a JSON post (OpenAI OPENAI_FALLBACK_MODEL, default gpt-4o-mini, when Groq fails).
  5. Validate: title 50-60 chars, meta 145-155, kebab-case slug, exactly 5 FAQs, >= MIN_WORDS words,
     >= 3 internal links that exist (incl. the profit calculator and /products), a table, H2s with a
     standalone answer paragraph, no year other than the current one, no $/% figure missing from FACTS.
     Invalid JSON or a failed check gets ONE retry with the errors fed back; then the run stops.
  6. Save with status BLOG_AUTOPILOT_STATUS (default "draft": a human reviews and publishes).
  7. Only when saved as "published": trigger the Cloudflare Pages deploy hook (CF_PAGES_DEPLOY_HOOK)
     so the post is prerendered, wait INDEXNOW_DELAY_SECONDS, then ping IndexNow (INDEXNOW_KEY; no-op
     when empty). BLOG_GHOST_MIRROR=true also copies it to Ghost with canonical_url -> main site.

Usage (local):  python autopilot.py
"""
from __future__ import annotations

import json
import logging
import os
import re
import time
from datetime import datetime, timezone

import requests
from dotenv import load_dotenv

load_dotenv()
log = logging.getLogger("autopilot")

SITE = "https://tikprofitpro.shop"
GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
OPENAI_URL = "https://api.openai.com/v1/chat/completions"
INDEXNOW_URL = "https://api.indexnow.org/indexnow"

MIN_WORDS = int(os.getenv("BLOG_MIN_WORDS", "900"))
# Read at import for logging/compat; call_llm() and ping_indexnow() re-read the environment each run.
GROQ_MODEL = os.getenv("GROQ_MODEL", "openai/gpt-oss-120b")
INDEXNOW_KEY = os.getenv("INDEXNOW_KEY", "")  # set on Render (and Cloudflare Pages); no default in code
SLUG_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
# Pages that exist on the main site. Internal links must point at one of these or an existing post.
INTERNAL_PATHS = {
    "/", "/pricing", "/products", "/tools", "/suppliers", "/demo", "/tutorials", "/blog",
    "/tools/tiktok-shop-profit-calculator", "/tools/tiktok-affiliate-commission-calculator",
    "/tools/tiktok-money-calculator", "/tools/tiktok-engagement-rate-calculator",
    "/reports/tiktok-shop-profit-benchmarks",
}
REQUIRED_LINKS = ("/tools/tiktok-shop-profit-calculator", "/products")

# Content calendar (evergreen topics). Primary keywords of main-site pages are deliberately absent.
KEYWORDS = [
    ("tiktok shop refund administration fee", "fees"),
    ("alibaba to tiktok shop landed cost", "sourcing"),
    ("tiktok shop free samples", "creators"),
    ("fulfilled by tiktok vs 3pl", "fulfillment"),
    ("tiktok shop sold count meaning", "research"),
    ("tiktok shop saturated product", "research"),
    ("tiktok creative center product research", "research"),
    ("alibaba supplier checklist", "sourcing"),
    ("tiktok shop new shop probation", "selling"),
    ("tiktok shop creators who post", "creators"),
    ("how to price products on tiktok shop", "pricing"),
    ("tiktok shop product title", "selling"),
    ("tiktok shop account health rating", "selling"),
    ("tiktok shop creator brief template", "creators"),
    ("private label tiktok shop", "sourcing"),
    ("tiktok shop prohibited products", "selling"),
    ("tiktok shop affiliate outreach message", "creators"),
]

FEE_FACTS = [
    "TikTok Shop US referral fee: 6% for most categories; 5% for five fine-jewelry sub-categories and Pre-Owned "
    "(TikTok Shop Seller University, Referral Fees by Category).",
    "Referral fee base = net sales - seller discount + shipping paid by the buyer.",
    "Refund administration fee: 20% of the referral fee, capped at $5 per SKU.",
    "Sellers set affiliate commission between 1% and 80% (TikTok Shop Seller University).",
]


class GenerationError(Exception):
    pass


# --------------------------------------------------------------------------------------------
# Data
# --------------------------------------------------------------------------------------------
def get_client():
    from supabase import create_client
    return create_client(os.getenv("SUPABASE_URL"), os.getenv("SUPABASE_KEY"))


def fetch_trending_products(sb, limit: int = 5) -> list[dict]:
    res = (sb.table("tiktok_products")
             .select("product_name, category, tiktok_price, virality_score, trend_phase")
             .eq("is_active", True)
             .order("virality_score", desc=True)
             .limit(limit).execute())
    return res.data or []


def build_facts(products: list[dict]) -> list[str]:
    facts = list(FEE_FACTS)
    for p in products:
        price = p.get("tiktok_price")
        if price in (None, ""):
            continue
        facts.append(f"Trending product in the TikProfitPro database: {str(p.get('product_name'))[:90]} "
                     f"(category {p.get('category') or 'n/a'}) sells at ${float(price):.2f}.")
    return facts


def existing_posts(sb) -> list[dict]:
    try:
        return sb.table("blog_posts").select("slug,target_keyword,status,created_at,redirect_to").execute().data or []
    except Exception:
        log.exception("could not read blog_posts")
        raise


def already_posted_today(rows: list[dict], now: datetime) -> bool:
    today = now.strftime("%Y-%m-%d")
    return any(str(r.get("created_at") or "").startswith(today) for r in rows)


def next_keyword(rows: list[dict]):
    used = {str(r.get("target_keyword") or "").strip().lower() for r in rows}
    for kw, cat in KEYWORDS:
        if kw not in used:
            return kw, cat
    return None


# --------------------------------------------------------------------------------------------
# Generation
# --------------------------------------------------------------------------------------------
def build_prompt(keyword: str, category: str, facts: list[str], allowed_links: list[str], year: int) -> str:
    links = "\n".join(f"- {SITE}{p}/" if p != "/" else f"- {SITE}/" for p in allowed_links)
    return (
        "You write for TikProfitPro, a product research tool for US TikTok Shop sellers. Write one genuinely "
        f"useful article for the search query: \"{keyword}\". The current year is {year}.\n\n"
        "FACTS (the ONLY numbers you may use; never invent statistics, scores, percentages, prices, "
        "user counts or survey results; if a point needs a number that is not here, explain it without one):\n"
        + "\n".join(f"- {f}" for f in facts) + "\n\n"
        "INTERNAL LINKS (use at least 3, written as Markdown links with these exact URLs; you MUST include "
        f"{SITE}/tools/tiktok-shop-profit-calculator/ and {SITE}/products/; never link to blog.tikprofitpro.shop "
        "or to any other page on tikprofitpro.shop):\n" + links + "\n\n"
        "Return ONLY a JSON object with these keys:\n"
        '  "title": 50-60 characters, search-intent title containing the query,\n'
        '  "slug": kebab-case, lowercase letters, digits and hyphens only,\n'
        '  "meta_description": 145-155 characters, plain value proposition,\n'
        '  "target_keyword": the query,\n'
        f'  "category_tag": "{category}",\n'
        f'  "content_markdown": the article in Markdown, at least {MIN_WORDS} words. Start with a 2-3 sentence '
        "short answer. Use at least 3 '## ' sections; directly under every ## and ### heading put a 2-3 sentence "
        "paragraph that answers it on its own (bottom line up front). Include at least one Markdown comparison "
        "table. Do NOT include an H1, an FAQ section, social links or a sign-off.\n"
        '  "faq_json": exactly 5 objects {"q": question, "a": 2-3 sentence answer}.\n'
        f"Do not mention any year other than {year}. Write in plain US English."
    )


def _payload(model: str, prompt: str) -> dict:
    body = {
        "model": model,
        "messages": [{"role": "system", "content": "You return a single valid JSON object and nothing else."},
                     {"role": "user", "content": prompt}],
        "max_tokens": 6000,
        "temperature": 0.5,
        "response_format": {"type": "json_object"},
    }
    if model.startswith("openai/gpt-oss"):
        body.update({"reasoning_effort": "low", "include_reasoning": False})
    return body


def groq_payload(prompt: str) -> dict:
    """Request body for GROQ_MODEL (JSON mode)."""
    return _payload(GROQ_MODEL, prompt)


def call_llm(prompt: str) -> tuple[str, str]:
    """(raw text, provider). Groq GROQ_MODEL first, then OpenAI fallback. Raises GenerationError."""
    groq_key = os.getenv("GROQ_API_KEY", "")
    groq_model = os.getenv("GROQ_MODEL", "openai/gpt-oss-120b")
    if groq_key:
        try:
            res = requests.post(GROQ_URL, headers={"Authorization": f"Bearer {groq_key}"},
                                json=_payload(groq_model, prompt), timeout=120)
            if res.status_code == 200:
                text = res.json()["choices"][0]["message"]["content"] or ""
                if text.strip():
                    return text, "groq"
            log.warning("Groq answered HTTP %s; trying the OpenAI fallback", res.status_code)
        except (requests.RequestException, KeyError, IndexError, ValueError) as e:
            log.warning("Groq failed (%s); trying the OpenAI fallback", type(e).__name__)
    openai_key = os.getenv("OPENAI_API_KEY", "")
    if openai_key:
        model = os.getenv("OPENAI_FALLBACK_MODEL", "gpt-4o-mini")
        try:
            res = requests.post(OPENAI_URL, headers={"Authorization": f"Bearer {openai_key}"},
                                json=_payload(model, prompt), timeout=120)
            if res.status_code == 200:
                text = res.json()["choices"][0]["message"]["content"] or ""
                if text.strip():
                    return text, "openai"
            log.warning("OpenAI answered HTTP %s", res.status_code)
        except (requests.RequestException, KeyError, IndexError, ValueError) as e:
            log.warning("OpenAI failed (%s)", type(e).__name__)
    raise GenerationError("no AI provider produced an answer (GROQ_API_KEY / OPENAI_API_KEY)")


def parse_post(text: str) -> dict:
    t = text.strip()
    if t.startswith("```"):
        t = re.sub(r"^```(?:json)?\s*|\s*```$", "", t)
    try:
        data = json.loads(t)
    except json.JSONDecodeError as e:
        raise GenerationError(f"invalid JSON: {e.msg}") from None
    if not isinstance(data, dict):
        raise GenerationError("invalid JSON: not an object")
    return data


# --------------------------------------------------------------------------------------------
# Validation (quality gates)
# --------------------------------------------------------------------------------------------
_LINK_RE = re.compile(r"\[[^\]]+\]\(([^)\s]+)\)")
_NUM_RE = re.compile(r"\$\s?\d[\d,]*(?:\.\d+)?|\d[\d,]*(?:\.\d+)?\s?%")
_YEAR_RE = re.compile(r"\b(19|20)\d{2}\b")


def _norm_num(tok: str) -> str:
    v = tok.replace("$", "").replace("%", "").replace(",", "").strip()
    try:
        f = float(v)
    except ValueError:
        return v
    return f"{f:.2f}"


def allowed_numbers(facts: list[str]) -> set[str]:
    out = set()
    for f in facts:
        for tok in _NUM_RE.findall(f):
            out.add(_norm_num(tok))
        for tok in re.findall(r"\d+(?:\.\d+)?", f):
            out.add(_norm_num(tok))
    return out


def internal_path(url: str) -> str | None:
    """Path for a link to the main site (absolute or root-relative), else None."""
    u = url.strip()
    if u.startswith(SITE):
        u = u[len(SITE):] or "/"
    elif not u.startswith("/"):
        return None
    u = u.split("#")[0].split("?")[0]
    return "/" if u in ("", "/") else "/" + u.strip("/")


def validate_post(post: dict, facts: list[str], existing_slugs: set[str], year: int) -> list[str]:
    errors: list[str] = []
    title = str(post.get("title") or "")
    meta = str(post.get("meta_description") or "")
    slug = str(post.get("slug") or "")
    body = str(post.get("content_markdown") or "")
    faq = post.get("faq_json")

    if not 50 <= len(title) <= 60:
        errors.append(f"title must be 50-60 characters (got {len(title)})")
    if not 145 <= len(meta) <= 155:
        errors.append(f"meta_description must be 145-155 characters (got {len(meta)})")
    if not SLUG_RE.match(slug) or len(slug) > 80:
        errors.append("slug must be kebab-case (a-z, 0-9, single hyphens), at most 80 characters")
    elif slug in existing_slugs:
        errors.append("slug already exists; choose another")
    if not str(post.get("target_keyword") or "").strip():
        errors.append("target_keyword is required")
    if not str(post.get("category_tag") or "").strip():
        errors.append("category_tag is required")
    if not isinstance(faq, list) or len(faq) != 5 or not all(
            isinstance(f, dict) and str(f.get("q") or "").strip() and str(f.get("a") or "").strip() for f in faq):
        errors.append("faq_json must be exactly 5 objects with non-empty q and a")

    words = len(re.findall(r"\b\w+\b", body))
    if words < MIN_WORDS:
        errors.append(f"content_markdown must have at least {MIN_WORDS} words (got {words})")
    if re.search(r"^# ", body, re.M):
        errors.append("content_markdown must not contain an H1")
    if len(re.findall(r"^## ", body, re.M)) < 3:
        errors.append("content_markdown needs at least 3 '## ' sections")
    if not re.search(r"^\|.*\|\s*$\n^\|\s*:?-{3,}", body, re.M):
        errors.append("content_markdown needs a Markdown table")
    # BLUF: the line after each heading (skipping blanks) must be a paragraph, not another block.
    lines = body.splitlines()
    for i, line in enumerate(lines):
        if re.match(r"^#{2,3} ", line):
            nxt = next((x for x in lines[i + 1:] if x.strip()), "")
            if not nxt or re.match(r"^(#|\||- |\* |\d+\. |>)", nxt.strip()):
                errors.append(f"heading '{line.strip()[:60]}' must be followed by a short answer paragraph")
                break

    allowed_paths = INTERNAL_PATHS | {f"/blog/{s}" for s in existing_slugs}
    internal = []
    for url in _LINK_RE.findall(body):
        if "blog.tikprofitpro.shop" in url:
            errors.append(f"link to the old blog subdomain is not allowed: {url}")
            continue
        p = internal_path(url)
        if p is None:
            continue
        if p not in allowed_paths:
            errors.append(f"internal link to a page that does not exist: {url}")
        else:
            internal.append(p)
    if len(set(internal)) < 3:
        errors.append("content_markdown needs at least 3 distinct internal links to existing pages")
    for req in REQUIRED_LINKS:
        if req not in internal:
            errors.append(f"content_markdown must link to {SITE}{req}/")

    text = " ".join([title, meta, body] + [f"{f.get('q','')} {f.get('a','')}" for f in (faq or []) if isinstance(f, dict)])
    years = {m.group(0) for m in _YEAR_RE.finditer(text)} - {str(year)}
    if years:
        errors.append(f"mentions years other than {year}: {', '.join(sorted(years))}")
    ok = allowed_numbers(facts)
    bad = sorted({tok.strip() for tok in _NUM_RE.findall(text) if _norm_num(tok) not in ok})
    if bad:
        errors.append("uses figures that are not in FACTS: " + ", ".join(bad[:10]))
    return errors


def generate_post(keyword: str, category: str, facts: list[str], existing_slugs: set[str], year: int) -> dict:
    """One attempt plus ONE retry (invalid JSON or failed checks). Raises GenerationError."""
    links = sorted(INTERNAL_PATHS)
    prompt = build_prompt(keyword, category, facts, links, year)
    last: list[str] = []
    for attempt in (1, 2):
        text, provider = call_llm(prompt)
        try:
            post = parse_post(text)
            errors = validate_post(post, facts, existing_slugs, year)
        except GenerationError as e:
            errors = [str(e)]
            post = None
        if not errors:
            post["_provider"] = provider
            return post
        last = errors
        log.warning("attempt %s rejected: %s", attempt, "; ".join(errors))
        prompt = (build_prompt(keyword, category, facts, links, year)
                  + "\n\nYour previous answer was rejected for these reasons; fix every one:\n- "
                  + "\n- ".join(errors))
    raise GenerationError("post failed validation twice: " + "; ".join(last))


# --------------------------------------------------------------------------------------------
# Publishing
# --------------------------------------------------------------------------------------------
def post_url(slug: str) -> str:
    return f"{SITE}/blog/{slug}/"


def save_post(sb, post: dict, status: str, now: datetime) -> dict:
    row = {
        "slug": post["slug"],
        "title": post["title"],
        "meta_description": post["meta_description"],
        "target_keyword": post["target_keyword"],
        "category_tag": post["category_tag"],
        "content_markdown": post["content_markdown"],
        "faq_json": post["faq_json"],
        "word_count": len(re.findall(r"\b\w+\b", post["content_markdown"])),
        "status": status,
        "published_at": now.isoformat() if status == "published" else None,
        "updated_at": now.isoformat(),
        "source": "autopilot",
    }
    sb.table("blog_posts").insert(row).execute()
    return row


def trigger_deploy() -> bool:
    hook = os.getenv("CF_PAGES_DEPLOY_HOOK", "").strip()
    if not hook:
        return False
    try:
        res = requests.post(hook, timeout=15)
        log.info("Cloudflare Pages deploy hook: HTTP %s", res.status_code)
        return res.status_code < 300
    except requests.RequestException as e:
        log.warning("deploy hook failed: %s", type(e).__name__)
        return False


def ping_indexnow(url: str) -> bool:
    """IndexNow (Bing, Yandex, Seznam...). No-op without INDEXNOW_KEY. The key file is served by the
    frontend build at https://tikprofitpro.shop/<key>.txt (INDEXNOW_KEY set in Cloudflare Pages)."""
    key = os.getenv("INDEXNOW_KEY", "").strip()
    if not key:
        log.warning("INDEXNOW_KEY is not set: skipping the IndexNow ping")
        return False
    payload = {"host": "tikprofitpro.shop", "key": key, "keyLocation": f"{SITE}/{key}.txt", "urlList": [url]}
    try:
        res = requests.post(INDEXNOW_URL, json=payload, timeout=10)
        log.info("IndexNow: HTTP %s", res.status_code)
        return res.status_code in (200, 202)
    except requests.RequestException as e:
        log.warning("IndexNow error: %s", type(e).__name__)
        return False


def mirror_to_ghost(post: dict) -> str | None:
    """Optional (BLOG_GHOST_MIRROR=true): copy to Ghost with canonical_url pointing at the main site."""
    if os.getenv("BLOG_GHOST_MIRROR", "false").strip().lower() not in ("1", "true", "yes"):
        return None
    key = os.getenv("GHOST_ADMIN_API_KEY", "")
    if ":" not in key:
        return None
    import jwt
    kid, secret = key.split(":", 1)
    iat = int(time.time())
    token = jwt.encode({"iat": iat, "exp": iat + 300, "aud": "/admin/"}, bytes.fromhex(secret),
                       algorithm="HS256", headers={"kid": kid})
    mobiledoc = json.dumps({"version": "0.3.1", "markups": [], "atoms": [],
                            "cards": [["markdown", {"markdown": post["content_markdown"]}]], "sections": [[10, 0]]})
    body = {"posts": [{"title": post["title"], "slug": post["slug"], "custom_excerpt": post["meta_description"][:300],
                       "mobiledoc": mobiledoc, "status": "published", "canonical_url": post_url(post["slug"])}]}
    try:
        res = requests.post(os.getenv("GHOST_URL", "https://blog.tikprofitpro.shop") + "/ghost/api/admin/posts/",
                            headers={"Authorization": f"Ghost {token}"}, json=body, timeout=30)
        if res.status_code in (200, 201):
            return res.json()["posts"][0].get("url")
    except (requests.RequestException, KeyError, ValueError):
        log.warning("Ghost mirror failed")
    return None


def run(sb=None, now: datetime | None = None, sleep=time.sleep) -> dict:
    now = now or datetime.now(timezone.utc)
    sb = sb or get_client()
    rows = existing_posts(sb)
    if already_posted_today(rows, now):
        log.info("A post was already created today: skipping (one post a day at most).")
        return {"status": "skipped", "reason": "already_posted_today"}
    pick = next_keyword(rows)
    if not pick:
        log.info("Every calendar keyword has a post: add topics to KEYWORDS.")
        return {"status": "skipped", "reason": "no_keyword"}
    keyword, category = pick
    facts = build_facts(fetch_trending_products(sb))
    slugs = {str(r.get("slug")) for r in rows if r.get("slug")}
    try:
        post = generate_post(keyword, category, facts, slugs, now.year)
    except GenerationError as e:
        log.error("autopilot: %s", e)
        return {"status": "failed", "reason": str(e)}
    status = os.getenv("BLOG_AUTOPILOT_STATUS", "draft").strip().lower()
    status = status if status in ("draft", "published") else "draft"
    save_post(sb, post, status, now)
    result = {"status": status, "slug": post["slug"], "url": post_url(post["slug"]), "provider": post.get("_provider")}
    if status == "published":
        if trigger_deploy():
            # Let the frontend rebuild prerender the post before search engines are told about it.
            sleep(max(0, int(os.getenv("INDEXNOW_DELAY_SECONDS", "300"))))
        result["indexnow"] = ping_indexnow(post_url(post["slug"]))
        result["ghost_url"] = mirror_to_ghost(post)
    log.info("autopilot: %s", result)
    return result


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    print(json.dumps(run(), indent=2))
