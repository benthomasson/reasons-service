"""Tests for the LLM provider factory (get_chat_model).

Focus: issue #116 — context caching must not be Gemini-only. The
`cached_content` argument must be honored by every provider that supports
an equivalent capability (Gemini server-side caches, Anthropic prompt
caching), and its absence must not silently enable caching anywhere.
"""

import pytest

from reasons_service.llm.provider import get_chat_model

CLAUDE_MODEL = "claude-sonnet-4-20250514"
GEMINI_MODEL = "gemini-2.5-pro"


# --- Claude (ChatAnthropicVertex) ------------------------------------------------


class TestClaudeContextCaching:
    """cached_content must enable Anthropic prompt caching for Claude."""

    def test_cached_content_sets_cache_control(self):
        llm = get_chat_model(CLAUDE_MODEL, cached_content="cachedContents/abc123")
        assert llm.model_kwargs.get("cache_control") == {"type": "ephemeral"}

    def test_cached_content_marks_last_message_block(self):
        """cache_control must land on a message content block, not the request top level."""
        from langchain_core.messages import HumanMessage, SystemMessage

        llm = get_chat_model(CLAUDE_MODEL, cached_content="cachedContents/abc123")
        params = llm._format_params(
            messages=[
                SystemMessage(content="You are an expert analyst."),
                HumanMessage(content="Summarize this knowledge base."),
            ],
            stop=None,
        )
        assert "cache_control" not in params, "must not leak to request top level"
        block = params["messages"][-1]["content"][-1]
        assert block["cache_control"] == {"type": "ephemeral"}

    def test_no_cached_content_leaves_model_kwargs_empty(self):
        llm = get_chat_model(CLAUDE_MODEL)
        assert "cache_control" not in llm.model_kwargs

    def test_no_cached_content_adds_no_cache_control_block(self):
        from langchain_core.messages import HumanMessage

        llm = get_chat_model(CLAUDE_MODEL)
        params = llm._format_params(
            messages=[HumanMessage(content="What is EDA?")], stop=None
        )
        assert "cache_control" not in params["messages"][-1]["content"][-1]


# --- Gemini (ChatVertexAI) -------------------------------------------------------


class TestGeminiContextCaching:
    """cached_content is the name of a server-side cache and is passed through."""

    def test_cached_content_is_forwarded(self):
        llm = get_chat_model(GEMINI_MODEL, cached_content="cachedContents/abc123")
        assert llm.cached_content == "cachedContents/abc123"

    def test_no_cached_content_stays_none(self):
        llm = get_chat_model(GEMINI_MODEL)
        assert llm.cached_content is None


# --- Ollama ----------------------------------------------------------------------


class TestOllama:
    """Ollama has no context-caching equivalent; the branch must still work."""

    def test_missing_langchain_ollama_raises_helpful_import_error(self):
        try:
            llm = get_chat_model("ollama:gemma3:27b")
            assert llm.model.startswith("gemma3")
        except ImportError as e:
            assert "reasons-service[ollama]" in str(e)

    def test_cached_content_does_not_crash_ollama_branch(self):
        """cached_content is a no-op for Ollama (no vendor equivalent)."""
        try:
            llm = get_chat_model(
                "ollama:gemma3:27b", cached_content="cachedContents/abc123"
            )
            assert llm.model.startswith("gemma3")
        except ImportError as e:
            assert "reasons-service[ollama]" in str(e)


# --- Dispatch --------------------------------------------------------------------


def test_unknown_model_raises_value_error():
    with pytest.raises(ValueError, match="Unknown model: gpt-4o"):
        get_chat_model("gpt-4o")


def test_default_model_used_when_none(monkeypatch):
    monkeypatch.setattr(
        "reasons_service.llm.provider.settings.default_model", "fake-default-model"
    )
    with pytest.raises(ValueError, match="Unknown model: fake-default-model"):
        get_chat_model()
