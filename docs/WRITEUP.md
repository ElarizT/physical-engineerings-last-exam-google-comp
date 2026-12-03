<!--
DRAFT for the Kaggle Writeup (limit 2,000 words; this draft is about 1,350 before results).
Every ⟦FILL: ...⟧ marks a number or finding that must come from your own runs
(docs/RUNBOOK.md). Do not submit while any marker remains, and delete any claim
your runs do not support. Sections 1, 2 and 6 describe the code as it is; the
others are written as hypotheses to confirm or replace.
-->

# plumbline: a design-office process around one model

**Model:** Gemini 4 Neon · **Repository:** ⟦FILL: URL⟧ · **Commit:** ⟦FILL: 40-character SHA⟧

## 1. The failure we designed against

Engineering firms do not trust a calculation because its author is talented.
They trust it because of the process around the author: a document register, a
list of binding requirements, an independent check, a transmittal review. We
asked whether the same process, built in code around a single model, moves the
score on Physical-Engineering's Last Exam.

The evidence that process is the bottleneck was public before we wrote a line:

- The benchmark paper reports that only 41.3% of items satisfy every hard
  constraint, and 23.2% of runs score zero. On checks-graded tasks the outcome
  term is multiplied by a hard-constraint gate, so one missed requirement costs
  most of the task.
- In the Pi + Claude Opus trajectories shipped with the submission template,
  two tasks scored zero with no deliverable on disk: one run stopped on a
  mid-task remark, the other was still analysing when its steps ran out.
- The same model scores between 0.515 and 0.599 on the dev set depending only
  on the harness around it (public leaderboard, Gemini 4 Neon).

None of these is a gap in engineering knowledge. They are a lost requirement,
a missing file, a stale revision, an unchecked number.

## 2. The harness

![Architecture](figures/architecture.png)

Six stages; three never call the model.

**Survey (code).** A script runs in the task container and returns a manifest,
a text mirror of every PDF, Word, Excel and e-mail file that `grep` can search
in one call, and a document register flagging scans and superseded, cancelled
or draft documents. *Why:* a general agent spends its opening on discovery and
still misses the appendix that carries the binding clause. *Alternative
rejected:* retrieval over embeddings needs a second model or a large download;
`grep` over a mirror is exact, free and auditable.

**Originate (model).** The model works with shell, file and MCP tools plus
three additions. `view` renders a drawing page or a zoomed, gridded region as
an image, because several tasks hide their dimensions in sheets with no text
layer. `requirements` is a ledger held by the harness, not the context: each
binding requirement, its source, and later how it was verified. It is
re-attached after every compaction. `finish` is the only way to hand in; a
plain-text stop is challenged once, which closes the "stopped mid-task"
failure. And because the project's document store takes uploads as base64,
which no model can type for a Word file, the model passes `@base64:/path` and
the harness sends the bytes. Deterministic checkpoints catch loops, a missing deliverable after 40
steps, and low time.

**Gate (code).** On `finish`, every new or changed file is opened as a loader
would open it, inside the task container: Office parts parsed, uncached
formulas, JSON with `NaN`, each zip member, IFC framing, Python syntax,
placeholders, files left in scratch, names the instruction asked for that do
not exist, and ledger rows never verified. *Why code and not a prompt:* "does
the workbook open" has a right answer; asking a model costs tokens and gets it
wrong sometimes.

**Independent check (model, new context).** A second conversation with the
same model starts from the task and the survey only. It is read-only, and it
is blind first: the harness locks the deliverables until the checker has
recorded its own values for the results it judges decisive. Then it opens the
files, compares, and reports findings with evidence and severity. *Why blind:*
a reviewer who reads the answer first anchors on it; an enforced lock makes
the second derivation independent in fact. *Why the same model:* the entry
must declare one model, and the independence that matters is of context, not
of weights.

**Correct (model).** Findings return to the originator, which still holds the
whole context and is told to test each finding against the governing documents
rather than obey it. The check runs once; the corrected package passes the gate
only.

**Transmit (code).** The final message is the model's summary plus the files
actually found on disk. Every exit path (time-out, cancel, outage, a bug in any
stage) ends in `done`, because deliverables on disk are still graded. Every
stage fails open.

