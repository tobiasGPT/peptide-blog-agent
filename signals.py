"""
Community + adjacent signals for the peptide blog agent
-------------------------------------------------------

Shells out to opencli (https://github.com/jackwener/opencli) to pull signals
from sources that PubMed doesn't cover:

  - reddit   : r/Peptides + r/nootropics hot discussions
  - arxiv    : preprints (catches research that beats PubMed by weeks)
  - substack : peptide-adjacent author feeds (Attia, Kaeberlein, peptide.partners, etc.)

All calls are NON-FATAL. If opencli isn't installed or a source times out, the
signal is skipped, a warning is printed, and the agent continues with the
signals it did get. In the worst case (no opencli), `collect_signals()` returns
an empty dict and the Claude draft looks exactly like it did before.

Opt-in via env: set `ENABLE_SIGNALS=1` to turn on. Defaults to off so Railway
deploys without opencli installed are unaffected.
"""

import json
import os
import shutil
import subprocess
from typing import Any

# Config — env-overridable
SIGNAL_SUBREDDITS = [
    s.strip() for s in os.environ.get(
        "SIGNAL_SUBREDDITS", "Peptides,nootropics"
    ).split(",") if s.strip()
]
SIGNAL_ARXIV_QUERIES = [
    s.strip() for s in os.environ.get(
        "SIGNAL_ARXIV_QUERIES", "peptide therapeutics,peptide drug delivery"
    ).split(",") if s.strip()
]
SIGNAL_SUBSTACK_QUERIES = [
    s.strip() for s in os.environ.get(
        "SIGNAL_SUBSTACK_QUERIES", "peptide,GLP-1"
    ).split(",") if s.strip()
]
SIGNAL_LIMIT = int(os.environ.get("SIGNAL_LIMIT", "5"))
SIGNAL_TIMEOUT = int(os.environ.get("SIGNAL_TIMEOUT", "60"))


def _opencli_available() -> bool:
    """Return True iff the `opencli` binary is on PATH."""
    return shutil.which("opencli") is not None


def _run_opencli(args: list[str]) -> list[dict] | None:
    """
    Run `opencli <args>` and parse its JSON output. Returns None on any failure.
    Never raises — signals must not block a blog run.
    """
    try:
        result = subprocess.run(
            ["opencli", *args, "-f", "json"],
            capture_output=True,
            text=True,
            timeout=SIGNAL_TIMEOUT,
            check=False,
        )
        if result.returncode != 0:
            print(f"    signal '{' '.join(args)}' failed (rc={result.returncode}): "
                  f"{result.stderr.strip()[:200]}")
            return None
        return json.loads(result.stdout)
    except subprocess.TimeoutExpired:
        print(f"    signal '{' '.join(args)}' timed out after {SIGNAL_TIMEOUT}s")
        return None
    except json.JSONDecodeError as e:
        print(f"    signal '{' '.join(args)}' returned non-JSON: {e}")
        return None
    except Exception as e:
        print(f"    signal '{' '.join(args)}' errored: {type(e).__name__}: {e}")
        return None


def _collect_reddit() -> list[dict]:
    """Top hot posts per configured subreddit."""
    items: list[dict] = []
    for sub in SIGNAL_SUBREDDITS:
        data = _run_opencli([
            "reddit", "hot",
            "--subreddit", sub,
            "--limit", str(SIGNAL_LIMIT),
        ])
        if not data:
            continue
        for post in data[:SIGNAL_LIMIT]:
            items.append({
                "source": f"r/{sub}",
                "title": post.get("title", ""),
                "score": post.get("score", 0),
                "comments": post.get("comments", 0),
            })
    return items


def _collect_arxiv() -> list[dict]:
    """Recent preprints per configured query."""
    items: list[dict] = []
    for query in SIGNAL_ARXIV_QUERIES:
        data = _run_opencli(["arxiv", "search", query])
        if not data:
            continue
        for paper in data[:SIGNAL_LIMIT]:
            items.append({
                "source": "arxiv",
                "query": query,
                "title": paper.get("title", ""),
                "authors": paper.get("authors", ""),
                "published": paper.get("published", ""),
                "url": paper.get("url", ""),
            })
    return items


def _collect_substack() -> list[dict]:
    """Recent substack posts per configured query."""
    items: list[dict] = []
    for query in SIGNAL_SUBSTACK_QUERIES:
        data = _run_opencli(["substack", "search", query])
        if not data:
            continue
        for post in data[:SIGNAL_LIMIT]:
            items.append({
                "source": "substack",
                "query": query,
                "title": post.get("title", ""),
                "author": post.get("author", ""),
                "date": post.get("date", ""),
                "description": post.get("description", ""),
                "url": post.get("url", ""),
            })
    return items


def collect_signals() -> dict[str, list[dict]]:
    """
    Collect all community + adjacent signals. Returns empty dict if opencli
    is not available or ENABLE_SIGNALS is falsy.
    """
    if os.environ.get("ENABLE_SIGNALS", "").lower() not in ("1", "true", "yes"):
        return {}
    if not _opencli_available():
        print("  Signals    : skipped (opencli not installed; `npm i -g @jackwener/opencli` to enable)")
        return {}

    print(f"  Signals    : fetching from opencli ({SIGNAL_TIMEOUT}s timeout each)...")
    signals = {
        "reddit": _collect_reddit(),
        "arxiv": _collect_arxiv(),
        "substack": _collect_substack(),
    }
    total = sum(len(v) for v in signals.values())
    breakdown = ", ".join(f"{k}={len(v)}" for k, v in signals.items())
    print(f"  Signals    : {total} items ({breakdown})")
    return signals


def format_signals_for_prompt(signals: dict[str, list[dict]]) -> str:
    """
    Format signals as a human-readable block for Claude's draft prompt.
    Returns empty string if no signals — prompt stays identical to pre-signals behaviour.
    """
    if not signals or not any(signals.values()):
        return ""

    lines: list[str] = []

    reddit_items = signals.get("reddit", [])
    if reddit_items:
        lines.append("### Community discussion (Reddit — what real users are talking about)")
        for item in reddit_items:
            lines.append(
                f"- [{item['source']}] \"{item['title']}\" "
                f"({item['score']} upvotes, {item['comments']} comments)"
            )
        lines.append("")

    arxiv_items = signals.get("arxiv", [])
    if arxiv_items:
        lines.append("### Preprints (arXiv — may precede PubMed by weeks)")
        for item in arxiv_items:
            lines.append(
                f"- \"{item['title']}\" — {item['authors']} "
                f"({item['published']}) {item['url']}"
            )
        lines.append("")

    substack_items = signals.get("substack", [])
    if substack_items:
        lines.append("### Adjacent commentary (Substack — peptide-focused independent writers)")
        for item in substack_items:
            desc = item.get("description", "").strip()
            desc_snip = f" — {desc[:140]}{'...' if len(desc) > 140 else ''}" if desc else ""
            lines.append(
                f"- \"{item['title']}\" by {item['author']} ({item['date']}){desc_snip}"
            )
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"
