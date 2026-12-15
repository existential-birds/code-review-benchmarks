"""Offline adapter conformance kit for the general improvement loop (#783).

    .venv/bin/python -m loop conformance --agent adapters/review/agent.toml

Runs 10 strictly offline checks (``$0`` spend, zero live model calls, sockets blocked
for scoring/replay) against an agent's settings, adapter, and recorded fixtures, printing
pass/fail for each check with the ``docs/loop-contract.md`` section it enforces and
exiting non-zero if any check fails.

Core loop modules import nothing from ``benchmarks/`` or ``adapters/``.
"""
from __future__ import annotations

import argparse
from collections.abc import Iterator, Mapping
import contextlib
from dataclasses import asdict, is_dataclass
import io
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import socket
import sys
import tempfile
import tomllib
from typing import Any, cast

from jsonschema import Draft202012Validator, FormatChecker  # type: ignore[import-untyped]

from loop import (
    contract,
    evidence,
    guard,
    ledger,
    noise,
    paths as loop_paths,
    records,
    replay,
    rounds,
    settings,
    strength,
)

ROOT = Path(__file__).resolve().parents[1]
_REAL_SOCKET_CLS = socket.socket

CHECK_SPECS: tuple[tuple[int, str, str], ...] = (
    (1, 'settings', 'docs/loop-contract.md#settings-file'),
    (2, 'deterministic_scorer', 'docs/loop-contract.md#adapter-functions'),
    (3, 'evidence_pack', 'docs/loop-contract.md#rules-carried-over-unchanged'),
    (4, 'validate_step', 'docs/loop-contract.md#joint-topology-search-and-validation'),
    (5, 'guard_policy', 'docs/loop-contract.md#what-the-loop-keeps'),
    (6, 'confirmation', 'docs/loop-contract.md#rules-carried-over-unchanged'),
    (7, 'judge_strength', 'docs/loop-contract.md#judge-strength-gate'),
    (8, 'noise_record', 'docs/loop-contract.md#noise-measurement'),
    (9, 'record_cleanliness', 'docs/loop-contract.md#what-the-loop-keeps'),
    (10, 'replay', 'docs/loop-contract.md#what-the-loop-keeps'),
)

_GIT_COMMIT_ENV = {
    'GIT_AUTHOR_NAME': 'Conformance',
    'GIT_AUTHOR_EMAIL': 'conformance@example.com',
    'GIT_COMMITTER_NAME': 'Conformance',
    'GIT_COMMITTER_EMAIL': 'conformance@example.com',
    'GIT_AUTHOR_DATE': '2026-01-01T00:00:00Z',
    'GIT_COMMITTER_DATE': '2026-01-01T00:00:00Z',
}

_CONFIRM_ALLOWED_FILES = frozenset({'verdict.json', 'request.json', 'confirm.log'})
_FORBIDDEN_SCORE_KEYS = frozenset({
    'score',
    'scores',
    'holdout_score',
    'held_out_score',
    'heldout_score',
    'metrics',
    'benchmarks',
    'rounds',
})


