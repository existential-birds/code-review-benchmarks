"""Measuring noise, the review agent's own derivation, and the runs a stale record refuses."""
import hashlib
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
from types import SimpleNamespace

import pytest

from adapters.review import noise as review_noise, slots as review_slots
from loop import contract, ledger, noise, paths as loop_paths, run as looprun, sets, settings
from real_git import commit

ROOT = Path(__file__).resolve().parents[1]


def counts(matched, matched_tp, covered, golden=10, unmatched_tp=0, unmatched_fp=0):
    return dict(
        candidate_count=matched + unmatched_tp + unmatched_fp,
        golden_tp_count=golden,
        matched_count=matched,
        matched_tp_count=matched_tp,
        unmatched_count=unmatched_tp + unmatched_fp,
        unmatched_tp_count=unmatched_tp,
        unmatched_fp_count=unmatched_fp,
        golden_covered_count=covered,
    )


def summary(case_counts: dict, side='p' * 40):
    """A loop.rounds summary built from per-case counts, one list entry per round."""
    from benchmarks.reviewbench.metric import compute

    rounds_count = len(next(iter(case_counts.values())))
    rounds_list = []
    for number in range(rounds_count):
        rewards = [
            None if c[number] is None else {'rb_schema': 1, **{f'overall.{k}': v for k, v in c[number].items()}}
            for c in case_counts.values()
        ]
        pooled = compute(rewards)
        scored = pooled['scored_trials']
        rounds_list.append(
            {key: pooled.get(key) for key in review_noise.METRICS}
            | dict(
                expected=len(case_counts),
                missing=0,
                evaluated=scored,
                failed=len(case_counts) - scored,
                incomplete=0,
                unmatched_judged_wrong=pooled.get('unmatched_fp_count'),
                cost_usd=2.5 * scored,
                elapsed_seconds=300.0,
            )
        )
    return dict(side=side, catalog_identity={'judge': 'j'}, rounds=rounds_list, cases=case_counts)


def test_the_upper_bound_widens_a_five_round_sd_by_the_chi_square_factor():
    assert noise.chi2_lower(0.2, 4) == pytest.approx(1.6488, abs=1e-4)
    for df, quantile in ((1, 0.0642), (10, 6.1791), (22, 16.3140), (50, 41.4492), (200, 183.0028)):
        assert noise.chi2_lower(0.2, df) == pytest.approx(quantile, abs=1e-3)
    result = noise.spread([0.40, 0.42, 0.41, 0.39, 0.43])
    assert result['sd'] == pytest.approx(0.015811, abs=1e-6)
    assert result['sd_upper'] == pytest.approx(result['sd'] * math.sqrt(4 / 1.648777), rel=1e-5)


def test_settings_follow_from_the_rounds_spread_and_the_target_gain():
    names = sets.order(f'case-{index:02}' for index in range(30))
    cases = {
        name: [counts(6, 6, 4 + (index + number) % 3, unmatched_fp=index % 2) for number in range(5)]
        for index, name in enumerate(names)
    }
    oracle = summary(
        {name: [counts(10, 10, 10 - (index == 0 and number == 1)) for number in range(5)] for index, name in enumerate(names)},
        side=None,
    )
    loaded = settings.load(canary_cases=3)
    result = review_noise.derive(summary(dict(sorted(cases.items()))), oracle, loaded)
    derived, blocks = result['derived'], result['reviewer']['blocks']
    assert blocks['all']['grounded_f1']['sd'] == pytest.approx(0, abs=1e-12)
    assert derived['rounds'] == 1 and derived['climb_set_size'] == 25
    assert derived['accept_threshold']['2'] == pytest.approx(loaded['accept_z'] * derived['sigma'])
    # The guards' margins come from those 25 cases too: 12 hold a wrong finding every round.
    assert derived['wrong_findings_margin'] == pytest.approx(loaded['accept_z'] * math.sqrt(2) * math.sqrt(12) / 25)
    assert result['judge']['cases_scored_differently'] == [names[0]]
    assert result['measured'] == {'reviewer': None, 'judge': 'j'}
    assert result['canary']['cases'] == names[:3] and result['canary']['judge'] == 'j'
    assert result['canary']['reference'][names[0]]['golden_covered_count'] == pytest.approx(9.8)
    assert result['canary']['tolerance'] == pytest.approx(2 * 0.8)


