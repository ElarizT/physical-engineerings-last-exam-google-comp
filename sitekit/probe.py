#!/usr/bin/env python3
# Copyright 2026 The plumbline authors
# SPDX-License-Identifier: Apache-2.0
"""Site survey: runs INSIDE the task container before the model's first turn.

Standard library only (optional libraries are used when the container has them),
and written for Python 3.6+ because the task image chooses the interpreter.

It does three things, none of which involve the model:

1. walks the task's working roots and records a manifest (path, size, mtime), the
   baseline against which the harness later tells deliverables from inputs;
2. mirrors every PDF / DOCX / XLSX / PPTX / EML as plain text under
   `<scratch>/corpus/`, so the whole project record can be searched with one grep;
3. writes a one-line register entry per document: kind, pages or sheets, the
   first words, and revision / supersession markers.

Usage: probe.py SPEC.json   (the result goes to the `out` path named in the spec)
"""

from __future__ import print_function

import email
import email.policy
import html
import importlib
import json
import os
import re
import shutil
import signal
import struct
import subprocess
import sys
import time
import warnings
import zipfile

warnings.simplefilter("ignore")

SKIP_DIRS = {
    ".git", "node_modules", "__pycache__", ".venv", "venv", "site-packages",
    ".cache", ".helpers_cache", ".apps_data", ".npm", ".local",
}
# Never surveyed: grading or reference material has no place in the work.
OFF_LIMITS = re.compile(r"(^|/)(tests?|graders?|solutions?|oracle|reference_solution)(/|$)", re.I)
TEXT_EXT = {
    ".txt", ".md", ".csv", ".tsv", ".json", ".yaml", ".yml", ".xml", ".html", ".htm",
    ".py", ".ini", ".cfg", ".toml", ".log", ".rst", ".tex", ".geojson", ".inp", ".dat",
    ".ifc", ".dxf", ".svg", ".sql", ".sh", ".m", ".r",
}
IMAGE_EXT = {".png", ".jpg", ".jpeg", ".gif", ".bmp", ".tif", ".tiff", ".webp"}
# Status words. Passive forms only: "supersedes" is what a CURRENT document says about its predecessor.
FLAGS = [
    ("SUPERSEDED", r"\bsuperseded\b|\breplaced by\b"),
    ("CANCELLED", r"\bcancel+ed\b|\bwithdrawn\b|\bvoid(ed)?\b|\bobsolete\b|\brescinded\b"),
    ("DRAFT", r"\bdraft\b|\bpreliminary\b|not for construction|for review only"),
    ("REVISION", r"\brev(ision)?\.?\s*[:#]?\s*([A-Z]\b|\d{1,2}\b)|\baddendum\b|\bamendment\b|\berrata\b"),
]
MODULES = [
    "docx", "openpyxl", "fitz", "pypdf", "pdfplumber", "reportlab", "numpy", "pandas", "scipy",
    "matplotlib", "PIL", "yaml", "ezdxf", "ifcopenshell", "shapely", "networkx", "sympy", "pulp",
    "ortools", "pint", "xlsxwriter", "lxml", "pptx", "cv2", "pytesseract",
]
BINARIES = [
    "pdftotext", "pdftoppm", "pdfinfo", "soffice", "libreoffice", "pandoc", "tesseract", "unzip",
    "zip", "git", "node", "gs", "convert", "qpdf", "jq", "curl", "rg", "freecadcmd", "gmsh", "ogr2ogr",
]
MAX_FILES = 20000
MAX_MIRROR_CHARS = 3_000_000


def tag_strip(xml):
  return html.unescape(re.sub(r"<[^>]+>", "", xml))


