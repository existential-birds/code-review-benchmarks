"""Typed plug-in contract and record definitions for the general improvement loop.

This module defines the static interfaces (`typing.Protocol`s and frozen
dataclasses) documented in ``docs/loop-contract.md``. It carries no runtime
loop behavior and imports nothing from ``benchmarks/``.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
import json
from pathlib import Path
import re
from typing import Any, Literal, Protocol, runtime_checkable

SCHEMAS_DIR = Path(__file__).resolve().parent / 'schemas'

SCHEMA_VERSIONS: dict[str, str] = {
    'trial_record': 'loop.trial-record.v1',
    'round_summary': 'loop.round-summary.v1',
    'ledger_entry': 'loop.ledger-entry.v2',
    'proposal': 'loop.proposal.v1',
    'evidence_pack': 'loop.evidence-pack.v1',
    'noise_record': 'loop.noise-record.v1',
    'strength_report': 'loop.strength-report.v1',
    'snapshot_manifest': 'loop.snapshot-manifest.v1',
    'records_manifest': 'loop.records-manifest.v1',
}

Direction = Literal['maximize', 'minimize']
MarginKind = Literal['noise_derived', 'ratio', 'absolute']
HarnessLayout = Literal['external_repo', 'in_repo_dir']
TrialStatus = Literal['complete', 'completed_empty', 'incomplete', 'failed', 'errored', 'cancelled']
TrialStage = Literal['climb', 'check', 'baseline', 'noise', 'strength', 'smoke', 'holdout']
SplitName = Literal['climb', 'check', 'holdout', 'smoke']
IterationVerdictKind = Literal['accepted-on-dev', 'rejected', 'invalid']
ConfirmationVerdict = Literal['confirmed', 'not-confirmed', 'regressed']
StrengthVerdict = Literal['pass', 'fail', 'skipped_no_judge']
SnapshotRole = Literal['baseline', 'winner', 'candidate']
StopReason = Literal[
    'plateau',
    'budget',
    'held-out-regression',
    'judge-drift',
    'strength-check-failed',
    'winner-awaiting-merge',
    'winner-merged',
    'held-out-worn',
    'infrastructure',
]
LedgerKind = Literal[
    'run-start',
    'iteration',
    'confirmation',
    'stop',
    'landing',
    'merge',
    'refusal',
    'override',
    'forced-run',
    'strength',
]
RefusalGate = Literal['strength', 'noise', 'prerequisites', 'validation']

CLI_COMMANDS: tuple[str, ...] = (
    'run',
    'iterate',
    'noise',
    'strength',
    'replay',
    'records',
    'restore',
    'land',
    'ledger',
    'prune',
    'conformance',
)

UNVERIFIED_JUDGE_WARNING = 'judge unverified, audit precision by hand before merging'


def load_schema(name: str) -> dict[str, Any]:
    """Load one JSON Schema from ``loop/schemas/`` by contract record name."""
    if name not in SCHEMA_VERSIONS:
        raise KeyError(f'Unknown contract schema: {name!r}; expected one of {sorted(SCHEMA_VERSIONS)}')
    path = SCHEMAS_DIR / f'{name}.schema.json'
    loaded: dict[str, Any] = json.loads(path.read_text(encoding='utf-8'))
    return loaded


# ---------------------------------------------------------------------------
# Settings file contract
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class MetricSpec:
    """Declaration of an agent's primary optimization metric."""

    name: str
    direction: Direction
    target_gain: float
    judged: bool = False


@dataclass(frozen=True)
class GuardSpec:
    """Declaration of a non-regression guard evaluated against the baseline."""

    name: str
    metric: str
    direction: Direction
    margin_kind: MarginKind
    margin_value: float | None = None
    noise_key: str | None = None
    judged: bool = False


@dataclass(frozen=True)
class SlotSpec:
    """One model role configuration; comparable slots gate baseline and noise reuse."""

    role: str
    comparable: bool
    config: Mapping[str, str]


@dataclass(frozen=True)
class BudgetsSpec:
    """Per-agent execution budgets, concurrency, and stop limits."""

    rounds_max: int
    iteration_max_cost_usd_equiv: float
    iteration_max_wall_hours: float
    run_max_iterations: int
    run_max_cost_usd_equiv: float
    run_max_wall_hours: float
    plateau_iterations: int
    invalid_streak_stop: int
    limit_backoff_minutes: float
    max_unmerged_winners: int
    concurrency: int
    trial_retries: int
    trial_max_wall_seconds: float | None = None


@dataclass(frozen=True)
class SplitsSpec:
    """Corpus split definitions and confirmation/noise thresholds."""

    climb_cases: tuple[str, ...]
    check_cases: tuple[str, ...]
    corpus_version: str
    min_matched_fraction: float
    holdout_rounds: int
    holdout_max_uses: int
    baseline_max_age_days: float
    keep_rejected_jobs: int
    futility_stop: bool
    accept_z: float
    canary_cases: int = 0
    canary_every: int = 0


