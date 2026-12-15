"""Exact artifact snapshots and deterministic restore for baselines and accepted winners (#781).

    .venv/bin/python -m loop restore --agent <path> --run <run> --iteration <n|baseline>

Snapshots live under the run directory (``<runs_dir>/<run>/snapshots/``):

- ``baseline/``: ``manifest.json`` (``loop.snapshot-manifest.v1``), ``meta.json``, and
  ``artifacts/`` holding exact immutable copies of every baseline artifact.
- ``iter-<n>/``: ``manifest.json`` and ``meta.json`` for every candidate reaching scoring;
  ``artifacts/`` is retained for accepted candidates (``accepted-on-dev`` / ``winner``)
  while rejected candidates keep their patch (``patches/<n>.patch``) and manifest digests
  only.

Rollback never rebuilds or regenerates an inverse diff: ``restore`` verifies every
manifest and stored artifact SHA-256 digest, writes back the exact stored bytes, prepares
the pin update (``external_repo``) or reverts the winner's merge commit while verifying
the resulting harness tree hash matches the baseline's (``in_repo_dir``), and refuses
closed if any stored artifact is missing or mismatched.
"""
from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
import contextlib
from dataclasses import asdict
from datetime import datetime, timezone
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import subprocess
import sys
import tempfile
from typing import Any, cast

from loop import contract, guard, ledger, paths as loop_paths, settings

ROOT = Path(__file__).resolve().parents[1]
SCHEMA_VERSION = contract.SCHEMA_VERSIONS['snapshot_manifest']
MANIFEST_FILE = 'manifest.json'
META_FILE = 'meta.json'
ARTIFACTS_DIR = 'artifacts'
SNAPSHOTS_DIR = 'snapshots'

RESTORE_IDENTITY = {
    f'GIT_{role}_{key}': value
    for role in ('AUTHOR', 'COMMITTER')
    for key, value in (('NAME', 'Loop restore'), ('EMAIL', 'restore@loop.invalid'))
}


class SnapshotMissingError(FileNotFoundError):
    """Raised when a required snapshot manifest or stored artifact file is absent."""


class SnapshotDigestError(ValueError):
    """Raised when a snapshot manifest or artifact fails SHA-256 or size verification."""


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, 'rb') as handle:
        while chunk := handle.read(65536):
            digest.update(chunk)
    return digest.hexdigest()


def _write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    encoded = json.dumps(payload, indent=2, allow_nan=False) + '\n'
    fd, tmp_name = tempfile.mkstemp(prefix=f'.{path.name}.', dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as handle:
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


def _copy_file_verified(source: Path, dest: Path, expected_sha256: str, expected_size: int | None) -> int:
    if not source.exists() or not source.is_file():
        raise SnapshotMissingError(f'Artifact file is missing: {source}')
    data = source.read_bytes()
    actual_size = len(data)
    if expected_size is not None and actual_size != expected_size:
        raise SnapshotDigestError(
            f'Artifact {source.name} size {actual_size} does not match build record size {expected_size}'
        )
    actual_sha256 = _sha256_bytes(data)
    if actual_sha256 != expected_sha256:
        raise SnapshotDigestError(
            f'Artifact {source.name} SHA-256 {actual_sha256} does not match build record {expected_sha256}'
        )
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        dest.chmod(0o644)
    fd, tmp_name = tempfile.mkstemp(prefix=f'.{dest.name}.', dir=dest.parent)
    try:
        with os.fdopen(fd, 'wb') as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, dest)
    except BaseException:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise
    return actual_size


def _safe_rel_path(raw: str) -> str:
    rel = PurePosixPath(raw)
    if not raw or rel.is_absolute() or '..' in rel.parts or '.' in rel.parts:
        raise ValueError(f'Unsafe artifact relative path: {raw!r}')
    return rel.as_posix()


def _stored_rel_names(entries: Sequence[contract.ArtifactEntry]) -> list[str]:
    used: set[str] = set()
    names: list[str] = []
    for index, entry in enumerate(entries):
        base = PurePosixPath(entry.path).name or f'artifact-{index}'
        candidate = _safe_rel_path(base)
        if candidate in used:
            candidate = _safe_rel_path(f'{index}-{base}')
        used.add(candidate)
        names.append(candidate)
    return names


def compute_manifest_sha256(body: Mapping[str, Any]) -> str:
    """Compute the deterministic content-addressed SHA-256 of a ``SnapshotManifest``."""
    canonical = {key: value for key, value in body.items() if key != 'manifest_sha256'}
    encoded = json.dumps(canonical, sort_keys=True, separators=(',', ':'), allow_nan=False).encode('utf-8')
    return _sha256_bytes(encoded)


