# plumbline

An agent harness for [Physical-Engineering's Last Exam](https://www.kaggle.com/competitions/physical-engineerings-last-exam)
that works the way a design office does.

An engineer's package is not trusted because its author is good. It is trusted
because of the process around the author: a document register before any
calculation, a list of binding requirements, an independent check by someone
who did not do the work, and a transmittal check before anything leaves the
office. plumbline builds that process around one model.

![Architecture](docs/figures/architecture.png)

| | |
|---|---|
| Model | `google-cloud/gemini-4-neon` (OpenAI Chat Completions, streaming) |
| Protocol | v1, over the kit's `taskbridge.py` |
| Dependencies | `openai`, `websockets`, `pymupdf`, `pillow` (pinned in `requirements.txt`) |
| Licence | Apache-2.0 |

> **Status of the numbers.** This repository was built without access to the
> competition's models, so no task has been run end to end and no dev-set score
> is claimed anywhere in it until `artifacts/` has been produced by
> `eval/run.py` ([`docs/RUNBOOK.md`](docs/RUNBOOK.md) lists the commands). The
> stages that need no model were run on the project files of all 29 dev tasks;
> see [Checked against the dev projects](#checked-against-the-dev-projects).

## Why this shape

The benchmark paper and the public trajectories point at the same thing: these
models rarely fail for lack of engineering knowledge. They fail on process.

- About a quarter of published runs score zero, and fewer than half satisfy
  every hard constraint of their task. Checks-graded tasks multiply the outcome
  term by a gate on hard constraints, so one missed requirement costs most of
  the task.
- In the Pi + Claude Opus runs published with the submission template, two of
  the zero-score tasks ended with no deliverable on disk at all: one stopped on
  a mid-task remark, one ran out of steps while still analysing.
- The record is adversarial in the way real project files are: superseded
  revisions, scanned sheets, a requirement stated once in an appendix.

So the harness spends its effort where the points are lost: knowing what is in
the record, keeping the binding requirements in view for six hours, making sure
a readable deliverable exists, and having the work checked by someone who has
not seen the answer.

## The six stages

**1. Survey** (`sitekit/probe.py`, no model call). One script runs inside the
task container and returns a manifest of every project file, extracts the text
of each PDF, Word, Excel, PowerPoint and e-mail file into a scratch "text
mirror" that `grep` can search in one call, and builds a document register:
page counts, which PDFs are scans with no text layer, and which file names or
first pages carry a superseded, cancelled, draft or revision mark. The model
starts with this briefing instead of spending its first thirty calls on `ls`
and `pdftotext`.

**2. Originate** (`harness.py: Worker.drive`). The model works as engineer of
record with the kit engine's tools (`bash`, `read_file`, `write_file`,
`edit_file`, MCP) plus three of its own:

- `view` renders a page of a drawing or scan as an image, optionally a zoomed
  region with a coordinate grid, so dimensions can be read from sheets that have
  no text layer (`lens.py`). If the endpoint refuses images the run continues
  with text only.
- `requirements` is a ledger the harness holds outside the conversation: each
  binding requirement with its source, then how it was verified. It is
  re-attached after every context compaction, so a requirement recorded in
  minute five is still in view in hour five.
- `finish` is the only way to hand in. A plain-text answer is not accepted as an
  ending until the model confirms it.
- File references in project-system calls. The applications take a document as
  a base64 string, which no model can type for a Word file. The model writes
  `@base64:/path/to/file` (or `@text:`) as the argument and the harness, which
  can read the container, sends the file's content.

Deterministic checkpoints run between steps: a reminder when no deliverable
exists after 40 steps, a loop detector, a low-time warning that switches the
goal to "write the best deliverable you can now", and an optional cost budget.

**3. Gate** (`sitekit/gate.py`, no model call). On `finish`, every file created
or changed since the survey is opened the way a loader would open it: Word and
Excel parts parsed, formulas without cached values reported, JSON parsed and
searched for `NaN`, every member of a zip checked, IFC header and trailer, Python
syntax, leftover placeholders such as `TODO` or `[insert ...]`, files left in
scratch folders, and file names the instruction asked for that do not exist.
Defects go back to the model as a refusal. Refusals are bounded (twice for
unreadable files, once for advisories), so the gate can never trap a run.

**4. Independent check** (`harness.py: Run.review`). A second conversation with
the same model, started from nothing but the task and the survey. It is
read-only: file writes are confined to its own scratch folder, it may call a
project-system tool only when the tool's name says it reads, and the harness
keeps a copy of the originator's files and puts them back if the check changed
anything. It is *blind first*: the deliverables are locked until it has
recorded its own values for the results it considers decisive. Only then may it
open the files, compare, and report findings with evidence and a severity. The
check runs once, is skipped for tasks finished in under 15 steps or with less
than 22 minutes left, and is capped at a quarter of the task's time.

**5. Correct.** The findings return to the originator's conversation, which
still holds the full context. It is told to test each finding against the
governing documents rather than accept it, fix the files, and hand in again
(gate only, no second check).

**6. Transmit.** The final message is the model's own summary plus a list of
the files the harness actually found on disk. Whatever happens (time-out,
cancellation, a model outage, an exception in any stage) the run ends with
`done` and the best message available, because the deliverables on disk are
still graded.

## What is new here

- **Blind-first checking with a locked deliverable.** Reviewers that read the
  answer first tend to agree with it. Here the lock is enforced by the harness,
  not requested in a prompt.
- **A requirement ledger outside the context window**, surviving compaction and
  feeding the gate ("three requirements are still unverified").
- **A loader-level deliverable gate** that runs inside the task container with
  the container's own Python, so "the file opens" is checked where the grader
  will open it.
- **A survey with a text mirror and a supersession register** before the first
  model call.
- **File contents by reference** in calls to project systems, so that "file the
  memo in the document store" is one tool call instead of an impossible one.
- **Every stage is a flag and fails open**, so each one's contribution and cost
  can be measured rather than asserted.

## Checked against the dev projects

The survey and the gate need no model, so they were run directly on the project
files of the 29 dev tasks (1,600 files; graders and reference files were not
downloaded or read).

| | |
|---|---|
| Survey time per task | median 1.5 s, slowest 6.1 s |
| Documents mirrored to text | 1,231 |
| Gate run over every input file as if it were a deliverable | 0 files reported unreadable, 67 advisories (4 %) |

Reading the real instructions and files changed the design in these ways:

- **Live formulas.** One brief requires formulas that its reviewer recalculates,
  and 19 genuine input workbooks hold formulas without stored results. "A
  formula has no cached value" is therefore advice that defers to the request,
  not a defect.
- **Status markers.** Current standards routinely say what they supersede, so a
  marker is taken from the file name (the file's own status) or, as a question,
  from the document's opening lines; the active form "supersedes" is ignored.
- **Linked roots.** Task images link `/filesystem` and `/app/files` to each
  other. Roots are resolved before walking so nothing is listed twice.
- **Prefixed tool names.** The application gateway prefixes every tool with its
  application, so the checker's read-only rule looks for the verb anywhere in
  the name, and allows a SQL tool for a single `SELECT`.
- **Filing a document.** Briefs ask for the memo to be filed in the document
  store, whose upload tool takes base64 content; hence the file references
  described under stage 2.
- **Where, not just what.** Briefs name the deliverable with a path inside a
  project folder while the shell starts one level up; the gate now says when a
  file with the right name is not at the path the request gives.

## Settings

All are environment variables read at start-up; set them under `env:` in
`submission.yaml`. `analysis/variant.py` creates a copy of the entry with
different settings for ablation runs.

| Variable | Default | Effect |
|---|---|---|
| `PLUMB_BARE` | `0` | `1` runs the kit engine's plain tool loop: the baseline for ablations |
| `PLUMB_SURVEY`, `PLUMB_LENS`, `PLUMB_LEDGER`, `PLUMB_GATE`, `PLUMB_CHECKER`, `PLUMB_GUARDS`, `PLUMB_PLAYBOOKS` | `1` | Switch one stage or tool off |
| `PLUMB_MAX_STEPS` | `600` | Step limit for the originator |
| `PLUMB_DELIVERABLE_STEP` | `40` | First no-deliverable checkpoint |
| `PLUMB_REVIEW_MIN_STEPS` | `15` | Tasks finished in fewer steps are not checked |
| `PLUMB_REVIEW_STEPS` / `PLUMB_REVIEW_SHARE` | `60` / `0.25` | Step and time caps of the check |
| `PLUMB_BUDGET_UNITS` | `0` (off) | Cost budget in units of uncached input + 0.1 x cached input + 5 x output tokens |
| `PLUMB_VIEW_PX` | `1568` | Longest side of a rendered view |
| `COMPACT_AT_TOKENS` | `150000` | Prompt size at which the conversation is compacted |
| `REASONING_EFFORT`, `MAX_OUTPUT_TOKENS` | engine defaults | Passed to the model |

## Layout

```
serve.py            entry point: taskbridge.run(harness.solve)
harness.py          the six stages
prompts.py          every instruction the model sees
engine.py           model loop, tools, compaction (adapted from the kit's custom-openai sample)
taskbridge.py       protocol v1 client (the kit's, unchanged)
lens.py             page and region rendering for `view`
sitekit/            scripts pushed into the task container: probe.py (survey), gate.py (gate)
tests/              local protocol-v1 evaluator, scripted model and MCP stubs, 35 tests
analysis/           run collection, the writeup's figures, ablation variants
docs/               RUNBOOK.md (how to produce results), WRITEUP.md (writeup draft), figures/
```

## Run it

```bash
python -m pip install -r requirements.txt -r tests/requirements.txt
```

```bash
python -m pytest tests -q
```

The tests start the real server and drive it with a local evaluator, a scripted
model endpoint and an MCP stub; no key is needed. To run against the benchmark,
follow [`docs/RUNBOOK.md`](docs/RUNBOOK.md).

## Fair play

- The harness never branches on a task's identity. Playbook notes are selected
  only by generic signals in the instruction and the container (a `.docx` is
  asked for, an MCP server is attached), and all of them are in `prompts.py`.
- It does not read graders, reference solutions or its own `artifacts/`. The
  survey skips folders named `tests`, `graders`, `solutions` or `oracle`, also
  when the task text names one.
- It calls only the declared model endpoint: no search, no provider-hosted
  tools, no other host.
- It keeps nothing between tasks. Scratch files live in the task container; the
  end-of-run log line holds counts and timings only, no task content.
- `artifacts/` is written only by `eval/run.py`.

## Attribution

`taskbridge.py` is copied unchanged, and `engine.py` is adapted, from the
[competition kit](https://github.com/google-research/google-research/tree/master/ple)
(Copyright 2026 Google LLC, Apache-2.0). The changes to `engine.py` are listed
at the top of that file. Everything else is original to this repository and
released under the same licence.
