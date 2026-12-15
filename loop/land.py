"""Landing handshake: a confirmed winner becomes a draft pull request in the harness repository (#57, #776).

    .venv/bin/python -m loop land --agent <settings.toml> --run <run> --iteration <n> [--dry-run]
    .venv/bin/python -m loop land --agent <settings.toml> --merged <pull request URL or number>
    .venv/bin/python -m loop land --agent <settings.toml> --bump <tag>
    .venv/bin/python -m loop.land --run <run> --iteration <n> [--dry-run]

``--iteration`` lands an iteration whose ledger shows ``confirmed``, and refuses any other or
any agent that already has ``max_unmerged_winners`` unmerged winners. It works in the loop's
own clone (``loop.paths.clone_dir``), never a person's, in a worktree under
``loop.paths.agent_paths(...).worktrees_dir`` on ``loop/<pattern>``:

1. Fetches the origin remote and rebases the scored commit onto ``origin/main``. A conflict
   stops here for a person. If ``main`` moved since the baseline, the guard, validation,
   build, and smoke checks run again on the rebased commit.
2. Runs any adapter commit finalization (such as changelog rules and commit signing) and writes
   the pull request body from the ledger (climb and check scores, ``Confirmed on the held-out
   split.``, and never a held-out score or case name) to ``<run_dir>/land/<n>.md``. Winners
   from a forced run (``judge_unverified: true`` / ``unverified_judge: true`` / ``forced-run``)
   start line 1 of the body with ``Judge unverified: audit precision by hand before merging.``.
3. ``--dry-run`` stops after writing the branch and body locally. Otherwise pushes with Git's
   hooks on, opens a draft pull request with ``gh`` (never marking it ready or merging), and
   appends a ``landing`` entry to the ledger.

``--merged`` reads the pull request with ``gh`` and, once merged, appends a ``merge`` entry.
``--bump`` updates the harness pin for ``external_repo`` adapters that define a pin bump hook;
``in_repo_dir`` harnesses move their baseline directly on merge to ``main`` and have no pin.

Exits 0 when done, 1 when it stopped for a person, 2 when it refused or failed.
"""
from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
import hashlib
import inspect
import json
import math
from pathlib import Path
import re
import shlex
import statistics
import subprocess
import sys
from typing import Any

from loop import decide, guard, ledger, paths as loop_paths, records, settings, slots

ROOT = Path(__file__).resolve().parents[1]
WORKTREES = Path('.cache/loop/worktrees')
CONFIRMED = 'Confirmed on the held-out split.'
UNVERIFIED_JUDGE_LINE = 'Judge unverified: audit precision by hand before merging.'


class Stop(Exception):
    """Stops the landing for a person, saying what to do."""


LOOP_IDENTITY = {
    f'GIT_{role}_{key}': value
    for role in ('AUTHOR', 'COMMITTER')
    for key, value in (('NAME', 'Loop proposer'), ('EMAIL', 'proposer@loop.invalid'))
}


def person_git(repository: Path, *arguments: str) -> str:
    """Git as the person runs it: their configuration, signing key and credentials, and hooks on."""
    result = subprocess.run(
        [guard.GIT, '-C', str(repository), *arguments],
        capture_output=True,
        encoding='utf-8',
        errors='surrogateescape',
    )
    if result.returncode:
        raise RuntimeError(f'git {" ".join(arguments)} failed: {result.stderr.strip()}')
    return result.stdout


def _github_repo_from_remote(location: str) -> str | None:
    raw = location.strip().rstrip('/')
    if not raw:
        return None
    for prefix in ('https://github.com/', 'http://github.com/', 'ssh://git@github.com/', 'git@github.com:'):
        if raw.startswith(prefix):
            slug = raw[len(prefix):].removesuffix('.git').strip('/')
            if slug.count('/') == 1 and all(slug.split('/')):
                return slug
            return None
    if re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+', raw) and not Path(raw).exists():
        return raw.removesuffix('.git')
    return None


def _optional_adapter(loaded: settings.Settings | None, adapter_spec: str | None = None) -> Any | None:
    if loaded is None:
        return None
    try:
        return loop_paths.resolve_adapter(loaded, adapter_spec=adapter_spec)
    except LookupError:
        return None


def _resolve_repo(
    loaded: settings.Settings | None,
    clone: Path | None = None,
    *,
    adapter: Any = None,
) -> str | None:
    if adapter is not None and loaded is not None:
        hook = getattr(adapter, 'pr_repo', None)
        if callable(hook):
            repo = hook(loaded.agent)
            if isinstance(repo, str) and repo.strip():
                return repo.strip()
        elif isinstance(hook, str) and hook.strip():
            return hook.strip()
    if loaded is not None and loaded.harness.layout == 'external_repo':
        if slug := _github_repo_from_remote(loaded.harness.location):
            return slug
    if clone is not None and (clone / '.git').exists():
        try:
            remote = person_git(clone, 'remote', 'get-url', 'origin').strip()
        except RuntimeError:
            return None
        return _github_repo_from_remote(remote)
    return None