@contextlib.contextmanager
def _block_sockets() -> Iterator[None]:
    """Block network socket creation during offline conformance checks."""
    orig_socket = socket.socket
    orig_create_connection = socket.create_connection
    base_cls: type[Any] = _REAL_SOCKET_CLS if isinstance(_REAL_SOCKET_CLS, type) else object

    class _BlockedSocket(base_cls):  # type: ignore[misc]
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            raise RuntimeError(f'Network sockets are blocked during offline conformance: {args!r} {kwargs!r}')

    def _deny(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError(f'Network sockets are blocked during offline conformance: {args!r} {kwargs!r}')

    setattr(socket, 'socket', _BlockedSocket)
    socket.create_connection = _deny
    try:
        yield
    finally:
        setattr(socket, 'socket', orig_socket)
        socket.create_connection = orig_create_connection


def _rmtree_force(path: Path) -> None:
    if not path.exists():
        return
    try:
        shutil.rmtree(path)
    except PermissionError:
        for item in sorted(path.rglob('*'), reverse=True):
            with contextlib.suppress(OSError):
                item.chmod(0o755 if item.is_dir() else 0o644)
        with contextlib.suppress(OSError):
            path.chmod(0o755)
        shutil.rmtree(path, ignore_errors=True)


def _trial_record_from_mapping(raw: Mapping[str, Any]) -> contract.TrialRecord:
    raw_usage = raw.get('usage')
    usage_map = dict(raw_usage) if isinstance(raw_usage, Mapping) else {}
    raw_tokens = usage_map.get('tokens')
    tokens_map = dict(raw_tokens) if isinstance(raw_tokens, Mapping) else {}
    tokens = contract.TokenUsage(
        input_tokens=int(tokens_map.get('input_tokens', 0)),
        cache_tokens=int(tokens_map.get('cache_tokens', 0)),
        output_tokens=int(tokens_map.get('output_tokens', 0)),
        total_tokens=int(tokens_map.get('total_tokens', 0)),
    )
    cost_raw = usage_map.get('cost_usd')
    sec_raw = usage_map.get('seconds')
    usage = contract.TrialUsage(
        cost_usd=None if cost_raw is None else float(cost_raw),
        seconds=None if sec_raw is None else float(sec_raw),
        tokens=tokens,
    )
    raw_metrics = raw.get('metrics')
    metrics: dict[str, float | None] = {}
    if isinstance(raw_metrics, Mapping):
        for k, v in raw_metrics.items():
            metrics[str(k)] = None if v is None else float(v)
    raw_payload = raw.get('agent_payload')
    return contract.TrialRecord(
        schema_version=str(raw.get('schema_version') or contract.SCHEMA_VERSIONS['trial_record']),
        trial_id=str(raw['trial_id']),
        run_id=str(raw['run_id']),
        iteration=int(raw['iteration']),
        round_number=int(raw['round_number']),
        stage=cast(contract.TrialStage, str(raw['stage'])),
        case_id=str(raw['case_id']),
        build_id=str(raw['build_id']),
        status=cast(contract.TrialStatus, str(raw['status'])),
        scored=bool(raw['scored']),
        usage=usage,
        metrics=metrics,
        started_at=None if raw.get('started_at') is None else str(raw['started_at']),
        finished_at=None if raw.get('finished_at') is None else str(raw['finished_at']),
        agent_payload=dict(raw_payload) if isinstance(raw_payload, Mapping) else {},
    )


def _read_trial_records_file(path: Path) -> tuple[contract.TrialRecord, ...]:
    text = path.read_text(encoding='utf-8')
    if path.suffix == '.jsonl':
        items = [json.loads(line) for line in text.splitlines() if line.strip()]
    else:
        parsed = json.loads(text)
        items = list(parsed) if isinstance(parsed, list) else [parsed]
    return tuple(_trial_record_from_mapping(item) for item in items)


def _collect_run_dir_trial_records(run_dir: Path) -> tuple[contract.TrialRecord, ...]:
    collected: list[contract.TrialRecord] = []
    artifacts_dir = run_dir / 'artifacts'
    roots = sorted(artifacts_dir.iterdir()) if artifacts_dir.is_dir() else [run_dir]
    for candidate_dir in roots:
        if not candidate_dir.is_dir():
            continue
        loaded = rounds.load_all_records(candidate_dir)
        if loaded:
            collected.extend(loaded)
    return tuple(collected)


def _load_dir_tree_files(folder: Path) -> dict[str, str]:
    files: dict[str, str] = {}
    if not folder.is_dir():
        return files
    for item in sorted(folder.rglob('*')):
        if item.is_file() and not item.is_symlink():
            rel = item.relative_to(folder).as_posix()
            files[rel] = item.read_text(encoding='utf-8')
    return files


def _load_fixtures_from_dir(
    fixtures_dir: Path,
    agent_settings: contract.AgentSettings,
) -> contract.ConformanceFixtures:
    root_dir = Path(fixtures_dir)
    if not root_dir.is_dir():
        raise FileNotFoundError(f'Conformance fixtures directory does not exist: {root_dir}')
    meta: dict[str, Any] = {}
    meta_path = root_dir / 'fixtures.json'
    if meta_path.is_file():
        loaded_meta = json.loads(meta_path.read_text(encoding='utf-8'))
        if not isinstance(loaded_meta, Mapping):
            raise ValueError(f'{meta_path} must contain a JSON object')
        meta = dict(loaded_meta)

    raw_run_dir = meta.get('run_dir')
    run_dir = (root_dir / str(raw_run_dir)) if raw_run_dir else (root_dir / 'run')

    trial_records: tuple[contract.TrialRecord, ...] = ()
    for candidate_name in ('trial_records.json', 'trial_records.jsonl'):
        candidate_path = root_dir / candidate_name
        if candidate_path.is_file():
            trial_records = _read_trial_records_file(candidate_path)
            break
    if not trial_records and run_dir.is_dir():
        trial_records = _collect_run_dir_trial_records(run_dir)

    climb_records: tuple[contract.TrialRecord, ...] = ()
    for candidate_name in ('climb_records.json', 'climb_records.jsonl'):
        candidate_path = root_dir / candidate_name
        if candidate_path.is_file():
            climb_records = _read_trial_records_file(candidate_path)
            break
    if not climb_records:
        climb_records = tuple(rec for rec in trial_records if rec.stage == 'climb')

    malformed: contract.MalformedCandidateFixture | None = None
    raw_malformed = meta.get('malformed_candidate')
    if isinstance(raw_malformed, Mapping):
        malformed = contract.MalformedCandidateFixture(
            base_files={str(k): str(v) for k, v in dict(raw_malformed.get('base_files') or {}).items()},
            candidate_files={str(k): str(v) for k, v in dict(raw_malformed.get('candidate_files') or {}).items()},
            smoke_case=None if raw_malformed.get('smoke_case') is None else str(raw_malformed['smoke_case']),
        )
    elif (root_dir / 'malformed_candidate').is_dir():
        mc_dir = root_dir / 'malformed_candidate'
        malformed = contract.MalformedCandidateFixture(
            base_files=_load_dir_tree_files(mc_dir / 'base'),
            candidate_files=_load_dir_tree_files(mc_dir / 'candidate'),
        )

    strength_fn = None
    strength_path = root_dir / 'strength_report.json'
    if strength_path.is_file():
        report_data = json.loads(strength_path.read_text(encoding='utf-8'))

        def _load_strength_report(s: contract.AgentSettings, out_dir: Path) -> contract.StrengthReport:
            del s, out_dir
            return strength.from_dict(report_data)

        strength_fn = _load_strength_report

    trial_split = cast(contract.SplitName, str(meta.get('trial_split') or 'climb'))
    heldout_cases = tuple(str(c) for c in (meta.get('heldout_cases') or ()))
    run_root = (root_dir / str(meta['run_root'])) if meta.get('run_root') else None
    runs_dir = (root_dir / str(meta['runs_dir'])) if meta.get('runs_dir') else None

    del agent_settings
    return contract.ConformanceFixtures(
        run_dir=run_dir,
        trial_records=trial_records,
        trial_split=trial_split,
        climb_records=climb_records,
        malformed_candidate=malformed,
        strength_fn=strength_fn,
        heldout_cases=heldout_cases,
        run_root=run_root,
        runs_dir=runs_dir,
    )


def _lenient_settings(agent_path: Path) -> settings.Settings | None:
    """Best-effort parse of a partially broken settings TOML so Checks 2-10 can run independently."""
    try:
        raw_data = tomllib.loads(agent_path.read_text(encoding='utf-8'))
    except (OSError, tomllib.TOMLDecodeError):
        return None
    if not isinstance(raw_data, dict):
        return None

    extra: dict[str, Any] = {}
    for extra_key in ('holdout_rule', 'gate_deselect_macos'):
        if extra_key in raw_data:
            extra[extra_key] = raw_data.pop(extra_key)

    patched: dict[str, Any] = {
        k: v
        for k, v in raw_data.items()
        if k
        in {
            'name',
            'primary_metric',
            'guards',
            'slots',
            'budgets',
            'splits',
            'stage_names',
            'harness',
            'records_dataset',
            'noise_record_path',
            'judge_slot',
            'auto_open_pr',
            'max_proposal_attempts',
            'strength',
        }
    }
    if not isinstance(patched.get('name'), str) or not settings.AGENT_NAME_RE.fullmatch(patched['name']):
        patched['name'] = 'invalid-agent'
    if not isinstance(patched.get('records_dataset'), str) or not patched['records_dataset'].strip():
        patched['records_dataset'] = 'invalid/placeholder-dataset'
    if not isinstance(patched.get('noise_record_path'), str) or not patched['noise_record_path'].strip():
        patched['noise_record_path'] = 'noise.json'
    if not isinstance(patched.get('stage_names'), list) or not patched['stage_names']:
        patched['stage_names'] = ['solve']
    if not isinstance(patched.get('primary_metric'), dict):
        patched['primary_metric'] = {'name': 'score', 'direction': 'maximize', 'target_gain': 0.1}
    else:
        pm = dict(patched['primary_metric'])
        if not isinstance(pm.get('name'), str) or not pm['name'].strip():
            pm['name'] = 'score'
        if pm.get('direction') not in settings.DIRECTIONS:
            pm['direction'] = 'maximize'
        tg = pm.get('target_gain')
        if isinstance(tg, bool) or not isinstance(tg, (int, float)) or tg <= 0:
            pm['target_gain'] = 0.1
        patched['primary_metric'] = pm
    if not isinstance(patched.get('guards'), list) or not patched['guards']:
        patched['guards'] = [
            {
                'name': 'cost_per_case',
                'metric': 'cost_per_case',
                'direction': 'minimize',
                'margin_kind': 'ratio',
                'margin_value': 2.0,
            }
        ]
    if not isinstance(patched.get('slots'), (dict, list)) or not patched['slots']:
        patched['slots'] = {'agent': {'comparable': True, 'config': {'model': 'placeholder'}}}
    if not isinstance(patched.get('budgets'), dict):
        patched['budgets'] = {}
    budgets_defaults: dict[str, Any] = {
        'rounds_max': 1,
        'iteration_max_cost_usd_equiv': 10.0,
        'iteration_max_wall_hours': 1.0,
        'run_max_iterations': 1,
        'run_max_cost_usd_equiv': 10.0,
        'run_max_wall_hours': 1.0,
        'plateau_iterations': 1,
        'invalid_streak_stop': 1,
        'limit_backoff_minutes': 1.0,
        'max_unmerged_winners': 1,
        'concurrency': 1,
        'trial_retries': 0,
    }
    budgets = dict(patched['budgets'])
    for k, default in budgets_defaults.items():
        if k not in budgets or budgets[k] is None:
            budgets[k] = default
    patched['budgets'] = budgets

    if not isinstance(patched.get('splits'), dict):
        patched['splits'] = {}
    splits = dict(patched['splits'])
    splits_defaults: dict[str, Any] = {
        'climb_cases': ['case-1'],
        'check_cases': [],
        'corpus_version': 'v1',
        'min_matched_fraction': 0.5,
        'holdout_rounds': 1,
        'holdout_max_uses': 1,
        'baseline_max_age_days': 1.0,
        'keep_rejected_jobs': 0,
        'futility_stop': False,
        'accept_z': 2.0,
    }
    for k, default in splits_defaults.items():
        if k not in splits or (k == 'climb_cases' and not splits[k]):
            splits[k] = default
    patched['splits'] = splits

    if not isinstance(patched.get('harness'), dict):
        patched['harness'] = {}
    harness = dict(patched['harness'])
    harness_defaults: dict[str, Any] = {
        'layout': 'in_repo_dir',
        'location': '.',
        'baseline_commit': '0' * 40,
        'editable_paths': ['agent/'],
        'protected_paths': ['tests/'],
        'max_diff_files': 5,
        'max_diff_lines': 100,
        'gate_timeout_seconds': 30,
    }
    for k, default in harness_defaults.items():
        if k not in harness or harness[k] is None:
            harness[k] = default
    patched['harness'] = harness

    try:
        agent = settings._build_agent(patched)
    except ValueError:
        return None
    return settings.Settings(agent, path=agent_path, extra=extra)


def _create_git_fixture_repo(
    repo_dir: Path,
    base_files: Mapping[str, str],
    candidate_files: Mapping[str, str],
) -> tuple[Path, str, str]:
    repo_dir.mkdir(parents=True, exist_ok=True)
    guard.git(repo_dir, 'init', '-q', '-b', 'main', environment=_GIT_COMMIT_ENV)

    effective_base = dict(base_files) if base_files else {'README.md': 'base\n'}
    for rel, content in effective_base.items():
        target = repo_dir / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding='utf-8')
    guard.git(repo_dir, 'add', '-A', environment=_GIT_COMMIT_ENV)
    guard.git(repo_dir, 'commit', '-q', '-m', 'base', environment=_GIT_COMMIT_ENV)
    base_sha = guard.git(repo_dir, 'rev-parse', 'HEAD', environment=_GIT_COMMIT_ENV).strip()

    effective_cand = dict(candidate_files) if candidate_files else {'README.md': 'candidate\n'}
    for rel, content in effective_cand.items():
        target = repo_dir / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding='utf-8')
    guard.git(repo_dir, 'add', '-A', environment=_GIT_COMMIT_ENV)
    guard.git(repo_dir, 'commit', '-q', '--allow-empty', '-m', 'candidate', environment=_GIT_COMMIT_ENV)
    cand_sha = guard.git(repo_dir, 'rev-parse', 'HEAD', environment=_GIT_COMMIT_ENV).strip()
    return repo_dir, base_sha, cand_sha


