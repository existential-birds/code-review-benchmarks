"""loop.rounds over job folders written with Harbor's own models, and a stand-in harbor run."""
from datetime import datetime, timezone
import json
from pathlib import Path
import sys
from types import SimpleNamespace
import uuid

import pytest

from harbor.models.agent.context import AgentContext
from harbor.models.job.result import JobResult, JobStats
from harbor.models.task.id import LocalTaskId
from harbor.models.trial.config import TaskConfig, TrialConfig
from harbor.models.trial.result import AgentInfo, ExceptionInfo, TrialResult
from harbor.models.verifier.result import VerifierResult

from adapters.review import slots as review_slots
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
    assert not (workspace / 'artifacts/loop/refused/summary.json').exists()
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
        assert command[command.index('-k') + 1] == '1' and command[command.index('-r') + 1] == '1'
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
        rounds.fcntl.flock(held, rounds.fcntl.LOCK_EX)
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
                                           'judge': 'openai/gpt-6.1-sol', 'reviewer': settings.load()['reviewer'],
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


def test_aacr_rounds_refuse_a_held_out_case_and_a_failed_conversion_leaves_no_catalog(aacr_workspace, monkeypatch):
    from benchmarks.aacr import convert as aacr_convert
    from test_aacr_report import write_job as write_aacr_job
    loaded = settings.load()
    # Every catalog is dev: a held-out case is refused before anything is written, and nothing asks for another split.
    (aacr_workspace / 'held-out.txt').write_text('owner-project-1\nowner-project-3\n')
    with pytest.raises(ValueError, match=r"Unknown AACR task names in the dev set: \['owner-project-3'\]"):
        rounds.run('pinned', aacr_workspace / 'held-out.txt', 1, 'refused', loaded=loaded, benchmark='aacr')
    assert not (aacr_workspace / 'artifacts/loop/refused/catalog').exists()
    with pytest.raises(TypeError):
        rounds.run('pinned', aacr_workspace / 'aacr-cases.txt', 1, 'held-out', loaded=loaded,
                   benchmark='aacr', split='holdout')
    monkeypatch.setattr(sys, 'argv', ['loop.rounds', '--benchmark', 'aacr', '--split', 'holdout', '--build',
                                      'pinned', '--cases', 'aacr-cases.txt', '--rounds', '1', '--name', 'cli'])
    with pytest.raises(SystemExit):
        rounds.main()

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
                            '-o', 'jobs', '-k', '1', '-r', '1', '-n', '2', '--job-name', 'noise-round-1-attempt-1']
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


# ---------------------------------------------------------------------------
# General round scheduler & ReviewRoundAdapter tests (#770)
# ---------------------------------------------------------------------------


def _validate_contract(schema_name: str, instance: dict) -> None:
    from jsonschema import Draft202012Validator, FormatChecker

    schema = settings.contract.load_schema(schema_name)
    normalized = json.loads(json.dumps(instance, allow_nan=False))
    Draft202012Validator(schema, format_checker=FormatChecker()).validate(normalized)


