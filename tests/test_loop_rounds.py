"""loop.rounds over job folders written with Harbor's own models, and a stand-in harbor run."""
from dataclasses import asdict, replace
from datetime import datetime, timedelta, timezone
import fcntl
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import threading
from types import SimpleNamespace
import uuid

from jsonschema import Draft202012Validator, FormatChecker
import pytest

from harbor.models.agent.context import AgentContext
from harbor.models.job.result import JobResult, JobStats
from harbor.models.task.id import LocalTaskId
from harbor.models.trial.config import TaskConfig, TrialConfig
from harbor.models.trial.result import AgentInfo, ExceptionInfo, TrialResult
from harbor.models.verifier.result import VerifierResult

from adapters.review import slots as review_slots
from adapters.review.rounds import ReviewRoundAdapter, read_job_trials
from benchmarks.reviewbench import convert
from loop import rounds, settings
from test_reviewbench import exported_task

BUILD = 'p' * 40


def counts(candidates, matched, matched_tp, unmatched_tp, golden_tp, covered):
    return dict(candidate_count=candidates, golden_tp_count=golden_tp, matched_count=matched,
                matched_tp_count=matched_tp, unmatched_count=candidates - matched,
                unmatched_tp_count=unmatched_tp, unmatched_fp_count=candidates - matched - unmatched_tp,
                golden_covered_count=covered)


def write_job(job: Path, catalog: Path, rewards: dict, finished=True, build=BUILD, record=True) -> None:
    """A job as Harbor writes it. A null reward is a trial that raised and left no review record."""
    expected = {name: json.loads((catalog / name / 'tests/task.json').read_text()) for name in rewards}
    trials = []
    for task, overall in rewards.items():
        trial = TrialResult(
            task_name=task, trial_name=f'{task}__{job.name}', trial_uri='', task_checksum='',
            task_id=LocalTaskId(path=catalog / task), config=TrialConfig(task=TaskConfig(path=catalog / task)),
            agent_info=AgentInfo(name='daydream', version='0.37.0'), agent_result=AgentContext(n_input_tokens=100),
            verifier_result=overall and VerifierResult(rewards={
                'rb_schema': 1, 'rb_task': expected[task]['task_id'], 'rb_evaluation': expected[task]['evaluation_id'],
                **{f'overall.{key}': value for key, value in overall.items()}}),
            exception_info=None if overall else ExceptionInfo.from_exception(TimeoutError()),
            finished_at=datetime.now(timezone.utc), verifier_environment_mode='separate')
        trials.append(trial)
        (job / trial.trial_name / 'agent').mkdir(parents=True)
        (job / trial.trial_name / 'result.json').write_text(trial.model_dump_json())
        if overall and record:
            (job / trial.trial_name / 'agent/execution.json').write_text(json.dumps({
                'status': 'complete', 'omitted_findings': 1, 'elapsed_seconds': 60,
                'usage': {'cost_usd': 2.5}, 'build': {'source_commit': build}}))
    (job / 'result.json').write_text(JobResult(
        id=uuid.uuid4(), started_at=datetime.now(timezone.utc), n_total_trials=len(trials),
        finished_at=datetime.now(timezone.utc) if finished else None,
        stats=JobStats.from_trial_results(trials)).model_dump_json(exclude={'trial_results'}))


def write_catalog(catalog: Path, names: list[str]) -> None:
    for number, name in enumerate(names, 1):
        (catalog / name / 'tests').mkdir(parents=True)
        (catalog / name / 'tests/task.json').write_text(json.dumps({'task_id': number, 'evaluation_id': 7}))
    (catalog / 'catalog.json').write_text(json.dumps(
        {'reviewbench_revision': 'r', 'split': 'dev', 'judge': 'j', 'daydream': {'version': 'v'}, 'tasks': names}))


