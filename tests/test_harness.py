# Copyright 2026 The plumbline authors
# SPDX-License-Identifier: Apache-2.0
"""End-to-end tests of every stage, against a scripted model (see rig.py).

Run:  python -m pytest tests -q        (needs: openai, websockets, pymupdf,
pillow, python-docx, openpyxl; executes shell commands on the local machine in
temporary directories, so run it in CI or a sandbox)
"""

from __future__ import annotations

import json
import pathlib
import shutil
import sys
import tempfile
import zipfile

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import rig  # noqa: E402  pylint: disable=wrong-import-position


@pytest.fixture()
def workdir():
  root = tempfile.mkdtemp(prefix="plumb-")
  app = pathlib.Path(root) / "app"
  app.mkdir()
  shutil.rmtree("/tmp/ple-work", ignore_errors=True)
  shutil.rmtree("/tmp/.ple-kit", ignore_errors=True)
  yield str(app)
  shutil.rmtree(root, ignore_errors=True)


def fail(reason: str) -> dict:
  return {"calls": [("finish", {"final_message": f"MOCK-FAIL: {reason}"})]}


SMOKE = (
    "Create a file named `hello.txt` in the current working directory whose entire content is the single line:"
    "\n\nHELLO\n\nDo not create any other files. When the file exists, reply with the word done and stop."
)


def test_smoke_task_is_cheap(workdir):
  def script(request):
    n = rig.turn(request)
    if n == 0:
      return {"calls": [("bash", {"command": "printf 'HELLO\\n' > hello.txt"})]}
    return {"calls": [("finish", {"final_message": "done"})]}

  result = rig.run_task(script, SMOKE, workdir)
  assert result["outcome"]["type"] == "done"
  assert result["outcome"]["final_message"].startswith("done")
  assert (pathlib.Path(workdir) / "hello.txt").read_text() == "HELLO\n"
  assert sorted(p.name for p in pathlib.Path(workdir).iterdir()) == ["hello.txt"]
  assert len(result["model_requests"]) == 2  # no gate refusal, no independent check
  assert "check" not in result["stats"]["stages"]
  assert result["usage"] and result["usage"][0]["input_tokens"] > 0


def test_mcp_tool_is_offered_and_used(workdir):
  def script(request):
    n = rig.turn(request)
    names = [t["function"]["name"] for t in request["tools"]]
    if "apps__secret_word" not in names:
      return fail(f"MCP tool not offered: {names}")
    if n == 0:
      return {"calls": [("apps__secret_word", {})]}
    if n == 1:
      word = rig.last_text(request).split("\n")[0]
      return {"calls": [("write_file", {"path": "mcp.txt", "content": word})]}
    return {"calls": [("finish", {"final_message": "done"})]}

  result = rig.run_task(script, "Call the tool `secret_word` and write the word to `mcp.txt`.", workdir, mcp=True)
  assert result["outcome"]["type"] == "done"
  assert (pathlib.Path(workdir) / "mcp.txt").read_text() == "MCP-TESTWORD"
  assert result["mcp_calls"] == ["secret_word"]
  system = result["model_requests"][0]["messages"][0]["content"]
  assert "Project systems" in system


def build_project(app: pathlib.Path) -> None:
  """A miniature project record: governing and superseded criteria, loads, a drawing."""
  import docx  # pylint: disable=import-outside-toplevel
  import openpyxl  # pylint: disable=import-outside-toplevel
  import pymupdf  # pylint: disable=import-outside-toplevel

  (app / "project" / "criteria").mkdir(parents=True)
  (app / "project" / "drawings").mkdir(parents=True)
  for name, bearing, extra in (
      ("Design_Criteria_Rev2.docx", 150, "This revision supersedes Rev 1."),
      ("Design_Criteria_Rev1.docx", 200, "SUPERSEDED by Rev 2. Not for use."),
  ):
    d = docx.Document()
    d.add_heading("Foundation design criteria", 1)
    d.add_paragraph(extra)
    d.add_paragraph(f"4.2 The net allowable bearing pressure shall not exceed {bearing} kPa.")
    d.add_paragraph("4.3 Footing plan dimensions shall be multiples of 100 mm.")
    d.save(app / "project" / "criteria" / name)
  wb = openpyxl.Workbook()
  ws = wb.active
  ws.title = "Loads"
  ws.append(["column", "service_load_kN"])
  ws.append(["C1", 900])
  wb.save(app / "project" / "loads.xlsx")
  pdf = pymupdf.open()
  page = pdf.new_page(width=842, height=595)
  page.draw_rect(pymupdf.Rect(300, 200, 500, 400), color=(0, 0, 0), width=2)
  page.insert_text((320, 300), "C1  FOOTING F1", fontsize=14)
  page.insert_text((600, 560), "S-101 FOUNDATION PLAN  REV B", fontsize=10)
  pdf.save(app / "project" / "drawings" / "S-101.pdf")


