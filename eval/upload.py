"""Persist evaluation results to a running reasons-service instance.

Replaces local-file-only persistence: results can be uploaded to the
service (POST /api/domains/<domain-id>/assessments) where they are stored
as an Assessment row alongside the domain's other quality measurements.
"""

import os

import httpx


def _headers() -> dict:
    """Auth headers — static API key or bearer token from the environment."""
    token = os.environ.get("REASONS_SERVICE_API_KEY", "")
    if not token:
        token = os.environ.get("EXPERT_SERVICE_API_KEY", "")
    return {"Authorization": f"Bearer {token}"} if token else {}


async def upload_results(upload_url: str, results: dict) -> str:
    """POST eval results to the service. Returns the stored assessment id.

    ``upload_url`` is the full endpoint URL, e.g.
    ``http://localhost:8000/api/domains/<domain-id>/assessments``.
    """
    payload = {
        "assessment_type": "eval",
        "input_data": {
            "systems": results["metadata"].get("systems", []),
            "question_count": results["metadata"].get("question_count"),
            "started_at": results["metadata"].get("started_at"),
            "completed_at": results["metadata"].get("completed_at"),
        },
        "results": results,
    }
    async with httpx.AsyncClient(timeout=120.0, headers=_headers()) as client:
        resp = await client.post(upload_url, json=payload)
        resp.raise_for_status()
        body = resp.json()
    return body.get("id", "")
