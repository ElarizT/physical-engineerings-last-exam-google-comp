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


def test_status_markers_tell_the_file_name_from_the_text(tmp_path):
  root = tmp_path / "rec"
  root.mkdir()
  (root / "Basis_of_Design_Rev1_SUPERSEDED.md").write_text("Basis of Design (Rev. 1)\n")
  (root / "UFC_3-220-01N_Foundation_2005_CANCELLED.txt").write_text("UFC 3-220-01N\n")
  (root / "Basis_of_Design_Rev3.md").write_text("Basis of Design (Rev. 3)\nThis revision supersedes Rev. 1.\n")
  (root / "Memo.md").write_text("MEMO\nDRAFT - not for construction\n")
  site = run_kit("probe", {"roots": [str(root)], "scratch_candidates": [str(tmp_path / "scratch")]}, tmp_path)
  flags = {pathlib.Path(f["p"]).name: set(f.get("flags") or []) for f in site["files"]}
  assert "SUPERSEDED" in flags["Basis_of_Design_Rev1_SUPERSEDED.md"]
  assert "CANCELLED" in flags["UFC_3-220-01N_Foundation_2005_CANCELLED.txt"]
  # the current revision says what it supersedes: that must not mark IT
  assert not {"SUPERSEDED", "SUPERSEDED?"} & flags["Basis_of_Design_Rev3.md"]
  assert "DRAFT?" in flags["Memo.md"]


def test_gate_says_when_a_deliverable_is_not_where_the_request_names_it(tmp_path):
  root = tmp_path / "ws"
  (root / "proj" / "output").mkdir(parents=True)
  (root / "output").mkdir()
  (root / "output" / "submission.zip").write_bytes(b"PK\x05\x06" + b"\0" * 18)  # written relative to the wrong folder
  want = str(root / "proj" / "output" / "submission.zip")
  gate = run_kit("gate", {"roots": [str(root)], "baseline": {}, "expected": [want]}, tmp_path)
  assert gate["missing"] == [] and any("no file is at that location" in a for a in gate["advise"])
  (root / "proj" / "output" / "submission.zip").write_bytes(b"PK\x05\x06" + b"\0" * 18)
  gate = run_kit("gate", {"roots": [str(root)], "baseline": {}, "expected": [want]}, tmp_path)
  assert not any("no file is at that location" in a for a in gate["advise"])
  assert harness.expected_names("Write `output/submission.zip`. The path is `/w/proj/output/submission.zip`.", set()) == [
      "/w/proj/output/submission.zip"]


def test_expected_names_are_outputs_not_inputs():
  text = (
      "Read `task.md` first. Use Checklist_A.pdf through Checklist_F.pdf. Write `output/submission.zip` containing"
      " exactly: 1. **`foundation_geometry.json`** 2. `design_basis.md`. Save it as Memo_Item051_BlockC.docx."
  )
  text += " A .docx is a zip with `word/document.xml` and `[Content_Types].xml` inside."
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
  assert "submission.zip!pkg/schedule.xlsx: 1 of 1 formula cells have no stored result" in advise  # advice: may be wanted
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
  # the words are in the opening lines, not in the file name: passed on as questions
  assert {"SUPERSEDED?", "CANCELLED?"} <= set(entry["flags"]) and entry["title"].startswith("GEOTECHNICAL CRITERIA")
  mirror = pathlib.Path(entry["mirror"]).read_text()
  assert "FS bearing | 3.0" in mirror
  assert (tmp_path / "scratch" / "corpus" / "INDEX.tsv").exists()


