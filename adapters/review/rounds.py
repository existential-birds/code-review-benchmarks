"""Code-review round runner and offline trial-record scorer (#770).

Wraps ``harbor run`` for ReviewBench (and legacy AACR batch rounds), converts
Harbor trial directories via ``benchmarks.daydream.rounds.read_trial`` into
``loop.trial-record.v1`` records, and computes ``loop.round-summary.v1`` from
persisted trial records alone.
"""
from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace
from typing import Any

from benchmarks.aacr import convert as aacr_convert, metric as aacr_metric, report as aacr_report
from benchmarks.daydream import build, rounds as shared
from benchmarks.reviewbench import convert, report
from benchmarks.reviewbench.metric import compute
from benchmarks.reviewbench.upstream.metric import read_counts
from loop import contract, sets, settings as settings_mod, slots

REPO_ROOT = Path(__file__).resolve().parents[2]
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
ORACLE_CONFIG = REPO_ROOT / 'experiments/reviewbench-oracle.yaml'
CODEX_LOGIN, JUDGE_LOGIN = 'REVIEWER_CODEX_AUTH_DIR', 'JUDGE_PI_AUTH_DIR'
LOGINS = (CODEX_LOGIN, JUDGE_LOGIN)
TRIAL_STATUSES = frozenset({'complete', 'completed_empty', 'incomplete', 'failed', 'errored', 'cancelled'})


def _reviewbench_pool(rewards: list[dict[str, Any] | None]) -> dict[str, Any]:
    pooled = compute(rewards)
    scored = pooled['scored_trials'] > 0
    return dict(
        findings_sent=pooled.get('candidate_count') if scored else None,
        unmatched_judged_wrong=pooled.get('unmatched_fp_count') if scored else None,
        **{key: pooled.get(key) for key in METRICS},
    )


def _aacr_pool(rewards: list[dict[str, Any] | None]) -> dict[str, Any]:
    pooled = aacr_report.pool(rewards)
    return dict(
        findings_sent=pooled['generated_notes'] if pooled['evaluated_instances'] else None,
        **{key: pooled[key] for key in aacr_report.RATES},
    )


def _aacr_identity(catalog: Path, listing: dict[str, Any], expected: dict[str, Any]) -> dict[str, Any]:
    built = {(catalog / task / 'tests/build.json').read_text() for task in expected}
    if len(built) != 1:
        raise ValueError(f'{catalog} holds tasks for {len(built)} Daydream builds, not one')
    return {
        **{key: listing[key] for key in ('aacr_revision', 'dataset_sha256', 'split')},
        'judge': listing.get('judge', 'openai/gpt-6.1-sol'),
        'reviewer': slots.recorded_slot(listing, 'reviewer'),
        'daydream': json.loads(built.pop()),
    }


def _reviewbench_identity(catalog: Path, listing: dict[str, Any], expected: dict[str, Any]) -> dict[str, Any]:
    return {**{key: listing[key] for key in CATALOG}, 'reviewer': slots.recorded_slot(listing, 'reviewer')}


def _reviewbench_counts(reward: dict[str, Any]) -> dict[str, Any]:
    counts: dict[str, Any] = read_counts(reward)['overall']  # type: ignore[no-untyped-call]
    return counts


BENCHMARKS: dict[str, SimpleNamespace] = {
    'reviewbench': SimpleNamespace(
        report=report,
        config=Path('experiments/reviewbench.yaml'),
        upstream=Path('.cache/src/ReviewBench'),
        metrics=METRICS,
        pool=_reviewbench_pool,
        counts=_reviewbench_counts,
        identity=_reviewbench_identity,
        generate=lambda upstream, catalog, cases, build_file, split: convert.generate_catalog(
            upstream, catalog, split=split, task_names=cases, build_file=build_file
        ),
    ),
    'aacr': SimpleNamespace(
        report=aacr_report,
        config=Path('experiments/aacr-baseline.yaml'),
        upstream=Path('.cache/src/aacr-bench'),
        metrics=aacr_report.RATES,
        pool=_aacr_pool,
        counts=lambda reward: {key: reward[key] for key in aacr_metric.COUNTS},
        identity=_aacr_identity,
        generate=lambda upstream, catalog, cases, build_file, split: aacr_convert.generate_catalog(
            upstream, catalog, daydream=True, split=split, task_names=cases, build_file=build_file
        ),
    ),
}


def _iso_datetime(value: object) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        parsed = datetime.fromisoformat(value)
    elif isinstance(value, datetime):
        parsed = value
    else:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).isoformat()


def _harbor_tokens_and_cost(raw_result: Mapping[str, Any]) -> tuple[int, int, int, float | None]:
    contexts: list[Mapping[str, Any]] = []
    if isinstance(raw_result.get('agent_result'), Mapping):
        contexts.append(raw_result['agent_result'])
    elif isinstance(raw_result.get('step_results'), list):
        for step in raw_result['step_results']:
            if isinstance(step, Mapping) and isinstance(step.get('agent_result'), Mapping):
                contexts.append(step['agent_result'])
    input_tokens = 0
    cache_tokens = 0
    output_tokens = 0
    cost_usd: float | None = None
    for ctx in contexts:
        if ctx.get('n_input_tokens') is not None:
            input_tokens += int(ctx['n_input_tokens'])
        if ctx.get('n_cache_tokens') is not None:
            cache_tokens += int(ctx['n_cache_tokens'])
        if ctx.get('n_output_tokens') is not None:
            output_tokens += int(ctx['n_output_tokens'])
        if ctx.get('cost_usd') is not None:
            cost_usd = (cost_usd or 0.0) + float(ctx['cost_usd'])
    return input_tokens, cache_tokens, output_tokens, cost_usd


