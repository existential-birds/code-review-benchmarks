"""General round scheduler, crash-safe trial persistence, and budget enforcement (#770).

The core round scheduler in this module imports nothing from ``benchmarks/`` or
``adapters/`` and derives every path from an explicit ``run_root`` passed in.

Two round-execution modes are supported:

- ``batch``: invokes ``adapter.run_round`` once per round (using
  ``<name>-round-<n>-attempt-<k>`` job folders and never reopening an earlier
  job), persists every returned ``TrialRecord`` atomically, enforces the
  configured ``unscored_fraction`` threshold, and writes ``summary.json``
  computed by ``adapter.score_trial_records`` from persisted trial records alone.
- ``per_case``: runs a bounded worker pool (``concurrency`` workers at a time),
  checks per-iteration and per-run cost and wall-time budgets before starting
  each trial, persists each ``TrialRecord`` atomically as soon as it arrives,
  stops cleanly with status ``stopped`` when a budget is exhausted, and resumes
  from persisted records without rerunning finished trials.

Deprecated review-specific module entry points (``run``, ``score``,
``summarise``, ``outcome``, ``main``) remain as thin lazy shims delegating to
``adapters.review.rounds`` until callers migrate in #774 / #775.
"""
from __future__ import annotations

import argparse
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
import fcntl
import importlib
import json
import math
import os
from pathlib import Path
import re
import sys
import threading
from typing import Any, Literal, Protocol, runtime_checkable
import uuid

from loop import contract, settings

# Legacy paths preserved only for unmigrated callers (#774/#775) via lazy shims.
ARTIFACTS = Path('artifacts/loop')
JOBS = Path('jobs')
HARBOR = Path(sys.executable).with_name('harbor')
METRICS = (
    'grounded_precision',
    'grounded_recall',
    'grounded_f1',
    'augmented_precision',
    'augmented_recall',
    'augmented_f1',
)
COUNTS = (
    'expected',
    'missing',
    'evaluated',
    'failed',
    'incomplete',
    'completed_empty',
    'omitted_findings',
    'elapsed_seconds',
    'cost_usd',
    'cost_trials',
)
TOKENS = ('n_input_tokens', 'n_cache_tokens', 'n_output_tokens')
CATALOG = ('reviewbench_revision', 'split', 'judge', 'daydream')
ORACLE_CONFIG = Path('experiments/reviewbench-oracle.yaml')
CODEX_LOGIN, JUDGE_LOGIN = 'REVIEWER_CODEX_AUTH_DIR', 'JUDGE_PI_AUTH_DIR'
LOGINS = (CODEX_LOGIN, JUDGE_LOGIN)

DEFAULT_UNSCORED_FRACTION = 0.2
MAX_UNSCORED_FRACTION = DEFAULT_UNSCORED_FRACTION
NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]*')

RoundMode = Literal['auto', 'batch', 'per_case']
RoundState = Literal['started', 'finished', 'stopped', 'failed', 'abandoned']
BudgetScope = Literal['iteration', 'run']


class IncompleteRoundError(RuntimeError):
    """Raised by a batch adapter when a round ends incomplete, carrying any finished trial records."""

    def __init__(
        self,
        message: str,
        *,
        records: Sequence[contract.TrialRecord] = (),
        status: Literal['abandoned', 'failed', 'stopped'] = 'abandoned',
    ) -> None:
        super().__init__(message)
        self.records = tuple(records)
        self.status = status


class RoundFailedError(RuntimeError):
    """Raised when a completed round exceeds the allowed ``unscored_fraction``."""


@runtime_checkable
class PerCaseAdapter(Protocol):
    """Optional per-case adapter method used by the core ``per_case`` worker pool."""

    def run_case(
        self,
        settings: contract.AgentSettings,
        build: contract.BuildResult,
        case_id: str,
        split: contract.SplitName,
        round_number: int,
        out_dir: Path,
    ) -> contract.TrialRecord:
        ...


@runtime_checkable
class ReconcilableAdapter(Protocol):
    """Optional batch adapter hook to recover finished trials from an interrupted job."""

    def reconcile_round(
        self,
        settings: contract.AgentSettings,
        build: contract.BuildResult,
        cases: Sequence[str],
        split: contract.SplitName,
        round_number: int,
        out_dir: Path,
    ) -> tuple[bool, Sequence[contract.TrialRecord]]:
        ...


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


