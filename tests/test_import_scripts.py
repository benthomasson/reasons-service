"""Tests for import script source-slug identity guarantees.

Duplicate slugs within one import batch silently collapse two distinct
sources into a single identity (the server upserts by ``(domain_id, slug)``),
which corrupts citation integrity downstream. These tests pin the slug
generation so every source file maps to a unique slug.
"""

import importlib.util
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_script(name: str):
    """Import a script under scripts/ as a module (no package there)."""
    path = REPO_ROOT / "scripts" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"scripts_{name}", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def import_expert():
    return _load_script("import_expert")


@pytest.fixture
def import_meta_expert():
    return _load_script("import_meta_expert")


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


# --- import_expert.find_sources ---


class TestImportExpertFindSources:
    def test_flat_layout_keeps_bare_stem_slug(self, import_expert, tmp_path):
        _write(tmp_path / "sources" / "ansible-overview.md", "# Ansible\n\nOverview")

        sources = import_expert.find_sources(tmp_path / "sources")

        assert [s["slug"] for s in sources] == ["ansible-overview"]

    def test_same_stem_in_different_subdirs_gets_distinct_slugs(self, import_expert, tmp_path):
        """Two files named strategy.md in different departments must not collide."""
        _write(tmp_path / "sources" / "product" / "strategy.md", "# Product strategy")
        _write(tmp_path / "sources" / "marketing" / "strategy.md", "# Marketing strategy")

        sources = import_expert.find_sources(tmp_path / "sources")

        slugs = [s["slug"] for s in sources]
        assert slugs == ["marketing/strategy", "product/strategy"]
        assert len({s["slug"] for s in sources}) == len(sources)

    def test_no_silent_content_loss_on_same_stem(self, import_expert, tmp_path):
        """Both same-stem files must survive with their own content."""
        _write(tmp_path / "sources" / "a" / "note.md", "alpha content")
        _write(tmp_path / "sources" / "b" / "note.md", "beta content")

        sources = {s["slug"]: s for s in import_expert.find_sources(tmp_path / "sources")}

        assert sources["a/note"]["content"] == "alpha content"
        assert sources["b/note"]["content"] == "beta content"

    def test_all_slugs_unique_in_batch(self, import_expert, tmp_path):
        for sub in ("", "one/", "one/nested/", "two/"):
            _write(tmp_path / "sources" / f"{sub}doc.md", f"# {sub}doc")

        sources = import_expert.find_sources(tmp_path / "sources")

        slugs = [s["slug"] for s in sources]
        assert len(slugs) == len(set(slugs)) == 4

    def test_parses_source_frontmatter_key(self, import_expert, tmp_path):
        _write(
            tmp_path / "sources" / "a.md",
            "---\nsource: https://example.com/a\n---\n\nBody",
        )

        sources = import_expert.find_sources(tmp_path / "sources")

        assert sources[0]["url"] == "https://example.com/a"

    def test_parses_source_url_frontmatter_key(self, import_expert, tmp_path):
        """source_url: must be honoured, not silently dropped."""
        _write(
            tmp_path / "sources" / "a.md",
            "---\nsource_url: https://example.com/a\n---\n\nBody",
        )

        sources = import_expert.find_sources(tmp_path / "sources")

        assert sources[0]["url"] == "https://example.com/a"

    def test_source_id_frontmatter_key_is_not_a_url(self, import_expert, tmp_path):
        _write(
            tmp_path / "sources" / "a.md",
            "---\nsource_id: abc123\n---\n\nBody",
        )

        sources = import_expert.find_sources(tmp_path / "sources")

        assert sources[0]["url"] is None

    def test_word_count_excludes_frontmatter(self, import_expert, tmp_path):
        _write(
            tmp_path / "sources" / "a.md",
            "---\nsource: https://example.com/a\n---\n\none two three",
        )

        sources = import_expert.find_sources(tmp_path / "sources")

        assert sources[0]["word_count"] == 3


# --- import_meta_expert.find_sources ---


class TestImportMetaExpertFindSources:
    def test_flat_cluster_layout_keeps_cluster_slash_stem(self, import_meta_expert, tmp_path):
        _write(tmp_path / "engineering" / "sources" / "foo.md", "# Foo")

        sources = import_meta_expert.find_sources(tmp_path / "engineering" / "sources", "engineering")

        assert [s["slug"] for s in sources] == ["engineering/foo"]

    def test_same_stem_in_nested_subdirs_gets_distinct_slugs(self, import_meta_expert, tmp_path):
        _write(tmp_path / "engineering" / "sources" / "a" / "foo.md", "# Foo A")
        _write(tmp_path / "engineering" / "sources" / "b" / "foo.md", "# Foo B")

        sources = import_meta_expert.find_sources(tmp_path / "engineering" / "sources", "engineering")

        assert sorted(s["slug"] for s in sources) == [
            "engineering/a/foo",
            "engineering/b/foo",
        ]

    def test_all_slugs_unique_in_batch(self, import_meta_expert, tmp_path):
        for sub in ("", "one/", "one/nested/", "two/"):
            _write(tmp_path / "engineering" / "sources" / f"{sub}doc.md", f"# {sub}doc")

        sources = import_meta_expert.find_sources(tmp_path / "engineering" / "sources", "engineering")

        slugs = [s["slug"] for s in sources]
        assert len(slugs) == len(set(slugs)) == 4

    def test_parses_both_frontmatter_url_keys(self, import_meta_expert, tmp_path):
        _write(
            tmp_path / "engineering" / "sources" / "a.md",
            "---\nsource: https://example.com/a\n---\n\nBody",
        )
        _write(
            tmp_path / "engineering" / "sources" / "b.md",
            "---\nsource_url: https://example.com/b\n---\n\nBody",
        )

        sources = import_meta_expert.find_sources(tmp_path / "engineering" / "sources", "engineering")

        by_slug = {s["slug"]: s for s in sources}
        assert by_slug["engineering/a"]["url"] == "https://example.com/a"
        assert by_slug["engineering/b"]["url"] == "https://example.com/b"


# --- missing directory warning ---


class TestWarnMissingDir:
    def test_warns_on_stderr(self, import_expert, capsys):
        import_expert.warn_missing_dir("sources", Path("/repo/sources"))

        err = capsys.readouterr().err
        assert "WARNING" in err
        assert "sources" in err
        assert "/repo/sources" in err

    def test_nothing_on_stdout(self, import_expert, capsys):
        import_expert.warn_missing_dir("entries", Path("/repo/entries"))

        captured = capsys.readouterr()
        assert captured.out == ""
        assert "entries" in captured.err