def snapshot_dir(run_dir: Path, target: str | int) -> Path:
    """Return the snapshot directory for ``baseline`` or iteration ``n`` under ``run_dir``."""
    label = 'baseline' if target == 'baseline' else f'iter-{int(target)}'
    return Path(run_dir) / SNAPSHOTS_DIR / label


def manifest_to_dict(manifest: contract.SnapshotManifest) -> dict[str, Any]:
    return {
        'schema_version': manifest.schema_version,
        'agent': manifest.agent,
        'role': manifest.role,
        'build_id': manifest.build_id,
        'commit': manifest.commit,
        'harness_layout': manifest.harness_layout,
        'created_at': manifest.created_at,
        'artifacts': [asdict(entry) for entry in manifest.artifacts],
        'manifest_sha256': manifest.manifest_sha256,
    }


def ledger_snapshot_summary(manifest: contract.SnapshotManifest, *, stored: bool) -> dict[str, Any]:
    """Build the compact ``snapshot`` object recorded in a ledger ``iteration`` entry."""
    return {
        'manifest_sha256': manifest.manifest_sha256,
        'role': manifest.role,
        'build_id': manifest.build_id,
        'commit': manifest.commit,
        'stored': stored,
        'artifacts': [asdict(entry) for entry in manifest.artifacts],
    }


def _verify_build_record_metadata(
    entries: Sequence[contract.ArtifactEntry],
    stored_names: Sequence[str],
    metadata: Mapping[str, Any],
) -> None:
    by_kind = {entry.kind: (entry, name) for entry, name in zip(entries, stored_names, strict=True)}
    for meta_key, kind in (('wheel_sha256', 'wheel'), ('atif_wheel_sha256', 'atif_wheel')):
        expected = metadata.get(meta_key)
        if not isinstance(expected, str) or not expected:
            continue
        if kind not in by_kind:
            raise SnapshotMissingError(
                f'Build record declares {meta_key}={expected}, but no {kind!r} artifact was provided'
            )
        entry, _ = by_kind[kind]
        if entry.sha256 != expected:
            raise SnapshotDigestError(
                f'{kind} artifact SHA-256 {entry.sha256} does not match {meta_key} {expected} in build record'
            )


def _verify_artifact_on_disk(entry: contract.ArtifactEntry) -> tuple[Path, int]:
    source = Path(entry.path)
    if not source.exists() or not source.is_file() or source.is_symlink():
        raise SnapshotMissingError(f'Built artifact cannot be read: {source}')
    data = source.read_bytes()
    actual_size = len(data)
    if actual_size != entry.size_bytes:
        raise SnapshotDigestError(
            f'Built artifact {source.name} size {actual_size} differs from build record {entry.size_bytes}'
        )
    actual_sha256 = _sha256_bytes(data)
    if actual_sha256 != entry.sha256:
        raise SnapshotDigestError(
            f'Built artifact {source.name} SHA-256 {actual_sha256} differs from build record {entry.sha256}'
        )
    return source, actual_size


def _discover_git_repo(
    loaded: settings.Settings | contract.AgentSettings,
    root: Path,
    *,
    commit: str | None = None,
) -> tuple[Path | None, str | None]:
    agent = loaded.agent if isinstance(loaded, settings.Settings) else loaded
    settings_path = loaded.path if isinstance(loaded, settings.Settings) else None
    harness = agent.harness
    subdir = PurePosixPath(harness.location.strip('/')).as_posix() if harness.layout == 'in_repo_dir' else None
    if subdir in ('', '.'):
        subdir = None

    candidates: list[Path] = []
    if harness.layout == 'in_repo_dir':
        for probe in ([settings_path.parent] if settings_path is not None else []) + [root]:
            if probe.exists():
                try:
                    top = guard.git(probe, 'rev-parse', '--show-toplevel').strip()
                    if top:
                        candidates.append(Path(top))
                except RuntimeError:
                    pass
    else:
        loc = Path(harness.location)
        if loc.exists() and (loc / '.git').exists():
            candidates.append(loc)
    clone = loop_paths.clone_dir(root, agent)
    if (clone / '.git').exists():
        candidates.append(clone)

    seen: set[Path] = set()
    for repo in candidates:
        resolved = repo.resolve()
        if resolved in seen:
            continue
        seen.add(resolved)
        if commit is None:
            return resolved, subdir
        try:
            guard.git(resolved, 'rev-parse', '--verify', '--end-of-options', f'{commit}^{{commit}}')
            return resolved, subdir
        except RuntimeError:
            continue
    return (candidates[0].resolve() if candidates else None), subdir