@dataclass(frozen=True)
class BudgetContext:
    """Prior spend and start timestamps supplied to enforce iteration and run budgets."""

    run_prior_cost_usd: float = 0.0
    iteration_prior_cost_usd: float = 0.0
    run_started_at: datetime | None = None
    iteration_started_at: datetime | None = None
    now: Callable[[], datetime] = _utc_now


@dataclass(frozen=True)
class ScheduleResult:
    """Outcome returned by ``schedule_rounds`` after persisting trials and ``summary.json``."""

    status: RoundState
    rounds_completed: int
    rounds_planned: int
    stop_reason: str | None = None
    budget_scope: BudgetScope | None = None
    stop_detail: str | None = None
    summary: contract.RoundSummary | None = None
    summary_path: Path | None = None
    trial_records: tuple[contract.TrialRecord, ...] = ()
    state: dict[str, Any] = field(default_factory=dict)


def _safe_segment(value: str, label: str) -> str:
    if not value or value in ('.', '..') or '/' in value or '\\' in value or '\x00' in value:
        raise ValueError(f'Invalid {label}: {value!r}')
    return value


def _agent_settings(loaded: contract.AgentSettings | settings.Settings | Any) -> contract.AgentSettings:
    if isinstance(loaded, contract.AgentSettings):
        return loaded
    if isinstance(loaded, settings.Settings) or hasattr(loaded, 'agent'):
        inner = loaded.agent
        if isinstance(inner, contract.AgentSettings):
            return inner
    raise TypeError(f'Expected AgentSettings or Settings, got {type(loaded).__name__}')


def unscored_fraction(loaded: contract.AgentSettings | settings.Settings | Mapping[str, Any] | None) -> float:
    """Read ``unscored_fraction`` (or ``max_unscored_fraction``) from settings, defaulting to 0.2."""
    if loaded is None:
        return DEFAULT_UNSCORED_FRACTION
    candidate: Any = None
    for key in ('unscored_fraction', 'max_unscored_fraction'):
        for container in (
            loaded,
            getattr(loaded, 'splits', None),
            getattr(loaded, 'budgets', None),
            getattr(loaded, 'agent', None),
        ):
            if container is None:
                continue
            if hasattr(container, key):
                val = getattr(container, key)
                if val is not None:
                    candidate = val
                    break
            if isinstance(container, Mapping):
                try:
                    val = container[key]
                except (KeyError, LookupError, TypeError):
                    pass
                else:
                    if val is not None:
                        candidate = val
                        break
            elif hasattr(container, '__getitem__'):
                try:
                    val = container[key]
                except (KeyError, LookupError, TypeError):
                    pass
                else:
                    if val is not None:
                        candidate = val
                        break
        if candidate is not None:
            break
    if candidate is None:
        return DEFAULT_UNSCORED_FRACTION
    if isinstance(candidate, bool) or not isinstance(candidate, (int, float)):
        raise ValueError(f'Setting unscored_fraction must be a finite number, got {candidate!r}')
    fraction = float(candidate)
    if not math.isfinite(fraction) or not 0.0 <= fraction <= 1.0:
        raise ValueError(f'Setting unscored_fraction must be between 0 and 1, got {candidate!r}')
    return fraction


def _write(path: Path, state: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f'.{path.name}.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:8]}.tmp')
    payload = json.dumps(state, indent=2, allow_nan=False) + '\n'
    try:
        with open(temporary, 'w', encoding='utf-8') as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def trial_record_ref(round_number: int, case_id: str) -> str:
    """Relative path under an evaluation directory for one persisted ``TrialRecord``."""
    safe_case = _safe_segment(case_id, 'case_id')
    if round_number < 1:
        raise ValueError(f'round_number must be >= 1, got {round_number}')
    return f'trials/round-{round_number}/{safe_case}.json'


def write_trial_record(eval_dir: Path, record: contract.TrialRecord) -> Path:
    """Persist one ``TrialRecord`` atomically under ``eval_dir`` without reading ``agent_payload``."""
    target = eval_dir / trial_record_ref(record.round_number, record.case_id)
    _write(target, asdict(record))
    return target