def trial_record_from_harbor(
    trial_dir: Path,
    *,
    run_id: str,
    iteration: int,
    round_number: int,
    stage: contract.TrialStage,
    build_id: str,
    job_id: str | None = None,
    benchmark: str = 'reviewbench',
) -> contract.TrialRecord:
    """Convert one Harbor trial directory to ``TrialRecord`` using ``benchmarks.daydream.rounds.read_trial``."""
    ratios_fn = report.trial_ratios if benchmark == 'reviewbench' else aacr_report.trial_ratios
    trial_data = shared.read_trial(trial_dir, ratios_fn)
    raw_result = json.loads((trial_dir / 'result.json').read_text(encoding='utf-8'))

    harbor_in, harbor_cache, harbor_out, harbor_cost = _harbor_tokens_and_cost(raw_result)
    exec_usage = trial_data.get('usage') or {}
    input_tokens = int(exec_usage.get('prompt_tokens') or exec_usage.get('input_tokens') or harbor_in)
    cache_tokens = int(exec_usage.get('cached_tokens') or exec_usage.get('cache_tokens') or harbor_cache)
    output_tokens = int(exec_usage.get('completion_tokens') or exec_usage.get('output_tokens') or harbor_out)
    total_tokens = int(exec_usage.get('total_tokens') or (input_tokens + output_tokens))

    cost_usd: float | None
    if 'cost_usd' in exec_usage and exec_usage['cost_usd'] is not None:
        cost_usd = float(exec_usage['cost_usd'])
    else:
        cost_usd = harbor_cost

    elapsed = trial_data.get('elapsed_seconds')
    seconds = float(elapsed) if elapsed is not None else None
    reward = trial_data.get('reward')
    scored = reward is not None

    raw_status = trial_data.get('status')
    if trial_data.get('exception') == 'CancelledError':
        status: contract.TrialStatus = 'cancelled'
    elif raw_status in TRIAL_STATUSES:
        status = raw_status
    else:
        status = 'failed'

    metric_names = METRICS if benchmark == 'reviewbench' else aacr_report.RATES
    if scored and trial_data.get('ratios') is not None:
        metrics: dict[str, float | None] = {
            key: float(val) if val is not None else None for key, val in trial_data['ratios'].items()
        }
    else:
        metrics = {key: None for key in metric_names}

    counts_fn = BENCHMARKS[benchmark].counts
    counts_payload = counts_fn(reward) if reward is not None else None
    resolved_job_id = job_id or trial_dir.parent.name
    trial_name = str(trial_data['trial'])

    return contract.TrialRecord(
        schema_version=contract.SCHEMA_VERSIONS['trial_record'],
        trial_id=f'{resolved_job_id}:{trial_name}',
        run_id=run_id,
        iteration=iteration,
        round_number=round_number,
        stage=stage,
        case_id=str(trial_data['task']),
        build_id=build_id,
        status=status,
        scored=scored,
        usage=contract.TrialUsage(
            cost_usd=cost_usd,
            seconds=seconds,
            tokens=contract.TokenUsage(
                input_tokens=input_tokens,
                cache_tokens=cache_tokens,
                output_tokens=output_tokens,
                total_tokens=total_tokens,
            ),
        ),
        metrics=metrics,
        started_at=_iso_datetime(raw_result.get('started_at')),
        finished_at=_iso_datetime(raw_result.get('finished_at')),
        agent_payload={
            'benchmark': benchmark,
            'job_id': resolved_job_id,
            'trial_name': trial_name,
            'side': trial_data.get('side'),
            'omitted_findings': int(trial_data.get('omitted_findings') or 0),
            'reward': reward,
            'counts': counts_payload,
            'exception': trial_data.get('exception'),
        },
    )


def read_job_trials(
    job_dir: Path,
    expected_cases: Sequence[str] | Mapping[str, Any] | None = None,
    *,
    run_id: str = 'review',
    iteration: int = 0,
    round_number: int = 1,
    stage: contract.TrialStage = 'climb',
    build_id: str = 'pinned',
    benchmark: str = 'reviewbench',
) -> list[contract.TrialRecord]:
    """Read all trial directories in a Harbor job folder into ``TrialRecord`` objects."""
    records = sorted(
        (
            trial_record_from_harbor(
                path.parent,
                run_id=run_id,
                iteration=iteration,
                round_number=round_number,
                stage=stage,
                build_id=build_id,
                job_id=job_dir.name,
                benchmark=benchmark,
            )
            for path in job_dir.glob('*/result.json')
        ),
        key=lambda record: record.case_id,
    )
    tasks = [record.case_id for record in records]
    if len(set(tasks)) != len(tasks) or (expected_cases is not None and not set(tasks) <= set(expected_cases)):
        raise ValueError(f'{job_dir} is not one pass (-k 1) over the catalog')
    return records


