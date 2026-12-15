"""Tests for exact snapshots and deterministic restore (#781)."""
from __future__ import annotations

import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
from typing import Any

from jsonschema import Draft202012Validator, FormatChecker
import pytest

from adapters.review import ReviewAdapter
from benchmarks.daydream import build as daydream_build
from loop import __main__ as loop_cli, contract, ledger, paths as loop_paths, restore, run as looprun, settings
from real_git import commit
from test_loop_general import (
    FakeAgentAdapter,
    _install_fake_proposer,
    _make_agent_workspace,
    _make_git_root,
    _write_fake_agent_toml,
)


def _validate_snapshot_manifest(path: Path) -> dict[str, Any]:
    data = json.loads(path.read_text(encoding='utf-8'))
    schema = contract.load_schema('snapshot_manifest')
    Draft202012Validator(schema, format_checker=FormatChecker()).validate(data)
    return data


class TimestampBuildAdapter(FakeAgentAdapter):
    """Fake adapter whose builds embed a monotonic timestamp so every rebuild differs in bytes."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._build_seq = 0
        self.baseline_builds = 0
        self.candidate_builds = 0

    def _make_archive(self, out_dir: Path, label: str) -> contract.ArtifactEntry:
        self._build_seq += 1
        out_dir.mkdir(parents=True, exist_ok=True)
        archive_path = out_dir / f'{label}.tar.gz'
        payload = f'build={label};seq={self._build_seq};stamp=2026-12-15T00:00:{self._build_seq:02d}Z\n'.encode()
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode='w:gz') as tar:
            info = tarfile.TarInfo(name='build_stamp.txt')
            info.size = len(payload)
            info.mtime = 1700000000 + self._build_seq
            tar.addfile(info, io.BytesIO(payload))
        archive_bytes = buf.getvalue()
        archive_path.write_bytes(archive_bytes)
        return contract.ArtifactEntry(
            path=str(archive_path),
            sha256=hashlib.sha256(archive_bytes).hexdigest(),
            size_bytes=len(archive_bytes),
            kind='harness_archive',
        )

    def baseline_build(self, agent_settings: contract.AgentSettings) -> contract.BuildResult:
        self.baseline_builds += 1
        stage_dir = Path.cwd() / '.cache' / 'timestamp-baseline'
        entry = self._make_archive(stage_dir, f'baseline-{self._build_seq + 1}')
        return contract.BuildResult(
            build_id=agent_settings.harness.baseline_commit,
            commit=agent_settings.harness.baseline_commit,
            harness_layout=agent_settings.harness.layout,
            artifacts=(entry,),
            metadata={'version': f'0.1.{self._build_seq}'},
        )

    def build_candidate(
        self,
        agent_settings: contract.AgentSettings,
        worktree: Path,
        commit_sha: str,
        out_dir: Path,
    ) -> contract.BuildResult:
        del worktree
        self.candidate_builds += 1
        self.builds.append(commit_sha)
        entry = self._make_archive(out_dir, f'cand-{commit_sha[:8]}')
        return contract.BuildResult(
            build_id=commit_sha,
            commit=commit_sha,
            harness_layout=agent_settings.harness.layout,
            artifacts=(entry,),
            metadata={'version': f'0.2.{self._build_seq}'},
        )


def test_timestamped_build_restore_returns_byte_identical_artifact_and_never_rebuilds(
    tmp_path: Path,
    git: Any,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Restore returns byte-identical stored artifacts for baseline and winner while a rebuild would differ."""
    monkeypatch.chdir(tmp_path)
    suite_root = tmp_path / 'suite'
    suite_root.mkdir()
    _make_git_root(suite_root, git)
    toml_path, _, base_commit = _make_agent_workspace(
        tmp_path,
        git,
        name='ts-agent',
        extra_budgets={'run_max_iterations': 2},
    )
    _install_fake_proposer(monkeypatch, tmp_path)
    monkeypatch.setattr(looprun, 'ROOT', suite_root)
    monkeypatch.setattr(looprun, 'LOCK', tmp_path / 'locks/ts.lock')

    # Iteration 1 rejected on climb; Iteration 2 accepted-on-dev and confirmed as winner.
    adapter = TimestampBuildAdapter(
        outcomes=['base', 'base', 'win', 'win', 'win', 'win'],
        confirm_words=['confirmed'],
    )
    assert looprun.main(['--run', 'run-ts', '--agent', str(toml_path)], adapter=adapter, root=suite_root) == 0

    loaded = settings.load(toml_path)
    paths = loop_paths.agent_paths(suite_root, loaded.name)
    run_dir = paths.run_dir('run-ts')
    entries = ledger.read(run_dir)
    start_body = ledger._body(entries[0])
    iter1_body = ledger._body(entries[1])
    iter2_body = ledger._body(entries[2])

    assert iter1_body['verdict']['verdict'] == 'rejected'
    assert iter2_body['verdict']['verdict'] == 'accepted-on-dev'

    # Baseline and accepted winner keep stored artifact files; rejected candidate keeps patch + digest only.
    base_manifest = _validate_snapshot_manifest(run_dir / 'snapshots/baseline/manifest.json')
    iter1_manifest = _validate_snapshot_manifest(run_dir / 'snapshots/iter-1/manifest.json')
    iter2_manifest = _validate_snapshot_manifest(run_dir / 'snapshots/iter-2/manifest.json')

    assert start_body['baseline_snapshot_sha256'] == base_manifest['manifest_sha256']
    assert iter1_body['snapshot']['manifest_sha256'] == iter1_manifest['manifest_sha256']
    assert iter1_body['snapshot']['stored'] is False
    assert iter1_body['candidate']['snapshot_sha256'] == iter1_manifest['manifest_sha256']
    assert (run_dir / 'patches/1.patch').is_file()
    assert not (run_dir / 'snapshots/iter-1/artifacts').exists()

    assert iter2_body['snapshot']['manifest_sha256'] == iter2_manifest['manifest_sha256']
    assert iter2_body['snapshot']['stored'] is True
    assert iter2_body['candidate']['snapshot_sha256'] == iter2_manifest['manifest_sha256']

    stored_base_file = run_dir / 'snapshots/baseline/artifacts' / base_manifest['artifacts'][0]['path']
    stored_win_file = run_dir / 'snapshots/iter-2/artifacts' / iter2_manifest['artifacts'][0]['path']
    stored_base_bytes = stored_base_file.read_bytes()
    stored_win_bytes = stored_win_file.read_bytes()

    # Prove a rebuild differs in bytes and SHA-256.
    rebuilt_base = adapter.baseline_build(loaded.agent)
    rebuilt_base_bytes = Path(rebuilt_base.artifacts[0].path).read_bytes()
    assert rebuilt_base_bytes != stored_base_bytes
    assert rebuilt_base.artifacts[0].sha256 != base_manifest['artifacts'][0]['sha256']

    rebuilt_win = adapter.build_candidate(
        loaded.agent,
        tmp_path,
        iter2_body['candidate']['commit'],
        tmp_path / 'rebuilt-win',
    )
    rebuilt_win_bytes = Path(rebuilt_win.artifacts[0].path).read_bytes()
    assert rebuilt_win_bytes != stored_win_bytes
    assert rebuilt_win.artifacts[0].sha256 != iter2_manifest['artifacts'][0]['sha256']

    # Restore must NEVER call baseline_build or build_candidate.
    base_calls_before = adapter.baseline_builds
    cand_calls_before = adapter.candidate_builds

    capsys.readouterr()
    assert loop_cli.main([
        'restore',
        '--agent', str(toml_path),
        '--run', 'run-ts',
        '--iteration', 'baseline',
        '--root', str(suite_root),
    ]) == 0
    base_restored = json.loads(capsys.readouterr().out)
    assert base_restored['rebuilt'] is False
    assert base_restored['commit'] == base_commit
    assert Path(base_restored['artifacts'][0]['path']).read_bytes() == stored_base_bytes
    assert base_restored['artifacts'][0]['sha256'] == base_manifest['artifacts'][0]['sha256']
    assert Path(base_restored['pin_change_path']).is_file()

    assert loop_cli.main([
        'restore',
        '--agent', str(toml_path),
        '--run', 'run-ts',
        '--iteration', '2',
        '--root', str(suite_root),
    ]) == 0
    win_restored = json.loads(capsys.readouterr().out)
    assert win_restored['rebuilt'] is False
    assert win_restored['commit'] == iter2_body['candidate']['commit']
    assert Path(win_restored['artifacts'][0]['path']).read_bytes() == stored_win_bytes
    assert win_restored['artifacts'][0]['sha256'] == iter2_manifest['artifacts'][0]['sha256']

    assert adapter.baseline_builds == base_calls_before
    assert adapter.candidate_builds == cand_calls_before

    # Rejected iteration kept digest only, so restore refuses rather than rebuilding.
    assert loop_cli.main([
        'restore',
        '--agent', str(toml_path),
        '--run', 'run-ts',
        '--iteration', '1',
        '--root', str(suite_root),
    ]) == 2
    err_payload = json.loads(capsys.readouterr().out)
    assert 'missing' in err_payload['error'].lower()

    # Deleting the stored baseline artifact makes restore refuse with no rebuild fallback.
    stored_base_file.chmod(0o644)
    stored_base_file.unlink()
    assert loop_cli.main([
        'restore',
        '--agent', str(toml_path),
        '--run', 'run-ts',
        '--iteration', 'baseline',
        '--root', str(suite_root),
    ]) == 2
    assert 'missing' in json.loads(capsys.readouterr().out)['error'].lower()
    assert adapter.baseline_builds == base_calls_before

    # Tampering with stored winner artifact bytes makes restore refuse on SHA-256 mismatch.
    stored_win_file.chmod(0o644)
    stored_win_file.write_bytes(stored_win_bytes + b'corrupted')
    assert loop_cli.main([
        'restore',
        '--agent', str(toml_path),
        '--run', 'run-ts',
        '--iteration', '2',
        '--root', str(suite_root),
    ]) == 2
    assert 'size' in json.loads(capsys.readouterr().out)['error'].lower() or 'sha-256' in capsys.readouterr().out.lower()
    assert adapter.candidate_builds == cand_calls_before


