"""Pooled ReviewBench counts through Harbor's actual custom-metric subprocess, and
the same rewards round by round from the job results Harbor writes."""
from datetime import datetime, timezone
import json
from pathlib import Path
import shutil
import uuid

import pytest

from harbor.metrics.uv_script import UvScript
from harbor.models.agent.context import AgentContext
from harbor.models.job.result import JobResult, JobStats
from harbor.models.task.id import LocalTaskId
from harbor.models.trial.config import TaskConfig, TrialConfig
from harbor.models.trial.result import AgentInfo, ExceptionInfo, StepResult, TrialResult
from harbor.models.verifier.result import VerifierResult

from benchmarks.reviewbench.metric import compute
from benchmarks.reviewbench.report import report

SCRIPT = Path(__file__).resolve().parents[1] / 'benchmarks/reviewbench/metric.py'


def counts(candidates, matched, matched_tp, unmatched_tp, golden_tp, covered):
    return dict(candidate_count=candidates, golden_tp_count=golden_tp, matched_count=matched,
                matched_tp_count=matched_tp, unmatched_count=candidates - matched,
                unmatched_tp_count=unmatched_tp, unmatched_fp_count=candidates - matched - unmatched_tp,
                golden_covered_count=covered)


def reward(overall, **strata):
    """A verifier reward as ReviewBench's rewards.ts writes it."""
    groups = {'overall': overall, **{prefix.replace('__', '.'): value for prefix, value in strata.items()}}
    return {'rb_schema': 1, 'rb_task': 1, 'rb_evaluation': 2,
            **{f'{prefix}.{key}': value for prefix, group in groups.items() for key, value in group.items()}}


def test_harbor_metric_pools_scored_trials_and_counts_missing_ones(tmp_path, monkeypatch):
    # A different cwd exercises script imports, not an installed copy of this repo.
    monkeypatch.chdir(tmp_path)
    result = UvScript(SCRIPT).compute([
        reward(counts(4, 2, 2, 1, 4, 2), by_severity__high=counts(1, 1, 1, 0, 2, 1)),
        reward(counts(6, 4, 1, 0, 6, 1), by_severity__high=counts(1, 0, 0, 0, 2, 0)),
        None,
    ])
    assert result['total_trials'] == 3 and result['scored_trials'] == 2 and result['missing_trials'] == 1
    assert result['candidate_count'] == 10 and result['golden_tp_count'] == 10
    # Pooled counts, not an average of per-trial ratios (which would give 0.625).
    assert result['grounded_precision'] == pytest.approx(3 / 6)
    assert result['grounded_recall'] == pytest.approx(3 / 10)
    assert result['augmented_precision'] == pytest.approx(4 / 10)
    assert result['augmented_recall'] == pytest.approx(4 / 11)
    assert result['grounded_f1'] == pytest.approx(2 * .5 * .3 / .8)
    assert result['augmented_f1'] == pytest.approx(8 / 21)
    assert result['by_severity.high.grounded_recall'] == pytest.approx(1 / 4)


FIRST, SECOND, EMPTY = counts(4, 2, 2, 1, 4, 2), counts(6, 4, 1, 0, 6, 1), counts(0, 0, 0, 0, 4, 0)
PINNED, CANDIDATE, OTHER = 'p' * 40, 'c' * 40, 'd' * 40
RAISED = ExceptionInfo.from_exception(TimeoutError())
# Harbor's own pooled metric for a job, which a report repeats as it is.
METRIC = {'grounded_precision': .5}


@pytest.fixture
def catalog(tmp_path):
    for number, name in enumerate(('pr-a', 'pr-b'), 1):
        (tmp_path / 'catalog' / name / 'tests').mkdir(parents=True)
        (tmp_path / 'catalog' / name / 'tests/task.json').write_text(json.dumps({'task_id': number, 'evaluation_id': 2}))
    (tmp_path / 'catalog/catalog.json').write_text(json.dumps({
        'reviewbench_revision': 'r', 'split': 'test', 'judge': 'j', 'tasks': ['pr-a', 'pr-b']}))
    return tmp_path / 'catalog'


