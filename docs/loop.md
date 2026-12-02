# Run the loop

The loop tunes Daydream on its own: each iteration proposes one change, scores it on
ReviewBench's dev cases against the pinned build, and keeps it only if it gains. A change
kept on dev is confirmed on the held-out split, outside the loop, and a confirmed change
waits for a person to merge it. Every step is recorded in the run's ledger,
`loop-runs/<run>/ledger.jsonl`. [`loop/run.py`](../loop/run.py) drives it; its `--help`
has the details.

## Before you start

- `make setup`, Docker running, and the logins or keys for the configured slots
  (`[reviewer]`, `[judge]`, `[proposer]` in `loop/settings.toml`): `OPENROUTER_API_KEY`
  (or `codex login` / `REVIEWER_CODEX_AUTH_DIR` for a Codex reviewer), Pi's `/login`
  (`JUDGE_PI_AUTH_DIR`) for the judge, and the proposer CLI's login or key (`codex login`,
  `AGY_LOGIN_DIR`, `CLAUDE_LOGIN_DIR`, or provider key). The loop checks reviewer and
  judge prerequisites with `make prereqs`, using the same login folders as the Makefile.
- The derived settings in `loop/settings.toml`'s `[derived]` table, from the noise
  measurement (`python -m loop.noise`, #45) under the configured `[reviewer]` and `[judge]`
  slots. The loop refuses to start without them or when `[derived]` was measured under
  other slots.
- Nothing uncommitted: the run records the suite's commit.
- One loop per machine: a second one refuses to start while the first holds the lock.

## Start a run

```sh
.venv/bin/python -m loop.run --run <run> --baseline-name <name>
```

The run is `loop-runs/<run>/`; leave out `--run` for `run-<date>-<time>`. It first scores
the canary with the oracle; if the judge drifted, the run doesn't start. `--baseline-name`
names `loop.rounds` rounds of the pinned build on `loop/climb.txt`, as many as the derived
`rounds`. They are used while younger than `baseline_max_age_days`, by when their newest
round's Harbor job finished; otherwise, or without the option, the baseline is measured
again as `<run>-baseline`. A start that failed before its ledger existed can be run again
with the same name, and reuses the rounds it finished.

Then it repeats iterations until a stop rule holds. After a change is accepted on dev it
runs `loop.confirm` in a separate process and reads only its one word. A `confirmed`
change is a winner, landed with `loop.land` (below): with `auto_open_pr` on, its draft
pull request opens; off, its branch and body are only written locally. At the end it
prints each iteration's verdict, the best gain on dev, the spend and why it stopped.

## Why it stops

Each stop is a `stop` entry in the ledger, with a reason and a detail:

| Reason | When |
| --- | --- |
| `plateau` | `plateau_iterations` iterations in a row with nothing accepted on dev |
| `budget` | `run_max_iterations` iterations, `run_max_cost_usd_equiv` spent on them, or `run_max_wall_hours` since the run started |
| `held-out-regression` | a confirmation said `regressed` |
| `judge-drift` | the canary, run again every `canary_every` iterations, drifted |
| `winner-awaiting-merge` | `max_unmerged_winners` confirmed winners in the run not yet merged |
| `winner-merged` | A winner merged into Daydream: the run's baseline is stale, and a new run starts once the pin moves to a release holding it |
| `held-out-worn` | `loop.confirm` refused: its held-out cases are used up (#58) |
| `infrastructure` | `invalid_streak_stop` invalid iterations in a row; a subscription limit still there after one wait of `limit_backoff_minutes`; a canary or confirmation that gave no verdict; or an error in the loop |

A subscription limit or provider quota is Codex's `"You've hit your usage limit"`,
OpenRouter's `"requires more credits"` / `"openrouter_key_limit"` / `"openrouter_credits"`
/ `"rate limit exceeded"`, or `agy`'s `"Individual quota reached"` in an invalid
iteration's reasons, proposer logs or trial logs, or in a canary's or confirmation's error.

## Resume

```sh
.venv/bin/python -m loop.run --resume <run>
```

This continues from the ledger after a crash, Ctrl-C or a stop. It checks everything as at
the start and runs the canary again. An iteration with no entry, cut off by a crash or a
kill, is redone from its last finished round; one stopped by Ctrl-C is recorded invalid
and the next is proposed afresh. A change accepted on dev but not yet confirmed is
confirmed first.
After a stop, the plateau and invalid streaks count again from zero, but the budgets and
winners count the whole run: raise the setting to go on past one. Once a winner merges
(`loop.land --merged`), the run stops with `winner-merged`; start a new run after the pin
moves to a release holding it (`loop.land --bump`), since that changes the baseline.

## Land a winner

```sh
.venv/bin/python -m loop.land --run <run> --iteration <n> --dry-run
```

This lands a confirmed iteration, and refuses any other. In the loop's own Daydream clone,
`.cache/loop/daydream`, it rebases the scored commit onto Daydream's `origin/main` (a
conflict stops for you; if `main` moved, the guard and gate run again), adds a
`CHANGELOG.md` line under `[Unreleased]` when the change touches `daydream/`, and signs the
commit with your `user.signingkey` (without one it stops and says what to set up). The
branch is `loop/<pattern>`, and the body, from Daydream's pull request template, is
`loop-runs/<run>/land/<n>.md`: the proposal, both builds' dev scores, "Confirmed on the
held-out split" and no held-out number, and how to score it again. `--dry-run` stops there,
as `loop.run` does when `auto_open_pr` is off; run `loop.land` again without it to land the
winner. Without it the branch is pushed with hooks on, a
draft pull request opens, and its URL goes in the ledger; it is never marked ready or
merged by the loop.

Once a person merged it, and once Daydream released it:

```sh
.venv/bin/python -m loop.land --merged <pull request>   # records the merge; the winner no longer holds the run
.venv/bin/python -m loop.land --bump <tag>              # prepares the pin change on a branch here
```

`--bump` builds the tag, writes `benchmarks/daydream/build.json` on the branch
`pin/daydream-<version>` in `.cache/loop/bump/<version>`, writes a body from this
repository's template, and prints the rest: `make setup`, `make test`, the pilots, the push
and the pull request. The first run on the new pin compares its baseline with the winner's
recorded dev scores and says whether they differ by more than the noise.

## Read the ledger

```sh
.venv/bin/python -m loop.ledger show <run>     # every entry, and each line's hash
.venv/bin/python -m loop.ledger verify <run>   # the chain is intact
.venv/bin/python -m loop.ledger ideas <run>    # one line per proposal, with its verdict
```

The run-start entry holds the settings and reviewer/judge `slots` the run used, the
baseline and the canary's result. Each iteration entry holds the `proposer` slot, the
proposal, the candidate commit (its patch is in `loop-runs/<run>/patches/<n>.patch`), the
gate, the climb- and check-set scores and the cost. A confirmation holds one word; no
held-out score is ever recorded. Each `--resume` adds a line to
`loop-runs/<run>/resumes.jsonl` with the settings it changed.

## Disk space

The loop cleans up after itself; nothing needs deleting by hand. Between iterations it
removes a rejected iteration's catalogs, candidate build and left-over images. Each start
or resume also removes, across every run, the catalogs, Harbor jobs and evidence packs of
rounds older than `baseline_max_age_days`, since no baseline that old is compared with.
Records always stay: ledgers, patches, every `summary.json`, and under `confirmations/`
the held-out use count `uses.json` and each candidate's verdict and result. Deleting
`confirmations/` by hand resets that count, so leave it to the loop. To see what would go
now:

```sh
.venv/bin/python -m loop.prune --expired --dry-run
```

The exact rules are in [`loop/prune.py`](../loop/prune.py).

## Change a setting

Every setting and its reason is in [`loop/settings.toml`](../loop/settings.toml), including
the `[reviewer]`, `[judge]` and `[proposer]` slot tables; change a setting there and commit
it. To change one for a single run, add `--set key=value`, typed as TOML, once per
setting:

```sh
.venv/bin/python -m loop.run --run trial --set auto_open_pr=false --set run_max_iterations=2
```

A run keeps the settings it started with, and refuses to compare baselines or resume runs
whose recorded reviewer or judge slots differ from the configured `[reviewer]` and `[judge]`;
`[proposer]` may change freely, even on `--resume`. `--set` on `--resume` changes settings
for that resume only, so repeat it on the next one; `run_max_wall_hours` counts from the
run's start, so a resume after a long pause may need it raised. `loop.confirm` reads
`loop/settings.toml` itself, so a run's `--set` doesn't reach the held-out rule.