def _git_tree_hash(repo: Path, commit: str, subdir: str | None) -> str | None:
    spec = f'{commit}:{subdir}' if subdir else f'{commit}^{{tree}}'
    try:
        return guard.git(repo, 'rev-parse', '--verify', spec).strip()
    except RuntimeError:
        return None


def _export_git_archive_artifact(
    loaded: settings.Settings | contract.AgentSettings,
    commit: str,
    root: Path,
    staging_dir: Path,
) -> tuple[contract.ArtifactEntry, str | None]:
    repo, subdir = _discover_git_repo(loaded, root, commit=commit)
    if repo is None:
        raise SnapshotMissingError(
            f'Cannot store baseline harness archive: git repository for {commit} is unavailable'
        )
    cmd = [guard.GIT, *guard.GIT_OPTIONS, '-C', str(repo), 'archive', '--format=tar.gz', commit]
    if subdir is not None:
        cmd.extend(['--', subdir])
    proc = subprocess.run(
        cmd,
        capture_output=True,
        env=os.environ | guard.ISOLATED,
        check=False,
    )
    if proc.returncode:
        raise SnapshotMissingError(f'git archive failed for baseline {commit}: {proc.stderr.decode(errors="replace").strip()}')
    archive_bytes = proc.stdout
    if not archive_bytes:
        raise SnapshotMissingError(f'git archive produced empty baseline archive for {commit}')
    archive_path = staging_dir / 'harness.tar.gz'
    archive_path.write_bytes(archive_bytes)
    entry = contract.ArtifactEntry(
        path=str(archive_path),
        sha256=_sha256_bytes(archive_bytes),
        size_bytes=len(archive_bytes),
        kind='harness_archive',
    )
    return entry, _git_tree_hash(repo, commit, subdir)


def _store_snapshot(
    run_dir: Path,
    loaded: settings.Settings | contract.AgentSettings,
    target: str | int,
    role: contract.SnapshotRole,
    build_result: contract.BuildResult,
    *,
    keep_artifacts: bool,
    root: Path = ROOT,
    allow_git_archive_fallback: bool = False,
) -> tuple[contract.SnapshotManifest, dict[str, Any]]:
    agent = loaded.agent if isinstance(loaded, settings.Settings) else loaded
    commit = build_result.commit or agent.harness.baseline_commit
    build_id = build_result.build_id or commit
    entries = list(build_result.artifacts)
    metadata = dict(build_result.metadata or {})

    with tempfile.TemporaryDirectory(prefix='loop-snap-stage-') as staging_tmp:
        staging = Path(staging_tmp)
        tree_hash: str | None = None
        if not entries:
            if not allow_git_archive_fallback:
                raise SnapshotMissingError(
                    f'Build result for {role} ({build_id}) has no artifacts to snapshot'
                )
            archived, tree_hash = _export_git_archive_artifact(loaded, commit, root, staging)
            entries = [archived]

        if tree_hash is None:
            repo, subdir = _discover_git_repo(loaded, root, commit=commit)
            if repo is not None:
                tree_hash = _git_tree_hash(repo, commit, subdir)
        else:
            subdir = PurePosixPath(agent.harness.location.strip('/')).as_posix() if agent.harness.layout == 'in_repo_dir' else None

        rel_names = _stored_rel_names(entries)
        _verify_build_record_metadata(entries, rel_names, metadata)

        snap_dir = snapshot_dir(run_dir, target)
        snap_dir.mkdir(parents=True, exist_ok=True)
        artifacts_dir = snap_dir / ARTIFACTS_DIR
        manifest_entries: list[contract.ArtifactEntry] = []

        if keep_artifacts:
            artifacts_dir.mkdir(parents=True, exist_ok=True)
            for entry, rel_name in zip(entries, rel_names, strict=True):
                source = Path(entry.path)
                if source.is_symlink():
                    raise SnapshotDigestError(f'Refusing symlink artifact: {source}')
                dest = artifacts_dir / rel_name
                actual_size = _copy_file_verified(source, dest, entry.sha256, entry.size_bytes)
                dest.chmod(0o444)
                manifest_entries.append(
                    contract.ArtifactEntry(
                        path=rel_name,
                        sha256=entry.sha256,
                        size_bytes=actual_size,
                        kind=entry.kind,
                    )
                )
        else:
            if artifacts_dir.exists():
                for item in artifacts_dir.rglob('*'):
                    if item.is_file() and not item.is_symlink():
                        item.chmod(0o644)
                shutil.rmtree(artifacts_dir)
            for entry, rel_name in zip(entries, rel_names, strict=True):
                _, actual_size = _verify_artifact_on_disk(entry)
                manifest_entries.append(
                    contract.ArtifactEntry(
                        path=rel_name,
                        sha256=entry.sha256,
                        size_bytes=actual_size,
                        kind=entry.kind,
                    )
                )

    created_at = datetime.now(timezone.utc).isoformat(timespec='seconds').replace('+00:00', 'Z')
    body_without_digest: dict[str, Any] = {
        'schema_version': SCHEMA_VERSION,
        'agent': agent.name,
        'role': role,
        'build_id': build_id,
        'commit': commit,
        'harness_layout': build_result.harness_layout,
        'created_at': created_at,
        'artifacts': [asdict(entry) for entry in manifest_entries],
    }
    manifest_sha256 = compute_manifest_sha256(body_without_digest)
    manifest = contract.SnapshotManifest(
        schema_version=SCHEMA_VERSION,
        agent=agent.name,
        role=role,
        build_id=build_id,
        commit=commit,
        harness_layout=build_result.harness_layout,
        created_at=created_at,
        artifacts=tuple(manifest_entries),
        manifest_sha256=manifest_sha256,
    )
    meta: dict[str, Any] = {
        'target': 'baseline' if target == 'baseline' else int(target),
        'kept_artifacts': keep_artifacts,
        'harness_location': agent.harness.location,
        'subdir': subdir,
        'tree_hash': tree_hash,
        'source_paths': [entry.path for entry in entries],
        'build_metadata': metadata,
    }
    _write_json(snap_dir / MANIFEST_FILE, manifest_to_dict(manifest))
    _write_json(snap_dir / META_FILE, meta)
    return manifest, meta


