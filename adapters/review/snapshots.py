"""Review-specific baseline build inventory and pin-restore preparation (#781)."""
from __future__ import annotations

from collections.abc import Mapping
import hashlib
import json
from pathlib import Path
from typing import Any

from benchmarks.daydream import build as daydream_build
from loop import contract, guard, restore

PIN_PATH = Path('benchmarks/daydream/build.json')


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def baseline_build(settings: contract.AgentSettings) -> contract.BuildResult:
    """Return the pinned Daydream ``BuildResult`` naming exact wheels, lockfile, and ``build.json``."""
    pin_file = daydream_build.PACKAGE / 'build.json'
    identity = dict(daydream_build.BUILD)
    artifacts: list[contract.ArtifactEntry] = []

    for name_key, digest_key, kind in (
        ('wheel_name', 'wheel_sha256', 'wheel'),
        ('atif_wheel_name', 'atif_wheel_sha256', 'atif_wheel'),
    ):
        name = identity.get(name_key)
        digest = identity.get(digest_key)
        if isinstance(name, str) and name:
            wheel_path = daydream_build.CACHE / name
            artifacts.append(
                contract.ArtifactEntry(
                    path=str(wheel_path),
                    sha256=str(digest or (_sha256_file(wheel_path) if wheel_path.is_file() else '')),
                    size_bytes=wheel_path.stat().st_size if wheel_path.is_file() else 0,
                    kind=kind,
                )
            )

    lock_file = daydream_build.CACHE / daydream_build.LOCK_NAME
    if lock_file.is_file():
        artifacts.append(
            contract.ArtifactEntry(
                path=str(lock_file),
                sha256=_sha256_file(lock_file),
                size_bytes=lock_file.stat().st_size,
                kind='lockfile',
            )
        )

    if pin_file.is_file():
        artifacts.append(
            contract.ArtifactEntry(
                path=str(pin_file),
                sha256=_sha256_file(pin_file),
                size_bytes=pin_file.stat().st_size,
                kind='build_json',
            )
        )

    return contract.BuildResult(
        build_id='pinned',
        commit=str(identity['source_commit']),
        harness_layout=settings.harness.layout,
        artifacts=tuple(artifacts),
        metadata={'build_file': str(pin_file), 'pinned': True, **identity},
    )


def prepare_restore_pin(
    settings: contract.AgentSettings,
    run: str,
    target_label: str,
    manifest: contract.SnapshotManifest,
    meta: Mapping[str, Any],
    artifacts_dest: Path,
    root: Path,
) -> dict[str, Any]:
    """Prepare the Daydream pin change pointing at the verified stored release without rebuilding."""
    del settings
    build_meta = dict(meta.get('build_metadata') or {})
    stored_build_json = artifacts_dest / 'build.json'
    if stored_build_json.is_file():
        disk_meta = json.loads(stored_build_json.read_text(encoding='utf-8'))
        if isinstance(disk_meta, Mapping):
            build_meta = {**disk_meta, **build_meta}

    by_kind = {entry.kind: entry for entry in manifest.artifacts}
    wheel_entry = by_kind.get('wheel')
    atif_entry = by_kind.get('atif_wheel')
    if wheel_entry is not None:
        wheel_sha = _sha256_file(artifacts_dest / wheel_entry.path)
        if wheel_sha != wheel_entry.sha256:
            raise restore.SnapshotDigestError(
                f'Restored wheel SHA-256 {wheel_sha} does not match manifest {wheel_entry.sha256}'
            )
        expected_wheel_sha = build_meta.get('wheel_sha256')
        if isinstance(expected_wheel_sha, str) and expected_wheel_sha and wheel_sha != expected_wheel_sha:
            raise restore.SnapshotDigestError(
                f'Restored wheel SHA-256 {wheel_sha} does not match build record {expected_wheel_sha}'
            )
    if atif_entry is not None:
        atif_sha = _sha256_file(artifacts_dest / atif_entry.path)
        if atif_sha != atif_entry.sha256:
            raise restore.SnapshotDigestError(
                f'Restored atif wheel SHA-256 {atif_sha} does not match manifest {atif_entry.sha256}'
            )
        expected_atif_sha = build_meta.get('atif_wheel_sha256')
        if isinstance(expected_atif_sha, str) and expected_atif_sha and atif_sha != expected_atif_sha:
            raise restore.SnapshotDigestError(
                f'Restored atif wheel SHA-256 {atif_sha} does not match build record {expected_atif_sha}'
            )

    pin: dict[str, Any] = {}
    for key in (*daydream_build.PIN_KEYS, 'codex_cli', 'pi_cli'):
        if key in build_meta and build_meta[key] is not None:
            pin[key] = build_meta[key]
    if 'source_commit' not in pin:
        pin['source_commit'] = manifest.commit
    if wheel_entry is not None:
        pin.setdefault('wheel_name', wheel_entry.path)
        pin['wheel_sha256'] = wheel_entry.sha256
    if atif_entry is not None:
        pin.setdefault('atif_wheel_name', atif_entry.path)
        pin['atif_wheel_sha256'] = atif_entry.sha256

    result: dict[str, Any] = {'pin': pin}
    if (root / '.git').exists() and (root / PIN_PATH).is_file():
        branch = f'restore/daydream-{run}-{target_label}'
        worktree = root / '.cache/loop/restore' / f'{run}-{target_label}'
        guard.git(root, 'worktree', 'prune')
        if worktree.exists():
            guard.git(root, 'worktree', 'remove', '--force', str(worktree))
        worktree.parent.mkdir(parents=True, exist_ok=True)
        head_sha = guard.git(root, 'rev-parse', '--verify', 'HEAD').strip()
        guard.git(root, 'worktree', 'add', '--quiet', '-B', branch, str(worktree), head_sha)
        target_pin = worktree / PIN_PATH
        target_pin.write_text(json.dumps(pin, indent=2) + '\n', encoding='utf-8')
        guard.git(worktree, 'add', str(PIN_PATH))
        if guard.git(worktree, 'status', '--porcelain'):
            guard.git(
                worktree,
                'commit',
                '--quiet',
                '--no-verify',
                '-m',
                f'Restore Daydream pin to {pin.get("version") or manifest.commit}',
                environment=restore.RESTORE_IDENTITY,
            )
        result.update(
            {
                'branch': branch,
                'worktree': str(worktree),
                'pin_file': str(target_pin),
                'commit': guard.git(worktree, 'rev-parse', '--verify', 'HEAD').strip(),
            }
        )
    return result
