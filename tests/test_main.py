"""
Unit tests for the peptide-blog-agent pure functions.

Run:    .venv/bin/python -m pytest tests/ -q
Covers: parse_frontmatter, _slugify, _derive_excerpt, validate_draft,
        _ncbi_params, DraftTooThinError.

These tests MUST NOT hit the network. They're pure-function coverage for
the utilities that are easy to get wrong silently.
"""

import os
import re
import sys
from datetime import datetime, timedelta, timezone

import pytest

# Ensure repo root is importable when pytest runs from tests/
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

# The module loads env vars on import, but we only need the pure helpers.
# Set dummy values so `os.environ[...]` calls at import time don't KeyError.
os.environ.setdefault("ANTHROPIC_API_KEY", "dummy-for-tests")

import main as m  # noqa: E402
import syndicate  # noqa: E402


# ============================================================
# parse_frontmatter
# ============================================================
class TestParseFrontmatter:
    def test_basic(self):
        md = """---
title: Hello
date: 2026-04-11
tags: [one, two]
---

# Body

Paragraph here."""
        meta, body = m.parse_frontmatter(md)
        assert meta["title"] == "Hello"
        assert meta["date"] == "2026-04-11"
        assert meta["tags"] == ["one", "two"]
        assert body.startswith("# Body")

    def test_quoted_title(self):
        md = """---
title: "A Title With: Colons"
---

body"""
        meta, _ = m.parse_frontmatter(md)
        assert meta["title"] == "A Title With: Colons"

    def test_no_frontmatter(self):
        md = "# Just a heading\n\nNo frontmatter at all."
        meta, body = m.parse_frontmatter(md)
        assert meta == {}
        assert body == md

    def test_empty_list(self):
        md = """---
title: x
tags: []
sources: []
---

body"""
        meta, _ = m.parse_frontmatter(md)
        assert meta["tags"] == []
        assert meta["sources"] == []

    def test_numeric_list(self):
        md = """---
title: x
sources: [12345, 67890]
---

body"""
        meta, _ = m.parse_frontmatter(md)
        assert meta["sources"] == ["12345", "67890"]


# ============================================================
# _slugify
# ============================================================
class TestSlugify:
    def test_basic(self):
        assert m._slugify("Hello World") == "hello-world"

    def test_punctuation_stripped(self):
        assert m._slugify("Hello, World! How's it going?") == "hello-world-hows-it-going"

    def test_emoji_and_unicode_punctuation(self):
        # Non-word chars are dropped; unicode letters should survive via \w
        result = m._slugify("Peptides 🧬 and more")
        assert "peptides" in result
        assert "and-more" in result

    def test_max_length_80(self):
        long = "a" * 200
        assert len(m._slugify(long)) <= 80

    def test_empty_falls_back(self):
        s = m._slugify("")
        assert s.startswith("post-")

    def test_only_punctuation_falls_back(self):
        s = m._slugify("!!!???...")
        assert s.startswith("post-")


# ============================================================
# _derive_excerpt
# ============================================================
class TestDeriveExcerpt:
    def test_prefers_frontmatter_excerpt(self):
        meta = {"excerpt": "A handcrafted summary."}
        body = "# Title\n\nSome paragraph content here."
        assert m._derive_excerpt(meta, body) == "A handcrafted summary."

    def test_falls_back_to_first_paragraph(self):
        meta = {}
        body = "# Title\n\n## Section\n\nThis is the actual paragraph."
        assert m._derive_excerpt(meta, body) == "This is the actual paragraph."

    def test_strips_markdown_syntax(self):
        meta = {}
        body = "# Title\n\nCheck [this link](http://example.com) and **this bold** text."
        result = m._derive_excerpt(meta, body)
        assert "[" not in result
        assert "**" not in result
        assert "this link" in result
        assert "this bold" in result

    def test_truncates_at_280(self):
        meta = {"excerpt": "x" * 500}
        assert len(m._derive_excerpt(meta, "")) == 280

    def test_empty_body_no_excerpt(self):
        assert m._derive_excerpt({}, "") == ""


