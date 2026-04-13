"""
Peptide Science Blog Agent
--------------------------
1. Runs multiple PubMed queries in parallel (peptide therapeutics, CPPs, vaccines, GLP-1, etc.)
2. Merges + dedupes by PMID, filters out any paper already covered in past posts.
3. Fetches full abstracts for the top N remaining.
4. Claude drafts an accessible weekly roundup blog post.
5. Saves to ./posts/ and upserts into the Supabase `blog_posts` table.
6. Writes a run record into `agent_runs` so you have a ground-truth log of every execution.

Every HTTP call is wrapped in retry-with-exponential-backoff so a single 503 from
PubMed/Anthropic/Supabase doesn't kill a Monday run.
"""

import argparse
import json
import os
import re
import sys
import time
import traceback
from datetime import datetime, timedelta, timezone
from pathlib import Path
from xml.etree import ElementTree as ET

import httpx
from dotenv import load_dotenv
from anthropic import Anthropic

load_dotenv()

# ---------- Config ----------
ANTHROPIC_API_KEY         = os.environ["ANTHROPIC_API_KEY"]
NCBI_API_KEY              = os.environ.get("NCBI_API_KEY")               # optional, bumps rate limit 3→10 req/s
MAX_PAPERS                = int(os.environ.get("MAX_PAPERS", "12"))
LOOKBACK_DAYS             = int(os.environ.get("LOOKBACK_DAYS", "1"))
POSTS_DIR                 = Path(os.environ.get("POSTS_DIR", "posts"))
CONTACT_EMAIL             = os.environ.get("CONTACT_EMAIL", "tobias@viviandco.com")

# Supabase (shared with stack-tracker)
SUPABASE_URL              = os.environ.get("SUPABASE_URL", "").rstrip("/")
SUPABASE_SERVICE_ROLE_KEY = os.environ.get("SUPABASE_SERVICE_ROLE_KEY")

# Reddit
REDDIT_CLIENT_ID     = os.environ.get("REDDIT_CLIENT_ID")
REDDIT_CLIENT_SECRET = os.environ.get("REDDIT_CLIENT_SECRET")
REDDIT_USERNAME      = os.environ.get("REDDIT_USERNAME")
REDDIT_PASSWORD      = os.environ.get("REDDIT_PASSWORD")
REDDIT_SUBREDDIT     = os.environ.get("REDDIT_SUBREDDIT", "Stackalicious")
REDDIT_USER_AGENT    = f"stackalicious-bot/1.0 by u/{os.environ.get('REDDIT_USERNAME', 'stackalicious')}"


def is_draft_mode() -> bool:
    """Read DRAFT_MODE from env at call time so CLI flags can flip it at runtime."""
    return os.environ.get("DRAFT_MODE", "").lower() in ("1", "true", "yes")

# Local run log (last 30 runs, newline-delimited JSON)
RUN_LOG_PATH              = Path(os.environ.get("RUN_LOG_PATH", "run-log.jsonl"))
RUN_LOG_KEEP              = 30

EUTILS = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"

# Multi-query search: all of these run, get merged, deduped by PMID, and ranked.
# Each entry is a PubMed search term. You can override with PUBMED_QUERIES env var
# (comma-separated) if you ever want to change topics without touching code.
DEFAULT_QUERIES = [
    "peptide therapeutics",
    "therapeutic peptide",
    "cell-penetrating peptide",
    "peptide vaccine",
    "peptide drug delivery",
    "GLP-1 peptide",
    "peptide biologics",
]
SEARCH_QUERIES = [
    q.strip()
    for q in os.environ.get("PUBMED_QUERIES", ",".join(DEFAULT_QUERIES)).split(",")
    if q.strip()
]

# We overfetch from PubMed so the dedupe/filter stage has headroom.
OVERFETCH_FACTOR = int(os.environ.get("OVERFETCH_FACTOR", "4"))


# =============================================================
# HTTP with retry
# =============================================================
def _request(method: str, url: str, *, attempts: int = 4, timeout: float = 30.0, **kw) -> httpx.Response:
    """
    Wrapper for httpx with exponential backoff on network / 5xx / 429 errors.
    Respects the Retry-After header when the server provides one.
    """
    last_exc: Exception | None = None
    for i in range(attempts):
        try:
            r = httpx.request(method, url, timeout=timeout, **kw)
            if r.status_code >= 500 or r.status_code == 429:
                # Honor Retry-After if present (seconds or HTTP-date)
                retry_after = r.headers.get("retry-after") or r.headers.get("Retry-After")
                if retry_after and i < attempts - 1:
                    try:
                        wait = float(retry_after)
                    except ValueError:
                        wait = 1.5 ** i + (0.3 * i)
                    wait = min(wait, 30.0)  # clamp
                    print(f"    retry {i + 1}/{attempts - 1} after {wait:.1f}s (Retry-After) — {r.status_code} from {url}")
                    time.sleep(wait)
                    continue
                raise httpx.HTTPStatusError(
                    f"{r.status_code} from {url}", request=r.request, response=r
                )
            return r
        except (httpx.HTTPError, httpx.TransportError) as e:
            last_exc = e
            if i == attempts - 1:
                raise
            wait = 1.5 ** i + (0.3 * i)
            print(f"    retry {i + 1}/{attempts - 1} after {wait:.1f}s — {type(e).__name__}: {e}")
            time.sleep(wait)
    if last_exc is not None:
        raise last_exc
    raise RuntimeError(f"unreachable retry path for {url}")


