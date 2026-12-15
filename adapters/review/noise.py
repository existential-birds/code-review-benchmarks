"""Review adapter noise derivation and ``loop/noise.json`` -> ``loop.noise-record.v1`` converter (#779).

Derives review's noise record from reviewer baseline rounds and judge-only oracle
rounds on the climb set, and converts legacy ``loop/noise.json`` records into the
canonical ``loop.noise-record.v1`` schema without changing any floating-point value.

    .venv/bin/python -m adapters.review.noise --convert loop/noise.json --output adapters/review/noise.json
    .venv/bin/python -m adapters.review.noise --reviewer <summary.json> --oracle <summary.json> [--output <path>]
"""
from __future__ import annotations

import argparse
from collections.abc import Mapping
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import statistics
from typing import Any

from adapters.review import slots as review_slots
from benchmarks.reviewbench.metric import compute
from loop import contract, noise as loop_noise, sets, settings

METRICS = (
    'grounded_precision',
    'grounded_recall',
    'grounded_f1',
    'augmented_precision',
    'augmented_recall',
    'augmented_f1',
)
GUARDS = ('wrong_per_case', 'unfinished')
IDENTITY = ('reviewbench_revision', 'split', 'judge')
CANARY_COUNTS = ('matched_count', 'matched_tp_count', 'unmatched_tp_count', 'golden_covered_count')

chi2_lower = loop_noise.chi2_lower
spread = loop_noise.spread


def pooled(summary: Mapping[str, Any], cases: list[str]) -> list[dict[str, Any]]:
    """Each round's pooled ratios over ``cases`` only, from the per-case counts."""
    rounds_out: list[dict[str, Any]] = []
    for number in range(len(summary['rounds'])):
        rewards = [
            None
            if summary['cases'][case][number] is None
            else {'rb_schema': 1, **{f'overall.{key}': value for key, value in summary['cases'][case][number].items()}}
            for case in cases
        ]
        result = compute(rewards)
        scored = int(result['scored_trials'])
        rounds_out.append(
            {key: result.get(key) for key in METRICS}
            | dict(
                scored=scored,
                wrong_per_case=result['unmatched_fp_count'] / scored if scored else None,
                unfinished=len(cases) - scored,
            )
        )
    return rounds_out


def count_floor(rounds_list: list[dict[str, Any]], key: str) -> float:
    """The smallest SD a guard's count may take: Poisson's, of at least one event per round."""
    if key == 'unfinished':
        return math.sqrt(max(statistics.fmean(entry['unfinished'] for entry in rounds_list), 1))
    if key == 'wrong_per_case':
        scored = [entry for entry in rounds_list if entry.get('wrong_per_case') is not None]
        if not scored:
            return 0.0
        cases = statistics.fmean(entry['scored'] for entry in scored)
        return math.sqrt(max(statistics.fmean(entry['wrong_per_case'] for entry in scored) * cases, 1)) / cases
    return 0.0


def block(rounds_list: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        key: spread([entry[key] for entry in rounds_list if entry.get(key) is not None])
        for key in (*METRICS, *GUARDS)
        if any(key in entry for entry in rounds_list)
    }


def comparable(reviewer: Mapping[str, Any], oracle: Mapping[str, Any]) -> None:
    """Refuse an oracle summary from another catalog, judge or set of cases than the reviewer's."""
    for key in IDENTITY:
        if reviewer['catalog_identity'].get(key) != oracle['catalog_identity'].get(key):
            raise ValueError(
                f'The reviewer and oracle summaries differ in {key}: '
                f'{reviewer["catalog_identity"].get(key)!r} and {oracle["catalog_identity"].get(key)!r}'
            )
    if set(reviewer['cases']) != set(oracle['cases']):
        raise ValueError('The reviewer and oracle summaries scored different review cases')


