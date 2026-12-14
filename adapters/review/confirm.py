"""Code-review held-out confirmation rule and two-benchmark comparison (#774).

Scores ReviewBench's ``test`` split and AACR's ``holdout`` split over
``holdout_rounds`` rounds, pools each round on matched cases with each
benchmark's metric, computes ``accept_z`` margins from the rounds' own sample
standard deviations, and applies ``rule()`` to return one word: ``confirmed``,
``not-confirmed``, or ``regressed``.
"""
from __future__ import annotations

from collections.abc import Mapping
import json
import math
from pathlib import Path
import re
import statistics
import tempfile
from typing import Any

from adapters.review import rounds as review_rounds
from benchmarks.aacr import convert as aacr_convert
from benchmarks.daydream import build
from benchmarks.reviewbench import convert
from loop import confirm as loop_confirm, decide, rounds, settings

RULE = 'no-worse-and-reviewbench-test-gain'
# Each benchmark's held-out split, as its converter names it.
HELD_OUT = {'reviewbench': 'test', 'aacr': 'holdout'}
# What the rule reads on each benchmark: the score that must not regress, then the guard.
READS = {
    'reviewbench': ('grounded_f1', 'augmented_precision'),
    'aacr': ('balanced_score', 'file_semantic_match_rate'),
}
# ReviewBench's test set was scored once before the loop existed.
FIRST_USES = {'reviewbench-test': 1, 'aacr-holdout': 0}
HELD_OUT_SETS = (
    loop_confirm.HeldOutSet('reviewbench-test', first_uses=1),
    loop_confirm.HeldOutSet('aacr-holdout', first_uses=0),
)
COMMIT = re.compile(r'[0-9a-f]{40}')


def resolve_build(commit: str) -> tuple[str, str]:
    """A side's commit and its ``loop.rounds`` build: ``pinned``, or the candidate's build.json."""
    if commit in ('pinned', build.BUILD['source_commit']):
        return build.BUILD['source_commit'], 'pinned'
    if not COMMIT.fullmatch(commit):
        raise ValueError(f"A build is 'pinned' or a full Daydream commit, 40 lowercase hex digits: {commit!r}")
    path = build.CANDIDATES / commit / 'build.json'
    if not path.is_file():
        raise FileNotFoundError(
            f'No build of {commit}: run python -m benchmarks.daydream.build <daydream-clone> '
            f'--candidate {commit}'
        )
    if json.loads(path.read_text(encoding='utf-8')).get('source_commit') != commit:
        raise ValueError(f'{path} is not a build of {commit}')
    return commit, str(path)


def _export_reviewbench_test_names(upstream: Path, loaded: settings.Settings) -> list[str]:
    resolved = Path(upstream).resolve()
    convert.check_source(resolved)
    # The names don't depend on the slots; the exporter needs some to write its tasks.
    with tempfile.TemporaryDirectory(prefix='loop-confirm-') as temporary:
        convert.export(resolved, Path(temporary) / 'test', 'test', loaded['reviewer'], loaded['judge'])
        return [path.name for path in (Path(temporary) / 'test').iterdir() if path.is_dir()]


def _first_cases(
    ctx: loop_confirm.ConfirmContext,
    benchmark: str,
    limit: int,
    upstream: Path,
    loaded: settings.Settings,
) -> list[str]:
    """A pilot's cases: the first ``limit`` names of the held-out set, in name order."""
    set_name = f'{benchmark}-{HELD_OUT[benchmark]}'
    if benchmark == 'aacr':
        names = ctx.load_holdout_list(set_name, aacr_convert.HOLDOUT, limit=limit, sort=True)
    else:
        names = ctx.load_holdout_list(
            set_name,
            lambda: _export_reviewbench_test_names(upstream, loaded),
            limit=limit,
            sort=True,
        )
    return list(names)


def _pooled(summary: Mapping[str, Any], cases: list[str], benchmark: str) -> list[dict[str, Any]]:
    """Each round's scores pooled over ``cases`` alone, with the benchmark's own metric."""
    if benchmark == 'reviewbench':
        return decide.side_rounds(summary, cases)
    # AACR's per-case counts are exactly the reward fields its metric pools.
    return [
        review_rounds.BENCHMARKS[benchmark].pool([summary['cases'][case][number] for case in cases])
        for number in range(len(summary['rounds']))
    ]