def push(worktree: Path, branch: str) -> None:
    """Push the branch to origin with Git's hooks on."""
    person_git(worktree, 'push', '--quiet', '--set-upstream', 'origin', f'{branch}:{branch}')


def open_pr(
    worktree: Path,
    branch: str,
    title: str,
    body: Path,
    *,
    repo: str | None = None,
    base_branch: str = 'main',
) -> str:
    """Open a draft pull request and return its URL. Never ready, never merged, no auto-merge."""
    resolved_repo = repo
    if resolved_repo is None:
        try:
            remote = person_git(worktree, 'remote', 'get-url', 'origin').strip()
        except RuntimeError:
            remote = ''
        resolved_repo = _github_repo_from_remote(remote)
    command = ['gh', 'pr', 'create', '--draft']
    if resolved_repo:
        command.extend(['--repo', resolved_repo])
    command.extend(['--base', base_branch, '--head', branch, '--title', title, '--body-file', str(body)])
    result = subprocess.run(command, cwd=worktree, capture_output=True, text=True, check=False)
    if result.returncode:
        raise RuntimeError(f'gh pr create failed: {result.stderr.strip()}')
    return result.stdout.strip().splitlines()[-1]


def pr_state(pr: str, *, repo: str | None = None) -> dict[str, Any]:
    """The pull request's URL, state and merge commit, from gh."""
    command = ['gh', 'pr', 'view', pr]
    if repo:
        command.extend(['--repo', repo])
    command.extend(['--json', 'url,state,mergeCommit'])
    result = subprocess.run(command, capture_output=True, text=True, check=False)
    if result.returncode:
        raise RuntimeError(f'gh pr view failed: {result.stderr.strip()}')
    view = json.loads(result.stdout)
    return dict(url=view['url'], state=view['state'], merge_commit=(view.get('mergeCommit') or {}).get('oid'))


_PR_URL_RE = re.compile(r'^https?://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/pull/\d+(?:[/?#].*)?$')


def _is_pr_url(pr: str) -> bool:
    return pr.strip().startswith(('http://', 'https://'))


def _repo_from_pr_url(pr: str) -> str | None:
    match = _PR_URL_RE.match(pr.strip())
    return match.group(1) if match else None


def _call_open_pr(
    worktree: Path,
    branch: str,
    title: str,
    body_path: Path,
    *,
    repo: str | None,
    base_branch: str = 'main',
) -> str:
    params = inspect.signature(open_pr).parameters
    has_varkw = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())
    kwargs: dict[str, Any] = {}
    if has_varkw or 'repo' in params:
        kwargs['repo'] = repo
    if has_varkw or 'base_branch' in params:
        kwargs['base_branch'] = base_branch
    return open_pr(worktree, branch, title, body_path, **kwargs)


def _call_pr_state(pr: str, *, repo: str | None) -> dict[str, Any]:
    params = inspect.signature(pr_state).parameters
    has_varkw = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())
    if has_varkw or 'repo' in params:
        return pr_state(pr, repo=repo)
    return pr_state(pr)


def winner(entries: Sequence[Mapping[str, Any]], n: int) -> dict[str, Any]:
    """Iteration n's entry, refusing one the ledger doesn't show confirmed, or already landed."""
    bodies = [(entry['kind'], ledger._body(entry)) for entry in entries]
    words = [body['verdict'] for kind, body in bodies if kind == 'confirmation' and body['iteration'] == n]
    if words != ['confirmed']:
        raise ValueError(
            f'Iteration {n} is not confirmed on held-out ({words[0] if words else "no confirmation"}), '
            'so it is not landed'
        )
    if landed := [body['url'] for kind, body in bodies if kind == 'landing' and body['iteration'] == n]:
        raise ValueError(f'Iteration {n} is already landed: {landed[0]}')
    return dict(next(body for kind, body in bodies if kind == 'iteration' and body['iteration'] == n))


def _unmerged_winners(runs_dir: Path, current_run: str, current_iteration: int) -> list[tuple[str, int]]:
    if not runs_dir.is_dir():
        return []
    unmerged: list[tuple[str, int]] = []
    for ledger_file in sorted(runs_dir.glob('*/ledger.jsonl')):
        run_name = ledger_file.parent.name
        entries = ledger.read(ledger_file.parent)
        bodies = [(entry['kind'], ledger._body(entry)) for entry in entries]
        merged_iters = {body['iteration'] for kind, body in bodies if kind == 'merge'}
        winner_iters = {
            body['iteration']
            for kind, body in bodies
            if (kind == 'confirmation' and body.get('verdict') == 'confirmed') or kind == 'landing'
        }
        for it in sorted(winner_iters - merged_iters):
            if (run_name, it) != (current_run, current_iteration):
                unmerged.append((run_name, it))
    return unmerged


