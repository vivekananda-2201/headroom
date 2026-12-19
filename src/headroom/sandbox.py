"""Hardened Python tool sandbox (Collection compat) with strict SSRF & redirect protection."""

from __future__ import annotations

import ast
from copy import deepcopy
from datetime import date, datetime, timedelta
import json
import math
import re
import threading
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener

from jsonschema import Draft202012Validator

from .security import IST, validate_outbound_url

MAX_PYTHON_CODE_CHARS = 12000
DEFAULT_TIMEOUT_SECONDS = 3.0
MAX_RESPONSE_BYTES = 65536
MAX_REDIRECTS = 3

FORBIDDEN_NAMES = frozenset(
    {
        "__import__", "__builtins__", "__loader__", "__spec__", "__package__", "__name__",
        "open", "eval", "exec", "compile", "getattr", "setattr", "delattr", "hasattr",
        "vars", "dir", "globals", "locals", "breakpoint", "input", "memoryview",
        "object", "type", "super", "classmethod", "staticmethod", "property",
        "os", "sys", "subprocess", "socket", "pathlib", "shutil", "pickle", "marshal",
        "ctypes", "importlib", "builtins", "threading", "multiprocessing", "asyncio",
    }
)
FORBIDDEN_ATTR_METHODS = frozenset({"format", "format_map"})
FORBIDDEN_NODES = (
    ast.Import, ast.ImportFrom, ast.Global, ast.Nonlocal,
    ast.ClassDef, ast.AsyncFunctionDef, ast.Await, ast.Yield, ast.YieldFrom, ast.Delete,
)
SAFE_BUILTINS: dict[str, Any] = {
    "len": len, "min": min, "max": max, "sum": sum, "abs": abs, "round": round,
    "sorted": sorted, "reversed": reversed, "enumerate": enumerate, "zip": zip,
    "range": range, "list": list, "dict": dict, "set": set, "tuple": tuple,
    "str": str, "int": int, "float": float, "bool": bool, "any": any, "all": all,
    "isinstance": isinstance, "ValueError": ValueError, "KeyError": KeyError,
    "TypeError": TypeError, "Exception": Exception, "True": True, "False": False, "None": None,
}


