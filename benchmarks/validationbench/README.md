# Validation Bench

Measures Daydream on [Validation Bench](https://github.com/greptileai/validation-bench)
v0.1, Greptile's benchmark of 168 merged pull requests labelled with the 1,046 bugs they
introduced. Upstream publishes each pull request as a
[Harbor](https://github.com/harbor-framework/harbor) task. Daydream reviews it in a
sandbox, and upstream's unchanged grader and precision judges score the review.

Unlike this suite's other benchmarks, it doesn't use the suite's own judge. It runs the
same models as the [published results](https://validationbench.com/#results), so Daydream's
scores can be read beside them.

## What the scores mean

- **Recall**: P0 and P1 bugs found, out of all P0 and P1 bugs. Claude Sonnet 5.5 decides
  whether a comment describes a labelled bug.
- **Precision**: comments that name a real bug, out of all comments. A comment that matches
  a labelled bug of any severity counts. Any other counts only when Claude Opus 5.5 (in
  Claude Code) and GPT-6.2 Sol (in Codex) both check the code and agree that it is a real
  P0, P1 or P2 bug in the change.
- **F1**: the harmonic mean of the two.

Counts are pooled over every scored review by upstream's own formulas, in
[`upstream/metrics.py`](upstream/metrics.py).

## Setup

Install the suite with `make setup`, then fetch Validation Bench at its pin and install
its judge. The judge needs a later Harbor than this suite, so it gets its own environment
in `.cache/validation-bench-judge`:

```sh
make validation-bench-source
```

Set these where you start the commands below. API use is billed to them:

| Variable | Used by |
|---|---|
| `OPENROUTER_API_KEY` | The default Pi reviewer |
| `ANTHROPIC_API_KEY` | The grader, and the Claude Code judge |
| `OPENAI_API_KEY` | The Codex judge |

The review can reach only its model's API, and the grader and judges only theirs. The
Anthropic and OpenAI keys never enter the review container.

## Generate a catalog

```sh
.venv/bin/python -m benchmarks.validationbench.convert --output artifacts/validationbench/<fresh-catalog>
```

This writes all 168 tasks. Add `--task <name>` (repeatable) to generate only some, and
`--build <build.json>` to review with a [candidate build](../reviewbench/README.md#compare-builds-over-rounds)
instead of the pin. Each task's image fetches its pull request from GitHub when Harbor
first builds it.

## Run

Try one pull request first, then score it as [below](#judge-and-compare):

```sh
.venv/bin/harbor run -c experiments/validationbench.yaml -p artifacts/validationbench/<fresh-catalog> \
  -i <task> -k 1 --job-name <pilot-name>
```

A full run is every pull request three times, as in all the published results but
Gemini's, which reviewed each once:

```sh
.venv/bin/harbor run -c experiments/validationbench.yaml -p artifacts/validationbench/<fresh-catalog> \
  -n 4 --job-name <fresh-name>
```

[`experiments/validationbench.yaml`](../../experiments/validationbench.yaml) holds the
settings. Reviews keep upstream's 6,000-second limit. As upstream does, a review that
fails is retried up to twice and is never scored as finding nothing. A retry deletes the
failed attempt, so add `-r 0` to keep one for inspection. Selecting cases and concurrency
work as in [the AACR guide](../aacr/README.md#run).

Harbor's own metric for the job has recall and a `precision` that counts every comment
matching no labelled bug as wrong. The next step gives the published precision and F1.

## Judge and compare

```sh
.venv/bin/python -m benchmarks.validationbench.judge jobs/<job>
```

This runs both precision judges, then prints Daydream's row in the leaderboard's columns.
When all 504 reviews of a full run are scored and the judge run finished, it ranks that row
among the published results. `--dry-run` says how many comments would be judged, without
needing keys.

The judges run on copies of the graded trials in `artifacts/validationbench/judged/<job>/`,
in upstream's own unchanged task images, and the Harbor job is left as it was. The summary
goes to `artifacts/validationbench/judged/<job>.json`. If judging stops or a comment stays
unjudged, run the same command again: finished verdicts stay in the judge's own jobs,
`artifacts/validationbench/judged/<job>-judge-<n>/`, and only the missing ones are asked for.

## Reading Daydream's row

- **Published results**: [`published.csv`](published.csv) copies the
  [leaderboard](https://validationbench.com/#results) for v0.1.0 as of December 28, 2026.
- **Training data**: the pull requests merged between July 1 and October 22, 2026. Upstream
  reports models trained on data from those months [separately](https://github.com/greptileai/validation-bench/blob/main/results/claude-5.6.md),
  since they may have seen the fixes. DeepSeek publishes no cutoff for the default reviewer
  model, released October 17, 2026, so the same overlap can't be ruled out for it.
- **Web access**: Daydream reviews without it. Published reviewers could search the web,
  with direct access to GitHub blocked where upstream controlled the environment.
- **Price and time**: `price_usd` is the mean API-equivalent estimate per review, without
  grading, and `median_seconds` depends on the machine and concurrency.

[How this differs from upstream](../../docs/citing.md#how-this-differs-from-validation-bench)
lists every change.

## Attribution

The tasks, ground truth, grader and judges come from the pinned source and aren't stored
here. [`upstream/metrics.py`](upstream/metrics.py) is upstream's unchanged metric, under
its [Apache-2.0 license](upstream/LICENSE). Its data is under CC BY 4.0 and carries a
canary string to keep it out of training corpora, which generated tasks keep too.
