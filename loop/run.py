"""Run the loop over the ``AgentAdapter`` contract: repeat iterations within a budget, and stop for a stated reason.

    .venv/bin/python -m loop run --agent <path> [--run <run>] [--baseline-name <name>] [--set key=value]...
    .venv/bin/python -m loop run --agent <path> --resume <run> [--set key=value]...
    .venv/bin/python -m loop.run [--run <run>] [--baseline-name <name>] [--set key=value]...

One run per agent: concurrency locking is keyed by ``settings.name`` so different agents
run concurrently on one host while a second concurrent run of the same agent refuses and
names the holder. Builds, worktrees, caches, ledgers, and logs sit under per-agent roots.
"""
from __future__ import annotations

import argparse
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
import fcntl
import hashlib
import importlib
import inspect
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import tomllib
from typing import Any

from loop import (
    confirm as confirmation,
    contract,
    decide,
    guard,
    iterate as iteration,
    ledger,
    noise,
    paths as loop_paths,
    proposers,
    records,
    restore,
    rounds,
    settings,
    slots,
    strength,
)

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_LOCK = Path('/tmp/code-review-benchmarks-loop.lock')
LOCK = DEFAULT_LOCK
# Fallback quota/limit pattern when no adapter or proposer CLI patterns are available.
LIMIT = re.compile(
    r'hit your usage limit|requires more credits|openrouter_key_limit|openrouter_credits|'
    r'rate limit exceeded|individual quota reached',
    re.IGNORECASE,
)

_ACTIVE_ADAPTER: ContextVar[contract.AgentAdapter | None] = ContextVar('_ACTIVE_RUN_ADAPTER', default=None)
_EXPLICIT_ADAPTER: ContextVar[bool] = ContextVar('_EXPLICIT_RUN_ADAPTER', default=False)
_ACTIVE_ROOT: ContextVar[Path | None] = ContextVar('_ACTIVE_RUN_ROOT', default=None)


class Stop(Exception):
    """Ends the run: a reason from ``ledger.STOPS`` and its detail."""


def _paths(loaded: settings.Settings | contract.AgentSettings, root: Path | None = None) -> loop_paths.AgentPaths:
    return loop_paths.agent_paths(root or _ACTIVE_ROOT.get() or ROOT, loaded.name)


def _adapter(loaded: settings.Settings | contract.AgentSettings) -> contract.AgentAdapter:
    active = _ACTIVE_ADAPTER.get()
    if active is not None:
        return active
    return loop_paths.resolve_adapter(loaded)


def lock_path(agent_name: str) -> Path:
    """Return the per-agent lock file path, preserving test monkeypatches to ``LOCK``."""
    if LOCK != DEFAULT_LOCK:
        if agent_name == 'review':
            return LOCK
        return LOCK.with_name(f'{LOCK.stem}-{agent_name}{LOCK.suffix}')
    return Path(f'/tmp/code-review-benchmarks-loop-{agent_name}.lock')


def spend(cost: Mapping[str, Any]) -> float:
    """An iteration's API-equivalent cost, with the baseline's check-set rounds it made."""
    return float(cost.get('cost_usd_equiv', 0) or 0) + float(
        (cost.get('baseline_check') or {}).get('cost_usd_equiv', 0) or 0
    )


def prereqs(loaded: settings.Settings, *, adapter: contract.AgentAdapter | None = None) -> None:
    """Verify host logins, API keys, containers, and local tooling via ``adapter.check_prerequisites``."""
    active = adapter or _adapter(loaded)
    active.check_prerequisites(loaded.agent)


def repository() -> str:
    """The suite's commit, refusing uncommitted changes, so the run records what it ran."""
    active_root = _ACTIVE_ROOT.get() or ROOT
    if changes := guard.git(active_root, 'status', '--porcelain').strip():
        raise RuntimeError(f'Commit or remove these changes first:\n{changes}')
    return guard.git(active_root, 'rev-parse', 'HEAD').strip()


def canary_round(
    name: str,
    loaded: settings.Settings,
    *,
    adapter: contract.AgentAdapter | None = None,
) -> dict[str, Any]:
    """Run the optional adapter canary hook, or skip when the adapter declares none."""
    active = adapter or _adapter(loaded)
    hook = getattr(active, 'run_canary', None)
    if not callable(hook):
        return dict(verdict='skipped')
    out_dir = _paths(loaded).artifacts_dir / name
    return dict(hook(loaded.agent, name, out_dir))


_UNPATCHED_CANARY_ROUND = canary_round


def _uses_strength_gate(loaded: settings.Settings, adapter: contract.AgentAdapter) -> bool:
    del adapter
    if canary_round is not _UNPATCHED_CANARY_ROUND:
        return False
    return loaded.judge_slot is not None


def _strength_gate(
    name: str,
    loaded: settings.Settings,
    state: dict[str, Any],
    *,
    adapter: contract.AgentAdapter,
    patterns: Sequence[re.Pattern[str]],
    paths: loop_paths.AgentPaths,
) -> strength.StrengthEvaluation:
    out_dir = paths.artifacts_dir / name
    while True:
        try:
            evaluation = strength.check_strength(loaded, adapter, out_dir)
        except Exception as error:
            if limited([str(error)], [name], patterns=patterns, paths=paths):
                _wait(state, loaded, f'The strength check {name}')
                continue
            raise
        canary_info = evaluation.report.details.get('canary')
        if isinstance(canary_info, Mapping) and canary_info.get('verdict') == 'invalid':
            err_msg = str(canary_info.get('error') or '')
            if limited([err_msg], [name], patterns=patterns, paths=paths):
                _wait(state, loaded, f'The strength check {name}')
                continue
        return evaluation


def _append_strength_refusal(
    folder: Path,
    loaded: settings.Settings,
    evaluation: strength.StrengthEvaluation,
    *,
    iteration_count: int = 0,
) -> None:
    payload: dict[str, Any] = {
        'gate': 'strength',
        'precondition': 'judge_strength',
        'reason': evaluation.reason_text,
        'detail': '; '.join(evaluation.reasons),
        'report': strength.to_dict(evaluation.report),
    }
    if iteration_count > 0:
        payload['iteration'] = iteration_count
    ledger.append(folder, 'refusal', payload, agent=loaded.name)


def _append_strength_override(
    folder: Path,
    loaded: settings.Settings,
    evaluation: strength.StrengthEvaluation,
) -> None:
    report_dict = strength.to_dict(evaluation.report)
    ledger.append(
        folder,
        'override',
        {
            'override': 'force-weak-judge',
            'gate': 'strength',
            'reason': evaluation.reason_text,
            'detail': '; '.join(evaluation.reasons),
            'report': report_dict,
            'strength_report': report_dict,
        },
        agent=loaded.name,
    )