def _ncbi_params(extra: dict[str, str]) -> dict[str, str]:
    p: dict[str, str] = {"tool": "vivi-peptide-blog", "email": CONTACT_EMAIL, **extra}
    if NCBI_API_KEY:
        p["api_key"] = NCBI_API_KEY
    return p


# =============================================================
# 1. COVERED — query Supabase for PMIDs we've already written about
# =============================================================
def fetch_covered_pmids() -> set[str]:
    """Return every PMID that's already appeared in `blog_posts.sources`."""
    if not (SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY):
        return set()
    headers = {
        "apikey":        SUPABASE_SERVICE_ROLE_KEY,
        "Authorization": f"Bearer {SUPABASE_SERVICE_ROLE_KEY}",
    }
    try:
        r = _request(
            "GET",
            f"{SUPABASE_URL}/rest/v1/blog_posts?select=sources",
            headers=headers,
        )
        r.raise_for_status()
        covered: set[str] = set()
        for row in r.json():
            for pmid in row.get("sources") or []:
                covered.add(str(pmid))
        return covered
    except Exception as e:
        print(f"    covered-pmid lookup failed — continuing without dedupe: {e}")
        return set()


# =============================================================
# 2. SEARCH — multi-query, merged, deduped
# =============================================================
def merge_query_results(
    query_results: list[list[str]],
    covered: set[str],
    max_papers: int,
) -> list[str]:  # noqa: PLR0915
    """
    Pure function: merge results from multiple PubMed queries using reciprocal-rank
    fusion. Pulled out of fetch_pmids so it's unit-testable without network.

      - Each paper's score = sum of (1/(rank+1)) across queries where it appeared.
      - Papers already in `covered` are excluded entirely.
      - Ties broken by first-seen order (earlier queries win).
      - Returns up to `max_papers` PMIDs.
    """
    scores: dict[str, float] = {}
    first_seen_order: list[str] = []
    for ids in query_results:
        for rank, pmid in enumerate(ids):
            if pmid in covered:
                continue
            scores[pmid] = scores.get(pmid, 0.0) + 1.0 / (rank + 1)
            if pmid not in first_seen_order:
                first_seen_order.append(pmid)

    ranked = sorted(
        scores.items(),
        key=lambda kv: (-kv[1], first_seen_order.index(kv[0])),
    )
    return [pmid for pmid, _score in ranked[:max_papers]]


def fetch_pmids(covered: set[str]) -> list[str]:
    """
    Run every query in SEARCH_QUERIES, union the results, drop anything in `covered`,
    and return up to MAX_PAPERS PMIDs (relevance-ordered, weighted by how many queries
    a paper appeared in).
    """
    today = datetime.now(timezone.utc).date()
    start = today - timedelta(days=LOOKBACK_DAYS)
    date_clause = (
        f'("{start.strftime("%Y/%m/%d")}"[PDAT] : "{today.strftime("%Y/%m/%d")}"[PDAT])'
    )

    per_query_results: list[list[str]] = []

    for q in SEARCH_QUERIES:
        term = f"({q}) AND {date_clause}"
        try:
            r = _request(
                "GET",
                f"{EUTILS}/esearch.fcgi",
                params=_ncbi_params({
                    "db": "pubmed",
                    "term": term,
                    "retmax": str(MAX_PAPERS * OVERFETCH_FACTOR),
                    "sort": "relevance",
                    "retmode": "json",
                }),
            )
            r.raise_for_status()
            ids = r.json().get("esearchresult", {}).get("idlist", [])
            per_query_results.append(ids)
        except Exception as e:
            print(f"    query failed [{q}]: {e}")
            continue
        time.sleep(0.35)  # NCBI politeness

    return merge_query_results(per_query_results, covered, MAX_PAPERS)