def test_summary_scores_each_round_pools_its_trials_and_keeps_every_cases_counts(tmp_path, monkeypatch):
    monkeypatch.setattr(rounds, 'JOBS', tmp_path / 'jobs')
    catalog = tmp_path / 'catalog'
    write_catalog(catalog, ['case-a', 'case-b'])
    first, second = counts(4, 2, 2, 1, 4, 2), counts(6, 4, 1, 0, 6, 1)
    write_job(tmp_path / 'jobs/r1', catalog, {'case-a': first, 'case-b': second})
    write_job(tmp_path / 'jobs/r2', catalog, {'case-a': second, 'case-b': None})
    summary = rounds.summarise(catalog, ['r1', 'r2'])
    assert summary['side'] == BUILD
    # A catalog from before slots (#81) records no reviewer.
    assert summary['catalog_identity'] == {'reviewbench_revision': 'r', 'split': 'dev', 'judge': 'j',
                                           'daydream': {'version': 'v'}, 'reviewer': None}
    one, two = summary['rounds']
    # Round 1 pools both cases' counts: 3 of 6 matched are true, 3 of 10 golden covered, 4 of 10 sent valid.
    assert (one['grounded_precision'], one['grounded_recall'], one['grounded_f1']) == pytest.approx((.5, .3, .375))
    assert (one['augmented_precision'], one['augmented_recall']) == pytest.approx((4 / 10, 4 / 11))
    assert (one['findings_sent'], one['unmatched_judged_wrong'], one['n_input_tokens']) == (10, 3, 200)
    assert (one['expected'], one['missing'], one['evaluated'], one['failed'], one['incomplete']) == (2, 0, 2, 0, 0)
    assert (one['omitted_findings'], one['elapsed_seconds'], one['cost_usd']) == (2, 120, 5.0)
    # Round 2 scored case-a only; the failed trial leaves the pooled counts and is counted.
    assert (two['grounded_precision'], two['grounded_f1'], two['evaluated'], two['failed']) == pytest.approx(
        (.25, .2, 1, 1))
    f1 = summary['scores']['grounded_f1']
    assert f1['defined_rounds'] == 2 and f1['mean'] == pytest.approx(.2875)
    assert f1['stddev'] == pytest.approx(.175 / 2 ** .5)
    assert summary['cases'] == {'case-a': [first, second], 'case-b': [second, None]}
    # Rounds that failed before any review record no build, and still count their failures.
    write_job(tmp_path / 'jobs/down', catalog, {'case-a': None, 'case-b': None})
    down = rounds.summarise(catalog, ['down'])
    assert down['side'] is None and down['rounds'][0]['failed'] == 2 and down['scores']['grounded_f1']['mean'] is None
    assert down['rounds'][0]['findings_sent'] is None
    write_job(tmp_path / 'jobs/other', catalog, {'case-a': first}, build='o' * 40)
    with pytest.raises(ValueError, match='One build per summary'):
        rounds.summarise(catalog, ['r1', 'other'])


@pytest.fixture
def workspace(tmp_path, monkeypatch, pinned_wheel):
    """A repository root with a stand-in ReviewBench exporter whose test set is case-t."""
    monkeypatch.chdir(tmp_path)
    exported = {'full': ['case-a', 'case-b', 'case-t'], 'test': ['case-t']}
    def export(upstream, destination, split, reviewer, judge):
        for name in exported[split]:
            exported_task(destination / name, name)
            (destination / name / 'tests/task.json').write_text(
                json.dumps({'task_id': exported['full'].index(name) + 1, 'evaluation_id': 7}))
        (destination / 'dataset.toml').write_text('')
        (destination / 'metric.py').write_text('')
    monkeypatch.setattr(convert, 'check_source', lambda upstream: None)
    monkeypatch.setattr(convert, 'export', export)
    for name in rounds.LOGINS:
        (tmp_path / name).mkdir()
        monkeypatch.setenv(name, str(tmp_path / name))
    # The default reviewer's key: only its presence is checked.
    monkeypatch.setenv('OPENROUTER_API_KEY', 'stand-in')
    (tmp_path / 'cases.txt').write_text('# header\ncase-a\ncase-b\n')
    return tmp_path


def test_a_case_outside_the_dev_split_is_refused(workspace, monkeypatch):
    (workspace / 'held-out.txt').write_text('case-a\ncase-t\n')
    loaded = settings.load()
    with pytest.raises(ValueError, match=r"Unknown ReviewBench task names in the dev set: \['case-t'\]"):
        rounds.run('pinned', workspace / 'held-out.txt', 1, 'refused', loaded=loaded, upstream=workspace)
    # Without the login folders every trial would fail at once, so nothing starts.
    monkeypatch.delenv('JUDGE_PI_AUTH_DIR')
    with pytest.raises(ValueError, match='Set JUDGE_PI_AUTH_DIR'):
        rounds.run('pinned', workspace / 'cases.txt', 1, 'no-login', loaded=loaded, upstream=workspace)
    assert not (workspace / 'artifacts/loop/no-login').exists()


SCORED = {'case-a': counts(2, 1, 1, 0, 2, 1), 'case-b': counts(2, 2, 1, 0, 2, 1)}