def _agent_settings(
    cases: tuple[str, ...],
    *,
    concurrency: int = 1,
    trial_retries: int = 0,
    iteration_max_cost: float = 100.0,
    iteration_max_wall_hours: float = 24.0,
    run_max_cost: float = 500.0,
    run_max_wall_hours: float = 48.0,
) -> settings.contract.AgentSettings:
    c = settings.contract
    return c.AgentSettings(
        name='toy',
        primary_metric=c.MetricSpec(name='pass_rate', direction='maximize', target_gain=0.05),
        guards=(
            c.GuardSpec(
                name='cost_per_case',
                metric='cost_per_case',
                direction='minimize',
                margin_kind='ratio',
                margin_value=1.25,
            ),
        ),
        slots=(c.SlotSpec(role='solver', comparable=True, config={'model': 'toy-1'}),),
        budgets=c.BudgetsSpec(
            rounds_max=3,
            iteration_max_cost_usd_equiv=iteration_max_cost,
            iteration_max_wall_hours=iteration_max_wall_hours,
            run_max_iterations=10,
            run_max_cost_usd_equiv=run_max_cost,
            run_max_wall_hours=run_max_wall_hours,
            plateau_iterations=3,
            invalid_streak_stop=2,
            limit_backoff_minutes=1.0,
            max_unmerged_winners=1,
            concurrency=concurrency,
            trial_retries=trial_retries,
        ),
        splits=c.SplitsSpec(
            climb_cases=cases,
            check_cases=cases,
            corpus_version='toy-v1',
            min_matched_fraction=0.8,
            holdout_rounds=2,
            holdout_max_uses=5,
            baseline_max_age_days=7.0,
            keep_rejected_jobs=1,
            futility_stop=True,
            accept_z=2.0,
        ),
        stage_names=('solve',),
        harness=c.HarnessSpec(
            layout='in_repo_dir',
            location='toy/harness',
            baseline_commit='a' * 40,
            editable_paths=('toy/harness/',),
            protected_paths=('toy/tests/',),
            max_diff_files=5,
            max_diff_lines=200,
            gate_timeout_seconds=60,
        ),
        records_dataset='existentialbirds/loop-runs-toy',
        noise_record_path='toy/noise.json',
    )


class _FakePerCaseAdapter:
    round_mode = 'per_case'

    def __init__(self, *, cost_per_trial: float = 1.0, on_case=None) -> None:
        self.cost_per_trial = cost_per_trial
        self.on_case = on_case
        self.calls: list[tuple[int, str]] = []
        self._lock = __import__('threading').Lock()

    def run_case(self, agent_settings, build_result, case_id, split, round_number, out_dir):
        with self._lock:
            self.calls.append((round_number, case_id))
        if self.on_case is not None:
            self.on_case(round_number, case_id, out_dir)
        c = settings.contract
        return c.TrialRecord(
            schema_version=c.SCHEMA_VERSIONS['trial_record'],
            trial_id=f'trial-{round_number}-{case_id}',
            run_id='placeholder',
            iteration=0,
            round_number=round_number,
            stage=split,
            case_id=case_id,
            build_id=build_result.build_id,
            status='complete',
            scored=True,
            usage=c.TrialUsage(
                cost_usd=self.cost_per_trial,
                seconds=10.0,
                tokens=c.TokenUsage(input_tokens=50, cache_tokens=10, output_tokens=20, total_tokens=70),
            ),
            metrics={'pass_rate': 1.0},
            started_at='2026-12-14T18:00:00+00:00',
            finished_at='2026-12-14T18:00:10+00:00',
            agent_payload={'opaque_nested': {'case': case_id, 'raw_score': 1}, 'note': 'untouched'},
        )

    def score_trial_records(self, agent_settings, records, split):
        c = settings.contract
        expected = list(agent_settings.splits.climb_cases)
        by_round: dict[int, list[c.TrialRecord]] = {}
        for rec in records:
            assert rec.agent_payload['note'] == 'untouched'
            by_round.setdefault(rec.round_number, []).append(rec)
        round_entries = []
        for rnum in sorted(by_round):
            recs = sorted(by_round[rnum], key=lambda r: r.case_id)
            evaluated = sum(1 for r in recs if r.scored)
            costs = [r.usage.cost_usd for r in recs if r.usage.cost_usd is not None]
            rate = sum(float(r.metrics['pass_rate'] or 0.0) for r in recs if r.scored) / evaluated if evaluated else None
            round_entries.append(
                c.RoundEntry(
                    round_number=rnum,
                    job_id=f'toy-round-{rnum}',
                    expected=len(expected),
                    missing=len(expected) - len(recs),
                    evaluated=evaluated,
                    failed=len(recs) - evaluated,
                    incomplete=0,
                    completed_empty=0,
                    elapsed_seconds=sum(r.usage.seconds or 0.0 for r in recs),
                    cost_usd=sum(costs) if costs else None,
                    cost_trials=len(costs),
                    tokens=c.TokenUsage(
                        input_tokens=sum(r.usage.tokens.input_tokens for r in recs),
                        cache_tokens=sum(r.usage.tokens.cache_tokens for r in recs),
                        output_tokens=sum(r.usage.tokens.output_tokens for r in recs),
                        total_tokens=sum(r.usage.tokens.total_tokens for r in recs),
                    ),
                    metrics={'pass_rate': rate},
                )
            )
        rates = [e.metrics['pass_rate'] for e in round_entries if e.metrics['pass_rate'] is not None]
        mean = sum(rates) / len(rates) if rates else None
        cases_map = {}
        for cid in expected:
            cases_map[cid] = tuple(
                {'passed': 1}
                if any(r.case_id == cid and r.scored for r in by_round[rnum])
                else None
                for rnum in sorted(by_round)
            )
        return c.RoundSummary(
            schema_version=c.SCHEMA_VERSIONS['round_summary'],
            agent=agent_settings.name,
            split=split,
            build_id=records[0].build_id,
            comparable_slots=agent_settings.comparable_slots(),
            corpus_version=agent_settings.splits.corpus_version,
            rounds=tuple(round_entries),
            scores={'pass_rate': c.MetricSpread(defined_rounds=len(rates), mean=mean, stddev=None)},
            cases=cases_map,
        )


