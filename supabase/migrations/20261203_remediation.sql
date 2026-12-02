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

commit;
