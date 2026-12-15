"""Propose one change to an agent's harness: the proposer edits an isolated copy of the baseline.

    .venv/bin/python -m loop.propose --run <run> --baseline <commit> --evidence <pack> [--agent <toml>]

The loop keeps its own isolated clone of the harness repository under ``.cache/loop/``:
created if absent, then fetched. A baseline given by branch or tag name resolves as the
remote has it; otherwise ``settings.harness.baseline_commit`` is used. The iteration is
the next one in ``loop-runs/<run>/ledger.jsonl``; its worktree is
``.cache/loop/worktrees/<run>-<n>`` on branch ``loop/<run>/<n>``, cut from the baseline
commit.

The proposer never touches that worktree or any Git folder. It runs the ``[proposer]``
slot's CLI through ``loop.proposers`` inside an isolated container with the prompt on
stdin for at most ``--timeout`` seconds per attempt. The container holds only:

- ``/work``: a clean export of the harness source at the baseline commit (no ``.git``
  folder; for ``in_repo_dir``, only the declared harness subdirectory is exported);
- ``/pack``: a read-only copy of the validated climb-only evidence pack (plus
  ``proposals.json``);
- ``/out``: an empty writable directory for ``proposal.json``;
- the proposer CLI's login mount or provider API key passed by name.

Check and held-out case lists, ``loop-runs/``, ``confirmations/``, and non-proposer
credentials never enter the container.

The loop validates the four-field ``diagnosis`` and all proposal fields, applies the edited
files into the worktree (refusing symlinks, special files, ``.git`` entries, and path
escapes), and commits them once with ``proposal['message']``. Git runs with hooks off.

Prints JSON for the ledger and exits 0 with a proposal, 1 without one, or 2 with an
``error`` when setup or execution fails.
"""
from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
from typing import Any

from loop import contract, evidence, guard, ledger, paths as loop_paths, proposers, settings

ROOT = Path(__file__).resolve().parents[1]
PROMPT = Path(__file__).with_name('proposer.md')
SEEDS = Path(__file__).with_name('seeds.md')
TIMEOUT_SECONDS = 2 * 60 * 60
# Passed into the container: network proxy variables if configured on the host.
ENVIRONMENT = ('HTTPS_PROXY', 'https_proxy', 'HTTP_PROXY', 'http_proxy', 'NO_PROXY', 'no_proxy')
# Where the container sees the two inputs (/work, /pack) and the proposal output (/out).
PATHS = dict(WORK='/work', PACK='/pack', PROPOSAL='/out/proposal.json')
# Larger than any source file the harness holds; reading it whole stays cheap.
MAX_FILE_BYTES = 5 * 1024 * 1024
# A Conventional Commit's first line.
MESSAGE = re.compile(r'(build|chore|docs|feat|fix|perf|refactor|style|test)(\([a-z0-9._/-]+\))?!?: \S.*')
DIAGNOSIS_FIELDS = ('bottleneck_stage', 'intended_behaviour', 'observed_signal', 'corrective_edit')
FIELDS = {
    'hypothesis',
    'category',
    'diagnosis',
    'change',
    'prediction',
    'quality_guardrails',
    'rejection_criterion',
    'evidence',
    'files',
    'message',
}
MAX_TEXT, MAX_PATTERN, MAX_STAGE = 2000, 80, 200


def _text(value: object, name: str, limit: int = MAX_TEXT) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise ValueError(f'proposal.json: {name} must be nonempty text of at most {limit} characters')
    return value


def _texts(value: object, name: str) -> list[str]:
    if not isinstance(value, list) or not value:
        raise ValueError(f'proposal.json: {name} must be a nonempty list')
    for item in value:
        _text(item, name)
    if len(set(value)) != len(value):
        raise ValueError(f'proposal.json: {name} repeats a value')
    return value


def _validate_bottleneck_stage(stage: str, declared: Sequence[str]) -> None:
    declared_set = set(declared)
    if stage in declared_set:
        return
    if '->' in stage:
        parts = [part.strip() for part in stage.split('->')]
        if len(parts) == 2 and parts[0] in declared_set and parts[1] in declared_set and parts[0] != parts[1]:
            return
    raise ValueError(
        f'proposal.json: diagnosis.bottleneck_stage {stage!r} must name a declared stage in '
        f'{list(declared)} or an edge "stage_a->stage_b"'
    )


