"""Remove what the loop no longer needs, keeping what records it.

    .venv/bin/python -m loop.prune --run <run> [--dry-run]
    .venv/bin/python -m loop.prune --expired [--dry-run]

Run it from the repository root, as ``loop.iterate``; the loop calls ``prune`` between
iterations. The ledger ``loop-runs/<run>/ledger.jsonl`` decides. For every iteration
n rejected or invalid, it removes at once:

- its catalogs, ``artifacts/loop/<run>-<n>-climb/catalog`` and ``-check/catalog``,
  keeping their ``summary.json``;
- its candidate build, ``.cache/daydream-candidates/<commit>/``;
- its worktree, ``.cache/loop/worktrees/<run>-<n>``, when ``loop.iterate`` couldn't
  remove it; the branch stays in the clone;
- the Docker images its trials built and left behind;

and its jobs, the ``jobs/`` folders its summaries list, once ``keep_rejected_jobs``
later iterations are in the ledger. Nothing else is touched: not the ledger, the
patches, the round summaries, the proposer's logs, the evidence pack, the baseline's
builds, catalogs and jobs, an accepted iteration's files, or ``confirmations/``.

Harbor's docker environment at the pinned revision builds a trial's image with
``docker compose build`` in the project named for ``<trial>__env``, made lowercase
with every character outside ``a-z0-9_-`` turned to ``-``; its compose build file names
no image, so Compose names it ``<project>-main``. With the suite's ``delete: true``
Harbor removes it when the trial ends (``down --rmi local``), so the images left are
those of trials that never ended. The build cache is not pruned: ``docker builder
prune`` can't select one catalog's cache, and a candidate's layers sit on layers every
catalog shares.

``--expired`` removes, across every run, what no run can use again; ``loop.run`` calls it
each time it starts or resumes, so nothing needs remembering. A ``loop.rounds`` folder,
``artifacts/loop/<name>/`` or one under ``confirmations/``, is expired once its newest
round finished more than ``baseline_max_age_days`` ago, the age past which no baseline is
compared with: then its catalog, its jobs, the images its trials left behind and, for
a baseline, its evidence pack ``.cache/loop/evidence/<name>`` go, as does a pack that age
whose baseline's folder is gone. These stay, whatever
their age: the ``summary.json`` of every folder; the ledgers and patches; and under
``confirmations/``, ``uses.json``, each candidate's ``verdict.json``, ``result.json`` and
``request.json``. Nothing is expired while a round of it is still started, nor a
confirmation with no verdict yet, nor anything of a run whose ledger doesn't end in a stop,
or that ``loop.run`` is resuming, which a resume may still need: its own folders, its
baseline's and its baseline's held-out rounds.

``--dry-run`` lists what would go and removes nothing. Prints JSON: each item with its
bytes, their total ``bytes`` and ``bytes_freed``. An image's bytes are Docker's size,
which counts the layers it shares with other images. Exits 1 when an item couldn't be
removed, and 2 with an ``error`` when it refuses to run: while an iteration of the run
is in progress, one with a log folder, worktree or rounds and no ledger entry, unless
called by the loop between iterations.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import glob
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

from loop import confirm, evidence, guard, iterate, ledger, rounds, settings

ROOT = Path(__file__).resolve().parents[1]
# benchmarks.daydream.build's CANDIDATES and loop.propose's folders, under the root.
CANDIDATES = Path('.cache/daydream-candidates')
WORKTREES, LOGS = Path('.cache/loop/worktrees'), Path('.cache/loop/logs')
STAGES = ('climb', 'check')


def docker(*arguments: str) -> subprocess.CompletedProcess:
    """Every Docker command goes through here."""
    return subprocess.run(['docker', *arguments], capture_output=True, text=True, check=False)


def size(path: Path) -> int:
    """The bytes of a file, or of the files under a folder, links counted as themselves."""
    if not path.is_dir() or path.is_symlink():
        return path.lstat().st_size
    return sum((Path(folder) / name).lstat().st_size for folder, _, names in os.walk(path) for name in names)


def image(trial: str) -> str:
    """The image Harbor's docker environment builds for a trial, as the docstring says."""
    project = re.sub(r'[^a-z0-9_-]', '-', f'{trial}__env'.lower())
    return f'{project if re.match("[a-z0-9]", project) else "0" + project}-main'


