"""Validation Bench tasks as this suite rewrites them, and the judge step that makes a job comparable
with the published results, from stand-in upstream tasks, trials and judge."""
import asyncio
import csv
import json
from pathlib import Path
import sys
from types import SimpleNamespace
import tomllib

import pytest

from harbor.cli.config_sources import load_config_source
from harbor.job_plan import JobPlan
from harbor.metrics.uv_script import UvScript
from harbor.models.job.config import JobConfig

from benchmarks.daydream.build import BUILD, CASE_DIR, NODE_IMAGE
from benchmarks.validationbench import convert, judge
from loop import settings

ROOT = Path(__file__).resolve().parents[1]
MERGE_BASE = 'c' * 40
NAMES = ['validation-bench-owner-project-7-bbbbbbb', 'validation-bench-owner-project-8-ddddddd']
PI = settings.load()['reviewer']
CODEX = dict(harness='daydream', backend='codex', provider='openai', model='default', effort='default')
SNAPSHOT = f'RUN sh /usr/local/bin/validation-bench-snapshot owner/project 7 {MERGE_BASE} head pr-commits 2\n'


@pytest.fixture
def upstream(tmp_path, monkeypatch):
    """The parts of upstream's checkout this suite reads or changes."""
    root = tmp_path / 'validation-bench'
    for name in NAMES:
        for path, text in {
            'environment/Dockerfile': 'FROM node:22-bookworm-slim\nRUN npm install -g @openai/codex@0.1.0 bun@1.3.14\n'
                + convert.SNAPSHOT_STEP + SNAPSHOT + 'WORKDIR /app\n',
            'environment/snapshot.sh': '#!/bin/sh\n',
            'instruction.md': 'Review the pull request.\n',
            'task.toml': f'schema_version = "1.3"\n\n[task]\nname = "validation-bench/{name}"\n\n[metadata]\npr = 7\n\n'
                '[agent]\ntimeout_sec = 6000.0\nnetwork_mode = "allowlist"\n' + convert.AGENT_HOSTS +
                '\n[verifier]\ntimeout_sec = 900.0\nnetwork_mode = "allowlist"\n' + convert.JUDGE_HOSTS +
                '\n[verifier.env]\nANTHROPIC_API_KEY = "${ANTHROPIC_API_KEY}"\n\n[environment]\ncpus = 2\n',
            'tests/ground_truth.json': '{"issues": [{"description": "labelled bug"}]}',
            'tests/test.sh': '#!/bin/bash\nbun /tests/review-score.js\n',
        }.items():
            (root / 'tasks' / name / path).parent.mkdir(parents=True, exist_ok=True)
            (root / 'tasks' / name / path).write_text(text)
    (root / 'data').mkdir()
    (root / 'data/validation-bench-v0.1.jsonl').write_text(''.join(json.dumps(
        {'task': name, 'merge_base_sha': MERGE_BASE, 'base_sha': 'a' * 40, 'title': 'Fix pagination',
         'description': 'Stops at the last page.'}) + '\n' for name in NAMES))
    for module in (convert, judge):
        monkeypatch.setattr(module, 'check_source', lambda path: None)
    return root


