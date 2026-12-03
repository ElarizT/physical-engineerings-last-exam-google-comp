#!/usr/bin/env python3
# Copyright 2026 The plumbline authors
# SPDX-License-Identifier: Apache-2.0
"""Deliverable gate: runs INSIDE the task container when the model wants to finish.

Standard library only (optional libraries are used when present), Python 3.6+.

Given the manifest recorded before the model started, it finds what the run
created or changed and inspects each file the way a grader's loader would: is it
there, non-empty, and does it open as the format its name claims? It knows
nothing about any particular task; every check is a property of a file format.

Usage: gate.py SPEC.json   (the result goes to the `out` path named in the spec)
"""

from __future__ import print_function

import csv
import html
import importlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import zipfile

SKIP_DIRS = {
    ".git", "node_modules", "__pycache__", ".venv", "venv", "site-packages", ".cache",
    ".helpers_cache", ".apps_data", ".npm", ".local",
}
OFF_LIMITS = re.compile(r"(^|/)(tests?|graders?|solutions?|oracle|reference_solution)(/|$)", re.I)
# What unfinished work looks like. The capitals are deliberate: prose may say "placeholder" or "xxx".
PLACEHOLDER = re.compile(
    r"\b(?:TODO|FIXME|TBD|TBA|TBC|XXX+|PLACEHOLDER)\b"
    r"|(?i:\blorem ipsum\b|\[(?:insert|your|fill in|to be)[^\]]{0,60}\]|<(?:fill in|insert|your)[^<>\n]{0,40}>)"
    r"|<<[^<>\n]{1,60}>>|\{\{[^{}\n]{1,60}\}\}")
BAD_NUMBER = re.compile(r"(?<![A-Za-z])(nan|NaN|inf|-inf|Infinity)(?![A-Za-z])|#(REF|DIV/0|VALUE|NAME\?|N/A|NUM)!?")
SCRATCH_NAME = re.compile(
    r"(^|/)(tmp|temp|scratch|work|wip|debug|backup)/|\.(log|bak|tmp|pyc|swp|orig)$|~\$|(^|/)\.~lock|(^|/)test_[^/]*\.py$",
    re.I)
MAX_FILES = 60000


def tag_strip(xml):
  return html.unescape(re.sub(r"<[^>]+>", "", xml))


class Report(object):
  """Issues found, in two classes: `block` (a loader would fail) and `advise`."""

  def __init__(self):
    self.block, self.advise, self.files = [], [], []

  def b(self, where, what):
    self.block.append("%s: %s" % (where, what))

  def a(self, where, what):
    self.advise.append("%s: %s" % (where, what))


def scan_text(report, where, text):
  hits = []
  for m in PLACEHOLDER.finditer(text[:2_000_000]):
    snippet = re.sub(r"\s+", " ", text[max(0, m.start() - 30):m.end() + 30]).strip()
    hits.append(snippet)
    if len(hits) >= 4:
      break
  if hits:
    report.a(where, "looks unfinished (placeholder text): " + " … ".join("«%s»" % h for h in hits))


def check_docx(report, where, data):
  try:
    z = zipfile.ZipFile(io.BytesIO(data))
    xml = z.read("word/document.xml").decode("utf-8", "replace")
  except Exception as exc:  # pylint: disable=broad-except
    report.b(where, "does not open as a Word document (%s)" % str(exc)[:80])
    return ""
  xml = re.sub(r"</w:(p|tr)>", "\n", re.sub(r"</w:tc>", " | ", xml))
  text = tag_strip(xml)
  words = len(text.split())
  if words < 40:
    report.a(where, "holds only %d words of text" % words)
  scan_text(report, where, text)
  return "%d words, %d tables" % (words, xml.count("<w:tbl>") + xml.count("<w:tbl ") )


