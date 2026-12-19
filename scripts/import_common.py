"""Shared helpers for the import pipeline.

The import pipeline has several entry points (``import_expert.py``,
``import_meta_expert.py``, ``load_reasons_db.py``) and each previously
re-implemented slug generation and frontmatter parsing with slightly
different rules.  That divergence created *identity ambiguity*: the same
source file could enter the knowledge base under different slugs
(cluster-prefixed vs. bare) and with different parsed metadata depending
on which script imported it, and expected-but-missing directories were
skipped silently so a partial import looked like a successful one.

Everything in here is the single canonical implementation shared by all
import paths so that a given file always produces the same identity no
matter which script imports it.
"""

from __future__ import annotations

import hashlib
import re
import sys
from pathlib import Path

# Frontmatter keys that may hold the source URL, in priority order.
_URL_KEYS = ("source_url", "source")
# Keys that must never be mistaken for a URL despite the shared prefix.
_URL_KEY_EXCLUDES = ("source_id", "source_hash")


def normalize_slug(stem: str, cluster: str | None = None) -> str:
    """Return the canonical slug for a source file.

    A clustered import always yields ``"<cluster>/<stem>"``; an unclustered
    one yields ``"<stem>"``.  Every import path funnels through this single
    function so the same file always maps to the same slug for a given
    cluster context.
    """
    stem = stem.strip("/")
    if cluster:
        cluster = cluster.strip("/")
        return f"{cluster}/{stem}"
    return stem


def parse_frontmatter(content: str) -> tuple[str | None, str]:
    """Parse a YAML frontmatter block.

    Returns ``(url, body)`` where *url* is the source URL declared in the
    frontmatter (if any) and *body* is the content with the frontmatter
    block stripped.

    Recognizes ``source_url:`` and ``source:`` keys, while ignoring
    ``source_id:`` and ``source_hash:``.  This is the single shared parser
    so all import paths derive the same URL for the same file.
    """
    fm_match = re.match(r"^---\n(.*?)\n---\n", content, re.DOTALL)
    if not fm_match:
        return None, content

    url = None
    for line in fm_match.group(1).split("\n"):
        stripped = line.strip()
        key = stripped.split(":", 1)[0] if ":" in stripped else ""
        if key in _URL_KEYS and not any(
            stripped.startswith(exclude + ":") for exclude in _URL_KEY_EXCLUDES
        ):
            url = stripped.split(":", 1)[1].strip()
            if key == "source_url":
                break
    return url, content[fm_match.end():]


def find_sources(sources_dir: Path, cluster: str | None = None) -> list[dict]:
    """Find all source markdown files and parse them.

    The slug is generated via :func:`normalize_slug` so clustered and
    unclustered imports agree on the format for a given context.
    """
    sources = []
    for md_file in sorted(sources_dir.rglob("*.md")):
        content = md_file.read_text()
        slug = normalize_slug(md_file.stem, cluster)
        url, body = parse_frontmatter(content)
        sources.append({
            "slug": slug,
            "url": url,
            "content": content,
            "word_count": len(body.split()),
        })
    return sources


def find_entries(entries_dir: Path) -> list[dict]:
    """Find all entry markdown files and parse them.

    The entry ``id`` is a deterministic hash of the topic and content so
    the same file always yields the same entry identity, regardless of the
    import path.
    """
    entries = []
    for md_file in sorted(entries_dir.rglob("*.md")):
        content = md_file.read_text()
        rel_path = md_file.relative_to(entries_dir)

        title_match = re.search(r"^#+ (.+)$", content, re.MULTILINE)
        title = title_match.group(1) if title_match else md_file.stem.replace("-", " ").title()

        topic = md_file.stem
        h = hashlib.sha256(f"{topic}:{content[:200]}".encode()).hexdigest()[:12]

        entries.append({
            "id": h,
            "topic": topic,
            "title": title,
            "content": content,
            "path": str(rel_path),
        })
    return entries


def warn_missing_dir(path: Path, what: str) -> bool:
    """Warn (loudly, not silently) when an expected directory is absent.

    A missing directory used to be skipped with no indication, so a partial
    import looked like a complete one.  Returns True when the directory
    exists.
    """
    if path.is_dir():
        return True
    print(
        f"WARNING: no {what} directory at {path} — "
        f"{what} were NOT imported; the domain may be incomplete.",
        file=sys.stderr,
    )
    return False


def normalize_claim_text(text: str) -> str:
    """Normalize a claim's text for identity comparison.

    Whitespace and case differences carry no semantic weight, so claims
    that differ only in formatting are the same knowledge and must resolve
    to the same identity instead of creating phantom duplicates.
    """
    return " ".join(text.split()).strip().lower()