# =============================================================
# 3. FETCH — full records (abstract + metadata)
# =============================================================
def fetch_papers(pmids: list[str]) -> list[dict]:
    if not pmids:
        return []
    r = _request(
        "GET",
        f"{EUTILS}/efetch.fcgi",
        params=_ncbi_params({
            "db": "pubmed",
            "id": ",".join(pmids),
            "rettype": "abstract",
            "retmode": "xml",
        }),
        timeout=60,
    )
    r.raise_for_status()
    root = ET.fromstring(r.content)

    papers = []
    for article in root.findall(".//PubmedArticle"):
        pmid = (article.findtext(".//PMID") or "").strip()
        title = (article.findtext(".//ArticleTitle") or "").strip()
        journal = (article.findtext(".//Journal/Title") or "").strip()
        year = (
            article.findtext(".//PubDate/Year")
            or article.findtext(".//PubDate/MedlineDate")
            or ""
        )

        parts = []
        for ab in article.findall(".//Abstract/AbstractText"):
            label = ab.get("Label")
            text = "".join(ab.itertext()).strip()
            if not text:
                continue
            parts.append(f"**{label}:** {text}" if label else text)
        abstract = "\n\n".join(parts).strip()

        # Extract up to 8 authors (was 5) — richer reference lines
        authors = []
        for a in article.findall(".//AuthorList/Author")[:8]:
            last = a.findtext("LastName") or ""
            initials = a.findtext("Initials") or ""
            if last:
                authors.append(f"{last} {initials}".strip())

        # DOI (when available) — lets Claude include a DOI link in references
        doi = ""
        for aid in article.findall(".//ArticleIdList/ArticleId"):
            if (aid.get("IdType") or "").lower() == "doi":
                doi = (aid.text or "").strip()
                break

        if not abstract or len(abstract) < 120:
            continue  # skip shells / letters / errata

        papers.append({
            "pmid": pmid,
            "title": title,
            "journal": journal,
            "year": year,
            "authors": authors,
            "doi": doi,
            "abstract": abstract,
            "url": f"https://pubmed.ncbi.nlm.nih.gov/{pmid}/",
        })

    return dedupe_by_title(papers)


def _normalize_title(title: str) -> str:
    """Lowercase, strip punctuation, collapse whitespace — for fuzzy matching."""
    t = title.lower()
    t = re.sub(r"[^\w\s]", " ", t)
    t = re.sub(r"\s+", " ", t).strip()
    return t


def dedupe_by_title(papers: list[dict]) -> list[dict]:
    """
    Drop papers whose normalized titles are exact duplicates, or share a 7+ word
    prefix with an already-seen paper. Keeps the first occurrence (which is the
    higher-ranked one since papers come in ranked order).
    """
    kept: list[dict] = []
    seen_exact: set[str] = set()
    seen_prefixes: set[str] = set()

    for p in papers:
        norm = _normalize_title(p.get("title") or "")
        if not norm:
            kept.append(p)
            continue
        if norm in seen_exact:
            continue
        words = norm.split()
        if len(words) >= 7:
            prefix = " ".join(words[:7])
            if prefix in seen_prefixes:
                continue
            seen_prefixes.add(prefix)
        seen_exact.add(norm)
        kept.append(p)
    return kept


