#!/usr/bin/env python3
# Copyright 2026 The plumbline authors
# SPDX-License-Identifier: Apache-2.0
"""Draws the figures the writeup must contain: two from collected run CSVs, two fixed.

    python analysis/figures.py cover -o docs/figures/cover.png
    python analysis/figures.py architecture -o docs/figures/architecture.png
    python analysis/figures.py score-cost analysis/out/*.csv -o docs/figures/score_vs_cost.png
    python analysis/figures.py failures analysis/out/full.csv -o docs/figures/failure_breakdown.png

`score-cost` plots one point per CSV label (a configuration): mean score over
its tasks against mean cost per task. Costs are in US$ when the CSVs carry
`cost_usd` (collect.py --prices), and then the published leaderboard points from
analysis/leaderboard_dev.csv are drawn for reference; otherwise they are in cost
units and no reference points are drawn, because the two are not comparable.

Every number drawn is read from the CSVs. The script refuses to draw a figure
from an empty table.
"""

from __future__ import annotations

import argparse
import collections
import csv
import pathlib

import matplotlib
import matplotlib.ticker

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402  pylint: disable=wrong-import-position
from matplotlib import patches  # noqa: E402  pylint: disable=wrong-import-position

# Palette: slots 1 and 2 of a validated categorical palette (CVD-safe as a pair), neutral inks for the rest.
BLUE, ORANGE = "#257de0", "#f47230"
INK, INK2, GRID, AXIS, REFERENCE = "#191919", "#666666", "#e7e7e7", "#c2c2c2", "#9c9c9c"
HERE = pathlib.Path(__file__).resolve().parent

plt.rcParams.update({
    "font.family": "DejaVu Sans", "font.size": 10, "text.color": INK, "axes.labelcolor": INK2,
    "xtick.color": INK2, "ytick.color": INK2, "axes.edgecolor": AXIS, "axes.spines.top": False,
    "axes.spines.right": False, "figure.facecolor": "white", "axes.facecolor": "white", "savefig.dpi": 200,
})


def read(paths: list[pathlib.Path]) -> list[dict]:
  rows = []
  for path in paths:
    with open(path, newline="") as f:
      rows += list(csv.DictReader(f))
  if not rows:
    raise SystemExit("no rows: run analysis/collect.py on a finished eval/run.py output first")
  return rows


def num(value: str) -> float | None:
  try:
    return float(value)
  except (TypeError, ValueError):
    return None


def place_labels(ax, labels: list[tuple[float, float, str, dict]], marks: list[tuple[float, float]]) -> None:
  """Writes each label beside its point, trying four sides; a label that fits nowhere without covering another
  label or a point is left out (the legend and the CSV still identify it)."""
  fig = ax.figure
  fig.canvas.draw()
  renderer = fig.canvas.get_renderer()
  inside = ax.get_window_extent(renderer)
  taken = []
  dots = [ax.transData.transform(m) for m in marks]
  for x, y, text, style in labels:
    here = ax.transData.transform((x, y))
    for dx, dy, ha, va in ((7, 0, "left", "center"), (-7, 0, "right", "center"), (0, 7, "center", "bottom"),
                           (0, -7, "center", "top")):
      note = ax.annotate(text, (x, y), xytext=(dx, dy), textcoords="offset points", ha=ha, va=va, **style)
      box = note.get_window_extent(renderer).expanded(1.03, 1.25)
      if (box.x0 >= inside.x0 and box.x1 <= inside.x1 and box.y1 <= inside.y1 and box.y0 >= inside.y0
          and not any(box.overlaps(other) for other in taken)
          and not any(box.x0 - 5 <= d[0] <= box.x1 + 5 and box.y0 - 5 <= d[1] <= box.y1 + 5 for d in dots
                      if abs(d[0] - here[0]) + abs(d[1] - here[1]) > 1)):
        taken.append(box)
        break
      note.remove()


