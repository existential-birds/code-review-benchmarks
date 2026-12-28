"""A run stores its builds exactly and gives them back, or refuses; it never rebuilds them."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
from typing import Any

from jsonschema import Draft202012Validator, FormatChecker
import pytest

from adapters.review import ReviewAdapter
from benchmarks.daydream import build as daydream_build
from loop import __main__ as loop_cli, contract, ledger, paths as loop_paths, restore, run as looprun, settings
from real_git import commit
from test_loop_general import FakeAgentAdapter, _make_git_root, _setup_fake_run_env, _write_fake_agent_toml


def _validate_snapshot_manifest(path: Path) -> dict[str, Any]:
    data = json.loads(path.read_text(encoding='utf-8'))
    schema = contract.load_schema('snapshot_manifest')
    Draft202012Validator(schema, format_checker=FormatChecker()).validate(data)
    return data


def _restore(toml: Path, run: str, target: str, root: Path, capsys: pytest.CaptureFixture[str],
             *options: str) -> tuple[int, dict[str, Any]]:
    capsys.readouterr()
    code = loop_cli.main(['restore', '--agent', str(toml), '--run', run, '--iteration', target, '--root', str(root),
                          *options])
    return code, json.loads(capsys.readouterr().out)


def test_a_stored_build_is_restored_byte_for_byte_or_refused(
    tmp_path: Path,
    git: Any,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    toml_path, suite_root, _ = _setup_fake_run_env(
        tmp_path, git, monkeypatch, name='snap-agent', extra_budgets={'run_max_iterations': 2})
    # Iteration 1 is rejected on the climb set; iteration 2 is accepted and confirmed.
    adapter = FakeAgentAdapter(outcomes=['base', 'base', 'win', 'win', 'win', 'win'], confirm_words=['confirmed'])
    assert looprun.main(['--run', 'run-snap', '--agent', str(toml_path)], adapter=adapter, root=suite_root) == 0
    run_dir = loop_paths.agent_paths(suite_root, 'snap-agent').run_dir('run-snap')
    start, rejected, winner = (ledger._body(entry) for entry in ledger.read(run_dir)[:3])
    manifests = {name: _validate_snapshot_manifest(run_dir / f'snapshots/{name}/manifest.json')
                 for name in ('baseline', 'iter-1', 'iter-2')}

    # The ledger holds every manifest's hash; only the baseline and the winner keep their files.
    assert start['baseline_snapshot_sha256'] == manifests['baseline']['manifest_sha256']
    for body, name, stored in ((rejected, 'iter-1', False), (winner, 'iter-2', True)):
        assert (body['snapshot']['manifest_sha256'], body['snapshot']['stored']) == (
            manifests[name]['manifest_sha256'], stored)
    assert not (run_dir / 'snapshots/iter-1/artifacts').exists()

    files = {}
    for target, name in (('baseline', 'baseline'), ('2', 'iter-2')):
        artifact = manifests[name]['artifacts'][0]
        files[name] = run_dir / f'snapshots/{name}/artifacts' / artifact['path']
        code, restored = _restore(toml_path, 'run-snap', target, suite_root, capsys)
        assert code == 0 and restored['commit'] == manifests[name]['commit']
        content = Path(restored['artifacts'][0]['path']).read_bytes()
        assert content == files[name].read_bytes() and hashlib.sha256(content).hexdigest() == artifact['sha256']
    # The winner's stored file is the one its build made.
    assert files['iter-2'].read_text() == winner['candidate']['commit']

    # Never kept, or since deleted: refused, not rebuilt.
    files['baseline'].unlink()
    for target in ('1', 'baseline'):
        code, refused = _restore(toml_path, 'run-snap', target, suite_root, capsys)
        assert code == 2 and 'Stored snapshot artifact is missing' in refused['error']

    # Changed without changing its size.
    changed = files['iter-2'].read_bytes()[:-1] + b'X'
    files['iter-2'].chmod(0o644)
    files['iter-2'].write_bytes(changed)
    code, refused = _restore(toml_path, 'run-snap', '2', suite_root, capsys)
    assert code == 2 and 'SHA-256' in refused['error'] and 'does not match manifest' in refused['error']
    # With the manifest's entry made to match, its own hash is wrong; with that redone, it isn't the ledger's.
    manifest_path = run_dir / 'snapshots/iter-2/manifest.json'
    manifest = manifests['iter-2']
    manifest['artifacts'][0]['sha256'] = hashlib.sha256(changed).hexdigest()
    manifest_path.write_text(json.dumps(manifest))
    code, refused = _restore(toml_path, 'run-snap', '2', suite_root, capsys)
    assert code == 2 and 'does not match content digest' in refused['error']
    manifest['manifest_sha256'] = restore.compute_manifest_sha256(manifest)
    manifest_path.write_text(json.dumps(manifest))
    code, refused = _restore(toml_path, 'run-snap', '2', suite_root, capsys)
    assert code == 2 and 'does not match ledger' in refused['error']


@pytest.mark.parametrize('written, recorded, cause', [
    (None, b'real-bytes', 'Artifact file is missing'),
    (b'real-bytes', None, 'has no artifacts to snapshot'),
    (b'real-bytes', b'fake-bytes', 'SHA-256 .* does not match build record'),
], ids=['missing_file', 'no_artifacts', 'other_bytes'])
def test_a_run_does_not_start_when_its_baseline_cannot_be_stored(
    tmp_path: Path,
    git: Any,
    monkeypatch: pytest.MonkeyPatch,
    written: bytes | None,
    recorded: bytes | None,
    cause: str,
) -> None:
    toml_path, suite_root, _ = _setup_fake_run_env(
        tmp_path, git, monkeypatch, name='bad-baseline', extra_budgets={'run_max_iterations': 0})
    artifact = tmp_path / 'baseline.tar.gz'
    if written is not None:
        artifact.write_bytes(written)
    artifacts = () if recorded is None else (contract.ArtifactEntry(
        path=str(artifact), sha256=hashlib.sha256(recorded).hexdigest(), size_bytes=len(recorded),
        kind='harness_archive'),)

    class BaselineAdapter(FakeAgentAdapter):
        def baseline_build(self, agent_settings: contract.AgentSettings) -> contract.BuildResult:
            commit_sha = agent_settings.harness.baseline_commit
            return contract.BuildResult(build_id=commit_sha, commit=commit_sha,
                                        harness_layout=agent_settings.harness.layout, artifacts=artifacts)

    assert looprun.main(['--run', 'run-refuse', '--agent', str(toml_path)], adapter=BaselineAdapter(),
                        root=suite_root) == 2
    (entry,) = ledger.read(loop_paths.agent_paths(suite_root, 'bad-baseline').run_dir('run-refuse'))
    assert entry['kind'] == 'refusal'
    assert re.search(f'Baseline artifact snapshot failed: .*{cause}', ledger._body(entry)['reason'])


def test_restoring_a_harness_kept_in_the_repository_reverts_the_landed_merge(
    tmp_path: Path,
    git: Any,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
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
    adapter = FakeAgentAdapter()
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

    code, restored = _restore(external_toml, 'run-inrepo', 'baseline', repo, capsys, '--repo', str(repo))
    assert code == 0
    assert restored['reverted_commits'] == [merge_commit]
    assert git(Path(restored['worktree']), 'rev-parse', 'HEAD:harness') == baseline_tree_hash
    assert git(repo, 'rev-parse', f'{restored["branch"]}:harness') == baseline_tree_hash

    # A later change to the harness means the revert no longer gives the baseline.
    commit(git, repo, {'harness/extra.py': 'EXTRA = True\n'})
    code, refused = _restore(external_toml, 'run-inrepo', 'baseline', repo, capsys, '--repo', str(repo))
    assert code == 2 and 'does not equal expected' in refused['error']


def test_the_reviewers_baseline_is_restored_as_its_pinned_wheels_and_pin(
    tmp_path: Path,
    git: Any,
    pinned_wheel: Path,
) -> None:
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