def store_baseline_snapshot(
    run_dir: Path,
    loaded: settings.Settings | contract.AgentSettings,
    build_result: contract.BuildResult,
    *,
    root: Path = ROOT,
    require_build_artifacts: bool = True,
) -> tuple[contract.SnapshotManifest, dict[str, Any]]:
    """Verify and immutably store the baseline's exact artifacts and ``SnapshotManifest``."""
    return _store_snapshot(
        run_dir,
        loaded,
        'baseline',
        'baseline',
        build_result,
        keep_artifacts=True,
        root=root,
        allow_git_archive_fallback=not require_build_artifacts,
    )


def store_candidate_snapshot(
    run_dir: Path,
    loaded: settings.Settings | contract.AgentSettings,
    iteration: int,
    build_result: contract.BuildResult,
    *,
    role: contract.SnapshotRole = 'candidate',
    keep_artifacts: bool = False,
    root: Path = ROOT,
) -> tuple[contract.SnapshotManifest, dict[str, Any]]:
    """Verify and record a scored candidate's snapshot manifest, keeping files only when accepted."""
    if iteration < 1:
        raise ValueError(f'Candidate iteration must be >= 1, got {iteration}')
    return _store_snapshot(
        run_dir,
        loaded,
        iteration,
        role,
        build_result,
        keep_artifacts=keep_artifacts,
        root=root,
        allow_git_archive_fallback=False,
    )


