"""
Syndication job — distributes already-published blog posts to external channels.

Deliberately decoupled from the content pipeline: it reads from the Supabase
`blog_posts` table (the system of record) rather than from in-memory state, and
records the Reddit URL back onto the row so it's idempotent. That means:

  - a Reddit failure never blocks or couples with content generation,
  - re-running it (manually or from the daily cron) retries anything missed,
  - new channels can be added here without touching main.py.

Run standalone:   python syndicate.py
Or it's invoked by main.py after a successful Supabase publish.

Requires the `reddit_url` column on blog_posts — see
migrations/2026-06-10_add_reddit_url_to_blog_posts.sql
"""

import os
from datetime import datetime, timedelta, timezone

import httpx
from dotenv import load_dotenv

load_dotenv()

SUPABASE_URL              = os.environ.get("SUPABASE_URL", "").rstrip("/")
SUPABASE_SERVICE_ROLE_KEY = os.environ.get("SUPABASE_SERVICE_ROLE_KEY")

REDDIT_CLIENT_ID     = os.environ.get("REDDIT_CLIENT_ID")
REDDIT_CLIENT_SECRET = os.environ.get("REDDIT_CLIENT_SECRET")
REDDIT_USERNAME      = os.environ.get("REDDIT_USERNAME")
REDDIT_PASSWORD      = os.environ.get("REDDIT_PASSWORD")
REDDIT_SUBREDDIT     = os.environ.get("REDDIT_SUBREDDIT", "Stackalicious")
REDDIT_USER_AGENT    = f"stackalicious-bot/1.0 by u/{os.environ.get('REDDIT_USERNAME', 'stackalicious')}"

BLOG_SITE_URL = os.environ.get("BLOG_SITE_URL", "https://stackalicious.redlineai.ae")

# Only syndicate recent posts — without this, marking today's post as
# syndicated would make the next run pick up ever-older unsyndicated rows.
SYNDICATE_MAX_AGE_DAYS = int(os.environ.get("SYNDICATE_MAX_AGE_DAYS", "2"))


def _is_draft_mode() -> bool:
    return os.environ.get("DRAFT_MODE", "").lower() in ("1", "true", "yes")


def _supabase_headers() -> dict[str, str]:
    return {
        "apikey":        SUPABASE_SERVICE_ROLE_KEY,
        "Authorization": f"Bearer {SUPABASE_SERVICE_ROLE_KEY}",
        "Content-Type":  "application/json",
    }


# =============================================================
# Reddit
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


def extract_reddit_submit_url(data: dict) -> str:
    """
    Pull the post URL out of an /api/submit response, or raise.

    Reddit returns HTTP 200 even for failures (rate limits, banned words,
    flair required, ...) with the errors inside json.errors — so a status
    check alone is not enough. Pure function, unit-testable.
    """
    j = data.get("json") or {}
    errors = j.get("errors") or []
    if errors:
        raise RuntimeError(f"Reddit rejected submission: {errors}")
    url = (j.get("data") or {}).get("url")
    if not url:
        raise RuntimeError(f"Reddit response missing post URL: {data}")
    return url


def post_to_reddit(title: str, excerpt: str, site_url: str = BLOG_SITE_URL) -> str | None:
    """
    Submit a self-post to the subreddit linking back to the forum.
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
        return extract_reddit_submit_url(r.json())
    except Exception as e:
        print(f"  Reddit     : failed (non-fatal) — {e}")
        return None


# =============================================================
# Supabase-driven syndication state
# =============================================================
def fetch_unsyndicated_post() -> dict | None:
    """Newest recent blog_posts row that hasn't been posted to Reddit yet."""
    cutoff = (datetime.now(timezone.utc) - timedelta(days=SYNDICATE_MAX_AGE_DAYS)).strftime("%Y-%m-%d")
    r = httpx.get(
        f"{SUPABASE_URL}/rest/v1/blog_posts"
        "?select=id,slug,title,excerpt,published_at"
        "&reddit_url=is.null"
        f"&published_at=gte.{cutoff}"
        "&order=published_at.desc&limit=1",
        headers=_supabase_headers(),
        timeout=15,
    )
    r.raise_for_status()
    rows = r.json() or []
    return rows[0] if rows else None


def mark_syndicated(post_id: str, reddit_url: str) -> None:
    r = httpx.patch(
        f"{SUPABASE_URL}/rest/v1/blog_posts?id=eq.{post_id}",
        headers=_supabase_headers(),
        json={"reddit_url": reddit_url},
        timeout=15,
    )
    if r.status_code >= 300:
        print(f"  Reddit     : posted but failed to record URL ({r.status_code} {r.text[:150]})")


def syndicate_latest() -> str | None:
    """
    Find the newest unsyndicated post, submit it to Reddit, record the URL.
    Returns the Reddit URL or None. Never raises — syndication is best-effort.
    """
    if _is_draft_mode():
        print("  Reddit     : skipped (DRAFT_MODE=1)")
        return None
    if not (SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY):
        return None
    try:
        post = fetch_unsyndicated_post()
    except Exception as e:
        # e.g. reddit_url column missing — run the migration in migrations/
        print(f"  Reddit     : could not query unsyndicated posts (non-fatal) — {e}")
        return None
    if not post:
        print("  Reddit     : nothing to syndicate")
        return None

    url = post_to_reddit(post.get("title") or "(untitled)", post.get("excerpt") or "")
    if url:
        mark_syndicated(post["id"], url)
    return url


if __name__ == "__main__":
    url = syndicate_latest()
    if url:
        print(f"syndicated: {url}")