def write_job(catalog, name, build, rewards, cost=False, **failure):
    """A job as Harbor's own models write it, with the review's record in each trial's agent logs.

    ``failure`` replaces fields of the trial for pr-b; with ``cost`` each scored review reports an estimate.
    """
    job, trials = catalog.parent / name, []
    for task, overall in rewards.items():
        trial = TrialResult(**dict(
            task_name=task, trial_name=f'{task}__{name}', trial_uri='', task_checksum='',
            task_id=LocalTaskId(path=catalog / task), config=TrialConfig(task=TaskConfig(path=catalog / task)),
            agent_info=AgentInfo(name='daydream', version='0.35.0'), agent_result=AgentContext(n_input_tokens=120),
            verifier_result=overall and VerifierResult(rewards=dict(reward(overall), rb_task=int(task == 'pr-b') + 1)),
            finished_at=datetime.now(timezone.utc), verifier_environment_mode='separate')
            | (failure if task == 'pr-b' else {}))
        trials.append(trial)
        folder = job / trial.trial_name
        (folder / 'agent').mkdir(parents=True)
        (folder / 'result.json').write_text(trial.model_dump_json())
        (folder / 'agent/execution.json').write_text(json.dumps({
            'status': 'incomplete' if not overall else 'completed_empty' if overall is EMPTY else 'complete',
            'omitted_findings': 2 if task == 'pr-a' else 0, 'elapsed_seconds': 10 if task == 'pr-a' else 5,
            'usage': {'cost_usd': .5} if cost and overall else {}, 'build': {'source_commit': build}}))
    stats = JobStats.from_trial_results(trials)
    for group in stats.evals.values():
        group.metrics = [METRIC]
    (job / 'result.json').write_text(JobResult(
        id=uuid.uuid4(), started_at=datetime.now(timezone.utc), n_total_trials=len(trials),
        stats=stats).model_dump_json(exclude={'trial_results'}))
    return job


