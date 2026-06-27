"""
Peptide Science Blog Agent
--------------------------
1. Runs multiple PubMed queries in parallel (peptide therapeutics, CPPs, vaccines, GLP-1, etc.)
2. Merges + dedupes by PMID, filters out any paper already covered in past posts.
3. Fetches full abstracts for the top N remaining.
4. Claude drafts an accessible peptide research roundup blog post.
5. A second, cheaper model fact-checks every section against its source abstract;
   flagged sections are stripped before publish.
6. Saves to ./posts/ and upserts into the Supabase `blog_posts` table.
7. Writes a run record into `agent_runs` so you have a ground-truth log of every execution.
8. Hands off to syndicate.py, which distributes published posts (Reddit) from the DB.

Every HTTP call is wrapped in retry-with-exponential-backoff so a single 503 from
PubMed/Anthropic/Supabase doesn't kill a run.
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
from urllib.parse import urlparse
from xml.etree import ElementTree as ET

import httpx
from dotenv import load_dotenv
from anthropic import Anthropic

import syndicate

load_dotenv()

# ---------- Config ----------
ANTHROPIC_API_KEY         = os.environ["ANTHROPIC_API_KEY"]
NCBI_API_KEY              = os.environ.get("NCBI_API_KEY")               # optional, bumps rate limit 3→10 req/s
MAX_PAPERS                = int(os.environ.get("MAX_PAPERS", "12"))
LOOKBACK_DAYS             = int(os.environ.get("LOOKBACK_DAYS", "1"))
# Draft generation: if the model returns a thin/empty draft (an occasional
# near-empty response with no frontmatter), regenerate instead of crashing
# the whole run. validate_draft() remains the final backstop.
DRAFT_MAX_ATTEMPTS        = int(os.environ.get("DRAFT_MAX_ATTEMPTS", "3"))
DRAFT_RETRY_SLEEP         = float(os.environ.get("DRAFT_RETRY_SLEEP", "2"))
POSTS_DIR                 = Path(os.environ.get("POSTS_DIR", "posts"))
CONTACT_EMAIL             = os.environ.get("CONTACT_EMAIL", "tobias@viviandco.com")

# Supabase (shared with stack-tracker)
SUPABASE_URL              = os.environ.get("SUPABASE_URL", "").rstrip("/")
SUPABASE_SERVICE_ROLE_KEY = os.environ.get("SUPABASE_SERVICE_ROLE_KEY")

def is_draft_mode() -> bool:
    """Read DRAFT_MODE from env at call time so CLI flags can flip it at runtime."""
    return os.environ.get("DRAFT_MODE", "").lower() in ("1", "true", "yes")

# Local run log (last 30 runs, newline-delimited JSON)
RUN_LOG_PATH              = Path(os.environ.get("RUN_LOG_PATH", "run-log.jsonl"))
RUN_LOG_KEEP              = 30

# Dead-man's-switch: alert if no successful run in this many hours. Default 4h
# = every-2h cadence + one missed slot / runtime grace.
DEADMAN_MAX_AGE_HOURS     = float(os.environ.get("DEADMAN_MAX_AGE_HOURS", "4"))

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

# Anthropic's policy layer can return a no-content refusal for certain pathogen
# vaccine abstracts even when the requested output is neutral research reporting.
# Drop those before drafting so one refusal-prone paper does not blank the run.
REFUSAL_PRONE_TERMS = (
    "monkeypox",
    "mpox",
    "smallpox",
    "orthopox",
)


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


def is_refusal_prone_paper(paper: dict) -> bool:
    text = f"{paper.get('title') or ''}\n{paper.get('abstract') or ''}".lower()
    return any(term in text for term in REFUSAL_PRONE_TERMS)


def filter_refusal_prone_papers(papers: list[dict]) -> tuple[list[dict], list[dict]]:
    skipped = [p for p in papers if is_refusal_prone_paper(p)]
    kept = [p for p in papers if not is_refusal_prone_paper(p)]
    return kept, skipped


# =============================================================
# 4. WRITE — Claude drafts the blog post
# =============================================================
def _today_utc() -> str:
    """Current date as YYYY-MM-DD in UTC.

    Used for the frontmatter `date`, the `posts/` filename, and the publish
    slug so they all agree with the UTC PubMed search window and the UTC run
    timestamp. A non-UTC host using naive datetime.now() could stamp a
    different calendar day near midnight, which would change the slug and
    defeat same-day upsert idempotency (a re-run would insert a 2nd row).
    """
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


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

    today_str = _today_utc()
    pmids_csv = ", ".join(p["pmid"] for p in papers)

    prompt = f"""You are a science writer specializing in peptide research. Write a fresh blog post covering the latest peptide science papers.