def test_rerun_skips_finished_rounds_and_never_reopens_an_unfinished_or_failed_job(workspace, monkeypatch):
    outcomes, calls = [], []
    def harbor(command, check):
        job, catalog = command[command.index('--job-name') + 1], Path(command[command.index('-p') + 1])
        calls.append(job)
        outcome = outcomes.pop(0)
        rewards = {'case-a': None, 'case-b': None} if outcome == 'fail' else SCORED
        write_job(Path('jobs') / job, catalog, rewards, finished=outcome in ('finish', 'fail', 'finish-then-crash'))
        if outcome in ('crash', 'finish-then-crash'):
            raise KeyboardInterrupt
    monkeypatch.setattr(rounds, 'subprocess', SimpleNamespace(run=harbor))
    summary = workspace / 'artifacts/loop/base/summary.json'
    cases = workspace / 'cases.txt'
    loaded = settings.load()

    for planned, rounds_asked, error in ((['finish', 'die'], 2, 'Round 2 abandoned'), (['finish'], 2, None),
                                         (['crash'], 3, KeyboardInterrupt), (['fail'], 3, 'Round 3 failed'),
                                         (['finish-then-crash'], 4, KeyboardInterrupt), (['finish'], 4, None)):
        outcomes[:] = planned
        if error is None:
            state = rounds.run('pinned', cases, rounds_asked, 'base', loaded=loaded, concurrency=2)
        elif error is KeyboardInterrupt:
            with pytest.raises(KeyboardInterrupt):
                rounds.run('pinned', cases, rounds_asked, 'base', loaded=loaded)
        else:
            with pytest.raises(RuntimeError, match=error):
                rounds.run('pinned', cases, rounds_asked, 'base', loaded=loaded)
        assert not outcomes
    assert rounds.run('pinned', cases, 4, 'base', loaded=loaded) == state
    assert rounds.run('pinned', cases, 2, 'base', loaded=loaded) == state

    # The job that finished before its command was killed counts; the dead, crashed and failed ones never rerun.
    assert [(entry['job'][5:], entry['state']) for entry in json.loads(summary.read_text())['jobs']] == [
        ('round-1-attempt-1', 'finished'), ('round-2-attempt-1', 'abandoned'), ('round-2-attempt-2', 'finished'),
        ('round-3-attempt-1', 'abandoned'), ('round-3-attempt-2', 'failed'), ('round-3-attempt-3', 'finished'),
        ('round-4-attempt-1', 'finished')]
    assert calls == [entry['job'] for entry in state['jobs']]
    assert [entry['job'] for entry in state['rounds']] == [
        'base-round-1-attempt-1', 'base-round-2-attempt-2', 'base-round-3-attempt-3', 'base-round-4-attempt-1']
    with pytest.raises(ValueError, match='already scored'):
        rounds.run('pinned', cases, 3, 'base', loaded=loaded, limit=1)


def test_a_pilot_scores_only_its_first_cases_and_one_name_runs_once(workspace, monkeypatch):
    monkeypatch.setattr(rounds, 'subprocess', SimpleNamespace(run=lambda command, check: write_job(
        Path('jobs') / command[command.index('--job-name') + 1], Path(command[command.index('-p') + 1]),
        {'case-a': SCORED['case-a']})))
    loaded = settings.load()
    state = rounds.run('pinned', workspace / 'cases.txt', 1, 'pilot', loaded=loaded, limit=1)
    assert json.loads((workspace / 'artifacts/loop/pilot/catalog/catalog.json').read_text())['tasks'] == ['case-a']
    assert list(state['cases']) == ['case-a'] and state['rounds'][0]['evaluated'] == 1
    with open(workspace / 'artifacts/loop/pilot/lock') as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        with pytest.raises(RuntimeError, match='Another loop.rounds is scoring pilot'):
            rounds.run('pinned', workspace / 'cases.txt', 2, 'pilot', loaded=loaded, limit=1)
    # A job folder already there, from an earlier summary that was lost, is never reopened.
    (workspace / 'jobs/pilot-round-2-attempt-1').mkdir()
    with pytest.raises(FileExistsError, match='Refusing to reopen'):
        rounds.run('pinned', workspace / 'cases.txt', 2, 'pilot', loaded=loaded, limit=1)
    for bad in ({'rounds': 0}, {'limit': 0}, {'concurrency': 0}):
        with pytest.raises(ValueError, match='must be positive'):
            rounds.run('pinned', workspace / 'cases.txt', bad.get('rounds', 1), 'other', loaded=loaded,
                       limit=bad.get('limit'), concurrency=bad.get('concurrency'))


def argument(command, flag):
    return command[command.index(flag) + 1]


@pytest.fixture
def aacr_workspace(workspace, monkeypatch):
    """The workspace with a stand-in AACR source of three cases, owner-project-3 held out."""
    from benchmarks.aacr import convert as aacr_convert
    records = [{'githubPrUrl': f'https://github.com/owner/project/pull/{number}', 'project_main_language': 'Go',
                'source_commit': 'a' * 40, 'target_commit': 'b' * 40,
                'comments': [{'path': 'main.go', 'note': 'verifier only reference', 'from_line': 1, 'to_line': 1}]}
               for number in (1, 2, 3)]
    def write_task(record, output, daydream, build_file, reviewer, judge):
        assert daydream and build_file is None and reviewer == settings.load()['reviewer']
        task = output / aacr_convert.task_name(record)
        (task / 'tests').mkdir(parents=True)
        (task / 'tests/build.json').write_text(json.dumps({'source_commit': BUILD}))
        return task
    (workspace / 'holdout.txt').write_text('# held out\nowner-project-3\n')
    monkeypatch.setattr(aacr_convert, 'HOLDOUT', workspace / 'holdout.txt')
    monkeypatch.setattr(aacr_convert, 'load_records', lambda upstream: records)
    monkeypatch.setattr(aacr_convert, 'write_task', write_task)
    monkeypatch.setattr(rounds.build, 'built_wheels', lambda build_file: None)
    (workspace / 'aacr-cases.txt').write_text('owner-project-1\nowner-project-2\n')
    return workspace