def test_each_side_gets_reviewbenchs_round_metric_and_the_cases_every_job_scored(catalog):
    pinned = [write_job(catalog, 'pinned-1', PINNED, {'pr-a': FIRST, 'pr-b': SECOND}),
              write_job(catalog, 'pinned-2', PINNED, {'pr-a': SECOND, 'pr-b': FIRST})]
    candidate = [write_job(catalog, 'candidate-1', CANDIDATE, {'pr-a': FIRST, 'pr-b': SECOND}, cost=True),
                 write_job(catalog, 'candidate-2', CANDIDATE, {'pr-a': FIRST, 'pr-b': None}, cost=True)]
    other = [write_job(catalog, 'other-1', OTHER, {'pr-a': EMPTY, 'pr-b': FIRST}, cost=True, exception_info=RAISED)]
    compared = report(catalog, [pinned, candidate, other])
    assert compared['catalog'] == {'reviewbench_revision': 'r', 'split': 'test', 'judge': 'j'}
    # A side is the Daydream build its trials recorded, and each block names its review cases.
    whole, broken, single = (compared['sides'][side] for side in (PINNED, CANDIDATE, OTHER))
    assert {name: block['tasks'] for name, block in compared['blocks'].items()} == {
        'all': ['pr-a', 'pr-b'], 'matched': ['pr-a']}
    # ReviewBench's own round metric: each complete round, then its mean over the rounds.
    assert whole['all']['complete'] == 1 and whole['all']['completed_rounds'] == 2
    assert whole['all']['round.1.micro.overall.grounded_precision'] == pytest.approx(3 / 6)
    assert whole['all']['round.1.macro.overall.grounded_precision'] == pytest.approx((2 / 2 + 1 / 4) / 2)
    assert whole['all']['summary.micro.overall.grounded_recall.mean'] == pytest.approx(3 / 10)
    assert whole['all']['summary.micro.overall.grounded_recall.defined_rounds'] == 2
    assert whole['rounds'][0] | {'trials': None} == {
        'job': 'pinned-1', 'expected': 2, 'missing': 0, 'produced': 2, 'completed_empty': 0, 'incomplete': 0,
        'failed': 0, 'evaluated': 2, 'conversion_limited': 1, 'omitted_findings': 2,
        'elapsed_seconds': 15, 'cost_usd': None, 'cost_trials': 0, 'trials': None,
        # Harbor's own totals and pooled metric for the job, as it wrote them.
        'harbor': {'n_completed_trials': 2, 'n_errored_trials': 0, 'n_cancelled_trials': 0, 'n_input_tokens': 240,
                   'n_cache_tokens': None, 'n_output_tokens': None, 'metrics': [METRIC]}}
    assert whole['rounds'][0]['trials'][0] == {
        'task': 'pr-a', 'trial': 'pr-a__pinned-1', 'status': 'complete', 'exception': None,
        'reward': dict(reward(FIRST), rb_task=1), 'ratios': {
            'grounded_precision': 1, 'grounded_recall': 2 / 4, 'augmented_precision': 3 / 4,
            'augmented_recall': 3 / 5, 'novel_tp_yield': 1 / 4},
        'omitted_findings': 2, 'elapsed_seconds': 10, 'usage': {}, 'side': PINNED}
    # One trial without a score withholds that round's ratios and every average. The cost
    # sum says how many trials reported one, so a partial sum can't read as the round's total.
    assert broken['all']['complete'] == 0 and broken['all']['failed_trials'] == 1
    assert 'round.1.micro.overall.grounded_precision' in broken['all']
    assert not [key for key in broken['all'] if key.startswith(('summary.', 'round.2.micro', 'round.2.macro'))]
    assert broken['rounds'][1] | {'trials': None, 'harbor': None} == {
        'job': 'candidate-2', 'expected': 2, 'missing': 0, 'produced': 1, 'completed_empty': 0, 'incomplete': 1,
        'failed': 0, 'evaluated': 1, 'conversion_limited': 1, 'omitted_findings': 2,
        'elapsed_seconds': 15, 'cost_usd': .5, 'cost_trials': 1, 'trials': None, 'harbor': None}
    assert broken['rounds'][1]['trials'][1] == {
        'task': 'pr-b', 'trial': 'pr-b__candidate-2', 'status': 'incomplete', 'exception': None,
        'reward': None, 'ratios': None, 'omitted_findings': 0, 'elapsed_seconds': 5, 'usage': {},
        'side': CANDIDATE}
    # A complete review with no findings is scored, and its undefined ratios stay null. A
    # trial that raised is not scored, whatever reward it left.
    assert {key: single['rounds'][0][key] for key in ('produced', 'completed_empty', 'evaluated')} == {
        'produced': 1, 'completed_empty': 1, 'evaluated': 1}
    assert single['rounds'][0]['trials'][0]['ratios'] == {
        'grounded_precision': None, 'grounded_recall': 0, 'augmented_precision': None, 'augmented_recall': 0,
        'novel_tp_yield': None}
    assert single['rounds'][0]['trials'][1]['exception'] == 'TimeoutError'
    assert (single['all']['complete'], single['all']['failed_trials']) == (0, 1)
    assert single['rounds'][0]['harbor']['n_errored_trials'] == 1
    # Over the review cases every job scored, every side is complete and comparable.
    for side in compared['sides'].values():
        assert side['matched']['complete'] == 1 and side['matched']['expected_prs'] == 1
        assert (side['all']['full_dataset'], side['matched']['full_dataset']) == (1, 0)
    assert whole['matched']['summary.micro.overall.grounded_precision.mean'] == pytest.approx((1 + 1 / 4) / 2)
    assert broken['matched']['summary.micro.overall.grounded_precision.mean'] == 1


