"""Judge a Validation Bench job's unmatched comments, then compare Daydream with the published results.

The grader in each task finds the labelled bugs. A comment that matched none may still be a
real bug, so upstream's own ``validation-bench-judge`` asks Claude Opus 5.5 and GPT-6.2 Sol
about each one, and it counts only when both agree::

    .venv/bin/python -m benchmarks.validationbench.judge jobs/<job>

Upstream's judge rewrites the trials it reads and copies their task's environment. So it runs
on copies of the job's graded trials that point at upstream's unchanged tasks, and the judges
see what they saw for every published reviewer; the Harbor job itself is left alone. Verdicts
are kept beside the copies, so running this again judges only what is missing.
"""
from __future__ import annotations

import argparse
from collections import Counter
import csv
import json
import os
from pathlib import Path
import shutil
import statistics
import subprocess

from benchmarks.daydream import rounds
from benchmarks.validationbench.convert import PACKAGE, check_source
from benchmarks.validationbench.upstream.metrics import aggregate

REPO_ROOT = PACKAGE.parents[1]
UPSTREAM = REPO_ROOT / '.cache/src/validation-bench'
# Upstream's judge needs a later Harbor than this suite pins, so it has an environment of its own.
JUDGE = REPO_ROOT / '.cache/validation-bench-judge/bin/validation-bench-judge'
JUDGED = REPO_ROOT / 'artifacts/validationbench/judged'
JUDGE_KEYS = ('ANTHROPIC_API_KEY', 'OPENAI_API_KEY')
PUBLISHED = PACKAGE / 'published.csv'
# A full run, as every published row but Gemini's: each pull request reviewed three times.
FULL_RUN = (168, 3)
COLUMNS = ('reviewer', 'settings', 'recall', 'precision', 'f1', 'price_usd', 'median_seconds', 'reviews', 'unjudged')


def read_trials(job: Path) -> dict[Path, dict]:
    """Every trial in the job, read as every benchmark's round report reads it. An empty reward is no
    score, as in upstream's metric."""
    trials = {path.parent: rounds.read_trial(path.parent, lambda reward: {}) for path in sorted(job.glob('*/result.json'))}
    return {trial: {**read, 'reward': read['reward'] or None} for trial, read in trials.items()}


def stage(trials: dict[Path, dict], upstream: Path, destination: Path) -> list[Path]:
    """Copy what the judge reads of each graded trial, pointed at upstream's own task."""
    # Dropped trials must not linger. No verdict is lost: they live in the judge's own jobs, <job>-judge-<n>
    # beside this folder, and upstream's judge writes them into the new copies.
    shutil.rmtree(destination, ignore_errors=True)
    staged = []
    for trial, read in trials.items():
        if read['reward'] is None:
            continue
        copy = destination / trial.name
        (copy / 'verifier').mkdir(parents=True)
        for name in ('config.json', 'verifier/reward.json', 'verifier/grading.json'):
            shutil.copyfile(trial / name, copy / name)
        result = json.loads((trial / 'result.json').read_text())
        result['task_id'] = {**result['task_id'], 'path': str(upstream / 'tasks' / read['task'])}
        (copy / 'result.json').write_text(json.dumps(result, indent=2) + '\n')
        staged.append(copy)
    return staged


def _percent(value: float | None) -> float | None:
    return None if value is None else round(value * 100, 2)