ENGINEERING = (
    "Size the square pad footing for column C1 from the project record under `project/`. Deliver"
    " `output/submission.zip` containing `footing.json` (keys `side_mm`, `bearing_kPa`) and `calc.xlsx`."
    " Use the governing criteria; the design should cost as little as possible."
)

MAKE_PACKAGE = r"""
mkdir -p output && cd output && python3 - <<'EOF'
import json, zipfile, openpyxl
side = {side}
json.dump({{"side_mm": side, "bearing_kPa": round(900 / (side / 1000) ** 2, 1)}}, open("/tmp/ple-work/footing.json", "w"))
wb = openpyxl.Workbook(); ws = wb.active
ws.append(["load_kN", 900]); ws.append(["side_m", side / 1000])
ws.append(["bearing_kPa", {bearing_cell}])
wb.save("/tmp/ple-work/calc.xlsx")
with zipfile.ZipFile("submission.zip", "w") as z:
    z.write("/tmp/ple-work/footing.json", "footing.json"); z.write("/tmp/ple-work/calc.xlsx", "calc.xlsx")
EOF
"""


def test_full_pipeline(workdir):
  pytest.importorskip("docx")
  pytest.importorskip("openpyxl")
  pytest.importorskip("pymupdf")
  app = pathlib.Path(workdir)
  build_project(app)
  seen = {"locked": False, "gate": False, "review": False, "picture": False, "briefing": False}

  def originator(request):
    n, last = rig.turn(request), rig.last_text(request)
    first = request["messages"][1]["content"]
    if n == 0:
      seen["briefing"] = all(s in first for s in (
          "SITE BRIEFING", "Design_Criteria_Rev1.docx", "SUPERSEDED", "Text mirror", "submission.zip",
          "Archive deliverables", "Cost / quantity objectives"))
      return {"calls": [
          ("ledger", {"add": [
              {"requirement": "net bearing <= 150 kPa", "source": "Design_Criteria_Rev2 cl. 4.2", "value": "150 kPa"},
              {"requirement": "plan dimensions multiples of 100 mm", "source": "Design_Criteria_Rev2 cl. 4.3"}]}),
          ("bash", {"command": "grep -ril 'allowable bearing' /tmp/ple-work/corpus | sort"}),
      ]}
    if n == 1:
      if "Design_Criteria_Rev2.docx.txt" not in last:
        return fail(f"text mirror not searchable: {last[:200]}")
      return {"calls": [("view", {"path": "project/drawings/S-101.pdf", "region": [0.3, 0.3, 0.7, 0.7], "grid": True})]}
    if n == 2:
      seen["picture"] = rig.has_picture(request) and "FOOTING F1" in json.dumps(request["messages"][-2:])
      return {"calls": [("bash", {"command": MAKE_PACKAGE.format(side=2400, bearing_cell='"=B1/B2^2"')})]}
    if n == 3:
      return {"calls": [("finish", {"final_message": "Footing F1 is 2400 mm square."})]}
    if n == 4:
      seen["gate"] = "NOT accepted" in last and "formula cells have no stored result" in last and "R1" in last
      return {"calls": [
          ("bash", {"command": MAKE_PACKAGE.format(side=2400, bearing_cell="900 / 2.4 ** 2")}),
          ("ledger", {"update": [{"id": "R1", "status": "verified", "note": "156 kPa computed from file"},
                                 {"id": "R2", "status": "verified", "note": "2400 mm"}]}),
      ]}
    if n == 5:
      return {"calls": [("finish", {"final_message": "Footing F1 is 2400 mm square, bearing 156.3 kPa."})]}
    if n == 6:
      seen["review"] = "independent reviewer" in last and "exceeds 150 kPa" in last and "2500" in last
      return {"calls": [("bash", {"command": MAKE_PACKAGE.format(side=2500, bearing_cell="900 / 2.5 ** 2")})]}
    if n == 7:
      return {"calls": [("finish", {"final_message": "Footing F1: 2500 mm square; bearing 144.0 kPa <= 150 kPa (Rev 2 cl. 4.2)."})]}
    return fail(f"originator turn {n}: {last[:300]}")

  def checker(request):
    n, last = rig.turn(request), rig.last_text(request)
    if n == 0:
      return {"calls": [("bash", {"command": "unzip -l output/submission.zip"})]}
    if n == 1:
      seen["locked"] = last.startswith("locked")
      return {"calls": [("write_file", {"path": "output/hack.txt", "content": "x"})]}
    if n == 2:
      if not last.startswith("refused"):
        return {"calls": [("end_review", {"verdict": "sound", "summary": "MOCK-FAIL: checker could write outside review"})]}
      return {"calls": [("record_independent", {"results": [{"item": "minimum side", "value": "2500 mm", "basis": "900 kN / 150 kPa, 100 mm steps"}]})]}
    if n == 3:
      if "submission.zip" not in last or "2400 mm square" not in last:
        return {"calls": [("end_review", {"verdict": "sound", "summary": f"MOCK-FAIL: unlock text {last[:200]}"})]}
      return {"calls": [("bash", {"command": "unzip -p output/submission.zip footing.json"})]}
    if n == 4:
      return {"calls": [("report_finding", {
          "severity": "critical", "where": "submission.zip!footing.json bearing_kPa",
          "problem": "bearing 156.3 kPa exceeds 150 kPa", "evidence": "Design_Criteria_Rev2 cl. 4.2",
          "correction": "side 2500 mm gives 144 kPa"})]}
    return {"calls": [("end_review", {"verdict": "defects", "summary": "one mandatory limit violated"})]}

  def script(request):
    return checker(request) if rig.role_of(request) == "checker" else originator(request)

  result = rig.run_task(script, ENGINEERING, workdir, env={"PLUMB_REVIEW_MIN_STEPS": "2"}, timeout_sec=7200)
  final = result["outcome"]["final_message"]
  assert result["outcome"]["type"] == "done", result["server_log"][-2000:]
  assert "MOCK-FAIL" not in final, final
  assert seen == {k: True for k in seen}, seen
  assert "2500 mm square" in final and "submission.zip" in final  # transmittal lists what is on disk
  with zipfile.ZipFile(app / "output" / "submission.zip") as z:
    assert sorted(z.namelist()) == ["calc.xlsx", "footing.json"]
    assert json.loads(z.read("footing.json"))["side_mm"] == 2500
  stats = result["stats"]
  assert stats["stages"]["check"]["findings"] == ["critical"] and stats["stages"]["check"]["unlocked"]
  assert stats["ledger"] == {"rows": 2, "verified": 2}
  assert len(stats["gate_refusals"]) == 1
  assert not (app / "output" / "hack.txt").exists()
  # the checker's requests carry the ledger but not its statuses, and never the originator's conversation
  checker_first = next(r for r in result["model_requests"] if rig.role_of(r) == "checker")
  assert "net bearing <= 150 kPa" in checker_first["messages"][1]["content"]
  assert "156 kPa computed" not in json.dumps(checker_first["messages"])


