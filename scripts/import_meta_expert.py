#!/usr/bin/env python3
"""Import a meta-expert repo (with cluster subdirectories) into reasons-service.

A meta-expert has N cluster subdirectories, each with its own sources/, entries/,
and beliefs.md. This script walks all clusters and imports everything into a
single domain, prefixing source slugs with the cluster name to avoid collisions.

Slug generation and frontmatter parsing come from scripts/import_common.py so
this script and scripts/import_expert.py produce identical identities for the
same file.

Usage:
    python scripts/import_meta_expert.py ~/git/redhat-expert --name redhat-expert --domain "Red Hat"
    python scripts/import_meta_expert.py ~/git/redhat-expert --name redhat-expert --domain "Red Hat" --domain-id UUID
"""

import argparse
import json
import os
import re
import sys
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent))
from import_common import find_entries as _find_entries_common
from import_common import find_sources as _find_sources_common
from import_common import warn_missing_dir

DEFAULT_BASE_URL = "http://localhost:8000"
TOKEN_PATH = Path.home() / ".config" / "expert" / "token.json"

# Directories that are not clusters
SKIP_DIRS = {
    "entries", "sources", "evals", "scripts", "reviews",
    "dataverse-schemas", ".git", "__pycache__", "rag.chromadb",
}


def discover_clusters(repo: Path) -> list[str]:
    """Find cluster subdirectories that have sources/ or beliefs.md."""
    clusters = []
    for d in sorted(repo.iterdir()):
        if not d.is_dir() or d.name.startswith(".") or d.name in SKIP_DIRS:
            continue
        if (d / "sources").is_dir() or (d / "beliefs.md").is_file():
            clusters.append(d.name)
    return clusters


def parse_beliefs(beliefs_path: Path) -> list[dict]:
    """Parse beliefs.md into a list of claim dicts."""
    text = beliefs_path.read_text()
    claims = []

    pattern = re.compile(
        r"^### (\S+) \[(IN|OUT|STALE)\][^\n]*\n"
        r"(.*?)"
        r"(?=^### |\Z)",
        re.MULTILINE | re.DOTALL,
    )

    for match in pattern.finditer(text):
        claim_id = match.group(1)
        status = match.group(2)
        body = match.group(3).strip()

        lines = body.split("\n")
        claim_text_lines = []
        source = None
        source_hash = None

        for line in lines:
            line_stripped = line.strip()
            if line_stripped.startswith("- Source:") and "hash" not in line_stripped.lower():
                source = line_stripped.replace("- Source:", "").strip()
            elif line_stripped.startswith("- Source hash:"):
                source_hash = line_stripped.replace("- Source hash:", "").strip()
            elif line_stripped and not line_stripped.startswith("- "):
                claim_text_lines.append(line_stripped)

        claim_text = " ".join(claim_text_lines)
        if not claim_text:
            continue

        claims.append({
            "id": claim_id,
            "text": claim_text,
            "status": status,
            "source": source,
            "source_hash": source_hash,
        })

    return claims


def find_sources(sources_dir: Path, cluster: str) -> list[dict]:
    """Find source markdown files, prefixing slugs with cluster name.

    Delegates to import_common.find_sources, which canonicalizes the
    cluster-prefixed slug format shared by every import path.
    """
    return _find_sources_common(sources_dir, cluster)


def find_entries(entries_dir: Path) -> list[dict]:
    """Find entry markdown files.

    Delegates to import_common.find_entries, which produces the same
    deterministic entry identity as every other import path.
    """
    return _find_entries_common(entries_dir)


def import_batch(client, domain_id, endpoint, key, items, batch_size=200, timeout=120):
    """Import items in batches to avoid request size limits."""
    imported = 0
    skipped = 0
    for i in range(0, len(items), batch_size):
        batch = items[i:i + batch_size]
        resp = client.post(
            f"/api/domains/{domain_id}/{endpoint}",
            json={key: batch},
            timeout=timeout,
        )
        if resp.status_code == 200:
            result = resp.json()
            imported += result.get("imported", 0)
            skipped += result.get("skipped", 0)
        else:
            print(f"    Error on batch {i}-{i+len(batch)}: {resp.status_code} {resp.text[:200]}")
    return imported, skipped