def test_task_reviews_upstreams_snapshot_and_isolates_the_grader(tmp_path, upstream, pinned_wheel):
    [task] = convert.generate_catalog(upstream, tmp_path / 'catalog', task_names=[NAMES[0]], reviewer=PI)
    lines = (task / 'environment/Dockerfile').read_text().splitlines()
    # Upstream's agents give way to Daydream; its snapshot of the pull request stays, then is frozen.
    assert lines[0] == f'FROM {NODE_IMAGE}'
    assert lines[-5:] == [convert.SNAPSHOT_STEP.strip(), SNAPSHOT.strip(), 'WORKDIR /app',
                          f'COPY daydream-case/ {CASE_DIR}/',
                          'RUN python -I -m benchmarks.daydream.entrypoint --freeze-comparison']
    case = json.loads((task / 'environment/daydream-case/case.json').read_text())
    # The snapshot reaches only the merge base, never the base branch's tip.
    assert case == dict(format='validation-bench', repository='/app', findings='/logs/artifacts/review.json',
                        base=MERGE_BASE, description='Fix pagination\n\nStops at the last page.', reviewer=PI,
                        reviewer_credential='OPENROUTER_API_KEY')
    config = tomllib.loads((task / 'task.toml').read_text())
    assert config['agent'] == dict(timeout_sec=6000.0, network_mode='allowlist', allowed_hosts=['openrouter.ai'])
    verifier = config['verifier']
    assert verifier['environment_mode'] == 'separate' and verifier['env'] == {'ANTHROPIC_API_KEY': '${ANTHROPIC_API_KEY}'}
    assert verifier['allowed_hosts'] == verifier['environment']['allowed_hosts'] == ['api.anthropic.com']
    assert config['metadata']['daydream_wheel_sha256'] == BUILD['wheel_sha256']
    # The grader and its answers are upstream's own, and reach only its container.
    for name in ('ground_truth.json', 'test.sh'):
        assert (task / 'tests' / name).read_bytes() == (upstream / 'tasks' / NAMES[0] / 'tests' / name).read_bytes()
    assert not any(b'labelled bug' in path.read_bytes() for path in (task / 'environment').rglob('*') if path.is_file())
    assert not (task / 'environment/docker-compose.yaml').exists()


def test_catalog_records_its_build_and_refuses_what_it_does_not_know(tmp_path, upstream, pinned_wheel, candidate_build):
    output = tmp_path / 'catalog'
    with pytest.raises(ValueError, match='Unknown Validation Bench task names'):
        convert.generate_catalog(upstream, output, task_names=['validation-bench-other'])
    dockerfile = upstream / 'tasks' / NAMES[1] / 'environment/Dockerfile'
    original = dockerfile.read_text()
    dockerfile.write_text('FROM node:22-bookworm-slim\n')
    with pytest.raises(ValueError, match='Unexpected Validation Bench task'):
        convert.generate_catalog(upstream, output)
    assert not output.exists()
    dockerfile.write_text(original)
    tasks = convert.generate_catalog(upstream, output, build_file=candidate_build, reviewer=CODEX)
    assert [task.name for task in tasks] == NAMES
    catalog = json.loads((output / 'catalog.json').read_text())
    assert catalog['daydream']['candidate'] is True and catalog['reviewer'] == {**CODEX, 'system1': 'off'}
    assert (tasks[0] / 'environment/docker-compose.yaml').is_file()
    with pytest.raises(FileExistsError, match='Refusing to replace'):
        convert.generate_catalog(upstream, output)


@pytest.mark.parametrize('problem', ['revision', 'dirty', 'metrics', None])
def test_source_must_be_the_clean_pinned_checkout(tmp_path, monkeypatch, problem):
    metrics = tmp_path / 'judge/src/validation_bench_judge/metrics.py'
    metrics.parent.mkdir(parents=True)
    metrics.write_text((ROOT / 'benchmarks/validationbench/upstream/metrics.py').read_text()
                       + ('# changed\n' if problem == 'metrics' else ''))
    head = 'f' * 40 if problem == 'revision' else convert.VALIDATION_BENCH_REVISION
    monkeypatch.setattr(convert, 'subprocess', SimpleNamespace(
        run=lambda command, **_: SimpleNamespace(returncode=0, stdout=head + '\n'),
        check_output=lambda command, **_: ' M data/README.md\n' if problem == 'dirty' else ''))
    if problem is None:
        convert.check_source(tmp_path)
        return
    message = {'revision': 'Expected Validation Bench revision', 'dirty': 'clean Validation Bench checkout',
               'metrics': 'metrics differ'}[problem]
    with pytest.raises(ValueError, match=message):
        convert.check_source(tmp_path)


def test_a_job_runs_every_attempt_with_capture_and_scores_only_completed_reviews(tmp_path, upstream):
    config = JobConfig.model_validate({**load_config_source(ROOT / 'experiments/validationbench.yaml'),
        'jobs_dir': str(tmp_path / 'jobs'), 'datasets': [{'path': str(upstream / 'tasks')}]})
    trials = asyncio.run(JobPlan.from_config(config)).trial_configs
    # A full run as published: every pull request three times.
    assert len(trials) == 2 * judge.FULL_RUN[1]
    for trial in trials:
        assert trial.agent.kwargs['capture_data'] is True
        # The grader's key is the task's, and the reviewer's environment never names it.
        assert trial.agent.env == {'OPENROUTER_API_KEY': '${OPENROUTER_API_KEY:-}'}
        assert trial.verifier.import_path == 'benchmarks.daydream.verifier:CompletedReviewVerifier'