def read_trial_record(path: Path) -> contract.TrialRecord:
    """Deserialize one persisted ``TrialRecord`` JSON file."""
    raw = json.loads(path.read_text(encoding='utf-8'))
    if raw.get('schema_version') != contract.SCHEMA_VERSIONS['trial_record']:
        raise ValueError(f'{path}: unexpected trial record schema_version {raw.get("schema_version")!r}')
    raw_usage = raw['usage']
    raw_tokens = raw_usage['tokens']
    return contract.TrialRecord(
        schema_version=raw['schema_version'],
        trial_id=raw['trial_id'],
        run_id=raw['run_id'],
        iteration=int(raw['iteration']),
        round_number=int(raw['round_number']),
        stage=raw['stage'],
        case_id=raw['case_id'],
        build_id=raw['build_id'],
        status=raw['status'],
        scored=bool(raw['scored']),
        usage=contract.TrialUsage(
            cost_usd=raw_usage['cost_usd'],
            seconds=raw_usage['seconds'],
            tokens=contract.TokenUsage(
                input_tokens=int(raw_tokens['input_tokens']),
                cache_tokens=int(raw_tokens['cache_tokens']),
                output_tokens=int(raw_tokens['output_tokens']),
                total_tokens=int(raw_tokens['total_tokens']),
            ),
        ),
        metrics=dict(raw['metrics']),
        started_at=raw['started_at'],
        finished_at=raw['finished_at'],
        agent_payload=dict(raw['agent_payload']),
    )


def load_round_records(eval_dir: Path, round_number: int) -> list[contract.TrialRecord]:
    """Load all persisted ``TrialRecord`` files for ``round_number`` sorted by ``case_id``."""
    round_dir = eval_dir / 'trials' / f'round-{round_number}'
    if not round_dir.is_dir():
        return []
    records = [
        read_trial_record(path)
        for path in sorted(round_dir.glob('*.json'))
        if not path.name.startswith('.')
    ]
    return sorted(records, key=lambda record: record.case_id)


def load_all_records(eval_dir: Path, *, round_numbers: Sequence[int] | None = None) -> list[contract.TrialRecord]:
    """Load all persisted ``TrialRecord`` files under ``eval_dir`` sorted by ``(round_number, case_id)``."""
    trials_root = eval_dir / 'trials'
    if not trials_root.is_dir():
        return []
    allowed = set(round_numbers) if round_numbers is not None else None
    records: list[contract.TrialRecord] = []
    for round_dir in sorted(trials_root.iterdir()):
        if not round_dir.is_dir() or not round_dir.name.startswith('round-'):
            continue
        try:
            num = int(round_dir.name.removeprefix('round-'))
        except ValueError:
            continue
        if allowed is not None and num not in allowed:
            continue
        records.extend(load_round_records(eval_dir, num))
    return sorted(records, key=lambda record: (record.round_number, record.case_id))


def write_summary(eval_dir: Path, summary: contract.RoundSummary) -> Path:
    """Persist a ``RoundSummary`` atomically to ``eval_dir / 'summary.json'``."""
    target = eval_dir / 'summary.json'
    _write(target, asdict(summary))
    return target


def _stamp_record(
    record: contract.TrialRecord,
    *,
    run_id: str,
    iteration: int,
    round_number: int,
    stage: contract.TrialStage,
    build_id: str,
) -> contract.TrialRecord:
    return replace(
        record,
        schema_version=contract.SCHEMA_VERSIONS['trial_record'],
        run_id=run_id,
        iteration=iteration,
        round_number=round_number,
        stage=stage,
        build_id=record.build_id or build_id,
    )


def _with_trial_refs(
    summary: contract.RoundSummary,
    records: Sequence[contract.TrialRecord],
) -> contract.RoundSummary:
    refs_by_round: dict[int, list[str]] = {}
    for record in sorted(records, key=lambda item: (item.round_number, item.case_id)):
        refs_by_round.setdefault(record.round_number, []).append(
            trial_record_ref(record.round_number, record.case_id)
        )
    updated_rounds = tuple(
        entry if entry.trial_record_refs else replace(entry, trial_record_refs=tuple(refs_by_round.get(entry.round_number, ())))
        for entry in summary.rounds
    )
    return replace(summary, rounds=updated_rounds)


def _resolve_mode(adapter: Any, mode: RoundMode) -> Literal['batch', 'per_case']:
    if mode in ('batch', 'per_case'):
        return mode
    declared = getattr(adapter, 'round_mode', None)
    if declared in ('batch', 'per_case'):
        return declared  # type: ignore[no-any-return]
    if isinstance(adapter, PerCaseAdapter):
        return 'per_case'
    return 'batch'