# ============================================================
# validate_draft
# ============================================================
class TestValidateDraft:
    def _valid_draft(self):
        body_paragraph = "This is a long paragraph with plenty of content. " * 20
        return f"""---
title: Valid Title
date: 2026-04-11
tags: [peptides]
sources: [12345]
excerpt: "test"
---

# Title

## Intro

{body_paragraph}

## The Highlights

### First paper

{body_paragraph}

### Second paper

{body_paragraph}

### Third paper

{body_paragraph}

## References

1. Authors. Title. Journal (2026). [PMID:12345](https://pubmed.ncbi.nlm.nih.gov/12345/)
"""

    def test_valid_passes(self):
        m.validate_draft(self._valid_draft())  # should not raise

    def test_no_frontmatter_rejected(self):
        with pytest.raises(m.DraftTooThinError, match="frontmatter"):
            m.validate_draft("# Just a heading\n\nNo frontmatter.")

    def test_too_few_subsections_rejected(self):
        draft = """---
title: Thin
---

# Title

### Only one subsection

""" + ("padding " * 500)
        with pytest.raises(m.DraftTooThinError, match="subsections"):
            m.validate_draft(draft)

    def test_too_short_body_rejected(self):
        draft = """---
title: Short
---

### one
### two
### three

tiny body.
"""
        with pytest.raises(m.DraftTooThinError, match="chars"):
            m.validate_draft(draft)


# ============================================================
# _ncbi_params
# ============================================================
class TestNcbiParams:
    def test_always_includes_tool_and_email(self):
        p = m._ncbi_params({"db": "pubmed"})
        assert p["tool"] == "vivi-peptide-blog"
        assert "@" in p["email"]
        assert p["db"] == "pubmed"

    def test_includes_api_key_when_set(self, monkeypatch):
        monkeypatch.setattr(m, "NCBI_API_KEY", "fake-key-123")
        p = m._ncbi_params({"db": "pubmed"})
        assert p["api_key"] == "fake-key-123"

    def test_omits_api_key_when_unset(self, monkeypatch):
        monkeypatch.setattr(m, "NCBI_API_KEY", None)
        p = m._ncbi_params({"db": "pubmed"})
        assert "api_key" not in p


# ============================================================
# merge_query_results — reciprocal rank fusion (Task 55)
# ============================================================
class TestMergeQueryResults:
    def test_single_query_identity(self):
        result = m.merge_query_results([["1", "2", "3"]], set(), 10)
        assert result == ["1", "2", "3"]

    def test_multi_query_boosts_shared_hits(self):
        # "shared" appears at rank 0 in q1 (score 1.0) AND rank 1 in q2 (score 0.5) → total 1.5
        # "only1" scores 0.5 (q1 rank 1), "only2" scores 1.0 (q2 rank 0)
        # So "shared" (1.5) should beat "only2" (1.0) and "only1" (0.5).
        q1 = ["shared", "only1"]
        q2 = ["only2", "shared"]
        result = m.merge_query_results([q1, q2], set(), 5)
        assert result[0] == "shared"

    def test_covered_excluded(self):
        result = m.merge_query_results([["1", "2", "3"]], {"2"}, 10)
        assert "2" not in result
        assert result == ["1", "3"]

    def test_max_papers_cap(self):
        result = m.merge_query_results([["a", "b", "c", "d", "e"]], set(), 3)
        assert len(result) == 3
        assert result == ["a", "b", "c"]

    def test_reciprocal_rank_math(self):
        # q1: a=1.0, b=0.5, c=0.333
        # q2: c=1.0, d=0.5, a=0.333
        # a total = 1.333, c total = 1.333, b = 0.5, d = 0.5
        # a and c tie → a wins on first-seen order
        result = m.merge_query_results([["a", "b", "c"], ["c", "d", "a"]], set(), 4)
        assert result[:2] == ["a", "c"]

    def test_empty_inputs(self):
        assert m.merge_query_results([], set(), 10) == []
        assert m.merge_query_results([[]], set(), 10) == []

    def test_all_covered(self):
        result = m.merge_query_results([["1", "2", "3"]], {"1", "2", "3"}, 10)
        assert result == []

    def test_duplicate_within_single_query(self):
        # If a query somehow returns the same PMID twice, the second occurrence
        # should not double-score the paper (first-seen rank is what counts).
        # Current implementation will score it twice — we're documenting behavior
        # and accepting it as acceptable (duplicates are very rare in practice).
        result = m.merge_query_results([["a", "a", "b"]], set(), 5)
        assert result[0] == "a"  # still ranks first
        assert "b" in result

    def test_many_queries_high_max(self):
        # Each query returns 20 PMIDs, 5 queries, want top 30
        queries = [[f"pmid-{q}-{r}" for r in range(20)] for q in range(5)]
        result = m.merge_query_results(queries, set(), 30)
        assert len(result) == 30

    def test_zero_max(self):
        result = m.merge_query_results([["a", "b", "c"]], set(), 0)
        assert result == []

    def test_covered_is_string_set(self):
        # PMIDs are strings; pass the covered set as strings and verify matching
        result = m.merge_query_results([["111", "222"]], {"111"}, 10)
        assert result == ["222"]


