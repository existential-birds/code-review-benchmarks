"""The loop run end to end with an in-memory agent: the command line, the per-agent lock, and what an adapter can stop."""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
from types import ModuleType
from typing import Any, Mapping, Sequence

import pytest

from loop import __main__ as loop_cli, contract, ledger, noise, paths as loop_paths, propose, run as looprun, settings
from real_git import commit


def _write_fake_agent_toml(
    path: Path,
    *,
    name: str,
    repo_dir: Path,
    base_commit: str,
    primary_metric: str = 'pass_rate',
    extra_budgets: Mapping[str, Any] | None = None,
    extra_splits: Mapping[str, Any] | None = None,
    auto_open_pr: bool = True,
) -> Path:
    budgets = {
        'rounds_max': 2,
        'iteration_max_cost_usd_equiv': 50.0,
        'iteration_max_wall_hours': 2.0,
        'run_max_iterations': 10,
        'run_max_cost_usd_equiv': 500.0,
        'run_max_wall_hours': 24.0,
        'plateau_iterations': 3,
        'invalid_streak_stop': 3,
        'limit_backoff_minutes': 5.0,
        'max_unmerged_winners': 1,
        'concurrency': 1,
        'trial_retries': 0,
        'trial_max_wall_seconds': 60.0,
        **(dict(extra_budgets) if extra_budgets else {}),
    }
    splits = {
        'corpus_version': 'fake-v1',
        'min_matched_fraction': 0.8,
        'holdout_rounds': 1,
        'holdout_max_uses': 5,
        'baseline_max_age_days': 14.0,
        'keep_rejected_jobs': 2,
        'futility_stop': False,
        'accept_z': 2.0,
        'canary_cases': 2,
        'canary_every': 0,
        'climb_cases': ['case-1', 'case-2'],
        'check_cases': ['case-2', 'case-1'],
        **(dict(extra_splits) if extra_splits else {}),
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
        f'auto_open_pr = {_toml_val(auto_open_pr)}',
        'max_proposal_attempts = 2',
        'stage_names = ["plan", "solve"]',
        'holdout_rule = "fake-no-worse"',
        '',
        '[primary_metric]',
        f'name = {_toml_val(primary_metric)}',
        'direction = "maximize"',
        'target_gain = 0.1',
        '',
        '[[guards]]',
        'name = "cost_per_case"',
        'metric = "cost_per_case"',
        'direction = "minimize"',
        'margin_kind = "ratio"',
        'margin_value = 2.0',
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
        *[f'{k} = {_toml_val(v)}' for k, v in splits.items()],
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
    ]
    path.write_text('\n'.join(lines), encoding='utf-8')
    climb_cases = list(splits['climb_cases'])
    noise_record = {
        'schema_version': contract.SCHEMA_VERSIONS['noise_record'],
        'agent': name,
        'measured_at': '2026-12-14T12:00:00Z',
        'corpus_version': str(splits['corpus_version']),
        'build_id': base_commit,
        'cases': climb_cases,
        'cases_sha256': noise.cases_sha256(climb_cases),
        'comparable_slots': {'solver': {'model': 'fake-solver-1'}},
        'rounds_measured': 2,
        'primary_metric': primary_metric,
        'sigma': 0.02,
        'recommended_rounds': 2,
        'accept_z': float(splits['accept_z']),
        'target_gain': 0.1,
        'accept_thresholds': {'1': 0.02 * float(splits['accept_z']) * (2 ** 0.5), '2': 0.02 * float(splits['accept_z'])},
        'guard_margins': {},
        'canary_reference': None,
    }
    (path.parent / noise_name).write_text(json.dumps(noise_record), encoding='utf-8')
    return path