def check_xlsx(report, where, data):
  try:
    z = zipfile.ZipFile(io.BytesIO(data))
    names = z.namelist()
    sheets = [n for n in names if re.match(r"xl/worksheets/sheet\d+\.xml$", n)]
    if "xl/workbook.xml" not in names or not sheets:
      raise ValueError("no workbook part")
  except Exception as exc:  # pylint: disable=broad-except
    report.b(where, "does not open as an Excel workbook (%s)" % str(exc)[:80])
    return ""
  formulas = uncached = cells = errors = 0
  for name in sheets:
    xml = z.read(name).decode("utf-8", "replace")
    for attrs, body in re.findall(r"<c\b([^>]*?)(?:/>|>(.*?)</c>)", xml, flags=re.S):
      if not body:
        continue
      cells += 1
      has_value = (re.search(r"<v>[^<]+</v>|<is>", body) is not None
                   or ('t="str"' in attrs and "<v" in body))  # a formula whose stored result is ""
      if "<f" in body:
        formulas += 1
        if not has_value:
          uncached += 1
      if 't="e"' in attrs:
        errors += 1
  if cells == 0:
    report.a(where, "has no filled cells")
  if uncached:
    report.a(where, (
        "%d of %d formula cells have no stored result (normal for a workbook written by openpyxl). That is "
        "right where the request asks for live formulas that its reviewer recalculates: leave them. Where the "
        "workbook is read for its VALUES (openpyxl data_only, pandas), these cells read as EMPTY: then write the "
        "computed numbers, or recalculate and re-save if a spreadsheet application is installed. Go by what the "
        "request says about formulas." % (uncached, formulas)))
  if errors:
    report.a(where, "%d cells hold Excel error values (#REF!, #DIV/0!, ...)" % errors)
  try:
    shared = z.read("xl/sharedStrings.xml").decode("utf-8", "replace") if "xl/sharedStrings.xml" in names else ""
    scan_text(report, where, tag_strip(re.sub(r"</si>", "\n", shared)))
  except Exception:  # pylint: disable=broad-except
    pass
  return "%d sheets, %d cells, %d formulas" % (len(sheets), cells, formulas)