def iterate(
    run: str,
    loaded: settings.Settings,
    *,
    adapter: contract.AgentAdapter | None = None,
    run_started_at: datetime | None = None,
    run_prior_cost_usd: float | None = None,
    force_weak_judge: bool = False,
    judge_unverified: bool | None = None,
    check_strength: bool = True,
) -> dict[str, Any]:
    active = adapter or _adapter(loaded)
    active_root = _ACTIVE_ROOT.get() or ROOT
    return iteration.iterate(
        run,
        loaded,
        adapter=active,
        root=active_root,
        run_started_at=run_started_at,
        run_prior_cost_usd=run_prior_cost_usd,
        force_weak_judge=force_weak_judge,
        judge_unverified=judge_unverified,
        check_strength=check_strength,
    )


def confirm(
    baseline_ref: str,
    candidate_ref: str,
    loaded: settings.Settings,
    *,
    adapter: contract.AgentAdapter | None = None,
) -> tuple[str | None, str]:
    """Confirm the candidate in an isolated boundary and read only its one word."""
    active_root = _ACTIVE_ROOT.get() or ROOT
    paths = _paths(loaded, active_root)
    folder = paths.confirmations_dir
    try:
        word = confirmation.verdict(candidate_ref, root=folder)
        if word is not None:
            return word, ''
    except ValueError as error:
        return None, str(error)

    # Preserve test hooks that monkeypatch looprun.subprocess.
    if subprocess is not sys.modules['subprocess']:
        command = [
            sys.executable,
            '-m',
            'loop.confirm',
            '--baseline',
            baseline_ref,
            '--candidate',
            candidate_ref,
            '--concurrency',
            str(loaded['concurrency']),
        ]
        if loaded.path != settings.FILE:
            command += ['--agent', str(loaded.path)]
        if folder != active_root / confirmation.CONFIRMATIONS:
            command += ['--root', str(folder)]
        result = subprocess.run(command, cwd=active_root, capture_output=True, text=True, check=False)
        if result.returncode:
            return None, result.stderr.strip() or f'loop.confirm exited {result.returncode}'
        try:
            word = confirmation.verdict(candidate_ref, root=folder)
        except ValueError as error:
            return None, str(error)
        return (word, '') if word else (None, 'loop.confirm exited 0 and wrote no verdict')

    active = adapter or _ACTIVE_ADAPTER.get()
    spec = loop_paths.adapter_spec_for(active, loaded.name) if active is not None else None
    if _EXPLICIT_ADAPTER.get():
        slug = loaded.name.replace('-', '_')
        try:
            importlib.import_module(f'adapters.{slug}.confirm')
            can_subprocess = True
        except ModuleNotFoundError:
            can_subprocess = False
    else:
        can_subprocess = active is None or spec is not None
        if not can_subprocess:
            slug = loaded.name.replace('-', '_')
            try:
                importlib.import_module(f'adapters.{slug}.confirm')
                can_subprocess = True
            except ModuleNotFoundError:
                can_subprocess = False

    if can_subprocess:
        try:
            word = confirmation.confirm_isolated(
                baseline_ref,
                candidate_ref,
                limits=loaded,
                agent_path=loaded.path,
                adapter_spec=spec,
                root=folder,
                cwd=active_root,
            )
            return word, ''
        except confirmation.HeldOutWornError as error:
            return None, str(error)
        except (OSError, LookupError, ValueError, RuntimeError) as error:
            return None, str(error)

    try:
        log_path = confirmation.home(candidate_ref, root=folder) / 'confirm.log'
        with confirmation._quiet(log_path):
            word = confirmation.confirm(
                baseline_ref,
                candidate_ref,
                limits=loaded,
                concurrency=loaded['concurrency'],
                root=folder,
                adapter=active,
            )
        return word, ''
    except confirmation.HeldOutWornError as error:
        return None, str(error)
    except (OSError, LookupError, ValueError, RuntimeError, TypeError) as error:
        return None, str(error)


def prune(run: str, loaded: settings.Settings, *, expired: bool = False) -> dict[str, Any] | None:
    """Prune transient artifacts via ``loop.prune``; errors are reported without stopping the run."""
    pruning = importlib.import_module('loop.prune')
    active_root = _ACTIVE_ROOT.get() or ROOT
    try:
        result = (
            pruning.expired(loaded, root=active_root, resuming=run)
            if expired
            else pruning.prune(run, loaded, between_iterations=True, root=active_root)
        )
    except (OSError, RuntimeError, ValueError) as error:
        print(f'loop.prune failed, and the run goes on: {error}', file=sys.stderr)
        return None
    for item in result.get('items', []):
        if 'error' in item:
            print(
                f"loop.prune could not remove {item.get('path') or item.get('image')}: {item['error']}",
                file=sys.stderr,
            )
    return dict(result)


def _proposal_from_dict(raw: Mapping[str, Any]) -> contract.Proposal:
    diag = raw.get('diagnosis') or {}
    change = raw.get('change') or {}
    return contract.Proposal(
        schema_version=str(raw.get('schema_version') or contract.SCHEMA_VERSIONS['proposal']),
        hypothesis=str(raw.get('hypothesis') or ''),
        category=str(raw.get('category') or ''),
        diagnosis=contract.FailureDiagnosis(
            bottleneck_stage=str(diag.get('bottleneck_stage') or ''),
            intended_behaviour=str(diag.get('intended_behaviour') or ''),
            observed_signal=str(diag.get('observed_signal') or ''),
            corrective_edit=str(diag.get('corrective_edit') or ''),
        ),
        change=contract.ProposalChange(
            pattern=str(change.get('pattern') or ''),
            description=str(change.get('description') or ''),
        ),
        prediction=str(raw.get('prediction') or ''),
        quality_guardrails=tuple(str(item) for item in (raw.get('quality_guardrails') or ())),
        rejection_criterion=str(raw.get('rejection_criterion') or ''),
        evidence=tuple(str(item) for item in (raw.get('evidence') or ())),
        files=tuple(str(item) for item in (raw.get('files') or ())),
        message=str(raw.get('message') or ''),
        differs_from=tuple(
            contract.DiffersFromRef(run=str(d['run']), iteration=int(d['iteration']), how=str(d['how']))
            for d in (raw.get('differs_from') or ())
        ),
    )


def _build_from_candidate(cand: Mapping[str, Any], loaded: settings.Settings) -> contract.BuildResult:
    build_data = cand.get('build')
    if isinstance(build_data, Mapping):
        artifacts = tuple(
            contract.ArtifactEntry(
                path=str(a['path']),
                sha256=str(a['sha256']),
                size_bytes=int(a['size_bytes']),
                kind=str(a['kind']),
            )
            for a in (build_data.get('artifacts') or ())
        )
        return contract.BuildResult(
            build_id=str(build_data.get('build_id') or cand.get('build_id') or cand['commit']),
            commit=str(build_data.get('commit') or cand['commit']),
            harness_layout=build_data.get('harness_layout') or loaded.agent.harness.layout,
            artifacts=artifacts,
            metadata=dict(build_data.get('metadata') or {}),
        )
    return contract.BuildResult(
        build_id=str(cand.get('build_id') or cand['commit']),
        commit=str(cand['commit']),
        harness_layout=loaded.agent.harness.layout,
        artifacts=(),
        metadata={'build_file': str(build_data)} if isinstance(build_data, str) and build_data else {},
    )


