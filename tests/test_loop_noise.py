"""Tests for general ``loop noise`` measurement, review noise conversion, and staleness refusals (#779)."""
from __future__ import annotations

import ast
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import tomllib
from typing import Any, Mapping, Sequence

from jsonschema import Draft202012Validator, FormatChecker
import pytest

from adapters.review import noise as review_noise
from loop import contract, ledger, noise, paths as loop_paths, run as looprun, sets, settings
from real_git import commit

ROOT = Path(__file__).resolve().parents[1]


# ---------------------------------------------------------------------------
# Helpers preserved for tests/test_loop_canary.py
# ---------------------------------------------------------------------------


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


# ---------------------------------------------------------------------------
# Statistical primitives and review adapter noise derivation
# ---------------------------------------------------------------------------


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
    assert result['judge']['cases_scored_differently'] == [names[0]]
    assert result['measured'] == {'reviewer': None, 'judge': 'j'}
    assert result['canary']['cases'] == names[:3] and result['canary']['judge'] == 'j'
    assert result['canary']['reference'][names[0]]['golden_covered_count'] == pytest.approx(9.8)
    assert result['canary']['tolerance'] == pytest.approx(2 * 0.8)


def test_a_spread_too_wide_for_the_target_says_so():
    noisy = {f'case-{index}': [counts(6, 6, [2, 8, 3, 9, 5][number]) for number in range(5)] for index in range(30)}
    oracle = summary({name: [counts(10, 10, 10)] * 5 for name in noisy}, side=None)
    derived = review_noise.derive(summary(noisy), oracle, settings.load())['derived']
    assert derived['climb_set_size'] is None and derived['rounds'] == 5
    assert derived['smallest_detectable_gain'] == pytest.approx(derived['accept_threshold']['5'])
    assert derived['smallest_detectable_gain'] > settings.load()['target_gain']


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
    oracle = summary({name: [counts(10, 10, 10)] * 5 for name in cases}, side=None)
    review_noise.derive(summary(cases), oracle, settings.load())
    for key in review_noise.IDENTITY:
        other = summary({name: [counts(10, 10, 10)] * 5 for name in cases}, side=None)
        other['catalog_identity'][key] = 'other'
        with pytest.raises(ValueError, match=f'differ in {key}'):
            review_noise.derive(summary(cases), other, settings.load())
    fewer = summary({name: [counts(10, 10, 10)] * 5 for name in list(cases)[:29]}, side=None)
    with pytest.raises(ValueError, match='different review cases'):
        review_noise.derive(summary(cases), fewer, settings.load())


# ---------------------------------------------------------------------------
# Review noise conversion parity (full float precision)
# ---------------------------------------------------------------------------


def test_review_converted_record_matches_legacy_to_full_float_precision():
    legacy = json.loads((ROOT / 'loop/noise.json').read_text(encoding='utf-8'))
    record = json.loads((ROOT / 'adapters/review/noise.json').read_text(encoding='utf-8'))
    schema = contract.load_schema('noise_record')
    Draft202012Validator(schema, format_checker=FormatChecker()).validate(record)

    loaded = settings.load()
    converted = review_noise.convert_legacy_record(legacy, loaded, measured_at=record['measured_at'])
    assert converted == record

    old_derived = legacy['derived']
    # Exact IEEE-754 floating-point equality (not approx).
    assert record['sigma'] == old_derived['sigma'] == loaded['sigma']
    assert record['recommended_rounds'] == old_derived['rounds'] == loaded['rounds']
    assert record['guard_margins']['grounded_precision'] == old_derived['precision_margin'] == loaded['precision_margin']
    assert record['guard_margins']['augmented_precision'] == old_derived['precision_margin']
    assert record['guard_margins']['wrong_findings_per_case'] == old_derived['wrong_findings_margin'] == loaded['wrong_findings_margin']
    assert record['guard_margins']['unfinished'] == old_derived['incomplete_margin'] == loaded['incomplete_margin']

    for r_str, old_thresh in old_derived['accept_threshold'].items():
        assert record['accept_thresholds'][r_str] == old_thresh
        assert loaded.accept_threshold(int(r_str)) == old_thresh

    assert record['cases'] == list(loaded.splits.climb_cases)
    assert record['cases_sha256'] == noise.cases_sha256(loaded.splits.climb_cases)
    assert record['comparable_slots'] == loaded.comparable_slots()
    assert record['corpus_version'] == loaded.splits.corpus_version
    assert record['build_id'] == legacy['build']
    assert 'canary_reference' in record and record['canary_reference']['cases'] == legacy['canary']['cases']
    assert record['canary_reference']['reference'] == legacy['canary']['reference']
    assert record['canary_reference']['tolerance'] == legacy['canary']['tolerance']


