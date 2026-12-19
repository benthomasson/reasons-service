#!/usr/bin/env python3
"""Import sources, entries, and summaries from a file-based expert repo into reasons-service.

For beliefs, use scripts/upload_reasons_db.sh which does bulk upsert (much faster).

Slug generation and frontmatter parsing come from scripts/import_common.py so
this script and scripts/import_meta_expert.py produce identical identities for
the same file.

Usage:
    python scripts/import_expert.py ~/git/aap-expert --name aap-expert --domain "Ansible Automation Platform 2.6"
    python scripts/import_expert.py ~/git/code-expert --name code-expert --domain "Code Analysis"
"""

import argparse
import os
import sys
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent))
from import_common import find_entries, find_sources, warn_missing_dir

DEFAULT_BASE_URL = "http://localhost:8000"


def find_summaries(summaries_dir: Path) -> list[dict]:
    """Find all summary markdown files and parse them.

    Summaries share the entry format (id/topic/title/content/path), so they
    reuse the shared parser.
    """
    return find_entries(summaries_dir)


def main():
    parser = argparse.ArgumentParser(description="Import expert repo into a reasons-service domain")
    parser.add_argument("repo_path", type=Path, help="Path to expert repo (e.g., ~/git/aap-expert)")
    parser.add_argument("--name", required=True, help="Domain name")
    parser.add_argument("--domain", required=True, help="Domain subject area")
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL, help="Service base URL")
    parser.add_argument("--api-key", default=os.environ.get("REASONS_SERVICE_API_KEY", os.environ.get("EXPERT_SERVICE_API_KEY", "")), help="API key for authentication")
    parser.add_argument("--domain-id", help="Use existing domain ID instead of creating new")
    args = parser.parse_args()

    repo = args.repo_path.expanduser().resolve()
    if not repo.is_dir():
        print(f"Error: {repo} is not a directory")
        sys.exit(1)

    headers = {}
    if args.api_key:
        headers["Authorization"] = f"Bearer {args.api_key}"

    client = httpx.Client(base_url=args.base_url, headers=headers, timeout=30)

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

    # 2. Import sources
    sources_dir = repo / "sources"
    if warn_missing_dir(sources_dir, "sources"):
        sources = find_sources(sources_dir)
        print(f"\nImporting {len(sources)} sources...")

        resp = client.post(
            f"/api/domains/{domain_id}/import/sources",
            json={"sources": sources},
            timeout=60,
        )
        if resp.status_code == 200:
            result = resp.json()
            print(f"  Imported: {result.get('imported', 0)}, Skipped: {result.get('skipped', 0)}")
        else:
            print(f"  Error: {resp.status_code} {resp.text}")

    # 3. Import entries
    entries_dir = repo / "entries"
    if warn_missing_dir(entries_dir, "entries"):
        entries = find_entries(entries_dir)
        print(f"\nImporting {len(entries)} entries...")

        resp = client.post(
            f"/api/domains/{domain_id}/import/entries",
            json={"entries": entries},
            timeout=60,
        )
        if resp.status_code == 200:
            result = resp.json()
            print(f"  Imported: {result.get('imported', 0)}, Skipped: {result.get('skipped', 0)}")
        else:
            print(f"  Error: {resp.status_code} {resp.text}")

    # 4. Import summaries
    summaries_dir = repo / "summaries"
    if warn_missing_dir(summaries_dir, "summaries"):
        summaries = find_summaries(summaries_dir)
        print(f"\nImporting {len(summaries)} summaries...")

        resp = client.post(
            f"/api/domains/{domain_id}/import/summaries",
            json={"summaries": summaries},
            timeout=60,
        )
        if resp.status_code == 200:
            result = resp.json()
            print(f"  Imported: {result.get('imported', 0)}, Skipped: {result.get('skipped', 0)}, Linked: {result.get('linked', 0)}")
        else:
            print(f"  Error: {resp.status_code} {resp.text}")

    # Summary
    resp = client.get(f"/api/domains/{domain_id}")
    if resp.status_code == 200:
        p = resp.json()
        print(f"\nDomain: {p['name']}")
        print(f"  Sources: {p['source_count']}")
        print(f"  Entries: {p['entry_count']}")
        print(f"  Summaries: {p.get('summary_count', 'N/A')}")
        print(f"  Beliefs: {p['belief_count']}")


if __name__ == "__main__":
    main()
