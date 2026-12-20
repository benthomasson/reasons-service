"""Tests for build identity resolution and eval measurement capability.

Covers issue #167:
- ``_resolve_git_hash`` falls back to the ``GIT_SHA`` env var so a deployed
  image (which has no ``.git`` directory) still reports a build identity.
- ``/api/version`` exposes that build metadata.
- The eval harness can persist results to a running service instead of only
  writing local JSON (POST/GET ``/api/domains/{id}/assessments``).
- The LLM judge falls back to the service's own LLM when the Claude Code CLI
  binary is not installed.
"""

import asyncio
import os
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

import pytest

import reasons_service
from reasons_service import _resolve_git_hash

TEST_DOMAIN_ID = UUID("00000000-0000-0000-0000-0000000000aa")


def _run(coro):
    """Run a coroutine on a fresh event loop (no pytest-asyncio needed)."""
    return asyncio.new_event_loop().run_until_complete(coro)


# --- _resolve_git_hash ---


class TestResolveGitHash:
    def test_prefers_build_time_value(self):
        with patch.object(reasons_service, "__git_hash__", "abc1234"):
            assert _resolve_git_hash() == "abc1234"

    def test_env_var_fallback(self):
        """A deployed image injects GIT_SHA; no .git directory is present."""
        with patch.object(reasons_service, "__git_hash__", ""), \
             patch.dict(os.environ, {"GIT_SHA": "deadbeef"}):
            assert _resolve_git_hash() == "deadbeef"

    def test_blank_env_var_is_ignored(self):
        with patch.object(reasons_service, "__git_hash__", ""), \
             patch.dict(os.environ, {"GIT_SHA": "   "}), \
             patch("subprocess.check_output", return_value="local123\n"):
            assert _resolve_git_hash() == "local123"

    def test_git_subprocess_fallback(self):
        env = {k: v for k, v in os.environ.items() if k != "GIT_SHA"}
        with patch.object(reasons_service, "__git_hash__", ""), \
             patch.dict(os.environ, env, clear=True), \
             patch("subprocess.check_output", return_value="local123\n"):
            assert _resolve_git_hash() == "local123"

    def test_returns_unknown_when_nothing_available(self):
        env = {k: v for k, v in os.environ.items() if k != "GIT_SHA"}
        with patch.object(reasons_service, "__git_hash__", ""), \
             patch.dict(os.environ, env, clear=True), \
             patch("subprocess.check_output", side_effect=OSError("no git")):
            assert _resolve_git_hash() == "unknown"


# --- Full-app fixtures (one TestClient: the MCP session manager only runs once) ---


@pytest.fixture
def app_client(tmp_path):
    """Full app on a file-backed SQLite DB (dev-mode auth: anonymous admin).

    The connection module's ``async_session`` is patched so all endpoints and
    the lifespan share one schema-bearing engine, independent of whatever
    DATABASE_URL other tests imported the modules with.
    """
    os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite://")
    os.environ.setdefault("DATABASE_URL_SYNC", "sqlite://")
    os.environ.pop("GOOGLE_CLIENT_ID", None)

    import reasons_service.db.connection as db_conn
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
    from fastapi.testclient import TestClient

    from reasons_service.app import app
    from reasons_service.db.models import Base, Domain

    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path}/test.db",
        connect_args={"check_same_thread": False},
    )

    async def create_tables():
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

    async def seed():
        async with factory() as session:
            existing = await session.execute(
                Domain.__table__.select().where(Domain.id == TEST_DOMAIN_ID)
            )
            if not existing.first():
                session.add(Domain(id=TEST_DOMAIN_ID, name="eval-test", description="d"))
                await session.commit()

    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    _run(create_tables())
    with patch.object(db_conn, "async_session", factory):
        _run(seed())
        with TestClient(app) as client:  # lifespan: init_db + MCP session
            yield client