class FakeAgentAdapter:
    """In-memory fake adapter implementing the full ``AgentAdapter`` contract."""

    round_mode = 'per_case'

    def __init__(
        self,
        *,
        outcomes: list[str] | None = None,
        confirm_words: list[str] | None = None,
        canaries: list[dict[str, Any]] | None = None,
        trial_cost_usd: float = 2.5,
        on_round: Any = None,
        usage_regex: str = r'FAKE_AGENT_QUOTA_EXCEEDED',
    ) -> None:
        self.outcomes = list(outcomes or [])
        self.confirm_words = list(confirm_words or [])
        self.canaries = list(canaries or [])
        self.trial_cost_usd = trial_cost_usd
        self.on_round = on_round
        self._usage_pattern = re.compile(usage_regex)
        self.builds: list[str] = []
        self.confirms: list[str] = []
        self.landings: list[tuple[str, int, bool]] = []
        self.canary_calls: list[str] = []
        self._commit_outcomes: dict[tuple[str, str, int], str] = {}

    def check_prerequisites(self, agent_settings: contract.AgentSettings) -> None:
        del agent_settings

    def build_candidate(
        self,
        agent_settings: contract.AgentSettings,
        worktree: Path,
        commit_sha: str,
        out_dir: Path,
    ) -> contract.BuildResult:
        del worktree
        out_dir.mkdir(parents=True, exist_ok=True)
        marker = out_dir / 'candidate.txt'
        marker.write_text(commit_sha, encoding='utf-8')
        marker_bytes = marker.read_bytes()
        self.builds.append(commit_sha)
        if self.outcomes and self.outcomes[0] == 'build_fail':
            self.outcomes.pop(0)
            raise RuntimeError('fake build failed')
        return contract.BuildResult(
            build_id=commit_sha,
            commit=commit_sha,
            harness_layout=agent_settings.harness.layout,
            artifacts=(
                contract.ArtifactEntry(
                    path=str(marker),
                    sha256=hashlib.sha256(marker_bytes).hexdigest(),
                    size_bytes=len(marker_bytes),
                    kind='build_marker',
                ),
            ),
        )

    def validate_candidate(
        self,
        agent_settings: contract.AgentSettings,
        worktree: Path,
        base_commit: str,
        candidate_commit: str,
        smoke_case: str | None = None,
    ) -> contract.ValidationResult:
        del agent_settings, worktree, base_commit, candidate_commit, smoke_case
        return contract.ValidationResult(accepted=True)

    def _outcome_for(self, build_id: str, split: contract.SplitName, round_number: int) -> str:
        if split == 'smoke' or build_id == 'baseline' or build_id == 'pinned' or build_id.startswith('base:'):
            return 'base'
        key = (build_id, split, round_number)
        if key not in self._commit_outcomes:
            self._commit_outcomes[key] = self.outcomes.pop(0) if self.outcomes else 'base'
        return self._commit_outcomes[key]

    def run_round(
        self,
        agent_settings: contract.AgentSettings,
        build: contract.BuildResult,
        cases: Sequence[str],
        split: contract.SplitName,
        round_number: int,
        out_dir: Path,
    ) -> Sequence[contract.TrialRecord]:
        if self.on_round is not None:
            self.on_round(agent_settings.name, split, round_number, cases)
        outcome = self._outcome_for(
            'baseline' if build.build_id == agent_settings.harness.baseline_commit else build.build_id,
            split,
            round_number,
        )
        if outcome == 'limit_raise':
            raise RuntimeError('worker exited 1: FAKE_AGENT_QUOTA_EXCEEDED')
        records: list[contract.TrialRecord] = []
        metric_name = agent_settings.primary_metric.name
        for case_id in cases:
            trial_id = f'{out_dir.parent.name}-r{round_number}-{case_id}'
            ts = datetime.now(timezone.utc).isoformat()
            if outcome == 'limit_log':
                log_dir = out_dir / 'jobs' / f'r{round_number}' / case_id
                log_dir.mkdir(parents=True, exist_ok=True)
                (log_dir / 'agent.log').write_text('FAKE_AGENT_QUOTA_EXCEEDED: try later\n', encoding='utf-8')
                records.append(
                    contract.TrialRecord(
                        schema_version=contract.SCHEMA_VERSIONS['trial_record'],
                        trial_id=trial_id,
                        run_id=out_dir.parent.name,
                        iteration=0,
                        round_number=round_number,
                        stage=split,
                        case_id=case_id,
                        build_id=build.build_id,
                        status='failed',
                        scored=False,
                        usage=contract.TrialUsage(seconds=1.0, cost_usd=self.trial_cost_usd),
                        metrics={},
                        started_at=ts,
                        finished_at=ts,
                    )
                )
                continue
            score = 0.80 if outcome == 'win' else 0.50
            records.append(
                contract.TrialRecord(
                    schema_version=contract.SCHEMA_VERSIONS['trial_record'],
                    trial_id=trial_id,
                    run_id=out_dir.parent.name,
                    iteration=0,
                    round_number=round_number,
                    stage=split,
                    case_id=case_id,
                    build_id=build.build_id,
                    status='complete',
                    scored=True,
                    usage=contract.TrialUsage(seconds=1.0, cost_usd=self.trial_cost_usd),
                    metrics={
                        metric_name: score,
                        'cost_per_case': 1.0,
                        'seconds_per_case': 1.0,
                    },
                    started_at=ts,
                    finished_at=ts,
                    agent_payload={'counts': {metric_name: score}},
                )
            )
        return records

    def score_trial_records(
        self,
        agent_settings: contract.AgentSettings,
        records: Sequence[contract.TrialRecord],
        split: contract.SplitName,
    ) -> contract.RoundSummary:
        metric_name = agent_settings.primary_metric.name
        by_round: dict[int, list[contract.TrialRecord]] = {}
        for rec in records:
            by_round.setdefault(rec.round_number, []).append(rec)
        round_entries: list[contract.RoundEntry] = []
        round_scores: list[float] = []
        cases_map: dict[str, list[dict[str, Any] | None]] = {}
        for round_number in sorted(by_round):
            recs = by_round[round_number]
            scored_vals = [float(r.metrics[metric_name]) for r in recs if r.scored and metric_name in r.metrics]
            if not scored_vals:
                raise RuntimeError('No scored trials in round')
            mean_val = sum(scored_vals) / len(scored_vals)
            round_scores.append(mean_val)
            round_entries.append(
                contract.RoundEntry(
                    round_number=round_number,
                    job_id=f'{recs[0].build_id}-round-{round_number}',
                    expected=len(recs),
                    missing=0,
                    evaluated=len(scored_vals),
                    failed=len(recs) - len(scored_vals),
                    incomplete=0,
                    completed_empty=0,
                    elapsed_seconds=sum(r.usage.seconds or 0.0 for r in recs),
                    cost_usd=sum(r.usage.cost_usd or 0.0 for r in recs),
                    cost_trials=len(recs),
                    tokens=contract.TokenUsage(),
                    metrics={
                        metric_name: mean_val,
                        'cost_per_case': 1.0,
                        'seconds_per_case': 1.0,
                    },
                )
            )
            for rec in recs:
                cases_map.setdefault(rec.case_id, []).append(
                    dict(rec.agent_payload.get('counts') or {}) if rec.scored else None
                )
        overall_mean = sum(round_scores) / len(round_scores)
        return contract.RoundSummary(
            schema_version=contract.SCHEMA_VERSIONS['round_summary'],
            agent=agent_settings.name,
            split=split,
            build_id=records[0].build_id,
            comparable_slots=agent_settings.comparable_slots(),
            corpus_version=agent_settings.splits.corpus_version,
            rounds=tuple(round_entries),
            scores={
                metric_name: contract.MetricSpread(
                    defined_rounds=len(round_scores),
                    mean=overall_mean,
                    stddev=0.0,
                )
            },
            cases={cid: tuple(vals) for cid, vals in cases_map.items()},
        )

    def fill_evidence_pack(
        self,
        agent_settings: contract.AgentSettings,
        records: Sequence[contract.TrialRecord],
        summary: contract.RoundSummary,
        out_dir: Path,
    ) -> contract.EvidencePackEnvelope:
        del out_dir
        seen_cases = sorted({r.case_id for r in records})
        return contract.EvidencePackEnvelope(
            schema_version=contract.SCHEMA_VERSIONS['evidence_pack'],
            notice='fake climb evidence',
            agent=summary.agent,
            split='climb',
            corpus_version=agent_settings.splits.corpus_version,
            baseline_build_id=summary.build_id,
            rounds=len(summary.rounds),
            totals={'trials': len(records)},
            stage_signals={
                stage: contract.StageSignal(trials_observed=len(records), failures=0, summary='ok')
                for stage in agent_settings.stage_names
            },
            cases=tuple(
                {'case_id': cid, 'evidence_id': f'ev:{cid}', 'status': 'ok'}
                for cid in seen_cases
            ),
        )

    def confirm(
        self,
        agent_settings: contract.AgentSettings,
        baseline: contract.BuildResult,
        candidate: contract.BuildResult,
        out_dir: Path,
    ) -> contract.ConfirmationVerdict:
        del agent_settings, baseline, out_dir
        self.confirms.append(candidate.commit)
        word = self.confirm_words.pop(0) if self.confirm_words else 'confirmed'
        if word == 'kill':
            raise KeyboardInterrupt
        if word == 'limit':
            raise RuntimeError('held-out failed: FAKE_AGENT_QUOTA_EXCEEDED')
        return word  # type: ignore[return-value]

    def land_winner(
        self,
        agent_settings: contract.AgentSettings,
        run_id: str,
        iteration: int,
        proposal: contract.Proposal,
        candidate: contract.BuildResult,
        scores: Mapping[str, Any],
        out_dir: Path,
        *,
        dry_run: bool = False,
    ) -> contract.LandingResult:
        del agent_settings, proposal, scores
        out_dir.mkdir(parents=True, exist_ok=True)
        body = out_dir / f'{iteration}.md'
        body.write_text(f'# Winner #{iteration}\n', encoding='utf-8')
        self.landings.append((run_id, iteration, dry_run))
        return contract.LandingResult(
            run_id=run_id,
            iteration=iteration,
            branch=f'loop/{run_id}/{iteration}',
            commit=candidate.commit,
            body_path=str(body),
            title=f'Winner #{iteration}',
            dry_run=dry_run,
            url=None if dry_run else f'https://example.invalid/pr/{iteration}',
        )

    def usage_limit_patterns(self, agent_settings: contract.AgentSettings) -> Sequence[re.Pattern[str]]:
        del agent_settings
        return (self._usage_pattern,)

    def run_canary(
        self,
        agent_settings: contract.AgentSettings,
        name: str,
        out_dir: Path,
    ) -> dict[str, Any]:
        del agent_settings, out_dir
        self.canary_calls.append(name)
        if self.canaries:
            return dict(self.canaries.pop(0))
        return {'verdict': 'stable', 'job': name, 'moved': []}


