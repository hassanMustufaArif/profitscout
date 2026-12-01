-- Creators v2 + one-time product unlocks (2026-12-02). Additive only: IF NOT EXISTS everywhere,
-- nothing is dropped, renamed or rewritten. Safe to run twice. NOT run by Hark; run it in the
-- Supabase SQL editor before turning CREATORS_V2_ENABLED / FREE_BLUR_ENABLED on.

-- 1. creators: columns the weekly Apify job fills (Kalodata metrics are never touched by it)
alter table if exists public.creators add column if not exists followers        bigint;
alter table if exists public.creators add column if not exists video_count      int;
alter table if exists public.creators add column if not exists promo_views      bigint;
alter table if exists public.creators add column if not exists best_video_url   text;
alter table if exists public.creators add column if not exists earns_commission boolean;
alter table if exists public.creators add column if not exists source           text;      -- kalodata | apify_lergassy
alter table if exists public.creators add column if not exists last_fetched_at  timestamptz;
alter table if exists public.creators add column if not exists creator_name     text;
alter table if exists public.creators add column if not exists contact_email    text;
alter table if exists public.creators add column if not exists profile_url      text;
alter table if exists public.creators add column if not exists tiktok_url       text;
alter table if exists public.creators add column if not exists username         text;

-- 2. product_creators: one row per (product, creator) with the proof
create table if not exists public.product_creators (
  tiktok_product_id text not null,
  tiktok_handle     text not null,
  revenue           numeric,
  data_end_date     date,
  primary key (tiktok_product_id, tiktok_handle)
);
alter table public.product_creators add column if not exists followers        bigint;
alter table public.product_creators add column if not exists promo_videos     int;
alter table public.product_creators add column if not exists promo_views      bigint;
alter table public.product_creators add column if not exists best_video_url   text;
alter table public.product_creators add column if not exists best_video_views bigint;
alter table public.product_creators add column if not exists last_posted      timestamptz;
alter table public.product_creators add column if not exists earns_commission boolean;
alter table public.product_creators add column if not exists source           text;
alter table public.product_creators add column if not exists last_fetched_at  timestamptz;
create index if not exists product_creators_product_idx on public.product_creators (tiktok_product_id);
create index if not exists product_creators_fetched_idx on public.product_creators (last_fetched_at);

-- creators upsert target (already created by 20261111_launch_day.sql; repeated as a no-op)
create unique index if not exists creators_handle_full on public.creators (tiktok_handle);
create index if not exists creators_niche_idx on public.creators (niche);

-- 3. one-time unlocks bought with the Lemon Squeezy "Unlock product" variant (LS_UNLOCK_VARIANT_ID).
--    product_id = tiktok_products.id (uuid as text). product_id NULL = an unused reveal from a pack
--    (UNLOCK_PACK_SIZE > 1), claimed later with POST /products/{id}/unlock/claim.
--    Separate from credit_unlocks on purpose: the credit system is not involved.
create table if not exists public.product_unlocks (
  id          bigserial primary key,
  user_id     uuid        not null,
  user_email  text,
  product_id  text,
  kind        text        not null default 'all' check (kind in ('creators', 'suppliers', 'all')),
  paid_at     timestamptz not null default now(),
  order_id    text        not null,
  slot        int         not null default 0,
  revoked_at  timestamptz,
  created_at  timestamptz not null default now(),
  unique (order_id, slot)
);
create index if not exists product_unlocks_user_idx on public.product_unlocks (user_id, product_id);

-- Service role only (same rule as the other core tables).
alter table public.product_unlocks enable row level security;
revoke all on public.product_unlocks from anon;
alter table public.product_creators enable row level security;
revoke all on public.product_creators from anon;
