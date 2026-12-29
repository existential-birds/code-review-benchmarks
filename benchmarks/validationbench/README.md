# Validation Bench

Measures Daydream on [Validation Bench](https://github.com/greptileai/validation-bench)
v0.1, Greptile's benchmark of 168 merged pull requests labelled with the 1,046 bugs they
introduced. Upstream publishes each pull request as a
[Harbor](https://github.com/harbor-framework/harbor) task. Daydream reviews it in a
sandbox, and this suite's own judge, `gpt-6.1-sol` on your ChatGPT subscription, scores the
review with upstream's grader, prompts and formulas. No API key is needed for scoring.

## What the scores mean

- **Recall**: P0 and P1 bugs found, out of all P0 and P1 bugs. The judge decides whether a
  comment describes a labelled bug.
- **Precision**: comments that name a real bug, out of all comments. A comment that matches
  a labelled bug of any severity counts. Any other counts only when the judge, reading the
  pull request's checkout as an agent, finds it a real P0, P1 or P2 bug in the change.
- **F1**: the harmonic mean of the two.

Counts are pooled over every scored review by upstream's own formulas, in
[`upstream/metrics.py`](upstream/metrics.py).

## Setup

Install the suite with `make setup`, then fetch Validation Bench at its pin:

```sh
make validation-bench-source
```

The judge uses the same Pi login as the other benchmarks ([logins](../aacr/README.md#logins)).
Set these where you start the commands below:

| Variable | Used by |
|---|---|
| `OPENROUTER_API_KEY` | The default Pi reviewer |
| `JUDGE_PI_AUTH_DIR` | The judge: your Pi login folder, usually `~/.pi/agent` |

The review can reach only its model's API, and the judge only OpenAI's. The judge's login
never enters the review container.

## Generate a catalog

```sh
.venv/bin/python -m benchmarks.validationbench.convert --output artifacts/validationbench/<fresh-catalog>
```

This writes all 168 tasks. Add `--task <name>` (repeatable) to generate only some, and
`--build <build.json>` to review with a [candidate build](../reviewbench/README.md#compare-builds-over-rounds)
instead of the pin. Each task's image fetches its pull request from GitHub when Harbor
first builds it.

## Run

Try one pull request first:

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

Each review is scored as soon as it finishes, in a container of its own that has the labelled
bugs and a second checkout of the pull request. `verifier/grading.json` keeps every match
and verdict. Harbor's metric for the job has `recall_p0p1`, `judged_precision` and `f1`;
its `precision` counts every comment matching no labelled bug as wrong.

If the judge fails partway, for example at a subscription limit, the review is kept without
a score. Score the job's reviews again, without rerunning them, in a new job:

```sh
.venv/bin/harbor job regrade jobs/<job> -p artifacts/validationbench/<catalog> \
  --verifier benchmarks.daydream.verifier:DaydreamVerifier \
  --verifier-kwarg min_judge_validity_sec=2400 --job-name <fresh-name>
```

If that stops partway too, score only what is left in it. This removes the unscored copies,
not the reviews in `jobs/<job>`:

```sh
.venv/bin/harbor job resume -p jobs/<fresh-name> -f RewardFileNotFoundError
```

## Compare

```sh
.venv/bin/python -m benchmarks.validationbench.report jobs/<job>
```

This prints Daydream's row in the leaderboard's columns and saves the summary to
`artifacts/validationbench/reports/<job>.json`. When all 504 reviews of a full run are
scored, it ranks that row among the published results.

## Reading Daydream's row

- **Judge**: upstream matches comments with Claude Sonnet 5.5, and counts an unmatched one
  only when Claude Opus 5.5 and GPT-6.2 Sol agree that it is real. One different judge scores
  Daydream here, so read its rank as a guide, not a leaderboard place.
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

The tasks, ground truth, grader and precision instruction come from the pinned source and aren't stored
here. [`upstream/metrics.py`](upstream/metrics.py) is upstream's unchanged metric, under
its [Apache-2.0 license](upstream/LICENSE). Its data is under CC BY 4.0 and carries a
canary string to keep it out of training corpora, which generated tasks keep too.