def _make_agent_workspace(
    root: Path,
    git: Any,
    *,
    name: str = 'fake-agent',
    extra_budgets: Mapping[str, Any] | None = None,
    extra_splits: Mapping[str, Any] | None = None,
    auto_open_pr: bool = True,
) -> tuple[Path, Path, str]:
    """Create a real external git repo for ``name`` and a valid ``agent.toml`` under ``root``."""
    repo = root / 'upstream' / name
    repo.mkdir(parents=True, exist_ok=True)
    git(repo, 'init', '-q', '-b', 'main')
    base_commit = commit(git, repo, {'agent/solver.py': 'VALUE = 0\n', 'tests/test_solver.py': 'assert True\n'})
    toml_path = root / f'{name}.toml'
    _write_fake_agent_toml(
        toml_path,
        name=name,
        repo_dir=repo,
        base_commit=base_commit,
        extra_budgets=extra_budgets,
        extra_splits=extra_splits,
        auto_open_pr=auto_open_pr,
    )
    return toml_path, repo, base_commit


def _install_fake_proposer(monkeypatch: pytest.MonkeyPatch, root: Path) -> list[int]:
    """Patch ``propose.launch``/``stop`` so every proposal writes a real edit and proposal.json."""
    counter = [0]
    script_dir = root / '.fake-proposer'
    script_dir.mkdir(parents=True, exist_ok=True)
    proposer_script = script_dir / 'propose_step.py'
    proposer_script.write_text(
        'import json, pathlib, sys\n'
        'scratch = pathlib.Path(sys.argv[1])\n'
        'idx = int(sys.argv[2])\n'
        '(scratch / "work/agent/solver.py").write_text(f"VALUE = {idx}\\n", encoding="utf-8")\n'
        'proposal = {\n'
        '    "schema_version": "loop.proposal.v1",\n'
        '    "hypothesis": f"Hypothesis #{idx}",\n'
        '    "category": f"category-{idx}",\n'
        '    "diagnosis": {\n'
        '        "bottleneck_stage": "solve",\n'
        '        "intended_behaviour": "Improve pass_rate",\n'
        '        "observed_signal": "index.json Base score is 0.50",\n'
        '        "corrective_edit": f"Set VALUE = {idx}",\n'
        '    },\n'
        '    "change": {"pattern": f"value-{idx}", "description": f"Set VALUE = {idx}"},\n'
        '    "prediction": "pass_rate increases",\n'
        '    "quality_guardrails": ["No regressions in cost_per_case"],\n'
        '    "rejection_criterion": "Reject if pass_rate stays flat",\n'
        '    "evidence": ["index.json"],\n'
        '    "files": ["agent/solver.py"],\n'
        '    "message": f"feat(solver): try value {idx}",\n'
        '    "differs_from": [],\n'
        '}\n'
        '(scratch / "out/proposal.json").write_text(json.dumps(proposal), encoding="utf-8")\n',
        encoding='utf-8',
    )

    def fake_launch(slot, scratch, name):
        del slot, name
        counter[0] += 1
        return [sys.executable, str(proposer_script), str(scratch), str(counter[0])]

    monkeypatch.setattr(propose, 'launch', fake_launch)
    monkeypatch.setattr(propose, 'stop', lambda name: None)
    return counter


