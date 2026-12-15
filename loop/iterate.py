"""Run one iteration of the loop end to end through the ``AgentAdapter`` contract and record it in the ledger.

    .venv/bin/python -m loop iterate --run <run> [--agent <path>]
    .venv/bin/python -m loop.iterate --run <run> [--agent <path>]

The run directory, caches, worktrees, logs, evidence packs, and build artifacts live under the
agent's per-agent root (via ``loop.paths.agent_paths``). One iteration:

1. Builds a climb-only evidence pack via ``adapter.fill_evidence_pack`` if absent, then
   proposes a harness change via ``loop.propose``.
2. Runs the mandatory pre-trial check pipeline in strict order via ``loop.guard.run_pretrial``:
   ``guard`` -> ``adapter.validate_candidate`` -> ``adapter.build_candidate`` -> one-case smoke
   test via ``adapter.run_round``.
3. Scores the candidate on the climb split via ``loop.rounds.schedule_rounds``, evaluating
   ``loop.decide.decide`` after each round and enforcing per-iteration and per-run budgets.
4. If the climb split accepts, ensures the baseline's check-split rounds are scored and scores
   the candidate on the check split the same way.
5. Appends one ``loop.ledger-entry.v2`` ``iteration`` entry (saving the patch when a candidate
   commit exists) and removes the worktree unless accepted on dev.
"""
from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
from dataclasses import asdict
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import signal
import sys
import time
from typing import Any

from loop import contract, decide, guard, ledger, paths as loop_paths, propose, records, restore, rounds, settings, slots, strength

ROOT = Path(__file__).resolve().parents[1]
CLONE = Path('.cache/loop/daydream')
EVIDENCE = Path('.cache/loop/evidence')
WORKTREES, LOGS = Path('.cache/loop/worktrees'), Path('.cache/loop/logs')
STATE = 'iteration.json'


class Invalid(Exception):
    """Ends the iteration as invalid; the arguments are its reasons."""


