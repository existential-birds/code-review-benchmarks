"""Offline deterministic replay of a loop run from its persisted records (#777).

    .venv/bin/python -m loop replay --agent <agent.toml> <run>
    .venv/bin/python -m loop.replay --agent <agent.toml> [--runs-dir DIR] <run>

Replays a run strictly offline (zero network calls, zero model calls):
1. Verifies the hash-chained ``ledger.jsonl`` and SHA-256 digests of ``MANIFEST.json``
   (when present), recorded summaries, patches, and noise records.
2. Recomputes every round summary from persisted per-trial records using the
   agent's adapter scorer and checks field-by-field parity against ``summary.json``.
3. Applies ``run-start`` settings (plus any ``resumes.jsonl`` overrides by timestamp)
   and runs ``loop.decide.decide(...)`` round by round (1..k up to ``planned``),
   including early stopping and the ``check`` stage when present.
4. Compares every iteration's replayed verdict, reasons, and gains against the ledger,
   exiting non-zero and naming the first difference on any mismatch.
"""
from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
from dataclasses import asdict
from datetime import datetime
import hashlib
import json
import math
from pathlib import Path
import sys
from typing import Any

from loop import contract, decide, ledger, noise, paths as loop_paths, rounds, settings, slots

ROOT = Path(__file__).resolve().parents[1]


class ReplayError(ValueError):
    """Raised when offline replay detects tampering, missing records, or decision mismatch."""


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _first_diff(expected: Any, actual: Any, path: str = 'summary') -> str | None:
    if type(expected) is bool or type(actual) is bool:
        if type(expected) is not type(actual) or expected != actual:
            return f'{path}: recorded {expected!r} != recomputed {actual!r}'
        return None
    if isinstance(expected, (int, float)) and isinstance(actual, (int, float)):
        exp_f, act_f = float(expected), float(actual)
        if not (math.isfinite(exp_f) and math.isfinite(act_f)):
            return f'{path}: non-finite value (recorded {expected!r}, recomputed {actual!r})'
        if not math.isclose(exp_f, act_f, rel_tol=1e-9, abs_tol=1e-12):
            return f'{path}: recorded {expected!r} != recomputed {actual!r}'
        return None
    if isinstance(expected, Mapping) and isinstance(actual, Mapping):
        missing = sorted(set(expected) - set(actual))
        extra = sorted(set(actual) - set(expected))
        if missing or extra:
            return f'{path}: key mismatch (missing={missing}, extra={extra})'
        for key in sorted(expected):
            diff = _first_diff(expected[key], actual[key], f'{path}.{key}')
            if diff is not None:
                return diff
        return None
    if isinstance(expected, (list, tuple)) and isinstance(actual, (list, tuple)):
        if len(expected) != len(actual):
            return f'{path}: length mismatch (recorded {len(expected)}, recomputed {len(actual)})'
        for index, (exp_item, act_item) in enumerate(zip(expected, actual)):
            diff = _first_diff(exp_item, act_item, f'{path}[{index}]')
            if diff is not None:
                return diff
        return None
    if expected != actual:
        return f'{path}: recorded {expected!r} != recomputed {actual!r}'
    return None


def _resolve_run_dir(
    run: str | Path,
    loaded: settings.Settings,
    *,
    runs_dir: Path | None,
    root: Path,
) -> Path:
    if runs_dir is not None:
        return ledger.run_path(run, runs_dir)
    direct = Path(run)
    if direct.is_dir() or (direct / 'ledger.jsonl').exists():
        return direct
    agent_run = loop_paths.agent_paths(root, loaded.name).run_dir(str(run))
    if agent_run.is_dir() or (agent_run / 'ledger.jsonl').exists():
        return agent_run
    raise ReplayError(f'Run directory not found for {run!r} (checked {direct} and {agent_run})')


