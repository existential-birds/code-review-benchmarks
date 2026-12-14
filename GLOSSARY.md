# Glossary

Terms for measuring changes to Daydream's code-review behavior against benchmark
cases.

**Benchmark**:
A collection of review cases and the reference annotations and scoring rules
used to evaluate findings on those cases.

**Review case**:
A particular proposed code change and its surrounding repository context,
presented to a reviewer for evaluation.
_Avoid_: Sample

**Catalog**:
The Harbor tasks a converter generates from a benchmark, one per review case.

**Reviewer**:
The complete system being evaluated for producing code-review findings,
including its model, orchestration, and filtering behavior.
_Avoid_: Model, when referring to the complete system

**Slot**:
One model role in the loop's settings, the reviewer, the judge or the proposer, and
what fills it: for the reviewer and judge a harness, provider, model and effort (the
reviewer also a backend), for the proposer a CLI, model and effort. Scores made under
different reviewer or judge slots aren't compared.
_Avoid_: Backend, when meaning the whole role

**Candidate build**:
A Daydream commit built for scoring without changing the pinned build.

**Finding**:
A reviewer's reported issue concerning a proposed code change.

**Reference finding**:
A benchmark annotation describing an issue against which reviewer findings
are compared. The annotations need not exhaust every valid issue in a case.

**Judge**:
The system that assesses semantic agreement between a reviewer finding and a
reference finding during scoring.
_Avoid_: Reviewer, when referring to the scoring role

**Oracle**:
A reviewer stand-in that submits fixed findings, used to check the judge and
scoring without running Daydream.

**Dev and held-out splits**:
The review cases used to tune Daydream, and the cases kept back to confirm a
change. Tuning never sees the held-out split.

**Baseline**:
A recorded evaluation of Daydream that serves as a reference for assessing
later changes.

**Pilot**:
A small initial evaluation used to validate execution and scoring before a
larger evaluation.

**Trial**:
One reviewer attempt on a review case, together with its scoring outcome.

**Attempt count (k)**:
The number of independent trials requested for each selected review case and
reviewer in an evaluation run.
_Avoid_: Rounds

**Round**:
One job's complete pass over a catalog, with one trial for each review case.
_Avoid_: Attempt count, whose trials pool into one job

**Iteration**:
One proposed change to Daydream with its candidate build, scores and verdict.

**Proposer**:
The agent that writes a change to Daydream from dev evidence.

**Climb set**:
The dev review cases scored in every iteration, and the only cases whose evidence
the proposer reads.

**Check set**:
Dev review cases outside the climb set, scored only for a change that passed on the
climb set. The proposer never reads their evidence.

**Canary**:
The first climb-set review cases, scored by the oracle every few iterations to
catch the judge drifting from the counts it gave them before.

**Run**:
Iterations of the loop against one baseline, from its start to a stated stop.

**Ledger**:
The append-only record of every iteration of a run.

**Confirmation**:
Scoring a kept change on the held-out split, outside the loop.

**Winner**:
A change confirmed on the held-out split, waiting for a person to merge it.

**Adapter**:
The plug-in implementation an agent supplies behind the general loop's typed contract (`loop/contract.py`): prerequisite checks, candidate build, static validation and one-case smoke test, round execution, offline trial-record scoring, climb-only evidence-pack generation, isolated held-out confirmation, optional judge strength checking, winner landing, and provider usage-limit patterns.

**Agent settings**:
The single TOML configuration file loaded once at run start via `--agent <path>` that declares an agent's name, primary metric and direction, non-regression guards, comparable and non-comparable model slots (with the judge slot optional), budgets, splits, declared stage names, harness layout and editable/protected paths, and records dataset.

**Trial record**:
One case scored once in a round (`loop.trial-record.v1`), carrying a core envelope (identifiers, round, stage, build, core status, scored flag, usage in cost, tokens and seconds, and scalar metrics) and an opaque agent payload the core persists verbatim without reading.

**Strength check**:
The pre-run check (`check_judge_strength`, `loop.strength-report.v1`) that verifies a configured judge against the agent's canary or mutation fixture before unattended iterations run; agents without a judge slot skip it.

**Forced run**:
A loop run started with `--force-weak-judge` after a judge failed its strength check, recorded in the ledger (`forced-run`) and flagging every winner from that run as unverified until audited by hand.

**Records dataset**:
The private Hugging Face dataset (`existentialbirds/loop-runs-<agent>`) that stores an agent's non-held-out run records (`loop.records-manifest.v1`) for offline replay and auditing across machines.