def validate_manifest_dict(data: Mapping[str, Any]) -> contract.SnapshotManifest:
    """Validate and parse a ``loop.snapshot-manifest.v1`` manifest, checking ``manifest_sha256``."""
    required = {
        'schema_version',
        'agent',
        'role',
        'build_id',
        'commit',
        'harness_layout',
        'created_at',
        'artifacts',
        'manifest_sha256',
    }
    if set(data) != required:
        raise SnapshotDigestError(
            f'Invalid snapshot manifest keys: missing={sorted(required - set(data))}, '
            f'unknown={sorted(set(data) - required)}'
        )
    if data['schema_version'] != SCHEMA_VERSION:
        raise SnapshotDigestError(f'Unsupported snapshot schema_version: {data["schema_version"]!r}')
    if data['role'] not in ('baseline', 'winner', 'candidate'):
        raise SnapshotDigestError(f'Invalid snapshot role: {data["role"]!r}')
    if data['harness_layout'] not in ('external_repo', 'in_repo_dir'):
        raise SnapshotDigestError(f'Invalid harness_layout: {data["harness_layout"]!r}')
    raw_artifacts = data['artifacts']
    if not isinstance(raw_artifacts, list) or not raw_artifacts:
        raise SnapshotDigestError('Snapshot manifest must list at least one artifact')
    expected_digest = compute_manifest_sha256(data)
    if data['manifest_sha256'] != expected_digest:
        raise SnapshotDigestError(
            f'Snapshot manifest SHA-256 {data["manifest_sha256"]} does not match content digest {expected_digest}'
        )
    artifacts: list[contract.ArtifactEntry] = []
    for item in raw_artifacts:
        if not isinstance(item, Mapping) or set(item) != {'path', 'sha256', 'size_bytes', 'kind'}:
            raise SnapshotDigestError(f'Invalid snapshot artifact entry: {item!r}')
        rel = _safe_rel_path(str(item['path']))
        artifacts.append(
            contract.ArtifactEntry(
                path=rel,
                sha256=str(item['sha256']),
                size_bytes=int(item['size_bytes']),
                kind=str(item['kind']),
            )
        )
    return contract.SnapshotManifest(
        schema_version=str(data['schema_version']),
        agent=str(data['agent']),
        role=cast(contract.SnapshotRole, data['role']),
        build_id=str(data['build_id']),
        commit=str(data['commit']),
        harness_layout=cast(contract.HarnessLayout, data['harness_layout']),
        created_at=str(data['created_at']),
        artifacts=tuple(artifacts),
        manifest_sha256=str(data['manifest_sha256']),
    )


def load_and_verify_snapshot(
    run_dir: Path,
    target: str | int,
    *,
    expected_agent: str | None = None,
    expected_manifest_sha256: str | None = None,
    require_artifacts: bool = True,
) -> tuple[contract.SnapshotManifest, dict[str, Any], Path]:
    """Load a stored snapshot manifest, verify its SHA-256 and stored artifact bytes, and return it.

    Never rebuilds: missing manifests or missing/tampered artifact files always fail closed.
    """
    snap_dir = snapshot_dir(run_dir, target)
    manifest_path = snap_dir / MANIFEST_FILE
    if not manifest_path.is_file():
        raise SnapshotMissingError(f'Snapshot manifest not found at {manifest_path}')
    raw = json.loads(manifest_path.read_text(encoding='utf-8'))
    if not isinstance(raw, dict):
        raise SnapshotDigestError(f'Snapshot manifest at {manifest_path} is not a JSON object')
    manifest = validate_manifest_dict(raw)
    if expected_agent is not None and manifest.agent != expected_agent:
        raise SnapshotDigestError(
            f'Snapshot agent {manifest.agent!r} does not match expected {expected_agent!r}'
        )
    if expected_manifest_sha256 is not None and manifest.manifest_sha256 != expected_manifest_sha256:
        raise SnapshotDigestError(
            f'Snapshot manifest SHA-256 {manifest.manifest_sha256} does not match ledger {expected_manifest_sha256}'
        )
    meta_path = snap_dir / META_FILE
    meta: dict[str, Any] = json.loads(meta_path.read_text(encoding='utf-8')) if meta_path.is_file() else {}
    if require_artifacts:
        artifacts_root = snap_dir / ARTIFACTS_DIR
        for entry in manifest.artifacts:
            stored = artifacts_root / entry.path
            if not stored.exists() or not stored.is_file() or stored.is_symlink():
                raise SnapshotMissingError(
                    f'Stored snapshot artifact is missing: {stored} (refusing without rebuild)'
                )
            data = stored.read_bytes()
            if len(data) != entry.size_bytes:
                raise SnapshotDigestError(
                    f'Stored artifact {stored} size {len(data)} does not match manifest {entry.size_bytes}'
                )
            actual_sha256 = _sha256_bytes(data)
            if actual_sha256 != entry.sha256:
                raise SnapshotDigestError(
                    f'Stored artifact {stored} SHA-256 {actual_sha256} does not match manifest {entry.sha256}'
                )
    return manifest, meta, snap_dir


def _resolve_target(target: str | int) -> str | int:
    if isinstance(target, int):
        if target < 1:
            raise ValueError(f'Iteration must be a positive integer or "baseline", got {target!r}')
        return target
    cleaned = str(target).strip()
    if cleaned == 'baseline':
        return 'baseline'
    try:
        parsed = int(cleaned)
    except ValueError:
        raise ValueError(f'Invalid --iteration {target!r}; expected positive integer or "baseline"') from None
    if parsed < 1:
        raise ValueError(f'Iteration must be a positive integer or "baseline", got {target!r}')
    return parsed