def started(run: str, numbers: set[int], root: Path) -> list[int]:
    """Iterations of the run with a log folder, worktree or rounds but no ledger entry."""
    pattern = re.compile(rf'{re.escape(run)}-(\d+)(-climb|-check)?')
    found = {int(match[1]) for folder in (root / LOGS, root / WORKTREES, root / rounds.ARTIFACTS) if folder.is_dir()
             for path in folder.iterdir() if (match := pattern.fullmatch(path.name))}
    return sorted(found - numbers)


def _jobs(name: str, root: Path) -> list[str]:
    path = root / rounds.ARTIFACTS / name / 'summary.json'
    return [entry['job'] for entry in json.loads(path.read_text())['jobs']] if path.exists() else []


def _images(wanted: list[tuple[int, str]]) -> list[dict]:
    """The wanted images Docker has, with its size for each."""
    if not wanted:
        return []
    listing = docker('image', 'ls', '--format', '{{.Repository}}')
    if listing.returncode:
        raise RuntimeError(f'docker image ls failed: {listing.stderr.strip()}')
    found = [(n, name) for n, name in wanted if name in set(listing.stdout.split())]
    if not found:
        return []
    sizes = docker('image', 'inspect', '--format', '{{.Size}}', *(name for _, name in found))
    if sizes.returncode:
        raise RuntimeError(f'docker image inspect failed: {sizes.stderr.strip()}')
    return [dict(iteration=n, kind='image', image=name, bytes=int(bytes_))
            for (n, name), bytes_ in zip(found, sizes.stdout.split(), strict=True)]


def _remove(item: dict, root: Path) -> None:
    if item['kind'] == 'image':
        # Harbor removes a trial's image when the trial stops; one left behind belongs to a trial whose Harbor
        # died, and its Compose project's containers still hold it. Take the project down, then the image.
        project = item['image'].removesuffix('-main')
        docker('compose', '--project-name', project, 'down', '--rmi', 'local', '--volumes', '--remove-orphans')
        if item['image'] in docker('image', 'ls', '--format', '{{.Repository}}').stdout.split():
            result = docker('image', 'rm', item['image'])
            if result.returncode:
                raise RuntimeError(f'docker image rm failed: {result.stderr.strip()}')
    elif item['kind'] == 'evidence':
        # Made read-only by loop.evidence; writable again so its files can be unlinked.
        evidence._set_mode(root / item['path'], 0o644, 0o755)
        shutil.rmtree(root / item['path'])
    elif item['kind'] == 'worktree':
        guard.git(root / iterate.CLONE, 'worktree', 'remove', '--force', str(root / item['path']))
    else:
        shutil.rmtree(root / item['path'])