def _budget_violation(
    agent: contract.AgentSettings,
    budget: BudgetContext,
    eval_spent_cost: float,
    run_start: datetime,
    iter_start: datetime,
) -> tuple[BudgetScope, str, str] | None:
    now = budget.now()
    run_cost = budget.run_prior_cost_usd + eval_spent_cost
    if run_cost >= agent.budgets.run_max_cost_usd_equiv:
        return (
            'run',
            'run_cost',
            f'run cost {run_cost:.4g} USD-equivalent reached cap {agent.budgets.run_max_cost_usd_equiv:.4g}',
        )
    run_hours = max(0.0, (now - run_start).total_seconds() / 3600.0)
    if run_hours >= agent.budgets.run_max_wall_hours:
        return (
            'run',
            'run_wall',
            f'run wall time {run_hours:.4g} hours reached cap {agent.budgets.run_max_wall_hours:.4g}',
        )
    iter_cost = budget.iteration_prior_cost_usd + eval_spent_cost
    if iter_cost >= agent.budgets.iteration_max_cost_usd_equiv:
        return (
            'iteration',
            'iteration_cost',
            f'iteration cost {iter_cost:.4g} USD-equivalent reached cap '
            f'{agent.budgets.iteration_max_cost_usd_equiv:.4g}',
        )
    iter_hours = max(0.0, (now - iter_start).total_seconds() / 3600.0)
    if iter_hours >= agent.budgets.iteration_max_wall_hours:
        return (
            'iteration',
            'iteration_wall',
            f'iteration wall time {iter_hours:.4g} hours reached cap '
            f'{agent.budgets.iteration_max_wall_hours:.4g}',
        )
    return None


def _run_case_once(
    adapter: contract.AgentAdapter,
    agent: contract.AgentSettings,
    build: contract.BuildResult,
    case_id: str,
    split: contract.SplitName,
    round_number: int,
    case_out_dir: Path,
) -> contract.TrialRecord:
    case_out_dir.mkdir(parents=True, exist_ok=True)
    if isinstance(adapter, PerCaseAdapter):
        return adapter.run_case(agent, build, case_id, split, round_number, case_out_dir)
    records = list(adapter.run_round(agent, build, [case_id], split, round_number, case_out_dir))
    if len(records) != 1:
        raise ValueError(f'Expected 1 TrialRecord for case {case_id!r}, got {len(records)}')
    return records[0]