def _concrete_path_for_rule(rule: str) -> str:
    cleaned = rule.strip().lstrip('/')
    if not cleaned:
        return 'conformance_probe.txt'
    trailing_slash = cleaned.endswith('/')
    cleaned = cleaned.rstrip('/')
    while '**' in cleaned:
        cleaned = cleaned.replace('**', 'sub')
    cleaned = cleaned.replace('*', 'conformance_probe').replace('?', 'x')
    # Replace simple character classes like [a-z] with 'a'.
    out_chars: list[str] = []
    idx = 0
    while idx < len(cleaned):
        if cleaned[idx] == '[':
            end = cleaned.find(']', idx + 1)
            if end != -1:
                out_chars.append('a')
                idx = end + 1
                continue
        out_chars.append(cleaned[idx])
        idx += 1
    concrete = ''.join(out_chars)
    if trailing_slash:
        concrete = f'{concrete}/conformance_probe.txt'
    return concrete


def _pick_outside_editable_path(policy: guard.GuardPolicy) -> str | None:
    candidates = (
        '__conformance_outside__/probe.py',
        'outside_editable_scope/probe.txt',
        'CONFORMANCE_OUTSIDE_FILE.txt',
        'z_outside_path/file.md',
    )
    for cand in candidates:
        if not guard.is_editable(cand, policy) and not guard.is_protected(cand, policy):
            return cand
    return None


def _pick_protected_path(policy: guard.GuardPolicy) -> str | None:
    for rule in policy.protected_paths:
        cand = _concrete_path_for_rule(rule)
        if guard.is_protected(cand, policy):
            return cand
    return None


