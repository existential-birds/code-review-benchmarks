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

from loop import confirm, evidence, guard, ledger, paths as loop_paths, records, rounds, settings

ROOT = Path(__file__).resolve().parents[1]
# benchmarks.daydream.build's CANDIDATES and loop.propose's folders, under the root.
CANDIDATES = Path('.cache/daydream-candidates')
WORKTREES, LOGS = Path('.cache/loop/worktrees'), Path('.cache/loop/logs')
STAGES = ('climb', 'check')


def _paths_for(loaded: settings.Settings | None, root: Path) -> loop_paths.AgentPaths:
    agent = loaded.name if loaded is not None else 'review'
    return loop_paths.agent_paths(root, agent)


def _clone_dir(loaded: settings.Settings | None, paths: loop_paths.AgentPaths) -> Path:
    if loaded is None or loaded.name == 'review':
        return paths.cache_dir / 'daydream'
    harness = loaded.agent.harness
    if harness.layout == 'external_repo':
        repo_name = harness.location.rstrip('/').split('/')[-1].removesuffix('.git') or loaded.name
        return paths.cache_dir / repo_name
    return paths.cache_dir / 'repo'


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


def started(run: str, numbers: set[int], root: Path, *, paths: loop_paths.AgentPaths | None = None) -> list[int]:
    """Iterations of the run with a log folder, worktree or rounds but no ledger entry."""
    active = paths or loop_paths.agent_paths(root, 'review')
    pattern = re.compile(rf'{re.escape(run)}-(\d+)(-climb|-check)?')
    found = {int(match[1]) for folder in (active.logs_dir, active.worktrees_dir, active.artifacts_dir) if folder.is_dir()
             for path in folder.iterdir() if (match := pattern.fullmatch(path.name))}
    return sorted(found - numbers)


def _job_names_from_eval(eval_dir: Path) -> list[str]:
    names: list[str] = []
    seen: set[str] = set()
    summary_path = eval_dir / 'summary.json'
    if summary_path.exists():
        data = json.loads(summary_path.read_text())
        for entry in data.get('jobs', []):
            job = entry.get('job')
            if isinstance(job, str) and job and job not in seen:
                seen.add(job)
                names.append(job)
        for entry in data.get('rounds', []):
            job = entry.get('job') or entry.get('job_id')
            if isinstance(job, str) and job and job not in seen:
                seen.add(job)
                names.append(job)
    state_path = eval_dir / 'state.json'
    if state_path.exists():
        data = json.loads(state_path.read_text())
        for entry in data.get('jobs', []):
            job = entry.get('job')
            if isinstance(job, str) and job and job not in seen:
                seen.add(job)
                names.append(job)
    return names


def _jobs(name: str, root: Path, *, paths: loop_paths.AgentPaths | None = None) -> list[Path]:
    active = paths or loop_paths.agent_paths(root, 'review')
    eval_dir = active.artifacts_dir / name
    found: list[Path] = []
    for job in _job_names_from_eval(eval_dir):
        for candidate in (eval_dir / 'jobs' / job, active.jobs_dir / job):
            if candidate.exists() or candidate.is_symlink():
                found.append(candidate)
                break
        else:
            found.append(active.jobs_dir / job)
    return found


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


def _remove(item: dict, root: Path, *, clone_dir: Path | None = None) -> None:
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
        wt = root / item['path']
        repo = clone_dir or (root / '.cache/loop/daydream')
        if not (repo / '.git').exists() and wt.exists():
            try:
                common = guard.git(wt, 'rev-parse', '--path-format=absolute', '--git-common-dir').strip()
                repo = Path(common).parent
            except RuntimeError:
                pass
        guard.git(repo, 'worktree', 'remove', '--force', str(wt))
    else:
        shutil.rmtree(root / item['path'])


