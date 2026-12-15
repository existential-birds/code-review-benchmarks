"""Tests for private Hugging Face run-record sync, exclusions, token isolation, pruning, and replay (#782)."""
from __future__ import annotations

import ast
import hashlib
import json
from pathlib import Path
import shutil
import socket
import subprocess
import sys
from types import SimpleNamespace
from typing import Any

from huggingface_hub.errors import EntryNotFoundError, RepositoryNotFoundError
from jsonschema import Draft202012Validator, FormatChecker
import pytest

from loop import (
    __main__ as loop_cli,
    contract,
    ledger,
    paths as loop_paths,
    propose,
    prune,
    records,
    restore,
    run as looprun,
    settings,
)
from test_loop_general import FakeAgentAdapter, _setup_fake_run_env
from test_loop_replay import _write_generic_plugin, _write_generic_toml, _write_records_and_summary

ROOT = Path(__file__).resolve().parents[1]
FIXTURE_RUN = ROOT / 'tests/fixtures/loop-replay/replay-fixture-1'
REVIEW_AGENT = ROOT / 'adapters/review/agent.toml'


def _block_sockets(monkeypatch: pytest.MonkeyPatch) -> None:
    class _BlockedSocket(socket.socket):
        def __init__(self, *args: object, **kwargs: object) -> None:
            raise AssertionError(f'Network sockets are blocked during offline records tests: {args!r} {kwargs!r}')

    def _deny(*args: object, **kwargs: object) -> object:
        raise AssertionError(f'Network sockets are blocked during offline records tests: {args!r} {kwargs!r}')

    monkeypatch.setattr(socket, 'socket', _BlockedSocket)
    monkeypatch.setattr(socket, 'create_connection', _deny)


def _validate_manifest_schema(manifest_dict: dict[str, Any]) -> None:
    schema = contract.load_schema('records_manifest')
    Draft202012Validator.check_schema(schema)
    Draft202012Validator(schema, format_checker=FormatChecker()).validate(manifest_dict)


