# General Improvement Loop Plug-In Contract

This document is the single authoritative contract for plugging any agent feature into the general improvement loop in [`loop/`](../loop/). Every build ticket, adapter, schema validator, and conformance check works from this contract and the typed interfaces in [`loop/contract.py`](../loop/contract.py).

## Package layout and repository boundaries

The loop core and public adapters live in `code-review-benchmarks`; closed agents stay in private repositories:

- **`loop/`** (public core): the general improvement loop package. It **imports nothing from `benchmarks/`** or from any adapter.
- **`adapters/review/`** and **`adapters/toy/`** (public adapters): the code-review adapter and the CI/live toy agent adapter, sitting beside `loop/`.
- **`loop_spec/`** (public standalone library): the reference typed harness graph-specification format and its linear-time static validator. The loop core knows nothing about graph specs; an adapter calls `loop_spec` from its own `validate_candidate` step when it uses a typed graph.
- **Closed adapters** (private): closed agent adapters, corpora, held-out case lists, harnesses, settings, and seeds live in `daydream-enterprise` under `<feature>/loop/`, pinning a tagged release of the public core. There is no private fork of the loop.
- **Public repository invariant**: `code-review-benchmarks` never holds a closed agent's corpus, held-out list, harness, scores, or settings.

## What an agent supplies

An agent plugs into the loop with three things: a **settings file**, an **adapter** implementing the typed protocols in `loop/contract.py`, and its **corpus / case lists**.

### Settings file

Each agent supplies a TOML settings file passed to the CLI via `--agent <path>` and loaded once at run start into [`AgentSettings`](../loop/contract.py). Every field is typed and validated at load time:

| Section / Field | Type | Meaning |
| --- | --- | --- |
| `name` | `str` (`[a-z0-9][a-z0-9_-]*`) | Agent identifier used for per-agent locking and default `records_dataset` naming. |
| `primary_metric` | `MetricSpec` (`name`, `direction`, `target_gain`) | One primary scalar metric (`maximize` or `minimize`) and the minimum gain targeted (`target_gain > 0`). |
| `guards` | `list[GuardSpec]` | Non-regression guards (`name`, `metric`, `direction`, `margin_kind`, optional `margin_value`, optional `noise_key`). See [Metrics and guards](#metrics-and-guards). |
| `slots` | `list[SlotSpec]` | Configured model slots (`role`, `comparable`, `config`). Comparable slots (such as the agent/reviewer slot and optional judge slot) invalidate baseline comparisons when changed; non-comparable slots (such as `proposer`) may change freely, even on resume. The `judge` slot is optional. |
| `budgets` | `BudgetsSpec` | Per-agent iteration and run limits (`rounds_max`, `iteration_max_cost_usd_equiv`, `iteration_max_wall_hours`, `run_max_iterations`, `run_max_cost_usd_equiv`, `run_max_wall_hours`, `plateau_iterations`, `invalid_streak_stop`, `limit_backoff_minutes`, `max_unmerged_winners`, `concurrency`, `trial_retries`). |
| `splits` | `SplitsSpec` | Climb and check case lists (`climb_cases`, `check_cases`), `corpus_version`, `min_matched_fraction`, `holdout_rounds`, `holdout_max_uses`, `baseline_max_age_days`, `keep_rejected_jobs`, `futility_stop`, `accept_z`, `canary_cases`, `canary_every`. |
| `stage_names` | `list[str]` | Non-empty list of declared harness stages (for per-stage evidence signals and four-field diagnosis checks). |
| `harness` | `HarnessSpec` | Harness layout (`external_repo` or `in_repo_dir`), `location`, `baseline_commit`, `editable_paths` (the only paths a candidate may modify), `protected_paths` (paths a candidate may never touch), `max_diff_files`, `max_diff_lines`, `gate_timeout_seconds`, and optional `smoke_case`. |
| `records_dataset` | `str` | Private Hugging Face dataset repo for run records, e.g. `existentialbirds/loop-runs-<agent>`. |
| `noise_record_path` | `str` | Path to the agent's noise record JSON (`loop.noise-record.v1`). |
| `auto_open_pr` | `bool` | Whether confirmed winners open a draft pull request automatically (`false` runs `land_winner` in dry-run mode). |
| `max_proposal_attempts` | `int` | Maximum proposer retries per iteration before recording `invalid`. |

### Adapter functions

An adapter implements [`AgentAdapter`](../loop/contract.py) (plus [`JudgeStrengthChecker`](../loop/contract.py) when a `judge` slot is configured):

1. **`check_prerequisites(settings)`** — Verify host logins, API keys, containers, and local tooling before starting a run or spending inference budget. Never substitutes another model, judge, or reviewer when a key or login is missing; fails loudly naming what is missing.
2. **`build_candidate(settings, worktree, commit, out_dir)`** — Build a candidate artifact from `worktree` at `commit` and return a [`BuildResult`](../loop/contract.py) carrying the build identifier and exact artifact entries (paths, sizes, SHA-256 digests) for snapshotting and scoring.
3. **`validate_candidate(settings, worktree, base_commit, candidate_commit, smoke_case=None)`** — Run the adapter's static candidate checks (including calling `loop_spec` if the harness uses a typed graph, and running the harness's own test gate) plus a one-case smoke test on `smoke_case` (defaulting to the first climb case) before any full trial runs. Returns a [`ValidationResult`](../loop/contract.py) with structured refusals if rejected.
4. **`run_round(settings, build, cases, split, round_number, out_dir)`** — Execute one round over `cases` from `split` using the explicit `build`, returning one [`TrialRecord`](../loop/contract.py) (`loop.trial-record.v1`) per case.
5. **`score_trial_records(settings, records, split)`** — Pure offline scoring over persisted `TrialRecord` objects (and their opaque `agent_payload`s), returning a [`RoundSummary`](../loop/contract.py) (`loop.round-summary.v1`). Must be deterministic so `python -m loop replay` reproduces identical verdicts from saved trial records without re-running the agent.
6. **`fill_evidence_pack(settings, records, summary, out_dir)`** — Build a read-only evidence pack from **climb-split baseline trial records only**, returning an [`EvidencePackEnvelope`](../loop/contract.py) (`loop.evidence-pack.v1`) with per-stage signals matching `settings.stage_names`. Must refuse any record or case outside the climb split.
7. **`confirm(settings, baseline, candidate, out_dir)`** — Score a dev-accepted candidate against `baseline` on the held-out split inside an isolated subprocess, returning only one word (`confirmed`, `not-confirmed`, or `regressed`). Writes no held-out score to stdout, the ledger, the proposer, or pull request bodies.
8. **`check_judge_strength(settings, out_dir)`** *(optional; required if and only if a `judge` slot is configured)* — Score the judge against the agent's canary/mutation fixture and return a [`StrengthReport`](../loop/contract.py) (`loop.strength-report.v1`) evaluating the configured strength thresholds.
9. **`land_winner(settings, run_id, iteration, proposal, candidate, scores, out_dir, *, dry_run=False)`** — Rebase a confirmed winner onto the harness repository's main branch, fill the repository's PR template (with no held-out scores or case names), sign, and either write locally (`dry_run=True`) or push and open a draft pull request (`dry_run=False`).
10. **`usage_limit_patterns(settings)`** — Return compiled regular expressions matching the configured provider/CLI usage-limit and quota messages so the core can perform its one-time backoff and `infrastructure` stop handling without hardcoding providers.

## What the loop keeps

The general core in `loop/` owns everything agent-independent:

| Core responsibility | Behavior |
| --- | --- |
| **Proposing & candidate guard** | Runs the proposer CLI inside an isolated container holding only a clean export of the baseline, the read-only climb evidence pack, and the proposer's credentials. Enforces `editable_paths`, `protected_paths`, diff-size limits, binary-file bans, no deleted/skipped tests, no benchmark/case-name leakage, and patch-ID / `differs_from` deduplication. |
| **Pre-eval validation & smoke gate** | Calls `validate_candidate` (static checks + one-case smoke test) before scheduling any climb or check round. |
| **Round scheduling & trial persistence** | Drives rounds sequentially (`1..rounds_max`), persists every `TrialRecord` (`loop.trial-record.v1`) as rounds complete, and enforces iteration and run budgets between trials. |
| **Statistics, guards & early stopping** | Computes primary metric gain, `accept_threshold(R) = accept_z * sigma * sqrt(2 / R)`, futility early stopping, and all declared guards (`noise_derived`, `ratio`, `absolute`) over matched cases scored in every round of both sides. |
| **Confirmation isolation & use caps** | Invokes `confirm` in an isolated process boundary, tracks `holdout_max_uses`, accepts only one word (`confirmed`, `not-confirmed`, `regressed`), and stops on `regressed`, `held-out-worn`, or `max_unmerged_winners`. |
| **Ledger v2, resume & offline replay** | Maintains the append-only SHA-256 hash-chained `ledger.jsonl` (`loop.ledger-entry.v2`), resumes interrupted runs without losing budgets or streaks, and re-derives verdicts offline (`replay`) from persisted trial records. |
| **Run records** | Syncs non-held-out run artifacts (`records_manifest`) to the agent's private Hugging Face dataset (`existentialbirds/loop-runs-<agent>`) via the machine's existing login. |
| **Noise measurement** | Executes `python -m loop noise` to measure baseline/judge variance and writes the canonical `noise_record`. Refuses runs when the record is missing, stale, or measured under different slots, corpus version, or case list. |
| **Judge strength gate** | Runs `check_judge_strength` before unattended iterations when a `judge` slot is declared; refuses with a recorded `refusal` entry on failure unless `--force-weak-judge` is passed (recorded via `forced-run` and flagged on winners). |
| **Exact snapshots & restore** | Stores exact built artifacts and SHA-256 `snapshot_manifest` files for the baseline and every confirmed winner; rollback restores the stored copy rather than regenerating an inverse diff. |
| **Landing handshake & per-agent lock** | Acquires one lock per agent (`/tmp/daydream-loop-<agent>.lock` or state lock) so distinct agents run concurrently on one machine while a second run of the same agent refuses. Drives `land_winner` and records `landing` and `merge` ledger entries. |

## Joint topology search and validation

A proposer may jointly modify roles, multi-agent graph topology, prompts, tools, coordination, and budgets in a single candidate, bounded by `harness.editable_paths`, `harness.protected_paths`, `max_diff_files`, and `max_diff_lines`.