def land(
    run: str,
    n: int,
    loaded: settings.Settings,
    *,
    adapter: contract.AgentAdapter | None = None,
) -> contract.LandingResult | dict[str, Any] | None:
    """Land a confirmed winner via ``adapter.land_winner``; failures are reported without stopping the run."""
    active = adapter or _adapter(loaded)
    active_root = _ACTIVE_ROOT.get() or ROOT
    paths = _paths(loaded, active_root)
    folder = paths.run_dir(run)
    entries = ledger.read(folder)
    iter_body = next(
        (ledger._body(e) for e in entries if e['kind'] == 'iteration' and ledger._body(e).get('iteration') == n),
        {},
    )
    proposal = _proposal_from_dict(iter_body.get('proposal') or {})
    cand = _build_from_candidate(iter_body.get('candidate') or {'commit': ''}, loaded)
    scores = iter_body.get('scores') or {}
    dry_run = not loaded['auto_open_pr']
    try:
        result = active.land_winner(
            loaded.agent,
            run,
            n,
            proposal,
            cand,
            scores,
            folder / 'land',
            dry_run=dry_run,
        )
    except Exception as error:
        print(
            f'#{n} is a winner, but loop.land stopped: {error}\nLand it by hand: '
            f'python -m loop.land --run {run} --iteration {n}',
            file=sys.stderr,
        )
        return None

    if not dry_run:
        url = result.url if isinstance(result, contract.LandingResult) else result.get('url')
        branch = result.branch if isinstance(result, contract.LandingResult) else result.get('branch')
        commit = result.commit if isinstance(result, contract.LandingResult) else result.get('commit')
        if url and branch and commit:
            already = any(
                e['kind'] == 'landing' and ledger._body(e).get('iteration') == n
                for e in ledger.read(folder)
            )
            if not already:
                ledger.append(
                    folder,
                    'landing',
                    dict(iteration=n, url=url, branch=branch, commit=commit),
                    agent=loaded.name,
                )
    return result


def pin_gap(
    summary: Path,
    loaded: settings.Settings,
    *,
    adapter: contract.AgentAdapter | None = None,
) -> None:
    """Run optional adapter baseline-vs-merged-winner gap reporting on a new baseline."""
    active = adapter or _adapter(loaded)
    hook = getattr(active, 'pin_gap', None)
    if not callable(hook):
        return
    active_root = _ACTIVE_ROOT.get() or ROOT
    try:
        text = hook(summary, loaded.agent, active_root)
    except (OSError, LookupError, ValueError, StopIteration) as error:
        print(f'Could not compare the new pin with the merged winner: {error}', file=sys.stderr)
        return
    if text:
        print(text, file=sys.stderr)


def sleep(seconds: float) -> None:
    time.sleep(seconds)


def now() -> datetime:
    return datetime.now(timezone.utc)


def _derived(loaded: settings.Settings, *, root: Path | None = None) -> tuple[Path, dict[str, Any]]:
    """Verify the agent's noise record before starting or resuming."""
    return noise.verify_record(loaded, root=root)


def _verify_noise(
    loaded: settings.Settings,
    *,
    folder: Path,
    root: Path | None = None,
) -> tuple[Path, dict[str, Any]]:
    """Verify noise record against configured slots, corpus version, and climb cases; record refusal on failure."""
    try:
        return _derived(loaded, root=root)
    except LookupError as error:
        ledger.append(
            folder,
            'refusal',
            {'gate': 'noise', 'reason': str(error)},
            agent=loaded.name,
        )
        raise


def effective(loaded: settings.Settings) -> dict[str, Any]:
    return loaded.effective()


@contextmanager
def lock(run: str, agent_name: str = 'review') -> Iterator[None]:
    """Per-agent lock held until the run stops; the kernel drops it if the process dies."""
    target = lock_path(agent_name)
    target.parent.mkdir(parents=True, exist_ok=True)
    with open(target, 'a+') as file:
        try:
            fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            file.seek(0)
            holder = file.read().strip() or str(target)
            raise RuntimeError(
                f'Another loop is running on this machine ({holder}); one at a time for agent {agent_name!r}'
            ) from None
        file.truncate(0)
        file.write(f'agent {agent_name}, run {run}, process {os.getpid()}\n')
        file.flush()
        yield


def _baseline_build_result(
    adapter: contract.AgentAdapter,
    loaded: settings.Settings,
) -> contract.BuildResult:
    hook = getattr(adapter, 'baseline_build', None)
    if callable(hook):
        built = hook(loaded.agent)
        if isinstance(built, contract.BuildResult):
            return built
    return contract.BuildResult(
        build_id=loaded.harness.baseline_commit,
        commit=loaded.harness.baseline_commit,
        harness_layout=loaded.agent.harness.layout,
        artifacts=(),
    )


def _unusable(
    path: Path,
    loaded: settings.Settings,
    expected_commit: str,
    expected_build_id: str,
) -> str | None:
    """Why a baseline summary can't serve this run, or None."""
    if not path.is_file():
        return f'there is no {path}'
    summary = json.loads(path.read_text(encoding='utf-8'))
    noise_record = decide._load_noise_record(loaded)
    planned = decide._resolve_planned_rounds(loaded, None, noise_record)

    if summary.get('schema_version') == contract.SCHEMA_VERSIONS['round_summary']:
        if summary.get('agent') != loaded.name:
            return f'{path} is for agent {summary.get("agent")!r}, not {loaded.name!r}'
        if summary.get('split') != 'climb':
            return f'{path} is for split {summary.get("split")!r}, not climb'
        if summary.get('corpus_version') != loaded.splits.corpus_version:
            return f'{path} corpus_version {summary.get("corpus_version")!r} != {loaded.splits.corpus_version!r}'
        if set(summary.get('cases', {})) != set(loaded.splits.climb_cases):
            return f'{path} cases do not match climb_cases'
        if summary.get('build_id') not in {expected_commit, expected_build_id}:
            return f'{path} is build {summary.get("build_id")!r}, not {expected_commit!r}'
        if summary.get('comparable_slots') != loaded.comparable_slots():
            return f'{path} comparable_slots differ from configured slots'
    else:
        if summary.get('request') != dict(build='pinned', cases=list(loaded.splits.climb_cases)) or summary.get(
            'side'
        ) != expected_commit:
            return f'{path} is not the pinned build {expected_commit} on climb_cases'

    if len(summary.get('rounds', [])) != planned:
        return f'{path} has {len(summary.get("rounds", []))} rounds, not {planned}'
    age = (now() - rounds.finished_at(path, _paths(loaded).jobs_dir)).total_seconds() / 86400
    if age > loaded['baseline_max_age_days']:
        return f'{path} is {age:.1f} days old, past baseline_max_age_days {loaded["baseline_max_age_days"]:g}'
    return None