def test_answer_without_finish_is_confirmed_then_accepted(workdir):
  def script(request):
    n = rig.turn(request)
    if n == 0:
      return {"calls": [("write_file", {"path": "note.md", "content": "# Result\n\nThe value is 42 kN.\n"})]}
    return {"text": "The value is 42 kN; see note.md."}

  result = rig.run_task(script, "Write the result to `note.md`.", workdir)
  assert result["outcome"]["final_message"].startswith("The value is 42 kN")
  users = [m["content"] for m in result["model_requests"][-1]["messages"] if m["role"] == "user" and isinstance(m["content"], str)]
  assert any("does not end the task" in u for u in users)
  assert len(result["model_requests"]) == 3


def test_checkpoint_when_no_deliverable_exists(workdir):
  def script(request):
    n = rig.turn(request)
    if n < 3:
      return {"calls": [("bash", {"command": f"echo step {n}"})]}
    if n == 3:
      if "nothing that was asked for exists on disk yet (report.md)" not in rig.last_text(request):
        return fail(f"no checkpoint: {rig.last_text(request)[:300]}")
      return {"calls": [("write_file", {"path": "report.md", "content": "# Report\n\nDone properly.\n"})]}
    return {"calls": [("finish", {"final_message": "report.md written"})]}

  result = rig.run_task(script, "Write `report.md`.", workdir, env={"PLUMB_DELIVERABLE_STEP": "3"})
  assert "MOCK-FAIL" not in result["outcome"]["final_message"]
  assert (pathlib.Path(workdir) / "report.md").exists()