def test_loop_rounds_imports_nothing_from_benchmarks_or_adapters() -> None:
    import ast

    tree = ast.parse((Path(__file__).resolve().parents[1] / 'loop/rounds.py').read_text(encoding='utf-8'))
    imported: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.append(node.module)
    assert not [name for name in imported if name.startswith(('benchmarks', 'adapters'))]


def test_review_adapter_reproduces_summary_rounds_scores_and_cases_from_harbor_fixture(tmp_path) -> None:
    from dataclasses import asdict

    from adapters.review.rounds import ReviewRoundAdapter, read_job_trials

    catalog = tmp_path / 'catalog'
    write_catalog(catalog, ['case-a', 'case-b'])
    first, second = counts(4, 2, 2, 1, 4, 2), counts(6, 4, 1, 0, 6, 1)
    r1_dir, r2_dir = tmp_path / 'jobs/r1', tmp_path / 'jobs/r2'
    write_job(r1_dir, catalog, {'case-a': first, 'case-b': second})
    write_job(r2_dir, catalog, {'case-a': second, 'case-b': None})

    legacy = rounds.summarise(catalog, ['r1', 'r2'], jobs_dir=tmp_path / 'jobs')
    loaded = settings.load(climb_cases=['case-a', 'case-b'])
    records = (
        read_job_trials(r1_dir, ['case-a', 'case-b'], run_id='fixture', round_number=1, build_id=BUILD)
        + read_job_trials(r2_dir, ['case-a', 'case-b'], run_id='fixture', round_number=2, build_id=BUILD)
    )
    for record in records:
        _validate_contract('trial_record', asdict(record))

    summary = ReviewRoundAdapter().score_trial_records(loaded.agent, records, 'climb')
    _validate_contract('round_summary', asdict(summary))

    assert summary.build_id == legacy['side'] == BUILD
    assert len(summary.rounds) == len(legacy['rounds']) == 2
    for new_round, old_round in zip(summary.rounds, legacy['rounds'], strict=True):
        assert new_round.round_number == old_round['round']
        assert new_round.job_id == old_round['job']
        for field_name in (
            'expected', 'missing', 'evaluated', 'failed', 'incomplete',
            'completed_empty', 'elapsed_seconds', 'cost_usd', 'cost_trials',
        ):
            assert getattr(new_round, field_name) == old_round[field_name]
        assert new_round.tokens.input_tokens == (old_round['n_input_tokens'] or 0)
        assert new_round.tokens.cache_tokens == (old_round['n_cache_tokens'] or 0)
        assert new_round.tokens.output_tokens == (old_round['n_output_tokens'] or 0)
        for metric_name in ('findings_sent', 'unmatched_judged_wrong', 'omitted_findings', *rounds.METRICS):
            assert new_round.metrics[metric_name] == pytest.approx(old_round[metric_name])
    assert set(summary.scores) == set(legacy['scores'])
    for metric_name, spread_val in summary.scores.items():
        assert asdict(spread_val) == pytest.approx(legacy['scores'][metric_name])
    assert {
        case: [dict(entry) if entry is not None else None for entry in entries]
        for case, entries in summary.cases.items()
    } == legacy['cases']

    # All-failed round and mixed-build validation match legacy behaviour.
    down_dir = tmp_path / 'jobs/down'
    write_job(down_dir, catalog, {'case-a': None, 'case-b': None})
    down_records = read_job_trials(down_dir, ['case-a', 'case-b'], run_id='fixture', round_number=1, build_id='pinned')
    down_summary = ReviewRoundAdapter().score_trial_records(loaded.agent, down_records, 'climb')
    _validate_contract('round_summary', asdict(down_summary))
    assert down_summary.rounds[0].failed == 2 and down_summary.scores['grounded_f1'].mean is None

    other_dir = tmp_path / 'jobs/other'
    write_job(other_dir, catalog, {'case-a': first}, build='o' * 40)
    other_records = read_job_trials(other_dir, ['case-a', 'case-b'], run_id='fixture', round_number=2, build_id='o' * 40)
    with pytest.raises(ValueError, match='One build per summary'):
        ReviewRoundAdapter().score_trial_records(loaded.agent, [*records[:2], *other_records], 'climb')