def check_logins(reviewer: Mapping[str, str], oracle: bool = False) -> None:
    """Refuse to start without the judge's login folder and the reviewer slot's login or key."""
    folders = [JUDGE_LOGIN] + ([CODEX_LOGIN] if reviewer.get('backend') == 'codex' else [])
    missing = [name for name in folders if not os.environ.get(name) or not Path(os.environ[name]).is_dir()]
    if missing:
        raise ValueError(f'Set {" and ".join(missing)} to the login folders, as the Makefile does')
    key = 'OPENROUTER_API_KEY' if reviewer.get('backend') == 'pi' and reviewer.get('provider') == 'openrouter' else None
    if key and not oracle and not os.environ.get(key):
        raise ValueError(f'Set {key} for the {reviewer["backend"]} reviewer; harbor run passes it to the agent phase')


def _slot_config(agent_settings: contract.AgentSettings, role: str) -> dict[str, str]:
    for slot in agent_settings.slots:
        if slot.role == role:
            return dict(slot.config)
    raise KeyError(f'Unknown slot role: {role!r}')


def _converter_split(split: contract.SplitName, benchmark: str) -> str:
    if split == 'holdout':
        return 'test' if benchmark == 'reviewbench' else 'holdout'
    return 'dev'


def _resolve_build_file(build_result: contract.BuildResult) -> Path | None:
    if build_result.build_id in ('pinned', 'oracle'):
        return None
    meta_path = build_result.metadata.get('build_file') or build_result.metadata.get('build')
    if isinstance(meta_path, str) and meta_path:
        return Path(meta_path).resolve()
    candidate = Path(build_result.build_id)
    if candidate.is_file():
        return candidate.resolve()
    for entry in build_result.artifacts:
        if Path(entry.path).name == 'build.json' and Path(entry.path).is_file():
            return Path(entry.path).resolve()
    return None