def docx_text(path):
  """Text of a .docx: body, tables (cells joined by ' | '), headers, footers, notes."""
  out = []
  with zipfile.ZipFile(path) as z:
    names = z.namelist()
    parts = ["word/document.xml"] + sorted(
        n for n in names if re.match(r"word/(header|footer|footnotes|endnotes|comments)\d*\.xml$", n))
    for part in parts:
      if part not in names:
        continue
      xml = z.read(part).decode("utf-8", "replace")
      if part != "word/document.xml":
        out.append("[%s]" % part.split("/")[-1].replace(".xml", ""))
      xml = re.sub(r"<w:tab\b[^>]*/>", "\t", xml)
      xml = re.sub(r"<w:(br|cr)\b[^>]*/>", "\n", xml)
      # deleted runs of tracked changes are not part of the current text
      xml = re.sub(r"<w:del\b[^>]*/>", "", xml)
      xml = re.sub(r"<w:del\b[^>]*>.*?</w:del>", "", xml, flags=re.S)
      # a table row becomes one line, its cells joined by " | "
      xml = re.sub(
          r"<w:tc\b[^>]*>(.*?)</w:tc>",
          lambda m: re.sub(r"</w:p>", " ", m.group(1)).rstrip() + " | ", xml, flags=re.S)
      xml = re.sub(r"</w:tr>", "\n", xml)
      xml = re.sub(r"</w:p>", "\n", xml)
      text = tag_strip(xml)
      text = re.sub(r" *\| *\n", "\n", text)
      out.append(re.sub(r"\n{3,}", "\n\n", text).strip())
  return "\n".join(out)


def xlsx_text(path):
  """Cell values of every sheet, one row per line, with row numbers."""
  try:
    import openpyxl  # pylint: disable=import-outside-toplevel
  except Exception:  # pylint: disable=broad-except
    return xlsx_text_plain(path)
  out, formulas = [], {}
  try:
    wf = openpyxl.load_workbook(path, read_only=True, data_only=False)
    for ws in wf.worksheets:
      n = 0
      for row in ws.iter_rows(max_row=4000, max_col=80):
        for c in row:
          if isinstance(c.value, str) and c.value.startswith("="):
            formulas[(ws.title, c.row, c.column)] = c.value
            n += 1
    wf.close()
  except Exception:  # pylint: disable=broad-except
    pass
  wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
  for ws in wb.worksheets:
    state = "" if ws.sheet_state == "visible" else " [%s]" % ws.sheet_state
    try:
      dims = ws.calculate_dimension()
    except Exception:  # pylint: disable=broad-except
      dims = "?"  # a sheet written by a streaming writer has no stored dimension
    out.append("## sheet %r%s dims=%s" % (ws.title, state, dims))
    for row in ws.iter_rows(max_row=4000, max_col=80):
      cells = []
      for c in row:
        v = c.value
        f = formulas.get((ws.title, getattr(c, "row", 0), getattr(c, "column", 0)))
        if v is None and f:
          v = f + "  (formula, no cached value)"
        cells.append("" if v is None else str(v).replace("\n", " "))
      while cells and not cells[-1]:
        cells.pop()
      if any(cells):
        out.append("R%d: %s" % (row[0].row if row and hasattr(row[0], "row") else 0, " | ".join(cells)))
  wb.close()
  if formulas:
    out.append("[%d formula cells in this workbook; values shown are the cached results]" % len(formulas))
  return "\n".join(out)


def xlsx_text_plain(path):
  """Fallback without openpyxl: shared strings and raw cell values."""
  out = []
  with zipfile.ZipFile(path) as z:
    names = z.namelist()
    shared = []
    if "xl/sharedStrings.xml" in names:
      sx = z.read("xl/sharedStrings.xml").decode("utf-8", "replace")
      shared = [tag_strip(re.sub(r"<rPh\b.*?</rPh>", "", s, flags=re.S)) for s in re.findall(r"<si>(.*?)</si>", sx, flags=re.S)]
    book = z.read("xl/workbook.xml").decode("utf-8", "replace") if "xl/workbook.xml" in names else ""
    titles = re.findall(r'<sheet\b[^>]*\bname="([^"]*)"', book)
    sheets = sorted((n for n in names if re.match(r"xl/worksheets/sheet\d+\.xml$", n)),
                    key=lambda n: int(re.findall(r"\d+", n)[-1]))
    for i, name in enumerate(sheets):
      out.append("## sheet %r" % (html.unescape(titles[i]) if i < len(titles) else name))
      xml = z.read(name).decode("utf-8", "replace")
      for rnum, row in re.findall(r'<row\b[^>]*\br="(\d+)"[^>]*>(.*?)</row>', xml, flags=re.S)[:4000]:
        cells = []
        for attrs, body in re.findall(r"<c\b([^>]*?)(?:/>|>(.*?)</c>)", row, flags=re.S):
          v = re.search(r"<v>(.*?)</v>", body or "", flags=re.S)
          inline = re.search(r"<is>(.*?)</is>", body or "", flags=re.S)
          val = tag_strip(v.group(1)) if v else (tag_strip(inline.group(1)) if inline else "")
          if 't="s"' in attrs and val.isdigit() and int(val) < len(shared):
            val = shared[int(val)]
          elif not val and "<f" in (body or ""):
            val = "=" + tag_strip(re.search(r"<f\b[^>]*>(.*?)</f>", body, flags=re.S).group(1)) if re.search(r"<f\b[^>]*>(.*?)</f>", body, flags=re.S) else "(formula)"
          cells.append(val.replace("\n", " "))
        while cells and not cells[-1]:
          cells.pop()
        if any(cells):
          out.append("R%s: %s" % (rnum, " | ".join(cells)))
  return "\n".join(out)