def test_review_adapter_batch_mode_with_fake_harbor_and_unscored_setting(workspace, monkeypatch) -> None:
    from dataclasses import asdict

    from adapters.review.rounds import ReviewRoundAdapter

    plan = ['crash', 'finish', 'too-many-unscored', 'half-unscored']
    calls: list[list[str]] = []

    def fake_harbor(command, check=False):
        calls.append(command)
        job_name = argument(command, '--job-name')
        jobs_dir = Path(argument(command, '-o'))
        catalog = Path(argument(command, '-p'))
        outcome = plan.pop(0)
        if outcome == 'crash':
            # Only case-a finished before Harbor crashed; job result.json is unfinished.
            write_job(jobs_dir / job_name, catalog, {'case-a': SCORED['case-a']}, finished=False)
            return
        if outcome == 'too-many-unscored':
            write_job(jobs_dir / job_name, catalog, {'case-a': SCORED['case-a'], 'case-b': None}, finished=True)
            return
        if outcome == 'half-unscored':
            write_job(jobs_dir / job_name, catalog, {'case-a': SCORED['case-a'], 'case-b': None}, finished=True)
            return
        write_job(jobs_dir / job_name, catalog, SCORED, finished=True)

    loaded = settings.load(climb_cases=['case-a', 'case-b'])
    adapter = ReviewRoundAdapter(upstream=workspace, subprocess_run=fake_harbor, run_id='batch-run', iteration=1)
    build_res = settings.contract.BuildResult(build_id='pinned', commit=BUILD, harness_layout='external_repo', artifacts=())
    run_root = workspace / 'run-root'

    # Attempt 1 crashes mid-job: case-a's finished trial record is preserved, job is marked abandoned.
    with pytest.raises(rounds.IncompleteRoundError, match='Round 1 abandoned'):
        rounds.schedule_rounds(adapter, loaded, build_res, ['case-a', 'case-b'], 'climb', 1, run_root, name='dev')
    assert (run_root / 'dev/trials/round-1/case-a.json').is_file()
    assert not (run_root / 'dev/trials/round-1/case-b.json').exists()

    # Resume runs -attempt-2, never reopens -attempt-1, and writes schema-valid summary.json.
    result = rounds.schedule_rounds(adapter, loaded, build_res, ['case-a', 'case-b'], 'climb', 1, run_root, name='dev')
    assert result.status == 'finished'
    assert [argument(cmd, '--job-name') for cmd in calls] == ['dev-round-1-attempt-1', 'dev-round-1-attempt-2']
    summary_json = json.loads((run_root / 'dev/summary.json').read_text(encoding='utf-8'))
    _validate_contract('round_summary', summary_json)
    assert summary_json['rounds'][0]['job_id'] == 'dev-round-1-attempt-2'
    assert summary_json['rounds'][0]['trial_record_refs'] == [
        'trials/round-1/case-a.json',
        'trials/round-1/case-b.json',
    ]
    _validate_contract('trial_record', asdict(rounds.read_trial_record(run_root / 'dev/trials/round-1/case-b.json')))

    # Default unscored_fraction (0.2) rejects a 50%-unscored round; custom setting (0.5) allows it.
    assert rounds.unscored_fraction(loaded) == 0.2
    with pytest.raises(rounds.RoundFailedError, match='Round 2 failed'):
        rounds.schedule_rounds(adapter, loaded, build_res, ['case-a', 'case-b'], 'climb', 2, run_root, name='dev')
    relaxed = SimpleNamespace(agent=loaded.agent, splits=loaded.splits, budgets=loaded.budgets, unscored_fraction=0.5)
    assert rounds.unscored_fraction(relaxed) == 0.5
    res2 = rounds.schedule_rounds(adapter, relaxed, build_res, ['case-a', 'case-b'], 'climb', 2, run_root, name='dev')
    assert res2.status == 'finished' and res2.rounds_completed == 2
    for bad in (-0.1, 1.5, True):
        with pytest.raises(ValueError, match='unscored_fraction'):
            rounds.unscored_fraction({'unscored_fraction': bad})