- **Every agent validates before any trial**: `validate_candidate` runs static checks and a one-case smoke test on the built or exported candidate before any climb round starts. There is no bypass path.
- **Standalone graph-spec library (`loop_spec/`)**: Agents whose harness is expressed as a typed role/topology graph validate that graph in linear time by calling `loop_spec` inside `validate_candidate`. Agents without a graph specification (such as code review, whose `validate_candidate` runs Daydream's gate) still satisfy the same single `validate_candidate` contract.
- **Declared stages**: Every agent declares `stage_names` in settings so per-stage runtime/coverage signals in the evidence pack and the proposer's diagnosis map to real stages of the harness.

### Four-field failure diagnosis

The proposer writes its diagnosis directly inside `proposal.json` (`loop.proposal.v1`); there is no separate diagnoser model slot. Every proposal must include a `diagnosis` object with four non-empty fields grounded in `evidence` pointers into the climb evidence pack:

1. `bottleneck_stage`: the declared stage (from `stage_names`, or `"cross-stage"`) where failures or missed work concentrate.
2. `intended_behaviour`: what that stage is supposed to do according to the harness contract.
3. `observed_signal`: the concrete failure/coverage/metric signal observed in the climb evidence pack (citing `evidence` pointers).
4. `corrective_edit`: the specific harness edit intended to resolve the bottleneck without overfitting to individual cases.

Proposals missing any of the four fields or citing non-existent evidence pack paths are refused before evaluation.

## Metrics and guards

Acceptance and non-regression are driven solely by the agent's settings and noise record—never hardcoded metric names:

- **Primary metric**: `settings.primary_metric` declares `name`, `direction` (`maximize` or `minimize`), and `target_gain`. On the climb stage, gain (oriented by `direction`) must exceed `accept_threshold(R)`. On the check stage, gain must exceed `0`.
- **Guards**: Each entry in `settings.guards` declares `metric`, `direction` (`maximize` as a lower-bound floor, `minimize` as an upper-bound ceiling), and `margin_kind`:
  - `noise_derived`: margin read from `noise_record.guard_margins[guard.name]` (or `guard.noise_key`).
  - `ratio`: multiplicative factor relative to baseline mean (e.g., `cost_per_case <= baseline * 1.25`).
  - `absolute`: fixed bound (either relative delta or absolute ceiling/floor specified by `margin_value`).
- **Matched cases**: Comparisons evaluate only cases scored in every round of both baseline and candidate, requiring at least `min_matched_fraction` of planned cases.
- **Cost & time**: Cost and wall time are distinct guards; a candidate cannot bypass a wall-time guard via a cost ratio or vice versa.

## Noise measurement

Each agent benchmark measures its run-to-run variance explicitly using:

```sh
python -m loop noise --agent <path/to/settings.toml> ...
```

- **Single source of truth**: Acceptance thresholds (`sigma`, `recommended_rounds`, `accept_thresholds`) and `noise_derived` guard margins (`guard_margins`) are read directly from the committed `noise_record` (`loop.noise-record.v1`), never duplicated by hand across tables.
- **Strict comparability**: Before starting or resuming a run, the core checks that the noise record's `agent`, `corpus_version`, `cases` (exact case list), `comparable_slots`, and `build_id` match the run's configuration. Any mismatch or missing record causes an immediate refusal (`refusal` ledger entry if inside a run, non-zero exit before starting).
- **Never measured unasked**: The loop never spends inference money running a noise pilot automatically on `run` or `iterate`.

## Optional judge slot

- Agents with exact, deterministic answer keys (such as the toy agent or exact-match evaluators) omit the `judge` slot in `AgentSettings`. They have no judge comparability check and no judge strength gate (`StrengthReport.verdict == "skipped_no_judge"`).
- Agents whose scoring or precision guards rely on a model judge declare a `judge` slot marked `comparable = true` and must implement `JudgeStrengthChecker.check_judge_strength`.

## Judge strength gate

Before running unattended iterations for an agent with a `judge` slot, the loop runs `check_judge_strength` against the agent's canary/mutation fixture (preventing silent constant-score collapse or judge drift):

- **Default refusal**: If `StrengthReport.verdict == "fail"`, the loop refuses to start (or stops with `strength-check-failed` / writes a `refusal` entry) and records the report and reason.
- **Explicit override (`--force-weak-judge`)**: An operator may pass `--force-weak-judge` to `run` or `iterate` to override a failing strength check. The loop records a `forced-run` entry in the ledger (`override: "force-weak-judge"`), marks every `iteration` entry in that run with `unverified_judge: true`, and stamps every winner's PR body with:
  > *"judge unverified, audit precision by hand before merging"*
- Failing judges are fixed in the adapter/judge, not removed.

## Recoverability and exact snapshots

Rollback never regenerates an inverse code diff:

- When a baseline is accepted or a winner is confirmed, the core writes a `SnapshotManifest` (`loop.snapshot-manifest.v1`) recording every exact built artifact (`path`, `sha256`, `size_bytes`, `kind`) and stores the immutable artifacts under the run/snapshot store.
- `python -m loop restore --agent <settings> ...` verifies SHA-256 digests against the `SnapshotManifest` and restores the exact stored artifact bytes. A missing or digest-mismatched artifact fails closed rather than silently rebuilding.

## Cost controls and budgets

Budgets are configured per agent in `BudgetsSpec` and enforced between trials (and between rounds/steps) rather than only at iteration boundaries:

- **Per-iteration budgets**: `iteration_max_cost_usd_equiv` and `iteration_max_wall_hours`. Exceeding either marks the iteration `invalid` (preserving cost/trial records so far).
- **Per-run budgets**: `run_max_iterations`, `run_max_cost_usd_equiv`, and `run_max_wall_hours`. Exceeding any stops the run with `stop` (`reason: "budget"`).
- **One run per agent**: Concurrency locking is scoped by `settings.name` (one active run per agent per machine). Different agents (for example, review, security, and invariants) can run concurrently on the same host; a second concurrent run of the same agent refuses immediately.

## Two harness layouts

The contract supports two harness repository layouts via `HarnessSpec.layout`:

1. **`external_repo`** (used by code review):
   - The harness lives in its own repository (`Daydream`) outside the benchmark/loop repository, pinned at a release tag/commit (`baseline_commit`).
   - Candidates are proposed in a worktree of an isolated clone of that external repo; `build_candidate` produces versioned wheels/archives; `land_winner` rebases onto the external repo's `origin/main` and opens a draft PR there, followed later by a pin-bump PR in the benchmark repo.
2. **`in_repo_dir`** (used by security and invariants):
   - The harness lives in a subdirectory of the adapter's own repository (`daydream-enterprise/<feature>/harness/`) at a `baseline_commit`.
   - Candidates may edit only files under `harness.editable_paths` (inside that harness directory); `build_candidate` builds the archive/binary from that directory; `land_winner` opens a draft PR against the adapter's own repository.

## What a trial is

A **trial** (`TrialRecord`, `loop.trial-record.v1`) represents **one case scored once** in a round.

- An adapter may invoke its harness multiple times inside a single trial when its evaluation protocol requires it (for example, running a vulnerable revision and then a fixed revision with the first run's findings to evaluate a pair condition).
- The core records one `TrialRecord` per case per round with a core envelope (`trial_id`, `run_id`, `iteration`, `round_number`, `stage`, `case_id`, `build_id`, `status`, `scored`, `usage` in USD cost, tokens, and seconds, and scalar `metrics`) plus an opaque `agent_payload` dictionary.
- The core persists `agent_payload` verbatim and passes it back to `score_trial_records` and `fill_evidence_pack`, without ever reading or parsing agent-specific fields inside `agent_payload`.
- A partial or failed trial sets `scored: false` and leaves missing scalar metrics as `null` (never synthesizing zeros).

## Versioned record schemas

All durable interchange records carry a `schema_version` string and validate against the JSON Schemas under [`loop/schemas/`](../loop/schemas/):

| Record | Schema file | `schema_version` | Purpose |
| --- | --- | --- | --- |
| Trial record | [`trial_record.schema.json`](../loop/schemas/trial_record.schema.json) | `loop.trial-record.v1` | Core envelope + opaque `agent_payload` for one case in one round. |
| Round summary | [`round_summary.schema.json`](../loop/schemas/round_summary.schema.json) | `loop.round-summary.v1` | Aggregated round counts, token/cost totals, metric spreads, and per-case outcomes. |
| Ledger entry | [`ledger_entry.schema.json`](../loop/schemas/ledger_entry.schema.json) | `loop.ledger-entry.v2` | Hash-chained JSONL entry (`run-start`, `iteration`, `confirmation`, `stop`, `landing`, `merge`, `refusal`, `forced-run`). |
| Proposal | [`proposal.schema.json`](../loop/schemas/proposal.schema.json) | `loop.proposal.v1` | Proposer output with mandatory 4-field `diagnosis`, `change`, `evidence`, `files`, and `message`. |
| Evidence pack | [`evidence_pack.schema.json`](../loop/schemas/evidence_pack.schema.json) | `loop.evidence-pack.v1` | Climb-only baseline evidence envelope with per-stage signals and untrusted-data notice. |
| Noise record | [`noise_record.schema.json`](../loop/schemas/noise_record.schema.json) | `loop.noise-record.v1` | Measured `sigma`, `accept_thresholds`, `guard_margins`, `comparable_slots`, and `corpus_version`. |
| Strength report | [`strength_report.schema.json`](../loop/schemas/strength_report.schema.json) | `loop.strength-report.v1` | Judge strength check verdict, thresholds, and reasons (`skipped_no_judge` when no judge slot). |
| Snapshot manifest | [`snapshot_manifest.schema.json`](../loop/schemas/snapshot_manifest.schema.json) | `loop.snapshot-manifest.v1` | Content-addressed manifest of exact baseline/winner artifacts and SHA-256 digests. |
| Records manifest | [`records_manifest.schema.json`](../loop/schemas/records_manifest.schema.json) | `loop.records-manifest.v1` | Sync manifest for private Hugging Face run records (`existentialbirds/loop-runs-<agent>`). |

**Cutover policy**: Cutover from Ledger schema `1` to `loop.ledger-entry.v2` happens between runs. Existing schema-1 ledgers stay readable, verifiable, and replayable, though they cannot be resumed on the v2 loop.

## Command-line interface

The unified CLI entrypoint is:

```sh
python -m loop <command> --agent <path-to-settings> [options]
```

Supported subcommands:

| Command | Purpose |
| --- | --- |
| `run` | Start or `--resume` a loop run for the agent (supports `--set`, `--baseline-name`, `--force-weak-judge`). |
| `iterate` | Execute a single iteration against the run's baseline and append its ledger entry. |
| `noise` | Measure run-to-run noise and write the agent's `noise_record`. |
| `strength` | Run the adapter's judge strength check and emit a `strength_report`. |
| `replay` | Re-derive round summaries, decisions, and ledger verdicts offline from persisted trial records. |
| `records` | Push or pull run records (`records_manifest`) to/from `settings.records_dataset`. |
| `restore` | Restore exact baseline or winner artifacts verified against a `snapshot_manifest`. |
| `land` | Rebase, sign, and open a draft pull request for a confirmed winner (or record `--merged` / `--bump`). |
| `ledger` | Inspect or verify (`verify`, `show`, `ideas`) a run's hash-chained ledger. |
| `prune` | Clean expired or rejected transient artifacts while preserving all durable records. |
| `conformance` | Run the adapter conformance suite against an agent's adapter and settings. |

**Backward compatibility**: Existing `python -m loop.<module>` entry points (`loop.run`, `loop.iterate`, `loop.noise`, `loop.canary`, `loop.rounds`, `loop.decide`, `loop.evidence`, `loop.propose`, `loop.guard`, `loop.confirm`, `loop.land`, `loop.ledger`, `loop.prune`, `loop.sets`) continue working unchanged for code review until the final migration and documentation cutover.

## Adapter conformance kit

Every adapter validates offline (`$0` spend, zero live model calls) via:

```sh
python -m loop conformance --agent <path-to-settings> [--adapter <module:attr>] [--fixtures-dir <dir>] [--json]
```

And via the `pytest11` entry point (`loop_conformance` fixture and `assert_adapter_conformance(...)` in [`loop/conformance_plugin.py`](../loop/conformance_plugin.py)), which downstream repositories pinning `loop` receive automatically.

An adapter supplies offline fixtures either by implementing [`ConformanceAdapter.conformance_fixtures`](../loop/contract.py) (returning [`ConformanceFixtures`](../loop/contract.py)) or via a fixture directory (`--fixtures-dir <dir>` or `<agent_dir>/conformance/` holding `fixtures.json`, `run/`, optional `trial_records.json`, `malformed_candidate/`, and optional `strength_report.json`). The kit runs all 10 checks and exits non-zero if any check fails:

1. **`settings`**: settings load and validate, declaring primary metric, guards, slots, stages, budgets, and `records_dataset`.
2. **`deterministic_scorer`**: two runs of `score_trial_records` over fixture trial records produce byte-equal output with sockets blocked, and recorded round summaries recompute from their trial records.
3. **`evidence_pack`**: evidence pack built from the climb fixture names only `climb_cases` (no check or held-out cases) and uses only declared `stage_names`.
4. **`validate_step`**: `validate_candidate` refuses the adapter's malformed fixture candidate.
5. **`guard_policy`**: the candidate guard refuses edits outside `editable_paths` and inside `protected_paths`.
6. **`confirmation`**: confirmation returns one word (`confirmed`, `not-confirmed`, or `regressed`) and leaves no held-out score behind.
7. **`judge_strength`**: any `judged=True` metric/guard (or `judge_slot`) has a comparable judge slot and passing `check_judge_strength` (`skipped_no_judge` when unjudged).
8. **`noise_record`**: a `loop.noise-record.v1` record exists and matches the fixture's `comparable_slots` and `climb_cases`.
9. **`record_cleanliness`**: the fixture run record folder holds no excluded kind (no transcripts, checkouts, evidence packs, held-out scores, or held-out case lists).
10. **`replay`**: `loop.replay` on the fixture run passes offline.

## Rules carried over unchanged

The following invariants from the original review loop apply to every agent without exception:

1. **Draft PRs and human merge**: A confirmed winner is opened only as a draft pull request that a person reviews and merges; the loop never marks a PR ready, enables auto-merge, or merges code. At most `max_unmerged_winners` (1) unmerged winner may sit open per agent.
2. **Held-out isolation**: Only `confirm` reads the held-out split. It runs in a separate process boundary, returns a single word (`confirmed`, `not-confirmed`, or `regressed`), writes no held-out score or case name anywhere (stdout, ledger, PR body, or evidence pack), and enforces `holdout_max_uses`.
3. **Climb-only proposer evidence**: Only climb-split baseline evidence reaches the proposer (`fill_evidence_pack` and `propose` never read check-split or held-out trials).
4. **No test weakening or benchmark leakage**: Candidates may never delete tests, reduce test counts, add skips/xfails/coverage exclusions, edit protected paths, or embed case names or benchmark identifiers.
5. **No silent model substitution**: If a required login, API key, or tool is missing, the loop stops and names what is missing; it never substitutes another model, judge, or reviewer.
