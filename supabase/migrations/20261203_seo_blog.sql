-- SEO blog (2026-12-03). Additive and idempotent: safe to run twice. NOT run by Hark.
-- Posts written by autopilot.py (or by hand) live here and are served by GET /blog/posts and
-- GET /blog/posts/{slug}; the main site prerenders them at https://tikprofitpro.shop/blog/<slug>/.
-- The service-role backend is the only reader/writer: RLS on, no anon/authenticated grants.

begin;

create table if not exists public.blog_posts (
  id               uuid primary key default gen_random_uuid(),
  slug             text not null unique,
  title            text not null,
  created_at       timestamptz not null default now()
);

-- Columns are added one by one so an older blog_posts table (if one exists) is upgraded in place.
alter table public.blog_posts add column if not exists meta_description text;
alter table public.blog_posts add column if not exists target_keyword   text;
alter table public.blog_posts add column if not exists category_tag     text;
alter table public.blog_posts add column if not exists content_markdown text;
alter table public.blog_posts add column if not exists faq_json         jsonb not null default '[]'::jsonb;
alter table public.blog_posts add column if not exists feature_image    text;
alter table public.blog_posts add column if not exists word_count       int;
-- draft = waiting for a human edit; published = live; archived = withdrawn (kept for history).
alter table public.blog_posts add column if not exists status           text not null default 'draft';
alter table public.blog_posts add column if not exists published_at     timestamptz;
alter table public.blog_posts add column if not exists updated_at       timestamptz not null default now();
-- Consolidation: a post merged into another keeps its row with redirect_to = the winning slug and is
-- never listed by the API or the sitemaps.
alter table public.blog_posts add column if not exists redirect_to      text;
alter table public.blog_posts add column if not exists source           text not null default 'autopilot';
alter table public.blog_posts add column if not exists ghost_url        text;

do $$ begin
  if not exists (select 1 from pg_constraint where conname = 'blog_posts_status_check') then
    alter table public.blog_posts add constraint blog_posts_status_check
      check (status in ('draft', 'published', 'archived'));
  end if;
  if not exists (select 1 from pg_constraint where conname = 'blog_posts_slug_format') then
    alter table public.blog_posts add constraint blog_posts_slug_format
      check (slug ~ '^[a-z0-9]+(-[a-z0-9]+)*$');
  end if;
end $$;

create index if not exists blog_posts_published_idx
  on public.blog_posts (published_at desc) where status = 'published' and redirect_to is null;
create index if not exists blog_posts_target_keyword_idx on public.blog_posts (lower(target_keyword));

alter table public.blog_posts enable row level security;
revoke all on public.blog_posts from anon, authenticated;

commit;
