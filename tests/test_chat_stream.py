"""Tests for the chat page SSE client recovery behavior (issue #108).

The chat UI lives in reasons_service/templates/chat.html and runs entirely in
the browser, so these tests assert on the served HTML:

1. The /api/chat fetch is wired to an AbortController signal (a hung stream
   can be aborted instead of blocking the UI forever).
2. A watchdog timeout arms before the request and re-arms on every received
   chunk, so a silent hang eventually aborts and re-enables the input.
3. The SSE event dispatch chain has a terminal else branch, so unrecognized
   event types are surfaced rather than silently dropped.
4. The reader read loop has its own catch handler, so a mid-stream failure
   resets the "sending" state instead of leaving the UI stuck.
5. The inline script is syntactically valid JavaScript.
"""

import os
import re
import subprocess
import sys
import tempfile
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient

from reasons_service.rbac import Role, UserInfo

TEMPLATE_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "reasons_service", "templates", "chat.html",
)


@pytest.fixture
def chat_page_client():
    os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite://")
    os.environ.setdefault("DATABASE_URL_SYNC", "sqlite://")
    from reasons_service.app import app
    from reasons_service.auth import verify_auth_web
    from reasons_service.db.connection import get_session

    app.dependency_overrides[verify_auth_web] = lambda: UserInfo(
        identity="tester@example.com", role=Role.READER
    )
    mock_session = AsyncMock()
    mock_session.execute.return_value = MagicMock()
    app.dependency_overrides[get_session] = lambda: mock_session

    yield TestClient(app)

    app.dependency_overrides.pop(verify_auth_web, None)
    app.dependency_overrides.pop(get_session, None)


@pytest.fixture(scope="module")
def template_src():
    with open(TEMPLATE_PATH) as f:
        return f.read()


@pytest.fixture(scope="module")
def inline_script(template_src):
    """The JS block served with the /chat page, with Jinja excluded."""
    m = re.search(r"<script>\n?(.*?)</script>", template_src, re.S)
    assert m, "chat.html must contain an inline <script> block"
    js = m.group(1)
    assert "{{" not in js, "Jinja expressions must not appear inside the JS block"
    assert "{%" not in js, "Jinja statements must not appear inside the JS block"
    return js


class TestChatPageServesTemplate:
    def test_chat_page_returns_html(self, chat_page_client, template_src):
        resp = chat_page_client.get("/chat")
        assert resp.status_code == 200
        assert "text/html" in resp.headers["content-type"]
        # The rendered page carries the same script as the template.
        assert "AbortController" in resp.text
        assert "STREAM_TIMEOUT_MS" in resp.text


class TestAbortControllerOnFetch:
    """The fetch must be abortable so a hung stream cannot block the UI."""

    def test_fetch_uses_abort_signal(self, inline_script):
        assert re.search(r"signal:\s*streamController\.signal", inline_script), (
            "the /api/chat fetch must pass an AbortController signal"
        )

    def test_controller_created_before_fetch(self, inline_script):
        created = inline_script.index("new AbortController()")
        fetched = inline_script.index("fetch('/api/chat'")
        assert created < fetched, "controller must exist before fetch() is called"

    def test_done_event_aborts_stream(self, inline_script):
        done_branch = inline_script[inline_script.index("event.type === 'done'"):]
        assert re.search(r"streamController\.abort\(\)", done_branch), (
            "the done handler should abort the controller so the connection is released"
        )

    def test_no_aborts_without_controller(self, inline_script):
        """Every abort() call must be guarded — an aborted null controller would throw."""
        for m in re.finditer(r"(\S[^\n]*)streamController\.abort\(\)", inline_script):
            line = m.group(1)
            assert "if (streamController)" in line, f"unguarded abort: {line.strip()}"