def reward(found, serious, comments, matched, **judged):
    return dict(recall=found / 2, found=found, issues=2, comments=comments, matched_comments=matched, found_p0=0,
                issues_p0=0, found_p1=serious, issues_p1=1, found_p2=found - serious, issues_p2=1, **judged)


def test_harbor_metric_pools_scored_trials_and_counts_missing_ones(tmp_path, monkeypatch):
    # A different cwd exercises script imports, not an installed copy of this repo.
    monkeypatch.chdir(tmp_path)
    script = ROOT / 'benchmarks/validationbench/metric.py'
    result = UvScript(script).compute([reward(2, 1, 4, 2), reward(1, 0, 1, 1), None, {}])
    assert (result['total_trials'], result['graded_trials'], result['missing_trials']) == (4, 2, 2)
    assert result['recall_p0p1'] == pytest.approx(1 / 2) and result['precision'] == pytest.approx(3 / 5)
    # No F1 until the unmatched comments are judged.
    assert 'f1' not in result


def write_job(root: Path, trials: list, planned: int) -> Path:
    """A Harbor job as this suite's reviews leave it: (task, reward) pairs, a null reward for a failed trial."""
    job = root / 'jobs/run'
    for number, (task, scores) in enumerate(trials):
        trial = job / f'{task}__{number}'
        for path, value in {
            'result.json': dict(task_id={'path': f'artifacts/catalog/{task}'}, task_name=f'validation-bench/{task}',
                trial_name=trial.name, finished_at='2026-12-28T00:00:00Z', verifier_environment_mode='separate',
                exception_info={'exception_type': 'RuntimeError'} if scores is None else None,
                verifier_result=None if scores is None else {'rewards': scores}),
            'config.json': {'agent': {}},
            'agent/execution.json': dict(status='failed' if scores is None else 'complete', elapsed_seconds=60.0 * (number + 1),
                usage={'cost_usd': 0.5}, build={'source_commit': 'd' * 40, 'version': '0.52.0'}, reviewer=PI),
            **({} if scores is None else {'verifier/reward.json': scores, 'verifier/grading.json': {'unmatchedComments': []}}),
        }.items():
            (trial / path).parent.mkdir(parents=True, exist_ok=True)
            (trial / path).write_text(json.dumps(value))
    (job / 'result.json').write_text(json.dumps({'n_total_trials': planned}))
    return job


@pytest.fixture
def stand_in_judge(tmp_path, monkeypatch):
    """Stands in for ``validation-bench-judge``: every trial must point at an upstream task, and gets
    one more real bug, written back in place as upstream does. Returns a function that makes it fail
    partway, when upstream marks the comments it didn't reach unjudged."""
    script = tmp_path / 'validation-bench-judge'
    script.write_text(f'''#!{sys.executable}
import json, os, pathlib, sys
failed = 'JUDGE_FAILS' in os.environ
for trial in pathlib.Path(sys.argv[1]).iterdir():
    task = json.loads((trial / 'result.json').read_text())['task_id']['path']
    assert (pathlib.Path(task) / 'instruction.md').is_file() and 'validation-bench/tasks' in task
    if '--dry-run' not in sys.argv:
        path = trial / 'verifier/reward.json'
        path.write_text(json.dumps({{**json.loads(path.read_text()), 'judged_true_positives': int(not failed), 'unjudged_comments': int(failed)}}))
sys.exit(3 if failed else 0)
''')
    script.chmod(0o755)
    monkeypatch.setattr(judge, 'JUDGE', script)
    for key in judge.JUDGE_KEYS:
        monkeypatch.setenv(key, 'stand-in')
    return lambda: monkeypatch.setenv('JUDGE_FAILS', '1')


def files(folder: Path) -> dict:
    return {path: path.read_bytes() for path in folder.rglob('*') if path.is_file()}