def _referenced_snapshot_paths(paths: loop_paths.AgentPaths, root: Path) -> set[Path]:
    """Return every snapshot directory and file path referenced by any ledger entry."""
    protected: set[Path] = set()
    referenced_shas: set[str] = set()
    runs_dir = paths.runs_dir
    if not runs_dir.is_dir():
        return protected

    for run_folder in sorted(runs_dir.iterdir()):
        if not (run_folder / 'ledger.jsonl').is_file():
            continue
        try:
            entries = ledger.read(run_folder)
        except ValueError:
            continue
        snapshots_root = run_folder / 'snapshots'
        for raw_entry in entries:
            body = ledger._body(raw_entry)
            kind = raw_entry.get('kind')
            if kind == 'run-start':
                sha = body.get('baseline_snapshot_sha256')
                if isinstance(sha, str) and sha:
                    referenced_shas.add(sha)
                    base_snap = snapshots_root / 'baseline'
                    if base_snap.exists():
                        protected.add(base_snap.resolve())
            elif kind == 'iteration':
                n = body.get('iteration')
                snap = body.get('snapshot')
                cand = body.get('candidate')
                has_ref = False
                if isinstance(snap, dict):
                    has_ref = True
                    sha = snap.get('manifest_sha256')
                    if isinstance(sha, str) and sha:
                        referenced_shas.add(sha)
                    for key in ('manifest_path', 'path', 'dir'):
                        val = snap.get(key)
                        if isinstance(val, str) and val:
                            p = Path(val) if Path(val).is_absolute() else (root / val)
                            if p.exists():
                                protected.add(p.resolve())
                    for art in snap.get('artifacts') or ():
                        if isinstance(art, dict) and isinstance(art.get('path'), str) and art['path']:
                            raw_art = Path(art['path'])
                            candidate_art = raw_art if raw_art.is_absolute() else (root / raw_art)
                            if candidate_art.exists():
                                protected.add(candidate_art.resolve())
                if isinstance(cand, dict) and isinstance(cand.get('snapshot_sha256'), str) and cand['snapshot_sha256']:
                    has_ref = True
                    referenced_shas.add(cand['snapshot_sha256'])
                if has_ref and isinstance(n, int):
                    iter_snap = snapshots_root / f'iter-{n}'
                    if iter_snap.exists():
                        protected.add(iter_snap.resolve())

    if referenced_shas:
        for search_root in (runs_dir, paths.artifacts_dir, paths.cache_dir):
            if not search_root.is_dir():
                continue
            for manifest_path in search_root.rglob('manifest.json'):
                try:
                    data = json.loads(manifest_path.read_text(encoding='utf-8'))
                except (OSError, ValueError):
                    continue
                if isinstance(data, dict) and data.get('manifest_sha256') in referenced_shas:
                    protected.add(manifest_path.parent.resolve())
    return protected


def _is_protected_snapshot_path(path: Path, protected: set[Path]) -> bool:
    if not protected:
        return False
    resolved = path.resolve()
    return any(
        resolved == p or resolved.is_relative_to(p) or p.is_relative_to(resolved)
        for p in protected
    )


def prune(run: str, loaded: settings.Settings, *, dry_run: bool = False, between_iterations: bool = False,
          root: Path = ROOT) -> dict:
    """Remove, or with dry_run list, what the run's rejected and invalid iterations no longer need."""
    paths = _paths_for(loaded, root)
    run_folder = paths.run_dir(run)
    entries = ledger.read(run_folder)
    if not entries:
        raise ValueError(f'No ledger at {run_folder / "ledger.jsonl"}')
    start_body = ledger._body(entries[0])
    baseline_commit = start_body.get('baseline_commit') or (
        start_body.get('baseline', {}).get('commit') if isinstance(start_body.get('baseline'), dict) else None
    )
    iterations = [ledger._body(entry) for entry in entries if entry['kind'] == 'iteration']
    numbers = {entry['iteration'] for entry in iterations}
    if not between_iterations and (running := started(run, numbers, root, paths=paths)):
        raise RuntimeError(f'Iteration {running[0]} of {run} has started and has no ledger entry: wait for it '
                           'to finish, or record it if it died')
    candidates_dir = paths.builds_dir
    if loaded.name == 'review' and CANDIDATES != Path('.cache/daydream-candidates'):
        candidates_dir = root / CANDIDATES
    worktrees_dir = paths.worktrees_dir
    if loaded.name == 'review' and WORKTREES != Path('.cache/loop/worktrees'):
        worktrees_dir = root / WORKTREES
    artifacts_dir = paths.artifacts_dir
    if loaded.name == 'review' and rounds.ARTIFACTS != Path('artifacts/loop'):
        artifacts_dir = root / rounds.ARTIFACTS

    path_items, wanted = [], []
    for entry in iterations:
        n = entry['iteration']
        if entry['verdict']['verdict'] == 'accepted-on-dev':
            continue
        names = [f'{run}-{n}-{stage}' for stage in STAGES]
        jobs = [job for name in names for job in _jobs(name, root, paths=paths)]
        path_items += [(n, 'catalog', artifacts_dir / name / 'catalog') for name in names]
        commit = (entry.get('candidate') or {}).get('commit')
        if commit and commit != baseline_commit:
            path_items.append((n, 'candidate build', candidates_dir / commit))
        path_items.append((n, 'worktree', worktrees_dir / f'{run}-{n}'))
        wanted += [(n, image(trial.name)) for job in jobs if job.is_dir() for trial in sorted(job.iterdir())
                   if trial.is_dir()]
        if sum(later > n for later in numbers) >= loaded['keep_rejected_jobs']:
            path_items += [(n, 'job', job) for job in jobs]
    protected = _referenced_snapshot_paths(paths, root)
    # Reported relative to the root; removed at root / path, whatever the working directory.
    items = [dict(iteration=n, kind=kind, path=str(path.relative_to(root)), bytes=size(path))
             for n, kind, path in path_items
             if (path.exists() or path.is_symlink()) and not _is_protected_snapshot_path(path, protected)]
    # The images first, since their names come from the jobs' trial folders. Docker failing to list them
    # leaves one error behind, not every other item.
    try:
        images = _images(wanted)
    except RuntimeError as error:
        images = [dict(iteration=None, kind='image', image=None, bytes=0, error=str(error))]
    return dict(run=run) | _apply(images + items, dry_run, root, clone_dir=_clone_dir(loaded, paths))


