# Run the loop

The general improvement loop tunes any agent configured behind [`docs/loop-contract.md`](loop-contract.md). Each iteration proposes one edit to the agent's harness from climb-split baseline evidence, checks it with the agent's guard, static validation, build, and one-case smoke test, scores it on the agent's climb and check splits against the baseline, and keeps it only when it gains on `primary_metric` without breaching any declared guard. A change accepted on dev is confirmed on the agent's held-out split in an isolated process that returns a single word (`confirmed`, `not-confirmed`, or `regressed`), and a confirmed winner opens a draft pull request for human review and merge.

Every step is recorded in an append-only, SHA-256 hash-chained ledger (`loop.ledger-entry.v2`) at `loop-runs/<agent>/<run>/ledger.jsonl` (or `loop-runs/<run>/ledger.jsonl` for `review`).

## Command-line interface

The unified entrypoint is `.venv/bin/python -m loop <command> --agent <path> [options]` (`--agent` defaults to `adapters/review/agent.toml` when omitted):

| Command | Synopsis | Purpose |
| --- | --- | --- |
| `run` | `python -m loop run --agent <path> [--run <run> \| --resume <run>] [--baseline-name <name>] [--set KEY=VALUE]... [--force-weak-judge]` | Start or resume an autonomous loop run |
| `iterate` | `python -m loop iterate --agent <path> --run <run> [--force-weak-judge]` | Run one iteration against the run's baseline |
| `noise` | `python -m loop noise --agent <path> [--rounds N] [--output <path>]` | Measure baseline/judge variance and write `noise_record_path` |
| `strength` | `python -m loop strength --agent <path> [--set KEY=VALUE]...` | Verify the configured judge against the agent's canary/mutation fixture |
| `replay` | `python -m loop replay --agent <path> [--runs-dir <dir>] <run>` | Re-verify ledger hashes, summaries, and decisions offline |
| `records` | `python -m loop records push\|pull\|list --agent <path> [<run>]` | Sync non-held-out run records with `settings.records_dataset` |
| `restore` | `python -m loop restore --agent <path> --run <run> --iteration <n\|baseline>` | Restore exact stored artifacts from a `SnapshotManifest` |
| `land` | `python -m loop land --agent <path> (--run <run> --iteration <n> [--dry-run] \| --merged <pr> \| --bump <tag>)` | Rebase, sign, and open a draft PR, or record `--merged` / `--bump` |
| `ledger` | `python -m loop ledger verify\|show\|ideas [--runs-dir <dir>] <run>...` | Verify chain integrity, print entries, or list past proposals |
| `prune` | `python -m loop prune (--run <run> [--records] \| --expired) [--dry-run] [--agent <path>]` | Remove expired or rejected transient files while keeping records |
| `conformance` | `python -m loop conformance --agent <path> [--fixtures-dir <dir>] [--json]` | Run all 10 offline contract conformance checks |

Legacy `python -m loop.<module>` aliases (`loop.run`, `loop.iterate`, `loop.noise`, `loop.strength`, `loop.replay`, `loop.records`, `loop.restore`, `loop.land`, `loop.ledger`, `loop.prune`, `loop.conformance`, plus `loop.canary`, `loop.confirm`, `loop.decide`, `loop.evidence`, `loop.guard`, `loop.propose`, `loop.rounds`, `loop.sets`) remain available for direct invocation.

Verify the installed CLI commands and flags:

```sh
.venv/bin/python -m loop --help
```

## Before you start

The loop checks prerequisites through `adapter.check_prerequisites` before spending inference budget and never substitutes another model, judge, or reviewer when a credential or tool is missing:

- **Environment setup**: Run `make setup` (for this repository's `.venv`, Harbor, and pinned Daydream wheels) or install the `general-loop` package and the target agent's runtime dependencies.
- **Per-agent logins, API keys, and Docker**:
  - **`review` (`adapters/review/agent.toml`)**: Docker running, `OPENROUTER_API_KEY` (or `codex login` / `REVIEWER_CODEX_AUTH_DIR` for a Codex reviewer slot), Pi's `/login` (`JUDGE_PI_AUTH_DIR`, ChatGPT OAuth subscription) for the judge, and the `[slots.proposer]` CLI login (`REVIEWER_CODEX_AUTH_DIR`, `AGY_LOGIN_DIR`, `CLAUDE_LOGIN_DIR`, or the provider key for `pi`). The loop checks reviewer and judge prerequisites with `make prereqs`.
  - **`toy` (`adapters/toy/agent.toml`)**: `OPENROUTER_API_KEY` (or `OPENAI_API_KEY` with `OPENAI_BASE_URL`) for live inference, or `TOY_BACKEND=recorded` for deterministic offline `$0` execution against `adapters/toy/recorded_responses.json`. Docker is needed only when running containerized `loop.propose` in live runs.
- **Hugging Face login (for `records`)**: Sign in on the host with the Hugging Face CLI (`hf auth login` / existing machine login) so `loop records` can push and pull non-held-out records to `settings.records_dataset`. The host's Hugging Face token is never logged or mounted into proposer containers or trial sandboxes.
- **Clean git working tree**: `run` and `resume` record `suite_commit` (`git rev-parse HEAD`) and refuse uncommitted changes.
- **Verified noise record**: `noise_record_path` must exist and match the configured `agent`, `comparable_slots`, `corpus_version`, exact `climb_cases`, `primary_metric`, and `noise_derived` guard keys.

## Measure noise

Measure baseline variance on `splits.climb_cases` before starting an unattended run; the loop never runs a noise pilot unasked on `run` or `iterate`.

```text
.venv/bin/python -m loop noise --agent <path-to-agent.toml> [--rounds N] [--output <path>]
```

`loop noise` runs `N` baseline rounds (default `budgets.rounds_max`, minimum `2`) through the agent's adapter, derives `sigma` (applying a binomial SE floor for rate metrics or a Poisson SD floor for counts when observed spread is zero), `recommended_rounds`, `accept_thresholds` for `R = 1..rounds_max`, and `guard_margins` for every `noise_derived` guard, then writes the `loop.noise-record.v1` JSON to `noise_record_path` (or `--output`). Acceptance values live only in that noise record—never duplicated in TOML.

Inspect the noise options and run a deterministic `$0` offline measurement with the toy agent's recorded cassette to a temporary path:

```sh
.venv/bin/python -m loop noise --help
```

```sh
TOY_BACKEND=recorded .venv/bin/python -m loop noise --agent adapters/toy/agent.toml --rounds 2 --output /tmp/toy-noise-check.json
```

## Judge strength check and forced runs

Agents that configure `judge_slot` (and any `judged = true` metric or guard) must verify that the judge discriminates signal from noise before unattended iterations run:

```text
.venv/bin/python -m loop strength --agent <path-to-agent.toml> [--set KEY=VALUE]...
```

`check_judge_strength` evaluates the configured judge against the agent's canary or mutation fixture and checks `mcc >= min_agreement`, `false_admit_rate <= max_false_admit_rate`, `constant_verdicts == false`, planted-item and mutation checks, and provenance (`judge_slot`, `prompt_hash`, `settings_hash`). The check runs automatically at `run` start, on `--resume`, and every `strength.strength_every` (or `splits.canary_every`) iterations.

Agents without a `judge_slot` (such as `adapters/toy/agent.toml`, which uses exact-match scoring) skip the gate cleanly with `verdict: "skipped_no_judge"`:

```sh
.venv/bin/python -m loop strength --help
```

```sh
.venv/bin/python -m loop strength --agent adapters/toy/agent.toml
```

If a configured judge fails its strength check, the loop refuses with exit code `1` and appends a `refusal` entry (`gate: "strength"`) to the ledger (or stops an active run with `strength-check-failed`). Fix weak or drifted judges in the judge/adapter configuration rather than removing the gate. When you explicitly decide to proceed anyway, pass `--force-weak-judge` to `run` or `iterate`:

```text
.venv/bin/python -m loop run --agent <path-to-agent.toml> --force-weak-judge
```

A forced run records an `override` (`override: "force-weak-judge"`) entry and `forced_weak_judge: true` in `run-start`, marks every iteration `judge_unverified: true`, and places the warning `Judge unverified: audit precision by hand before merging.` (`judge unverified, audit precision by hand before merging` in [`docs/loop-contract.md`](loop-contract.md#judge-strength-gate)) on line 1 of every winner's pull request body.

## Start a run

```text
.venv/bin/python -m loop run --agent <path-to-agent.toml> [--run <run>] [--baseline-name <name>] [--set KEY=VALUE]... [--force-weak-judge]
```

Leave out `--run` to generate `run-<UTC date and time>`. At start, `loop run`:

1. Verifies a clean working tree, acquires the per-agent lock, checks `noise_record_path`, calls `adapter.check_prerequisites`, and prunes expired artifacts.
2. Runs the judge strength gate (or adapter canary hook) and refuses if it fails (unless `--force-weak-judge`).
3. Stores an immutable baseline snapshot (`snapshots/baseline/manifest.json`) via `loop.restore.store_baseline_snapshot`.
4. Reuses `--baseline-name` if it exists under the agent's `artifacts/` directory, matches `agent`, `split`, `corpus_version`, `climb_cases`, `build_id`, `comparable_slots`, and planned rounds, and is younger than `baseline_max_age_days`; otherwise measures `<run>-baseline` on `splits.climb_cases`.
5. Appends `run-start` (`loop.ledger-entry.v2`) and loops `iterate` -> isolated `confirm` -> `land` until a stop rule triggers.

Each iteration writes a climb-only evidence pack (`loop.evidence-pack.v1`), proposes one edit in an isolated container (`/work`, read-only `/pack`, `/out`, proposer credentials only), enforces the mandatory pre-trial order `guard -> validate -> build -> one-case smoke`, scores `1..recommended_rounds` on `climb_cases` (with futility early stopping when `futility_stop = true`), and scores `check_cases` only if climb accepts. An `accepted-on-dev` candidate runs `confirm` in a separate subprocess that reads only one word (`confirmed`, `not-confirmed`, or `regressed`) and never exposes held-out scores or case names. With `auto_open_pr = true`, `confirmed` triggers `land` to open a draft PR; with `auto_open_pr = false`, `land` runs with `dry_run = true` and writes the branch and PR body locally.

To step one iteration against an existing run's baseline instead of driving to a stop, use `loop iterate --agent <path> --run <run>`.

```sh
.venv/bin/python -m loop run --help
```

```sh
.venv/bin/python -m loop iterate --help
```

## Why it stops

Every stop appends a `stop` entry to the ledger with a `reason` and `detail`:

| Reason | When |
| --- | --- |
| `plateau` | `plateau_iterations` iterations in a row with nothing `accepted-on-dev` |
| `budget` | `run_max_iterations` iterations reached, `run_max_cost_usd_equiv` spent, or `run_max_wall_hours` elapsed since `run-start` |
| `held-out-regression` | `confirm` returned `regressed` |
| `judge-drift` | A periodic or resume adapter canary returned `drifted` |
| `strength-check-failed` | A periodic or resume `check_judge_strength` failed without `--force-weak-judge` |
| `winner-awaiting-merge` | `max_unmerged_winners` confirmed winners in the run have not been merged |
| `winner-merged` | A winner merged (`loop land --merged`): the baseline moved, so start a new run once the baseline/pin updates |
| `held-out-worn` | `confirm` refused because a held-out set reached `holdout_max_uses` |
| `infrastructure` | `invalid_streak_stop` invalid iterations in a row, a provider usage limit persisting after one wait of `limit_backoff_minutes`, three consecutive `records` push failures, a canary/confirm failure with no verdict, or an unexpected runtime error |

Adapters supply provider/CLI usage-limit patterns via `usage_limit_patterns` (combined with `loop.proposers.USAGE_LIMIT_PATTERNS`) and may declare additional adapter-specific stop reasons in `run-start.stop_reasons`.

## Resume

```text
.venv/bin/python -m loop run --agent <path-to-agent.toml> --resume <run> [--set KEY=VALUE]... [--force-weak-judge]
```

`--resume` continues a stopped or interrupted run from its ledger:

- Verifies the per-agent lock, noise record, prerequisites, and `comparable_slots` (non-comparable slots like `proposer` may change freely, even on resume).
- Appends a timestamped entry to `<run_dir>/resumes.jsonl` recording `suite_commit` and any `--set` overrides.
- Runs `prune --expired` and re-checks judge strength / canary.
- Recovers an unfinished iteration whose worktree still holds its candidate commit, or cleans up stale worktrees so it proposes afresh; confirms a trailing `accepted-on-dev` iteration if not yet confirmed.
- Resets `plateau_iterations` and `invalid_streak_stop` streaks from zero after a `stop`, while `run_max_iterations`, `run_max_cost_usd_equiv`, `run_max_wall_hours`, and `max_unmerged_winners` continue counting across the whole run.

Schema 1 ledgers (`schema_version: 1`) remain readable, verifiable, and replayable, but cutover to `loop.ledger-entry.v2` happens between runs (`--resume` refuses Schema 1 ledgers).

## Records, ledger, and replay

### Private run-records sync (`records`)

`loop records` pushes, pulls, and lists non-held-out run records in the agent's private Hugging Face dataset (`settings.records_dataset`, e.g., `existentialbirds/loop-runs-<agent>`):

```text
.venv/bin/python -m loop records push --agent <path> [<run>]
.venv/bin/python -m loop records pull --agent <path> <run> [--runs-dir DIR] [--output DIR]
.venv/bin/python -m loop records list --agent <path> [<run>]
```

During `run`, `iterate`, and `land`, `records.sync_session` automatically pushes after every ledger append and stop; missing datasets are created with `private=True`, non-private datasets are refused loudly, and three consecutive push failures stop the run with `infrastructure`. Only allowlisted non-held-out records (`ledger.jsonl`, `resumes.jsonl`, `settings.toml`, `noise.json`, `strength/`, `patches/*.patch`, `artifacts/<eval>/summary.json`, `artifacts/<eval>/trials/...`, `snapshots/`, `confirmations/uses.json`, `confirmations/<cand>/verdict.json`, `confirmations/<cand>/request.json`, and `records_manifest.json` under `loop.records-manifest.v1`) are ever staged. Transcripts, checkouts, evidence packs, held-out scores, and held-out case lists are excluded.

For local testing without Hugging Face network access, set `LOOP_RECORDS_HUB_DIR=<dir>` to route `records` through `LocalRecordsHub` (use `--runs-dir` on `pull` so the local folder name matches the run ID expected by `ledger verify` and `replay`):

```sh
.venv/bin/python -m loop records --help
```

```sh
LOOP_RECORDS_HUB_DIR=/tmp/loop-records-hub-demo .venv/bin/python -m loop records push --agent adapters/review/agent.toml --runs-dir tests/fixtures/loop-replay replay-fixture-1
```

```sh
LOOP_RECORDS_HUB_DIR=/tmp/loop-records-hub-demo .venv/bin/python -m loop records list --agent adapters/review/agent.toml
```

```sh
LOOP_RECORDS_HUB_DIR=/tmp/loop-records-hub-demo .venv/bin/python -m loop records pull --agent adapters/review/agent.toml --runs-dir /tmp/loop-records-pulled-demo replay-fixture-1
```

```sh
.venv/bin/python -m loop replay --agent adapters/review/agent.toml --runs-dir /tmp/loop-records-pulled-demo replay-fixture-1
```

### Read the ledger (`ledger`)

```sh
.venv/bin/python -m loop ledger verify --runs-dir tests/fixtures/loop-replay replay-fixture-1
```

```sh
.venv/bin/python -m loop ledger ideas --runs-dir tests/fixtures/loop-replay replay-fixture-1
```

```sh
.venv/bin/python -m loop ledger show --runs-dir tests/fixtures/loop-replay replay-fixture-1
```

### Offline deterministic replay (`replay`)

`loop replay` verifies the ledger hash chain, `MANIFEST.json` / summary / noise / patch SHA-256 digests, recomputes every round summary from persisted trial records via `adapter.score_trial_records` (or `rescore_summary` for Schema 1 fixtures), applies `run-start` settings and timestamped `resumes.jsonl` overrides, and re-runs `loop.decide.decide` round by round offline with zero model or network calls:

```sh
.venv/bin/python -m loop replay --help
```

```sh
.venv/bin/python -m loop replay --agent adapters/review/agent.toml tests/fixtures/loop-replay/replay-fixture-1
```

## Land a winner

```text
.venv/bin/python -m loop land --agent <path-to-agent.toml> --run <run> --iteration <n> [--dry-run]
.venv/bin/python -m loop land --agent <path-to-agent.toml> --merged <pull-request-url-or-number>
.venv/bin/python -m loop land --agent <path-to-agent.toml> --bump <tag>
```

`--iteration <n>` lands only a `confirmed` winner when fewer than `max_unmerged_winners` are already open:

1. Works in the loop's own clone (`loop.paths.clone_dir`) on branch `loop/<pattern>` and rebases onto `origin/main`. A conflict stops (exit `1`) for a person to resolve; if `main` moved since the baseline, `guard`, `validate`, `build`, and `smoke` re-run on the rebased commit.
2. Runs adapter commit finalization (for `review`, adding a `[Unreleased]` `CHANGELOG.md` line when `daydream/` changes and signing with `user.signingkey`).
3. Writes the PR body to `<run_dir>/land/<n>.md` containing only dev climb/check scores, `Confirmed on the held-out split.`, and the offline `python -m loop replay` command (no held-out scores or case names). Forced-run winners start line 1 with `Judge unverified: audit precision by hand before merging.`.
4. With `--dry-run`, stops after writing the local branch and body. Without `--dry-run`, pushes with Git hooks enabled, opens a **draft** pull request via `gh` (never marking ready or merging), and appends a `landing` ledger entry.

After a human merges the pull request, record the merge (`--merged <pr>`) to clear the unmerged-winner hold. For `external_repo` adapters with a pin bump hook (such as `review`), run `--bump <tag>` after release to prepare the pin update branch (`pin/daydream-<version>` in `.cache/loop/bump/<version>`); `in_repo_dir` harnesses move their baseline directly on merge to `main` and refuse `--bump`.

```sh
.venv/bin/python -m loop land --help
```

## Restore exact snapshots

When a baseline is accepted or a candidate reaches scoring, the loop stores `loop.snapshot-manifest.v1` manifests under `<run_dir>/snapshots/` (`baseline/` and `iter-<n>/`) and keeps immutable copies of every built artifact for baselines and accepted winners (rejected candidates retain digest manifests and `patches/<n>.patch` only).

```text
.venv/bin/python -m loop restore --agent <path-to-agent.toml> --run <run> --iteration <n|baseline> [--output DIR] [--repo DIR] [--merge-commit SHA]
```

`loop restore` verifies the manifest and every artifact's SHA-256 and byte size against the ledger and restores the exact stored artifact bytes without rebuilding, failing closed if any artifact is missing or mismatched. For `external_repo` harnesses it writes `pin-change.json` (and invokes `adapter.prepare_restore_pin` when defined, e.g., preparing the `benchmarks/daydream/build.json` pin update without rebuilding); for `in_repo_dir` harnesses it prepares a restore branch/worktree reverting merged commits (or restoring the target tree) and verifies the resulting harness git tree hash matches.

```sh
.venv/bin/python -m loop restore --help
```

## One run per agent and disk space

Concurrency locking and workspace paths are isolated by `settings.name`:

- **Lock**: `/tmp/code-review-benchmarks-loop-<agent>.lock` (via `fcntl.flock`). Distinct agents run concurrently on the same host; a second concurrent run of the same agent refuses immediately (exit `2`) and prints the holder's `agent`, `run`, and PID.
- **Directories**:
  - `review` preserves its top-level legacy layout (`loop-runs/<run>/`, `.cache/loop/`, `.cache/daydream-candidates/`, `artifacts/loop/`, `jobs/`, `confirmations/`).
  - Every other `<agent>` isolates under `loop-runs/<agent>/<run>/`, `.cache/loop/<agent>/`, `.cache/loop/<agent>/builds/`, `artifacts/loop/<agent>/`, `jobs/<agent>/`, and `confirmations/<agent>/`.

Between iterations, `loop prune` removes catalogs, builds, worktrees, and leftover trial Docker images of rejected/invalid iterations (keeping their jobs for `keep_rejected_jobs` more iterations). At start and resume, `prune --expired` cleans catalogs, jobs, images, and evidence packs older than `baseline_max_age_days` that no unfinished run or pending confirmation needs. Ledgers, patches, round summaries, ledger-referenced snapshots, and `confirmations/` verdicts/uses are always preserved; `--run <run> --records` deletes local record files only after verifying that the pushed `records_manifest.json` in `records_dataset` matches byte-for-byte.

```sh
.venv/bin/python -m loop prune --expired --dry-run --agent adapters/review/agent.toml
```

```sh
.venv/bin/python -m loop prune --expired --dry-run --agent adapters/toy/agent.toml
```

## Change a setting

Every agent declares its typed configuration in its `<agent>/agent.toml` file (see [`adapters/review/agent.toml`](../adapters/review/agent.toml) and [`adapters/toy/agent.toml`](../adapters/toy/agent.toml)). Edit and commit that file for permanent changes, or pass `--set KEY=VALUE` (TOML-typed, repeatable; supports flat keys such as `run_max_iterations=2` or dotted keys such as `budgets.run_max_iterations=2`) for a single run or resume:

```text
.venv/bin/python -m loop run --agent adapters/toy/agent.toml --run trial --set auto_open_pr=false --set run_max_iterations=2
```

- **Comparable slots vs. proposer**: Slots marked `comparable = true` (such as `reviewer`/`solver` and `judge`) govern baseline, resume, and noise-record comparability—changing any comparable slot refuses reuse and requires re-measuring noise and starting a fresh baseline. Non-comparable slots (`proposer`) may change freely, even on `--resume`.
- **Noise-record provenance**: `noise.verify_record` checks `agent`, `comparable_slots`, `corpus_version`, the exact ordered `climb_cases` (`cases_sha256`), `primary_metric`, and every `noise_derived` guard key. Changing any of those requires re-running `python -m loop noise --agent <path>`.
- **Immutable `holdout_*` rules**: `--set` refuses to override `holdout_rounds`, `holdout_rule`, `holdout_max_uses`, or any `holdout_*` key (`settings.reject_holdout_overrides`). `loop.confirm` reads `agent.toml` directly so `--set` cannot weaken held-out confirmation.
- **Resume override scope**: `--set` on `--resume` applies for that resume only (logged in `resumes.jsonl`), so repeat it on the next resume if needed; `run_max_wall_hours` always counts from `run-start`.
