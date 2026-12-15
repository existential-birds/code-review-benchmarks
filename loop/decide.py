"""Decide whether a candidate build beats the baseline, from their round summaries (#44, #769).

    .venv/bin/python -m loop.decide --baseline <summary.json> --candidate <summary.json> --stage climb|check

prints JSON: ``verdict`` (accept, reject, continue or invalid), ``reasons`` and every
number used, and exits 0; it exits 2 with an ``error`` when the two can't be compared.
Limits, primary metric, direction, and guards come from the agent's settings.

Like is compared with like. Only the cases every round of both sides scored count, and
each side's scores are produced over those cases alone by the agent's scorer. A build
can't raise its score by failing on hard cases: too few matched cases is ``invalid``.
Two summaries of another corpus/revision, split, comparable slots, or cases are refused,
with only adapter-named build identity keys allowed to differ between baseline and
candidate. Held-out summaries are refused: held-out rounds belong to ``loop.confirm``
alone.

The primary metric gain is oriented by ``primary_metric.direction`` (``candidate - baseline``
for ``maximize``, ``baseline - candidate`` for ``minimize``). On the ``climb`` stage the
gain must exceed ``accept_threshold(planned)``; on the ``check`` stage it must exceed ``0``.
Each declared guard is evaluated on the final round according to its ``direction`` and
``margin_kind`` (``noise_derived``, ``ratio``, or ``absolute``).

With fewer candidate rounds than the planned ``rounds``, it never accepts. Each
remaining round is assumed to come out as well as noise plausibly allows: the gain so
far plus ``accept_z`` standard deviations of a one-round difference, ``sigma * sqrt(2)``.
If the final mean would still miss what acceptance needs, it rejects now; otherwise
it continues. ``futility_stop = false`` always continues.

``matched_cases``, ``side_rounds`` and ``means`` are the comparison arithmetic that
confirmation (#54) reuses. ``self_check`` decides a build against itself.
"""
from __future__ import annotations

import argparse
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
import dataclasses
import importlib
from itertools import combinations
import json
import math
from pathlib import Path
import statistics
import sys
from typing import Any

from loop import contract, settings, slots

STAGES = ('climb', 'check')
DEFAULT_UNDEFINED_CANDIDATE_REASON = 'The candidate left undefined in some round where the baseline defined: {metrics}'

Scorer = Callable[[Mapping[str, Any], Sequence[str]], list[dict[str, float | None]]]


def _normalize_summary(summary: Mapping[str, Any] | contract.RoundSummary) -> Mapping[str, Any]:
    if isinstance(summary, Mapping):
        return summary
    return dataclasses.asdict(summary)


def _infer_agent(baseline: Mapping[str, Any], candidate: Mapping[str, Any] | None = None) -> str | None:
    for summary in (baseline, candidate):
        if summary is None:
            continue
        agent = summary.get('agent')
        if isinstance(agent, str) and agent:
            return agent
    for summary in (baseline, candidate):
        if summary is not None and 'catalog_identity' in summary:
            # Legacy summaries predate the explicit ``agent`` envelope field.
            return 'review'
    return None


def _load_adapter_metrics(agent: str | None) -> Any | None:
    if not agent:
        return None
    module_slug = agent.replace('-', '_')
    if not module_slug.isidentifier():
        return None
    module_name = f'adapters.{module_slug}.metrics'
    try:
        return importlib.import_module(module_name)
    except ModuleNotFoundError as error:
        if error.name in ('adapters', f'adapters.{module_slug}', module_name):
            return None
        raise


def _identity(summary: Mapping[str, Any]) -> dict[str, Any]:
    """A summary's comparability identity."""
    if 'catalog_identity' in summary:
        return dict(summary['catalog_identity'])
    identity: dict[str, Any] = {}
    for key in ('agent', 'split', 'corpus_version', 'build_id'):
        if key in summary:
            identity[key] = summary[key]
    comparable = summary.get('comparable_slots')
    if isinstance(comparable, Mapping):
        for role, config in comparable.items():
            identity[str(role)] = dict(config) if isinstance(config, Mapping) else config
    return identity


def _default_differing_keys(
    baseline: Mapping[str, Any],
    candidate: Mapping[str, Any],
    adapter: Any | None,
) -> frozenset[str]:
    if adapter is not None and hasattr(adapter, 'DIFFERING_IDENTITY_KEYS'):
        return frozenset(adapter.DIFFERING_IDENTITY_KEYS)
    if 'build_id' in baseline or 'build_id' in candidate:
        return frozenset({'build_id'})
    return frozenset()