def test_a_spread_too_wide_for_the_target_says_so():
    noisy = {f'case-{index}': [counts(6, 6, [2, 8, 3, 9, 5][number]) for number in range(5)] for index in range(30)}
    oracle = summary({name: [counts(10, 10, 10)] * 5 for name in noisy}, side=None)
    loaded = settings.load(rounds_max=4)
    derived = review_noise.derive(summary(noisy), oracle, loaded)['derived']
    assert derived['climb_set_size'] is None and derived['rounds'] == 4
    assert derived['smallest_detectable_gain'] == derived['accept_threshold']['4']
    # Every match is right, so each round's F1 follows from its recall alone.
    f1 = [2 * recall / (1 + recall) for recall in (0.2, 0.8, 0.3, 0.9, 0.5)]
    assert derived['sigma'] == pytest.approx(noise.spread(f1)['sd_upper'])


def test_a_guard_count_that_held_still_takes_poissons_spread():
    held = {
        f'case-{index}': [counts(6, 6, [2, 8, 3, 9, 5][number], unmatched_fp=int(index < 4)) for number in range(5)]
        for index in range(40)
    }
    oracle = summary({name: [counts(10, 10, 10)] * 5 for name in held}, side=None)
    loaded = settings.load()
    derived = review_noise.derive(summary(held), oracle, loaded)['derived']
    scale = loaded['accept_z'] * math.sqrt(2 / derived['rounds'])
    assert derived['wrong_findings_margin'] == pytest.approx(scale * math.sqrt(4) / 40)
    assert derived['incomplete_margin'] == pytest.approx(scale * 1)


def test_an_oracle_from_another_catalog_judge_or_set_of_cases_is_refused():
    cases = {f'case-{index}': [counts(6, 6, 5)] * 5 for index in range(30)}
    loaded = settings.load()

    def oracle(names):
        return summary({name: [counts(10, 10, 10)] * 5 for name in names}, side=None)
    review_noise.derive(summary(cases), oracle(cases), loaded)
    for key in review_noise.IDENTITY:
        other = oracle(cases)
        other['catalog_identity'][key] = 'other'
        with pytest.raises(ValueError, match=f'differ in {key}'):
            review_noise.derive(summary(cases), other, loaded)
    with pytest.raises(ValueError, match='different review cases'):
        review_noise.derive(summary(cases), oracle(list(cases)[:29]), loaded)


def test_the_committed_review_record_is_the_legacy_measurement_converted(tmp_path):
    legacy = json.loads((ROOT / 'loop/noise.json').read_text())
    record = json.loads((ROOT / 'adapters/review/noise.json').read_text())
    converted = tmp_path / 'converted.json'
    assert review_noise.main(['--convert', str(ROOT / 'loop/noise.json'), '--output', str(converted),
                              '--measured-at', record['measured_at']]) == 0
    assert json.loads(converted.read_text()) == record
    # Exact equality: no figure may change in the conversion.
    derived = legacy['derived']
    assert (record['build_id'], record['sigma'], record['recommended_rounds']) == (
        legacy['build'], derived['sigma'], derived['rounds'])
    assert record['accept_thresholds'] == derived['accept_threshold']
    assert record['guard_margins'] == dict(
        grounded_precision=derived['precision_margin'], augmented_precision=derived['precision_margin'],
        wrong_findings_per_case=derived['wrong_findings_margin'], unfinished=derived['incomplete_margin'])
    assert record['canary_reference'] == record['canary_reference'] | legacy['canary']


def test_the_review_command_derives_a_record_from_reviewer_and_oracle_summaries(tmp_path):
    loaded = settings.load()
    climb = loaded.splits.climb_cases
    reviewer = summary({name: [counts(6, 6, 4 + (index * number) % 3, unmatched_fp=index % 2) for number in range(3)]
                        for index, name in enumerate(climb)})
    oracle = summary({name: [counts(10, 10, 10)] * 3 for name in climb}, side=None)
    catalog = dict(reviewbench_revision='r' * 40, split='dev', judge=review_slots.judge_name(loaded['judge']))
    reviewer['catalog_identity'] = catalog | dict(reviewer=loaded['reviewer'])
    oracle['catalog_identity'] = catalog
    (tmp_path / 'reviewer.json').write_text(json.dumps(reviewer))
    (tmp_path / 'oracle.json').write_text(json.dumps(oracle))
    assert review_noise.main(['--reviewer', str(tmp_path / 'reviewer.json'), '--oracle', str(tmp_path / 'oracle.json'),
                              '--output', str(tmp_path / 'record.json')]) == 0
    record = json.loads((tmp_path / 'record.json').read_text())
    derived = review_noise.derive(reviewer, oracle, loaded)['derived']
    assert derived['sigma'] > 0 and record['sigma'] == derived['sigma']
    assert (record['rounds_measured'], record['build_id'], record['cases']) == (3, reviewer['side'], list(climb))
    # The oracle's answers cover all ten references; the reviewer's cover six at most.
    assert {counts['golden_covered_count'] for counts in record['canary_reference']['reference'].values()} == {10}