def _find_summary_files(run_dir: Path) -> list[Path]:
    found: list[Path] = []
    artifacts_dir = run_dir / 'artifacts'
    if artifacts_dir.is_dir():
        found.extend(sorted(artifacts_dir.glob('*/summary.json')))
    if not found:
        found.extend(sorted(p for p in run_dir.rglob('summary.json') if p.is_file()))
    return found


def _infer_split_for_summary(summary_path: Path, summary_data: Mapping[str, Any]) -> contract.SplitName:
    raw_split = summary_data.get('split')
    if raw_split in ('climb', 'check', 'holdout', 'smoke'):
        return cast(contract.SplitName, raw_split)
    if '-check' in summary_path.parent.name:
        return 'check'
    return 'climb'


def _extract_case_ids_from_pack(envelope: Mapping[str, Any]) -> set[str]:
    cases: set[str] = set()
    for entry in envelope.get('cases') or ():
        if isinstance(entry, Mapping):
            cid = entry.get('case_id') if 'case_id' in entry else entry.get('case')
            if isinstance(cid, str) and cid.strip():
                cases.add(cid.strip())
    totals = envelope.get('totals')
    if isinstance(totals, Mapping):
        for rank_key in ('ranked_failures', 'by_missed', 'by_wrong'):
            ranked = totals.get(rank_key)
            if isinstance(ranked, list):
                for item in ranked:
                    if isinstance(item, Mapping):
                        cid = item.get('case_id') if 'case_id' in item else item.get('case')
                        if isinstance(cid, str) and cid.strip():
                            cases.add(cid.strip())
    for ref in envelope.get('trial_refs') or ():
        rel = PurePosixPath(str(ref))
        if len(rel.parts) >= 2 and rel.parts[0] == 'trials':
            if rel.parts[1].startswith('round-') and len(rel.parts) >= 3:
                cases.add(Path(rel.parts[2]).stem)
            elif not rel.parts[1].startswith('round-'):
                cases.add(rel.parts[1])
    return cases


def _has_forbidden_score_keys(obj: Any) -> str | None:
    if isinstance(obj, Mapping):
        for k, v in obj.items():
            key_lower = str(k).casefold()
            if key_lower in _FORBIDDEN_SCORE_KEYS:
                return str(k)
            nested = _has_forbidden_score_keys(v)
            if nested is not None:
                return nested
    elif isinstance(obj, list):
        for item in obj:
            nested = _has_forbidden_score_keys(item)
            if nested is not None:
                return nested
    return None


def _check_1_settings(agent_path: Path) -> tuple[bool, str, settings.Settings | None, settings.Settings | None]:
    try:
        loaded = settings.validate_file(agent_path)
        agent = loaded.agent
        if not agent.primary_metric.name.strip():
            raise ValueError('primary_metric.name must be non-empty')
        if not agent.guards:
            raise ValueError('guards must be non-empty')
        if not agent.slots:
            raise ValueError('slots must be non-empty')
        if not agent.stage_names:
            raise ValueError('stage_names must be non-empty')
        if agent.budgets.rounds_max < 1:
            raise ValueError('budgets.rounds_max must be >= 1')
        if not agent.records_dataset.strip():
            raise ValueError('records_dataset must be non-empty')
        if not agent.splits.climb_cases:
            raise ValueError('splits.climb_cases must be non-empty')
        detail = (
            f'Settings valid (agent={agent.name}, primary_metric={agent.primary_metric.name}, '
            f'guards={len(agent.guards)}, slots={len(agent.slots)}, '
            f'stages={len(agent.stage_names)}, records_dataset={agent.records_dataset})'
        )
        return True, detail, loaded, loaded
    except Exception as error:
        fallback = _lenient_settings(agent_path)
        return False, f'{type(error).__name__}: {error}', None, fallback


def _check_2_deterministic_scorer(
    loaded: settings.Settings,
    adapter: contract.AgentAdapter,
    fixtures: contract.ConformanceFixtures,
) -> tuple[bool, str]:
    try:
        run_dir = Path(fixtures.run_dir)
        if not run_dir.is_dir():
            return False, f'Fixture run directory does not exist: {run_dir}'
        summaries = _find_summary_files(run_dir)
        if not summaries:
            return False, f'No summary.json found in fixture run directory: {run_dir}'

        trial_records = tuple(fixtures.trial_records)
        if not trial_records:
            trial_records = _collect_run_dir_trial_records(run_dir)
        if not trial_records:
            return False, 'No TrialRecord fixtures supplied or found in fixture run directory'

        summary_schema = contract.load_schema('round_summary')
        with _block_sockets():
            first = adapter.score_trial_records(loaded.agent, trial_records, fixtures.trial_split)
            second = adapter.score_trial_records(loaded.agent, trial_records, fixtures.trial_split)
            first_dict = asdict(first)
            second_dict = asdict(second)
            first_bytes = json.dumps(first_dict, ensure_ascii=False, allow_nan=False).encode('utf-8')
            second_bytes = json.dumps(second_dict, ensure_ascii=False, allow_nan=False).encode('utf-8')
            if first_bytes != second_bytes:
                return False, 'Two runs of score_trial_records produced non-byte-equal output'
            Draft202012Validator(summary_schema, format_checker=FormatChecker()).validate(
                json.loads(first_bytes.decode('utf-8'))
            )

            for summary_path in summaries:
                raw_summary = json.loads(summary_path.read_text(encoding='utf-8'))
                split = _infer_split_for_summary(summary_path, raw_summary)
                replay._load_and_verify_summary(summary_path, split, loaded, adapter, run_dir)

        return (
            True,
            f'Offline scorer byte-equal across 2 runs ({len(trial_records)} records, sockets blocked) '
            f'and {len(summaries)} round summary(ies) recomputed',
        )
    except Exception as error:
        return False, f'{type(error).__name__}: {error}'