def check_pdf(report, where, path, data):
  if not data.startswith(b"%PDF"):
    report.b(where, "is not a PDF file (no %PDF header)")
    return ""
  if path and shutil.which("pdftotext"):
    try:
      p = subprocess.run(["pdftotext", path, "-"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=40)
      text = p.stdout.decode("utf-8", "replace")
      if p.returncode != 0:
        report.b(where, "pdftotext cannot read it (damaged PDF?)")
      elif len(text.split()) < 20:
        report.a(where, "has almost no extractable text; reviewers read PDFs through text extraction")
      else:
        scan_text(report, where, text)
      return "%d pages, %d words" % (max(1, text.count("\f")), len(text.split()))
    except Exception:  # pylint: disable=broad-except
      pass
  return "pdf"


def check_json(report, where, data):
  constants = []
  try:
    text = data.decode("utf-8")
    obj = json.loads(text, parse_constant=lambda name: constants.append(name))
  except Exception as exc:  # pylint: disable=broad-except
    report.b(where, "is not valid JSON (%s)" % str(exc)[:100])
    return ""
  if constants:
    report.b(where, "contains NaN/Infinity, which strict JSON parsers reject")
  if obj in ({}, [], None, ""):
    report.a(where, "is empty JSON")
  scan_text(report, where, text)
  kind = type(obj).__name__
  return "json %s, %d top-level items" % (kind, len(obj) if hasattr(obj, "__len__") else 1)


def check_csv(report, where, data):
  try:
    text = data.decode("utf-8-sig")
  except UnicodeDecodeError:
    report.a(where, "is not UTF-8 text")
    text = data.decode("latin-1")
  try:
    dialect_delim = "\t" if where.lower().endswith(".tsv") else ","
    rows = list(csv.reader(io.StringIO(text), delimiter=dialect_delim))
  except Exception as exc:  # pylint: disable=broad-except
    report.b(where, "does not parse as CSV (%s)" % str(exc)[:80])
    return ""
  rows = [r for r in rows if r and not r[0].lstrip().startswith("#")]  # comment lines are not records
  if len(rows) < 2:
    report.a(where, "has %d row(s) including the header" % len(rows))
  widths = {}
  for r in rows:
    widths[len(r)] = widths.get(len(r), 0) + 1
  usual = max(widths, key=widths.get) if widths else 0
  odd = [n for n, r in enumerate(rows, 1) if len(r) != usual]
  if odd and not (len(odd) <= 2 and odd[-1] <= 2):  # one or two title lines above the header are common
    report.a(where, "%d of %d rows do not have the usual %d columns (first at row %d)" % (
        len(odd), len(rows), usual, odd[0]))
  if BAD_NUMBER.search(text):
    report.a(where, "contains NaN / inf / spreadsheet-error tokens")
  scan_text(report, where, text)
  return "%d rows x %d columns" % (len(rows), max(widths) if widths else 0)


def check_textual(report, where, data, ext):
  try:
    text = data.decode("utf-8")
  except UnicodeDecodeError:
    report.a(where, "is not valid UTF-8 text")
    text = data.decode("utf-8", "replace")
  if not text.strip():
    report.b(where, "is blank")
    return ""
  if ext in (".md", ".markdown", ".txt"):
    for n, block in enumerate(re.findall(r"```json\s*\n(.*?)```", text, flags=re.S), 1):
      try:
        json.loads(block)
      except Exception as exc:  # pylint: disable=broad-except
        report.b(where, "fenced ```json block %d does not parse (%s)" % (n, str(exc)[:80]))
    if text.count("```") % 2:
      report.a(where, "has an unclosed ``` fence")
  if ext in (".yaml", ".yml"):
    try:
      yaml = importlib.import_module("yaml")
      yaml.safe_load(text)
    except ImportError:
      pass
    except Exception as exc:  # pylint: disable=broad-except
      report.b(where, "is not valid YAML (%s)" % str(exc)[:100])
  if ext == ".xml":
    try:
      from xml.etree import ElementTree  # pylint: disable=import-outside-toplevel
      ElementTree.fromstring(text.encode("utf-8"))
    except Exception as exc:  # pylint: disable=broad-except
      report.b(where, "is not well-formed XML (%s)" % str(exc)[:100])
  if ext == ".py":
    try:
      compile(text, where, "exec")
    except SyntaxError as exc:
      report.b(where, "has a Python syntax error at line %s: %s" % (exc.lineno, exc.msg))
    if re.search(r"/tmp/ple-work|/tmp/\.ple-kit", text):
      report.b(where, "refers to the scratch directory, which the grader does not have; make the script self-contained")
  if ext == ".ifc":
    if not text.lstrip().startswith("ISO-10303-21"):
      report.b(where, "does not start with ISO-10303-21 (not a STEP/IFC file)")
    elif "END-ISO-10303-21" not in text[-400:]:
      report.b(where, "is cut off (no END-ISO-10303-21 trailer)")
    schema = re.search(r"FILE_SCHEMA\s*\(\s*\(\s*'([^']+)'", text)
    count = len(re.findall(r"^#\d+\s*=", text, flags=re.M))
    return "IFC schema %s, %d entities" % (schema.group(1) if schema else "?", count)
  if ext == ".dxf" and "EOF" not in text[-200:]:
    report.a(where, "has no EOF marker (truncated DXF?)")
  if ext not in (".py", ".ifc", ".dxf", ".svg"):
    scan_text(report, where, text)
  return "%d lines" % (text.count("\n") + 1)


def check_zip(report, where, data, expected, depth=0):
  try:
    z = zipfile.ZipFile(io.BytesIO(data))
    bad = z.testzip()
    if bad:
      raise ValueError("corrupt member %s" % bad)
  except Exception as exc:  # pylint: disable=broad-except
    report.b(where, "does not open as a zip archive (%s)" % str(exc)[:80])
    return "", []
  infos = [i for i in z.infolist() if not i.filename.endswith("/")]
  names = [i.filename for i in infos]
  if not names:
    report.b(where, "is an empty archive")
    return "empty", []
  junk = [n for n in names if n.startswith("__MACOSX/") or n.endswith(".DS_Store") or n.endswith(".pyc") or "__pycache__/" in n]
  if junk:
    report.a(where, "contains junk members: %s" % ", ".join(junk[:4]))
  tops = {n.split("/")[0] for n in names}
  if len(tops) == 1 and all("/" in n for n in names):
    wanted_at_root = [e for e in expected if any(n.endswith("/" + e) for n in names)]
    if wanted_at_root:
      report.a(where, (
          "every member sits under one folder (%s/). If the task wants the files at the archive root, "
          "re-zip without the folder." % next(iter(tops))))
  for info in infos[:200]:
    inner = "%s!%s" % (where, info.filename)
    if info.file_size == 0 and not os.path.basename(info.filename).startswith("."):
      report.b(inner, "is empty (0 bytes)")
      continue
    if info.file_size > 60_000_000 or depth > 1:
      continue
    try:
      check_bytes(report, inner, None, z.read(info), expected, depth + 1)
    except Exception as exc:  # pylint: disable=broad-except
      report.a(inner, "could not be inspected (%s)" % str(exc)[:80])
  return "zip with %d files: %s" % (len(names), ", ".join(names[:30]) + (" ..." if len(names) > 30 else "")), names


def check_bytes(report, where, path, data, expected, depth=0):
  """Dispatches on the extension; returns (summary, zip_member_names)."""
  ext = os.path.splitext(where.split("!")[-1])[1].lower()
  members = []
  if ext in (".docx", ".docm"):
    summary = check_docx(report, where, data)
  elif ext in (".xlsx", ".xlsm"):
    summary = check_xlsx(report, where, data)
  elif ext == ".pdf":
    summary = check_pdf(report, where, path, data)
  elif ext in (".json", ".geojson"):
    summary = check_json(report, where, data)
  elif ext in (".csv", ".tsv"):
    summary = check_csv(report, where, data)
  elif ext == ".zip":
    summary, members = check_zip(report, where, data, expected, depth)
  elif ext == ".pptx":
    try:
      z = zipfile.ZipFile(io.BytesIO(data))
      summary = "%d slides" % len([n for n in z.namelist() if re.match(r"ppt/slides/slide\d+\.xml$", n)])
    except Exception as exc:  # pylint: disable=broad-except
      report.b(where, "does not open as a PowerPoint file (%s)" % str(exc)[:80])
      summary = ""
  elif ext in (".md", ".markdown", ".txt", ".yaml", ".yml", ".xml", ".py", ".ifc", ".dxf", ".html", ".htm", ".svg", ".tex", ".rst"):
    summary = check_textual(report, where, data, ext)
  elif ext in (".png", ".jpg", ".jpeg", ".gif"):
    sig = {".png": b"\x89PNG", ".jpg": b"\xff\xd8", ".jpeg": b"\xff\xd8", ".gif": b"GIF8"}[ext]
    if not data.startswith(sig):
      report.b(where, "is not a real %s image" % ext)
    summary = "image"
  else:
    summary = ""
  return summary, members


def walk(roots, excludes, old_links):
  """Files under the roots, in the survey's order. Folders the survey closed arrive in `excludes`."""
  out = {}
  walked = []  # real paths of the roots already covered, exactly as the survey does it
  for root in roots:
    real = os.path.realpath(root)
    if not os.path.isdir(root) or OFF_LIMITS.search(root) or inside(real, walked):
      continue
    for base, dirs, names in os.walk(root, followlinks=False):
      dirs[:] = sorted(
          d for d in dirs
          if d not in SKIP_DIRS
          and not any(os.path.join(base, d) == e or os.path.join(base, d).startswith(e + "/") for e in excludes)
          and not inside(os.path.realpath(os.path.join(base, d)), walked))
      for name in sorted(names):
        path = os.path.join(base, name)
        if os.path.islink(path):
          if path not in old_links:  # a link that was part of the project is not this run's work
            out[path] = {"s": -1, "m": 0, "link": True}
          continue
        if not os.path.isfile(path):
          continue
        try:
          st = os.stat(path)
        except OSError:
          continue
        out[path] = {"s": st.st_size, "m": int(st.st_mtime * 1000)}
        if len(out) >= MAX_FILES:
          return out
    walked.append(real)
  return out


def inside(path, parents):
  return any(path == p or path.startswith(p.rstrip("/") + "/") for p in parents)


def main():
  with open(sys.argv[1]) as f:
    spec = json.load(f)
  baseline = spec.get("baseline") or {}
  excludes = [e.rstrip("/") for e in spec.get("excludes", [])]
  expected = spec.get("expected") or []
  quick = bool(spec.get("quick"))
  roots = [r.rstrip("/") or "/" for r in spec.get("roots", [])]
  now = walk(roots, excludes, set(spec.get("links") or []))
  # When the survey stopped at its file limit the baseline is incomplete: a file missing from it is then
  # this run's work only if it was written after the survey began.
  since = spec.get("partial_since_ms")
  report = Report()
  changed = []
  for path, st in sorted(now.items()):
    old = baseline.get(path)
    if old is None:
      if since is None or st.get("link") or st["m"] >= since - 2000:
        changed.append((path, "new"))
    elif old.get("s") != st["s"] or old.get("m") != st["m"]:
      changed.append((path, "changed"))
  deleted = [] if since is not None else [p for p in baseline if p not in now]
  zip_members = {}
  for path, how in changed:
    st = now[path]
    entry = {"p": path, "how": how, "s": st["s"], "m": st["m"]}
    inside = next((path[len(r):] for r in roots if path.startswith(r + "/")), path)
    if how == "new" and SCRATCH_NAME.search(inside):
      entry["scratchlike"] = True  # judged on the path below the project root
    report.files.append(entry)
    if st.get("link"):
      report.b(path, "is a symbolic link; graders receive regular files only, so write a real file")
      continue
    if quick:
      continue
    if st["s"] == 0:
      if not os.path.basename(path).startswith(".") and os.path.basename(path) != "__init__.py":
        report.b(path, "is empty (0 bytes)")
      continue
    if st["s"] > 200_000_000:
      continue
    try:
      with open(path, "rb") as fh:
        data = fh.read()
      entry["info"], members = check_bytes(report, path, path, data, expected)
      if members:
        zip_members[path] = members
    except Exception as exc:  # pylint: disable=broad-except
      report.a(path, "could not be inspected (%s)" % str(exc)[:80])
  # names the task text uses for files that did not exist when the run started
  present = set(os.path.basename(p).lower() for p in now)
  for members in zip_members.values():
    present.update(os.path.basename(m).lower() for m in members)
  if quick:
    for path, _ in changed:
      if path.lower().endswith(".zip"):
        try:
          present.update(os.path.basename(m).lower() for m in zipfile.ZipFile(path).namelist())
        except Exception:  # pylint: disable=broad-except
          pass
  for e in expected:  # a full path the request gives may lie outside the surveyed folders
    if e.startswith("/") and os.path.isfile(e):
      present.add(os.path.basename(e).lower())
  missing = [e for e in expected if os.path.basename(e).lower() not in present]
  # a file with the right name in another place than the request names is, to a grader, a missing file
  for e in expected:
    if "/" not in e.strip("./"):
      continue
    base = os.path.basename(e).lower()
    found = sorted(p for p in now if os.path.basename(p).lower() == base)
    if not found:
      continue
    if e.startswith("/"):
      placed = os.path.isfile(e)
    else:
      placed = any(p.endswith("/" + e.lstrip("./")) for p in found)
    if not placed:
      report.a(found[0], (
          "the request names this file as `%s`, and no file is at that location; this one is at %s. Graders "
          "open the exact path: put the file where the request says (relative paths in a request are usually "
          "relative to the project folder it names, not to the shell's starting directory)." % (e, found[0])))
  result = {
      "ok": True,
      "files": report.files,
      "block": report.block,
      "advise": report.advise,
      "missing": missing,
      "deleted": deleted[:50],
      "total": len(now),
  }
  with open(spec["out"], "w") as f:
    json.dump(result, f)
  print("gate: %d changed, %d blocking, %d advisory, %d missing" % (
      len(changed), len(report.block), len(report.advise), len(missing)))


if __name__ == "__main__":
  main()