def baseline(
    run: str,
    name: str | None,
    loaded: settings.Settings,
    *,
    adapter: contract.AgentAdapter | None = None,
) -> Path:
    """The baseline's climb-set summary: ``name``'s while it can serve, else measured again."""
    active = adapter or _adapter(loaded)
    paths = _paths(loaded)
    base_build = _baseline_build_result(active, loaded)
    expected_commit = base_build.commit or loaded.harness.baseline_commit
    if name:
        path = paths.artifacts_dir / name / 'summary.json'
        if not (why := _unusable(path, loaded, expected_commit, base_build.build_id)):
            return path
        print(f'Measuring the baseline again as {run}-baseline: {why}', file=sys.stderr)

    noise_record = decide._load_noise_record(loaded)
    planned = decide._resolve_planned_rounds(loaded, None, noise_record)
    base_name = f'{run}-baseline'
    eval_dir = paths.artifacts_dir / base_name
    sched = rounds.schedule_rounds(
        active,
        loaded,
        base_build,
        loaded.splits.climb_cases,
        'climb',
        planned,
        paths.artifacts_dir,
        name=base_name,
        run_id=base_name,
        iteration=0,
        stage='climb',
    )
    if sched.status != 'finished' or sched.summary_path is None:
        raise RuntimeError(sched.stop_detail or f'Baseline measurement in {eval_dir} did not finish')
    return sched.summary_path


def _tail(path: Path, size: int = 1 << 20) -> str:
    with open(path, 'rb') as file:
        file.seek(max(0, file.seek(0, os.SEEK_END) - size))
        return file.read().decode(errors='replace')


def _limit_patterns(
    loaded: settings.Settings | None,
    adapter: contract.AgentAdapter | None,
) -> tuple[re.Pattern[str], ...]:
    patterns: list[re.Pattern[str]] = []
    if adapter is not None and loaded is not None:
        patterns.extend(adapter.usage_limit_patterns(loaded.agent))
    if loaded is not None:
        patterns.extend(proposers.usage_limit_patterns(loaded['proposer']))
    if not patterns:
        patterns.append(LIMIT)
    return tuple(patterns)


def _matches_any(text: str, patterns: Sequence[re.Pattern[str]]) -> bool:
    return any(pattern.search(text) for pattern in patterns)


def limited(
    texts: Sequence[str],
    names: Sequence[str] = (),
    logs: Path | None = None,
    *,
    patterns: Sequence[re.Pattern[str]] | None = None,
    paths: loop_paths.AgentPaths | None = None,
) -> bool:
    """Whether a usage limit or quota error shows in texts, proposer logs, or round trial logs."""
    active_patterns = tuple(patterns) if patterns is not None else (LIMIT,)
    if any(_matches_any(text, active_patterns) for text in texts):
        return True
    active_paths = paths or loop_paths.agent_paths(_ACTIVE_ROOT.get() or ROOT, 'review')
    files = sorted(logs.glob('*.log')) if logs and logs.is_dir() else []
    for name in names:
        eval_dir = active_paths.artifacts_dir / name
        summary_path = eval_dir / 'summary.json'
        jobs = json.loads(summary_path.read_text(encoding='utf-8')).get('jobs', []) if summary_path.is_file() else []
        for entry in jobs:
            job_name = entry.get('job')
            if not job_name:
                continue
            for job_root in (eval_dir / 'jobs' / job_name, active_paths.jobs_dir / job_name):
                if job_root.is_dir():
                    files += [
                        file
                        for file in sorted(job_root.rglob('*'))
                        if file.suffix in ('.log', '.txt') and file.is_file()
                    ]
        if (eval_dir / 'jobs').is_dir():
            files += [
                file
                for file in sorted((eval_dir / 'jobs').rglob('*'))
                if file.suffix in ('.log', '.txt') and file.is_file() and file not in files
            ]
        if (eval_dir / 'trials').is_dir():
            files += [
                file
                for file in sorted((eval_dir / 'trials').rglob('*.json'))
                if file.is_file()
            ]
    return any(_matches_any(_tail(file), active_patterns) for file in files)


def confirmation_limited(
    commit: str,
    error: str,
    *,
    patterns: Sequence[re.Pattern[str]] | None = None,
    confirmations_dir: Path | None = None,
) -> bool:
    """Whether confirmation stopped on a usage limit, checking only error text and logs."""
    active_patterns = tuple(patterns) if patterns is not None else (LIMIT,)
    if _matches_any(error, active_patterns):
        return True
    base_dir = confirmations_dir or ((_ACTIVE_ROOT.get() or ROOT) / confirmation.CONFIRMATIONS)
    folder = base_dir / commit
    files = [folder / 'confirm.log'] + sorted(
        file for file in folder.glob('*/jobs/**/*') if file.suffix in ('.log', '.txt') and file.is_file()
    )
    return any(_matches_any(_tail(file), active_patterns) for file in files if file.is_file())


def canary_name(run: str, entries: int) -> str:
    """A fresh rounds name for a canary, stamped so resumes never reuse an old round."""
    return f'{run}-canary-{entries}-{datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")}'


def _wait(state: dict[str, Any], loaded: settings.Settings, what: str) -> None:
    """One wait for a subscription limit to clear; a limit met again right after stops the run."""
    minutes = loaded['limit_backoff_minutes']
    if state['waited']:
        raise Stop(
            'infrastructure',
            f'{what} hit a subscription limit, still there after waiting {minutes:g} '
            'minutes (limit_backoff_minutes)',
        )
    print(f'{what} hit a subscription limit; waiting {minutes:g} minutes, once', file=sys.stderr)
    sleep(minutes * 60)
    state['waited'] = True


def _call_canary(name: str, loaded: settings.Settings, adapter: contract.AgentAdapter) -> dict[str, Any]:
    sig = inspect.signature(canary_round)
    if 'adapter' in sig.parameters:
        return canary_round(name, loaded, adapter=adapter)
    return canary_round(name, loaded)


def _canary(
    name: str,
    loaded: settings.Settings,
    state: dict[str, Any],
    *,
    adapter: contract.AgentAdapter,
    patterns: Sequence[re.Pattern[str]],
    paths: loop_paths.AgentPaths,
) -> dict[str, Any]:
    """The canary's result, stable, skipped, or drifted, waiting once for a subscription limit."""
    while True:
        result = _call_canary(name, loaded, adapter)
        if result['verdict'] in ('stable', 'drifted', 'skipped'):
            return result
        if not limited([result.get('error', '')], [name], patterns=patterns, paths=paths):
            raise Stop(
                'infrastructure',
                f'The canary {name} gave no verdict, {result["verdict"]}: {result.get("error")}',
            )
        _wait(state, loaded, f'The canary {name}')


def _call_confirm(
    baseline_ref: str,
    candidate_ref: str,
    loaded: settings.Settings,
    adapter: contract.AgentAdapter,
) -> tuple[str | None, str]:
    sig = inspect.signature(confirm)
    if 'adapter' in sig.parameters:
        return confirm(baseline_ref, candidate_ref, loaded, adapter=adapter)
    return confirm(baseline_ref, candidate_ref, loaded)


