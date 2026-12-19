"""Tests for git-hash stamping during build (hatch_build.py) and runtime.

The production image must never ship an empty ``__git_hash__``: the Docker
build passes ``GIT_HASH`` as a build arg because ``.git`` is not part of the
build context, and the hatch build hook stamps it into the built package.
"""

import subprocess
from unittest.mock import MagicMock, patch

import pytest

import hatch_build
from reasons_service import _resolve_git_hash

INIT_TEMPLATE = '''\
from importlib.metadata import version as _pkg_version
try:
    __version__ = _pkg_version("reasons-service")
except Exception:
    __version__ = 'dev'

# Git commit hash — set at build time by hatch hook, or resolved at runtime.
__git_hash__ = ""
'''


def make_hook(root, app=None):
    """Build a CustomBuildHook without the full hatchling machinery.

    ``BuildHookInterface.root`` and ``.app`` are read-only properties on the
    parent class, so a subclass is used to inject them.
    """

    class _Hook(hatch_build.CustomBuildHook):
        def __init__(self, root, app):
            self._root = root
            self._app = app

        @property
        def root(self):
            return self._root

        @property
        def app(self):
            return self._app

    return _Hook(root, app if app is not None else MagicMock())


class TestResolveGitHash:
    def test_env_var_takes_precedence(self, monkeypatch):
        monkeypatch.setenv("GIT_HASH", "ffc902a")
        import reasons_service

        monkeypatch.setattr(reasons_service, "__git_hash__", "", raising=False)
        assert _resolve_git_hash() == "ffc902a"

    def test_build_time_value_wins_over_env(self, monkeypatch):
        monkeypatch.setenv("GIT_HASH", "fromenv")
        import reasons_service

        monkeypatch.setattr(reasons_service, "__git_hash__", "stamped", raising=False)
        assert _resolve_git_hash() == "stamped"

    def test_falls_back_to_git(self, monkeypatch):
        monkeypatch.delenv("GIT_HASH", raising=False)
        import reasons_service

        monkeypatch.setattr(reasons_service, "__git_hash__", "", raising=False)
        with patch.object(subprocess, "check_output", return_value="abc1234\n"):
            assert _resolve_git_hash() == "abc1234"


class TestBuildHookStamping:
    @pytest.fixture
    def project(self, tmp_path):
        pkg = tmp_path / "reasons_service"
        pkg.mkdir()
        (pkg / "__init__.py").write_text(INIT_TEMPLATE)
        return tmp_path

    def test_stamps_env_hash_without_git(self, project, monkeypatch):
        """Docker builds have no .git — GIT_HASH env must be enough."""
        monkeypatch.setenv("GIT_HASH", "ffc902a8")
        hook = make_hook(str(project))
        hook._stamped = False
        hook.initialize("standard", {})
        content = (project / "reasons_service" / "__init__.py").read_text()
        assert '__git_hash__ = "ffc902a8"' in content

    def test_unknown_when_no_git_and_no_env(self, project, monkeypatch):
        """Even without git, the artifact must not carry an empty hash."""
        monkeypatch.delenv("GIT_HASH", raising=False)
        hook = make_hook(str(project))
        hook._stamped = False
        hook.initialize("standard", {})
        content = (project / "reasons_service" / "__init__.py").read_text()
        assert '__git_hash__ = "unknown"' in content

    def test_finalize_restores_placeholder_after_stamp(self, project, monkeypatch):
        monkeypatch.setenv("GIT_HASH", "ffc902a8")
        hook = make_hook(str(project))
        hook._stamped = False
        hook.initialize("standard", {})
        hook.finalize("standard", {}, "artifact.whl")
        content = (project / "reasons_service" / "__init__.py").read_text()
        assert '__git_hash__ = ""' in content

    def test_reinitialize_restamps_after_finalize(self, project, monkeypatch):
        """Editable rebuild cycle: finalize restores, reinitialize stamps again."""
        monkeypatch.setenv("GIT_HASH", "ffc902a8")
        hook = make_hook(str(project))
        hook._stamped = False
        hook.initialize("standard", {})
        hook.finalize("standard", {}, "artifact.whl")
        hook.reinitialize("standard", {})
        content = (project / "reasons_service" / "__init__.py").read_text()
        assert '__git_hash__ = "ffc902a8"' in content

    def test_finalize_does_not_wipe_preexisting_hash(self, project):
        """A hash already present in the working tree must be preserved."""
        (project / "reasons_service" / "__init__.py").write_text(
            INIT_TEMPLATE.replace('__git_hash__ = ""', '__git_hash__ = "existing"')
        )
        hook = make_hook(str(project))
        hook._stamped = False
        hook.initialize("standard", {})
        hook.finalize("standard", {}, "artifact.whl")
        content = (project / "reasons_service" / "__init__.py").read_text()
        assert '__git_hash__ = "existing"' in content

    def test_missing_placeholder_aborts_build(self, project):
        (project / "reasons_service" / "__init__.py").write_text("no placeholder here\n")

        class _RecordingApp:
            def __init__(self):
                self.aborted = False

            def abort(self, *args, **kwargs):
                self.aborted = True
                raise RuntimeError("abort")

        app = _RecordingApp()
        hook = make_hook(str(project), app=app)
        with pytest.raises(RuntimeError):
            hook.initialize("standard", {})
        assert app.aborted
        assert (project / "reasons_service" / "__init__.py").read_text() == "no placeholder here\n"

    def test_placeholder_regex_tolerates_spacing(self):
        assert hatch_build.PLACEHOLDER_RE.search('__git_hash__ = ""')
        assert hatch_build.PLACEHOLDER_RE.search('__git_hash__   =  "abc"')
        assert hatch_build.PLACEHOLDER_RE.search("__git_hash__ = 'abc'") is None
        assert hatch_build.PLACEHOLDER_RE.search('__git_hash__ = "abc123"').group(1) == "abc123"

    def test_resolve_git_hash_prefers_env(self, monkeypatch):
        monkeypatch.setenv("GIT_HASH", "  env-hash  ")
        assert hatch_build._resolve_git_hash("/nonexistent") == "env-hash"

    def test_resolve_git_hash_unknown_without_git_or_env(self, monkeypatch, tmp_path):
        monkeypatch.delenv("GIT_HASH", raising=False)
        assert hatch_build._resolve_git_hash(str(tmp_path)) == "unknown"