def _make_git_root(root: Path, git: Any) -> str:
    git(root, 'init', '-q', '-b', 'main')
    return commit(
        git,
        root,
        {
            'README.md': 'fake loop suite\n',
            '.gitignore': 'artifacts/\nloop-runs/\n.cache/\nconfirmations/\njobs/\n',
        },
    )


def _setup_fake_run_env(
    root: Path,
    git: Any,
    monkeypatch: pytest.MonkeyPatch,
    *,
    name: str = 'fake-agent',
    extra_budgets: Mapping[str, Any] | None = None,
    extra_splits: Mapping[str, Any] | None = None,
    auto_open_pr: bool = True,
) -> tuple[Path, Path, list[float]]:
    suite_root = root / 'suite'
    suite_root.mkdir(parents=True, exist_ok=True)
    _make_git_root(suite_root, git)
    toml_path, _, _ = _make_agent_workspace(
        root,
        git,
        name=name,
        extra_budgets=extra_budgets,
        extra_splits=extra_splits,
        auto_open_pr=auto_open_pr,
    )
    _install_fake_proposer(monkeypatch, root)
    sleeps: list[float] = []
    monkeypatch.setattr(looprun, 'ROOT', suite_root)
    monkeypatch.setattr(looprun, 'LOCK', root / 'locks/loop.lock')
    monkeypatch.setattr(looprun, 'sleep', sleeps.append)
    return toml_path, suite_root, sleeps