def schedule_rounds(
    adapter: contract.AgentAdapter,
    loaded_settings: contract.AgentSettings | settings.Settings,
    build: contract.BuildResult,
    cases: Sequence[str],
    split: contract.SplitName,
    rounds: int,
    run_root: Path,
    *,
    name: str | None = None,
    run_id: str | None = None,
    iteration: int = 0,
    stage: contract.TrialStage | None = None,
    mode: RoundMode = 'auto',
    concurrency: int | None = None,
    budget: BudgetContext | None = None,
) -> ScheduleResult:
    """Schedule ``rounds`` rounds of ``cases`` under ``run_root``, persisting every trial record.

    All files (``state.json``, ``summary.json``, ``trials/round-<n>/<case>.json``,
    ``jobs/``, ``lock``) are created inside ``eval_dir`` derived solely from
    ``run_root`` (and optional ``name``).
    """
    if rounds < 1:
        raise ValueError(f'rounds must be positive, got {rounds}')
    case_list = [_safe_segment(case, 'case_id') for case in cases]
    if not case_list:
        raise ValueError('cases must be non-empty')
    if len(set(case_list)) != len(case_list):
        raise ValueError('cases must not contain duplicates')

    agent = _agent_settings(loaded_settings)
    max_unscored = unscored_fraction(loaded_settings)
    workers = agent.budgets.concurrency if concurrency is None else concurrency
    if workers < 1:
        raise ValueError(f'concurrency must be positive, got {workers}')

    resolved_root = Path(run_root).resolve()
    eval_dir = resolved_root if name is None else resolved_root / _safe_segment(name, 'name')
    eval_dir.mkdir(parents=True, exist_ok=True)
    resolved_run_id = run_id or (resolved_root.name or 'run')
    resolved_stage: contract.TrialStage = stage if stage is not None else ('holdout' if split == 'holdout' else split)
    job_prefix = _safe_segment(name, 'name') if name is not None else _safe_segment(resolved_run_id, 'run_id')
    exec_mode = _resolve_mode(adapter, mode)
    budget_ctx = budget or BudgetContext()
    invoked_at = budget_ctx.now()
    run_start = budget_ctx.run_started_at or invoked_at
    iter_start = budget_ctx.iteration_started_at or invoked_at

    request = {
        'build_id': build.build_id,
        'cases': case_list,
        'split': split,
        'comparable_slots': agent.comparable_slots(),
    }

    with open(eval_dir / 'lock', 'w', encoding='utf-8') as lock_file:
        try:
            fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError(f'Another round scheduler holds lock for {eval_dir}') from None

        state_path = eval_dir / 'state.json'
        if state_path.exists():
            state = json.loads(state_path.read_text(encoding='utf-8'))
            if state.get('request') != request:
                raise ValueError(f'{eval_dir} already recorded {state.get("request")}; choose a new directory')
        else:
            state = {'request': request, 'mode': exec_mode, 'jobs': [], 'rounds': {}}

        def save_state() -> None:
            _write(state_path, state)

        def write_current_summary(*, finished_only: bool) -> contract.RoundSummary | None:
            if finished_only:
                done_rounds = sorted(
                    int(key) for key, info in state['rounds'].items() if info.get('state') == 'finished'
                )
                records = load_all_records(eval_dir, round_numbers=done_rounds) if done_rounds else []
            else:
                records = load_all_records(eval_dir)
            if not records:
                return None
            scored_summary = adapter.score_trial_records(agent, records, split)
            enriched = _with_trial_refs(scored_summary, records)
            write_summary(eval_dir, enriched)
            return enriched

        if exec_mode == 'batch':
            # Reconcile any interrupted batch attempt before starting new rounds.
            for entry in state['jobs']:
                if entry['state'] != 'started':
                    continue
                round_num = int(entry['round'])
                job_dir = eval_dir / 'jobs' / entry['job']
                reconciled_finished = False
                if isinstance(adapter, ReconcilableAdapter) and job_dir.is_dir():
                    reconciled_finished, partial = adapter.reconcile_round(
                        agent, build, case_list, split, round_num, job_dir
                    )
                    for rec in partial:
                        write_trial_record(
                            eval_dir,
                            _stamp_record(
                                rec,
                                run_id=resolved_run_id,
                                iteration=iteration,
                                round_number=round_num,
                                stage=resolved_stage,
                                build_id=build.build_id,
                            ),
                        )
                if reconciled_finished:
                    persisted = load_round_records(eval_dir, round_num)
                    evaluated = sum(1 for rec in persisted if rec.scored)
                    if len(case_list) - evaluated > max_unscored * len(case_list):
                        entry['state'] = 'failed'
                    else:
                        entry['state'] = 'finished'
                else:
                    entry['state'] = 'abandoned'
                state['rounds'][str(round_num)] = {'state': entry['state'], 'job': entry['job']}
            save_state()
            latest_summary = write_current_summary(finished_only=True)

            for round_num in range(1, rounds + 1):
                if any(entry['round'] == round_num and entry['state'] == 'finished' for entry in state['jobs']):
                    continue
                attempt = 1 + sum(1 for entry in state['jobs'] if entry['round'] == round_num)
                job_name = f'{job_prefix}-round-{round_num}-attempt-{attempt}'
                out_dir = eval_dir / 'jobs' / job_name
                if out_dir.exists():
                    raise FileExistsError(f'Refusing to reopen job {out_dir}; choose a new directory')
                new_entry: dict[str, Any] = {'round': round_num, 'job': job_name, 'state': 'started'}
                state['jobs'].append(new_entry)
                state['rounds'][str(round_num)] = {'state': 'started', 'job': job_name}
                save_state()

                try:
                    returned = list(adapter.run_round(agent, build, case_list, split, round_num, out_dir))
                except IncompleteRoundError as exc:
                    for rec in exc.records:
                        write_trial_record(
                            eval_dir,
                            _stamp_record(
                                rec,
                                run_id=resolved_run_id,
                                iteration=iteration,
                                round_number=round_num,
                                stage=resolved_stage,
                                build_id=build.build_id,
                            ),
                        )
                    new_entry['state'] = exc.status
                    state['rounds'][str(round_num)] = {'state': exc.status, 'job': job_name}
                    save_state()
                    raise

                persisted_round: list[contract.TrialRecord] = []
                for rec in returned:
                    stamped = _stamp_record(
                        rec,
                        run_id=resolved_run_id,
                        iteration=iteration,
                        round_number=round_num,
                        stage=resolved_stage,
                        build_id=build.build_id,
                    )
                    write_trial_record(eval_dir, stamped)
                    persisted_round.append(stamped)

                evaluated = sum(1 for rec in persisted_round if rec.scored)
                if len(case_list) - evaluated > max_unscored * len(case_list):
                    new_entry['state'] = 'failed'
                    state['rounds'][str(round_num)] = {'state': 'failed', 'job': job_name}
                    save_state()
                    write_current_summary(finished_only=True)
                    raise RoundFailedError(
                        f'Round {round_num} failed ({job_name}): {len(case_list) - evaluated} of '
                        f'{len(case_list)} trials unscored (limit {max_unscored:g})'
                    )

                new_entry['state'] = 'finished'
                state['rounds'][str(round_num)] = {'state': 'finished', 'job': job_name}
                save_state()
                latest_summary = write_current_summary(finished_only=True)

            finished_rounds = sum(
                1 for round_num in range(1, rounds + 1)
                if state['rounds'].get(str(round_num), {}).get('state') == 'finished'
            )
            all_records = load_all_records(eval_dir)
            return ScheduleResult(
                status='finished',
                rounds_completed=finished_rounds,
                rounds_planned=rounds,
                summary=latest_summary,
                summary_path=eval_dir / 'summary.json' if latest_summary is not None else None,
                trial_records=tuple(all_records),
                state=state,
            )

        # per_case mode: worker pool with inter-trial budget enforcement and atomic trial persistence.
        latest_summary = write_current_summary(finished_only=False)
        for round_num in range(1, rounds + 1):
            round_key = str(round_num)
            if state['rounds'].get(round_key, {}).get('state') == 'finished':
                continue

            existing = {
                rec.case_id: rec
                for rec in load_round_records(eval_dir, round_num)
                if rec.status != 'cancelled'
            }
            remaining = deque(case_id for case_id in case_list if case_id not in existing)
            job_name = state['rounds'].get(round_key, {}).get('job') or f'{job_prefix}-round-{round_num}'
            state['rounds'][round_key] = {'state': 'started', 'job': job_name}
            save_state()

            all_persisted_so_far = load_all_records(eval_dir)
            eval_spent_cost = sum(rec.usage.cost_usd or 0.0 for rec in all_persisted_so_far)

            coord_lock = threading.Lock()
            stop_info: tuple[BudgetScope, str, str] | None = None

            if remaining:
                with coord_lock:
                    stop_info = _budget_violation(agent, budget_ctx, eval_spent_cost, run_start, iter_start)

            if remaining and stop_info is None:
                def _worker(case_id: str) -> contract.TrialRecord | None:
                    nonlocal stop_info
                    for retry_idx in range(agent.budgets.trial_retries + 1):
                        with coord_lock:
                            violation = _budget_violation(agent, budget_ctx, eval_spent_cost, run_start, iter_start)
                            if violation is not None:
                                if stop_info is None:
                                    stop_info = violation
                                return None
                        case_dir = eval_dir / 'jobs' / job_name / f'{case_id}-try-{retry_idx + 1}'
                        try:
                            rec = _run_case_once(adapter, agent, build, case_id, split, round_num, case_dir)
                        except (KeyboardInterrupt, SystemExit):
                            raise
                        except Exception:
                            if retry_idx >= agent.budgets.trial_retries:
                                raise
                            continue
                        stamped = _stamp_record(
                            rec,
                            run_id=resolved_run_id,
                            iteration=iteration,
                            round_number=round_num,
                            stage=resolved_stage,
                            build_id=build.build_id,
                        )
                        write_trial_record(eval_dir, stamped)
                        return stamped
                    return None

                active: dict[Future[contract.TrialRecord | None], str] = {}
                executor = ThreadPoolExecutor(max_workers=workers)
                try:
                    def _submit_more() -> None:
                        nonlocal stop_info
                        while remaining and len(active) < workers:
                            with coord_lock:
                                violation = _budget_violation(
                                    agent, budget_ctx, eval_spent_cost, run_start, iter_start
                                )
                                if violation is not None:
                                    if stop_info is None:
                                        stop_info = violation
                                    break
                            next_case = remaining.popleft()
                            fut = executor.submit(_worker, next_case)
                            active[fut] = next_case

                    _submit_more()
                    while active:
                        done, _ = wait(active.keys(), return_when=FIRST_COMPLETED)
                        for fut in done:
                            case_id = active.pop(fut)
                            result_rec = fut.result()
                            if result_rec is not None:
                                with coord_lock:
                                    existing[case_id] = result_rec
                                    eval_spent_cost += result_rec.usage.cost_usd or 0.0
                        if stop_info is None:
                            _submit_more()
                except BaseException:
                    for fut in active:
                        fut.cancel()
                    executor.shutdown(wait=True, cancel_futures=True)
                    # Any worker that had already completed before shutdown wrote its own TrialRecord atomically.
                    raise
                else:
                    executor.shutdown(wait=True)

            if stop_info is not None or len(existing) < len(case_list):
                resolved_stop = stop_info or ('iteration', 'budget', 'round stopped before completing all cases')
                scope, reason, detail = resolved_stop
                state['rounds'][round_key] = {
                    'state': 'stopped',
                    'job': job_name,
                    'stop_reason': reason,
                    'budget_scope': scope,
                    'stop_detail': detail,
                }
                save_state()
                latest_summary = write_current_summary(finished_only=False)
                finished_rounds = sum(
                    1 for num in range(1, rounds + 1)
                    if state['rounds'].get(str(num), {}).get('state') == 'finished'
                )
                return ScheduleResult(
                    status='stopped',
                    rounds_completed=finished_rounds,
                    rounds_planned=rounds,
                    stop_reason=reason,
                    budget_scope=scope,
                    stop_detail=detail,
                    summary=latest_summary,
                    summary_path=eval_dir / 'summary.json' if latest_summary is not None else None,
                    trial_records=tuple(load_all_records(eval_dir)),
                    state=state,
                )

            round_records = load_round_records(eval_dir, round_num)
            evaluated = sum(1 for rec in round_records if rec.scored)
            if len(case_list) - evaluated > max_unscored * len(case_list):
                state['rounds'][round_key] = {'state': 'failed', 'job': job_name}
                save_state()
                write_current_summary(finished_only=False)
                raise RoundFailedError(
                    f'Round {round_num} failed ({job_name}): {len(case_list) - evaluated} of '
                    f'{len(case_list)} trials unscored (limit {max_unscored:g})'
                )

            state['rounds'][round_key] = {'state': 'finished', 'job': job_name}
            save_state()
            latest_summary = write_current_summary(finished_only=False)

        finished_rounds = sum(
            1 for num in range(1, rounds + 1)
            if state['rounds'].get(str(num), {}).get('state') == 'finished'
        )
        return ScheduleResult(
            status='finished',
            rounds_completed=finished_rounds,
            rounds_planned=rounds,
            summary=latest_summary,
            summary_path=eval_dir / 'summary.json' if latest_summary is not None else None,
            trial_records=tuple(load_all_records(eval_dir)),
            state=state,
        )