def matched_cases(
    baseline: Mapping[str, Any] | contract.RoundSummary,
    candidate: Mapping[str, Any] | contract.RoundSummary,
    *,
    allow_differing: Iterable[str] | None = None,
) -> list[str]:
    """The cases every round of both sides scored, once the two are known comparable.

    Comparable means every part of the summary identity matches except the keys named by
    ``allow_differing`` (or by the adapter's ``DIFFERING_IDENTITY_KEYS`` / ``build_id``).
    """
    base = _normalize_summary(baseline)
    cand = _normalize_summary(candidate)
    if allow_differing is None:
        adapter = _load_adapter_metrics(_infer_agent(base, cand))
        ignored = _default_differing_keys(base, cand, adapter)
    else:
        ignored = frozenset(allow_differing)
    identities = _identity(base), _identity(cand)
    for key in sorted((identities[0].keys() | identities[1].keys()) - ignored):
        if identities[0].get(key) != identities[1].get(key):
            raise ValueError(
                f'Refusing to compare summaries of different {key}: '
                f'{identities[0].get(key)!r} and {identities[1].get(key)!r}'
            )
    if set(base['cases']) != set(cand['cases']):
        raise ValueError('Refusing to compare summaries over different review cases')
    for summary in (base, cand):
        if not summary.get('rounds') or any(
            len(counts) != len(summary['rounds']) for counts in summary['cases'].values()
        ):
            raise ValueError('Each summary needs at least one round, and every case counted in each')
    return sorted(
        case
        for case in base['cases']
        if all(counts is not None for side in (base, cand) for counts in side['cases'][case])
    )


def side_rounds(
    summary: Mapping[str, Any] | contract.RoundSummary,
    cases: Sequence[str],
    *,
    scorer: Scorer | None = None,
) -> list[dict[str, float | None]]:
    """Each round's per-round metrics over ``cases`` alone, computed by ``scorer`` or the summary."""
    normalized = _normalize_summary(summary)
    if not cases:
        raise ValueError('No cases to score')
    if scorer is not None:
        return scorer(normalized, cases)
    adapter = _load_adapter_metrics(_infer_agent(normalized))
    if adapter is not None and hasattr(adapter, 'side_rounds'):
        scored: list[dict[str, float | None]] = adapter.side_rounds(normalized, cases)
        return scored
    rounds = normalized.get('rounds', ())
    if rounds and all(isinstance(entry, Mapping) and isinstance(entry.get('metrics'), Mapping) for entry in rounds):
        if set(cases) != set(normalized['cases']) or len(cases) != len(normalized['cases']):
            raise ValueError('Re-scoring a matched subset of cases requires a scorer')
        return [
            {str(key): None if value is None else float(value) for key, value in entry['metrics'].items()}
            for entry in rounds
        ]
    raise ValueError('A scorer is required to compute per-round metrics')


def means(rounds: Sequence[Mapping[str, float | None]]) -> dict[str, float | None]:
    """Each figure's mean over the rounds; None unless every round defines it."""
    return {
        key: None
        if any(entry[key] is None for entry in rounds)
        else statistics.fmean(float(entry[key]) for entry in rounds)  # type: ignore[arg-type]
        for key in rounds[0]
    }


def _summary_split(summary: Mapping[str, Any]) -> str | None:
    if 'catalog_identity' in summary:
        split = summary['catalog_identity'].get('split')
        return str(split) if split is not None else None
    split = summary.get('split')
    return str(split) if split is not None else None


def _recorded_slots(summary: Mapping[str, Any]) -> Mapping[str, object]:
    if 'comparable_slots' in summary and isinstance(summary['comparable_slots'], Mapping):
        return summary['comparable_slots']
    catalog_id = summary['catalog_identity']
    if not isinstance(catalog_id, Mapping):
        raise ValueError(f'Summary catalog_identity must be a mapping, got {catalog_id!r}')
    return catalog_id


def _load_noise_record(limits: settings.Settings) -> Mapping[str, Any] | None:
    raw_path = limits.noise_record_path
    if not raw_path:
        return None
    target = Path(raw_path)
    candidates = [target] if target.is_absolute() else [limits.path.parent / target, target, settings.ROOT / target]
    for path in candidates:
        if path.is_file():
            try:
                loaded = json.loads(path.read_text(encoding='utf-8'))
            except (OSError, ValueError):
                return None
            if isinstance(loaded, Mapping) and loaded.get('schema_version') == contract.SCHEMA_VERSIONS['noise_record']:
                return loaded
            return None
    return None