def _validate_diagnosis(
    diagnosis: object,
    pack: Path,
    loaded: settings.Settings | contract.AgentSettings | None,
) -> None:
    if not isinstance(diagnosis, dict):
        raise ValueError('proposal.json: diagnosis must be a JSON object')
    if missing := sorted(set(DIAGNOSIS_FIELDS) - set(diagnosis)):
        raise ValueError(f'proposal.json: diagnosis lacks {missing}')
    if unknown := sorted(set(diagnosis) - set(DIAGNOSIS_FIELDS)):
        raise ValueError(f'proposal.json: diagnosis has unknown fields {unknown}')
    bottleneck = _text(diagnosis['bottleneck_stage'], 'diagnosis.bottleneck_stage', MAX_STAGE)
    _text(diagnosis['intended_behaviour'], 'diagnosis.intended_behaviour')
    observed = _text(diagnosis['observed_signal'], 'diagnosis.observed_signal')
    _text(diagnosis['corrective_edit'], 'diagnosis.corrective_edit')
    if loaded is not None:
        _validate_bottleneck_stage(bottleneck, loaded.stage_names)
    evidence.validate_observed_signal(observed, pack)


def read_proposal(
    path: Path,
    pack: Path,
    loaded: settings.Settings | contract.AgentSettings | None = None,
    *,
    categories: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Read ``proposal.json`` and validate schema, diagnosis, stage names, and pack evidence IDs."""
    try:
        proposal = json.loads(path.read_text(encoding='utf-8'), parse_constant=ledger._refuse_constant)
    except FileNotFoundError:
        raise ValueError(f'No proposal.json at {path}') from None
    except (OSError, ValueError) as error:
        raise ValueError(f'proposal.json is not strict JSON: {error}') from None
    if not isinstance(proposal, dict):
        raise ValueError('proposal.json must hold one JSON object')
    if missing := sorted(FIELDS - set(proposal)):
        raise ValueError(f'proposal.json lacks {missing}')
    if unknown := sorted(set(proposal) - FIELDS - {'differs_from', 'schema_version'}):
        raise ValueError(f'proposal.json has unknown fields {unknown}')
    if 'schema_version' in proposal and proposal['schema_version'] != contract.SCHEMA_VERSIONS['proposal']:
        raise ValueError(
            f"proposal.json: schema_version must be {contract.SCHEMA_VERSIONS['proposal']!r}"
        )
    for name in ('hypothesis', 'prediction', 'rejection_criterion'):
        _text(proposal[name], name)
    if not MESSAGE.fullmatch(_text(proposal['message'], 'message').splitlines()[0]):
        raise ValueError('proposal.json: message must start with a Conventional Commit line, type(scope): summary')
    category = _text(proposal['category'], 'category', MAX_PATTERN)
    if categories is not None and category not in categories:
        raise ValueError(f'proposal.json: category must be one of {list(categories)}')
    _validate_diagnosis(proposal['diagnosis'], pack, loaded)
    change = proposal['change']
    if not isinstance(change, dict) or set(change) != {'pattern', 'description'}:
        raise ValueError('proposal.json: change must be {"pattern": ..., "description": ...}')
    if not re.fullmatch(r'[a-z0-9][a-z0-9_-]*', _text(change['pattern'], 'change.pattern', MAX_PATTERN)):
        raise ValueError('proposal.json: change.pattern must be a lowercase slug')
    _text(change['description'], 'change.description')
    _texts(proposal['quality_guardrails'], 'quality_guardrails')
    _texts(proposal['files'], 'files')
    explicit_ids = evidence.collect_evidence_ids(pack)
    for pointer in _texts(proposal['evidence'], 'evidence'):
        if pointer not in explicit_ids and not evidence.resolve_pointer(pack, pointer):
            raise ValueError(f'proposal.json: evidence {pointer!r} names no file or evidence_id in the pack')
    differs = proposal.get('differs_from', [])
    if not isinstance(differs, list) or not all(
        isinstance(item, dict)
        and set(item) == {'run', 'iteration', 'how'}
        and isinstance(item['run'], str)
        and type(item['iteration']) is int
        and isinstance(item['how'], str)
        and item['how'].strip()
        for item in differs
    ):
        raise ValueError('proposal.json: differs_from must be a list of {"run", "iteration", "how"}')
    return proposal


def patch_id(repository: Path, base: str, commit: str) -> str:
    """``git patch-id --stable`` of the commit's diff from the base."""
    # --text: a committed .gitattributes can't make a repeat look binary, and so new.
    diff = guard.git(repository, 'diff', '--text', *guard.DIFF, base, commit)
    return guard.git(repository, 'patch-id', '--stable', input=diff).split()[0]


def diff_size(repository: Path, base: str, commit: str) -> tuple[list[str], int]:
    """The files the commit changes and its lines added and deleted, as the guard counts them."""
    records = [
        record.split('\t', 2)
        for record in guard.git(repository, 'diff', '--numstat', '-z', '--text', *guard.DIFF, base, commit).split('\0')
        if record
    ]
    return (
        sorted(path for _, _, path in records),
        sum(int(count) for *counts, _ in records for count in counts if count != '-'),
    )


def earlier_iterations(runs: list[Path]) -> list[tuple[str, dict[str, Any]]]:
    return [(run.name, entry) for run in runs for entry in ledger.read(run) if entry['kind'] == 'iteration']


def earlier_proposals_summary(runs: list[Path]) -> list[dict[str, Any]]:
    """Structured list of earlier proposals with their verdicts (and confirmations) for the pack."""
    summaries: list[dict[str, Any]] = []
    for run in runs:
        entries = ledger.read(run)
        confirmations = {
            ledger._body(entry)['iteration']: ledger._body(entry)['verdict']
            for entry in entries
            if entry['kind'] == 'confirmation'
        }
        for entry in entries:
            if entry['kind'] != 'iteration':
                continue
            body = ledger._body(entry)
            item: dict[str, Any] = {
                'run': run.name,
                'iteration': body['iteration'],
                'verdict': body['verdict']['verdict'],
                'reasons': list(body['verdict']['reasons']),
                'proposal': body.get('proposal'),
            }
            if body['iteration'] in confirmations:
                item['confirmation'] = confirmations[body['iteration']]
            summaries.append(item)
    return summaries


def check_attempt(
    worktree: Path,
    base: str,
    commit: str,
    proposal: dict[str, Any],
    pack: Path,
    earlier: list[tuple[str, dict[str, Any]]],
) -> dict[str, Any]:
    """The attempt's commit checked against the proposal and earlier iterations, or a ValueError saying why."""
    files, lines = diff_size(worktree, base, commit)
    patch = patch_id(worktree, base, commit)
    for run, raw_entry in earlier:
        entry = ledger._body(raw_entry)
        # An invalid iteration said nothing about its idea, which may be tried again.
        if entry['verdict']['verdict'] != 'invalid' and (entry.get('candidate') or {}).get('patch_id') == patch:
            raise ValueError(f"The change repeats the patch of {run} #{entry['iteration']}")
    if sorted(proposal['files']) != files:
        raise ValueError(f'proposal.json: files must list exactly the files the change touches, {files}')
    named = {(item['run'], item['iteration']) for item in proposal.get('differs_from', [])}
    for run, raw_entry in earlier:
        entry = ledger._body(raw_entry)
        before = entry.get('proposal') or {}
        if (
            entry['verdict']['verdict'] == 'rejected'
            and before.get('category') == proposal['category']
            and sorted(before.get('files', [])) == files
            and (run, entry['iteration']) not in named
        ):
            raise ValueError(
                f"Category {proposal['category']} and files {files} are those of rejected "
                f'{run} #{entry["iteration"]}; change something else, or name it in differs_from '
                'and say how this differs'
            )
    return dict(proposal=proposal, commit=commit, patch_id=patch, diff=dict(files=len(files), lines=lines))


def _format_guards(loaded: settings.Settings) -> str:
    lines: list[str] = []
    for g in loaded.guards:
        if g.margin_kind == 'ratio':
            lines.append(f'  - `{g.name}` ({g.metric}, {g.direction}, ratio <= {g.margin_value}x baseline)')
        elif g.margin_kind == 'absolute':
            lines.append(f'  - `{g.name}` ({g.metric}, {g.direction}, margin {g.margin_value})')
        else:
            lines.append(f'  - `{g.name}` ({g.metric}, {g.direction}, noise-derived {g.noise_key or g.name})')
    return '\n'.join(lines)


def prompt(
    branch: str,
    base: str,
    ideas: list[str],
    loaded: settings.Settings,
    *,
    agent_prompt: Path | None = None,
    seeds: Path | None = None,
) -> str:
    """Everything the proposer is told, except the refusals of earlier attempts."""
    core_prompt = PROMPT.read_text(encoding='utf-8').rstrip()
    resolved_agent_prompt = agent_prompt or (loaded.path.parent / 'proposer.md')
    agent_section = (
        '\n\n' + resolved_agent_prompt.read_text(encoding='utf-8').strip()
        if resolved_agent_prompt.is_file()
        else ''
    )
    resolved_seeds = seeds or (loaded.path.parent / 'seeds.md')
    if not resolved_seeds.is_file():
        resolved_seeds = SEEDS
    seeds_section = resolved_seeds.read_text(encoding='utf-8').strip() if resolved_seeds.is_file() else ''

    variables = ''.join(f'    {name}={path}\n' for name, path in PATHS.items())
    harness = loaded.harness
    layout_note = (
        f'the `{harness.location}` harness directory of `{loaded.name}`'
        if harness.layout == 'in_repo_dir'
        else f'the `{loaded.name}` harness'
    )
    editable_note = (
        f"- Only change paths matching: {', '.join(f'`{rule}`' for rule in harness.editable_paths)}.\n"
        if harness.editable_paths
        else ''
    )
    protected_rules = harness.protected_paths
    protected_line = (
        f"- Never change these paths: {', '.join(f'`{rule}`' for rule in protected_rules)}.\n"
        if protected_rules
        else ''
    )
    stages = ', '.join(f'`{stage}`' for stage in loaded.stage_names)
    parts = [
        core_prompt + agent_section,
        f"""## This iteration

`$WORK` is a clean copy of {layout_note} at the baseline commit `{base}`, which becomes
branch `{branch}`. It is not a Git repository: edit the files, and the loop commits them.
Each shell command starts afresh, so set the variables it uses:

{variables}
`$PACK` is a read-only copy of the climb-only evidence pack (check and held-out cases are
excluded); write `proposal.json` at `$PROPOSAL`.

Declared stages (`diagnosis.bottleneck_stage` must name one of these or `stage_a->stage_b`):
{stages}

Optimization target: `{loaded.primary_metric.direction}` `{loaded.primary_metric.name}` (target gain {loaded.primary_metric.target_gain}).
Non-regression guards:
{_format_guards(loaded)}

Limits:

- At most {harness.max_diff_files} files and {harness.max_diff_lines} lines changed (added plus deleted), and no binary file.
{editable_note}{protected_line}- Never change these files, in any folder: {', '.join(f'`{name}`' for name in sorted(guard.GIT_SETTINGS_FILES))}.
- Add no link and no `.git` entry.""",
        f"""## Ideas tried before

One line each: run and iteration, verdict, category, hypothesis, files and reasons (full records are in `$PACK/proposals.json`).

{chr(10).join(f'- {line}' for line in ideas) or 'None yet.'}""",
    ]
    if seeds_section:
        parts.append(seeds_section)
    return '\n\n'.join(parts) + '\n'


def refusal_text(refusals: list[dict[str, Any]]) -> str:
    if not refusals:
        return ''
    lines = ''.join(f"- Attempt {refusal['attempt']}: {refusal['reason']}\n" for refusal in refusals)
    return (
        '\n## Refused attempts\n\nThese attempts were refused, and `$WORK` is back at the baseline. '
        f'Fix what was refused:\n\n{lines}'
    )


def clone(root: Path, url: str, baseline: str, *, cache_name: str = 'harness') -> tuple[Path, str]:
    """The loop's own clone, made if absent and fetched, and the baseline commit in it."""
    repository = root / '.cache/loop' / cache_name
    if not (repository / '.git').exists():
        repository.parent.mkdir(parents=True, exist_ok=True)
        guard.git(repository.parent, 'clone', '--quiet', '--no-checkout', url, str(repository))
    guard.git(repository, 'fetch', '--quiet', '--tags', '--force', '--prune', 'origin')
    # A name resolves as the remote has it now, never as the clone first saw it.
    candidates = (
        [baseline]
        if re.fullmatch(r'[0-9a-f]{7,64}', baseline)
        else [f'refs/remotes/origin/{baseline}', f'refs/tags/{baseline}']
    )
    for candidate in candidates:
        try:
            return repository, guard.git(
                repository, 'rev-parse', '--verify', '--end-of-options', f'{candidate}^{{commit}}'
            ).strip()
        except RuntimeError:
            continue
    raise ValueError(f'No commit, remote branch or tag {baseline!r} in {url}')


def _discover_repo_root(start: Path, fallback: Path) -> str:
    for probe in (start, fallback):
        if probe.exists():
            try:
                return guard.git(probe, 'rev-parse', '--show-toplevel').strip()
            except RuntimeError:
                continue
    raise ValueError(f'Unable to determine git repository for in_repo_dir harness from {start} or {fallback}')


def prepare_repository(
    loaded: settings.Settings,
    baseline: str | None,
    root: Path,
    *,
    url: str | None = None,
) -> tuple[Path, str, str | None]:
    """Resolve the harness clone, baseline commit, and optional ``in_repo_dir`` subdirectory."""
    harness = loaded.harness
    target_rev = baseline or harness.baseline_commit
    if harness.layout == 'external_repo':
        source_url = url or harness.location
        repo_name = PurePosixPath(harness.location.rstrip('/')).name.removesuffix('.git') or loaded.name
        cache_name = repo_name if loaded.name == 'review' else f'{loaded.name}/{repo_name}'
        repository, base = clone(root, source_url, target_rev, cache_name=cache_name)
        return repository, base, None
    if harness.layout == 'in_repo_dir':
        rel = PurePosixPath(harness.location.strip('/'))
        subdir = rel.as_posix()
        if not subdir or subdir == '.' or rel.is_absolute() or '..' in rel.parts:
            raise ValueError(f'Invalid harness.location for in_repo_dir: {harness.location!r}')
        source_url = url or _discover_repo_root(loaded.path.parent, root)
        cache_name = loaded.name if loaded.name == 'review' else f'{loaded.name}/repo'
        if (
            url is None
            and target_rev != 'HEAD'
            and not target_rev.startswith(('refs/', 'origin/'))
            and not re.fullmatch(r'[0-9a-f]{7,64}', target_rev)
        ):
            remote_ref = f'refs/remotes/origin/{target_rev}'
            try:
                resolved_sha = guard.git(
                    Path(source_url),
                    'rev-parse',
                    '--verify',
                    '--end-of-options',
                    f'{remote_ref}^{{commit}}',
                ).strip()
            except RuntimeError:
                resolved_sha = None
            if resolved_sha:
                repo_cache = root / '.cache/loop' / cache_name
                if not (repo_cache / '.git').exists():
                    repo_cache.parent.mkdir(parents=True, exist_ok=True)
                    guard.git(repo_cache.parent, 'clone', '--quiet', '--no-checkout', source_url, str(repo_cache))
                guard.git(
                    repo_cache,
                    'fetch',
                    '--quiet',
                    source_url,
                    f'+{remote_ref}:refs/loop-baselines/{target_rev}',
                )
                target_rev = resolved_sha
        repository, base = clone(root, source_url, target_rev, cache_name=cache_name)
        if not guard.git(repository, 'ls-tree', '-d', '--name-only', base, '--', subdir).strip():
            raise ValueError(f'Harness directory {subdir!r} not found at commit {base}')
        return repository, base, subdir
    raise ValueError(f'Unsupported harness.layout: {harness.layout!r}')


def image(chosen: proposers.Adapter) -> str:
    """The adapter's image, built from its Dockerfile when absent."""
    if subprocess.run(['docker', 'image', 'inspect', chosen.image], capture_output=True).returncode:
        subprocess.run(
            ['docker', 'build', '--quiet', '--tag', chosen.image, '-'],
            input=chosen.dockerfile.encode(),
            check=True,
            capture_output=True,
        )
    return chosen.image


def container(slot: dict[str, str], scratch: Path, name: str) -> list[str]:
    """The docker command running the slot's CLI with only the two inputs, output, and login."""
    chosen = proposers.adapter(slot)
    access = chosen.login(slot, scratch / 'login')
    mounts = [
        (scratch / 'work', PATHS['WORK'], 'rw'),
        (scratch / 'evidence', PATHS['PACK'], 'ro'),
        (scratch / 'out', '/out', 'rw'),
        *[(mount.source, mount.target, mount.mode) for mount in access.mounts],
    ]
    variables = (
        {key: os.environ[key] for key in ENVIRONMENT if key in os.environ}
        | dict(HOME='/tmp', **PATHS)
        | dict(access.variables)
    )
    return [
        'docker',
        'run',
        '--rm',
        '--interactive',
        '--init',
        '--name',
        name,
        '--workdir',
        PATHS['WORK'],
        # As the operator, so every file it leaves can be removed; with no privileges to gain.
        '--user',
        f'{os.getuid()}:{os.getgid()}',
        '--cap-drop',
        'ALL',
        '--security-opt',
        'no-new-privileges',
        '--pids-limit',
        '1024',
        '--memory',
        '8g',
        *[part for source, target, mode in mounts for part in ('--volume', f'{source}:{target}:{mode}')],
        *[part for key, value in variables.items() for part in ('--env', f'{key}={value}')],
        *[part for key in access.passed for part in ('--env', key)],
        image(chosen),
        *chosen.command(slot),
    ]


def stop(name: str) -> None:
    subprocess.run(['docker', 'rm', '--force', name], capture_output=True)


def export(repository: Path, base: str, target: Path, *, subdir: str | None = None) -> None:
    """The baseline's tracked harness files, with no Git folder, for the proposer to edit."""
    target.mkdir()
    cmd = [guard.GIT, *guard.GIT_OPTIONS, '-C', str(repository), 'archive', '--format=tar', base]
    if subdir is not None:
        cmd.extend(['--', subdir])
    archive = subprocess.run(cmd, capture_output=True, check=True, env=os.environ | guard.ISOLATED).stdout
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        tar.extractall(target, filter='tar')


def _entries(folder: Path) -> dict[str, os.stat_result]:
    """Every file and link under a folder, by relative path, without following links."""
    found = {}
    for directory, folders, files in os.walk(folder):
        for name in folders + files:
            path = Path(directory) / name
            info = path.lstat()
            # A folder is listed only when it is a Git folder, which a change may never add.
            if not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode) or name.casefold() == '.git':
                found[path.relative_to(folder).as_posix()] = info
        folders[:] = [name for name in folders if not (Path(directory) / name).is_symlink()]
    return found


