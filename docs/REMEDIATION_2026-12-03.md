# Remediation 2026-12-03 (backend)

## Run once, in order
1. Supabase > SQL Editor: run **PART A** of `supabase/migrations/20261203_remediation.sql` (one script, it has its own begin/commit).
2. Then run each `create index concurrently ...` statement of **PART B** on its own (CONCURRENTLY cannot run inside a transaction).
3. Render env: set `SUPABASE_JWT_SECRET` (Supabase > Project Settings > API > JWT secret). Without it every request still verifies the token with GoTrue (slower, but correct).
4. Optional env: `GROQ_MODEL`, `OPENAI_FALLBACK_MODEL`, `CREATORS_DAILY_CAP`, `PRODUCT_CREATORS_DAILY_CAP`, `CREATORS_MAX_OFFSET`, `PRO_PRICE_LABEL`, `TRUSTED_PROXY_CIDRS`, `RATE_LIMIT_TRACK`. `LISTING_MODEL` is no longer read.

Before step 1 the backend still works: daily quotas fail open (logged at ERROR), `ends_at` is not stored, `/stats` uses the old Python scan.

## Environment variables
| Name | Default | What |
|---|---|---|
| `SUPABASE_JWT_SECRET` | unset | Verify Supabase access tokens locally (HS256, aud `authenticated`, exp). Unset = GoTrue per request |
| `GROQ_MODEL` | `openai/gpt-oss-120b` | Text model for `/generate-listing`, `/generate-blog-post` and `autopilot.py` |
| `OPENAI_FALLBACK_MODEL` | `gpt-4o-mini` | Used when Groq answers 4xx/5xx/empty and `OPENAI_API_KEY` is set |
| `CREATORS_DAILY_CAP` | `500` | Rows of `/creators` a paid user receives per UTC day (0 = off) |
| `PRODUCT_CREATORS_DAILY_CAP` | `100` | Full `/products/{id}/creators` lists a paid/unlocked user opens per UTC day (0 = off) |
| `CREATORS_MAX_OFFSET` | `2000` | Highest `offset` paid `/creators` accepts (larger values are clamped) |
| `PRO_PRICE_LABEL` | `$39/mo` | `offers.pro_price_label` on `/products`, `/search`, `/products/tier`, `/me` |
| `TRUSTED_PROXY_CIDRS` | Cloudflare's published ranges | Comma-separated CIDRs whose `CF-Connecting-IP` is believed (replaces the built-in list) |
| `RATE_LIMIT_TRACK` | `120/minute` | `/track` rate limit (per user, else IP) |

Quotas fail OPEN on a database error (the request is served, an ERROR is logged) so a DB hiccup never blocks a paying user.