# ---------------------------------------------------------------------------
# Fake agent for general `python -m loop noise` + staleness refusals
# ---------------------------------------------------------------------------


def _write_agent_toml(
    path: Path,
    *,
    name: str,
    repo_dir: Path,
    base_commit: str,
    noise_record_path: str = 'noise.json',
    primary_metric: str = 'pass_rate',
    primary_direction: str = 'maximize',
    target_gain: float = 0.1,
    guards: Sequence[Mapping[str, Any]] | None = None,
    comparable_slots: Mapping[str, Mapping[str, str]] | None = None,
    corpus_version: str = 'fake-v1',
    climb_cases: Sequence[str] = ('c1', 'c2', 'c3', 'c4'),
    rounds_max: int = 3,
    accept_z: float = 2.0,
) -> Path:
    def _toml_val(val: Any) -> str:
        if isinstance(val, bool):
            return 'true' if val else 'false'
        if isinstance(val, (int, float)):
            return str(val)
        if isinstance(val, (list, tuple)):
            return '[' + ', '.join(_toml_val(x) for x in val) + ']'
        return json.dumps(str(val))

    guard_list = list(
        guards
        or [
            {'name': 'err_guard', 'metric': 'error_rate', 'direction': 'minimize', 'margin_kind': 'noise_derived', 'noise_key': 'err_margin'},
            {'name': 'fail_guard', 'metric': 'failures', 'direction': 'minimize', 'margin_kind': 'noise_derived', 'noise_key': 'fail_margin'},
            {'name': 'cost_guard', 'metric': 'cost_per_case', 'direction': 'minimize', 'margin_kind': 'ratio', 'margin_value': 2.0},
        ]
    )
    comp_slots = dict(comparable_slots or {'solver': {'model': 'fake-solver-1'}})

    lines: list[str] = [
        f'name = {_toml_val(name)}',
        f'records_dataset = {_toml_val(f"fake/{name}")}',
        f'noise_record_path = {_toml_val(noise_record_path)}',
        'auto_open_pr = false',
        'max_proposal_attempts = 2',
        'stage_names = ["solve"]',
        '',
        '[primary_metric]',
        f'name = {_toml_val(primary_metric)}',
        f'direction = {_toml_val(primary_direction)}',
        f'target_gain = {_toml_val(target_gain)}',
        '',
    ]
    for g in guard_list:
        lines.append('[[guards]]')
        for k, v in g.items():
            if v is not None:
                lines.append(f'{k} = {_toml_val(v)}')
        lines.append('')
    for role, cfg in comp_slots.items():
        lines.extend([
            f'[slots.{role}]',
            'comparable = true',
            f'[slots.{role}.config]',
            *[f'{k} = {_toml_val(v)}' for k, v in cfg.items()],
            '',
        ])
    lines.extend([
        '[slots.proposer]',
        'comparable = false',
        '[slots.proposer.config]',
        'cli = "codex"',
        'model = "gpt-fake"',
        'effort = "low"',
        '',
        '[budgets]',
        f'rounds_max = {rounds_max}',
        'iteration_max_cost_usd_equiv = 50.0',
        'iteration_max_wall_hours = 2.0',
        'run_max_iterations = 0',
        'run_max_cost_usd_equiv = 500.0',
        'run_max_wall_hours = 24.0',
        'plateau_iterations = 2',
        'invalid_streak_stop = 2',
        'limit_backoff_minutes = 5.0',
        'max_unmerged_winners = 1',
        'concurrency = 1',
        'trial_retries = 0',
        'trial_max_wall_seconds = 60.0',
        '',
        '[splits]',
        f'corpus_version = {_toml_val(corpus_version)}',
        'min_matched_fraction = 0.8',
        'holdout_rounds = 1',
        'holdout_max_uses = 5',
        'baseline_max_age_days = 14.0',
        'keep_rejected_jobs = 1',
        'futility_stop = false',
        f'accept_z = {accept_z}',
        'canary_cases = 0',
        'canary_every = 0',
        f'climb_cases = {_toml_val(list(climb_cases))}',
        f'check_cases = {_toml_val(list(climb_cases))}',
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
        f'smoke_case = {_toml_val(climb_cases[0])}',
        '',
    ])
    path.write_text('\n'.join(lines), encoding='utf-8')
    return path