def pptx_text(path):
  out = []
  with zipfile.ZipFile(path) as z:
    slides = sorted((n for n in z.namelist() if re.match(r"ppt/slides/slide\d+\.xml$", n)),
                    key=lambda n: int(re.findall(r"\d+", n)[-1]))
    for i, name in enumerate(slides, 1):
      xml = z.read(name).decode("utf-8", "replace")
      xml = re.sub(r"</a:p>", "\n", xml)
      out.append("## slide %d\n%s" % (i, tag_strip(xml).strip()))
  return "\n".join(out)


def pdf_text(path, have):
  """Returns (text, pages). Pages are separated by form feeds."""
  if have.get("pdftotext"):
    try:
      p = subprocess.run(["pdftotext", "-layout", path, "-"], stdout=subprocess.PIPE,
                         stderr=subprocess.DEVNULL, timeout=40)
      text = p.stdout.decode("utf-8", "replace")
      if p.returncode == 0:
        return text, max(1, text.count("\f"))
    except Exception:  # pylint: disable=broad-except
      pass
  for mod in ("fitz", "pypdf", "pdfplumber"):
    try:
      m = importlib.import_module(mod)
    except Exception:  # pylint: disable=broad-except
      continue
    try:
      if mod == "fitz":
        doc = m.open(path)
        pages = [pg.get_text() for pg in doc]
      elif mod == "pypdf":
        pages = [(pg.extract_text() or "") for pg in m.PdfReader(path).pages]
      else:
        with m.open(path) as doc:
          pages = [(pg.extract_text() or "") for pg in doc.pages]
      return "\f".join(pages), len(pages)
    except Exception:  # pylint: disable=broad-except
      continue
  try:
    with open(path, "rb") as f:
      raw = f.read(20_000_000)
    return "", len(re.findall(br"/Type\s*/Page[^s]", raw)) or None
  except Exception:  # pylint: disable=broad-except
    return "", None


def eml_text(path):
  with open(path, "rb") as f:
    msg = email.message_from_binary_file(f, policy=email.policy.default)
  out = ["%s: %s" % (h, msg.get(h, "")) for h in ("From", "To", "Cc", "Date", "Subject")]
  attachments = []
  body = msg.get_body(preferencelist=("plain", "html"))
  for part in msg.walk():
    name = part.get_filename()
    if name:
      attachments.append(name)
  if body is not None:
    text = body.get_content()
    if body.get_content_type() == "text/html":
      text = tag_strip(re.sub(r"<(br|/p|/div|/tr)\b[^>]*>", "\n", text, flags=re.I))
    out.append("")
    out.append(text.strip())
  if attachments:
    out.append("[attachments: %s]" % ", ".join(attachments))
  return "\n".join(out)


def image_size(path):
  try:
    with open(path, "rb") as f:
      head = f.read(32)
    if head[:8] == b"\x89PNG\r\n\x1a\n":
      w, h = struct.unpack(">II", head[16:24])
      return "%dx%d" % (w, h)
    from PIL import Image  # pylint: disable=import-outside-toplevel
    with Image.open(path) as im:
      return "%dx%d" % im.size
  except Exception:  # pylint: disable=broad-except
    return ""


def headline(text, limit=110):
  lines = [re.sub(r"\s+", " ", l).strip() for l in text[:6000].splitlines()]
  lines = [l for l in lines if len(l) > 2 and not l.startswith("## sheet")]
  return " / ".join(lines[:2])[:limit]