class ReviewRoundAdapter:
    """Code-review adapter wrapping ``harbor run`` and offline trial-record scoring."""

    round_mode = 'batch'

    def __init__(
        self,
        *,
        benchmark: str = 'reviewbench',
        config_path: Path | None = None,
        oracle_config_path: Path | None = None,
        upstream: Path | None = None,
        harbor_bin: Path | None = None,
        subprocess_run: Callable[..., Any] | None = None,
        run_id: str = 'review',
        iteration: int = 0,
    ) -> None:
        if benchmark not in BENCHMARKS:
            raise ValueError(f'Unknown benchmark {benchmark!r}; choose one of {sorted(BENCHMARKS)}')
        self.benchmark = benchmark
        bench = BENCHMARKS[benchmark]
        self.config_path = Path(config_path) if config_path is not None else (REPO_ROOT / bench.config)
        self.oracle_config_path = (
            Path(oracle_config_path) if oracle_config_path is not None else (REPO_ROOT / 'experiments/reviewbench-oracle.yaml')
        )
        self.upstream = Path(upstream) if upstream is not None else (REPO_ROOT / bench.upstream)
        self.harbor_bin = Path(harbor_bin) if harbor_bin is not None else HARBOR
        self._subprocess_run = subprocess_run or subprocess.run
        self.run_id = run_id
        self.iteration = iteration

    def _ensure_catalog(
        self,
        agent_settings: contract.AgentSettings,
        build_result: contract.BuildResult,
        cases: Sequence[str],
        split: contract.SplitName,
        catalog_dir: Path,
    ) -> None:
        bench = BENCHMARKS[self.benchmark]
        conv_split = _converter_split(split, self.benchmark)
        reviewer = _slot_config(agent_settings, 'reviewer')
        if catalog_dir.exists():
            listing = json.loads((catalog_dir / 'catalog.json').read_text(encoding='utf-8'))
            made = slots.recorded_slot(listing, 'reviewer')
            if build_result.build_id != 'oracle' and made != reviewer:
                raise ValueError(
                    f'{catalog_dir} was scored under the reviewer slot {made}, not the configured one'
                )
            return
        build_file = _resolve_build_file(build_result)
        request = dict(build=build_result.build_id, cases=list(cases))
        _generate(bench, self.upstream, catalog_dir, request, conv_split, build_file=build_file)

    def _harbor_finished(self, job_dir: Path) -> bool:
        try:
            data = json.loads((job_dir / 'result.json').read_text(encoding='utf-8'))
            return data.get('finished_at') is not None
        except (OSError, ValueError):
            return False

    def reconcile_round(
        self,
        agent_settings: contract.AgentSettings,
        build_result: contract.BuildResult,
        cases: Sequence[str],
        split: contract.SplitName,
        round_number: int,
        out_dir: Path,
    ) -> tuple[bool, list[contract.TrialRecord]]:
        """Read any finished trial records from an earlier job directory and report whether Harbor finished."""
        stage: contract.TrialStage = 'holdout' if split == 'holdout' else split
        records = read_job_trials(
            out_dir,
            cases,
            run_id=self.run_id,
            iteration=self.iteration,
            round_number=round_number,
            stage=stage,
            build_id=build_result.build_id,
            benchmark=self.benchmark,
        )
        return self._harbor_finished(out_dir), records

    def run_round(
        self,
        settings: contract.AgentSettings,
        build: contract.BuildResult,
        cases: Sequence[str],
        split: contract.SplitName,
        round_number: int,
        out_dir: Path,
    ) -> Sequence[contract.TrialRecord]:
        """Run one Harbor round job at ``out_dir`` and return one ``TrialRecord`` per completed trial."""
        from loop.rounds import IncompleteRoundError

        agent_settings = settings.agent if isinstance(settings, settings_mod.Settings) else settings
        reviewer = _slot_config(agent_settings, 'reviewer')
        oracle = build.build_id == 'oracle'
        if oracle and (self.benchmark != 'reviewbench' or split == 'holdout'):
            raise ValueError('The oracle scores ReviewBench dev cases only')
        check_logins(reviewer, oracle=oracle)

        jobs_dir = out_dir.parent
        job_name = out_dir.name
        eval_dir = jobs_dir.parent
        catalog_dir = eval_dir / 'catalog'
        jobs_dir.mkdir(parents=True, exist_ok=True)
        self._ensure_catalog(agent_settings, build, cases, split, catalog_dir)

        config = self.oracle_config_path if oracle else self.config_path
        command = [
            str(self.harbor_bin),
            'run',
            '-c',
            str(config),
            '-p',
            str(catalog_dir),
            '-o',
            str(jobs_dir),
            '-k',
            '1',
            '-r',
            str(agent_settings.budgets.trial_retries),
            '-n',
            str(agent_settings.budgets.concurrency),
            '--job-name',
            job_name,
        ]
        self._subprocess_run(command, check=False)

        stage: contract.TrialStage = 'holdout' if split == 'holdout' else split
        records = read_job_trials(
            out_dir,
            cases,
            run_id=self.run_id,
            iteration=self.iteration,
            round_number=round_number,
            stage=stage,
            build_id=build.build_id,
            benchmark=self.benchmark,
        )
        if not self._harbor_finished(out_dir):
            raise IncompleteRoundError(
                f'Round {round_number} abandoned ({job_name}); fix the cause and run again for a fresh job',
                records=records,
                status='abandoned',
            )
        return records

    def score_trial_records(
        self,
        settings: contract.AgentSettings,
        records: Sequence[contract.TrialRecord],
        split: contract.SplitName,
    ) -> contract.RoundSummary:
        """Compute a deterministic ``RoundSummary`` from persisted ``TrialRecord`` objects alone."""
        agent_settings = settings.agent if isinstance(settings, settings_mod.Settings) else settings
        if not records:
            raise ValueError('Cannot score empty trial records into a RoundSummary')

        oracle = records[0].build_id == 'oracle'
        sides = {
            record.agent_payload.get('side')
            for record in records
            if record.agent_payload.get('side') is not None or record.scored
        }
        if oracle:
            if sides - {None}:
                raise ValueError(f'An oracle summary records no build, not {sorted(map(str, sides))}')
        elif len(sides) > 1 or None in sides:
            raise ValueError(f'One build per summary, not {sorted(map(str, sides))}')

        record_cases = {record.case_id for record in records}
        if split == 'climb':
            configured = tuple(agent_settings.splits.climb_cases)
            expected_cases = configured if record_cases <= set(configured) else tuple(sorted(record_cases))
        elif split == 'check':
            configured = tuple(agent_settings.splits.check_cases)
            expected_cases = configured if record_cases <= set(configured) else tuple(sorted(record_cases))
        elif split == 'smoke' and agent_settings.harness.smoke_case:
            smoke = agent_settings.harness.smoke_case
            expected_cases = (smoke,) if record_cases <= {smoke} else tuple(sorted(record_cases))
        else:
            expected_cases = tuple(sorted(record_cases))

        by_round: dict[int, list[contract.TrialRecord]] = {}
        for record in records:
            by_round.setdefault(record.round_number, []).append(record)

        bench = BENCHMARKS[self.benchmark]
        round_entries: list[contract.RoundEntry] = []
        round_records_by_idx: list[dict[str, contract.TrialRecord]] = []
        for round_number in sorted(by_round):
            round_records = sorted(by_round[round_number], key=lambda item: item.case_id)
            case_names = [item.case_id for item in round_records]
            if len(set(case_names)) != len(case_names):
                raise ValueError(f'Round {round_number} contains duplicate case_id trial records')

            round_records_by_idx.append({item.case_id: item for item in round_records})
            status_counts = Counter(item.status for item in round_records)
            evaluated = sum(1 for item in round_records if item.scored)
            if oracle:
                completed_empty = 0
                incomplete = 0
                failed = len(round_records) - evaluated
            else:
                completed_empty = status_counts['completed_empty']
                incomplete = status_counts['incomplete']
                failed = len(round_records) - status_counts['complete'] - completed_empty - incomplete

            costs = [item.usage.cost_usd for item in round_records if item.usage.cost_usd is not None]
            cost_usd = float(sum(costs)) if costs else None
            elapsed_seconds = float(sum(item.usage.seconds or 0.0 for item in round_records))
            tokens = contract.TokenUsage(
                input_tokens=sum(item.usage.tokens.input_tokens for item in round_records),
                cache_tokens=sum(item.usage.tokens.cache_tokens for item in round_records),
                output_tokens=sum(item.usage.tokens.output_tokens for item in round_records),
                total_tokens=sum(item.usage.tokens.total_tokens for item in round_records),
            )
            rewards = [item.agent_payload.get('reward') if item.scored else None for item in round_records]
            pooled = bench.pool(rewards)
            omitted_findings = sum(int(item.agent_payload.get('omitted_findings') or 0) for item in round_records)
            round_metrics: dict[str, float | None] = {
                **{key: (float(val) if val is not None else None) for key, val in pooled.items()},
                'omitted_findings': float(omitted_findings),
            }
            job_id = next(
                (str(item.agent_payload['job_id']) for item in round_records if item.agent_payload.get('job_id')),
                f'{records[0].build_id}-round-{round_number}',
            )
            refs = tuple(f'trials/round-{round_number}/{item.case_id}.json' for item in round_records)
            round_entries.append(
                contract.RoundEntry(
                    round_number=round_number,
                    job_id=job_id,
                    expected=len(expected_cases),
                    missing=len(expected_cases) - len(round_records),
                    evaluated=evaluated,
                    failed=failed,
                    incomplete=incomplete,
                    completed_empty=completed_empty,
                    elapsed_seconds=elapsed_seconds,
                    cost_usd=cost_usd,
                    cost_trials=len(costs),
                    tokens=tokens,
                    metrics=round_metrics,
                    trial_record_refs=refs,
                )
            )

        scores = {
            key: contract.MetricSpread(**shared.spread([entry.metrics.get(key) for entry in round_entries]))
            for key in bench.metrics
        }

        cases_map: dict[str, tuple[Mapping[str, Any] | None, ...]] = {}
        for case_id in expected_cases:
            per_round: list[Mapping[str, Any] | None] = []
            for by_case in round_records_by_idx:
                maybe_record = by_case.get(case_id)
                if maybe_record is not None and maybe_record.scored:
                    counts = maybe_record.agent_payload.get('counts')
                    if counts is None and maybe_record.agent_payload.get('reward') is not None:
                        counts = bench.counts(maybe_record.agent_payload['reward'])
                    per_round.append(dict(counts) if counts is not None else None)
                else:
                    per_round.append(None)
            cases_map[case_id] = tuple(per_round)

        summary_build_id = str(next(iter(sides))) if (sides and not oracle) else records[0].build_id
        return contract.RoundSummary(
            schema_version=contract.SCHEMA_VERSIONS['round_summary'],
            agent=agent_settings.name,
            split=split,
            build_id=summary_build_id,
            comparable_slots=agent_settings.comparable_slots(),
            corpus_version=agent_settings.splits.corpus_version,
            rounds=tuple(round_entries),
            scores=scores,
            cases=cases_map,
        )