def test_per_case_budget_cap_stops_at_7_of_20_and_resumes_other_13_without_reruns(tmp_path) -> None:
    from dataclasses import asdict

    cases = tuple(f'case-{idx:02d}' for idx in range(1, 21))
    build_res = settings.contract.BuildResult(build_id='b' * 40, commit='b' * 40, harness_layout='in_repo_dir', artifacts=())
    adapter = _FakePerCaseAdapter(cost_per_trial=1.0)
    run_root = tmp_path / 'run-root'

    capped_settings = _agent_settings(cases, concurrency=1, iteration_max_cost=7.0, run_max_cost=50.0)
    stopped = rounds.schedule_rounds(
        adapter,
        capped_settings,
        build_res,
        cases,
        'climb',
        1,
        run_root,
        run_id='toy-run',
        iteration=1,
        mode='per_case',
    )
    assert stopped.status == 'stopped'
    assert stopped.budget_scope == 'iteration'
    assert stopped.stop_reason == 'iteration_cost'
    assert len(adapter.calls) == 7
    assert len(stopped.trial_records) == 7
    persisted = rounds.load_round_records(run_root, 1)
    assert [r.case_id for r in persisted] == list(cases[:7])
    for rec in persisted:
        _validate_contract('trial_record', asdict(rec))
    summary_data = json.loads((run_root / 'summary.json').read_text(encoding='utf-8'))
    _validate_contract('round_summary', summary_data)
    assert summary_data['rounds'][0]['expected'] == 20
    assert summary_data['rounds'][0]['missing'] == 13
    assert summary_data['rounds'][0]['evaluated'] == 7

    # Resuming with a higher cap runs only the other 13 trials and none twice.
    higher_settings = _agent_settings(cases, concurrency=1, iteration_max_cost=25.0, run_max_cost=50.0)
    resumed = rounds.schedule_rounds(
        adapter,
        higher_settings,
        build_res,
        cases,
        'climb',
        1,
        run_root,
        run_id='toy-run',
        iteration=1,
        mode='per_case',
    )
    assert resumed.status == 'finished'
    assert resumed.rounds_completed == 1
    assert len(adapter.calls) == 20
    assert [cid for _, cid in adapter.calls] == list(cases)
    assert len(set(adapter.calls)) == 20
    final_summary = json.loads((run_root / 'summary.json').read_text(encoding='utf-8'))
    _validate_contract('round_summary', final_summary)
    assert final_summary['rounds'][0]['missing'] == 0
    assert final_summary['rounds'][0]['evaluated'] == 20