def derive(reviewer: Mapping[str, Any], oracle: Mapping[str, Any], loaded: settings.Settings) -> dict[str, Any]:
    """Derive review's legacy noise structure from reviewer and judge-only oracle round summaries."""
    comparable(reviewer, oracle)
    climb = sets.order(reviewer['cases'])
    matched = [case for case in climb if all(counts is not None for counts in reviewer['cases'][case])]
    rounds_list = [
        {
            key: entry[key]
            for key in (
                *METRICS,
                'unmatched_judged_wrong',
                'incomplete',
                'failed',
                'missing',
                'evaluated',
                'expected',
                'cost_usd',
                'elapsed_seconds',
            )
        }
        | dict(
            scored=entry['evaluated'],
            wrong_per_case=entry['unmatched_judged_wrong'] / entry['evaluated'] if entry['evaluated'] else None,
            unfinished=entry['failed'] + entry['incomplete'] + entry['missing'],
        )
        for entry in reviewer['rounds']
    ]
    blocks = {
        'all': block(rounds_list),
        'matched': block(pooled(reviewer, matched)),
        'first_25': block(pooled(reviewer, climb[:25])),
    }
    z, target, most = loaded['accept_z'], loaded['target_gain'], loaded['rounds_max']

    def threshold(sd: float, r: int) -> float:
        return z * sd * math.sqrt(2 / r)

    def enough(sd: float) -> int | None:
        return next((r for r in range(1, most + 1) if threshold(sd, r) <= target), None)

    sizes = {'25': blocks['first_25']['grounded_f1']['sd_upper'], '50': blocks['all']['grounded_f1']['sd_upper']}
    size = next((int(name) for name, sd in sizes.items() if enough(sd)), None)
    sigma = sizes[str(size)] if size else sizes['50']
    chosen = enough(sigma) or most
    source_rounds = pooled(reviewer, climb[:25]) if size == 25 else rounds_list
    source = block(source_rounds)

    def margin(key: str) -> float | None:
        sd = source.get(key, {}).get('sd_upper')
        return None if sd is None else threshold(max(sd, count_floor(source_rounds, key)), chosen)

    oracle_cases = oracle['cases']
    moved = sorted(
        case
        for case, counts in oracle_cases.items()
        if len({json.dumps(entry, sort_keys=True) for entry in counts if entry is not None}) > 1
    )
    canary = climb[: loaded['canary_cases']]
    deviations = [
        abs(entry[key] - statistics.fmean(x[key] for x in oracle_cases[case] if x is not None))
        for case in canary
        for entry in oracle_cases[case]
        if entry is not None
        for key in CANARY_COUNTS
    ]
    raw_reviewer = reviewer['catalog_identity'].get('reviewer')
    recorded_reviewer = dict(raw_reviewer) if isinstance(raw_reviewer, Mapping) else None
    return dict(
        build=reviewer['side'],
        catalog=reviewer['catalog_identity'],
        cases=len(climb),
        measured=dict(reviewer=recorded_reviewer, judge=reviewer['catalog_identity']['judge']),
        reviewer=dict(rounds=rounds_list, blocks=blocks),
        judge=dict(
            rounds=[{key: entry[key] for key in (*METRICS, 'evaluated', 'expected')} for entry in oracle['rounds']],
            block=block(oracle['rounds']),
            cases_scored_differently=moved,
        ),
        derived=dict(
            sigma=sigma,
            rounds=chosen,
            climb_set_size=size,
            smallest_detectable_gain=None if size else threshold(sizes['50'], most),
            accept_threshold={str(r): threshold(sigma, r) for r in range(1, most + 1)},
            accept_threshold_by_size={
                name: {str(r): threshold(sd, r) for r in range(1, most + 1)} for name, sd in sizes.items()
            },
            precision_margin=max(margin('grounded_precision'), margin('augmented_precision')),  # type: ignore[type-var]
            wrong_findings_margin=margin('wrong_per_case'),
            incomplete_margin=margin('unfinished'),
        ),
        canary=dict(
            cases=canary,
            counts=list(CANARY_COUNTS),
            judge=oracle['catalog_identity']['judge'],
            reference={
                case: {
                    key: statistics.fmean(x[key] for x in oracle_cases[case] if x is not None)
                    for key in CANARY_COUNTS
                }
                for case in canary
                if any(x is not None for x in oracle_cases[case])
            },
            tolerance=max(1.0, z * max(deviations, default=0.0)),
        ),
    )


def _judge_slot_config(judge_label: str, loaded: settings.Settings) -> dict[str, str]:
    if loaded.judge_slot:
        configured = loaded.slot(loaded.judge_slot)
        if review_slots.judge_name(configured) == judge_label:
            return configured
    provider, _, rest = judge_label.partition('/')
    model, sep, effort = rest.partition('@')
    return review_slots.judge(
        {
            'harness': 'pi',
            'provider': provider,
            'model': model,
            'effort': effort if sep else review_slots.DEFAULT,
        }
    )


