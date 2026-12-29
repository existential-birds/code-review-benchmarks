"""Compare a scored Validation Bench job with the published results.

Prints Daydream's row in the leaderboard's columns, by upstream's own metric, and ranks it
by F1 among the published rows once every pull request of a full run is scored::

    .venv/bin/python -m benchmarks.validationbench.report jobs/<job>

The published rows were scored by upstream's judges and Daydream's by this suite's, so a
rank is a guide, not a leaderboard place.
"""
from __future__ import annotations

import argparse
from collections import Counter
import csv
import json
from pathlib import Path
import statistics

from adapters.review import slots
from benchmarks.daydream import rounds
from benchmarks.validationbench.convert import PACKAGE
from benchmarks.validationbench.upstream.metrics import aggregate

REPORTS = PACKAGE.parents[1] / 'artifacts/validationbench/reports'
PUBLISHED = PACKAGE / 'published.csv'
# A full run, as every published row but Gemini's: each pull request reviewed three times.
FULL_RUN = (168, 3)
COLUMNS = ('reviewer', 'settings', 'recall', 'precision', 'f1', 'price_usd', 'median_seconds', 'reviews')


def read_trials(job: Path) -> dict[Path, dict]:
    """Every trial in the job, read as every benchmark's round report reads it. An empty reward is no
    score, as in upstream's metric."""
    trials = {path.parent: rounds.read_trial(path.parent, lambda reward: {}) for path in sorted(job.glob('*/result.json'))}
    return {trial: {**read, 'reward': read['reward'] or None} for trial, read in trials.items()}


def _percent(value: float | None) -> float | None:
    return None if value is None else round(value * 100, 2)


def summarize(job: Path, trials: dict[Path, dict]) -> dict:
    """Daydream's scores by upstream's own metric, in the leaderboard's columns."""
    entries = list(trials.values())
    identity = rounds.builds([dict(trials=entries)])
    if len(identity) != 1 or None in identity:
        raise ValueError(f'{job} needs one Daydream build, not {sorted(map(str, identity))}')
    scored = {trial: read for trial, read in trials.items() if read['reward'] is not None}
    if not scored:
        raise ValueError(f'{job} has no scored review')
    judges = {slots.judge_name(json.loads((trial / 'verifier/grading.json').read_text())['judge']) for trial in scored}
    if len(judges) != 1:
        raise ValueError(f'{job} needs one judge, not {sorted(judges)}')
    metrics = aggregate(read['reward'] for read in scored.values())
    executions = [json.loads((trial / 'agent/execution.json').read_text()) for trial in scored]
    reviewer = executions[0]['reviewer']
    if any(execution['reviewer'] != reviewer for execution in executions):
        raise ValueError(f'{job} needs one reviewer slot')
    costs = [read['usage']['cost_usd'] for read in scored.values() if read['usage'].get('cost_usd') is not None]
    seconds = [read['elapsed_seconds'] for read in scored.values() if read['elapsed_seconds'] is not None]
    planned = json.loads((job / 'result.json').read_text())['n_total_trials']
    attempts = Counter(read['task'] for read in scored.values())
    return dict(
        row=dict(zip(COLUMNS, (
            'Daydream', f"{executions[0]['build']['version']} · {reviewer['model']} · {reviewer['effort']}",
            _percent(metrics.get('recall_p0p1')), _percent(metrics.get('judged_precision')), _percent(metrics.get('f1')),
            # Over the reviews that reported a cost, as upstream averages it.
            round(statistics.fmean(costs), 4) if costs else None,
            round(statistics.median(seconds), 1) if seconds else None, len(scored)),
            strict=True)),
        source_commit=identity.pop(), reviewer=reviewer, judge=judges.pop(), metrics=metrics, planned_trials=planned,
        unscored_trials=planned - len(scored), priced_reviews=len(costs),
        # Pull requests differ in how hard their bugs are, so a run missing any isn't comparable.
        full_run=(len(attempts) == FULL_RUN[0] and set(attempts.values()) == {FULL_RUN[1]} and len(scored) == planned))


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
    if summary['full_run']:
        lines.append(f"\nJudged by {summary['judge']}; the published rows were scored by upstream's own judges.")
    else:
        lines.append(f"\nJudged by {summary['judge']}. Not ranked: that takes a score for all {FULL_RUN[0]} pull requests, "
                     f'{FULL_RUN[1]} times each.')
    return '\n'.join(lines)


def report(job: Path, output: Path = REPORTS) -> dict:
    """Write the job's summary, print the comparison and return the summary."""
    job = job.resolve()
    summary = summarize(job, read_trials(job))
    output.mkdir(parents=True, exist_ok=True)
    (output / f'{job.name}.json').write_text(json.dumps(summary, indent=2) + '\n')
    print(table(summary))
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('job', type=Path, help='The Harbor job folder of a Validation Bench run')
    report(parser.parse_args().job)


if __name__ == '__main__':
    main()