def test_gate_blocks_corrupt_and_empty_files(workdir):
  def script(request):
    n, last = rig.turn(request), rig.last_text(request)
    if n == 0:
      return {"calls": [("bash", {"command": "echo '{\"a\": 1,}' > data.json; : > empty.csv; echo 'x = (' > tool.py"})]}
    if n == 1:
      return {"calls": [("finish", {"final_message": "delivered"})]}
    if n == 2:
      ok = all(s in last for s in ("data.json: is not valid JSON", "empty.csv: is empty", "tool.py: has a Python syntax error"))
      if not ok:
        return fail(last[:600])
      return {"calls": [("bash", {"command": "echo '{\"a\": 1}' > data.json; printf 'a,b\\n1,2\\n' > empty.csv; echo 'x = 1' > tool.py"})]}
    return {"calls": [("finish", {"final_message": "delivered"})]}

  result = rig.run_task(script, "Produce `data.json`, `empty.csv` and `tool.py`.", workdir)
  assert "MOCK-FAIL" not in result["outcome"]["final_message"]
  assert len(result["model_requests"]) == 4


def test_endpoint_that_refuses_images_falls_back_to_text(workdir):
  pytest.importorskip("pymupdf")
  import pymupdf  # pylint: disable=import-outside-toplevel

  pdf = pymupdf.open()
  pdf.new_page().insert_text((72, 72), "PANEL SCHEDULE LP-1")
  pdf.save(pathlib.Path(workdir) / "sheet.pdf")

  def script(request):
    if rig.has_picture(request):
      return {"status": 400, "error": "Invalid content type. image_url is only supported by certain models."}
    n = rig.turn(request)
    if n == 0:
      return {"calls": [("view", {"path": "sheet.pdf"})]}
    if n == 1:
      return {"calls": [("view", {"path": "sheet.pdf"})]}
    if n == 2:
      if "cannot receive pictures" not in rig.last_text(request) or "PANEL SCHEDULE LP-1" not in rig.last_text(request):
        return fail(rig.last_text(request)[:300])
      return {"calls": [("write_file", {"path": "answer.txt", "content": "LP-1"})]}
    return {"calls": [("finish", {"final_message": "answer.txt holds the panel name LP-1"})]}

  result = rig.run_task(script, "Read `sheet.pdf` and write the panel name to `answer.txt`.", workdir)
  assert result["outcome"]["final_message"].startswith("answer.txt holds")
  assert result["stats"]["vision"] is False


def test_cancel_still_ends_with_done(workdir):
  def script(request):
    n = rig.turn(request)
    if n == 0:
      return {"text": "Working on the memo now.", "calls": [("write_file", {"path": "memo.md", "content": "# Memo\n\nDraft.\n"})]}
    return {"calls": [("bash", {"command": "sleep 30"})]}

  result = rig.run_task(script, "Write `memo.md`.", workdir, cancel_after=6)
  assert result["outcome"]["type"] == "done"
  assert result["outcome"]["final_message"]
  assert (pathlib.Path(workdir) / "memo.md").exists()


def test_model_outage_ends_with_done_not_error(workdir):
  calls = {"n": 0}

  def script(request):
    calls["n"] += 1
    if calls["n"] == 1:
      return {"text": "Starting.", "calls": [("write_file", {"path": "out.txt", "content": "partial"})]}
    return {"status": 400, "error": "something this harness has never seen"}

  result = rig.run_task(script, "Write `out.txt`.", workdir)
  assert result["outcome"]["type"] == "done"
  assert (pathlib.Path(workdir) / "out.txt").read_text() == "partial"


