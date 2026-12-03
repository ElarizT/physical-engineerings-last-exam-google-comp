# Runbook: from this repository to a submitted entry

Everything in this repository was built without access to the competition's
models or its gated dataset, so the steps that need them are still open. They
are listed here in order. Commands assume this layout, and that you run them
from the kit folder unless a line says otherwise:

```
~/ple/                 the competition kit (the `ple` folder of google-research/google-research)
~/plumbline/           this repository
~/variants/            ablation and cross-model copies (created in step 5)
~/ple/local.env        keys for local runs (never inside the entry)
```

Machine: Docker with at least 6 CPUs and 16.25 GB of memory for the full dev
set, about 30 GB of disk for images.

## 1. One-time setup

1. Request access to the
   [dataset](https://huggingface.co/datasets/google/physical-engineerings-last-exam)
   while signed in to Hugging Face, and create a read token. Large files are
   served from `us.aws.cdn.hf.co`; allow that host if you work behind an
   allowlist.
2. Install Harbor:

   ```bash
   uv tool install harbor==0.20.0 --with websockets
   ```

3. Start the model proxy in a second terminal. It serves the competition's
   model names from Vertex AI in your own Google Cloud project and bills that
   project:

   ```bash
   gcloud auth application-default login
   ```

   ```bash
   export VERTEXAI_PROJECT=<your project> MODEL_PROXY_KEY=$(openssl rand -hex 24) && kit/model_proxy/start.sh
   ```

4. Write `~/ple/local.env`:

   ```
   MODEL_PROXY_URL=http://localhost:4000
   MODEL_PROXY_KEY=<the key from step 3>
   HF_TOKEN=<your Hugging Face read token>
   ```

   The judge defaults to Claude Opus 5.5 through the same proxy, which is what
   the leaderboard uses.

## 2. Check the entry

```bash
uv run python -m kit check ../plumbline --env-file local.env --cancel-test
```

This builds the bundle in the builder image, starts the server behind the
egress proxy, runs a smoke task and an MCP task, and checks that a cancelled
task still ends in `done`. It was not possible to run
the Docker stages where this repository was written, so treat a failure here as
the first thing to fix. `uv run python -m kit validate ../plumbline` (no
Docker) passes.

## 3. A first look on three tasks

Before spending a full run, try one task of each grading type and read the
transcripts:

```bash
uv run python eval/run.py ../plumbline --env-file local.env --no-export --tasks wind-diaphragm-shear,foundation-strategy,solar-witness-test-package
```

Things to look for in `runs/<run>/attempt1/jobs/dev/<task>__<id>/agent/`:

- the `[plumbline] survey:` line (did the survey find the project files?);
- `gate` refusals: are the reported defects real?
- `[plumbline] check:` findings: did the originator accept or rebut them, and
  was it right?
- the final `plumbline-stats` line: stage timings, token use, `ended`.

## 4. The full dev run (writes `artifacts/`)

```bash
uv run python eval/run.py ../plumbline --env-file local.env
```

Expect several hours of wall time and model spend of the order of the
leaderboard's per-task costs times 29. Then, from the kit folder:

```bash
uv run python -m kit artifacts ../plumbline
```

```bash
git -C ../plumbline add -A && git -C ../plumbline commit -m "Dev-set artifacts"
```

```bash
uv run python -m kit check ../plumbline --env-file local.env
```

`kit check` must end with `ready to submit`. Never edit `artifacts/` by hand.

## 5. Ablations and other models

Each variant is a git worktree of the current commit with a different
`submission.yaml`. Always run variants with `--no-export`.

```bash
python ../plumbline/analysis/variant.py ../variants/bare PLUMB_BARE=1
```

```bash
python ../plumbline/analysis/variant.py ../variants/no-checker PLUMB_CHECKER=0
```

```bash
python ../plumbline/analysis/variant.py ../variants/no-gate PLUMB_GATE=0 PLUMB_CHECKER=0
```

```bash
python ../plumbline/analysis/variant.py ../variants/hydrogen --model google-cloud/gemini-4-hydrogen
```

```bash
uv run python eval/run.py ../variants/bare --env-file local.env --no-export
```

Recommended order, most informative first:

| Variant | Question it answers |
|---|---|
| `bare` | What does the whole process add over the plain tool loop, and at what cost? |
| `no-checker` | Is the independent check worth roughly a quarter more compute? |
| `no-gate` (checker off too) | How many points come from the deterministic stages alone? |
| `hydrogen`, `carbon`, `claude-opus-5-5` | Does the gain carry to other models (rubric: generalizability)? |
| `COMPACT_AT_TOKENS=80000`, `PLUMB_REVIEW_SHARE=0.15`, `PLUMB_BUDGET_UNITS=<n>` | The cost end of the score-cost curve |

A single run is noisy: the paper reports a run-to-run range of about 15 points
on individual configurations. Compare variants task by task, and repeat the two
or three that matter before drawing a conclusion. If the checker does not pay
for itself on the dev set, submit with `PLUMB_CHECKER: "0"`; the prize ranking
is on the score-cost frontier.

## 6. Tables and figures

From `~/plumbline`. Create `analysis/prices.json` with your project's Vertex AI
prices in US$ per million tokens, for example
`{"gemini-4-neon": {"input": 0, "cached": 0, "output": 0}}` with the real
values filled in. Without `--prices` costs are reported in token-based cost
units and the published leaderboard points are not drawn.

```bash
python analysis/collect.py ../ple/runs/plumbline-<time> --label full --kit ../ple --prices analysis/prices.json -o analysis/out/full.csv
```

```bash
python analysis/collect.py ../ple/runs/plumbline-bare-<time> --label bare --kit ../ple --prices analysis/prices.json -o analysis/out/bare.csv
```

```bash
python analysis/figures.py score-cost analysis/out/*.csv -o docs/figures/score_vs_cost.png
```

```bash
python analysis/figures.py failures analysis/out/full.csv -o docs/figures/failure_breakdown.png
```

```bash
python analysis/figures.py architecture -o docs/figures/architecture.png
```

`docs/figures/cover.png` (from `python analysis/figures.py cover -o docs/figures/cover.png`)
is a plain title card for the writeup's cover image.

The failure figure sorts low-scoring tasks by what the run itself recorded
(never reached hand-in, nothing delivered, and so on). That is a first cut, not
the analysis: for the writeup, open the transcripts of the tasks in "delivered
and accepted, graded low" and say what actually went wrong.

## 7. Writeup and submission

1. Fill the marked places in [`WRITEUP.md`](WRITEUP.md) from the CSVs and your
   reading of the transcripts. Keep it under 2,000 words.
2. Commit and push; note the 40-character commit SHA (`git rev-parse HEAD`).
3. On Kaggle, create the Writeup: paste the text, attach a cover image and the
   three figures, add the repository URL and the commit SHA, and submit before
   the deadline.

## If something goes wrong

| Symptom | Where to look |
|---|---|
| `kit check` build fails | `install` in `submission.yaml`; the pins in `requirements.txt` |
| A task ends with `error` instead of `done` | `serve.log` in the trial folder; the harness is meant never to do this, so it is a bug worth an issue |
| Runs end with `ended: "time"` | The stage timings in `plumbline-stats` show where the time went; if it is the check, lower `PLUMB_REVIEW_SHARE` |
| The model endpoint refuses images | The run continues text-only (`vision: false` in the stats); set `PLUMB_LENS=0` to skip the attempt |
| The checker's findings are mostly wrong | Run the `no-checker` variant and compare; the checker is optional by design |
