"""Judge strength gate tests (#780): weak/constant/stale judge refusals and forced runs."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
from typing import Any

from jsonschema import Draft202012Validator, FormatChecker
import pytest

from loop import (
    __main__ as loop_cli,
    contract,
    iterate as loop_iterate,
    ledger,
    noise,
    paths as loop_paths,
    run as looprun,
    settings,
    strength,
)
from test_loop_general import FakeAgentAdapter, _install_fake_proposer, _make_git_root
from real_git import commit


def _write_judged_agent_toml(
    path: Path,
    *,
    name: str,
    repo_dir: Path,
    base_commit: str,
    judge_slot: str | None = 'judge',
    min_agreement: float | None = 0.6,
    max_false_admit_rate: float | None = 0.2,
    strength_every: int = 0,
    judged_primary: bool = True,
    judged_guard: bool = False,
    judge_model: str = 'fake-judge-1',
    extra_budgets: dict[str, Any] | None = None,
) -> Path:
    budgets = {
        'rounds_max': 2,
        'iteration_max_cost_usd_equiv': 50.0,
        'iteration_max_wall_hours': 2.0,
        'run_max_iterations': 4,
        'run_max_cost_usd_equiv': 500.0,
        'run_max_wall_hours': 24.0,
        'plateau_iterations': 5,
        'invalid_streak_stop': 3,
        'limit_backoff_minutes': 5.0,
        'max_unmerged_winners': 1,
        'concurrency': 1,
        'trial_retries': 0,
        'trial_max_wall_seconds': 60.0,
        **(extra_budgets or {}),
    }

    def _toml_val(value: Any) -> str:
        if isinstance(value, bool):
            return 'true' if value else 'false'
        if isinstance(value, (int, float)):
            return str(value)
        if isinstance(value, list):
            return '[' + ', '.join(_toml_val(item) for item in value) + ']'
        return json.dumps(str(value))

    noise_name = f'{name}-noise.json'
    lines = [
        f'name = {_toml_val(name)}',
        f'records_dataset = {_toml_val(f"fake/{name}")}',
        f'noise_record_path = {_toml_val(noise_name)}',
        *([f'judge_slot = {_toml_val(judge_slot)}'] if judge_slot is not None else []),
        'auto_open_pr = false',
        'max_proposal_attempts = 2',
        'stage_names = ["plan", "solve"]',
        '',
        '[primary_metric]',
        'name = "pass_rate"',
        'direction = "maximize"',
        'target_gain = 0.1',
        f'judged = {_toml_val(judged_primary)}',
        '',
        '[[guards]]',
        'name = "cost_per_case"',
        'metric = "cost_per_case"',
        'direction = "minimize"',
        'margin_kind = "ratio"',
        'margin_value = 2.0',
        f'judged = {_toml_val(judged_guard)}',
        '',
        '[[guards]]',
        'name = "seconds_per_case"',
        'metric = "seconds_per_case"',
        'direction = "minimize"',
        'margin_kind = "ratio"',
        'margin_value = 2.0',
        '',
        '[slots.solver]',
        'comparable = true',
        '[slots.solver.config]',
        'model = "fake-solver-1"',
        '',
    ]
    if judge_slot is not None:
        lines += [
            f'[slots.{judge_slot}]',
            'comparable = true',
            f'[slots.{judge_slot}.config]',
            'provider = "fake"',
            f'model = {_toml_val(judge_model)}',
            'effort = "default"',
            '',
        ]
    lines += [
        '[slots.proposer]',
        'comparable = false',
        '[slots.proposer.config]',
        'cli = "codex"',
        'model = "gpt-fake"',
        'effort = "low"',
        '',
        '[budgets]',
        *[f'{k} = {_toml_val(v)}' for k, v in budgets.items()],
        '',
        '[splits]',
        'corpus_version = "fake-v1"',
        'min_matched_fraction = 0.8',
        'holdout_rounds = 1',
        'holdout_max_uses = 5',
        'baseline_max_age_days = 14.0',
        'keep_rejected_jobs = 2',
        'futility_stop = false',
        'accept_z = 2.0',
        'climb_cases = ["case-1", "case-2"]',
        'check_cases = ["case-2", "case-1"]',
        '',
        '[harness]',
        'layout = "external_repo"',
        f'location = {_toml_val(str(repo_dir))}',
        f'baseline_commit = {_toml_val(base_commit)}',
        'editable_paths = ["agent/"]',
        'protected_paths = ["tests/"]',
        'max_diff_files = 5',
        'max_diff_lines = 200',
        'gate_timeout_seconds = 30',
        'smoke_case = "case-1"',
        '',
        '[strength]',
        *([f'min_agreement = {min_agreement}'] if min_agreement is not None else []),
        *([f'max_false_admit_rate = {max_false_admit_rate}'] if max_false_admit_rate is not None else []),
        f'strength_every = {strength_every}',
        '',
    ]
    path.write_text('\n'.join(lines), encoding='utf-8')
    comparable_slots: dict[str, dict[str, str]] = {'solver': {'model': 'fake-solver-1'}}
    if judge_slot is not None:
        comparable_slots[judge_slot] = {'provider': 'fake', 'model': judge_model, 'effort': 'default'}
    climb_cases = ['case-1', 'case-2']
    noise_record = {
        'schema_version': contract.SCHEMA_VERSIONS['noise_record'],
        'agent': name,
        'measured_at': '2026-12-14T12:00:00Z',
        'corpus_version': 'fake-v1',
        'build_id': base_commit,
        'cases': climb_cases,
        'cases_sha256': noise.cases_sha256(climb_cases),
        'comparable_slots': comparable_slots,
        'rounds_measured': 2,
        'primary_metric': 'pass_rate',
        'sigma': 0.02,
        'recommended_rounds': 2,
        'accept_z': 2.0,
        'target_gain': 0.1,
        'accept_thresholds': {'1': 0.02 * 2.0 * (2 ** 0.5), '2': 0.02 * 2.0},
        'guard_margins': {},
        'canary_reference': None,
    }
    (path.parent / noise_name).write_text(json.dumps(noise_record), encoding='utf-8')
    return path


class FakeJudgedAdapter(FakeAgentAdapter):
    """Fake agent adapter implementing ``JudgeStrengthChecker``."""

    def __init__(
        self,
        *,
        reports: list[contract.StrengthReport] | None = None,
        prompt_hash: str = 'prompt-v1',
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self.reports = list(reports or [])
        self.prompt_hash = prompt_hash
        self.strength_calls = 0
        self.round_calls = 0

    def run_round(self, agent_settings, build, cases, split, round_number, out_dir):
        self.round_calls += 1
        return super().run_round(agent_settings, build, cases, split, round_number, out_dir)

    def judge_provenance(self, agent_settings: contract.AgentSettings) -> dict[str, Any]:
        return strength.judge_provenance(agent_settings, prompt_hash=self.prompt_hash)

    def check_judge_strength(self, agent_settings: contract.AgentSettings, out_dir: Path) -> contract.StrengthReport:
        del agent_settings, out_dir
        self.strength_calls += 1
        return self.reports.pop(0)


def _setup_judged_env(
    tmp_path: Path,
    git: Any,
    monkeypatch: pytest.MonkeyPatch,
    *,
    name: str = 'judged-agent',
    judge_slot: str | None = 'judge',
    min_agreement: float | None = 0.6,
    max_false_admit_rate: float | None = 0.2,
    strength_every: int = 0,
    extra_budgets: dict[str, Any] | None = None,
) -> tuple[Path, Path, Path]:
    suite_root = tmp_path / 'suite'
    suite_root.mkdir(parents=True, exist_ok=True)
    _make_git_root(suite_root, git)
    repo = tmp_path / 'upstream' / name
    repo.mkdir(parents=True, exist_ok=True)
    git(repo, 'init', '-q', '-b', 'main')
    base_commit = commit(git, repo, {'agent/solver.py': 'VALUE = 0\n', 'tests/test_solver.py': 'assert True\n'})
    toml_path = _write_judged_agent_toml(
        tmp_path / f'{name}.toml',
        name=name,
        repo_dir=repo,
        base_commit=base_commit,
        judge_slot=judge_slot,
        min_agreement=min_agreement,
        max_false_admit_rate=max_false_admit_rate,
        strength_every=strength_every,
        extra_budgets=extra_budgets,
    )
    _install_fake_proposer(monkeypatch, tmp_path)
    monkeypatch.setattr(looprun, 'ROOT', suite_root)
    monkeypatch.setattr(looprun, 'LOCK', tmp_path / 'locks/loop.lock')
    monkeypatch.setattr(looprun, 'sleep', lambda _: None)
    return toml_path, suite_root, repo


def _make_report(
    loaded: settings.Settings,
    *,
    predictions: list[bool] | None = None,
    references: list[bool] | None = None,
    verdict: contract.StrengthVerdict = 'pass',
    judge_slot_override: dict[str, str] | None = None,
    prompt_hash: str = 'prompt-v1',
    settings_hash: str | None = None,
    planted_passed: bool = True,
    mutation_passed: bool = True,
    thresholds: tuple[contract.ThresholdCheck, ...] | None = None,
    reasons: tuple[str, ...] = (),
) -> contract.StrengthReport:
    if predictions is not None and references is not None:
        stats = strength.evaluate_labelled_set(predictions, references)
    else:
        stats = {
            'mcc': 0.85,
            'false_admit_rate': 0.05,
            'constant_verdicts': False,
            'raw_accuracy': 0.95,
            'tp': 9,
            'fp': 1,
            'tn': 9,
            'fn': 0,
            'total': 19,
        }
    prov = strength.judge_provenance(
        loaded.agent,
        prompt_hash=prompt_hash,
        settings_hash=settings_hash,
    )
    if judge_slot_override is not None:
        prov['judge_slot'] = dict(judge_slot_override)
    slot_cfg = judge_slot_override if judge_slot_override is not None else loaded.slot(loaded.judge_slot or 'judge')
    if thresholds is None:
        thresholds = (
            contract.ThresholdCheck(
                name='min_agreement',
                observed=float(stats['mcc']),
                limit=float(loaded.strength.min_agreement or 0.0),
                direction='maximize',
                passed=(not stats['constant_verdicts'])
                and float(stats['mcc']) >= float(loaded.strength.min_agreement or 0.0),
            ),
            contract.ThresholdCheck(
                name='max_false_admit_rate',
                observed=float(stats['false_admit_rate']),
                limit=float(loaded.strength.max_false_admit_rate if loaded.strength.max_false_admit_rate is not None else 1.0),
                direction='minimize',
                passed=float(stats['false_admit_rate'])
                <= float(loaded.strength.max_false_admit_rate if loaded.strength.max_false_admit_rate is not None else 1.0),
            ),
        )
    return contract.StrengthReport(
        schema_version=strength.SCHEMA_VERSION,
        agent=loaded.name,
        checked_at=datetime.now(timezone.utc).isoformat(timespec='seconds'),
        judge_slot=slot_cfg,
        verdict=verdict,
        canary_cases=('case-1', 'case-2'),
        thresholds=thresholds,
        details={
            **stats,
            'planted_item_check': {'passed': planted_passed},
            'mutation_check': {'passed': mutation_passed},
            'provenance': prov,
        },
        reasons=reasons,
    )


def test_settings_with_judged_metric_and_no_judge_slot_fail_to_load(tmp_path: Path) -> None:
    repo = tmp_path / 'repo'
    repo.mkdir()

    # Judged primary_metric without judge_slot fails.
    p1 = _write_judged_agent_toml(
        tmp_path / 'no-judge-primary.toml',
        name='no-judge-primary',
        repo_dir=repo,
        base_commit='a' * 40,
        judge_slot=None,
        judged_primary=True,
        judged_guard=False,
    )
    with pytest.raises(ValueError, match="judged metric.*'pass_rate'.*judge_slot"):
        settings.load(p1)

    # Judged guard without judge_slot fails.
    p2 = _write_judged_agent_toml(
        tmp_path / 'no-judge-guard.toml',
        name='no-judge-guard',
        repo_dir=repo,
        base_commit='a' * 40,
        judge_slot=None,
        judged_primary=False,
        judged_guard=True,
    )
    with pytest.raises(ValueError, match="judged metric.*'cost_per_case'.*judge_slot"):
        settings.load(p2)

    # Non-judged metrics without judge_slot load cleanly and have no strength check.
    p3 = _write_judged_agent_toml(
        tmp_path / 'exact-agent.toml',
        name='exact-agent',
        repo_dir=repo,
        base_commit='a' * 40,
        judge_slot=None,
        judged_primary=False,
        judged_guard=False,
    )
    loaded = settings.load(p3)
    assert loaded.judge_slot is None


def test_agent_without_judge_slot_skips_strength_check(tmp_path: Path, git: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    toml_path, suite_root, repo = _setup_judged_env(
        tmp_path, git, monkeypatch, name='exact-no-judge', judge_slot=None
    )
    # Rewrite without judged=true so it loads without a judge slot.
    _write_judged_agent_toml(
        toml_path,
        name='exact-no-judge',
        repo_dir=repo,
        base_commit=settings.load(toml_path) if False else toml_path.read_text().split('baseline_commit = "')[1].split('"')[0],
        judge_slot=None,
        judged_primary=False,
        judged_guard=False,
        extra_budgets={'run_max_iterations': 0},
    )
    assert strength.main(['--agent', str(toml_path)]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report['verdict'] == 'skipped_no_judge'
    schema = contract.load_schema('strength_report')
    Draft202012Validator(schema, format_checker=FormatChecker()).validate(report)


def test_constant_judge_with_high_raw_accuracy_refuses_with_zero_trials(
    tmp_path: Path, git: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    toml_path, suite_root, _ = _setup_judged_env(tmp_path, git, monkeypatch, min_agreement=0.6)
    loaded = settings.load(toml_path)
    # 9 positives, 1 negative; constant True judge has 90% raw accuracy, MCC = 0.0, false_admit_rate = 1.0.
    report = _make_report(
        loaded,
        predictions=[True] * 10,
        references=[True] * 9 + [False],
    )
    assert report.details['raw_accuracy'] == pytest.approx(0.9)
    assert report.details['mcc'] == 0.0
    assert report.details['constant_verdicts'] is True

    adapter = FakeJudgedAdapter(reports=[report])
    code = looprun.main(['--run', 'run-const', '--agent', str(toml_path)], adapter=adapter, root=suite_root)
    assert code == 1
    assert adapter.round_calls == 0

    folder = loop_paths.agent_paths(suite_root, loaded.name).run_dir('run-const')
    entries = ledger.read(folder)
    assert [e['kind'] for e in entries] == ['refusal']
    refusal = ledger._body(entries[0])
    assert refusal['gate'] == 'strength'
    assert 'constant_verdicts' in refusal['reason']
    assert 'min_agreement' in refusal['reason'] and '0.6' in refusal['reason']
    assert '0' in refusal['reason']
    assert refusal['report']['verdict'] == 'fail'
    capsys.readouterr()


def test_weak_agreement_refuses_naming_figure_and_threshold_with_zero_trials(
    tmp_path: Path, git: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    toml_path, suite_root, _ = _setup_judged_env(tmp_path, git, monkeypatch, min_agreement=0.7, max_false_admit_rate=0.5)
    loaded = settings.load(toml_path)
    # Non-constant judge with MCC ~ 0.33 (< 0.7), false_admit_rate = 0.25 (<= 0.5).
    report = _make_report(
        loaded,
        predictions=[True, True, False, False, True, False],
        references=[True, False, False, False, True, True],
    )
    assert not report.details['constant_verdicts']
    assert 0.0 < report.details['mcc'] < 0.7
    assert report.details['false_admit_rate'] <= 0.5

    adapter = FakeJudgedAdapter(reports=[report])
    assert looprun.main(['--run', 'run-weak-mcc', '--agent', str(toml_path)], adapter=adapter, root=suite_root) == 1
    assert adapter.round_calls == 0

    entries = ledger.read(loop_paths.agent_paths(suite_root, loaded.name).run_dir('run-weak-mcc'))
    assert [e['kind'] for e in entries] == ['refusal']
    refusal = ledger._body(entries[0])
    assert 'mcc' in refusal['reason']
    assert 'min_agreement' in refusal['reason'] and '0.7' in refusal['reason']


def test_high_false_admit_rate_refuses_naming_figure_and_threshold_with_zero_trials(
    tmp_path: Path, git: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    toml_path, suite_root, _ = _setup_judged_env(
        tmp_path, git, monkeypatch, min_agreement=0.2, max_false_admit_rate=0.15
    )
    loaded = settings.load(toml_path)
    # High MCC? 6 TP, 2 FP, 4 TN, 0 FN -> FPR = 2/6 = 0.333 > 0.15, MCC = 0.632 >= 0.2.
    report = _make_report(
        loaded,
        predictions=[True] * 8 + [False] * 4,
        references=[True] * 6 + [False] * 6,
    )
    assert report.details['mcc'] >= 0.2
    assert report.details['false_admit_rate'] > 0.15

    adapter = FakeJudgedAdapter(reports=[report])
    assert looprun.main(['--run', 'run-far', '--agent', str(toml_path)], adapter=adapter, root=suite_root) == 1
    assert adapter.round_calls == 0

    entries = ledger.read(loop_paths.agent_paths(suite_root, loaded.name).run_dir('run-far'))
    assert [e['kind'] for e in entries] == ['refusal']
    refusal = ledger._body(entries[0])
    assert 'false_admit_rate' in refusal['reason']
    assert 'max_false_admit_rate' in refusal['reason'] and '0.15' in refusal['reason']


@pytest.mark.parametrize(
    'mismatch_kind, expected_token',
    [
        ('judge_slot', 'judge_slot'),
        ('prompt_hash', 'prompt_hash'),
        ('settings_hash', 'settings_hash'),
    ],
)
def test_report_measured_under_other_judge_configuration_refuses_with_zero_trials(
    tmp_path: Path,
    git: Any,
    monkeypatch: pytest.MonkeyPatch,
    mismatch_kind: str,
    expected_token: str,
) -> None:
    toml_path, suite_root, _ = _setup_judged_env(tmp_path, git, monkeypatch)
    loaded = settings.load(toml_path)
    kwargs: dict[str, Any] = {}
    if mismatch_kind == 'judge_slot':
        kwargs['judge_slot_override'] = {'provider': 'fake', 'model': 'old-judge-0', 'effort': 'default'}
    elif mismatch_kind == 'prompt_hash':
        kwargs['prompt_hash'] = 'old-prompt-hash'
    else:
        kwargs['settings_hash'] = '0' * 64

    report = _make_report(loaded, **kwargs)
    adapter = FakeJudgedAdapter(reports=[report])
    assert looprun.main(['--run', f'run-{mismatch_kind}', '--agent', str(toml_path)], adapter=adapter, root=suite_root) == 1
    assert adapter.round_calls == 0

    entries = ledger.read(loop_paths.agent_paths(suite_root, loaded.name).run_dir(f'run-{mismatch_kind}'))
    assert [e['kind'] for e in entries] == ['refusal']
    refusal = ledger._body(entries[0])
    assert expected_token in refusal['reason']


def test_every_strength_check_recorded_and_midrun_failure_writes_refusal_and_stops(
    tmp_path: Path, git: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    toml_path, suite_root, _ = _setup_judged_env(
        tmp_path,
        git,
        monkeypatch,
        strength_every=2,
        extra_budgets={'run_max_iterations': 3, 'plateau_iterations': 5},
    )
    loaded = settings.load(toml_path)
    passing_start = _make_report(loaded)
    passing_periodic = _make_report(loaded)
    passing_resume = _make_report(loaded)
    failing_resume = _make_report(
        loaded,
        predictions=[True] * 10,
        references=[True] * 9 + [False],
    )

    # Start (pass) -> iter 1, iter 2 -> periodic check (pass) -> iter 3 -> stop (budget).
    adapter = FakeJudgedAdapter(
        reports=[passing_start, passing_periodic, passing_resume, failing_resume],
        outcomes=['base'] * 6,
    )
    assert looprun.main(['--run', 'run-every', '--agent', str(toml_path)], adapter=adapter, root=suite_root) == 0
    folder = loop_paths.agent_paths(suite_root, loaded.name).run_dir('run-every')
    entries = ledger.read(folder)
    assert [e['kind'] for e in entries] == ['run-start', 'iteration', 'iteration', 'strength', 'iteration', 'stop']
    assert ledger._body(entries[0])['strength_report']['verdict'] == 'pass'
    assert ledger._body(entries[3])['trigger'] == 'periodic'
    assert ledger._body(entries[3])['iteration'] == 2
    assert ledger._body(entries[3])['report']['verdict'] == 'pass'

    # Resume once with passing check, then hit budget again; resume a second time with failing check -> refusal + strength-check-failed stop.
    assert (
        looprun.main(
            ['--resume', 'run-every', '--agent', str(toml_path), '--set', 'run_max_iterations=3'],
            adapter=adapter,
            root=suite_root,
        )
        == 0
    )
    entries = ledger.read(folder)
    assert entries[-2]['kind'] == 'strength' and ledger._body(entries[-2])['trigger'] == 'resume'
    assert entries[-1]['kind'] == 'stop' and ledger._body(entries[-1])['reason'] == 'budget'

    rounds_before_failed_resume = adapter.round_calls
    assert (
        looprun.main(
            ['--resume', 'run-every', '--agent', str(toml_path), '--set', 'run_max_iterations=4'],
            adapter=adapter,
            root=suite_root,
        )
        == 0
    )
    assert adapter.round_calls == rounds_before_failed_resume
    entries = ledger.read(folder)
    assert [e['kind'] for e in entries[-2:]] == ['refusal', 'stop']
    assert ledger._body(entries[-2])['gate'] == 'strength'
    assert 'constant_verdicts' in ledger._body(entries[-2])['reason']
    assert ledger._body(entries[-1])['reason'] == 'strength-check-failed'


def test_force_weak_judge_runs_writes_override_and_marks_every_iteration(
    tmp_path: Path, git: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    toml_path, suite_root, _ = _setup_judged_env(
        tmp_path,
        git,
        monkeypatch,
        strength_every=1,
        extra_budgets={'run_max_iterations': 2, 'plateau_iterations': 5},
    )
    loaded = settings.load(toml_path)
    weak_report = _make_report(
        loaded,
        predictions=[True] * 10,
        references=[True] * 9 + [False],
    )
    weak_report_2 = _make_report(
        loaded,
        predictions=[True] * 10,
        references=[True] * 9 + [False],
    )
    weak_report_3 = _make_report(
        loaded,
        predictions=[True] * 10,
        references=[True] * 9 + [False],
    )
    adapter = FakeJudgedAdapter(reports=[weak_report, weak_report_2, weak_report_3], outcomes=['base'] * 4)

    code = looprun.main(
        ['--run', 'run-forced', '--agent', str(toml_path), '--force-weak-judge'],
        adapter=adapter,
        root=suite_root,
    )
    assert code == 0
    folder = loop_paths.agent_paths(suite_root, loaded.name).run_dir('run-forced')
    entries = ledger.read(folder)
    assert [e['kind'] for e in entries] == ['run-start', 'override', 'iteration', 'override', 'iteration', 'stop']

    start_body = ledger._body(entries[0])
    assert start_body['forced_weak_judge'] is True
    assert start_body['strength_report']['verdict'] == 'fail'

    override_body = ledger._body(entries[1])
    assert override_body['override'] == 'force-weak-judge'
    assert override_body['report']['verdict'] == 'fail'
    assert 'constant_verdicts' in override_body['reason']

    iterations = [ledger._body(e) for e in entries if e['kind'] == 'iteration']
    assert len(iterations) == 2
    assert all(it.get('judge_unverified') is True for it in iterations)

    # Direct iterate --force-weak-judge on a fresh run also records override and marks judge_unverified.
    weak_iter_report = _make_report(
        loaded,
        predictions=[True, False, True, False],
        references=[True, True, False, False],
    )
    passing_start = _make_report(loaded)
    adapter2 = FakeJudgedAdapter(reports=[passing_start, weak_iter_report], outcomes=['base'] * 4)
    assert (
        looprun.main(
            [
                '--run',
                'run-iter-force',
                '--baseline-name',
                'run-forced-baseline',
                '--agent',
                str(toml_path),
                '--set',
                'run_max_iterations=0',
            ],
            adapter=adapter2,
            root=suite_root,
        )
        == 0
    )
    entry = loop_iterate.iterate(
        'run-iter-force',
        loaded,
        adapter=adapter2,
        root=suite_root,
        force_weak_judge=True,
    )
    assert ledger._body(entry)['judge_unverified'] is True
    entries2 = ledger.read(loop_paths.agent_paths(suite_root, loaded.name).run_dir('run-iter-force'))
    assert any(
        e['kind'] == 'override' and ledger._body(e)['override'] == 'force-weak-judge'
        for e in entries2
    )

    # Resuming a forced run also marks every subsequent iteration judge_unverified: true.
    adapter3 = FakeJudgedAdapter(
        reports=[_make_report(loaded, predictions=[True] * 10, references=[True] * 9 + [False])],
        outcomes=['base'] * 2,
    )
    assert (
        looprun.main(
            [
                '--resume',
                'run-forced',
                '--agent',
                str(toml_path),
                '--force-weak-judge',
                '--set',
                'run_max_iterations=3',
            ],
            adapter=adapter3,
            root=suite_root,
        )
        == 0
    )
    resumed_iters = [
        ledger._body(e) for e in ledger.read(folder) if e['kind'] == 'iteration'
    ]
    assert len(resumed_iters) == 3
    assert all(it.get('judge_unverified') is True for it in resumed_iters)


def test_python_m_loop_strength_cli_outputs_valid_report_and_exit_codes(
    tmp_path: Path, git: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    toml_path, suite_root, _ = _setup_judged_env(tmp_path, git, monkeypatch)
    loaded = settings.load(toml_path)
    schema = contract.load_schema('strength_report')

    adapter = FakeJudgedAdapter(
        reports=[
            _make_report(loaded),
            _make_report(loaded, predictions=[True] * 10, references=[True] * 9 + [False]),
        ]
    )
    assert strength.main(['--agent', str(toml_path)], adapter=adapter, root=suite_root) == 0
    out_pass = json.loads(capsys.readouterr().out)
    Draft202012Validator(schema, format_checker=FormatChecker()).validate(out_pass)
    assert out_pass['verdict'] == 'pass'

    assert strength.main(['--agent', str(toml_path)], adapter=adapter, root=suite_root) == 1
    out_fail, err_fail = capsys.readouterr()
    parsed_fail = json.loads(out_fail)
    Draft202012Validator(schema, format_checker=FormatChecker()).validate(parsed_fail)
    assert parsed_fail['verdict'] == 'fail'
    assert 'constant_verdicts' in err_fail

    # Dispatcher recognizes `python -m loop strength --help`.
    with pytest.raises(SystemExit) as exc_info:
        loop_cli.main(['strength', '--help'])
    assert exc_info.value.code == 0
    capsys.readouterr()


def test_planted_item_and_mutation_check_failures_refuse_with_zero_trials(
    tmp_path: Path, git: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    toml_path, suite_root, _ = _setup_judged_env(tmp_path, git, monkeypatch)
    loaded = settings.load(toml_path)

    for check_kind in ('planted_item_check', 'mutation_check'):
        report = _make_report(
            loaded,
            planted_passed=(check_kind != 'planted_item_check'),
            mutation_passed=(check_kind != 'mutation_check'),
        )
        adapter = FakeJudgedAdapter(reports=[report])
        code = looprun.main(['--run', f'run-{check_kind}', '--agent', str(toml_path)], adapter=adapter, root=suite_root)
        assert code == 1
        assert adapter.round_calls == 0
        entries = ledger.read(loop_paths.agent_paths(suite_root, loaded.name).run_dir(f'run-{check_kind}'))
        assert [e['kind'] for e in entries] == ['refusal']
        assert check_kind in ledger._body(entries[0])['reason']


def test_python_m_loop_strength_subprocess_and_import_isolation(tmp_path: Path, git: Any) -> None:
    repo = tmp_path / 'repo'
    repo.mkdir()
    git(repo, 'init', '-q', '-b', 'main')
    base_commit = commit(git, repo, {'agent/solver.py': 'VALUE = 0\n'})
    toml_path = _write_judged_agent_toml(
        tmp_path / 'exact.toml',
        name='exact-subproc',
        repo_dir=repo,
        base_commit=base_commit,
        judge_slot=None,
        judged_primary=False,
        judged_guard=False,
    )
    repo_root = Path(__file__).resolve().parents[1]
    env = dict(os.environ)
    env['PYTHONPATH'] = str(repo_root)

    proc = subprocess.run(
        [sys.executable, '-m', 'loop', 'strength', '--agent', str(toml_path)],
        cwd=repo_root,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload['verdict'] == 'skipped_no_judge'

    iso = subprocess.run(
        [
            sys.executable,
            '-c',
            (
                'import importlib, sys\n'
                'importlib.import_module("loop.strength")\n'
                'importlib.import_module("loop.canary")\n'
                'bad = [k for k in sys.modules if k.startswith(("benchmarks", "adapters"))]\n'
                'assert not bad, f"Unexpectedly imported: {bad}"\n'
            ),
        ],
        cwd=repo_root,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert iso.returncode == 0, iso.stderr

