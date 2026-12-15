"""Deterministic exact-match scoring and per-round pooling for the toy agent."""
from __future__ import annotations

from collections.abc import Mapping, Sequence
import statistics
from typing import Any

from loop import contract

METRICS: tuple[str, ...] = ('accuracy', 'cost_per_case', 'unfinished', 'output_length')
DIFFERING_IDENTITY_KEYS: tuple[str, ...] = ('build_id',)
PRIMARY_METRIC_LABEL = 'accuracy'


def evaluate_output(
    output: str | None,
    expected: str,
    *,
    scored: bool,
    cost_usd: float | None,
) -> dict[str, float | None]:
    """Compute exact-match ``accuracy``, ``output_length``, ``cost_per_case``, and ``unfinished``."""
    if not scored or output is None:
        return {
            'accuracy': None,
            'cost_per_case': None if cost_usd is None else float(cost_usd),
            'unfinished': 1.0,
            'output_length': None,
        }
    normalized = output.strip()
    exact = 1.0 if normalized == expected else 0.0
    return {
        'accuracy': exact,
        'cost_per_case': float(cost_usd or 0.0),
        'unfinished': 0.0,
        'output_length': float(len(normalized)),
    }


def _round_metrics_from_records(
    round_records: Sequence[contract.TrialRecord],
    *,
    failed: int,
    incomplete: int,
    missing: int,
) -> dict[str, float | None]:
    scored_records = [rec for rec in round_records if rec.scored]
    acc_vals: list[float] = []
    len_vals: list[float] = []
    for rec in scored_records:
        acc_val = rec.metrics.get('accuracy')
        if acc_val is not None:
            acc_vals.append(float(acc_val))
        len_val = rec.metrics.get('output_length')
        if len_val is not None:
            len_vals.append(float(len_val))
    cost_vals = [float(rec.usage.cost_usd) for rec in round_records if rec.usage.cost_usd is not None]
    return {
        'accuracy': statistics.fmean(acc_vals) if acc_vals else None,
        'cost_per_case': statistics.fmean(cost_vals) if cost_vals else None,
        'unfinished': float(failed + incomplete + missing),
        'output_length': statistics.fmean(len_vals) if len_vals else None,
    }


