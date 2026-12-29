# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- [Validation Bench](benchmarks/validationbench/README.md) v0.1: a converter that runs Daydream on Greptile's 168 pull requests, `make validation-bench-source`, [`experiments/validationbench.yaml`](experiments/validationbench.yaml), and a report (`python -m benchmarks.validationbench.report jobs/<job>`) that lists a full run among the published results. The suite's own judge scores each review on a ChatGPT subscription, with upstream's grader and precision instruction.
- Offline adapter conformance kit ([`loop/conformance.py`](loop/conformance.py), `python -m loop conformance --agent <path>`) and `pytest11` plugin ([`loop/conformance_plugin.py`](loop/conformance_plugin.py) registered in [`pyproject.toml`](pyproject.toml)) providing `loop_conformance` and `assert_adapter_conformance`, running all 10 `$0` offline checks against [`docs/loop-contract.md`](docs/loop-contract.md) (settings validation, byte-equal socket-blocked scorer and summary recomputation, climb-only stage-checked evidence pack, malformed candidate validation refusal, candidate guard outside/protected-path refusal, held-out confirmation one-word isolation, judge strength gate and `skipped_no_judge` handling, `loop.noise-record.v1` verification, record-folder exclusion cleanliness, and offline `loop.replay` verification), [`ConformanceFixtures`](loop/contract.py)/[`ConformanceAdapter`](loop/contract.py) protocols, offline conformance fixtures on [`ReviewAdapter`](adapters/review/adapter.py), and per-check negative tests in [`tests/test_loop_conformance.py`](tests/test_loop_conformance.py) ([existential-birds/daydream-cloud#783](https://github.com/existential-birds/daydream-cloud/issues/783)).
- Step-by-step adapter author guide ([`docs/loop-add-an-agent.md`](docs/loop-add-an-agent.md)) using [`adapters/toy/`](adapters/toy/) as the worked example from `agent.toml` and `loop_spec` validation through `python -m loop conformance` ([existential-birds/daydream-cloud#787](https://github.com/existential-birds/daydream-cloud/issues/787)).
- Private Hugging Face run-records sync ([`loop/records.py`](loop/records.py), `python -m loop records push|pull|list --agent <path> [<run>]`) syncing only non-held-out run records (`ledger.jsonl`, `resumes.jsonl`, `patches/`, `artifacts/` summaries and trials, `snapshots/`, confirmation words/uses, `noise.json`, `strength/` reports, `settings.toml`, and `loop.records-manifest.v1` SHA-256 manifests) to `settings.records_dataset`, creating missing datasets as `private=True` and refusing non-private datasets, excluding transcripts, repository checkouts, evidence packs, held-out scores, and held-out case lists, keeping Hugging Face tokens out of proposer containers and logs, pushing automatically after every ledger append and stop in [`loop/run.py`](loop/run.py), [`loop/iterate.py`](loop/iterate.py), and [`loop/land.py`](loop/land.py) (retrying failed pushes on the next append and stopping with `infrastructure` after three consecutive failures), gating [`loop/prune.py`](loop/prune.py) `--run <run> --records` on a verified matching pushed manifest, and supporting pull-and-replay anywhere with [`loop/replay.py`](loop/replay.py) ([existential-birds/daydream-cloud#782](https://github.com/existential-birds/daydream-cloud/issues/782)).
- Offline deterministic run replay ([`loop/replay.py`](loop/replay.py), `python -m loop replay --agent <path> <run>`) verifying `ledger.jsonl` hash chains, `MANIFEST.json` and recorded artifact SHA-256 digests, recomputing round summaries from persisted trial records (both `loop.round-summary.v1` and Schema 1 review runs via `ReviewAdapter.rescore_summary` / [`adapters/review/rounds.py`](adapters/review/rounds.py)), applying `run-start` settings and `resumes.jsonl` overrides, and re-running `loop.decide.decide` round by round (including futility early stopping and `check` stages) to prove verdict, reason, and gain parity offline with a synthetic Schema 1 fixture under `tests/fixtures/loop-replay/replay-fixture-1/` ([existential-birds/daydream-cloud#777](https://github.com/existential-birds/daydream-cloud/issues/777)).
- Judge strength gate ([`loop/strength.py`](loop/strength.py), `python -m loop strength`), computing Matthews correlation (`mcc`), `false_admit_rate`, `constant_verdicts`, planted-item/mutation checks, and judge provenance (`judge_slot`, `prompt_hash`, `settings_hash`) against configured `min_agreement`, `max_false_admit_rate`, and `strength_every` thresholds; refuses weak, constant, or stale-configuration judges with a `refusal` ledger entry before running any trials, records every check (`run-start`, `strength`, `refusal`, `override`) across start, resume, and `strength_every` intervals, enforces `--force-weak-judge` (`override` entry + `judge_unverified: true` on every iteration), refuses settings declaring a `judged` metric without a `judge_slot`, and moves review's canary into [`adapters/review/canary.py`](adapters/review/canary.py) and [`adapters/review/strength.py`](adapters/review/strength.py) behind `ReviewAdapter.check_judge_strength` ([existential-birds/daydream-cloud#780](https://github.com/existential-birds/daydream-cloud/issues/780)).
- Exact artifact snapshotting and deterministic restore ([`loop/restore.py`](loop/restore.py), [`adapters/review/snapshots.py`](adapters/review/snapshots.py), `python -m loop restore`): records `loop.snapshot-manifest.v1` manifests and SHA-256 digests for baselines and candidates reaching scoring, retains immutable artifact files for baselines and accepted winners (digest and patch only for rejected candidates), refuses run start with a `refusal` ledger entry if the baseline artifact is missing or digest-mismatched, restores stored artifacts without rebuilding (preparing pin updates for `external_repo` and reverting winner merges while checking `in_repo_dir` harness tree hashes), and preserves ledger-referenced snapshots across all [`loop/prune.py`](loop/prune.py) modes ([existential-birds/daydream-cloud#781](https://github.com/existential-birds/daydream-cloud/issues/781)).
- General noise measurement command (`python -m loop noise --agent <path> [--rounds N]`) in [`loop/noise.py`](loop/noise.py) running baseline rounds through `AgentAdapter` with zero `benchmarks/` or `adapters/` imports, computing per-metric spreads, `sigma` with binomial (rate) or Poisson (count) zero-spread floors, `recommended_rounds`, `accept_thresholds` for `R = 1..rounds_max`, `noise_derived` guard margins, and provenance (`comparable_slots`, `corpus_version`, `build_id`, `cases`, `cases_sha256`), external record registration (`register_record`), review conversion (`adapters/review/noise.py` -> `adapters/review/noise.json`), and staleness refusal recording `refusal` ledger entries (`gate: "noise"`) on missing, mismatched-slot, mismatched-corpus, or mismatched-case-list records ([existential-birds/daydream-cloud#779](https://github.com/existential-birds/daydream-cloud/issues/779)).
- Unified CLI entry point (`python -m loop`, [`loop/__main__.py`](loop/__main__.py)) dispatching `loop` subcommands while keeping `python -m loop.<module>` aliases, per-agent path and adapter resolution ([`loop/paths.py`](loop/paths.py)), [`ReviewAdapter`](adapters/review/adapter.py) wiring review's modules behind `AgentAdapter`, and end-to-end contract tests ([`tests/test_loop_general.py`](tests/test_loop_general.py)) ([existential-birds/daydream-cloud#775](https://github.com/existential-birds/daydream-cloud/issues/775)).
- General round scheduler (`loop/rounds.py:schedule_rounds`) supporting both `batch` mode and `per_case` worker-pool mode with crash-safe atomic `TrialRecord` persistence (`loop.trial-record.v1`), inter-trial iteration and run cost/wall budget checks with clean stop and resume without rerunning finished trials, settings-driven `unscored_fraction` validation, explicit `run_root` path derivation with zero `benchmarks/` or `adapters/` imports in `loop/rounds.py`, and `ReviewRoundAdapter` (`adapters/review/rounds.py`) wrapping `harbor run`, reading trials with `benchmarks/daydream/rounds.read_trial`, and reproducing `RoundSummary` (`loop.round-summary.v1`) from persisted trial records alone ([existential-birds/daydream-cloud#770](https://github.com/existential-birds/daydream-cloud/issues/770)).
- Ledger v2 (`loop.ledger-entry.v2`) in [`loop/ledger.py`](loop/ledger.py) supporting generic agent runs with adapter-validated `agent_payload`, explicit `runs_dir` / `--runs-dir`, `refusal` and `override` (`forced-run`) entry kinds, agent-declared stop reasons, reserved iteration fields (`validation`, `diagnosis`, `snapshot`, `change_summary`, `judge_unverified`), and Schema 1 read/verify/`ideas` compatibility while refusing to resume Schema 1 runs ([existential-birds/daydream-cloud#771](https://github.com/existential-birds/daydream-cloud/issues/771)).
- Standalone typed graph-specification library ([`loop_spec/`](loop_spec/)), JSON Schema
  ([`loop_spec/schemas/graph_spec.schema.json`](loop_spec/schemas/graph_spec.schema.json)), iterative
  linear-time static validator, non-rendering `{{ name }}` template variable extraction, structural
  diff (`diff_specs`), reference documentation ([`docs/loop-spec.md`](docs/loop-spec.md)),
  `mypy --strict loop_spec` in `make test`, and corpus/timing/property/import tests in
  [`tests/test_loop_spec.py`](tests/test_loop_spec.py)
  ([existential-birds/daydream-cloud#778](https://github.com/existential-birds/daydream-cloud/issues/778)).
- General improvement loop plug-in contract ([`docs/loop-contract.md`](docs/loop-contract.md)), typed `Protocol` interfaces and frozen dataclasses ([`loop/contract.py`](loop/contract.py)), versioned JSON Schemas under [`loop/schemas/`](loop/schemas/), `mypy --strict` checking in `make test` with pinned `mypy` in `pyproject.toml`, schema validation tests, and general loop terms in [`GLOSSARY.md`](GLOSSARY.md) ([existential-birds/daydream-cloud#767](https://github.com/existential-birds/daydream-cloud/issues/767)).
- `loop.prune --expired`, run by `loop.run` at every start and resume: removes the catalogs,
  Harbor jobs, left-over images and evidence packs of loop rounds older than
  `baseline_max_age_days` that no unfinished run or pending confirmation needs, keeping
  ledgers, patches, summaries, verdicts and the held-out use count.
- `system1` in the `[reviewer]` slot turns on Daydream's System 1 (Jev) for the Pi reviewer through
  its OpenRouter key: `off` (the default, and what every earlier score ran), `base`
  (`DAYDREAM_SYSTEM1_ENABLED` alone) or `all` (also skip-non-behavioral, fast-reject-claims and
  cross-assignment gating). Catalogs, summaries and ledgers record it, so the loop never compares
  scores made with and without it.

### Changed

- Rewrite [`docs/loop.md`](docs/loop.md) as the general-loop operator guide across all 11 CLI commands, prerequisites, noise measurement, judge strength and forced runs, all 9 stop reasons, resume, records/replay, landing, exact snapshot restore, per-agent isolation, and settings provenance, and bring [`AGENTS.md`](AGENTS.md), [`GLOSSARY.md`](GLOSSARY.md), and [`README.md`](README.md) up to date with `adapters/review/agent.toml` and the general loop ([existential-birds/daydream-cloud#787](https://github.com/existential-birds/daydream-cloud/issues/787)).
- Include the offline `python -m loop replay --agent ... <run>` command in generated PR bodies in [`loop/land.py`](loop/land.py) and [`adapters/review/land.py`](adapters/review/land.py) ([existential-birds/daydream-cloud#777](https://github.com/existential-birds/daydream-cloud/issues/777)).
- Generalize the landing handshake (`loop/land.py`) over `external_repo` and `in_repo_dir` harness layouts with zero `benchmarks/` or `adapters/` imports and no Daydream or `build.json` references, enforcing `confirmed` and `max_unmerged_winners`, re-running guard/validate/build/smoke when `main` moves, generating ledger-only PR bodies with climb and check scores and the forced-run audit banner (`Judge unverified: audit precision by hand before merging.`) on line 1, opening draft PRs and recording `landing`/`merge` entries, refusing `--bump` on `in_repo_dir` harnesses, and moving Daydream's PR template, `CHANGELOG.md` rule, commit signing, and `benchmarks/daydream/build.json` pin bump into `adapters/review/land.py` ([existential-birds/daydream-cloud#776](https://github.com/existential-birds/daydream-cloud/issues/776)).
- Generalize `loop.run` and `loop.iterate` over `AgentAdapter` (`loop/contract.py`) with zero static or runtime imports of `benchmarks` or `adapters` under `loop/`, per-agent concurrency locks and isolated roots allowing concurrent runs across agents while refusing a second run of the same agent with the holder's name, adapter-supplied usage limit patterns and canary hooks, per-iteration/per-run budget/stop/resume handling across all stop reasons, primary-metric reporting, `EvidencePackEnvelope` pack materialization, and optional-field tolerance in `Settings.effective()`, while keeping `review` compatible on its legacy paths ([existential-birds/daydream-cloud#775](https://github.com/existential-birds/daydream-cloud/issues/775)).
- Generalize proposing and climb-only evidence packs (`loop.propose`, `loop.evidence`, `loop/proposer.md`, `loop/seeds.md`) to work with any agent's `external_repo` or `in_repo_dir` harness, validate every case id in the `EvidencePackEnvelope` (`loop.evidence-pack.v1`) against `splits.climb_cases`, enforce the mandatory four-field `diagnosis` (`bottleneck_stage` against `stage_names` or `stage_a->stage_b` edges, and `observed_signal` citing an `evidence_id` in the pack), restrict proposer container mounts and environment variables to the harness copy, evidence pack, output, and proposer login, and move Daydream review evidence packaging (`explore`, `verify`, `synthesize` stage signals), prompt guidance, and seeds to `adapters/review/` ([existential-birds/daydream-cloud#773](https://github.com/existential-birds/daydream-cloud/issues/773)).
- Isolate held-out confirmation and use-cap enforcement in `loop/confirm.py` (`ConfirmContext` as the only way for adapters to load held-out lists, subprocess-isolated `confirm_isolated` returning only one word `confirmed`/`not-confirmed`/`regressed`, one-verdict-per-candidate reuse without rerunning, and `held-out-worn` refusal at `holdout_max_uses` without importing `benchmarks/` or `adapters/` or naming benchmarks) and move code review's two-benchmark confirmation rule (`reviewbench` `test` + `aacr` `holdout`), spread margins, and initial use counts to `adapters/review/confirm.py` ([existential-birds/daydream-cloud#774](https://github.com/existential-birds/daydream-cloud/issues/774)).
- Generalize candidate checks (`loop.guard`) behind agent-supplied `GuardPolicy`, `validate_candidate`, `build_candidate`, and a mandatory one-case `smoke` test through `round_runner` (`guard -> validate -> build -> smoke` in strict order, recording structured `validation` and `smoke_cost` and retrying within `max_proposal_attempts` before the incumbent stands), and move Daydream's protected paths, tool settings files, pytest test-integrity rules, benchmark names/keywords, and `make check` gate to `adapters/review/guard.py` ([existential-birds/daydream-cloud#772](https://github.com/existential-birds/daydream-cloud/issues/772)).
- Generalize `loop.decide` over declared `primary_metric` (`maximize`/`minimize`), declared `guards` (`noise_derived`, `ratio`, and `absolute` margin kinds in the guard's direction), adapter-named differing identity keys, and adapter-provided per-round scorers without importing `benchmarks/` or `adapters/` or referencing review metric names; move ReviewBench pooled per-round metric scoring to `adapters/review/metrics.py` while preserving review verdicts and reason texts ([existential-birds/daydream-cloud#769](https://github.com/existential-birds/daydream-cloud/issues/769)).
- Generalize agent settings loading (`loop.settings`, `loop.slots`) to validate declared `AgentSettings` (`primary_metric`, `guards` with separate cost and wall-time ratios, comparable/non-comparable `slots`, `budgets` including `trial_max_wall_seconds`, `splits`, `stage_names`, `harness`) once at CLI entry points via `--agent`, refuse `--set` overrides on held-out rule keys, pass settings down through `loop.rounds`, `loop.confirm`, `loop.guard`, `loop.sets`, and `loop.land`, move review settings and Daydream/Pi backend slot checks to `adapters/review/agent.toml` and `adapters/review/slots.py`, decouple `benchmarks/*` from `loop.settings` and `loop.slots`, and remove the unread `climb_benchmark` and `aacr_in_climb` settings ([existential-birds/daydream-cloud#768](https://github.com/existential-birds/daydream-cloud/issues/768)).
- Pin Daydream [`0.65.0`](https://github.com/existential-birds/daydream/releases/tag/v0.65.0) (`98a2d2e`)
  in `benchmarks/daydream/build.json` and as the review loop's `baseline_commit`, from `0.52.0` at
  `5298503`, with the same Codex and Pi CLIs. Reviews now take repositories of any size
  ([existential-birds/daydream#2302](https://github.com/existential-birds/daydream/pull/2302)), take
  a repository's `AGENTS.md` into account, and stop at once on a provider's spending limit
  ([existential-birds/daydream#2320](https://github.com/existential-birds/daydream/pull/2320)).
  Catalogs and loop runs built for `5298503` must be regenerated.
- Pin Daydream [`0.52.0`](https://github.com/existential-birds/daydream/releases/tag/v0.52.0) (`5298503`)
  in `benchmarks/daydream/build.json`, from `0.43.0` at `b4b803a`, with the Pi CLI it requires
  (`1.10.0`, from `1.6.0`) and the same Codex CLI (`0.171.0`). The reviewer image also installs the
  `daydream-atif` wheel built from the same commit, pinned by its own hash. Catalogs and loop runs
  built for an earlier pin must be regenerated. The reviewer command uses the `0.52.0` spellings:
  `--capture-data DIR` for capture, and no `--review` or `--no-capture-data`.
- The reviewer runs Daydream's supported headless review
  ([existential-birds/daydream#2122](https://github.com/existential-birds/daydream/issues/2122)):
  `daydream review --non-interactive` of the pinned head, read through its
  `daydream.review-result.v1` result file, whose findings Daydream redacts as it does evidence
  ([existential-birds/daydream#2127](https://github.com/existential-birds/daydream/pull/2127)), with the trajectory from `daydream-atif export`
  ([existential-birds/daydream#2123](https://github.com/existential-birds/daydream/issues/2123)).
  The suite imports no Daydream module. `execution.json` is schema 3: `result`, `command` and
  `exit_code` replace `terminal_result`, `resolved_configuration` and `runner_exit_code`, and the
  pinned comparison no longer carries Daydream's `diff_key`. The loop's evidence reads
  `daydream.run.v6` records, and an incomplete round no longer has a `cause`. A review case whose
  repository carries its own Daydream settings (`.daydream.toml` or `[tool.daydream]`) fails
  instead of running under them.
- Pin Daydream [`0.43.0`](https://github.com/existential-birds/daydream/releases/tag/v0.43.0) (`b4b803a`)
  in `benchmarks/daydream/build.json`, from `0.40.0` at `86da319`, keeping the pinned Codex CLI
  (`0.171.0`) and Pi CLI (`1.6.0`). Catalogs and loop runs built for `86da319` must be regenerated
  ([#96](https://github.com/existential-birds/code-review-benchmarks/issues/96),
  [existential-birds/daydream#2014](https://github.com/existential-birds/daydream/issues/2014)).
- Pin Daydream [`0.40.0`](https://github.com/existential-birds/daydream/releases/tag/v0.40.0) (`86da319`)
  in `benchmarks/daydream/build.json`, from `0.38.1` at `ca1b35e`. Catalogs and loop runs built for
  `ca1b35e` must be regenerated, since the agent and the loop refuse a different pin; the first loop
  run on the new pin may show a pin gap from 0.40.0's behavior changes, such as exploration
  specialists' 50-call budget ([existential-birds/daydream#1993](https://github.com/existential-birds/daydream/issues/1993)).

### Removed

- Duplicate `[derived]` noise table from [`adapters/review/agent.toml`](adapters/review/agent.toml) and `[derived]` TOML loading from [`loop/settings.py`](loop/settings.py); acceptance values now read directly from `noise_record_path` (`adapters/review/noise.json`) ([existential-birds/daydream-cloud#779](https://github.com/existential-birds/daydream-cloud/issues/779)).
- The reviewer's private `DAYDREAM_ARCHIVE_DIR` redirect and `archive=False`, and `archive` from the
  recorded `resolved_configuration`: Daydream 0.40.0's dump is the run bundle's only destination
  ([existential-birds/daydream#1988](https://github.com/existential-birds/daydream/issues/1988)).

### Fixed

- A landing's pull request says that `make check` passed when `main` hasn't moved since the baseline.
- A confirmation error no longer reaches the run's ledger word for word, where it could name held-out cases; it points to `confirm.log`, which is never pushed.
- `loop.records` refuses held-out trials and summaries in every record file it pushes, including `trials.jsonl`, strength reports and a snapshot's artifacts.
- The judge strength gate refuses a report without the judge's settings or prompt hash.
- The guard also checks a candidate's commit message and file names for benchmark and review-case names.
- `harbor job regrade` can score a finished review again; the verifier now finds the host's receipt in the trial it rescores.
- The smoke test no longer accepts another case's trial in place of the one it asked for.
- The AACR pilot no longer runs a held-out case.
- `loop/schemas/ledger_entry.schema.json` accepts exactly the payloads the ledger does; before, it refused some real entries and accepted malformed ones.
- Allow the `fix` Conventional Commit type in [`loop/propose.py`](loop/propose.py) (`MESSAGE`), matching [`loop/schemas/proposal.schema.json`](loop/schemas/proposal.schema.json) ([existential-birds/daydream-cloud#785](https://github.com/existential-birds/daydream-cloud/issues/785)).

- Resolve `refs/remotes/origin/<branch>` before local branch refs in worktree checkouts for `in_repo_dir` harnesses ([`loop/propose.py`](loop/propose.py), [`adapters/toy/adapter.py`](adapters/toy/adapter.py), [`adapters/toy/confirm.py`](adapters/toy/confirm.py)) and bind `noise_record_path` in [`loop/replay.py`](loop/replay.py) to the verified `run_dir/noise.json` when the recorded cache path is absent on a clean checkout ([existential-birds/daydream-cloud#785](https://github.com/existential-birds/daydream-cloud/issues/785)).

- Upgrade the Pi judge SDK from `1.6.0` to `1.10.0`, matching the Pi CLI and resolving the
  inconsistent judge package pins ([#102](https://github.com/existential-birds/code-review-benchmarks/issues/102)).
  Regenerate previously generated task catalogs that embed `benchmarks/pi/`.

- Building, installing, and verifying Daydream commits at `0.54.0` or later now read the core
  `[project].name` (`daydream-review`, and `daydream` on earlier commits) from the archived
  `pyproject.toml`, install the wheel named in `benchmarks/daydream/build.json`, derive the
  distribution name from `wheel_name` in `verify_build`, and report the agent version via
  `daydream.__version__`
  ([#104](https://github.com/existential-birds/code-review-benchmarks/issues/104)).
- AACR conversion turns off Git's auto-maintenance in each case's fresh repository. Its background
  gc pruned `.git/shallow` while the next `--deepen` fetch read it, so 15 cases that needed deeper
  history failed with "shallow file has changed since we read it".

## [loop-v0.1.0] - 2026-12-15

### Added

- Standalone `general-loop` (`0.1.0`) distribution packaging `loop` and `loop_spec` with PEP 561
  `py.typed` markers, versioned JSON Schemas (`loop/schemas/*.json`, `loop_spec/schemas/*.json`),
  proposer prompt/seed resources, `[project.entry-points.pytest11]`
  `loop_conformance = "loop.conformance_plugin"`, and zero `adapters`, `benchmarks`, Harbor,
  ReviewBench, AACR, or Daydream code or dependencies, so downstream repositories can pin
  `loop-v0.1.0` directly
  ([existential-birds/daydream-cloud#786](https://github.com/existential-birds/daydream-cloud/issues/786)).

## [0.1.0] - 2026-11-28

### Added

- Harbor-native benchmark converters, Docker sandboxes, pooled scoring, and dev/held-out splits for
  [AACR-Bench](benchmarks/aacr/README.md) (`benchmarks.aacr.convert`, `benchmarks.aacr.score`,
  `benchmarks/aacr/holdout.txt`) and [ReviewBench](benchmarks/reviewbench/README.md)
  (`benchmarks.reviewbench.convert`, `benchmarks.reviewbench.report`, pinned to the PR bytes
  Daydream reviews), with `make quickstart`, `make view`, `make setup`, and `make test`
  ([#6](https://github.com/existential-birds/code-review-benchmarks/pull/6),
  [#22](https://github.com/existential-birds/code-review-benchmarks/pull/22),
  [#28](https://github.com/existential-birds/code-review-benchmarks/pull/28),
  [#40](https://github.com/existential-birds/code-review-benchmarks/pull/40),
  [#68](https://github.com/existential-birds/code-review-benchmarks/pull/68),
  [#72](https://github.com/existential-birds/code-review-benchmarks/pull/72)).
- Single pinned Daydream build manifest (`benchmarks/daydream/build.json`, currently Daydream
  `0.38.1` at `ca1b35e` with the OpenRouter socket-retry fix), `--candidate <commit>` builds for
  scoring unreleased commits without changing the pin, native Daydream capture with Harbor ATIF
  trajectory export, and ChatGPT-subscription judging via Pi `1.6.0` (`benchmarks/pi/judge.mjs`)
  with least-privilege container login isolation
  ([#17](https://github.com/existential-birds/code-review-benchmarks/pull/17),
  [#27](https://github.com/existential-birds/code-review-benchmarks/pull/27),
  [#60](https://github.com/existential-birds/code-review-benchmarks/pull/60),
  [#67](https://github.com/existential-birds/code-review-benchmarks/pull/67),
  [#89](https://github.com/existential-birds/code-review-benchmarks/pull/89)).
- Swappable `[reviewer]`, `[judge]`, and `[proposer]` slots in `loop/settings.toml` (defaulting to
  Daydream on Pi/OpenRouter `deepseek/deepseek-v4.1-flash-1017` as reviewer, Pi `openai/gpt-6.1-sol`
  as judge, and Codex `gpt-6.2-sol` as proposer, with `agy`, `claude`, and `pi` proposer adapters),
  baked into generated catalogs and enforced across score comparisons
  ([#83](https://github.com/existential-birds/code-review-benchmarks/pull/83)).
- Autonomous hill-climbing loop (`loop/`, [`docs/loop.md`](docs/loop.md)):
  - Settings and dev climb/check sets (`loop.settings`, `loop.sets`), multi-round Harbor runner
    (`loop.rounds`), and statistically derived run-to-run noise measurement (`loop.noise`,
    [`docs/loop-noise.md`](docs/loop-noise.md))
    ([#63](https://github.com/existential-birds/code-review-benchmarks/pull/63),
    [#66](https://github.com/existential-birds/code-review-benchmarks/pull/66),
    [#70](https://github.com/existential-birds/code-review-benchmarks/pull/70),
    [#89](https://github.com/existential-birds/code-review-benchmarks/pull/89)).
  - Oracle canary judge-drift detection (`loop.canary`), pooled accept/reject/futility decisions
    (`loop.decide`), hash-chained append-only run ledger (`loop.ledger`), and diff/path/test-integrity
    guard with isolated Daydream `make check` gating (`loop.guard`)
    ([#64](https://github.com/existential-birds/code-review-benchmarks/pull/64),
    [#65](https://github.com/existential-birds/code-review-benchmarks/pull/65),
    [#71](https://github.com/existential-birds/code-review-benchmarks/pull/71),
    [#73](https://github.com/existential-birds/code-review-benchmarks/pull/73)).
  - Climb-set evidence packs (`loop.evidence`), containerized proposer (`loop.propose`),
    crash-resumable single-iteration driver (`loop.iterate`), and isolated held-out confirmation
    (`loop.confirm`) returning a verdict-only outcome (`confirmed`, `unconfirmed`, or `regressed`)
    with a held-out use cap
    ([#74](https://github.com/existential-birds/code-review-benchmarks/pull/74),
    [#75](https://github.com/existential-birds/code-review-benchmarks/pull/75),
    [#76](https://github.com/existential-birds/code-review-benchmarks/pull/76),
    [#77](https://github.com/existential-birds/code-review-benchmarks/pull/77)).
  - Run orchestrator (`loop.run`) with budget, plateau, drift, quota-backoff, resume, and machine
    lock controls; finished-iteration artifact/build/image/job pruning (`loop.prune`); and winner
    landing (`loop.land`) for signed draft Daydream PRs, merge recording (`--merged`), pin-bump
    branch preparation (`--bump`), and baseline pin-gap reporting
    ([#78](https://github.com/existential-birds/code-review-benchmarks/pull/78),
    [#79](https://github.com/existential-birds/code-review-benchmarks/pull/79),
    [#80](https://github.com/existential-birds/code-review-benchmarks/pull/80)).
- Benchmark provenance, citations, score-equivalence guide (`docs/citing.md`), and domain glossary
  (`GLOSSARY.md`) ([#13](https://github.com/existential-birds/code-review-benchmarks/pull/13)).

[Unreleased]: https://github.com/existential-birds/code-review-benchmarks/compare/v0.1.0...HEAD
[loop-v0.1.0]: https://github.com/existential-birds/code-review-benchmarks/releases/tag/loop-v0.1.0
[0.1.0]: https://github.com/existential-birds/code-review-benchmarks/releases/tag/v0.1.0