def _write_back_artifacts(
    snap_dir: Path,
    manifest: contract.SnapshotManifest,
    dest_dir: Path,
) -> list[dict[str, Any]]:
    dest_dir.mkdir(parents=True, exist_ok=True)
    written: list[dict[str, Any]] = []
    for entry in manifest.artifacts:
        src = snap_dir / ARTIFACTS_DIR / entry.path
        dst = dest_dir / entry.path
        _copy_file_verified(src, dst, entry.sha256, entry.size_bytes)
        actual_sha256 = _sha256_file(dst)
        if actual_sha256 != entry.sha256:
            raise SnapshotDigestError(
                f'Restored artifact {dst} SHA-256 {actual_sha256} differs from manifest {entry.sha256}'
            )
        written.append({
            'path': str(dst),
            'relative_path': entry.path,
            'sha256': actual_sha256,
            'size_bytes': entry.size_bytes,
            'kind': entry.kind,
        })
    return written


def _prepare_external_pin(
    loaded: settings.Settings,
    run: str,
    target_label: str,
    manifest: contract.SnapshotManifest,
    meta: Mapping[str, Any],
    restored_dir: Path,
    artifacts_dest: Path,
    root: Path,
    adapter: contract.AgentAdapter | None,
) -> dict[str, Any]:
    pin_info: dict[str, Any] = {
        'layout': 'external_repo',
        'agent': manifest.agent,
        'run': run,
        'target': target_label,
        'commit': manifest.commit,
        'build_id': manifest.build_id,
        'manifest_sha256': manifest.manifest_sha256,
        'artifacts': [asdict(entry) for entry in manifest.artifacts],
    }
    build_meta = meta.get('build_metadata')
    if isinstance(build_meta, Mapping) and build_meta:
        pin_info['build_metadata'] = dict(build_meta)

    pin_path = restored_dir / 'pin-change.json'
    _write_json(pin_path, pin_info)

    result: dict[str, Any] = {
        'layout': 'external_repo',
        'pin_change_path': str(pin_path),
    }
    hook = getattr(adapter, 'prepare_restore_pin', None) if adapter is not None else None
    if callable(hook):
        hook_result = hook(
            loaded.agent,
            run,
            target_label,
            manifest,
            dict(meta),
            artifacts_dest,
            root,
        )
        if isinstance(hook_result, Mapping):
            result.update(hook_result)
    return result


def _revert_commit_in_worktree(worktree: Path, commit_sha: str) -> None:
    parents = guard.git(worktree, 'rev-list', '--parents', '-n', '1', commit_sha).split()[1:]
    try:
        if len(parents) > 1:
            guard.git(worktree, 'revert', '--no-edit', '-m', '1', commit_sha, environment=RESTORE_IDENTITY)
        else:
            guard.git(worktree, 'revert', '--no-edit', commit_sha, environment=RESTORE_IDENTITY)
    except RuntimeError:
        with contextlib.suppress(RuntimeError):
            guard.git(worktree, 'revert', '--abort')
        raise


