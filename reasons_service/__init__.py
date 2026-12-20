from importlib.metadata import version as _pkg_version
try:
    __version__ = _pkg_version("reasons-service")
except Exception:
    __version__ = 'dev'

# Git commit hash — set at build time by hatch hook, or resolved at runtime.
__git_hash__ = ""


def _resolve_git_hash() -> str:
    """Get the git commit hash, trying build-time value first, then runtime.

    Resolution order:
    1. ``__git_hash__`` — stamped into this file by the hatch build hook.
    2. ``GIT_SHA`` env var — injected as build metadata into the container image
       (see Dockerfile ``ARG GIT_SHA``), where no ``.git`` directory exists.
    3. ``git rev-parse`` — a source checkout with git available (development).
    4. ``"unknown"`` — no build identity is available.
    """
    if __git_hash__:
        return __git_hash__
    import os
    git_sha = os.environ.get("GIT_SHA", "").strip()
    if git_sha:
        return git_sha
    import subprocess
    try:
        return subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=__file__.rsplit("/", 1)[0],
            stderr=subprocess.DEVNULL,
            text=True,
        ).strip()
    except Exception:
        return "unknown"