This is research journalism only. Do not give medical advice, personal health guidance,
protocols, prescribing suggestions, sourcing advice, dose advice, or recommendations
for self-experimentation. Report what the papers studied and why the research direction
matters scientifically.

Below are {len(papers)} recent papers from PubMed. Write an engaging, accurate blog post for an educated-but-non-specialist science audience.

=== PAPERS ===
{paper_dump}
=== END PAPERS ===

Write the post in this EXACT structure with YAML frontmatter:

---
title: "<MAXIMUM 60 CHARACTERS. Punchy, specific, concrete. One clear hook — not a list. NO colons. NO 'A Week in X' patterns. Examples of good titles: 'Stapling Insulin for Oral Delivery', 'The 2-Charge Cell-Penetrating Peptide', 'Nanodiscs Get a Structural Close-Up'. Examples of bad titles: 'Smarter Peptides, Better Delivery, and Surprising Discoveries', 'This Week in Peptide Science: Multiple Breakthroughs'>"
date: {today_str}
tags: [peptides, research, roundup]
sources: [{pmids_csv}]
excerpt: "<one-sentence summary under 240 characters, punchy, third-person, for the blog list view>"
---

# <same title>

## Current Signal
One-paragraph intro framing why this research batch matters. Be specific about themes you see across the papers.

## The Highlights
Pick ONLY papers that are genuinely about peptide science or peptide-adjacent biology:
peptide therapeutics, peptide hormones, GLP-1/insulin/calcitonin pathways, peptide
chemistry, peptide vaccines, peptide-based diagnostics, and peptide delivery. Silently
skip any paper that is off-topic, tangential, or whose abstract is too thin to summarize
accurately — do not mention it anywhere in the post.

For the 3–6 strongest qualifying papers, write a subsection:

### <shortened paper title>
2–3 paragraphs in plain language covering:
- What they did (the experiment / approach)
- What they found (specific results, with numbers when given)
- Why it matters (scientific or translational research implication)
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
- No medical advice, dosing guidance, protocols, prescribing language, or personal recommendations.
- If a paper is off-topic or has a thin abstract, skip it silently — do not reference it,
  do not mention it, do not allude to it. It simply does not exist in your output.