def test_aacr_rounds_give_a_summary_of_the_same_shape_from_aacrs_report(aacr_workspace, monkeypatch):
    from test_aacr_report import write_job as write_aacr_job
    outcomes = [{'owner-project-1': (4, 2, 1, 1), 'owner-project-2': (2, 3, 2, 2)},
                {'owner-project-1': (4, 4, 2, 2), 'owner-project-2': (2, 0, 0, 0)}]
    commands = []
    def harbor(command, check):
        commands.append(command)
        write_aacr_job(Path('jobs') / argument(command, '--job-name'), Path(argument(command, '-p')),
                       outcomes.pop(0), BUILD)
    monkeypatch.setattr(rounds, 'subprocess', SimpleNamespace(run=harbor))
    monkeypatch.setattr(sys, 'argv', ['loop.rounds', '--benchmark', 'aacr', '--build', 'pinned',
                                      '--cases', 'aacr-cases.txt', '--rounds', '2', '--name', 'aacr',
                                      '--concurrency', '1'])
    rounds.main()
    assert [argument(command, '-c') for command in commands] == ['experiments/aacr-baseline.yaml'] * 2
    summary = json.loads((aacr_workspace / 'artifacts/loop/aacr/summary.json').read_text())
    assert summary['request'] == {'build': 'pinned', 'cases': ['owner-project-1', 'owner-project-2'],
                                  'benchmark': 'aacr'}
    assert summary['catalog_identity'] == {'aacr_revision': rounds.aacr_convert.AACR_REVISION,
                                           'dataset_sha256': rounds.aacr_convert.DATASET_SHA256, 'split': 'dev',
                                           'judge': review_slots.judge_name(settings.load()['judge']),
                                           'reviewer': settings.load()['reviewer'],
                                           'daydream': {'source_commit': BUILD}}
    assert summary['side'] == BUILD
    one, two = summary['rounds']
    assert (one['expected'], one['missing'], one['evaluated'], one['failed'], one['incomplete']) == (2, 0, 2, 0, 0)
    assert (one['findings_sent'], one['elapsed_seconds'], one['cost_usd'], one['n_input_tokens']) == (5, 40, .5, 200)
    assert (one['file_semantic_match_rate'], one['file_semantic_recall_rate'], one['balanced_score']) == (.6, .5, .545)
    assert (two['completed_empty'], two['findings_sent'], two['balanced_score']) == (1, 4, .4)
    assert summary['scores']['balanced_score'] == pytest.approx(
        {'defined_rounds': 2, 'mean': .4725, 'stddev': .145 / 2 ** .5})
    counts = ('expected_notes', 'generated_notes', 'matched_generated_notes', 'matched_file_semantic_notes')
    assert summary['cases'] == {'owner-project-1': [dict(zip(counts, (4, 2, 1, 1))), dict(zip(counts, (4, 4, 2, 2)))],
                                'owner-project-2': [dict(zip(counts, (2, 3, 2, 2))), dict(zip(counts, (2, 0, 0, 0)))]}


def test_aacr_rounds_refuse_a_held_out_case_and_a_failed_conversion_leaves_no_catalog(aacr_workspace, monkeypatch,
                                                                                            capsys):
    from benchmarks.aacr import convert as aacr_convert
    from test_aacr_report import write_job as write_aacr_job
    loaded = settings.load()
    # A held-out case is refused before anything is written, and the command has no way to ask for another split.
    (aacr_workspace / 'held-out.txt').write_text('owner-project-1\nowner-project-3\n')
    with pytest.raises(ValueError, match=r"Unknown AACR task names in the dev set: \['owner-project-3'\]"):
        rounds.run('pinned', aacr_workspace / 'held-out.txt', 1, 'refused', loaded=loaded, benchmark='aacr')
    assert not (aacr_workspace / 'artifacts/loop/refused/catalog').exists()
    monkeypatch.setattr(sys, 'argv', ['loop.rounds', '--benchmark', 'aacr', '--split', 'holdout', '--build',
                                      'pinned', '--cases', 'aacr-cases.txt', '--rounds', '1', '--name', 'cli'])
    with pytest.raises(SystemExit):
        rounds.main()
    assert 'unrecognized arguments: --split holdout' in capsys.readouterr().err

    # A case whose commit is gone fails to convert; the catalog it half wrote is removed, so the name runs again.
    write_task = aacr_convert.write_task
    def unavailable(record, output, daydream, build_file, reviewer, judge):
        if aacr_convert.task_name(record) == 'owner-project-2':
            raise RuntimeError('commit unavailable')
        return write_task(record, output, daydream, build_file, reviewer, judge)
    monkeypatch.setattr(aacr_convert, 'write_task', unavailable)
    cases = aacr_workspace / 'aacr-cases.txt'
    with pytest.raises(ValueError, match=r"failed to convert: \{'owner-project-2': 'RuntimeError: commit unavailable'"
                                         r"\}\. Drop them from the case list"):
        rounds.run('pinned', cases, 1, 'gone', loaded=loaded, benchmark='aacr')
    assert not (aacr_workspace / 'artifacts/loop/gone/catalog').exists()
    assert not (aacr_workspace / 'artifacts/loop/gone/summary.json').exists()
    monkeypatch.setattr(rounds, 'subprocess', SimpleNamespace(run=lambda command, check: write_aacr_job(
        Path('jobs') / argument(command, '--job-name'), Path(argument(command, '-p')),
        {'owner-project-1': (3, 1, 1, 1)}, BUILD)))
    cases.write_text('owner-project-1\n')
    state = rounds.run('pinned', cases, 1, 'gone', loaded=loaded, benchmark='aacr')
    assert state['rounds'][0]['evaluated'] == 1 and list(state['cases']) == ['owner-project-1']