def _prepare_in_repo_restore(
    loaded: settings.Settings,
    run: str,
    target: str | int,
    target_label: str,
    manifest: contract.SnapshotManifest,
    meta: Mapping[str, Any],
    entries: Sequence[Mapping[str, Any]],
    paths: loop_paths.AgentPaths,
    root: Path,
    *,
    repo_dir: Path | None,
    merge_commit: str | None,
) -> dict[str, Any]:
    subdir = meta.get('subdir') or PurePosixPath(loaded.harness.location.strip('/')).as_posix()
    if not isinstance(subdir, str) or not subdir or subdir == '.':
        raise ValueError(f'Invalid in_repo_dir harness location: {loaded.harness.location!r}')

    if repo_dir is not None:
        repo = Path(repo_dir).resolve()
    else:
        discovered, _ = _discover_git_repo(loaded, root)
        if discovered is None:
            raise ValueError(f'Cannot locate git repository for in_repo_dir agent {loaded.name!r}')
        repo = discovered

    start_body = ledger._body(entries[0])
    baseline_commit = str(
        start_body.get('baseline_commit')
        or (start_body.get('baseline') or {}).get('commit')
        or loaded.harness.baseline_commit
    )
    baseline_tree_hash = (
        meta.get('tree_hash') if target == 'baseline' else None
    ) or (
        start_body.get('baseline', {}).get('tree_hash')
        if isinstance(start_body.get('baseline'), Mapping)
        else None
    ) or _git_tree_hash(repo, baseline_commit, subdir)

    if not baseline_tree_hash:
        raise ValueError(f'Baseline harness tree hash is unavailable for {baseline_commit}:{subdir}')

    worktree = paths.worktrees_dir / f'restore-{run}-{target_label}'
    branch = f'loop/restore/{run}/{target_label}'
    guard.git(repo, 'worktree', 'prune')
    if worktree.exists():
        guard.git(repo, 'worktree', 'remove', '--force', str(worktree))
    worktree.parent.mkdir(parents=True, exist_ok=True)
    head_sha = guard.git(repo, 'rev-parse', '--verify', 'HEAD').strip()
    guard.git(repo, 'worktree', 'add', '--quiet', '-B', branch, str(worktree), head_sha)

    reverted_commits: list[str] = []
    if target == 'baseline':
        if merge_commit is not None:
            to_revert = [merge_commit]
        else:
            merges = [
                str(ledger._body(entry)['merge_commit'])
                for entry in entries
                if entry['kind'] == 'merge' and ledger._body(entry).get('merge_commit')
            ]
            to_revert = list(reversed(merges))
        if to_revert:
            for mc in to_revert:
                _revert_commit_in_worktree(worktree, mc)
                reverted_commits.append(mc)
        elif _git_tree_hash(worktree, 'HEAD', subdir) != str(baseline_tree_hash):
            raise ValueError(
                f'No merge commit recorded in run {run} ledger to revert for in_repo_dir restore'
            )
        expected_tree_hash = str(baseline_tree_hash)
    else:
        source_repo = repo
        try:
            guard.git(source_repo, 'rev-parse', '--verify', '--end-of-options', f'{manifest.commit}^{{commit}}')
        except RuntimeError:
            clone = loop_paths.clone_dir(root, loaded.agent)
            if (clone / '.git').exists():
                source_repo = clone
        expected_tree_hash = str(meta.get('tree_hash') or _git_tree_hash(source_repo, manifest.commit, subdir) or '')
        if not expected_tree_hash:
            raise ValueError(f'Target commit {manifest.commit} tree hash unavailable for {subdir}')
        guard.git(worktree, 'rm', '-rf', '--ignore-unmatch', '--', subdir)
        archive_proc = subprocess.run(
            [
                guard.GIT,
                *guard.GIT_OPTIONS,
                '-C',
                str(source_repo),
                'archive',
                '--format=tar',
                manifest.commit,
                '--',
                subdir,
            ],
            capture_output=True,
            env=os.environ | guard.ISOLATED,
            check=False,
        )
        if archive_proc.returncode:
            raise RuntimeError(
                f'git archive failed for {manifest.commit}:{subdir}: '
                f'{archive_proc.stderr.decode(errors="replace").strip()}'
            )
        import tarfile
        with tarfile.open(fileobj=io.BytesIO(archive_proc.stdout)) as tar:
            tar.extractall(worktree, filter='tar')
        guard.git(worktree, 'add', '--all', '--', subdir)
        if guard.git(worktree, 'status', '--porcelain'):
            guard.git(
                worktree,
                'commit',
                '--quiet',
                '--no-verify',
                '-m',
                f'Restore {loaded.name} harness to iteration {target}',
                environment=RESTORE_IDENTITY,
            )

    resulting_tree = _git_tree_hash(worktree, 'HEAD', subdir)
    if resulting_tree != expected_tree_hash:
        raise SnapshotDigestError(
            f'Restored harness tree hash {resulting_tree} for {subdir} does not equal expected {expected_tree_hash}'
        )
    revert_commit = guard.git(worktree, 'rev-parse', '--verify', 'HEAD').strip()
    return {
        'layout': 'in_repo_dir',
        'repo': str(repo),
        'worktree': str(worktree),
        'branch': branch,
        'commit': revert_commit,
        'subdir': subdir,
        'reverted_commits': reverted_commits,
        'tree_hash': resulting_tree,
        'baseline_tree_hash': str(baseline_tree_hash),
        'tree_matches_baseline': resulting_tree == str(baseline_tree_hash),
    }


