#!/usr/bin/env python3
# Copyright 2026 The plumbline authors
# SPDX-License-Identifier: Apache-2.0
"""Flattens one or more `eval/run.py` output folders into a CSV, one row per task.

    python analysis/collect.py runs/plumbline-2026... [more runs] \
        --label full --kit ../google-research/ple --prices analysis/prices.json -o analysis/out/full.csv

Scores, statuses, runtimes and token counts come from the run's `results.json`
(written by the competition kit). The harness's own per-stage record comes from
the `plumbline-stats` log line it sends at the end of every task, found in the
trial's protocol transcript. Nothing is estimated: a field that a run did not
record is left empty.

`--prices` is optional: a JSON object {"<model>": {"input": $, "cached": $,
"output": $}} in US$ per million tokens. Without it, cost is reported in the
harness's cost units (uncached input + 0.1 x cached input + 5 x output tokens).
"""

from __future__ import annotations

import argparse
import csv
import json
import pathlib
import re

FIELDS = [
    "label", "run", "harness", "model", "task", "domain", "grading", "score", "status", "kind", "minutes",
    "input_tokens", "cached_tokens", "output_tokens", "cost_units_m", "cost_usd", "ended", "steps", "delivered",
    "expected", "missing", "gate_refusals", "gate_blocking", "check_ran", "check_critical", "check_major",
    "check_minor", "check_verdict", "check_minutes", "ledger_rows", "ledger_verified", "survey_files", "vision",
]


def dev_set(kit: pathlib.Path | None) -> dict[str, dict[str, str]]:
  """Task id -> {domain, grading} from the kit's eval/dev_set.yaml (no YAML library needed)."""
  out: dict[str, dict[str, str]] = {}
  if not kit or not (kit / "eval" / "dev_set.yaml").exists():
    return out
  current = None
  for line in (kit / "eval" / "dev_set.yaml").read_text().splitlines():
    m = re.match(r"\s*-\s+id:\s*(\S+)", line)
    if m:
      current = out.setdefault(m.group(1), {})
      continue
    m = re.match(r"\s+(domain|grading):\s*(.+)", line)
    if m and current is not None:
      current[m.group(1)] = m.group(2).strip().replace(" engineering", "")
  return out


def harness_stats(run: pathlib.Path, trial: str) -> dict:
  """The plumbline-stats record of one trial, or {}."""
  folder = run / trial / "agent" if trial else None
  if not folder or not folder.is_dir():
    return {}
  for path in sorted(folder.glob("*.txt")) + sorted(folder.glob("*.log")):
    try:
      text = path.read_text(errors="replace")
    except OSError:
      continue
    at = text.rfind("plumbline-stats ")
    if at < 0:
      continue
    raw = text[at + len("plumbline-stats "):at + 20000]
    for candidate in (raw, raw.replace('\\"', '"').replace("\\\\", "\\")):
      try:
        return json.JSONDecoder().raw_decode(candidate)[0]
      except ValueError:
        continue
  return {}


def rows(run: pathlib.Path, label: str, tasks: dict, prices: dict) -> list[dict]:
  results = json.loads((run / "results.json").read_text())
  model = str(results.get("model") or "")
  price = prices.get(model) or prices.get(model.split("/")[-1]) or {}
  out = []
  for t in results.get("tasks") or []:
    tokens = t.get("tokens") or {}
    tin, tcache, tout = (int(tokens.get(k) or 0) for k in ("input", "cache", "output"))
    stats = harness_stats(run, t.get("trial") or "")
    check = (stats.get("stages") or {}).get("check") or {}
    findings = check.get("findings") or []
    refusals = stats.get("gate_refusals") or []
    usd = ""
    if price and (tin or tout):
      usd = round(((tin - tcache) * price["input"] + tcache * price.get("cached", price["input"]) + tout * price["output"]) / 1e6, 3)
    out.append({
        "label": label or run.name,
        "run": run.name,
        "harness": results.get("submission", ""),
        "model": model,
        "task": t.get("id", ""),
        "domain": (tasks.get(t.get("id")) or {}).get("domain", ""),
        "grading": (tasks.get(t.get("id")) or {}).get("grading", ""),
        "score": t.get("score", ""),
        "status": t.get("status", ""),
        "kind": t.get("kind", ""),
        "minutes": round(t["seconds"] / 60, 1) if t.get("seconds") else "",
        "input_tokens": tin or "",
        "cached_tokens": tcache or "",
        "output_tokens": tout or "",
        "cost_units_m": round(((tin - tcache) + 0.1 * tcache + 5 * tout) / 1e6, 3) if (tin or tout) else "",
        "cost_usd": usd,
        "ended": stats.get("ended", ""),
        "steps": stats.get("steps", ""),
        "delivered": stats.get("delivered", ""),
        "expected": stats.get("expected", ""),
        "missing": stats.get("missing", ""),
        "gate_refusals": len(refusals) if stats else "",
        "gate_blocking": sum(1 for r in refusals if r.get("block")) if stats else "",
        "check_ran": int(bool(check)) if stats else "",
        "check_critical": findings.count("critical") if check else "",
        "check_major": findings.count("major") if check else "",
        "check_minor": findings.count("minor") if check else "",
        "check_verdict": check.get("verdict", ""),
        "check_minutes": round(check["sec"] / 60, 1) if check.get("sec") else "",
        "ledger_rows": (stats.get("ledger") or {}).get("rows", ""),
        "ledger_verified": (stats.get("ledger") or {}).get("verified", ""),
        "survey_files": ((stats.get("stages") or {}).get("survey") or {}).get("files", ""),
        "vision": stats.get("vision", ""),
    })
  return out


def main() -> None:
  ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
  ap.add_argument("runs", nargs="+", type=pathlib.Path)
  ap.add_argument("--label", default="", help="name of this configuration in the figures (default: the run folder)")
  ap.add_argument("--kit", type=pathlib.Path, help="checkout of google-research/ple (for discipline and grading type)")
  ap.add_argument("--prices", type=pathlib.Path)
  ap.add_argument("-o", "--out", type=pathlib.Path, required=True)
  args = ap.parse_args()
  tasks = dev_set(args.kit)
  prices = json.loads(args.prices.read_text()) if args.prices else {}
  table = [r for run in args.runs for r in rows(run, args.label, tasks, prices)]
  args.out.parent.mkdir(parents=True, exist_ok=True)
  with open(args.out, "w", newline="") as f:
    writer = csv.DictWriter(f, fieldnames=FIELDS)
    writer.writeheader()
    writer.writerows(table)
  scored = [float(r["score"]) for r in table if r["score"] != ""]
  print(f"{args.out}: {len(table)} task rows from {len(args.runs)} run(s); mean score {sum(scored) / max(1, len(scored)):.3f}")


if __name__ == "__main__":
  main()