def _call_land(
    run: str,
    n: int,
    loaded: settings.Settings,
    adapter: contract.AgentAdapter,
) -> Any:
    sig = inspect.signature(land)
    if 'adapter' in sig.parameters:
        return land(run, n, loaded, adapter=adapter)
    return land(run, n, loaded)


def _confirm(
    folder: Path,
    start: Mapping[str, Any],
    entry: Mapping[str, Any],
    loaded: settings.Settings,
    state: dict[str, Any],
    *,
    adapter: contract.AgentAdapter,
    patterns: Sequence[re.Pattern[str]],
    paths: loop_paths.AgentPaths,
) -> None:
    """Confirm an iteration accepted on dev, record the word, and land a winner or stop on regression."""
    n = int(entry['iteration'])
    cand = entry['candidate']
    commit = str(cand['commit'])
    base_ref = str(
        start.get('baseline_commit')
        or (start.get('baseline') or {}).get('commit')
        or loaded.harness.baseline_commit
    )
    while True:
        word, error = _call_confirm(base_ref, commit, loaded, adapter)
        if word:
            break
        if confirmation.FRESH_CASES_ISSUE in error or 'held-out-worn' in error or 'held_out_worn' in error:
            raise Stop('held-out-worn', f'#{n} was not confirmed: {error}')
        if not confirmation_limited(commit, error, patterns=patterns, confirmations_dir=paths.confirmations_dir):
            raise Stop('infrastructure', f'loop.confirm gave #{n} no verdict: {error}')
        _wait(state, loaded, f'The confirmation of #{n}')
    state['waited'] = False
    ledger.append(folder, 'confirmation', dict(iteration=n, verdict=word), agent=loaded.name)
    print(f'#{n} {word} on held-out', file=sys.stderr)
    if word == 'regressed':
        raise Stop('held-out-regression', f'#{n} regressed on held-out')
    if word == 'confirmed':
        _call_land(folder.name, n, loaded, adapter)


def _streak(verdicts: Sequence[str], counted: Any) -> int:
    count = 0
    for verdict in reversed(verdicts):
        if not counted(verdict):
            break
        count += 1
    return count


def due(entries: Sequence[Mapping[str, Any]], loaded: settings.Settings, at: datetime) -> tuple[str, str] | None:
    """The first stop rule the ledger meets, as ``(reason, detail)``, or ``None``."""
    bodies = [(entry['kind'], ledger._body(entry)) for entry in entries]
    iterations = [body for kind, body in bodies if kind == 'iteration']
    last_stop = max((number for number, (kind, _) in enumerate(bodies) if kind == 'stop'), default=-1)
    recent = [body['verdict']['verdict'] for kind, body in bodies[last_stop + 1:] if kind == 'iteration']

    if (invalid := _streak(recent, lambda verdict: verdict == 'invalid')) >= loaded['invalid_streak_stop']:
        return 'infrastructure', f'{invalid} invalid iterations in a row (invalid_streak_stop)'

    merged = {body['iteration'] for kind, body in bodies if kind == 'merge'}
    if merged:
        return (
            'winner-merged',
            f'#{", #".join(map(str, sorted(merged)))} merged into {loaded.name}; start a new run '
            'once the baseline updates (python -m loop.land --bump)',
        )

    winners = [
        body['iteration']
        for kind, body in bodies
        if kind == 'confirmation' and body['verdict'] == 'confirmed'
    ]
    if len(winners) >= loaded['max_unmerged_winners']:
        return (
            'winner-awaiting-merge',
            f'{len(winners)} confirmed and not merged, max_unmerged_winners: '
            f'{", ".join(f"#{n}" for n in winners)}',
        )

    if (flat := _streak(recent, lambda verdict: verdict != 'accepted-on-dev')) >= loaded['plateau_iterations']:
        return 'plateau', f'{flat} iterations in a row with nothing accepted on dev (plateau_iterations)'
    if len(iterations) >= loaded['run_max_iterations']:
        return 'budget', f'{len(iterations)} iterations, run_max_iterations'
    spent = sum(spend(entry.get('cost', {})) for entry in iterations)
    if spent >= loaded['run_max_cost_usd_equiv']:
        return 'budget', f'{spent:.2f} USD-equivalent spent, run_max_cost_usd_equiv'
    start_env = next(e for e in entries if e['kind'] == 'run-start')
    hours = (at - datetime.fromisoformat(start_env['time'])).total_seconds() / 3600
    if hours >= loaded['run_max_wall_hours']:
        return 'budget', f'{hours:.2f} hours since the run started, run_max_wall_hours'
    return None


def _call_iterate(
    run: str,
    loaded: settings.Settings,
    adapter: contract.AgentAdapter,
    *,
    run_started_at: datetime,
    run_prior_cost_usd: float,
    judge_unverified: bool = False,
    check_strength: bool = True,
) -> Mapping[str, Any]:
    sig = inspect.signature(iterate)
    if 'adapter' in sig.parameters:
        kwargs: dict[str, Any] = {
            'adapter': adapter,
            'run_started_at': run_started_at,
            'run_prior_cost_usd': run_prior_cost_usd,
        }
        if 'judge_unverified' in sig.parameters:
            kwargs['judge_unverified'] = judge_unverified
        if 'check_strength' in sig.parameters:
            kwargs['check_strength'] = check_strength
        return iterate(run, loaded, **kwargs)
    return iterate(run, loaded)