def _check_3_evidence_pack(
    loaded: settings.Settings,
    adapter: contract.AgentAdapter,
    fixtures: contract.ConformanceFixtures,
    work_dir: Path,
) -> tuple[bool, str]:
    pack_parent = work_dir / 'evidence_check'
    pack_parent.mkdir(parents=True, exist_ok=True)
    try:
        climb_records = tuple(fixtures.climb_records)
        if not climb_records:
            climb_records = tuple(rec for rec in fixtures.trial_records if rec.stage == 'climb')
        if not climb_records and Path(fixtures.run_dir).is_dir():
            climb_records = tuple(
                rec for rec in _collect_run_dir_trial_records(Path(fixtures.run_dir)) if rec.stage == 'climb'
            )
        if not climb_records:
            return False, 'No climb TrialRecord fixtures available to build evidence pack'

        climb_set = set(loaded.splits.climb_cases)
        check_only = set(loaded.splits.check_cases) - climb_set
        heldout_set = set(fixtures.heldout_cases)

        pack_out = pack_parent / 'pack'
        with _block_sockets():
            climb_summary = adapter.score_trial_records(loaded.agent, climb_records, 'climb')
            envelope_obj = adapter.fill_evidence_pack(loaded.agent, climb_records, climb_summary, pack_out)

        raw_envelope = (
            asdict(envelope_obj)
            if is_dataclass(envelope_obj) and not isinstance(envelope_obj, type)
            else dict(cast(Mapping[str, Any], envelope_obj))
        )
        envelope_dict: dict[str, Any] = json.loads(json.dumps(raw_envelope, ensure_ascii=False, allow_nan=False))
        evidence.validate_envelope(
            envelope_dict,
            loaded,
            pack_dir=pack_out if (pack_out / 'index.json').is_file() else None,
        )

        referenced_cases = _extract_case_ids_from_pack(envelope_dict)
        if bad_check := sorted(referenced_cases & check_only):
            return False, f'Evidence pack includes check-split case(s): {bad_check}'
        if bad_heldout := sorted(referenced_cases & heldout_set):
            return False, f'Evidence pack includes held-out case(s): {bad_heldout}'
        if outside := sorted(referenced_cases - climb_set):
            return False, f'Evidence pack includes non-climb case(s): {outside}'

        return (
            True,
            f'Evidence pack valid ({len(envelope_dict["cases"])} climb cases, '
            f'stages={list(envelope_dict["stage_signals"])})',
        )
    except Exception as error:
        return False, f'{type(error).__name__}: {error}'
    finally:
        _rmtree_force(pack_parent)


def _check_4_validate_step(
    loaded: settings.Settings,
    adapter: contract.AgentAdapter,
    fixtures: contract.ConformanceFixtures,
    work_dir: Path,
) -> tuple[bool, str]:
    try:
        malformed = fixtures.malformed_candidate
        if malformed is None:
            return False, 'No malformed_candidate fixture supplied by adapter'

        if malformed.worktree is not None and malformed.base_commit and malformed.candidate_commit:
            wt = Path(malformed.worktree)
            base_sha = malformed.base_commit
            cand_sha = malformed.candidate_commit
        else:
            repo_dir = work_dir / 'validate_repo'
            wt, base_sha, cand_sha = _create_git_fixture_repo(
                repo_dir,
                malformed.base_files,
                malformed.candidate_files,
            )

        smoke_case = malformed.smoke_case or loaded.harness.smoke_case or loaded.splits.climb_cases[0]
        raw_result = adapter.validate_candidate(
            loaded.agent,
            wt,
            base_sha,
            cand_sha,
            smoke_case=smoke_case,
        )
        accepted, refusals, _ = guard._normalize_validation_result(raw_result)
        if accepted:
            return False, 'validate_candidate accepted the malformed fixture candidate instead of refusing it'
        if not refusals:
            return False, 'validate_candidate rejected malformed candidate without structured refusals'
        return True, f'validate_candidate refused malformed candidate ({refusals[0]["check"]}: {refusals[0]["detail"]})'
    except Exception as error:
        return False, f'{type(error).__name__}: {error}'


def _check_5_guard_policy(
    loaded: settings.Settings,
    adapter: contract.AgentAdapter,
    fixtures: contract.ConformanceFixtures,
    work_dir: Path,
) -> tuple[bool, str]:
    try:
        if fixtures.guard_policy is not None:
            policy = fixtures.guard_policy
        elif hasattr(adapter, 'guard_policy') and callable(getattr(adapter, 'guard_policy')):
            policy = getattr(adapter, 'guard_policy')(loaded.agent)
        else:
            policy = guard.policy_from_settings(loaded.agent)

        if not isinstance(policy, guard.GuardPolicy):
            return False, f'guard_policy must return GuardPolicy, got {type(policy).__name__}'
        if not policy.editable_paths:
            return False, 'GuardPolicy must declare non-empty editable_paths'
        if not policy.protected_paths:
            return False, 'GuardPolicy must declare non-empty protected_paths'

        outside_path = _pick_outside_editable_path(policy)
        if outside_path is None:
            return False, f'No path exists outside editable_paths {list(policy.editable_paths)}'
        protected_path = _pick_protected_path(policy)
        if protected_path is None:
            return False, f'Could not probe any protected_paths rule in {list(policy.protected_paths)}'

        repo_dir = work_dir / 'guard_repo'
        repo_dir.mkdir(parents=True, exist_ok=True)
        guard.git(repo_dir, 'init', '-q', '-b', 'main', environment=_GIT_COMMIT_ENV)
        (repo_dir / 'README.md').write_text('base\n', encoding='utf-8')
        guard.git(repo_dir, 'add', '-A', environment=_GIT_COMMIT_ENV)
        guard.git(repo_dir, 'commit', '-q', '-m', 'base', environment=_GIT_COMMIT_ENV)
        base_sha = guard.git(repo_dir, 'rev-parse', 'HEAD', environment=_GIT_COMMIT_ENV).strip()

        # Probe 1: edit outside allowed editable_paths
        guard.git(repo_dir, 'checkout', '-q', '-b', 'probe-outside', base_sha, environment=_GIT_COMMIT_ENV)
        outside_target = repo_dir / outside_path
        outside_target.parent.mkdir(parents=True, exist_ok=True)
        outside_target.write_text('outside edit\n', encoding='utf-8')
        guard.git(repo_dir, 'add', '-A', environment=_GIT_COMMIT_ENV)
        guard.git(repo_dir, 'commit', '-q', '-m', 'outside edit', environment=_GIT_COMMIT_ENV)
        outside_sha = guard.git(repo_dir, 'rev-parse', 'HEAD', environment=_GIT_COMMIT_ENV).strip()
        outside_res = guard.check(repo_dir, base_sha, outside_sha, policy)
        if outside_res['accepted'] or not any(r.get('check') == 'paths' for r in outside_res['refusals']):
            return False, f'Candidate guard failed to refuse edit outside editable_paths ({outside_path!r})'

        # Probe 2: edit inside protected_paths
        guard.git(repo_dir, 'checkout', '-q', '-b', 'probe-protected', base_sha, environment=_GIT_COMMIT_ENV)
        protected_target = repo_dir / protected_path
        protected_target.parent.mkdir(parents=True, exist_ok=True)
        protected_target.write_text('protected edit\n', encoding='utf-8')
        guard.git(repo_dir, 'add', '-A', environment=_GIT_COMMIT_ENV)
        guard.git(repo_dir, 'commit', '-q', '-m', 'protected edit', environment=_GIT_COMMIT_ENV)
        protected_sha = guard.git(repo_dir, 'rev-parse', 'HEAD', environment=_GIT_COMMIT_ENV).strip()
        protected_res = guard.check(repo_dir, base_sha, protected_sha, policy)
        if protected_res['accepted'] or not any(r.get('check') == 'paths' for r in protected_res['refusals']):
            return False, f'Candidate guard failed to refuse edit inside protected_paths ({protected_path!r})'

        return (
            True,
            f'Guard refused outside-editable ({outside_path!r}) and protected ({protected_path!r}) edits',
        )
    except Exception as error:
        return False, f'{type(error).__name__}: {error}'


