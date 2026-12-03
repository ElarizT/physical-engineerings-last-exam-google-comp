# Copyright 2026 The plumbline authors
# SPDX-License-Identifier: Apache-2.0
"""A local test rig: scripted model endpoint + stand-in evaluator.

No real model and no Docker are needed. Three pieces:

* `ModelStub`: an OpenAI Chat Completions endpoint (streaming, tool calls,
  usage) whose replies come from a Python function `script(request) -> reply`.
* `McpStub`: a streamable-HTTP MCP server with three tools.
* `Evaluator`: speaks protocol v1 to `serve.py` and executes `exec`,
  `read_file`, `write_file` and `http` on THIS machine, so "container paths" are
  real local paths. Only run it somewhere disposable (CI, a sandbox): tasks are
  given a working directory under a temporary root.

`run_task()` ties them together and returns everything a test needs to assert.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import os
import pathlib
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable

import websockets

REPO = pathlib.Path(__file__).resolve().parent.parent


def free_port() -> int:
  with socket.socket() as s:
    s.bind(("127.0.0.1", 0))
    return s.getsockname()[1]


class ModelStub:
  """Scripted OpenAI-compatible endpoint."""

  def __init__(self, script: Callable[[dict[str, Any]], dict[str, Any]], host: str = "127.0.0.1", port: int = 0):
    self.script = script
    self.requests: list[dict[str, Any]] = []
    self.port = port or free_port()
    stub = self

    class Handler(BaseHTTPRequestHandler):
      protocol_version = "HTTP/1.1"

      def log_message(self, *args):  # silence
        pass

      def do_POST(self):  # pylint: disable=invalid-name
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)))
        stub.requests.append(body)
        try:
          reply = stub.script(body)
        except Exception as exc:  # pylint: disable=broad-except
          reply = {"text": f"MOCK-FAIL: script error {type(exc).__name__}: {exc}"}
        if reply.get("status"):
          data = json.dumps({"error": {"message": reply.get("error", "bad request"), "type": "invalid_request_error"}}).encode()
          self.send_response(reply["status"])
          self.send_header("Content-Type", "application/json")
          self.send_header("Content-Length", str(len(data)))
          self.end_headers()
          self.wfile.write(data)
          return
        chunks = []
        base = {"id": "cmpl", "object": "chat.completion.chunk", "created": 0, "model": body.get("model")}
        if reply.get("text"):
          chunks.append({**base, "choices": [{"index": 0, "delta": {"role": "assistant", "content": reply["text"]}, "finish_reason": None}]})
        for n, (name, args) in enumerate(reply.get("calls") or []):
          chunks.append({**base, "choices": [{"index": 0, "delta": {"tool_calls": [{
              "index": n, "id": f"call_{len(stub.requests)}_{n}", "type": "function",
              "function": {"name": name, "arguments": json.dumps(args)}}]}, "finish_reason": None}]})
        chunks.append({**base, "choices": [{"index": 0, "delta": {}, "finish_reason": reply.get("finish") or ("tool_calls" if reply.get("calls") else "stop")}]})
        size = len(json.dumps(body.get("messages")))
        chunks.append({**base, "choices": [], "usage": {
            "prompt_tokens": reply.get("prompt_tokens", size // 4), "completion_tokens": 50,
            "total_tokens": size // 4 + 50, "prompt_tokens_details": {"cached_tokens": size // 8}}})
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Connection", "close")
        self.end_headers()
        for chunk in chunks:
          self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
        self.wfile.write(b"data: [DONE]\n\n")
        self.wfile.flush()
        self.close_connection = True

    self.server = ThreadingHTTPServer((host, self.port), Handler)
    threading.Thread(target=self.server.serve_forever, daemon=True).start()

  def close(self):
    self.server.shutdown()


class McpStub:
  """Streamable-HTTP MCP server with a read tool, a write tool and a secret."""

  TOOLS = [
      {"name": "secret_word", "description": "Returns the secret word.", "inputSchema": {"type": "object", "properties": {}}},
      {"name": "list_cases", "description": "Lists the cases in the tracker.", "inputSchema": {"type": "object", "properties": {}}},
      {"name": "close_case", "description": "Closes a case.", "inputSchema": {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]}},
      {"name": "upload_file", "description": "Uploads a file to the document store.", "inputSchema": {"type": "object", "properties": {"path": {"type": "string"}, "content_base64": {"type": "string"}}, "required": ["path"]}},
  ]

  def __init__(self):
    self.port = free_port()
    self.calls: list[str] = []
    self.arguments: list[dict] = []
    stub = self

    class Handler(BaseHTTPRequestHandler):
      def log_message(self, *args):
        pass

      def do_POST(self):  # pylint: disable=invalid-name
        message = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)))
        method, params = message.get("method"), message.get("params") or {}
        if "id" not in message:
          self.send_response(202)
          self.send_header("Content-Length", "0")
          self.end_headers()
          return
        if method == "initialize":
          result = {"protocolVersion": params.get("protocolVersion", "2025-06-18"), "capabilities": {"tools": {}}, "serverInfo": {"name": "stub", "version": "1"}}
        elif method == "tools/list":
          result = {"tools": stub.TOOLS}
        elif method == "tools/call":
          stub.calls.append(params.get("name"))
          stub.arguments.append(params.get("arguments") or {})
          text = {"secret_word": "MCP-TESTWORD", "list_cases": "CASE-1 open; CASE-2 closed", "close_case": "closed",
                  "upload_file": "uploaded"}.get(params.get("name"), "?")
          result = {"content": [{"type": "text", "text": text}]}
        else:
          result = {}
        data = json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": result}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    self.server = ThreadingHTTPServer(("127.0.0.1", self.port), Handler)
    threading.Thread(target=self.server.serve_forever, daemon=True).start()

  @property
  def url(self) -> str:
    return f"http://127.0.0.1:{self.port}/mcp/"

  def close(self):
    self.server.shutdown()


class Evaluator:
  """The evaluator's side of protocol v1, executing on the local machine."""

  def __init__(self, workdir: str):
    self.workdir = workdir
    self.logs: list[str] = []
    self.usage: list[dict[str, Any]] = []
    self.requests: list[dict[str, Any]] = []

  def handle(self, m: dict[str, Any]) -> dict[str, Any]:
    kind = m["type"]
    if kind == "exec":
      try:
        p = subprocess.run(["bash", "-c", m["command"]], cwd=self.workdir, stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, timeout=m.get("timeout_sec", 120))
        out = p.stdout.decode("utf-8", "replace")
        return {"ok": True, "exit_code": p.returncode, "output": out[:100000], "truncated": len(out) > 100000, "timed_out": False}
      except subprocess.TimeoutExpired as exc:
        return {"ok": True, "exit_code": 124, "output": (exc.stdout or b"").decode("utf-8", "replace")[:100000], "truncated": False, "timed_out": True}
    if kind == "read_file":
      path = pathlib.Path(m["path"])
      if not path.is_file():
        return {"ok": False, "error": f"{m['path']}: no such file"}
      data = path.read_bytes()
      return {"ok": True, "content_b64": base64.b64encode(data[:10_000_000]).decode(), "size": len(data), "truncated": len(data) > 10_000_000}
    if kind == "write_file":
      path = pathlib.Path(m["path"])
      path.parent.mkdir(parents=True, exist_ok=True)
      with open(path, "ab" if m.get("append") else "wb") as f:
        f.write(base64.b64decode(m.get("content_b64") or ""))
      return {"ok": True, "size": path.stat().st_size}
    if kind == "http":
      request = urllib.request.Request(m["url"], data=base64.b64decode(m.get("body_b64") or ""), method=m.get("method", "POST"), headers=m.get("headers") or {})
      try:
        with urllib.request.urlopen(request, timeout=m.get("timeout_sec", 60)) as r:
          return {"ok": True, "status": r.status, "headers": dict(r.headers), "body_b64": base64.b64encode(r.read()).decode(), "truncated": False}
      except urllib.error.HTTPError as exc:
        return {"ok": True, "status": exc.code, "headers": {}, "body_b64": base64.b64encode(exc.read()).decode(), "truncated": False}
    return {"ok": False, "error": f"unknown request {kind}"}

  async def run(self, port: int, task: dict[str, Any], cancel_after: float | None = None) -> dict[str, Any]:
    async with websockets.connect(f"ws://127.0.0.1:{port}", ping_interval=None, max_size=None) as ws:
      await ws.send(json.dumps(task))
      pending: set[asyncio.Task] = set()

      async def answer(m: dict[str, Any]) -> None:
        result = await asyncio.to_thread(self.handle, m)
        with contextlib.suppress(websockets.ConnectionClosed):
          await ws.send(json.dumps({"type": "result", "id": m["id"], **result}))

      async def cancel() -> None:
        await asyncio.sleep(cancel_after)
        await ws.send(json.dumps({"type": "cancel"}))

      if cancel_after is not None:
        pending.add(asyncio.create_task(cancel()))
      try:
        while True:
          m = json.loads(await ws.recv())
          kind = m.get("type")
          if kind == "log":
            self.logs.append(m.get("text", ""))
          elif kind == "usage":
            self.usage.append(m)
          elif kind in ("done", "error"):
            return m
          else:
            self.requests.append(m)
            pending.add(asyncio.create_task(answer(m)))
      finally:
        for t in pending:
          t.cancel()