def test_a_reviewbench_summary_from_before_aacr_rounds_still_resumes(workspace, monkeypatch):
    calls = []
    monkeypatch.setattr(rounds, 'subprocess', SimpleNamespace(run=lambda command, check: calls.append(command)
                                                              or write_job(Path('jobs') / argument(command, '--job-name'),
                                                                           Path(argument(command, '-p')), SCORED)))
    loaded = settings.load()
    first = rounds.run('pinned', workspace / 'cases.txt', 1, 'noise', loaded=loaded, concurrency=2)
    assert first['request'] == {'build': 'pinned', 'cases': ['case-a', 'case-b']}
    assert calls[0][1:] == ['run', '-c', 'experiments/reviewbench.yaml', '-p', 'artifacts/loop/noise/catalog',
                            '-o', 'jobs', '-k', '1', '-r', str(loaded['trial_retries']), '-n', '2',
                            '--job-name', 'noise-round-1-attempt-1']
    resumed = rounds.run('pinned', workspace / 'cases.txt', 2, 'noise', loaded=loaded, concurrency=2)
    assert len(calls) == 2 and [entry['round'] for entry in resumed['rounds']] == [1, 2]


def test_the_oracle_records_no_build_and_counts_unscored_trials_as_failed(workspace, monkeypatch):
    configs = []
    def harbor(command, check):
        configs.append(command[command.index('-c') + 1])
        write_job(Path('jobs') / command[command.index('--job-name') + 1], Path(command[command.index('-p') + 1]),
                  {'case-a': SCORED['case-a'], 'case-b': None if len(configs) == 2 else SCORED['case-b']},
                  record=False)
    monkeypatch.setattr(rounds, 'subprocess', SimpleNamespace(run=harbor))
    loaded = settings.load()
    with pytest.raises(RuntimeError, match='Round 2 failed'):
        rounds.run('oracle', workspace / 'cases.txt', 2, 'oracle', loaded=loaded)
    assert configs == [str(rounds.ORACLE_CONFIG)] * 2
    state = rounds.summarise(workspace / 'artifacts/loop/oracle/catalog',
                             ['oracle-round-1-attempt-1', 'oracle-round-2-attempt-1'], oracle=True)
    assert state['side'] is None
    assert [(entry['evaluated'], entry['failed'], entry['incomplete']) for entry in state['rounds']] == [
        (2, 0, 0), (1, 1, 0)]
    assert state['cases']['case-b'][1] is None and state['scores']['grounded_f1']['defined_rounds'] == 2
    # A Daydream build's trials in an oracle summary are refused.
    write_job(Path('jobs/daydream'), workspace / 'artifacts/loop/oracle/catalog', SCORED)
    with pytest.raises(ValueError, match='An oracle summary records no build'):
        rounds.summarise(workspace / 'artifacts/loop/oracle/catalog', ['daydream'], oracle=True)
    # The oracle runs no reviewer, so it needs no reviewer key; a Codex reviewer's tasks mount its
    # login, so the oracle then needs that folder too.
    monkeypatch.delenv('OPENROUTER_API_KEY')
    codex = dict(harness='daydream', backend='codex', provider='openai', model='default', effort='default')
    rounds.check_logins(settings.load()['reviewer'], oracle=True)
    with pytest.raises(ValueError, match='Set OPENROUTER_API_KEY'):
        rounds.check_logins(settings.load()['reviewer'])
    monkeypatch.delenv('REVIEWER_CODEX_AUTH_DIR')
    with pytest.raises(ValueError, match='Set REVIEWER_CODEX_AUTH_DIR'):
        rounds.check_logins(codex, oracle=True)


def test_aacr_rounds_check_the_build_before_converting_any_case(aacr_workspace, monkeypatch):
    from benchmarks.aacr import convert as aacr_convert
    def missing(build_file):
        raise FileNotFoundError('Build Daydream first: make setup')
    monkeypatch.setattr(rounds.build, 'built_wheels', missing)
    monkeypatch.setattr(aacr_convert, 'write_task', lambda *arguments: pytest.fail('converted before the check'))
    with pytest.raises(FileNotFoundError, match='make setup'):
        rounds.run('pinned', aacr_workspace / 'aacr-cases.txt', 1, 'unbuilt', loaded=settings.load(), benchmark='aacr')


