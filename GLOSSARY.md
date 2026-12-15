# Glossary

Terms for evaluating code-review changes and tuning any agent through the general
improvement loop (`loop/`).

**Benchmark**:
A collection of evaluation cases and the reference annotations and scoring rules used to
evaluate an agent on those cases.

**Review case**:
A particular proposed code change and its surrounding repository context, presented to a
reviewer for evaluation.
_Avoid_: Sample

**Catalog**:
The Harbor tasks a converter generates from a benchmark, one per review case.

**Reviewer**:
The complete system being evaluated for producing code-review findings, including its
model, orchestration, and filtering behavior.
_Avoid_: Model, when referring to the complete system

**Slot**:
One model role declared in an agent's settings (`[slots.<role>]` with `comparable = true | false`
and a string `config` table): for example, a comparable `reviewer` or `solver` slot, an
optional comparable `judge` slot, and a non-comparable `proposer` slot. Scores, baselines,
and noise records made under different comparable slots are not compared; non-comparable
slots may change freely, even on `--resume`.
_Avoid_: Backend, when meaning the whole role

**Candidate build**:
An explicit build (`BuildResult`) of an agent's candidate commit—such as a Daydream commit
and wheels or an `in_repo_dir` harness archive—produced for scoring without changing the
baseline pin.

**Finding**:
A reviewer's reported issue concerning a proposed code change.

**Reference finding**:
A benchmark annotation describing an issue against which reviewer findings are compared.
The annotations need not exhaust every valid issue in a case.

**Judge**:
The system that assesses semantic agreement between an agent's output (such as a reviewer
finding) and a reference annotation during scoring.
_Avoid_: Reviewer, when referring to the scoring role

**Oracle**:
A reviewer stand-in that submits fixed findings, used to check the judge and scoring
without running Daydream.

**Dev and held-out splits**:
The cases used to tune an agent (`climb_cases` and `check_cases`), and the cases kept
back in isolation to confirm a change (`confirm`). Tuning and proposers never see the
held-out split.

**Baseline**:
A recorded evaluation of an agent's pinned or baseline harness commit that serves as the
reference for assessing later candidates.

**Pilot**:
A small initial evaluation used to validate execution and scoring before a larger
evaluation.

**Trial**:
One case scored once in a round, together with its scoring outcome.

**Attempt count (k)**:
The number of independent trials requested for each selected review case and reviewer in
an evaluation run.
_Avoid_: Rounds

**Round**:
One complete pass over a split's selected cases, with one trial per case.
_Avoid_: Attempt count, whose trials pool into one job

**Iteration**:
One proposed change to an agent's harness with its validation result, candidate build,
dev scores, snapshot manifest, and verdict (`accepted-on-dev`, `rejected`, or `invalid`).

**Proposer**:
The agent that writes a harness edit and mandatory four-field failure diagnosis in
`proposal.json` from climb-split baseline evidence inside an isolated container.

**Climb set**:
The dev cases (`splits.climb_cases`) scored in every iteration, and the only cases whose
evidence the proposer reads.

**Check set**:
Dev cases outside the climb set (`splits.check_cases`), scored only for a candidate that
passed on the climb set. The proposer never reads their evidence.

**Canary**:
A fixed subset of dev cases or mutations scored to detect judge drift or constant-verdict
collapse.

**Run**:
Iterations of the loop for one agent against one baseline, from `run-start` to a stated
`stop` reason, stored under `loop-runs/<agent>/<run>/` (or `loop-runs/<run>/` for
`review`).

**Ledger**:
The append-only, SHA-256 hash-chained `ledger.jsonl` (`loop.ledger-entry.v2`) recording
every event of a run (`run-start`, `iteration`, `confirmation`, `stop`, `landing`, `merge`,
`refusal`, `override` / `forced-run`, `strength`).

**Confirmation**:
Scoring an `accepted-on-dev` candidate against the baseline on the held-out split inside an
isolated subprocess (`ConfirmContext`) that returns only one word (`confirmed`,
`not-confirmed`, or `regressed`) and writes no held-out scores or case names.

**Winner**:
A change confirmed on the held-out split, waiting for a person to review and merge its
draft pull request.

**Adapter**:
The plug-in implementation an agent supplies behind [`loop/contract.py`](loop/contract.py)
(`AgentAdapter`, plus `JudgeStrengthChecker` when a `judge_slot` is declared and
`ConformanceAdapter` for offline fixtures).

**Agent settings**:
The single TOML configuration file loaded once at run start via `--agent <path>`
(`AgentSettings`) declaring an agent's `name`, `primary_metric`, `guards`, `slots`,
`budgets`, `splits`, `stage_names`, `harness` layout (`external_repo` or `in_repo_dir`),
`records_dataset`, `noise_record_path`, and optional `judge_slot` / `strength`.

**Trial record**:
One case scored once in a round (`loop.trial-record.v1`), carrying a core envelope
(identifiers, round, stage, build, core status, `scored` flag, usage in cost, tokens, and
seconds, and scalar metrics) and an opaque `agent_payload` the core persists verbatim
without reading.

**Round summary**:
The versioned offline aggregation (`loop.round-summary.v1`) emitted deterministically by
`score_trial_records` over persisted `TrialRecord`s so `python -m loop replay` reproduces
identical decisions without model calls.

**Evidence pack**:
The read-only climb-only baseline bundle (`loop.evidence-pack.v1`, `index.json` +
`cases/<case>.json` + `proposals.json`) materialized by `fill_evidence_pack` with
per-stage `StageSignal` summaries matching `stage_names`.

**Four-field diagnosis**:
The structured `diagnosis` object required in every `loop.proposal.v1` (`bottleneck_stage`,
`intended_behaviour`, `observed_signal`, `corrective_edit`) grounded in pointers to the
climb evidence pack.

**Graph spec**:
The standalone typed harness topology format (`loop.graph-spec.v1`) validated in linear
time by `loop_spec.validate_spec` and diffed by `loop_spec.diff_specs`.

**Noise record**:
The committed `loop.noise-record.v1` JSON generated by `python -m loop noise --agent <path>`
holding measured `sigma`, `recommended_rounds`, `accept_thresholds`, `guard_margins`, and
provenance (`comparable_slots`, `corpus_version`, `cases_sha256`, `build_id`).

**Strength check**:
The pre-run and periodic gate (`check_judge_strength`, `loop.strength-report.v1`) that
verifies a configured `judge_slot` against the agent's canary or mutation fixture (`mcc`,
`false_admit_rate`, non-constant verdicts, and provenance); agents without a `judge_slot`
skip with `skipped_no_judge`.

**Forced run**:
A loop run started with `--force-weak-judge` after a judge failed its strength check,
recording an `override` (`force-weak-judge`) ledger entry, flagging every iteration
`judge_unverified: true`, and stamping line 1 of every winner's pull request body with the
unverified-judge audit warning.

**Snapshot manifest**:
A content-addressed `loop.snapshot-manifest.v1` manifest recording exact built artifact
paths, sizes, and SHA-256 digests under `snapshots/` so `python -m loop restore` can
restore baselines and winners without rebuilding.

**Records dataset**:
The private Hugging Face dataset (`existentialbirds/loop-runs-<agent>`) storing an
agent's non-held-out run records (`loop.records-manifest.v1`) for offline replay and
auditing across machines via `python -m loop records`.

**Conformance kit**:
The 10-check `$0` offline verification suite (`python -m loop conformance --agent <path>`
and the `loop_conformance` `pytest11` plugin) validating an adapter against
[`docs/loop-contract.md`](docs/loop-contract.md).
