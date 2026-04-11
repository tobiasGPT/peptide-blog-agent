"""
Peptide Science Blog Agent
--------------------------
1. Pulls the latest peptide research papers from PubMed (last N days).
2. Fetches titles, authors, abstracts for each.
3. Claude writes an accessible weekly roundup blog post.
4. Saves it as a Markdown file with YAML frontmatter in ./posts/.

Source:      PubMed E-utilities (free, no API key required)
Destination: Local Markdown file — swap in a publisher (Shopify / WordPress /
             Ghost) once you tell me where the blog lives.
"""

import os
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from xml.etree import ElementTree as ET

import httpx
from dotenv import load_dotenv
from anthropic import Anthropic

load_dotenv()

# ---------- Config ----------
ANTHROPIC_API_KEY        = os.environ["ANTHROPIC_API_KEY"]
NCBI_API_KEY             = os.environ.get("NCBI_API_KEY")               # optional, bumps rate limit 3→10 req/s
SEARCH_QUERY             = os.environ.get("PUBMED_QUERY", "peptide therapeutics")
MAX_PAPERS               = int(os.environ.get("MAX_PAPERS", "12"))
LOOKBACK_DAYS            = int(os.environ.get("LOOKBACK_DAYS", "7"))
POSTS_DIR                = Path(os.environ.get("POSTS_DIR", "posts"))
CONTACT_EMAIL            = os.environ.get("CONTACT_EMAIL", "tobias@viviandco.com")  # NCBI asks for this

# Supabase (shared with stack-tracker)
SUPABASE_URL             = os.environ.get("SUPABASE_URL", "").rstrip("/")
SUPABASE_SERVICE_ROLE_KEY = os.environ.get("SUPABASE_SERVICE_ROLE_KEY")

EUTILS = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"


def _ncbi_params(extra: dict) -> dict:
    """Add NCBI-required identification + optional API key to every request."""
    p = {"tool": "vivi-peptide-blog", "email": CONTACT_EMAIL, **extra}
    if NCBI_API_KEY:
        p["api_key"] = NCBI_API_KEY
    return p


# =============================================================
# 1. SEARCH — find the week's PMIDs
# =============================================================
def fetch_pmids() -> list[str]:
    today = datetime.now(timezone.utc).date()
    start = today - timedelta(days=LOOKBACK_DAYS)
    term = (
        f"({SEARCH_QUERY}) AND "
        f'("{start.strftime("%Y/%m/%d")}"[PDAT] : "{today.strftime("%Y/%m/%d")}"[PDAT])'
    )
    r = httpx.get(
        f"{EUTILS}/esearch.fcgi",
        params=_ncbi_params({
            "db": "pubmed",
            "term": term,
            "retmax": str(MAX_PAPERS),
            "sort": "relevance",
            "retmode": "json",
        }),
        timeout=30,
    )
    r.raise_for_status()
    return r.json().get("esearchresult", {}).get("idlist", [])