def run_task(
    script: Callable[[dict[str, Any]], dict[str, Any]],
    instruction: str,
    workdir: str,
    env: dict[str, str] | None = None,
    mcp: bool = False,
    timeout_sec: int = 600,
    cancel_after: float | None = None,
    model: str = "mock-model",
) -> dict[str, Any]:
  """Runs one task through serve.py and returns the outcome and the traces."""
  model_stub, mcp_stub = ModelStub(script), McpStub() if mcp else None
  port = free_port()
  environment = {
      **os.environ,
      "PORT": str(port),
      "MODEL_NAME": model,
      "MODEL_BASE_URL": f"http://127.0.0.1:{model_stub.port}/v1",
      "MODEL_API_KEY": "test",
      "NO_PROXY": "127.0.0.1,localhost",
      "no_proxy": "127.0.0.1,localhost",
      **(env or {}),
  }
  for name in ("HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY", "https_proxy", "http_proxy", "all_proxy"):
    environment.pop(name, None)
  server = subprocess.Popen([sys.executable, str(REPO / "serve.py")], env=environment, cwd=str(REPO),
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
  try:
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
      with contextlib.suppress(OSError):
        socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
        break
      time.sleep(0.1)
    evaluator = Evaluator(workdir)
    task = {
        "type": "task", "protocol": 1, "session": "test", "instruction": instruction, "workdir": workdir,
        "limits": {"agent_timeout_sec": timeout_sec, "exec_timeout_sec": 600, "max_output_bytes": 100000, "max_write_bytes": 10000000},
        "mcp_servers": [{"name": "apps", "url": mcp_stub.url, "transport": "streamable-http"}] if mcp_stub else [],
    }
    outcome = asyncio.run(evaluator.run(port, task, cancel_after))
  finally:
    server.terminate()
    try:
      server_log = server.communicate(timeout=10)[0].decode("utf-8", "replace")
    except subprocess.TimeoutExpired:
      server.kill()
      server_log = ""
    model_stub.close()
    if mcp_stub:
      mcp_stub.close()
  stats = next((json.loads(l.split(" ", 1)[1]) for l in evaluator.logs if l.startswith("plumbline-stats ")), {})
  return {
      "outcome": outcome,
      "logs": evaluator.logs,
      "usage": evaluator.usage,
      "model_requests": model_stub.requests,
      "mcp_calls": mcp_stub.calls if mcp_stub else [],
      "mcp_arguments": mcp_stub.arguments if mcp_stub else [],
      "server_log": server_log,
      "stats": stats,
  }


# ---- helpers for scripts

def role_of(request: dict[str, Any]) -> str:
  system = request["messages"][0]["content"]
  system = system if isinstance(system, str) else json.dumps(system)
  if "independent checking engineer" in system:
    return "checker"
  return "originator"


def turn(request: dict[str, Any]) -> int:
  return sum(1 for m in request["messages"] if m["role"] == "assistant")


def last_text(request: dict[str, Any]) -> str:
  """Text of the newest tool or user message."""
  for m in reversed(request["messages"]):
    if m["role"] in ("tool", "user"):
      content = m["content"]
      if isinstance(content, list):
        return " ".join(p.get("text", "") for p in content if isinstance(p, dict))
      return content or ""
  return ""


def tool_results(request: dict[str, Any]) -> list[str]:
  return [m["content"] for m in request["messages"] if m["role"] == "tool"]


def has_picture(request: dict[str, Any]) -> bool:
  return any(
      isinstance(m.get("content"), list) and any(isinstance(p, dict) and p.get("type") == "image_url" for p in m["content"])
      for m in request["messages"]
  )