def test_checker_may_call_only_tools_whose_name_says_they_read():
  # gateways prefix the application's name, so the verb is not the first word
  for name in ("get_case", "listDocuments", "search-mail", "tracker__find_work_packages", "read_sheet", "count_rows",
               "apps__mail_list_mails", "apps__tracker_mcp_get_me", "apps__sheets_v2_read_tab",
               "apps__calendar_v2_check_availability"):
    assert harness.reads_only(name), name
  for name in ("createCase", "sendMessage", "create-case", "record_determination", "file_document", "notify_owner",
               "publish_report", "issue_rfi", "resolve_case", "complete_task", "get_and_delete_draft", "close_case",
               "apps__mail_send_mail", "apps__docs_v2_find_and_replace", "apps__docs_v2_list_formatting",
               "apps__sheets_v2_export_to_csv", "apps__code_run_shell", "apps__docs_v2_comments", "apps__mail_mail"):
    assert not harness.reads_only(name), name
  assert harness.reads_only("anything", {"annotations": {"readOnlyHint": True}})
  assert not harness.reads_only("get_x", {"annotations": {"readOnlyHint": False}})
  sql = "apps__db_execute_sql"
  assert not harness.reads_only(sql) and not harness.reads_only(sql, None, {})
  assert harness.reads_only(sql, None, {"query": "SELECT id, status FROM cases WHERE id = 3;"})
  assert not harness.reads_only(sql, None, {"query": "select 1; drop table cases"})
  assert not harness.reads_only(sql, None, {"query": "UPDATE cases SET status = 'closed'"})


def test_undecodable_names_are_made_sendable():
  odd = "Gel\udce4nder.txt"  # a Latin-1 byte the container could not decode
  assert harness.scrub("Gel\udcc3\udca4nder.txt") == "Geländer.txt"  # UTF-8 bytes read under the C locale
  cleaned = harness.scrub({"files": [{"p": odd}], odd: 1})
  json.dumps(cleaned).encode("utf-8")
  cleaned["files"][0]["p"].encode("utf-8")
  assert harness.scrub("plain") == "plain" and harness.scrub(7) == 7


def test_grading_folders_named_in_the_task_are_not_surveyed(tmp_path):
  roots = harness.survey_roots("/app", "Your work is checked by /tests/test_outputs.py; inputs are in /data/in/.")
  assert roots == ["/app", "/filesystem", "/data"]
  (tmp_path / "tests").mkdir()
  (tmp_path / "tests" / "expected.md").write_text("REFERENCE ANSWER\n")
  (tmp_path / "proj" / "solution").mkdir(parents=True)
  (tmp_path / "proj" / "solution" / "key.txt").write_text("x")
  (tmp_path / "proj" / "in.txt").write_text("given")
  site = run_kit("probe", {"roots": [str(tmp_path / "tests"), str(tmp_path / "proj")],
                           "scratch_candidates": [str(tmp_path / "scratch")]}, tmp_path)
  assert [pathlib.Path(f["p"]).name for f in site["files"]] == ["in.txt"]
  assert site["off_limits"] == [str(tmp_path / "proj" / "solution")]


def test_gate_does_not_blame_the_run_for_what_was_there(tmp_path):
  root = tmp_path / "proj"
  (root / "docs").mkdir(parents=True)
  (root / "docs" / "spec_rev3.txt").write_text("spec")
  (root / "docs" / "spec_latest.txt").symlink_to(root / "docs" / "spec_rev3.txt")
  site = run_kit("probe", {"roots": [str(root)], "scratch_candidates": [str(tmp_path / "scratch")]}, tmp_path)
  assert site["links"] == [str(root / "docs" / "spec_latest.txt")]
  baseline = {f["p"]: {"s": f["s"], "m": f["m"]} for f in site["files"]}
  (root / "out.json").write_text('{"note": "margin is Infinity for the unloaded case, NaN never"}')
  with zipfile.ZipFile(root / "calc.xlsx", "w") as z:  # as Excel stores a formula whose result is ""
    z.writestr("[Content_Types].xml", "<Types/>")
    z.writestr("xl/workbook.xml", "<workbook/>")
    z.writestr("xl/worksheets/sheet1.xml", '<worksheet><sheetData><row r="1"><c r="A1"><v>2</v></c>'
               '<c r="B1" t="str"><f>IF(A1&gt;5,"big","")</f><v></v></c></row></sheetData></worksheet>')
  gate = run_kit("gate", {"roots": [str(root)], "baseline": baseline, "links": site["links"], "expected": []}, tmp_path)
  assert gate["block"] == []
  assert sorted(pathlib.Path(f["p"]).name for f in gate["files"]) == ["calc.xlsx", "out.json"]
  # a survey that stopped at its file limit: only files written after it began are this run's
  (root / "old_input.dat").write_text("was always here")
  future = site["clock_ms"] + 3_600_000
  gate = run_kit("gate", {"roots": [str(root)], "baseline": {}, "links": site["links"], "expected": [],
                          "partial_since_ms": future}, tmp_path)
  assert gate["files"] == [] and gate["deleted"] == []