def test_loop_records_imports_nothing_from_benchmarks_or_adapters() -> None:
    records_path = ROOT / 'loop/records.py'
    tree = ast.parse(records_path.read_text(encoding='utf-8'), filename=str(records_path))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith(('benchmarks', 'adapters')), alias.name
        elif isinstance(node, ast.ImportFrom) and node.module:
            assert not node.module.startswith(('benchmarks', 'adapters')), node.module

    proc = subprocess.run(
        [
            sys.executable,
            '-c',
            'import importlib, sys; importlib.import_module("loop.records"); '
            'bad = [k for k in sys.modules if k == "benchmarks" or k.startswith("benchmarks.") '
            'or k == "adapters" or k.startswith("adapters.")]; '
            'assert not bad, bad',
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


def test_push_follows_every_ledger_append_and_stop_and_replay_on_empty_dir(
    tmp_path: Path,
    git: Any,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    local_records_hub: Path,
) -> None:
    _block_sockets(monkeypatch)
    toml_path, suite_root, _ = _setup_fake_run_env(
        tmp_path,
        git,
        monkeypatch,
        name='toy-sync',
        extra_budgets={'run_max_iterations': 3, 'plateau_iterations': 3},
    )
    # Use a schema-valid dataset name existentialbirds/loop-runs-toy-sync.
    toml_text = toml_path.read_text(encoding='utf-8').replace(
        'records_dataset = "fake/toy-sync"',
        'records_dataset = "existentialbirds/loop-runs-toy-sync"',
    )
    toml_path.write_text(toml_text, encoding='utf-8')

    push_snapshots: list[list[str]] = []
    orig_upload = records.LocalRecordsHub.upload_run_folder

    def spy_upload(
        self: records.LocalRecordsHub,
        repo_id: str,
        run_id: str,
        staging_dir: Path,
        commit_message: str,
    ) -> None:
        lines = [
            json.loads(line)['kind']
            for line in (staging_dir / 'ledger.jsonl').read_text(encoding='utf-8').splitlines()
            if line.strip()
        ]
        push_snapshots.append(lines)
        orig_upload(self, repo_id, run_id, staging_dir, commit_message)

    monkeypatch.setattr(records.LocalRecordsHub, 'upload_run_folder', spy_upload)

    adapter = FakeAgentAdapter(outcomes=['base', 'base', 'win', 'win', 'win', 'win'], confirm_words=['confirmed'])
    assert looprun.main(['--run', 'sync-run-1', '--agent', str(toml_path)], adapter=adapter, root=suite_root) == 0

    # run-start -> iteration 1 (rejected) -> iteration 2 (accepted) -> confirmation -> landing -> stop
    assert push_snapshots == [
        ['run-start'],
        ['run-start', 'iteration'],
        ['run-start', 'iteration', 'iteration'],
        ['run-start', 'iteration', 'iteration', 'confirmation'],
        ['run-start', 'iteration', 'iteration', 'confirmation', 'landing'],
        ['run-start', 'iteration', 'iteration', 'confirmation', 'landing', 'stop'],
    ]

    # Dataset was created private automatically.
    hub = records.LocalRecordsHub(local_records_hub)
    assert hub.dataset_visibility('existentialbirds/loop-runs-toy-sync') is True
    manifest = hub.fetch_manifest('existentialbirds/loop-runs-toy-sync', 'sync-run-1')
    assert manifest is not None
    _validate_manifest_schema(manifest)

    # Pull into an empty directory and verify contents.
    empty_runs = tmp_path / 'empty-runs'
    empty_runs.mkdir()
    code = loop_cli.main([
        'records', 'pull', '--agent', str(toml_path), '--runs-dir', str(empty_runs), 'sync-run-1',
    ])
    out = capsys.readouterr().out
    assert code == 0, out
    pulled_dir = empty_runs / 'sync-run-1'
    assert (pulled_dir / 'ledger.jsonl').is_file()
    assert (pulled_dir / 'patches/1.patch').is_file()
    assert (pulled_dir / 'patches/2.patch').is_file()
    assert (pulled_dir / 'noise.json').is_file()
    assert (pulled_dir / 'settings.toml').is_file()
    assert (pulled_dir / 'snapshots/baseline/manifest.json').is_file()
    assert (pulled_dir / 'snapshots/iter-2/artifacts').is_dir()


def test_pull_into_empty_dir_and_replay_fixture_with_sockets_blocked(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    local_records_hub: Path,
) -> None:
    _block_sockets(monkeypatch)

    # Push Schema 1 replay-fixture-1 via unified CLI.
    assert loop_cli.main([
        'records', 'push', '--agent', str(REVIEW_AGENT), str(FIXTURE_RUN),
    ]) == 0
    pushed = json.loads(capsys.readouterr().out)
    _validate_manifest_schema(pushed)

    # List runs via unified CLI.
    assert loop_cli.main(['records', 'list', '--agent', str(REVIEW_AGENT)]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert listed['private'] is True
    assert [r['run_id'] for r in listed['runs']] == ['replay-fixture-1']

    # Pull into a completely empty directory and replay offline.
    empty_runs = tmp_path / 'clean-pull'
    empty_runs.mkdir()
    assert loop_cli.main([
        'records', 'pull', '--agent', str(REVIEW_AGENT), '--runs-dir', str(empty_runs), 'replay-fixture-1',
    ]) == 0
    pull_info = json.loads(capsys.readouterr().out)
    assert pull_info['ok'] is True

    assert loop_cli.main([
        'replay', '--agent', str(REVIEW_AGENT), '--runs-dir', str(empty_runs), 'replay-fixture-1',
    ]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report['ok'] is True
    assert [it['verdict'] for it in report['iterations']] == ['rejected', 'accepted-on-dev']

    # Also verify Schema 2 generic run pull + replay in an empty directory.
    plugin_dir = tmp_path / 'plugins'
    adapter_spec = _write_generic_plugin(plugin_dir)
    monkeypatch.syspath_prepend(str(plugin_dir))
    base_commit = '0' * 40
    toml_path, noise_path = _write_generic_toml(tmp_path, base_commit=base_commit)
    loaded = settings.load(toml_path)
    adapter = loop_paths.resolve_adapter(loaded, adapter_spec=adapter_spec)
    src_root = tmp_path / 'src-root'
    paths = loop_paths.agent_paths(src_root, loaded.name)
    run_id = 'toy-pull-replay'
    run_dir = paths.run_dir(run_id)
    base_path, base_sha = _write_records_and_summary(
        adapter, loaded, paths.artifacts_dir / f'{run_id}-baseline',
        run_id=run_id, iteration=0, build_id=base_commit, split='climb',
        cases=['c1', 'c2'], rounds_scores=[(0.50, 1.0, 10.0), (0.50, 1.0, 10.0)],
    )
    it1_path, it1_sha = _write_records_and_summary(
        adapter, loaded, paths.artifacts_dir / f'{run_id}-1-climb',
        run_id=run_id, iteration=1, build_id='1' * 40, split='climb',
        cases=['c1', 'c2'], rounds_scores=[(0.40, 1.0, 10.0)],
    )
    from loop import decide
    it1_dec = decide.decide(
        json.loads(base_path.read_text(encoding='utf-8')),
        json.loads(it1_path.read_text(encoding='utf-8')),
        'climb',
        loaded,
        primary_metric_label='pass rate',
    )
    ledger.append(
        run_dir,
        'run-start',
        {
            'settings': loaded.effective(),
            'comparable_slots': loaded.comparable_slots(),
            'suite_commit': 's' * 40,
            'baseline': {'commit': base_commit, 'build_id': base_commit},
            'baseline_commit': base_commit,
            'baseline_summary_sha256': base_sha,
            'noise_record_sha256': hashlib.sha256(noise_path.read_bytes()).hexdigest(),
        },
        agent=loaded.name,
    )
    ledger.append(
        run_dir,
        'iteration',
        {
            'iteration': 1,
            'verdict': {'verdict': 'rejected', 'reasons': list(it1_dec['reasons'])},
            'candidate': {'commit': '1' * 40, 'patch_id': 'a' * 40},
            'scores': {
                'climb': {
                    'summary': str(it1_path),
                    'summary_sha256': it1_sha,
                    'baseline_summary': str(base_path),
                    'baseline_summary_sha256': base_sha,
                },
            },
        },
        patch='diff --git a/h.py b/h.py\n',
        agent=loaded.name,
    )
    assert loop_cli.main([
        'records', 'push', '--agent', str(toml_path), '--root', str(src_root), run_id,
    ]) == 0
    capsys.readouterr()

    clean_dir = tmp_path / 'empty-toy-pull' / run_id
    assert loop_cli.main([
        'records', 'pull', '--agent', str(toml_path), '--output', str(clean_dir), run_id,
    ]) == 0
    capsys.readouterr()
    assert loop_cli.main([
        'replay', '--agent', str(toml_path), '--adapter', adapter_spec, str(clean_dir),
    ]) == 0
    toy_report = json.loads(capsys.readouterr().out)
    assert toy_report['ok'] is True
    assert [it['verdict'] for it in toy_report['iterations']] == ['rejected']


def test_failed_push_retries_and_three_consecutive_failures_stop_with_infrastructure(
    tmp_path: Path,
    git: Any,
    monkeypatch: pytest.MonkeyPatch,
    local_records_hub: Path,
) -> None:
    _block_sockets(monkeypatch)
    toml_path, suite_root, _ = _setup_fake_run_env(
        tmp_path,
        git,
        monkeypatch,
        name='retry-agent',
        extra_budgets={'run_max_iterations': 4, 'plateau_iterations': 5},
    )

    # 1. Fail twice, then succeed on 3rd append: nothing lost locally, run completes on plateau/budget.
    attempts = [0]
    orig_upload = records.LocalRecordsHub.upload_run_folder

    def flaky_upload(
        self: records.LocalRecordsHub,
        repo_id: str,
        run_id: str,
        staging_dir: Path,
        commit_message: str,
    ) -> None:
        attempts[0] += 1
        if attempts[0] <= 2:
            raise OSError('transient hub timeout')
        orig_upload(self, repo_id, run_id, staging_dir, commit_message)

    monkeypatch.setattr(records.LocalRecordsHub, 'upload_run_folder', flaky_upload)
    adapter = FakeAgentAdapter(outcomes=['base'] * 10)
    assert looprun.main(['--run', 'run-retry', '--agent', str(toml_path)], adapter=adapter, root=suite_root) == 0
    entries = ledger.read(loop_paths.agent_paths(suite_root, 'retry-agent').run_dir('run-retry'))
    assert ledger._body(entries[-1])['reason'] == 'budget'
    hub = records.LocalRecordsHub(local_records_hub)
    manifest = hub.fetch_manifest('fake/retry-agent', 'run-retry')
    assert manifest is not None

    # 2. Fail 3 times in a row: stops run with infrastructure and preserves local records.
    sub2 = tmp_path / 'sub2'
    sub2.mkdir()
    toml_path2, suite_root2, _ = _setup_fake_run_env(
        sub2,
        git,
        monkeypatch,
        name='retry-agent-2',
        extra_budgets={'run_max_iterations': 4, 'plateau_iterations': 5},
    )

    def always_fail(
        self: records.LocalRecordsHub,
        repo_id: str,
        run_id: str,
        staging_dir: Path,
        commit_message: str,
    ) -> None:
        del self, repo_id, run_id, staging_dir, commit_message
        raise OSError('persistent hub outage')

    monkeypatch.setattr(records.LocalRecordsHub, 'upload_run_folder', always_fail)
    adapter2 = FakeAgentAdapter(outcomes=['base'] * 10)
    assert looprun.main(['--run', 'run-fail-3', '--agent', str(toml_path2)], adapter=adapter2, root=suite_root2) == 0
    run_fail_dir = loop_paths.agent_paths(suite_root2, 'retry-agent-2').run_dir('run-fail-3')
    fail_entries = ledger.read(run_fail_dir)
    assert [e['kind'] for e in fail_entries] == ['run-start', 'iteration', 'iteration', 'stop']
    stop_body = ledger._body(fail_entries[-1])
    assert stop_body['reason'] == 'infrastructure'
    assert '3 times in a row' in stop_body['detail']
    assert (run_fail_dir / 'patches/1.patch').is_file()
    assert (run_fail_dir / 'patches/2.patch').is_file()


def test_non_private_dataset_refused_loudly_and_hf_api_privacy_checks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    local_records_hub: Path,
) -> None:
    _block_sockets(monkeypatch)
    hub = records.LocalRecordsHub(local_records_hub)
    hub.set_visibility('existentialbirds/loop-runs-review', private=False)

    code = loop_cli.main(['records', 'push', '--agent', str(REVIEW_AGENT), str(FIXTURE_RUN)])
    err = capsys.readouterr().err
    assert code == 1
    assert 'non-private' in err
    assert 'existentialbirds/loop-runs-review' in err

    # Also verify HuggingFaceRecordsHub against a fake HfApi: refuses public, creates missing as private=True.
    calls: list[tuple[str, Any]] = []

    class FakeHfApi:
        def __init__(self, *, existing_private: bool | None) -> None:
            self.existing_private = existing_private

        def dataset_info(self, repo_id: str) -> Any:
            calls.append(('dataset_info', repo_id))
            if self.existing_private is None:
                resp = SimpleNamespace(
                    status_code=404,
                    headers={},
                    text='Not Found',
                    request=SimpleNamespace(url=f'https://huggingface.co/api/datasets/{repo_id}'),
                )
                raise RepositoryNotFoundError(f'missing {repo_id}', response=resp)
            return SimpleNamespace(id=repo_id, private=self.existing_private)

        def create_repo(self, repo_id: str, **kwargs: Any) -> None:
            calls.append(('create_repo', (repo_id, kwargs)))
            assert kwargs['repo_type'] == 'dataset'
            assert kwargs['private'] is True
            self.existing_private = True

        def upload_folder(self, **kwargs: Any) -> None:
            calls.append(('upload_folder', kwargs))

        def hf_hub_download(self, **kwargs: Any) -> str:
            raise EntryNotFoundError('missing')

        def list_repo_tree(self, **kwargs: Any) -> list[Any]:
            return []

    hf_public = records.HuggingFaceRecordsHub(api=FakeHfApi(existing_private=False))
    with pytest.raises(records.PublicDatasetError, match='non-private'):
        records.push_run(FIXTURE_RUN, settings.load(REVIEW_AGENT), hub=hf_public)

    hf_missing = records.HuggingFaceRecordsHub(api=FakeHfApi(existing_private=None))
    manifest = records.push_run(FIXTURE_RUN, settings.load(REVIEW_AGENT), hub=hf_missing)
    assert manifest.run_id == 'replay-fixture-1'
    assert any(kind == 'create_repo' for kind, _ in calls)
    assert any(kind == 'upload_folder' for kind, _ in calls)


def test_excluded_files_never_staged_or_uploaded(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    local_records_hub: Path,
) -> None:
    _block_sockets(monkeypatch)
    run_dir = tmp_path / 'run-excluded-check'
    shutil.copytree(FIXTURE_RUN, run_dir)

    # Seed valid additional allowed files: snapshots, confirmation verdict/request/uses, strength report.
    snap_art = run_dir / 'snapshots/baseline/artifacts'
    snap_art.mkdir(parents=True)
    wheel = snap_art / 'daydream.whl'
    wheel.write_bytes(b'wheel-bytes')
    snap_body = {
        'schema_version': contract.SCHEMA_VERSIONS['snapshot_manifest'],
        'agent': 'review',
        'role': 'baseline',
        'build_id': 'pinned',
        'commit': 'b' * 40,
        'harness_layout': 'external_repo',
        'created_at': '2026-12-14T12:00:00Z',
        'artifacts': [
            {
                'path': 'daydream.whl',
                'sha256': hashlib.sha256(b'wheel-bytes').hexdigest(),
                'size_bytes': len(b'wheel-bytes'),
                'kind': 'wheel',
            }
        ],
    }
    snap_body['manifest_sha256'] = restore.compute_manifest_sha256(snap_body)
    (run_dir / 'snapshots/baseline/manifest.json').write_text(json.dumps(snap_body), encoding='utf-8')
    (run_dir / 'snapshots/baseline/meta.json').write_text(json.dumps({'kept_artifacts': True}), encoding='utf-8')
    (run_dir / 'strength').mkdir()
    (run_dir / 'strength/run-start.json').write_text(json.dumps({'verdict': 'pass'}), encoding='utf-8')
    cand_conf = run_dir / ('confirmations/' + '1' * 40)
    cand_conf.mkdir(parents=True, exist_ok=True)
    (run_dir / 'confirmations/uses.json').write_text(json.dumps({'reviewbench': 1}), encoding='utf-8')
    (cand_conf / 'verdict.json').write_text(json.dumps({'verdict': 'confirmed'}), encoding='utf-8')
    (cand_conf / 'request.json').write_text(json.dumps({'baseline': 'pinned', 'candidate': '1' * 40}), encoding='utf-8')

    # Seed excluded files of EVERY forbidden kind.
    excluded_rel_paths = [
        'holdout.txt',
        'holdout_cases.json',
        'held-out/cases.txt',
        'heldout_scores.json',
        'transcript.json',
        'transcripts/case-1.json',
        'trajectory.atif.json',
        'trajectories/run.json',
        'agent.log',
        'logs/attempt-1.prompt.md',
        'logs/attempt-1.log',
        'evidence/index.json',
        'evidence/cases/case-1.json',
        'proposals.json',
        'labels.jsonl',
        'checkout/repo/file.py',
        'worktrees/iter-1/daydream/config.py',
        '.git/HEAD',
        f'confirmations/{"1" * 40}/result.json',
        f'confirmations/{"1" * 40}/confirm.log',
        f'confirmations/{"1" * 40}/reviewbench/summary.json',
        'confirmations/baselines/pinned/reviewbench/summary.json',
        'artifacts/iter-1-climb/catalog/task.toml',
        'artifacts/iter-1-climb/jobs/job1/agent.log',
        'artifacts/holdout-eval/summary.json',
    ]
    for rel in excluded_rel_paths:
        target = run_dir / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        if rel == 'artifacts/holdout-eval/summary.json':
            target.write_text(json.dumps({'split': 'holdout'}), encoding='utf-8')
        else:
            target.write_text('SENSITIVE_EXCLUDED_CONTENT', encoding='utf-8')

    loaded = settings.load(REVIEW_AGENT)
    manifest = records.push_run(run_dir, loaded)
    _validate_manifest_schema(records.manifest_to_dict(manifest))

    pushed_dir = local_records_hub / 'existentialbirds/loop-runs-review/runs' / run_dir.name
    pushed_rel_files = {
        p.relative_to(pushed_dir).as_posix()
        for p in pushed_dir.rglob('*')
        if p.is_file()
    }
    manifest_rel_files = {
        entry.path.removeprefix(f'runs/{run_dir.name}/')
        for entry in manifest.files
    }

    for rel in excluded_rel_paths:
        assert rel not in pushed_rel_files, f'Excluded file was uploaded: {rel}'
        assert rel not in manifest_rel_files, f'Excluded file in manifest: {rel}'

    assert {
        'ledger.jsonl',
        'resumes.jsonl',
        'patches/1.patch',
        'patches/2.patch',
        'noise.json',
        'settings.toml',
        'strength/run-start.json',
        'snapshots/baseline/manifest.json',
        'snapshots/baseline/meta.json',
        'snapshots/baseline/artifacts/daydream.whl',
        'confirmations/uses.json',
        f'confirmations/{"1" * 40}/verdict.json',
        f'confirmations/{"1" * 40}/request.json',
    } <= manifest_rel_files


def test_proposer_launch_spec_holds_no_huggingface_token_and_token_never_logged(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    local_records_hub: Path,
) -> None:
    secret_hf = 'hf_super_secret_token_do_not_leak'
    secret_hf_2 = 'hf_other_secret_token_67890'
    monkeypatch.setenv('HOME', str(tmp_path / 'home'))
    hf_cache = tmp_path / 'home/.cache/huggingface'
    hf_cache.mkdir(parents=True)
    (hf_cache / 'token').write_text(secret_hf, encoding='utf-8')

    codex_dir = tmp_path / 'codex'
    codex_dir.mkdir()
    (codex_dir / 'auth.json').write_text('{}', encoding='utf-8')
    agy_dir = tmp_path / 'agy'
    agy_dir.mkdir()
    claude_dir = tmp_path / 'claude'
    claude_dir.mkdir()
    (claude_dir / '.credentials.json').write_text('{}', encoding='utf-8')

    monkeypatch.setenv('HF_TOKEN', secret_hf)
    monkeypatch.setenv('HUGGING_FACE_HUB_TOKEN', secret_hf_2)
    monkeypatch.setenv('HF_HUB_TOKEN', secret_hf)
    monkeypatch.setenv('HF_HOME', str(hf_cache))
    monkeypatch.setenv('REVIEWER_CODEX_AUTH_DIR', str(codex_dir))
    monkeypatch.setenv('AGY_LOGIN_DIR', str(agy_dir))
    monkeypatch.setenv('CLAUDE_LOGIN_DIR', str(claude_dir))
    monkeypatch.setenv('OPENROUTER_API_KEY', 'openrouter-test-key')
    monkeypatch.setattr(propose, 'image', lambda chosen: f'fake-img-{chosen.cli}')

    slots_to_test = [
        {'cli': 'codex', 'model': 'gpt-6.2-sol', 'effort': 'high'},
        {'cli': 'agy', 'model': 'gemini-4-neon', 'effort': 'high'},
        {'cli': 'claude', 'model': 'claude-sonnet-4-6', 'effort': 'default'},
        {'cli': 'pi', 'model': 'openrouter/deepseek-v4', 'effort': 'low'},
    ]
    scratch = tmp_path / 'scratch'
    (scratch / 'login').mkdir(parents=True)
    for slot in slots_to_test:
        cmd = propose.container(slot, scratch, f'loop-propose-{slot["cli"]}')
        joined = ' '.join(cmd)
        assert secret_hf not in joined
        assert secret_hf_2 not in joined
        assert 'HF_TOKEN' not in joined
        assert 'HUGGING_FACE_HUB_TOKEN' not in joined
        assert 'HF_HUB_TOKEN' not in joined
        assert 'HF_HOME' not in joined
        assert 'huggingface' not in joined.lower()

    # Also verify records CLI commands never log any HF token when pushing/listing/pulling.
    assert loop_cli.main(['records', 'push', '--agent', str(REVIEW_AGENT), str(FIXTURE_RUN)]) == 0
    assert loop_cli.main(['records', 'list', '--agent', str(REVIEW_AGENT)]) == 0
    captured = capsys.readouterr()
    assert secret_hf not in captured.out and secret_hf not in captured.err
    assert secret_hf_2 not in captured.out and secret_hf_2 not in captured.err


def test_prune_removes_local_records_only_after_matching_pushed_manifest(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    local_records_hub: Path,
) -> None:
    _block_sockets(monkeypatch)
    root = tmp_path / 'workspace'
    run_id = 'replay-fixture-1'
    run_dir = root / 'loop-runs' / run_id
    shutil.copytree(FIXTURE_RUN, run_dir)
    loaded = settings.load(REVIEW_AGENT)

    # 1. Before push: prune_records refuses and deletes nothing.
    with pytest.raises(records.RecordsNotPushedError):
        prune.prune_records(run_id, loaded, root=root)
    assert (run_dir / 'ledger.jsonl').is_file()
    assert (run_dir / 'patches/1.patch').is_file()

    monkeypatch.setattr(prune, 'ROOT', root)
    assert prune.main(['--run', run_id, '--records', '--agent', str(REVIEW_AGENT)]) == 2
    err_json = json.loads(capsys.readouterr().out)
    assert 'no pushed records_manifest.json' in err_json['error']
    assert (run_dir / 'ledger.jsonl').is_file()

    # 2. Push, then alter a local record file -> prune_records refuses on mismatch.
    records.push_run(run_dir, loaded, root=root)
    (run_dir / 'patches/3.patch').write_text('diff --git a/x b/x\n', encoding='utf-8')
    with pytest.raises(records.RecordsManifestMismatchError):
        prune.prune_records(run_id, loaded, root=root)
    assert (run_dir / 'ledger.jsonl').is_file()
    assert (run_dir / 'patches/3.patch').is_file()

    # 3. Push again so remote manifest matches local records -> dry-run keeps files, real prune removes them.
    records.push_run(run_dir, loaded, root=root)
    dry = prune.prune_records(run_id, loaded, dry_run=True, root=root)
    assert dry['dry_run'] is True
    assert dry['bytes_freed'] == 0
    assert dry['bytes'] > 0
    assert (run_dir / 'ledger.jsonl').is_file()

    assert prune.main(['--run', run_id, '--records', '--agent', str(REVIEW_AGENT)]) == 0
    removed = json.loads(capsys.readouterr().out)
    assert removed['bytes_freed'] == removed['bytes'] > 0
    assert not run_dir.exists()

    # Remote dataset still holds the full run and can be pulled & replayed!
    pulled_root = tmp_path / 'restored-runs'
    pulled_root.mkdir()
    assert loop_cli.main([
        'records', 'pull', '--agent', str(REVIEW_AGENT), '--runs-dir', str(pulled_root), run_id,
    ]) == 0
    capsys.readouterr()
    assert loop_cli.main([
        'replay', '--agent', str(REVIEW_AGENT), '--runs-dir', str(pulled_root), run_id,
    ]) == 0
    replay_out = json.loads(capsys.readouterr().out)
    assert replay_out['ok'] is True