def test_per_case_run_cost_and_wall_budget_enforcement(tmp_path) -> None:
    from datetime import timedelta

    cases = ('c1', 'c2', 'c3', 'c4')
    build_res = settings.contract.BuildResult(build_id='b' * 40, commit='b' * 40, harness_layout='in_repo_dir', artifacts=())

    # Run cost cap hit with prior spend + 2 trials.
    adapter_cost = _FakePerCaseAdapter(cost_per_trial=1.5)
    agent_cost = _agent_settings(cases, concurrency=1, iteration_max_cost=100.0, run_max_cost=10.0)
    res_cost = rounds.schedule_rounds(
        adapter_cost,
        agent_cost,
        build_res,
        cases,
        'climb',
        1,
        tmp_path / 'run-cost',
        budget=rounds.BudgetContext(run_prior_cost_usd=7.0),
    )
    assert res_cost.status == 'stopped'
    assert res_cost.budget_scope == 'run' and res_cost.stop_reason == 'run_cost'
    assert len(adapter_cost.calls) == 2

    # Iteration wall-hour cap hit after 1 trial via deterministic clock.
    base_time = datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc)
    clock_state = {'hours': 0.0}
    adapter_wall = _FakePerCaseAdapter(
        cost_per_trial=0.5,
        on_case=lambda *_: clock_state.__setitem__('hours', clock_state['hours'] + 2.0),
    )
    agent_wall = _agent_settings(cases, concurrency=1, iteration_max_wall_hours=1.5, run_max_wall_hours=10.0)
    res_wall = rounds.schedule_rounds(
        adapter_wall,
        agent_wall,
        build_res,
        cases,
        'climb',
        1,
        tmp_path / 'iter-wall',
        budget=rounds.BudgetContext(
            iteration_started_at=base_time,
            run_started_at=base_time,
            now=lambda: base_time + timedelta(hours=clock_state['hours']),
        ),
    )
    assert res_wall.status == 'stopped'
    assert res_wall.budget_scope == 'iteration' and res_wall.stop_reason == 'iteration_wall'
    assert len(adapter_wall.calls) == 1

    # Run wall-hour cap hit immediately when run_started_at already reached run_max_wall_hours.
    adapter_run_wall = _FakePerCaseAdapter(cost_per_trial=0.5)
    agent_run_wall = _agent_settings(cases, concurrency=1, iteration_max_wall_hours=10.0, run_max_wall_hours=4.0)
    res_run_wall = rounds.schedule_rounds(
        adapter_run_wall,
        agent_run_wall,
        build_res,
        cases,
        'climb',
        1,
        tmp_path / 'run-wall',
        budget=rounds.BudgetContext(
            run_started_at=base_time,
            iteration_started_at=base_time + timedelta(hours=4),
            now=lambda: base_time + timedelta(hours=4),
        ),
    )
    assert res_run_wall.status == 'stopped'
    assert res_run_wall.budget_scope == 'run' and res_run_wall.stop_reason == 'run_wall'
    assert len(adapter_run_wall.calls) == 0