@pytest.mark.parametrize('failure_mode', ['missing_artifact', 'empty_artifacts', 'digest_mismatch'])
def test_run_start_refuses_with_refusal_entry_when_baseline_snapshot_fails(
    tmp_path: Path,
    git: Any,
    monkeypatch: pytest.MonkeyPatch,
    failure_mode: str,
) -> None:
    suite_root = tmp_path / 'suite'
    suite_root.mkdir()
    _make_git_root(suite_root, git)
    toml_path, _, base_commit = _make_agent_workspace(
        tmp_path,
        git,
        name=f'bad-{failure_mode}',
        extra_budgets={'run_max_iterations': 0},
    )
    monkeypatch.setattr(looprun, 'ROOT', suite_root)
    monkeypatch.setattr(looprun, 'LOCK', tmp_path / f'locks/{failure_mode}.lock')

    class BrokenBaselineAdapter(FakeAgentAdapter):
        def baseline_build(self, agent_settings: contract.AgentSettings) -> contract.BuildResult:
            if failure_mode == 'empty_artifacts':
                return contract.BuildResult(
                    build_id=base_commit,
                    commit=base_commit,
                    harness_layout=agent_settings.harness.layout,
                    artifacts=(),
                )
            artifact = tmp_path / f'{failure_mode}.tar.gz'
            if failure_mode == 'digest_mismatch':
                artifact.write_bytes(b'real-bytes')
                return contract.BuildResult(
                    build_id=base_commit,
                    commit=base_commit,
                    harness_layout=agent_settings.harness.layout,
                    artifacts=(
                        contract.ArtifactEntry(
                            path=str(artifact),
                            sha256='f' * 64,
                            size_bytes=len(b'real-bytes'),
                            kind='harness_archive',
                        ),
                    ),
                )
            return contract.BuildResult(
                build_id=base_commit,
                commit=base_commit,
                harness_layout=agent_settings.harness.layout,
                artifacts=(
                    contract.ArtifactEntry(
                        path=str(artifact),
                        sha256='a' * 64,
                        size_bytes=10,
                        kind='harness_archive',
                    ),
                ),
            )

    code = looprun.main(['--run', 'run-refuse', '--agent', str(toml_path)], adapter=BrokenBaselineAdapter(), root=suite_root)
    assert code == 2
    entries = ledger.read(loop_paths.agent_paths(suite_root, f'bad-{failure_mode}').run_dir('run-refuse'))
    assert [entry['kind'] for entry in entries] == ['refusal']
    body = ledger._body(entries[0])
    assert body['gate'] == 'validation'
    assert 'Baseline artifact snapshot failed' in body['reason']