def compare(
    baseline: Mapping[str, Any],
    candidate: Mapping[str, Any],
    benchmark: str,
    limits: settings.Settings,
) -> dict[str, Any]:
    """Both sides' rounds on the matched cases, and each figure the rule reads: means and margin."""
    # A held-out case one side's catalog left out (its upstream commit gone) can't be compared; the sides are
    # compared on the cases both catalogs hold, and the cases either lacks count against the matched fraction.
    both = sorted(set(baseline['cases']) & set(candidate['cases']))
    total_cases = len(set(baseline['cases']) | set(candidate['cases']))
    base_sub = {**baseline, 'cases': {case: baseline['cases'][case] for case in both}}
    cand_sub = {**candidate, 'cases': {case: candidate['cases'][case] for case in both}}
    matched = decide.matched_cases(base_sub, cand_sub)
    total, least = total_cases, limits['min_matched_fraction']
    if not matched or len(matched) / total < least:
        return dict(
            matched=dict(cases=len(matched), of=total),
            unusable=(
                f'On {benchmark}, only {len(matched)} of {total} held-out cases were scored in every round of both '
                f'sides, below the {least:g} needed to compare them'
            ),
        )
    sides = dict(baseline=_pooled(base_sub, matched, benchmark), candidate=_pooled(cand_sub, matched, benchmark))
    result: dict[str, Any] = dict(
        matched=dict(cases=len(matched), of=total),
        **{name: dict(rounds=entries, mean=decide.means(entries)) for name, entries in sides.items()},
        rule={},
    )
    for key in READS[benchmark]:
        values = {name: [entry[key] for entry in entries] for name, entries in sides.items()}
        if any(value is None for side in values.values() for value in side):
            return result | dict(unusable=f'On {benchmark}, {key} is undefined in some round on the matched cases')
        result['rule'][key] = dict(
            baseline=statistics.fmean(values['baseline']),
            candidate=statistics.fmean(values['candidate']),
            stddev={name: statistics.stdev(side) for name, side in values.items()},
            margin=limits['accept_z'] * math.sqrt(sum(statistics.variance(side) / len(side) for side in values.values())),
        )
    return result


def rule(comparisons: Mapping[str, Any]) -> str:
    """The verdict from each benchmark's ``compare``."""
    if any('unusable' in comparison for comparison in comparisons.values()):
        return 'not-confirmed'
    reviewbench, aacr = comparisons['reviewbench']['rule'], comparisons['aacr']['rule']

    def below(figure: Mapping[str, Any]) -> bool:
        return bool(figure['candidate'] < figure['baseline'] - figure['margin'])

    if below(reviewbench['grounded_f1']) or below(aacr['balanced_score']):
        return 'regressed'
    if (
        reviewbench['grounded_f1']['candidate'] > reviewbench['grounded_f1']['baseline']
        and not below(reviewbench['augmented_precision'])
        and not below(aacr['file_semantic_match_rate'])
    ):
        return 'confirmed'
    return 'not-confirmed'


def validate_settings(limits: settings.Settings) -> None:
    """Validate review-specific confirmation settings before creating state."""
    planned = limits['holdout_rounds']
    if limits['holdout_rule'] != RULE:
        raise ValueError(f'loop.confirm applies holdout_rule {RULE!r}, not {limits["holdout_rule"]!r}')
    if planned < 2:
        raise ValueError('holdout_rounds must be at least 2, for each side to have a spread')


def run_confirm(ctx: loop_confirm.ConfirmContext) -> str:
    """Run review's two-benchmark held-out confirmation under ``ctx`` and return one word."""
    limits = ctx.settings
    if not isinstance(limits, settings.Settings):
        raise TypeError(f'Review confirmation requires Settings, got {type(limits).__name__}')
    validate_settings(limits)
    planned = limits['holdout_rounds']
    base_commit, base_build = resolve_build(ctx.baseline)
    candidate = ctx.candidate
    candidate_build = resolve_build(candidate)[1]

    comparisons: dict[str, Any] = {}
    for benchmark, split in HELD_OUT.items():
        upstream = (ctx.upstreams or {}).get(benchmark, review_rounds.BENCHMARKS[benchmark].upstream)
        cases = (
            None
            if ctx.limit_cases is None
            else _first_cases(ctx, benchmark, ctx.limit_cases, upstream, limits)
        )
        summaries: dict[str, Any] = {}
        for side, commit, build_arg, folder in (
            ('baseline', base_commit, base_build, ctx.baselines_dir / benchmark),
            ('candidate', candidate, candidate_build, ctx.out_dir / benchmark),
        ):
            summaries[side] = rounds.score(
                build_arg,
                cases,
                planned,
                folder,
                f'{side}-{benchmark}',
                benchmark=benchmark,
                split=split,
                jobs_dir=folder / 'jobs',
                loaded=limits,
                concurrency=ctx.concurrency,
                upstream=upstream,
            )
            if summaries[side]['side'] != commit:
                raise ValueError(
                    f'The {side} {benchmark} rounds in {folder} ran {summaries[side]["side"]}, not {commit}'
                )
        comparisons[benchmark] = compare(summaries['baseline'], summaries['candidate'], benchmark, limits)

    word = rule(comparisons)
    rounds._write(
        ctx.out_dir / 'result.json',
        dict(
            baseline=base_commit,
            candidate=candidate,
            limit=ctx.limit_cases,
            counted=ctx.limit_cases is None,
            verdict=word,
            holdout_rule=RULE,
            accept_z=limits['accept_z'],
            holdout_rounds=planned,
            benchmarks=comparisons,
        ),
    )
    return word
