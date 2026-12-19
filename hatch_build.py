"""Hatch build hook — stamps git hash into reasons_service/__init__.py.

Resolution order for the stamped value:

1. ``GIT_HASH`` environment variable (used by the Docker build, where the
   ``.git`` directory is not part of the build context).
2. ``git rev-parse --short HEAD`` in the project root.
3. ``unknown`` — the placeholder is still replaced so the built artifact
   never carries an empty ``__git_hash__``.

The placeholder is matched with a regex rather than a literal string so a
renamed variable or different quoting fails loudly (the build aborts)
instead of silently shipping an empty hash.
"""

import os
import re
import subprocess

from hatchling.builders.hooks.plugin.interface import BuildHookInterface

PLACEHOLDER_RE = re.compile(r'__git_hash__\s*=\s*"([^"]*)"')


def _resolve_git_hash(root) -> str:
    env_hash = os.environ.get("GIT_HASH", "").strip()
    if env_hash:
        return env_hash
    try:
        return subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=root,
            stderr=subprocess.DEVNULL,
            text=True,
        ).strip()
    except Exception:
        return "unknown"


class CustomBuildHook(BuildHookInterface):
    def _stamp(self, build_data) -> bool:
        """Stamp the git hash into the source file. Returns True on success."""
        init_path = self.root + "/reasons_service/__init__.py"
        with open(init_path) as f:
            content = f.read()
        match = PLACEHOLDER_RE.search(content)
        if not match:
            self.app.abort(
                f"Could not find __git_hash__ placeholder in {init_path}; "
                "refusing to build without stamping the git hash."
            )
            return False
        if match.group(1):
            # A hash is already stamped (e.g. an editable rebuild) — keep it.
            return False
        stamped = PLACEHOLDER_RE.sub(f'__git_hash__ = "{_resolve_git_hash(self.root)}"', content, count=1)
        with open(init_path, "w") as f:
            f.write(stamped)
        return True

    def initialize(self, version, build_data):
        self._stamped = self._stamp(build_data)

    def reinitialize(self, version, build_data):
        # Editable installs rebuild in place. Re-stamp on each rebuild (the
        # placeholder is restored by finalize between rebuilds) so every
        # rebuild of the artifact carries the current git hash.
        self._stamped = self._stamp(build_data)

    def finalize(self, version, build_data, artifact_path):
        # Only restore the placeholder if this hook stamped it. Values that
        # were already present in the working tree must not be wiped.
        if not getattr(self, "_stamped", False):
            return
        init_path = self.root + "/reasons_service/__init__.py"
        with open(init_path) as f:
            content = f.read()
        restored = PLACEHOLDER_RE.sub('__git_hash__ = ""', content, count=1)
        if restored != content:
            with open(init_path, "w") as f:
                f.write(restored)