def _resolve_planned_rounds(limits: settings.Settings, rounds: int | None, noise_record: Mapping[str, Any] | None) -> int:
    if rounds is not None:
        return rounds
    try:
        return int(limits['rounds'])
    except LookupError:
        if noise_record is not None and 'recommended_rounds' in noise_record:
            return int(noise_record['recommended_rounds'])
        raise


def _resolve_sigma(limits: settings.Settings, noise_record: Mapping[str, Any] | None) -> float:
    try:
        return float(limits['sigma'])
    except LookupError:
        if noise_record is not None and 'sigma' in noise_record:
            return float(noise_record['sigma'])
        raise


def _resolve_noise_margin(
    guard: contract.GuardSpec,
    limits: settings.Settings,
    guard_margins: Mapping[str, float] | None,
    noise_record: Mapping[str, Any] | None,
) -> float:
    keys = tuple(key for key in (guard.name, guard.noise_key) if key is not None)
    if guard_margins is not None:
        for key in keys:
            if key in guard_margins:
                return float(guard_margins[key])
    noise_overrides = getattr(limits, '_noise_overrides', {})
    lookup_keys = (guard.noise_key, guard.name) if guard.noise_key else (guard.name,)
    for key in lookup_keys:
        if key is not None and (key in settings.DERIVED or key in noise_overrides):
            return float(limits[key])
    if noise_record is not None:
        margins = noise_record.get('guard_margins')
        if isinstance(margins, Mapping):
            for key in keys:
                if key in margins:
                    return float(margins[key])
    if guard.margin_value is not None:
        return float(guard.margin_value)
    raise LookupError(f'Missing noise-derived margin for guard {guard.name!r}')


def _guard_limit(
    guard: contract.GuardSpec,
    base_value: float,
    limits: settings.Settings,
    guard_margins: Mapping[str, float] | None,
    noise_record: Mapping[str, Any] | None,
) -> float:
    floor = guard.direction == 'maximize'
    if guard.margin_kind == 'noise_derived':
        margin = _resolve_noise_margin(guard, limits, guard_margins, noise_record)
        return base_value - margin if floor else base_value + margin
    if guard.margin_kind == 'ratio':
        if guard.margin_value is None:
            raise ValueError(f'Guard {guard.name!r} with margin_kind="ratio" requires margin_value')
        return base_value * float(guard.margin_value)
    if guard.margin_kind == 'absolute':
        if guard.margin_value is None:
            raise ValueError(f'Guard {guard.name!r} with margin_kind="absolute" requires margin_value')
        return float(guard.margin_value)
    raise ValueError(f'Unsupported guard margin_kind: {guard.margin_kind!r}')


