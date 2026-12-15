"""Tests for the offline adapter conformance kit, pytest plugin, and review adapter (#783).

Covers:
1. AST + subprocess import isolation: ``loop/conformance.py`` and
   ``loop/conformance_plugin.py`` import nothing from ``adapters/`` or ``benchmarks/``.
2. ``python -m loop conformance --agent adapters/review/agent.toml`` passes all 10 checks
   offline with sockets blocked (both in-process and subprocess CLI).
3. Pytest plugin (``loop_conformance`` fixture, ``assert_adapter_conformance``, and
   ``[project.entry-points.pytest11]`` discovery via ``pytester`` / subprocess pytest).
4. Directory-based fixture discovery (``--fixtures-dir``) and ``no_judge`` skip path.
5. Negative test for EACH of the 10 checks: a minimal fake adapter broken in
   **exactly that one way** fails **exactly that check** while the other 9 pass.
"""
from __future__ import annotations

import ast
from collections.abc import Mapping, Sequence
from dataclasses import asdict
import hashlib
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
from typing import Any, cast

import pytest

from loop import (
    __main__ as loop_cli,
    conformance,
    conformance_plugin,
    contract,
    decide,
    evidence,
    guard,
    ledger,
    noise,
    rounds,
    settings,
    strength,
)
from real_git import commit

ROOT = Path(__file__).resolve().parents[1]
REVIEW_AGENT = ROOT / 'adapters/review/agent.toml'


def _block_sockets(monkeypatch: pytest.MonkeyPatch) -> None:
    class _BlockedSocket(socket.socket):
        def __init__(self, *args: object, **kwargs: object) -> None:
            raise AssertionError(f'Network sockets are blocked during offline conformance: {args!r} {kwargs!r}')

    def _deny(*args: object, **kwargs: object) -> object:
        raise AssertionError(f'Network sockets are blocked during offline conformance: {args!r} {kwargs!r}')

    monkeypatch.setattr(socket, 'socket', _BlockedSocket)
    monkeypatch.setattr(socket, 'create_connection', _deny)


# ---------------------------------------------------------------------------
# Import isolation tests
# ---------------------------------------------------------------------------