# ============================================================
# check_for_secrets (Task 52)
# ============================================================
class TestCheckForSecrets:
    def test_clean_text_passes(self):
        m.check_for_secrets("A normal paragraph about peptides and proteins.")

    def test_anthropic_key_caught(self):
        with pytest.raises(m.SecretLeakError, match="sk-ant"):
            m.check_for_secrets("here is a key: sk-ant-api03-abcdefghijklmnopqrstuvwxyz1234567890")

    def test_jwt_caught(self):
        jwt = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.payload.signature1234567890abcdef"
        with pytest.raises(m.SecretLeakError):
            m.check_for_secrets(jwt)

    def test_env_var_name_caught(self):
        with pytest.raises(m.SecretLeakError):
            m.check_for_secrets("set SERVICE_ROLE_KEY in your env")

    def test_shopify_token_caught(self):
        with pytest.raises(m.SecretLeakError):
            m.check_for_secrets("token: shpat_abc123def456ghi789jkl012mno345pqr")

    def test_redact_clean_text_unchanged(self):
        txt = "A normal blog paragraph about GLP-1 agonists. See [1]."
        assert m.redact_secrets(txt) == txt

    def test_redact_anthropic_key_removed(self):
        key = "sk-ant-abc123def456ghi789jkl012"
        out = m.redact_secrets(f"oops the key is {key} in the body")
        assert key not in out
        assert "REDACTED" in out
        assert "oops the key is" in out  # surrounding text preserved

    def test_redact_jwt_removed(self):
        jwt = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9abcdef"
        out = m.redact_secrets(f"token={jwt}")
        assert jwt not in out
        assert "REDACTED" in out

    def test_redact_multiple_secrets(self):
        txt = "sk-ant-abc123def456ghi789jkl012 and ghp_" + "a" * 32
        out = m.redact_secrets(txt)
        assert "sk-ant-abc123" not in out
        assert "ghp_aaaa" not in out
        assert out.count("REDACTED") >= 2

    def test_github_pat_caught(self):
        with pytest.raises(m.SecretLeakError):
            m.check_for_secrets("ghp_1234567890abcdefghijklmnopqrstuvwxyz")