def decide(
    baseline: Mapping[str, Any] | contract.RoundSummary,
    candidate: Mapping[str, Any] | contract.RoundSummary,
    stage: str,
    limits: settings.Settings,
    *,
    rounds: int | None = None,
    scorer: Scorer | None = None,
    differing_identity_keys: Iterable[str] | None = None,
    score_metrics: Sequence[str] | None = None,
    gain_metrics: Sequence[str] | None = None,
    primary_metric_label: str | None = None,
    undefined_candidate_reason: str | None = None,
    guard_margins: Mapping[str, float] | None = None,
) -> dict[str, Any]:
    """The verdict on a candidate's summary against the baseline's, its reasons and every number used.

    ``rounds`` is the planned number of rounds per side, the ``rounds`` setting unless given.
    """
    if stage not in STAGES:
        raise ValueError(f'Stage must be one of {STAGES}, not {stage!r}')
    base_summary = _normalize_summary(baseline)
    cand_summary = _normalize_summary(candidate)
    adapter = _load_adapter_metrics(limits.name) if scorer is None else None
    if differing_identity_keys is None and adapter is not None and hasattr(adapter, 'DIFFERING_IDENTITY_KEYS'):
        differing_identity_keys = adapter.DIFFERING_IDENTITY_KEYS

    noise_record = _load_noise_record(limits)
    planned = _resolve_planned_rounds(limits, rounds, noise_record)
    matched = matched_cases(base_summary, cand_summary, allow_differing=differing_identity_keys)
    split = _summary_split(base_summary)
    if split not in ('dev', 'climb', 'check'):
        raise ValueError('loop.decide compares dev rounds only; held-out rounds belong to loop.confirm')
    if split in ('climb', 'check') and split != stage:
        raise ValueError(f'Refusing to compare {split!r} rounds at stage {stage!r}')
    slots.check_comparable(
        _recorded_slots(base_summary),
        limits.comparable_slots(),
        'The baseline',
        judge_role=limits.judge_slot,
    )
    done = len(cand_summary['rounds'])
    if len(base_summary['rounds']) != planned or done > planned:
        raise ValueError(
            f'The baseline needs {planned} rounds and the candidate at most {planned}, '
            f'not {len(base_summary["rounds"])} and {done}'
        )
    total, least = len(base_summary['cases']), limits.splits.min_matched_fraction
    result: dict[str, Any] = dict(
        stage=stage,
        rounds=dict(planned=planned, baseline=planned, candidate=done),
        matched=dict(
            cases=len(matched),
            of=total,
            fraction=len(matched) / total if total else 0,
            min_fraction=least,
        ),
    )

    def verdict(word: str, *reasons: str) -> dict[str, Any]:
        return dict(verdict=word, reasons=list(reasons), **result)

    if not matched or len(matched) / total < least:
        return verdict(
            'invalid',
            f'Only {len(matched)} of {total} cases were scored in every round of both '
            f'sides, below the {least:g} needed to compare them',
        )

    effective_scorer = scorer
    if effective_scorer is None and adapter is not None and hasattr(adapter, 'side_rounds'):
        effective_scorer = adapter.side_rounds
    sides = dict(
        baseline=side_rounds(base_summary, matched, scorer=effective_scorer),
        candidate=side_rounds(cand_summary, matched, scorer=effective_scorer),
    )
    for name, entries in sides.items():
        result[name] = dict(rounds=entries, mean=means(entries))
    base, cand = result['baseline']['mean'], result['candidate']['mean']

    primary = limits.primary_metric
    primary_name = primary.name
    if primary_metric_label is None and adapter is not None and hasattr(adapter, 'PRIMARY_METRIC_LABEL'):
        primary_metric_label = adapter.PRIMARY_METRIC_LABEL
    label = primary_metric_label or primary_name

    if score_metrics is None and adapter is not None and hasattr(adapter, 'METRICS'):
        score_metrics = adapter.METRICS
    score_keys = tuple(score_metrics) if score_metrics is not None else (primary_name,)

    if undefined_candidate_reason is None and adapter is not None and hasattr(adapter, 'UNDEFINED_CANDIDATE_REASON'):
        undefined_candidate_reason = adapter.UNDEFINED_CANDIDATE_REASON
    reason_template = undefined_candidate_reason or DEFAULT_UNDEFINED_CANDIDATE_REASON

    unmatched = sorted(key for key in score_keys if base.get(key) is not None and cand.get(key) is None)
    if unmatched:
        return verdict('reject', reason_template.format(metrics=', '.join(unmatched)))

    required_keys = set(base) | set(cand) | {primary_name} | {guard.metric for guard in limits.guards}
    undefined = sorted(key for key in required_keys if base.get(key) is None or cand.get(key) is None)
    if undefined:
        return verdict('invalid', f'Undefined in some round on the matched cases: {", ".join(undefined)}')

    if gain_metrics is None and adapter is not None and hasattr(adapter, 'METRICS'):
        gain_metrics = adapter.METRICS
    gain_keys = tuple(gain_metrics) if gain_metrics is not None else (primary_name,)
    guard_directions = {guard.metric: guard.direction for guard in limits.guards}

    def _oriented_gain(key: str) -> float:
        base_val = float(base[key])
        cand_val = float(cand[key])
        direction = primary.direction if key == primary_name else guard_directions.get(key, 'maximize')
        return cand_val - base_val if direction == 'maximize' else base_val - cand_val

    result['gain'] = {key: _oriented_gain(key) for key in gain_keys}
    gain = result['gain'][primary_name]
    sigma = _resolve_sigma(limits, noise_record)
    accept_z = limits.splits.accept_z
    needed = accept_z * sigma * math.sqrt(2 / planned) if stage == 'climb' else 0.0
    result.update(needed_gain=needed, sigma=sigma, accept_z=accept_z)

    if done < planned:
        if not limits.splits.futility_stop:
            return verdict('continue', f'{done} of {planned} candidate rounds scored')
        one_round = sigma * math.sqrt(2)
        best = gain + (planned - done) / planned * accept_z * one_round
        result['early_stop'] = dict(one_round_sd=one_round, best_final_gain=best)
        if best <= needed:
            return verdict(
                'reject',
                f'After {done} of {planned} rounds the {label} gain is {gain:.4g}; even at '
                f'its best plausible the final gain {best:.4g} would not exceed {needed:.4g}',
            )
        return verdict(
            'continue',
            f'After {done} of {planned} rounds the final gain could still reach '
            f'{best:.4g}, above {needed:.4g}',
        )

    result['guards'], reasons = {}, []
    if gain <= needed:
        reasons.append(f'The {label} gain {gain:.4g} does not exceed {needed:.4g}')
    for guard in limits.guards:
        base_val = float(base[guard.metric])
        cand_val = float(cand[guard.metric])
        limit = _guard_limit(guard, base_val, limits, guard_margins, noise_record)
        floor = guard.direction == 'maximize'
        passed = cand_val >= limit if floor else cand_val <= limit
        result['guards'][guard.name] = dict(baseline=base_val, candidate=cand_val, limit=limit, passed=passed)
        if not passed:
            reasons.append(
                f'{guard.name} {cand_val:.4g} is {"below" if floor else "above"} its limit {limit:.4g} '
                f'(baseline {base_val:.4g})'
            )
    if reasons:
        return verdict('reject', *reasons)
    return verdict('accept', f'The {label} gain {gain:.4g} exceeds {needed:.4g} and every guard passed')


