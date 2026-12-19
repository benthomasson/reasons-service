"""Tests for untruncated tool_result SSE frames and their eval consumption.

Covers issue #105: SSE truncation prevented the eval from measuring routing
and citations. The chat stream now emits full tool results, and the eval
drivers capture them instead of relying on truncated summaries.
"""

import json

from reasons_service.rbac import Role, UserInfo

VALID_DOMAIN_ID = "00000000-0000-0000-0000-000000000001"


def _sse_frames(lines):
    """Parse `data: {json}` SSE lines into a list of event dicts."""
    events = []
    for line in lines:
        line = line.strip()
        if not line.startswith("data: "):
            continue
        events.append(json.loads(line[6:]))
    return events


def _run_stream(monkeypatch, fake_tool_result):
    """Drive _chat_stream with a fake OpenAI client and tool executor."""
    import asyncio

    import openai as openai_module

    from reasons_service import chat as chat_module

    class _Choice:
        def __init__(self, message):
            self.message = message

    class _Response:
        def __init__(self, message, usage=None):
            self.choices = [_Choice(message)]
            self.usage = usage

    class _Usage:
        prompt_tokens = 0
        completion_tokens = 0

    class _OpenAI:
        def __init__(self, api_key=None):
            pass

        class chat:
            class completions:
                @staticmethod
                def create(**kwargs):
                    messages = kwargs["messages"]
                    # First call: tool call. Second call: final answer.
                    if not any(m.get("role") == "tool" for m in messages):
                        class _TC:
                            id = "call_1"

                            class function:
                                name = "search_beliefs"
                                arguments = json.dumps({"query": "firewall"})

                        class _Msg:
                            tool_calls = [_TC]
                            content = None

                            def model_dump(self):
                                return {"role": "assistant", "tool_calls": [
                                    {"id": "call_1", "function": {
                                        "name": "search_beliefs",
                                        "arguments": json.dumps({"query": "firewall"}),
                                    }}
                                ]}

                        return _Response(_Msg, usage=_Usage())

                    class _FinalMsg:
                        tool_calls = None
                        content = "Done."

                    return _Response(_FinalMsg, usage=_Usage())

    class _Req:
        message = "test question"
        domain_id = VALID_DOMAIN_ID
        persona_id = None
        conversation_id = None
        history = None

    user = UserInfo(identity="public", role=Role.READER, visible_tags=None)

    # _chat_stream does `from openai import OpenAI` at call time, so the real
    # module attribute must be patched.
    monkeypatch.setattr(openai_module, "OpenAI", _OpenAI, raising=False)
    monkeypatch.setattr(chat_module, "_execute_tool", lambda *a, **k: fake_tool_result)
    monkeypatch.setattr(chat_module.settings, "openai_api_key", "test-key", raising=False)

    async def _collect():
        return [item async for item in
                chat_module._chat_stream(_Req(), user, None)]

    return asyncio.run(_collect())


def test_chat_stream_emits_untruncated_tool_result(monkeypatch):
    """tool_result frames carry the full result with no character cap."""
    long_result = json.dumps({"belief_context": "x" * 5000})
    lines = _run_stream(monkeypatch, None, long_result)
    events = _sse_frames(lines)

    tool_results = [e for e in events if e["type"] == "tool_result"]
    assert len(tool_results) == 1
    tr = tool_results[0]
    assert tr["name"] == "search_beliefs"
    # The full result survives: far beyond any 200-char cap.
    assert len(tr["result"]) == len(long_result)
    assert tr["result"] == long_result


def test_chat_stream_tool_result_follows_tool_call(monkeypatch):
    """Each tool_call frame is paired with a tool_result frame."""
    lines = _run_stream(monkeypatch, None, json.dumps({"results": []}))
    events = _sse_frames(lines)

    names = [e["type"] for e in events]
    assert "tool_call" in names
    assert "tool_result" in names
    assert names.index("tool_call") < names.index("tool_result")


def test_chat_stream_tool_failure_still_emits_tool_result(monkeypatch):
    """A failing tool execution still produces a tool_result frame."""
    lines = _run_stream(
        monkeypatch,
        None,
        json.dumps({"error": "Tool 'search_beliefs' failed: KeyError"}),
    )
    events = _sse_frames(lines)
    tool_results = [e for e in events if e["type"] == "tool_result"]
    assert len(tool_results) == 1
    assert "error" in tool_results[0]["result"]