def _sha256(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _baseline_build(
    adapter: contract.AgentAdapter,
    loaded: settings.Settings,
    base: Mapping[str, Any],
) -> contract.BuildResult:
    hook = getattr(adapter, 'baseline_build', None)
    if callable(hook):
        built = hook(loaded.agent)
        if isinstance(built, contract.BuildResult):
            if base.get('commit') and built.commit and built.commit != base['commit']:
                raise Invalid(
                    f"The adapter baseline is {built.commit}, not the run's baseline {base['commit']}, "
                    "so the baseline's check-set rounds can't be made"
                )
            return built
    return contract.BuildResult(
        build_id=str(base.get('build_id') or base['commit']),
        commit=str(base['commit']),
        harness_layout=loaded.agent.harness.layout,
        artifacts=(),
    )


def _summary_from_json(raw: Mapping[str, Any]) -> contract.RoundSummary:
    round_entries: list[contract.RoundEntry] = []
    for entry in raw.get('rounds', ()):
        tok = entry.get('tokens') or {}
        round_entries.append(
            contract.RoundEntry(
                round_number=int(entry.get('round_number') or (len(round_entries) + 1)),
                job_id=str(entry.get('job_id') or entry.get('job') or ''),
                expected=int(entry.get('expected', 0)),
                missing=int(entry.get('missing', 0)),
                evaluated=int(entry.get('evaluated', 0)),
                failed=int(entry.get('failed', 0)),
                incomplete=int(entry.get('incomplete', 0)),
                completed_empty=int(entry.get('completed_empty', 0)),
                elapsed_seconds=float(entry.get('elapsed_seconds', 0.0)),
                cost_usd=entry.get('cost_usd'),
                cost_trials=int(entry.get('cost_trials', 0)),
                tokens=contract.TokenUsage(
                    input_tokens=int(tok.get('input_tokens', entry.get('n_input_tokens', 0))),
                    cache_tokens=int(tok.get('cache_tokens', entry.get('n_cache_tokens', 0))),
                    output_tokens=int(tok.get('output_tokens', entry.get('n_output_tokens', 0))),
                    total_tokens=int(tok.get('total_tokens', 0)),
                ),
                metrics=dict(entry.get('metrics') or {}),
                trial_record_refs=tuple(entry.get('trial_record_refs') or ()),
            )
        )
    scores = {
        str(k): contract.MetricSpread(
            defined_rounds=int(v['defined_rounds']),
            mean=v['mean'],
            stddev=v['stddev'],
        )
        for k, v in (raw.get('scores') or {}).items()
    }
    cases = {
        str(k): tuple(dict(item) if isinstance(item, Mapping) else item for item in v)
        for k, v in (raw.get('cases') or {}).items()
    }
    return contract.RoundSummary(
        schema_version=str(raw.get('schema_version') or contract.SCHEMA_VERSIONS['round_summary']),
        agent=str(raw.get('agent') or 'review'),
        split=raw.get('split') or 'climb',
        build_id=str(raw.get('build_id') or raw.get('side') or ''),
        comparable_slots=dict(raw.get('comparable_slots') or {}),
        corpus_version=str(raw.get('corpus_version') or ''),
        rounds=tuple(round_entries),
        scores=scores,
        cases=cases,
    )


def baseline(
    run: Path,
    loaded: settings.Settings,
    *,
    paths: loop_paths.AgentPaths | None = None,
) -> dict[str, Any]:
    """The run's baseline identity and climb-set summary, refusing what can't be compared."""
    entries = ledger.read(run)
    if not entries:
        raise ValueError(f'No ledger at {run / "ledger.jsonl"}; a run starts with its run-start entry')
    if entries[0].get('schema_version') == ledger.LEGACY_SCHEMA_VERSION:
        raise ValueError(
            f'Cannot run on {run.name}: ledger uses schema_version 1, which cannot be resumed '
            f'on {ledger.SCHEMA_VERSION}'
        )
    if entries[0].get('agent') and entries[0]['agent'] != loaded.name:
        raise ValueError(
            f'Cannot iterate run {run.name}: started for agent {entries[0]["agent"]!r}, not {loaded.name!r}'
        )
    start = ledger._body(entries[0])
    configured = loaded.comparable_slots()
    recorded = start.get('comparable_slots') if 'comparable_slots' in start else start.get('slots')
    if recorded is not None and slots.recorded_slots(recorded) != configured:
        raise ValueError(f'The run started under the slots {recorded}, not the configured {configured}')

    active_paths = paths or loop_paths.agent_paths(ROOT, loaded.name)
    found = [
        path
        for path in sorted(active_paths.artifacts_dir.glob('*/summary.json'))
        if _sha256(path) == start['baseline_summary_sha256']
    ]
    if len(found) != 1:
        raise ValueError(
            f'Expected one summary in {active_paths.artifacts_dir} with the SHA-256 '
            f'{start["baseline_summary_sha256"]}, found {len(found)}'
        )
    summary = json.loads(found[0].read_text(encoding='utf-8'))
    baseline_commit = start.get('baseline_commit') or (
        start.get('baseline', {}).get('commit') if isinstance(start.get('baseline'), Mapping) else None
    )
    baseline_build_id = (
        start.get('baseline', {}).get('build_id')
        if isinstance(start.get('baseline'), Mapping) and start['baseline'].get('build_id')
        else baseline_commit
    )
    noise_record = decide._load_noise_record(loaded)
    planned_rounds = decide._resolve_planned_rounds(loaded, None, noise_record)
    decide._resolve_sigma(loaded, noise_record)

    if summary.get('schema_version') == contract.SCHEMA_VERSIONS['round_summary']:
        if summary.get('agent') != loaded.name:
            raise ValueError(f'{found[0]} belongs to agent {summary.get("agent")!r}, not {loaded.name!r}')
        if summary.get('split') != 'climb':
            raise ValueError(f'{found[0]} is for split {summary.get("split")!r}, not climb')
        if summary.get('corpus_version') != loaded.splits.corpus_version:
            raise ValueError(
                f'{found[0]} corpus_version {summary.get("corpus_version")!r} does not match '
                f'{loaded.splits.corpus_version!r}'
            )
        if set(summary.get('cases', {})) != set(loaded.splits.climb_cases):
            raise ValueError(f'{found[0]} cases do not match configured climb_cases')
        expected_ids = {str(baseline_commit), str(baseline_build_id)} - {'None', ''}
        if summary.get('build_id') not in expected_ids:
            raise ValueError(f'{found[0]} is build {summary.get("build_id")!r}, not baseline {baseline_commit!r}')
        slots.check_comparable(
            summary['comparable_slots'],
            configured,
            f'The baseline {found[0]}',
            judge_role=loaded.judge_slot,
        )
    else:
        if summary.get('request') != dict(build='pinned', cases=list(loaded.splits.climb_cases)) or summary.get(
            'side'
        ) != baseline_commit:
            raise ValueError(f'{found[0]} is not the pinned build {baseline_commit} on climb_cases')
        slots.check_comparable(
            summary['catalog_identity'],
            configured,
            f'The baseline {found[0]}',
            judge_role=loaded.judge_slot,
        )
    if len(summary.get('rounds', [])) != planned_rounds:
        raise ValueError(f'{found[0]} has {len(summary.get("rounds", []))} rounds, not the {planned_rounds} planned')

    prior_cost = sum(
        (ledger._body(e).get('cost', {}).get('cost_usd_equiv', 0) or 0)
        + ((ledger._body(e).get('cost', {}).get('baseline_check') or {}).get('cost_usd_equiv', 0) or 0)
        for e in entries
        if e['kind'] == 'iteration'
    )
    return dict(
        commit=baseline_commit,
        build_id=baseline_build_id,
        name=found[0].parent.name,
        summary=found[0],
        run_started_at=datetime.fromisoformat(entries[0]['time']),
        run_prior_cost_usd=float(prior_cost),
        iteration=1 + max((ledger._body(entry)['iteration'] for entry in entries if entry['kind'] == 'iteration'), default=0),
    )


def _entry_token(entry: Mapping[str, Any], flat_key: str, tok_key: str) -> int:
    if flat_key in entry and entry[flat_key] is not None:
        return int(entry[flat_key])
    tokens = entry.get('tokens')
    if isinstance(tokens, Mapping) and tokens.get(tok_key) is not None:
        return int(tokens[tok_key])
    return 0


def _spent(entries: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    return dict(
        reviewer_seconds=sum(entry.get('elapsed_seconds') or 0 for entry in entries),
        cost_usd_equiv=sum(entry.get('cost_usd') or 0 for entry in entries),
    )


def cost(work: Mapping[str, Any]) -> dict[str, Any]:
    """What the iteration has spent so far: its rounds' trials, time, cost and tokens, and apart from them the
    baseline's check-set rounds it made."""
    entries = [entry for made in work['rounds'].values() for entry in made]
    return dict(
        trials=sum(entry.get('expected', 0) for entry in entries),
        scored_trials=sum(entry.get('evaluated', 0) for entry in entries),
        reviewer_seconds=sum(entry.get('elapsed_seconds') or 0 for entry in entries),
        cost_usd_equiv=sum(entry.get('cost_usd') or 0 for entry in entries),
        n_input_tokens=sum(_entry_token(entry, 'n_input_tokens', 'input_tokens') for entry in entries),
        n_cache_tokens=sum(_entry_token(entry, 'n_cache_tokens', 'cache_tokens') for entry in entries),
        n_output_tokens=sum(_entry_token(entry, 'n_output_tokens', 'output_tokens') for entry in entries),
        rounds={name: len(made) for name, made in work['rounds'].items()},
        wall_seconds=round(time.monotonic() - work['started'] - work['baseline_seconds'], 1),
        proposer_attempts=work['attempts'],
        baseline_check=dict(
            rounds=len(work['baseline_rounds']),
            wall_seconds=round(work['baseline_seconds'], 1),
            **_spent(work['baseline_rounds']),
        ),
    )


def _budget(work: Mapping[str, Any], loaded: settings.Settings) -> None:
    hours = (time.monotonic() - work['started'] - work['baseline_seconds']) / 3600
    spent = cost(work)['cost_usd_equiv']
    if hours > loaded['iteration_max_wall_hours']:
        raise Invalid(
            f'The iteration ran {hours:.2f} hours, past iteration_max_wall_hours '
            f'{loaded["iteration_max_wall_hours"]:g}'
        )
    if spent > loaded['iteration_max_cost_usd_equiv']:
        raise Invalid(
            f'The iteration cost {spent:.2f} USD-equivalent, past iteration_max_cost_usd_equiv '
            f'{loaded["iteration_max_cost_usd_equiv"]:g}'
        )


def _scored(eval_dir: Path) -> list[dict[str, Any]]:
    path = eval_dir / 'summary.json'
    return list(json.loads(path.read_text(encoding='utf-8')).get('rounds', [])) if path.exists() else []


def _adapter_scorer(
    adapter: contract.AgentAdapter,
    loaded: settings.Settings,
    eval_dir: Path,
    split: contract.SplitName,
) -> decide.Scorer | None:
    if decide._load_adapter_metrics(loaded.name) is not None:
        return None

    def _score_subset(summary: Mapping[str, Any], cases: Sequence[str]) -> list[dict[str, float | None]]:
        if len(cases) == len(summary.get('cases', {})) and set(cases) == set(summary.get('cases', {})):
            rounds_list = summary.get('rounds', ())
            if rounds_list and all(isinstance(r.get('metrics'), Mapping) for r in rounds_list):
                return [
                    {str(k): None if v is None else float(v) for k, v in r['metrics'].items()}
                    for r in rounds_list
                ]
        wanted = set(cases)
        filtered = [rec for rec in rounds.load_all_records(eval_dir) if rec.case_id in wanted]
        if not filtered:
            raise ValueError(f'No persisted trial records in {eval_dir} to score matched subset')
        rescored = adapter.score_trial_records(loaded.agent, filtered, split)
        return [
            {str(k): None if v is None else float(v) for k, v in r.metrics.items()}
            for r in rescored.rounds
        ]

    return _score_subset


def _build_result_from_dict(data: Mapping[str, Any], loaded: settings.Settings) -> contract.BuildResult:
    artifacts = tuple(
        contract.ArtifactEntry(
            path=str(a['path']),
            sha256=str(a['sha256']),
            size_bytes=int(a['size_bytes']),
            kind=str(a['kind']),
        )
        for a in (data.get('artifacts') or ())
    )
    return contract.BuildResult(
        build_id=str(data['build_id']),
        commit=str(data['commit']),
        harness_layout=data.get('harness_layout') or loaded.agent.harness.layout,
        artifacts=artifacts,
        metadata=dict(data.get('metadata') or {}),
    )


def _score(
    stage: contract.SplitName,
    against: Path,
    build_result: contract.BuildResult,
    cases: Sequence[str],
    name: str,
    loaded: settings.Settings,
    work: dict[str, Any],
    *,
    adapter: contract.AgentAdapter,
    paths: loop_paths.AgentPaths,
    base: Mapping[str, Any],
) -> tuple[bool, list[str]]:
    """Score the candidate one round at a time until ``loop.decide`` accepts or rejects it."""
    base_summary = json.loads(against.read_text(encoding='utf-8'))
    noise_record = decide._load_noise_record(loaded)
    planned = decide._resolve_planned_rounds(loaded, None, noise_record)
    eval_dir = paths.artifacts_dir / name
    run_id = work['run']
    n = int(work['fields']['iteration'])
    scorer = _adapter_scorer(adapter, loaded, eval_dir, stage)
    primary_label = getattr(adapter, 'primary_metric_label', None)

    for done in range(1, planned + 1):
        budget_ctx = rounds.BudgetContext(
            run_prior_cost_usd=float(base.get('run_prior_cost_usd', 0.0)),
            iteration_prior_cost_usd=float(cost(work)['cost_usd_equiv']),
            run_started_at=base.get('run_started_at'),
            iteration_started_at=work['started_utc'],
        )
        try:
            sched = rounds.schedule_rounds(
                adapter,
                loaded,
                build_result,
                cases,
                stage,
                done,
                paths.artifacts_dir,
                name=name,
                run_id=run_id,
                iteration=n,
                stage=stage,
                budget=budget_ctx,
            )
        finally:
            work['rounds'][name] = _scored(eval_dir)

        if sched.status == 'stopped':
            if sched.budget_scope == 'run':
                work['run_budget_hit'] = sched.stop_detail
            raise Invalid(sched.stop_detail or 'Budget exceeded')

        if sched.summary is None or sched.summary_path is None:
            raise ValueError(f'Round {done} in {eval_dir} produced no summary')

        cand_summary = json.loads(sched.summary_path.read_text(encoding='utf-8'))
        result = decide.decide(
            base_summary,
            cand_summary,
            stage,
            loaded,
            scorer=scorer,
            primary_metric_label=primary_label,
        )
        work['fields'].setdefault('scores', {})[stage] = dict(
            result,
            summary=str(sched.summary_path),
            summary_sha256=_sha256(sched.summary_path),
            baseline_summary=str(against),
            baseline_summary_sha256=_sha256(against),
        )
        if result['verdict'] == 'invalid':
            raise Invalid(*result['reasons'])
        if result['verdict'] == 'reject':
            return False, list(result['reasons'])
        _budget(work, loaded)
        if result['verdict'] == 'accept':
            return True, list(result['reasons'])
    raise ValueError(f'loop.decide gave no verdict after {planned} rounds')


def baseline_check(
    base: Mapping[str, Any],
    loaded: settings.Settings,
    work: dict[str, Any],
    *,
    adapter: contract.AgentAdapter,
    paths: loop_paths.AgentPaths,
) -> Path:
    """The baseline's check-set summary, scoring the rounds it still lacks."""
    base_build = _baseline_build(adapter, loaded, base)
    name = f'{base["name"]}-check'
    eval_dir = paths.artifacts_dir / name
    noise_record = decide._load_noise_record(loaded)
    planned = decide._resolve_planned_rounds(loaded, None, noise_record)
    before = {entry.get('job_id') or entry.get('job') for entry in _scored(eval_dir)}
    started = time.monotonic()
    try:
        sched = rounds.schedule_rounds(
            adapter,
            loaded,
            base_build,
            loaded.splits.check_cases,
            'check',
            planned,
            paths.artifacts_dir,
            name=name,
            run_id=str(base['name']),
            iteration=0,
            stage='check',
        )
    finally:
        work['baseline_rounds'] = [
            entry for entry in _scored(eval_dir) if (entry.get('job_id') or entry.get('job')) not in before
        ]
        work['baseline_seconds'] += time.monotonic() - started
    if sched.status != 'finished' or sched.summary_path is None:
        raise Invalid(sched.stop_detail or f'Baseline check rounds in {eval_dir} did not finish')
    return sched.summary_path


def _state(paths: loop_paths.AgentPaths, run: str, n: int) -> Path:
    return paths.logs_dir / f'{run}-{n}' / STATE


def _save(work: Mapping[str, Any], paths: loop_paths.AgentPaths, run: str) -> None:
    path = _state(paths, run, work['fields']['iteration'])
    path.parent.mkdir(parents=True, exist_ok=True)
    rounds._write(path, {key: work[key] for key in ('fields', 'patch', 'worktree', 'attempts')})


def _artifacts_present(candidate: Mapping[str, Any]) -> bool:
    build_data = candidate.get('build')
    if isinstance(build_data, Mapping):
        artifacts = build_data.get('artifacts') or ()
        if artifacts and not all(Path(item['path']).is_file() for item in artifacts):
            return False
        meta = build_data.get('metadata') or {}
        if isinstance(meta, Mapping) and meta.get('build_file'):
            return Path(str(meta['build_file'])).is_file()
        return True
    if isinstance(build_data, str) and build_data:
        return Path(build_data).is_file()
    return False


def unfinished(
    run: str,
    n: int,
    root: Path = ROOT,
    *,
    loaded: settings.Settings | None = None,
    paths: loop_paths.AgentPaths | None = None,
) -> dict[str, Any] | None:
    """What iteration n saved before it died without its ledger entry, if its worktree still holds the commit.

    Otherwise the worktree and branch it left, if any, are removed, so the proposer starts it afresh.
    """
    active_paths = paths or loop_paths.agent_paths(root, loaded.name if loaded is not None else 'review')
    path = _state(active_paths, run, n)
    worktree = active_paths.worktrees_dir / f'{run}-{n}'
    branch = f'loop/{run}/{n}'
    if path.exists():
        try:
            saved = json.loads(path.read_text(encoding='utf-8'))
            candidate = saved['fields']['candidate']
            commit = candidate['commit']
        except (ValueError, KeyError, TypeError):
            saved = commit = None
        if saved and worktree.is_dir() and guard.git(worktree, 'rev-parse', 'HEAD').strip() == commit:
            if not _artifacts_present(candidate):
                for key in ('build', 'build_id', 'wheel_sha256'):
                    candidate.pop(key, None)
                saved['fields'].pop('gate', None)
                saved['fields'].pop('validation', None)
            return dict(saved)
        path.unlink()
    clone = loop_paths.clone_dir(root, loaded) if loaded is not None else (active_paths.cache_dir / 'daydream')
    if (clone / '.git').exists():
        guard.git(clone, 'worktree', 'prune')
        if worktree.exists():
            guard.git(clone, 'worktree', 'remove', '--force', str(worktree))
        if guard.git(clone, 'branch', '--list', branch).strip():
            guard.git(clone, 'branch', '-D', branch)
    return None


def _propose(
    run: str,
    base: Mapping[str, Any],
    loaded: settings.Settings,
    root: Path,
    work: dict[str, Any],
    *,
    adapter: contract.AgentAdapter,
    paths: loop_paths.AgentPaths,
) -> None:
    fields, n = work['fields'], work['fields']['iteration']
    pack = paths.evidence_dir / str(base['name'])
    if not (pack / 'index.json').is_file():
        base_eval_dir = Path(base['summary']).parent
        records = rounds.load_all_records(base_eval_dir)
        base_summary_obj = _summary_from_json(json.loads(Path(base['summary']).read_text(encoding='utf-8')))
        envelope = adapter.fill_evidence_pack(loaded.agent, records, base_summary_obj, pack)
        if not (pack / 'index.json').is_file():
            payload = asdict(envelope) if not isinstance(envelope, Mapping) else dict(envelope)
            pack.mkdir(parents=True, exist_ok=True)
            (pack / 'index.json').write_text(json.dumps(payload, indent=2, allow_nan=False) + '\n', encoding='utf-8')
            cases_dir = pack / 'cases'
            cases_dir.mkdir(parents=True, exist_ok=True)
            for case_entry in payload.get('cases') or ():
                cid = case_entry.get('case_id') or case_entry.get('case')
                if isinstance(cid, str) and cid and not (cases_dir / f'{cid}.json').is_file():
                    (cases_dir / f'{cid}.json').write_text(
                        json.dumps(case_entry, indent=2, allow_nan=False) + '\n', encoding='utf-8'
                    )
    result = propose.propose(run, str(base['commit']), pack, loaded, root=root)
    if result['iteration'] != n:
        raise ValueError(f'The proposer made iteration {result["iteration"]}, not {n}')
    work['attempts'], work['worktree'] = result['attempts'], result['worktree']
    if not result['proposal']:
        raise Invalid(
            result['reason'],
            *(f'Attempt {refusal["attempt"]}: {refusal["reason"]}' for refusal in result['refusals']),
        )
    commit = result['commit']
    fields['proposal'] = result['proposal']
    if isinstance(result['proposal'], Mapping) and 'diagnosis' in result['proposal']:
        fields['diagnosis'] = result['proposal']['diagnosis']
    work['patch'] = guard.git(Path(result['worktree']), 'diff', '--binary', *guard.DIFF, result['baseline'], commit)
    fields['candidate'] = dict(
        commit=commit,
        patch_id=result['patch_id'],
        baseline=result['baseline'],
        branch=result['branch'],
        diff=result['diff'],
    )
    _save(work, paths, run)


def _pretrial(
    run: str,
    loaded: settings.Settings,
    work: dict[str, Any],
    *,
    adapter: contract.AgentAdapter,
    paths: loop_paths.AgentPaths,
) -> contract.BuildResult:
    fields = work['fields']
    n = int(fields['iteration'])
    candidate = fields['candidate']
    policy_hook = getattr(adapter, 'guard_policy', None)
    policy = policy_hook(loaded.agent) if callable(policy_hook) else guard.policy_from_settings(loaded.agent)
    iter_logs = paths.logs_dir / f'{run}-{n}'
    attempt_idx = 1
    while (iter_logs / f'pretrial-{attempt_idx}').exists():
        attempt_idx += 1
    pretrial_out = iter_logs / f'pretrial-{attempt_idx}'
    pretrial = guard.run_pretrial(
        loaded,
        Path(work['worktree']),
        candidate['baseline'],
        candidate['commit'],
        policy=policy,
        adapter=adapter,
        out_dir=pretrial_out,
        smoke_case=loaded.agent.harness.smoke_case,
    )
    fields['validation'] = pretrial['validation']
    if pretrial.get('gate') is not None:
        fields['gate'] = pretrial['gate']
    if not pretrial['ok']:
        refusals = pretrial.get('refusals') or ()
        if pretrial.get('stage') == 'guard':
            raise Invalid(*(f'The guard refused it: {r["check"]}: {r["detail"]}' for r in refusals))
        raise Invalid(*(
            r['detail'] if r.get('stage', pretrial.get('stage')) == 'build'
            else f'{r.get("stage", pretrial.get("stage"))}: {r["detail"]}'
            for r in refusals
        ))
    _budget(work, loaded)
    build_result: contract.BuildResult = pretrial['build_result']
    candidate['build_id'] = build_result.build_id
    candidate['build'] = json.loads(json.dumps(pretrial['build']))
    if isinstance(build_result.metadata, Mapping) and 'wheel_sha256' in build_result.metadata:
        candidate['wheel_sha256'] = build_result.metadata['wheel_sha256']
    _save(work, paths, run)
    return build_result


def _steps(
    run: str,
    base: Mapping[str, Any],
    loaded: settings.Settings,
    root: Path,
    work: dict[str, Any],
    *,
    adapter: contract.AgentAdapter,
    paths: loop_paths.AgentPaths,
) -> tuple[str, list[str]]:
    fields, n = work['fields'], work['fields']['iteration']
    if 'candidate' not in fields:
        _propose(run, base, loaded, root, work, adapter=adapter, paths=paths)
    _budget(work, loaded)
    candidate = fields['candidate']
    if not _artifacts_present(candidate):
        build_result = _pretrial(run, loaded, work, adapter=adapter, paths=paths)
    else:
        build_data = candidate['build']
        if isinstance(build_data, Mapping):
            build_result = _build_result_from_dict(build_data, loaded)
        else:
            build_result = contract.BuildResult(
                build_id=str(candidate.get('build_id') or candidate['commit']),
                commit=str(candidate['commit']),
                harness_layout=loaded.agent.harness.layout,
                artifacts=(),
                metadata={'build_file': str(build_data)},
            )

    work['build_result'] = build_result
    work['reached_scoring'] = True
    accepted, reasons = _score(
        'climb',
        Path(base['summary']),
        build_result,
        loaded.splits.climb_cases,
        f'{run}-{n}-climb',
        loaded,
        work,
        adapter=adapter,
        paths=paths,
        base=base,
    )
    if not accepted:
        return 'rejected', reasons
    check_summary = baseline_check(base, loaded, work, adapter=adapter, paths=paths)
    accepted, reasons = _score(
        'check',
        check_summary,
        build_result,
        loaded.splits.check_cases,
        f'{run}-{n}-check',
        loaded,
        work,
        adapter=adapter,
        paths=paths,
        base=base,
    )
    return ('accepted-on-dev' if accepted else 'rejected'), reasons


def iterate(
    run: str,
    loaded: settings.Settings,
    *,
    adapter: contract.AgentAdapter | None = None,
    adapter_spec: str | None = None,
    root: Path = ROOT,
    run_started_at: datetime | None = None,
    run_prior_cost_usd: float | None = None,
    force_weak_judge: bool = False,
    judge_unverified: bool | None = None,
    check_strength: bool = True,
) -> dict[str, Any]:
    """Run one iteration of the run and return its ledger entry."""
    active_adapter = adapter or loop_paths.resolve_adapter(loaded, adapter_spec=adapter_spec)
    paths = loop_paths.agent_paths(root, loaded.name)
    folder = paths.run_dir(run)
    with records.sync_session(loaded, root=root):
        return _iterate_in_session(
            run,
            loaded,
            active_adapter=active_adapter,
            paths=paths,
            folder=folder,
            root=root,
            run_started_at=run_started_at,
            run_prior_cost_usd=run_prior_cost_usd,
            force_weak_judge=force_weak_judge,
            judge_unverified=judge_unverified,
            check_strength=check_strength,
        )


def _iterate_in_session(
    run: str,
    loaded: settings.Settings,
    *,
    active_adapter: contract.AgentAdapter,
    paths: loop_paths.AgentPaths,
    folder: Path,
    root: Path,
    run_started_at: datetime | None,
    run_prior_cost_usd: float | None,
    force_weak_judge: bool,
    judge_unverified: bool | None,
    check_strength: bool,
) -> dict[str, Any]:
    base = baseline(folder, loaded, paths=paths)
    if run_started_at is not None:
        base['run_started_at'] = run_started_at
    if run_prior_cost_usd is not None:
        base['run_prior_cost_usd'] = run_prior_cost_usd

    entries = ledger.read(folder)
    start_body = ledger._body(entries[0])
    iterations_before = [ledger._body(e) for e in entries if e['kind'] == 'iteration']
    forced_in_ledger = bool(start_body.get('forced_weak_judge')) or any(
        e['kind'] in ('override', 'forced-run') and ledger._body(e).get('override') == 'force-weak-judge'
        for e in entries
    )
    is_forced = bool(force_weak_judge or judge_unverified or forced_in_ledger)

    active_adapter.check_prerequisites(loaded.agent)

    if (
        check_strength
        and loaded.judge_slot is not None
        and isinstance(active_adapter, contract.JudgeStrengthChecker)
    ):
        every = strength.effective_strength_every(loaded)
        due_periodic = bool(every > 0 and iterations_before and len(iterations_before) % every == 0)
        if (force_weak_judge and not forced_in_ledger) or due_periodic:
            out_dir = paths.artifacts_dir / f'{run}-strength-{len(entries)}'
            evaluation = strength.check_strength(loaded, active_adapter, out_dir)
            report_dict = strength.to_dict(evaluation.report)
            if evaluation.passed:
                ledger.append(
                    folder,
                    'strength',
                    {
                        'trigger': 'iterate',
                        'iteration': len(iterations_before),
                        'verdict': evaluation.report.verdict,
                        'report': report_dict,
                    },
                    agent=loaded.name,
                )
            elif force_weak_judge:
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
                is_forced = True
            else:
                ledger.append(
                    folder,
                    'refusal',
                    {
                        'gate': 'strength',
                        'precondition': 'judge_strength',
                        'reason': evaluation.reason_text,
                        'detail': '; '.join(evaluation.reasons),
                        'report': report_dict,
                        **({'iteration': len(iterations_before)} if iterations_before else {}),
                    },
                    agent=loaded.name,
                )
                raise RuntimeError(f'Judge strength check refused iteration: {evaluation.reason_text}')
    work: dict[str, Any] = dict(
        run=run,
        fields=dict(iteration=base['iteration'], proposer=loaded['proposer']),
        patch=None,
        worktree=None,
        rounds={},
        attempts=0,
        started=time.monotonic(),
        started_utc=datetime.now(timezone.utc),
        baseline_rounds=[],
        baseline_seconds=0.0,
    )
    work.update(unfinished(run, base['iteration'], root, loaded=loaded, paths=paths) or {})
    interrupted: BaseException | None = None
    try:
        verdict, reasons = _steps(run, base, loaded, root, work, adapter=active_adapter, paths=paths)
    except Invalid as error:
        verdict, reasons = 'invalid', list(error.args)
    except Exception as error:
        verdict, reasons = 'invalid', [f'{type(error).__name__}: {error}']
    except BaseException as error:
        verdict, reasons, interrupted = 'invalid', [f'Interrupted: {type(error).__name__}'], error

    work['fields']['cost'] = cost(work)
    payload_fields = {k: v for k, v in work['fields'].items() if k != 'gate'}
    if 'gate' in work['fields']:
        payload_fields['agent_payload'] = dict(payload_fields.get('agent_payload') or {}, gate=work['fields']['gate'])
    if work.get('reached_scoring') and work.get('build_result') is not None:
        keep_artifacts = verdict == 'accepted-on-dev'
        role: contract.SnapshotRole = 'winner' if keep_artifacts else 'candidate'
        try:
            snap_manifest, _ = restore.store_candidate_snapshot(
                folder,
                loaded,
                base['iteration'],
                work['build_result'],
                role=role,
                keep_artifacts=keep_artifacts,
                root=root,
            )
            payload_fields['snapshot'] = restore.ledger_snapshot_summary(snap_manifest, stored=keep_artifacts)
            if isinstance(payload_fields.get('candidate'), dict):
                payload_fields['candidate'] = dict(
                    payload_fields['candidate'],
                    snapshot_sha256=snap_manifest.manifest_sha256,
                )
        except (OSError, ValueError, RuntimeError, TypeError) as error:
            if interrupted is None:
                verdict = 'invalid'
                reasons = [f'Snapshot verification failed: {error}']
    if is_forced:
        payload_fields['judge_unverified'] = True
    push_stop: BaseException | None = None
    try:
        entry = ledger.append(
            folder,
            'iteration',
            dict(payload_fields, verdict=dict(verdict=verdict, reasons=reasons)),
            patch=work['patch'],
            agent=loaded.name,
        )
    except (records.RecordsPushLimitError, records.PublicDatasetError) as error:
        push_stop = error
        entry = ledger.read(folder)[-1]
    except BaseException as error:
        print(
            f'Iteration {base["iteration"]} could not be recorded ({type(error).__name__}: {error}); its '
            f'worktree {work["worktree"]} is left for a person',
            file=sys.stderr,
        )
        if interrupted is not None and isinstance(error, Exception):
            raise interrupted from error
        raise

    _state(paths, run, base['iteration']).unlink(missing_ok=True)
    if work['worktree'] and verdict != 'accepted-on-dev':
        clone = loop_paths.clone_dir(root, loaded)
        try:
            guard.git(clone, 'worktree', 'remove', '--force', work['worktree'])
        except RuntimeError as error:
            print(f'Recorded, but could not remove {work["worktree"]}: {error}', file=sys.stderr)
    if push_stop is not None:
        raise push_stop
    if interrupted is not None:
        raise interrupted
    return entry


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--run', required=True, type=ledger._run_name, help='The run, a folder name under loop-runs/')
    parser.add_argument('--agent', type=Path, default=None, help='Path to agent settings TOML')
    parser.add_argument('--adapter', default=None, help='Optional adapter module[:attr] specification')
    parser.add_argument(
        '--force-weak-judge',
        action='store_true',
        help='Proceed even if the judge strength check fails, recording an override and marking iterations judge_unverified',
    )
    arguments = parser.parse_args(argv)

    def interrupt(number: int, frame: object) -> None:
        del frame
        raise KeyboardInterrupt(signal.Signals(number).name)

    for number in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(number, interrupt)
    try:
        loaded = settings.load() if arguments.agent is None else settings.load(arguments.agent)
        entry = iterate(
            arguments.run,
            loaded,
            adapter_spec=arguments.adapter,
            root=ROOT,
            force_weak_judge=arguments.force_weak_judge,
        )
    except (OSError, LookupError, RuntimeError, ValueError, TypeError) as error:
        print(json.dumps(dict(error=str(error)), indent=2))
        return 2
    print(json.dumps(entry, indent=2))
    return 0


if __name__ == '__main__':
    sys.exit(main())