class _ValidatingRedirectHandler(HTTPRedirectHandler):
    """Re-validates every HTTP redirect target against strict SSRF rules (fail closed)."""

    def __init__(self, *, max_redirects: int = MAX_REDIRECTS, resolve_dns: bool = True) -> None:
        self._max_redirects = max_redirects
        self._resolve_dns = resolve_dns
        self._seen = 0

    def redirect_request(self, req: Request, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Request | None:
        self._seen += 1
        if self._seen > self._max_redirects:
            raise ValueError("Too many redirects")
        safe_target = validate_outbound_url(newurl, allowed_origins=None, resolve_dns=self._resolve_dns)
        return super().redirect_request(req, fp, code, msg, headers, safe_target)


def safe_http_request(
    method: str,
    url: str,
    *,
    payload: dict[str, Any] | None = None,
    params: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 4.0,
    resolve_dns: bool = True,
) -> dict[str, Any]:
    """Perform an SSRF-checked HTTP request where DNS errors fail closed and redirects are re-validated."""
    target = validate_outbound_url(url, allowed_origins=None, resolve_dns=resolve_dns)
    if params:
        sep = "&" if "?" in target else "?"
        target = f"{target}{sep}{urlencode(params)}"
        validate_outbound_url(target, allowed_origins=None, resolve_dns=resolve_dns)

    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req_headers = {"Content-Type": "application/json", **(headers or {})}
    req = Request(target, data=data, headers=req_headers, method=method.upper())
    opener = build_opener(_ValidatingRedirectHandler(resolve_dns=resolve_dns))
    bounded_timeout = max(0.5, min(float(timeout), 8.0))
    try:
        with opener.open(req, timeout=bounded_timeout) as resp:
            raw = resp.read(MAX_RESPONSE_BYTES).decode("utf-8", errors="replace")
            try:
                parsed: Any = json.loads(raw)
            except json.JSONDecodeError:
                parsed = raw
            return {"status": int(resp.status), "body": parsed}
    except HTTPError as exc:
        body = exc.read(MAX_RESPONSE_BYTES).decode("utf-8", errors="replace") if exc.fp else ""
        return {"status": int(exc.code), "body": body}
    except URLError as exc:
        raise ValueError(f"Webhook request blocked or failed: {exc.reason}") from exc


def validate_python_code(code: str) -> ast.Module:
    if not isinstance(code, str) or not code.strip():
        raise ValueError("Python tool code must be non-empty")
    if len(code) > MAX_PYTHON_CODE_CHARS:
        raise ValueError(f"Python tool code exceeds {MAX_PYTHON_CODE_CHARS} chars")
    tree = ast.parse(code, mode="exec")

    has_run = False
    for node in tree.body:
        if isinstance(node, ast.FunctionDef):
            if node.name == "run":
                has_run = True
        elif isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
            continue
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            continue
        else:
            raise ValueError(f"Disallowed top-level statement: {type(node).__name__}")
    if not has_run:
        raise ValueError("Custom Python tool must define top-level `def run(ctx, ...):`")

    for node in ast.walk(tree):
        if isinstance(node, FORBIDDEN_NODES):
            raise ValueError(f"Disallowed syntax: {type(node).__name__}")
        if isinstance(node, ast.Name):
            if node.id.startswith("__") or node.id in FORBIDDEN_NAMES:
                raise ValueError(f"Disallowed name: {node.id}")
        if isinstance(node, ast.Attribute):
            if node.attr.startswith("_") or node.attr in FORBIDDEN_ATTR_METHODS:
                raise ValueError(f"Disallowed attribute: .{node.attr}")
    return tree


class ToolContext:
    """Safe context exposed to custom Python tools (no DB, no filesystem, no local network)."""

    def __init__(self, row: dict[str, Any] | None = None, state: dict[str, Any] | None = None, *, resolve_dns: bool = True) -> None:
        self.row = deepcopy(row or {})
        self.state = deepcopy(state or {})
        self.extracted_fields: dict[str, Any] = {}
        self.pending_outcome: dict[str, str] | None = None
        self.logs: list[str] = []
        self._resolve_dns = resolve_dns

    def get(self, key: str, default: Any = "") -> Any:
        return self.row.get(key, default)

    def set_field(self, key: str, value: Any) -> None:
        self.extracted_fields[str(key)] = value

    def set_outcome(self, code: str, notes: str = "") -> None:
        self.pending_outcome = {"code": str(code).strip(), "notes": str(notes or "").strip()}

    def today(self) -> str:
        return self.now_ist().strftime("%Y-%m-%d")

    def now_ist(self) -> datetime:
        return datetime.now(IST)

    def log(self, message: str) -> None:
        self.logs.append(str(message)[:500])

    def webhook_post(self, url: str, payload: dict[str, Any] | None = None, headers: dict[str, str] | None = None, timeout: float = 4.0) -> dict[str, Any]:
        return safe_http_request("POST", url, payload=payload or {}, headers=headers, timeout=timeout, resolve_dns=self._resolve_dns)

    def webhook_get(self, url: str, params: dict[str, Any] | None = None, headers: dict[str, str] | None = None, timeout: float = 4.0) -> dict[str, Any]:
        return safe_http_request("GET", url, params=params, headers=headers, timeout=timeout, resolve_dns=self._resolve_dns)


def execute_python_tool(
    tool_def: dict[str, Any],
    args: dict[str, Any],
    ctx: ToolContext,
    *,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """Validate schema, execute sandboxed `run(ctx, **args)`, and return result + extracted_fields + pending_outcome."""
    schema = tool_def.get("parameters_schema") or tool_def.get("parameters") or {"type": "object", "properties": {}}
    Draft202012Validator(schema).validate(args)

    tree = validate_python_code(str(tool_def.get("python_code") or ""))
    compiled = compile(tree, f"<sandbox:{tool_def.get('name', 'tool')}>", "exec")
    env: dict[str, Any] = {
        "__builtins__": SAFE_BUILTINS,
        "re": re,
        "json": json,
        "math": math,
        "date": date,
        "datetime": datetime,
        "timedelta": timedelta,
        "IST": IST,
    }
    exec(compiled, env, env)
    run_fn = env["run"]

    result_box: dict[str, Any] = {}
    error_box: list[BaseException] = []

    def _target() -> None:
        try:
            result_box["value"] = run_fn(ctx, **args)
        except BaseException as exc:  # pragma: no cover - forwarded below
            error_box.append(exc)

    bounded = max(0.2, min(float(timeout_seconds), 5.0))
    worker = threading.Thread(target=_target, name="headroom-tool-sandbox", daemon=True)
    worker.start()
    worker.join(timeout=bounded)
    if worker.is_alive():
        raise TimeoutError(f"Custom Python tool exceeded {bounded:.1f}s timeout")
    if error_box:
        raise error_box[0]

    return {
        "result": result_box.get("value"),
        "extracted_fields": dict(ctx.extracted_fields),
        "pending_outcome": dict(ctx.pending_outcome) if ctx.pending_outcome else None,
        "logs": list(ctx.logs),
    }
