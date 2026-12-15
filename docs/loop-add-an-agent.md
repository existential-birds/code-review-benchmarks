# Add an Agent to the General Loop

This guide walks through plugging a new agent into the general improvement loop behind [`docs/loop-contract.md`](loop-contract.md), using the public toy date-normalization agent in [`adapters/toy/`](../adapters/toy/) as the worked example and ending with the offline conformance kit (`python -m loop conformance`).

## Boundary and directory layout

The public core (`loop/` and `loop_spec/`) never imports from `adapters/` or `benchmarks/`. Downstream repositories can install `general-loop` at a tagged release and keep private corpora, held-out lists, harnesses, and seeds in their own repository (there is no private fork of `loop/`).

By default, `loop.paths.resolve_adapter` resolves `--agent <path>` using `name` (with `-` replaced by `_`) to `adapters.<slug>` and looks for `get_adapter`, `ADAPTER`, or an `AgentAdapter` subclass. Agents living outside `adapters/` pass `--adapter <module:attr>`.

The toy adapter shows the minimal layout:

```text
adapters/toy/
  __init__.py               # re-exports ToyAdapter and get_adapter
  agent.toml                # typed AgentSettings
  adapter.py                # AgentAdapter + ConformanceAdapter implementation
  corpus.py                 # deterministic dev-split loader (refuses holdout)
  cases.json                # 30 climb + 30 check dev cases
  holdout.json              # isolated held-out cases (loaded only by confirm.py)
  confirm.py                # held-out confirmation inside ConfirmContext
  evidence.py               # climb-only EvidencePackEnvelope builder
  guard.py                  # GuardPolicy + loop_spec static validate_candidate
  metrics.py                # pure offline score_trial_records + side_rounds
  runner.py                 # 2-node harness runner (live HTTP + RecordedBackend)
  recorded_responses.json   # SHA-256 cassette for $0 offline execution
  noise.json                # committed loop.noise-record.v1
  harness/
    graph.json              # loop.graph-spec.v1 topology
    prompts/
      solver.md             # stage 1 prompt template ({{ task }})
      formatter.md          # stage 2 prompt template ({{ draft_date }})
```

## Step 1: Declare `agent.toml`

Every agent supplies a single TOML file validated at load time by `loop.settings.validate_file` into `AgentSettings` ([`adapters/toy/agent.toml`](../adapters/toy/agent.toml)):

- **Identity & metadata**: `name` (`[a-z0-9][a-z0-9_-]*`, used for per-agent locking and `loop-runs/<name>/`), `records_dataset` (`existentialbirds/loop-runs-<agent>`), `noise_record_path`, `auto_open_pr`, `max_proposal_attempts`, and non-empty `stage_names` (`["solver", "formatter"]`).
- **Primary metric (`[primary_metric]`)**: `name` (`"accuracy"`), `direction` (`"maximize"` or `"minimize"`), `target_gain` (`> 0`), and `judged` (`false` when exact-match).
- **Non-regression guards (`[[guards]]`)**: at least one guard with `metric`, `direction`, and `margin_kind`:
  - `ratio`: multiplicative ceiling/floor against baseline (`cost_per_case <= 1.25 * baseline`).
  - `noise_derived`: margin read from `noise_record.guard_margins` (`unfinished` via `noise_key = "incomplete_margin"`).
  - `absolute`: fixed threshold (`output_length <= 32.0`).
- **Slots (`[slots.<role>]`)**: mark model roles that affect score comparability with `comparable = true` (`[slots.solver]`), and mark proposer roles `comparable = false` (`[slots.proposer]`). Omit `judge_slot` when scoring is deterministic; set `judge_slot = "judge"` (with `comparable = true`) when any metric or guard sets `judged = true`.
- **Budgets (`[budgets]`)**: `rounds_max`, per-iteration and per-run cost/wall limits, `plateau_iterations`, `invalid_streak_stop`, `limit_backoff_minutes`, `max_unmerged_winners`, `concurrency`, `trial_retries`, and optional `trial_max_wall_seconds`.
- **Splits (`[splits]`)**: explicit `climb_cases`, `check_cases`, `corpus_version`, `min_matched_fraction`, `holdout_rounds`, `holdout_max_uses`, `baseline_max_age_days`, `keep_rejected_jobs`, `futility_stop`, `accept_z`, and optional `canary_cases` / `canary_every`.
- **Harness (`[harness]`)**: `layout = "in_repo_dir"` (harness lives in a subdirectory such as `"adapters/toy/harness"`) or `"external_repo"` (separate repository such as Daydream), `location`, `baseline_commit`, `editable_paths`, `protected_paths`, `max_diff_files`, `max_diff_lines`, `gate_timeout_seconds`, and optional `smoke_case`.

Validate the toy settings file directly with zero network calls:

```sh
.venv/bin/python -c "from pathlib import Path; from loop import settings; s = settings.validate_file(Path('adapters/toy/agent.toml')); print(s.name, s.primary_metric.name, list(s.stage_names))"
```

## Step 2: Harness, static validation, and candidate guard

The loop enforces a strict pre-trial pipeline before any climb trial starts:

```text
guard -> validate_candidate -> build_candidate -> one-case smoke test
```

1. **Candidate guard (`guard_policy`)**: [`adapters/toy/guard.py`](../adapters/toy/guard.py) builds a `GuardPolicy` from `AgentSettings` (`editable_paths`, `protected_paths`, `max_diff_files`, `max_diff_lines`) and adds `disallowed_names` covering `climb_cases` and `check_cases` so candidates cannot hardcode benchmark case IDs.
2. **Typed graph spec & static validation (`loop_spec` + `validate_candidate`)**: [`adapters/toy/harness/graph.json`](../adapters/toy/harness/graph.json) defines the two-node `loop.graph-spec.v1` pipeline (`solver -> formatter`) with prompt templates under `prompts/`. Inside `validate_candidate`, [`adapters/toy/guard.py`](../adapters/toy/guard.py) exports the candidate commit via `git archive`, refuses symlinks, runs `loop_spec.load_spec` and linear-time `loop_spec.validate_spec`, checks that every node role appears in `settings.stage_names` and every prompt file is non-empty, and computes `loop_spec.diff_specs` against the baseline. Any broken spec returns `ValidationResult(accepted=False, refusals=(...))` before any trial runs.
3. **Candidate build & smoke test**: `build_candidate` packages the harness archive and `build.json` into `BuildResult` with SHA-256 `ArtifactEntry` records for snapshotting. `loop.guard.run_pretrial` then runs a one-case `smoke` trial on `harness.smoke_case` via `adapter.run_round`.

Validate the toy harness graph statically with `loop_spec` and type-check the public contracts:

```sh
.venv/bin/python -c "from pathlib import Path; import loop_spec; spec, base = loop_spec.load_spec(Path('adapters/toy/harness/graph.json')); print(loop_spec.validate_spec(spec, base_dir=base))"
```

```sh
.venv/bin/python -m mypy --strict loop/contract.py loop_spec
```

## Step 3: Isolate the held-out split and `confirm`

Keep dev cases and held-out cases physically separate:

- [`adapters/toy/corpus.py`](../adapters/toy/corpus.py) reads only `cases.json` (`climb` and `check`) and raises `ValueError` if called with `'holdout'`.
- [`adapters/toy/holdout.json`](../adapters/toy/holdout.json) is listed in `harness.protected_paths` and is read **only** by [`adapters/toy/confirm.py`](../adapters/toy/confirm.py) inside an active `loop.confirm.ConfirmContext` (`ctx.load_holdout_list`).
- `adapter.confirm` (or `loop.confirm.confirm_isolated` subprocess) returns only one word—`"confirmed"`, `"not-confirmed"`, or `"regressed"`—and writes no held-out scores or held-out case IDs to stdout, `out_dir`, the ledger, or PR bodies.
- `loop/confirm.py` enforces `splits.holdout_max_uses` via `uses.json` and stops with `held-out-worn` when exhausted.

## Step 4: Implement `AgentAdapter` execution, scoring, and evidence

[`adapters/toy/adapter.py`](../adapters/toy/adapter.py) implements `AgentAdapter` (`round_mode = 'per_case'` so `loop.rounds.schedule_rounds` runs trials concurrently with atomic per-trial persistence and inter-trial budget checks):

1. **`check_prerequisites(settings)`**: Fails loudly naming the missing key (`OPENROUTER_API_KEY` or `OPENAI_API_KEY`) in live mode, or verifies `recorded_responses.json` when `TOY_BACKEND=recorded`. Never substitutes another model.
2. **`baseline_build(settings)` & `build_candidate(settings, worktree, commit, out_dir)`**: Return `BuildResult` carrying exact `ArtifactEntry` paths, sizes, and SHA-256 digests so `loop.restore` can snapshot and restore exact artifacts without rebuilding.
3. **`run_round` / `run_case`**: Executes each case in `cases` for `split` (`'smoke'`, `'climb'`, `'check'`; refusing `'holdout'`) and emits one `TrialRecord` (`loop.trial-record.v1`) per case with `usage`, scalar `metrics`, and opaque `agent_payload` (prompts, stage outputs, expected/actual output). Failed trials set `scored=False` and leave missing metrics as `None` (never `0.0`).
4. **`score_trial_records(settings, records, split)`**: Pure offline aggregation in [`adapters/toy/metrics.py`](../adapters/toy/metrics.py) returning `RoundSummary` (`loop.round-summary.v1`). It must make zero network or model calls and produce byte-identical output across repeated calls so `python -m loop replay` reproduces identical verdicts offline. If the adapter uses custom per-subset pooling, expose `adapters.<slug>.metrics.side_rounds`.
5. **`fill_evidence_pack(settings, records, summary, out_dir)`**: [`adapters/toy/evidence.py`](../adapters/toy/evidence.py) refuses any non-climb summary or record, builds per-stage `StageSignal` objects matching `settings.stage_names`, writes `index.json` (`loop.evidence-pack.v1`) and `cases/<case_id>.json`, and emits `evidence_id` pointers that proposers cite in their mandatory four-field `diagnosis` (`bottleneck_stage`, `intended_behaviour`, `observed_signal`, `corrective_edit`).
6. **`land_winner(...)` & `usage_limit_patterns(settings)`**: Delegates to `loop.land.land` (respecting `dry_run` when `auto_open_pr = false`) and returns compiled regexes for provider quota/rate-limit messages.