def flags_of(name, text):
  """Status markers: `X` when the file NAME carries it, `X?` when only the document's opening lines do.

  The name states the file's own status. The opening lines usually do too (a stamp or a title block), but they
  can also be speaking of another document, so that marker is passed on as a question.
  """
  label = re.sub(r"[_\-.]+", " ", name)
  opening = text[:400]
  found = []
  for flag, pattern in FLAGS[:3]:
    if re.search(pattern, label, re.I):
      found.append(flag)
    elif re.search(pattern, opening, re.I):
      found.append(flag + "?")
  probe = label + "\n" + text[:300]
  rev = re.search(FLAGS[3][1], probe, re.I)
  if rev:
    found.append(re.sub(r"\s+", " ", rev.group(0)).strip()[:14])
  return found


def walk(roots, excludes):
  """Regular files under the roots, plus the symbolic links and the off-limits folders that were passed over."""
  seen, files, links, closed = set(), [], [], []
  walked = []  # real paths of the roots already covered: one root is often a link into another
  for root in roots:
    real = os.path.realpath(root)
    if not os.path.isdir(root) or inside(real, walked):
      continue
    for base, dirs, names in os.walk(root, followlinks=False):
      keep = []
      for d in sorted(dirs):
        full = os.path.join(base, d)
        if OFF_LIMITS.search(full):
          closed.append(full)  # grading material, if it is here at all, is not ours to read
        elif (d not in SKIP_DIRS and not any(full == e or full.startswith(e + "/") for e in excludes)
              and not inside(os.path.realpath(full), walked)):
          keep.append(d)
      dirs[:] = keep
      for name in sorted(names):
        path = os.path.join(base, name)
        if path in seen:
          continue
        if os.path.islink(path):
          links.append(path)
          continue
        if not os.path.isfile(path):
          continue
        seen.add(path)
        try:
          st = os.stat(path)
        except OSError:
          continue
        files.append({"p": path, "s": st.st_size, "m": int(st.st_mtime * 1000)})
        if len(files) >= MAX_FILES:
          return files, links[:5000], closed[:200], True
    walked.append(real)
  return files, links[:5000], closed[:200], False


def inside(path, parents):
  return any(path == p or path.startswith(p.rstrip("/") + "/") for p in parents)


class Slow(BaseException):
  """One document took too long to read (raised from SIGALRM; not an Exception, so no extractor swallows it)."""


def on_alarm(signum, frame):  # pylint: disable=unused-argument
  raise Slow()