- References section must EXACTLY match the papers you wrote ### subsections for. No extras.
- The `excerpt:` field in frontmatter is MANDATORY and must be under 240 characters.
- Never return an empty response. If only 3 papers qualify, write a 3-highlight roundup.
- Output ONLY the markdown, starting with the `---` frontmatter. No preamble."""

    def _draft_once() -> tuple[str, dict]:
        resp = client.messages.create(
            model="claude-sonnet-4-6",
            max_tokens=8192,
            messages=[{"role": "user", "content": prompt}],
        )
        usage = {
            "input_tokens":  getattr(resp.usage, "input_tokens", None) if resp.usage else None,
            "output_tokens": getattr(resp.usage, "output_tokens", None) if resp.usage else None,
        }
        text = next((b.text for b in resp.content if b.type == "text"), "")
        if not text.strip():
            block_types = ",".join(getattr(b, "type", "?") for b in resp.content)
            print(f"    draft debug: stop={getattr(resp, 'stop_reason', None)} blocks={block_types or 'none'}")
        return text.strip(), usage

    def _looks_complete(md: str) -> bool:
        # A real draft opens with a YAML frontmatter block and has substance.
        # The failure mode we retry past is an occasional near-empty response
        # (a handful of output tokens, no frontmatter) that would otherwise
        # raise DraftTooThinError and crash the whole run.
        return md.startswith("---") and md.count("---") >= 2 and len(md) >= 1500

    last_text, last_usage = "", {"input_tokens": None, "output_tokens": None}
    total_in = total_out = 0
    for attempt in range(1, DRAFT_MAX_ATTEMPTS + 1):
        last_text, last_usage = _draft_once()
        total_in  += last_usage.get("input_tokens") or 0
        total_out += last_usage.get("output_tokens") or 0
        if _looks_complete(last_text):
            break
        print(
            f"    draft attempt {attempt}/{DRAFT_MAX_ATTEMPTS} came back thin "
            f"({len(last_text)} chars, out={last_usage.get('output_tokens')})"
            + (" — retrying" if attempt < DRAFT_MAX_ATTEMPTS
               else " — out of attempts, handing to validator")
        )
        if attempt < DRAFT_MAX_ATTEMPTS:
            time.sleep(DRAFT_RETRY_SLEEP)

    # Report cumulative token spend across attempts so the run record is honest.
    usage = {
        "input_tokens":  total_in  or last_usage.get("input_tokens"),
        "output_tokens": total_out or last_usage.get("output_tokens"),
    }
    return last_text, usage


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


def redact_secrets(text: str) -> str:
    """
    Mask any secret-like substring so a draft can be safely dumped to logs.

    The rejected/unpublished-draft dumps print the raw post to stdout (Railway /
    journal) for recovery — but a draft is rejected for being *thin*, which fires
    BEFORE check_for_secrets runs, so an unscanned draft could otherwise carry a
    leaked key straight into the logs. Redact first, then it's safe to print.
    Keeps a 4-char head as a debugging hint; the full secret never survives.
    """
    def _mask(m: "re.Match[str]") -> str:
        return f"«REDACTED:{m.group(0)[:4]}…»"

    for pat in _SECRET_PATTERNS:
        text = pat.sub(_mask, text)
    return text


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
# 4b. FACT-CHECK — verify each section against its source abstract
# =============================================================
FACT_CHECK_MODEL = "claude-haiku-4-5"

# Structured-output schema for the fact-check pass. Constraining the response to
# this JSON schema makes the verifier's output guaranteed-parseable — the old
# free-text path could return prose, fences, or a malformed object and crash the
# run on json.loads. (Haiku 4.5 supports output_config.format.)
_FACT_CHECK_SCHEMA = {
    "type": "object",
    "properties": {
        "violations": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "pmid": {"type": "string"},
                    "reason": {"type": "string"},
                },
                "required": ["pmid", "reason"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["violations"],
    "additionalProperties": False,
}

_PMID_CITATION_RE = re.compile(r"PMID:\s*(\d+)")
_H3_BLOCK_RE = re.compile(r"^###\s.*?(?=^###\s|^##\s|\Z)", re.MULTILINE | re.DOTALL)
_REF_LINE_RE = re.compile(r"^\d+\.\s")


def extract_cited_pmids(text: str) -> list[str]:
    """Ordered, de-duplicated PMIDs cited anywhere in the text."""
    seen: list[str] = []
    for m in _PMID_CITATION_RE.finditer(text):
        if m.group(1) not in seen:
            seen.append(m.group(1))
    return seen


def remove_sections_for_pmids(markdown: str, bad_pmids: set[str]) -> str:
    """
    Drop every ### subsection that cites a flagged PMID, plus its entry in the
    References list (renumbering what's left). Frontmatter is untouched —
    rewrite_sources() runs afterwards to bring `sources:` back in sync.
    """
    if not bad_pmids:
        return markdown

    def _keep(block: str) -> bool:
        return not any(p in bad_pmids for p in extract_cited_pmids(block))

    cleaned = _H3_BLOCK_RE.sub(lambda m: m.group(0) if _keep(m.group(0)) else "", markdown)

    # PMIDs still cited by a surviving ### subsection. References are rebuilt
    # from THIS set — not "not in bad_pmids" — so a reference can't outlive the
    # section it belonged to. Example: a section co-citing a good paper and a
    # flagged one is removed whole; keying refs on `not bad` would leave the
    # good paper's reference as an orphan pointing at a section that's gone, and
    # the body/references would desync. Keying on the surviving set drops it.
    surviving: set[str] = set()
    for block in _H3_BLOCK_RE.findall(cleaned):
        surviving.update(extract_cited_pmids(block))

    lines = cleaned.splitlines()
    out: list[str] = []
    ref_n = 0
    in_refs = False
    for line in lines:
        if line.startswith("## "):
            in_refs = "references" in line.lower()
            ref_n = 0
        if in_refs and _REF_LINE_RE.match(line):
            cited = extract_cited_pmids(line)
            # Keep a reference only if every PMID it cites is still in the body.
            if not cited or not all(p in surviving for p in cited):
                continue
            ref_n += 1
            line = _REF_LINE_RE.sub(f"{ref_n}. ", line, count=1)
        out.append(line)
    return "\n".join(out)


def rewrite_sources(markdown: str, pmids: list[str]) -> str:
    """Replace the frontmatter `sources:` line with the given PMIDs."""
    return re.sub(
        r"^sources:.*$",
        f"sources: [{', '.join(pmids)}]",
        markdown,
        count=1,
        flags=re.MULTILINE,
    )


def derive_sources_from_body(markdown: str) -> str:
    """
    Set frontmatter `sources:` to the PMIDs actually cited in the body, rather
    than trusting the model to echo the full input list. Papers Claude skipped
    stay out of the covered-PMID dedupe and remain eligible for future posts.
    """
    _, body = parse_frontmatter(markdown)
    cited = extract_cited_pmids(body)
    return rewrite_sources(markdown, cited) if cited else markdown


# Hosts allowed to appear as links in a published post. Everything is a citation
# to a paper, so only PubMed and DOI resolvers are legitimate.
_ALLOWED_LINK_HOSTS = {
    "pubmed.ncbi.nlm.nih.gov",
    "www.ncbi.nlm.nih.gov",
    "ncbi.nlm.nih.gov",
    "doi.org",
    "dx.doi.org",
}
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\(\s*(https?://[^)\s]+)\s*\)")


def strip_untrusted_links(markdown: str) -> str:
    """Defang markdown links to any non-citation host.

    PubMed abstracts are attacker-influenceable (anyone can get a paper, preprint,
    or erratum indexed) and flow verbatim into the auto-published post and the
    auto-syndicated Reddit body. An injected ``[click here](http://evil)`` is
    "supported by" its own source, so the claim-level fact-check won't catch it.
    Keep only PubMed/DOI citation links; collapse every other link to its visible
    text, dropping the URL.
    """
    def _sub(mo: "re.Match[str]") -> str:
        text, url = mo.group(1), mo.group(2)
        host = (urlparse(url).hostname or "").lower()
        return mo.group(0) if host in _ALLOWED_LINK_HOSTS else text

    return _MD_LINK_RE.sub(_sub, markdown)


def parse_fact_check_response(text: str) -> list[dict]:
    """
    Parse the verifier's JSON ({"violations": [{"pmid", "reason"}, ...]}).
    Tolerates markdown code fences. Raises ValueError on anything unparseable.
    """
    t = text.strip()
    if t.startswith("```"):
        t = re.sub(r"^```[a-zA-Z]*\n?", "", t)
        t = re.sub(r"\n?```$", "", t.strip())
    data = json.loads(t)
    violations = data.get("violations")
    if not isinstance(violations, list):
        raise ValueError(f"unexpected fact-check shape: {text[:200]}")
    return [v for v in violations if isinstance(v, dict) and v.get("pmid")]


def fact_check_post(markdown: str, papers: list[dict]) -> list[dict]:
    """
    Second-model verification pass: check every claim in each ### section
    against the abstract(s) it cites. Returns a list of violations
    ({"pmid", "reason"}) — empty list means the draft checked out.
    """
    abstracts = {p["pmid"]: p for p in papers}
    _, body = parse_frontmatter(markdown)

    pairs = []
    for block in _H3_BLOCK_RE.findall(body):
        cited = [p for p in extract_cited_pmids(block) if p in abstracts]
        if not cited:
            continue
        sources = "\n\n".join(
            f"[PMID {p}] {abstracts[p]['title']}\n{abstracts[p]['abstract']}"
            for p in cited
        )
        pairs.append(f"=== SECTION ===\n{block.strip()}\n\n=== SOURCE ABSTRACT(S) ===\n{sources}")

    if not pairs:
        return []

    prompt = f"""You are a meticulous scientific fact-checker. Below are sections from a draft blog post, each paired with the PubMed abstract(s) it cites.

For each section, verify that every specific factual claim (numbers, effect sizes, mechanisms, study populations, conclusions) appears in or is directly supported by the paired abstract. Reasonable paraphrase and simplification for a lay audience are fine — flag only claims that are unsupported by or contradict the abstract.

{chr(10).join(pairs)}

Respond with ONLY this JSON, no other text:
{{"violations": [{{"pmid": "<pmid of the offending section>", "reason": "<one sentence>"}}]}}

Use an empty violations list if every section checks out."""

    client = Anthropic(api_key=ANTHROPIC_API_KEY)
    resp = client.messages.create(
        model=FACT_CHECK_MODEL,
        max_tokens=2000,
        messages=[{"role": "user", "content": prompt}],
        output_config={"format": {"type": "json_schema", "schema": _FACT_CHECK_SCHEMA}},
    )
    text = next((b.text for b in resp.content if b.type == "text"), "")
    return parse_fact_check_response(text)


# =============================================================
# 5. SAVE — write Markdown to ./posts/
# =============================================================
def save_post(content: str) -> Path:
    POSTS_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d-%H%M")
    path = POSTS_DIR / f"{stamp}-peptide-roundup.md"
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
    title = meta.get("title") or f"Peptide Roundup — {_today_utc()}"
    date_str = meta.get("date") or _today_utc()
    # Include the UTC run slot so multiple successful same-day runs create
    # distinct posts instead of merging into a single day-level row.
    run_slot = datetime.now(timezone.utc).strftime("%Y-%m-%d-%H%M")
    slug = f"{run_slot}-{_slugify(title)}"
    excerpt = _derive_excerpt(meta, body)

    row = {
        "slug":         slug,
        "title":        title,
        "content":      body,
        "excerpt":      excerpt,
        "tags":         meta.get("tags") or ["peptides", "research"],
        "sources":      meta.get("sources") or [],
        # Real publish instant (UTC), not midnight-of-date. Per-date midnight
        # ties made "newest unsyndicated post" (order=published_at.desc) and the
        # RSS ordering non-deterministic, so a re-run/backfill could syndicate
        # the wrong post to Reddit. A precise timestamp gives a stable order.
        "published_at": datetime.now(timezone.utc).isoformat(),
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
# Default site URL for RSS links. Must match syndicate.py's default so RSS and
# Reddit links point at the same host; always set BLOG_SITE_URL on the host.
BLOG_SITE_URL = os.environ.get("BLOG_SITE_URL", "https://stackalicious.redlineai.ae")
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
        # "]]>" inside CDATA would terminate the section and break the XML
        body = (p.get("content") or "")[:20000].replace("]]>", "]]]]><![CDATA[>")
        pub = _rfc822(p.get("published_at") or "")
        guid = p.get("id") or p.get("slug") or title
        items.append(
            "    <item>\n"
            f"      <title>{title}</title>\n"
            f"      <link>{link}</link>\n"
            f"      <guid isPermaLink=\"false\">{_rss_escape(str(guid))}</guid>\n"
            f"      <pubDate>{pub}</pubDate>\n"
            f"      <description>{description}</description>\n"
            f"      <content:encoded><![CDATA[{body}]]></content:encoded>\n"
            "    </item>"
        )

    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<rss version="2.0"\n'
        '     xmlns:atom="http://www.w3.org/2005/Atom"\n'
        '     xmlns:content="http://purl.org/rss/1.0/modules/content/">\n'
        "  <channel>\n"
        "    <title>Peptide Science Feed</title>\n"
        f"    <link>{feed_url}</link>\n"
        "    <description>Frequent roundups of peptide science research, auto-generated from PubMed.</description>\n"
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
        r = httpx.post(
            f"{SUPABASE_URL}/rest/v1/agent_runs",
            headers=headers,
            json=record,
            timeout=15,
        )
        # PostgREST returns 400 for unknown columns etc. — surface it or the
        # "ground-truth audit log" silently stays empty.
        if r.status_code >= 300:
            print(f"    supabase run-log rejected (non-fatal): {r.status_code} {r.text[:200]}")
    except Exception as e:
        print(f"    supabase run-log failed (non-fatal): {e}")


def run_is_stale(
    latest_success_at: "datetime | None",
    now: datetime,
    max_age_hours: float = DEADMAN_MAX_AGE_HOURS,
) -> bool:
    """
    Dead-man's-switch core: True means "trip the alarm".

    Returns True when there is NO recorded successful run, or the most recent
    one is older than max_age_hours. A oneshot OnFailure= hook only catches runs
    that started and failed; this catches the silent case where a run never
    happened at all (timer disabled, box asleep past the persist window, etc.).

    PostgREST can hand back tz-naive timestamps — treat those as UTC.
    """
    if latest_success_at is None:
        return True
    if latest_success_at.tzinfo is None:
        latest_success_at = latest_success_at.replace(tzinfo=timezone.utc)
    return (now - latest_success_at) > timedelta(hours=max_age_hours)


def fetch_latest_success_at() -> "datetime | None":
    """
    Read the timestamp of the most recent HEALTHY agent_runs row from Supabase.

    "Healthy" = the agent actually ran to a clean finish: status 'success' OR
    'skipped_empty' (a no-new-papers day is a normal, correct run). 'error' rows
    are excluded — those are caught by the run unit's own OnFailure= hook; this
    switch is for the silent case where no run happened at all.

    Returns None if there are none (or Supabase is unreachable — a connectivity
    failure SHOULD trip the switch, not silently pass).
    """
    if not (SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY):
        raise RuntimeError("Supabase credentials not set; cannot run health check")
    headers = {
        "apikey":        SUPABASE_SERVICE_ROLE_KEY,
        "Authorization": f"Bearer {SUPABASE_SERVICE_ROLE_KEY}",
    }
    r = httpx.get(
        f"{SUPABASE_URL}/rest/v1/agent_runs",
        headers=headers,
        params={
            "select":  "started_at,finished_at,status",
            "agent":   "eq.peptide-blog-agent",
            "status":  "in.(success,skipped_empty)",
            "order":   "started_at.desc",
            "limit":   "1",
        },
        timeout=15,
    )
    r.raise_for_status()
    rows = r.json()
    if not rows:
        return None
    ts = rows[0].get("finished_at") or rows[0].get("started_at")
    if not ts:
        return None
    # PostgREST returns ISO 8601; normalise a trailing 'Z' for fromisoformat.
    return datetime.fromisoformat(ts.replace("Z", "+00:00"))


def healthcheck() -> int:
    """
    Dead-man's-switch entrypoint (`main.py --healthcheck`). Exits non-zero when
    the last successful run is stale (or unknown) so the watchdog systemd unit
    is marked failed and its OnFailure= alert fires. Exit 0 = healthy.
    """
    now = datetime.now(timezone.utc)
    try:
        latest = fetch_latest_success_at()
    except Exception as e:
        print(f"  HEALTHCHECK: could not read agent_runs ({type(e).__name__}: {e}) — treating as STALE")
        return 1
    if run_is_stale(latest, now):
        if latest is None:
            print(f"  HEALTHCHECK: STALE — no successful run on record (threshold {DEADMAN_MAX_AGE_HOURS}h)")
        else:
            age_h = (now - latest).total_seconds() / 3600
            print(f"  HEALTHCHECK: STALE — last success {age_h:.1f}h ago (threshold {DEADMAN_MAX_AGE_HOURS}h)")
        return 1
    age_h = (now - latest).total_seconds() / 3600
    print(f"  HEALTHCHECK: ok — last success {age_h:.1f}h ago (threshold {DEADMAN_MAX_AGE_HOURS}h)")
    return 0


def embed_post(post_id: str) -> None:
    """
    Trigger the RAG `embed-posts` edge function for one freshly-published post so
    vector search (the public `ask` Q&A function) stays current the same day.

    Best-effort: a failure here NEVER blocks a publish. embed-posts is
    idempotent, so a later backfill / re-run picks up anything missed.

    NOTE: embed-posts runs with verify_jwt=true and checks the service_role
    claim, so SUPABASE_SERVICE_ROLE_KEY must be the *legacy* service_role JWT
    (eyJ…) — a new sb_secret_… key is not a JWT and will be rejected.
    """
    if is_draft_mode():
        return
    if not (SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY):
        return
    try:
        r = httpx.post(
            f"{SUPABASE_URL}/functions/v1/embed-posts",
            headers={
                "Authorization": f"Bearer {SUPABASE_SERVICE_ROLE_KEY}",
                "Content-Type":  "application/json",
            },
            json={"post_id": post_id},
            timeout=30,
        )
        if r.status_code >= 300:
            print(f"    RAG embed rejected (non-fatal): {r.status_code} {r.text[:200]}")
        else:
            print(f"    RAG embed  : {r.text[:200]}")
    except Exception as e:
        print(f"    RAG embed failed (non-fatal): {e}")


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
            print("  No new papers in the lookback window — nothing to draft. Exiting cleanly.")
            run_record["status"] = "skipped_empty"
            run_record["finished_at"] = datetime.now(timezone.utc).isoformat()
            log_run(run_record)
            return

        time.sleep(0.4)  # NCBI politeness
        papers = fetch_papers(pmids)
        papers, refusal_skips = filter_refusal_prone_papers(papers)
        if refusal_skips:
            skipped_pmids = ", ".join(p["pmid"] for p in refusal_skips)
            print(f"  Safety     : skipped refusal-prone pathogen/vaccine papers ({skipped_pmids})")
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

        # Defang any non-citation link the model may have copied out of an
        # (attacker-influenceable) PubMed abstract, before it can be published
        # or syndicated. Runs before fact-check so every downstream copy is clean.
        post = strip_untrusted_links(post)

        # Verification pass: check each section's claims against its abstract,
        # strip anything the verifier flags. A verifier outage is non-fatal
        # (logged), but flagged sections never reach the DB.
        try:
            violations = fact_check_post(post, papers)
            run_record["fact_check_violations"] = len(violations)
            if violations:
                for v in violations:
                    print(f"  Fact-check : FLAGGED PMID {v['pmid']} — {v.get('reason', '')}")
                post = remove_sections_for_pmids(post, {v["pmid"] for v in violations})
            else:
                print("  Fact-check : all sections supported by their abstracts")
        except Exception as e:
            print(f"  Fact-check : skipped (non-fatal) — {type(e).__name__}: {e}")
            run_record["fact_check_violations"] = None

        # `sources:` = PMIDs actually cited in the body, so skipped papers
        # stay eligible for future posts and dedupe doesn't depend on the
        # model echoing the input list correctly.
        post = derive_sources_from_body(post)

        # Reject drafts that are too thin / malformed BEFORE they pollute the DB
        # (also catches a post gutted below 3 sections by the fact-check strip)
        try:
            validate_draft(post)
        except DraftTooThinError as e:
            print(f"  REJECTED   : {e}")
            # Dump the draft to stdout so it's recoverable from Railway logs.
            # Redact first: rejection (too-thin) fires before the secret scan.
            print("  ---- rejected draft start ----")
            print(redact_secrets(post))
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
                print(redact_secrets(post))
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

            # Distribution (Reddit etc.) is a separate job that reads from
            # blog_posts, so a channel failure never couples with publishing.
            reddit_url = syndicate.syndicate_latest()
            if reddit_url:
                print(f"  Reddit     : {reddit_url}")
                run_record["reddit_url"] = reddit_url

            # Embed LAST so a slow Voyage embed never delays RSS / syndication
            # (kept off the critical path; idempotent + best-effort).
            if row_id:
                embed_post(row_id)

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
        description="Scheduled peptide-science blog agent. PubMed → Claude → fact-check → Supabase.",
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
    ap.add_argument(
        "--healthcheck", action="store_true",
        help="Dead-man's-switch: exit non-zero if no successful run in "
             "DEADMAN_MAX_AGE_HOURS (default 4h). Run from the watchdog timer.",
    )
    return ap.parse_args()


if __name__ == "__main__":
    args = parse_args()
    if args.draft:
        os.environ["DRAFT_MODE"] = "1"

    if args.healthcheck:
        sys.exit(healthcheck())

    if args.dry_search:
        covered = fetch_covered_pmids()
        print(f"covered: {len(covered)} PMIDs")
        pmids = fetch_pmids(covered)
        print(f"new: {len(pmids)} PMIDs")
        for p in pmids:
            print(f"  {p}  https://pubmed.ncbi.nlm.nih.gov/{p}/")
        sys.exit(0)

    main()