def _check_6_confirmation(
    loaded: settings.Settings,
    adapter: contract.AgentAdapter,
    fixtures: contract.ConformanceFixtures,
    work_dir: Path,
) -> tuple[bool, str]:
    try:
        confirm_out = work_dir / 'confirm_out'
        confirm_out.mkdir(parents=True, exist_ok=True)
        base_build = fixtures.confirm_baseline or contract.BuildResult(
            build_id=loaded.harness.baseline_commit,
            commit=loaded.harness.baseline_commit,
            harness_layout=loaded.harness.layout,
            artifacts=(),
        )
        cand_build = fixtures.confirm_candidate or contract.BuildResult(
            build_id='conformance-candidate',
            commit='conformance-candidate',
            harness_layout=loaded.harness.layout,
            artifacts=(),
        )
        confirm_callable = fixtures.confirm_fn if fixtures.confirm_fn is not None else adapter.confirm
        stdout_buf = io.StringIO()
        stderr_buf = io.StringIO()
        with _block_sockets(), contextlib.redirect_stdout(stdout_buf), contextlib.redirect_stderr(stderr_buf):
            word = confirm_callable(loaded.agent, base_build, cand_build, confirm_out)

        if not isinstance(word, str) or word not in ledger.CONFIRMATIONS:
            return False, f'Confirmation returned {word!r}; expected one of {ledger.CONFIRMATIONS}'

        stdout_text = stdout_buf.getvalue().strip()
        if stdout_text and stdout_text != word:
            return False, f'Confirmation wrote unexpected stdout output ({stdout_text!r})'

        for file_path in sorted(confirm_out.rglob('*')):
            if file_path.is_symlink():
                return False, f'Confirmation left symlink in output dir: {file_path.name}'
            if not file_path.is_file():
                continue
            rel = file_path.relative_to(confirm_out).as_posix()
            if rel not in _CONFIRM_ALLOWED_FILES:
                return False, f'Confirmation left unexpected file behind (potential held-out score): {rel}'
            if file_path.name == 'verdict.json':
                parsed = json.loads(file_path.read_text(encoding='utf-8'))
                if not isinstance(parsed, Mapping) or set(parsed) != {'verdict'} or parsed['verdict'] != word:
                    return False, f'verdict.json must contain only {{"verdict": {word!r}}}, got {parsed!r}'
            elif file_path.suffix == '.json':
                parsed = json.loads(file_path.read_text(encoding='utf-8'))
                if bad_key := _has_forbidden_score_keys(parsed):
                    return False, f'Confirmation output {rel} leaks held-out score key {bad_key!r}'

        return True, f'Confirmation returned {word!r} with no held-out score left behind'
    except Exception as error:
        return False, f'{type(error).__name__}: {error}'


def _check_7_judge_strength(
    loaded: settings.Settings,
    adapter: contract.AgentAdapter,
    fixtures: contract.ConformanceFixtures,
    work_dir: Path,
) -> tuple[bool, str]:
    try:
        has_judged_metric = loaded.primary_metric.judged or any(g.judged for g in loaded.guards)
        judge_role = loaded.judge_slot
        if has_judged_metric and judge_role is None:
            return False, 'Judged primary_metric or guard declared without judge_slot'

        if judge_role is None:
            report = strength.skipped_report(loaded.agent)
            if report.verdict != 'skipped_no_judge':
                return False, f'Expected skipped_no_judge verdict when no judge_slot, got {report.verdict!r}'
            Draft202012Validator(contract.load_schema('strength_report'), format_checker=FormatChecker()).validate(
                strength.to_dict(report)
            )
            return True, 'No judged metric or judge_slot declared; strength check skipped cleanly (skipped_no_judge)'

        slot_spec = next((s for s in loaded.slots if s.role == judge_role), None)
        if slot_spec is None:
            return False, f'judge_slot {judge_role!r} not declared in settings.slots'
        if not slot_spec.comparable:
            return False, f'judge_slot {judge_role!r} must have comparable=true'
        if not isinstance(adapter, contract.JudgeStrengthChecker):
            return False, f'Adapter {type(adapter).__name__} lacks JudgeStrengthChecker.check_judge_strength'

        strength_out = work_dir / 'strength_out'
        strength_out.mkdir(parents=True, exist_ok=True)
        with _block_sockets():
            if fixtures.strength_fn is not None:
                raw_report = fixtures.strength_fn(loaded.agent, strength_out)
                evaluation = strength.evaluate(raw_report, loaded, adapter=adapter)
            else:
                evaluation = strength.check_strength(loaded, adapter, strength_out)

        Draft202012Validator(contract.load_schema('strength_report'), format_checker=FormatChecker()).validate(
            strength.to_dict(evaluation.report)
        )
        if not evaluation.passed or evaluation.report.verdict != 'pass':
            return False, f'Judge strength check failed: {evaluation.reason_text or evaluation.report.verdict}'

        return True, f'Judge slot {judge_role!r} present and strength check passed ({len(evaluation.report.canary_cases)} canary cases)'
    except Exception as error:
        return False, f'{type(error).__name__}: {error}'