def test_a_trial_without_a_record_failed_and_a_case_never_run_is_missing(catalog):
    lost = write_job(catalog, 'lost', PINNED, {'pr-a': FIRST, 'pr-b': None})
    (lost / 'pr-b__lost/agent/execution.json').unlink()
    short = write_job(catalog, 'short', CANDIDATE, {'pr-a': FIRST})
    compared = report(catalog, [[lost], [short]])
    unreached, missing = (compared['sides'][side]['rounds'][0] for side in (PINNED, CANDIDATE))
    # The review was never reached, and the job keeps its side.
    assert (unreached['failed'], unreached['incomplete'], unreached['produced']) == (1, 0, 1)
    assert unreached['trials'][1]['status'] == 'failed' and unreached['trials'][1]['side'] is None
    assert (missing['missing'], missing['failed'], missing['evaluated']) == (1, 0, 1)
    assert compared['blocks']['matched']['tasks'] == ['pr-a']


@pytest.mark.parametrize('failure', [
    dict(finished_at=None), dict(verifier_environment_mode='shared'),
    dict(step_results=[StepResult(step_name='review', exception_info=RAISED)])],
    ids=['never finished', 'shared verifier', 'failed step'])
def test_reviewbenchs_rule_for_a_failed_trial_leaves_its_reward_unscored(catalog, failure):
    job = write_job(catalog, 'job', PINNED, {'pr-a': FIRST, 'pr-b': SECOND}, **failure)
    assert report(catalog, [[job]])['sides'][PINNED]['rounds'][0]['evaluated'] == 1


def test_sides_need_one_build_of_their_own_and_jobs_one_pass_over_the_catalog(catalog):
    scored = {'pr-a': FIRST, 'pr-b': SECOND}
    first, second = (write_job(catalog, f'pinned-{number}', PINNED, scored) for number in (1, 2))
    other = write_job(catalog, 'candidate-1', CANDIDATE, scored)
    # A scored trial that left no review record names no build, so its job can't join a side.
    unrecorded = write_job(catalog, 'unrecorded', PINNED, scored)
    for record in unrecorded.glob('*/agent/execution.json'):
        record.unlink()
    for sides in ([[first], [second]], [[first, other]], [[]], [[unrecorded]], [[first, unrecorded]]):
        with pytest.raises(ValueError, match='one Daydream build of its own'):
            report(catalog, sides)
    # A job is one round of one side, however its path is spelled.
    for sides in ([[first, catalog / '../pinned-1']], [[first], [other, first]]):
        with pytest.raises(ValueError, match='listed more than once'):
            report(catalog, sides)
    # Two trials for one review case, and a trial for a case outside the catalog.
    shutil.copytree(first / 'pr-a__pinned-1', first / 'pr-a__again')
    for job in (first, write_job(catalog, 'another-catalog', PINNED, {'pr-c': FIRST})):
        with pytest.raises(ValueError, match='not one pass'):
            report(catalog, [[job]])


def test_undefined_ratios_stay_undefined_and_invalid_rewards_fail():
    empty = compute([reward(counts(0, 0, 0, 0, 0, 0))])
    assert empty['scored_trials'] == 1 and empty['candidate_count'] == 0
    assert not {'grounded_precision', 'grounded_recall', 'grounded_f1'} & set(empty)
    assert compute([None]) == {'total_trials': 1, 'scored_trials': 0, 'missing_trials': 1}
    with pytest.raises(ValueError, match='Inconsistent counts'):
        compute([reward(dict(counts(2, 1, 1, 0, 1, 1), matched_tp_count=2))])
    for foreign in ({}, {'rb_schema': 2}):
        with pytest.raises(ValueError, match='not a ReviewBench reward'):
            compute([foreign])
