# Copyright 2026 The plumbline authors
# SPDX-License-Identifier: Apache-2.0
"""plumbline: an agent harness that works the way a design office does.

A licensed engineer's package is not trusted because its author is good. It is
trusted because of the process around the author: a document register before
any calculation, a list of binding requirements, an independent check by
someone who did not do the work, and a transmittal check before anything leaves
the office. plumbline builds that process around one model:

  survey      (harness, no model)   manifest + text mirror + document register
  originate   (model)               the engineer of record does the work
  gate        (harness, no model)   every file inspected as a loader would
  check       (model, new context)  blind re-derivation, then inspection
  correct     (model)               the originator answers the check comments
  transmit    (harness)             final message + what is actually on disk

Every stage is optional (`PLUMB_*` environment flags) so each can be ablated,
and every stage fails open: if a stage breaks, the run continues without it.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import pathlib
import posixpath
import re
import shlex
import sys
import time
from typing import Any

import engine
import lens
import openai
import prompts
import taskbridge

KIT = pathlib.Path(__file__).resolve().parent / "sitekit"
KIT_DIR = "/tmp/.ple-kit"
# Folders of the benchmark's own machinery in a task container (application servers and their task
# definitions): never part of a project record, never a place for deliverables.
HARNESS_DIRS = ["/app/tools", "/app/tasks"]
SCRATCH_CANDIDATES = ["/tmp/ple-work", "/var/tmp/ple-work", "/dev/shm/ple-work"]
SYSTEM_DIRS = {
    "usr", "etc", "bin", "sbin", "lib", "lib32", "lib64", "proc", "sys", "dev", "var", "opt", "run", "boot", "tmp",
}
NAME_RE = re.compile(
    r"(?<![\w/.\-])((?:/?[\w.\-]+/)*[\w][\w.\-()]*\.(?:docx|xlsx|xlsm|pdf|json|md|csv|tsv|zip|ifc|py|txt|dxf|"
    r"yaml|yml|xml|pptx|html|geojson))(?![\w])",
    re.I,
)
OFF_LIMITS = re.compile(r"(^|/)(tests?|graders?|solutions?|oracle|reference_solution)(/|$)", re.I)
# The checking engineer may call a project-system tool only when its name says it reads.
READ_VERB = {
    "get", "list", "search", "read", "find", "fetch", "query", "show", "count", "view", "describe", "lookup", "check",
}
# Words that make a tool a writer wherever they stand in its name (`find_and_replace`, `list_formatting`).
ALSO_WRITES = {
    "replace", "merge", "split", "sort", "transpose", "fill", "transform", "reorder", "duplicate", "pivot", "unpivot",
    "convert", "export", "generate", "batch", "formatting", "login", "shell",
}
READ_SQL = re.compile(r"^\s*(select|show|describe|desc|explain|with)\b", re.I)
WRITE_SQL = re.compile(
    r"\b(insert|update|delete|drop|alter|create|truncate|replace|grant|revoke|call|set|load|rename|lock|into\s+outfile)\b",
    re.I)
WRITE_VERB = re.compile(
    r"(^|_)(create|update|delete|remove|send|post|write|set|add|close|move|upload|reply|edit|patch|put|insert|"
    r"append|schedule|cancel|mark|assign|log|save|rename|copy|execute|run|exec|forward|draft|archive|restore|"
    r"submit|approve|reject|comment|attach|import|new|make|modify|change|apply|clear|reset|start|stop|book)(_|$)",
    re.I,
)

engine.SUMMARY_PROMPT = prompts.SUMMARY_PROMPT
engine.MCP_DIRECT = prompts.MCP_DIRECT
engine.MCP_CATALOG = prompts.MCP_CATALOG


def flag(name: str, default: bool = True) -> bool:
  value = os.environ.get(name)
  if value is None or value == "":
    return default
  return value.strip().lower() not in ("0", "false", "no", "off")


def number(name: str, default: float) -> float:
  try:
    return float(os.environ.get(name) or default)
  except ValueError:
    return default


class Config:
  """Feature switches and budgets, read once from the environment."""

  def __init__(self):
    bare = flag("PLUMB_BARE", False)  # ablation: the engine's plain tool loop
    self.bare = bare
    self.survey = flag("PLUMB_SURVEY", not bare)
    self.lens = flag("PLUMB_LENS", not bare)
    self.ledger = flag("PLUMB_LEDGER", not bare)
    self.gate = flag("PLUMB_GATE", not bare)
    self.checker = flag("PLUMB_CHECKER", not bare)
    self.guards = flag("PLUMB_GUARDS", not bare)
    self.playbooks = flag("PLUMB_PLAYBOOKS", not bare)
    self.max_steps = int(number("PLUMB_MAX_STEPS", 600))
    self.deliverable_step = int(number("PLUMB_DELIVERABLE_STEP", 40))
    self.review_min_steps = int(number("PLUMB_REVIEW_MIN_STEPS", 15))
    self.review_steps = int(number("PLUMB_REVIEW_STEPS", 60))
    self.review_share = number("PLUMB_REVIEW_SHARE", 0.25)
    # Soft budget in cost units (see Run.units): 0 switches it off.
    self.budget = number("PLUMB_BUDGET_UNITS", 0)


def scrub(value: Any) -> Any:
  """Makes every string safe to send as UTF-8.

  A file name the container could not decode arrives with lone surrogates; the
  model client cannot encode those, and one such name would end the run.
  Bytes that are valid UTF-8 after all become the real characters again.
  """
  if isinstance(value, str):
    try:
      value.encode("utf-8")
      return value
    except UnicodeEncodeError:
      try:
        return value.encode("utf-8", "surrogateescape").decode("utf-8", "replace")
      except UnicodeEncodeError:
        return value.encode("utf-8", "surrogatepass").decode("utf-8", "replace")
  if isinstance(value, list):
    return [scrub(v) for v in value]
  if isinstance(value, dict):
    return {scrub(k): scrub(v) for k, v in value.items()}
  return value


FILE_REFERENCE = re.compile(r"@(base64|text):(\S.*)", re.S)


async def expand_file_arguments(value: Any, read: Any) -> Any:
  """Replaces `@base64:/path` and `@text:/path` argument values with that file's content.

  Project systems take a document as a base64 string. No model can type the
  base64 of a Word file, so the model names the file and the harness, which can
  read the container, supplies the bytes.
  """
  if isinstance(value, str):
    match = FILE_REFERENCE.fullmatch(value.strip())
    if not match:
      return value
    data = await read(match.group(2).strip())
    if match.group(1) == "base64":
      return base64.b64encode(data).decode("ascii")
    return data.decode("utf-8", "replace")
  if isinstance(value, list):
    return [await expand_file_arguments(v, read) for v in value]
  if isinstance(value, dict):
    return {k: await expand_file_arguments(v, read) for k, v in value.items()}
  return value


def reads_only(tool: str, spec: dict[str, Any] | None = None, arguments: Any = None) -> bool:
  """Whether calling this project-system tool can only read.

  Gateways prefix tool names with the application (`mail_list_mails`, `tracker__getCase`), so the verb is looked
  for anywhere in the name: a reading verb must be there and no writing word may be. A tool that declares itself
  read-only is believed. A SQL tool is allowed for a single read-only statement.
  """
  hint = ((spec or {}).get("annotations") or {}).get("readOnlyHint")
  if hint is True:
    return True
  name = tool.split("__", 1)[-1]
  words = [w.lower() for w in re.findall(r"[A-Za-z][a-z]*|\d+", re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", name))]
  if "sql" in words and arguments is not None:
    statements = [v for v in (arguments.values() if isinstance(arguments, dict) else [arguments]) if isinstance(v, str)]
    return bool(statements) and all(
        READ_SQL.search(q) and not WRITE_SQL.search(q) and ";" not in q.strip().rstrip(";") for q in statements)
  if hint is False or any(w in ALSO_WRITES or WRITE_VERB.search(w) for w in words):
    return False
  return any(w in READ_VERB for w in words)


def size_text(n: int) -> str:
  if n < 1024:
    return f"{n} B"
  if n < 1024 * 1024:
    return f"{n / 1024:.0f} kB"
  return f"{n / 1024 / 1024:.1f} MB"


def expected_names(instruction: str, baseline_names: set[str]) -> list[str]:
  """File names the task text uses for files that do not exist yet.

  A request names its inputs and its outputs alike; the ones absent from the
  container at the start are, almost always, the outputs. The list is only
  ever shown to the model as a question ("these do not exist"), never enforced.
  """
  best: dict[str, str] = {}
  for match in NAME_RE.finditer(instruction):
    name = match.group(1).strip("()")
    base = posixpath.basename(name).lower()
    if not base or "*" in name or len(base) > 120:
      continue
    if re.match(r"(word|xl|ppt|docProps|_rels|customXml)/", name):
      continue  # a part inside an Office file, named to explain the format: not a file to deliver
    if base in baseline_names or any(b.endswith(base) for b in baseline_names):
      continue
    known = best.get(base)
    # the request often names a file twice, once with its full path: that spelling says where it must be
    if known is None or (name.startswith("/"), name.count("/")) > (known.startswith("/"), known.count("/")):
      best[base] = name
  return list(best.values())[:40]


def survey_roots(workdir: str, instruction: str) -> list[str]:
  roots = []
  for cand in [workdir, "/filesystem", "/app"]:
    cand = posixpath.normpath(cand or "/")
    if cand != "/" and cand not in roots:
      roots.append(cand)
  for match in re.finditer(r"(?<![\w.])/(?:[\w.\-]+/)+", instruction):
    parts = [p for p in match.group(0).split("/") if p]
    root = "/" + parts[0] if parts else ""
    if parts and parts[0] not in SYSTEM_DIRS and root not in roots and parts[0] != "home" and not OFF_LIMITS.search(root):
      roots.append(root)
  return roots[:8]


class Ledger:
  """The register of binding requirements, held by the harness.

  It outlives context compaction, feeds the independent check, and turns
  "I believe every requirement is met" into a list with a status per line.
  """

  def __init__(self):
    self.items: list[dict[str, Any]] = []

  def apply(self, add: Any, update: Any) -> str:
    lines = []
    for raw in add if isinstance(add, list) else []:
      if isinstance(raw, str):
        raw = {"requirement": raw}
      if not isinstance(raw, dict) or not str(raw.get("requirement") or "").strip():
        continue
      if len(self.items) >= 300:
        lines.append("the ledger is full (300 rows)")
        break
      item = {
          "id": f"R{len(self.items) + 1}",
          "requirement": str(raw.get("requirement"))[:400],
          "source": str(raw.get("source") or "")[:200],
          "value": str(raw.get("value") or "")[:120],
          "mandatory": raw.get("mandatory") is not False,
          "status": "open",
          "note": "",
      }
      self.items.append(item)
      lines.append(f"{item['id']} recorded")
    by_id = {i["id"].lower(): i for i in self.items}
    for raw in update if isinstance(update, list) else []:
      if not isinstance(raw, dict):
        continue
      item = by_id.get(str(raw.get("id") or "").strip().lower())
      status = str(raw.get("status") or "").strip().lower()
      if item is None:
        lines.append(f"no row {raw.get('id')!r}")
        continue
      if status not in ("verified", "failed", "open", "dropped"):
        lines.append(f"{item['id']}: status is one of verified, failed, open, dropped")
        continue
      item["status"], item["note"] = status, str(raw.get("note") or item["note"])[:300]
      lines.append(f"{item['id']} -> {status}")
    if not lines:
      return self.render() or "the ledger is empty"
    counts: dict[str, int] = {}
    for i in self.items:
      counts[i["status"]] = counts.get(i["status"], 0) + 1
    tally = ", ".join(f"{n} {s}" for s, n in sorted(counts.items()))
    return "; ".join(lines[:60]) + f"\nledger: {len(self.items)} rows ({tally})"

  def render(self, status: bool = True) -> str:
    rows = []
    for i in self.items:
      if i["status"] == "dropped" and not status:
        continue
      row = f"{i['id']} [{'mandatory' if i['mandatory'] else 'other'}] {i['requirement']}"
      if i["value"]:
        row += f" | value: {i['value']}"
      if i["source"]:
        row += f" | source: {i['source']}"
      if status:
        row += f" | {i['status']}" + (f" ({i['note']})" if i["note"] else "")
      rows.append(row)
    return "\n".join(rows)

  def unverified(self) -> list[dict[str, Any]]:
    return [i for i in self.items if i["mandatory"] and i["status"] in ("open", "failed")]


TOOL_VIEW = engine.tool(
    "view",
    "Look at a PDF page or an image file (drawing sheet, scan, chart, photo, or your own rendered output) and get"
    " the picture back. Start with the whole page; then zoom with `region`.",
    ["path"],
    path={"type": "string"},
    page={"type": "integer", "description": "1-based page of a PDF (default 1)."},
    region={
        "type": "array",
        "items": {"type": "number"},
        "description": (
            "[left, top, right, bottom] to zoom into: fractions of the page from 0 to 1, or source units"
            " (pixels for images, points for PDF pages)."
        ),
    },
    grid={"type": "boolean", "description": "Overlay gridlines labelled in source coordinates, for measuring."},
)
TOOL_LEDGER = engine.tool(
    "ledger",
    "Your register of binding requirements, kept by the harness for the whole task. `add` rows as you find"
    " requirements; `update` a row once you have actually checked it against the produced file. Call with no"
    " arguments to read the register.",
    [],
    add={
        "type": "array",
        "items": {
            "type": "object",
            "properties": {
                "requirement": {"type": "string"},
                "source": {"type": "string", "description": "Document and clause / table / sheet."},
                "value": {"type": "string", "description": "Governing value with unit, if there is one."},
                "mandatory": {"type": "boolean", "description": "False for preferences; default true."},
            },
            "required": ["requirement"],
        },
    },
    update={
        "type": "array",
        "items": {
            "type": "object",
            "properties": {
                "id": {"type": "string"},
                "status": {"type": "string", "enum": ["verified", "failed", "open", "dropped"]},
                "note": {"type": "string", "description": "How it was checked, or why it was dropped."},
            },
            "required": ["id", "status"],
        },
    },
)
TOOL_FINISH = engine.tool(
    "finish",
    "Hand in the work. The harness inspects the files you created or changed and either accepts, or returns"
    " defects to fix. `final_message` is read by the reviewers together with your files.",
    ["final_message"],
    final_message={"type": "string"},
)
TOOL_RECORD = engine.tool(
    "record_independent",
    "Record the results you derived yourself, before seeing the originator's work. Unlocks the deliverables.",
    ["results"],
    results={
        "type": "array",
        "items": {
            "type": "object",
            "properties": {
                "item": {"type": "string"},
                "value": {"type": "string", "description": "Your value with unit, or your determination."},
                "basis": {"type": "string", "description": "Governing document and clause, and the method."},
            },
            "required": ["item", "value"],
        },
    },
    requirements={
        "type": "array",
        "items": {"type": "string"},
        "description": "Mandatory requirements you expect the package to satisfy.",
    },
)
TOOL_FINDING = engine.tool(
    "report_finding",
    "Report one confirmed defect in the package.",
    ["severity", "where", "problem"],
    severity={
        "type": "string",
        "enum": ["critical", "major", "minor"],
        "description": (
            "critical: a missing/unreadable deliverable or a violated mandatory requirement; major: a wrong or"
            " missing key value, determination or requested action; minor: anything else worth correcting."
        ),
    },
    where={"type": "string", "description": "File and location (section, sheet/cell, key, row)."},
    problem={"type": "string"},
    evidence={"type": "string", "description": "Document and clause, or your computation."},
    correction={"type": "string", "description": "What the correct content is."},
)
TOOL_END = engine.tool(
    "end_review",
    "Close the check.",
    ["verdict"],
    verdict={"type": "string", "enum": ["sound", "defects"]},
    summary={"type": "string"},
)


class Run:
  """One task: shared state of the stages, and the stages that need no model."""

  def __init__(self, session: taskbridge.Session):
    self.session = session
    self.cfg = Config()
    self.total = session.time_left()
    self.started = time.monotonic()
    self.site: dict[str, Any] | None = None
    self.baseline: dict[str, dict[str, int]] = {}
    self.links: list[str] = []  # symbolic links that were part of the project at the start
    self.closed: list[str] = []  # folders the survey would not open (possible grading material)
    self.partial_since: int | None = None  # set when the survey hit its file limit
    self.findings_text = ""  # the independent check's report, kept for re-attaching after compaction
    self.roots = survey_roots(session.workdir, session.instruction)
    self.scratch = SCRATCH_CANDIDATES[0]
    self.expected: list[str] = []
    self.briefing_text = ""
    self.ledger = Ledger()
    self.usage = {"calls": 0, "input": 0, "output": 0, "cached": 0}
    self.kit_pushed = False
    self.python: str | None = None
    self.last_gate: dict[str, Any] | None = None
    self.has_deliverable = False
    self.reviewed = False
    self.stats: dict[str, Any] = {"stages": {}}
    self._blobs: dict[str, tuple[str, bytes]] = {}

  # ---- small helpers

  async def log(self, text: str) -> None:
    await self.session.log(f"[plumbline] {text}")

  def units(self) -> float:
    """Spend so far in cost units: one uncached input token.

    Cached input counts a tenth and output five times, the rough shape of every
    listed model's price sheet. Only used for the optional soft budget.
    """
    u = self.usage
    return (u["input"] - u["cached"]) + 0.1 * u["cached"] + 5.0 * u["output"]

  def elapsed_share(self) -> float:
    if not self.total:
      return 0.0
    return (time.monotonic() - self.started) / self.total

  async def sh(self, command: str, timeout: int = 120) -> dict[str, Any]:
    left = self.session.time_left()
    if left is not None:
      timeout = int(max(5, min(timeout, left - 30)))
    return await self.session.exec(command, timeout)

  async def push_kit(self) -> bool:
    """Copies the two container-side scripts into the task container."""
    if self.kit_pushed:
      return True
    for name in ("probe.py", "gate.py"):
      await self.session.write_file(f"{KIT_DIR}/{name}", (KIT / name).read_bytes())
    found = await self.sh("command -v python3 || command -v python || true", 30)
    self.python = (found.get("output") or "").strip().splitlines()[-1] if (found.get("output") or "").strip() else None
    self.kit_pushed = True
    return True

  async def kit(self, script: str, spec: dict[str, Any], timeout: int) -> dict[str, Any] | None:
    """Runs one kit script in the container and returns its JSON result."""
    await self.push_kit()
    if not self.python:
      return None
    tag = hashlib.sha1(f"{script}{time.monotonic()}".encode()).hexdigest()[:8]
    spec_path, out_path = f"{KIT_DIR}/{script}.{tag}.spec.json", f"{KIT_DIR}/{script}.{tag}.out.json"
    spec = {**spec, "out": out_path}
    await self.session.write_file(spec_path, json.dumps(spec))
    result = await self.sh(
        f"{shlex.quote(self.python)} {KIT_DIR}/{script}.py {spec_path} 2>&1 | tail -c 2000", timeout)
    try:
      data = json.loads(await self.session.read_file(out_path))
    except (taskbridge.TaskError, ValueError) as exc:
      await self.log(f"{script}: no result ({str(exc)[:120]}; {str(result.get('output'))[:300]})")
      return None
    finally:
      try:
        await self.session.exec(f"rm -f {spec_path} {out_path} {out_path}.part", 20)
      except taskbridge.TaskError:
        pass
    return data if isinstance(data, dict) and data.get("ok") else None

  # ---- stage: survey

  async def survey(self) -> None:
    t0 = time.monotonic()
    site = await self.kit(
        "probe",
        {
            "roots": self.roots,
            "excludes": HARNESS_DIRS + [KIT_DIR],
            "scratch_candidates": SCRATCH_CANDIDATES,
            "budget_sec": 100 if (self.total or 1e9) > 1200 else 20,
        },
        240,
    )
    if site is None:
      await self.sh(f"mkdir -p {self.scratch}", 20)
      return
    self.baseline = {f["p"]: {"s": f["s"], "m": f["m"]} for f in site["files"]}
    self.links = list(site.get("links") or [])
    self.closed = list(site.get("off_limits") or [])
    self.partial_since = site.get("clock_ms") if site.get("truncated") else None
    site = scrub(site)
    self.site = site
    self.scratch = site.get("scratch") or self.scratch
    names = {posixpath.basename(scrub(p)).lower() for p in self.baseline}
    self.expected = expected_names(self.session.instruction, names)
    self.stats["stages"]["survey"] = {
        "sec": round(time.monotonic() - t0, 1),
        "files": len(site["files"]),
        "mirrored": sum(1 for f in site["files"] if f.get("mirror")),
    }
    await self.log(f"survey: {len(site['files'])} files in {time.monotonic() - t0:.0f}s")

  def briefing(self, mcp: bool) -> str:
    """The document register and working notes the model starts from."""
    site, lines = self.site, []
    if site:
      have = [m for m, ok in site["modules"].items() if ok]
      lack = [m for m, ok in site["modules"].items() if not ok]
      bins = [b for b, ok in site["binaries"].items() if ok]
      lines.append(
          f"Container: python {site['python']}; importable: {', '.join(have) or 'standard library only'}."
          + (f" Not installed: {', '.join(lack)}." if lack else "")
      )
      lines.append(f"Command-line tools present: {', '.join(bins) or 'none of the usual ones'}.")
      lines.append(f"Scratch space (already created): {self.scratch}")
      files = site["files"]
      common = site.get("common") or "/"
      lines.append("")
      lines.append(
          f"Document register: {len(files)} files under {', '.join(site['roots']) or common}"
          + (" (listing truncated)" if site.get("truncated") else "")
      )
      shown, last_dir = 0, None
      for f in files:
        if shown >= 220:
          break
        directory = posixpath.dirname(f["p"])
        if directory != last_dir:
          lines.append(f"{directory}/")
          last_dir = directory
        facts = [f.get("k", "")]
        if f.get("pages"):
          facts.append(f"{f['pages']} p")
        if f.get("sheets"):
          facts.append(f"{f['sheets']} sheets")
        if f.get("dim"):
          facts.append(f["dim"])
        facts.append(size_text(f["s"]))
        row = f"  {posixpath.basename(f['p'])}  [{', '.join(x for x in facts if x)}]"
        if f.get("flags"):
          row += "  {" + ", ".join(f["flags"]) + "}"
        if f.get("scan"):
          row += "  (little text: drawn or scanned, use view)"
        elif f.get("dim"):
          row += "  (image: use view)"
        if f.get("title"):
          row += f'  "{f["title"]}"'
        if f.get("note"):
          row += f"  ({f['note']})"
        lines.append(row)
        shown += 1
      if len(files) > shown:
        lines.append(f"  ... and {len(files) - shown} more: the full register is {self.scratch}/corpus/INDEX.tsv")
      mirrored = sum(1 for f in files if f.get("mirror"))
      if mirrored:
        lines.append("")
        lines.append(
            f"Text mirror: {mirrored} documents (PDF, Word, Excel, PowerPoint, e-mail) were converted to plain"
            f" text under {self.scratch}/corpus/, same relative paths plus .txt. Search the whole record at once,"
            f" e.g. `grep -ril 'term' {self.scratch}/corpus`. The mirror is for finding things: confirm"
            " load-bearing values in the original, and with view where layout or mark-up matters."
        )
      status = {"SUPERSEDED", "CANCELLED", "DRAFT"}
      named = [f for f in files if set(f.get("flags") or []) & status]
      worded = [f for f in files if f not in named and {x.rstrip("?") for x in f.get("flags") or []} & status]
      if named:
        lines.append(
            "Status in the FILE NAME: "
            + "; ".join(f"{posixpath.basename(f['p'])} {{{', '.join(x for x in f['flags'] if x in status)}}}"
                        for f in named[:30])
            + "."
        )
      if worded:
        lines.append(
            "Status words in the OPENING LINES (marked `?` above; they may describe that document or another one,"
            " so read before deciding which governs): "
            + "; ".join(posixpath.basename(f["p"]) for f in worded[:30]) + "."
        )
    if self.expected:
      lines.append(
          "File names in the request that do not exist yet (probably what you must create): "
          + ", ".join(self.expected[:20])
      )
    if self.cfg.playbooks:
      text = self.session.instruction
      keys = [k for k, pattern in prompts.PLAYBOOK_TRIGGERS if re.search(pattern, text, re.I)]
      keys += [k for k in ("docx", "xlsx", "zip", "pdf", "script", "ifc") if k not in keys and any(
          n.lower().endswith({"script": ".py"}.get(k, "." + k)) for n in self.expected)]
      if site and any(f.get("scan") or f.get("dim") for f in site["files"]):
        keys.append("drawings")
      if mcp:
        keys.insert(0, "apps")
      if keys:
        lines.append("")
        lines.append("Working notes for this kind of package:")
        lines += [f"- {prompts.PLAYBOOKS[k]}" for k in dict.fromkeys(keys)]
    return "\n".join(lines)

  # ---- stage: gate

  async def gate(self, quick: bool = False) -> dict[str, Any] | None:
    if not self.cfg.gate or self.site is None:
      return None
    t0 = time.monotonic()
    try:
      result = await self.kit(
          "gate",
          {
              "roots": self.roots,
              "excludes": HARNESS_DIRS + [KIT_DIR, self.scratch] + self.closed,
              "baseline": self.baseline,
              "links": self.links,
              "partial_since_ms": self.partial_since,
              "expected": self.expected,
              "quick": quick,
          },
          60 if quick else 180,
      )
    except taskbridge.TaskError as exc:
      await self.log(f"gate: {str(exc)[:200]}")
      return None
    if result is not None:
      result = scrub(result)
      self.last_gate = result
      if self.deliverable_present(result):
        self.has_deliverable = True
      stage = self.stats["stages"].setdefault("gate", {"runs": 0, "sec": 0.0})
      stage["runs"] += 1
      stage["sec"] = round(stage["sec"] + time.monotonic() - t0, 1)
    return result

  def deliverable_present(self, gate: dict[str, Any]) -> bool:
    if self.expected:
      return len(gate.get("missing") or []) < len(self.expected)
    return any(not f.get("scratchlike") for f in gate.get("files") or [])

  def gate_report(self, gate: dict[str, Any]) -> tuple[str, bool, bool]:
    """Formats the gate result. Returns (text, has_blocking, has_advice)."""
    parts, blocking, advice = [], False, False
    files = gate.get("files") or []
    if gate.get("block"):
      blocking = True
      parts.append("DEFECTS (a loader would fail or read nothing):\n" + "\n".join(f"- {b}" for b in gate["block"][:25]))
    if not files:
      advice = True
      parts.append(
          "NOTHING was created or changed in the project folders. If the request asks for any file, it does not"
          " exist where a grader would look."
      )
    if gate.get("missing"):
      advice = True
      parts.append(
          "Named in the request, but not found on disk or inside your archives: "
          + ", ".join(gate["missing"][:20])
          + ". If these are deliverables, create them under exactly these names."
      )
    if gate.get("advise"):
      advice = True
      parts.append("CHECK (possible defects):\n" + "\n".join(f"- {a}" for a in gate["advise"][:25]))
    strays = [f["p"] for f in files if f.get("scratchlike")]
    if strays:
      advice = True
      parts.append(
          "These look like working files inside project folders; delete them unless they were asked for: "
          + ", ".join(strays[:15])
      )
    if gate.get("deleted"):
      advice = True
      parts.append("Project files that existed at the start and are gone now: " + ", ".join(gate["deleted"][:10]))
    open_rows = self.ledger.unverified() if self.cfg.ledger else []
    if open_rows:
      advice = True
      parts.append(
          "Your ledger still lists mandatory requirements that are not verified. Check each against the files on"
          " disk and update it (or mark it dropped, with the reason):\n"
          + "\n".join(f"- {i['id']} [{i['status']}] {i['requirement'][:160]}" for i in open_rows[:25])
      )
    if files:
      listing = [
          f"- {f['p']} ({f['how']}, {size_text(f['s'])}{': ' + f['info'][:300] if f.get('info') else ''})"
          for f in files[:40]
      ]
      parts.append("What this run created or changed, as found on disk:\n" + "\n".join(listing))
    return "\n\n".join(parts), blocking, advice

  def transmittal(self, message: str, gate: dict[str, Any] | None) -> str:
    """Final message plus the list of what is actually on disk."""
    files = [f for f in (gate or {}).get("files") or [] if not f.get("scratchlike")]
    if not files or all(posixpath.basename(f["p"]) in message for f in files[:12]):
      return message
    listing = "\n".join(f"- {f['p']} ({size_text(f['s'])})" for f in files[:25])
    return f"{message.rstrip()}\n\nFiles delivered (as found on disk by the harness):\n{listing}"

  # ---- stage: independent check

  def review_budget(self, origin_steps: int) -> float | None:
    """Seconds the check may take, or None when it should not run."""
    if not self.cfg.checker or self.reviewed or origin_steps < self.cfg.review_min_steps:
      return None
    if self.cfg.budget and self.units() > 0.8 * self.cfg.budget:
      return None
    left = self.session.time_left()
    if left is None:
      return 3600.0
    spare = left - 900  # the corrections need time too
    if spare < 420:
      return None
    return min(spare * 0.6, max(600.0, self.cfg.review_share * (self.total or left)))

  async def review(self, origin: "Worker", final_message: str) -> str | None:
    """Runs the independent check; returns its report, or None if clean/skipped."""
    budget = self.review_budget(origin.steps)
    if budget is None:
      return None
    self.reviewed = True
    t0, before = time.monotonic(), self.signature()
    kept = await self.keep_copy()
    checker = Worker(self, "checker")
    spent = dict(self.usage)
    try:
      await checker.check(origin, final_message, budget)
    except (taskbridge.Cancelled, asyncio.CancelledError):
      raise
    except Exception as exc:  # pylint: disable=broad-except
      await self.log(f"check ended early: {type(exc).__name__}: {str(exc)[:200]}")
    self.stats["stages"]["check"] = {
        "sec": round(time.monotonic() - t0, 1),
        "steps": checker.steps,
        "unlocked": checker.unlocked,
        "findings": [f["severity"] for f in checker.findings],
        "verdict": checker.verdict,
        "input": self.usage["input"] - spent["input"],
        "output": self.usage["output"] - spent["output"],
        "cached": self.usage["cached"] - spent["cached"],
    }
    await self.log(f"check: {len(checker.findings)} finding(s), verdict {checker.verdict}")
    touched, restored = "", False
    try:
      await self.gate(quick=True)
      if before != self.signature():
        restored = await self.put_back(kept, before)
        await self.log("check: project files changed during the check; " + ("restored" if restored else "not restored"))
        touched = (
            "Note: files in the project folders changed while the check ran"
            + (" and were put back as you left them." if restored else ".")
            + " Confirm your deliverables on disk are the ones you intend before you finish."
        )
    except taskbridge.TaskError:
      pass
    if not checker.findings:
      return None if restored else (touched or None)
    order = {"critical": 0, "major": 1, "minor": 2}
    rows = []
    for n, f in enumerate(sorted(checker.findings, key=lambda f: order.get(f["severity"], 3)), 1):
      row = f"{n}. [{f['severity']}] {f['where']}: {f['problem']}"
      if f.get("evidence"):
        row += f"\n   Evidence: {f['evidence']}"
      if f.get("correction"):
        row += f"\n   Correction proposed: {f['correction']}"
      rows.append(row)
    if checker.independent:
      rows.append(
          "The reviewer's own results, derived before opening your files:\n"
          + "\n".join(
              f"   - {r.get('item')}: {r.get('value')}" + (f" ({r.get('basis')})" if r.get("basis") else "")
              for r in checker.independent[:12]
          )
      )
    if checker.summary:
      rows.append(f"Reviewer's summary: {checker.summary[:1500]}")
    if touched:
      rows.append(touched)
    self.findings_text = "\n".join(rows)
    return self.findings_text

  async def keep_copy(self) -> list[str] | None:
    """Copies what the originator made to scratch before another conversation gets a shell."""
    files = (self.last_gate or {}).get("files") or []
    # names the container could not spell in UTF-8 cannot be addressed from here: leave those alone
    paths = [f["p"] for f in files if not f.get("link") and "\ufffd" not in f["p"] and "\n" not in f["p"]]
    if not paths or len(paths) > 400 or sum(max(0, f["s"]) for f in files) > 1_000_000_000:
      return None
    store = f"{self.scratch}/.origin"
    script = f"set -e\nrm -rf {store}\nmkdir -p {store}\n" + "".join(
        f"cp -a --parents -t {store} -- {shlex.quote(path)}\n" for path in paths)
    try:
      await self.session.write_file(f"{self.scratch}/.origin.sh", script)
      result = await self.sh(f"sh {self.scratch}/.origin.sh", 120)
    except (taskbridge.TaskError, ValueError):
      return None
    return paths if result.get("exit_code") == 0 else None

  async def put_back(self, kept: list[str] | None, before: str) -> bool:
    """Restores the originator's files after a check that changed them, and removes what the check added."""
    if not kept:
      return False
    store = f"{self.scratch}/.origin"
    was = {row[0] for row in json.loads(before)}
    added = [
        f["p"] for f in (self.last_gate or {}).get("files") or []
        if f["p"] not in was and f["how"] == "new" and "\ufffd" not in f["p"] and "\n" not in f["p"]
    ]
    script = "".join(
        f"mkdir -p -- {shlex.quote(posixpath.dirname(path))} && cp -a -- {shlex.quote(store + path)}"
        f" {shlex.quote(path)}\n" for path in kept
    ) + "".join(f"rm -f -- {shlex.quote(path)}\n" for path in added[:400])
    try:
      await self.session.write_file(f"{self.scratch}/.restore.sh", script)
      await self.sh(f"sh {self.scratch}/.restore.sh", 120)
      await self.gate(quick=True)
    except (taskbridge.TaskError, ValueError):
      return False
    return self.signature() == before

  def signature(self) -> str:
    files = (self.last_gate or {}).get("files") or []
    return json.dumps(sorted((f["p"], f["s"], f.get("m", 0)) for f in files))

  # ---- file access for the lens

  async def fetch(self, path: str, page: int) -> tuple[bytes, str, int, str]:
    """Returns (bytes, name, page, note) for the lens, converting when too big."""
    stat = await self.session.exec(f"stat -c '%s %Y' {shlex.quote(path)} 2>&1", 20)
    sig = (stat.get("output") or "").strip()
    if stat.get("exit_code") != 0:
      raise taskbridge.TaskError(f"{path}: {sig[:200] or 'not found'}")
    cached = self._blobs.get(path)
    if cached and cached[0] == sig:
      return cached[1], path, page, ""
    size = int(sig.split()[0]) if sig.split() and sig.split()[0].isdigit() else 0
    if size <= 10_000_000:
      data = await self.session.read_file(path)
      if sum(len(b[1]) for b in self._blobs.values()) + len(data) > 80_000_000:
        self._blobs.clear()
      self._blobs[path] = (sig, data)
      return data, path, page, ""
    # Over the 10 MB a read returns: rasterise in the container, then view that.
    out = f"{self.scratch}/.view/{hashlib.sha1(f'{path}{page}{sig}'.encode()).hexdigest()[:12]}"
    if path.lower().endswith(".pdf"):
      command = (
          f"mkdir -p {self.scratch}/.view && pdftoppm -f {page} -l {page} -scale-to 4200 -jpeg -singlefile"
          f" {shlex.quote(path)} {out}"
      )
    else:
      command = (
          f"mkdir -p {self.scratch}/.view && {shlex.quote(self.python or 'python3')} -c "
          + shlex.quote(
              "import sys\nfrom PIL import Image\nImage.MAX_IMAGE_PIXELS=None\nim=Image.open(sys.argv[1])\n"
              "im.draft('RGB',(4200,4200))\nim.thumbnail((4200,4200))\n"
              "im.convert('RGB').save(sys.argv[2],'JPEG',quality=85)"
          )
          + f" {shlex.quote(path)} {out}.jpg"
      )
    result = await self.sh(command, 180)
    if result.get("exit_code") != 0:
      raise taskbridge.TaskError(
          f"{path} is {size_text(size)}, too large to fetch whole, and it could not be rasterised in the container"
          f" ({str(result.get('output'))[:200]}). Cut out the part you need with bash, then view that file."
      )
    data = await self.session.read_file(out + ".jpg")
    return data, out + ".jpg", 1, (
        f"(a {size_text(size)} file: page {page} was rasterised in the container at reduced resolution; give"
        " `region` as fractions)\n"
    )


