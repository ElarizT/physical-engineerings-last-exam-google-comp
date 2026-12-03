# Copyright 2026 The plumbline authors
# SPDX-License-Identifier: Apache-2.0
"""Unit tests of the parts that need no model and no evaluator."""

from __future__ import annotations

import io
import json
import pathlib
import subprocess
import sys
import zipfile

import pytest

REPO = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

import engine  # noqa: E402  pylint: disable=wrong-import-position
import harness  # noqa: E402  pylint: disable=wrong-import-position
import lens  # noqa: E402  pylint: disable=wrong-import-position
import prompts  # noqa: E402  pylint: disable=wrong-import-position


def test_expected_names_are_outputs_not_inputs():
  text = (
      "Read `task.md` first. Use Checklist_A.pdf through Checklist_F.pdf. Write `output/submission.zip` containing"
      " exactly: 1. **`foundation_geometry.json`** 2. `design_basis.md`. Save it as Memo_Item051_BlockC.docx."
  )
  names = harness.expected_names(text, {"task.md", "checklist_a.pdf", "checklist_f.pdf"})
  assert names == ["output/submission.zip", "foundation_geometry.json", "design_basis.md", "Memo_Item051_BlockC.docx"]


def test_survey_roots_come_from_the_task_text():
  roots = harness.survey_roots("/app", "Work in `/filesystem/job__blind`. See http://127.0.0.1:8000/mcp/ and /usr/bin/x and/or /data/in/a.csv")
  assert roots == ["/app", "/filesystem", "/data"]


def test_ledger_tracks_status_and_reports_unverified():
  ledger = harness.Ledger()
  out = ledger.apply([{"requirement": "FS >= 3.0", "source": "GDR 5.2", "value": "3.0"}, {"requirement": "nice to have", "mandatory": False}], None)
  assert "R1 recorded" in out and "2 rows" in out
  assert [i["id"] for i in ledger.unverified()] == ["R1"]
  assert "R1 -> verified" in ledger.apply(None, [{"id": "r1", "status": "verified", "note": "recomputed 3.4"}])
  assert not ledger.unverified()
  assert "status is one of" in ledger.apply(None, [{"id": "R2", "status": "done"}])
  assert "recomputed 3.4" in ledger.render() and "recomputed" not in ledger.render(status=False)


def test_write_verbs_keep_the_checker_read_only():
  assert harness.WRITE_VERB.search("close_case") and harness.WRITE_VERB.search("mail_send") and harness.WRITE_VERB.search("create_work_package")
  assert not harness.WRITE_VERB.search("list_cases") and not harness.WRITE_VERB.search("get_document") and not harness.WRITE_VERB.search("search")


def test_prompts_format_without_stray_braces():
  text = prompts.ORIGINATOR.format(workdir="/app", mcp="", scratch="/tmp/ple-work", minutes=360)
  assert "{" not in text and "/tmp/ple-work" in text
  text = prompts.CHECKER.format(workdir="/app", mcp="", scratch="/tmp/ple-work", minutes=60, steps=60)
  assert "{" not in text
  for key, _ in prompts.PLAYBOOK_TRIGGERS:
    assert key in prompts.PLAYBOOKS


def test_lens_renders_pdf_regions_and_images():
  pymupdf = pytest.importorskip("pymupdf")
  from PIL import Image  # pylint: disable=import-outside-toplevel

  doc = pymupdf.open()
  page = doc.new_page(width=1190, height=842)
  page.insert_text((600, 400), "GRID LINE C / 4", fontsize=12)
  data = doc.tobytes()
  payload, mime, text = lens.render(data, "S-201.pdf")
  assert mime == "image/png" and "page 1 of 1" in text and "GRID LINE C / 4" in text
  assert max(Image.open(io.BytesIO(payload)).size) == lens.MAX_SIDE
  payload, _, text = lens.render(data, "S-201.pdf", region=[0.4, 0.4, 0.7, 0.6], grid=True)
  assert "gridlines" in text and "GRID LINE" in text
  _, _, text = lens.render(data, "S-201.pdf", region=[0, 0, 100, 100])
  assert "no text layer in this region" in text
  with pytest.raises(lens.LensError):
    lens.render(data, "S-201.pdf", page=3)
  image = Image.new("RGB", (4000, 3000), "white")
  buf = io.BytesIO()
  image.save(buf, "PNG")
  payload, _, text = lens.render(buf.getvalue(), "sheet.png", region=[1000, 1000, 1400, 1300])
  assert "image 4000 x 3000 px" in text and Image.open(io.BytesIO(payload)).size == (1200, 900)
  with pytest.raises(lens.LensError):
    lens.render(b"PK\x03\x04", "model.docx")


