# Peptide Science Blog Agent

Autonomous pipeline that writes peptide-science blog posts for the stack-tracker
frontend. Runs on Railway as a scheduled job; pulls papers from PubMed, asks Claude to
write the post, fact-checks it with a second model, publishes it to Supabase, then
syndicates it to Reddit.

## What it does

Every **2 hours** on the hour, Railway spins up this service and runs `main.py`. The script:

1. **Looks up** every PMID already covered in past posts (queries `blog_posts.sources`)
2. **Searches** PubMed with 7 different queries (peptide therapeutics,
   cell-penetrating peptide, peptide vaccine, GLP-1, etc.), merges the results,
   ranks by reciprocal-rank fusion, and removes anything already covered
3. **Fetches** full abstracts + metadata via PubMed efetch
4. **Drafts** an accessible research roundup with Claude Sonnet 4.6 using a locked
   prompt structure (frontmatter → intro → 4-6 highlights → synthesis → references)
5. **Fact-checks** every `###` section against its source abstract with Claude
   Haiku 4.5; flagged sections (and their reference entries) are stripped before
   publish. `sources:` is then rewritten from the PMIDs actually cited in the body.
6. **Saves** the markdown to `./posts/` (local runs only — Railway containers are
   ephemeral, so the Supabase row is the real record)
7. **Upserts** the post into Supabase `blog_posts` (shared DB with stack-tracker)
   and regenerates the RSS feed
8. **Logs** the run into Supabase `agent_runs` for ground-truth audit
9. **Hands off** to `syndicate.py`, which posts the newest unsyndicated post to
   r/Stackalicious and records the Reddit URL back on the row

All HTTP calls are wrapped in exponential-backoff retry, so a single transient 503
from PubMed/Anthropic/Supabase won't kill a run.

## Architecture

```
              ┌─────────────────────────────────────┐
              │  Railway cron (0 */2 * * * UTC)     │
              │  project: rare-celebration          │
              │  service: peptide-blog-agent        │
              └─────────────────┬───────────────────┘
                                │ spawns
                                ▼
              ┌─────────────────────────────────────┐
              │  Nixpacks container                 │
              │  python main.py                     │
              │   ├─ draft   (sonnet-4-6)           │
              │   ├─ verify  (haiku-4-5)            │
              │   └─ syndicate.py (reads from DB)   │
              └──┬──────────────┬───────────────┬───┘
                 │              │               │
          ┌──────▼─────┐  ┌─────▼─────┐  ┌──────▼──────┐
          │  PubMed    │  │  Claude   │  │  Supabase   │
          │  eutils    │  │           │  │  blog_posts │
          │            │  │           │  │  agent_runs │
          └────────────┘  └───────────┘  └──────┬──────┘
                                                │ read via anon key
                                                ▼
                                       ┌─────────────────┐
                                       │  stack-tracker  │
                                       │  BLOG tab       │
                                       └─────────────────┘
```

No webhooks. No server. The Supabase database is the only stateful component —
it's shared with stack-tracker (so the frontend updates automatically) and it's
also the bus between the content pipeline and the syndication job:
`blog_posts.reddit_url IS NULL` means "not yet posted to Reddit".

## Configuration

Environment variables (set in `.env` locally, in Railway for production):

| Variable | Required | Default | Purpose |
|---|---|---|---|
| `ANTHROPIC_API_KEY` | yes | — | Drafting (`claude-sonnet-4-6`) + fact-check (`claude-haiku-4-5`) |
| `SUPABASE_URL` | yes | — | e.g. `https://lgjtjsdelqafseakofxo.supabase.co` |
| `SUPABASE_SERVICE_ROLE_KEY` | yes | — | Bypasses RLS for writes. **Never expose in frontend.** |
| `NCBI_API_KEY` | no | — | Bumps PubMed rate limit from 3→10 req/s |
| `CONTACT_EMAIL` | no | `tobias@viviandco.com` | NCBI asks requesters to identify themselves |
| `PUBMED_QUERIES` | no | 7 peptide queries (see `main.py`) | Comma-separated queries |
| `MAX_PAPERS` | no | `12` | Max papers per post after dedupe |
| `LOOKBACK_DAYS` | no | `1` | How far back to search PubMed |
| `OVERFETCH_FACTOR` | no | `4` | Fetch `MAX_PAPERS * this` per query to give dedupe headroom |
| `POSTS_DIR` | no | `posts` | Where local backup markdown goes |
| `BLOG_SITE_URL` | no | `https://stackalicious.redlineai.ae` | Public site URL used in RSS links + Reddit posts |
| `REDDIT_CLIENT_ID` / `REDDIT_CLIENT_SECRET` / `REDDIT_USERNAME` / `REDDIT_PASSWORD` | no | — | Script-app OAuth for syndication; skipped when unset |
| `REDDIT_SUBREDDIT` | no | `Stackalicious` | Target subreddit |
| `SYNDICATE_MAX_AGE_DAYS` | no | `2` | Don't syndicate posts older than this |