SETTINGS = '''
name = "fake-noise"
records_dataset = "fake/noise"
noise_record_path = "noise.json"
auto_open_pr = false
max_proposal_attempts = 2
stage_names = ["solve"]

[primary_metric]
name = "pass_rate"
direction = "maximize"
target_gain = 0.22

[[guards]]
name = "err_guard"
metric = "error_rate"
direction = "minimize"
margin_kind = "noise_derived"
noise_key = "err_margin"

[[guards]]
name = "fail_guard"
metric = "failures"
direction = "minimize"
margin_kind = "noise_derived"
noise_key = "fail_margin"

[[guards]]
name = "cost_guard"
metric = "cost_per_case"
direction = "minimize"
margin_kind = "ratio"
margin_value = 2.0

[slots.solver]
comparable = true
[slots.solver.config]
model = "fake-solver-1"

[slots.proposer]
comparable = false
[slots.proposer.config]
cli = "codex"
model = "gpt-fake"
effort = "low"

[budgets]
rounds_max = 3
iteration_max_cost_usd_equiv = 50.0
iteration_max_wall_hours = 2.0
run_max_iterations = 0
run_max_cost_usd_equiv = 500.0
run_max_wall_hours = 24.0
plateau_iterations = 2
invalid_streak_stop = 2
limit_backoff_minutes = 5.0
max_unmerged_winners = 1
concurrency = 1
trial_retries = 0
trial_max_wall_seconds = 60.0

[splits]
corpus_version = "fake-v1"
climb_cases = ["c1", "c2", "c3", "c4"]
check_cases = ["c1", "c2", "c3", "c4"]
min_matched_fraction = 0.8
holdout_rounds = 1
holdout_max_uses = 5
baseline_max_age_days = 14.0
keep_rejected_jobs = 1
futility_stop = false
accept_z = 2.0
canary_cases = 0
canary_every = 0

[harness]
layout = "external_repo"
location = "LOCATION"
baseline_commit = "BASELINE"
editable_paths = ["agent/"]
protected_paths = ["tests/"]
max_diff_files = 5
max_diff_lines = 200
gate_timeout_seconds = 30
smoke_case = "c1"
'''
ROUNDS = [dict(pass_rate=0.50, error_rate=0.10, failures=0.0), dict(pass_rate=0.55, error_rate=0.12, failures=1.0),
          dict(pass_rate=0.60, error_rate=0.14, failures=0.0)]


class RecordedRounds:
    """An agent whose every case scores its round's recorded metrics, with no model calls."""

    round_mode = 'batch'

    def __init__(self, metrics):
        self.metrics, self.calls = metrics, []

    def check_prerequisites(self, agent):
        self.calls.append('prerequisites')

    def usage_limit_patterns(self, agent):
        return ()

    def run_round(self, agent, build, cases, split, round_number, out_dir):
        self.calls.append(f'{split} {round_number}')
        return [contract.TrialRecord(
            schema_version=contract.SCHEMA_VERSIONS['trial_record'], trial_id=f'{round_number}-{case}', run_id='',
            iteration=0, round_number=round_number, stage='noise', case_id=case, build_id=build.build_id,
            status='complete', scored=True, usage=contract.TrialUsage(seconds=1.0, cost_usd=0.0),
            metrics=self.metrics[round_number - 1], started_at=None, finished_at=None) for case in cases]

    def score_trial_records(self, agent, records, split):
        by_round = {}
        for record in records:
            by_round.setdefault(record.round_number, []).append(record)
        return contract.RoundSummary(
            schema_version=contract.SCHEMA_VERSIONS['round_summary'], agent=agent.name, split=split,
            build_id=records[0].build_id, comparable_slots=agent.comparable_slots(),
            corpus_version=agent.splits.corpus_version, scores={},
            rounds=tuple(contract.RoundEntry(
                round_number=number, job_id=f'round-{number}', expected=len(made), missing=0, evaluated=len(made),
                failed=0, incomplete=0, completed_empty=0, elapsed_seconds=1.0, cost_usd=0.0, cost_trials=len(made),
                tokens=contract.TokenUsage(), metrics=made[0].metrics) for number, made in by_round.items()),
            cases={record.case_id: tuple({'ok': 1} for _ in by_round) for record in records})

    def unused(self, *arguments, **options):
        raise AssertionError('No candidate is made here')
    build_candidate = validate_candidate = fill_evidence_pack = confirm = land_winner = unused