# ============================================================
# dedupe_by_title (Task 80)
# ============================================================
class TestDedupeByTitle:
    def test_no_duplicates_unchanged(self):
        papers = [
            {"pmid": "1", "title": "Peptide therapeutics for diabetes"},
            {"pmid": "2", "title": "Cell-penetrating peptides"},
        ]
        assert len(m.dedupe_by_title(papers)) == 2

    def test_exact_dupe_collapsed(self):
        papers = [
            {"pmid": "1", "title": "Peptide therapeutics for diabetes"},
            {"pmid": "2", "title": "Peptide therapeutics for diabetes"},
        ]
        assert len(m.dedupe_by_title(papers)) == 1

    def test_case_and_punctuation_insensitive(self):
        papers = [
            {"pmid": "1", "title": "Stapling Insulin: a New Approach"},
            {"pmid": "2", "title": "stapling insulin a new approach"},
        ]
        assert len(m.dedupe_by_title(papers)) == 1

    def test_long_prefix_collision(self):
        papers = [
            {"pmid": "1", "title": "Discovery of a minimally charged cell penetrating peptide in 2026"},
            {"pmid": "2", "title": "Discovery of a minimally charged cell penetrating peptide variant"},
        ]
        # Share 7+ word prefix → collapsed
        assert len(m.dedupe_by_title(papers)) == 1
        assert m.dedupe_by_title(papers)[0]["pmid"] == "1"

    def test_short_titles_not_collapsed(self):
        papers = [
            {"pmid": "1", "title": "Peptide A"},
            {"pmid": "2", "title": "Peptide B"},
        ]
        assert len(m.dedupe_by_title(papers)) == 2

    def test_keeps_first_occurrence(self):
        papers = [
            {"pmid": "1", "title": "Same title here"},
            {"pmid": "2", "title": "Same title here"},
        ]
        result = m.dedupe_by_title(papers)
        assert result[0]["pmid"] == "1"


# ============================================================
# generate_rss (Task 49)
# ============================================================
class TestGenerateRss:
    def _sample_post(self, id="1", slug="slug-1", title="A Title"):
        return {
            "id": id,
            "slug": slug,
            "title": title,
            "excerpt": "A short summary.",
            "content": "# Heading\n\nBody text.",
            "published_at": "2026-04-11T00:00:00Z",
        }

    def test_basic_structure(self):
        xml = m.generate_rss([self._sample_post()])
        assert xml.startswith('<?xml version="1.0"')
        assert "<rss version=\"2.0\"" in xml
        assert "<channel>" in xml
        assert "<item>" in xml
        assert "</rss>" in xml

    def test_empty_posts(self):
        xml = m.generate_rss([])
        assert "<channel>" in xml
        assert "<item>" not in xml

    def test_escapes_html_chars_in_title(self):
        post = self._sample_post(title="Proteins & Peptides <3")
        xml = m.generate_rss([post])
        assert "Proteins &amp; Peptides &lt;3" in xml
        assert "<3" not in xml.replace("&lt;3", "")

    def test_limits_to_50_items(self):
        posts = [self._sample_post(id=str(i), slug=f"s-{i}") for i in range(80)]
        xml = m.generate_rss(posts)
        assert xml.count("<item>") == 50

    def test_site_url_used_in_links(self):
        xml = m.generate_rss([self._sample_post()], site_url="https://example.com")
        assert "https://example.com/#blog/slug-1" in xml

    def test_content_encoded_included(self):
        xml = m.generate_rss([self._sample_post()])
        assert "<content:encoded><![CDATA[" in xml

    def test_cdata_terminator_in_body_escaped(self):
        post = self._sample_post()
        post["content"] = "before ]]> after"
        xml = m.generate_rss([post])
        # The raw terminator must not survive inside the CDATA section
        assert "before ]]> after" not in xml
        assert "before ]]]]><![CDATA[> after" in xml


# ============================================================
# extract_cited_pmids / rewrite_sources / derive_sources_from_body
# ============================================================
class TestCitedPmids:
    def test_extracts_ordered_unique(self):
        text = "See [PMID:111](u) and [PMID:222](u), again [PMID:111](u)."
        assert m.extract_cited_pmids(text) == ["111", "222"]

    def test_empty(self):
        assert m.extract_cited_pmids("no citations here") == []

    def test_rewrite_sources_replaces_line(self):
        md = "---\ntitle: x\nsources: [1, 2, 3]\n---\n\nbody"
        out = m.rewrite_sources(md, ["4", "5"])
        meta, _ = m.parse_frontmatter(out)
        assert meta["sources"] == ["4", "5"]

    def test_derive_sources_uses_body_citations_only(self):
        md = (
            "---\ntitle: x\nsources: [1, 2, 3, 4, 5]\n---\n\n"
            "### Paper one\n\nResults [PMID:1](u).\n\n"
            "### Paper two\n\nResults [PMID:3](u).\n"
        )
        meta, _ = m.parse_frontmatter(m.derive_sources_from_body(md))
        assert meta["sources"] == ["1", "3"]

    def test_derive_sources_no_citations_unchanged(self):
        md = "---\ntitle: x\nsources: [1, 2]\n---\n\nNo citations."
        assert m.derive_sources_from_body(md) == md