def _bodies(suite_root: Path, agent: str, run_id: str) -> list[tuple[str, dict[str, Any]]]:
    entries = ledger.read(loop_paths.agent_paths(suite_root, agent).run_dir(run_id))
    return [(entry['kind'], ledger._body(entry)) for entry in entries]


def test_the_command_line_runs_an_agent_with_the_adapter_it_names(tmp_path: Path, git: Any, real_git: Path) -> None:
    suite_root = tmp_path / 'suite'
    suite_root.mkdir()
    _make_git_root(suite_root, git)
    toml_path, _, base_commit = _make_agent_workspace(
        tmp_path, git, name='cli-agent', extra_budgets={'run_max_iterations': 0})
    # Keeps this run's ledger and lock out of the repository's.
    runner = (
        'import pathlib, runpy, sys\n'
        'import loop.run\n'
        'loop.run.ROOT = pathlib.Path.cwd()\n'
        'loop.run.LOCK = pathlib.Path.cwd().parent / "cli.lock"\n'
        'runpy.run_module("loop", run_name="__main__", alter_sys=True)\n'
    )
    tests = Path(__file__).resolve().parent
    result = subprocess.run(
        [sys.executable, '-c', runner, 'run', '--agent', str(toml_path), '--run', 'cli-run',
         '--adapter', 'test_loop_general:FakeAgentAdapter'],
        cwd=suite_root, capture_output=True, text=True, check=False,
        env={**os.environ, 'PYTHONPATH': f'{tests.parent}{os.pathsep}{tests}',
             'PATH': f'{real_git.parent}{os.pathsep}{os.environ["PATH"]}'})
    assert result.returncode == 0, result.stderr
    assert 'Best pass_rate gain on dev: none scored' in result.stdout
    (first, start), (last, stop) = _bodies(suite_root, 'cli-agent', 'cli-run')
    assert (first, start['baseline_commit']) == ('run-start', base_commit)
    assert (last, stop['reason']) == ('stop', 'budget')