def _is_judge_unverified(entries: Sequence[Mapping[str, Any]], entry: Mapping[str, Any]) -> bool:
    if entry.get('judge_unverified') or entry.get('unverified_judge'):
        return True
    start = ledger._body(entries[0]) if entries else {}
    if start.get('forced_weak_judge'):
        return True
    return any(item.get('kind') in ('forced-run', 'override') for item in entries)


def _main_commit(clone: Path) -> str:
    for ref in ('origin/main^{commit}', 'origin/HEAD^{commit}'):
        try:
            return guard.git(clone, 'rev-parse', '--verify', ref).strip()
        except RuntimeError:
            continue
    raise RuntimeError(f'Could not resolve origin/main in {clone}')


def _base_branch(clone: Path) -> str:
    try:
        guard.git(clone, 'rev-parse', '--verify', 'origin/main^{commit}')
        return 'main'
    except RuntimeError:
        pass
    try:
        sym = guard.git(clone, 'symbolic-ref', '--short', 'refs/remotes/origin/HEAD').strip()
        if sym.startswith('origin/') and sym != 'origin/HEAD':
            return sym.removeprefix('origin/')
    except RuntimeError:
        pass
    try:
        head_sha = guard.git(clone, 'rev-parse', '--verify', 'origin/HEAD^{commit}').strip()
        refs = guard.git(
            clone,
            'for-each-ref',
            '--points-at',
            head_sha,
            '--format=%(refname:short)',
            'refs/remotes/origin/',
        ).splitlines()
        for ref in refs:
            cleaned = ref.strip()
            if cleaned.startswith('origin/') and cleaned != 'origin/HEAD':
                return cleaned.removeprefix('origin/')
    except RuntimeError:
        pass
    return 'main'


def rebase(clone: Path, worktree: Path, branch: str, base: str, commit: str) -> tuple[str, str]:
    """The scored commit rebased onto origin/main on the branch: (origin/main, the rebased commit)."""
    guard.git(clone, 'fetch', '--quiet', 'origin')
    main = _main_commit(clone)
    guard.git(clone, 'worktree', 'prune')
    if worktree.exists():
        guard.git(clone, 'worktree', 'remove', '--force', str(worktree))
    worktree.parent.mkdir(parents=True, exist_ok=True)
    guard.git(clone, 'worktree', 'add', '--quiet', '-B', branch, str(worktree), commit)
    try:
        # The loop's own Git, which reads no global settings, so it names the committer.
        guard.git(worktree, 'rebase', '--quiet', '--onto', main, base, environment=LOOP_IDENTITY)
    except RuntimeError as error:
        try:
            guard.git(worktree, 'rebase', '--abort')
        except RuntimeError:
            pass
        raise Stop(
            f'{commit} does not rebase cleanly onto origin/main {main}; a person resolves it in '
            f'{worktree} (git rebase --onto {main} {base}), then lands it by hand. {error}'
        ) from None
    return main, guard.git(worktree, 'rev-parse', 'HEAD').strip()


def _number(value: object, sign_prefix: bool = False) -> str:
    return '–' if value is None else f'{value:+.4f}' if sign_prefix else f'{value:.4f}'


def scores_text(stage: str, scores: Mapping[str, Any], primary_metric: str) -> str:
    """One stage's dev scores for both builds: every round, the means, the gain, the threshold, and guards."""
    matched = scores.get('matched') or {}
    rounds_meta = scores.get('rounds') or {}
    base_mean = (scores.get('baseline') or {}).get('mean') or {}
    metric_keys = list(base_mean.keys())
    if not metric_keys:
        base_rounds = (scores.get('baseline') or {}).get('rounds') or []
        metric_keys = list(base_rounds[0].keys()) if base_rounds else [primary_metric]

    lines = [
        f'**{stage.capitalize()} set**: {matched.get("cases", "–")} of {matched.get("of", "–")} cases '
        f'scored in every round of both builds; {rounds_meta.get("candidate", "–")} rounds each.',
        '',
        '| Build | Round | ' + ' | '.join(metric_keys) + ' |',
        '| --- | --- |' + ' --- |' * len(metric_keys),
    ]
    for side in ('baseline', 'candidate'):
        side_scores = scores.get(side) or {}
        rows = [(str(number), entry) for number, entry in enumerate(side_scores.get('rounds') or (), 1)]
        for label, entry in [*rows, ('mean', side_scores.get('mean') or {})]:
            figures = [_number(entry.get(key)) for key in metric_keys]
            lines.append(f'| {side} | {label} | ' + ' | '.join(figures) + ' |')

    gain_map = scores.get('gain') or {}
    gains = ', '.join(f'{key} {_number(value, True)}' for key, value in gain_map.items())
    lines += [
        '',
        f'Gain in {primary_metric}: {_number(gain_map.get(primary_metric), True)}, against a threshold of '
        f'{_number(scores.get("needed_gain"))}. Every gain: {gains}.',
    ]
    if scores.get('guards'):
        lines += ['', '| Guard | Baseline | Candidate | Limit | Passed |', '| --- | --- | --- | --- | --- |']
        lines += [
            f'| {key} | {_number(guard_["baseline"])} | {_number(guard_["candidate"])} | '
            f'{_number(guard_["limit"])} | {"yes" if guard_["passed"] else "no"} |'
            for key, guard_ in scores['guards'].items()
        ]
    return '\n'.join(lines)