def test_a_name_scored_under_another_reviewer_slot_is_not_resumed(workspace, monkeypatch):
    monkeypatch.setattr(rounds, 'subprocess', SimpleNamespace(run=lambda command, check: None))
    with pytest.raises(RuntimeError, match='Round 1 abandoned'):
        rounds.run('pinned', workspace / 'cases.txt', 1, 'switched', loaded=settings.load(), upstream=workspace)
    codex = dict(review_slots.LEGACY_REVIEWER)
    with pytest.raises(ValueError, match="switched was scored under the reviewer slot .*'pi'.* choose a new name"):
        rounds.run('pinned', workspace / 'cases.txt', 1, 'switched', loaded=settings.load(reviewer=codex),
                   upstream=workspace)


PINNED = settings.contract.BuildResult(build_id='pinned', commit=BUILD, harness_layout='external_repo', artifacts=())


def follows_schema(name: str, record) -> None:
    schema = settings.contract.load_schema(name)
    instance = json.loads(json.dumps(asdict(record), allow_nan=False))
    Draft202012Validator(schema, format_checker=FormatChecker()).validate(instance)


def test_the_review_adapter_scores_trial_records_as_summarise_scores_the_jobs(tmp_path):
    catalog, jobs = tmp_path / 'catalog', tmp_path / 'jobs'
    write_catalog(catalog, ['case-a', 'case-b'])
    first, second = counts(4, 2, 2, 1, 4, 2), counts(6, 4, 1, 0, 6, 1)
    write_job(jobs / 'r1', catalog, {'case-a': first, 'case-b': second})
    write_job(jobs / 'r2', catalog, {'case-a': second, 'case-b': None})
    agent = settings.load(climb_cases=['case-a', 'case-b']).agent
    score = ReviewRoundAdapter().score_trial_records

    def read(job, number, build=BUILD):
        return read_job_trials(jobs / job, ['case-a', 'case-b'], round_number=number, build_id=build)
    records = read('r1', 1) + read('r2', 2)
    for record in records:
        follows_schema('trial_record', record)
    summary = score(agent, records, 'climb')
    follows_schema('round_summary', summary)

    expected = rounds.summarise(catalog, ['r1', 'r2'], jobs_dir=jobs)
    assert summary.build_id == expected['side']
    for scored, entry in zip(summary.rounds, expected['rounds'], strict=True):
        assert (scored.round_number, scored.job_id) == (entry['round'], entry['job'])
        for name in ('expected', 'missing', 'evaluated', 'failed', 'incomplete', 'completed_empty',
                     'elapsed_seconds', 'cost_usd', 'cost_trials'):
            assert getattr(scored, name) == entry[name], name
        for name in ('input', 'cache', 'output'):
            assert getattr(scored.tokens, f'{name}_tokens') == (entry[f'n_{name}_tokens'] or 0)
        for name in ('findings_sent', 'unmatched_judged_wrong', 'omitted_findings', *rounds.METRICS):
            assert scored.metrics[name] == pytest.approx(entry[name]), name
    assert {name: asdict(spread) for name, spread in summary.scores.items()} == {
        name: pytest.approx(spread) for name, spread in expected['scores'].items()}
    assert {case: list(entries) for case, entries in summary.cases.items()} == expected['cases']

    # A round whose every trial failed is counted as failed and has no score.
    write_job(jobs / 'down', catalog, {'case-a': None, 'case-b': None})
    down = score(agent, read('down', 1), 'climb')
    assert down.rounds[0].failed == 2 and down.scores['grounded_f1'].mean is None
    write_job(jobs / 'other', catalog, {'case-a': first}, build='o' * 40)
    with pytest.raises(ValueError, match='One build per summary'):
        score(agent, read('r1', 1) + read('other', 2, 'o' * 40), 'climb')
    with pytest.raises(ValueError, match='An oracle summary records no build'):
        score(agent, read('r1', 1, 'oracle'), 'climb')
    with pytest.raises(ValueError, match='is not one pass'):
        read_job_trials(jobs / 'r1', ['case-a'])