# =============================================================
# 2. FETCH — grab full records (abstract + metadata)
# =============================================================
def fetch_papers(pmids: list[str]) -> list[dict]:
    if not pmids:
        return []
    r = httpx.get(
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

        # Abstracts can have multiple labelled sections (Background / Methods / Results / Conclusions)
        parts = []
        for ab in article.findall(".//Abstract/AbstractText"):
            label = ab.get("Label")
            text = "".join(ab.itertext()).strip()
            if not text:
                continue
            parts.append(f"**{label}:** {text}" if label else text)
        abstract = "\n\n".join(parts).strip()

        authors = []
        for a in article.findall(".//AuthorList/Author")[:5]:
            last = a.findtext("LastName") or ""
            initials = a.findtext("Initials") or ""
            if last:
                authors.append(f"{last} {initials}".strip())

        # Skip empty shells (letters, errata) — Claude would just hallucinate
        if not abstract or len(abstract) < 120:
            continue

        papers.append({
            "pmid": pmid,
            "title": title,
            "journal": journal,
            "year": year,
            "authors": authors,
            "abstract": abstract,
            "url": f"https://pubmed.ncbi.nlm.nih.gov/{pmid}/",
        })
    return papers


# =============================================================
# 3. WRITE — Claude drafts the blog post
# =============================================================
def write_post(papers: list[dict]) -> str:
    client = Anthropic(api_key=ANTHROPIC_API_KEY)

    paper_dump = "\n\n---\n\n".join(
        f"PMID: {p['pmid']}\n"
        f"Title: {p['title']}\n"
        f"Journal: {p['journal']} ({p['year']})\n"
        f"Authors: {', '.join(p['authors'])}\n"
        f"URL: {p['url']}\n"
        f"Abstract:\n{p['abstract']}"
        for p in papers
    )

    today_str = datetime.now().strftime("%Y-%m-%d")
    pmids_csv = ", ".join(p["pmid"] for p in papers)

    prompt = f"""You are a science writer specializing in peptide research. Write a weekly blog post covering the latest peptide science papers.

Below are {len(papers)} recent papers from PubMed. Write an engaging, accurate blog post for an educated-but-non-specialist audience (think: informed biohackers, longevity enthusiasts, health startup founders).

=== PAPERS ===
{paper_dump}
=== END PAPERS ===

Write the post in this EXACT structure with YAML frontmatter:

---
title: "<punchy, specific title — not generic>"
date: {today_str}
tags: [peptides, research, weekly-roundup]
sources: [{pmids_csv}]
---

# <same title>

## This Week in Peptide Science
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
- Output ONLY the markdown, starting with the `---` frontmatter. No preamble."""

    resp = client.messages.create(
        model="claude-sonnet-4-6",
        max_tokens=8192,
        messages=[{"role": "user", "content": prompt}],
    )
    return resp.content[0].text.strip()


# =============================================================
# 4. SAVE — write Markdown to ./posts/
# =============================================================
def save_post(content: str) -> Path:
    POSTS_DIR.mkdir(parents=True, exist_ok=True)
    date = datetime.now().strftime("%Y-%m-%d")
    path = POSTS_DIR / f"{date}-peptide-roundup.md"
    path.write_text(content, encoding="utf-8")
    return path


# =============================================================
# 5. PUBLISH — push to Supabase (stack-tracker's database)
# =============================================================
def parse_frontmatter(md: str) -> tuple[dict, str]:
    """Extract YAML frontmatter from the top of a markdown doc. Very small parser."""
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
        # strip surrounding quotes
        if (val.startswith('"') and val.endswith('"')) or (val.startswith("'") and val.endswith("'")):
            val = val[1:-1]
        # list form: [a, b, c]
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


def publish_to_supabase(full_markdown: str) -> str | None:
    """
    Upserts the post into the `blog_posts` table. Returns the row id on success,
    or None if Supabase isn't configured. Raises on HTTP errors.
    """
    if not (SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY):
        return None

    meta, body = parse_frontmatter(full_markdown)
    title = meta.get("title") or f"Peptide Roundup — {datetime.now():%Y-%m-%d}"
    date_str = meta.get("date") or datetime.now().strftime("%Y-%m-%d")
    slug = f"{date_str}-{_slugify(title)}"

    # excerpt = first non-heading paragraph of the body
    excerpt = ""
    for chunk in body.split("\n\n"):
        c = chunk.strip()
        if c and not c.startswith("#"):
            excerpt = c[:280]
            break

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
    # on_conflict=slug so re-runs on the same day just update the row
    r = httpx.post(
        f"{SUPABASE_URL}/rest/v1/blog_posts?on_conflict=slug",
        headers=headers,
        json=row,
        timeout=30,
    )
    if r.status_code >= 300:
        raise RuntimeError(f"Supabase error {r.status_code}: {r.text}")
    data = r.json()
    return data[0]["id"] if isinstance(data, list) and data else None


# =============================================================
# MAIN
# =============================================================
def main():
    stamp = datetime.now().isoformat(timespec="seconds")
    print(f"[{stamp}] Peptide blog agent")
    print(f"  Query      : {SEARCH_QUERY}")
    print(f"  Lookback   : {LOOKBACK_DAYS} days")
    print(f"  Max papers : {MAX_PAPERS}")

    pmids = fetch_pmids()
    print(f"  PubMed     : {len(pmids)} PMIDs found")
    if not pmids:
        print("  Nothing new this week. Exiting.")
        return

    time.sleep(0.4)  # be polite to NCBI (3 req/s without key)
    papers = fetch_papers(pmids)
    print(f"  Fetched    : {len(papers)} full records with abstracts")
    if not papers:
        print("  No usable abstracts. Exiting.")
        return

    post = write_post(papers)
    print(f"  Claude     : drafted {len(post):,} chars")

    path = save_post(post)
    print(f"  Saved      : {path}")

    try:
        row_id = publish_to_supabase(post)
        if row_id:
            print(f"  Supabase   : upserted blog_posts row {row_id}")
        else:
            print("  Supabase   : skipped (SUPABASE_URL / SUPABASE_SERVICE_ROLE_KEY not set)")
    except Exception as e:
        print(f"  Supabase   : FAILED — {e}")


if __name__ == "__main__":
    main()