def _verify_manifest(run_dir: Path) -> list[str]:
    manifest_path = run_dir / 'MANIFEST.json'
    if not manifest_path.is_file():
        return []
    try:
        raw = json.loads(manifest_path.read_text(encoding='utf-8'))
    except (OSError, ValueError) as error:
        raise ReplayError(f'Unreadable MANIFEST.json at {manifest_path}: {error}') from None
    if not isinstance(raw, Mapping):
        raise ReplayError(f'MANIFEST.json at {manifest_path} must be a JSON object')

    entries: list[tuple[str, str, int | None]] = []
    files_field = raw.get('files')
    if isinstance(files_field, list):
        for idx, item in enumerate(files_field):
            if not isinstance(item, Mapping) or not isinstance(item.get('path'), str) or not isinstance(
                item.get('sha256'), str
            ):
                raise ReplayError(f'MANIFEST.json files[{idx}] must hold path and sha256')
            size = item.get('size_bytes')
            entries.append((item['path'], item['sha256'], int(size) if size is not None else None))
    elif isinstance(files_field, Mapping):
        for rel_path, digest in files_field.items():
            if not isinstance(rel_path, str) or not isinstance(digest, str):
                raise ReplayError(f'MANIFEST.json files[{rel_path!r}] must map string path to sha256')
            entries.append((rel_path, digest, None))
    else:
        for rel_path, digest in raw.items():
            if not isinstance(rel_path, str):
                continue
            if isinstance(digest, Mapping) and isinstance(digest.get('sha256'), str):
                size = digest.get('size_bytes')
                entries.append((rel_path, digest['sha256'], int(size) if size is not None else None))
            elif isinstance(digest, str) and len(digest) == 64 and all(c in '0123456789abcdef' for c in digest):
                entries.append((rel_path, digest, None))

    run_root = run_dir.resolve()
    verified: list[str] = []
    for rel_path, expected_sha, expected_size in entries:
        rel = Path(rel_path)
        if rel.is_absolute():
            raise ReplayError(f'MANIFEST.json contains non-relative path {rel_path!r}')
        target = (run_dir / rel).resolve()
        try:
            target.relative_to(run_root)
        except ValueError:
            raise ReplayError(f'MANIFEST.json path escapes run directory: {rel_path!r}') from None
        if not target.is_file():
            raise ReplayError(f'MANIFEST.json file missing: {rel_path}')
        actual_sha = _sha256_file(target)
        if actual_sha != expected_sha:
            raise ReplayError(
                f'MANIFEST.json SHA-256 mismatch for {rel_path}: expected {expected_sha}, got {actual_sha}'
            )
        if expected_size is not None and target.stat().st_size != expected_size:
            raise ReplayError(
                f'MANIFEST.json size mismatch for {rel_path}: '
                f'expected {expected_size}, got {target.stat().st_size}'
            )
        verified.append(rel_path)
    return sorted(verified)


def _load_resumes(run_dir: Path) -> list[tuple[datetime, dict[str, Any]]]:
    resumes_path = run_dir / 'resumes.jsonl'
    if not resumes_path.is_file():
        return []
    parsed: list[tuple[datetime, dict[str, Any]]] = []
    for line_no, raw in enumerate(resumes_path.read_text(encoding='utf-8').splitlines(), 1):
        if not raw.strip():
            continue
        try:
            obj = json.loads(raw)
        except json.JSONDecodeError as error:
            raise ReplayError(f'{resumes_path}: line {line_no}: invalid JSON ({error})') from None
        if not isinstance(obj, Mapping):
            raise ReplayError(f'{resumes_path}: line {line_no}: expected JSON object')
        raw_time = obj.get('time')
        overrides = obj.get('overrides')
        if not isinstance(raw_time, str) or not isinstance(overrides, Mapping):
            raise ReplayError(f'{resumes_path}: line {line_no}: expected time and overrides mapping')
        settings.reject_holdout_overrides(overrides)
        parsed.append((datetime.fromisoformat(raw_time), dict(overrides)))
    return parsed