def score_trial_records(
    agent_settings: contract.AgentSettings,
    records: Sequence[contract.TrialRecord],
    split: contract.SplitName,
) -> contract.RoundSummary:
    """Pure offline scoring over persisted ``TrialRecord`` objects into a deterministic ``RoundSummary``."""
    if not records:
        raise ValueError('score_trial_records requires at least one TrialRecord')

    sorted_records = sorted(records, key=lambda rec: (rec.round_number, rec.case_id))
    by_round: dict[int, list[contract.TrialRecord]] = {}
    all_case_ids: set[str] = set()
    for rec in sorted_records:
        by_round.setdefault(rec.round_number, []).append(rec)
        all_case_ids.add(rec.case_id)

    expected_cases: tuple[str, ...]
    if split == 'climb':
        expected_cases = tuple(sorted(set(agent_settings.splits.climb_cases) | all_case_ids))
    elif split == 'check':
        expected_cases = tuple(sorted(set(agent_settings.splits.check_cases) | all_case_ids))
    else:
        expected_cases = tuple(sorted(all_case_ids))

    round_numbers = sorted(by_round)
    round_entries: list[contract.RoundEntry] = []
    case_records_by_round: dict[int, dict[str, contract.TrialRecord]] = {}

    for round_num in round_numbers:
        rs = sorted(by_round[round_num], key=lambda rec: rec.case_id)
        by_case = {rec.case_id: rec for rec in rs}
        case_records_by_round[round_num] = by_case

        expected = len(expected_cases)
        missing = sum(1 for cid in expected_cases if cid not in by_case)
        evaluated = sum(1 for rec in rs if rec.scored)
        failed = sum(1 for rec in rs if rec.status in ('failed', 'errored'))
        incomplete = sum(1 for rec in rs if rec.status in ('incomplete', 'cancelled'))
        completed_empty = sum(1 for rec in rs if rec.status == 'completed_empty')
        elapsed_seconds = sum(float(rec.usage.seconds or 0.0) for rec in rs)
        cost_list = [float(rec.usage.cost_usd) for rec in rs if rec.usage.cost_usd is not None]
        cost_usd: float | None = sum(cost_list) if cost_list else None
        cost_trials = len(cost_list)
        tokens = contract.TokenUsage(
            input_tokens=sum(int(rec.usage.tokens.input_tokens) for rec in rs),
            cache_tokens=sum(int(rec.usage.tokens.cache_tokens) for rec in rs),
            output_tokens=sum(int(rec.usage.tokens.output_tokens) for rec in rs),
            total_tokens=sum(int(rec.usage.tokens.total_tokens) for rec in rs),
        )
        metrics = _round_metrics_from_records(
            rs,
            failed=failed,
            incomplete=incomplete,
            missing=missing,
        )
        job_id = f'{rs[0].run_id}-round-{round_num}'
        round_entries.append(
            contract.RoundEntry(
                round_number=round_num,
                job_id=job_id,
                expected=expected,
                missing=missing,
                evaluated=evaluated,
                failed=failed,
                incomplete=incomplete,
                completed_empty=completed_empty,
                elapsed_seconds=elapsed_seconds,
                cost_usd=cost_usd,
                cost_trials=cost_trials,
                tokens=tokens,
                metrics=metrics,
            )
        )

    cases_map: dict[str, tuple[Mapping[str, Any] | None, ...]] = {}
    for cid in expected_cases:
        per_round_items: list[Mapping[str, Any] | None] = []
        for round_num in round_numbers:
            maybe_rec = case_records_by_round[round_num].get(cid)
            if maybe_rec is None or not maybe_rec.scored:
                per_round_items.append(None)
            else:
                case_metrics: dict[str, float | None] = {}
                for key in METRICS:
                    if key in maybe_rec.metrics:
                        raw_val = maybe_rec.metrics[key]
                        case_metrics[key] = None if raw_val is None else float(raw_val)
                per_round_items.append(case_metrics)
        cases_map[cid] = tuple(per_round_items)

    scores: dict[str, contract.MetricSpread] = {}
    for metric_name in METRICS:
        vals: list[float] = []
        for entry in round_entries:
            val = entry.metrics.get(metric_name)
            if val is not None:
                vals.append(float(val))
        if not vals:
            scores[metric_name] = contract.MetricSpread(defined_rounds=0, mean=None, stddev=None)
        elif len(vals) == 1:
            scores[metric_name] = contract.MetricSpread(defined_rounds=1, mean=vals[0], stddev=0.0)
        else:
            scores[metric_name] = contract.MetricSpread(
                defined_rounds=len(vals),
                mean=statistics.fmean(vals),
                stddev=statistics.stdev(vals),
            )

    return contract.RoundSummary(
        schema_version=contract.SCHEMA_VERSIONS['round_summary'],
        agent=agent_settings.name,
        split=split,
        build_id=sorted_records[0].build_id,
        comparable_slots=agent_settings.comparable_slots(),
        corpus_version=agent_settings.splits.corpus_version,
        rounds=tuple(round_entries),
        scores=scores,
        cases=cases_map,
    )


def side_rounds(summary: Mapping[str, Any], cases: Sequence[str]) -> list[dict[str, float | None]]:
    """Compute per-round metrics pooled over ``cases`` alone for ``loop.decide``."""
    if not cases:
        raise ValueError('No toy cases to score')
    result: list[dict[str, float | None]] = []
    for round_idx, entry in enumerate(summary['rounds']):
        case_items = [summary['cases'][cid][round_idx] for cid in cases]
        if any(item is None for item in case_items):
            acc = None
            length = None
            cost = None
        else:
            acc_vals = [float(item['accuracy']) for item in case_items if item is not None and item.get('accuracy') is not None]
            len_vals = [float(item['output_length']) for item in case_items if item is not None and item.get('output_length') is not None]
            cost_vals = [float(item['cost_per_case']) for item in case_items if item is not None and item.get('cost_per_case') is not None]
            acc = statistics.fmean(acc_vals) if len(acc_vals) == len(cases) else None
            length = statistics.fmean(len_vals) if len(len_vals) == len(cases) else None
            if len(cost_vals) == len(cases):
                cost = statistics.fmean(cost_vals)
            elif entry.get('cost_usd') is not None and entry.get('cost_trials'):
                cost = float(entry['cost_usd']) / int(entry['cost_trials'])
            else:
                cost = None
        unfinished = float(int(entry.get('failed', 0)) + int(entry.get('incomplete', 0)) + int(entry.get('missing', 0)))
        result.append(
            {
                'accuracy': acc,
                'cost_per_case': cost,
                'unfinished': unfinished,
                'output_length': length,
            }
        )
    return result