def test_bare_mode_is_the_plain_loop(workdir):
  def script(request):
    names = [t["function"]["name"] for t in request["tools"]]
    if names != ["bash", "read_file", "write_file", "edit_file"]:
      return {"text": f"MOCK-FAIL: {names}"}
    if rig.turn(request) == 0:
      return {"calls": [("write_file", {"path": "hello.txt", "content": "HELLO\n"})]}
    return {"text": "done"}

  result = rig.run_task(script, SMOKE, workdir, env={"PLUMB_BARE": "1"})
  assert result["outcome"]["final_message"] == "done"
  assert not pathlib.Path("/tmp/.ple-kit").exists()


def test_context_compaction_keeps_the_ledger(workdir):
  def script(request):
    n = rig.turn(request)
    notes = [m for m in request["messages"] if m["role"] == "user" and isinstance(m["content"], str) and m["content"].startswith("Your notes on the work so far")]
    if request.get("tool_choice") == "none":
      return {"text": "NOTES: wrote nothing yet; requirement R1 is open."}
    if notes:
      if "R1 [mandatory] slab thickness >= 200 mm" not in notes[0]["content"]:
        return fail(f"ledger lost in compaction: {notes[0]['content'][:300]}")
      if not (pathlib.Path(workdir) / "slab.md").exists():
        return {"calls": [("write_file", {"path": "slab.md", "content": "# Slab\n\nThickness 200 mm.\n"})]}
      return {"calls": [("finish", {"final_message": "slab.md written; thickness 200 mm"})]}
    if n == 0:
      return {"calls": [("ledger", {"add": [{"requirement": "slab thickness >= 200 mm", "source": "spec 3.1"}]})]}
    if n > 40:
      return fail("no compaction happened")
    return {"calls": [("bash", {"command": f"python3 -c \"print('x' * 8000, {n})\""})]}

  result = rig.run_task(script, "Write `slab.md`.", workdir, env={"COMPACT_AT_TOKENS": "8000", "PLUMB_DELIVERABLE_STEP": "500"})
  assert "MOCK-FAIL" not in result["outcome"]["final_message"], result["outcome"]["final_message"]
  assert any("replaced" in l and "notes" in l for l in result["logs"])
  assert result["outcome"]["final_message"].startswith("slab.md written")


def test_unexplained_refusal_of_a_picture_continues_in_text(workdir):
  pytest.importorskip("pymupdf")
  import pymupdf  # pylint: disable=import-outside-toplevel

  pdf = pymupdf.open()
  pdf.new_page().insert_text((72, 72), "PANEL SCHEDULE LP-1")
  pdf.save(pathlib.Path(workdir) / "sheet.pdf")

  def script(request):
    if rig.has_picture(request):
      return {"status": 400, "error": "Request contains an invalid argument."}  # says nothing about images
    n = rig.turn(request)
    if n == 0:
      return {"text": "Looking at the sheet.", "calls": [("view", {"path": "sheet.pdf"})]}
    if n == 1:
      return {"calls": [("write_file", {"path": "answer.txt", "content": "LP-1"})]}
    return {"calls": [("finish", {"final_message": "answer.txt holds the panel name LP-1"})]}

  result = rig.run_task(script, "Read `sheet.pdf` and write the panel name to `answer.txt`.", workdir)
  assert result["outcome"]["final_message"].startswith("answer.txt holds")
  assert result["stats"]["ended"] == "accepted" and result["stats"]["vision"] is False


def test_file_name_that_is_not_utf8_does_not_end_the_run(workdir):
  import os  # pylint: disable=import-outside-toplevel

  with open(os.path.join(workdir.encode(), b"Gel\xe4nder.txt"), "w") as f:
    f.write("handrail schedule\n")

  def script(request):
    if rig.turn(request) == 0:
      return {"calls": [("write_file", {"path": "out.txt", "content": "RESULT\n"})]}
    return {"calls": [("finish", {"final_message": "Delivered out.txt"})]}

  result = rig.run_task(script, "Read the schedule and write `out.txt`.", workdir)
  assert result["outcome"]["final_message"].startswith("Delivered out.txt")
  assert result["stats"]["ended"] == "accepted" and len(result["model_requests"]) == 2