def test_batch_rounds_keep_a_crashed_jobs_trials_and_fail_a_round_with_too_many_unscored(workspace):
    half = {'case-a': SCORED['case-a'], 'case-b': None}
    plan = [({'case-a': SCORED['case-a']}, 'die'), (SCORED, 'finish'), (half, 'finish'), (half, 'finish'),
            (SCORED, 'finish-then-crash')]
    jobs = []

    def harbor(command, check):
        assert Path(argument(command, '-c')).name == 'reviewbench.yaml' and argument(command, '-k') == '1'
        rewards, outcome = plan.pop(0)
        jobs.append(argument(command, '--job-name'))
        write_job(Path(argument(command, '-o')) / jobs[-1], Path(argument(command, '-p')), rewards, outcome != 'die')
        if outcome == 'finish-then-crash':
            raise KeyboardInterrupt
    adapter = ReviewRoundAdapter(upstream=workspace, subprocess_run=harbor)
    loaded = settings.load(climb_cases=['case-a', 'case-b'])
    folder = workspace / 'run-root/dev'

    def schedule(planned, limits=loaded, build=PINNED):
        return rounds.schedule_rounds(adapter, limits, build, ['case-a', 'case-b'], 'climb', planned,
                                      workspace / 'run-root', name='dev')
    # The job died with case-a scored: its record is kept, and the round is run again under a new job name.
    with pytest.raises(rounds.IncompleteRoundError, match='Round 1 abandoned'):
        schedule(1)
    assert [record.case_id for record in rounds.load_round_records(folder, 1)] == ['case-a']
    assert schedule(1).status == 'finished'
    assert jobs == ['dev-round-1-attempt-1', 'dev-round-1-attempt-2']
    entry, = json.loads((folder / 'summary.json').read_text())['rounds']
    assert (entry['job_id'], entry['evaluated']) == ('dev-round-1-attempt-2', 2)
    assert [rounds.read_trial_record(folder / ref).case_id for ref in entry['trial_record_refs']] == ['case-a', 'case-b']

    # One unscored trial of two is over the default limit, and within a limit of a half.
    with pytest.raises(rounds.RoundFailedError, match='Round 2 failed .*: 1 of 2 trials unscored'):
        schedule(2)
    assert len(json.loads((folder / 'summary.json').read_text())['rounds']) == 1
    assert schedule(2, SimpleNamespace(agent=loaded.agent, unscored_fraction=0.5)).rounds_completed == 2
    # A job that finished before the loop was killed counts, and is not run again.
    with pytest.raises(KeyboardInterrupt):
        schedule(3)
    assert schedule(3).rounds_completed == 3 and not plan

    # A job folder already there is never reopened, nor a folder another scheduler or build uses.
    (folder / 'jobs/dev-round-4-attempt-1').mkdir()
    with pytest.raises(FileExistsError, match='Refusing to reopen'):
        schedule(4)
    with open(folder / 'lock') as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        with pytest.raises(RuntimeError, match='Another round scheduler holds lock'):
            schedule(3)
    with pytest.raises(ValueError, match='already recorded .* choose a new directory'):
        schedule(3, build=replace(PINNED, build_id='other'))
    for bad in (-0.1, 1.5, True):
        with pytest.raises(ValueError, match='unscored_fraction must be'):
            rounds.unscored_fraction({'unscored_fraction': bad})


class PerCaseAdapter(ReviewRoundAdapter):
    """Runs one case at a time in memory, each at a set cost; the review adapter's own scorer reads the records."""

    round_mode = 'per_case'

    def __init__(self, cost=1.0, on_case=lambda case: None, status='complete'):
        super().__init__()
        self.cost, self.on_case, self.status, self.calls = cost, on_case, status, []

    def run_case(self, agent, build, case, split, round_number, out_dir):
        self.calls.append(case)
        self.on_case(case)
        contract, scored = settings.contract, self.status == 'complete'
        reward = {'rb_schema': 1, **{f'overall.{key}': value for key, value in SCORED['case-a'].items()}}
        return contract.TrialRecord(
            schema_version=contract.SCHEMA_VERSIONS['trial_record'], trial_id=case, run_id='', iteration=0,
            round_number=round_number, stage=split, case_id=case, build_id=build.build_id,
            status=self.status, scored=scored,
            usage=contract.TrialUsage(cost_usd=self.cost, seconds=10.0, tokens=contract.TokenUsage()),
            metrics={}, started_at=None, finished_at=None,
            agent_payload={'side': BUILD, 'reward': reward if scored else None})


def per_case(adapter, root, cases, budget=None, **overrides):
    limits = dict(concurrency=1, trial_retries=0, iteration_max_cost_usd_equiv=100, iteration_max_wall_hours=24,
                  run_max_cost_usd_equiv=500, run_max_wall_hours=48) | overrides
    return rounds.schedule_rounds(adapter, settings.load(climb_cases=cases, **limits), PINNED, cases, 'climb', 1,
                                  root, run_id='run-a', iteration=3, budget=budget)


def names(count):
    return [f'case-{number:02}' for number in range(1, count + 1)]


def test_a_spent_iteration_budget_stops_between_trials_and_a_higher_one_runs_only_the_rest(tmp_path):
    cases, adapter = names(20), PerCaseAdapter(cost=1.0)
    # The trials already on disk count against the next cap.
    for cap in (7, 10):
        stopped = per_case(adapter, tmp_path, cases, iteration_max_cost_usd_equiv=cap)
        assert (stopped.status, stopped.budget_scope, stopped.stop_reason) == ('stopped', 'iteration', 'iteration_cost')
        assert adapter.calls == cases[:cap]
        entry, = json.loads((tmp_path / 'summary.json').read_text())['rounds']
        assert (entry['expected'], entry['missing'], entry['evaluated']) == (20, 20 - cap, cap)
    assert per_case(adapter, tmp_path, cases, iteration_max_cost_usd_equiv=25).status == 'finished'
    assert adapter.calls == cases
    entry, = json.loads((tmp_path / 'summary.json').read_text())['rounds']
    assert (entry['missing'], entry['evaluated']) == (0, 20)


START = datetime(2026, 12, 14, 12, tzinfo=timezone.utc)