def main():
  with open(sys.argv[1]) as f:
    spec = json.load(f)
  started = time.time()
  budget = float(spec.get("budget_sec", 100))
  scratch = None
  for cand in spec.get("scratch_candidates", ["/tmp/ple-work"]):
    try:
      os.makedirs(os.path.join(cand, "corpus"), exist_ok=True)
      probe = os.path.join(cand, ".w")
      with open(probe, "w") as f:
        f.write("x")
      os.remove(probe)
      scratch = cand
      break
    except OSError:
      continue
  excludes = [e.rstrip("/") for e in spec.get("excludes", [])] + ([scratch] if scratch else [])
  roots = [r.rstrip("/") or "/" for r in spec.get("roots", [])]
  roots = [r for r in roots if not OFF_LIMITS.search(r)]
  have = {b: bool(shutil.which(b)) for b in BINARIES}
  modules = {}
  for mod in MODULES:
    try:
      importlib.import_module(mod)
      modules[mod] = True
    except Exception:  # pylint: disable=broad-except
      modules[mod] = False
  files, links, closed, truncated = walk(roots, excludes)
  mirrored_chars, skipped_for_time = 0, 0
  per_document = 45 if budget >= 60 else 12
  try:
    signal.signal(signal.SIGALRM, on_alarm)
    alarm = signal.alarm
  except (AttributeError, ValueError):  # no SIGALRM here: rely on the budget between documents
    alarm = lambda seconds: None  # pylint: disable=unnecessary-lambda-assignment

  def emit(partial):
    """Writes the result. Called before the slow part and at intervals, so a survey cut short still counts."""
    result = {
        "ok": True,
        "partial": partial,
        "scratch": scratch,
        "python": "%d.%d.%d" % sys.version_info[:3],
        "modules": modules,
        "binaries": have,
        "roots": roots,
        "common": common,
        "files": files,
        "links": links,
        "off_limits": closed,
        "truncated": truncated,
        "skipped_for_time": skipped_for_time,
        "elapsed": round(time.time() - started, 1),
        "clock_ms": int(started * 1000),
        "user": os.environ.get("USER") or str(os.getuid()),
    }
    with open(spec["out"] + ".part", "w") as fh:
      json.dump(result, fh)
    os.replace(spec["out"] + ".part", spec["out"])
    return result

  common = os.path.commonpath([f["p"] for f in files]) if len(files) > 1 else (os.path.dirname(files[0]["p"]) if files else "/")
  if not os.path.isdir(common):
    common = os.path.dirname(common)
  emit(True)
  emitted = time.time()
  for f in files:
    if time.time() - emitted > 15:
      emit(True)
      emitted = time.time()
    path = f["p"]
    ext = os.path.splitext(path)[1].lower()
    f["k"] = ext.lstrip(".") or "file"
    text, extracted = "", False
    if ext in IMAGE_EXT:
      f["dim"] = image_size(path)
      continue
    if ext in TEXT_EXT:
      try:
        with open(path, "rb") as fh:
          text = fh.read(6000).decode("utf-8", "replace")
      except OSError:
        text = ""
      if ext in (".txt", ".md", ".csv", ".tsv", ".rst", ".log", ".dat", ".inp"):
        f["title"] = headline(text)
      f["flags"] = flags_of(os.path.basename(path), text if ext in (".txt", ".md", ".rst") else "")
      continue
    if ext not in (".pdf", ".docx", ".docm", ".xlsx", ".xlsm", ".pptx", ".eml"):
      continue
    if time.time() - started > budget or mirrored_chars > 40 * MAX_MIRROR_CHARS or f["s"] > 150_000_000:
      skipped_for_time += 1
      f["note"] = "not mirrored (survey budget)"
      continue
    try:
      alarm(per_document)
      if ext == ".pdf":
        text, pages = pdf_text(path, have)
        if pages:
          f["pages"] = pages
      elif ext in (".docx", ".docm"):
        text = docx_text(path)
      elif ext in (".xlsx", ".xlsm"):
        text = xlsx_text(path)
        f["sheets"] = len(re.findall(r"^## sheet ", text, flags=re.M))
      elif ext == ".pptx":
        text = pptx_text(path)
        f["pages"] = len(re.findall(r"^## slide ", text, flags=re.M))
      elif ext == ".eml":
        text = eml_text(path)
      extracted = True
    except Slow:
      text = ""
      f["note"] = "not mirrored (took over %d s to read)" % per_document
    except Exception as exc:  # pylint: disable=broad-except
      f["note"] = "text extraction failed: %s" % str(exc)[:80]
    finally:
      alarm(0)
    if not extracted:
      continue
    f["chars"] = len(text.strip())
    f["title"] = headline(text)
    f["flags"] = flags_of(os.path.basename(path), text)
    if ext == ".pdf" and f.get("pages") and f["chars"] < 200 * f["pages"]:
      f["scan"] = True  # a drawing or a scan: little text per page
    if scratch and text.strip():
      rel = os.path.relpath(path, common) if path.startswith(common) else path.lstrip("/")
      dest = os.path.join(scratch, "corpus", rel + ".txt")
      try:
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        with open(dest, "w", encoding="utf-8", errors="replace") as out:
          out.write("[text mirror of %s]\n" % path)
          out.write(text[:MAX_MIRROR_CHARS])
        f["mirror"] = dest
        mirrored_chars += len(text)
      except OSError:
        pass
  if scratch:
    try:
      with open(os.path.join(scratch, "corpus", "INDEX.tsv"), "w", encoding="utf-8", errors="replace") as out:
        out.write("path\tbytes\tkind\tpages_or_sheets\tflags\tfirst_words\ttext_mirror\n")
        for f in files:
          out.write("\t".join([
              f["p"], str(f["s"]), f.get("k", ""), str(f.get("pages") or f.get("sheets") or f.get("dim") or ""),
              ",".join(f.get("flags") or []), (f.get("title") or "").replace("\t", " "), f.get("mirror", ""),
          ]) + "\n")
    except OSError:
      pass
  result = emit(False)
  print("survey: %d files, %.1fs" % (len(files), result["elapsed"]))


if __name__ == "__main__":
  main()