def _under_subdir(path: str, subdir: str | None) -> bool:
    if subdir is None:
        return True
    return path == subdir or path.startswith(f'{subdir}/')


def apply(work: Path, worktree: Path, *, subdir: str | None = None) -> None:
    """Make the worktree's harness files the proposer's edited copy, refusing unsafe paths."""
    edited, current = _entries(work), _entries(worktree)
    # The worktree's own .git file is Git's, not part of the change.
    current = {
        path: info
        for path, info in current.items()
        if path != '.git' and not path.startswith('.git/') and _under_subdir(path, subdir)
    }
    for path, info in edited.items():
        if subdir is not None and not _under_subdir(path, subdir):
            raise ValueError(f'The change writes outside harness directory {subdir}: {path}')
        # Casefolded: on a disk that ignores case, as macOS's does by default, .GIT is .git.
        if '.git' in (part.casefold() for part in PurePosixPath(path).parts):
            raise ValueError(f'The change adds a .git entry: {path}')
        if info.st_size > MAX_FILE_BYTES:
            raise ValueError(f'The change holds a file over {MAX_FILE_BYTES} bytes: {path}')
        if stat.S_ISLNK(info.st_mode):
            if path not in current or os.readlink(work / path) != os.readlink(worktree / path):
                raise ValueError(f'The change adds or alters a link: {path}')
        elif not stat.S_ISREG(info.st_mode):
            raise ValueError(f'The change adds a special file: {path}')
        elif path in current and stat.S_ISLNK(current[path].st_mode):
            raise ValueError(f'The change replaces a link with a file: {path}')
    for path in current:
        if path not in edited:
            (worktree / path).unlink()
    for path, info in edited.items():
        if stat.S_ISLNK(info.st_mode):
            continue
        target = worktree / path
        if not target.parent.resolve().is_relative_to(worktree.resolve()):
            raise ValueError(f'The change writes outside the worktree: {path}')
        if target.exists() and os.path.samefile(target, worktree / '.git'):
            raise ValueError("The change writes over the worktree's Git file: " + path)
        if target.is_dir() and not target.is_symlink():
            # A folder of the baseline replaced by a file; its files were deleted above.
            shutil.rmtree(target)
        data = (work / path).read_bytes()
        if not target.is_file() or target.read_bytes() != data:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        target.chmod(0o755 if info.st_mode & stat.S_IXUSR else 0o644)


