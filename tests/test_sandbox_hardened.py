"""Tests for hardened python_sandbox (DNS fail-closed, redirect SSRF block, pending_outcome)."""

import socket
from urllib.request import Request

import pytest

from headroom.sandbox import ToolContext, _ValidatingRedirectHandler, execute_python_tool


def test_sandbox_honors_extracted_fields_and_pending_outcome() -> None:
    tool = {
        "name": "score_lead",
        "parameters_schema": {"type": "object", "properties": {"qty": {"type": "integer"}}, "required": ["qty"]},
        "python_code": """
def run(ctx, qty):
    ctx.set_field("qty", qty)
    ctx.set_outcome("QUALIFIED_BULK", "high volume")
    return {"bulk": qty >= 100}
""",
    }
    res = execute_python_tool(tool, {"qty": 150}, ToolContext(row={"name": "A"}))
    assert res["result"] == {"bulk": True}
    assert res["extracted_fields"] == {"qty": 150}
    assert res["pending_outcome"] == {"code": "QUALIFIED_BULK", "notes": "high volume"}


def test_sandbox_blocks_imports_and_dunders() -> None:
    bad = {"name": "bad", "parameters_schema": {"type": "object"}, "python_code": "import os\ndef run(ctx): return 1"}
    with pytest.raises(ValueError, match="Import"):
        execute_python_tool(bad, {}, ToolContext())


def test_sandbox_redirect_and_gaierror_blocked(monkeypatch: pytest.MonkeyPatch) -> None:
    handler = _ValidatingRedirectHandler(resolve_dns=False)
    req = Request("https://example.com/start")
    with pytest.raises(ValueError, match="metadata|forbidden|Disallowed"):
        handler.redirect_request(req, None, 302, "Found", {}, "http://169.254.169.254/latest/meta-data/")
    with pytest.raises(ValueError, match="Local|local|forbidden|Disallowed"):
        handler.redirect_request(req, None, 302, "Found", {}, "http://127.0.0.1:8090/v1/admin/apps")

    def _boom(*_a, **_kw):
        raise socket.gaierror("fail")

    monkeypatch.setattr(socket, "getaddrinfo", _boom)
    handler_dns = _ValidatingRedirectHandler(resolve_dns=True)
    with pytest.raises(ValueError, match="Could not resolve"):
        handler_dns.redirect_request(req, None, 302, "Found", {}, "https://no-dns.example.invalid/x")