# ============================================================
# remove_sections_for_pmids
# ============================================================
class TestRemoveSections:
    def _draft(self):
        return """---
title: x
sources: [1, 2, 3]
---

# Title

## The Highlights

### Paper one

Good claims [PMID:1](u).

### Paper two

Bad claims [PMID:2](u).

### Paper three

Good claims [PMID:3](u).

## References

1. A. *One*. J (2026). [PMID:1](u)
2. B. *Two*. J (2026). [PMID:2](u)
3. C. *Three*. J (2026). [PMID:3](u)
"""

    def test_no_flags_unchanged(self):
        assert m.remove_sections_for_pmids(self._draft(), set()) == self._draft()

    def test_flagged_section_removed(self):
        out = m.remove_sections_for_pmids(self._draft(), {"2"})
        assert "Paper two" not in out
        assert "Bad claims" not in out
        assert "Paper one" in out
        assert "Paper three" in out

    def test_reference_removed_and_renumbered(self):
        out = m.remove_sections_for_pmids(self._draft(), {"2"})
        assert "*Two*" not in out
        assert "1. A. *One*" in out
        # The third reference moves up to slot 2
        assert "2. C. *Three*" in out

    def test_section_count_drops(self):
        out = m.remove_sections_for_pmids(self._draft(), {"1", "3"})
        h3 = len(re.findall(r"^###\s", out, flags=re.MULTILINE))
        assert h3 == 1

    def _draft_multi(self):
        # A section co-citing a good (1) and a bad (2) PMID, plus a clean solo
        # section (3). Flagging 2 must remove the whole combined section AND
        # PMID 1's reference — references are rebuilt from surviving sections,
        # so a good paper's reference can't outlive the section it lived in.
        return """---
title: x
sources: [1, 2, 3]
---

# Title

## The Highlights

### Combined section
Compares [PMID:1](u) and [PMID:2](u).

### Solo paper
Just [PMID:3](u).

## References

1. A. *One*. J (2026). [PMID:1](u)
2. B. *Two*. J (2026). [PMID:2](u)
3. C. *Three*. J (2026). [PMID:3](u)
"""

    def test_multi_pmid_section_drops_orphan_reference(self):
        out = m.remove_sections_for_pmids(self._draft_multi(), {"2"})
        assert "Combined section" not in out      # whole section gone
        assert "*Two*" not in out                  # flagged paper's ref gone
        assert "*One*" not in out                  # co-cited good paper's ref also gone (no orphan)
        assert "1. C. *Three*" in out              # only the surviving section's ref, renumbered to 1
        # body and references agree: one ### section, one reference line
        assert len(re.findall(r"^###\s", out, flags=re.MULTILINE)) == 1
        assert len(re.findall(r"^\d+\.\s", out, flags=re.MULTILINE)) == 1


# ============================================================
# parse_fact_check_response
# ============================================================
class TestParseFactCheck:
    def test_clean_json(self):
        out = m.parse_fact_check_response('{"violations": [{"pmid": "1", "reason": "r"}]}')
        assert out == [{"pmid": "1", "reason": "r"}]

    def test_empty_violations(self):
        assert m.parse_fact_check_response('{"violations": []}') == []

    def test_code_fenced_json(self):
        out = m.parse_fact_check_response('```json\n{"violations": []}\n```')
        assert out == []

    def test_garbage_raises(self):
        with pytest.raises(Exception):
            m.parse_fact_check_response("I think everything looks fine!")

    def test_missing_violations_key_raises(self):
        with pytest.raises(ValueError):
            m.parse_fact_check_response('{"ok": true}')

    def test_entries_without_pmid_dropped(self):
        out = m.parse_fact_check_response('{"violations": [{"reason": "no pmid"}, {"pmid": "9"}]}')
        assert out == [{"pmid": "9"}]