# ---------------------------------------------------------------------------
# Legacy ReviewBench / AACR batch helpers (preserved until #774 / #775 cutover)
# ---------------------------------------------------------------------------


def _facade_attr(facade: Any, name: str, default: Any) -> Any:
    return getattr(facade, name) if facade is not None and hasattr(facade, name) else default


def summarise(
    catalog: Path,
    jobs: list[str],
    benchmark: str = 'reviewbench',
    jobs_dir: Path | None = None,
    oracle: bool = False,
    *,
    default_jobs_dir: Path = Path('jobs'),
) -> dict[str, Any]:
    """The catalog, side, every round's counts and pooled scores, their spread, and each case's counts."""
    bench = BENCHMARKS[benchmark]
    resolved_jobs = jobs_dir or default_jobs_dir
    listing, expected = bench.report.read_catalog(catalog)
    entries = [bench.report.read_round(resolved_jobs / job, expected) for job in jobs]
    sides = shared.builds(entries)
    if oracle:
        if sides - {None}:
            raise ValueError(f'An oracle summary records no build, not {sorted(map(str, sides))}')
        sides = set()
        for entry in entries:
            entry.update(
                produced=entry['evaluated'],
                completed_empty=0,
                incomplete=0,
                failed=entry['expected'] - entry['missing'] - entry['evaluated'],
            )
    elif len(sides) > 1 or None in sides:
        raise ValueError(f'One build per summary, not {sorted(map(str, sides))}')
    rounds_list: list[dict[str, Any]] = []
    cases: dict[str, list[Any]] = {case: [None] * len(jobs) for case in expected}
    for number, entry in enumerate(entries, 1):
        rounds_list.append(
            dict(
                round=number,
                job=entry['job'],
                **{key: entry[key] for key in COUNTS},
                **{key: entry['harbor'][key] for key in TOKENS},
                **bench.pool([trial['reward'] for trial in entry['trials']]),
            )
        )
        for trial in entry['trials']:
            if trial['reward'] is not None:
                cases[trial['task']][number - 1] = bench.counts(trial['reward'])
    return dict(
        catalog_identity=bench.identity(catalog, listing, expected),
        side=next(iter(sides), None),
        rounds=rounds_list,
        scores={key: shared.spread([entry[key] for entry in rounds_list]) for key in bench.metrics},
        cases=cases,
    )


def _find_schema1_trials_path(summary_path: Path, run_dir: Path | None = None) -> Path:
    candidates = [summary_path.with_name('trials.jsonl')]
    if run_dir is not None:
        eval_name = summary_path.parent.name
        candidates.extend([
            run_dir / 'trials' / f'{eval_name}.jsonl',
            run_dir / f'{eval_name}-trials.jsonl',
        ])
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    raise ValueError(
        f'Missing per-trial records for Schema 1 summary {summary_path} '
        f'(expected {candidates[0]})'
    )


def _trial_token_count(trial: Mapping[str, Any], flat_key: str, *usage_keys: str) -> int:
    if trial.get(flat_key) is not None:
        return int(trial[flat_key])
    usage = trial.get('usage')
    if isinstance(usage, Mapping):
        for key in usage_keys:
            if usage.get(key) is not None:
                return int(usage[key])
    return 0