class TestStreamWatchdogTimeout:
    """A silent hang must abort the request and re-enable the input."""

    def test_timeout_constant_defined(self, inline_script):
        m = re.search(r"var\s+STREAM_TIMEOUT_MS\s*=\s*(\d+)", inline_script)
        assert m, "a timeout constant must be declared"
        assert int(m.group(1)) > 0

    def test_timer_armed_before_request(self, inline_script):
        armed = inline_script.index("armStreamTimer();")
        fetched = inline_script.index("fetch('/api/chat'")
        assert armed < fetched, "the watchdog must run while waiting for the first chunk"

    def test_timer_rearmed_on_each_chunk(self, inline_script):
        m = re.search(
            r"reader\.read\(\)\.then\(function\(result\) \{\s*\n\s*// Any received chunk[^\n]*\n\s*armStreamTimer\(\);",
            inline_script,
        )
        assert m, "each received chunk must restart the watchdog"

    def test_timeout_aborts_and_reports(self, inline_script):
        m = re.search(r"streamTimer = setTimeout\(function\(\) \{(.*?)\}, STREAM_TIMEOUT_MS\);", inline_script, re.S)
        assert m, "watchdog must be armed with setTimeout against STREAM_TIMEOUT_MS"
        body = m.group(1)
        assert "streamController.abort()" in body, "watchdog must abort the request"
        assert "streamError(" in body, "watchdog must surface an error to the user"

    def test_finalize_clears_timer(self, inline_script):
        m = re.search(r"function finalize\(warnPartial\) \{(.*?)\n    \}", inline_script, re.S)
        assert m, "a finalize routine must exist"
        assert "clearStreamTimer()" in m.group(1), "finalize must clear the watchdog"

    def test_timeout_error_resets_sending_state(self, inline_script):
        m = re.search(r"function streamError\(message\) \{(.*?)\n  \}", inline_script, re.S)
        assert m, "a streamError routine must exist"
        body = m.group(1)
        assert "resetSendState()" in body, "errors must re-enable the send button"

    def test_reset_send_state_reenables_input(self, inline_script):
        m = re.search(r"function resetSendState\(\) \{(.*?)\n  \}", inline_script, re.S)
        assert m
        body = m.group(1)
        assert "sending = false" in body
        assert "chatSend.disabled = false" in body


class TestSSEDefaultBranch:
    """Unrecognized event types must be surfaced, not silently dropped."""

    def test_terminal_else_exists(self, inline_script):
        m = re.search(r"else if \(event\.type === 'done'\) \{.*?\n(\s*)\} else \{", inline_script, re.S)
        assert m, "the event dispatch chain must end in a terminal else clause"

    def test_default_branch_warns_and_displays(self, inline_script):
        m = re.search(r"else if \(event\.type === 'done'\) \{.*?\} else \{(.*?)\n(\s*)\}\s*$", inline_script, re.S | re.M)
        assert m, "terminal else branch missing"
        body = m.group(1)
        assert "console.warn" in body, "unrecognized events must be logged"
        assert "Unrecognized event" in body, "unrecognized events must be visible in the UI"

    def test_unparseable_line_warns(self, inline_script):
        m = re.search(r"catch\(e\) \{(.*?)\}", inline_script, re.S)
        assert m
        assert "console.warn" in m.group(1), "unparseable SSE lines must not be swallowed silently"

    def test_premature_close_warns_partial(self, inline_script):
        assert "unexpectedly before completing" in inline_script, (
            "a stream that ends without a done event must warn that the answer may be partial"
        )


class TestReaderErrorHandling:
    """A mid-stream failure must reset state rather than strand the UI."""

    def test_reader_read_has_catch(self, inline_script):
        m = re.search(r"reader\.read\(\)\.then\(function\(result\) \{.*?\}\)\.catch\(function\(err\) \{", inline_script, re.S)
        assert m, "reader.read() must have its own .catch handler"

    def test_reader_catch_resets_state(self, inline_script):
        m = re.search(r"reader\.read\(\)\.then\(function\(result\) \{.*?\}\)\.catch\(function\(err\) \{(.*?)\}\);", inline_script, re.S)
        assert m
        body = m.group(1)
        assert "AbortError" in body, "abort-initiated rejections must be tolerated"
        assert "streamError(" in body, "mid-stream errors must be surfaced"

    def test_fetch_catch_handles_abort(self, inline_script):
        m = re.search(r"\}\)\.catch\(function\(err\) \{\s*\n\s*if \(err && err\.name === 'AbortError'\) \{", inline_script)
        assert m, "the fetch catch handler must tolerate AbortError"

    def test_finalize_is_idempotent(self, inline_script):
        assert re.search(r"function finalize\(warnPartial\) \{\s*\n\s*if \(finalized\) return;", inline_script), (
            "finalize must be idempotent so done-then-close cannot double-push history"
        )


class TestScriptSyntax:
    def test_inline_script_is_valid_js(self, inline_script):
        if not os.path.exists("/usr/bin/node"):
            pytest.skip("node not available")
        with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False) as f:
            f.write(inline_script)
            path = f.name
        try:
            r = subprocess.run(["/usr/bin/node", "--check", path], capture_output=True, text=True)
        finally:
            os.unlink(path)
        assert r.returncode == 0, f"node --check failed:\n{r.stderr}"

    def test_server_emits_no_unknown_event_types(self):
        """The template's handled event types must cover everything the server sends."""
        server_src = open(os.path.join(
            os.path.dirname(TEMPLATE_PATH), "..", "chat.py"
        )).read()
        emitted = set(re.findall(r"'type':\s*'([a-z_]+)'", server_src))
        handled = set(re.findall(r"event\.type === '([a-z_]+)'", open(TEMPLATE_PATH).read()))
        assert emitted <= handled, f"server event types with no client handler: {emitted - handled}"