# =============================================================
# 4. WRITE — Claude drafts the blog post
# =============================================================
def write_post(papers: list[dict]) -> tuple[str, dict]:
    """
    Draft a post from the given papers. Returns (markdown, usage_dict) where
    usage_dict has {"input_tokens", "output_tokens"} from the Anthropic response.
    """
    client = Anthropic(api_key=ANTHROPIC_API_KEY)

    paper_dump = "\n\n---\n\n".join(
        f"PMID: {p['pmid']}\n"
        f"Title: {p['title']}\n"
        f"Journal: {p['journal']} ({p['year']})\n"
        f"Authors: {', '.join(p['authors'])}\n"
        f"DOI: {p.get('doi') or 'n/a'}\n"
        f"URL: {p['url']}\n"
        f"Abstract:\n{p['abstract']}"
        for p in papers
    )

    today_str = datetime.now().strftime("%Y-%m-%d")
    pmids_csv = ", ".join(p["pmid"] for p in papers)

    prompt = f"""You are a science writer specializing in peptide research. Write a daily blog post covering the latest peptide science papers.

Below are {len(papers)} recent papers from PubMed. Write an engaging, accurate blog post for an educated-but-non-specialist audience (think: informed biohackers, longevity enthusiasts, health startup founders).

=== PAPERS ===
{paper_dump}
=== END PAPERS ===

Write the post in this EXACT structure with YAML frontmatter:

---
title: "<MAXIMUM 60 CHARACTERS. Punchy, specific, concrete. One clear hook — not a list. NO colons. NO 'A Week in X' patterns. Examples of good titles: 'Stapling Insulin for Oral Delivery', 'The 2-Charge Cell-Penetrating Peptide', 'Nanodiscs Get a Structural Close-Up'. Examples of bad titles: 'Smarter Peptides, Better Delivery, and Surprising Discoveries', 'This Week in Peptide Science: Multiple Breakthroughs'>"
date: {today_str}
tags: [peptides, research, daily-roundup]
sources: [{pmids_csv}]
excerpt: "<one-sentence summary under 240 characters, punchy, third-person, for the blog list view>"
---

# <same title>

## Today in Peptide Science
One-paragraph intro framing why this week's research matters. Be specific about themes you see across the papers.

## The Highlights
Pick ONLY papers that are genuinely about peptide science (peptide therapeutics, peptide
biology, peptide chemistry, peptide-based diagnostics/vaccines/delivery). Silently skip
any paper that is off-topic, tangential, or whose abstract is too thin to summarize
accurately — do not mention it anywhere in the post.

For the 4–6 strongest peptide-focused papers, write a subsection:

### <shortened paper title>
2–3 paragraphs in plain language covering:
- What they did (the experiment / approach)
- What they found (specific results, with numbers when given)
- Why it matters (practical implication)
- Cite inline as [PMID:12345](url)

## Where the Field Is Heading
One paragraph of synthesis — what pattern is emerging across the papers you covered?
Only reference papers you actually discussed above. Do not mention skipped papers.

## References
Numbered list of ONLY the papers that appear as a "### " subsection in The Highlights above.
Do not add any paper you didn't write a subsection for. The count of entries here MUST equal
the number of ### subsections in The Highlights. Format each entry as:
1. Authors. *Title*. Journal (Year). [PMID:12345](url)

HARD RULES:
- Only state findings that appear in the provided abstracts. Never invent data.
- Explain jargon in parentheses the first time you use it.
- No hedging fluff ("could potentially maybe suggest"). Be confident or omit the claim.
- If a paper is off-topic or has a thin abstract, skip it silently — do not reference it,
  do not mention it, do not allude to it. It simply does not exist in your output.
- References section must EXACTLY match the papers you wrote ### subsections for. No extras.
- The `excerpt:` field in frontmatter is MANDATORY and must be under 240 characters.
- Output ONLY the markdown, starting with the `---` frontmatter. No preamble."""

    resp = client.messages.create(
        model="claude-sonnet-4-6",
        max_tokens=8192,
        messages=[{"role": "user", "content": prompt}],
    )
    usage = {
        "input_tokens":  getattr(resp.usage, "input_tokens", None) if resp.usage else None,
        "output_tokens": getattr(resp.usage, "output_tokens", None) if resp.usage else None,
    }
    return resp.content[0].text.strip(), usage


class DraftTooThinError(Exception):
    """Raised when Claude's draft is too short or malformed to publish."""


class SecretLeakError(Exception):
    """Raised when a draft contains patterns resembling a secret key."""


# Patterns that should NEVER appear in a published post.
# Each is a quick-rejection test — false positives are acceptable, false negatives aren't.
_SECRET_PATTERNS = [
    re.compile(r"sk-ant-[a-zA-Z0-9_-]{20,}"),                    # Anthropic keys
    re.compile(r"eyJ[a-zA-Z0-9_-]{20,}"),                         # JWT header (matches Supabase service_role, plus any JWT)
    re.compile(r"shpat_[a-zA-Z0-9]{20,}"),                        # Shopify admin tokens
    re.compile(r"xox[baprs]-[a-zA-Z0-9-]{10,}"),                  # Slack
    re.compile(r"ghp_[a-zA-Z0-9]{30,}"),                          # GitHub PATs
    re.compile(r"AKIA[0-9A-Z]{16}"),                              # AWS access key
    re.compile(r"SERVICE_ROLE_KEY", re.IGNORECASE),
    re.compile(r"ANTHROPIC_API_KEY", re.IGNORECASE),
]


def check_for_secrets(text: str) -> None:
    """Raise SecretLeakError if the text looks like it contains a secret."""
    for pat in _SECRET_PATTERNS:
        m = pat.search(text)
        if m:
            # Redact the match in the error so logs don't re-leak the value
            preview = m.group(0)[:6] + "…" + m.group(0)[-4:]
            raise SecretLeakError(f"draft contains suspected secret matching {pat.pattern!r} ({preview})")


def validate_draft(draft: str) -> None:
    """
    Reject obviously broken drafts so they never reach Supabase:
      - must have frontmatter
      - must have at least 3 ### subsections in The Highlights
      - body must be at least 2000 chars
      - must not contain any secret-like pattern
    """
    meta, body = parse_frontmatter(draft)
    if not meta:
        raise DraftTooThinError("draft has no frontmatter")

    # Count H3 subsections (the "### " lines under Highlights)
    h3_count = len(re.findall(r"^###\s+\S", body, flags=re.MULTILINE))
    if h3_count < 3:
        raise DraftTooThinError(f"only {h3_count} ### subsections (min 3)")

    if len(body.strip()) < 2000:
        raise DraftTooThinError(f"body is {len(body.strip())} chars (min 2000)")

    # Defensive: refuse to publish anything that could be a leaked key
    check_for_secrets(draft)