def _in_use(root: Path, resuming: str | None, *, paths: loop_paths.AgentPaths | None = None) -> tuple[set[Path], set[str]]:
    """What a run whose ledger doesn't end in a stop, or the one being resumed, may still use: its ``loop.rounds``
    folders and its baseline's, and its baseline commits, whose held-out rounds ``loop.confirm`` reuses."""
    active = paths or loop_paths.agent_paths(root, 'review')
    folders, commits, runs = set(), set(), active.runs_dir
    summaries = {hashlib.sha256(path.read_bytes()).hexdigest(): path.parent
                 for path in active.artifacts_dir.glob('*/summary.json')}
    for folder in sorted(runs.iterdir()) if runs.is_dir() else []:
        entries = ledger.read(folder) if (folder / 'ledger.jsonl').is_file() else []
        if not entries or entries[-1]['kind'] == 'stop' and folder.name != resuming:
            continue
        start = ledger._body(entries[0])
        run_name = entries[0].get('run') or start.get('run') or folder.name
        folders |= set(active.artifacts_dir.glob(f'{glob.escape(run_name)}-*'))
        if base_sha := start.get('baseline_summary_sha256'):
            if base := summaries.get(base_sha):
                folders |= {base, base.with_name(f'{base.name}-check')}
        if base_commit := (start.get('baseline_commit') or (
            start.get('baseline', {}).get('commit') if isinstance(start.get('baseline'), dict) else None
        )):
            commits.add(base_commit)
    return folders, commits