def commit_change(worktree: Path, message: str) -> str:
    """Commit the worktree's changes once, as the loop, and return the commit."""
    guard.git(worktree, 'add', '--all')
    if not guard.git(worktree, 'status', '--porcelain'):
        raise ValueError('The proposer changed nothing; change one thing in $WORK')
    # Set as variables, which outrank any identity in the operator's environment or configuration.
    identity = {
        f'GIT_{role}_{key}': value
        for role in ('AUTHOR', 'COMMITTER')
        for key, value in (('NAME', 'Loop proposer'), ('EMAIL', 'proposer@loop.invalid'))
    }
    guard.git(
        worktree,
        'commit',
        '--quiet',
        '--no-verify',
        '--file=-',
        input=message.rstrip('\n') + '\n',
        environment=identity,
    )
    return guard.git(worktree, 'rev-parse', 'HEAD').strip()


def copy_pack(
    pack: Path,
    target: Path,
    loaded: settings.Settings | contract.AgentSettings,
    *,
    earlier_proposals: Sequence[Mapping[str, Any]] | None = None,
) -> None:
    """A validated, climb-only, read-only copy of the evidence pack, refusing links and non-climb cases."""
    evidence.validate_pack(pack, loaded)
    shutil.copytree(pack, target)
    if earlier_proposals is not None or not (target / 'proposals.json').exists():
        proposals_path = target / 'proposals.json'
        if proposals_path.exists():
            proposals_path.chmod(0o644)
        target.chmod(0o755)
        evidence._write_json(proposals_path, list(earlier_proposals or ()))
    evidence._set_mode(target, 0o444, 0o555)