def test_in_repo_layout_restore_reverts_merge_and_matches_baseline_tree_hash(
    tmp_path: Path,
    git: Any,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """In-repository layout with real git: after restore, harness tree hash equals baseline's."""
    repo = tmp_path / 'monorepo'
    repo.mkdir()
    git(repo, 'init', '-q', '-b', 'main')
    base_commit = commit(
        git,
        repo,
        {
            '.gitignore': 'loop-runs/\n.cache/\nartifacts/\njobs/\nconfirmations/\n',
            'README.md': 'monorepo root\n',
            'harness/solver.py': 'MODE = "baseline"\n',
            'harness/prompts.py': 'PROMPT = "v0"\n',
        },
    )
    baseline_tree_hash = git(repo, 'rev-parse', f'{base_commit}:harness')

    external_toml = tmp_path / 'inrepo-agent.toml'
    _write_fake_agent_toml(
        external_toml,
        name='inrepo-agent',
        repo_dir=repo,
        base_commit=base_commit,
        extra_budgets={'run_max_iterations': 0},
    )
    external_toml.write_text(
        external_toml.read_text(encoding='utf-8').replace(
            f'layout = "external_repo"\nlocation = {json.dumps(str(repo))}',
            'layout = "in_repo_dir"\nlocation = "harness"',
        ),
        encoding='utf-8',
    )

    suite_root = repo
    monkeypatch.setattr(looprun, 'ROOT', suite_root)
    monkeypatch.setattr(looprun, 'LOCK', tmp_path / 'locks/inrepo.lock')

    # Start a real run with run_max_iterations=0 to store the baseline snapshot cleanly.
    adapter = TimestampBuildAdapter()
    assert looprun.main(['--run', 'run-inrepo', '--agent', str(external_toml)], adapter=adapter, root=suite_root) == 0

    run_dir = loop_paths.agent_paths(suite_root, 'inrepo-agent').run_dir('run-inrepo')
    start_body = ledger._body(ledger.read(run_dir)[0])
    assert start_body['baseline']['tree_hash'] == baseline_tree_hash

    # Create a winner branch, merge it with --no-ff, and add a later unrelated commit on main.
    git(repo, 'checkout', '-q', '-b', 'loop/win-1', base_commit)
    winner_commit = commit(
        git,
        repo,
        {'harness/solver.py': 'MODE = "winner-v1"\n', 'harness/prompts.py': 'PROMPT = "v1"\n'},
    )
    git(repo, 'checkout', '-q', 'main')
    git(repo, 'merge', '--no-ff', '--no-edit', '-m', 'Merge winner #1', 'loop/win-1')
    merge_commit = git(repo, 'rev-parse', 'HEAD')
    commit(git, repo, {'README.md': 'monorepo root\nupdated docs\n'})

    assert git(repo, 'rev-parse', 'HEAD:harness') != baseline_tree_hash

    ledger.append(
        run_dir,
        'iteration',
        {
            'iteration': 1,
            'verdict': {'verdict': 'accepted-on-dev', 'reasons': ['improved']},
            'candidate': {'commit': winner_commit, 'patch_id': 'a' * 40},
        },
        patch='diff --git a/harness/solver.py b/harness/solver.py\n',
        agent='inrepo-agent',
    )
    ledger.append(run_dir, 'confirmation', {'iteration': 1, 'verdict': 'confirmed'}, agent='inrepo-agent')
    ledger.append(
        run_dir,
        'landing',
        {'iteration': 1, 'url': 'https://example.invalid/pr/1', 'branch': 'loop/win-1', 'commit': winner_commit},
        agent='inrepo-agent',
    )
    ledger.append(
        run_dir,
        'merge',
        {'iteration': 1, 'url': 'https://example.invalid/pr/1', 'merge_commit': merge_commit},
        agent='inrepo-agent',
    )

    capsys.readouterr()
    assert loop_cli.main([
        'restore',
        '--agent', str(external_toml),
        '--run', 'run-inrepo',
        '--iteration', 'baseline',
        '--repo', str(repo),
        '--root', str(suite_root),
    ]) == 0
    restored = json.loads(capsys.readouterr().out)
    assert restored['rebuilt'] is False
    assert restored['layout'] == 'in_repo_dir'
    assert restored['reverted_commits'] == [merge_commit]
    assert restored['tree_matches_baseline'] is True
    assert restored['tree_hash'] == baseline_tree_hash
    assert git(Path(restored['worktree']), 'rev-parse', 'HEAD:harness') == baseline_tree_hash
    assert git(repo, 'rev-parse', f'{restored["branch"]}:harness') == baseline_tree_hash

    # If a later commit altered harness/ independently so reverting merge_commit doesn't match baseline, restore refuses.
    commit(git, repo, {'harness/extra.py': 'EXTRA = True\n'})
    assert loop_cli.main([
        'restore',
        '--agent', str(external_toml),
        '--run', 'run-inrepo',
        '--iteration', 'baseline',
        '--repo', str(repo),
        '--root', str(suite_root),
    ]) == 2
    assert 'does not equal expected' in json.loads(capsys.readouterr().out)['error']


def test_review_baseline_snapshot_digest_equals_wheel_sha256_and_prepares_pin(
    tmp_path: Path,
    git: Any,
    pinned_wheel: Path,
) -> None:
    """Review baseline snapshot's wheel digest equals wheel_sha256 in its build record."""
    del pinned_wheel
    suite_root = tmp_path / 'suite'
    suite_root.mkdir()
    _make_git_root(suite_root, git)
    pin_dir = suite_root / 'benchmarks/daydream'
    pin_dir.mkdir(parents=True)
    (pin_dir / 'build.json').write_text(json.dumps(daydream_build.BUILD, indent=2) + '\n', encoding='utf-8')
    git(suite_root, 'add', 'benchmarks/daydream/build.json')
    git(suite_root, 'commit', '-q', '-m', 'chore: add build.json')

    loaded = settings.load()
    adapter = ReviewAdapter(root=suite_root)
    base_build = adapter.baseline_build(loaded.agent)
    run_dir = loop_paths.agent_paths(suite_root, 'review').run_dir('run-rev')

    manifest, meta = restore.store_baseline_snapshot(
        run_dir,
        loaded,
        base_build,
        root=suite_root,
        require_build_artifacts=True,
    )
    by_kind = {entry.kind: entry for entry in manifest.artifacts}
    assert by_kind['wheel'].sha256 == daydream_build.BUILD['wheel_sha256']
    assert by_kind['atif_wheel'].sha256 == daydream_build.BUILD['atif_wheel_sha256']

    # Record run-start and verify restore prepares the pin branch pointing at the stored release.
    ledger.append(
        run_dir,
        'run-start',
        {
            'settings': loaded.effective(),
            'comparable_slots': loaded.comparable_slots(),
            'suite_commit': git(suite_root, 'rev-parse', 'HEAD'),
            'baseline': {'commit': base_build.commit, 'build_id': base_build.build_id},
            'baseline_commit': base_build.commit,
            'baseline_snapshot_sha256': manifest.manifest_sha256,
            'baseline_summary_sha256': '0' * 64,
        },
        agent='review',
    )
    # Tamper with the live cache wheel and build.json to prove restore does not read live cache or rebuild.
    (daydream_build.CACHE / daydream_build.BUILD['wheel_name']).write_bytes(b'tampered-cache-wheel')
    (suite_root / 'benchmarks/daydream/build.json').write_text('{"source_commit": "other"}\n', encoding='utf-8')
    git(suite_root, 'add', 'benchmarks/daydream/build.json')
    git(suite_root, 'commit', '-q', '-m', 'chore: bump pin')

    resumed_loaded = settings.load()
    result = restore.restore('run-rev', 'baseline', resumed_loaded, root=suite_root, adapter=adapter)
    assert result['rebuilt'] is False
    assert result['pin']['wheel_sha256'] == daydream_build.BUILD['wheel_sha256']
    assert result['pin']['source_commit'] == daydream_build.BUILD['source_commit']
    restored_pin = json.loads(Path(result['pin_file']).read_text(encoding='utf-8'))
    assert restored_pin['wheel_sha256'] == daydream_build.BUILD['wheel_sha256']
    restored_wheel = Path(result['restored_dir']) / by_kind['wheel'].path
    assert hashlib.sha256(restored_wheel.read_bytes()).hexdigest() == daydream_build.BUILD['wheel_sha256']

    # If the cache wheel fails digest check before run start, store_baseline_snapshot refuses.
    with pytest.raises(restore.SnapshotDigestError, match='SHA-256'):
        restore.store_baseline_snapshot(
            loop_paths.agent_paths(suite_root, 'review').run_dir('run-rev-bad'),
            loaded,
            adapter.baseline_build(loaded.agent),
            root=suite_root,
            require_build_artifacts=True,
        )


def test_restore_cli_entrypoint_subprocess_runs_with_no_benchmarks_or_adapters(tmp_path: Path, git: Any, real_git: Path) -> None:
    """``python -m loop restore`` succeeds from a clean subprocess."""
    repo_root = Path(__file__).resolve().parents[1]
    suite_root = tmp_path / 'suite'
    suite_root.mkdir()
    _make_git_root(suite_root, git)
    toml_path, _, base_commit = _make_agent_workspace(tmp_path, git, name='sub-agent')
    loaded = settings.load(toml_path)
    run_dir = loop_paths.agent_paths(suite_root, 'sub-agent').run_dir('run-sub')
    archive_src = tmp_path / 'src.tar.gz'
    archive_src.write_bytes(b'exact-stored-bytes')
    build_res = contract.BuildResult(
        build_id=base_commit,
        commit=base_commit,
        harness_layout='external_repo',
        artifacts=(
            contract.ArtifactEntry(
                path=str(archive_src),
                sha256=hashlib.sha256(b'exact-stored-bytes').hexdigest(),
                size_bytes=len(b'exact-stored-bytes'),
                kind='harness_archive',
            ),
        ),
    )
    manifest, _ = restore.store_baseline_snapshot(run_dir, loaded, build_res, root=suite_root)
    ledger.append(
        run_dir,
        'run-start',
        {
            'settings': loaded.effective(),
            'comparable_slots': loaded.comparable_slots(),
            'suite_commit': 'a' * 40,
            'baseline': {'commit': base_commit, 'build_id': base_commit},
            'baseline_commit': base_commit,
            'baseline_snapshot_sha256': manifest.manifest_sha256,
            'baseline_summary_sha256': 'b' * 64,
        },
        agent='sub-agent',
    )
    archive_src.unlink()
    proc = subprocess.run(
        [
            sys.executable,
            '-m',
            'loop',
            'restore',
            '--agent',
            str(toml_path),
            '--run',
            'run-sub',
            '--iteration',
            'baseline',
            '--root',
            str(suite_root),
        ],
        cwd=repo_root,
        env={**os.environ, 'PATH': f'{real_git.parent}{os.pathsep}{os.environ["PATH"]}'},
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload['manifest_sha256'] == manifest.manifest_sha256
    assert Path(payload['artifacts'][0]['path']).read_bytes() == b'exact-stored-bytes'