def test_per_case_worker_pool_concurrency_and_mid_round_interruption_preserves_trials(tmp_path) -> None:
    import threading

    cases = tuple(f'case-{idx:02d}' for idx in range(1, 9))
    build_res = settings.contract.BuildResult(build_id='b' * 40, commit='b' * 40, harness_layout='in_repo_dir', artifacts=())
    agent = _agent_settings(cases, concurrency=4, trial_retries=0)
    run_root = tmp_path / 'concurrent-run'

    # Prove multiple workers run concurrently, and interrupt mid-round after 2 trials meet at barrier.
    state_lock = threading.Lock()
    active_workers = 0
    max_active = 0
    barrier = threading.Barrier(2, timeout=5.0)
    crash_once = {'armed': True}

    def on_case(round_number, case_id, out_dir):
        nonlocal active_workers, max_active
        with state_lock:
            active_workers += 1
            max_active = max(max_active, active_workers)
        try:
            if case_id in ('case-01', 'case-02'):
                barrier.wait()
            if case_id == 'case-05' and crash_once['armed']:
                crash_once['armed'] = False
                raise KeyboardInterrupt('simulated SIGINT mid-round')
        finally:
            with state_lock:
                active_workers -= 1

    adapter = _FakePerCaseAdapter(on_case=on_case)
    with pytest.raises(KeyboardInterrupt):
        rounds.schedule_rounds(adapter, agent, build_res, cases, 'climb', 1, run_root)

    assert max_active >= 2
    persisted_before_resume = rounds.load_round_records(run_root, 1)
    finished_cases = {rec.case_id for rec in persisted_before_resume}
    assert 'case-01' in finished_cases and 'case-02' in finished_cases
    assert 'case-05' not in finished_cases
    for rec in persisted_before_resume:
        assert rec.agent_payload == {'opaque_nested': {'case': rec.case_id, 'raw_score': 1}, 'note': 'untouched'}

    # Resume runs only unfinished cases; already-persisted cases never rerun.
    calls_before = list(adapter.calls)
    resumed = rounds.schedule_rounds(adapter, agent, build_res, cases, 'climb', 1, run_root)
    assert resumed.status == 'finished'
    rerun_cases = {cid for _, cid in adapter.calls[len(calls_before):]}
    assert not (rerun_cases & finished_cases)
    assert len(rounds.load_round_records(run_root, 1)) == len(cases)


def test_per_case_sigkill_mid_round_loses_no_finished_trial_record(tmp_path) -> None:
    import subprocess
    import time

    cases = tuple(f'case-{idx:02d}' for idx in range(1, 7))
    run_root = tmp_path / 'killed-run'
    script = tmp_path / 'worker_driver.py'
    script.write_text(
        f'''
import time
from pathlib import Path
from loop import contract, rounds

cases = {cases!r}
c = contract
agent = c.AgentSettings(
    name='toy',
    primary_metric=c.MetricSpec(name='pass_rate', direction='maximize', target_gain=0.05),
    guards=(c.GuardSpec(name='g', metric='cost_per_case', direction='minimize', margin_kind='ratio', margin_value=2.0),),
    slots=(c.SlotSpec(role='solver', comparable=True, config={{'model': 'toy-1'}}),),
    budgets=c.BudgetsSpec(
        rounds_max=1, iteration_max_cost_usd_equiv=100.0, iteration_max_wall_hours=24.0,
        run_max_iterations=5, run_max_cost_usd_equiv=100.0, run_max_wall_hours=24.0,
        plateau_iterations=2, invalid_streak_stop=2, limit_backoff_minutes=1.0,
        max_unmerged_winners=1, concurrency=1, trial_retries=0,
    ),
    splits=c.SplitsSpec(
        climb_cases=cases, check_cases=cases, corpus_version='toy-v1', min_matched_fraction=0.8,
        holdout_rounds=2, holdout_max_uses=5, baseline_max_age_days=7.0, keep_rejected_jobs=1,
        futility_stop=True, accept_z=2.0,
    ),
    stage_names=('solve',),
    harness=c.HarnessSpec(
        layout='in_repo_dir', location='toy', baseline_commit='a'*40, editable_paths=('toy/',),
        protected_paths=(), max_diff_files=5, max_diff_lines=100, gate_timeout_seconds=30,
    ),
    records_dataset='existentialbirds/loop-runs-toy',
    noise_record_path='toy/noise.json',
)

class Adapter:
    round_mode = 'per_case'
    def run_case(self, agent_settings, build_result, case_id, split, round_number, out_dir):
        if case_id == 'case-04':
            time.sleep(30)
        return c.TrialRecord(
            schema_version=c.SCHEMA_VERSIONS['trial_record'],
            trial_id=f't-{{case_id}}', run_id='r', iteration=0, round_number=round_number,
            stage=split, case_id=case_id, build_id=build_result.build_id, status='complete', scored=True,
            usage=c.TrialUsage(cost_usd=1.0, seconds=1.0, tokens=c.TokenUsage()),
            metrics={{'pass_rate': 1.0}}, started_at='2026-12-14T18:00:00+00:00',
            finished_at='2026-12-14T18:00:01+00:00', agent_payload={{'case': case_id, 'note': 'untouched'}},
        )
    def score_trial_records(self, agent_settings, records, split):
        raise AssertionError('unexpected score during interrupted run')

build_res = c.BuildResult(build_id='b'*40, commit='b'*40, harness_layout='in_repo_dir', artifacts=())
rounds.schedule_rounds(Adapter(), agent, build_res, cases, 'climb', 1, Path({str(run_root)!r}))
''',
        encoding='utf-8',
    )

    repo_root = Path(__file__).resolve().parents[1]
    proc = subprocess.Popen(
        [sys.executable, str(script)],
        cwd=tmp_path,
        env={**__import__('os').environ, 'PYTHONPATH': str(repo_root)},
    )
    try:
        trials_dir = run_root / 'trials/round-1'
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            if trials_dir.is_dir() and len([p for p in trials_dir.glob('*.json') if not p.name.startswith('.')]) >= 3:
                break
            time.sleep(0.02)
        else:
            pytest.fail('Timed out waiting for 3 persisted trial records before SIGKILL')
        proc.kill()
        proc.wait(timeout=5.0)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5.0)

    persisted = rounds.load_round_records(run_root, 1)
    assert [r.case_id for r in persisted] == ['case-01', 'case-02', 'case-03']

    # Resuming after SIGKILL runs only the 3 unfinished cases and completes the round.
    adapter = _FakePerCaseAdapter()
    agent = _agent_settings(cases, concurrency=1, trial_retries=0)
    build_res = settings.contract.BuildResult(build_id='b' * 40, commit='b' * 40, harness_layout='in_repo_dir', artifacts=())
    resumed = rounds.schedule_rounds(adapter, agent, build_res, cases, 'climb', 1, run_root)
    assert resumed.status == 'finished'
    assert [cid for _, cid in adapter.calls] == ['case-04', 'case-05', 'case-06']
    assert len(rounds.load_round_records(run_root, 1)) == 6