def main():
    parser = argparse.ArgumentParser(description="Import meta-expert repo into a reasons-service domain")
    parser.add_argument("repo_path", type=Path, help="Path to meta-expert repo (e.g., ~/git/redhat-expert)")
    parser.add_argument("--name", required=True, help="Domain name")
    parser.add_argument("--domain", required=True, help="Domain subject area")
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL, help="Service base URL")
    parser.add_argument("--domain-id", help="Use existing domain ID instead of creating new")
    parser.add_argument("--clusters", nargs="*", help="Import only these clusters (default: all)")
    parser.add_argument("--chunk", action="store_true", help="Trigger chunk backfill after import")
    parser.add_argument("--api-key", help="API key (or set EXPERT_API_KEY)")
    args = parser.parse_args()

    repo = args.repo_path.expanduser().resolve()
    if not repo.is_dir():
        print(f"Error: {repo} is not a directory")
        sys.exit(1)

    # Resolve auth: --api-key > EXPERT_API_KEY > Google OAuth token
    headers = {}
    api_key = args.api_key or os.environ.get("EXPERT_API_KEY")
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    elif TOKEN_PATH.is_file():
        token_data = json.loads(TOKEN_PATH.read_text())
        id_token = token_data.get("id_token")
        if id_token:
            headers["Authorization"] = f"Bearer {id_token}"
            print(f"Using Google OAuth token from {TOKEN_PATH}")

    client = httpx.Client(base_url=args.base_url, timeout=30, headers=headers)

    # 1. Create or use existing domain
    if args.domain_id:
        domain_id = args.domain_id
        resp = client.get(f"/api/domains/{domain_id}")
        if resp.status_code != 200:
            print(f"Error: domain {domain_id} not found")
            sys.exit(1)
        print(f"Using existing domain: {domain_id}")
    else:
        resp = client.post("/api/domains", json={"name": args.name, "description": args.domain})
        if resp.status_code == 200:
            domain_id = resp.json()["id"]
            print(f"Created domain: {args.name} ({domain_id})")
        else:
            print(f"Error creating domain: {resp.text}")
            sys.exit(1)

    # 2. Discover clusters
    all_clusters = discover_clusters(repo)
    clusters = args.clusters if args.clusters else all_clusters
    print(f"\nClusters: {', '.join(clusters)}")

    total_sources = 0
    total_entries = 0
    total_beliefs = 0

    # 3. Import each cluster
    for cluster in clusters:
        cluster_dir = repo / cluster
        print(f"\n{'='*60}")
        print(f"Cluster: {cluster}")
        print(f"{'='*60}")

        # Sources
        sources_dir = cluster_dir / "sources"
        if warn_missing_dir(sources_dir, f"{cluster} sources"):
            sources = find_sources(sources_dir, cluster)
            print(f"  Sources: {len(sources)} files")
            if sources:
                imported, skipped = import_batch(
                    client, domain_id, "import/sources", "sources", sources,
                )
                print(f"    Imported: {imported}, Skipped: {skipped}")
                total_sources += imported

        # Entries
        entries_dir = cluster_dir / "entries"
        if warn_missing_dir(entries_dir, f"{cluster} entries"):
            entries = find_entries(entries_dir)
            print(f"  Entries: {len(entries)} files")
            if entries:
                imported, skipped = import_batch(
                    client, domain_id, "import/entries", "entries", entries,
                )
                print(f"    Imported: {imported}, Skipped: {skipped}")
                total_entries += imported

        # Beliefs
        beliefs_path = cluster_dir / "beliefs.md"
        if beliefs_path.is_file():
            claims = parse_beliefs(beliefs_path)
            print(f"  Beliefs: {len(claims)} claims")
            if claims:
                imported, skipped = import_batch(
                    client, domain_id, "import/beliefs", "claims", claims,
                    batch_size=500, timeout=300,
                )
                print(f"    Imported: {imported}, Skipped: {skipped}")
                total_beliefs += imported
        else:
            print(f"  Beliefs: (none)")

    # 4. Top-level entries (cross-domain analysis, etc.)
    top_entries_dir = repo / "entries"
    if warn_missing_dir(top_entries_dir, "top-level entries"):
        entries = find_entries(top_entries_dir)
        if entries:
            print(f"\n{'='*60}")
            print(f"Top-level entries: {len(entries)} files")
            print(f"{'='*60}")
            imported, skipped = import_batch(
                client, domain_id, "import/entries", "entries", entries,
            )
            print(f"  Imported: {imported}, Skipped: {skipped}")
            total_entries += imported

    # 5. Top-level beliefs
    top_beliefs = repo / "beliefs.md"
    if top_beliefs.is_file():
        claims = parse_beliefs(top_beliefs)
        if claims:
            print(f"\nTop-level beliefs: {len(claims)} claims")
            imported, skipped = import_batch(
                client, domain_id, "import/beliefs", "claims", claims,
                batch_size=500, timeout=300,
            )
            print(f"  Imported: {imported}, Skipped: {skipped}")
            total_beliefs += imported
    else:
        print(f"WARNING: no beliefs.md at {top_beliefs} — beliefs were NOT imported; the domain may be incomplete.", file=sys.stderr)

    # 6. Chunk backfill
    if args.chunk:
        print(f"\nChunking sources...")
        resp = client.post(
            f"/api/domains/{domain_id}/chunk-sources",
            timeout=600,
        )
        if resp.status_code == 200:
            result = resp.json()
            print(f"  Chunked: {result['sources_chunked']} sources, {result['total_chunks']} chunks")
        else:
            print(f"  Error: {resp.status_code} {resp.text[:200]}")

    # Summary
    print(f"\n{'='*60}")
    print(f"Import complete")
    print(f"  New sources: {total_sources}")
    print(f"  New entries: {total_entries}")
    print(f"  New beliefs: {total_beliefs}")

    resp = client.get(f"/api/domains/{domain_id}")
    if resp.status_code == 200:
        p = resp.json()
        print(f"\nDomain totals: {p['name']}")
        print(f"  Sources: {p['source_count']}")
        print(f"  Entries: {p['entry_count']}")
        print(f"  Beliefs: {p['belief_count']}")


if __name__ == "__main__":
    main()