def body(
    run: str,
    n: int,
    start: Mapping[str, Any],
    entry: Mapping[str, Any],
    line_sha256: str,
    landed: Mapping[str, Any],
    *,
    loaded: settings.Settings,
) -> str:
    """Generic pull request body generated solely from the ledger: dev scores only, never held-out numbers."""
    proposal = entry.get('proposal') or {}
    candidate = entry.get('candidate') or {}
    cost = entry.get('cost') or {}
    change = proposal.get('change') or {}
    scores = entry.get('scores') or {}
    primary = loaded.primary_metric.name
    description = change.get('description') or proposal.get('hypothesis') or f'Iteration {n}'
    climb = scores['climb']
    climb_gain = _number((climb.get('gain') or {}).get(primary), True)
    check_text = (
        f' and {_number((scores["check"].get("gain") or {}).get(primary), True)} on the check set'
        if 'check' in scores
        else ''
    )
    scored = candidate.get('commit', 'unknown')
    baseline_ref = candidate.get('baseline') or start.get('baseline_commit') or loaded.harness.baseline_commit
    rebased = (
        f'The scored commit `{scored}` and the proposed commit `{landed["commit"]}` differ by a rebase onto '
        f'`origin/main` at `{landed["main"]}`, which moved since the baseline `{baseline_ref}`; '
        'guard, validate, and smoke passed again on the rebased change.'
        if landed.get('moved')
        else f'The proposed commit `{landed["commit"]}` is the scored commit `{scored}`; '
        '`main` has not moved since the baseline.'
    )

    if loaded.harness.layout == 'in_repo_dir':
        layout_line = (
            f'Harness layout: `in_repo_dir` (`{loaded.harness.location}`); merging to `main` moves the '
            'baseline directly (no external pin).'
        )
    else:
        layout_line = (
            f'Harness layout: `external_repo` (`{loaded.harness.location}`); after merge and release, '
            'a pin bump updates the baseline.'
        )

    diagnosis = proposal.get('diagnosis') or {}
    diagnosis_lines = (
        [
            f'- Bottleneck stage: `{diagnosis["bottleneck_stage"]}`',
            f'- Intended behaviour: {diagnosis["intended_behaviour"]}',
            f'- Observed signal: {diagnosis["observed_signal"]}',
            f'- Corrective edit: {diagnosis["corrective_edit"]}',
        ]
        if diagnosis
        else []
    )
    evidence_lines = [f'  - `{pointer}`' for pointer in (proposal.get('evidence') or ())]
    files = landed.get('files') or ()
    judge_label = start.get('judge') or (
        slots.judge_name(start['slots']['judge']) if 'judge' in (start.get('slots') or {}) else None
    )

    agent_arg: Path | str = loaded.path
    try:
        agent_arg = loaded.path.resolve().relative_to(ROOT.resolve())
    except ValueError:
        pass
    replay_command = f'python -m loop replay --agent {shlex.quote(str(agent_arg))} {shlex.quote(run)}'

    sections = [
        '## Summary',
        '',
        '\n'.join((
            f'- {proposal.get("hypothesis", description)}',
            f'- {description}',
            f'- Kept on dev with a `{primary}` gain of {climb_gain} on the climb set '
            f'(threshold {_number(climb.get("needed_gain"))}){check_text}. {CONFIRMED}',
        )),
        '',
        '## Motivation',
        '',
        f'Proposed by the `{loaded.name}` improvement loop from dev evidence (run `{run}`, iteration {n}).',
        '',
        f'- Hypothesis: {proposal.get("hypothesis", "–")}',
        f'- Pattern: `{change.get("pattern", "unnamed")}` ({proposal.get("category", "–")})',
        *diagnosis_lines,
        f'- Prediction: {proposal.get("prediction", "–")}',
        f'- Rejected if: {proposal.get("rejection_criterion", "–")}',
        '- Evidence pointers (climb set):',
        *(evidence_lines or ['  - None recorded.']),
        '',
        '## Changes',
        '',
        f'- {description}',
        *(f'  - `{path}`' for path in files),
        '',
        '## Test Plan',
        '',
        'Dev scores of the baseline and candidate from the ledger entry.',
        '',
        scores_text('climb', climb, primary),
        *(('', scores_text('check', scores['check'], primary)) if 'check' in scores else ()),
        '',
        f'Cost of the iteration: {cost.get("trials", "–")} trials, '
        f'{_number(cost.get("cost_usd_equiv"))} USD-equivalent, '
        f'{round((cost.get("wall_seconds") or 0) / 3600, 1)} hours of wall time.',
        '',
        CONFIRMED,
        '',
        '## Additional Context',
        '',
        f'- {rebased}',
        f'- {layout_line}',
        f'- Suite commit: `{start.get("suite_commit", "–")}`'
        + (f'; judge `{judge_label}`.' if judge_label else '.'),
        f'- Candidate build ID: `{candidate.get("build_id") or scored}`.',
        f'- Ledger: run `{run}`, iteration {n}, line SHA-256 `{line_sha256}`.',
        '',
        'To replay offline from the run records:',
        '',
        '```sh',
        replay_command,
        '```',
    ]
    return '\n'.join(sections) + '\n'