**Checked on real records before any model call.** The survey and the gate ran
on the project files of all 29 dev tasks (1,600 files): median 1.5 s per
survey, and the gate reported no genuine input file as unreadable. That
exercise changed the design. A brief that requires live spreadsheet formulas
made "formula without a cached value" advice instead of a defect; current
standards that say what they supersede made us take status markers from file
names, not body text; and briefs that name a deliverable inside a project
folder while the shell starts one level up added a where-is-it check to the
gate.

## 3. Results on the dev set

⟦FILL: one sentence with the headline, e.g. mean score, cost per task, and the
comparison to the plain loop on the same model.⟧

| Configuration | Mean score | Tasks at 0 | Cost / task | Minutes / task |
|---|---|---|---|---|
| Full process | ⟦FILL⟧ | ⟦FILL⟧ | ⟦FILL⟧ | ⟦FILL⟧ |
| No independent check | ⟦FILL⟧ | ⟦FILL⟧ | ⟦FILL⟧ | ⟦FILL⟧ |
| No check, no gate | ⟦FILL⟧ | ⟦FILL⟧ | ⟦FILL⟧ | ⟦FILL⟧ |
| Plain tool loop (`PLUMB_BARE=1`) | ⟦FILL⟧ | ⟦FILL⟧ | ⟦FILL⟧ | ⟦FILL⟧ |

⟦FILL: number of runs per row, and the task-by-task spread between repeated
runs. The paper reports a run-to-run range near 15 points, so state plainly
which differences exceed your own noise and which do not.⟧

## 4. Failure analysis

![Dev-set failure breakdown](figures/failure_breakdown.png)

⟦FILL: for each group in the figure, one or two sentences from the transcripts.
Suggested structure:⟧

- **Did the process failures go away?** ⟦FILL: tasks with no deliverable, or
  ended without hand-in, under the plain loop versus the full process.⟧
- **What the gate caught.** ⟦FILL: count of refusals, the commonest defect, and
  one concrete example (file type and defect, no task content).⟧
- **What the checker caught, and what it got wrong.** ⟦FILL: findings by
  severity; the share the originator accepted; at least one case where the
  checker was wrong and the originator correctly rebutted it, or was misled.⟧
- **What remains.** ⟦FILL: the dominant cause among tasks that were delivered,
  accepted and still graded low, e.g. reading geometry from drawings, a wrong
  governing document, judgement the rubric wanted stated.⟧ These are the
  failures a process cannot fix, and the honest boundary of this approach.

## 5. Does it carry to other models?

The harness contains nothing specific to one model: one OpenAI-compatible
request path, provider quirks handled by the kit's engine, and a text-only
fallback when an endpoint refuses images. We ran the same commit, changing only
`model_api`:

| Model | Plain loop | Full process | Change |
|---|---|---|---|
| Gemini 4 Neon | ⟦FILL⟧ | ⟦FILL⟧ | ⟦FILL⟧ |
| Gemini 4 Hydrogen | ⟦FILL⟧ | ⟦FILL⟧ | ⟦FILL⟧ |
| ⟦FILL: a third model⟧ | ⟦FILL⟧ | ⟦FILL⟧ | ⟦FILL⟧ |

⟦FILL: interpretation. Our expectation, to confirm or discard: the
deterministic stages help weaker models most, because they remove failures
that do not depend on reasoning, while the independent check helps only when
the model is strong enough to produce a correct second derivation.⟧

## 6. Efficiency and scaling

![Score against cost](figures/score_vs_cost.png)

Cost is controlled by design rather than by a cap:

- Three of six stages cost no tokens. The survey replaces a discovery phase
  the model would otherwise pay for on every task.
- The check is conditional: skipped for short tasks, when under 22 minutes
  remain, or when a cost budget is nearly spent, and bounded to a quarter of
  the task's time. It runs once.
- Compaction keeps the ledger and the list of changed files, so a lower
  compaction threshold trades tokens for context without losing requirements.
- One flag per stage gives a family of configurations along the frontier.

⟦FILL: the measured points: which configuration is on the frontier at which
cost, and what the check costs per point gained. If the check is not worth its
cost on your runs, say so and submit without it.⟧

## 7. What did not work, and limits

⟦FILL: at least one thing you tried that hurt or did nothing.⟧ Known limits of
the design: the checker shares the originator's blind spots because it shares
its weights; the gate proves a file opens, not that it is right; and the
requirement ledger is only as good as the model's first reading of the record.

## Reproducing

`docs/RUNBOOK.md` in the repository lists every command: the dev run that
produced `artifacts/`, each ablation, and the scripts that drew these figures
from the runs' own `results.json`.
