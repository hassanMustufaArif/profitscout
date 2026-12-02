-- Remediation (2026-12-03). Additive and idempotent: IF NOT EXISTS / CREATE OR REPLACE everywhere,
-- nothing is dropped or rewritten. Safe to run twice. NOT run by Hark.
--
-- HOW TO RUN (Supabase > SQL Editor):
--   1. Run PART A (everything down to the "PART B" banner) as one script. It is wrapped in begin/commit.
--   2. Run PART B on its own, statement by statement if your editor wraps scripts in a transaction:
--      CREATE INDEX CONCURRENTLY cannot run inside a transaction block, so PART B is deliberately
--      OUTSIDE begin/commit. CONCURRENTLY builds the indexes without locking writes (imports keep working).
--      If one fails half-way it leaves an INVALID index: drop it (drop index concurrently <name>) and rerun.
--
-- The backend works before this is run: quotas fail open (logged at ERROR), ends_at is skipped,
-- /stats falls back to the old Python path. Run it before relying on those features.

-- ============================================================================================
-- PART A (transactional)
-- ============================================================================================
begin;

-- A1. Per-user daily quotas: one counter per (user, UTC day, kind). Service role only.
create table if not exists public.usage_counters (
  user_id    uuid        not null,
  day        date        not null,
  kind       text        not null,
  count      int         not null default 0 check (count >= 0),
  updated_at timestamptz not null default now(),
  primary key (user_id, day, kind)
);
alter table public.usage_counters enable row level security;
revoke all on public.usage_counters from anon, authenticated;

-- consume_usage: atomically grant up to p_amount units of today's p_cap for (user, kind).
-- Returns {granted, used, cap, resets_at}. granted = 0 means the cap is reached (API answers 429).
-- The row lock (FOR UPDATE) makes concurrent calls for the same user/kind serialize, so the cap holds
-- across workers and instances.
create or replace function public.consume_usage(p_user_id uuid, p_kind text, p_amount int, p_cap int)
returns json
language plpgsql security definer set search_path = public as $$
declare
  v_day   date := (now() at time zone 'utc')::date;
  v_old   int;
  v_grant int;
begin
  insert into usage_counters (user_id, day, kind, count) values (p_user_id, v_day, p_kind, 0)
  on conflict (user_id, day, kind) do nothing;
  select count into v_old from usage_counters
   where user_id = p_user_id and day = v_day and kind = p_kind
   for update;
  v_grant := least(greatest(coalesce(p_amount, 0), 0), greatest(coalesce(p_cap, 0) - v_old, 0));
  if v_grant > 0 then
    update usage_counters set count = v_old + v_grant, updated_at = now()
     where user_id = p_user_id and day = v_day and kind = p_kind;
  end if;
  return json_build_object(
    'granted',   v_grant,
    'used',      v_old + v_grant,
    'cap',       p_cap,
    'resets_at', to_char((v_day + 1)::timestamp, 'YYYY-MM-DD"T"HH24:MI:SS"Z"')   -- next UTC midnight
  );
end $$;
revoke all on function public.consume_usage(uuid, text, int, int) from public, anon, authenticated;

-- Old counters are only needed for today; prune with: delete from usage_counters where day < current_date - 30;

-- A2. Lemon Squeezy: cancelled subscriptions keep Pro only until ends_at.
alter table if exists public.subscriptions add column if not exists ends_at timestamptz;

-- A3. webhook_events: the backend claims each event with INSERT ... ON CONFLICT (id) DO NOTHING, which needs
-- a unique constraint on id. Earlier migrations create it as the primary key; this only adds a unique
-- index when neither a primary key nor a unique index on (id) exists.
create table if not exists public.webhook_events (
  id          text primary key,
  event_name  text,
  received_at timestamptz not null default now()
);
do $$
begin
  if not exists (
    select 1
      from pg_index i
      join pg_attribute a on a.attrelid = i.indrelid and a.attnum = any (i.indkey)
     where i.indrelid = 'public.webhook_events'::regclass
       and i.indisunique and i.indnatts = 1 and a.attname = 'id'
  ) then
    execute 'create unique index webhook_events_id_uniq on public.webhook_events (id)';
  end if;
end $$;
alter table public.webhook_events enable row level security;
revoke all on public.webhook_events from anon, authenticated;

-- A4. Trigram search support for ILIKE '%...%' (indexes in PART B).
do $$
begin
  if exists (select 1 from pg_namespace where nspname = 'extensions') then
    execute 'create extension if not exists pg_trgm with schema extensions';
  else
    execute 'create extension if not exists pg_trgm';
  end if;
end $$;

-- A5. user_events (journey tracking) has no migration of its own: lock it to the service role when it exists.
do $$
begin
  if to_regclass('public.user_events') is not null then
    execute 'alter table public.user_events enable row level security';
    execute 'revoke all on public.user_events from anon, authenticated';
  end if;