# --- eval driver captures tool results ---


def _stream_response(lines):
    """Build a minimal httpx-like async streaming context from SSE lines."""
    class _Resp:
        def raise_for_status(self):
            pass

        def aiter_lines(self):
            async def _gen():
                for line in lines:
                    yield line
            return _gen()

    class _Stream:
        def __init__(self, resp):
            self._resp = resp

        async def __aenter__(self):
            return self._resp

        async def __aexit__(self, *exc):
            return False

    class _Client:
        def __init__(self, *a, **k):
            pass

        def stream(self, method, url, json=None):
            return _Stream(_Resp())

    class _AsyncClientCtx:
        def __init__(self, client):
            self._client = client

        async def __aenter__(self):
            return self._client

        async def __aexit__(self, *exc):
            return False

    return lambda *a, **k: _AsyncClientCtx(_Client())


def test_expert_service_driver_captures_untruncated_tool_results(monkeypatch):
    """ExpertServiceDriver records full tool_result payloads."""
    import asyncio

    from eval.systems import ExpertServiceDriver

    long_result = "y" * 5000
    lines = [
        "data: " + json.dumps({"type": "tool_call", "name": "search_beliefs", "args": {"query": "q"}}),
        "data: " + json.dumps({"type": "tool_result", "name": "search_beliefs", "result": long_result}),
        "data: " + json.dumps({"type": "token", "content": "answer"}),
        "data: " + json.dumps({"type": "done"}),
    ]

    monkeypatch.setattr(
        "eval.systems.httpx.AsyncClient",
        _stream_response(lines),
    )

    driver = ExpertServiceDriver("http://localhost:8000", VALID_DOMAIN_ID, "gemini-2.5-pro")
    resp = asyncio.run(driver.ask("question"))

    assert resp.tool_results == [
        {"name": "search_beliefs", "result": long_result},
    ]
    assert resp.text == "answer"
    assert resp.tool_calls == [{"name": "search_beliefs", "args": {"query": "q"}}]


def test_meta_driver_prefers_full_result_over_truncated_summary(monkeypatch):
    """MetaExpertDriver uses the full result, not the 200-char summary."""
    import asyncio

    from eval.meta_systems import MetaExpertDriver

    citation_after_200_chars = "belief: some-belief-id " + "z" * 300 + " entry: entry/abc123"
    summary = citation_after_200_chars[:200]

    lines = [
        "event: tool_call",
        "data: " + json.dumps({"name": "ask_expert", "args": {"expert_name": "aap-expert", "question": "q"}}),
        "event: tool_result",
        "data: " + json.dumps({"name": "ask_expert", "result": citation_after_200_chars, "summary": summary}),
        "event: done",
        "data: " + json.dumps({"type": "token", "content": "final"}),
    ]

    monkeypatch.setattr(
        "eval.meta_systems.httpx.AsyncClient",
        _stream_response(lines),
    )

    driver = MetaExpertDriver("http://localhost:8000", "gemini-2.5-pro")
    resp = asyncio.run(driver.ask("question"))

    assert resp.experts_consulted == ["aap-expert"]
    # Citation past char 200 of the summary is observable via the full result.
    assert "entry/abc123" in resp.expert_answer_citations
    assert resp.tool_results[0]["result"] == citation_after_200_chars
    assert resp.tool_results[0]["summary"] == summary


def test_meta_driver_falls_back_to_summary_when_no_full_result(monkeypatch):
    """Older streams that only send `summary` still work."""
    import asyncio

    from eval.meta_systems import MetaExpertDriver

    lines = [
        "event: tool_result",
        "data: " + json.dumps({"name": "ask_expert", "summary": "belief: short-belief-id"}),
        "event: done",
        "data: " + json.dumps({"type": "token", "content": "final"}),
    ]

    monkeypatch.setattr(
        "eval.meta_systems.httpx.AsyncClient",
        _stream_response(lines),
    )

    driver = MetaExpertDriver("http://localhost:8000", "gemini-2.5-pro")
    resp = asyncio.run(driver.ask("question"))

    assert "short-belief-id" in resp.expert_answer_citations