class Worker(engine.Agent):
  """One model conversation: the originator, or the checking engineer."""

  def __init__(self, run: Run, role: str):
    super().__init__(run.session)
    self.run_state = run
    self.cfg = run.cfg
    self.role = role
    self.steps = 0
    self.vision = True
    self.done: str | None = None
    self.block_refusals = 0
    self.advice_refused = False
    self.text_stops = 0
    self.ended = "error"  # how the run ended: accepted, unconfirmed, time, budget, silent, error
    self.spoken = ""  # the answer the model gave in plain text just before handing in
    self.handed = ""  # the last message given to `finish`: later remarks must not replace it
    self.clean_upto = 0  # messages before this index are known to encode as UTF-8
    self.next_deliverable_check = self.cfg.deliverable_step
    self.said: set[str] = set()
    self.recent: list[str] = []
    self.outages = 0
    self.last_resort = False
    self.phase_deadline: float | None = None
    self.step_limit: int | None = None
    self.mcp_section = ""
    # checker state
    self.unlocked = False
    self.locked: set[str] = set()
    self.findings: list[dict[str, str]] = []
    self.independent: list[dict[str, Any]] = []
    self.summary = ""
    self.verdict = ""
    self.origin_final = ""
    self.origin_files: list[dict[str, Any]] = []

  # ---- engine hooks

  async def report(self, reply: engine.Reply) -> None:
    await super().report(reply)
    usage = reply.usage
    if usage is None:
      return
    total = self.run_state.usage
    total["calls"] += 1
    total["input"] += usage.prompt_tokens or 0
    total["output"] += usage.completion_tokens or 0
    total["cached"] += (
        getattr(getattr(usage, "prompt_tokens_details", None), "cached_tokens", 0) or 0
    )

  async def mcp_arguments(self, args: Any) -> Any:
    return await expand_file_arguments(args, lambda path: self.session.read_file(self.path(path)))

  async def complete(self, tool_choice: str = "auto", reserve: float | None = None, head: str | None = None):
    if reserve is None and self.phase_deadline is not None:
      left = self.session.time_left()
      if left is not None:
        phase_left = max(30.0, self.phase_deadline + 150 - time.monotonic())
        reserve = max(self.finish_margin, left - phase_left)
    if self.handed:
      head = None  # a reply cut off in mid-stream must not replace the message already handed in
    for message in self.messages[self.clean_upto:]:
      content = message.get("content")
      if isinstance(content, str):
        message["content"] = scrub(content)
      elif isinstance(content, list):
        for part in content:
          if isinstance(part, dict) and isinstance(part.get("text"), str):
            part["text"] = scrub(part["text"])
    self.clean_upto = len(self.messages)
    return await super().complete(tool_choice, reserve, head)

  async def remedy(self, error: str) -> bool:
    if await super().remedy(error):
      return True
    if self.image_messages() and re.search(
        r"image|vision|multi-?modal|modalit|content.{0,60}(string|array|list|type)", error, re.I):
      self.strip_images(keep=0)
      self.vision = False
      await self.run_state.log("the model endpoint refused images: continuing with text only")
      return True
    if self.strip_images(keep=0):
      # an unexplained 400 with pictures in the conversation: the pictures are the likeliest cause
      self.vision = False
      await self.run_state.log("a request with pictures was refused: continuing with text only")
      return True
    if not self.last_resort:
      # an unexplained 400: retry once on a compacted conversation before giving up
      self.last_resort = True
      return bool(await self.compact(force=True))
    return False

  def image_messages(self) -> list[dict[str, Any]]:
    return [
        m for m in self.messages
        if m["role"] == "user" and isinstance(m.get("content"), list)
        and any(isinstance(p, dict) and p.get("type") == "image_url" for p in m["content"])
    ]

  def strip_images(self, keep: int) -> int:
    """Replaces all but the newest `keep` pictures with a one-line stub."""
    holders = self.image_messages()
    old = holders[: len(holders) - keep] if keep else holders
    for m in old:
      text = " ".join(p.get("text", "") for p in m["content"] if isinstance(p, dict) and p.get("type") == "text")
      m["content"] = f"{text}\n[picture removed to save context; view it again if you need it]"
    return len(old)

  async def compact(self, force: bool = False) -> bool:
    stripped = self.strip_images(keep=2)
    before = self.messages
    held = self.hold_findings()
    try:
      changed = await super().compact(force)
    except openai.OpenAIError as exc:  # e.g. the notes request itself was refused
      await self.run_state.log(f"context: compaction failed ({str(exc)[:200]})")
      changed = False
    if any(message["content"] != content for message, content in held):
      for message, content in held:
        message["content"] = content
      self.prompt_tokens = self.estimate_prompt_tokens()
    self.clean_upto = 0
    if self.messages is not before and len(self.messages) > 2:
      # the turns were replaced by notes: add what the harness itself knows
      state = []
      ledger = self.run_state.ledger.render()
      if ledger and self.role == "originator":
        state.append("[harness] Your requirement ledger, as it stands:\n" + ledger)
      files = (self.run_state.last_gate or {}).get("files") or []
      if files and self.role == "originator":
        state.append(
            "[harness] Files this run had created or changed at the last inspection: "
            + ", ".join(f["p"] for f in files[:40])
        )
      report = self.run_state.findings_text
      if report and self.role == "originator" and not any(report[:200] in str(m.get("content")) for m in self.messages):
        state.append("[harness] The independent check's report, in full:\n" + report)
      if state and isinstance(self.messages[2].get("content"), str):
        self.messages[2]["content"] += "\n\n" + "\n\n".join(state)
        self.prompt_tokens = self.estimate_prompt_tokens()
    return bool(changed or stripped)

  def hold_findings(self) -> list[tuple[dict[str, Any], str]]:
    """Tool results that must survive the cut of old results: the gate's and the check's reports."""
    marks = (prompts.GATE_REFUSED[:24], prompts.REVIEW_FEEDBACK[:18])
    return [
        (m, m["content"]) for m in self.messages
        if m["role"] == "tool" and isinstance(m.get("content"), str) and m["content"].startswith(marks)
    ][-3:]

  # ---- conversation set-up

  async def start(self) -> None:
    """Builds the originator's opening messages."""
    run = self.run_state
    extra = []
    if self.cfg.lens:
      extra.append(TOOL_VIEW)
    if self.cfg.ledger:
      extra.append(TOOL_LEDGER)
    extra.append(TOOL_FINISH)
    # before connect_mcp, so that its count of offered functions includes them
    self.tools = list(engine.TOOLS) + extra
    self.mcp_section = await self.connect_mcp()
    left = self.session.time_left()
    self.finish_margin = (
        engine.FINISH_MARGIN_SEC if left is None else min(engine.FINISH_MARGIN_SEC, max(left, 0) / 4)
    )
    system = prompts.ORIGINATOR.format(
        workdir=self.session.workdir,
        mcp=self.mcp_section,
        scratch=run.scratch,
        minutes=int(left / 60) if left else "unlimited",
    )
    if not self.cfg.lens:
      system = re.sub(r"\n- view: .*?(?=\n- )", "", system, flags=re.S)
    if not self.cfg.ledger:
      system = re.sub(r"\n- ledger: .*?(?=\n- )", "", system, flags=re.S)
      system = re.sub(r"\nC\. Ledger\..*?(?=\nD\. )", "", system, flags=re.S)
    run.briefing_text = run.briefing(bool(self.mcp))
    user = self.session.instruction
    if run.briefing_text:
      user += prompts.BRIEFING_HEAD + run.briefing_text
    self.messages = [{"role": "system", "content": system}, {"role": "user", "content": user}]

  async def check(self, origin: "Worker", final_message: str, budget_sec: float) -> None:
    """Runs this worker as the checking engineer."""
    run = self.run_state
    self.mcp = origin.mcp
    self.effort, self.token_limit, self.responses = dict(origin.effort), origin.token_limit, origin.responses
    self.output_ceiling, self.context_window = origin.output_ceiling, origin.context_window
    self.vision = origin.vision
    self.finish_margin = origin.finish_margin
    self.tools = [t for t in engine.TOOLS if t["function"]["name"] != "edit_file"]
    if self.cfg.lens:
      self.tools.append(TOOL_VIEW)
    self.tools += [TOOL_RECORD, TOOL_FINDING, TOOL_END]
    readable = [n for n, (_, spec) in self.mcp.items() if reads_only(n, spec)]
    readable += [f"{n} (one read-only SELECT per call)" for n in self.mcp if "sql" in n.lower() and n not in readable]
    mcp_note = ""
    if readable:
      self.tools += engine.MCP_TOOLS
      mcp_note = ", mcp_find / mcp_call (to READ the project's systems)"
    self.origin_final = final_message
    self.origin_files = [f for f in (run.last_gate or {}).get("files") or []]
    self.locked = {posixpath.basename(f["p"]) for f in self.origin_files if len(posixpath.basename(f["p"])) >= 4}
    self.phase_deadline = time.monotonic() + budget_sec
    self.step_limit = self.cfg.review_steps
    system = prompts.CHECKER.format(
        workdir=self.session.workdir,
        scratch=run.scratch,
        mcp=mcp_note,
        minutes=max(5, int(budget_sec / 60)),
        steps=self.step_limit,
    )
    ledger = run.ledger.render(status=False)
    task = prompts.CHECKER_TASK.format(
        instruction=self.session.instruction,
        briefing=("SITE BRIEFING (compiled by the harness)\n" + run.briefing_text) if run.briefing_text else "",
        ledger=(
            "Requirements the originator registered (their reading of the documents, which may be incomplete or"
            " wrong):\n" + ledger
        ) if ledger else "",
    )
    if readable:
      task += "\n\nReadable project-system tools: " + ", ".join(readable[:150])
    self.messages = [{"role": "system", "content": system}, {"role": "user", "content": task}]
    await run.sh(f"mkdir -p {run.scratch}/review", 20)
    await self.drive()

  # ---- the loop

  async def drive(self) -> str:
    """Runs the tool loop until the role's closing call is accepted."""
    origin = self.role == "originator"
    nudges, head = 0, ""
    while True:
      left = self.session.time_left()
      if left is not None and left < self.finish_margin:
        return await self.wrap_up("Time is almost up.") if origin else ""
      if not origin and self.over_budget(hard=True):
        return ""
      try:
        reply = await self.complete(head=head if origin else None)
      except engine.OutOfTime:
        return await self.wrap_up("Time is almost up, and the model is not answering.") if origin else ""
      except engine.CutOff:
        return await self.wrap_up("Time is almost up.") if origin else ""
      except (openai.APIStatusError, engine.StreamBadRequest) as exc:
        status = getattr(exc, "status_code", 400)
        if (status in (408, 409, 429) or status >= 500) and await self.sit_out(exc):
          continue
        if not origin:
          raise
        # refused for good (or an outage outlasted the waiting): end with what is on disk
        await self.run_state.log(f"the model endpoint gave up on the conversation: {str(exc)[:300]}")
        return await self.close_without_call(self.handed or self.session.final_message, ended="error")
      except (openai.APIError, engine.StreamCut) as exc:
        if not await self.sit_out(exc):
          if not origin:
            raise
          await self.run_state.log(f"the model endpoint is unreachable: {str(exc)[:300]}")
          return await self.close_without_call(self.handed or self.session.final_message, ended="error")
        continue
      self.outages = 0
      arguments = [engine.parse_arguments(call) for call in reply.calls.values()]
      if reply.text or reply.calls:
        self.messages.append(reply.message())
      text = engine.visible(head + reply.text)
      if text and origin and not self.handed:
        self.session.final_message = text
      if not reply.calls:
        if engine.visible(reply.text) and reply.finish == "length":
          nudges, head = 0, head + reply.text
          self.messages.append({
              "role": "user",
              "content": (
                  f"Your reply was cut off at the {self.max_output}-token output limit. Continue where it stopped,"
                  " and put long content in files with write_file rather than in a reply."
              ),
          })
          continue
        head = ""
        if not origin:
          if self.text_stops >= 1 or nudges >= 2:
            return ""
          self.text_stops += 1
          nudges += 1
          self.messages.append({"role": "user", "content": "[harness] Report findings with report_finding, then call end_review."})
          continue
        if not text:
          if nudges >= 2:
            return await self.close_without_call(self.session.final_message)
          nudges += 1
          self.messages.append({"role": "user", "content": prompts.EMPTY_TURN})
          continue
        self.text_stops += 1
        self.spoken = text if self.text_stops == 1 or len(text) > len(self.spoken) else self.spoken
        if self.text_stops == 1 and self.cfg.guards:
          self.messages.append({"role": "user", "content": prompts.TEXT_STOP})
          continue
        # it will not call finish: treat the answer as the hand-in
        verdict = await self.hand_in(text)
        if self.done is not None:
          return self.done
        self.messages.append({"role": "user", "content": verdict})
        continue
      nudges, head = 0, ""
      pictures: list[dict[str, Any]] = []
      for call, args in zip(reply.calls.values(), arguments):
        if isinstance(args, dict):
          result, parts = await self.dispatch(call["name"], args)
          pictures += parts
        else:
          result = args
        if reply.finish == "length" and isinstance(args, str):
          result += f" Your reply hit the {self.max_output}-token output limit; write large files in parts."
        self.messages.append({"role": "tool", "tool_call_id": call["id"], "content": result})
        self.note_repeat(call["name"], args, result)
      self.steps += 1
      self.text_stops = 0
      if not any(call["name"] == "finish" for call in reply.calls.values()):
        self.spoken = ""  # work went on after that answer: it is no longer the summary of the final state
      footer = []
      left = self.session.time_left()
      if left is not None:
        footer.append(f"[{int(left // 60)} minutes left]")
      if self.done is None:
        footer += await self.checkpoints()
      if footer:
        self.messages[-1]["content"] += "\n" + "\n".join(footer)
      if pictures:
        self.messages.append({"role": "user", "content": pictures})
        if len(self.image_messages()) > 10:
          self.strip_images(keep=3)
      if self.done is not None:
        return self.done
      if origin and self.must_stop():
        return await self.wrap_up("The budget for this task is used up.")
      if self.prompt_tokens > self.compact_at():
        await self.compact()

  async def sit_out(self, exc: Exception) -> bool:
    """Waits out a model outage when there is time; False means give up."""
    left = self.session.time_left()
    self.outages += 1
    if self.outages > 6 or (left is not None and left < 900):
      return False
    await self.run_state.log(f"model unavailable ({str(exc)[:200]}); waiting 120 s (outage {self.outages})")
    await asyncio.sleep(120)
    return True

  def note_repeat(self, name: str, arguments: Any, result: str) -> None:
    key = hashlib.sha1(f"{name}{json.dumps(arguments, sort_keys=True, default=str)}{result[:2000]}".encode()).hexdigest()
    self.recent = (self.recent + [key])[-4:]

  def over_budget(self, hard: bool = False) -> bool:
    """Whether the checker's step or time allowance is spent."""
    grace_steps, grace_sec = (6, 150) if hard else (0, 0)
    if self.step_limit is not None and self.steps >= self.step_limit + grace_steps:
      return True
    return self.phase_deadline is not None and time.monotonic() > self.phase_deadline - 60 + grace_sec

  def must_stop(self) -> bool:
    cfg = self.cfg
    if self.steps >= cfg.max_steps + 40:
      return True
    return bool(cfg.budget and self.run_state.units() > 1.2 * cfg.budget)

  async def checkpoints(self) -> list[str]:
    """Harness remarks appended to the newest tool result."""
    run, cfg, notes = self.run_state, self.cfg, []
    if len(self.recent) >= 3 and len(set(self.recent[-3:])) == 1 and "loop" not in self.said:
      self.said.add("loop")
      notes.append(prompts.LOOPING)
    if self.role == "checker":
      if self.over_budget() and "budget" not in self.said:
        self.said.add("budget")
        notes.append(prompts.REVIEW_BUDGET)
      return notes
    if not cfg.guards:
      return notes
    left = self.session.time_left()
    if (
        not run.has_deliverable
        and (self.steps >= self.next_deliverable_check
             or (run.elapsed_share() > 0.3 and "share" not in self.said and self.steps >= 8))
    ):
      self.said.add("share")
      self.next_deliverable_check = self.steps + 25
      try:
        gate = await run.gate(quick=True)
      except (taskbridge.TaskError, ValueError):
        gate = None
      if gate is not None and not run.has_deliverable:
        names = f" ({', '.join(run.expected[:6])})" if run.expected else ""
        notes.append(prompts.NO_DELIVERABLE.format(steps=self.steps, names=names))
    if left is not None and "low" not in self.said and left < max(600.0, 0.08 * (run.total or 0)):
      self.said.add("low")
      notes.append(prompts.LOW_TIME.format(minutes=int(left // 60)))
    if self.steps >= cfg.max_steps and "steps" not in self.said:
      self.said.add("steps")
      notes.append(prompts.STEP_LIMIT.format(steps=self.steps))
    if cfg.budget and run.units() > cfg.budget and "budget" not in self.said:
      self.said.add("budget")
      notes.append(prompts.BUDGET_SPENT)
    return notes

  # ---- tools

  async def dispatch(self, name: str, args: dict[str, Any]) -> tuple[str, list[dict[str, Any]]]:
    """Runs one tool call; returns its text and any pictures to show."""
    run = self.run_state
    try:
      if self.role == "checker":
        refusal = self.checker_guard(name, args)
        if refusal:
          return refusal, []
        if name == "record_independent":
          return self.record_independent(args), []
        if name == "report_finding":
          return self.report_finding(args), []
        if name == "end_review":
          self.verdict = str(args.get("verdict") or "")
          self.summary = str(args.get("summary") or "")
          self.done = "closed"
          return "The check is closed.", []
      if name == "view" and self.cfg.lens:
        return await self.view(args)
      if name == "ledger" and self.cfg.ledger and self.role == "originator":
        return run.ledger.apply(args.get("add"), args.get("update")), []
      if name == "finish" and self.role == "originator":
        return await self.hand_in(str(args.get("final_message") or "")), []
    except taskbridge.TaskError as exc:
      return f"error: {exc}", []
    except (AttributeError, KeyError, TypeError, ValueError, RuntimeError) as exc:
      return f"error: {type(exc).__name__}: {exc}", []
    return await self.run_tool(name, args), []

  async def view(self, args: dict[str, Any]) -> tuple[str, list[dict[str, Any]]]:
    path = self.path(str(args.get("path") or ""))
    try:
      page = int(args.get("page") or 1)
    except (TypeError, ValueError):
      page = 1
    await self.session.log(f"view {json.dumps(args)[:300]}")
    data, name, page, note = await self.run_state.fetch(path, page)
    try:
      payload, mime, described = await asyncio.to_thread(
          lens.render, data, name, page, args.get("region"), bool(args.get("grid")))
    except lens.LensError as exc:
      return f"error: {exc}", []
    except Exception as exc:  # pylint: disable=broad-except
      return f"error: could not render {path}: {type(exc).__name__}: {str(exc)[:200]}", []
    text = f"{path}: {note}{described}"
    if not self.vision:
      return text + "\n(this model cannot receive pictures: work from the text layer, or OCR with bash)", []
    part = [  # the caption comes last: Claude's cache mark goes on a text part
        {"type": "image_url", "image_url": {"url": lens.data_uri(payload, mime)}},
        {"type": "text", "text": f"[view, picture above] {path}, {described.splitlines()[0]}"},
    ]
    return text + "\n(the picture follows)", part

  async def hand_in(self, message: str) -> str:
    """The originator asks to finish: gate, then independent check, then accept."""
    run = self.run_state
    message = message.strip() or self.handed or self.session.final_message
    if message:
      self.session.final_message = self.handed = message
    gate = None
    left = self.session.time_left()
    if self.cfg.gate and (left is None or left > 150):
      try:
        gate = await run.gate()
      except (taskbridge.TaskError, ValueError) as exc:
        await run.log(f"gate failed: {str(exc)[:200]}")
    if gate is not None:
      report, blocking, advice = run.gate_report(gate)
      refuse = (blocking and self.block_refusals < 2) or (advice and not self.advice_refused)
      if refuse:
        self.block_refusals += 1 if blocking else 0
        self.advice_refused = self.advice_refused or advice
        run.stats.setdefault("gate_refusals", []).append(
            {"block": len(gate.get("block") or []), "advise": len(gate.get("advise") or []),
             "missing": len(gate.get("missing") or []), "step": self.steps})
        return prompts.GATE_REFUSED.format(report=report)
    findings = await run.review(self, message)
    if findings:
      return prompts.REVIEW_FEEDBACK.format(findings=findings)
    if len(message) < 0.5 * len(self.spoken):
      # it summarised properly in a plain answer, then handed in a one-liner
      message = f"{message}\n\n{self.spoken}"
    self.done = run.transmittal(message, gate)
    self.session.final_message = self.done
    self.ended = "accepted"
    return "accepted"

  async def close_without_call(self, message: str, ended: str = "silent") -> str:
    """Ends a run whose model stopped answering, with what is on disk."""
    self.ended = ended
    gate = None
    try:
      gate = await self.run_state.gate(quick=True)
    except (taskbridge.TaskError, ValueError):
      pass
    return self.run_state.transmittal(message or "(the model gave no final message)", gate)

  async def wrap_up(self, why: str) -> str:
    """Asks for the final message without tools when time or budget is out."""
    self.ended = "budget" if "budget" in why else "time"
    self.messages.append({"role": "user", "content": prompts.WRAP_UP.format(why=why)})
    left = self.session.time_left()
    reserve = 0 if left is None else left - max(5, taskbridge.time_share(left, 30))
    try:
      text = engine.visible((await self.complete(tool_choice="none", reserve=reserve, head="")).text)
    except (engine.CutOff, openai.OpenAIError, engine.OutOfTime):
      text = ""
    text = text or self.handed or self.session.final_message
    self.session.final_message = text
    left = self.session.time_left()
    if left is None or left > 45:
      try:
        gate = await asyncio.wait_for(self.run_state.gate(quick=True), 25)
        text = self.run_state.transmittal(text, gate)
      except (taskbridge.TaskError, ValueError, asyncio.TimeoutError):
        pass
    return text

  # ---- the checking engineer's tools

  def checker_guard(self, name: str, args: dict[str, Any]) -> str:
    """Enforces the checker's rules: blind first, read-only always."""
    scratch = self.run_state.scratch
    if name in ("write_file", "edit_file"):
      path = posixpath.normpath(self.path(str(args.get("path") or "")))
      if not path.startswith(f"{scratch}/review/"):
        return prompts.OUTSIDE_REVIEW.format(scratch=scratch)
    if name == "mcp_call":
      tool = str(args.get("tool") or "")
      if not reads_only(tool, (self.mcp.get(tool) or (None, None))[1], args.get("arguments") or {}):
        return prompts.READ_ONLY_MCP.format(tool=tool)
    elif name in self.mcp and not reads_only(name, self.mcp[name][1], args):
      return prompts.READ_ONLY_MCP.format(tool=name)
    if not self.unlocked and self.locked:
      probe = ""
      if name == "bash":
        probe = str(args.get("command") or "")
      elif name in ("read_file", "view"):
        probe = str(args.get("path") or "")
      if probe and any(token in probe for token in self.locked):
        return prompts.LOCKED
    return ""

  def record_independent(self, args: dict[str, Any]) -> str:
    results = args.get("results")
    self.independent = [r for r in results if isinstance(r, dict)][:20] if isinstance(results, list) else []
    self.unlocked = True
    files = "\n".join(
        f"- {f['p']} ({f['how']}, {size_text(f['s'])})" for f in self.origin_files[:60]
    ) or "(the harness found no created or changed files in the project folders)"
    return prompts.UNLOCKED.format(files=files, final=self.origin_final[:6000] or "(none)")

  def report_finding(self, args: dict[str, Any]) -> str:
    severity = str(args.get("severity") or "major").lower()
    finding = {
        "severity": severity if severity in ("critical", "major", "minor") else "major",
        "where": str(args.get("where") or "")[:300],
        "problem": str(args.get("problem") or "")[:1200],
        "evidence": str(args.get("evidence") or "")[:1200],
        "correction": str(args.get("correction") or "")[:1200],
    }
    if not finding["problem"]:
      return "error: say what is wrong in `problem`"
    if len(self.findings) >= 25:
      return "The report is full (25 findings); close the check."
    self.findings.append(finding)
    return f"finding {len(self.findings)} recorded"


async def solve(session: taskbridge.Session) -> str:
  """Runs one task from the first frame to the final message.

  Never raises for anything but cancellation: whatever goes wrong, the files
  already on disk are the submission, so the run must end with `done`.
  """
  print(
      f"plumbline: model {engine.MODEL}, {len(session.mcp_servers)} MCP server(s)",
      file=sys.stderr,
      flush=True,
  )
  run = Run(session)
  if run.cfg.bare:  # ablation baseline: the kit's plain tool loop, nothing else
    return await engine.Agent(session).run()
  origin = Worker(run, "originator")
  try:
    if run.cfg.survey:
      try:
        await run.survey()
      except taskbridge.TaskError as exc:
        await run.log(f"survey skipped: {str(exc)[:200]}")
    await origin.start()
    final = await origin.drive()
  except (taskbridge.Cancelled, asyncio.CancelledError):
    raise
  except Exception as exc:  # pylint: disable=broad-except
    print(f"plumbline: run ended on {type(exc).__name__}: {str(exc)[:300]}", file=sys.stderr, flush=True)
    await run.log(f"run ended on {type(exc).__name__}: {str(exc)[:500]}")
    final = session.final_message or (
        "The run ended early on an internal error; any deliverables written before it are on disk."
    )
  run.stats.update({
      "steps": origin.steps,
      "usage": run.usage,
      "units": round(run.units()),
      "sec": round(time.monotonic() - run.started),
      "ledger": {
          "rows": len(run.ledger.items),
          "verified": sum(1 for i in run.ledger.items if i["status"] == "verified"),
      },
      "vision": origin.vision,
      "delivered": sum(1 for f in (run.last_gate or {}).get("files") or [] if not f.get("scratchlike")),
      "missing": len((run.last_gate or {}).get("missing") or []),
      "expected": len(run.expected),
      "ended": origin.ended,
  })
  await session.log("plumbline-stats " + json.dumps(run.stats))
  return final