# ---------------------------------------------------------------------------
# Legacy review compatibility shims (lazy import, preserved until #774/#775)
# ---------------------------------------------------------------------------


def _review() -> Any:
    return importlib.import_module('adapters.review.rounds')


def __getattr__(name: str) -> Any:
    if name == 'subprocess':
        import subprocess
        return subprocess
    if name in ('BENCHMARKS', 'build', 'aacr_convert'):
        return getattr(_review(), name)
    raise AttributeError(f'module {__name__!r} has no attribute {name!r}')


def finished(job: str, jobs_dir: Path | None = None) -> bool:
    try:
        return json.loads(((jobs_dir or JOBS) / job / 'result.json').read_text()).get('finished_at') is not None
    except (OSError, ValueError):
        return False


def finished_at(path: Path, jobs_dir: Path | None = None) -> datetime:
    """When the summary at ``path``'s newest round finished, by Harbor's job result, or else mtime."""
    times = []
    for entry in json.loads(path.read_text()).get('rounds', []):
        job_name = entry.get('job') or entry.get('job_id')
        if not job_name:
            continue
        for candidate in ((jobs_dir or JOBS) / job_name / 'result.json', path.parent / 'jobs' / job_name / 'result.json'):
            try:
                when = datetime.fromisoformat(json.loads(candidate.read_text())['finished_at'])
            except (OSError, ValueError, KeyError, TypeError):
                continue
            times.append(when.astimezone() if when.tzinfo is None else when)
            break
    return max(times, default=None) or datetime.fromtimestamp(path.stat().st_mtime, timezone.utc)