## Running locally

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
# paste your keys into .env
python main.py            # full pipeline
python main.py --draft    # generate + save locally, skip Supabase/Reddit
python main.py --dry-search  # PubMed search only, costs $0
python syndicate.py       # syndication only (retry a missed Reddit post)
```

Expected output on a good run:

```
[2026-06-10T08:00:00+00:00] Peptide blog agent
  Queries    : 7 (peptide therapeutics, therapeutic peptide, ...)
  Lookback   : 1 days
  Max papers : 12
  Covered    : 16 PMIDs already in blog_posts (will be excluded)
  PubMed     : 12 new PMIDs after dedupe
  Fetched    : 11 full records with usable abstracts
  Claude     : drafted 15,234 chars (in=14200, out=4100)
  Fact-check : all sections supported by their abstracts
  Saved      : posts/2026-06-10-peptide-roundup.md
  Supabase   : upserted blog_posts row abc123...
  RSS feed   : https://.../feeds/peptide-blog.xml
  Reddit     : https://reddit.com/r/Stackalicious/...
```

## Hosting on a VPS (systemd timer)

Because this is a stateless scheduled job, a plain VPS with a systemd timer is a
clean fit. Files live in `deploy/`. The pattern is **one `.service` + one `.timer`
per agent** — a single timer does not run multiple agents; each pair is independent
and they're all visible together via `systemctl list-timers`.

On the box (as a sudo user):

```bash
git clone https://github.com/tobiasGPT/peptide-blog-agent /tmp/pba
sudo bash /tmp/pba/deploy/deploy.sh
# then paste real keys into the .env it created:
sudo -u agent nano /opt/agents/peptide-blog-agent/.env
sudo systemctl start peptide-blog-agent.service   # test run now
journalctl -u peptide-blog-agent.service -f       # watch it
```

`deploy.sh` is idempotent — re-run it (or `git pull` in `/opt/agents/peptide-blog-agent`
+ `deploy.sh`) to ship updates. It creates an unprivileged `agent` user, builds the
venv, installs the units, sets the box to UTC, and enables the timer.

Secrets: the agent reads `/opt/agents/peptide-blog-agent/.env` (mode 600, owned by
`agent`). The Supabase `service_role` key lives only there — never in the repo, never
committed, never world-readable.

To add another agent later, copy `deploy/peptide-blog-agent.{service,timer}`, rename
to the new agent, adjust `WorkingDirectory`/`OnCalendar`, and run an equivalent deploy.

## RAG Q&A over posts (vector search)

A retrieval layer lets the site answer questions grounded in the published posts,
with citations, refusing when the corpus doesn't cover something. It lives in
Supabase (no separate vector DB — `pgvector` on the existing Postgres) plus two
Edge Functions. See `migrations/2026-06-14_rag_post_chunks.sql` and
`supabase/functions/`.

Pieces:
- **`post_chunks` table** — each post split into ~800-token passages with a
  Voyage `voyage-3.5` embedding (1024-dim), HNSW cosine index.
- **`embed-posts` function** (admin) — chunks + embeds posts into `post_chunks`.
- **`ask` function** (public) — embeds a question, retrieves top passages via
  `match_post_chunks`, and has Claude Sonnet 4.6 answer from only those passages.

Setup (once):
1. Set the Edge Function secrets (never commit these):
   ```bash
   supabase secrets set VOYAGE_API_KEY=...   ANTHROPIC_API_KEY=sk-ant-...
   ```
   (`SUPABASE_URL` / `SUPABASE_SERVICE_ROLE_KEY` are injected automatically.)
2. Backfill embeddings for existing posts:
   ```bash
   curl -X POST "$SUPABASE_URL/functions/v1/embed-posts" \
     -H "Authorization: Bearer $SUPABASE_SERVICE_ROLE_KEY" \
     -H "content-type: application/json" -d '{"force": true}'
   ```
3. Keep it fresh: have the scheduled agent POST `{"post_id": "<new row id>"}` to
   `embed-posts` after each publish (or re-run the backfill on a schedule).

Frontend call:
```js
const { data } = await supabase.functions.invoke("ask", { body: { question } });
// data => { answer, sources: [{ title, slug, similarity }] }
```

> ⚠️ Before making `ask` public, add rate limiting / abuse protection — it spends
> Voyage + Anthropic tokens per call and the anon key is shipped to browsers.

## Railway deployment

Originally deployed on Railway. Service `peptide-blog-agent` in project
`rare-celebration` (ID `56676271-f297-4971-b99c-cf64a7e1759f`).

Schedule is set in `railway.json`:
```json
{
  "deploy": {
    "startCommand": "python main.py",
    "cronSchedule": "0 */2 * * *",
    "restartPolicyType": "NEVER"
  }
}
```

To deploy updates:
```bash
git add main.py          # or whatever you changed
git commit -m "describe the change"
railway up --service peptide-blog-agent --ci
```

To trigger a run manually (outside the cron schedule):
- Open the Railway dashboard for this project
- Click `peptide-blog-agent` → Deployments → "Redeploy"
- Or run locally with `python main.py`

## Database schema

Tables in the Supabase project shared with stack-tracker:

### `blog_posts`

- SQL: `../stack-tracker/supabase/blog_posts.sql` + `migrations/` in this repo
- Public read (anon key), service-role write
- Fields: `id`, `slug`, `title`, `content`, `excerpt`, `tags[]`, `sources[]`,
  `published_at`, `reddit_url`
- `slug` is `{date}-{slugified_title}` — reruns on the same day with the same title
  upsert, with a different title they create new rows
- `sources[]` is derived from the PMIDs actually cited in the post body, so papers
  Claude skipped stay eligible for future posts

### `agent_runs`

- SQL: `../stack-tracker/supabase/agent_runs.sql` + `migrations/` in this repo
- Public read (anon key), service-role write
- Fields: `id`, `agent`, `started_at`, `finished_at`, `status`, `pmids_found`,
  `papers_used`, `post_id`, `error`, `input_tokens`, `output_tokens`,
  `fact_check_violations`, `reddit_url`
- Every execution writes one row regardless of outcome. If the insert is rejected
  (e.g. missing column), the error is printed to the run log — apply the SQL in
  `migrations/` if you see that.

### Migrations

One-off SQL lives in `migrations/`. Apply via the Supabase dashboard SQL editor
(or MCP). All statements are idempotent (`add column if not exists`).

## Debugging

**"How do I know it ran today?"**

```sql
select agent, started_at, status, pmids_found, papers_used, fact_check_violations, post_id
from agent_runs
where agent = 'peptide-blog-agent'
order by started_at desc
limit 10;
```

Or `railway logs --service peptide-blog-agent` for the raw stdout.

**"The post is missing content / has hallucinated papers"**

Defenses, in order:
1. Selection prompt: "Silently skip off-topic papers"
2. Hard rules: "Never invent data"
3. Fact-check pass: every `###` section is verified against its abstract by a
   second model; flagged sections are stripped before publish