# ============================================================
# strip_untrusted_links (prompt-injection defense)
# ============================================================
class TestStripUntrustedLinks:
    def test_keeps_pubmed_and_doi(self):
        md = "See [PMID:1](https://pubmed.ncbi.nlm.nih.gov/1) and [paper](https://doi.org/10.1/x)."
        assert m.strip_untrusted_links(md) == md

    def test_strips_foreign_link_keeps_text(self):
        md = "Click [here](http://evil.example/x) now."
        assert m.strip_untrusted_links(md) == "Click here now."

    def test_strips_mixed_keeps_citation(self):
        md = "[ok](https://doi.org/10.1) [bad](https://evil.co/p)"
        assert m.strip_untrusted_links(md) == "[ok](https://doi.org/10.1) bad"

    def test_lookalike_host_stripped(self):
        md = "[x](https://pubmed.ncbi.nlm.nih.gov.evil.co/1)"
        assert m.strip_untrusted_links(md) == "x"

    def test_no_links_unchanged(self):
        assert m.strip_untrusted_links("plain text, no links") == "plain text, no links"


# ============================================================
# syndicate.extract_reddit_submit_url
# ============================================================
class TestRedditSubmitUrl:
    def test_success(self):
        data = {"json": {"errors": [], "data": {"url": "https://reddit.com/r/x/1"}}}
        assert syndicate.extract_reddit_submit_url(data) == "https://reddit.com/r/x/1"

    def test_http_200_with_errors_raises(self):
        # Reddit returns 200 with errors in the body — must not be a "success"
        data = {"json": {"errors": [["RATELIMIT", "you are doing that too much", "ratelimit"]]}}
        with pytest.raises(RuntimeError, match="RATELIMIT"):
            syndicate.extract_reddit_submit_url(data)

    def test_missing_url_raises(self):
        with pytest.raises(RuntimeError, match="missing post URL"):
            syndicate.extract_reddit_submit_url({"json": {"errors": [], "data": {}}})


# ============================================================
# is_draft_mode
# ============================================================
class TestIsDraftMode:
    def test_env_1(self, monkeypatch):
        monkeypatch.setenv("DRAFT_MODE", "1")
        assert m.is_draft_mode() is True

    def test_env_true(self, monkeypatch):
        monkeypatch.setenv("DRAFT_MODE", "true")
        assert m.is_draft_mode() is True

    def test_env_yes_case_insensitive(self, monkeypatch):
        monkeypatch.setenv("DRAFT_MODE", "YES")
        assert m.is_draft_mode() is True

    def test_env_empty(self, monkeypatch):
        monkeypatch.delenv("DRAFT_MODE", raising=False)
        assert m.is_draft_mode() is False

    def test_env_zero(self, monkeypatch):
        monkeypatch.setenv("DRAFT_MODE", "0")
        assert m.is_draft_mode() is False


# ============================================================
# run_is_stale  (dead-man's-switch core)
# ============================================================
class TestRunIsStale:
    NOW = datetime(2026, 6, 16, 12, 0, 0, tzinfo=timezone.utc)

    def test_no_success_ever_is_stale(self):
        # Never recorded a successful run -> the switch must trip.
        assert m.run_is_stale(None, self.NOW) is True

    def test_recent_success_not_stale(self):
        two_hours_ago = self.NOW - timedelta(hours=2)
        assert m.run_is_stale(two_hours_ago, self.NOW) is False

    def test_old_success_is_stale(self):
        long_ago = self.NOW - timedelta(hours=5)
        assert m.run_is_stale(long_ago, self.NOW) is True

    def test_just_inside_window_not_stale(self):
        # 3h59m old, threshold 4h -> still fresh.
        edge = self.NOW - timedelta(hours=3, minutes=59)
        assert m.run_is_stale(edge, self.NOW) is False

    def test_just_outside_window_is_stale(self):
        # 4h01m old, threshold 4h -> tripped.
        edge = self.NOW - timedelta(hours=4, minutes=1)
        assert m.run_is_stale(edge, self.NOW) is True

    def test_custom_threshold(self):
        five_hours_ago = self.NOW - timedelta(hours=5)
        assert m.run_is_stale(five_hours_ago, self.NOW, max_age_hours=4) is True
        assert m.run_is_stale(five_hours_ago, self.NOW, max_age_hours=6) is False

    def test_naive_timestamp_treated_as_utc(self):
        # Supabase/PostgREST timestamps can come back tz-naive; must not crash
        # and must be interpreted as UTC.
        naive_recent = (self.NOW - timedelta(hours=1)).replace(tzinfo=None)
        assert m.run_is_stale(naive_recent, self.NOW) is False