@dataclass(frozen=True)
class HarnessSpec:
    """Where the agent harness lives and what a candidate may change."""

    layout: HarnessLayout
    location: str
    baseline_commit: str
    editable_paths: tuple[str, ...]
    protected_paths: tuple[str, ...]
    max_diff_files: int
    max_diff_lines: int
    gate_timeout_seconds: int
    smoke_case: str | None = None


@dataclass(frozen=True)
class StrengthSpec:
    """Thresholds and cadence for the judge strength gate."""

    min_agreement: float | None = None
    max_false_admit_rate: float | None = None
    strength_every: int = 0


@dataclass(frozen=True)
class AgentSettings:
    """Top-level agent settings loaded once at run start from TOML."""

    name: str
    primary_metric: MetricSpec
    guards: tuple[GuardSpec, ...]
    slots: tuple[SlotSpec, ...]
    budgets: BudgetsSpec
    splits: SplitsSpec
    stage_names: tuple[str, ...]
    harness: HarnessSpec
    records_dataset: str
    noise_record_path: str
    judge_slot: str | None = None
    auto_open_pr: bool = True
    max_proposal_attempts: int = 3
    strength: StrengthSpec = field(default_factory=StrengthSpec)

    def comparable_slots(self) -> dict[str, dict[str, str]]:
        """Return only slots whose identity governs score comparability."""
        return {slot.role: dict(slot.config) for slot in self.slots if slot.comparable}


# ---------------------------------------------------------------------------
# Candidate build, validation, and snapshots
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ArtifactEntry:
    """One exact built file tracked in a build result or snapshot manifest."""

    path: str
    sha256: str
    size_bytes: int
    kind: str


@dataclass(frozen=True)
class BuildResult:
    """Output of ``build_candidate`` for scoring and exact snapshotting."""

    build_id: str
    commit: str
    harness_layout: HarnessLayout
    artifacts: tuple[ArtifactEntry, ...]
    metadata: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ValidationRefusal:
    """One structured reason a candidate failed static validation or smoke testing."""

    check: str
    detail: str


@dataclass(frozen=True)
class ValidationResult:
    """Outcome of ``validate_candidate`` (static checks, gate, and smoke test)."""

    accepted: bool
    refusals: tuple[ValidationRefusal, ...] = ()
    gate_seconds: float = 0.0
    smoke_case: str | None = None
    details: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class SnapshotManifest:
    """Versioned manifest of stored exact baseline or winner artifacts."""

    schema_version: str
    agent: str
    role: SnapshotRole
    build_id: str
    commit: str
    harness_layout: HarnessLayout
    created_at: str
    artifacts: tuple[ArtifactEntry, ...]
    manifest_sha256: str


# ---------------------------------------------------------------------------
# Trials, rounds, and summaries
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TokenUsage:
    """Token counts recorded for a trial or summed across a round."""

    input_tokens: int = 0
    cache_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0


@dataclass(frozen=True)
class TrialUsage:
    """Cost, elapsed time, and token usage for one trial."""

    cost_usd: float | None = None
    seconds: float | None = None
    tokens: TokenUsage = field(default_factory=TokenUsage)


@dataclass(frozen=True)
class TrialRecord:
    """Core envelope plus opaque ``agent_payload`` for one case scored once."""

    schema_version: str
    trial_id: str
    run_id: str
    iteration: int
    round_number: int
    stage: TrialStage
    case_id: str
    build_id: str
    status: TrialStatus
    scored: bool
    usage: TrialUsage
    metrics: Mapping[str, float | None]
    started_at: str | None
    finished_at: str | None
    agent_payload: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class RoundEntry:
    """Aggregated counts and pooled metrics for one round."""

    round_number: int
    job_id: str
    expected: int
    missing: int
    evaluated: int
    failed: int
    incomplete: int
    completed_empty: int
    elapsed_seconds: float
    cost_usd: float | None
    cost_trials: int
    tokens: TokenUsage
    metrics: Mapping[str, float | None]
    trial_record_refs: tuple[str, ...] = ()


@dataclass(frozen=True)
class MetricSpread:
    """Mean and sample standard deviation (n-1) across scored rounds."""

    defined_rounds: int
    mean: float | None
    stddev: float | None


@dataclass(frozen=True)
class RoundSummary:
    """Versioned round summary produced offline by ``score_trial_records``."""

    schema_version: str
    agent: str
    split: SplitName
    build_id: str
    comparable_slots: Mapping[str, Mapping[str, str]]
    corpus_version: str
    rounds: tuple[RoundEntry, ...]
    scores: Mapping[str, MetricSpread]
    cases: Mapping[str, tuple[Mapping[str, Any] | None, ...]]