end $$;

-- A6. /stats in one round-trip (replaces 5 count queries + a full-table scan in Python).
-- Stage names follow main.py product_stage(): v2 names as stored; for rows with data_end_date the v1 names
-- map hot -> emerging, pass -> saturated, watch -> peaking (growth known) / unknown (growth unknown).
create or replace function public.catalogue_stats()
returns json
language sql stable security definer set search_path = public as $$
  with a as (
    select coalesce(nullif(category, ''), 'Other') as category,
           lower(nullif(btrim(trend_phase), ''))   as phase,
           gmv_growth_pct, data_end_date, window_days, virality_score
      from tiktok_products
     where is_active
  ), s as (
    select a.*,
           case
             when phase is null then 'unknown'
             when data_end_date is null
               or phase in ('emerging', 'rising', 'peaking', 'saturated', 'unknown') then phase
             when phase = 'watch' then case when gmv_growth_pct is null then 'unknown' else 'peaking' end
             when phase = 'hot'  then 'emerging'
             when phase = 'pass' then 'saturated'
             else phase
           end as stage
      from a
  )
  select json_build_object(
    'total',  (select count(*) from s),
    'hot',    (select count(*) filter (where virality_score >= 80) from s),
    'rising', (select count(*) filter (where virality_score >= 65 and virality_score < 80) from s),
    'watch',  (select count(*) filter (where virality_score >= 50 and virality_score < 65) from s),
    'low',    (select count(*) filter (where virality_score < 50) from s),
    'stages', coalesce((select json_object_agg(stage, n) from (select stage, count(*) as n from s group by stage) g), '{}'::json),
    'categories', coalesce((select json_agg(json_build_object('name', category, 'count', n) order by n desc, category)
                              from (select category, count(*) as n from s group by category
                                     order by count(*) desc, category limit 5) c), '[]'::json),
    'data_end_date', (select to_char(max(data_end_date), 'YYYY-MM-DD') from s),
    'window_days', coalesce((select json_agg(w order by w) from (select distinct window_days as w from s
                              where window_days is not null and window_days <> 0) d), '[]'::json)
  );
$$;
revoke all on function public.catalogue_stats() from public, anon, authenticated;

commit;

-- ============================================================================================
-- PART B (NOT in a transaction): run each statement on its own.
-- CREATE INDEX CONCURRENTLY cannot run inside a transaction block (BEGIN ... COMMIT), and the Supabase SQL
-- editor runs a multi-statement script as one transaction, so paste and run these ONE AT A TIME.
-- gin_trgm_ops comes from pg_trgm (A4); the editor's search_path includes the extensions schema.
-- ============================================================================================

-- Paid /products list: is_active = true ORDER BY virality_score DESC, gmv_7d DESC NULLS LAST, id
create index concurrently if not exists tiktok_products_list_idx
  on public.tiktok_products (virality_score desc, gmv_7d desc nulls last, id) where is_active;

-- /creators (and the Free top 10): ORDER BY gmv_total DESC NULLS LAST, tiktok_handle
create index concurrently if not exists creators_gmv_idx
  on public.creators (gmv_total desc nulls last, tiktok_handle);

-- /shops: ORDER BY gmv_total DESC NULLS LAST, id
create index concurrently if not exists shops_gmv_idx
  on public.shops (gmv_total desc nulls last, id);

-- ILIKE '%...%' on search (product_name), the category filter, and similar creators (niche)
create index concurrently if not exists tiktok_products_name_trgm_idx
  on public.tiktok_products using gin (product_name gin_trgm_ops);
create index concurrently if not exists tiktok_products_category_trgm_idx
  on public.tiktok_products using gin (category gin_trgm_ops);
create index concurrently if not exists creators_niche_trgm_idx
  on public.creators using gin (niche gin_trgm_ops);

-- /products and /search ?sort=... (2026-12-03): ORDER BY <col> DESC|ASC NULLS LAST, id on active rows.
-- A btree index can be scanned backwards, so the DESC index also serves sort=...&dir=asc
-- (ASC NULLS FIRST order; the planner may still sort for ASC NULLS LAST, which is fine at this size).
-- sort=virality_score with no other keys uses tiktok_products_list_idx above.
create index concurrently if not exists tiktok_products_gmv_sort_idx
  on public.tiktok_products (gmv_7d desc nulls last, id) where is_active;
create index concurrently if not exists tiktok_products_growth_sort_idx
  on public.tiktok_products (gmv_growth_pct desc nulls last, id) where is_active;
-- also serves ?launched_within=N (launch_date >= today - N)
create index concurrently if not exists tiktok_products_launch_sort_idx
  on public.tiktok_products (launch_date desc nulls last, id) where is_active;