def restore(
    run: str,
    target: str | int,
    loaded: settings.Settings,
    *,
    root: Path = ROOT,
    output_dir: Path | None = None,
    repo_dir: Path | None = None,
    merge_commit: str | None = None,
    adapter: contract.AgentAdapter | None = None,
) -> dict[str, Any]:
    """Restore exact stored artifacts for ``baseline`` or iteration ``n``, verifying digests without rebuilding."""
    resolved_target = _resolve_target(target)
    paths = loop_paths.agent_paths(root, loaded.name)
    run_dir = paths.run_dir(run)
    entries = ledger.read(run_dir)
    if not entries:
        raise ValueError(f'No ledger at {run_dir / "ledger.jsonl"}')
    if entries[0].get('agent') and entries[0]['agent'] != loaded.name:
        raise ValueError(
            f'Run {run} belongs to agent {entries[0]["agent"]!r}, not {loaded.name!r}'
        )

    start_body = ledger._body(entries[0])
    expected_manifest_sha256: str | None = None
    if resolved_target == 'baseline':
        raw_sha = start_body.get('baseline_snapshot_sha256')
        if isinstance(raw_sha, str) and raw_sha:
            expected_manifest_sha256 = raw_sha
    else:
        iter_body = next(
            (
                ledger._body(entry)
                for entry in entries
                if entry['kind'] == 'iteration' and ledger._body(entry).get('iteration') == resolved_target
            ),
            None,
        )
        if iter_body is None:
            raise ValueError(f'Iteration {resolved_target} not found in run {run} ledger')
        snap_field = iter_body.get('snapshot')
        if isinstance(snap_field, Mapping) and isinstance(snap_field.get('manifest_sha256'), str):
            expected_manifest_sha256 = snap_field['manifest_sha256']
        elif isinstance(iter_body.get('candidate'), Mapping):
            cand_sha = iter_body['candidate'].get('snapshot_sha256')
            if isinstance(cand_sha, str) and cand_sha:
                expected_manifest_sha256 = cand_sha

    manifest, meta, snap_dir = load_and_verify_snapshot(
        run_dir,
        resolved_target,
        expected_agent=loaded.name,
        expected_manifest_sha256=expected_manifest_sha256,
        require_artifacts=True,
    )

    target_label = 'baseline' if resolved_target == 'baseline' else f'iter-{resolved_target}'
    restored_dir = run_dir / 'restored' / target_label
    artifacts_dest = Path(output_dir) if output_dir is not None else (restored_dir / ARTIFACTS_DIR)
    written_artifacts = _write_back_artifacts(snap_dir, manifest, artifacts_dest)

    active_adapter = adapter
    if active_adapter is None and loaded.harness.layout == 'external_repo':
        try:
            active_adapter = loop_paths.resolve_adapter(loaded)
        except (LookupError, ImportError):
            active_adapter = None

    if loaded.harness.layout == 'external_repo':
        layout_result = _prepare_external_pin(
            loaded,
            run,
            target_label,
            manifest,
            meta,
            restored_dir,
            artifacts_dest,
            root,
            active_adapter,
        )
    elif loaded.harness.layout == 'in_repo_dir':
        layout_result = _prepare_in_repo_restore(
            loaded,
            run,
            resolved_target,
            target_label,
            manifest,
            meta,
            entries,
            paths,
            root,
            repo_dir=repo_dir,
            merge_commit=merge_commit,
        )
    else:
        raise ValueError(f'Unsupported harness.layout: {loaded.harness.layout!r}')

    return {
        'agent': loaded.name,
        'run': run,
        'iteration': resolved_target,
        'role': manifest.role,
        'build_id': manifest.build_id,
        'commit': manifest.commit,
        'manifest_sha256': manifest.manifest_sha256,
        'restored_dir': str(artifacts_dest),
        'artifacts': written_artifacts,
        'rebuilt': False,
        **layout_result,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--agent', type=Path, default=None, help='Path to agent settings TOML')
    parser.add_argument('--run', required=True, type=ledger._run_name, help='The run name')
    parser.add_argument(
        '--iteration',
        required=True,
        help='Snapshot target to restore: "baseline" or a positive iteration number',
    )
    parser.add_argument('--output', type=Path, default=None, help='Directory to write restored artifacts into')
    parser.add_argument('--repo', type=Path, default=None, help='Optional git repository root for in_repo_dir')
    parser.add_argument('--merge-commit', default=None, help='Explicit merge commit SHA to revert (in_repo_dir)')
    parser.add_argument('--root', type=Path, default=None, help='Repository/state root override')
    arguments = parser.parse_args(argv)
    active_root = arguments.root or ROOT
    try:
        loaded = settings.load() if arguments.agent is None else settings.load(arguments.agent)
        result = restore(
            arguments.run,
            arguments.iteration,
            loaded,
            root=active_root,
            output_dir=arguments.output,
            repo_dir=arguments.repo,
            merge_commit=arguments.merge_commit,
        )
    except (OSError, LookupError, RuntimeError, ValueError, TypeError) as error:
        print(json.dumps(dict(error=str(error)), indent=2))
        return 2
    print(json.dumps(result, indent=2))
    return 0


if __name__ == '__main__':
    sys.exit(main())