def _remove(folder: Path) -> None:
    """Remove a scratch folder, read-only parts too, without following links into other places."""
    for path in [folder, *folder.rglob('*')]:
        if path.is_dir() and not path.is_symlink():
            path.chmod(0o755)
    shutil.rmtree(folder, ignore_errors=True)


def propose(
    run: str,
    baseline: str,
    pack: Path,
    loaded: settings.Settings,
    *,
    root: Path = ROOT,
    url: str | None = None,
    timeout: float = TIMEOUT_SECONDS,
    agent_prompt: Path | None = None,
    seeds: Path | None = None,
    categories: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Run the proposer until it makes an acceptable change or uses up its attempts."""
    paths = loop_paths.agent_paths(root, loaded.name)
    runs = sorted(path.parent for path in paths.runs_dir.glob('*/ledger.jsonl'))
    earlier = earlier_iterations(runs)
    n = 1 + max((ledger._body(entry)['iteration'] for name, entry in earlier if name == run), default=0)
    slot = loaded['proposer']
    proposers.adapter(slot)
    repository, base, subdir = prepare_repository(loaded, baseline, root, url=url)
    branch, worktree = f'loop/{run}/{n}', paths.worktrees_dir / f'{run}-{n}'
    guard.git(repository, 'worktree', 'prune')
    if worktree.exists() or guard.git(repository, 'branch', '--list', branch).strip():
        raise ValueError(
            f'{worktree} or the branch {branch} already exists: iteration {n} was proposed '
            'without a ledger entry. Record it, or remove both'
        )
    logs = paths.logs_dir / f'{run}-{n}'
    scratch, made = Path(tempfile.mkdtemp(prefix='loop-propose-')), False
    try:
        copy_pack(
            Path(pack),
            scratch / 'evidence',
            loaded,
            earlier_proposals=earlier_proposals_summary(runs),
        )
        guard.git(repository, 'worktree', 'add', '--quiet', '-b', branch, str(worktree), base)
        made = True
        logs.mkdir(parents=True, exist_ok=True)
        ideas = ledger.ideas(runs)
        result: dict[str, Any] = dict(
            run=run,
            iteration=n,
            proposer=slot,
            baseline=base,
            branch=branch,
            worktree=str(worktree),
            logs=str(logs),
            proposal=None,
            commit=None,
            patch_id=None,
            diff=None,
            attempts=0,
            refusals=[],
        )
        for attempt in range(1, loaded['max_proposal_attempts'] + 1):
            result['attempts'] = attempt
            for folder in ('work', 'out', 'login'):
                _remove(scratch / folder)
            export(repository, base, scratch / 'work', subdir=subdir)
            for folder in ('out', 'login'):
                (scratch / folder).mkdir()
            stdin = logs / f'attempt-{attempt}.prompt.md'
            stdin.write_text(
                prompt(branch, base, ideas, loaded, agent_prompt=agent_prompt, seeds=seeds)
                + refusal_text(result['refusals']),
                encoding='utf-8',
            )
            name = f'loop-propose-{run}-{n}-{attempt}'
            try:
                returncode, _ = guard.run_bounded(
                    launch(slot, scratch, name),
                    scratch,
                    dict(os.environ),
                    logs / f'attempt-{attempt}.log',
                    timeout,
                    stdin=stdin,
                )
            finally:
                stop(name)
            try:
                if returncode is None:
                    raise ValueError(f'The proposer ran past {timeout} seconds')
                if returncode:
                    raise ValueError(f'The proposer exited {returncode}')
                proposal = read_proposal(
                    scratch / 'out/proposal.json',
                    scratch / 'evidence',
                    loaded,
                    categories=categories,
                )
                apply(scratch / 'work', worktree, subdir=subdir)
                commit = commit_change(worktree, proposal['message'])
                return result | check_attempt(worktree, base, commit, proposal, scratch / 'evidence', earlier)
            except (ValueError, RuntimeError, OSError, MemoryError) as error:
                result['refusals'].append(dict(attempt=attempt, reason=str(error)))
                guard.git(worktree, 'checkout', '--quiet', '--force', '-B', branch, base)
                guard.git(worktree, 'clean', '-ffdxq')
        return result | dict(reason=f'No proposal: all {result["attempts"]} attempts were refused')
    except BaseException:
        # Set-up or the container failed, not the proposer: leave nothing that blocks the next try.
        if made:
            guard.git(repository, 'worktree', 'remove', '--force', str(worktree))
            guard.git(repository, 'branch', '--delete', '--force', branch)
        raise
    finally:
        _remove(scratch)


# How each attempt's command is made; tests run a stand-in on the host instead.
launch = container


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--run', required=True, type=ledger._run_name, help='The run, a folder name under loop-runs/')
    parser.add_argument('--baseline', default=None, help='The baseline commit to change (defaults to harness.baseline_commit)')
    parser.add_argument('--evidence', required=True, type=Path, help='The climb evidence pack folder')
    parser.add_argument('--timeout', type=float, default=TIMEOUT_SECONDS, help='Seconds each proposer attempt may run')
    parser.add_argument('--agent', type=Path, default=None, help='Path to agent settings TOML')
    arguments = parser.parse_args(argv)
    try:
        loaded = settings.load() if arguments.agent is None else settings.load(arguments.agent)
        baseline = arguments.baseline or loaded.harness.baseline_commit
        result = propose(
            arguments.run,
            baseline,
            arguments.evidence,
            loaded,
            root=ROOT,
            timeout=arguments.timeout,
        )
    except Exception as error:
        print(json.dumps(dict(error=f'{type(error).__name__}: {error}'), indent=2))
        return 2
    print(json.dumps(result, indent=2))
    return 0 if result['proposal'] else 1


if __name__ == '__main__':
    sys.exit(main())