# =============================================================
# 5. SAVE — write Markdown to ./posts/
# =============================================================
def save_post(content: str) -> Path:
    POSTS_DIR.mkdir(parents=True, exist_ok=True)
    date = datetime.now().strftime("%Y-%m-%d")
    path = POSTS_DIR / f"{date}-peptide-roundup.md"
    path.write_text(content, encoding="utf-8")
    return path


# =============================================================
# 6. PUBLISH — push to Supabase (stack-tracker's database)
# =============================================================
def parse_frontmatter(md: str) -> tuple[dict, str]:
    meta: dict = {}
    body = md
    m = re.match(r"^---\s*\n(.*?)\n---\s*\n(.*)$", md, re.DOTALL)
    if not m:
        return meta, body
    header, body = m.group(1), m.group(2).lstrip()
    for line in header.splitlines():
        if ":" not in line:
            continue
        key, _, raw = line.partition(":")
        key = key.strip()
        val = raw.strip()
        if (val.startswith('"') and val.endswith('"')) or (val.startswith("'") and val.endswith("'")):
            val = val[1:-1]
        if val.startswith("[") and val.endswith("]"):
            items = [x.strip().strip('"').strip("'") for x in val[1:-1].split(",")]
            meta[key] = [x for x in items if x]
        else:
            meta[key] = val
    return meta, body


def _slugify(text: str) -> str:
    s = text.lower()
    s = re.sub(r"[^\w\s-]", "", s)
    s = re.sub(r"[\s_-]+", "-", s).strip("-")
    return s[:80] or f"post-{int(time.time())}"


def _derive_excerpt(meta: dict, body: str) -> str:
    """Prefer frontmatter excerpt, fall back to first real paragraph."""
    fm = (meta.get("excerpt") or "").strip()
    if fm:
        return fm[:280]
    for chunk in body.split("\n\n"):
        c = chunk.strip()
        if not c or c.startswith("#"):
            continue
        # Strip any surviving markdown syntax for a clean excerpt
        c = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", c)  # links
        c = re.sub(r"\*\*([^*]+)\*\*", r"\1", c)        # bold
        c = re.sub(r"\*([^*]+)\*", r"\1", c)            # italic
        return c[:280]
    return ""


def publish_to_supabase(full_markdown: str) -> str | None:
    if not (SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY):
        return None

    meta, body = parse_frontmatter(full_markdown)
    title = meta.get("title") or f"Peptide Roundup — {datetime.now():%Y-%m-%d}"
    date_str = meta.get("date") or datetime.now().strftime("%Y-%m-%d")
    slug = f"{date_str}-{_slugify(title)}"
    excerpt = _derive_excerpt(meta, body)

    row = {
        "slug":         slug,
        "title":        title,
        "content":      body,
        "excerpt":      excerpt,
        "tags":         meta.get("tags") or ["peptides", "research"],
        "sources":      meta.get("sources") or [],
        "published_at": f"{date_str}T00:00:00Z",
    }

    headers = {
        "apikey":        SUPABASE_SERVICE_ROLE_KEY,
        "Authorization": f"Bearer {SUPABASE_SERVICE_ROLE_KEY}",
        "Content-Type":  "application/json",
        "Prefer":        "return=representation,resolution=merge-duplicates",
    }
    r = _request(
        "POST",
        f"{SUPABASE_URL}/rest/v1/blog_posts?on_conflict=slug",
        headers=headers,
        json=row,
    )
    if r.status_code >= 300:
        raise RuntimeError(f"Supabase error {r.status_code}: {r.text}")
    data = r.json()
    return data[0]["id"] if isinstance(data, list) and data else None


# =============================================================
# 6b. RSS FEED — generate and upload to Supabase Storage (Task 49)
# =============================================================
# Default site URL for RSS links. Override with BLOG_SITE_URL env var
# once stack-tracker is hosted somewhere public.
BLOG_SITE_URL = os.environ.get("BLOG_SITE_URL", "https://stack-tracker.local")
RSS_FEED_SLUG = "peptide-blog.xml"
RSS_BUCKET    = "feeds"