def _pick(summary: Mapping[str, Any], numbers: tuple[int, ...]) -> dict[str, Any]:
    return {
        **summary,
        'rounds': [summary['rounds'][number] for number in numbers],
        'cases': {case: [counts[number] for number in numbers] for case, counts in summary['cases'].items()},
    }


def self_check(
    summary: Mapping[str, Any] | contract.RoundSummary,
    limits: settings.Settings,
    *,
    scorer: Scorer | None = None,
    differing_identity_keys: Iterable[str] | None = None,
    score_metrics: Sequence[str] | None = None,
    gain_metrics: Sequence[str] | None = None,
    primary_metric_label: str | None = None,
    undefined_candidate_reason: str | None = None,
    guard_margins: Mapping[str, float] | None = None,
) -> dict[str, Any]:
    """Decide one build against itself at the climb stage, in every ordered split of its
    rounds into two groups of half of them, and count how often it "beats" itself."""
    normalized = _normalize_summary(summary)
    count = len(normalized['rounds'])
    size = count // 2
    if not size:
        raise ValueError('A self-check needs at least two rounds')
    verdicts: Counter[str] = Counter()
    on_gain = 0
    primary_name = limits.primary_metric.name
    for first in combinations(range(count), size):
        rest = tuple(number for number in range(count) if number not in first)
        for second in combinations(rest, size):
            result = decide(
                _pick(normalized, first),
                _pick(normalized, second),
                'climb',
                limits,
                rounds=size,
                scorer=scorer,
                differing_identity_keys=differing_identity_keys,
                score_metrics=score_metrics,
                gain_metrics=gain_metrics,
                primary_metric_label=primary_metric_label,
                undefined_candidate_reason=undefined_candidate_reason,
                guard_margins=guard_margins,
            )
            verdicts[result['verdict']] += 1
            # The guards' margins are set for the planned rounds, tighter than these groups need,
            # so also count the splits whose gain alone would pass.
            on_gain += 'gain' in result and result['gain'][primary_name] > result['needed_gain']
    return dict(
        group_rounds=size,
        decisions=verdicts.total(),
        verdicts=dict(verdicts),
        beats_itself=verdicts['accept'],
        beats_itself_on_gain=on_gain,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--baseline', required=True, type=Path, help="The baseline's summary.json from loop.rounds")
    parser.add_argument('--candidate', required=True, type=Path, help="The candidate's summary.json from loop.rounds")
    parser.add_argument('--stage', required=True, choices=STAGES)
    parser.add_argument('--agent', type=Path, default=None, help='Path to agent settings TOML')
    arguments = parser.parse_args(argv)
    try:
        loaded = settings.load() if arguments.agent is None else settings.load(arguments.agent)
        result = decide(
            json.loads(arguments.baseline.read_text()),
            json.loads(arguments.candidate.read_text()),
            arguments.stage,
            loaded,
        )
    except (OSError, LookupError, ValueError) as error:
        # Not a verdict on the change: the two summaries couldn't be compared, or a setting is unset.
        print(json.dumps(dict(error=str(error)), indent=2))
        return 2
    print(json.dumps(result, indent=2, allow_nan=False))
    return 0


if __name__ == '__main__':
    sys.exit(main())
