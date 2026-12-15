"""Isolated held-out confirmation for the toy date-normalization agent.

ONLY this module loads ``adapters/toy/holdout.json``, and ONLY inside an active
``loop.confirm.ConfirmContext``. Never prints held-out scores or case names or
writes score files into ``out_dir``.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
import io
import json
import math
import os
from pathlib import Path, PurePosixPath
import re
import statistics
import subprocess
import tarfile
import tempfile
from typing import Any

from adapters.toy import metrics as toy_metrics, runner as toy_runner
from loop import confirm as loop_confirm, contract, decide, guard, paths as loop_paths

HOLDOUT_PATH = Path(__file__).with_name('holdout.json')
HELD_OUT_SETS = (loop_confirm.HeldOutSet('toy-holdout', first_uses=0),)


def _read_holdout_records(holdout_path: Path = HOLDOUT_PATH) -> list[dict[str, str]]:
    loop_confirm.ConfirmContext.require()
    raw: Any = json.loads(Path(holdout_path).read_text(encoding='utf-8'))
    cases = raw['cases'] if isinstance(raw, Mapping) else raw
    if not isinstance(cases, list) or not cases:
        raise ValueError(f'Held-out file {holdout_path} must contain a non-empty list of cases')
    return [
        {
            'case_id': str(entry['case_id']),
            'input': str(entry['input']),
            'expected': str(entry['expected']),
            'format_kind': str(entry.get('format_kind', 'unknown')),
        }
        for entry in cases
    ]


def _holdout_ids(holdout_path: Path = HOLDOUT_PATH) -> list[str]:
    return [item['case_id'] for item in _read_holdout_records(holdout_path)]


def _candidate_git_repos(agent_settings: contract.AgentSettings) -> list[Path]:
    cwd = Path.cwd()
    repo_root = Path(__file__).resolve().parents[2]
    candidates = [
        cwd,
        loop_paths.clone_dir(cwd, agent_settings),
        repo_root,
        loop_paths.clone_dir(repo_root, agent_settings),
    ]
    unique: list[Path] = []
    seen: set[Path] = set()
    for cand in candidates:
        resolved = cand.resolve()
        if resolved not in seen and (resolved / '.git').exists():
            seen.add(resolved)
            unique.append(resolved)
    return unique


_SHA_RE = re.compile(r'[0-9a-f]{7,64}')


def _resolve_commit_ref(repo: Path, ref: str) -> str | None:
    if _SHA_RE.fullmatch(ref) or ref == 'HEAD' or ref.startswith(('refs/', 'origin/')):
        probes = (f'{ref}^{{commit}}', f'refs/remotes/origin/{ref}^{{commit}}', f'refs/tags/{ref}^{{commit}}')
    else:
        probes = (f'refs/remotes/origin/{ref}^{{commit}}', f'{ref}^{{commit}}', f'refs/tags/{ref}^{{commit}}')
    for probe in probes:
        try:
            return guard.git(repo, 'rev-parse', '--verify', '--end-of-options', probe).strip()
        except RuntimeError:
            continue
    return None


def _extract_harness_from_git(
    commit_ref: str,
    agent_settings: contract.AgentSettings,
    dest_dir: Path,
) -> Path:
    subdir = PurePosixPath(agent_settings.harness.location.strip('/')).as_posix()
    for repo in _candidate_git_repos(agent_settings):
        sha = _resolve_commit_ref(repo, commit_ref)
        if sha is None:
            continue
        proc = subprocess.run(
            [guard.GIT, *guard.GIT_OPTIONS, '-C', str(repo), 'archive', '--format=tar', sha, '--', subdir],
            capture_output=True,
            env=os.environ | guard.ISOLATED,
            check=False,
        )
        if proc.returncode or not proc.stdout:
            continue
        with tarfile.open(fileobj=io.BytesIO(proc.stdout)) as tar:
            tar.extractall(dest_dir, filter='tar')
        harness_dir = dest_dir / subdir
        if harness_dir.is_dir():
            return harness_dir
    raise FileNotFoundError(
        f'Unable to extract {subdir!r} at commit {commit_ref!r} for held-out confirmation'
    )


def _extract_harness_from_build(
    build: contract.BuildResult,
    agent_settings: contract.AgentSettings,
    dest_dir: Path,
) -> Path:
    subdir = PurePosixPath(agent_settings.harness.location.strip('/')).as_posix()
    for artifact in build.artifacts:
        if artifact.kind == 'harness_archive':
            archive_path = Path(artifact.path)
            if archive_path.is_file():
                with tarfile.open(archive_path, 'r:gz') as tar:
                    tar.extractall(dest_dir, filter='tar')
                harness_dir = dest_dir / subdir
                if harness_dir.is_dir():
                    return harness_dir
    return _extract_harness_from_git(build.commit or build.build_id, agent_settings, dest_dir)


def _evaluate_harness_on_cases(
    harness_dir: Path,
    build_id: str,
    cases_by_id: Mapping[str, Mapping[str, str]],
    case_ids: Sequence[str],
    rounds_count: int,
    agent_settings: contract.AgentSettings,
    backend: toy_runner.ModelBackend,
) -> contract.RoundSummary:
    records: list[contract.TrialRecord] = []
    ts = '2026-12-15T00:00:00Z'
    for round_num in range(1, rounds_count + 1):
        for cid in case_ids:
            case_info = cases_by_id[cid]
            try:
                exec_res = toy_runner.run_harness_case(
                    harness_dir,
                    case_info['input'],
                    backend=backend,
                )
                scored = True
                status: contract.TrialStatus = 'complete'
                trial_metrics = toy_metrics.evaluate_output(
                    exec_res.final_output,
                    case_info['expected'],
                    scored=True,
                    cost_usd=exec_res.cost_usd,
                )
                usage = contract.TrialUsage(
                    cost_usd=exec_res.cost_usd,
                    seconds=0.01,
                    tokens=contract.TokenUsage(
                        input_tokens=exec_res.input_tokens,
                        cache_tokens=0,
                        output_tokens=exec_res.output_tokens,
                        total_tokens=exec_res.total_tokens,
                    ),
                )
            except Exception:
                scored = False
                status = 'errored'
                trial_metrics = toy_metrics.evaluate_output(
                    None,
                    case_info['expected'],
                    scored=False,
                    cost_usd=0.0,
                )
                usage = contract.TrialUsage(cost_usd=0.0, seconds=0.0)
            records.append(
                contract.TrialRecord(
                    schema_version=contract.SCHEMA_VERSIONS['trial_record'],
                    trial_id=f'confirm-{build_id}-r{round_num}-{cid}',
                    run_id='confirm',
                    iteration=0,
                    round_number=round_num,
                    stage='holdout',
                    case_id=cid,
                    build_id=build_id,
                    status=status,
                    scored=scored,
                    usage=usage,
                    metrics=trial_metrics,
                    started_at=ts,
                    finished_at=ts,
                )
            )
    return toy_metrics.score_trial_records(agent_settings, records, 'holdout')


def _decide_confirmation(
    base_summary: contract.RoundSummary,
    cand_summary: contract.RoundSummary,
    agent_settings: contract.AgentSettings,
) -> contract.ConfirmationVerdict:
    base_dict = {
        'agent': base_summary.agent,
        'split': base_summary.split,
        'corpus_version': base_summary.corpus_version,
        'build_id': base_summary.build_id,
        'comparable_slots': {k: dict(v) for k, v in base_summary.comparable_slots.items()},
        'rounds': [
            {
                'round_number': r.round_number,
                'job_id': r.job_id,
                'expected': r.expected,
                'missing': r.missing,
                'evaluated': r.evaluated,
                'failed': r.failed,
                'incomplete': r.incomplete,
                'completed_empty': r.completed_empty,
                'elapsed_seconds': r.elapsed_seconds,
                'cost_usd': r.cost_usd,
                'cost_trials': r.cost_trials,
                'metrics': dict(r.metrics),
            }
            for r in base_summary.rounds
        ],
        'cases': {k: list(v) for k, v in base_summary.cases.items()},
    }
    cand_dict = {
        'agent': cand_summary.agent,
        'split': cand_summary.split,
        'corpus_version': cand_summary.corpus_version,
        'build_id': cand_summary.build_id,
        'comparable_slots': {k: dict(v) for k, v in cand_summary.comparable_slots.items()},
        'rounds': [
            {
                'round_number': r.round_number,
                'job_id': r.job_id,
                'expected': r.expected,
                'missing': r.missing,
                'evaluated': r.evaluated,
                'failed': r.failed,
                'incomplete': r.incomplete,
                'completed_empty': r.completed_empty,
                'elapsed_seconds': r.elapsed_seconds,
                'cost_usd': r.cost_usd,
                'cost_trials': r.cost_trials,
                'metrics': dict(r.metrics),
            }
            for r in cand_summary.rounds
        ],
        'cases': {k: list(v) for k, v in cand_summary.cases.items()},
    }

    matched = decide.matched_cases(base_dict, cand_dict, allow_differing=('build_id',))
    total = len(base_dict['cases'])
    if not matched or (total and len(matched) / total < agent_settings.splits.min_matched_fraction):
        return 'not-confirmed'

    base_rounds = toy_metrics.side_rounds(base_dict, matched)
    cand_rounds = toy_metrics.side_rounds(cand_dict, matched)

    primary_name = agent_settings.primary_metric.name
    base_vals = [r[primary_name] for r in base_rounds]
    cand_vals = [r[primary_name] for r in cand_rounds]
    if any(v is None for v in base_vals) or any(v is None for v in cand_vals):
        return 'not-confirmed'

    b_nums = [float(v) for v in base_vals if v is not None]
    c_nums = [float(v) for v in cand_vals if v is not None]
    b_mean = statistics.fmean(b_nums)
    c_mean = statistics.fmean(c_nums)

    if len(b_nums) >= 2 and len(c_nums) >= 2:
        se = math.sqrt(statistics.variance(b_nums) / len(b_nums) + statistics.variance(c_nums) / len(c_nums))
        margin = agent_settings.splits.accept_z * se
    else:
        margin = 0.0

    oriented_gain = (c_mean - b_mean) if agent_settings.primary_metric.direction == 'maximize' else (b_mean - c_mean)
    if oriented_gain < -margin:
        return 'regressed'

    base_means = decide.means(base_rounds)
    cand_means = decide.means(cand_rounds)
    for g in agent_settings.guards:
        b_g = base_means.get(g.metric)
        c_g = cand_means.get(g.metric)
        if b_g is None or c_g is None:
            return 'not-confirmed'
        if g.margin_kind == 'ratio':
            assert g.margin_value is not None
            limit = b_g * float(g.margin_value)
        elif g.margin_kind == 'absolute':
            assert g.margin_value is not None
            limit = float(g.margin_value)
        else:
            # For noise-derived unfinished guard on held-out, allow at most +1 unfinished case per round.
            limit = b_g + 1.0 if g.direction == 'minimize' else b_g - 1.0
        passed = c_g >= limit if g.direction == 'maximize' else c_g <= limit
        if not passed:
            return 'not-confirmed'

    if oriented_gain > margin:
        return 'confirmed'
    return 'not-confirmed'


def run_confirm(
    ctx: loop_confirm.ConfirmContext,
    *,
    baseline_build: contract.BuildResult | None = None,
    candidate_build: contract.BuildResult | None = None,
    backend: toy_runner.ModelBackend | None = None,
    holdout_path: Path = HOLDOUT_PATH,
) -> contract.ConfirmationVerdict:
    """Run held-out confirmation inside ``ConfirmContext`` and return one word."""
    holdout_ids = ctx.load_holdout_list('toy-holdout', lambda: _holdout_ids(holdout_path))
    if not holdout_ids:
        raise ValueError('Held-out case list is empty')
    records_map = {item['case_id']: item for item in _read_holdout_records(holdout_path)}
    active_backend = toy_runner.resolve_backend(ctx.agent_settings, backend=backend)
    rounds_count = 1 if ctx.is_pilot else int(ctx.agent_settings.splits.holdout_rounds)

    with tempfile.TemporaryDirectory(prefix='toy-confirm-') as tmp:
        tmp_path = Path(tmp)
        base_dir = tmp_path / 'baseline'
        cand_dir = tmp_path / 'candidate'
        base_dir.mkdir()
        cand_dir.mkdir()

        if baseline_build is not None:
            base_harness = _extract_harness_from_build(baseline_build, ctx.agent_settings, base_dir)
        else:
            base_harness = _extract_harness_from_git(ctx.baseline, ctx.agent_settings, base_dir)

        if candidate_build is not None:
            cand_harness = _extract_harness_from_build(candidate_build, ctx.agent_settings, cand_dir)
        else:
            cand_harness = _extract_harness_from_git(ctx.candidate, ctx.agent_settings, cand_dir)

        base_summary = _evaluate_harness_on_cases(
            base_harness,
            ctx.baseline,
            records_map,
            holdout_ids,
            rounds_count,
            ctx.agent_settings,
            active_backend,
        )
        cand_summary = _evaluate_harness_on_cases(
            cand_harness,
            ctx.candidate,
            records_map,
            holdout_ids,
            rounds_count,
            ctx.agent_settings,
            active_backend,
        )

    return _decide_confirmation(base_summary, cand_summary, ctx.agent_settings)