def test_the_command_line_refuses_no_command_and_one_it_does_not_have(capsys: pytest.CaptureFixture[str]) -> None:
    assert loop_cli.main([]) == 2
    assert loop_cli.main(['climb']) == 2
    assert "Unknown loop command 'climb'" in capsys.readouterr().err


def test_an_adapter_is_named_by_class_factory_or_instance_and_must_implement_the_contract(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    loaded = settings.load(_write_fake_agent_toml(tmp_path / 'agent.toml', name='nobody', repo_dir=tmp_path,
                                                  base_commit='a' * 40))
    module, instance = ModuleType('downstream'), FakeAgentAdapter()
    monkeypatch.setitem(sys.modules, 'downstream', module)
    vars(module).update(Class=FakeAgentAdapter, instance=instance, other=object(),
                        get_adapter=lambda agent: FakeAgentAdapter(confirm_words=[agent.name]))

    assert isinstance(loop_paths.resolve_adapter(loaded, 'downstream:Class'), FakeAgentAdapter)
    assert loop_paths.resolve_adapter(loaded, 'downstream:instance') is instance
    for spec in ('downstream:get_adapter', 'downstream'):
        assert loop_paths.resolve_adapter(loaded, spec).confirm_words == ['nobody']  # type: ignore[attr-defined]
    # What the run passes to the process that confirms.
    assert loop_paths.adapter_spec_for(instance, 'nobody') == f'{__name__}:FakeAgentAdapter'
    with pytest.raises(TypeError, match='does not implement AgentAdapter'):
        loop_paths.resolve_adapter(loaded, 'downstream:other')
    with pytest.raises(LookupError, match="No adapter module 'adapters.nobody'"):
        loop_paths.resolve_adapter(loaded)


def test_two_agents_run_at_once_and_a_second_run_of_one_is_refused_naming_the_first(
    tmp_path: Path, git: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    suite_root = tmp_path / 'suite'
    suite_root.mkdir()
    _make_git_root(suite_root, git)
    agents = {name: _make_agent_workspace(tmp_path, git, name=name, extra_budgets={'run_max_iterations': 0})[0]
              for name in ('alpha', 'beta')}
    monkeypatch.setattr(looprun, 'LOCK', tmp_path / 'locks/loop.lock')
    both_running = threading.Barrier(2, timeout=30)
    codes: dict[str, int] = {}

    def start(agent: str, run_id: str, on_round: Any = None) -> None:
        codes[run_id] = looprun.main(['--run', run_id, '--agent', str(agents[agent])],
                                     adapter=FakeAgentAdapter(on_round=on_round), root=suite_root)

    def on_round(agent: str, split: str, round_number: int, cases: Sequence[str]) -> None:
        if round_number == 1 and f'{agent}-again' not in codes:
            codes[f'{agent}-again'] = -1
            both_running.wait()
            if agent == 'alpha':
                start('alpha', 'alpha-again')

    threads = [threading.Thread(target=start, args=(agent, f'{agent}-1', on_round)) for agent in agents]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)

    # Beta's -1 stands: only alpha tried again.
    assert codes == {'alpha-1': 0, 'beta-1': 0, 'alpha-again': 2, 'beta-again': -1}
    assert 'Another loop is running on this machine (agent alpha, run alpha-1' in capsys.readouterr().err
    assert not loop_paths.agent_paths(suite_root, 'alpha').run_dir('alpha-again').exists()


@pytest.mark.parametrize('overrides, agent, reason, detail, sleeps', [
    ({}, {'outcomes': ['win'] * 4, 'confirm_words': ['regressed']}, 'held-out-regression', '', []),
    ({'extra_splits': {'holdout_max_uses': 1}}, {'outcomes': ['win'] * 8, 'confirm_words': ['not-confirmed']},
     'held-out-worn', 'holdout_max_uses', []),
    ({'extra_splits': {'canary_every': 1}},
     {'canaries': [{'verdict': 'stable', 'job': 'c0', 'moved': []},
                   {'verdict': 'drifted', 'job': 'c1', 'moved': ['case-1']}]}, 'judge-drift', 'case-1', []),
    ({}, {'outcomes': ['limit_log'] * 2}, 'infrastructure', 'limit_backoff_minutes', [300.0]),
], ids=['confirmation-regressed', 'held-out-worn', 'canary-drifted', 'usage-limit'])
def test_what_the_adapter_reports_stops_the_run(
    tmp_path: Path, git: Any, monkeypatch: pytest.MonkeyPatch, overrides: dict[str, Any], agent: dict[str, Any],
    reason: str, detail: str, sleeps: list[float],
) -> None:
    toml_path, suite_root, slept = _setup_fake_run_env(tmp_path, git, monkeypatch, **overrides)
    assert looprun.main(['--run', 'run', '--agent', str(toml_path)], adapter=FakeAgentAdapter(**agent),
                        root=suite_root) == 0
    kind, stop = _bodies(suite_root, 'fake-agent', 'run')[-1]
    assert (kind, stop['reason']) == ('stop', reason) and detail in stop['detail']
    assert slept == sleeps


def test_a_run_drops_an_iteration_over_its_cost_resumes_a_crash_and_ends_when_its_winner_merges(
    tmp_path: Path, git: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    toml_path, suite_root, _ = _setup_fake_run_env(
        tmp_path, git, monkeypatch, extra_budgets={'iteration_max_cost_usd_equiv': 8.0})
    adapter = FakeAgentAdapter(outcomes=['base', 'win', 'win', 'win', 'win'], confirm_words=['kill', 'confirmed'])

    def price_the_first_iteration(*_: object) -> None:
        # Its two cases cost $10 in the first of two rounds.
        adapter.trial_cost_usd = 5.0 if len(adapter.builds) == 1 else 0.5

    adapter.on_round = price_the_first_iteration

    def run(*arguments: str) -> int:
        return looprun.main([*arguments, '--agent', str(toml_path)], adapter=adapter, root=suite_root)

    with pytest.raises(KeyboardInterrupt):
        run('--run', 'run')
    (_, _), (_, costly), (_, winner) = _bodies(suite_root, 'fake-agent', 'run')
    assert costly['verdict']['verdict'] == 'invalid' and costly['cost']['trials'] == 2
    assert 'iteration_max_cost_usd_equiv' in costly['verdict']['reasons'][0]
    assert winner['verdict']['verdict'] == 'accepted-on-dev'

    assert run('--resume', 'run') == 0
    assert 'Best pass_rate gain on dev: +0.3000 on the climb set, #2' in capsys.readouterr().out
    entries = _bodies(suite_root, 'fake-agent', 'run')
    assert [kind for kind, _ in entries[3:]] == ['confirmation', 'landing', 'stop']
    assert (entries[3][1]['verdict'], entries[-1][1]['reason']) == ('confirmed', 'winner-awaiting-merge')
    assert adapter.landings == [('run', 2, False)]

    ledger.append(loop_paths.agent_paths(suite_root, 'fake-agent').run_dir('run'), 'merge', {
        'iteration': 2, 'url': 'https://example.invalid/pr/2', 'merge_commit': 'm' * 40}, agent='fake-agent')
    assert run('--resume', 'run') == 0
    assert _bodies(suite_root, 'fake-agent', 'run')[-1][1]['reason'] == 'winner-merged'
