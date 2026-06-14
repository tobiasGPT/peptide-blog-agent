-- Rate limiting for the public `ask` edge function.
-- The anon key ships in the browser, so `ask` is effectively public and spends
-- Voyage + Anthropic tokens per call. ask_rate_check() enforces a per-IP cap
-- (stops casual abuse) AND a global cap (hard ceiling on token spend even if a
-- caller spoofs X-Forwarded-For to dodge the per-IP limit).
--
-- Applied to the shared Supabase project (lgjtjsdelqafseakofxo).
-- Called from supabase/functions/ask/index.ts via supabase.rpc("ask_rate_check").

create table if not exists rate_limit_counters (
  bucket       text        not null,   -- "<scope>:<window_seconds>", e.g. "ip:1.2.3.4:60"
  window_start timestamptz not null,   -- fixed-window bucket start
  count        integer     not null default 0,
  primary key (bucket, window_start)
);

create index if not exists rate_limit_counters_window_idx
  on rate_limit_counters (window_start);

-- Service-role only (edge functions use the service key, which bypasses RLS).
alter table rate_limit_counters enable row level security;

-- Returns TRUE if the request is allowed, FALSE if any limit is exceeded.
-- Fixed-window counters: simple, atomic (insert .. on conflict .. returning),
-- and self-cleaning. Each policy increments its own counter; a request is
-- allowed only if every policy is still under its max.
-- Policy order matters: per-IP rules come FIRST, then the global backstop. The
-- loop denies (returns) on the first breached policy WITHOUT incrementing the
-- later counters — so an over-limit IP never bumps the shared global bucket.
-- (If denied requests counted toward `global`, a single abuser at ~100 req/min
-- would drain the global minute budget and 429 every other visitor.)
create or replace function ask_rate_check(p_ip text)
returns boolean
language plpgsql
security definer
set search_path = public
as $$
declare
  v_ip  text := 'ip:' || coalesce(nullif(trim(p_ip), ''), 'unknown');
  pol   record;
  v_win_start timestamptz;
  v_count     int;
  v_first_of_hour boolean := false;
begin
  for pol in
    select * from (values
      (v_ip,     60::int,   10::int),   -- per IP:  10 / minute
      (v_ip,     3600::int,  60::int),  -- per IP:  60 / hour
      ('global', 60::int,    60::int),  -- global:  60 / minute  (token-budget backstop)
      ('global', 3600::int, 600::int)   -- global: 600 / hour
    ) as t(scope, win, max)
  loop
    v_win_start := to_timestamp(floor(extract(epoch from now()) / pol.win) * pol.win);
    insert into rate_limit_counters (bucket, window_start, count)
    values (pol.scope || ':' || pol.win, v_win_start, 1)
    on conflict (bucket, window_start)
    do update set count = rate_limit_counters.count + 1
    returning count into v_count;

    if pol.scope = 'global' and pol.win = 3600 and v_count = 1 then
      v_first_of_hour := true;  -- gate cleanup to ~once/hour, off the hot path
    end if;

    -- Deny the moment any policy is exceeded, BEFORE touching later counters.
    if v_count > pol.max then
      return false;
    end if;
  end loop;

  -- Cleanup runs at most once per hour (first request of a new hour window),
  -- so a delete never sits on the per-request hot path.
  if v_first_of_hour then
    delete from rate_limit_counters where window_start < now() - interval '2 hours';
  end if;

  return true;
end;
$$;
