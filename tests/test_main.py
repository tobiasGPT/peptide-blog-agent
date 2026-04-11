"""
Unit tests for the peptide-blog-agent pure functions.

Run:    .venv/bin/python -m pytest tests/ -q
Covers: parse_frontmatter, _slugify, _derive_excerpt, validate_draft,
        _ncbi_params, DraftTooThinError.

These tests MUST NOT hit the network. They're pure-function coverage for
the utilities that are easy to get wrong silently.
"""

import os
import sys
import pytest

# Ensure repo root is importable when pytest runs from tests/
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

# The module loads env vars on import, but we only need the pure helpers.
# Set dummy values so `os.environ[...]` calls at import time don't KeyError.
os.environ.setdefault("ANTHROPIC_API_KEY", "dummy-for-tests")

import main as m  # noqa: E402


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