def _rss_escape(s: str) -> str:
    return (
        (s or "")
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


def _rfc822(iso_str: str) -> str:
    """Convert an ISO-8601 timestamp to RFC 822 (required by RSS 2.0)."""
    try:
        dt = datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
    except Exception:
        dt = datetime.now(timezone.utc)
    return dt.strftime("%a, %d %b %Y %H:%M:%S +0000")


def generate_rss(posts: list[dict], site_url: str = BLOG_SITE_URL) -> str:
    """
    Build an RSS 2.0 feed from blog_posts rows. Pure function — unit-testable.
    `posts` should be ordered newest-first. Expects each post to have
    id, slug, title, excerpt, content, published_at.
    """
    feed_url = f"{site_url.rstrip('/')}/#blog"
    self_url = f"{site_url.rstrip('/')}/{RSS_FEED_SLUG}"
    now_rfc822 = datetime.now(timezone.utc).strftime("%a, %d %b %Y %H:%M:%S +0000")

    items = []
    for p in posts[:50]:
        link = f"{site_url.rstrip('/')}/#blog/{p.get('slug') or p.get('id', '')}"
        title = _rss_escape(p.get("title") or "(untitled)")
        description = _rss_escape((p.get("excerpt") or "").strip()[:600])
        body = p.get("content") or ""
        content = _rss_escape(body[:20000])
        pub = _rfc822(p.get("published_at") or "")
        guid = p.get("id") or p.get("slug") or title
        items.append(
            "    <item>\n"
            f"      <title>{title}</title>\n"
            f"      <link>{link}</link>\n"
            f"      <guid isPermaLink=\"false\">{_rss_escape(str(guid))}</guid>\n"
            f"      <pubDate>{pub}</pubDate>\n"
            f"      <description>{description}</description>\n"
            f"      <content:encoded><![CDATA[{body[:20000]}]]></content:encoded>\n"
            "    </item>"
        )

    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<rss version="2.0"\n'
        '     xmlns:atom="http://www.w3.org/2005/Atom"\n'
        '     xmlns:content="http://purl.org/rss/1.0/modules/content/">\n'
        "  <channel>\n"
        "    <title>Peptide Science Weekly</title>\n"
        f"    <link>{feed_url}</link>\n"
        "    <description>Weekly roundups of peptide science research, auto-generated from PubMed.</description>\n"
        "    <language>en</language>\n"
        f"    <lastBuildDate>{now_rfc822}</lastBuildDate>\n"
        f'    <atom:link href="{self_url}" rel="self" type="application/rss+xml"/>\n'
        + "\n".join(items)
        + "\n  </channel>\n"
        "</rss>\n"
    )


def _ensure_feeds_bucket() -> None:
    """Idempotent: create the public `feeds` Storage bucket if it doesn't exist."""
    if not (SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY):
        return
    headers = {
        "apikey":        SUPABASE_SERVICE_ROLE_KEY,
        "Authorization": f"Bearer {SUPABASE_SERVICE_ROLE_KEY}",
        "Content-Type":  "application/json",
    }
    try:
        # Check if bucket exists. Supabase Storage returns 400 with a 404 body when
        # the bucket is missing, so we treat both as "proceed to create".
        r = httpx.get(f"{SUPABASE_URL}/storage/v1/bucket/{RSS_BUCKET}", headers=headers, timeout=15)
        if r.status_code == 200:
            return
        # Create it (idempotent via 409 handling below)
        r = httpx.post(
            f"{SUPABASE_URL}/storage/v1/bucket",
            headers=headers,
            json={"id": RSS_BUCKET, "name": RSS_BUCKET, "public": True},
            timeout=15,
        )
        if r.status_code >= 300 and r.status_code != 409:
            print(f"    feeds bucket create failed: {r.status_code} {r.text[:150]}")
    except Exception as e:
        print(f"    feeds bucket ensure failed (non-fatal): {e}")


def upload_rss_to_supabase(xml: str) -> str | None:
    """Upload the RSS feed to the `feeds` bucket. Returns public URL on success."""
    if is_draft_mode():
        return None
    if not (SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY):
        return None
    _ensure_feeds_bucket()
    headers = {
        "apikey":        SUPABASE_SERVICE_ROLE_KEY,
        "Authorization": f"Bearer {SUPABASE_SERVICE_ROLE_KEY}",
        "Content-Type":  "application/rss+xml",
        "x-upsert":      "true",
        # Cache feed at edge for 1h — feed readers poll frequently, Supabase Storage is billed per request
        "cache-control": "public, max-age=3600",
    }
    try:
        r = httpx.post(
            f"{SUPABASE_URL}/storage/v1/object/{RSS_BUCKET}/{RSS_FEED_SLUG}",
            headers=headers,
            content=xml.encode("utf-8"),
            timeout=30,
        )
        if r.status_code >= 300:
            print(f"    RSS upload failed: {r.status_code} {r.text[:150]}")
            return None
        return f"{SUPABASE_URL}/storage/v1/object/public/{RSS_BUCKET}/{RSS_FEED_SLUG}"
    except Exception as e:
        print(f"    RSS upload failed (non-fatal): {e}")
        return None