def score_cost(args: argparse.Namespace) -> None:
  rows = read(args.csv)
  groups: dict[str, list[dict]] = collections.defaultdict(list)
  for r in rows:
    groups[r["label"]].append(r)
  usd = all(num(r["cost_usd"]) is not None for r in rows if num(r["score"]) is not None and r["input_tokens"])
  key = "cost_usd" if usd else "cost_units_m"
  points = []
  for label, group in groups.items():
    scores = [num(r["score"]) or 0.0 for r in group]
    costs = [num(r[key]) for r in group if num(r[key]) is not None]
    if costs:
      points.append((label, sum(costs) / len(costs), sum(scores) / len(scores), len(group), group[0]["model"]))
  if not points:
    raise SystemExit("the CSVs hold no token usage, so there is no cost to plot")
  fig, ax = plt.subplots(figsize=(9, 5.4))
  labels = [(cost, score, f"{label}  {score:.3f}", dict(fontsize=9, color=INK, fontweight="bold"))
            for label, cost, score, _, _ in sorted(points, key=lambda p: -p[2])]
  marks = [(p[1], p[2]) for p in points]
  if usd:
    with open(HERE / "leaderboard_dev.csv") as f:
      refs = list(csv.DictReader(line for line in f if not line.startswith("#")))
    ours = {p[4].split("/")[-1] for p in points}
    same = [r for r in refs if r["model"] in ours]
    other = [r for r in refs if r["model"] not in ours]
    ax.scatter([float(r["cost_usd"]) for r in other], [float(r["score"]) for r in other], s=36, color=REFERENCE,
               edgecolors="white", linewidths=1, label="published pairs, other models (leaderboard, dev set)", zorder=2)
    if same:
      ax.scatter([float(r["cost_usd"]) for r in same], [float(r["score"]) for r in same], s=44, facecolors="white",
                 edgecolors=INK, linewidths=1.4, label=f"published harnesses on {', '.join(sorted(ours))}", zorder=2)
    marks += [(float(r["cost_usd"]), float(r["score"])) for r in refs]
    labels += [(float(r["cost_usd"]), float(r["score"]), r["harness"], dict(fontsize=8, color=INK)) for r in same]
    best: dict[str, dict] = {}
    for r in other:  # direct-label only the best published pair per other model
      if r["model"] not in best or float(r["score"]) > float(best[r["model"]]["score"]):
        best[r["model"]] = r
    labels += [(float(r["cost_usd"]), float(r["score"]), f"{r['model']} · {r['harness']}",
                dict(fontsize=7.5, color=INK2)) for r in best.values()]
  ax.scatter([p[1] for p in points], [p[2] for p in points], s=70, color=BLUE, edgecolors="white", linewidths=1.5,
             label="plumbline configurations (this repo)", zorder=3)
  ax.set_xscale("log")
  ax.xaxis.set_major_formatter(matplotlib.ticker.FuncFormatter(lambda v, _: f"${v:g}" if usd else f"{v:g}"))
  ax.xaxis.set_minor_formatter(matplotlib.ticker.NullFormatter())
  low, high = min(m[0] for m in marks), max(m[0] for m in marks)
  ax.set_xlim(low / 1.6, high * 2.2)
  ax.set_ylim(0, max(0.7, max(m[1] for m in marks) + 0.08))
  ax.set_xlabel("Mean cost per task (US$, log scale)" if usd else
                "Mean cost per task (million cost units: uncached input + 0.1 x cached + 5 x output tokens; log scale)")
  ax.set_ylabel("Mean score")
  ax.grid(True, color=GRID, linewidth=0.8)
  ax.set_axisbelow(True)
  ax.legend(frameon=False, loc="lower right", fontsize=8.5)
  counts = sorted({p[3] for p in points})
  ax.set_title(f"Score against compute on the public dev set ({'/'.join(map(str, counts))} tasks per point)",
               loc="left", fontsize=12, fontweight="bold")
  fig.tight_layout()
  place_labels(ax, labels, marks)
  save(fig, args.out)


def cause(r: dict) -> str:
  """Why a low-scoring task was low, from what the run recorded."""
  if r["ended"] in ("time", "budget", "silent", "error") or (r["kind"] and r["kind"] not in ("ok", "scored", "measured")
                                                             and num(r["score"]) in (None, 0.0) and not r["ended"]):
    return "run did not reach hand-in"
  if r["delivered"] in ("0",) or (r["expected"] not in ("", "0") and r["missing"] == r["expected"]):
    return "nothing delivered"
  if r["check_critical"] not in ("", "0"):
    return "checker reported a critical defect"
  if r["gate_blocking"] not in ("", "0"):
    return "gate refused an unreadable file"
  return "delivered and accepted, graded low"


