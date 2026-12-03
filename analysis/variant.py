#!/usr/bin/env python3
# Copyright 2026 The plumbline authors
# SPDX-License-Identifier: Apache-2.0
"""Makes a variant of this entry for an ablation or a cross-model run.

    python analysis/variant.py ../variants/no-checker PLUMB_CHECKER=0
    python analysis/variant.py ../variants/bare PLUMB_BARE=1
    python analysis/variant.py ../variants/hydrogen --model google-cloud/gemini-4-hydrogen

The variant is a git worktree of the current commit with only `submission.yaml`
changed: the name, optionally the model, and the given settings added to `env:`.
Run it with `eval/run.py <variant> --no-export`, so that only the entry you
submit ever writes an `artifacts/` folder. Remove it with
`git worktree remove --force <variant>`.
"""

from __future__ import annotations

import argparse
import pathlib
import re
import subprocess

REPO = pathlib.Path(__file__).resolve().parent.parent


def main() -> None:
  ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
  ap.add_argument("target", type=pathlib.Path, help="folder to create (outside this repository)")
  ap.add_argument("settings", nargs="*", metavar="NAME=VALUE", help="environment settings for the harness")
  ap.add_argument("--model", help="model_api for the variant, e.g. google-cloud/gemini-4-hydrogen")
  ap.add_argument("--name", help="entry name (default: plumbline-<folder name>)")
  args = ap.parse_args()
  pairs = []
  for item in args.settings:
    key, sep, value = item.partition("=")
    if not sep or not re.fullmatch(r"[A-Z][A-Z0-9_]*", key) or '"' in value or "\\" in value:
      ap.error(f"not NAME=VALUE: {item}")
    pairs.append((key, value))
  target = args.target.resolve()
  if REPO in target.parents or target == REPO:
    ap.error("put the variant outside this repository")
  subprocess.run(["git", "-C", str(REPO), "worktree", "add", "--detach", str(target), "HEAD"], check=True)
  path = target / "submission.yaml"
  text = path.read_text()
  name = args.name or f"plumbline-{target.name}"
  text, n = re.subn(r"(?m)^name:.*$", f"name: {name}", text, count=1)
  if n != 1:
    raise SystemExit("submission.yaml has no name: line")
  if args.model:
    text, n = re.subn(r"(?m)^model_api:.*$", f"model_api: {args.model}", text, count=1)
    if n != 1:
      raise SystemExit("submission.yaml has no model_api: line")
  if pairs:
    keys = re.findall(r"(?m)^(\w+):", text)
    if not keys or keys[-1] != "env":  # env: is the last block of this entry's file; keep it that way
      text = text.rstrip("\n") + "\nenv:\n"
    for key, value in pairs:
      text = re.sub(rf"(?m)^  {key}:.*\n", "", text)
      text = text.rstrip("\n") + f'\n  {key}: "{value}"\n'
  path.write_text(text)
  print(f"{target}: {name}" + (f", {args.model}" if args.model else "") +
        "".join(f", {k}={v}" for k, v in pairs))


if __name__ == "__main__":
  main()