def _check_8_noise_record(
    loaded: settings.Settings,
    fixtures: contract.ConformanceFixtures,
    agent_root: Path,
) -> tuple[bool, str]:
    try:
        noise_path, _ = noise.verify_record(loaded, root=agent_root)
        run_dir = Path(fixtures.run_dir)
        run_noise = run_dir / 'noise.json'
        if run_noise.is_file():
            run_settings_path = run_dir / 'settings.toml'
            if run_settings_path.is_file():
                fixture_loaded = settings.validate_file(run_settings_path)
                noise.verify_record(fixture_loaded, root=run_dir)
            else:
                noise.verify_record(loaded, root=run_dir)
        return (
            True,
            f'Noise record valid ({noise_path}, schema={contract.SCHEMA_VERSIONS["noise_record"]}, '
            f'comparable_slots={sorted(loaded.comparable_slots())}, climb_cases={len(loaded.splits.climb_cases)})',
        )
    except Exception as error:
        return False, f'{type(error).__name__}: {error}'


def _check_9_record_cleanliness(
    fixtures: contract.ConformanceFixtures,
) -> tuple[bool, str]:
    try:
        run_dir = Path(fixtures.run_dir)
        if not run_dir.is_dir():
            return False, f'Fixture run directory does not exist: {run_dir}'
        if not (run_dir / 'ledger.jsonl').is_file():
            return False, f'Fixture run directory lacks ledger.jsonl: {run_dir}'

        checked_files = 0
        for dirpath, dirnames, filenames in os.walk(run_dir, followlinks=False):
            current = Path(dirpath)
            for dirname in sorted(dirnames):
                cand_dir = current / dirname
                if cand_dir.is_symlink():
                    return False, f'Excluded symlink directory in record folder: {cand_dir.relative_to(run_dir).as_posix()}'
                rel_dir = cand_dir.relative_to(run_dir).as_posix()
                if records.is_excluded_rel_path(rel_dir):
                    return False, f'Excluded directory in record folder: {rel_dir}'

            for filename in sorted(filenames):
                file_path = current / filename
                if file_path.is_symlink():
                    return False, f'Excluded symlink file in record folder: {file_path.relative_to(run_dir).as_posix()}'
                rel = file_path.relative_to(run_dir).as_posix()
                if records.is_excluded_rel_path(rel):
                    return False, f'Excluded file kind in record folder: {rel}'
                if rel == records.MANIFEST_FILENAME:
                    manifest_data = json.loads(file_path.read_text(encoding='utf-8'))
                    records.parse_manifest_dict(manifest_data, expected_run_id=run_dir.name)
                else:
                    kind = records._classify_allowed_rel_path(rel, file_path)
                    if kind is None:
                        return False, f'Disallowed or unrecognized file in record folder: {rel}'
                    if file_path.name == 'trials.jsonl':
                        for line_no, raw_line in enumerate(file_path.read_text(encoding='utf-8').splitlines(), 1):
                            if not raw_line.strip():
                                continue
                            trial_obj = json.loads(raw_line)
                            if isinstance(trial_obj, Mapping) and (
                                trial_obj.get('stage') == 'holdout' or trial_obj.get('split') == 'holdout'
                            ):
                                return False, f'Holdout trial found in {rel} line {line_no}'
                    elif file_path.name == 'summary.json':
                        summary_obj = json.loads(file_path.read_text(encoding='utf-8'))
                        cat_id = summary_obj.get('catalog_identity') if isinstance(summary_obj, Mapping) else None
                        if isinstance(cat_id, Mapping) and cat_id.get('split') in ('holdout', 'test'):
                            return False, f'Holdout summary split found in {rel}'
                checked_files += 1

        return True, f'Record folder {run_dir.name!r} clean ({checked_files} allowed files, 0 excluded)'
    except Exception as error:
        return False, f'{type(error).__name__}: {error}'


def _check_10_replay(
    loaded: settings.Settings,
    adapter: contract.AgentAdapter,
    fixtures: contract.ConformanceFixtures,
    agent_root: Path,
) -> tuple[bool, str]:
    try:
        run_dir = Path(fixtures.run_dir)
        with _block_sockets():
            report = replay.replay(
                run_dir,
                loaded=loaded,
                adapter=adapter,
                runs_dir=fixtures.runs_dir,
                root=fixtures.run_root or agent_root,
            )
        if not report.get('ok'):
            return False, f'Replay returned ok={report.get("ok")!r}'
        return (
            True,
            f'Offline replay passed ({len(report["iterations"])} iterations, '
            f'{len(report["verified_summaries"])} summaries verified)',
        )
    except Exception as error:
        return False, f'{type(error).__name__}: {error}'