def test_text_mirror_keeps_text_around_tracked_deletions(tmp_path):
  root = tmp_path / "rec"
  root.mkdir()
  body = (
      '<w:document><w:body>'
      '<w:p><w:pPr><w:rPr><w:del w:id="1" w:author="a"/></w:rPr></w:pPr><w:r><w:t>FIRST design pressure 16 bar.</w:t></w:r></w:p>'
      '<w:p><w:r><w:t>SECOND governs.</w:t></w:r><w:del w:id="2"><w:r><w:delText>OLD 10 bar</w:delText></w:r></w:del></w:p>'
      '<w:p><w:r><w:t>THIRD.</w:t></w:r></w:p></w:body></w:document>')
  with zipfile.ZipFile(root / "tracked.docx", "w") as z:
    z.writestr("word/document.xml", body)
  site = run_kit("probe", {"roots": [str(root)], "scratch_candidates": [str(tmp_path / "scratch")]}, tmp_path)
  mirror = pathlib.Path(site["files"][0]["mirror"]).read_text()
  assert "FIRST design pressure 16 bar." in mirror and "SECOND governs." in mirror and "THIRD." in mirror
  assert "OLD 10 bar" not in mirror


def test_lens_refuses_a_sheet_too_large_to_decode():
  pytest.importorskip("PIL")
  from PIL import Image  # pylint: disable=import-outside-toplevel
  buf = io.BytesIO()
  Image.new("1", (20000, 13000), 1).save(buf, "TIFF", compression="group4")
  with pytest.raises(lens.LensError, match="too large to open here"):
    lens.render(buf.getvalue(), "A0.tif", 1, None, False)
  buf = io.BytesIO()
  Image.new("1", (9000, 6000), 1).save(buf, "TIFF", compression="group4")
  payload, mime, text = lens.render(buf.getvalue(), "A1.tif", 1, None, False)
  assert payload and mime in ("image/png", "image/jpeg") and "9000 x 6000" in text


def test_roots_that_are_links_into_each_other_are_walked_once(tmp_path):
  # as in the task images: /filesystem is a link to /app/files, and the working directory is inside it
  app = tmp_path / "app"
  (app / "files" / "proj" / "input").mkdir(parents=True)
  (app / "files" / "proj" / "input" / "A-101.txt").write_text("sheet")
  (app / "files" / "shared.txt").write_text("shared")
  (tmp_path / "filesystem").symlink_to(app / "files")
  roots = [str(app / "files" / "proj"), str(tmp_path / "filesystem"), str(app)]
  site = run_kit("probe", {"roots": roots, "scratch_candidates": [str(tmp_path / "scratch")]}, tmp_path)
  assert sorted(f["p"] for f in site["files"]) == [
      str(app / "files" / "proj" / "input" / "A-101.txt"), str(tmp_path / "filesystem" / "shared.txt")]
  baseline = {f["p"]: {"s": f["s"], "m": f["m"]} for f in site["files"]}
  gate = run_kit("gate", {"roots": roots, "baseline": baseline, "links": site["links"], "expected": []}, tmp_path)
  assert gate["files"] == [] and gate["deleted"] == []
  (tmp_path / "filesystem" / "proj" / "out.txt").write_text("result")  # written through the link
  gate = run_kit("gate", {"roots": roots, "baseline": baseline, "links": site["links"], "expected": ["out.txt"]}, tmp_path)
  assert [f["p"] for f in gate["files"]] == [str(app / "files" / "proj" / "out.txt")] and gate["missing"] == []
