-- SECURITY FIX (review #1): the `ask` edge function rate-limits BEFORE spending
-- Voyage + Anthropic tokens, but its protection lived only in the function. Both
-- RPCs it calls (ask_rate_check, match_post_chunks) were EXECUTE-able by `anon`
-- (the browser key) and `authenticated`, so an attacker could:
--   * call match_post_chunks directly  -> free, UN-rate-limited pgvector/HNSW DoS
--   * call ask_rate_check directly      -> pre-exhaust the global window to 429 everyone
-- and, by calling `ask` legitimately, run an unbounded LLM bill (no daily cap).
--
-- This migration (a) hard-revokes both RPCs (and the backing tables) from anon /
-- authenticated and grants them only to service_role (the edge function's client),
-- (b) adds a hard GLOBAL DAILY cap as a real spend ceiling, and (c) pins a stable
-- search_path on match_post_chunks (advisor: function_search_path_mutable).
--
-- Applied to the shared Supabase project (lgjtjsdelqafseakofxo).
-- Pair this with provider-side spend limits on the Anthropic + Voyage keys.

-- (a) + (b): re-create ask_rate_check with an added global daily backstop.
--            CREATE OR REPLACE preserves grants; we set them explicitly below.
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
      (v_ip,     60::int,     10::int),    -- per IP:  10 / minute
      (v_ip,     3600::int,   60::int),    -- per IP:  60 / hour
      ('global', 60::int,     60::int),    -- global:  60 / minute
      ('global', 3600::int,  600::int),    -- global: 600 / hour
      ('global', 86400::int, 5000::int)    -- global: 5000 / day  (hard spend ceiling)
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

  -- Cleanup runs at most once per hour. Keep ~25h so the daily bucket survives.
  if v_first_of_hour then
    delete from rate_limit_counters where window_start < now() - interval '25 hours';
  end if;

  return true;
end;
$$;

-- (c): pin search_path so object refs can't be schema-shadowed.
create or replace function match_post_chunks(
  query_embedding vector(1024),
  match_count     int   default 8,
  min_similarity  float default 0.0
)
returns table (id uuid, post_id uuid, content text, similarity float, title text, slug text)
language sql stable
set search_path = public, extensions
as $$
  select pc.id, pc.post_id, pc.content,
         1 - (pc.embedding <=> query_embedding) as similarity,
         bp.title, bp.slug
  from post_chunks pc
  join blog_posts bp on bp.id = pc.post_id
  where pc.embedding is not null
    and 1 - (pc.embedding <=> query_embedding) >= min_similarity
  order by pc.embedding <=> query_embedding
  limit match_count;
$$;

-- (a): lock execution to service_role only (the edge function's client).
revoke execute on function public.ask_rate_check(text)                         from public, anon, authenticated;
revoke execute on function public.match_post_chunks(vector, int, float)        from public, anon, authenticated;
grant  execute on function public.ask_rate_check(text)                         to service_role;
grant  execute on function public.match_post_chunks(vector, int, float)        to service_role;

-- Defense in depth: deny direct table access to the public roles (RLS already
-- denies rows, but revoke the grants too so the surface is the function layer only).
revoke all on table public.post_chunks         from anon, authenticated;
revoke all on table public.rate_limit_counters from anon, authenticated;