def summarize(job: Path, trials: dict[Path, dict], staged: list[Path], judge_code: int) -> dict:
    """Daydream's scores by upstream's own metric, in the leaderboard's columns."""
    entries = list(trials.values())
    identity = rounds.builds([dict(trials=entries)])
    if len(identity) != 1 or None in identity:
        raise ValueError(f'{job} needs one Daydream build, not {sorted(map(str, identity))}')
    metrics = aggregate(json.loads((copy / 'verifier/reward.json').read_text()) for copy in staged)
    execution = next(json.loads((trial / 'agent/execution.json').read_text())
                     for trial, read in trials.items() if read['side'])
    reviewer = execution['reviewer']
    scored = [read for read in entries if read['reward'] is not None]
    costs = [read['usage']['cost_usd'] for read in scored if read['usage'].get('cost_usd') is not None]
    seconds = [read['elapsed_seconds'] for read in scored if read['elapsed_seconds'] is not None]
    planned = json.loads((job / 'result.json').read_text())['n_total_trials']
    attempts = Counter(read['task'] for read in scored)
    return dict(
        row=dict(zip(COLUMNS, (
            'Daydream', f"{execution['build']['version']} · {reviewer['model']} · {reviewer['effort']}",
            _percent(metrics.get('recall_p0p1')), _percent(metrics.get('judged_precision')), _percent(metrics.get('f1')),
            # Over the reviews that reported a cost, as upstream averages it.
            round(statistics.fmean(costs), 4) if costs else None,
            round(statistics.median(seconds), 1) if seconds else None, len(scored), metrics.get('unjudged_comments')),
            strict=True)),
        source_commit=identity.pop(), reviewer=reviewer, metrics=metrics, planned_trials=planned,
        unscored_trials=planned - len(scored), priced_reviews=len(costs),
        # Pull requests differ in how hard their bugs are, so a run missing any isn't comparable. Nor is one whose
        # judges failed: upstream then counts every comment they didn't reach as wrong.
        full_run=(len(attempts) == FULL_RUN[0] and set(attempts.values()) == {FULL_RUN[1]} and len(scored) == planned
                  and judge_code == 0 and metrics.get('judged_trials') == planned))


def table(summary: dict) -> str:
    """Daydream's row, ranked by F1 among the published ones after a full run."""
    rows = [summary['row']]
    if summary['full_run']:
        with PUBLISHED.open(newline='') as handle:
            rows += csv.DictReader(handle)
        rows.sort(key=lambda row: float(row['f1'] or 0), reverse=True)
    lines = ['| ' + ' | '.join(COLUMNS) + ' |', '|' + '---|' * len(COLUMNS)]
    lines += ['| ' + ' | '.join('–' if row[key] in (None, '') else str(row[key]) for key in COLUMNS) + ' |' for row in rows]
    if summary['unscored_trials']:
        lines.append(f"\n{summary['unscored_trials']} of {summary['planned_trials']} planned reviews have no score.")
    if summary['row']['unjudged']:
        lines.append(f"\n{summary['row']['unjudged']} comments have no verdict and count as wrong; run this again to judge them.")
    if not summary['full_run']:
        lines.append(f'\nNot ranked: that takes a score for all {FULL_RUN[0]} pull requests, {FULL_RUN[1]} times each, '
                     'and a judge run that finished.')
    return '\n'.join(lines)


def judge(job: Path, upstream: Path = UPSTREAM, output: Path = JUDGED, options: tuple[str, ...] = ()) -> int:
    """Run upstream's judge on the job, then write and print the comparison; returns the judge's exit code."""
    job, upstream, dry_run = job.resolve(), upstream.resolve(), '--dry-run' in options
    check_source(upstream)
    if not JUDGE.is_file():
        raise FileNotFoundError('Install the judge first: make validation-bench-source')
    if missing := [key for key in JUDGE_KEYS if not os.environ.get(key)]:
        if not dry_run:
            raise ValueError(f'Set {" and ".join(missing)} for the judges')
    trials = read_trials(job)
    destination = output.resolve() / job.name
    staged = stage(trials, upstream, destination)
    if not staged:
        raise ValueError(f'{job} has no scored trial to judge')
    code = subprocess.run([str(JUDGE), str(destination), *options]).returncode
    if not dry_run:
        summary = summarize(job, trials, staged, code)
        (output / f'{job.name}.json').write_text(json.dumps(summary, indent=2) + '\n')
        print(table(summary))
    return code


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('job', type=Path, help='The Harbor job folder of a Validation Bench run')
    parser.add_argument('--concurrency', type=int, help="Judge trials at once (upstream's default is 4)")
    parser.add_argument('--dry-run', action='store_true', help='Count what would be judged, and run nothing')
    arguments = parser.parse_args()
    options = (*(('--concurrency', str(arguments.concurrency)) if arguments.concurrency else ()),
               *(('--dry-run',) if arguments.dry_run else ()))
    return judge(arguments.job, options=options)


if __name__ == '__main__':
    raise SystemExit(main())
