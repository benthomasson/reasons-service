"""Fire-and-forget CDN purge for the public API cache.

Public API responses are served with `Cache-Control: public, max-age=...`
and are typically cached by a CDN (e.g. Cloudflare). Belief state changes
(retract, assert, add, modify, tag updates, imports) must invalidate that
cached content so retracted beliefs stop being served to the public.

Mirrors the audit logging pattern: mutation handlers call `fire_purge(...)`,
which schedules the purge in the background; failures are logged and never
propagate to the caller. Tasks are drained on shutdown via `drain()`.
"""

import asyncio
import logging
from uuid import UUID

from reasons_service.config import settings

logger = logging.getLogger(__name__)

_background_tasks: set[asyncio.Task] = set()

_TIMEOUT = 10.0


def purge_enabled() -> bool:
    """Whether CDN purging is configured."""
    return bool(settings.cdn_purge_url and settings.cdn_purge_token)


async def purge_cache(domain_id: UUID | None = None) -> bool:
    """Purge the CDN cache (site-wide, or scoped to a domain when supported).

    Returns True when a purge request was sent successfully, False otherwise
    (including when purging is not configured). Never raises.
    """
    if not purge_enabled():
        logger.debug("purge_cache: skipped — cdn_purge_url/token not configured")
        return False

    import json as _json
    import urllib.request

    payload = _json.dumps({"purge_everything": True}).encode()
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {settings.cdn_purge_token}",
    }
    req = urllib.request.Request(settings.cdn_purge_url, data=payload, headers=headers, method="POST")
    loop = asyncio.get_running_loop()

    def _do_purge():
        with urllib.request.urlopen(req, timeout=_TIMEOUT) as resp:
            return resp.status

    try:
        status = await asyncio.wait_for(loop.run_in_executor(None, _do_purge), timeout=_TIMEOUT)
        logger.info("purge_cache: domain=%s status=%s", domain_id, status)
        return True
    except Exception:
        logger.exception("purge_cache: failed for domain %s", domain_id)
        return False


def fire_purge(domain_id: UUID | None = None) -> None:
    """Schedule a CDN purge in the background (fire-and-forget)."""
    task = asyncio.create_task(purge_cache(domain_id))
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)


async def drain() -> None:
    if _background_tasks:
        await asyncio.gather(*_background_tasks, return_exceptions=True)