def prune(run: str, loaded: settings.Settings, *, dry_run: bool = False, between_iterations: bool = False,
          root: Path = ROOT) -> dict:
    """Remove, or with dry_run list, what the run's rejected and invalid iterations no longer need."""
    entries = ledger.read(root / 'loop-runs' / run)
    if not entries:
        raise ValueError(f'No ledger at {root / "loop-runs" / run / "ledger.jsonl"}')
    iterations = [entry for entry in entries if entry['kind'] == 'iteration']
    numbers = {entry['iteration'] for entry in iterations}
    if not between_iterations and (running := started(run, numbers, root)):
        raise RuntimeError(f'Iteration {running[0]} of {run} has started and has no ledger entry: wait for it '
                           'to finish, or record it if it died')
    paths, wanted = [], []
    for entry in iterations:
        n = entry['iteration']
        if entry['verdict']['verdict'] == 'accepted-on-dev':
            continue
        names = [f'{run}-{n}-{stage}' for stage in STAGES]
        jobs = [root / rounds.JOBS / job for name in names for job in _jobs(name, root)]
        paths += [(n, 'catalog', root / rounds.ARTIFACTS / name / 'catalog') for name in names]
        commit = entry.get('candidate', {}).get('commit')
        if commit and commit != entries[0]['baseline_commit']:
            paths.append((n, 'candidate build', root / CANDIDATES / commit))
        paths.append((n, 'worktree', root / WORKTREES / f'{run}-{n}'))
        wanted += [(n, image(trial.name)) for job in jobs if job.is_dir() for trial in sorted(job.iterdir())
                   if trial.is_dir()]
        if sum(later > n for later in numbers) >= loaded['keep_rejected_jobs']:
            paths += [(n, 'job', job) for job in jobs]
    # Reported relative to the root; removed at root / path, whatever the working directory.
    items = [dict(iteration=n, kind=kind, path=str(path.relative_to(root)), bytes=size(path))
             for n, kind, path in paths if path.exists() or path.is_symlink()]
    # The images first, since their names come from the jobs' trial folders. Docker failing to list them
    # leaves one error behind, not every other item.
    try:
        images = _images(wanted)
    except RuntimeError as error:
        images = [dict(iteration=None, kind='image', image=None, bytes=0, error=str(error))]
    return dict(run=run) | _apply(images + items, dry_run, root)


def _in_use(root: Path, resuming: str | None) -> tuple[set[Path], set[str]]:
    """What a run whose ledger doesn't end in a stop, or the one being resumed, may still use: its ``loop.rounds``
    folders and its baseline's, and its baseline commits, whose held-out rounds ``loop.confirm`` reuses."""
    folders, commits, runs = set(), set(), root / 'loop-runs'
    summaries = {hashlib.sha256(path.read_bytes()).hexdigest(): path.parent
                 for path in (root / rounds.ARTIFACTS).glob('*/summary.json')}
    for folder in sorted(runs.iterdir()) if runs.is_dir() else []:
        entries = ledger.read(folder) if (folder / 'ledger.jsonl').is_file() else []
        if not entries or entries[-1]['kind'] == 'stop' and folder.name != resuming:
            continue
        start = entries[0]
        folders |= set((root / rounds.ARTIFACTS).glob(f'{glob.escape(start["run"])}-*'))
        if base := summaries.get(start['baseline_summary_sha256']):
            folders |= {base, base.with_name(f'{base.name}-check')}
        commits.add(start['baseline_commit'])
    return folders, commits


def _needed(folder: Path, jobs_dir: Path, in_use: tuple[set[Path], set[str]], age_days: float, at: datetime,
            root: Path) -> bool:
    """Whether a ``loop.rounds`` folder may still be scored or read: in use, started, unconfirmed or recent."""
    folders, commits = in_use
    summary = json.loads((folder / 'summary.json').read_text())
    if folder in folders or any(entry['state'] == 'started' for entry in summary.get('jobs', [])):
        return True
    if folder.is_relative_to(root / confirm.CONFIRMATIONS):
        # <candidate>/<benchmark> or baselines/<commit>/<benchmark>, under pilots/<N>/ for a pilot.
        side = folder.parent
        if side.parent.name == 'baselines' and side.name in commits:
            return True
        if side.parent.name != 'baselines' and not (side / 'verdict.json').exists():
            return True
    return (at - rounds.finished_at(folder / 'summary.json', jobs_dir)).total_seconds() / 86400 <= age_days