def rescore_schema1_summary(
    summary_path: Path,
    summary_data: Mapping[str, Any],
    *,
    benchmark: str = 'reviewbench',
    run_dir: Path | None = None,
) -> dict[str, Any]:
    """Recompute a Schema 1 review ``summary.json`` from persisted ``read_trial`` JSONL records."""
    if benchmark not in BENCHMARKS:
        raise ValueError(f'Unknown benchmark {benchmark!r}; choose one of {sorted(BENCHMARKS)}')
    bench = BENCHMARKS[benchmark]
    trials_path = _find_schema1_trials_path(summary_path, run_dir=run_dir)
    raw_lines = trials_path.read_text(encoding='utf-8').splitlines()
    trials: list[dict[str, Any]] = []
    for line_no, raw in enumerate(raw_lines, 1):
        if not raw.strip():
            continue
        try:
            item = json.loads(raw)
        except json.JSONDecodeError as error:
            raise ValueError(f'{trials_path}: line {line_no}: invalid JSON ({error})') from None
        if not isinstance(item, dict):
            raise ValueError(f'{trials_path}: line {line_no}: trial record must be a JSON object')
        trials.append(item)
    if not trials:
        raise ValueError(f'No per-trial records in {trials_path}')

    recorded_cases = summary_data.get('cases')
    if not isinstance(recorded_cases, Mapping) or not recorded_cases:
        raise ValueError(f'Schema 1 summary {summary_path} is missing cases mapping')
    expected_cases = list(recorded_cases.keys())
    request = summary_data.get('request')
    if isinstance(request, Mapping) and isinstance(request.get('cases'), list):
        if list(request['cases']) != expected_cases:
            raise ValueError(f'Schema 1 summary {summary_path} request.cases does not match cases keys')

    by_round: dict[int, list[dict[str, Any]]] = {}
    for idx, trial in enumerate(trials, 1):
        round_num = trial.get('round')
        if type(round_num) is not int or round_num < 1:
            raise ValueError(f'{trials_path}: record {idx} has invalid round number {round_num!r}')
        by_round.setdefault(round_num, []).append(trial)

    expected_rounds = len(summary_data.get('rounds') or ())
    sorted_rounds = sorted(by_round)
    if sorted_rounds != list(range(1, len(sorted_rounds) + 1)):
        raise ValueError(f'{trials_path}: round numbers {sorted_rounds} are not contiguous starting at 1')
    if expected_rounds and len(sorted_rounds) != expected_rounds:
        raise ValueError(
            f'{trials_path}: has {len(sorted_rounds)} rounds, but {summary_path} records {expected_rounds}'
        )

    sides = {
        trial.get('side')
        for trial in trials
        if trial.get('side') is not None or trial.get('reward') is not None
    }
    if len(sides) > 1 or None in sides:
        raise ValueError(f'One build per summary, not {sorted(map(str, sides))}')

    rounds_list: list[dict[str, Any]] = []
    cases_map: dict[str, list[Any]] = {case: [None] * len(sorted_rounds) for case in expected_cases}
    for number in sorted_rounds:
        round_trials = sorted(by_round[number], key=lambda item: str(item.get('task') or ''))
        tasks = [str(item.get('task') or '') for item in round_trials]
        if any(not task for task in tasks) or len(set(tasks)) != len(tasks) or not set(tasks) <= set(expected_cases):
            raise ValueError(f'{trials_path}: round {number} tasks are invalid or not a single pass over cases')

        for item in round_trials:
            reward = item.get('reward')
            if reward is not None and item.get('ratios') is not None:
                expected_ratios = bench.report.trial_ratios(reward)
                recorded_ratios = item['ratios']
                if not isinstance(recorded_ratios, Mapping) or set(recorded_ratios) != set(expected_ratios):
                    raise ValueError(
                        f'{trials_path}: round {number} case {item["task"]!r} ratios keys differ from reward'
                    )
                for rkey, eval_val in expected_ratios.items():
                    rval = recorded_ratios.get(rkey)
                    if (eval_val is None) != (rval is None) or (
                        eval_val is not None and abs(float(eval_val) - float(rval)) > 1e-9
                    ):
                        raise ValueError(
                            f'{trials_path}: round {number} case {item["task"]!r} ratio {rkey} '
                            f'({rval}) disagrees with reward ({eval_val})'
                        )

        status = Counter(str(item.get('status') or 'failed') for item in round_trials)
        evaluated = sum(item.get('reward') is not None for item in round_trials)
        costs = [
            float(item['usage']['cost_usd'])
            for item in round_trials
            if isinstance(item.get('usage'), Mapping) and item['usage'].get('cost_usd') is not None
        ]
        job_name = next(
            (str(item['job']) for item in round_trials if item.get('job')),
            f'{summary_path.parent.name}-round-{number}',
        )
        rounds_list.append(
            dict(
                round=number,
                job=job_name,
                expected=len(expected_cases),
                missing=len(expected_cases) - len(round_trials),
                evaluated=evaluated,
                failed=len(round_trials) - status['complete'] - status['completed_empty'] - status['incomplete'],
                incomplete=status['incomplete'],
                completed_empty=status['completed_empty'],
                omitted_findings=sum(int(item.get('omitted_findings') or 0) for item in round_trials),
                elapsed_seconds=sum(float(item.get('elapsed_seconds') or 0.0) for item in round_trials),
                cost_usd=sum(costs) if costs else None,
                cost_trials=len(costs),
                n_input_tokens=sum(_trial_token_count(item, 'n_input_tokens', 'input_tokens', 'prompt_tokens') for item in round_trials),
                n_cache_tokens=sum(_trial_token_count(item, 'n_cache_tokens', 'cache_tokens', 'cached_tokens') for item in round_trials),
                n_output_tokens=sum(_trial_token_count(item, 'n_output_tokens', 'output_tokens', 'completion_tokens') for item in round_trials),
                **bench.pool([item.get('reward') for item in round_trials]),
            )
        )
        for item in round_trials:
            if item.get('reward') is not None:
                cases_map[str(item['task'])][number - 1] = bench.counts(item['reward'])

    recomputed: dict[str, Any] = {
        key: summary_data[key]
        for key in ('request', 'catalog', 'jobs', 'catalog_identity')
        if key in summary_data
    }
    recomputed.update(
        side=next(iter(sides), None),
        rounds=rounds_list,
        scores={key: shared.spread([entry[key] for entry in rounds_list]) for key in bench.metrics},
        cases=cases_map,
    )
    return recomputed