def summarise(
    catalog: Path,
    jobs: list[str],
    benchmark: str = 'reviewbench',
    jobs_dir: Path | None = None,
    oracle: bool = False,
) -> dict[str, Any]:
    result: dict[str, Any] = _review().summarise(
        catalog, jobs, benchmark, jobs_dir, oracle=oracle, default_jobs_dir=JOBS
    )
    return result


def outcome(job: str, catalog: Path, benchmark: str = 'reviewbench', jobs_dir: Path | None = None) -> str:
    result: str = _review().outcome(
        job, catalog, benchmark, jobs_dir, max_unscored_fraction=MAX_UNSCORED_FRACTION, facade=sys.modules[__name__]
    )
    return result


def check_logins(reviewer: Mapping[str, str], oracle: bool = False) -> None:
    _review().check_logins(reviewer, oracle=oracle)


def _generate(bench: Any, upstream: Path, catalog: Path, request: dict[str, Any], split: str) -> None:
    _review()._generate(bench, upstream, catalog, request, split)


def run(
    build: str,
    cases_file: Path,
    rounds: int,
    name: str,
    *,
    loaded: settings.Settings,
    benchmark: str = 'reviewbench',
    limit: int | None = None,
    concurrency: int | None = None,
    upstream: Path | None = None,
) -> dict[str, Any]:
    result: dict[str, Any] = _review().legacy_run(
        build,
        cases_file,
        rounds,
        name,
        loaded=loaded,
        benchmark=benchmark,
        limit=limit,
        concurrency=concurrency,
        upstream=upstream,
        facade=sys.modules[__name__],
    )
    return result