def _resolve_summary_path(
    raw_path: str | None,
    expected_sha256: str,
    run_dir: Path,
    loaded: settings.Settings,
    root: Path,
    *,
    label: str,
) -> Path:
    candidates: list[Path] = []
    if raw_path:
        p = Path(raw_path)
        if not p.is_absolute():
            candidates.append(run_dir / p)
        if p.parent.name and p.name:
            candidates.append(run_dir / 'artifacts' / p.parent.name / p.name)
            candidates.append(run_dir / p.parent.name / p.name)
        if not p.is_absolute():
            candidates.append(root / p)
        else:
            candidates.append(p)
        if p.parent.name and p.name:
            candidates.append(loop_paths.agent_paths(root, loaded.name).artifacts_dir / p.parent.name / p.name)
    else:
        candidates.extend([
            run_dir / 'artifacts' / 'baseline' / 'summary.json',
            run_dir / 'baseline' / 'summary.json',
        ])

    seen: set[Path] = set()
    existing_candidates: list[Path] = []
    for candidate in candidates:
        resolved = candidate.resolve()
        if resolved in seen:
            continue
        seen.add(resolved)
        if candidate.is_file():
            existing_candidates.append(candidate)

    if existing_candidates:
        if raw_path:
            chosen = existing_candidates[0]
            actual = _sha256_file(chosen)
            if actual != expected_sha256:
                raise ReplayError(
                    f'{label} SHA-256 mismatch at {chosen}: expected {expected_sha256}, got {actual}'
                )
            return chosen
        for candidate in existing_candidates:
            if _sha256_file(candidate) == expected_sha256:
                return candidate

    for candidate in sorted(run_dir.rglob('summary.json')):
        if _sha256_file(candidate) == expected_sha256:
            return candidate
    artifacts_dir = loop_paths.agent_paths(root, loaded.name).artifacts_dir
    if artifacts_dir.is_dir():
        for candidate in sorted(artifacts_dir.glob('*/summary.json')):
            if _sha256_file(candidate) == expected_sha256:
                return candidate
    if existing_candidates:
        chosen = existing_candidates[0]
        actual = _sha256_file(chosen)
        raise ReplayError(
            f'{label} SHA-256 mismatch at {chosen}: expected {expected_sha256}, got {actual}'
        )

    raise ReplayError(
        f'Missing {label} summary file (path={raw_path!r}, expected sha256 {expected_sha256})'
    )


def _load_and_verify_summary(
    summary_path: Path,
    split: contract.SplitName,
    active_settings: settings.Settings,
    adapter: contract.AgentAdapter,
    run_dir: Path,
) -> tuple[dict[str, Any], list[contract.TrialRecord]]:
    try:
        summary_data = json.loads(summary_path.read_text(encoding='utf-8'))
    except (OSError, ValueError) as error:
        raise ReplayError(f'Unreadable summary {summary_path}: {error}') from None
    if not isinstance(summary_data, dict):
        raise ReplayError(f'Summary {summary_path} must be a JSON object')

    loaded_records: list[contract.TrialRecord] = []
    if summary_data.get('schema_version') == contract.SCHEMA_VERSIONS['round_summary']:
        loaded_records = rounds.load_all_records(summary_path.parent)
        if not loaded_records:
            raise ReplayError(f'No persisted TrialRecord files under {summary_path.parent}')
        loaded_refs = {
            rounds.trial_record_ref(rec.round_number, rec.case_id)
            for rec in loaded_records
        }
        for round_entry in summary_data.get('rounds') or ():
            for ref in round_entry.get('trial_record_refs') or ():
                if ref not in loaded_refs:
                    raise ReplayError(f'Summary {summary_path} references missing trial record {ref}')
        recomputed_obj = adapter.score_trial_records(active_settings.agent, loaded_records, split)
        has_refs = any(bool(r.get('trial_record_refs')) for r in summary_data.get('rounds') or ())
        if has_refs:
            recomputed_obj = rounds._with_trial_refs(recomputed_obj, loaded_records)
        recomputed = asdict(recomputed_obj)
    else:
        rescore_hook = getattr(adapter, 'rescore_summary', None)
        if not callable(rescore_hook):
            raise ReplayError(
                f'Adapter {type(adapter).__name__} cannot rescore summary {summary_path} '
                '(missing rescore_summary hook)'
            )
        recomputed = dict(
            rescore_hook(
                active_settings.agent,
                summary_path,
                summary_data,
                split,
                run_dir=run_dir,
            )
        )

    diff = _first_diff(summary_data, recomputed, path=str(summary_path.name))
    if diff is not None:
        raise ReplayError(f'Recomputed summary disagrees with {summary_path}: {diff}')
    return summary_data, loaded_records


