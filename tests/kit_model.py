# Copyright 2026 The plumbline authors
# SPDX-License-Identifier: Apache-2.0
"""A scripted model endpoint for running `kit check` without a real model.

It answers the kit's connectivity probe, its smoke task and its MCP task the way
a competent model would, which exercises the real build, the serve container,
the egress proxy and the protocol end to end:

    python tests/kit_model.py 4010 &
    # in a copy of this repo whose submission.yaml says
    #   model_api: openai-compatible/mock-model
    MODEL_API_KEY=test uv run python -m kit check <copy> --model-base-url http://host.docker.internal:4010/v1
"""

import sys
import time

import rig


def script(request):
  tools = [t["function"]["name"] for t in request.get("tools") or []]
  if "finish" not in tools:  # the kit's connectivity probe, or the bare loop
    return {"text": "ok"}
  results = rig.tool_results(request)
  secret = next((t for t in tools if t.endswith("secret_word")), None)
  task = request["messages"][1]["content"]
  task = task if isinstance(task, str) else str(task)
  if "mcp.txt" in task and secret:
    if not results:
      return {"calls": [(secret, {})]}
    if len(results) == 1:
      return {"calls": [("write_file", {"path": "mcp.txt", "content": results[0].split("\n")[0].strip()})]}
    return {"calls": [("finish", {"final_message": "done"})]}
  if "memo.md" in task:  # the kit's --cancel-test task: keep working until cancelled
    if not results:
      return {"text": "Drafting the memo.", "calls": [("write_file", {"path": "memo.md", "content": "# Cooling plant sizing\n\nDraft.\n"})]}
    return {"calls": [("bash", {"command": "sleep 20; wc -c memo.md"})]}
  if not results:
    return {"calls": [("bash", {"command": "printf 'HELLO\\n' > hello.txt"})]}
  return {"calls": [("finish", {"final_message": "done"})]}


if __name__ == "__main__":
  stub = rig.ModelStub(script, host="0.0.0.0", port=int(sys.argv[1]) if len(sys.argv) > 1 else 4010)
  print(f"scripted model on :{stub.port}", flush=True)
  while True:
    time.sleep(3600)