def outcome(
    job: str,
    catalog: Path,
    benchmark: str = 'reviewbench',
    jobs_dir: Path | None = None,
    *,
    max_unscored_fraction: float = 0.2,
    facade: Any = None,
) -> str:
    """finished, failed (too many trials unscored) or abandoned (the job never finished)."""
    from loop.rounds import finished

    resolved_jobs = jobs_dir or _facade_attr(facade, 'JOBS', Path('jobs'))
    if not finished(job, resolved_jobs):
        return 'abandoned'
    bench = BENCHMARKS[benchmark].report
    entry = bench.read_round(resolved_jobs / job, bench.read_catalog(catalog)[1])
    return 'failed' if entry['expected'] - entry['evaluated'] > max_unscored_fraction * entry['expected'] else 'finished'


def _fails_again(
    bench: SimpleNamespace,
    upstream: Path,
    catalog: Path,
    failed: dict[str, Any],
    build_file: Path | None,
    split: str,
) -> bool:
    retry = Path(tempfile.mkdtemp(prefix='.retry-', dir=catalog.parent))
    try:
        try:
            bench.generate(upstream, retry / 'catalog', sorted(failed), build_file, split)
        except Exception:
            pass
        try:
            again = {
                case['task_name']: case.get('error')
                for case in json.loads((retry / 'catalog/catalog.json').read_text()).get('cases', [])
                if case.get('status') == 'error'
            }
        except (OSError, ValueError):
            return False
        return again == failed
    finally:
        shutil.rmtree(retry, ignore_errors=True)


def _generate(
    bench: SimpleNamespace,
    upstream: Path,
    catalog: Path,
    request: dict[str, Any],
    split: str,
    *,
    build_file: Path | None = None,
) -> None:
    existed = catalog.exists()
    resolved_build = build_file
    if resolved_build is None and request.get('build') not in ('pinned', 'oracle', None):
        resolved_build = Path(request['build'])
    if bench is BENCHMARKS['aacr']:
        build.built_wheels(resolved_build)
    try:
        bench.generate(upstream, catalog, request['cases'], resolved_build, split)
    except Exception as error:
        if existed:
            raise
        try:
            listing = json.loads((catalog / 'catalog.json').read_text())
        except (OSError, ValueError):
            listing = {}
        failed = {
            case['task_name']: case.get('error')
            for case in listing.get('cases', [])
            if case.get('status') == 'error'
        }
        if (
            split != 'dev'
            and failed
            and len(listing['cases']) == listing.get('selected_records')
            and len(failed) < len(listing['cases'])
            and _fails_again(bench, upstream, catalog, failed, resolved_build, split)
        ):
            return
        shutil.rmtree(catalog, ignore_errors=True)
        if failed:
            raise ValueError(
                f'These cases failed to convert: {failed}. Drop them from the case list and run '
                'again; the partial catalog was removed'
            ) from error
        raise


def legacy_run(
    build_arg: str,
    cases_file: Path,
    rounds_count: int,
    name: str,
    *,
    loaded: settings_mod.Settings,
    benchmark: str = 'reviewbench',
    limit: int | None = None,
    concurrency: int | None = None,
    upstream: Path | None = None,
    facade: Any = None,
) -> dict[str, Any]:
    from loop.rounds import NAME

    artifacts = _facade_attr(facade, 'ARTIFACTS', Path('artifacts/loop'))
    jobs_dir = _facade_attr(facade, 'JOBS', Path('jobs'))
    if not NAME.fullmatch(name):
        raise ValueError(f'A name is a plain folder name under {artifacts}/: {name!r}')
    if limit is not None and limit < 1:
        raise ValueError('Rounds, --limit-cases and --concurrency must be positive')
    return legacy_score(
        build_arg,
        sets.read(cases_file)[:limit],
        rounds_count,
        artifacts / name,
        name,
        benchmark=benchmark,
        split='dev',
        jobs_dir=jobs_dir,
        loaded=loaded,
        concurrency=concurrency,
        upstream=upstream,
        facade=facade,
    )


