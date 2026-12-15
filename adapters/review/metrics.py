"""Review-specific pooled per-round metric scoring for ``loop.decide`` (#769).

Computes per-round ReviewBench metrics (precision, recall, F1) and operational
counts (findings per case, wrong findings per case, unfinished reviews, cost and
seconds per case) over matched cases alone.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from benchmarks.reviewbench.metric import compute

METRICS: tuple[str, ...] = (
    'grounded_precision',
    'grounded_recall',
    'grounded_f1',
    'augmented_precision',
    'augmented_recall',
    'augmented_f1',
)

# Catalog/summary identity keys allowed to differ between baseline and candidate builds.
DIFFERING_IDENTITY_KEYS: tuple[str, ...] = ('daydream', 'build_id')

# Display label and candidate-undefined reason template preserving review's exact reason texts.
PRIMARY_METRIC_LABEL = 'grounded F1'
UNDEFINED_CANDIDATE_REASON = 'The candidate matched no findings in some round, leaving undefined: {metrics}'


def _per(total: float | None, count: int) -> float | None:
    return total / count if total is not None and count else None


def side_rounds(summary: Mapping[str, Any], cases: Sequence[str]) -> list[dict[str, float | None]]:
    """Each round's scores pooled over ``cases`` alone, with its findings, failures, cost and time per case."""
    if not cases:
        raise ValueError('No review cases to pool')
    result: list[dict[str, float | None]] = []
    for number, entry in enumerate(summary['rounds']):
        rewards: list[dict[str, Any] | None] = [
            {
                'rb_schema': 1,
                **{
                    key if key.startswith('overall.') else f'overall.{key}': value
                    for key, value in summary['cases'][case][number].items()
                },
            }
            for case in cases
        ]
        pooled = compute(rewards)
        result.append(
            dict(
                **{key: pooled.get(key) for key in METRICS},
                findings_per_case=pooled['candidate_count'] / len(cases),
                wrong_findings_per_case=pooled['unmatched_fp_count'] / len(cases),
                # Over the whole round, since a review that failed has left the matched cases.
                # Every review that didn't finish: failed, incomplete or missing from the job.
                unfinished=entry['failed'] + entry['incomplete'] + entry['missing'],
                # The summary keeps cost and time as round totals only, so per case is the total
                # over the trials it covers: cost_usd over cost_trials, the trials that reported a
                # cost, and elapsed_seconds, summed over every trial in the job, over those trials.
                cost_per_case=_per(entry['cost_usd'], entry['cost_trials']),
                seconds_per_case=_per(entry['elapsed_seconds'], entry['expected'] - entry['missing']),
            )
        )
    return result
