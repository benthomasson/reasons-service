"""Tests for Dockerfile least-privilege configuration (issue #92).

The container must not run as root: the Dockerfile has to create a non-root
user and switch to it with a ``USER`` directive before the runtime ``CMD``.
"""

import re
from pathlib import Path

DOCKERFILE = Path(__file__).resolve().parent.parent / "Dockerfile"


def _final_stage_lines():
    """Return the Dockerfile lines belonging to the last (runtime) stage."""
    lines = DOCKERFILE.read_text().splitlines()
    last_from = max(
        i for i, line in enumerate(lines) if re.match(r"^\s*FROM\s", line, re.IGNORECASE)
    )
    return lines[last_from:]


def _directive(stage_lines, name):
    """Return the (line index, value) of the last `name` directive, if any."""
    pattern = re.compile(rf"^\s*{name}\s+(.+?)\s*$", re.IGNORECASE)
    matches = [
        (i, pattern.match(line).group(1))
        for i, line in enumerate(stage_lines)
        if pattern.match(line)
    ]
    return matches[-1] if matches else None


class TestDockerfileRunsAsNonRoot:

    def test_user_directive_exists_in_final_stage(self):
        assert _directive(_final_stage_lines(), "USER") is not None

    def test_user_is_not_root(self):
        user = _directive(_final_stage_lines(), "USER")
        assert user is not None
        assert user[1].lower() not in {"root", "0:0", "0"}

    def test_user_is_created_before_user_directive(self):
        stage = _final_stage_lines()
        user = _directive(stage, "USER")
        assert user is not None
        username = user[1].split(":")[0]
        creation = [
            (i, line)
            for i, line in enumerate(stage)
            if re.search(
                rf"\b(useradd|adduser|groupadd)\b.*\b{re.escape(username)}\b", line
            )
        ]
        assert creation, f"no user creation found for {username!r}"
        assert creation[0][0] < user[0], "user must be created before the USER directive"

    def test_user_directive_precedes_cmd(self):
        stage = _final_stage_lines()
        user = _directive(stage, "USER")
        cmd = _directive(stage, "CMD") or _directive(stage, "ENTRYPOINT")
        assert user is not None and cmd is not None
        assert user[0] < cmd[0], "USER must take effect before the runtime command"
