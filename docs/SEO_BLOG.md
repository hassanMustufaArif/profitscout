# SEO blog on the main site (2026-12-03)

Canonical home for new posts: **https://tikprofitpro.shop/blog/<slug>/** (prerendered by the
frontend build). The Ghost blog at blog.tikprofitpro.shop keeps its existing posts; `/publish-blog-post`
is unchanged.

## Pieces
- `supabase/migrations/20261203_seo_blog.sql`: `blog_posts` table (idempotent; RLS on, service role only).
- `blog.py`: public `GET /blog/posts`, `GET /blog/posts/{slug}`, `GET /sitemap.xml`. Only
  `status='published'`, `published_at <= now()`, `redirect_to IS NULL` rows are ever returned.
  The API sitemap adds a post only `BLOG_SITEMAP_DELAY_MINUTES` (default 30) after publishing, so the
  frontend deploy has time to prerender it.
- `autopilot.py`: one post per UTC day at most, JSON output from `GROQ_MODEL` (OpenAI
  `OPENAI_FALLBACK_MODEL`, default gpt-4o-mini, as fallback), quality gates, one retry, saved as
  **draft** unless `BLOG_AUTOPILOT_STATUS=published`.

## Environment (Render)
| Var | Default | Purpose |
|---|---|---|
| `BLOG_AUTOPILOT_STATUS` | `draft` | `published` lets autopilot publish without a human edit (not recommended until the blog cleanup is done) |
| `BLOG_MIN_WORDS` | `900` | minimum article length |
| `CF_PAGES_DEPLOY_HOOK` | empty | Cloudflare Pages deploy hook URL; called after a publish so the post is prerendered |
| `INDEXNOW_DELAY_SECONDS` | `300` | wait after the deploy hook before pinging IndexNow |
| `INDEXNOW_KEY` | empty | IndexNow key; no-op when empty. Set the SAME value in Cloudflare Pages so the build writes `/<key>.txt` |
| `BLOG_GHOST_MIRROR` | `false` | also copy published posts to Ghost with `canonical_url` -> main site |
| `BLOG_SITEMAP_DELAY_MINUTES` | `30` | see above |

## Publishing a draft by hand
In Supabase: `update blog_posts set status='published', published_at=now(), updated_at=now() where slug='...';`
then trigger the Cloudflare Pages deploy (or wait for the next one).

## Blog subdomain
Ghost cannot 301 the whole subdomain by itself. Options (manual, owner decision):
1. Keep Ghost for the old posts, clean them up (draft the 83 redirected posts so Ghost's sitemap drops them),
   and for each post that gets rewritten on the main site add a Ghost redirect (`redirects.yaml`) to
   `https://tikprofitpro.shop/blog/<slug>/`.
2. Once every worthwhile post is moved, add a Cloudflare Redirect Rule on `blog.tikprofitpro.shop/*`
   -> `https://tikprofitpro.shop/blog/` (301), mapping known slugs first.