def _needed(folder: Path, jobs_dir: Path, in_use: tuple[set[Path], set[str]], age_days: float, at: datetime,
            root: Path, *, held_out_root: Path | None = None) -> bool:
    """Whether a ``loop.rounds`` folder may still be scored or read: in use, started, unconfirmed or recent."""
    folders, commits = in_use
    summary = json.loads((folder / 'summary.json').read_text())
    if folder in folders or any(entry['state'] == 'started' for entry in summary.get('jobs', [])):
        return True
    state_path = folder / 'state.json'
    if state_path.exists():
        state = json.loads(state_path.read_text())
        if any(entry.get('state') == 'started' for entry in state.get('jobs', [])):
            return True
    held_out = held_out_root or (root / confirm.CONFIRMATIONS)
    if folder.is_relative_to(held_out):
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
    paths = _paths_for(loaded, root)
    at = at or datetime.now(timezone.utc)
    in_use = _in_use(root, resuming, paths=paths)
    held_out = paths.confirmations_dir
    if loaded.name == 'review' and confirm.CONFIRMATIONS != Path('confirmations'):
        held_out = root / confirm.CONFIRMATIONS
    artifacts_dir = paths.artifacts_dir
    if loaded.name == 'review' and rounds.ARTIFACTS != Path('artifacts/loop'):
        artifacts_dir = root / rounds.ARTIFACTS
    jobs_dir_root = paths.jobs_dir
    if loaded.name == 'review' and rounds.JOBS != Path('jobs'):
        jobs_dir_root = root / rounds.JOBS
    evidence_dir = paths.evidence_dir

    found = [(path.parent, (path.parent / 'jobs') if (path.parent / 'jobs').is_dir() else jobs_dir_root)
             for path in sorted(artifacts_dir.glob('*/summary.json'))]
    found += [(path.parent, path.parent / 'jobs') for path in sorted(held_out.rglob('summary.json'))
              if 'jobs' not in path.relative_to(held_out).parts]
    path_items, wanted = [], []
    for folder, jobs_dir in found:
        if _needed(folder, jobs_dir, in_use, loaded['baseline_max_age_days'], at, root, held_out_root=held_out):
            continue
        name = str(folder.relative_to(root))
        jobs = [jobs_dir / job for job in _job_names_from_eval(folder)]
        wanted += [(name, image(trial.name)) for job in jobs if job.is_dir() for trial in sorted(job.iterdir())
                   if trial.is_dir()]
        path_items.append((name, 'catalog', folder / 'catalog'))
        if folder.is_relative_to(held_out):
            # A confirmation's jobs folder is its own.
            path_items.append((name, 'job', jobs_dir))
        else:
            path_items += [(name, 'job', job) for job in jobs]
            path_items.append((name, 'evidence', evidence_dir / folder.name))
    # A pack whose baseline's summary is gone can't be used again.
    packs = evidence_dir
    path_items += [(str(pack.relative_to(root)), 'evidence', pack) for pack in sorted(packs.iterdir() if packs.is_dir() else [])
              if not (artifacts_dir / pack.name / 'summary.json').exists()
              and (at.timestamp() - pack.stat().st_mtime) / 86400 > loaded['baseline_max_age_days']]
    protected = _referenced_snapshot_paths(paths, root)
    items = [dict(name=name, kind=kind, path=str(path.relative_to(root)), bytes=size(path))
             for name, kind, path in path_items
             if (path.exists() or path.is_symlink()) and not _is_protected_snapshot_path(path, protected)]
    try:
        images = [dict(name=item.pop('iteration'), **item) for item in _images(wanted)]
    except RuntimeError as error:
        images = [dict(name=None, kind='image', image=None, bytes=0, error=str(error))]
    return _apply(images + items, dry_run, root, clone_dir=_clone_dir(loaded, paths))


def _eval_belongs_exclusively_to_run(eval_dir: Path, run: str, runs_dir: Path) -> bool:
    """Return True if ``eval_dir`` is named for ``run`` and no other local ledger references it."""
    name = eval_dir.name
    if not (
        name == f'{run}-baseline'
        or name == f'{run}-baseline-check'
        or name.startswith(f'{run}-')
    ):
        return False
    summary_file = eval_dir / 'summary.json'
    if not summary_file.is_file():
        return True
    summary_sha = hashlib.sha256(summary_file.read_bytes()).hexdigest()
    if runs_dir.is_dir():
        for other in sorted(runs_dir.iterdir()):
            if other.name == run or not (other / 'ledger.jsonl').is_file():
                continue
            hints = records._read_ledger_hints(other)
            if summary_sha in hints['summary_shas'] or name in hints['summary_names']:
                return False
    return True


def _unlink_record_file(path: Path, stop_at: Path) -> None:
    if path.is_symlink():
        path.unlink()
    elif path.exists():
        path.chmod(0o644)
        path.unlink()
    parent = path.parent
    resolved_stop = stop_at.resolve()
    while parent.resolve() != resolved_stop and parent.resolve().is_relative_to(resolved_stop):
        try:
            parent.rmdir()
        except OSError:
            break
        parent = parent.parent
    if resolved_stop.is_dir():
        try:
            resolved_stop.rmdir()
        except OSError:
            pass