def expired(loaded: settings.Settings, *, dry_run: bool = False, root: Path = ROOT, at: datetime | None = None,
            resuming: str | None = None) -> dict:
    """Remove, or with dry_run list, the catalogs, jobs, images and evidence packs of every ``loop.rounds``
    folder older than ``baseline_max_age_days`` that nothing still needs, keeping every record."""
    at, in_use, held_out = at or datetime.now(timezone.utc), _in_use(root, resuming), root / confirm.CONFIRMATIONS
    found = [(path.parent, root / rounds.JOBS) for path in sorted((root / rounds.ARTIFACTS).glob('*/summary.json'))]
    found += [(path.parent, path.parent / 'jobs') for path in sorted(held_out.rglob('summary.json'))
              if 'jobs' not in path.relative_to(held_out).parts]
    paths, wanted = [], []
    for folder, jobs_dir in found:
        if _needed(folder, jobs_dir, in_use, loaded['baseline_max_age_days'], at, root):
            continue
        name = str(folder.relative_to(root))
        jobs = [jobs_dir / entry['job'] for entry in json.loads((folder / 'summary.json').read_text())['jobs']]
        wanted += [(name, image(trial.name)) for job in jobs if job.is_dir() for trial in sorted(job.iterdir())
                   if trial.is_dir()]
        paths.append((name, 'catalog', folder / 'catalog'))
        if folder.is_relative_to(held_out):
            # A confirmation's jobs folder is its own.
            paths.append((name, 'job', jobs_dir))
        else:
            paths += [(name, 'job', job) for job in jobs]
            paths.append((name, 'evidence', root / iterate.EVIDENCE / folder.name))
    # A pack whose baseline's summary is gone can't be used again.
    packs = root / iterate.EVIDENCE
    paths += [(str(pack.relative_to(root)), 'evidence', pack) for pack in sorted(packs.iterdir() if packs.is_dir() else [])
              if not (root / rounds.ARTIFACTS / pack.name / 'summary.json').exists()
              and (at.timestamp() - pack.stat().st_mtime) / 86400 > loaded['baseline_max_age_days']]
    items = [dict(name=name, kind=kind, path=str(path.relative_to(root)), bytes=size(path))
             for name, kind, path in paths if path.exists() or path.is_symlink()]
    try:
        images = [dict(name=item.pop('iteration'), **item) for item in _images(wanted)]
    except RuntimeError as error:
        images = [dict(name=None, kind='image', image=None, bytes=0, error=str(error))]
    return _apply(images + items, dry_run, root)


def _apply(items: list[dict], dry_run: bool, root: Path) -> dict:
    """Remove the items, unless dry_run, recording each one's error; the totals."""
    if not dry_run:
        for item in items:
            if 'error' in item:
                continue
            try:
                _remove(item, root)
            except (OSError, RuntimeError) as error:
                item['error'] = str(error)
    total = sum(item['bytes'] for item in items)
    return dict(dry_run=dry_run, items=items, bytes=total,
                bytes_freed=0 if dry_run else sum(item['bytes'] for item in items if 'error' not in item))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    which = parser.add_mutually_exclusive_group(required=True)
    which.add_argument('--run', type=ledger._run_name, help='The run, a folder name under loop-runs/')
    which.add_argument('--expired', action='store_true', help='What no run can use again, across every run')
    parser.add_argument('--dry-run', action='store_true', help='List what would go and its size; remove nothing')
    parser.add_argument('--agent', type=Path, default=None, help='Path to agent settings TOML')
    arguments = parser.parse_args(argv)
    try:
        if arguments.expired:
            loaded = settings.load() if arguments.agent is None else settings.load(arguments.agent)
            result = expired(loaded, dry_run=arguments.dry_run, root=ROOT)
            print(json.dumps(result, indent=2))
            return 1 if any('error' in item for item in result['items']) else 0
        # The run's own settings, as it recorded them at its start.
        entries = ledger.read(ROOT / 'loop-runs' / arguments.run)
        recorded = (entries[0].get('settings', {}) if entries else {})
        overrides = {key: value for key, value in recorded.items()
                     if key in settings.SETTINGS or key in settings.DERIVED}
        loaded = (
            settings.load(allow_holdout_overrides=True, **overrides)
            if arguments.agent is None
            else settings.load(arguments.agent, allow_holdout_overrides=True, **overrides)
        )
        result = prune(arguments.run, loaded, dry_run=arguments.dry_run, root=ROOT)
    except (OSError, RuntimeError, ValueError) as error:
        print(json.dumps(dict(error=str(error)), indent=2))
        return 2
    print(json.dumps(result, indent=2))
    return 1 if any('error' in item for item in result['items']) else 0


if __name__ == '__main__':
    sys.exit(main())