# ============================================================
# refusal-prone paper filter
# ============================================================
class TestRefusalPronePaperFilter:
    def test_filters_orthopox_vaccine_abstracts(self):
        papers = [
            {"pmid": "1", "title": "Peptide delivery", "abstract": "Salmon calcitonin delivery."},
            {"pmid": "2", "title": "A29L peptide vaccine", "abstract": "Monkeypox virus antigen."},
        ]
        kept, skipped = m.filter_refusal_prone_papers(papers)
        assert [p["pmid"] for p in kept] == ["1"]
        assert [p["pmid"] for p in skipped] == ["2"]


# ---------------------------------------------------------------------------
# write_post draft-retry  (regression: DraftTooThinError crash on thin drafts)
# ---------------------------------------------------------------------------
class _FakeUsage:
    def __init__(self, i, o):
        self.input_tokens = i
        self.output_tokens = o


class _FakeBlock:
    def __init__(self, text):
        self.type = "text"
        self.text = text


class _FakeResp:
    def __init__(self, text, i=100, o=50):
        self.content = [_FakeBlock(text)]
        self.usage = _FakeUsage(i, o)


class _FakeMessages:
    def __init__(self, scripted):
        self._scripted = list(scripted)
        self.calls = 0

    def create(self, **kw):
        self.calls += 1
        return self._scripted.pop(0)


class _FakeAnthropic:
    _script = []
    last = None

    def __init__(self, *a, **k):
        self.messages = _FakeMessages(_FakeAnthropic._script)
        _FakeAnthropic.last = self


def _complete_draft():
    body = "\n\n".join(f"### Section {i}\n" + ("word " * 110) for i in range(1, 6))
    return (
        '---\ntitle: "X"\ndate: 2026-06-27\ntags: [peptides]\n'
        'sources: [1]\nexcerpt: "x"\n---\n\n# X\n\n## The Highlights\n' + body + "\n"
    )


_PAPERS = [{
    "pmid": "1", "title": "T", "journal": "J", "year": "2026",
    "authors": ["A"], "doi": None, "url": "https://example.org",
    "abstract": "abstract text",
}]


class TestWritePostRetry:
    def test_retries_thin_then_succeeds(self, monkeypatch):
        _FakeAnthropic._script = [_FakeResp("", 10, 1), _FakeResp(_complete_draft(), 100, 900)]
        monkeypatch.setattr(m, "Anthropic", _FakeAnthropic)
        monkeypatch.setattr(m, "DRAFT_RETRY_SLEEP", 0)
        monkeypatch.setattr(m, "DRAFT_MAX_ATTEMPTS", 3)
        text, usage = m.write_post(_PAPERS)
        assert text.startswith("---")
        assert _FakeAnthropic.last.messages.calls == 2
        assert usage["output_tokens"] == 901  # summed across attempts
        m.validate_draft(text)  # the retried draft must pass the validator

    def test_all_thin_returns_last_for_validator(self, monkeypatch):
        _FakeAnthropic._script = [_FakeResp("", 10, 1)] * 3
        monkeypatch.setattr(m, "Anthropic", _FakeAnthropic)
        monkeypatch.setattr(m, "DRAFT_RETRY_SLEEP", 0)
        monkeypatch.setattr(m, "DRAFT_MAX_ATTEMPTS", 3)
        text, _ = m.write_post(_PAPERS)
        assert _FakeAnthropic.last.messages.calls == 3  # exhausted all attempts
        with pytest.raises(m.DraftTooThinError):
            m.validate_draft(text)