def _verify_noise_hash(
    start_body: Mapping[str, Any],
    run_dir: Path,
    loaded: settings.Settings,
    root: Path,
) -> Path | None:
    expected = start_body.get('noise_record_sha256')
    if not expected:
        return None
    local_noise = run_dir / 'noise.json'
    target = local_noise if local_noise.is_file() else noise.find_record_path(loaded, root=root)
    if target is None or not target.is_file():
        raise ReplayError(f'Missing noise record referenced by run-start noise_record_sha256 {expected}')
    actual = _sha256_file(target)
    if actual != expected:
        raise ReplayError(f'Noise record SHA-256 mismatch at {target}: expected {expected}, got {actual}')
    return target


def _make_replay_scorer(
    adapter: contract.AgentAdapter,
    iter_settings: settings.Settings,
    stage: contract.SplitName,
    base_summary: Mapping[str, Any],
    base_records: Sequence[contract.TrialRecord],
    cand_records: Sequence[contract.TrialRecord],
) -> decide.Scorer | None:
    if decide._load_adapter_metrics(iter_settings.name) is not None:
        return None

    def _score_subset(summary_map: Mapping[str, Any], cases: Sequence[str]) -> list[dict[str, float | None]]:
        if len(cases) == len(summary_map.get('cases', {})) and set(cases) == set(summary_map.get('cases', {})):
            rounds_list = summary_map.get('rounds', ())
            if rounds_list and all(isinstance(r.get('metrics'), Mapping) for r in rounds_list):
                return [
                    {str(k): None if v is None else float(v) for k, v in r['metrics'].items()}
                    for r in rounds_list
                ]
        is_base = (
            summary_map.get('build_id') == base_summary.get('build_id')
            and len(summary_map.get('rounds', ())) == len(base_summary.get('rounds', ()))
        )
        source_records = base_records if is_base else cand_records
        wanted = set(cases)
        max_round = len(summary_map.get('rounds', ()))
        filtered = [
            rec for rec in source_records
            if rec.case_id in wanted and rec.round_number <= max_round
        ]
        if not filtered:
            raise ReplayError(f'No trial records found to rescore matched subset on stage {stage}')
        rescored = adapter.score_trial_records(iter_settings.agent, filtered, stage)
        return [
            {str(k): None if v is None else float(v) for k, v in r.metrics.items()}
            for r in rescored.rounds
        ]

    return _score_subset


def _effective_settings_for_time(
    start_settings: Mapping[str, Any],
    resumes: Sequence[tuple[datetime, dict[str, Any]]],
    entry_time: str,
) -> dict[str, Any]:
    combined = dict(start_settings)
    if resumes:
        at = datetime.fromisoformat(entry_time)
        latest_overrides: dict[str, Any] | None = None
        for resume_at, overrides in resumes:
            if resume_at <= at:
                latest_overrides = overrides
        if latest_overrides:
            combined.update(latest_overrides)
    return combined