def drive(
    run: str,
    loaded: settings.Settings,
    state: dict[str, Any],
    resumed: bool,
    *,
    adapter: contract.AgentAdapter | None = None,
    force_weak_judge: bool = False,
) -> tuple[str, str]:
    """Repeat iterations until a stop rule says why not; return the reason and its detail."""
    active = adapter or _adapter(loaded)
    paths = _paths(loaded)
    folder = paths.run_dir(run)
    patterns = _limit_patterns(loaded, active)
    uses_strength = _uses_strength_gate(loaded, active)
    canaried: int | None = None
    judge_unverified = bool(force_weak_judge)

    init_entries = ledger.read(folder)
    if init_entries:
        init_start = ledger._body(init_entries[0])
        if init_start.get('forced_weak_judge') or any(
            e['kind'] in ('override', 'forced-run') and ledger._body(e).get('override') == 'force-weak-judge'
            for e in init_entries
        ):
            judge_unverified = True

    if resumed:
        entries = init_entries
        iter_count = sum(entry['kind'] == 'iteration' for entry in entries)
        if uses_strength:
            evaluation = _strength_gate(
                canary_name(run, len(entries)),
                loaded,
                state,
                adapter=active,
                patterns=patterns,
                paths=paths,
            )
            report_dict = strength.to_dict(evaluation.report)
            if evaluation.passed:
                ledger.append(
                    folder,
                    'strength',
                    {
                        'trigger': 'resume',
                        'iteration': iter_count,
                        'verdict': evaluation.report.verdict,
                        'report': report_dict,
                    },
                    agent=loaded.name,
                )
            elif force_weak_judge:
                _append_strength_override(folder, loaded, evaluation)
                judge_unverified = True
            else:
                _append_strength_refusal(folder, loaded, evaluation, iteration_count=iter_count)
                raise Stop('strength-check-failed', evaluation.reason_text)
        else:
            result = _canary(
                canary_name(run, len(entries)),
                loaded,
                state,
                adapter=active,
                patterns=patterns,
                paths=paths,
            )
            if result['verdict'] == 'drifted':
                raise Stop('judge-drift', f'The canary {result["job"]} moved {", ".join(result["moved"])}')
        canaried = iter_count

    while True:
        entries = ledger.read(folder)
        start_env = next(e for e in entries if e['kind'] == 'run-start')
        start_body = ledger._body(start_env)
        iterations = [ledger._body(entry) for entry in entries if entry['kind'] == 'iteration']
        confirmed = {ledger._body(entry)['iteration'] for entry in entries if entry['kind'] == 'confirmation'}
        if (
            iterations
            and iterations[-1]['verdict']['verdict'] == 'accepted-on-dev'
            and iterations[-1]['iteration'] not in confirmed
        ):
            _confirm(folder, start_body, iterations[-1], loaded, state, adapter=active, patterns=patterns, paths=paths)
            continue
        if stop := due(entries, loaded, now()):
            return stop
        every = strength.effective_strength_every(loaded) if uses_strength else loaded['canary_every']
        if (
            every > 0
            and iterations
            and len(iterations) % every == 0
            and canaried != len(iterations)
        ):
            canaried = len(iterations)
            if uses_strength:
                evaluation = _strength_gate(
                    canary_name(run, len(entries)),
                    loaded,
                    state,
                    adapter=active,
                    patterns=patterns,
                    paths=paths,
                )
                report_dict = strength.to_dict(evaluation.report)
                if evaluation.passed:
                    ledger.append(
                        folder,
                        'strength',
                        {
                            'trigger': 'periodic',
                            'iteration': len(iterations),
                            'verdict': evaluation.report.verdict,
                            'report': report_dict,
                        },
                        agent=loaded.name,
                    )
                elif force_weak_judge:
                    _append_strength_override(folder, loaded, evaluation)
                    judge_unverified = True
                else:
                    _append_strength_refusal(folder, loaded, evaluation, iteration_count=len(iterations))
                    raise Stop('strength-check-failed', evaluation.reason_text)
            else:
                result = _canary(
                    canary_name(run, len(entries)),
                    loaded,
                    state,
                    adapter=active,
                    patterns=patterns,
                    paths=paths,
                )
                if result['verdict'] == 'drifted':
                    raise Stop('judge-drift', f'The canary {result["job"]} moved {", ".join(result["moved"])}')

        run_started_at = datetime.fromisoformat(start_env['time'])
        prior_cost = sum(spend(item.get('cost', {})) for item in iterations)
        raw_entry = _call_iterate(
            run,
            loaded,
            active,
            run_started_at=run_started_at,
            run_prior_cost_usd=prior_cost,
            judge_unverified=judge_unverified,
            check_strength=not uses_strength,
        )
        entry = ledger._body(raw_entry)
        n = entry['iteration']
        print(f'#{n} {entry["verdict"]["verdict"]}: {"; ".join(entry["verdict"]["reasons"])}', file=sys.stderr)
        if entry['verdict']['verdict'] == 'invalid' and limited(
            entry['verdict']['reasons'],
            [f'{run}-{n}-{stage}' for stage in ('climb', 'check')],
            paths.logs_dir / f'{run}-{n}',
            patterns=patterns,
            paths=paths,
        ):
            _wait(state, loaded, f'#{n}')
        else:
            state['waited'] = False
        prune(run, loaded)


def finish(
    run: str,
    loaded: settings.Settings,
    resumed: bool,
    *,
    adapter: contract.AgentAdapter | None = None,
    force_weak_judge: bool = False,
) -> int:
    """Drive the run to a stop, record it and print the run report."""
    active = adapter or _adapter(loaded)
    active_root = _ACTIVE_ROOT.get() or ROOT
    folder = _paths(loaded, active_root).run_dir(run)
    with records.sync_session(loaded, root=active_root):
        try:
            reason, detail = drive(
                run,
                loaded,
                dict(waited=False),
                resumed,
                adapter=active,
                force_weak_judge=force_weak_judge,
            )
        except Stop as stop:
            reason, detail = stop.args
        except records.RecordsPushLimitError as error:
            reason, detail = 'infrastructure', str(error)
        except (OSError, LookupError, RuntimeError, ValueError, TypeError) as error:
            reason, detail = 'infrastructure', f'{type(error).__name__}: {error}'
        ledger.append(folder, 'stop', dict(reason=reason, detail=detail), agent=loaded.name)
    label = getattr(active, 'primary_metric_label', None)
    print(
        report(
            ledger.read(folder),
            primary_metric=loaded.primary_metric.name,
            primary_metric_label=label,
        )
    )
    return 0


def report(
    entries: Sequence[Mapping[str, Any]],
    *,
    primary_metric: str | None = None,
    primary_metric_label: str | None = None,
) -> str:
    """The run in a few lines: each iteration's verdict, the best gain on dev, the spend and the stop."""
    start_env = next(e for e in entries if e['kind'] == 'run-start')
    start = ledger._body(start_env)
    run_name = start_env.get('run') or start.get('run') or ''
    base_commit = start.get('baseline_commit') or (
        start.get('baseline', {}).get('commit') if isinstance(start.get('baseline'), Mapping) else ''
    )
    metric = primary_metric or (start.get('settings') or {}).get('primary_metric') or 'grounded_f1'
    label = primary_metric_label or ('grounded F1' if metric == 'grounded_f1' else metric)

    bodies = [(entry['kind'], ledger._body(entry)) for entry in entries]
    iterations = [body for kind, body in bodies if kind == 'iteration']
    held_out = {body['iteration']: body['verdict'] for kind, body in bodies if kind == 'confirmation'}
    lines = [f'Run {run_name}: {len(iterations)} iterations against baseline {base_commit}']
    for entry in iterations:
        n, verdict = entry['iteration'], entry['verdict']
        lines.append(
            f'  #{n} {verdict["verdict"]}'
            + (f', {held_out[n]} on held-out' if n in held_out else '')
            + (f': {verdict["reasons"][0]}' if verdict['reasons'] else '')
        )

    gains: list[tuple[float, int, float | None]] = []
    for entry in iterations:
        scores = entry.get('scores', {})
        climb_gain = scores.get('climb', {}).get('gain', {})
        if metric in climb_gain and climb_gain[metric] is not None:
            check_val = scores.get('check', {}).get('gain', {}).get(metric)
            gains.append((float(climb_gain[metric]), int(entry['iteration']), check_val))
    if gains:
        gain, n, check = max(gains)
        lines.append(
            f'Best {label} gain on dev: {gain:+.4f} on the climb set, #{n}'
            + ('' if check is None else f' ({check:+.4f} on the check set)')
        )
    else:
        lines.append(f'Best {label} gain on dev: none scored')

    costs = [entry.get('cost', {}) for entry in iterations]
    hours = (datetime.fromisoformat(entries[-1]['time']) - datetime.fromisoformat(start_env['time'])).total_seconds()
    lines.append(
        f'Spend: {sum(spend(cost) for cost in costs):.2f} USD-equivalent, '
        f'{sum(cost.get("trials", 0) for cost in costs)} trials, '
        f'{sum(cost.get("reviewer_seconds", 0) for cost in costs) / 3600:.1f} reviewer-hours, '
        f'{hours / 3600:.1f} hours from the run-start to the last entry'
    )
    last_kind, last_body = bodies[-1]
    if last_kind == 'stop':
        lines.append(f'Stopped: {last_body["reason"]}: {last_body.get("detail", "")}')
    else:
        lines.append(f'Not stopped; continue with python -m loop run --resume {run_name}')
    return '\n'.join(lines)