@pytest.mark.parametrize('limits, prior, ran, stop', [
    (dict(run_max_cost_usd_equiv=10), dict(run_prior_cost_usd=7), 2, ('run', 'run_cost')),
    (dict(iteration_max_cost_usd_equiv=5), dict(iteration_prior_cost_usd=2), 2, ('iteration', 'iteration_cost')),
    (dict(iteration_max_wall_hours=4), dict(iteration_started_at=START - timedelta(hours=3)), 1,
     ('iteration', 'iteration_wall')),
    (dict(run_max_wall_hours=4), dict(run_started_at=START - timedelta(hours=3)), 1, ('run', 'run_wall')),
], ids=['run-cost', 'iteration-cost', 'iteration-wall', 'run-wall'])
def test_each_budget_counts_what_was_spent_before_the_round(tmp_path, limits, prior, ran, stop):
    # Each trial costs 1.5 and takes two hours.
    adapter = PerCaseAdapter(cost=1.5)
    budget = rounds.BudgetContext(**dict(run_started_at=START, iteration_started_at=START) | prior,
                                  now=lambda: START + timedelta(hours=2 * len(adapter.calls)))
    result = per_case(adapter, tmp_path, names(4), budget, **limits)
    assert result.status == 'stopped' and (result.budget_scope, result.stop_reason) == stop
    assert len(adapter.calls) == ran


def test_a_case_that_raises_is_retried_and_a_round_of_cancelled_cases_fails_and_runs_again(tmp_path):
    raises = ['case-01', 'case-02', 'case-02']

    def on_case(case):
        if case in raises:
            raises.remove(case)
            raise RuntimeError(f'{case} broke')
    adapter = PerCaseAdapter(on_case=on_case)
    with pytest.raises(RuntimeError, match='case-02 broke'):
        per_case(adapter, tmp_path / 'raises', names(2), trial_retries=1)
    assert adapter.calls == ['case-01', 'case-01', 'case-02', 'case-02']
    with pytest.raises(rounds.RoundFailedError, match='2 of 2 trials unscored'):
        per_case(PerCaseAdapter(status='cancelled'), tmp_path / 'cancelled', names(2))
    adapter = PerCaseAdapter()
    assert per_case(adapter, tmp_path / 'cancelled', names(2)).status == 'finished' and adapter.calls == names(2)


def test_an_interrupt_keeps_the_trials_finished_at_once_and_a_resume_runs_only_the_rest(tmp_path):
    cases, armed = names(8), [True]
    # The first two cases wait for each other, so they finish only if they run at the same time.
    both = threading.Barrier(2, timeout=5)

    def on_case(case):
        if case in cases[:2]:
            both.wait()
        if case == 'case-05' and armed:
            armed.clear()
            raise KeyboardInterrupt
    adapter = PerCaseAdapter(on_case=on_case)
    with pytest.raises(KeyboardInterrupt):
        per_case(adapter, tmp_path, cases, concurrency=4)
    kept = {record.case_id: record for record in rounds.load_round_records(tmp_path, 1)}
    assert {'case-01', 'case-02'} <= set(kept) and 'case-05' not in kept
    assert (kept['case-01'].run_id, kept['case-01'].iteration) == ('run-a', 3)
    assert kept['case-01'].agent_payload['reward']['overall.candidate_count'] == 2

    before = len(adapter.calls)
    assert per_case(adapter, tmp_path, cases, concurrency=4).status == 'finished'
    assert sorted(adapter.calls[before:]) == sorted(set(cases) - set(kept))


def test_a_killed_process_loses_no_finished_trial(tmp_path):
    script = (
        'import os, signal, sys, time\n'
        'from pathlib import Path\n'
        'from test_loop_rounds import PerCaseAdapter, names, per_case\n'
        # The kill may land a moment late, so the case waits for it rather than finishing.
        "die = lambda case: case == 'case-04' and (os.kill(os.getpid(), signal.SIGKILL), time.sleep(60))\n"
        'per_case(PerCaseAdapter(on_case=die), Path(sys.argv[1]), names(6))\n')
    root = Path(__file__).resolve().parents[1]
    killed = subprocess.run([sys.executable, '-c', script, str(tmp_path / 'run')], cwd=tmp_path, capture_output=True,
                            text=True, env=os.environ | {'PYTHONPATH': f'{root}{os.pathsep}{root / "tests"}'})
    assert killed.returncode == -signal.SIGKILL, killed.stderr
    adapter = PerCaseAdapter()
    assert per_case(adapter, tmp_path / 'run', names(6)).status == 'finished'
    assert adapter.calls == ['case-04', 'case-05', 'case-06']


def test_the_scheduler_and_review_adapter_write_only_under_their_root(workspace, tmp_path, monkeypatch):
    elsewhere = tmp_path / 'elsewhere'
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)

    def harbor(command, check):
        write_job(Path(argument(command, '-o')) / argument(command, '--job-name'), Path(argument(command, '-p')), SCORED)
    adapter = ReviewRoundAdapter(upstream=workspace, subprocess_run=harbor)
    result = rounds.schedule_rounds(adapter, settings.load(climb_cases=['case-a', 'case-b']), PINNED,
                                    ['case-a', 'case-b'], 'climb', 1, tmp_path / 'root', name='r')
    assert result.summary_path == tmp_path / 'root/r/summary.json' and result.summary_path.is_file()
    assert list(elsewhere.iterdir()) == []