def regenerate_rss_feed() -> str | None:
    """
    Query all blog_posts, build RSS, upload. Called after a successful publish.
    Returns the public URL or None on any failure (always non-fatal).
    """
    if not (SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY):
        return None
    try:
        headers = {
            "apikey":        SUPABASE_SERVICE_ROLE_KEY,
            "Authorization": f"Bearer {SUPABASE_SERVICE_ROLE_KEY}",
        }
        r = httpx.get(
            f"{SUPABASE_URL}/rest/v1/blog_posts"
            "?select=id,slug,title,excerpt,content,published_at"
            "&order=published_at.desc&limit=50",
            headers=headers,
            timeout=30,
        )
        r.raise_for_status()
        posts = r.json() or []
        xml = generate_rss(posts)
        # Also save locally as a backup
        try:
            Path("feed.xml").write_text(xml, encoding="utf-8")
        except Exception:
            pass
        return upload_rss_to_supabase(xml)
    except Exception as e:
        print(f"    RSS regenerate failed (non-fatal): {e}")
        return None


# =============================================================
# 6c. REDDIT — post the daily roundup to r/Stackalicious (non-fatal)
# =============================================================
def _reddit_token() -> str | None:
    """Exchange username/password for a bearer token via OAuth2 script flow."""
    if not all([REDDIT_CLIENT_ID, REDDIT_CLIENT_SECRET, REDDIT_USERNAME, REDDIT_PASSWORD]):
        return None
    r = httpx.post(
        "https://www.reddit.com/api/v1/access_token",
        auth=(REDDIT_CLIENT_ID, REDDIT_CLIENT_SECRET),
        data={"grant_type": "password", "username": REDDIT_USERNAME, "password": REDDIT_PASSWORD},
        headers={"User-Agent": REDDIT_USER_AGENT},
        timeout=20,
    )
    r.raise_for_status()
    return r.json().get("access_token")


def post_to_reddit(title: str, excerpt: str, site_url: str = "https://stackalicious.com") -> str | None:
    """
    Submit a self-post to r/Stackalicious linking back to the forum.
    Returns the Reddit post URL on success, None on any failure (always non-fatal).
    """
    try:
        token = _reddit_token()
        if not token:
            print("  Reddit     : skipped (credentials not set)")
            return None

        body = (
            f"{excerpt}\n\n"
            f"---\n"
            f"*Full post with sources on [Stackalicious]({site_url})*"
        )

        r = httpx.post(
            "https://oauth.reddit.com/api/submit",
            headers={
                "Authorization": f"bearer {token}",
                "User-Agent": REDDIT_USER_AGENT,
            },
            data={
                "sr":       REDDIT_SUBREDDIT,
                "kind":     "self",
                "title":    title,
                "text":     body,
                "nsfw":     False,
                "resubmit": True,
            },
            timeout=20,
        )
        r.raise_for_status()
        data = r.json()
        url = data.get("json", {}).get("data", {}).get("url")
        return url
    except Exception as e:
        print(f"  Reddit     : failed (non-fatal) — {e}")
        return None


# =============================================================
# 7. RUN METADATA — write an agent_runs row (best-effort) + local JSONL log
# =============================================================
def log_run(record: dict) -> None:
    """
    Persist a run record to (a) Supabase agent_runs and (b) a local JSONL file.
    Never raises — logging should never block a run.
    """
    # (a) Local JSONL log — always written, even in DRAFT_MODE
    try:
        lines: list[str] = []
        if RUN_LOG_PATH.exists():
            lines = RUN_LOG_PATH.read_text(encoding="utf-8").splitlines()
        lines.append(json.dumps(record, default=str))
        # Keep only the most recent N entries
        if len(lines) > RUN_LOG_KEEP:
            lines = lines[-RUN_LOG_KEEP:]
        RUN_LOG_PATH.write_text("\n".join(lines) + "\n", encoding="utf-8")
    except Exception as e:
        print(f"    local run-log failed (non-fatal): {e}")

    # (b) Supabase — skipped in DRAFT_MODE
    if is_draft_mode():
        return
    if not (SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY):
        return
    try:
        headers = {
            "apikey":        SUPABASE_SERVICE_ROLE_KEY,
            "Authorization": f"Bearer {SUPABASE_SERVICE_ROLE_KEY}",
            "Content-Type":  "application/json",
            "Prefer":        "return=minimal",
        }
        httpx.post(
            f"{SUPABASE_URL}/rest/v1/agent_runs",
            headers=headers,
            json=record,
            timeout=15,
        )
    except Exception as e:
        print(f"    supabase run-log failed (non-fatal): {e}")