def _recheck_rebased(
    loaded: settings.Settings,
    worktree: Path,
    main: str,
    commit: str,
    adapter: Any,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Run guard, validate, build, and smoke again when main moved (or adapter recheck hook)."""
    recheck_hook = getattr(adapter, 'recheck_rebased', None)
    if callable(recheck_hook):
        gate = dict(recheck_hook(loaded, worktree, main, commit))
        return gate, {}
    if adapter is not None:
        policy_hook = getattr(adapter, 'guard_policy', None)
        policy = policy_hook(loaded.agent) if callable(policy_hook) else guard.policy_from_settings(loaded.agent)
        pretrial = guard.run_pretrial(
            loaded,
            worktree,
            main,
            commit,
            policy=policy,
            adapter=adapter,
            smoke_case=loaded.harness.smoke_case,
        )
        if not pretrial['ok']:
            refusals = pretrial.get('refusals') or ()
            details = '; '.join(f'{r["check"]}: {r["detail"]}' for r in refusals) or pretrial.get('detail') or 'refused'
            raise Stop(f'After the rebase onto origin/main the {pretrial["stage"]} refused it: {details}')
        gate = dict(pretrial.get('gate') or {})
        validation = dict(pretrial.get('validation') or {})
        return gate, validation
    checked = guard.check(worktree, main, commit, guard.policy_from_settings(loaded.agent))
    if not checked['accepted']:
        details = '; '.join(f'{r["check"]}: {r["detail"]}' for r in checked['refusals'])
        raise Stop(f'After the rebase onto origin/main the guard refused it: {details}')
    return dict(checked), {}


def land(
    run: str,
    n: int,
    *,
    loaded: settings.Settings,
    dry_run: bool = False,
    root: Path = ROOT,
    adapter: Any = None,
    adapter_spec: str | None = None,
) -> dict[str, Any]:
    """Land iteration n of the run: its branch, body and, unless a dry run, its draft pull request."""
    active_adapter = adapter if adapter is not None else _optional_adapter(loaded)
    paths = loop_paths.agent_paths(root, loaded.name)
    folder = paths.run_dir(run)
    entries, lines = ledger._verified(folder)
    if not entries:
        raise ValueError(f'No ledger at {folder / "ledger.jsonl"}')
    entry = winner(entries, n)
    unmerged = _unmerged_winners(paths.runs_dir, run, n)
    if len(unmerged) >= loaded['max_unmerged_winners']:
        names = ', '.join(f'{r} #{i}' for r, i in unmerged)
        raise ValueError(
            f'Agent {loaded.name!r} already has {len(unmerged)} unmerged winner(s) ({names}), '
            f'max_unmerged_winners={loaded["max_unmerged_winners"]}; merge or resolve before landing another'
        )

    raw_idx = next(i for i, item in enumerate(entries) if item['kind'] == 'iteration' and ledger._body(item)['iteration'] == n)
    line_sha256 = hashlib.sha256(lines[raw_idx]).hexdigest()
    clone = loop_paths.clone_dir(root, loaded)
    if not (clone / '.git').exists():
        raise ValueError(f'No loop clone at {clone}, where the iteration\'s commit is')

    prereq_hook = getattr(active_adapter, 'check_landing_prerequisites', None)
    if callable(prereq_hook):
        prereq_hook(loaded.agent, clone, dry_run=dry_run)

    start = ledger._body(entries[0])
    candidate, proposal = entry['candidate'], entry['proposal']
    base_commit = candidate.get('baseline') or start.get('baseline_commit') or loaded.harness.baseline_commit
    branch = f'loop/{proposal.get("change", {}).get("pattern") or f"{run}-{n}"}'
    worktree = paths.worktrees_dir / f'land-{run}-{n}'
    main, commit = rebase(clone, worktree, branch, base_commit, candidate['commit'])
    moved = main != base_commit
    gate: dict[str, Any] = dict(entry.get('gate') or (entry.get('agent_payload') or {}).get('gate') or {})
    validation: dict[str, Any] = dict(entry.get('validation') or {})
    if moved:
        rechecked_gate, rechecked_val = _recheck_rebased(loaded, worktree, main, commit, active_adapter)
        if rechecked_gate:
            gate = rechecked_gate
        if rechecked_val:
            validation = rechecked_val

    files = [
        path
        for path in guard.git(worktree, 'diff', '--name-only', '-z', *guard.DIFF, main, commit).split('\0')
        if path
    ]
    extra_landed: dict[str, Any] = {}
    finalize_hook = getattr(active_adapter, 'finalize_landing_commit', None)
    if callable(finalize_hook):
        commit, extra_landed = finalize_hook(loaded, clone, worktree, files, proposal, dry_run=dry_run)

    judge_unverified = _is_judge_unverified(entries, entry)
    landed: dict[str, Any] = {
        'main': main,
        'commit': commit,
        'moved': moved,
        'files': files,
        'gate': gate,
        'validation': validation,
        'judge_unverified': judge_unverified,
        'signed': bool(extra_landed.get('signed', False)),
        **extra_landed,
    }
    render_hook = getattr(active_adapter, 'render_landing_body', None)
    if callable(render_hook):
        text = render_hook(loaded, clone, run, n, start, entry, line_sha256, landed)
    else:
        text = body(run, n, start, entry, line_sha256, landed, loaded=loaded)
    if judge_unverified and not text.startswith(UNVERIFIED_JUDGE_LINE):
        text = f'{UNVERIFIED_JUDGE_LINE}\n\n{text}'

    body_path = folder / 'land' / f'{n}.md'
    body_path.parent.mkdir(parents=True, exist_ok=True)
    body_path.write_text(text)
    title = guard.git(worktree, 'log', '-1', '--format=%s').strip()
    result: dict[str, Any] = dict(
        run=run,
        iteration=n,
        branch=branch,
        worktree=str(worktree),
        commit=commit,
        body=str(body_path),
        title=title,
        dry_run=dry_run,
        url=None,
    )
    if judge_unverified:
        result['judge_unverified'] = True
    if dry_run:
        cmd_parts = ['python -m loop land']
        if loaded.path.resolve() != settings.FILE.resolve():
            cmd_parts.append(f'--agent {shlex.quote(str(loaded.path))}')
        resolved_spec = adapter_spec or (
            loop_paths.adapter_spec_for(active_adapter, loaded.name) if active_adapter is not None else None
        )
        if resolved_spec:
            cmd_parts.append(f'--adapter {shlex.quote(resolved_spec)}')
        cmd_parts.append(f'--run {shlex.quote(run)} --iteration {n}')
        follow_up = ' '.join(cmd_parts)
        print(
            f'Dry run: {branch} at {commit} in {worktree}, and its body in {body_path}. Nothing was pushed. To '
            f'land it: {follow_up}',
            file=sys.stderr,
        )
        return result

    push(worktree, branch)
    base_branch = _base_branch(clone)
    repo = _resolve_repo(loaded, clone, adapter=active_adapter)
    result['url'] = _call_open_pr(worktree, branch, title, body_path, repo=repo, base_branch=base_branch)
    is_v2 = entries[0].get('schema_version') == ledger.SCHEMA_VERSION
    with records.sync_session(loaded, root=root):
        if is_v2:
            landing_payload: dict[str, Any] = dict(iteration=n, url=result['url'], branch=branch, commit=commit)
            if judge_unverified:
                landing_payload['unverified_judge'] = True
            ledger.append(
                folder,
                'landing',
                landing_payload,
                agent=entries[0].get('agent') or loaded.name,
            )
        else:
            ledger.append(folder, 'landing', dict(iteration=n, url=result['url'], branch=branch, commit=commit))
    print(f'Draft pull request {result["url"]}: a person reviews, marks it ready and merges it', file=sys.stderr)
    return result


# After the merge.


def merged(
    pr: str,
    root: Path = ROOT,
    *,
    loaded: settings.Settings | None = None,
    adapter: Any = None,
    repo: str | None = None,
) -> dict[str, Any]:
    """Record a landed pull request's merge commit in its run's ledger, clearing the winner."""
    active_adapter = adapter if adapter is not None else _optional_adapter(loaded)
    resolved_repo: str | None = repo
    if loaded is not None:
        clone = loop_paths.clone_dir(root, loaded)
        if resolved_repo is None:
            resolved_repo = _resolve_repo(loaded, clone if (clone / '.git').exists() else None, adapter=active_adapter)
        ledger_files = sorted(loop_paths.agent_paths(root, loaded.name).runs_dir.glob('*/ledger.jsonl'))
    else:
        if resolved_repo is None:
            resolved_repo = _repo_from_pr_url(pr)
        base_runs = root / 'loop-runs'
        ledger_files = sorted({*base_runs.glob('*/ledger.jsonl'), *base_runs.glob('*/*/ledger.jsonl')})
    state = _call_pr_state(pr, repo=resolved_repo)
    if state['state'] != 'MERGED' or not state['merge_commit']:
        raise Stop(f'{state["url"]} is {state["state"]}, not merged')
    for ledger_file in ledger_files:
        entries = ledger.read(ledger_file.parent)
        for raw_entry in entries:
            entry = ledger._body(raw_entry)
            if raw_entry['kind'] == 'landing' and entry['url'] == state['url']:
                payload = dict(iteration=entry['iteration'], url=state['url'], merge_commit=state['merge_commit'])
                if entries[0].get('schema_version') == ledger.SCHEMA_VERSION:
                    if loaded is not None:
                        with records.sync_session(loaded, root=root):
                            return ledger.append(
                                ledger_file.parent,
                                'merge',
                                payload,
                                agent=entries[0].get('agent'),
                            )
                    return ledger.append(
                        ledger_file.parent,
                        'merge',
                        payload,
                        agent=entries[0].get('agent'),
                    )
                return ledger.append(ledger_file.parent, 'merge', payload)
    raise ValueError(f'No run landed {state["url"]}')


def bump(
    tag: str,
    root: Path = ROOT,
    *,
    loaded: settings.Settings | None = None,
    adapter: Any = None,
) -> dict[str, Any]:
    """Prepare the pin change for an ``external_repo`` harness that supports pin bumps."""
    if loaded is None and adapter is None:
        raise ValueError('Agent settings or adapter is required for --bump')
    if loaded is not None and loaded.harness.layout == 'in_repo_dir':
        raise ValueError(
            f'Agent {loaded.name!r} uses in_repo_dir layout: merging to main moves the baseline directly '
            'and there is no pin to bump'
        )
    active_adapter = adapter if adapter is not None else _optional_adapter(loaded)
    agent_name = loaded.name if loaded is not None else type(active_adapter).__name__
    hook = getattr(active_adapter, 'bump', None)
    if not callable(hook):
        raise ValueError(f'Adapter for {agent_name!r} does not define a pin bump hook')
    return dict(hook(tag, root=root))


def _resolve_margin(loaded: settings.Settings) -> float:
    try:
        return loaded.accept_threshold()
    except LookupError:
        noise_record = decide._load_noise_record(loaded)
        planned = decide._resolve_planned_rounds(loaded, None, noise_record)
        sigma = decide._resolve_sigma(loaded, noise_record)
        return float(loaded.splits.accept_z) * sigma * math.sqrt(2 / planned)


def pin_gap(
    summary_path: Path,
    loaded: settings.Settings,
    root: Path = ROOT,
    pin: str | None = None,
    *,
    adapter: Any = None,
) -> dict[str, Any] | None:
    """On the first run on a new pin, its baseline rounds against the last merged winner's recorded dev scores.

    None for ``in_repo_dir`` layouts, or unless a merged winner exists and no run has started on this pin yet.
    """
    if loaded.harness.layout == 'in_repo_dir':
        return None
    active_adapter = adapter if adapter is not None else _optional_adapter(loaded)
    if pin is None:
        base_hook = getattr(active_adapter, 'baseline_build', None)
        if callable(base_hook):
            base_build = base_hook(loaded.agent)
            pin = str(base_build.commit or loaded.harness.baseline_commit)
        else:
            pin = loaded.harness.baseline_commit

    paths = loop_paths.agent_paths(root, loaded.name)
    merges: list[tuple[str, Mapping[str, Any], list[dict[str, Any]]]] = []
    for ledger_file in sorted(paths.runs_dir.glob('*/ledger.jsonl')):
        entries = ledger.read(ledger_file.parent)
        if entries:
            start = ledger._body(entries[0])
            recorded_base = start.get('baseline_commit') or (
                start.get('baseline', {}).get('commit') if isinstance(start.get('baseline'), Mapping) else None
            )
            if recorded_base == pin:
                return None
        merges += [(entry['time'], ledger._body(entry), entries) for entry in entries if entry['kind'] == 'merge']
    if not merges:
        return None
    _, merge, entries = max(merges, key=lambda item: item[0])
    entry = next(
        ledger._body(item)
        for item in entries
        if item['kind'] == 'iteration' and ledger._body(item)['iteration'] == merge['iteration']
    )
    metric = loaded.primary_metric.name
    metric_label = getattr(active_adapter, 'primary_metric_label', None) or (
        'grounded F1' if metric == 'grounded_f1' else metric
    )
    recorded = entry['scores']['climb']['candidate']
    summary = json.loads(Path(summary_path).read_text())
    cases = sorted(case for case, counts in summary['cases'].items() if all(count is not None for count in counts))
    measured = [figures[metric] for figures in decide.side_rounds(summary, cases)]
    winner_rounds = [figures[metric] for figures in recorded['rounds']]
    gap = statistics.fmean(measured) - recorded['mean'][metric]
    margin = _resolve_margin(loaded)
    return dict(
        run=entries[0]['run'],
        iteration=merge['iteration'],
        merge_commit=merge['merge_commit'],
        pin=pin,
        metric=metric,
        metric_label=metric_label,
        winner_rounds=winner_rounds,
        winner_mean=recorded['mean'][metric],
        baseline_rounds=measured,
        baseline_mean=statistics.fmean(measured),
        gap=gap,
        margin=margin,
        beyond_noise=abs(gap) > margin,
    )


def gap_text(gap: Mapping[str, Any]) -> str:
    rounds_text = ', '.join(_number(value) for value in gap['baseline_rounds'])
    winner_text = ', '.join(_number(value) for value in gap['winner_rounds'])
    label = gap.get('metric_label') or (
        'grounded F1' if gap.get('metric', 'grounded_f1') == 'grounded_f1' else gap['metric']
    )
    head = (
        f'The new pin {gap["pin"]} scores {label} {_number(gap["baseline_mean"])} on the climb set '
        f'(rounds {rounds_text}); the winner {gap["run"]} #{gap["iteration"]}, merged as {gap["merge_commit"]}, '
        f'recorded {_number(gap["winner_mean"])} (rounds {winner_text}): a gap of {_number(gap["gap"], True)}'
    )
    if gap['beyond_noise']:
        return f'{head}, larger than the noise margin {_number(gap["margin"])}. Find out why before trusting the run.'
    return f'{head}, within the noise margin {_number(gap["margin"])}.'


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    which = parser.add_mutually_exclusive_group(required=True)
    which.add_argument('--iteration', type=int, help='Land this confirmed iteration of --run')
    which.add_argument('--merged', metavar='PR', help="A landed pull request's URL or number, once merged")
    which.add_argument('--bump', metavar='TAG', help='Prepare the pin change to this harness release here')
    parser.add_argument('--run', type=ledger._run_name, help='The run, a folder name under the agent runs dir')
    parser.add_argument('--dry-run', action='store_true', help='Write the branch and the body locally and push nothing')
    parser.add_argument('--agent', type=Path, default=None, help='Path to agent settings TOML')
    parser.add_argument('--adapter', default=None, help='Optional adapter module[:attr] specification')
    arguments = parser.parse_args(argv)
    if (arguments.iteration is None) != (arguments.run is None):
        parser.error('--iteration and --run go together')
    try:
        base_loaded = settings.load() if arguments.agent is None else settings.load(arguments.agent)
        explicit_adapter = (
            loop_paths.resolve_adapter(base_loaded, adapter_spec=arguments.adapter)
            if arguments.adapter
            else None
        )
        if arguments.iteration is not None:
            folder = loop_paths.agent_paths(ROOT, base_loaded.name).run_dir(arguments.run)
            entries = ledger.read(folder)
            recorded = dict(ledger._body(entries[0]).get('settings', {})) if entries else {}
            loaded = (
                settings.load(allow_holdout_overrides=True, **recorded)
                if arguments.agent is None
                else settings.load(arguments.agent, allow_holdout_overrides=True, **recorded)
            )
            result = land(
                arguments.run,
                arguments.iteration,
                loaded=loaded,
                dry_run=arguments.dry_run,
                root=ROOT,
                adapter=explicit_adapter,
                adapter_spec=arguments.adapter,
            )
        elif arguments.merged:
            merged_loaded = base_loaded if (arguments.agent is not None or arguments.adapter is not None) else None
            default_repo: str | None = None
            if merged_loaded is None and not _is_pr_url(arguments.merged):
                default_adapter = _optional_adapter(base_loaded)
                default_clone = loop_paths.clone_dir(ROOT, base_loaded)
                default_repo = _resolve_repo(
                    base_loaded,
                    default_clone if (default_clone / '.git').exists() else None,
                    adapter=default_adapter,
                )
            result = merged(
                arguments.merged,
                root=ROOT,
                loaded=merged_loaded,
                adapter=explicit_adapter,
                repo=default_repo,
            )
        else:
            result = bump(arguments.bump, root=ROOT, loaded=base_loaded, adapter=explicit_adapter)
    except Stop as stop:
        print(stop, file=sys.stderr)
        return 1
    except (OSError, LookupError, RuntimeError, ValueError, subprocess.CalledProcessError) as error:
        print(error, file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2))
    return 0


if __name__ == '__main__':
    sys.exit(main())