## Step 5: Measure baseline noise

Run `loop noise` against the baseline on `splits.climb_cases` to generate `noise_record_path` (`adapters/toy/noise.json`, schema `loop.noise-record.v1`). Even when a deterministic cassette produces zero variance across rounds, `loop.noise` applies a positive binomial SE floor (for rates like `accuracy`) or Poisson SD floor (for counts like `unfinished`) so `sigma` and `accept_thresholds` remain well-defined.

Run the toy noise measurement offline to a temporary file (`$0` spend):

```sh
TOY_BACKEND=recorded .venv/bin/python -m loop noise --agent adapters/toy/agent.toml --rounds 2 --output /tmp/toy-noise-check.json
```

## Step 6: Judge strength gate (when using a model judge)

- If your agent has exact ground-truth scoring (like `toy`), omit `judge_slot` and keep `judged = false` on `primary_metric` and all `guards`. `loop strength` reports `skipped_no_judge`:

```sh
.venv/bin/python -m loop strength --agent adapters/toy/agent.toml
```

- If your agent scores with an LLM judge, declare `judge_slot = "judge"`, mark `[slots.judge] comparable = true`, and implement `JudgeStrengthChecker.check_judge_strength` returning `StrengthReport` (`loop.strength-report.v1`) with `mcc`, `false_admit_rate`, `constant_verdicts`, planted-item/mutation checks, and `judge_slot` / `prompt_hash` / `settings_hash` provenance (see [`adapters/review/strength.py`](../adapters/review/strength.py)).

## Step 7: Offline tests and the conformance finish line

Write offline unit and end-to-end tests using recorded responses and scripted proposers (see [`tests/test_toy_agent.py`](../tests/test_toy_agent.py), which exercises full `accepted-on-dev -> confirmed -> dry-run land -> records push/pull -> replay`, `rejected`, broken `loop_spec` refusal, and held-out isolation with network sockets blocked):

```sh
.venv/bin/pytest -q tests/test_toy_agent.py
```

The finish line for any new adapter is passing all 10 `$0` offline checks in `python -m loop conformance`:

1. `settings` — `agent.toml` loads and validates all contract fields.
2. `deterministic_scorer` — two `score_trial_records` runs with sockets blocked produce byte-equal output, and fixture round summaries recompute identically.
3. `evidence_pack` — `fill_evidence_pack` names only `climb_cases` and declared `stage_names`.
4. `validate_step` — `validate_candidate` refuses the adapter's malformed candidate fixture with structured refusals.
5. `guard_policy` — `guard.check` refuses edits outside `editable_paths` and inside `protected_paths`.
6. `confirmation` — `confirm` returns one word (`confirmed`, `not-confirmed`, or `regressed`) with no held-out scores written.
7. `judge_strength` — passing strength report when `judge_slot` is configured, or `skipped_no_judge` when unjudged.
8. `noise_record` — `loop.noise-record.v1` exists and matches `comparable_slots` and `climb_cases`.
9. `record_cleanliness` — fixture run directory contains zero excluded paths (no transcripts, checkouts, evidence packs, held-out scores, or held-out lists).
10. `replay` — `python -m loop replay` passes offline on the fixture run.

Provide fixtures via `ConformanceAdapter.conformance_fixtures(settings, work_dir)` or a `--fixtures-dir` (`<agent_dir>/conformance/`), then run the CLI conformance check and pytest `loop_conformance` plugin:

```sh
.venv/bin/python -m loop conformance --agent adapters/toy/agent.toml
```

```sh
.venv/bin/python -m loop conformance --agent adapters/review/agent.toml
```

```sh
.venv/bin/pytest -q tests/test_loop_conformance.py
```

Downstream repositories pinning `general-loop` automatically receive the `loop_conformance` pytest fixture and `assert_adapter_conformance` helper via the `pytest11` entry point:

```python
def test_my_agent_conforms(loop_conformance):
    loop_conformance("path/to/agent.toml")
```