# ---------------------------------------------------------------------------
# Evidence pack, diagnosis, and proposal
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class StageSignal:
    """Per-stage runtime and failure summary exposed in the climb evidence pack."""

    trials_observed: int
    failures: int
    summary: str
    metrics: Mapping[str, float] = field(default_factory=dict)


@dataclass(frozen=True)
class EvidencePackEnvelope:
    """Versioned climb-only evidence pack envelope produced by ``fill_evidence_pack``."""

    schema_version: str
    notice: str
    agent: str
    split: Literal['climb']
    corpus_version: str
    baseline_build_id: str
    rounds: int
    totals: Mapping[str, Any]
    stage_signals: Mapping[str, StageSignal]
    cases: tuple[Mapping[str, Any], ...]
    trial_refs: tuple[str, ...] = ()
    labels_ref: str | None = None


@dataclass(frozen=True)
class FailureDiagnosis:
    """Mandatory four-field failure diagnosis authored by the proposer."""

    bottleneck_stage: str
    intended_behaviour: str
    observed_signal: str
    corrective_edit: str


@dataclass(frozen=True)
class ProposalChange:
    """Concrete pattern slug and description of the proposed harness edit."""

    pattern: str
    description: str


@dataclass(frozen=True)
class DiffersFromRef:
    """Differentiation note when revisiting a previously rejected category and files."""

    run: str
    iteration: int
    how: str


@dataclass(frozen=True)
class Proposal:
    """Versioned proposer output containing the four-field diagnosis."""

    schema_version: str
    hypothesis: str
    category: str
    diagnosis: FailureDiagnosis
    change: ProposalChange
    prediction: str
    quality_guardrails: tuple[str, ...]
    rejection_criterion: str
    evidence: tuple[str, ...]
    files: tuple[str, ...]
    message: str
    differs_from: tuple[DiffersFromRef, ...] = ()


# ---------------------------------------------------------------------------
# Noise, strength, records manifest, landing, and ledger v2
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class NoiseRecord:
    """Versioned noise record derived by ``python -m loop noise``."""

    schema_version: str
    agent: str
    measured_at: str
    corpus_version: str
    build_id: str
    cases: tuple[str, ...]
    comparable_slots: Mapping[str, Mapping[str, str]]
    rounds_measured: int
    primary_metric: str
    sigma: float
    recommended_rounds: int
    accept_z: float
    target_gain: float
    accept_thresholds: Mapping[str, float]
    guard_margins: Mapping[str, float]
    canary_reference: Mapping[str, Any] | None = None
    cases_sha256: str | None = None
    spreads: Mapping[str, Mapping[str, Any]] | None = None


@dataclass(frozen=True)
class ThresholdCheck:
    """One named threshold evaluated in a judge strength report."""

    name: str
    observed: float
    limit: float
    direction: Direction
    passed: bool


@dataclass(frozen=True)
class StrengthReport:
    """Versioned judge strength gate report produced by ``check_judge_strength``."""

    schema_version: str
    agent: str
    checked_at: str
    judge_slot: Mapping[str, str] | None
    verdict: StrengthVerdict
    canary_cases: tuple[str, ...]
    thresholds: tuple[ThresholdCheck, ...]
    details: Mapping[str, Any] = field(default_factory=dict)
    reasons: tuple[str, ...] = ()


@dataclass(frozen=True)
class RecordFileEntry:
    """One file tracked in a private Hugging Face run-records sync."""

    path: str
    sha256: str
    size_bytes: int
    kind: str


@dataclass(frozen=True)
class RecordsManifest:
    """Versioned manifest for syncing run records to ``existentialbirds/loop-runs-<agent>``."""

    schema_version: str
    agent: str
    dataset: str
    run_id: str
    synced_at: str
    suite_commit: str
    files: tuple[RecordFileEntry, ...]


@dataclass(frozen=True)
class LandingResult:
    """Outcome of ``land_winner`` for a confirmed winner."""

    run_id: str
    iteration: int
    branch: str
    commit: str
    body_path: str
    title: str
    dry_run: bool
    url: str | None = None


@dataclass(frozen=True)
class LedgerEntry:
    """Envelope for one line of ``ledger.jsonl`` under ``loop.ledger-entry.v2``."""

    schema_version: str
    agent: str
    run: str
    time: str
    prev_sha256: str | None
    kind: LedgerKind
    payload: Mapping[str, Any]


# ---------------------------------------------------------------------------
# Adapter protocols
# ---------------------------------------------------------------------------