def replay(
    run: str | Path,
    *,
    loaded: settings.Settings,
    adapter: contract.AgentAdapter | None = None,
    adapter_spec: str | None = None,
    runs_dir: Path | None = None,
    root: Path = ROOT,
) -> dict[str, Any]:
    """Replay a recorded loop run offline, verifying integrity, summaries, and decisions."""
    run_dir = _resolve_run_dir(run, loaded, runs_dir=runs_dir, root=root)
    ledger_path = run_dir / 'ledger.jsonl'
    if not ledger_path.is_file():
        raise ReplayError(f'Missing ledger at {ledger_path}')

    entries, _ = ledger.verify(run_dir)
    schema_version = entries[0].get('schema_version')
    is_v1 = schema_version == ledger.LEGACY_SCHEMA_VERSION
    if not is_v1 and entries[0].get('agent') != loaded.name:
        raise ReplayError(
            f'Ledger {ledger_path} belongs to agent {entries[0].get("agent")!r}, not {loaded.name!r}'
        )

    manifest_files = _verify_manifest(run_dir)
    active_adapter = adapter or loop_paths.resolve_adapter(loaded, adapter_spec=adapter_spec)

    start_entry = next((entry for entry in entries if entry['kind'] == 'run-start'), None)
    if start_entry is None:
        raise ReplayError(f'Ledger {ledger_path} has no run-start entry')
    start_body = ledger._body(start_entry)

    recorded_slots = start_body.get('comparable_slots') if 'comparable_slots' in start_body else start_body.get('slots')
    if recorded_slots is not None:
        slots.check_comparable(
            recorded_slots,
            loaded.comparable_slots(),
            'Run-start',
            judge_role=loaded.judge_slot,
        )

    noise_path = _verify_noise_hash(start_body, run_dir, loaded, root)
    noise_override = {'noise_record_path': str(noise_path.resolve())} if noise_path is not None and noise_path.is_file() else {}
    start_settings_raw = dict(start_body.get('settings') or {})
    resumes = _load_resumes(run_dir)

    start_settings = settings.apply_recorded(
        loaded,
        {**start_settings_raw, **noise_override},
        drop_legacy_v1=is_v1,
    )
    baseline_summary_sha = str(start_body['baseline_summary_sha256'])
    baseline_summary_raw: str | None = None
    for entry in entries:
        if entry['kind'] == 'iteration':
            climb_scores = (ledger._body(entry).get('scores') or {}).get('climb') or {}
            if isinstance(climb_scores, Mapping) and isinstance(climb_scores.get('baseline_summary'), str):
                baseline_summary_raw = climb_scores['baseline_summary']
                break
    baseline_summary_path = _resolve_summary_path(
        baseline_summary_raw,
        baseline_summary_sha,
        run_dir,
        start_settings,
        root,
        label='baseline climb summary',
    )

    summary_cache: dict[tuple[Path, contract.SplitName], tuple[dict[str, Any], list[contract.TrialRecord]]] = {}

    def get_summary(
        path: Path,
        split: contract.SplitName,
        active_settings: settings.Settings,
    ) -> tuple[dict[str, Any], list[contract.TrialRecord]]:
        key = (path.resolve(), split)
        if key not in summary_cache:
            summary_cache[key] = _load_and_verify_summary(path, split, active_settings, active_adapter, run_dir)
        return summary_cache[key]

    baseline_climb_summary, _ = get_summary(baseline_summary_path, 'climb', start_settings)
    if 'climb_set_size' in start_settings_raw and len(baseline_climb_summary['cases']) != int(
        start_settings_raw['climb_set_size']
    ):
        raise ReplayError(
            f'run-start climb_set_size={start_settings_raw["climb_set_size"]} does not match '
            f'baseline summary case count {len(baseline_climb_summary["cases"])}'
        )

    primary_label = getattr(active_adapter, 'primary_metric_label', None)
    verified_summaries: list[str] = [str(baseline_summary_path)]
    verified_patches: list[str] = []
    replayed_iterations: list[dict[str, Any]] = []

    for entry in entries:
        if entry['kind'] != 'iteration':
            continue
        body = ledger._body(entry)
        n = int(body['iteration'])
        verdict_obj = body['verdict']

        if body.get('candidate') is not None:
            patch_path = run_dir / 'patches' / f'{n}.patch'
            if not patch_path.is_file():
                raise ReplayError(f'Missing patch file for iteration {n}: {patch_path}')
            verified_patches.append(str(patch_path))

        active_flat = _effective_settings_for_time(start_settings_raw, resumes, str(entry['time']))
        iter_settings = settings.apply_recorded(
            loaded,
            {**active_flat, **noise_override},
            drop_legacy_v1=is_v1,
        )

        scores = body.get('scores')
        if not scores:
            if verdict_obj['verdict'] != 'invalid':
                raise ReplayError(
                    f'Iteration {n} recorded verdict {verdict_obj["verdict"]!r} without scores'
                )
            replayed_iterations.append(
                {
                    'iteration': n,
                    'verdict': 'invalid',
                    'reasons': list(verdict_obj['reasons']),
                    'pre_scoring': True,
                    'stages': {},
                }
            )
            continue

        stage_reports: dict[str, Any] = {}
        stage_results: dict[str, dict[str, Any]] = {}
        for stage in ('climb', 'check'):
            if stage not in scores:
                continue
            stage_recorded = scores[stage]
            base_raw = stage_recorded.get('baseline_summary')
            base_sha = stage_recorded.get('baseline_summary_sha256')
            if base_sha is None:
                if stage == 'climb':
                    base_sha = baseline_summary_sha
                else:
                    raise ReplayError(f'Iteration {n} {stage} is missing baseline_summary_sha256')
            if stage == 'climb' and base_sha != baseline_summary_sha:
                raise ReplayError(
                    f'Iteration {n} climb baseline_summary_sha256 {base_sha} differs from '
                    f'run-start baseline_summary_sha256 {baseline_summary_sha}'
                )
            base_path = _resolve_summary_path(
                base_raw,
                str(base_sha),
                run_dir,
                iter_settings,
                root,
                label=f'iteration {n} {stage} baseline summary',
            )
            cand_raw = stage_recorded.get('summary')
            cand_sha = stage_recorded.get('summary_sha256')
            if not cand_sha:
                raise ReplayError(f'Iteration {n} {stage} is missing summary_sha256')
            cand_path = _resolve_summary_path(
                cand_raw,
                str(cand_sha),
                run_dir,
                iter_settings,
                root,
                label=f'iteration {n} {stage} candidate summary',
            )
            if str(base_path) not in verified_summaries:
                verified_summaries.append(str(base_path))
            if str(cand_path) not in verified_summaries:
                verified_summaries.append(str(cand_path))

            base_summary, base_records = get_summary(base_path, stage, iter_settings)
            cand_summary, cand_records = get_summary(cand_path, stage, iter_settings)

            size_key = 'climb_set_size' if stage == 'climb' else 'check_set_size'
            if size_key in active_flat and len(base_summary['cases']) != int(active_flat[size_key]):
                raise ReplayError(
                    f'Iteration {n} {size_key}={active_flat[size_key]} does not match '
                    f'{stage} baseline summary case count {len(base_summary["cases"])}'
                )

            scorer = _make_replay_scorer(
                active_adapter,
                iter_settings,
                stage,
                base_summary,
                base_records,
                cand_records,
            )
            cand_rounds_count = len(cand_summary['rounds'])
            if cand_rounds_count < 1:
                raise ReplayError(f'Iteration {n} {stage} candidate summary has no rounds')

            round_steps: list[dict[str, Any]] = []
            final_stage_res: dict[str, Any] | None = None
            for done in range(1, cand_rounds_count + 1):
                cand_prefix = decide._pick(cand_summary, tuple(range(done)))
                step_res = decide.decide(
                    base_summary,
                    cand_prefix,
                    stage,
                    iter_settings,
                    scorer=scorer,
                    primary_metric_label=primary_label,
                )
                round_steps.append(
                    {
                        'round': done,
                        'verdict': step_res['verdict'],
                        'reasons': list(step_res['reasons']),
                        **({'gain': dict(step_res['gain'])} if 'gain' in step_res else {}),
                    }
                )
                if done < cand_rounds_count and step_res['verdict'] != 'continue':
                    raise ReplayError(
                        f'Iteration {n} {stage} round {done} of {cand_rounds_count} produced '
                        f'{step_res["verdict"]!r} ({step_res["reasons"]}), expected "continue"'
                    )
                final_stage_res = step_res

            assert final_stage_res is not None
            if 'verdict' in stage_recorded and final_stage_res['verdict'] != stage_recorded['verdict']:
                raise ReplayError(
                    f'Iteration {n} {stage} verdict mismatch: recorded {stage_recorded["verdict"]!r}, '
                    f'replayed {final_stage_res["verdict"]!r}'
                )
            if 'reasons' in stage_recorded and list(final_stage_res['reasons']) != list(stage_recorded['reasons']):
                raise ReplayError(
                    f'Iteration {n} {stage} reasons mismatch: recorded {stage_recorded["reasons"]!r}, '
                    f'replayed {final_stage_res["reasons"]!r}'
                )
            if 'gain' in stage_recorded:
                gain_diff = _first_diff(
                    stage_recorded['gain'],
                    final_stage_res.get('gain'),
                    path=f'iteration[{n}].scores.{stage}.gain',
                )
                if gain_diff is not None:
                    raise ReplayError(gain_diff)
            if 'needed_gain' in stage_recorded:
                needed_diff = _first_diff(
                    stage_recorded['needed_gain'],
                    final_stage_res.get('needed_gain'),
                    path=f'iteration[{n}].scores.{stage}.needed_gain',
                )
                if needed_diff is not None:
                    raise ReplayError(needed_diff)
            if 'guards' in stage_recorded:
                guards_diff = _first_diff(
                    stage_recorded['guards'],
                    final_stage_res.get('guards'),
                    path=f'iteration[{n}].scores.{stage}.guards',
                )
                if guards_diff is not None:
                    raise ReplayError(guards_diff)

            stage_results[stage] = final_stage_res
            stage_reports[stage] = {
                'verdict': final_stage_res['verdict'],
                'reasons': list(final_stage_res['reasons']),
                'gain': dict(final_stage_res.get('gain') or {}),
                'needed_gain': final_stage_res.get('needed_gain'),
                'rounds_replayed': round_steps,
            }

        if 'check' in stage_results:
            if stage_results['climb']['verdict'] != 'accept':
                raise ReplayError(
                    f'Iteration {n} ran check stage despite climb verdict {stage_results["climb"]["verdict"]!r}'
                )
            last_stage_res = stage_results['check']
            allow_post_round_invalid = last_stage_res['verdict'] == 'continue'
        else:
            last_stage_res = stage_results['climb']
            allow_post_round_invalid = last_stage_res['verdict'] in ('continue', 'accept')

        if verdict_obj['verdict'] == 'invalid' and allow_post_round_invalid:
            expected_verdict = 'invalid'
            expected_reasons = list(verdict_obj['reasons'])
        else:
            verdict_map = {'accept': 'accepted-on-dev', 'reject': 'rejected', 'invalid': 'invalid'}
            if last_stage_res['verdict'] not in verdict_map:
                raise ReplayError(
                    f'Iteration {n} ended with non-terminal decision {last_stage_res["verdict"]!r}'
                )
            expected_verdict = verdict_map[last_stage_res['verdict']]
            expected_reasons = list(last_stage_res['reasons'])

        if verdict_obj['verdict'] != expected_verdict:
            raise ReplayError(
                f'Iteration {n} verdict mismatch: recorded {verdict_obj["verdict"]!r}, '
                f'replayed {expected_verdict!r}'
            )
        if list(verdict_obj['reasons']) != expected_reasons:
            raise ReplayError(
                f'Iteration {n} reasons mismatch: recorded {verdict_obj["reasons"]!r}, '
                f'replayed {expected_reasons!r}'
            )

        replayed_iterations.append(
            {
                'iteration': n,
                'verdict': expected_verdict,
                'reasons': expected_reasons,
                'gains': {stage: dict(rep['gain']) for stage, rep in stage_reports.items()},
                'stages': stage_reports,
            }
        )

    return {
        'ok': True,
        'run': run_dir.name,
        'run_dir': str(run_dir),
        'schema_version': schema_version,
        'agent': entries[0].get('agent') or loaded.name,
        'ledger_entries': len(entries),
        'resumes': len(resumes),
        'manifest_files': manifest_files,
        'noise_record': str(noise_path) if noise_path is not None else None,
        'verified_summaries': verified_summaries,
        'verified_patches': verified_patches,
        'iterations': replayed_iterations,
    }


def main(
    argv: list[str] | None = None,
    *,
    adapter: contract.AgentAdapter | None = None,
    root: Path | None = None,
) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--agent', type=Path, default=None, help='Path to agent settings TOML')
    parser.add_argument('--adapter', default=None, help='Optional adapter module[:attr] specification')
    parser.add_argument('--runs-dir', type=Path, default=None, help='Directory holding run folders')
    parser.add_argument('run', help='Run name under --runs-dir / agent runs dir, or path to run directory')
    arguments = parser.parse_args(argv)
    active_root = root or ROOT
    try:
        loaded = settings.load() if arguments.agent is None else settings.load(arguments.agent)
        report = replay(
            arguments.run,
            loaded=loaded,
            adapter=adapter,
            adapter_spec=arguments.adapter,
            runs_dir=arguments.runs_dir,
            root=active_root,
        )
    except ReplayError as error:
        print(f'Replay failed: {error}', file=sys.stderr)
        return 1
    except (OSError, LookupError, ValueError, TypeError) as error:
        print(f'Replay failed: {error}', file=sys.stderr)
        return 2
    print(json.dumps(report, indent=2, allow_nan=False))
    return 0


if __name__ == '__main__':
    sys.exit(main())