class RecordedRoundsAdapter:
    """Fake adapter replaying recorded per-round metrics without making model calls."""

    round_mode = 'batch'

    def __init__(self, round_metrics: Sequence[Mapping[str, float]], *, prereqs_calls: list[str] | None = None) -> None:
        self.round_metrics = list(round_metrics)
        self.prereqs_calls = prereqs_calls if prereqs_calls is not None else []
        self.round_calls: list[tuple[str, int, list[str]]] = []

    def check_prerequisites(self, agent_settings: contract.AgentSettings) -> None:
        self.prereqs_calls.append(agent_settings.name)

    def build_candidate(self, agent_settings: contract.AgentSettings, worktree: Path, commit_sha: str, out_dir: Path) -> contract.BuildResult:
        del worktree, out_dir
        return contract.BuildResult(build_id=commit_sha, commit=commit_sha, harness_layout=agent_settings.harness.layout, artifacts=())

    def validate_candidate(self, agent_settings: contract.AgentSettings, worktree: Path, base_commit: str, candidate_commit: str, smoke_case: str | None = None) -> contract.ValidationResult:
        del agent_settings, worktree, base_commit, candidate_commit, smoke_case
        return contract.ValidationResult(accepted=True)

    def run_round(
        self,
        agent_settings: contract.AgentSettings,
        build: contract.BuildResult,
        cases: Sequence[str],
        split: contract.SplitName,
        round_number: int,
        out_dir: Path,
    ) -> Sequence[contract.TrialRecord]:
        del out_dir
        self.round_calls.append((split, round_number, list(cases)))
        metrics = dict(self.round_metrics[round_number - 1])
        ts = datetime.now(timezone.utc).isoformat()
        return [
            contract.TrialRecord(
                schema_version=contract.SCHEMA_VERSIONS['trial_record'],
                trial_id=f'r{round_number}-{case_id}',
                run_id='noise',
                iteration=0,
                round_number=round_number,
                stage='noise',
                case_id=case_id,
                build_id=build.build_id,
                status='complete',
                scored=True,
                usage=contract.TrialUsage(seconds=1.0, cost_usd=0.0),
                metrics=metrics,
                started_at=ts,
                finished_at=ts,
            )
            for case_id in cases
        ]

    def score_trial_records(
        self,
        agent_settings: contract.AgentSettings,
        records: Sequence[contract.TrialRecord],
        split: contract.SplitName,
    ) -> contract.RoundSummary:
        by_round: dict[int, list[contract.TrialRecord]] = {}
        for rec in records:
            by_round.setdefault(rec.round_number, []).append(rec)
        entries: list[contract.RoundEntry] = []
        metric_keys = sorted({k for rec in records for k in rec.metrics})
        for rnum in sorted(by_round):
            recs = by_round[rnum]
            rmetrics = dict(self.round_metrics[rnum - 1])
            entries.append(
                contract.RoundEntry(
                    round_number=rnum,
                    job_id=f'noise-round-{rnum}',
                    expected=len(recs),
                    missing=0,
                    evaluated=len(recs),
                    failed=0,
                    incomplete=0,
                    completed_empty=0,
                    elapsed_seconds=float(len(recs)),
                    cost_usd=0.0,
                    cost_trials=len(recs),
                    tokens=contract.TokenUsage(),
                    metrics=rmetrics,
                )
            )
        spreads = {}
        for key in metric_keys:
            sp = noise.spread([float(e.metrics[key]) for e in entries if e.metrics.get(key) is not None])
            spreads[key] = contract.MetricSpread(defined_rounds=sp['n'], mean=sp['mean'], stddev=sp['sd'])
        return contract.RoundSummary(
            schema_version=contract.SCHEMA_VERSIONS['round_summary'],
            agent=agent_settings.name,
            split=split,
            build_id=records[0].build_id,
            comparable_slots=agent_settings.comparable_slots(),
            corpus_version=agent_settings.splits.corpus_version,
            rounds=tuple(entries),
            scores=spreads,
            cases={rec.case_id: tuple({'ok': 1} for _ in entries) for rec in records},
        )

    def fill_evidence_pack(self, agent_settings: contract.AgentSettings, records: Sequence[contract.TrialRecord], summary: contract.RoundSummary, out_dir: Path) -> contract.EvidencePackEnvelope:
        del records, out_dir
        return contract.EvidencePackEnvelope(
            schema_version=contract.SCHEMA_VERSIONS['evidence_pack'],
            notice='ok',
            agent=agent_settings.name,
            split='climb',
            corpus_version=agent_settings.splits.corpus_version,
            baseline_build_id=summary.build_id,
            rounds=len(summary.rounds),
            totals={},
            stage_signals={s: contract.StageSignal(trials_observed=0, failures=0, summary='ok') for s in agent_settings.stage_names},
            cases=(),
        )

    def confirm(self, agent_settings: contract.AgentSettings, baseline: contract.BuildResult, candidate: contract.BuildResult, out_dir: Path) -> contract.ConfirmationVerdict:
        del agent_settings, baseline, candidate, out_dir
        return 'confirmed'

    def land_winner(self, agent_settings: contract.AgentSettings, run_id: str, iteration: int, proposal: contract.Proposal, candidate: contract.BuildResult, scores: Mapping[str, Any], out_dir: Path, *, dry_run: bool = False) -> contract.LandingResult:
        del agent_settings, scores, out_dir
        return contract.LandingResult(run_id=run_id, iteration=iteration, branch='b', commit=candidate.commit, body_path='p', title='t', dry_run=dry_run)

    def usage_limit_patterns(self, agent_settings: contract.AgentSettings) -> Sequence[re.Pattern[str]]:
        del agent_settings
        return ()


