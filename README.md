# Peptide Science Blog Agent

Autonomous agent that writes a weekly peptide-science blog post for the stack-tracker
frontend. Runs on Railway as a scheduled job; pulls papers from PubMed, asks Claude to
write the post, publishes it to Supabase.

## What it does

Every **Monday 08:00 UAE** (Monday 04:00 UTC), Railway spins up this service and runs
`main.py`. The script:

1. **Looks up** every PMID already covered in past posts (queries `blog_posts.sources`)
2. **Searches** PubMed with 7 different queries in parallel (peptide therapeutics,
   cell-penetrating peptide, peptide vaccine, GLP-1, etc.), merges the results,
   ranks by reciprocal-rank fusion, and removes anything already covered
3. **Fetches** full abstracts + metadata via PubMed efetch
4. **Drafts** an accessible weekly roundup with Claude Sonnet 4.6 using a locked
   prompt structure (frontmatter → intro → 4-6 highlights → synthesis → references)
5. **Saves** the markdown to `./posts/` as a backup
6. **Upserts** the post into Supabase `blog_posts` (shared DB with stack-tracker)
7. **Logs** the run into Supabase `agent_runs` for ground-truth audit

All HTTP calls are wrapped in exponential-backoff retry, so a single transient 503
from PubMed/Anthropic/Supabase won't kill a Monday run.

## Architecture

```
              ┌─────────────────────────────────────┐
              │  Railway cron (0 4 * * 1 UTC)       │
              │  project: rare-celebration          │
              │  service: peptide-blog-agent        │
              └─────────────────┬───────────────────┘
                                │ spawns
                                ▼
              ┌─────────────────────────────────────┐
              │  Nixpacks container                 │
              │  python main.py                     │
              └──┬──────────────┬───────────────┬───┘
                 │              │               │
          ┌──────▼─────┐  ┌─────▼─────┐  ┌──────▼──────┐
          │  PubMed    │  │  Claude   │  │  Supabase   │
          │  eutils    │  │  sonnet   │  │  blog_posts │
          │            │  │  4.6      │  │  agent_runs │
          └────────────┘  └───────────┘  └──────┬──────┘
                                                │ read via anon key
                                                ▼
                                       ┌─────────────────┐
                                       │  stack-tracker  │
                                       │  BLOG tab       │
                                       └─────────────────┘
```

No webhooks. No server. The Supabase database is the only stateful component,
and it's shared with stack-tracker so the frontend updates automatically.

## Configuration

Environment variables (set in `.env` locally, in Railway for production):

| Variable | Required | Default | Purpose |
|---|---|---|---|
| `ANTHROPIC_API_KEY` | yes | — | For `claude-sonnet-4-6` |
| `SUPABASE_URL` | yes | — | e.g. `https://lgjtjsdelqafseakofxo.supabase.co` |
| `SUPABASE_SERVICE_ROLE_KEY` | yes | — | Bypasses RLS for writes. **Never expose in frontend.** |
| `NCBI_API_KEY` | no | — | Bumps PubMed rate limit from 3→10 req/s |
| `CONTACT_EMAIL` | no | `tobias@viviandco.com` | NCBI asks requesters to identify themselves |
| `PUBMED_QUERIES` | no | 7 peptide queries (see `main.py`) | Comma-separated queries |
| `MAX_PAPERS` | no | `12` | Max papers per post after dedupe |
| `LOOKBACK_DAYS` | no | `7` | How far back to search PubMed |
| `OVERFETCH_FACTOR` | no | `4` | Fetch `MAX_PAPERS * this` per query to give dedupe headroom |
| `POSTS_DIR` | no | `posts` | Where local backup markdown goes |

## Running locally

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
# paste your keys into .env
python main.py
```

Expected output on a good run:

```
[2026-04-11T08:00:00+00:00] Peptide blog agent
  Queries    : 7 (peptide therapeutics, therapeutic peptide, ...)
  Lookback   : 7 days
  Max papers : 12
  Covered    : 16 PMIDs already in blog_posts (will be excluded)
  PubMed     : 12 new PMIDs after dedupe
  Fetched    : 11 full records with usable abstracts
  Claude     : drafted 15,234 chars
  Saved      : posts/2026-04-18-peptide-roundup.md
  Supabase   : upserted blog_posts row abc123...
```

## Railway deployment

Already deployed. Service `peptide-blog-agent` in project `rare-celebration`
(ID `56676271-f297-4971-b99c-cf64a7e1759f`).

Schedule is set in `railway.json`:
```json
{
  "deploy": {
    "startCommand": "python main.py",
    "cronSchedule": "0 4 * * 1",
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

Two tables, both in the Supabase project shared with stack-tracker:

### `blog_posts`

- SQL: `../stack-tracker/supabase/blog_posts.sql`
- Public read (anon key), service-role write
- Fields: `id`, `slug`, `title`, `content`, `excerpt`, `tags[]`, `sources[]`, `published_at`
- `slug` is `{date}-{slugified_title}` — reruns on the same day with the same title
  upsert, with a different title they create new rows

### `agent_runs`

- SQL: `../stack-tracker/supabase/agent_runs.sql`
- Public read (anon key), service-role write
- Fields: `id`, `agent`, `started_at`, `finished_at`, `status`, `pmids_found`,
  `papers_used`, `post_id`, `error`
- Every execution writes one row regardless of outcome

## Debugging

**"How do I know it ran this Monday?"**

```sql
select agent, started_at, status, pmids_found, papers_used, post_id
from agent_runs
where agent = 'peptide-blog-agent'
order by started_at desc
limit 10;
```

Or `railway logs --service peptide-blog-agent` for the raw stdout.

**"The post is missing content / has hallucinated papers"**

The prompt in `write_post()` has three layers of guards against this:
1. Selection: "Silently skip off-topic papers"
2. References: "References MUST exactly match `###` subsection count"
3. Hard rules: "Never invent data"

If Claude still drifts, tighten the prompt further and redeploy. Never edit the
post in Supabase by hand — always fix the source so future runs stay correct.

**"The agent is picking up too many tangential papers"**

Either narrow the queries in `PUBMED_QUERIES` env var, or add a MeSH filter:
`peptide therapeutics[MeSH]`.

**"I want a different schedule"**

Edit `railway.json` → `deploy.cronSchedule` → `git commit` → `railway up`.
Examples:
- Daily 8am UTC: `0 8 * * *`
- Twice a week Mon/Thu 8am UTC: `0 8 * * 1,4`
- First of every month 9am UTC: `0 9 1 * *`

## Files

```
main.py               # the whole pipeline (~400 lines)
requirements.txt      # httpx, python-dotenv, anthropic
.env.example          # template with setup notes
railway.json          # Nixpacks + cron schedule
.python-version       # 3.12
.railwayignore        # excludes posts/, .env, venv from upload
posts/                # local markdown backups (gitignored)
```

## Cost

- Railway: pay only for execution time on cron trigger (~30-60s/week, pennies)
- Anthropic: ~$0.10-0.20 per post with sonnet-4-6 (~15k chars input, ~15k output)
- PubMed E-utilities: free, no API key required
- Supabase: free tier is fine for this volume