def start(
    run: str,
    baseline_name: str | None,
    loaded: settings.Settings,
    *,
    adapter: contract.AgentAdapter | None = None,
    adapter_spec: str | None = None,
    root: Path | None = None,
    force_weak_judge: bool = False,
) -> int:
    active = adapter or loop_paths.resolve_adapter(loaded, adapter_spec=adapter_spec)
    active_root = root or ROOT
    token_adapter = _ACTIVE_ADAPTER.set(active)
    token_explicit = _EXPLICIT_ADAPTER.set(adapter is not None and adapter_spec is None)
    token_root = _ACTIVE_ROOT.set(active_root)
    try:
        commit = repository()
        paths = loop_paths.agent_paths(active_root, loaded.name)
        folder = paths.run_dir(run)
        patterns = _limit_patterns(loaded, active)
        uses_strength = _uses_strength_gate(loaded, active)
        with lock(run, loaded.name), records.sync_session(loaded, root=active_root):
            if (folder / 'ledger.jsonl').exists() and any(
                e['kind'] == 'run-start' for e in ledger.read(folder)
            ):
                raise ValueError(
                    f'{run} has a ledger already; continue it with --resume {run}, or choose a new name'
                )
            noise_path, _ = _verify_noise(loaded, folder=folder, root=active_root)
            sig_p = inspect.signature(prereqs)
            prereqs(loaded, adapter=active) if 'adapter' in sig_p.parameters else prereqs(loaded)
            prune(run, loaded, expired=True)
            strength_report_dict: dict[str, Any]
            forced_override_eval: strength.StrengthEvaluation | None = None
            agent_payload: dict[str, Any] = {}
            if uses_strength:
                if not isinstance(active, contract.JudgeStrengthChecker):
                    reason = (
                        f'Adapter for agent {loaded.name!r} declares judge_slot {loaded.judge_slot!r} '
                        'but does not implement JudgeStrengthChecker.check_judge_strength'
                    )
                    ledger.append(
                        folder,
                        'refusal',
                        {
                            'gate': 'strength',
                            'precondition': 'judge_strength',
                            'reason': reason,
                            'detail': reason,
                        },
                        agent=loaded.name,
                    )
                    raise TypeError(reason)
                try:
                    evaluation = _strength_gate(
                        canary_name(run, 0),
                        loaded,
                        dict(waited=False),
                        adapter=active,
                        patterns=patterns,
                        paths=paths,
                    )
                except Stop as stop:
                    raise RuntimeError(f'The run did not start: {stop.args[1]}') from None
                strength_report_dict = strength.to_dict(evaluation.report)
                if not evaluation.passed and not force_weak_judge:
                    _append_strength_refusal(folder, loaded, evaluation)
                    print(json.dumps(strength_report_dict, indent=2, allow_nan=False))
                    print(
                        f'Judge strength check refused run {run}: {evaluation.reason_text}',
                        file=sys.stderr,
                    )
                    return 1
                if not evaluation.passed and force_weak_judge:
                    forced_override_eval = evaluation
                    print(
                        f'WARNING: forcing run {run} with weak judge: {evaluation.reason_text}',
                        file=sys.stderr,
                    )
                canary_info = evaluation.report.details.get('canary')
                if isinstance(canary_info, Mapping):
                    agent_payload['canary'] = dict(canary_info)
                    if 'judge' in canary_info:
                        agent_payload['judge'] = canary_info['judge']
            else:
                try:
                    result = _canary(
                        canary_name(run, 0),
                        loaded,
                        dict(waited=False),
                        adapter=active,
                        patterns=patterns,
                        paths=paths,
                    )
                except Stop as stop:
                    raise RuntimeError(f'The run did not start: {stop.args[1]}') from None
                if result['verdict'] == 'drifted':
                    print(json.dumps(result, indent=2, allow_nan=False))
                    print(
                        f'The judge drifted on {", ".join(result["moved"])}, so the run did not start. A person decides '
                        'whether the judge changed: python -m loop.canary --record',
                        file=sys.stderr,
                    )
                    return 1
                agent_payload = {'canary': result}
                if 'judge' in result:
                    agent_payload['judge'] = result['judge']
                strength_report_dict = strength.to_dict(strength.skipped_report(loaded.agent))

            base_build = _baseline_build_result(active, loaded)
            try:
                base_manifest, base_meta = restore.store_baseline_snapshot(
                    folder,
                    loaded,
                    base_build,
                    root=active_root,
                    require_build_artifacts=callable(getattr(active, 'baseline_build', None)),
                )
            except (OSError, ValueError, RuntimeError, TypeError) as error:
                ledger.append(
                    folder,
                    'refusal',
                    {
                        'gate': 'validation',
                        'reason': f'Baseline artifact snapshot failed: {error}',
                        'detail': str(error),
                    },
                    agent=loaded.name,
                )
                print(f'Refusing to start {run}: {error}', file=sys.stderr)
                return 2
            sig_b = inspect.signature(baseline)
            summary = (
                baseline(run, baseline_name, loaded, adapter=active)
                if 'adapter' in sig_b.parameters
                else baseline(run, baseline_name, loaded)
            )
            sig_g = inspect.signature(pin_gap)
            pin_gap(summary, loaded, adapter=active) if 'adapter' in sig_g.parameters else pin_gap(summary, loaded)
            base_commit = base_build.commit or loaded.harness.baseline_commit
            baseline_info: dict[str, Any] = {'commit': base_commit, 'build_id': base_build.build_id}
            if base_meta.get('tree_hash'):
                baseline_info['tree_hash'] = base_meta['tree_hash']
            start_fields: dict[str, Any] = dict(
                settings=effective(loaded),
                comparable_slots=loaded.comparable_slots(),
                slots=loaded.comparable_slots(),
                suite_commit=commit,
                baseline=baseline_info,
                baseline_commit=base_commit,
                baseline_snapshot_sha256=base_manifest.manifest_sha256,
                baseline_summary_sha256=hashlib.sha256(summary.read_bytes()).hexdigest(),
                noise_record_sha256=hashlib.sha256(noise_path.read_bytes()).hexdigest(),
                strength_report=strength_report_dict,
                forced_weak_judge=bool(forced_override_eval is not None),
            )
            if agent_payload:
                start_fields['agent_payload'] = agent_payload
            ledger.append(folder, 'run-start', start_fields, agent=loaded.name)
            if forced_override_eval is not None:
                _append_strength_override(folder, loaded, forced_override_eval)
            return finish(
                run,
                loaded,
                resumed=False,
                adapter=active,
                force_weak_judge=force_weak_judge,
            )
    finally:
        _ACTIVE_ROOT.reset(token_root)
        _EXPLICIT_ADAPTER.reset(token_explicit)
        _ACTIVE_ADAPTER.reset(token_adapter)