@runtime_checkable
class AgentAdapter(Protocol):
    """Contract every agent adapter implements to plug into the general loop."""

    def check_prerequisites(self, settings: AgentSettings) -> None:
        """Verify logins, keys, containers, and tooling before running.

        Must fail loudly naming what is missing and never substitute another model.
        """
        ...

    def build_candidate(
        self,
        settings: AgentSettings,
        worktree: Path,
        commit: str,
        out_dir: Path,
    ) -> BuildResult:
        """Build an explicit candidate artifact from ``worktree`` at ``commit``."""
        ...

    def validate_candidate(
        self,
        settings: AgentSettings,
        worktree: Path,
        base_commit: str,
        candidate_commit: str,
        smoke_case: str | None = None,
    ) -> ValidationResult:
        """Run static validation (including any graph spec check and gate) plus a one-case smoke test."""
        ...

    def run_round(
        self,
        settings: AgentSettings,
        build: BuildResult,
        cases: Sequence[str],
        split: SplitName,
        round_number: int,
        out_dir: Path,
    ) -> Sequence[TrialRecord]:
        """Execute one round of ``cases`` from ``split`` with ``build`` and return one TrialRecord per case."""
        ...

    def score_trial_records(
        self,
        settings: AgentSettings,
        records: Sequence[TrialRecord],
        split: SplitName,
    ) -> RoundSummary:
        """Score persisted trial records offline into a RoundSummary (must support deterministic replay)."""
        ...

    def fill_evidence_pack(
        self,
        settings: AgentSettings,
        records: Sequence[TrialRecord],
        summary: RoundSummary,
        out_dir: Path,
    ) -> EvidencePackEnvelope:
        """Build a read-only climb-split evidence pack from baseline trial records."""
        ...

    def confirm(
        self,
        settings: AgentSettings,
        baseline: BuildResult,
        candidate: BuildResult,
        out_dir: Path,
    ) -> ConfirmationVerdict:
        """Evaluate a dev-accepted candidate on held-out cases; return only one word with no held-out scores."""
        ...

    def land_winner(
        self,
        settings: AgentSettings,
        run_id: str,
        iteration: int,
        proposal: Proposal,
        candidate: BuildResult,
        scores: Mapping[str, Any],
        out_dir: Path,
        *,
        dry_run: bool = False,
    ) -> LandingResult:
        """Prepare or open a draft pull request for a confirmed winner."""
        ...

    def usage_limit_patterns(self, settings: AgentSettings) -> Sequence[re.Pattern[str]]:
        """Return regex patterns identifying provider quota or subscription usage-limit errors."""
        ...


@runtime_checkable
class JudgeStrengthChecker(Protocol):
    """Optional adapter capability required when ``settings.judge_slot`` is configured."""

    def check_judge_strength(self, settings: AgentSettings, out_dir: Path) -> StrengthReport:
        """Verify judge strength against the agent's canary/mutation fixture."""
        ...


# ---------------------------------------------------------------------------
# Conformance kit fixtures and reporting
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class MalformedCandidateFixture:
    """Offline malformed candidate git fixture that ``validate_candidate`` must refuse."""

    base_files: Mapping[str, str] = field(default_factory=dict)
    candidate_files: Mapping[str, str] = field(default_factory=dict)
    worktree: Path | None = None
    base_commit: str | None = None
    candidate_commit: str | None = None
    smoke_case: str | None = None


@dataclass(frozen=True)
class ConformanceFixtures:
    """Offline fixtures supplied by an adapter for ``python -m loop conformance``."""

    run_dir: Path
    trial_records: Sequence[TrialRecord] = ()
    trial_split: SplitName = 'climb'
    climb_records: Sequence[TrialRecord] = ()
    malformed_candidate: MalformedCandidateFixture | None = None
    guard_policy: Any = None
    confirm_baseline: BuildResult | None = None
    confirm_candidate: BuildResult | None = None
    confirm_fn: Callable[[AgentSettings, BuildResult, BuildResult, Path], ConfirmationVerdict] | None = None
    strength_fn: Callable[[AgentSettings, Path], StrengthReport] | None = None
    heldout_cases: Sequence[str] = ()
    run_root: Path | None = None
    runs_dir: Path | None = None


@dataclass(frozen=True)
class ConformanceCheckResult:
    """Result of one check executed by ``python -m loop conformance``."""

    number: int
    name: str
    passed: bool
    contract_section: str
    detail: str


@dataclass(frozen=True)
class ConformanceReport:
    """Aggregate report emitted by ``python -m loop conformance``."""

    agent: str
    agent_path: str
    passed: bool
    checks: tuple[ConformanceCheckResult, ...]


@runtime_checkable
class ConformanceAdapter(Protocol):
    """Optional adapter hook providing offline fixtures for ``python -m loop conformance``."""

    def conformance_fixtures(self, settings: AgentSettings, work_dir: Path) -> ConformanceFixtures:
        """Return offline fixtures for conformance verification."""
        ...