def failures(args: argparse.Namespace) -> None:
  rows = [r for r in read(args.csv) if num(r["score"]) is not None]
  label = rows[0]["label"]
  rows = [r for r in rows if r["label"] == label]
  rows.sort(key=lambda r: (r["domain"], -(num(r["score"]) or 0)))
  low = [r for r in rows if (num(r["score"]) or 0) < args.low]
  fig = plt.figure(figsize=(12.5, max(5.5, 0.26 * len(rows) + 1.5)))
  grid = fig.add_gridspec(2, 2, width_ratios=[1.5, 1], height_ratios=[1, 1.9])
  left, right = fig.add_subplot(grid[:, 0]), fig.add_subplot(grid[0, 1])
  names = [f"{r['task']}" + (f"  ({r['domain']})" if r["domain"] else "") for r in rows]
  scores = [num(r["score"]) or 0 for r in rows]
  y = range(len(rows))
  left.barh(list(y), scores, height=0.62, color=BLUE)
  for i, s in enumerate(scores):
    left.text(s + 0.012, i, f"{s:.2f}", va="center", fontsize=8, color=INK)
  left.axvline(args.low, color=AXIS, linewidth=1, linestyle=(0, (4, 3)))
  left.set_yticks(list(y), names, fontsize=8)
  left.invert_yaxis()
  left.set_xlim(0, 1.08)
  left.set_xlabel("Score")
  left.grid(True, axis="x", color=GRID, linewidth=0.8)
  left.set_axisbelow(True)
  mean = sum(scores) / len(scores)
  left.set_title(f"{label}: {len(rows)} dev tasks, mean {mean:.3f}", loc="left", fontsize=12, fontweight="bold")
  order = ["run did not reach hand-in", "nothing delivered", "gate refused an unreadable file",
           "checker reported a critical defect", "delivered and accepted, graded low"]
  counts = collections.Counter(cause(r) for r in low)
  values = [counts.get(k, 0) for k in order]
  right.barh(range(len(order)), values, height=0.5, color=BLUE)
  for i, v in enumerate(values):
    right.text(v + 0.08, i, str(v), va="center", fontsize=9, color=INK)
  right.set_yticks(range(len(order)), order, fontsize=9)
  right.invert_yaxis()
  right.set_xlim(0, max(values + [1]) + 1)
  right.xaxis.set_major_locator(matplotlib.ticker.MaxNLocator(integer=True))
  right.set_xlabel("Tasks")
  right.grid(True, axis="x", color=GRID, linewidth=0.8)
  right.set_axisbelow(True)
  right.set_title(f"The {len(low)} tasks below {args.low:g}: what the run recorded", loc="left", fontsize=12,
                  fontweight="bold", x=-0.75)
  fig.tight_layout()
  save(fig, args.out)


def architecture(args: argparse.Namespace) -> None:
  fig, ax = plt.subplots(figsize=(14.3, 5.8))
  ax.set_xlim(0, 14.3)
  ax.set_ylim(0, 5.8)
  ax.axis("off")

  def box(x, y, w, h, title, lines, model):
    edge = BLUE if model else INK2
    ax.add_patch(patches.FancyBboxPatch((x, y), w, h, boxstyle="round,pad=0.02,rounding_size=0.08", linewidth=1.6,
                                        edgecolor=edge, facecolor="#eef5fd" if model else "#f6f6f6"))
    ax.text(x + 0.14, y + h - 0.27, title, fontsize=10.5, fontweight="bold", color=INK, va="center")
    for i, line in enumerate(lines):
      ax.text(x + 0.14, y + h - 0.60 - 0.27 * i, line, fontsize=8.2, color=INK2, va="center")

  def arrow(x0, y0, x1, y1, text="", side=False):
    ax.annotate("", xy=(x1, y1), xytext=(x0, y0), arrowprops=dict(arrowstyle="-|>", color=INK2, linewidth=1.2))
    if text and side:  # vertical arrow: label to its right
      ax.text(x0 + 0.1, (y0 + y1) / 2, text, fontsize=8, color=INK2, ha="left", va="center")
    elif text:  # horizontal arrow: label above it, inside the gap
      ax.text((x0 + x1) / 2, y0 + 0.1, text, fontsize=8, color=INK2, ha="center", va="bottom")

  top, h, low, lh = 3.3, 1.75, 0.45, 1.95
  x1, x2, x3, x4 = 0.15, 3.95, 7.85, 11.65  # left edges; 0.9 between boxes for the arrow labels
  w1, w2, w3, w4 = 2.9, 3.0, 2.9, 2.5
  mid = top + h / 2
  box(x1, top, w1, h, "1  Survey", ["manifest of every file", "text mirror: grep the whole record",
                                    "document register: revision and", "supersession markers, scans"], False)
  box(x2, top, w2, h, "2  Originate", ["engineer of record: tools, MCP,", "view (page / region / grid),",
                                       "requirement ledger held by harness,", "no-deliverable checkpoints"], True)
  box(x3, top, w3, h, "3  Gate", ["on finish: every new file opened", "as a loader would (docx, xlsx,",
                                  "json, zip members, ifc, py);", "ledger rows left unverified"], False)
  box(x4, top, w4, h, "6  Transmit", ["final message plus the", "files actually on disk;", "always ends with done"],
      False)
  box(x3, low, w3, lh, "4  Independent check", ["new context, read-only", "blind: derives key results first,",
                                                "deliverables locked until then;", "then inspects files, reports",
                                                "findings with evidence"], True)
  box(x2, low, w2, lh, "5  Correct", ["originator tests each finding", "against the governing documents,",
                                      "fixes the files, re-verifies,", "hands in again (gate only)"], True)
  arrow(x1 + w1, mid, x2, mid)
  arrow(x2 + w2, mid + 0.3, x3, mid + 0.3, "finish")
  arrow(x3, mid - 0.4, x2 + w2, mid - 0.4, "defects")
  arrow(x3 + w3, mid, x4, mid, "accepted")
  arrow(x3 + w3 / 2, top, x3 + w3 / 2, low + lh, "clean, first time", side=True)
  arrow(x3, low + lh / 2, x2 + w2, low + lh / 2, "findings")
  arrow(x2 + w2 / 2, low + lh, x2 + w2 / 2, top, "same conversation", side=True)
  ax.text(x1, 5.5, "plumbline: a design-office process around one model", fontsize=13, fontweight="bold", color=INK)
  ax.add_patch(patches.Rectangle((x1, 0.05), 0.22, 0.14, facecolor="#f6f6f6", edgecolor=INK2, linewidth=1.2))
  ax.text(x1 + 0.32, 0.12, "harness code, no model call", fontsize=8.5, color=INK2, va="center")
  ax.add_patch(patches.Rectangle((x1 + 2.9, 0.05), 0.22, 0.14, facecolor="#eef5fd", edgecolor=BLUE, linewidth=1.2))
  ax.text(x1 + 3.22, 0.12, "model conversation", fontsize=8.5, color=INK2, va="center")
  save(fig, args.out)