class TestVersionEndpoint:
    def test_version_reports_build_metadata(self, app_client):
        resp = app_client.get("/api/version")
        assert resp.status_code == 200
        body = resp.json()
        assert body["git_hash"]
        assert body["build_metadata"]["git_sha"] == body["git_hash"]

    def test_version_reports_image_build_source(self, app_client):
        with patch.dict(os.environ, {"GIT_SHA": "c0ffee"}):
            resp = app_client.get("/api/version")
        body = resp.json()
        assert body["git_hash"] == "c0ffee"
        assert body["build_metadata"]["image_revision"] == "c0ffee"
        assert body["build_metadata"]["build_source"] == "image"

    def test_version_reports_source_build_origin(self, app_client):
        env = {k: v for k, v in os.environ.items() if k != "GIT_SHA"}
        with patch.dict(os.environ, env, clear=True):
            resp = app_client.get("/api/version")
        body = resp.json()
        assert body["build_metadata"]["build_source"] == "source"
        assert body["build_metadata"]["image_revision"] == ""


class TestAssessmentsEndpoint:
    def test_persists_eval_results(self, app_client):
        """Eval results posted by the harness are stored, not just local JSON."""
        payload = {
            "assessment_type": "eval",
            "input_data": {
                "systems": ["expert-service-gemini"],
                "question_count": 2,
            },
            "results": {
                "metadata": {"question_count": 2},
                "systems": {"expert-service-gemini": {"summary": {"mc_correct": 2}}},
            },
            "score": {"mc_accuracy": 1.0},
        }
        resp = app_client.post(
            f"/api/domains/{TEST_DOMAIN_ID}/assessments", json=payload
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["assessment_type"] == "eval"
        assert body["id"]

        listing = app_client.get(f"/api/domains/{TEST_DOMAIN_ID}/assessments")
        assert listing.status_code == 200
        data = listing.json()
        assert data["total"] == 1
        assert data["items"][0]["score"] == {"mc_accuracy": 1.0}
        assert data["items"][0]["assessment_type"] == "eval"

    def test_rejects_unknown_assessment_type(self, app_client):
        resp = app_client.post(
            f"/api/domains/{TEST_DOMAIN_ID}/assessments",
            json={"assessment_type": "bogus", "results": {}},
        )
        assert resp.status_code == 400

    def test_404_for_missing_domain(self, app_client):
        resp = app_client.post(
            f"/api/domains/{uuid4()}/assessments",
            json={"assessment_type": "eval", "results": {}},
        )
        assert resp.status_code == 404

    def test_lists_assessments_with_type_filter(self, app_client):
        for score in ({"mc_accuracy": 0.5}, {"mc_accuracy": 0.75}):
            resp = app_client.post(
                f"/api/domains/{TEST_DOMAIN_ID}/assessments",
                json={
                    "assessment_type": "eval",
                    "results": {"metadata": {"question_count": 1}},
                    "score": score,
                },
            )
            assert resp.status_code == 200

        listing = app_client.get(
            f"/api/domains/{TEST_DOMAIN_ID}/assessments",
            params={"assessment_type": "eval"},
        )
        assert listing.json()["total"] >= 2
        other = app_client.get(
            f"/api/domains/{TEST_DOMAIN_ID}/assessments",
            params={"assessment_type": "exam"},
        )
        assert other.json()["total"] == 0


# --- Eval judge fallback ---


def _question():
    return {
        "id": "q1",
        "text": "What is X?",
        "rubric": {
            "max_score": 5,
            "correctness": "c",
            "completeness": "k",
            "key_facts": ["f1"],
        },
    }


_JUDGE_TEXT = (
    "CORRECTNESS: 4/5 — accurate\n"
    "COMPLETENESS: 3/5 — missed a fact\n"
    "CITATION_QUALITY: 2/3 — cites one source"
)


class TestJudgeFallback:
    def test_judge_uses_service_llm_when_cli_missing(self):
        """No `claude` binary -> fall back to the service's own LLM provider."""
        from eval.scoring import judge_open_ended

        fake_response = MagicMock()
        fake_response.text.return_value = _JUDGE_TEXT
        mock_model = MagicMock()
        mock_model.ainvoke = AsyncMock(return_value=fake_response)

        async def cli_missing(prompt):
            raise FileNotFoundError("claude not installed")

        with patch("eval.scoring._judge_with_cli", side_effect=cli_missing), \
             patch("reasons_service.llm.provider.get_chat_model", return_value=mock_model):
            score = _run(judge_open_ended(_question(), "some answer"))

        assert (score.correctness, score.completeness, score.citation_quality) == (4, 3, 2)
        mock_model.ainvoke.assert_awaited_once()

    def test_judge_prefers_cli_when_available(self):
        from eval.scoring import judge_open_ended

        async def cli_ok(prompt):
            return _JUDGE_TEXT

        service_llm = MagicMock()
        service_llm.ainvoke = AsyncMock()

        with patch("eval.scoring._judge_with_cli", side_effect=cli_ok), \
             patch("reasons_service.llm.provider.get_chat_model", return_value=service_llm):
            score = _run(judge_open_ended(_question(), "some answer"))

        assert score.correctness == 4
        service_llm.ainvoke.assert_not_awaited()

    def test_cli_timeout_falls_back_to_service_llm(self):
        from eval.scoring import judge_open_ended

        fake_response = MagicMock()
        fake_response.text.return_value = _JUDGE_TEXT
        mock_model = MagicMock()
        mock_model.ainvoke = AsyncMock(return_value=fake_response)

        async def cli_timeout(prompt):
            raise asyncio.TimeoutError()

        with patch("eval.scoring._judge_with_cli", side_effect=cli_timeout), \
             patch("reasons_service.llm.provider.get_chat_model", return_value=mock_model):
            score = _run(judge_open_ended(_question(), "some answer"))

        assert score.correctness == 4
        mock_model.ainvoke.assert_awaited_once()


# --- Eval runner driver availability ---


class TestDriverAvailability:
    def test_claude_code_driver_unavailable_without_binary(self):
        from eval.runner import _driver_available
        from eval.systems import ClaudeCodeDriver

        with patch("shutil.which", return_value=None):
            assert _driver_available("claude-code", ClaudeCodeDriver(cwd=".")) is False

        with patch("shutil.which", return_value="/usr/bin/claude"):
            assert _driver_available("claude-code", ClaudeCodeDriver(cwd=".")) is True

    def test_service_drivers_are_always_available(self):
        from eval.runner import _driver_available
        from eval.systems import ExpertServiceDriver

        driver = ExpertServiceDriver(
            "http://localhost:8000", str(uuid4()), "gemini-2.5-pro"
        )
        assert _driver_available("expert-service-gemini", driver) is True


# --- Upload helper ---


def _fake_httpx(captured):
    class FakeResponse:
        def raise_for_status(self):
            pass

        def json(self):
            return {"id": "assessment-123"}

    class FakeClient:
        def __init__(self, *args, **kwargs):
            captured["headers"] = kwargs.get("headers")

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def post(self, url, json=None):
            captured["url"] = url
            captured["json"] = json
            return FakeResponse()

    return FakeClient


class TestUploadResults:
    def test_upload_posts_payload_with_auth(self):
        from eval import upload

        captured = {}
        results = {
            "metadata": {
                "systems": ["expert-service-gemini"],
                "question_count": 1,
                "started_at": "2026-01-01T00:00:00+00:00",
                "completed_at": "2026-01-01T00:01:00+00:00",
            },
            "systems": {"expert-service-gemini": {"summary": {"mc_correct": 1}}},
        }

        with patch.object(upload.httpx, "AsyncClient", _fake_httpx(captured)), \
             patch.dict(os.environ, {"REASONS_SERVICE_API_KEY": "key-1"}):
            assessment_id = _run(
                upload.upload_results(
                    "http://svc/api/domains/d1/assessments", results
                )
            )

        assert assessment_id == "assessment-123"
        assert captured["url"] == "http://svc/api/domains/d1/assessments"
        assert captured["headers"] == {"Authorization": "Bearer key-1"}
        assert captured["json"]["assessment_type"] == "eval"
        assert captured["json"]["results"] == results

    def test_upload_without_api_key_sends_no_auth_header(self):
        from eval import upload

        captured = {}
        env = {
            k: v for k, v in os.environ.items()
            if k not in ("REASONS_SERVICE_API_KEY", "EXPERT_SERVICE_API_KEY")
        }
        with patch.object(upload.httpx, "AsyncClient", _fake_httpx(captured)), \
             patch.dict(os.environ, env, clear=True):
            _run(upload.upload_results("http://svc/api/domains/d1/assessments", {}))

        assert captured["headers"] == {}