def printed_rows(printed: str) -> list[dict]:
    """The comparison table's rows, by column."""
    return [dict(zip(judge.COLUMNS, line.strip('| ').split(' | '), strict=True))
            for line in printed.splitlines()[2:] if line.startswith('| ')]


def test_judge_scores_copies_on_upstreams_tasks_and_leaves_the_job_alone(tmp_path, upstream, stand_in_judge, capsys):
    job = write_job(tmp_path, [(NAMES[0], reward(2, 1, 4, 2)), (NAMES[1], reward(0, 0, 1, 0)), (NAMES[1], None)], 4)
    before, output = files(job), tmp_path / 'judged'
    assert judge.judge(job, upstream, output) == 0
    assert files(job) == before
    summary = json.loads((output / 'run.json').read_text())
    # Two of five comments matched and two more were judged real; one of two serious bugs was found.
    assert (summary['row']['recall'], summary['row']['precision'], summary['row']['f1']) == (50.0, 80.0, 61.54)
    assert (summary['row']['reviews'], summary['row']['price_usd'], summary['row']['median_seconds']) == (2, 0.5, 90.0)
    assert summary['source_commit'] == 'd' * 40 and summary['unscored_trials'] == 2
    printed = capsys.readouterr().out
    # A few reviews are not ranked against 504.
    assert [row['reviewer'] for row in printed_rows(printed)] == ['Daydream'] and 'Not ranked' in printed
    assert '2 of 4 planned reviews have no score' in printed
    # Two builds in one job have no single score.
    execution = next(job.glob('*/agent/execution.json'))
    execution.write_text(execution.read_text().replace('d' * 40, 'e' * 40))
    with pytest.raises(ValueError, match='needs one Daydream build'):
        judge.judge(job, upstream, output)


def test_only_a_fully_scored_and_judged_run_is_ranked_among_the_published_results(
        tmp_path, upstream, stand_in_judge, monkeypatch, capsys):
    monkeypatch.setattr(judge, 'FULL_RUN', (2, 2))
    first, second = (NAMES[0], reward(2, 1, 4, 2)), (NAMES[1], reward(0, 0, 1, 0))
    for name, trials in {'unscored': [first, first, second, (NAMES[1], None)],
                         'empty': [first, first, second, (NAMES[1], {})],
                         'uneven': [first, first, first, second]}.items():
        judge.judge(write_job(tmp_path / name, trials, 4), upstream, tmp_path / 'judged')
        printed = capsys.readouterr().out
        assert len(printed_rows(printed)) == 1 and ('1 of 4 planned reviews have no score' in printed) == (name != 'uneven')
    job = write_job(tmp_path, [first, first, second, second], 4)
    judge.judge(job, upstream, tmp_path / 'judged')
    printed = capsys.readouterr().out
    rows = printed_rows(printed)
    with judge.PUBLISHED.open(newline='') as handle:
        assert len(rows) == 1 + len(list(csv.DictReader(handle))) and 'Not ranked' not in printed
    scores = [float(row['f1']) for row in rows]
    assert scores == sorted(scores, reverse=True)
    assert [row['f1'] for row in rows if row['reviewer'] == 'Daydream'] == ['61.54']
    # Judges that failed partway leave comments counted as wrong, so the same reviews lose their rank.
    stand_in_judge()
    assert judge.judge(job, upstream, tmp_path / 'judged') == 3
    printed = capsys.readouterr().out
    assert len(printed_rows(printed)) == 1 and 'Not ranked' in printed and '4 comments have no verdict' in printed


def test_judge_needs_both_keys_except_to_count(tmp_path, upstream, stand_in_judge, monkeypatch):
    job = write_job(tmp_path, [(NAMES[0], reward(2, 1, 4, 2))], 1)
    monkeypatch.delenv('OPENAI_API_KEY')
    with pytest.raises(ValueError, match='Set OPENAI_API_KEY for the judges'):
        judge.judge(job, upstream, tmp_path / 'judged')
    judge.judge(job, upstream, tmp_path / 'judged', ('--dry-run',))
    assert not (tmp_path / 'judged/run.json').exists()
