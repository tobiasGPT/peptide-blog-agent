-- Syndication state for the distribution job (syndicate.py).
-- A post with reddit_url IS NULL has not been posted to Reddit yet.
alter table blog_posts add column if not exists reddit_url text;

-- Columns main.py writes to agent_runs that may be missing from the original
-- schema. PostgREST rejects inserts with unknown columns, which made the run
-- log silently empty.
alter table agent_runs add column if not exists input_tokens integer;
alter table agent_runs add column if not exists output_tokens integer;
alter table agent_runs add column if not exists fact_check_violations integer;
alter table agent_runs add column if not exists reddit_url text;