def score(
    build: str,
    cases: list[str] | None,
    rounds: int,
    folder: Path,
    name: str,
    *,
    benchmark: str,
    split: str,
    jobs_dir: Path,
    loaded: settings.Settings,
    concurrency: int | None = None,
    upstream: Path | None = None,
) -> dict[str, Any]:
    result: dict[str, Any] = _review().legacy_score(
        build,
        cases,
        rounds,
        folder,
        name,
        benchmark=benchmark,
        split=split,
        jobs_dir=jobs_dir,
        loaded=loaded,
        concurrency=concurrency,
        upstream=upstream,
        facade=sys.modules[__name__],
    )
    return result


def main() -> None:
    benchmarks = _review().BENCHMARKS
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument(
        '--build',
        required=True,
        help="'pinned', a candidate's build.json, or 'oracle' for ReviewBench's own true findings",
    )
    parser.add_argument('--cases', required=True, type=Path, help='loop/climb.txt, loop/check.txt or another dev list')
    parser.add_argument(
        '--benchmark',
        choices=sorted(benchmarks),
        default='reviewbench',
        help="ReviewBench, the loop's own scorer, or AACR's dev cases, to check its report and a build",
    )
    parser.add_argument('--rounds', required=True, type=int)
    parser.add_argument('--name', required=True, help='A folder name under artifacts/loop/, and the prefix of its job names')
    parser.add_argument('--limit-cases', type=int, help='Score only the first N cases, for a pilot')
    parser.add_argument('--concurrency', type=int, help="Harbor's -n; defaults to the loop setting")
    parser.add_argument('--agent', type=Path, default=None, help='Path to agent settings TOML')
    arguments = parser.parse_args()
    loaded = settings.load() if arguments.agent is None else settings.load(arguments.agent)
    state = run(
        arguments.build,
        arguments.cases,
        arguments.rounds,
        arguments.name,
        loaded=loaded,
        benchmark=arguments.benchmark,
        limit=arguments.limit_cases,
        concurrency=arguments.concurrency,
    )
    print(json.dumps({key: state.get(key) for key in ('side', 'scores')}, indent=2))


if __name__ == '__main__':
    main()
