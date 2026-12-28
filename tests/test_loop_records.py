"""Run records pushed to, pulled from and pruned against a private dataset, held in a local folder here."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import shutil
from types import SimpleNamespace
from typing import Any

from huggingface_hub.errors import RepositoryNotFoundError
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
from test_loop_replay import BASE, add_iteration, start_run, toy_agent, write_rounds

ROOT = Path(__file__).resolve().parents[1]
FIXTURE_RUN = ROOT / 'tests/fixtures/loop-replay/replay-fixture-1'
REVIEW_AGENT = ROOT / 'adapters/review/agent.toml'


def _files(folder: Path) -> dict[str, bytes]:
    return {path.relative_to(folder).as_posix(): path.read_bytes() for path in folder.rglob('*') if path.is_file()}


def _validate_manifest_schema(manifest_dict: dict[str, Any]) -> None:
    schema = contract.load_schema('records_manifest')
    Draft202012Validator.check_schema(schema)
    Draft202012Validator(schema, format_checker=FormatChecker()).validate(manifest_dict)


def test_every_ledger_entry_is_pushed_and_a_pull_gives_the_run_back(
    tmp_path: Path,
    git: Any,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    local_records_hub: Path,
) -> None:
    toml_path, suite_root, _ = _setup_fake_run_env(
        tmp_path,
        git,
        monkeypatch,
        name='toy-sync',
        extra_budgets={'run_max_iterations': 3, 'plateau_iterations': 3},
    )
    # The manifest schema takes only this organisation's datasets.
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

    dataset = 'existentialbirds/loop-runs-toy-sync'
    hub = records.LocalRecordsHub(local_records_hub)
    assert hub.dataset_visibility(dataset) is True
    manifest = hub.fetch_manifest(dataset, 'sync-run-1')
    _validate_manifest_schema(manifest)

    local = _files(loop_paths.agent_paths(suite_root, 'toy-sync').run_dir('sync-run-1'))
    pull = ['records', 'pull', '--agent', str(toml_path), '--runs-dir', str(tmp_path / 'pulled'), 'sync-run-1']
    assert loop_cli.main(pull) == 0, capsys.readouterr().err
    pulled = _files(tmp_path / 'pulled/sync-run-1')
    kept = {'ledger.jsonl', 'patches/1.patch', 'patches/2.patch', 'snapshots/baseline/manifest.json',
            'snapshots/iter-2/manifest.json'}
    assert kept <= set(pulled) and {'noise.json', 'settings.toml'} <= set(pulled)
    assert any(name.startswith('snapshots/iter-2/artifacts/') for name in pulled)
    # Everything the run kept, but the pull request's text, which is in the pull request.
    assert set(local) - set(pulled) == {'land/2.md'}
    assert {name: pulled[name] for name in set(local) & set(pulled)} == {
        name: local[name] for name in set(local) & set(pulled)}

    # A file that is not the one its manifest lists is refused, and nothing is written.
    pushed_patch = local_records_hub / dataset / 'runs/sync-run-1/patches/1.patch'
    pushed_patch.write_bytes(pushed_patch.read_bytes()[:-1] + b'X')
    capsys.readouterr()
    pull[pull.index(str(tmp_path / 'pulled'))] = str(tmp_path / 'tampered')
    assert loop_cli.main(pull) != 0
    assert 'Pulled record patches/1.patch SHA-256' in capsys.readouterr().err
    assert not (tmp_path / 'tampered').exists()


def test_a_pushed_run_replays_from_its_pulled_folder_alone(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # The loop keeps rounds outside the run folder; a push gathers them into it.
    toy = toy_agent(tmp_path, monkeypatch)
    source = tmp_path / 'source'
    paths = loop_paths.agent_paths(source, toy.loaded.name)
    run_dir = paths.run_dir('toy-run')
    baseline = write_rounds(toy, paths.artifacts_dir / 'toy-run-baseline', BASE, 'climb', [(.5, 1.0)] * 2)
    candidate = write_rounds(toy, paths.artifacts_dir / 'toy-run-1-climb', '1' * 40, 'climb', [(.4, 1.0)])
    start_run(toy, run_dir, baseline, toy.noise)
    add_iteration(toy, run_dir, 1, 'rejected', climb=(baseline, candidate))
    agent = ['--agent', str(toy.toml)]
    assert loop_cli.main(['records', 'push', *agent, '--root', str(source), 'toy-run']) == 0
    capsys.readouterr()
    assert loop_cli.main(['records', 'list', *agent]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert listed['private'] is True and [run['run_id'] for run in listed['runs']] == ['toy-run']

    shutil.rmtree(source)
    pulled = tmp_path / 'pulled/toy-run'
    assert loop_cli.main(['records', 'pull', *agent, '--output', str(pulled), 'toy-run']) == 0
    capsys.readouterr()
    code = loop_cli.main(['replay', *agent, '--adapter', toy.spec, str(pulled)])
    out, err = capsys.readouterr()
    assert code == 0, err
    assert [iteration['verdict'] for iteration in json.loads(out)['iterations']] == ['rejected']


def test_a_failed_push_is_made_up_by_the_next_and_three_in_a_row_stop_the_run(
    tmp_path: Path,
    git: Any,
    monkeypatch: pytest.MonkeyPatch,
    local_records_hub: Path,
) -> None:
    toml_path, suite_root, _ = _setup_fake_run_env(
        tmp_path,
        git,
        monkeypatch,
        name='retry-agent',
        extra_budgets={'run_max_iterations': 4, 'plateau_iterations': 5},
    )

    # Two failures, then a push that works: the run goes on, and the dataset ends with the whole ledger.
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
    run_dir = loop_paths.agent_paths(suite_root, 'retry-agent').run_dir('run-retry')
    assert ledger._body(ledger.read(run_dir)[-1])['reason'] == 'budget'
    pushed = local_records_hub / 'fake/retry-agent/runs/run-retry/ledger.jsonl'
    assert pushed.read_bytes() == (run_dir / 'ledger.jsonl').read_bytes()

    # Three failures in a row stop the run, which keeps its local records.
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


def test_records_go_only_to_a_private_dataset(
    capsys: pytest.CaptureFixture[str],
    local_records_hub: Path,
) -> None:
    hub = records.LocalRecordsHub(local_records_hub)
    hub.set_visibility('existentialbirds/loop-runs-review', private=False)

    code = loop_cli.main(['records', 'push', '--agent', str(REVIEW_AGENT), str(FIXTURE_RUN)])
    err = capsys.readouterr().err
    assert code == 1
    assert "non-private Hugging Face dataset 'existentialbirds/loop-runs-review'" in err
    assert not (local_records_hub / 'existentialbirds/loop-runs-review/runs').exists()

    # The Hugging Face client, over a stand-in API.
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
            self.existing_private = kwargs['private']

        def upload_folder(self, **kwargs: Any) -> None:
            calls.append(('upload_folder', kwargs))

    hf_public = records.HuggingFaceRecordsHub(api=FakeHfApi(existing_private=False))
    with pytest.raises(records.PublicDatasetError, match='non-private'):
        records.push_run(FIXTURE_RUN, settings.load(REVIEW_AGENT), hub=hf_public)
    assert [kind for kind, _ in calls] == ['dataset_info']

    hf_missing = records.HuggingFaceRecordsHub(api=FakeHfApi(existing_private=None))
    calls.clear()
    records.push_run(FIXTURE_RUN, settings.load(REVIEW_AGENT), hub=hf_missing)
    made = dict(calls)
    repo_id, options = made['create_repo']
    assert (repo_id, options['repo_type'], options['private']) == ('existentialbirds/loop-runs-review', 'dataset', True)
    upload = made['upload_folder']
    assert (upload['repo_id'], upload['repo_type'], upload['path_in_repo']) == (
        'existentialbirds/loop-runs-review', 'dataset', 'runs/replay-fixture-1')


def test_only_allowed_record_files_are_pushed(
    tmp_path: Path,
    local_records_hub: Path,
) -> None:
    run_dir = tmp_path / 'run-excluded-check'
    shutil.copytree(FIXTURE_RUN, run_dir)

    # Every kind of file a run may push.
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

    # The agent's own file, which happens to have a round summary's name.
    (run_dir / 'snapshots/baseline/artifacts/agent').mkdir(parents=True)
    (run_dir / 'snapshots/baseline/artifacts/agent/summary.json').write_bytes(b'not JSON \xff')
    allowed = set(_files(run_dir))

    # Held-out content under names that are otherwise allowed.
    other = '2' * 40
    for rel, content in {
        'artifacts/iter-9-climb/summary.json': {'split': 'holdout'},
        'artifacts/iter-8-climb/summary.json': {'catalog_identity': {'split': 'test'}},
        'artifacts/iter-9-climb/trials/round-1/case-1.json': {'stage': 'holdout'},
        'snapshots/baseline/artifacts/summary.json': {'catalog_identity': {'split': 'test'}},
        'strength/summary.json': {'catalog_identity': {'split': 'test'}},
        'snapshots/baseline/artifacts/trials.jsonl': {'stage': 'holdout'},
        'snapshots/baseline/artifacts/trials/round-1/case-1.json': {'stage': 'holdout'},
        f'confirmations/{other}/verdict.json': {'verdict': 'confirmed', 'grounded_f1': 0.5},
        f'confirmations/{other}/request.json': {'baseline': 'pinned', 'candidate': other, 'cases': ['case-t']},
    }.items():
        (run_dir / rel).parent.mkdir(parents=True, exist_ok=True)
        (run_dir / rel).write_text(json.dumps(content))
    (run_dir / 'artifacts/iter-9-climb/trials.jsonl').write_text('{"stage": "climb"}\n{"stage": "holdout"}\n')
    # And names that are never pushed, whatever they hold.
    for rel in (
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
    ):
        (run_dir / rel).parent.mkdir(parents=True, exist_ok=True)
        (run_dir / rel).write_text('{}')

    manifest = records.push_run(run_dir, settings.load(REVIEW_AGENT))
    pushed = _files(local_records_hub / 'existentialbirds/loop-runs-review/runs' / run_dir.name)
    assert set(pushed) == allowed | {'records_manifest.json'}
    assert {entry.path for entry in manifest.files} == {f'runs/{run_dir.name}/{name}' for name in allowed}


@pytest.mark.parametrize('slot, login', [
    ({'cli': 'codex', 'model': 'gpt-6.2-sol', 'effort': 'high'}, 'auth.json:/codex/auth.json:rw'),
    ({'cli': 'agy', 'model': 'gemini-4-neon', 'effort': 'high'}, 'agy:/tmp/.gemini:rw'),
    ({'cli': 'claude', 'model': 'claude-sonnet-4-6', 'effort': 'default'}, 'claude:/claude:rw'),
    ({'cli': 'pi', 'model': 'openrouter/deepseek-v4', 'effort': 'low'}, 'OPENROUTER_API_KEY'),
])
def test_no_proposer_container_is_given_the_hugging_face_login(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, slot: dict[str, str], login: str
) -> None:
    cache = tmp_path / 'home/.cache/huggingface'
    for folder in (cache, tmp_path / 'codex', tmp_path / 'agy', tmp_path / 'claude', tmp_path / 'scratch/login'):
        folder.mkdir(parents=True)
    (cache / 'token').write_text('hf_secret')
    (tmp_path / 'codex/auth.json').write_text('{}')
    (tmp_path / 'claude/.credentials.json').write_text('{}')
    for name in ('HF_TOKEN', 'HUGGING_FACE_HUB_TOKEN', 'HF_HUB_TOKEN'):
        monkeypatch.setenv(name, 'hf_secret')
    monkeypatch.setenv('HOME', str(tmp_path / 'home'))
    monkeypatch.setenv('HF_HOME', str(cache))
    monkeypatch.setenv('REVIEWER_CODEX_AUTH_DIR', str(tmp_path / 'codex'))
    monkeypatch.setenv('AGY_LOGIN_DIR', str(tmp_path / 'agy'))
    monkeypatch.setenv('CLAUDE_LOGIN_DIR', str(tmp_path / 'claude'))
    monkeypatch.setenv('OPENROUTER_API_KEY', 'openrouter-test-key')
    monkeypatch.setattr(propose, 'image', lambda chosen: f'image-{chosen.cli}')
    command = ' '.join(propose.container(slot, tmp_path / 'scratch', 'proposer'))
    assert login in command
    for secret in ('hf_secret', 'HF_', 'HUGGING_FACE', str(tmp_path / 'home')):
        assert secret not in command


def test_prune_removes_local_records_only_after_matching_pushed_manifest(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    local_records_hub: Path,
) -> None:
    root = tmp_path / 'workspace'
    run_id = 'replay-fixture-1'
    run_dir = root / 'loop-runs' / run_id
    shutil.copytree(FIXTURE_RUN, run_dir)
    loaded = settings.load(REVIEW_AGENT)

    before = _files(run_dir)
    monkeypatch.setattr(prune, 'ROOT', root)
    command = ['--run', run_id, '--records', '--agent', str(REVIEW_AGENT)]

    # Never pushed.
    assert prune.main(command) == 2
    assert 'no pushed records_manifest.json' in json.loads(capsys.readouterr().out)['error']
    # Pushed, then given a patch the dataset lacks.
    records.push_run(run_dir, loaded, root=root)
    (run_dir / 'patches/3.patch').write_text('diff --git a/x b/x\n')
    with pytest.raises(records.RecordsManifestMismatchError, match=r"unpushed=\['runs/replay-fixture-1/patches/3.patch'\]"):
        prune.prune_records(run_id, loaded, root=root)
    # Or changed since.
    (run_dir / 'patches/3.patch').unlink()
    (run_dir / 'patches/1.patch').write_text('diff --git a/x b/x\n')
    with pytest.raises(records.RecordsManifestMismatchError, match=r"modified=\['runs/replay-fixture-1/patches/1.patch'\]"):
        prune.prune_records(run_id, loaded, root=root)
    (run_dir / 'patches/1.patch').write_bytes(before['patches/1.patch'])

    dry = prune.prune_records(run_id, loaded, dry_run=True, root=root)
    assert dry['bytes_freed'] == 0 < dry['bytes'] and _files(run_dir) == before

    assert prune.main(command) == 0
    removed = json.loads(capsys.readouterr().out)
    assert removed['bytes_freed'] == dry['bytes'] and not run_dir.exists()
    # Everything removed can be had back.
    records.pull_run(run_id, loaded, output_dir=run_dir)
    pulled = _files(run_dir)
    assert {name: pulled.get(name) for name in before} == before