def cover(args: argparse.Namespace) -> None:
  """A 16:9 title card for the writeup's cover image."""
  fig, ax = plt.subplots(figsize=(9.6, 5.4))
  ax.set_xlim(0, 16)
  ax.set_ylim(0, 9)
  ax.axis("off")
  # the plumb line: a string from the top edge and a bob
  ax.plot([13.9, 13.9], [9, 3.35], color=INK, linewidth=1.4, solid_capstyle="butt")
  ax.add_patch(patches.Polygon([(13.35, 3.35), (14.45, 3.35), (13.9, 1.55)], closed=True, facecolor=BLUE,
                               edgecolor="none"))
  ax.add_patch(patches.Rectangle((13.58, 3.35), 0.64, 0.3, facecolor=BLUE, edgecolor="none"))
  ax.plot([12.4, 15.4], [1.2, 1.2], color=AXIS, linewidth=1.2)
  ax.text(1.0, 5.75, "plumbline", fontsize=44, fontweight="bold", color=INK, va="center")
  ax.text(1.05, 4.45, "A design-office process around one model", fontsize=15, color=INK, va="center")
  ax.text(1.05, 3.55, "survey  ·  originate  ·  gate  ·  independent check  ·  correct  ·  transmit", fontsize=10.5,
          color=INK2, va="center")
  ax.text(1.05, 1.2, "An agent harness for Physical-Engineering's Last Exam", fontsize=10.5, color=INK2, va="center")
  out = args.out
  out.parent.mkdir(parents=True, exist_ok=True)
  fig.savefig(out, dpi=200)
  print(out)


def save(fig, out: pathlib.Path) -> None:
  out.parent.mkdir(parents=True, exist_ok=True)
  fig.savefig(out, bbox_inches="tight")
  print(out)


def main() -> None:
  ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
  sub = ap.add_subparsers(dest="figure", required=True)
  a = sub.add_parser("architecture")
  a.add_argument("-o", "--out", type=pathlib.Path, required=True)
  a.set_defaults(run=architecture)
  c = sub.add_parser("cover")
  c.add_argument("-o", "--out", type=pathlib.Path, required=True)
  c.set_defaults(run=cover)
  s = sub.add_parser("score-cost")
  s.add_argument("csv", nargs="+", type=pathlib.Path)
  s.add_argument("-o", "--out", type=pathlib.Path, required=True)
  s.set_defaults(run=score_cost)
  f = sub.add_parser("failures")
  f.add_argument("csv", nargs="+", type=pathlib.Path)
  f.add_argument("--low", type=float, default=0.3, help="scores below this count as failures (default 0.3)")
  f.add_argument("-o", "--out", type=pathlib.Path, required=True)
  f.set_defaults(run=failures)
  args = ap.parse_args()
  args.run(args)


if __name__ == "__main__":
  main()