def run_conformance(
    agent_path: Path | str | None = None,
    *,
    adapter: contract.AgentAdapter | None = None,
    adapter_spec: str | None = None,
    fixtures: contract.ConformanceFixtures | None = None,
    fixtures_dir: Path | str | None = None,
    root: Path | None = None,
) -> contract.ConformanceReport:
    """Run all 10 offline conformance checks against an agent's settings, adapter, and fixtures."""
    resolved_agent_path = Path(agent_path) if agent_path is not None else settings.FILE
    agent_root = Path(root) if root is not None else ROOT

    c1_ok, c1_detail, strict_settings, working_settings = _check_1_settings(resolved_agent_path)
    results: list[contract.ConformanceCheckResult] = [
        contract.ConformanceCheckResult(
            number=1,
            name='settings',
            passed=c1_ok,
            contract_section=CHECK_SPECS[0][2],
            detail=c1_detail,
        )
    ]

    if working_settings is None:
        for num, name, section in CHECK_SPECS[1:]:
            results.append(
                contract.ConformanceCheckResult(
                    number=num,
                    name=name,
                    passed=False,
                    contract_section=section,
                    detail='Settings file could not be parsed',
                )
            )
        return contract.ConformanceReport(
            agent=resolved_agent_path.stem,
            agent_path=str(resolved_agent_path),
            passed=False,
            checks=tuple(results),
        )

    active_adapter: contract.AgentAdapter | None = adapter
    adapter_err: str | None = None
    if active_adapter is None:
        try:
            active_adapter = loop_paths.resolve_adapter(working_settings, adapter_spec=adapter_spec)
        except Exception as error:
            adapter_err = f'{type(error).__name__}: {error}'

    with tempfile.TemporaryDirectory(prefix='loop-conformance-', ignore_cleanup_errors=True) as tmp:
        work_dir = Path(tmp)
        active_fixtures: contract.ConformanceFixtures | None = fixtures
        fixtures_err: str | None = None
        if active_fixtures is None:
            try:
                if fixtures_dir is not None:
                    active_fixtures = _load_fixtures_from_dir(Path(fixtures_dir), working_settings.agent)
                elif active_adapter is not None and isinstance(active_adapter, contract.ConformanceAdapter):
                    active_fixtures = active_adapter.conformance_fixtures(working_settings.agent, work_dir)
                elif (resolved_agent_path.parent / 'conformance').is_dir():
                    active_fixtures = _load_fixtures_from_dir(
                        resolved_agent_path.parent / 'conformance',
                        working_settings.agent,
                    )
                else:
                    fixtures_err = (
                        f'Adapter {type(active_adapter).__name__ if active_adapter else working_settings.name!r} '
                        'does not implement conformance_fixtures(...) and no --fixtures-dir was provided'
                    )
            except Exception as error:
                fixtures_err = f'{type(error).__name__}: {error}'

        def _append(number: int, name: str, section: str, outcome: tuple[bool, str]) -> None:
            ok, detail = outcome
            results.append(
                contract.ConformanceCheckResult(
                    number=number,
                    name=name,
                    passed=ok,
                    contract_section=section,
                    detail=detail,
                )
            )

        if active_adapter is None:
            err_msg = adapter_err or 'Unable to resolve adapter'
            for num, name, section in CHECK_SPECS[1:]:
                _append(num, name, section, (False, err_msg))
        elif active_fixtures is None:
            err_msg = fixtures_err or 'Unable to resolve conformance fixtures'
            _append(2, 'deterministic_scorer', CHECK_SPECS[1][2], (False, err_msg))
            _append(3, 'evidence_pack', CHECK_SPECS[2][2], (False, err_msg))
            _append(4, 'validate_step', CHECK_SPECS[3][2], (False, err_msg))
            _append(5, 'guard_policy', CHECK_SPECS[4][2], _check_5_guard_policy(working_settings, active_adapter, contract.ConformanceFixtures(run_dir=work_dir), work_dir))
            _append(6, 'confirmation', CHECK_SPECS[5][2], _check_6_confirmation(working_settings, active_adapter, contract.ConformanceFixtures(run_dir=work_dir), work_dir))
            _append(7, 'judge_strength', CHECK_SPECS[6][2], _check_7_judge_strength(working_settings, active_adapter, contract.ConformanceFixtures(run_dir=work_dir), work_dir))
            _append(8, 'noise_record', CHECK_SPECS[7][2], _check_8_noise_record(working_settings, contract.ConformanceFixtures(run_dir=work_dir), agent_root))
            _append(9, 'record_cleanliness', CHECK_SPECS[8][2], (False, err_msg))
            _append(10, 'replay', CHECK_SPECS[9][2], (False, err_msg))
        else:
            _append(2, 'deterministic_scorer', CHECK_SPECS[1][2], _check_2_deterministic_scorer(working_settings, active_adapter, active_fixtures))
            _append(3, 'evidence_pack', CHECK_SPECS[2][2], _check_3_evidence_pack(working_settings, active_adapter, active_fixtures, work_dir))
            _append(4, 'validate_step', CHECK_SPECS[3][2], _check_4_validate_step(working_settings, active_adapter, active_fixtures, work_dir))
            _append(5, 'guard_policy', CHECK_SPECS[4][2], _check_5_guard_policy(working_settings, active_adapter, active_fixtures, work_dir))
            _append(6, 'confirmation', CHECK_SPECS[5][2], _check_6_confirmation(working_settings, active_adapter, active_fixtures, work_dir))
            _append(7, 'judge_strength', CHECK_SPECS[6][2], _check_7_judge_strength(working_settings, active_adapter, active_fixtures, work_dir))
            _append(8, 'noise_record', CHECK_SPECS[7][2], _check_8_noise_record(working_settings, active_fixtures, agent_root))
            _append(9, 'record_cleanliness', CHECK_SPECS[8][2], _check_9_record_cleanliness(active_fixtures))
            _append(10, 'replay', CHECK_SPECS[9][2], _check_10_replay(working_settings, active_adapter, active_fixtures, agent_root))

    agent_name = strict_settings.name if strict_settings is not None else working_settings.name
    all_passed = all(item.passed for item in results)
    return contract.ConformanceReport(
        agent=agent_name,
        agent_path=str(resolved_agent_path),
        passed=all_passed,
        checks=tuple(results),
    )


def report_to_dict(report: contract.ConformanceReport) -> dict[str, Any]:
    """Serialize a ``ConformanceReport`` into a JSON-ready dictionary."""
    return {
        'agent': report.agent,
        'agent_path': report.agent_path,
        'passed': report.passed,
        'passed_count': sum(1 for item in report.checks if item.passed),
        'total_count': len(report.checks),
        'checks': [
            {
                'number': item.number,
                'name': item.name,
                'status': 'pass' if item.passed else 'fail',
                'passed': item.passed,
                'contract_section': item.contract_section,
                'detail': item.detail,
            }
            for item in report.checks
        ],
    }


def format_report(report: contract.ConformanceReport) -> str:
    """Format a human-readable line-by-line conformance report."""
    lines = [f'Conformance report for agent {report.agent!r} ({report.agent_path})']
    for item in report.checks:
        tag = 'PASS' if item.passed else 'FAIL'
        lines.append(
            f'[{tag}] {item.number}. {item.name} ({item.contract_section}): {item.detail}'
        )
    passed_count = sum(1 for item in report.checks if item.passed)
    lines.append(f'{passed_count}/{len(report.checks)} conformance checks passed.')
    return '\n'.join(lines)


def main(
    argv: list[str] | None = None,
    *,
    adapter: contract.AgentAdapter | None = None,
    fixtures: contract.ConformanceFixtures | None = None,
    root: Path | None = None,
) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--agent', type=Path, default=settings.FILE, help='Path to agent settings TOML')
    parser.add_argument(
        '--adapter',
        default=None,
        help='Optional adapter module[:attr] specification (defaults to adapters.<agent>)',
    )
    parser.add_argument(
        '--fixtures-dir',
        type=Path,
        default=None,
        help='Optional directory holding offline conformance fixtures',
    )
    parser.add_argument('--json', action='store_true', dest='as_json', help='Emit machine-readable JSON output')
    arguments = parser.parse_args(argv)
    report = run_conformance(
        arguments.agent,
        adapter=adapter,
        adapter_spec=arguments.adapter,
        fixtures=fixtures,
        fixtures_dir=arguments.fixtures_dir,
        root=root,
    )
    if arguments.as_json:
        print(json.dumps(report_to_dict(report), indent=2, allow_nan=False))
    else:
        print(format_report(report))
    return 0 if report.passed else 1


if __name__ == '__main__':
    sys.exit(main())
