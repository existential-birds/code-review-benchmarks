"""End-to-end tests of the agent-agnostic loop contract (#775).

Covers:
1. AST + subprocess runtime isolation: nothing under ``loop/`` imports ``benchmarks`` or ``adapters``.
2. Unified CLI (``python -m loop run --agent ...``) and ``python -m loop.run`` compatibility.
3. One run per agent: concurrent execution of two distinct fake agents and refusal naming the holder
   when a second run for the same agent starts while the lock is held.
4. Budgets (iteration and run cost/wall-time/count), usage limits via ``adapter.usage_limit_patterns``,
   canary hook, all 8 stop reasons in ``docs/loop.md``, crash-and-resume, and primary-metric reporting.
"""
from __future__ import annotations

import ast
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import time
from typing import Any, Mapping, Sequence

import pytest

from loop import __main__ as loop_cli, contract, ledger, noise, paths as loop_paths, propose, run as looprun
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


def test_nothing_under_loop_imports_benchmarks_or_adapters():
    """Static AST check + fresh-subprocess runtime check prove ``loop/`` is decoupled."""
    loop_dir = Path(__file__).resolve().parents[1] / 'loop'
    offenders: list[tuple[str, int, str]] = []
    for py_file in sorted(loop_dir.rglob('*.py')):
        tree = ast.parse(py_file.read_text(encoding='utf-8'), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == 'benchmarks' or alias.name.startswith('benchmarks.') or alias.name == 'adapters' or alias.name.startswith('adapters.'):
                        offenders.append((py_file.name, node.lineno, alias.name))
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ''
                if mod == 'benchmarks' or mod.startswith('benchmarks.') or mod == 'adapters' or mod.startswith('adapters.'):
                    offenders.append((py_file.name, node.lineno, mod))
    assert offenders == []

    # Fresh Python process importing core loop modules must not load benchmarks or adapters.
    repo_root = Path(__file__).resolve().parents[1]
    script = (
        'import importlib, sys\n'
        'for m in ("loop", "loop.__main__", "loop.run", "loop.iterate", "loop.decide", '
        '"loop.guard", "loop.rounds", "loop.confirm", "loop.propose", "loop.proposers", '
        '"loop.ledger", "loop.paths", "loop.settings", "loop.slots", "loop.prune", "loop.restore", '
        '"loop.strength", "loop.canary", "loop.land", "loop.noise", "loop.sets", "loop.replay"):\n'
        '    importlib.import_module(m)\n'
        'bad = [k for k in sys.modules if k == "benchmarks" or k.startswith("benchmarks.") '
        'or k == "adapters" or k.startswith("adapters.")]\n'
        'assert not bad, f"Unexpectedly imported: {bad}"\n'
    )
    proc = subprocess.run(
        [sys.executable, '-c', script],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


def test_unified_cli_runs_fake_agent_from_subprocess_and_reports_primary_metric(tmp_path, git, real_git):
    """``python -m loop run --agent ...`` works end-to-end with zero benchmarks/adapters imports."""
    suite_root = tmp_path / 'suite'
    suite_root.mkdir()
    _make_git_root(suite_root, git)
    toml_path, _, base_commit = _make_agent_workspace(
        tmp_path,
        git,
        name='cli-agent',
        extra_budgets={'run_max_iterations': 0},
    )
    plugin_dir = tmp_path / 'plugins'
    plugin_dir.mkdir()
    (plugin_dir / 'cli_fake_adapter.py').write_text(
        'from pathlib import Path\n'
        'from loop import contract\n'
        'class Adapter:\n'
        '    round_mode = "batch"\n'
        '    def check_prerequisites(self, s): pass\n'
        '    def build_candidate(self, s, w, c, o): return contract.BuildResult(build_id=c, commit=c, harness_layout=s.harness.layout, artifacts=())\n'
        '    def validate_candidate(self, s, w, b, c, smoke_case=None): return contract.ValidationResult(accepted=True)\n'
        '    def run_round(self, s, b, cases, split, r, out_dir):\n'
        '        ts = "2026-12-01T12:00:00+00:00"\n'
        '        return [contract.TrialRecord(schema_version="loop.trial-record.v1", trial_id=f"{r}-{c}", run_id="r1", iteration=0, round_number=r, stage=split, case_id=c, build_id=b.build_id, status="complete", scored=True, usage=contract.TrialUsage(seconds=1.0, cost_usd=1.0), metrics={s.primary_metric.name: 0.5, "cost_per_case": 1.0, "seconds_per_case": 1.0}, started_at=ts, finished_at=ts) for c in cases]\n'
        '    def score_trial_records(self, s, records, split):\n'
        '        m = s.primary_metric.name\n'
        '        by_r = {}\n'
        '        for rec in records: by_r.setdefault(rec.round_number, []).append(rec)\n'
        '        entries = [contract.RoundEntry(round_number=rn, job_id=f"j-{rn}", expected=len(rs), missing=0, evaluated=len(rs), failed=0, incomplete=0, completed_empty=0, elapsed_seconds=1.0, cost_usd=1.0, cost_trials=len(rs), tokens=contract.TokenUsage(), metrics={m: 0.5, "cost_per_case": 1.0, "seconds_per_case": 1.0}) for rn, rs in sorted(by_r.items())]\n'
        '        return contract.RoundSummary(schema_version="loop.round-summary.v1", agent=s.name, split=split, build_id=records[0].build_id, comparable_slots=s.comparable_slots(), corpus_version=s.splits.corpus_version, rounds=tuple(entries), scores={m: contract.MetricSpread(defined_rounds=len(entries), mean=0.5, stddev=0.0)}, cases={r.case_id: tuple({"ok": 1} for _ in entries) for r in records})\n'
        '    def fill_evidence_pack(self, s, records, summary, out_dir):\n'
        '        return contract.EvidencePackEnvelope(schema_version="loop.evidence-pack.v1", notice="ok", agent=s.name, split="climb", corpus_version=s.splits.corpus_version, baseline_build_id=summary.build_id, rounds=len(summary.rounds), totals={}, stage_signals={st: contract.StageSignal(trials_observed=len(records), failures=0, summary="ok") for st in s.stage_names}, cases=())\n'
        '    def confirm(self, s, b, c, out_dir): return "confirmed"\n'
        '    def land_winner(self, s, r, i, p, c, sc, out_dir, *, dry_run=False): return contract.LandingResult(run_id=r, iteration=i, branch="b", commit=c.commit, body_path="p", title="t", dry_run=dry_run)\n'
        '    def usage_limit_patterns(self, s): return ()\n'
        'def get_adapter(s=None): return Adapter()\n',
        encoding='utf-8',
    )
    repo_root = Path(__file__).resolve().parents[1]
    env = dict(os.environ)
    env['PYTHONPATH'] = f'{repo_root}{os.pathsep}{plugin_dir}'
    env['PATH'] = f'{real_git.parent}{os.pathsep}{env["PATH"]}'

    runner = (
        'import pathlib, runpy, sys\n'
        'import loop.guard as lg, loop.run as lr\n'
        f'lg.GIT = {str(real_git)!r}\n'
        'lr.ROOT = pathlib.Path.cwd()\n'
        f'lr.LOCK = pathlib.Path({str(tmp_path / "cli.lock")!r})\n'
        f'sys.argv = ["loop", "run", "--agent", {str(toml_path)!r}, '
        '"--adapter", "cli_fake_adapter:get_adapter", "--run", "cli-run-1"]\n'
        'runpy.run_module("loop", run_name="__main__")\n'
    )
    proc = subprocess.run(
        [sys.executable, '-c', runner],
        cwd=suite_root,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert 'Best pass_rate gain on dev:' in proc.stdout
    assert 'Stopped: budget: 0 iterations, run_max_iterations' in proc.stdout
    entries = ledger.read(loop_paths.agent_paths(suite_root, 'cli-agent').run_dir('cli-run-1'))
    assert [e['kind'] for e in entries] == ['run-start', 'stop']
    assert entries[0]['agent'] == 'cli-agent'
    assert ledger._body(entries[0])['baseline_commit'] == base_commit

    # Subcommand & backwards-compat --help checks via real CLI modules.
    help_unified = subprocess.run(
        [sys.executable, '-m', 'loop', '--help'],
        cwd=repo_root,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert help_unified.returncode == 0 and 'run' in help_unified.stdout
    help_compat = subprocess.run(
        [sys.executable, '-m', 'loop.run', '--help'],
        cwd=repo_root,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert help_compat.returncode == 0 and '--agent' in help_compat.stdout
    assert loop_cli.main(['--help']) == 0
    assert loop_cli.main([]) == 2


def test_two_agents_run_concurrently_while_second_run_of_same_agent_refuses_naming_holder(
    tmp_path, git, monkeypatch, capsys
):
    """Two distinct agents execute concurrently under separate per-agent locks and roots;
    a second concurrent run of either agent refuses and names the lock holder."""
    suite_root = tmp_path / 'suite'
    suite_root.mkdir()
    _make_git_root(suite_root, git)
    alpha_toml, _, _ = _make_agent_workspace(tmp_path, git, name='alpha', extra_budgets={'run_max_iterations': 0})
    beta_toml, _, _ = _make_agent_workspace(tmp_path, git, name='beta', extra_budgets={'run_max_iterations': 0})
    monkeypatch.setattr(looprun, 'ROOT', suite_root)
    monkeypatch.setattr(looprun, 'LOCK', tmp_path / 'locks/loop.lock')

    both_entered = threading.Barrier(2, timeout=10)
    entered_agents: list[str] = []
    entered_lock = threading.Lock()
    same_agent_refusal: dict[str, Any] = {}

    def on_round(agent_name: str, split: str, round_number: int, cases: Sequence[str]) -> None:
        del split, cases
        if round_number == 1:
            with entered_lock:
                if agent_name in entered_agents:
                    return
                entered_agents.append(agent_name)
            both_entered.wait()
            if agent_name == 'alpha':
                # While alpha holds its lock, a second run of alpha must refuse and name the holder.
                same_agent_refusal['code'] = looprun.main(
                    ['--run', 'alpha-dup', '--agent', str(alpha_toml)],
                    adapter=FakeAgentAdapter(),
                    root=suite_root,
                )

    alpha_adapter = FakeAgentAdapter(on_round=on_round)
    beta_adapter = FakeAgentAdapter(on_round=on_round)
    results: dict[str, int] = {}
    errors: list[BaseException] = []

    def worker(agent_name: str, toml: Path, adapter: FakeAgentAdapter, run_id: str) -> None:
        try:
            results[agent_name] = looprun.main(
                ['--run', run_id, '--agent', str(toml)],
                adapter=adapter,
                root=suite_root,
            )
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    t1 = threading.Thread(target=worker, args=('alpha', alpha_toml, alpha_adapter, 'alpha-1'))
    t2 = threading.Thread(target=worker, args=('beta', beta_toml, beta_adapter, 'beta-1'))
    t1.start()
    t2.start()
    t1.join(timeout=15)
    t2.join(timeout=15)

    assert not errors
    assert sorted(entered_agents) == ['alpha', 'beta']
    assert results == {'alpha': 0, 'beta': 0}
    assert same_agent_refusal['code'] == 2
    err = capsys.readouterr().err
    assert 'Another loop is running on this machine' in err
    assert 'agent alpha, run alpha-1' in err
    assert looprun.lock_path('alpha') != looprun.lock_path('beta')
    assert (loop_paths.agent_paths(suite_root, 'alpha').run_dir('alpha-1') / 'ledger.jsonl').is_file()
    assert (loop_paths.agent_paths(suite_root, 'beta').run_dir('beta-1') / 'ledger.jsonl').is_file()
    assert not loop_paths.agent_paths(suite_root, 'alpha').run_dir('alpha-dup').exists()


@pytest.mark.parametrize(
    'stop_case',
    [
        'plateau',
        'budget_iterations',
        'budget_cost',
        'budget_wall_hours',
        'held-out-regression',
        'judge-drift',
        'winner-awaiting-merge',
        'winner-merged',
        'held-out-worn',
        'infrastructure_streak',
        'infrastructure_limit',
    ],
)
def test_fake_agent_reaches_every_stop_reason_and_reports_primary_metric(tmp_path, git, monkeypatch, capsys, stop_case):
    """Real ``loop.run`` + ``loop.iterate`` reach every stop reason in ``docs/loop.md`` with a fake agent."""
    extra_budgets: dict[str, Any] = {}
    extra_splits: dict[str, Any] = {}
    outcomes: list[str] = []
    confirm_words: list[str] = []
    canaries: list[dict[str, Any]] = []
    trial_cost = 2.5

    if stop_case == 'plateau':
        extra_budgets = {'plateau_iterations': 2}
        outcomes = ['base', 'base', 'base', 'base']
    elif stop_case == 'budget_iterations':
        extra_budgets = {'run_max_iterations': 2, 'plateau_iterations': 5}
        outcomes = ['base', 'base', 'base', 'base']
    elif stop_case == 'budget_cost':
        # Baseline costs $4; iter 1 ($20) + iter 2 ($20) = $40 >= $35 -> stops with budget.
        extra_budgets = {'run_max_cost_usd_equiv': 35.0, 'run_max_iterations': 5, 'plateau_iterations': 5}
        outcomes = ['base', 'base', 'base', 'base']
        toml_path, suite_root, _ = _setup_fake_run_env(tmp_path, git, monkeypatch, extra_budgets=extra_budgets)
        adapter = FakeAgentAdapter(outcomes=outcomes, trial_cost_usd=1.0)
        orig_rr = adapter.run_round

        def cost_rr(agent_settings, build, cases, split, round_number, out_dir):
            adapter.trial_cost_usd = 1.0 if build.build_id == agent_settings.harness.baseline_commit else 5.0
            return orig_rr(agent_settings, build, cases, split, round_number, out_dir)

        adapter.run_round = cost_rr  # type: ignore[method-assign]
        assert looprun.main(['--run', 'r-budget_cost', '--agent', str(toml_path)], adapter=adapter, root=suite_root) == 0
        entries = ledger.read(loop_paths.agent_paths(suite_root, 'fake-agent').run_dir('r-budget_cost'))
        stop = ledger._body(entries[-1])
        assert stop['reason'] == 'budget' and 'run_max_cost_usd_equiv' in stop['detail'], stop
        assert 'Best pass_rate gain on dev:' in capsys.readouterr().out
        return
    elif stop_case == 'budget_wall_hours':
        extra_budgets = {'run_max_wall_hours': 1.0}
        clock_now = [datetime.now(timezone.utc)]
        monkeypatch.setattr(looprun, 'now', lambda: clock_now[0])
        toml_path, suite_root, _ = _setup_fake_run_env(tmp_path, git, monkeypatch, extra_budgets=extra_budgets)
        adapter = FakeAgentAdapter(outcomes=['base', 'base'])
        # Advance clock on first build so run_max_wall_hours triggers right after #1.
        orig_build = adapter.build_candidate

        def advance_build(*args, **kwargs):
            clock_now[0] = clock_now[0] + timedelta(hours=2)
            return orig_build(*args, **kwargs)

        adapter.build_candidate = advance_build  # type: ignore[method-assign]
        assert looprun.main(['--run', 'r-wall', '--agent', str(toml_path)], adapter=adapter, root=suite_root) == 0
        entries = ledger.read(loop_paths.agent_paths(suite_root, 'fake-agent').run_dir('r-wall'))
        stop = ledger._body(entries[-1])
        assert stop['reason'] == 'budget' and 'run_max_wall_hours' in stop['detail'], stop
        assert 'Best pass_rate gain on dev:' in capsys.readouterr().out
        return
    elif stop_case == 'held-out-regression':
        outcomes = ['win', 'win', 'win', 'win']
        confirm_words = ['regressed']
    elif stop_case == 'judge-drift':
        extra_splits = {'canary_every': 1}
        outcomes = ['base', 'base']
        canaries = [
            {'verdict': 'stable', 'job': 'c0', 'moved': []},
            {'verdict': 'drifted', 'job': 'c1', 'moved': ['case-1']},
        ]
    elif stop_case == 'winner-awaiting-merge':
        outcomes = ['win', 'win', 'win', 'win']
        confirm_words = ['confirmed']
    elif stop_case == 'winner-merged':
        outcomes = ['win', 'win', 'win', 'win']
        confirm_words = ['confirmed']
    elif stop_case == 'held-out-worn':
        extra_splits = {'holdout_max_uses': 1}
        outcomes = ['win', 'win', 'win', 'win', 'win', 'win', 'win', 'win']
        confirm_words = ['not-confirmed']
    elif stop_case == 'infrastructure_streak':
        extra_budgets = {'invalid_streak_stop': 2}
        outcomes = ['build_fail', 'build_fail']
    elif stop_case == 'infrastructure_limit':
        outcomes = ['limit_log', 'limit_log']

    toml_path, suite_root, sleeps = _setup_fake_run_env(
        tmp_path,
        git,
        monkeypatch,
        extra_budgets=extra_budgets,
        extra_splits=extra_splits,
    )
    adapter = FakeAgentAdapter(
        outcomes=outcomes,
        confirm_words=confirm_words,
        canaries=canaries,
        trial_cost_usd=trial_cost,
    )
    run_id = f'r-{stop_case}'
    assert looprun.main(['--run', run_id, '--agent', str(toml_path)], adapter=adapter, root=suite_root) == 0
    folder = loop_paths.agent_paths(suite_root, 'fake-agent').run_dir(run_id)
    entries = ledger.read(folder)
    stop = ledger._body(entries[-1])
    out = capsys.readouterr().out
    assert 'Best pass_rate gain on dev:' in out

    if stop_case == 'winner-merged':
        assert stop['reason'] == 'winner-awaiting-merge'
        ledger.append(folder, 'merge', {'iteration': 1, 'url': 'https://example.invalid/pr/1', 'merge_commit': 'm' * 40}, agent='fake-agent')
        assert looprun.main(['--resume', run_id, '--agent', str(toml_path)], adapter=adapter, root=suite_root) == 0
        entries = ledger.read(folder)
        stop = ledger._body(entries[-1])
        assert stop['reason'] == 'winner-merged'
        return

    expected = {
        'plateau': 'plateau',
        'budget_iterations': 'budget',
        'budget_cost': 'budget',
        'held-out-regression': 'held-out-regression',
        'judge-drift': 'judge-drift',
        'winner-awaiting-merge': 'winner-awaiting-merge',
        'held-out-worn': 'held-out-worn',
        'infrastructure_streak': 'infrastructure',
        'infrastructure_limit': 'infrastructure',
    }[stop_case]
    assert stop['reason'] == expected, (stop, [ledger._body(e) for e in entries])
    if stop_case == 'infrastructure_limit':
        assert sleeps == [300.0]
        assert 'limit_backoff_minutes' in stop['detail']


def test_fake_agent_inter_trial_budget_and_crash_resume(tmp_path, git, monkeypatch):
    """``per_case`` inter-trial budget stops an expensive iteration cleanly, and crash+resume confirms the winner."""
    toml_path, suite_root, _ = _setup_fake_run_env(
        tmp_path,
        git,
        monkeypatch,
        extra_budgets={'iteration_max_cost_usd_equiv': 8.0, 'plateau_iterations': 3, 'run_max_iterations': 5},
    )
    # Baseline: 2 climb rounds * 2 cases * $2 = $8 (baseline does not use iteration budget).
    # Iter 1: each case costs $5. Case 1 + Case 2 = $10 > $8 -> stops after Case 2 before round 2!
    # Iter 2: each case costs $1 -> win on climb + check, then crash inside confirm, then resume!
    calls: list[int] = [0]

    def per_case_cost_adjust(agent_name: str, split: str, round_number: int, cases: Sequence[str]) -> None:
        del agent_name, split, round_number, cases
        calls[0] += 1

    adapter = FakeAgentAdapter(
        outcomes=['base', 'win', 'win', 'win', 'win'],
        confirm_words=['kill', 'confirmed'],
        trial_cost_usd=2.0,
        on_round=per_case_cost_adjust,
    )
    # Force expensive trial cost ONLY on iteration 1 climb round 1 by wrapping run_round.
    orig_run_round = adapter.run_round

    def custom_run_round(agent_settings, build, cases, split, round_number, out_dir):
        if build.build_id != agent_settings.harness.baseline_commit and len(adapter.builds) == 1:
            adapter.trial_cost_usd = 5.0
        else:
            adapter.trial_cost_usd = 0.5
        return orig_run_round(agent_settings, build, cases, split, round_number, out_dir)

    adapter.run_round = custom_run_round  # type: ignore[method-assign]

    with pytest.raises(KeyboardInterrupt):
        looprun.main(['--run', 'r-resume', '--agent', str(toml_path)], adapter=adapter, root=suite_root)

    folder = loop_paths.agent_paths(suite_root, 'fake-agent').run_dir('r-resume')
    mid_entries = ledger.read(folder)
    assert [e['kind'] for e in mid_entries] == ['run-start', 'iteration', 'iteration']
    iter1 = ledger._body(mid_entries[1])
    iter2 = ledger._body(mid_entries[2])
    assert iter1['verdict']['verdict'] == 'invalid'
    assert 'iteration_max_cost_usd_equiv' in iter1['verdict']['reasons'][0]
    assert iter2['verdict']['verdict'] == 'accepted-on-dev'

    # Resume confirms #2, lands #2, and stops on winner-awaiting-merge.
    assert looprun.main(['--resume', 'r-resume', '--agent', str(toml_path)], adapter=adapter, root=suite_root) == 0
    end_entries = ledger.read(folder)
    assert [e['kind'] for e in end_entries] == ['run-start', 'iteration', 'iteration', 'confirmation', 'landing', 'stop']
    assert ledger._body(end_entries[-3])['verdict'] == 'confirmed'
    assert ledger._body(end_entries[-1])['reason'] == 'winner-awaiting-merge'
    assert adapter.landings == [('r-resume', 2, False)]
    assert time.time() > 0