def legacy_score(
    build_arg: str,
    cases: list[str] | None,
    rounds_count: int,
    folder: Path,
    name: str,
    *,
    benchmark: str,
    split: str,
    jobs_dir: Path,
    loaded: settings_mod.Settings,
    concurrency: int | None = None,
    upstream: Path | None = None,
    facade: Any = None,
) -> dict[str, Any]:
    import fcntl

    if benchmark not in BENCHMARKS:
        raise ValueError(f'Unknown benchmark {benchmark!r}; choose one of {sorted(BENCHMARKS)}')
    bench = BENCHMARKS[benchmark]
    if rounds_count < 1 or (concurrency is not None and concurrency < 1):
        raise ValueError('Rounds, --limit-cases and --concurrency must be positive')
    check_logins_fn = _facade_attr(facade, 'check_logins', check_logins)
    check_logins_fn(loaded['reviewer'], oracle=build_arg == 'oracle')
    concurrency = concurrency or loaded['concurrency']
    path, catalog = folder / 'summary.json', folder / 'catalog'
    if build_arg == 'oracle' and (benchmark != 'reviewbench' or split != 'dev'):
        raise ValueError('The oracle scores ReviewBench dev cases only')
    build_arg = build_arg if build_arg in ('pinned', 'oracle') else str(Path(build_arg).resolve())
    request: dict[str, Any] = dict(build=build_arg, cases=cases)
    if benchmark != 'reviewbench':
        request['benchmark'] = benchmark
    if split != 'dev':
        request['split'] = split
    folder.mkdir(parents=True, exist_ok=True)
    with open(folder / 'lock', 'w') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError(f'Another loop.rounds is scoring {name}') from None
        return _legacy_rounds(
            benchmark,
            request,
            rounds_count,
            name,
            path,
            catalog,
            concurrency,
            upstream or bench.upstream,
            split,
            jobs_dir,
            loaded,
            facade=facade,
        )


def _legacy_rounds(
    benchmark: str,
    request: dict[str, Any],
    rounds_count: int,
    name: str,
    path: Path,
    catalog: Path,
    concurrency: int,
    upstream: Path,
    split: str,
    jobs_dir: Path,
    loaded: settings_mod.Settings,
    *,
    facade: Any = None,
) -> dict[str, Any]:
    from loop.rounds import _write, unscored_fraction

    bench = BENCHMARKS[benchmark]
    generate_fn = _facade_attr(facade, '_generate', _generate)
    summarise_fn = _facade_attr(facade, 'summarise', summarise)
    outcome_fn = _facade_attr(facade, 'outcome', outcome)
    subproc = _facade_attr(facade, 'subprocess', subprocess)
    oracle_cfg = _facade_attr(facade, 'ORACLE_CONFIG', Path('experiments/reviewbench-oracle.yaml'))
    harbor_bin = _facade_attr(facade, 'HARBOR', HARBOR)
    max_unscored = unscored_fraction(loaded)

    def _call_outcome(job: str) -> str:
        if outcome_fn is outcome:
            return str(outcome(job, catalog, benchmark, jobs_dir, max_unscored_fraction=max_unscored, facade=facade))
        return str(outcome_fn(job, catalog, benchmark, jobs_dir))

    def save() -> None:
        _write(path, state)
        done = [entry['job'] for entry in state['jobs'] if entry['state'] == 'finished']
        if done:
            state.update(summarise_fn(catalog, done, benchmark, jobs_dir, oracle=request['build'] == 'oracle'))
            _write(path, state)

    state: dict[str, Any]
    if path.exists():
        state = dict(json.loads(path.read_text()))
        if state['request'] != request:
            raise ValueError(f'{name} already scored {state["request"]}; choose a new name')
        made = slots.recorded_slot(json.loads((catalog / 'catalog.json').read_text()), 'reviewer')
        if request['build'] != 'oracle' and made != loaded['reviewer']:
            raise ValueError(
                f'{name} was scored under the reviewer slot {made}, not the configured one; choose a new name'
            )
    else:
        generate_fn(bench, upstream, catalog, request, split)
        state = dict(request=request, catalog=str(catalog), jobs=[])
    for entry in state['jobs']:
        if entry['state'] == 'started':
            entry['state'] = _call_outcome(entry['job'])
    save()
    for number in range(1, rounds_count + 1):
        if any(entry['round'] == number and entry['state'] == 'finished' for entry in state['jobs']):
            continue
        attempt = 1 + sum(entry['round'] == number for entry in state['jobs'])
        job = f'{name}-round-{number}-attempt-{attempt}'
        if (jobs_dir / job).exists():
            raise FileExistsError(f'Refusing to reopen Harbor job {jobs_dir / job}; choose a new name')
        entry = dict(round=number, job=job, state='started')
        state['jobs'].append(entry)
        save()
        config = oracle_cfg if request['build'] == 'oracle' else bench.config
        subproc.run(
            [
                str(harbor_bin),
                'run',
                '-c',
                str(config),
                '-p',
                str(catalog),
                '-o',
                str(jobs_dir),
                '-k',
                '1',
                '-r',
                str(loaded['trial_retries']),
                '-n',
                str(concurrency),
                '--job-name',
                job,
            ],
            check=False,
        )
        entry['state'] = _call_outcome(job)
        save()
        if entry['state'] != 'finished':
            raise RuntimeError(
                f'Round {number} {entry["state"]} ({job}); fix the cause and run the command again for a fresh job'
            )
    return state
