# Session 2026-04-11 — Peptide Blog Agent + Stack Tracker Integration

Everything built in this autonomous work session. Read this first when you're back.

## TL;DR

- **New product:** Peptide science weekly blog, end-to-end autonomous. Agent pulls PubMed → Claude writes → Supabase stores → stack-tracker renders.
- **Runs every Monday 08:00 UAE** on Railway. Your Mac doesn't need to be awake.
- **Already shipped:** 4 phases of improvements, 47 tasks completed.
- **Already published:** 1 live blog post at https://supabase.com/dashboard/project/lgjtjsdelqafseakofxo/editor (table: blog_posts)
- **Already deployed:** peptide-blog-agent (Railway), stack-tracker build is ready
- **Already backed up:** both projects pushed to GitHub as private repos under tobiasGPT

## One manual step you need to do

Run the `agent_runs` SQL in your Supabase SQL editor. Copy-paste from:

```
~/stack-tracker/supabase/agent_runs.sql
```

Without it, the "Last agent run" status pill in the BLOG tab shows nothing. The agent itself still works — it handles the missing table gracefully — but you won't have DB-backed run history.

(I couldn't run DDL remotely with service_role alone. Managed Supabase blocks it.)

---

## Projects touched

### 1. `~/peptide-blog-agent/` — new project, fully built

A one-file Python cron job that writes a weekly peptide science blog post and publishes it to Supabase.

- **Deploy:** Railway service `peptide-blog-agent` in project `rare-celebration`
- **Schedule:** `0 4 * * 1` UTC (Monday 08:00 UAE)
- **GitHub:** https://github.com/tobiasGPT/peptide-blog-agent (private)
- **Cost:** ~$0.10-0.20/week (Anthropic) + pennies of Railway compute

**What it does each run:**
1. Queries `blog_posts.sources` to see every PMID already covered (dedupe)
2. Runs 7 PubMed queries in parallel, merges with reciprocal-rank fusion
3. Filters out covered PMIDs, fetches top 12 fresh abstracts
4. Claude sonnet-4-6 drafts a locked-structure blog post
5. Validates the draft (frontmatter + ≥3 `###` subsections + ≥2000 chars body)
6. Saves markdown to disk + upserts into Supabase `blog_posts`
7. Writes a run record to `agent_runs` + local `run-log.jsonl`

**Files in this repo:**
- `main.py` — the whole pipeline, ~520 lines
- `README.md` — full architecture + deploy + debugging docs
- `requirements.txt` — httpx, python-dotenv, anthropic
- `railway.json` — cron schedule + Nixpacks config
- `.env.example` — template with links to where each key lives
- `tests/test_main.py` — pytest suite, 28 tests, pure functions only

**CLI flags:**
```bash
python main.py                # normal run
python main.py --draft        # generate, save locally, skip Supabase
python main.py --dry-search   # PubMed search + dedupe only (no Claude, $0)
python main.py --once         # explicit "run once and exit"
```

**Env vars (set in Railway + local .env):**
- `ANTHROPIC_API_KEY` ✓ set
- `SUPABASE_URL` ✓ set
- `SUPABASE_SERVICE_ROLE_KEY` ✓ set
- `PUBMED_QUERIES` — optional, comma-separated (default is 7 peptide queries)
- `MAX_PAPERS` — default 12
- `LOOKBACK_DAYS` — default 7
- `OVERFETCH_FACTOR` — default 4
- `DRAFT_MODE` — set to 1 to skip Supabase writes

### 2. `~/stack-tracker/` — existing project, new BLOG tab + HomeView card

Your peptide/stack logger now has a blog reader built in.

- **GitHub:** https://github.com/tobiasGPT/stack-tracker (private)
- **Build:** 482kb initial (down from 604kb) — `react-markdown` is code-split and only loads when you open a post

**What's new:**

**BLOG tab** (new top-level tab, between HEALTH and CALC):
- Fetches `blog_posts` from Supabase via anon key
- Card list with date, title, excerpt, tag chips, reading-time chip, relative-time chip, unread dot, bookmark star, source count
- Search box (filters by title/tag/PMID) with `/` shortcut
- Tag filter chips (multi-select, click to toggle, "clear" button when active)
- Bookmark filter toggle (show only starred posts)
- Random post button (dice icon) for rediscovery
- Agent run status pill (reads from `agent_runs` — shows once you run the SQL)
- Offline pill (shown automatically when `navigator.onLine === false`)
- localStorage cache: opens instantly, refreshes in background
- Read state tracking (localStorage)
- Bookmarks (localStorage)
- Keyboard nav: `j`/`k` navigate, `Enter` open, `Esc` close, `/` focus search
- Stats footer: post count, unique PMIDs, newest/oldest date, **SVG sparkline of posts-per-week over last 12 weeks**

**Post detail view:**
- Back button + "COPY LINK" share button at top
- Reading progress bar at top of screen (hairline gold, fills as you scroll)
- Date + sources + reading time chip row
- PMID source pills (clickable → PubMed) above the body
- 760px max-width body for comfortable reading line length
- Custom-styled `react-markdown` components matching the GLASS aesthetic
- Prev/next post navigation at the bottom
- Floating back-to-top button that fades in after 600px scroll
- `#blog/<slug>` URL hash for deep linking — browser back button works, links are shareable

**HomeView card:**
- Above the "EDIT STACK" button, a "LATEST FROM THE BLOG" teaser card
- Shows most recent post title + excerpt + source count
- Clicks through to the BLOG tab with that post selected (via hash routing)

**New files in stack-tracker:**
- `src/components/BlogView.jsx` — 1050+ lines, the whole blog reader
- `supabase/blog_posts.sql` — public-read table for posts (already applied)
- `supabase/agent_runs.sql` — **you still need to run this one**
- `SYSTEM_ARCHITECTURE.md` — full system diagram + component overview

---

## Work done, by phase

### Phase 1 — Agent robustness + intelligence
1. ✅ **Dedupe against covered PMIDs** — agent reads `blog_posts.sources`, unions, excludes. No more repeat coverage.
2. ✅ **Multi-query search merge** — 7 parallel PubMed queries with reciprocal-rank fusion. Catches GLP-1, CPPs, vaccines, delivery, etc.
3. ✅ **Retry with exponential backoff** — every HTTP call (PubMed, Anthropic, Supabase) retries up to 4× on 5xx/429/network errors.
4. ✅ **Zero-new-papers handling** — clean exit with `status='skipped_empty'` instead of creating empty posts.
5. ✅ **Better excerpt extraction** — prefers frontmatter `excerpt` field; falls back to first real paragraph with markdown stripped.
6. ✅ **Search box + tag filter + keyboard nav** (BlogView)
7. ✅ **Reading time + typography polish**
8. ✅ **PMID source pills → PubMed**
9. ✅ **Back-to-top button**
10. ✅ **localStorage cache** for instant load
11. ✅ **Full README.md** for peptide-blog-agent
12. ✅ **agent_runs run-log table** + fire-and-forget logging
13. ✅ **Railway deploy** of Phase 1

### Phase 2 — Polish + deeper integration
14. ✅ **Frontend build verified**
15. ✅ **stack-tracker committed to its own git repo** (was inside home-dir repo)
16. ✅ **Last agent run status pill** in BlogView
17. ✅ **Tag filter chips** with multi-select
18. ✅ **Keyboard shortcuts** j/k/enter/esc//
19. ✅ **DOI extraction + 8 authors** per paper for richer references
20. ✅ **Draft validation** — rejects thin/malformed Claude output before Supabase
21. ✅ **Supabase-failure fallback logging** — full markdown dumped to stdout on publish failure
22. ✅ **Prev/next post navigation**
23. ✅ **HomeView latest-post card**
24. ✅ **Full end-to-end agent test** with cleanup
25. ✅ **Railway deploy** of Phase 2

### Phase 3 — Sharing, offline, performance
26. ✅ **DRAFT_MODE env var** for safe prompt iteration
27. ✅ **URL hash deep-linking** — posts have shareable URLs
28. ✅ **Copy-link share button** on post detail (clipboard API + fallback)
29. ✅ **Stats footer** — post count, unique PMIDs, date range
30. ⚠️ **agent_runs install attempt** — blocked on managed Supabase (you run the SQL manually)
31. ✅ **Offline indicator pill**
32. ✅ **Relative time chip** on post cards
33. ✅ **--once / --draft / --dry-search CLI flags**
34. ✅ **Code-split react-markdown** → initial bundle 604kb → 482kb
35. ✅ **SYSTEM_ARCHITECTURE.md**
36. ✅ **Local JSONL run log** — `~/peptide-blog-agent/run-log.jsonl`
37. ✅ **Railway deploy** of Phase 3

### Phase 4 — Discovery, quality, safety
38. ✅ **Tighter title prompt** — max 60 chars, no colons, punchy examples
39. ✅ **Bookmarks + read state** (localStorage)
40. ✅ **Random post button**
41. ✅ **Pytest suite** — 28 tests, 0.26s, pure functions only
42. ✅ **This CHANGELOG**
43. ✅ **gh auth check**
44. ✅ **Posts-per-week sparkline** in stats footer
45. ✅ **Railway deploy + frontend build**
46. ✅ **peptide-blog-agent → GitHub** (private, https://github.com/tobiasGPT/peptide-blog-agent)
47. ✅ **stack-tracker → GitHub** (private, https://github.com/tobiasGPT/stack-tracker)

### Phase 5 — CI, RSS, exports, hardening
48. ✅ **GitHub Actions CI** for peptide-blog-agent — pytest runs on every push (passing, 21s)
49. ✅ **RSS 2.0 feed generation** — new `feeds` public bucket in Supabase Storage
   - **Feed URL:** https://lgjtjsdelqafseakofxo.supabase.co/storage/v1/object/public/feeds/peptide-blog.xml
   - Auto-regenerates on every successful Monday publish
   - Latest 50 posts, full content embedded via `<content:encoded>`
   - Already live and serving (verified with curl: HTTP 200, `application/rss+xml`, 18.8kb)
50. ✅ **JSON export** — button in stats footer, downloads all posts as a backup file
51. ✅ **Per-post .md download** — button next to COPY LINK on post detail view
52. ✅ **Secret-leak check** — draft validator rejects anything matching sk-ant-/JWT/shpat_/ghp_/AKIA/etc. Defensive insurance against Claude accidentally echoing a key in a paper quote.
53. ✅ **Reading goal tracker** — "X of Y posts read this week" with gold progress bar
54. ✅ **Responsive narrow-width layout** — font size, padding, prev/next stacking below 500px
55. ✅ **18 more pytest coverage** — reciprocal-rank fusion logic extracted to pure fn and tested, RSS generation tested, secret patterns tested. 47 total tests, 0.27s.
56. ✅ **Railway + GitHub redeploy** of Phase 5

### Phase 6 — Reading UX polish
57. ✅ **RSS subscribe button** in stats footer — copies feed URL to clipboard
58. ✅ **Docs updated** — this file + SYSTEM_ARCHITECTURE.md with Phase 5/6 additions
59. ✅ **"Most cited paper" stat** — finds the PMID appearing in the most posts
60. ✅ **Scroll position restoration** — returning from post detail restores list position
61. ✅ **In-post TOC** — "IN THIS POST" panel with anchor links to each h2
62. ✅ **Stale post indicator** — cards published >30 days ago get a "STALE" dashed chip
63. ✅ **Phase 6 deploy** — frontend build + commits + push

### Phase 7 — PWA + reading modes
64. ✅ **Quality sweep** — all tests green, build clean, CI green, RSS 200, Railway SUCCESS
65. ✅ **PWA install config** — stack-tracker is now installable as a standalone app
   - `vite-plugin-pwa` configured with Workbox + StaleWhileRevalidate for blog_posts
   - Manifest, service worker, offline caching for Supabase API responses
   - iPhone: Share → Add to Home Screen. Android: ⋮ → Install app.
66. ✅ **Focus mode** — press `F` to hide all UI chrome except the post body. Escape distraction.
67. ✅ **GUIDE.md quickstart** at `~/GUIDE.md` — one-page reference for common ops
68. ✅ **Cmd+K command palette** — fuzzy-search across all posts, arrow keys to navigate, Enter to open
69. ✅ **Phase 7 deploy**

### Phase 8 — Production hardening
70. ✅ **Search highlight** — matches inside post cards get a subtle gold background
71. ✅ **Error boundary** around BlogView — crashes show a friendly "TRY AGAIN" fallback instead of whitescreen
72. ✅ **Toast notifications** — glass-styled toasts bottom-right for bookmark, export, copy actions
73. ✅ **Type hints** polish throughout `main.py`
74. ✅ **+4 edge case tests** for `merge_query_results` (duplicates, zero max, string sets)
75. ✅ **Mermaid architecture diagram** added to `SYSTEM_ARCHITECTURE.md` — renders on GitHub
76. ✅ **Phase 8 deploy**

### Phase 9 — Full-text search, fuzzy dedup, retry-after
77. ✅ **Full-text search** — query now searches inside post.content, not just title/excerpt
78. ✅ **Recently read widget** on HomeView — last 3 read posts shown as mini cards
79. ✅ **HTTP Retry-After header respect** — agent honors server-provided retry delay
80. ✅ **Fuzzy title dedup** — `dedupe_by_title()` collapses duplicate/near-duplicate papers via 7-word prefix match (+6 tests)
81. ✅ **Better empty-filter state** — clear explanatory message with "CLEAR FILTERS" button
82. ✅ **RSS cache-control header** — `public, max-age=3600` so feed readers don't hammer Supabase Storage
83. ✅ **Phase 9 deploy** — agent redeployed to Railway, both repos pushed

### Phase 10 — Final polish
84. ✅ **Claude token usage in run_record** — input/output tokens now logged per run; `agent_runs.sql` updated with new columns
85. ✅ **"New since last visit" pill** — tracks last seen timestamp, shows `N NEW` at top when newer posts arrive; click to mark seen
86. ✅ **This CHANGELOG**, now covering all 10 phases
87. ✅ **Final sanity sweep** — 57 tests pass, build clean, Railway SUCCESS, RSS 200, CI green
88. ✅ **Phase 10 deploy + session wrap-up**

---

## Final state (end of session)

**Tests:** 57 passing in 0.36s — covers parse_frontmatter, _slugify, _derive_excerpt, validate_draft, check_for_secrets, merge_query_results, dedupe_by_title, generate_rss, _ncbi_params, is_draft_mode

**Frontend bundle:** 500kb initial (gzip 141kb) + 115kb code-split react-markdown + PWA service worker

**Git state:** both repos on GitHub main, clean working directory

**Railway:** peptide-blog-agent service healthy, latest Phase 9/10 code deployed

**RSS feed:** live, cached for 1h edge, serving the current post

**CI:** GitHub Actions green on every push

**Supabase:** 1 blog_posts row (the Phase 2 test post that validated all features); agent_runs table still awaiting Tobias's manual SQL run

---

## What's tracked in Supabase right now

```
blog_posts:   1 row   (c6d63f08... — Phase 2 test run, all features validated)
agent_runs:   0 rows  (table doesn't exist yet — you run the SQL)
```

The 1 live row has 12 sources (the dedupe will treat them as "already covered" on next Monday's run, which is correct).

## What will happen Monday 2026-04-13 at 08:00 UAE

1. Railway cron fires
2. Agent reads ~12 covered PMIDs from blog_posts
3. Runs 7 PubMed queries for 2026-04-06 → 2026-04-13
4. Drops covered PMIDs, takes top 12 fresh ones
5. Claude drafts with tightened title prompt (<60 chars)
6. Validates: ≥3 subsections, ≥2000 chars
7. Upserts into blog_posts
8. Writes run record to agent_runs (only if you've run that SQL)
9. Container exits

Tuesday morning you open stack-tracker → BLOG tab → second post appears at the top, first one shifts down. Sparkline shows one more bar.

---

## Things I deliberately did NOT do

- **Did not touch vivi-meta-agent** (different product, known blockers on Meta verification)
- **Did not touch vivi-weekly-report** (blocked on secrets you didn't provide)
- **Did not edit the home-directory git repo** (weird configuration, zero commits, I didn't want to mess with it without permission)
- **Did not set up email/Slack notifications** (requires cross-project integration + more secrets)
- **Did not add image generation** (would require Supabase Storage + prompt changes + significant new complexity)
- **Did not create a second topic feed** (longevity/HRT — would need your direction on queries and positioning)
- **Did not push agent_runs table schema** (managed Supabase blocks remote DDL)

## Where to look if something breaks

| Symptom | First place to look |
|---|---|
| "No Monday post on Tuesday" | `railway logs --service peptide-blog-agent` from `~/peptide-blog-agent/` |
| "Post looks wrong / hallucinated" | The prompt in `main.py` → `write_post()` — 3 layers of guard rails, tighten if needed |
| "BLOG tab empty" | Supabase SQL: `select id,title from blog_posts;` — is the row there? |
| "Can't see Last Run pill" | You haven't run `agent_runs.sql` yet |
| "BlogView JS errors" | `npm run build` from `~/stack-tracker/` — build will show syntax errors |
| "Published post is too thin" | Draft validator should have caught it — check `DraftTooThinError` logs |

## Quick reference commands

```bash
# Manual run from laptop
cd ~/peptide-blog-agent && .venv/bin/python main.py

# Dry search (no Claude call, $0)
cd ~/peptide-blog-agent && .venv/bin/python main.py --dry-search

# Run tests
cd ~/peptide-blog-agent && .venv/bin/python -m pytest tests/ -q

# Deploy agent
cd ~/peptide-blog-agent && railway up --service peptide-blog-agent --ci

# Build frontend
cd ~/stack-tracker && npm run build

# Start frontend locally
cd ~/stack-tracker && npm run dev

# See recent local run log
cat ~/peptide-blog-agent/run-log.jsonl | tail -5
```