4. `validate_draft`: rejects drafts with <3 sections or <2000 chars

If something still slips through, tighten the prompts and redeploy. Never edit the
post in Supabase by hand — always fix the source so future runs stay correct.

**"The agent is picking up too many tangential papers"**

Either narrow the queries in `PUBMED_QUERIES` env var, or add a MeSH filter:
`peptide therapeutics[MeSH]`.

**"Reddit post is missing"**

Run `python syndicate.py` — it picks up the newest post (≤2 days old) with
`reddit_url IS NULL` and retries. Reddit errors that arrive as HTTP 200 with an
errors array (rate limits, etc.) are detected and logged.

**"I want a different schedule"**

Edit `railway.json` → `deploy.cronSchedule` → `git commit` → `railway up`.
Examples:
- Weekly Monday 8am UTC: `0 8 * * 1`
- Twice a week Mon/Thu 8am UTC: `0 8 * * 1,4`
- First of every month 9am UTC: `0 9 1 * *`

## Files

```
main.py               # content pipeline: PubMed → Claude → fact-check → Supabase + RSS
syndicate.py          # distribution job: blog_posts → Reddit (idempotent, DB-driven)
migrations/           # one-off SQL for the shared Supabase DB
requirements.txt      # httpx, python-dotenv, anthropic
.env.example          # template with setup notes
railway.json          # Nixpacks + cron schedule
.python-version       # 3.12
.railwayignore        # excludes posts/, .env, venv from upload
posts/                # local markdown backups (local runs only; gitignored)
tests/                # pure-function unit tests, no network
```

## Cost

- Railway: pay only for execution time on cron trigger (~30-60s/day, pennies)
- Anthropic: ~$0.10-0.20 per post with sonnet-4-6, plus ~$0.01-0.03 for the
  haiku-4-5 fact-check pass
- PubMed E-utilities: free, no API key required
- Supabase: free tier is fine for this volume