def convert_legacy_record(
    legacy: Mapping[str, Any],
    loaded: settings.Settings,
    *,
    measured_at: str | None = None,
) -> dict[str, Any]:
    """Convert legacy ``loop/noise.json`` output into a validated ``loop.noise-record.v1`` dict."""
    catalog = legacy.get('catalog') or {}
    measured = legacy.get('measured') or {}
    derived = legacy['derived']
    cases = list(loaded.splits.climb_cases)
    if isinstance(legacy.get('cases'), int) and len(cases) != legacy['cases']:
        raise ValueError(
            f'Legacy noise record measured {legacy["cases"]} cases, but settings configure {len(cases)} climb_cases'
        )

    rev = catalog.get('reviewbench_revision')
    corpus_version = f'reviewbench-{rev[:7]}' if isinstance(rev, str) and rev else loaded.splits.corpus_version

    reviewer_slot = review_slots.reviewer(measured['reviewer'])
    judge_slot = _judge_slot_config(str(measured['judge']), loaded)
    comparable_slots: dict[str, dict[str, str]] = {'reviewer': reviewer_slot, 'judge': judge_slot}

    all_blocks = ((legacy.get('reviewer') or {}).get('blocks') or {}).get('all') or {}
    spreads: dict[str, dict[str, Any]] = {}
    for key, val in all_blocks.items():
        if isinstance(val, Mapping):
            target_key = 'wrong_findings_per_case' if key == 'wrong_per_case' else str(key)
            spreads[target_key] = {
                'n': int(val['n']),
                'mean': val['mean'],
                'sd': val['sd'],
                'sd_upper': val['sd_upper'],
            }

    noise_key_values = {
        'precision_margin': float(derived['precision_margin']),
        'wrong_findings_margin': float(derived['wrong_findings_margin']),
        'incomplete_margin': float(derived['incomplete_margin']),
    }
    guard_margins: dict[str, float] = {}
    for guard in loaded.guards:
        if guard.margin_kind != 'noise_derived':
            continue
        if guard.noise_key and guard.noise_key in noise_key_values:
            guard_margins[guard.name] = noise_key_values[guard.noise_key]
        elif guard.name in noise_key_values:
            guard_margins[guard.name] = noise_key_values[guard.name]

    canary_block = legacy.get('canary')
    judge_block = legacy.get('judge')
    canary_reference: dict[str, Any] | None = None
    if isinstance(canary_block, Mapping):
        canary_reference = dict(canary_block)
        if isinstance(judge_block, Mapping):
            canary_reference['judge_rounds'] = list(judge_block.get('rounds') or ())
            canary_reference['judge_block'] = dict(judge_block.get('block') or {})
            canary_reference['cases_scored_differently'] = list(judge_block.get('cases_scored_differently') or ())

    timestamp = measured_at or datetime.now(timezone.utc).isoformat(timespec='seconds').replace('+00:00', 'Z')
    record: dict[str, Any] = {
        'schema_version': contract.SCHEMA_VERSIONS['noise_record'],
        'agent': loaded.name,
        'measured_at': timestamp,
        'corpus_version': corpus_version,
        'build_id': str(legacy['build']),
        'cases': cases,
        'cases_sha256': loop_noise.cases_sha256(cases),
        'comparable_slots': comparable_slots,
        'rounds_measured': len((legacy.get('reviewer') or {}).get('rounds') or ()),
        'primary_metric': loaded.primary_metric.name,
        'sigma': float(derived['sigma']),
        'recommended_rounds': int(derived['rounds']),
        'accept_z': float(loaded.splits.accept_z),
        'target_gain': float(loaded.primary_metric.target_gain),
        'accept_thresholds': {str(k): float(v) for k, v in derived['accept_threshold'].items()},
        'guard_margins': guard_margins,
        'spreads': spreads,
        'canary_reference': canary_reference,
    }
    return loop_noise._validate_record_structure(record, 'converted review noise record')


def from_summaries(
    reviewer: Mapping[str, Any],
    oracle: Mapping[str, Any],
    loaded: settings.Settings,
    *,
    measured_at: str | None = None,
) -> dict[str, Any]:
    """Derive review noise from reviewer + oracle summaries and return ``loop.noise-record.v1``."""
    return convert_legacy_record(derive(reviewer, oracle, loaded), loaded, measured_at=measured_at)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument('--convert', type=Path, help='Existing legacy loop/noise.json to convert')
    source.add_argument('--reviewer', type=Path, help='Reviewer round summary JSON')
    parser.add_argument('--oracle', type=Path, help='Oracle round summary JSON (required with --reviewer)')
    parser.add_argument('--agent', type=Path, default=None, help='Path to agent settings TOML')
    parser.add_argument('--output', type=Path, default=None, help='Write converted noise record to this path')
    parser.add_argument('--measured-at', default='2026-11-28T00:00:00Z', help='ISO-8601 UTC timestamp')
    arguments = parser.parse_args(argv)
    if arguments.reviewer is not None and arguments.oracle is None:
        parser.error('--reviewer requires --oracle')
    loaded = settings.load() if arguments.agent is None else settings.load(arguments.agent)
    if arguments.convert is not None:
        legacy = json.loads(arguments.convert.read_text(encoding='utf-8'))
        record = convert_legacy_record(legacy, loaded, measured_at=arguments.measured_at)
    else:
        reviewer_summary = json.loads(arguments.reviewer.read_text(encoding='utf-8'))
        oracle_summary = json.loads(arguments.oracle.read_text(encoding='utf-8'))
        record = from_summaries(reviewer_summary, oracle_summary, loaded, measured_at=arguments.measured_at)
    if arguments.output is not None:
        loop_noise.register_record(record, loaded, output_path=arguments.output)
    print(json.dumps(record, indent=2, allow_nan=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
