"""Judge strength gate tests (#780): weak, constant and stale judge refusals, and forced runs."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from typing import Any

from jsonschema import Draft202012Validator, FormatChecker
import pytest

from loop import contract, iterate as loop_iterate, ledger, noise, paths as loop_paths, run as looprun, settings, strength
from test_loop_general import FakeAgentAdapter, _install_fake_proposer, _make_git_root
from real_git import commit


def write_agent(folder: Path, *, repo: Path | str = 'repo', base_commit: str = 'a' * 40, judge: bool = True,
                judged_primary: bool = True, judged_guard: bool = False, strength_every: int = 0,
                iterations: int = 4) -> Path:
    """Settings for a made-up agent whose judge must agree at 0.6 or better and admit at most 0.2 of the bad cases."""
    slot = '''
[slots.judge]
comparable = true
[slots.judge.config]
provider = "fake"
model = "fake-judge-1"
effort = "default"
'''
    path = folder / 'judged.toml'
    path.write_text(f'''
name = "judged"
records_dataset = "fake/judged"
noise_record_path = "judged-noise.json"
{'judge_slot = "judge"' if judge else ''}
auto_open_pr = false
max_proposal_attempts = 2
stage_names = ["plan", "solve"]

[primary_metric]
name = "pass_rate"
direction = "maximize"
target_gain = 0.1
judged = {json.dumps(judged_primary)}

[[guards]]
name = "cost_per_case"
metric = "cost_per_case"
direction = "minimize"
margin_kind = "ratio"
margin_value = 2.0
judged = {json.dumps(judged_guard)}

[slots.solver]
comparable = true
[slots.solver.config]
model = "fake-solver-1"
{slot if judge else ''}
[slots.proposer]
comparable = false
[slots.proposer.config]
cli = "codex"
model = "gpt-fake"
effort = "low"

[budgets]
rounds_max = 2
iteration_max_cost_usd_equiv = 50.0
iteration_max_wall_hours = 2.0
run_max_iterations = {iterations}
run_max_cost_usd_equiv = 500.0
run_max_wall_hours = 24.0
plateau_iterations = 5
invalid_streak_stop = 3
limit_backoff_minutes = 5.0
max_unmerged_winners = 1
concurrency = 1
trial_retries = 0
trial_max_wall_seconds = 60.0

[splits]
corpus_version = "fake-v1"
min_matched_fraction = 0.8
holdout_rounds = 1
holdout_max_uses = 5
baseline_max_age_days = 14.0
keep_rejected_jobs = 2
futility_stop = false
accept_z = 2.0
climb_cases = ["case-1", "case-2"]
check_cases = ["case-2", "case-1"]

[harness]
layout = "external_repo"
location = {json.dumps(str(repo))}
baseline_commit = "{base_commit}"
editable_paths = ["agent/"]
protected_paths = ["tests/"]
max_diff_files = 5
max_diff_lines = 200
gate_timeout_seconds = 30
smoke_case = "case-1"

[strength]
min_agreement = 0.6
max_false_admit_rate = 0.2
strength_every = {strength_every}
''')
    return path


def report(loaded: settings.Settings, details: dict[str, Any] | None = None, **changes: Any) -> contract.StrengthReport:
    """An adapter's passing report, its figures exactly at the limits, with ``details`` and fields changed.

    A provenance entry of None is left out."""
    details = dict(details or {})
    provenance = {**strength.judge_provenance(loaded.agent, prompt_hash='prompt-v1'), **details.pop('provenance', {})}
    return contract.StrengthReport(**{
        'schema_version': strength.SCHEMA_VERSION, 'agent': loaded.name, 'checked_at': '2026-12-15T00:00:00+00:00',
        'judge_slot': loaded.slot('judge'), 'verdict': 'pass', 'canary_cases': ('case-1', 'case-2'), 'thresholds': (),
        'details': {
            'mcc': 0.6, 'false_admit_rate': 0.2, 'constant_verdicts': False,
            'planted_item_check': {'passed': True}, 'mutation_check': {'passed': True},
            'provenance': {key: value for key, value in provenance.items() if value is not None}, **details},
        **changes})


# A judge that says yes to everything, over nine good cases and a bad one. Its adapter still reports a pass.
CONSTANT = {'mcc': 0.0, 'false_admit_rate': 1.0, 'constant_verdicts': True, 'raw_accuracy': 0.9}


class FakeJudgedAdapter(FakeAgentAdapter):
    """The fake agent adapter with a judge: each strength check returns the next of ``reports``."""

    def __init__(self, reports: list[contract.StrengthReport], **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.reports = list(reports)
        self.round_calls = 0

    def run_round(self, *arguments, **options):
        self.round_calls += 1
        return super().run_round(*arguments, **options)

    def judge_provenance(self, agent_settings: contract.AgentSettings) -> dict[str, Any]:
        return strength.judge_provenance(agent_settings, prompt_hash='prompt-v1')

    def check_judge_strength(self, agent_settings: contract.AgentSettings, out_dir: Path) -> contract.StrengthReport:
        return self.reports.pop(0)


@pytest.fixture
def judged(tmp_path: Path, git: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    """Prepares an agent, its repository and noise record; returns its settings, a ``loop run`` and a ledger reader."""
    def prepare(**options: Any) -> SimpleNamespace:
        root, repo = tmp_path / 'suite', tmp_path / 'repo'
        for folder in (root, repo):
            folder.mkdir()
        _make_git_root(root, git)
        git(repo, 'init', '-q', '-b', 'main')
        base = commit(git, repo, {'agent/solver.py': 'VALUE = 0\n', 'tests/test_solver.py': 'assert True\n'})
        path = write_agent(tmp_path, repo=repo, base_commit=base, **options)
        loaded = settings.load(path)
        cases = ['case-1', 'case-2']
        (tmp_path / 'judged-noise.json').write_text(json.dumps({
            'schema_version': contract.SCHEMA_VERSIONS['noise_record'], 'agent': 'judged',
            'measured_at': '2026-12-14T12:00:00Z', 'corpus_version': 'fake-v1', 'build_id': base, 'cases': cases,
            'cases_sha256': noise.cases_sha256(cases), 'comparable_slots': loaded.comparable_slots(),
            'rounds_measured': 2, 'primary_metric': 'pass_rate', 'sigma': 0.02, 'recommended_rounds': 2,
            'accept_z': 2.0, 'target_gain': 0.1, 'accept_thresholds': {'1': 0.04 * 2 ** 0.5, '2': 0.04},
            'guard_margins': {}, 'canary_reference': None}))
        _install_fake_proposer(monkeypatch, tmp_path)
        monkeypatch.setattr(looprun, 'ROOT', root)
        monkeypatch.setattr(looprun, 'LOCKS', tmp_path / 'locks')
        monkeypatch.setattr(looprun, 'sleep', lambda _: None)

        def run(adapter: FakeJudgedAdapter, *arguments: str) -> int:
            return looprun.main([*arguments, '--agent', str(path)], adapter=adapter, root=root)

        def entries(name: str) -> list[tuple[str, dict[str, Any]]]:
            folder = loop_paths.agent_paths(root, 'judged').run_dir(name)
            return [(entry['kind'], ledger._body(entry)) for entry in ledger.read(folder)]
        return SimpleNamespace(path=path, root=root, loaded=loaded, run=run, entries=entries)
    return prepare


@pytest.mark.parametrize('judged, metric', [
    ({'judged_primary': True}, 'pass_rate'), ({'judged_primary': False, 'judged_guard': True}, 'cost_per_case')])
def test_a_judged_metric_without_a_judge_slot_fails_to_load(tmp_path: Path, judged: dict, metric: str) -> None:
    with pytest.raises(ValueError, match=f"judged metric.*'{metric}'.*judge_slot"):
        settings.load(write_agent(tmp_path, judge=False, **judged))


@pytest.mark.parametrize('predictions, references, expected', [
    # 2 true and 1 false admit, 2 true and 1 false refusal: (2 * 2 - 1 * 1) / sqrt(3 * 3 * 3 * 3).
    ([1, 1, 0, 0, 1, 0], [1, 0, 0, 0, 1, 1], dict(mcc=1 / 3, false_admit_rate=1 / 3, raw_accuracy=4 / 6)),
    # 6 true and 2 false admits, 4 true refusals: 6 * 4 / sqrt(8 * 6 * 6 * 4), and 2 of the 6 bad cases admitted.
    ([1] * 8 + [0] * 4, [1] * 6 + [0] * 6, dict(mcc=2 ** -.5, false_admit_rate=2 / 6, raw_accuracy=10 / 12)),
    ([1, 0], [0, 1], dict(mcc=-1, false_admit_rate=1, raw_accuracy=0)),
    # With no bad case to admit, agreement is undefined and counts as none.
    ([1, 0], [1, 1], dict(mcc=0, false_admit_rate=0, raw_accuracy=0.5)),
    ([1] * 10, [1] * 9 + [0], CONSTANT),
])
def test_agreement_and_false_admits_of_a_labelled_set(predictions, references, expected) -> None:
    scored = strength.evaluate_labelled_set([bool(p) for p in predictions], [bool(r) for r in references])
    assert {key: scored[key] for key in expected} == pytest.approx(expected)
    assert scored['constant_verdicts'] is (len(set(predictions)) == 1)


def test_a_labelled_set_must_pair_every_verdict_with_a_reference() -> None:
    with pytest.raises(ValueError, match='equal length'):
        strength.evaluate_labelled_set([True, False], [True])
    with pytest.raises(ValueError, match='non-empty'):
        strength.evaluate_labelled_set([], [])


OTHER_JUDGE = {'provider': 'fake', 'model': 'old-judge-0', 'effort': 'default'}


@pytest.mark.parametrize('details, changes, reason', [
    ({'mcc': 0.59}, {}, 'mcc 0.59 is below min_agreement threshold 0.6'),
    ({'false_admit_rate': 0.21}, {}, 'false_admit_rate 0.21 exceeds max_false_admit_rate threshold 0.2'),
    ({'mcc': None}, {}, 'mcc is missing'),
    ({'false_admit_rate': None}, {}, 'false_admit_rate is missing'),
    # However well it agreed.
    ({'mcc': 0.9, 'constant_verdicts': True}, {}, 'constant_verdicts is true'),
    ({'planted_item_check': {'passed': False}}, {}, 'planted_item_check failed'),
    ({'mutation_check': {'passed': False}}, {}, 'mutation_check failed'),
    ({}, {'verdict': 'fail', 'reasons': ('the canary drifted',)}, 'the canary drifted'),
    ({}, {'thresholds': (contract.ThresholdCheck('max_canary_delta', 2.2, 1.6, 'minimize', False),)},
     'max_canary_delta 2.2 is above threshold 1.6'),
    # An adapter's own easier limit doesn't count.
    ({'mcc': None}, {'thresholds': (contract.ThresholdCheck('min_agreement', 0.3, 0.1, 'maximize', True),)},
     'mcc 0.3 is below min_agreement threshold 0.6'),
    ({}, {'agent': 'another'}, "strength report agent 'another' does not match"),
    ({}, {'judge_slot': OTHER_JUDGE}, 'judge_slot'),
    ({'provenance': {'judge_slot': OTHER_JUDGE}}, {}, 'provenance.judge_slot'),
    ({'provenance': {'prompt_hash': 'old'}}, {}, "prompt_hash 'old' does not match"),
    ({'provenance': {'settings_hash': '0' * 64}}, {}, "settings_hash '0000"),
    ({'provenance': {'prompt_hash': None}}, {}, 'prompt_hash is missing'),
    ({'provenance': {'settings_hash': None}}, {}, 'settings_hash is missing'),
])
def test_a_weak_or_stale_judge_fails_for_one_named_reason(tmp_path: Path, details, changes, reason) -> None:
    loaded = settings.load(write_agent(tmp_path))
    adapter = FakeJudgedAdapter([])
    assert strength.evaluate(report(loaded), loaded, adapter=adapter).passed
    evaluation = strength.evaluate(report(loaded, details, **changes), loaded, adapter=adapter)
    assert not evaluation.passed and evaluation.report.verdict == 'fail'
    [named] = evaluation.reasons
    assert named.startswith(reason)


def test_a_run_with_a_weak_judge_is_refused_before_any_trial(judged: Any) -> None:
    env = judged()
    adapter = FakeJudgedAdapter([report(env.loaded, CONSTANT)])
    assert env.run(adapter, '--run', 'weak') == 1 and adapter.round_calls == 0
    [(kind, refusal)] = env.entries('weak')
    assert (kind, refusal['gate'], refusal['report']['verdict']) == ('refusal', 'strength', 'fail')
    assert 'constant_verdicts' in refusal['reason'] and 'max_false_admit_rate threshold 0.2' in refusal['reason']


def test_every_strength_check_is_recorded_and_a_failure_stops_the_run(judged: Any) -> None:
    env = judged(strength_every=2, iterations=3)
    passing, weak = report(env.loaded), report(env.loaded, CONSTANT)
    adapter = FakeJudgedAdapter([passing, passing, passing, weak, weak])
    assert env.run(adapter, '--run', 'run') == 0
    entries = env.entries('run')
    assert [kind for kind, _ in entries] == ['run-start', 'iteration', 'iteration', 'strength', 'iteration', 'stop']
    assert entries[0][1]['strength_report']['verdict'] == 'pass'
    assert {key: entries[3][1][key] for key in ('trigger', 'iteration', 'verdict')} == {
        'trigger': 'periodic', 'iteration': 2, 'verdict': 'pass'}

    # The check at resumption passes, and the one due after the fourth iteration fails.
    assert env.run(adapter, '--resume', 'run', '--set', 'run_max_iterations=6') == 0
    entries = env.entries('run')[len(entries):]
    assert [kind for kind, _ in entries] == ['strength', 'iteration', 'refusal', 'stop']
    assert entries[0][1]['trigger'] == 'resume' and entries[2][1]['gate'] == 'strength'
    assert entries[3][1]['reason'] == 'strength-check-failed'

    # So does the next one at resumption, before any trial.
    rounds = adapter.round_calls
    assert env.run(adapter, '--resume', 'run', '--set', 'run_max_iterations=6') == 0
    refused, stopped = env.entries('run')[-2:]
    assert refused[0] == 'refusal' and stopped[1]['reason'] == 'strength-check-failed'
    assert adapter.round_calls == rounds


def test_a_forced_run_records_each_override_and_marks_every_iteration_unverified(judged: Any) -> None:
    env = judged(strength_every=1, iterations=2)
    adapter = FakeJudgedAdapter([*[report(env.loaded, CONSTANT)] * 2, report(env.loaded)])

    def unverified(name: str) -> list[bool | None]:
        return [body.get('judge_unverified') for kind, body in env.entries(name) if kind == 'iteration']

    assert env.run(adapter, '--run', 'forced', '--force-weak-judge') == 0
    entries = env.entries('forced')
    assert [kind for kind, _ in entries] == ['run-start', 'override', 'iteration', 'override', 'iteration', 'stop']
    start, override = entries[0][1], entries[1][1]
    assert start['forced_weak_judge'] is True and start['strength_report']['verdict'] == 'fail'
    assert override['override'] == 'force-weak-judge' and override['report']['verdict'] == 'fail'
    assert 'constant_verdicts' in override['reason']
    assert unverified('forced') == [True, True]
    # It stays marked once resumed without the flag, even though the judge now passes.
    assert env.run(adapter, '--resume', 'forced', '--set', 'run_max_iterations=3') == 0
    assert unverified('forced') == [True, True, True]

    # So does a single forced iteration of a run that started with a judge that passed.
    adapter = FakeJudgedAdapter([report(env.loaded), report(env.loaded, CONSTANT)])
    assert env.run(adapter, '--run', 'single', '--baseline-name', 'forced-baseline', '--set', 'run_max_iterations=0') == 0
    loop_iterate.iterate('single', env.loaded, adapter=adapter, root=env.root, force_weak_judge=True)
    assert [kind for kind, _ in env.entries('single')][-2:] == ['override', 'iteration'] and unverified('single') == [True]


def valid_report(printed: str) -> dict[str, Any]:
    printed_report = json.loads(printed)
    Draft202012Validator(contract.load_schema('strength_report'), format_checker=FormatChecker()).validate(printed_report)
    return printed_report


def test_the_strength_command_prints_a_valid_report_and_exits_with_its_verdict(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = write_agent(tmp_path)
    loaded = settings.load(path)
    adapter = FakeJudgedAdapter([report(loaded), report(loaded, CONSTANT)])
    assert strength.main(['--agent', str(path)], adapter=adapter, root=tmp_path) == 0
    assert valid_report(capsys.readouterr().out)['verdict'] == 'pass'
    assert strength.main(['--agent', str(path)], adapter=adapter, root=tmp_path) == 1
    out, err = capsys.readouterr()
    assert valid_report(out)['verdict'] == 'fail' and 'constant_verdicts' in err


def test_an_agent_without_a_judge_skips_the_check_through_the_unified_command(tmp_path: Path) -> None:
    path = write_agent(tmp_path, judge=False, judged_primary=False)
    ran = subprocess.run([sys.executable, '-m', 'loop', 'strength', '--agent', str(path)],
                         cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, check=False)
    assert ran.returncode == 0, ran.stderr
    assert valid_report(ran.stdout)['verdict'] == 'skipped_no_judge'