def recorded_rounds(loaded=None):
    return RecordedRounds(ROUNDS)


@pytest.fixture
def agent(tmp_path, git, monkeypatch):
    """The fake agent's settings file, its harness repository, and functions measuring its noise and running its loop."""
    root, harness = tmp_path / 'suite', tmp_path / 'harness'
    for folder, files in ((root, {'.gitignore': 'artifacts/\nloop-runs/\n.cache/\n'}),
                          (harness, {'agent/solver.py': 'X = 1\n'})):
        folder.mkdir()
        git(folder, 'init', '-q', '-b', 'main')
        base = commit(git, folder, files)
    toml = tmp_path / 'agent.toml'
    toml.write_text(SETTINGS.replace('LOCATION', str(harness)).replace('BASELINE', base))
    monkeypatch.setattr(looprun, 'LOCKS', tmp_path)
    adapter = recorded_rounds()

    def edit(old, new):
        assert old in toml.read_text()
        toml.write_text(toml.read_text().replace(old, new))
    return SimpleNamespace(
        toml=toml, root=root, base=base, adapter=adapter, edit=edit,
        measure=lambda adapter=adapter: noise.measure(settings.load(toml), adapter=adapter, root=root),
        run=lambda *arguments: looprun.main([*arguments, '--agent', str(toml)], adapter=adapter, root=root),
        entries=lambda run: ledger.read(loop_paths.agent_paths(root, 'fake-noise').run_dir(run)))


def test_the_noise_command_measures_the_baseline_and_settings_read_its_record(agent, real_git):
    # Keeps the measured rounds out of the repository's artifacts.
    runner = ('import pathlib, runpy\nimport loop.noise\nloop.noise.ROOT = pathlib.Path.cwd()\n'
              'runpy.run_module("loop", run_name="__main__", alter_sys=True)\n')
    done = subprocess.run(
        [sys.executable, '-c', runner, 'noise', '--agent', str(agent.toml), '--rounds', '3',
         '--adapter', 'test_loop_noise:recorded_rounds'],
        cwd=agent.root, capture_output=True, text=True,
        env=os.environ | {'PYTHONPATH': f'{ROOT}{os.pathsep}{ROOT / "tests"}',
                          'PATH': f'{real_git.parent}{os.pathsep}{os.environ["PATH"]}'})
    assert done.returncode == 0, done.stderr
    assert list((agent.root / 'artifacts/loop/fake-noise').iterdir())
    record = json.loads((agent.toml.parent / 'noise.json').read_text())
    assert json.loads(done.stdout) == record
    assert (record['build_id'], record['cases'], record['rounds_measured']) == (agent.base, ['c1', 'c2', 'c3', 'c4'], 3)
    # Three rounds: the chi-square quantile with 0.2 below it is -2 ln 0.8 at two degrees of freedom.
    widen = math.sqrt(2 / (-2 * math.log(0.8)))
    sigma = 0.05 * widen
    assert record['accept_thresholds'] == pytest.approx(
        {str(rounds): 2 * sigma * math.sqrt(2 / rounds) for rounds in (1, 2, 3)})
    # Two rounds are the fewest that bring the threshold, 0.212, under the target gain of 0.22.
    loaded = settings.load(agent.toml)
    assert loaded['rounds'] == 2 and loaded['sigma'] == pytest.approx(sigma)
    assert loaded['err_margin'] == pytest.approx(2 * 0.02 * widen)
    assert loaded['fail_margin'] == pytest.approx(2 * math.sqrt(1 / 3) * widen)
    assert set(record['guard_margins']) == {'err_guard', 'fail_guard'}
    # Guards that share a margin take the wider one.
    agent.edit('noise_key = "fail_margin"', 'noise_key = "err_margin"')
    assert agent.measure()['guard_margins'] == dict.fromkeys(('err_guard', 'fail_guard'), record['guard_margins']['fail_guard'])