def resume(
    run: str,
    loaded: settings.Settings,
    overrides: Mapping[str, Any],
    entries: Sequence[Mapping[str, Any]],
    *,
    adapter: contract.AgentAdapter | None = None,
    adapter_spec: str | None = None,
    root: Path | None = None,
    force_weak_judge: bool = False,
) -> int:
    active = adapter or loop_paths.resolve_adapter(loaded, adapter_spec=adapter_spec)
    active_root = root or ROOT
    token_adapter = _ACTIVE_ADAPTER.set(active)
    token_explicit = _EXPLICIT_ADAPTER.set(adapter is not None and adapter_spec is None)
    token_root = _ACTIVE_ROOT.set(active_root)
    try:
        paths = loop_paths.agent_paths(active_root, loaded.name)
        folder = paths.run_dir(run)
        start_entry = next((e for e in entries if e['kind'] == 'run-start'), None)
        if start_entry is None:
            raise ValueError(f'No run-start entry in ledger for {run}; start a run before resuming')
        start_body = ledger._body(start_entry)
        configured = loaded.comparable_slots()
        recorded = start_body.get('comparable_slots') if 'comparable_slots' in start_body else start_body.get('slots')
        if recorded is not None and slots.recorded_slots(recorded) != configured:
            raise ValueError(f'The run started under the slots {recorded}, not the configured {configured}')
        commit = repository()
        with lock(run, loaded.name), records.sync_session(loaded, root=active_root):
            _verify_noise(loaded, folder=folder, root=active_root)
            sig_p = inspect.signature(prereqs)
            prereqs(loaded, adapter=active) if 'adapter' in sig_p.parameters else prereqs(loaded)
            if commit != start_body['suite_commit']:
                print(
                    f'The suite is at {commit}, not the {start_body["suite_commit"]} the run started at',
                    file=sys.stderr,
                )
            with open(folder / 'resumes.jsonl', 'a', encoding='utf-8') as file:
                file.write(
                    json.dumps(
                        dict(
                            time=now().isoformat(timespec='seconds'),
                            suite_commit=commit,
                            overrides=dict(overrides),
                        ),
                        allow_nan=False,
                    )
                    + '\n'
                )
            prune(run, loaded, expired=True)
            return finish(
                run,
                loaded,
                resumed=True,
                adapter=active,
                force_weak_judge=force_weak_judge,
            )
    finally:
        _ACTIVE_ROOT.reset(token_root)
        _EXPLICIT_ADAPTER.reset(token_explicit)
        _ACTIVE_ADAPTER.reset(token_adapter)


def _setting(text: str) -> tuple[str, object]:
    """``key=value``, the value read as TOML when it is TOML (2, 0.5, false, ["a"]) and as text otherwise."""
    key, equals, value = text.partition('=')
    if not equals or not key.strip():
        raise argparse.ArgumentTypeError(f'A setting is key=value: {text!r}')
    try:
        return key.strip(), tomllib.loads(f'value = {value}')['value']
    except tomllib.TOMLDecodeError:
        return key.strip(), value


def main(
    argv: list[str] | None = None,
    *,
    adapter: contract.AgentAdapter | None = None,
    root: Path | None = None,
) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    which = parser.add_mutually_exclusive_group()
    which.add_argument(
        '--run',
        type=ledger._run_name,
        help='A new run, a folder name under loop-runs/ (default run-<UTC date and time>)',
    )
    which.add_argument('--resume', type=ledger._run_name, metavar='RUN', help='Continue this run from its ledger')
    parser.add_argument('--baseline-name', help="A loop.rounds name holding the baseline's climb-set rounds")
    parser.add_argument(
        '--set',
        type=_setting,
        action='append',
        default=[],
        dest='overrides',
        metavar='KEY=VALUE',
        help='Override a loop setting for this run; repeatable',
    )
    parser.add_argument('--agent', type=Path, default=None, help='Path to agent settings TOML')
    parser.add_argument('--adapter', default=None, help='Optional adapter module[:attr] specification')
    parser.add_argument(
        '--force-weak-judge',
        action='store_true',
        help='Proceed even if the judge strength gate fails, recording an override and marking every iteration judge_unverified',
    )
    arguments = parser.parse_args(argv)
    if arguments.resume and arguments.baseline_name:
        parser.error('--baseline-name starts a run; a resumed run keeps its baseline')
    overrides = dict(arguments.overrides)
    active_root = root or ROOT
    try:
        settings.reject_holdout_overrides(overrides)
        if arguments.resume:
            base_loaded = settings.load() if arguments.agent is None else settings.load(arguments.agent)
            folder = loop_paths.agent_paths(active_root, base_loaded.name).run_dir(arguments.resume)
            entries = ledger.read_for_resume(folder, agent=base_loaded.name)
            start_entry = next((e for e in entries if e['kind'] == 'run-start'), None)
            if start_entry is None:
                raise ValueError(f'No run-start entry in ledger for {arguments.resume}; start a run before resuming')
            recorded_settings = dict(ledger._body(start_entry)['settings'])
            recorded_settings.pop('climb_set_size', None)
            recorded_settings.pop('check_set_size', None)
            combined = recorded_settings | overrides
            loaded = (
                settings.load(allow_holdout_overrides=True, **combined)
                if arguments.agent is None
                else settings.load(arguments.agent, allow_holdout_overrides=True, **combined)
            )
            return resume(
                arguments.resume,
                loaded,
                overrides,
                entries,
                adapter=adapter,
                adapter_spec=arguments.adapter,
                root=active_root,
                force_weak_judge=arguments.force_weak_judge,
            )
        loaded = settings.load(**overrides) if arguments.agent is None else settings.load(arguments.agent, **overrides)
        return start(
            arguments.run or now().strftime('run-%Y%m%d-%H%M%S'),
            arguments.baseline_name,
            loaded,
            adapter=adapter,
            adapter_spec=arguments.adapter,
            root=active_root,
            force_weak_judge=arguments.force_weak_judge,
        )
    except (OSError, LookupError, RuntimeError, ValueError, TypeError) as error:
        print(error, file=sys.stderr)
        return 2


if __name__ == '__main__':
    sys.exit(main())