def test_image_aware_token_estimate():
  agent = engine.Agent.__new__(engine.Agent)
  agent.messages = [{"role": "user", "content": [
      {"type": "image_url", "image_url": {"url": "data:image/png;base64," + "A" * 400000}},
      {"type": "text", "text": "caption"}]}]
  assert agent.estimate_prompt_tokens() < 3000


def run_kit(script: str, spec: dict, tmp_path: pathlib.Path) -> dict:
  spec = {**spec, "out": str(tmp_path / f"{script}.out.json")}
  (tmp_path / "spec.json").write_text(json.dumps(spec))
  subprocess.run([sys.executable, str(REPO / "sitekit" / f"{script}.py"), str(tmp_path / "spec.json")], check=True, capture_output=True)
  return json.loads((tmp_path / f"{script}.out.json").read_text())


def test_gate_reads_files_like_a_loader(tmp_path):
  openpyxl = pytest.importorskip("openpyxl")
  root = tmp_path / "proj"
  (root / "output").mkdir(parents=True)
  (root / "work").mkdir()
  (root / "input.txt").write_text("given")
  site = run_kit("probe", {"roots": [str(root)], "scratch_candidates": [str(tmp_path / "scratch")]}, tmp_path)
  baseline = {f["p"]: {"s": f["s"], "m": f["m"]} for f in site["files"]}
  wb = openpyxl.Workbook()
  wb.active.append([1, 2, "=A1+B1"])
  buf = io.BytesIO()
  wb.save(buf)
  with zipfile.ZipFile(root / "output" / "submission.zip", "w") as z:
    z.writestr("pkg/schedule.xlsx", buf.getvalue())
    z.writestr("pkg/basis.md", "# Basis\n\n```json\n{\"a\": 1,}\n```\nTODO finish this\n")
    z.writestr("pkg/geometry.json", "{\"w\": NaN}")
  (root / "output" / "model.ifc").write_text("ISO-10303-21;\nHEADER;\nFILE_SCHEMA(('IFC4'));\nENDSEC;\nDATA;\n#1=IFCWALL();\n")
  (root / "work" / "scratch.py").write_text("x = 1\n")
  (root / "output" / "link.json").symlink_to(root / "input.txt")
  gate = run_kit("gate", {"roots": [str(root)], "baseline": baseline, "expected": ["geometry.json", "register.xlsx"]}, tmp_path)
  block, advise = "\n".join(gate["block"]), "\n".join(gate["advise"])
  assert "submission.zip!pkg/schedule.xlsx: 1 of 1 formula cells have no stored result" in block
  assert "basis.md: fenced ```json block 1 does not parse" in block
  assert "geometry.json: contains NaN/Infinity" in block
  assert "model.ifc: is cut off" in block
  assert "link.json: is a symbolic link" in block
  assert "placeholder text" in advise and "every member sits under one folder (pkg/)" in advise
  assert gate["missing"] == ["register.xlsx"]
  by_path = {pathlib.Path(f["p"]).name: f for f in gate["files"]}
  assert by_path["scratch.py"].get("scratchlike") and not by_path["submission.zip"].get("scratchlike")
  assert "input.txt" not in by_path


def test_probe_builds_a_searchable_register(tmp_path):
  docx = pytest.importorskip("docx")
  root = tmp_path / "record"
  (root / "criteria").mkdir(parents=True)
  (root / "tests").mkdir()
  (root / "tests" / "grader.py").write_text("answer = 42\n")
  d = docx.Document()
  d.add_paragraph("GEOTECHNICAL CRITERIA Revision C")
  d.add_paragraph("This volume is CANCELLED and replaced by Volume 2.")
  table = d.add_table(rows=1, cols=2)
  table.rows[0].cells[0].text, table.rows[0].cells[1].text = "FS bearing", "3.0"
  d.save(root / "criteria" / "Vol1.docx")
  site = run_kit("probe", {"roots": [str(root)], "scratch_candidates": [str(tmp_path / "scratch")]}, tmp_path)
  files = {pathlib.Path(f["p"]).name: f for f in site["files"]}
  assert "grader.py" not in files  # grading material is never surveyed
  entry = files["Vol1.docx"]
  assert {"SUPERSEDED", "CANCELLED"} <= set(entry["flags"]) and entry["title"].startswith("GEOTECHNICAL CRITERIA")
  mirror = pathlib.Path(entry["mirror"]).read_text()
  assert "FS bearing | 3.0" in mirror
  assert (tmp_path / "scratch" / "corpus" / "INDEX.tsv").exists()