@pytest.mark.parametrize('metric, value, floor', [
    ('pass_rate', 0.5, math.sqrt(0.5 * 0.5 / 4)),
    ('pass_rate', 1.0, math.sqrt((1 / 6) * (5 / 6) / 4)),  # A boundary rate is smoothed to one in six.
    ('bug_count', 4.0, 2.0),
    ('bug_count', 0.0, 1.0),
], ids=['rate', 'rate-at-its-bound', 'count', 'count-of-none'])
def test_a_metric_that_held_still_takes_a_binomial_or_poisson_floor(agent, metric, value, floor):
    agent.edit('name = "pass_rate"', f'name = "{metric}"')
    record = agent.measure(RecordedRounds([{metric: value, 'error_rate': 0.2, 'failures': 0.0}] * 3))
    assert record['sigma'] == pytest.approx(floor)
    scale = 2 * math.sqrt(2 / record['recommended_rounds'])
    assert record['guard_margins'] == pytest.approx(
        dict(err_guard=scale * math.sqrt(0.2 * 0.8 / 4), fail_guard=scale * 1))


@pytest.mark.parametrize('old, new, reason', [
    ('model = "fake-solver-1"', 'model = "fake-solver-2"', 'solver slot .*fake-solver-1.*fake-solver-2'),
    ('corpus_version = "fake-v1"', 'corpus_version = "fake-v2"', "corpus_version 'fake-v1', not configured 'fake-v2'"),
    ('climb_cases = ["c1", "c2", "c3", "c4"]', 'climb_cases = ["c1", "c2", "c3", "c5"]', 'case list SHA-256'),
    ('climb_cases = ["c1", "c2", "c3", "c4"]', 'climb_cases = ["c4", "c3", "c2", "c1"]', 'case list SHA-256'),
    ('name = "pass_rate"', 'name = "win_rate"', "primary_metric 'pass_rate', not configured 'win_rate'"),
    ('name = "err_guard"\nmetric = "error_rate"\ndirection = "minimize"\nmargin_kind = "noise_derived"\nnoise_key = "err',
     'name = "new_guard"\nmetric = "error_rate"\ndirection = "minimize"\nmargin_kind = "noise_derived"\nnoise_key = "new',
     "lacks guard_margins entry for noise_derived guard 'new_guard'"),
], ids=['slot', 'corpus', 'case', 'case-order', 'metric', 'guard'])
def test_a_record_measured_under_other_settings_refuses_the_run_before_it_spends(agent, capsys, old, new, reason):
    agent.measure()
    agent.adapter.calls.clear()
    agent.edit(old, new)
    assert agent.run('--run', 'run-a') == 2
    entry, = agent.entries('run-a')
    refusal = ledger._body(entry)
    assert entry['kind'] == 'refusal' and refusal['gate'] == 'noise'
    assert re.search(reason, refusal['reason']) and refusal['reason'] in capsys.readouterr().err
    assert agent.adapter.calls == []


def test_a_run_refused_for_a_missing_record_starts_once_measured_and_a_stale_one_refuses_its_resume(agent):
    assert agent.run('--run', 'run-a') == 2 and agent.adapter.calls == []
    refusal = ledger._body(agent.entries('run-a')[0])
    assert refusal['gate'] == 'noise' and 'Missing noise record' in refusal['reason']
    agent.measure()
    assert agent.run('--run', 'run-a') == 0
    agent.adapter.calls.clear()
    agent.edit('corpus_version = "fake-v1"', 'corpus_version = "fake-v2"')
    assert agent.run('--resume', 'run-a') == 2 and agent.adapter.calls == []
    entries = agent.entries('run-a')
    assert [entry['kind'] for entry in entries] == ['refusal', 'run-start', 'stop', 'refusal']
    assert 'corpus_version' in ledger._body(entries[-1])['reason']


def test_a_run_starts_on_a_registered_record_and_records_its_hash(agent):
    written = noise.register_record({
        'schema_version': contract.SCHEMA_VERSIONS['noise_record'], 'agent': 'fake-noise',
        'measured_at': '2026-12-14T12:00:00Z', 'corpus_version': 'fake-v1', 'build_id': agent.base,
        'cases': ['c1', 'c2', 'c3', 'c4'], 'comparable_slots': {'solver': {'model': 'fake-solver-1'}},
        'rounds_measured': 2, 'primary_metric': 'pass_rate', 'sigma': 0.03, 'recommended_rounds': 2, 'accept_z': 2.0,
        'target_gain': 0.22, 'accept_thresholds': {'1': 0.085, '2': 0.06},
        'guard_margins': {'err_guard': 0.04, 'fail_guard': 1.0}, 'canary_reference': None,
    }, settings.load(agent.toml), root=agent.root)
    assert agent.run('--run', 'run-a') == 0
    start, _ = agent.entries('run-a')
    assert ledger._body(start)['noise_record_sha256'] == hashlib.sha256(written.read_bytes()).hexdigest()