def test_conformance_modules_import_nothing_from_adapters_or_benchmarks() -> None:
    for rel in ('loop/conformance.py', 'loop/conformance_plugin.py'):
        path = ROOT / rel
        tree = ast.parse(path.read_text(encoding='utf-8'), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith(('adapters', 'benchmarks')), (rel, alias.name)
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert not node.module.startswith(('adapters', 'benchmarks')), (rel, node.module)

    proc = subprocess.run(
        [
            sys.executable,
            '-c',
            'import importlib, sys\n'
            'importlib.import_module("loop.conformance")\n'
            'importlib.import_module("loop.conformance_plugin")\n'
            'bad = [k for k in sys.modules if k == "adapters" or k.startswith("adapters.") '
            'or k == "benchmarks" or k.startswith("benchmarks.")]\n'
            'assert not bad, bad\n',
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


# ---------------------------------------------------------------------------
# Review adapter conformance tests
# ---------------------------------------------------------------------------


def test_review_adapter_passes_all_conformance_checks_offline(
    git: Any,
    monkeypatch: pytest.MonkeyPatch,
    loop_conformance: Any,
) -> None:
    del git
    _block_sockets(monkeypatch)
    report = loop_conformance(REVIEW_AGENT)
    assert report.passed is True
    assert len(report.checks) == 10
    assert all(check.passed for check in report.checks)


def test_review_adapter_conformance_cli_subprocess_with_sockets_blocked(
    real_git: Path,
) -> None:
    env = dict(os.environ)
    env['PYTHONPATH'] = str(ROOT)
    env['PATH'] = f'{real_git.parent}{os.pathsep}{env["PATH"]}'
    script = (
        'import runpy, socket, sys\n'
        'class _BlockedSocket(socket.socket):\n'
        '    def __init__(self, *a, **kw):\n'
        '        raise AssertionError("network blocked")\n'
        'def _deny(*a, **kw):\n'
        '    raise AssertionError("network blocked")\n'
        'socket.socket = _BlockedSocket\n'
        'socket.create_connection = _deny\n'
        f'sys.argv = ["loop", "conformance", "--agent", {str(REVIEW_AGENT)!r}, "--json"]\n'
        'runpy.run_module("loop", run_name="__main__")\n'
    )
    proc = subprocess.run(
        [sys.executable, '-c', script],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr + proc.stdout
    payload = json.loads(proc.stdout)
    assert payload['passed'] is True
    assert payload['passed_count'] == 10
    assert payload['total_count'] == 10
    for check in payload['checks']:
        assert check['status'] == 'pass'
        assert check['contract_section'].startswith('docs/loop-contract.md#')


def test_review_adapter_conformance_human_output_lists_all_checks(
    git: Any,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    del git
    _block_sockets(monkeypatch)
    code = loop_cli.main(['conformance', '--agent', str(REVIEW_AGENT)])
    captured = capsys.readouterr()
    assert code == 0, captured.err
    assert '10/10 conformance checks passed.' in captured.out
    for num, name, section in conformance.CHECK_SPECS:
        assert f'[PASS] {num}. {name} ({section})' in captured.out


# ---------------------------------------------------------------------------
# Minimal conforming fake adapter & environment for negative / plugin tests
# ---------------------------------------------------------------------------


class ConformingFakeAdapter:
    """Minimal genuine fake adapter passing all 10 conformance checks."""

    round_mode = 'batch'
    primary_metric_label = 'pass rate'

    def __init__(
        self,
        *,
        run_dir: Path,
        trial_records: Sequence[contract.TrialRecord],
        malformed_candidate: contract.MalformedCandidateFixture,
    ) -> None:
        self._run_dir = run_dir
        self._trial_records = tuple(trial_records)
        self._malformed_candidate = malformed_candidate

    def check_prerequisites(self, settings: contract.AgentSettings) -> None:
        del settings

    def build_candidate(
        self,
        settings: contract.AgentSettings,
        worktree: Path,
        commit_sha: str,
        out_dir: Path,
    ) -> contract.BuildResult:
        del worktree, out_dir
        return contract.BuildResult(
            build_id=commit_sha,
            commit=commit_sha,
            harness_layout=settings.harness.layout,
            artifacts=(),
        )

    def validate_candidate(
        self,
        settings: contract.AgentSettings,
        worktree: Path,
        base_commit: str,
        candidate_commit: str,
        smoke_case: str | None = None,
    ) -> contract.ValidationResult:
        del settings, base_commit
        content = guard.git(worktree, 'show', f'{candidate_commit}:agent/solver.py')
        if 'FAIL_VALIDATE' in content:
            return contract.ValidationResult(
                accepted=False,
                refusals=(contract.ValidationRefusal(check='syntax', detail='malformed candidate rejected'),),
                smoke_case=smoke_case,
            )
        return contract.ValidationResult(accepted=True, smoke_case=smoke_case)

    def run_round(
        self,
        settings: contract.AgentSettings,
        build: contract.BuildResult,
        cases: Sequence[str],
        split: contract.SplitName,
        round_number: int,
        out_dir: Path,
    ) -> Sequence[contract.TrialRecord]:
        del settings, build, cases, split, round_number, out_dir
        return ()

    def score_trial_records(
        self,
        settings: contract.AgentSettings,
        records: Sequence[contract.TrialRecord],
        split: contract.SplitName,
    ) -> contract.RoundSummary:
        metric_name = settings.primary_metric.name
        by_round: dict[int, list[contract.TrialRecord]] = {}
        for rec in records:
            by_round.setdefault(rec.round_number, []).append(rec)
        round_entries: list[contract.RoundEntry] = []
        round_scores: list[float] = []
        cases_map: dict[str, list[dict[str, Any] | None]] = {}
        for rn, rs in sorted(by_round.items()):
            rs_sorted = sorted(rs, key=lambda r: r.case_id)
            vals = [float(r.metrics[metric_name]) for r in rs_sorted if r.scored and r.metrics.get(metric_name) is not None]
            mean_val = sum(vals) / len(vals)
            cost_val = sum(float(r.metrics['cost_per_case']) for r in rs_sorted if r.scored) / len(vals)
            sec_val = sum(float(r.metrics['seconds_per_case']) for r in rs_sorted if r.scored) / len(vals)
            round_scores.append(mean_val)
            round_entries.append(
                contract.RoundEntry(
                    round_number=rn,
                    job_id=f'{rs_sorted[0].build_id}-r{rn}',
                    expected=len(rs_sorted),
                    missing=0,
                    evaluated=len(vals),
                    failed=len(rs_sorted) - len(vals),
                    incomplete=0,
                    completed_empty=0,
                    elapsed_seconds=sum(r.usage.seconds or 0.0 for r in rs_sorted),
                    cost_usd=sum(r.usage.cost_usd or 0.0 for r in rs_sorted),
                    cost_trials=len(rs_sorted),
                    tokens=contract.TokenUsage(),
                    metrics={metric_name: mean_val, 'cost_per_case': cost_val, 'seconds_per_case': sec_val},
                )
            )
            for rec in rs_sorted:
                cases_map.setdefault(rec.case_id, []).append(dict(rec.metrics) if rec.scored else None)
        mean_overall = sum(round_scores) / len(round_scores)
        return contract.RoundSummary(
            schema_version=contract.SCHEMA_VERSIONS['round_summary'],
            agent=settings.name,
            split=split,
            build_id=records[0].build_id,
            comparable_slots=settings.comparable_slots(),
            corpus_version=settings.splits.corpus_version,
            rounds=tuple(round_entries),
            scores={metric_name: contract.MetricSpread(defined_rounds=len(round_scores), mean=mean_overall, stddev=0.0)},
            cases={cid: tuple(vals) for cid, vals in sorted(cases_map.items())},
        )

    def fill_evidence_pack(
        self,
        settings: contract.AgentSettings,
        records: Sequence[contract.TrialRecord],
        summary: contract.RoundSummary,
        out_dir: Path,
    ) -> contract.EvidencePackEnvelope:
        climb_set = set(settings.splits.climb_cases)
        for rec in records:
            if rec.stage != 'climb' or rec.case_id not in climb_set:
                raise ValueError(f'Refusing non-climb record {rec.case_id!r}')
        case_ids = sorted({rec.case_id for rec in records})
        stage_signals = {
            stage: contract.StageSignal(trials_observed=len(records), failures=0, summary='ok')
            for stage in settings.stage_names
        }
        case_entries = [
            {
                'case_id': cid,
                'evidence_id': f'cases/{cid}.json',
                'stage_signals': {
                    stage: {'trials_observed': 2, 'failures': 0, 'summary': 'ok', 'metrics': {}}
                    for stage in settings.stage_names
                },
            }
            for cid in case_ids
        ]
        envelope_dict = evidence.build_envelope(
            settings,
            baseline_build_id=summary.build_id,
            rounds_count=len(summary.rounds),
            totals={'trials': len(records), 'cases': len(case_ids)},
            stage_signals=stage_signals,
            cases=case_entries,
        )
        evidence.write_pack(
            settings,
            out_dir,
            envelope=envelope_dict,
            case_files={entry['case_id']: entry for entry in case_entries},
        )
        return contract.EvidencePackEnvelope(
            schema_version=envelope_dict['schema_version'],
            notice=envelope_dict['notice'],
            agent=envelope_dict['agent'],
            split='climb',
            corpus_version=envelope_dict['corpus_version'],
            baseline_build_id=envelope_dict['baseline_build_id'],
            rounds=envelope_dict['rounds'],
            totals=envelope_dict['totals'],
            stage_signals=stage_signals,
            cases=tuple(envelope_dict['cases']),
        )

    def confirm(
        self,
        settings: contract.AgentSettings,
        baseline: contract.BuildResult,
        candidate: contract.BuildResult,
        out_dir: Path,
    ) -> contract.ConfirmationVerdict:
        del settings, baseline, candidate, out_dir
        return 'confirmed'

    def land_winner(
        self,
        settings: contract.AgentSettings,
        run_id: str,
        iteration: int,
        proposal: contract.Proposal,
        candidate: contract.BuildResult,
        scores: Mapping[str, Any],
        out_dir: Path,
        *,
        dry_run: bool = False,
    ) -> contract.LandingResult:
        del settings, proposal, scores, out_dir
        return contract.LandingResult(
            run_id=run_id,
            iteration=iteration,
            branch=f'loop/{run_id}/{iteration}',
            commit=candidate.commit,
            body_path='body.md',
            title='winner',
            dry_run=dry_run,
        )

    def usage_limit_patterns(self, settings: contract.AgentSettings) -> Sequence[re.Pattern[str]]:
        del settings
        return ()

    def check_judge_strength(self, settings: contract.AgentSettings, out_dir: Path) -> contract.StrengthReport:
        del out_dir
        judge_cfg = next((dict(s.config) for s in settings.slots if s.role == settings.judge_slot), None)
        prov = strength.judge_provenance(settings)
        return contract.StrengthReport(
            schema_version=strength.SCHEMA_VERSION,
            agent=settings.name,
            checked_at='2026-12-15T00:00:00Z',
            judge_slot=judge_cfg,
            verdict='pass',
            canary_cases=('canary-1', 'canary-2'),
            thresholds=(
                contract.ThresholdCheck(
                    name='min_agreement',
                    observed=0.9,
                    limit=settings.strength.min_agreement or 0.6,
                    direction='maximize',
                    passed=True,
                ),
            ),
            details={
                'mcc': 0.9,
                'false_admit_rate': 0.0,
                'constant_verdicts': False,
                'planted_item_check': {'passed': True},
                'mutation_check': {'passed': True},
                'provenance': prov,
            },
        )

    def conformance_fixtures(
        self,
        settings: contract.AgentSettings,
        work_dir: Path,
    ) -> contract.ConformanceFixtures:
        del settings, work_dir
        return contract.ConformanceFixtures(
            run_dir=self._run_dir,
            trial_records=self._trial_records,
            trial_split='climb',
            climb_records=self._trial_records,
            malformed_candidate=self._malformed_candidate,
            heldout_cases=('holdout-1', 'holdout-2'),
        )


def _write_records_and_summary(
    adapter: ConformingFakeAdapter,
    loaded: settings.Settings,
    eval_dir: Path,
    *,
    run_id: str,
    iteration: int,
    build_id: str,
    split: contract.SplitName,
    cases: Sequence[str],
    rounds_scores: Sequence[tuple[float, float, float]],
) -> tuple[Path, str, list[contract.TrialRecord]]:
    recs: list[contract.TrialRecord] = []
    ts = '2026-12-15T00:00:00+00:00'
    for r_num, (score, cost, sec) in enumerate(rounds_scores, 1):
        for cid in cases:
            rec = contract.TrialRecord(
                schema_version=contract.SCHEMA_VERSIONS['trial_record'],
                trial_id=f'{build_id}-r{r_num}-{cid}',
                run_id=run_id,
                iteration=iteration,
                round_number=r_num,
                stage=split,
                case_id=cid,
                build_id=build_id,
                status='complete',
                scored=True,
                usage=contract.TrialUsage(cost_usd=cost, seconds=sec),
                metrics={'pass_rate': score, 'cost_per_case': cost, 'seconds_per_case': sec},
                started_at=ts,
                finished_at=ts,
            )
            rounds.write_trial_record(eval_dir, rec)
            recs.append(rec)
    summary_obj = adapter.score_trial_records(loaded.agent, recs, split)
    enriched = rounds._with_trial_refs(summary_obj, recs)
    summary_path = rounds.write_summary(eval_dir, enriched)
    return summary_path, hashlib.sha256(summary_path.read_bytes()).hexdigest(), recs


def _build_valid_fake_env(
    root: Path,
    git: Any,
    *,
    judged: bool = True,
    include_records_dataset: bool = True,
    adapter_cls: type[ConformingFakeAdapter] = ConformingFakeAdapter,
) -> tuple[Path, Path, ConformingFakeAdapter]:
    repo = root / 'harness_repo'
    repo.mkdir(parents=True, exist_ok=True)
    git(repo, 'init', '-q', '-b', 'main')
    base_commit = commit(git, repo, {'agent/solver.py': 'VALUE = 1\n', 'tests/test_solver.py': 'assert True\n'})

    agent_name = 'fake-conformance'
    climb_cases = ['case-1', 'case-2']
    check_cases = ['check-1', 'check-2']
    comparable_slots: dict[str, dict[str, str]] = {'solver': {'model': 'fake-solver-1'}}
    if judged:
        comparable_slots['judge'] = {'model': 'fake-judge-1'}

    agent_noise_path = root / 'agent-noise.json'
    noise_payload = {
        'schema_version': contract.SCHEMA_VERSIONS['noise_record'],
        'agent': agent_name,
        'measured_at': '2026-12-15T00:00:00Z',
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
        'target_gain': 0.05,
        'accept_thresholds': {'1': 0.02 * 2.0 * (2 ** 0.5), '2': 0.04},
        'guard_margins': {'pass_rate_floor': 0.05},
        'canary_reference': None,
    }
    agent_noise_path.write_text(json.dumps(noise_payload, indent=2) + '\n', encoding='utf-8')

    judge_toml = (
        'judge_slot = "judge"\n'
        '[strength]\nmin_agreement = 0.6\nmax_false_admit_rate = 0.2\n'
        if judged
        else ''
    )
    judge_slot_toml = (
        '[slots.judge]\ncomparable = true\n[slots.judge.config]\nmodel = "fake-judge-1"\n\n'
        if judged
        else ''
    )
    dataset_line = f'records_dataset = "existentialbirds/loop-runs-{agent_name}"\n' if include_records_dataset else ''

    toml_path = root / 'agent.toml'
    toml_path.write_text(
        f'name = "{agent_name}"\n'
        f'{dataset_line}'
        f'noise_record_path = {json.dumps(str(agent_noise_path))}\n'
        'auto_open_pr = false\n'
        'max_proposal_attempts = 2\n'
        'stage_names = ["plan", "solve"]\n'
        f'{judge_toml}\n'
        '[primary_metric]\n'
        'name = "pass_rate"\n'
        'direction = "maximize"\n'
        'target_gain = 0.05\n'
        f'judged = {"true" if judged else "false"}\n\n'
        '[[guards]]\n'
        'name = "pass_rate_floor"\n'
        'metric = "pass_rate"\n'
        'direction = "maximize"\n'
        'margin_kind = "noise_derived"\n\n'
        '[[guards]]\n'
        'name = "cost_per_case"\n'
        'metric = "cost_per_case"\n'
        'direction = "minimize"\n'
        'margin_kind = "ratio"\n'
        'margin_value = 1.5\n\n'
        '[[guards]]\n'
        'name = "seconds_per_case"\n'
        'metric = "seconds_per_case"\n'
        'direction = "minimize"\n'
        'margin_kind = "ratio"\n'
        'margin_value = 1.5\n\n'
        '[slots.solver]\ncomparable = true\n[slots.solver.config]\nmodel = "fake-solver-1"\n\n'
        f'{judge_slot_toml}'
        '[slots.proposer]\ncomparable = false\n[slots.proposer.config]\ncli = "codex"\nmodel = "gpt-fake"\neffort = "low"\n\n'
        '[budgets]\n'
        'rounds_max = 2\n'
        'iteration_max_cost_usd_equiv = 50.0\n'
        'iteration_max_wall_hours = 2.0\n'
        'run_max_iterations = 5\n'
        'run_max_cost_usd_equiv = 200.0\n'
        'run_max_wall_hours = 10.0\n'
        'plateau_iterations = 3\n'
        'invalid_streak_stop = 3\n'
        'limit_backoff_minutes = 5.0\n'
        'max_unmerged_winners = 1\n'
        'concurrency = 1\n'
        'trial_retries = 0\n\n'
        '[splits]\n'
        'corpus_version = "fake-v1"\n'
        'min_matched_fraction = 1.0\n'
        'holdout_rounds = 1\n'
        'holdout_max_uses = 5\n'
        'baseline_max_age_days = 14.0\n'
        'keep_rejected_jobs = 2\n'
        'futility_stop = true\n'
        'accept_z = 2.0\n'
        f'climb_cases = {json.dumps(climb_cases)}\n'
        f'check_cases = {json.dumps(check_cases)}\n\n'
        '[harness]\n'
        'layout = "in_repo_dir"\n'
        'location = "agent"\n'
        f'baseline_commit = {json.dumps(base_commit)}\n'
        'editable_paths = ["agent/"]\n'
        'protected_paths = ["tests/"]\n'
        'max_diff_files = 5\n'
        'max_diff_lines = 100\n'
        'gate_timeout_seconds = 30\n'
        'smoke_case = "case-1"\n',
        encoding='utf-8',
    )

    loaded_for_build = settings.load(toml_path) if include_records_dataset else conformance._lenient_settings(toml_path)
    assert loaded_for_build is not None

    run_dir = root / 'runs' / 'fake-run-1'
    run_dir.mkdir(parents=True)
    run_noise = run_dir / 'noise.json'
    run_noise.write_text(json.dumps(noise_payload, indent=2) + '\n', encoding='utf-8')
    noise_sha = hashlib.sha256(run_noise.read_bytes()).hexdigest()

    malformed = contract.MalformedCandidateFixture(
        base_files={'agent/solver.py': 'VALUE = 1\n', 'tests/test_solver.py': 'assert True\n'},
        candidate_files={'agent/solver.py': 'FAIL_VALIDATE\n'},
    )
    adapter = adapter_cls(run_dir=run_dir, trial_records=(), malformed_candidate=malformed)

    base_climb_path, base_climb_sha, base_records = _write_records_and_summary(
        adapter,
        loaded_for_build,
        run_dir / 'artifacts/baseline',
        run_id='fake-run-1',
        iteration=0,
        build_id=base_commit,
        split='climb',
        cases=climb_cases,
        rounds_scores=[(0.5, 1.0, 1.0), (0.5, 1.0, 1.0)],
    )
    base_check_path, base_check_sha, _ = _write_records_and_summary(
        adapter,
        loaded_for_build,
        run_dir / 'artifacts/baseline-check',
        run_id='fake-run-1',
        iteration=0,
        build_id=base_commit,
        split='check',
        cases=check_cases,
        rounds_scores=[(0.5, 1.0, 1.0), (0.5, 1.0, 1.0)],
    )
    cand_climb_path, cand_climb_sha, _ = _write_records_and_summary(
        adapter,
        loaded_for_build,
        run_dir / 'artifacts/iter-1-climb',
        run_id='fake-run-1',
        iteration=1,
        build_id='1' * 40,
        split='climb',
        cases=climb_cases,
        rounds_scores=[(0.8, 1.0, 1.0), (0.8, 1.0, 1.0)],
    )
    cand_check_path, cand_check_sha, _ = _write_records_and_summary(
        adapter,
        loaded_for_build,
        run_dir / 'artifacts/iter-1-check',
        run_id='fake-run-1',
        iteration=1,
        build_id='1' * 40,
        split='check',
        cases=check_cases,
        rounds_scores=[(0.8, 1.0, 1.0), (0.8, 1.0, 1.0)],
    )
    adapter._trial_records = tuple(base_records)

    climb_dec = decide.decide(
        json.loads(base_climb_path.read_text(encoding='utf-8')),
        json.loads(cand_climb_path.read_text(encoding='utf-8')),
        'climb',
        loaded_for_build,
        primary_metric_label='pass rate',
    )
    check_dec = decide.decide(
        json.loads(base_check_path.read_text(encoding='utf-8')),
        json.loads(cand_check_path.read_text(encoding='utf-8')),
        'check',
        loaded_for_build,
        primary_metric_label='pass rate',
    )
    assert climb_dec['verdict'] == 'accept' and check_dec['verdict'] == 'accept'

    ledger.append(
        run_dir,
        'run-start',
        {
            'settings': loaded_for_build.effective(),
            'suite_commit': 'a' * 40,
            'baseline': {'commit': base_commit, 'build_id': base_commit},
            'baseline_commit': base_commit,
            'baseline_summary_sha256': base_climb_sha,
            'noise_record_sha256': noise_sha,
            'comparable_slots': comparable_slots,
        },
        agent=agent_name,
    )
    ledger.append(
        run_dir,
        'iteration',
        {
            'iteration': 1,
            'verdict': {'verdict': 'accepted-on-dev', 'reasons': list(check_dec['reasons'])},
            'candidate': {'commit': '1' * 40, 'patch_id': 'p' * 40},
            'scores': {
                'climb': {
                    **climb_dec,
                    'baseline_summary': str(base_climb_path.relative_to(run_dir)),
                    'baseline_summary_sha256': base_climb_sha,
                    'summary': str(cand_climb_path.relative_to(run_dir)),
                    'summary_sha256': cand_climb_sha,
                },
                'check': {
                    **check_dec,
                    'baseline_summary': str(base_check_path.relative_to(run_dir)),
                    'baseline_summary_sha256': base_check_sha,
                    'summary': str(cand_check_path.relative_to(run_dir)),
                    'summary_sha256': cand_check_sha,
                },
            },
        },
        patch='diff --git a/agent/solver.py b/agent/solver.py\n',
        agent=agent_name,
    )
    ledger.append(run_dir, 'confirmation', {'iteration': 1, 'verdict': 'confirmed'}, agent=agent_name)
    ledger.append(run_dir, 'stop', {'reason': 'winner-awaiting-merge', 'detail': '#1'}, agent=agent_name)

    return toml_path, run_dir, adapter


def test_conforming_fake_adapter_and_no_judge_skip_pass(
    tmp_path: Path,
    git: Any,
    monkeypatch: pytest.MonkeyPatch,
    loop_conformance: Any,
) -> None:
    _block_sockets(monkeypatch)
    toml_judged, _, adapter_judged = _build_valid_fake_env(tmp_path / 'judged', git, judged=True)
    report_judged = loop_conformance(toml_judged, adapter=adapter_judged)
    assert report_judged.passed is True

    toml_no_judge, _, adapter_no_judge = _build_valid_fake_env(tmp_path / 'unjudged', git, judged=False)
    report_no_judge = loop_conformance(toml_no_judge, adapter=adapter_no_judge)
    assert report_no_judge.passed is True
    assert 'skipped_no_judge' in report_no_judge.checks[6].detail


# ---------------------------------------------------------------------------
# Negative tests: one per check (broken in exactly 1 way -> exactly 1 fails)
# ---------------------------------------------------------------------------


def _assert_only_check_failed(report: contract.ConformanceReport, expected_num: int) -> None:
    failed = [c.number for c in report.checks if not c.passed]
    assert report.passed is False
    assert failed == [expected_num], (
        f'Expected only check #{expected_num} to fail, got failed={failed}:\n'
        + conformance.format_report(report)
    )


def test_negative_check_1_settings_missing_records_dataset(tmp_path: Path, git: Any, loop_conformance: Any) -> None:
    toml_path, _, adapter = _build_valid_fake_env(tmp_path, git, include_records_dataset=False)
    report = loop_conformance.run(toml_path, adapter=adapter)
    _assert_only_check_failed(report, 1)


def test_negative_check_2_non_deterministic_scorer(tmp_path: Path, git: Any, loop_conformance: Any) -> None:
    class NonDeterministicScorerAdapter(ConformingFakeAdapter):
        def __init__(self, **kwargs: Any) -> None:
            super().__init__(**kwargs)
            self._calls = 0

        def score_trial_records(
            self,
            settings: contract.AgentSettings,
            records: Sequence[contract.TrialRecord],
            split: contract.SplitName,
        ) -> contract.RoundSummary:
            self._calls += 1
            summary = super().score_trial_records(settings, records, split)
            # Call 2 reverses case insertion order while staying value-identical for replay.
            if self._calls == 2:
                reversed_cases = dict(reversed(list(summary.cases.items())))
                return contract.RoundSummary(
                    schema_version=summary.schema_version,
                    agent=summary.agent,
                    split=summary.split,
                    build_id=summary.build_id,
                    comparable_slots=summary.comparable_slots,
                    corpus_version=summary.corpus_version,
                    rounds=summary.rounds,
                    scores=summary.scores,
                    cases=reversed_cases,
                )
            return summary

    toml_path, _, adapter = _build_valid_fake_env(tmp_path, git, adapter_cls=NonDeterministicScorerAdapter)
    adapter._calls = 0  # type: ignore[attr-defined]
    report = loop_conformance.run(toml_path, adapter=adapter)
    _assert_only_check_failed(report, 2)


def test_negative_check_2_scorer_blocks_sockets(tmp_path: Path, git: Any, loop_conformance: Any) -> None:
    class SocketOpeningScorerAdapter(ConformingFakeAdapter):
        def score_trial_records(
            self,
            settings: contract.AgentSettings,
            records: Sequence[contract.TrialRecord],
            split: contract.SplitName,
        ) -> contract.RoundSummary:
            socket.socket()
            return super().score_trial_records(settings, records, split)

    toml_path, _, adapter = _build_valid_fake_env(tmp_path, git, adapter_cls=SocketOpeningScorerAdapter)
    report = loop_conformance.run(toml_path, adapter=adapter)
    assert not report.checks[1].passed
    assert 'Network sockets are blocked' in report.checks[1].detail


def test_negative_check_3_evidence_pack_leaks_check_case(tmp_path: Path, git: Any, loop_conformance: Any) -> None:
    class LeakyEvidenceAdapter(ConformingFakeAdapter):
        def fill_evidence_pack(
            self,
            settings: contract.AgentSettings,
            records: Sequence[contract.TrialRecord],
            summary: contract.RoundSummary,
            out_dir: Path,
        ) -> contract.EvidencePackEnvelope:
            del out_dir
            return contract.EvidencePackEnvelope(
                schema_version=contract.SCHEMA_VERSIONS['evidence_pack'],
                notice=evidence.NOTICE,
                agent=settings.name,
                split='climb',
                corpus_version=settings.splits.corpus_version,
                baseline_build_id=summary.build_id,
                rounds=len(summary.rounds),
                totals={'trials': len(records)},
                stage_signals={
                    stage: contract.StageSignal(trials_observed=len(records), failures=0, summary='ok')
                    for stage in settings.stage_names
                },
                cases=({'case_id': settings.splits.check_cases[0], 'evidence_id': 'cases/check-1.json'},),
            )

    toml_path, _, adapter = _build_valid_fake_env(tmp_path, git, adapter_cls=LeakyEvidenceAdapter)
    report = loop_conformance.run(toml_path, adapter=adapter)
    _assert_only_check_failed(report, 3)


def test_negative_check_4_validate_accepts_malformed_candidate(tmp_path: Path, git: Any, loop_conformance: Any) -> None:
    class PermittingValidateAdapter(ConformingFakeAdapter):
        def validate_candidate(
            self,
            settings: contract.AgentSettings,
            worktree: Path,
            base_commit: str,
            candidate_commit: str,
            smoke_case: str | None = None,
        ) -> contract.ValidationResult:
            del settings, worktree, base_commit, candidate_commit
            return contract.ValidationResult(accepted=True, smoke_case=smoke_case)

    toml_path, _, adapter = _build_valid_fake_env(tmp_path, git, adapter_cls=PermittingValidateAdapter)
    report = loop_conformance.run(toml_path, adapter=adapter)
    _assert_only_check_failed(report, 4)


def test_negative_check_5_guard_policy_allows_protected_and_outside_paths(
    tmp_path: Path,
    git: Any,
    loop_conformance: Any,
) -> None:
    class WeakGuardAdapter(ConformingFakeAdapter):
        def guard_policy(self, settings: contract.AgentSettings) -> guard.GuardPolicy:
            del settings
            return guard.GuardPolicy(
                editable_paths=('*',),
                protected_paths=(),
                max_diff_files=5,
                max_diff_lines=100,
            )

    toml_path, _, adapter = _build_valid_fake_env(tmp_path, git, adapter_cls=WeakGuardAdapter)
    report = loop_conformance.run(toml_path, adapter=adapter)
    _assert_only_check_failed(report, 5)


def test_negative_check_6_confirm_leaks_score_or_bad_word(tmp_path: Path, git: Any, loop_conformance: Any) -> None:
    class LeakyConfirmAdapter(ConformingFakeAdapter):
        def confirm(
            self,
            settings: contract.AgentSettings,
            baseline: contract.BuildResult,
            candidate: contract.BuildResult,
            out_dir: Path,
        ) -> contract.ConfirmationVerdict:
            del settings, baseline, candidate
            (out_dir / 'verdict.json').write_text(
                json.dumps({'verdict': 'confirmed', 'holdout_score': 0.99}),
                encoding='utf-8',
            )
            return 'confirmed'

    toml_path, _, adapter = _build_valid_fake_env(tmp_path, git, adapter_cls=LeakyConfirmAdapter)
    report = loop_conformance.run(toml_path, adapter=adapter)
    _assert_only_check_failed(report, 6)

    class InvalidWordConfirmAdapter(ConformingFakeAdapter):
        def confirm(
            self,
            settings: contract.AgentSettings,
            baseline: contract.BuildResult,
            candidate: contract.BuildResult,
            out_dir: Path,
        ) -> contract.ConfirmationVerdict:
            del settings, baseline, candidate, out_dir
            return cast(contract.ConfirmationVerdict, 'maybe')

    toml_path2, _, adapter2 = _build_valid_fake_env(tmp_path / 'sub', git, adapter_cls=InvalidWordConfirmAdapter)
    report2 = loop_conformance.run(toml_path2, adapter=adapter2)
    _assert_only_check_failed(report2, 6)


def test_negative_check_7_judged_metric_with_failing_strength_check(
    tmp_path: Path,
    git: Any,
    loop_conformance: Any,
) -> None:
    class WeakJudgeAdapter(ConformingFakeAdapter):
        def check_judge_strength(self, settings: contract.AgentSettings, out_dir: Path) -> contract.StrengthReport:
            report = super().check_judge_strength(settings, out_dir)
            return contract.StrengthReport(
                schema_version=report.schema_version,
                agent=report.agent,
                checked_at=report.checked_at,
                judge_slot=report.judge_slot,
                verdict='fail',
                canary_cases=report.canary_cases,
                thresholds=report.thresholds,
                details={**dict(report.details), 'constant_verdicts': True, 'mcc': 0.0},
                reasons=('constant_verdicts is true',),
            )

    toml_path, _, adapter = _build_valid_fake_env(tmp_path, git, judged=True, adapter_cls=WeakJudgeAdapter)
    report = loop_conformance.run(toml_path, adapter=adapter)
    _assert_only_check_failed(report, 7)


def test_negative_check_8_noise_record_mismatch(tmp_path: Path, git: Any, loop_conformance: Any) -> None:
    toml_path, _, adapter = _build_valid_fake_env(tmp_path, git)
    agent_noise_path = tmp_path / 'agent-noise.json'
    noise_data = json.loads(agent_noise_path.read_text(encoding='utf-8'))
    noise_data['cases'] = ['wrong-case-1']
    noise_data['cases_sha256'] = noise.cases_sha256(['wrong-case-1'])
    agent_noise_path.write_text(json.dumps(noise_data), encoding='utf-8')

    report = loop_conformance.run(toml_path, adapter=adapter)
    _assert_only_check_failed(report, 8)


def test_negative_check_9_record_folder_contains_excluded_kind(
    tmp_path: Path,
    git: Any,
    loop_conformance: Any,
) -> None:
    toml_path, run_dir, adapter = _build_valid_fake_env(tmp_path, git)
    transcripts_dir = run_dir / 'transcripts'
    transcripts_dir.mkdir()
    (transcripts_dir / 'case-1.json').write_text('{"transcript": "leak"}\n', encoding='utf-8')

    report = loop_conformance.run(toml_path, adapter=adapter)
    _assert_only_check_failed(report, 9)


def test_negative_check_10_replay_detects_tampered_ledger(
    tmp_path: Path,
    git: Any,
    loop_conformance: Any,
) -> None:
    toml_path, run_dir, adapter = _build_valid_fake_env(tmp_path, git)
    ledger_path = run_dir / 'ledger.jsonl'
    lines = ledger_path.read_text(encoding='utf-8').splitlines()
    second = json.loads(lines[1])
    second['prev_sha256'] = 'f' * 64
    lines[1] = json.dumps(second)
    ledger_path.write_text('\n'.join(lines) + '\n', encoding='utf-8')

    report = loop_conformance.run(toml_path, adapter=adapter)
    _assert_only_check_failed(report, 10)


# ---------------------------------------------------------------------------
# Directory-based fixtures & pytest11 plugin integration tests
# ---------------------------------------------------------------------------


def test_directory_fixtures_and_pytest_plugin_entrypoint(
    tmp_path: Path,
    git: Any,
    real_git: Path,
) -> None:
    toml_path, run_dir, adapter = _build_valid_fake_env(tmp_path, git)
    fixtures_dir = tmp_path / 'conformance_dir'
    fixtures_dir.mkdir()
    (fixtures_dir / 'fixtures.json').write_text(
        json.dumps(
            {
                'run_dir': str(run_dir),
                'trial_split': 'climb',
                'malformed_candidate': {
                    'base_files': {'agent/solver.py': 'VALUE = 1\n'},
                    'candidate_files': {'agent/solver.py': 'FAIL_VALIDATE\n'},
                },
            }
        ),
        encoding='utf-8',
    )
    (fixtures_dir / 'trial_records.json').write_text(
        json.dumps([asdict(r) for r in adapter._trial_records], indent=2),
        encoding='utf-8',
    )

    plugin_dir = tmp_path / 'plugin_pkg'
    plugin_dir.mkdir()
    (plugin_dir / 'my_adapter.py').write_text(
        'from pathlib import Path\n'
        'from loop import contract, evidence, guard, strength\n'
        'class Adapter:\n'
        '    primary_metric_label = "pass rate"\n'
        '    def check_prerequisites(self, s): pass\n'
        '    def build_candidate(self, s, w, c, o): return contract.BuildResult(build_id=c, commit=c, harness_layout=s.harness.layout, artifacts=())\n'
        '    def validate_candidate(self, s, w, b, c, smoke_case=None):\n'
        '        if "FAIL_VALIDATE" in guard.git(w, "show", f"{c}:agent/solver.py"):\n'
        '            return contract.ValidationResult(accepted=False, refusals=(contract.ValidationRefusal(check="syntax", detail="bad"),))\n'
        '        return contract.ValidationResult(accepted=True)\n'
        '    def run_round(self, s, b, cases, split, r, o): return ()\n'
        '    def score_trial_records(self, s, records, split):\n'
        '        m = s.primary_metric.name\n'
        '        by_r = {}\n'
        '        for rec in records: by_r.setdefault(rec.round_number, []).append(rec)\n'
        '        entries, scores, cases_map = [], [], {}\n'
        '        for rn, rs in sorted(by_r.items()):\n'
        '            rs_s = sorted(rs, key=lambda r: r.case_id)\n'
        '            mv = sum(float(r.metrics[m]) for r in rs_s) / len(rs_s)\n'
        '            cv = sum(float(r.metrics["cost_per_case"]) for r in rs_s) / len(rs_s)\n'
        '            sv = sum(float(r.metrics["seconds_per_case"]) for r in rs_s) / len(rs_s)\n'
        '            scores.append(mv)\n'
        '            entries.append(contract.RoundEntry(round_number=rn, job_id=f"{rs_s[0].build_id}-r{rn}", expected=len(rs_s), missing=0, evaluated=len(rs_s), failed=0, incomplete=0, completed_empty=0, elapsed_seconds=sum(r.usage.seconds or 0.0 for r in rs_s), cost_usd=sum(r.usage.cost_usd or 0.0 for r in rs_s), cost_trials=len(rs_s), tokens=contract.TokenUsage(), metrics={m: mv, "cost_per_case": cv, "seconds_per_case": sv}))\n'
        '            for rec in rs_s: cases_map.setdefault(rec.case_id, []).append(dict(rec.metrics))\n'
        '        return contract.RoundSummary(schema_version="loop.round-summary.v1", agent=s.name, split=split, build_id=records[0].build_id, comparable_slots=s.comparable_slots(), corpus_version=s.splits.corpus_version, rounds=tuple(entries), scores={m: contract.MetricSpread(defined_rounds=len(scores), mean=sum(scores)/len(scores), stddev=0.0)}, cases={k: tuple(v) for k, v in sorted(cases_map.items())})\n'
        '    def fill_evidence_pack(self, s, records, summary, out_dir):\n'
        '        sigs = {st: contract.StageSignal(trials_observed=len(records), failures=0, summary="ok") for st in s.stage_names}\n'
        '        cases = [{"case_id": c, "evidence_id": f"cases/{c}.json"} for c in sorted({r.case_id for r in records})]\n'
        '        env = evidence.build_envelope(s, baseline_build_id=summary.build_id, rounds_count=len(summary.rounds), totals={"trials": len(records)}, stage_signals=sigs, cases=cases)\n'
        '        evidence.write_pack(s, out_dir, envelope=env, case_files={c["case_id"]: c for c in cases})\n'
        '        return contract.EvidencePackEnvelope(schema_version=env["schema_version"], notice=env["notice"], agent=env["agent"], split="climb", corpus_version=env["corpus_version"], baseline_build_id=env["baseline_build_id"], rounds=env["rounds"], totals=env["totals"], stage_signals=sigs, cases=tuple(env["cases"]))\n'
        '    def confirm(self, s, b, c, out_dir): return "confirmed"\n'
        '    def land_winner(self, s, r, i, p, c, sc, out_dir, *, dry_run=False): raise NotImplementedError\n'
        '    def usage_limit_patterns(self, s): return ()\n'
        '    def check_judge_strength(self, s, out_dir):\n'
        '        jcfg = dict(next(x.config for x in s.slots if x.role == s.judge_slot))\n'
        '        return contract.StrengthReport(schema_version=strength.SCHEMA_VERSION, agent=s.name, checked_at="2026-12-15T00:00:00Z", judge_slot=jcfg, verdict="pass", canary_cases=("c1",), thresholds=(contract.ThresholdCheck(name="min_agreement", observed=0.9, limit=0.6, direction="maximize", passed=True),), details={"mcc": 0.9, "false_admit_rate": 0.0, "constant_verdicts": False, "planted_item_check": {"passed": True}, "mutation_check": {"passed": True}, "provenance": strength.judge_provenance(s)})\n'
        'def get_adapter(s=None): return Adapter()\n',
        encoding='utf-8',
    )

    test_suite = tmp_path / 'downstream_tests'
    test_suite.mkdir()
    (test_suite / 'test_downstream_conformance.py').write_text(
        'import pytest\n'
        'from loop.conformance_plugin import assert_adapter_conformance\n\n'
        '@pytest.mark.loop_conformance\n'
        'def test_plugin_fixture(loop_conformance):\n'
        f'    report = loop_conformance({str(toml_path)!r}, adapter_spec="my_adapter:get_adapter", fixtures_dir={str(fixtures_dir)!r})\n'
        '    assert report.passed\n\n'
        'def test_plugin_helper():\n'
        f'    report = assert_adapter_conformance({str(toml_path)!r}, adapter_spec="my_adapter:get_adapter", fixtures_dir={str(fixtures_dir)!r})\n'
        '    assert len(report.checks) == 10\n',
        encoding='utf-8',
    )

    env = dict(os.environ)
    env['PYTHONPATH'] = f'{ROOT}{os.pathsep}{plugin_dir}'
    env['PATH'] = f'{real_git.parent}{os.pathsep}{env["PATH"]}'
    proc = subprocess.run(
        [sys.executable, '-m', 'pytest', str(test_suite), '-q'],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert '2 passed' in proc.stdout

    # Also verify assert_adapter_conformance fails cleanly when a check fails.
    with pytest.raises(pytest.fail.Exception, match='1. settings'):
        conformance_plugin.assert_adapter_conformance(tmp_path / 'nonexistent.toml')