def prune_records(
    run: str,
    loaded: settings.Settings,
    *,
    dry_run: bool = False,
    root: Path = ROOT,
    hub: records.RecordsHub | None = None,
) -> dict:
    """Remove local record files for ``run`` only after a pushed manifest matches them."""
    paths = _paths_for(loaded, root)
    run_folder = paths.run_dir(run)
    entries = ledger.read(run_folder)
    if not entries:
        raise ValueError(f'No ledger at {run_folder / "ledger.jsonl"}')
    iterations = [ledger._body(entry) for entry in entries if entry['kind'] == 'iteration']
    numbers = {entry['iteration'] for entry in iterations}
    if running := started(run, numbers, root, paths=paths):
        raise RuntimeError(
            f'Iteration {running[0]} of {run} has started and has no ledger entry: wait for it '
            'to finish, or record it if it died'
        )

    manifest = records.verify_pushed_manifest(run_folder, loaded, root=root, hub=hub)
    staged, _ = records.collect_record_files(run_folder, loaded, root=root)

    targets: list[tuple[str, Path, Path]] = []
    seen_paths: set[Path] = set()
    run_resolved = run_folder.resolve()
    artifacts_resolved = paths.artifacts_dir.resolve()
    for rel in sorted(staged):
        src_path, kind = staged[rel]
        resolved = src_path.resolve()
        if resolved in seen_paths:
            continue
        if resolved.is_relative_to(run_resolved):
            seen_paths.add(resolved)
            targets.append((kind, src_path, run_folder))
        elif resolved.is_relative_to(artifacts_resolved):
            parts = resolved.relative_to(artifacts_resolved).parts
            if parts:
                eval_dir = paths.artifacts_dir / parts[0]
                if _eval_belongs_exclusively_to_run(eval_dir, run, paths.runs_dir):
                    seen_paths.add(resolved)
                    targets.append((kind, src_path, eval_dir))

    local_manifest = run_folder / records.MANIFEST_FILENAME
    if local_manifest.is_file() and local_manifest.resolve() not in seen_paths:
        targets.append(('records_manifest', local_manifest, run_folder))

    items: list[dict] = []
    for kind, src_path, stop_at in targets:
        try:
            rel_report = str(src_path.relative_to(root))
        except ValueError:
            rel_report = str(src_path)
        item = dict(kind=kind, path=rel_report, bytes=size(src_path))
        if not dry_run:
            try:
                _unlink_record_file(src_path, stop_at)
            except OSError as error:
                item['error'] = str(error)
        items.append(item)

    total = sum(item['bytes'] for item in items)
    return dict(
        run=run,
        dry_run=dry_run,
        dataset=loaded.records_dataset,
        manifest_files=len(manifest.files),
        items=items,
        bytes=total,
        bytes_freed=0 if dry_run else sum(item['bytes'] for item in items if 'error' not in item),
    )


def _apply(items: list[dict], dry_run: bool, root: Path, *, clone_dir: Path | None = None) -> dict:
    """Remove the items, unless dry_run, recording each one's error; the totals."""
    if not dry_run:
        for item in items:
            if 'error' in item:
                continue
            try:
                _remove(item, root, clone_dir=clone_dir)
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
    parser.add_argument(
        '--records',
        action='store_true',
        help='Remove local record files for --run only after verifying a matching pushed manifest',
    )
    parser.add_argument('--dry-run', action='store_true', help='List what would go and its size; remove nothing')
    parser.add_argument('--agent', type=Path, default=None, help='Path to agent settings TOML')
    arguments = parser.parse_args(argv)
    if arguments.records and not arguments.run:
        parser.error('--records requires --run')
    try:
        base_loaded = settings.load() if arguments.agent is None else settings.load(arguments.agent)
        if arguments.expired:
            result = expired(base_loaded, dry_run=arguments.dry_run, root=ROOT)
            print(json.dumps(result, indent=2))
            return 1 if any('error' in item for item in result['items']) else 0
        # The run's own settings, as it recorded them at its start.
        paths = _paths_for(base_loaded, ROOT)
        entries = ledger.read(paths.run_dir(arguments.run))
        recorded = (ledger._body(entries[0]).get('settings', {}) if entries else {})
        overrides = {key: value for key, value in recorded.items()
                     if (key in settings.SETTINGS or key in settings.DERIVED)
                     and key not in ('climb_set_size', 'check_set_size')}
        loaded = (
            settings.load(allow_holdout_overrides=True, **overrides)
            if arguments.agent is None
            else settings.load(arguments.agent, allow_holdout_overrides=True, **overrides)
        )
        result = (
            prune_records(arguments.run, loaded, dry_run=arguments.dry_run, root=ROOT)
            if arguments.records
            else prune(arguments.run, loaded, dry_run=arguments.dry_run, root=ROOT)
        )
    except (OSError, RuntimeError, ValueError) as error:
        print(json.dumps(dict(error=str(error)), indent=2))
        return 2
    print(json.dumps(result, indent=2))
    return 1 if any('error' in item for item in result['items']) else 0


if __name__ == '__main__':
    sys.exit(main())