def test_round_scheduler_and_review_adapter_work_from_another_cwd(workspace, tmp_path, monkeypatch) -> None:
    import subprocess

    from adapters.review.rounds import ReviewRoundAdapter

    other_cwd = tmp_path / 'elsewhere'
    other_cwd.mkdir()
    monkeypatch.chdir(other_cwd)

    run_root = tmp_path / 'explicit-root'
    loaded = settings.load(climb_cases=['case-a', 'case-b'])
    build_res = settings.contract.BuildResult(build_id='pinned', commit=BUILD, harness_layout='external_repo', artifacts=())

    def fake_harbor(command, check=False):
        write_job(
            Path(argument(command, '-o')) / argument(command, '--job-name'),
            Path(argument(command, '-p')),
            SCORED,
        )

    adapter = ReviewRoundAdapter(upstream=workspace, subprocess_run=fake_harbor, run_id='cwd-test')
    result = rounds.schedule_rounds(adapter, loaded, build_res, ['case-a', 'case-b'], 'climb', 1, run_root, name='r')
    assert result.status == 'finished'
    assert (run_root / 'r/summary.json').is_file()
    assert (run_root / 'r/trials/round-1/case-a.json').is_file()
    assert list(other_cwd.iterdir()) == []

    # Also invoke pytest in a subprocess whose CWD is an unrelated directory outside the repo.
    repo_root = Path(__file__).resolve().parents[1]
    proc = subprocess.run(
        [
            sys.executable,
            '-m',
            'pytest',
            str(repo_root / 'tests/test_loop_rounds.py'),
            '-k',
            'test_per_case_budget_cap_stops_at_7_of_20',
            '-q',
        ],
        cwd=other_cwd,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert list(other_cwd.iterdir()) == []