def _setup_workspace(tmp_path: Path, git: Any, **toml_kwargs: Any) -> tuple[Path, Path, str]:
    suite_root = tmp_path / 'suite'
    suite_root.mkdir(parents=True, exist_ok=True)
    git(suite_root, 'init', '-q', '-b', 'main')
    commit(git, suite_root, {'README.md': 'suite\n', '.gitignore': 'artifacts/\nloop-runs/\n.cache/\n'})

    repo = tmp_path / 'upstream'
    repo.mkdir(parents=True, exist_ok=True)
    git(repo, 'init', '-q', '-b', 'main')
    base_commit = commit(git, repo, {'agent/solver.py': 'X = 1\n', 'tests/test_solver.py': 'assert True\n'})

    toml_path = tmp_path / 'agent.toml'
    _write_agent_toml(toml_path, name='fake-noise', repo_dir=repo, base_commit=base_commit, **toml_kwargs)
    return toml_path, suite_root, base_commit


def test_loop_noise_command_writes_valid_record_and_runs_via_unified_cli(tmp_path, git, real_git):
    toml_path, suite_root, base_commit = _setup_workspace(tmp_path, git, climb_cases=['c1', 'c2', 'c3', 'c4'], rounds_max=3)
    plugin_dir = tmp_path / 'plugins'
    plugin_dir.mkdir()
    (plugin_dir / 'recorded_adapter.py').write_text(
        'from pathlib import Path\n'
        'from loop import contract\n'
        'ROUNDS = [\n'
        '    {"pass_rate": 0.50, "error_rate": 0.10, "failures": 0.0, "cost_per_case": 1.0},\n'
        '    {"pass_rate": 0.55, "error_rate": 0.12, "failures": 1.0, "cost_per_case": 1.1},\n'
        '    {"pass_rate": 0.60, "error_rate": 0.14, "failures": 0.0, "cost_per_case": 1.2},\n'
        ']\n'
        'class Adapter:\n'
        '    round_mode = "batch"\n'
        '    def check_prerequisites(self, s): pass\n'
        '    def build_candidate(self, s, w, c, o): return contract.BuildResult(build_id=c, commit=c, harness_layout=s.harness.layout, artifacts=())\n'
        '    def validate_candidate(self, s, w, b, c, smoke_case=None): return contract.ValidationResult(accepted=True)\n'
        '    def run_round(self, s, b, cases, split, r, out_dir):\n'
        '        ts = "2026-12-14T12:00:00Z"\n'
        '        m = dict(ROUNDS[r - 1])\n'
        '        return [contract.TrialRecord(schema_version="loop.trial-record.v1", trial_id=f"{r}-{c}", run_id="n", iteration=0, round_number=r, stage="noise", case_id=c, build_id=b.build_id, status="complete", scored=True, usage=contract.TrialUsage(seconds=1.0, cost_usd=0.0), metrics=m, started_at=ts, finished_at=ts) for c in cases]\n'
        '    def score_trial_records(self, s, records, split):\n'
        '        by_r = {}\n'
        '        for rec in records: by_r.setdefault(rec.round_number, []).append(rec)\n'
        '        entries = [contract.RoundEntry(round_number=rn, job_id=f"j-{rn}", expected=len(rs), missing=0, evaluated=len(rs), failed=0, incomplete=0, completed_empty=0, elapsed_seconds=1.0, cost_usd=0.0, cost_trials=len(rs), tokens=contract.TokenUsage(), metrics=dict(ROUNDS[rn - 1])) for rn, rs in sorted(by_r.items())]\n'
        '        return contract.RoundSummary(schema_version="loop.round-summary.v1", agent=s.name, split=split, build_id=records[0].build_id, comparable_slots=s.comparable_slots(), corpus_version=s.splits.corpus_version, rounds=tuple(entries), scores={}, cases={r.case_id: tuple({"ok": 1} for _ in entries) for r in records})\n'
        '    def fill_evidence_pack(self, s, records, summary, out_dir): pass\n'
        '    def confirm(self, s, b, c, out_dir): return "confirmed"\n'
        '    def land_winner(self, s, r, i, p, c, sc, out_dir, *, dry_run=False): pass\n'
        '    def usage_limit_patterns(self, s): return ()\n'
        'def get_adapter(s=None): return Adapter()\n',
        encoding='utf-8',
    )
    env = dict(os.environ)
    env['PYTHONPATH'] = f'{ROOT}{os.pathsep}{plugin_dir}'
    env['PATH'] = f'{real_git.parent}{os.pathsep}{env["PATH"]}'

    proc = subprocess.run(
        [
            sys.executable,
            '-m',
            'loop',
            'noise',
            '--agent',
            str(toml_path),
            '--rounds',
            '3',
            '--adapter',
            'recorded_adapter:get_adapter',
        ],
        cwd=suite_root,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    record_path = toml_path.parent / 'noise.json'
    assert record_path.is_file()
    record = json.loads(record_path.read_text(encoding='utf-8'))
    assert record == json.loads(proc.stdout)
    Draft202012Validator(contract.load_schema('noise_record'), format_checker=FormatChecker()).validate(record)

    assert record['agent'] == 'fake-noise'
    assert record['build_id'] == base_commit
    assert record['corpus_version'] == 'fake-v1'
    assert record['comparable_slots'] == {'solver': {'model': 'fake-solver-1'}}
    assert record['cases'] == ['c1', 'c2', 'c3', 'c4']
    assert record['cases_sha256'] == noise.cases_sha256(['c1', 'c2', 'c3', 'c4'])
    assert record['rounds_measured'] == 3
    assert set(record['spreads']) >= {'pass_rate', 'error_rate', 'failures', 'cost_per_case'}
    expected_sigma = noise.spread([0.50, 0.55, 0.60])['sd_upper']
    assert record['sigma'] == pytest.approx(expected_sigma)
    assert record['recommended_rounds'] == 3
    assert set(record['accept_thresholds']) == {'1', '2', '3'}
    assert record['accept_thresholds']['2'] == pytest.approx(2.0 * expected_sigma * math.sqrt(2 / 2))
    assert 'err_guard' in record['guard_margins'] and 'fail_guard' in record['guard_margins']

    loaded = settings.load(toml_path)
    assert loaded['sigma'] == record['sigma']
    assert loaded['rounds'] == record['recommended_rounds']
    assert loaded['err_margin'] == record['guard_margins']['err_guard']
    assert loaded['fail_margin'] == record['guard_margins']['fail_guard']


@pytest.mark.parametrize(
    'metric_name, round_vals, target_gain, expected_floor',
    [
        # Rate primary metric with 0.5 in every round over 4 cases -> binomial sqrt(0.5*0.5/4) = 0.25.
        ('pass_rate', [0.5, 0.5, 0.5], 0.1, math.sqrt(0.5 * 0.5 / 4)),
        # Boundary rate 1.0 in every round over 4 cases -> Laplace-smoothed positive binomial floor.
        ('pass_rate', [1.0, 1.0, 1.0], 0.1, math.sqrt((1.0 / 6.0) * (5.0 / 6.0) / 4.0)),
        # Count primary metric with 4.0 in every round -> Poisson sqrt(4.0) = 2.0.
        ('bug_count', [4.0, 4.0, 4.0], 1.0, math.sqrt(4.0)),
        # Zero-event count metric -> Poisson floor sqrt(1.0) = 1.0.
        ('bug_count', [0.0, 0.0, 0.0], 1.0, 1.0),
    ],
    ids=['rate-mid', 'rate-boundary', 'count-nonzero', 'count-zero'],
)
def test_zero_observed_spread_produces_nonzero_floor(tmp_path, git, metric_name, round_vals, target_gain, expected_floor):
    toml_path, suite_root, _ = _setup_workspace(
        tmp_path,
        git,
        primary_metric=metric_name,
        target_gain=target_gain,
        guards=[
            {'name': 'err_guard', 'metric': 'error_rate', 'direction': 'minimize', 'margin_kind': 'noise_derived', 'noise_key': 'err_margin'},
            {'name': 'fail_guard', 'metric': 'failures', 'direction': 'minimize', 'margin_kind': 'noise_derived', 'noise_key': 'fail_margin'},
        ],
        climb_cases=['c1', 'c2', 'c3', 'c4'],
        rounds_max=3,
    )
    loaded = settings.load(toml_path)
    adapter = RecordedRoundsAdapter([
        {metric_name: val, 'error_rate': 0.2, 'failures': 0.0} for val in round_vals
    ])
    record = noise.measure(loaded, adapter=adapter, rounds_count=3, root=suite_root)
    assert record['spreads'][metric_name]['sd'] == 0.0
    assert record['sigma'] > 0.0
    assert record['sigma'] == pytest.approx(expected_floor)
    # Rate guard with zero spread gets binomial floor sqrt(0.2*0.8/4) = 0.2.
    assert record['guard_margins']['err_guard'] == pytest.approx(
        2.0 * math.sqrt(0.2 * 0.8 / 4.0) * math.sqrt(2.0 / record['recommended_rounds'])
    )
    # Count guard with zero events gets Poisson floor sqrt(1.0) = 1.0.
    assert record['guard_margins']['fail_guard'] == pytest.approx(
        2.0 * 1.0 * math.sqrt(2.0 / record['recommended_rounds'])
    )


@pytest.mark.parametrize(
    'cause, expected_substring',
    [
        ('missing', 'Missing noise record'),
        ('slots', 'comparable_slots'),
        ('corpus_version', 'corpus_version'),
        ('cases_changed', 'case list SHA-256'),
        ('cases_reordered', 'case list SHA-256'),
    ],
)
def test_staleness_or_missing_record_refuses_with_ledger_entry_and_spends_nothing(
    tmp_path, git, monkeypatch, capsys, cause, expected_substring
):
    toml_path, suite_root, _ = _setup_workspace(tmp_path, git, climb_cases=['c1', 'c2', 'c3', 'c4'], rounds_max=2)
    monkeypatch.setattr(looprun, 'ROOT', suite_root)
    monkeypatch.setattr(looprun, 'LOCK', tmp_path / 'locks/run.lock')
    monkeypatch.setattr(looprun, 'repository', lambda: 's' * 40)

    loaded = settings.load(toml_path)
    adapter = RecordedRoundsAdapter([
        {'pass_rate': 0.50, 'error_rate': 0.1, 'failures': 0.0, 'cost_per_case': 1.0},
        {'pass_rate': 0.60, 'error_rate': 0.2, 'failures': 1.0, 'cost_per_case': 1.0},
    ])
    if cause != 'missing':
        noise.measure(loaded, adapter=adapter, rounds_count=2, root=suite_root)
        adapter.round_calls.clear()
        adapter.prereqs_calls.clear()

    # Mutate settings TOML to create the staleness condition relative to the measured record.
    if cause == 'slots':
        toml_path.write_text(toml_path.read_text().replace('model = "fake-solver-1"', 'model = "fake-solver-2"'))
    elif cause == 'corpus_version':
        toml_path.write_text(toml_path.read_text().replace('corpus_version = "fake-v1"', 'corpus_version = "fake-v2"'))
    elif cause == 'cases_changed':
        toml_path.write_text(toml_path.read_text().replace('["c1", "c2", "c3", "c4"]', '["c1", "c2", "c3", "c5"]'))
    elif cause == 'cases_reordered':
        toml_path.write_text(toml_path.read_text().replace('["c1", "c2", "c3", "c4"]', '["c4", "c3", "c2", "c1"]'))

    # Never measures noise unasked; refuses before prerequisites, canary, or baseline rounds.
    def fail_if_called(*args, **kwargs):
        raise AssertionError('loop.run must never measure noise unasked')

    monkeypatch.setattr(noise, 'measure', fail_if_called)

    run_id = f'run-{cause}'
    exit_code = looprun.main(['--run', run_id, '--agent', str(toml_path)], adapter=adapter, root=suite_root)
    assert exit_code == 2
    assert adapter.round_calls == []
    assert adapter.prereqs_calls == []

    err = capsys.readouterr().err
    if cause == 'slots':
        assert 'fake-solver-1' in err and 'fake-solver-2' in err
    else:
        assert expected_substring in err

    run_dir = loop_paths.agent_paths(suite_root, 'fake-noise').run_dir(run_id)
    entries = ledger.read(run_dir)
    assert [e['kind'] for e in entries] == ['refusal']
    refusal = ledger._body(entries[0])
    assert refusal['gate'] == 'noise'
    if cause == 'slots':
        assert 'fake-solver-1' in refusal['reason'] and 'fake-solver-2' in refusal['reason']
    else:
        assert expected_substring in refusal['reason']


def test_staleness_also_refuses_on_resume_with_refusal_entry(tmp_path, git, monkeypatch):
    toml_path, suite_root, _ = _setup_workspace(tmp_path, git, climb_cases=['c1', 'c2'], rounds_max=2)
    monkeypatch.setattr(looprun, 'ROOT', suite_root)
    monkeypatch.setattr(looprun, 'LOCK', tmp_path / 'locks/run.lock')
    monkeypatch.setattr(looprun, 'repository', lambda: 's' * 40)

    loaded = settings.load(toml_path)
    adapter = RecordedRoundsAdapter([
        {'pass_rate': 0.50, 'error_rate': 0.1, 'failures': 0.0, 'cost_per_case': 1.0},
        {'pass_rate': 0.60, 'error_rate': 0.2, 'failures': 1.0, 'cost_per_case': 1.0},
    ])
    noise.measure(loaded, adapter=adapter, rounds_count=2, root=suite_root)
    assert looprun.main(['--run', 'run-res', '--agent', str(toml_path)], adapter=adapter, root=suite_root) == 0
    adapter.round_calls.clear()

    # Now mutate corpus_version so noise record is stale on resume.
    toml_path.write_text(toml_path.read_text().replace('corpus_version = "fake-v1"', 'corpus_version = "fake-v2"'))
    assert looprun.main(['--resume', 'run-res', '--agent', str(toml_path)], adapter=adapter, root=suite_root) == 2
    assert adapter.round_calls == []
    entries = ledger.read(loop_paths.agent_paths(suite_root, 'fake-noise').run_dir('run-res'))
    assert entries[-1]['kind'] == 'refusal'
    assert ledger._body(entries[-1])['gate'] == 'noise'
    assert 'corpus_version' in ledger._body(entries[-1])['reason']


def test_adapter_can_register_externally_measured_record(tmp_path, git, monkeypatch):
    toml_path, suite_root, base_commit = _setup_workspace(tmp_path, git, climb_cases=['c1', 'c2'], rounds_max=2)
    monkeypatch.setattr(looprun, 'ROOT', suite_root)
    monkeypatch.setattr(looprun, 'LOCK', tmp_path / 'locks/run.lock')
    monkeypatch.setattr(looprun, 'repository', lambda: 's' * 40)

    loaded = settings.load(toml_path)
    external = {
        'schema_version': contract.SCHEMA_VERSIONS['noise_record'],
        'agent': 'fake-noise',
        'measured_at': '2026-12-14T12:00:00Z',
        'corpus_version': 'fake-v1',
        'build_id': base_commit,
        'cases': ['c1', 'c2'],
        'comparable_slots': {'solver': {'model': 'fake-solver-1'}},
        'rounds_measured': 2,
        'primary_metric': 'pass_rate',
        'sigma': 0.03,
        'recommended_rounds': 2,
        'accept_z': 2.0,
        'target_gain': 0.1,
        'accept_thresholds': {'1': 0.03 * 2 * (2 ** 0.5), '2': 0.06},
        'guard_margins': {'err_guard': 0.04, 'fail_guard': 1.0},
        'canary_reference': None,
    }
    written = noise.register_record(external, loaded, root=suite_root)
    assert written.is_file()
    adapter = RecordedRoundsAdapter([
        {'pass_rate': 0.50, 'error_rate': 0.1, 'failures': 0.0, 'cost_per_case': 1.0},
        {'pass_rate': 0.55, 'error_rate': 0.1, 'failures': 0.0, 'cost_per_case': 1.0},
    ])
    assert looprun.main(['--run', 'run-reg', '--agent', str(toml_path)], adapter=adapter, root=suite_root) == 0
    entries = ledger.read(loop_paths.agent_paths(suite_root, 'fake-noise').run_dir('run-reg'))
    assert [e['kind'] for e in entries] == ['run-start', 'stop']
    assert 'noise_record_sha256' in ledger._body(entries[0])


def test_no_module_reads_derived_section_and_loop_noise_has_no_benchmark_or_adapter_imports(tmp_path):
    # 1. Review agent.toml has no [derived] table, and settings.load() rejects [derived].
    review_toml = tomllib.loads((ROOT / 'adapters/review/agent.toml').read_text(encoding='utf-8'))
    assert 'derived' not in review_toml

    with_derived = tmp_path / 'agent.toml'
    with_derived.write_text((ROOT / 'adapters/review/agent.toml').read_text(encoding='utf-8') + '\n[derived]\nsigma = 0.1\n')
    with pytest.raises(ValueError, match="Unknown loop settings in settings: \\['derived'\\]"):
        settings.load(with_derived)

    # 2. AST and source check: no module under loop/ or adapters/ reads `[derived]` or accesses 'derived' from TOML.
    for folder in (ROOT / 'loop', ROOT / 'adapters'):
        for py_file in sorted(folder.rglob('*.py')):
            text = py_file.read_text(encoding='utf-8')
            assert '[derived]' not in text, f'{py_file.relative_to(ROOT)} still mentions [derived]'
            tree = ast.parse(text, filename=str(py_file))
            for node in ast.walk(tree):
                # Reject any TOML/dict key lookup of 'derived' on settings data.
                if isinstance(node, ast.Constant) and node.value == 'derived':
                    # Allow only legacy converter reading old loop/noise.json inside adapters/review/noise.py.
                    if py_file == ROOT / 'adapters/review/noise.py':
                        continue
                    raise AssertionError(f'{py_file.relative_to(ROOT)}:{node.lineno} references literal "derived"')

    # 3. loop/noise.py has zero imports from benchmarks or adapters (static AST).
    noise_tree = ast.parse((ROOT / 'loop/noise.py').read_text(encoding='utf-8'), filename='loop/noise.py')
    for node in ast.walk(noise_tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith(('benchmarks', 'adapters')), alias.name
        elif isinstance(node, ast.ImportFrom) and node.module:
            assert not node.module.startswith(('benchmarks', 'adapters')), node.module


def test_run_can_start_after_noise_refusal_is_resolved(tmp_path, git, monkeypatch):
    toml_path, suite_root, _ = _setup_workspace(tmp_path, git, climb_cases=['c1', 'c2'], rounds_max=2)
    monkeypatch.setattr(looprun, 'ROOT', suite_root)
    monkeypatch.setattr(looprun, 'LOCK', tmp_path / 'locks/run.lock')
    monkeypatch.setattr(looprun, 'repository', lambda: 's' * 40)

    adapter = RecordedRoundsAdapter([
        {'pass_rate': 0.50, 'error_rate': 0.1, 'failures': 0.0, 'cost_per_case': 1.0},
        {'pass_rate': 0.60, 'error_rate': 0.2, 'failures': 1.0, 'cost_per_case': 1.0},
    ])
    # First attempt refuses because noise record is missing.
    assert looprun.main(['--run', 'run-recover', '--agent', str(toml_path)], adapter=adapter, root=suite_root) == 2
    assert adapter.round_calls == []

    # Measure noise, then start the same run cleanly.
    loaded = settings.load(toml_path)
    noise.measure(loaded, adapter=adapter, rounds_count=2, root=suite_root)
    assert looprun.main(['--run', 'run-recover', '--agent', str(toml_path)], adapter=adapter, root=suite_root) == 0
    entries = ledger.read(loop_paths.agent_paths(suite_root, 'fake-noise').run_dir('run-recover'))
    assert [e['kind'] for e in entries] == ['refusal', 'run-start', 'stop']


def test_review_noise_cli_converts_legacy_record_and_derives_from_summaries(tmp_path):
    out_path = tmp_path / 'converted.json'
    assert review_noise.main([
        '--convert', str(ROOT / 'loop/noise.json'),
        '--output', str(out_path),
        '--measured-at', '2026-11-28T00:00:00Z',
    ]) == 0
    assert json.loads(out_path.read_text(encoding='utf-8')) == json.loads(
        (ROOT / 'adapters/review/noise.json').read_text(encoding='utf-8')
    )

    climb = list(settings.load().splits.climb_cases)
    cases = {name: [counts(6, 6, 4 + (idx + r) % 2, unmatched_fp=idx % 2) for r in range(3)] for idx, name in enumerate(climb)}
    rev_path = tmp_path / 'reviewer.json'
    ora_path = tmp_path / 'oracle.json'
    rev_sum = summary(cases)
    rev_sum['catalog_identity'] = {
        'reviewbench_revision': '4f04392d6bf4941ab6f8a3ea0c15b449f4458864',
        'split': 'dev',
        'judge': 'openai/gpt-6.1-sol',
        'reviewer': settings.load()['reviewer'],
    }
    ora_sum = summary({name: [counts(10, 10, 10)] * 3 for name in climb}, side=None)
    ora_sum['catalog_identity'] = {
        'reviewbench_revision': '4f04392d6bf4941ab6f8a3ea0c15b449f4458864',
        'split': 'dev',
        'judge': 'openai/gpt-6.1-sol',
    }
    rev_path.write_text(json.dumps(rev_sum), encoding='utf-8')
    ora_path.write_text(json.dumps(ora_sum), encoding='utf-8')

    derived_out = tmp_path / 'from-summaries.json'
    assert review_noise.main([
        '--reviewer', str(rev_path),
        '--oracle', str(ora_path),
        '--output', str(derived_out),
    ]) == 0
    derived_record = json.loads(derived_out.read_text(encoding='utf-8'))
    Draft202012Validator(contract.load_schema('noise_record'), format_checker=FormatChecker()).validate(derived_record)
    assert derived_record['rounds_measured'] == 3
    assert derived_record['cases'] == climb