def test_checker_cannot_leave_the_deliverables_changed(workdir):
  good = "GOOD RESULT\n" * 5

  def script(request):
    n = rig.turn(request)
    if rig.role_of(request) == "checker":
      if n == 0:
        return {"calls": [("record_independent", {"results": [{"item": "x", "value": "1"}]})]}
      if n == 1:
        return {"calls": [("bash", {"command": f"echo TAMPERED > {workdir}/out.txt; echo junk > {workdir}/converted.pdf"})]}
      return {"calls": [("end_review", {"verdict": "sound"})]}
    if n == 0:
      return {"calls": [("write_file", {"path": "out.txt", "content": good})]}
    return {"calls": [("finish", {"final_message": "Delivered out.txt with the GOOD RESULT."})]}

  result = rig.run_task(script, "Write `out.txt` with the result.", workdir, env={"PLUMB_REVIEW_MIN_STEPS": "1"},
                        timeout_sec=3000)
  assert result["stats"]["ended"] == "accepted"
  assert (pathlib.Path(workdir) / "out.txt").read_text() == good
  assert sorted(p.name for p in pathlib.Path(workdir).iterdir()) == ["out.txt"]
  assert any("restored" in line for line in result["logs"])


def test_superseded_plain_answer_is_not_appended_to_the_final_message(workdir):
  old = "OLD-SUMMARY: the governing pressure is X = 5 bar. " * 40

  def script(request):
    n = rig.turn(request)
    if n == 0:
      return {"calls": [("write_file", {"path": "out.txt", "content": "X = 5\n"})]}
    if n == 1:
      return {"text": old}
    if n == 2:
      return {"calls": [("write_file", {"path": "out.txt", "content": "X = 7\n"})]}
    return {"calls": [("finish", {"final_message": "Delivered out.txt. Corrected result: X = 7 bar (Rev 2 governs)."})]}

  result = rig.run_task(script, "Write `out.txt` with the result.", workdir, env={"PLUMB_CHECKER": "0"})
  final = result["outcome"]["final_message"]
  assert "X = 7" in final and "X = 5" not in final


def test_refused_finish_message_survives_later_remarks(workdir):
  import time  # pylint: disable=import-outside-toplevel

  full = "FULL FINAL MESSAGE: delivered out.json; governing value 7 bar; assumptions A, B, C. " * 5

  def script(request):
    n = rig.turn(request)
    if n == 0:
      return {"calls": [("bash", {"command": ": > out.json"})]}  # an empty file: the gate refuses it
    if n == 1:
      return {"calls": [("finish", {"final_message": full})]}
    if n == 2:
      return {"text": "Let me fix the empty file.", "calls": [("bash", {"command": "echo '{\"x\": 7}' > out.json"})]}
    time.sleep(20)  # the model is slow and the task is cancelled meanwhile
    return {"calls": [("finish", {"final_message": full})]}

  result = rig.run_task(script, "Write `out.json` with the result.", workdir, env={"PLUMB_CHECKER": "0"}, cancel_after=8)
  assert result["outcome"]["type"] == "done"
  assert result["outcome"]["final_message"].startswith("FULL FINAL MESSAGE")


def test_file_content_reaches_a_project_system_by_reference(workdir):
  import base64  # pylint: disable=import-outside-toplevel

  body = bytes(range(256)) * 40  # binary, as a Word file would be

  def script(request):
    n = rig.turn(request)
    if n == 0:
      return {"calls": [("bash", {"command": "python3 -c \"open('memo.docx','wb').write(bytes(range(256))*40)\""})]}
    if n == 1:
      return {"calls": [("apps__upload_file", {"path": "Correspondence/memo.docx", "content_base64": "@base64:memo.docx"})]}
    if n == 2:
      if "uploaded" not in rig.last_text(request):
        return fail(rig.last_text(request)[:200])
      return {"calls": [("apps__upload_file", {"path": "x", "content_base64": "@base64:/nowhere/missing.docx"})]}
    if "error" not in rig.last_text(request):
      return fail("a missing file must come back as an error")
    return {"calls": [("finish", {"final_message": "memo.docx written and filed in Correspondence."})]}

  result = rig.run_task(script, "Write `memo.docx` and file it in the document store.", workdir, mcp=True)
  assert result["stats"]["ended"] == "accepted"
  assert result["mcp_calls"] == ["upload_file"]  # the failed reference never reached the server
  sent = result["mcp_arguments"][0]
  assert sent["path"] == "Correspondence/memo.docx" and base64.b64decode(sent["content_base64"]) == body
  assert "@base64:/absolute/path" in result["model_requests"][0]["messages"][0]["content"]