# =============================================================
# MAIN
# =============================================================
def main() -> None:
    started_at = datetime.now(timezone.utc)
    stamp = started_at.isoformat(timespec="seconds")
    print(f"[{stamp}] Peptide blog agent")
    print(f"  Queries    : {len(SEARCH_QUERIES)} ({', '.join(SEARCH_QUERIES)})")
    print(f"  Lookback   : {LOOKBACK_DAYS} days")
    print(f"  Max papers : {MAX_PAPERS}")

    run_record = {
        "agent":        "peptide-blog-agent",
        "started_at":   started_at.isoformat(),
        "status":       "running",
        "pmids_found":  0,
        "papers_used":  0,
        "post_id":      None,
        "error":        None,
    }

    try:
        covered = fetch_covered_pmids()
        print(f"  Covered    : {len(covered)} PMIDs already in blog_posts (will be excluded)")

        pmids = fetch_pmids(covered)
        run_record["pmids_found"] = len(pmids)
        print(f"  PubMed     : {len(pmids)} new PMIDs after dedupe")

        if not pmids:
            print("  No new papers this week — nothing to draft. Exiting cleanly.")
            run_record["status"] = "skipped_empty"
            run_record["finished_at"] = datetime.now(timezone.utc).isoformat()
            log_run(run_record)
            return

        time.sleep(0.4)  # NCBI politeness
        papers = fetch_papers(pmids)
        run_record["papers_used"] = len(papers)
        print(f"  Fetched    : {len(papers)} full records with usable abstracts")

        if not papers:
            print("  No usable abstracts. Exiting cleanly.")
            run_record["status"] = "skipped_empty"
            run_record["finished_at"] = datetime.now(timezone.utc).isoformat()
            log_run(run_record)
            return

        post, usage = write_post(papers)
        print(f"  Claude     : drafted {len(post):,} chars (in={usage.get('input_tokens')}, out={usage.get('output_tokens')})")
        run_record["input_tokens"]  = usage.get("input_tokens")
        run_record["output_tokens"] = usage.get("output_tokens")

        # Reject drafts that are too thin / malformed BEFORE they pollute the DB
        try:
            validate_draft(post)
        except DraftTooThinError as e:
            print(f"  REJECTED   : {e}")
            # Dump the draft to stdout so it's recoverable from Railway logs
            print("  ---- rejected draft start ----")
            print(post)
            print("  ---- rejected draft end ----")
            raise

        path = save_post(post)
        print(f"  Saved      : {path}")

        if is_draft_mode():
            print("  Supabase   : skipped (DRAFT_MODE=1)")
        else:
            try:
                row_id = publish_to_supabase(post)
            except Exception as publish_err:
                # Supabase publish failed — surface the full markdown into stdout
                # so Railway's logs hold a recoverable copy of the post.
                print(f"  Supabase   : PUBLISH FAILED — {publish_err}")
                print("  ---- unpublished draft start ----")
                print(post)
                print("  ---- unpublished draft end ----")
                raise

            if row_id:
                print(f"  Supabase   : upserted blog_posts row {row_id}")
                run_record["post_id"] = row_id
            else:
                print("  Supabase   : skipped (credentials not set)")

            # Regenerate RSS feed (non-fatal)
            feed_url = regenerate_rss_feed()
            if feed_url:
                print(f"  RSS feed   : {feed_url}")

            # Post to r/Stackalicious (non-fatal)
            meta, _ = parse_frontmatter(post)
            post_title   = meta.get("title", f"Peptide Roundup — {datetime.now():%Y-%m-%d}")
            post_excerpt = meta.get("excerpt", "")
            reddit_url = post_to_reddit(post_title, post_excerpt)
            if reddit_url:
                print(f"  Reddit     : {reddit_url}")
                run_record["reddit_url"] = reddit_url

        run_record["status"] = "success"
        run_record["finished_at"] = datetime.now(timezone.utc).isoformat()
        log_run(run_record)

    except Exception as e:
        tb = traceback.format_exc()
        print(f"  FAILED     : {type(e).__name__}: {e}")
        print(tb)
        run_record["status"] = "error"
        run_record["error"] = f"{type(e).__name__}: {e}"
        run_record["finished_at"] = datetime.now(timezone.utc).isoformat()
        log_run(run_record)
        raise


def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(
        prog="peptide-blog-agent",
        description="Weekly peptide-science blog agent. PubMed → Claude → Supabase.",
    )
    ap.add_argument(
        "--once", action="store_true",
        help="Run the pipeline once and exit (default behavior — kept for clarity).",
    )
    ap.add_argument(
        "--draft", action="store_true",
        help="Draft mode: generate and save locally, but skip Supabase publish.",
    )
    ap.add_argument(
        "--dry-search", action="store_true",
        help="Only run PubMed search + dedupe, print PMIDs, skip Claude. Costs $0.",
    )
    return ap.parse_args()


if __name__ == "__main__":
    args = parse_args()
    if args.draft:
        os.environ["DRAFT_MODE"] = "1"

    if args.dry_search:
        covered = fetch_covered_pmids()
        print(f"covered: {len(covered)} PMIDs")
        pmids = fetch_pmids(covered)
        print(f"new: {len(pmids)} PMIDs")
        for p in pmids:
            print(f"  {p}  https://pubmed.ncbi.nlm.nih.gov/{p}/")
        sys.exit(0)

    main()
