"""loop.prune on a made-up run: test_loop_iterate.py's iterations, with a stand-in for Docker."""
from datetime import datetime, timedelta, timezone
import hashlib
import json
import subprocess

import pytest

from loop import contract, evidence, ledger, prune, restore, settings
from test_loop_iterate import LIMITS, PIN, loop, worktree  # noqa: F401 (loop is a fixture)
from test_loop_rounds import workspace  # noqa: F401 (a fixture loop uses)


def image(case, job):
    return f'{case}__{job}__env-main'


class Calls(list):
    """The docker calls made, and the Compose projects another container still holds."""


@pytest.fixture
def docker(monkeypatch):
    """Docker with a few images: one an accepted iteration's, one the baseline's and one never the loop's."""
    calls, images = Calls(), {image('case-a', 'run-a-1-climb-round-1-attempt-1'): 1000,
                         image('case-b', 'run-a-1-climb-round-1-attempt-1'): 2000,
                         image('case-b', 'run-a-4-climb-round-1-attempt-1'): 3000,
                         image('case-a', 'run-a-2-climb-round-1-attempt-1'): 4000,
                         image('case-a', 'base-round-1-attempt-1'): 5000, 'node': 6000}

    held = set()
    calls.held = held

    def run(*arguments):
        calls.append(list(arguments))
        if arguments[:2] == ('image', 'ls'):
            out = ''.join(f'{name}\n' for name in images) + '<none>\n'
        elif arguments[:2] == ('image', 'inspect'):
            out = ''.join(f'{images[name]}\n' for name in arguments[4:])
        elif arguments[0] == 'compose':
            # A trial whose Harbor died leaves its containers holding the image; taking the project down frees it.
            project = arguments[arguments.index('--project-name') + 1]
            if project not in held:
                images.pop(f'{project}-main', None)
            out = ''
        else:
            assert arguments[:2] == ('image', 'rm')
            if arguments[2].removesuffix('-main') in held:
                return subprocess.CompletedProcess(['docker', *arguments], 1, '', 'image is in use by container c1')
            del images[arguments[2]]
            out = ''
        return subprocess.CompletedProcess(['docker', *arguments], 0, out, '')
    monkeypatch.setattr(prune, 'docker', run)
    return calls


def files(root):
    return {path.relative_to(root).as_posix() for path in root.rglob('*')
            if path.is_file() and '.git' not in path.relative_to(root).parts}


def under(names, folder):
    return {name for name in names if name.startswith(folder + '/')}


def test_a_rejected_or_invalid_iterations_files_go_and_everything_else_stays(loop, git, docker):  # noqa: F811
    first = loop.run(['base'])
    accepted = loop.run(['win'] * 4)
    invalid = loop.run(build_fails=True)
    fourth = loop.run(['base'])
    assert [ledger._body(entry)['verdict']['verdict'] for entry in (first, accepted, invalid, fourth)] == [
        'rejected', 'accepted-on-dev', 'invalid', 'rejected']
    # A worktree loop.iterate couldn't remove, and what the run must keep whatever happens.
    git(loop.clone, 'worktree', 'add', '-q', str(worktree(loop, 1)), 'loop/run-a/1')
    for path in ('confirmations/run-a-2/verdict.json', 'artifacts/loop/confirmations/2.json'):
        (loop.root / path).parent.mkdir(parents=True)
        (loop.root / path).write_text('{}')
    before = files(loop.root)
    one, four = (
        f'.cache/daydream-candidates/{ledger._body(entry)["candidate"]["commit"]}'
        for entry in (first, fourth)
    )
    parts = [under(before, folder) for folder in (
        'artifacts/loop/run-a-1-climb/catalog', 'artifacts/loop/run-a-4-climb/catalog', one, four,
        '.cache/loop/worktrees/run-a-1', 'artifacts/loop/run-a-1-climb/jobs/run-a-1-climb-round-1-attempt-1')]
    gone = set().union(*parts)
    assert all(parts) and under(before, 'artifacts/loop/run-a-4-climb/jobs/run-a-4-climb-round-1-attempt-1')
    images = [image('case-a', 'run-a-1-climb-round-1-attempt-1'), image('case-b', 'run-a-1-climb-round-1-attempt-1'),
              image('case-b', 'run-a-4-climb-round-1-attempt-1')]
    look = [['image', 'ls', '--format', '{{.Repository}}'], ['image', 'inspect', '--format', '{{.Size}}', *images]]

    # Iteration 1 has three later iterations, so with keep_rejected_jobs 3 its jobs go too.
    loaded = settings.load(**LIMITS)
    listed = prune.prune('run-a', loaded, dry_run=True, root=loop.root)
    assert files(loop.root) == before and docker == look
    assert listed['bytes_freed'] == 0 and listed['bytes'] == sum(item['bytes'] for item in listed['items']) > 6000
    assert [(item['iteration'], item['kind']) for item in listed['items']] == [
        (1, 'image'), (1, 'image'), (4, 'image'), (1, 'catalog'), (1, 'candidate build'), (1, 'worktree'),
        (1, 'job'), (4, 'catalog'), (4, 'candidate build')]
    assert [item['bytes'] for item in listed['items'][:3]] == [1000, 2000, 3000]
    assert listed['items'][3]['bytes'] == sum((loop.root / name).stat().st_size for name in
                                              under(before, 'artifacts/loop/run-a-1-climb/catalog'))

    docker.clear()
    removed = prune.prune('run-a', loaded, root=loop.root)
    assert removed['items'] == listed['items'] and removed['bytes_freed'] == listed['bytes']
    down = ['down', '--rmi', 'local', '--volumes', '--remove-orphans']
    assert docker == look + [call for name in images for call in (
        ['compose', '--project-name', name.removesuffix('-main'), *down], look[0])]
    assert files(loop.root) == before - gone
    # The branch stays in the clone, and the summaries stay beside the catalogs that went.
    assert git(loop.clone, 'rev-parse', 'loop/run-a/1') == ledger._body(first)['candidate']['commit']
    assert (loop.root / 'artifacts/loop/run-a-1-climb/summary.json').is_file()
    assert {'loop-runs/run-a/ledger.jsonl', 'loop-runs/run-a/patches/1.patch', 'loop-runs/run-a/patches/4.patch',
            'artifacts/loop/base/catalog/catalog.json', 'artifacts/loop/base-check/catalog/catalog.json',
            'artifacts/loop/run-a-2-check/catalog/catalog.json', 'confirmations/run-a-2/verdict.json',
            f'.cache/daydream-candidates/{ledger._body(accepted)["candidate"]["commit"]}/build.json'} <= files(loop.root)
    assert (loop.root / '.cache/loop/evidence/base').is_dir() and worktree(loop, 2).is_dir()

    # With none to keep, iteration 4's jobs go; its images went already.
    docker.clear()
    jobs = prune.prune('run-a', settings.load(**LIMITS, keep_rejected_jobs=0), root=loop.root)
    assert [(item['iteration'], item['kind'], item['path']) for item in jobs['items']] == [
        (4, 'job', 'artifacts/loop/run-a-4-climb/jobs/run-a-4-climb-round-1-attempt-1')]
    assert docker == look[:1] and jobs['bytes_freed'] == jobs['bytes'] > 0
    assert files(loop.root) == before - gone - under(before, 'artifacts/loop/run-a-4-climb/jobs/run-a-4-climb-round-1-attempt-1')
    again = prune.prune('run-a', settings.load(**LIMITS, keep_rejected_jobs=0), root=loop.root)
    assert again['items'] == [] and again['bytes_freed'] == 0


def test_an_image_docker_wont_remove_is_reported_and_the_rest_still_goes(loop, docker, monkeypatch, capsys):  # noqa: F811
    loop.run(['base'])
    # A container of another project still holds case-a's image, so neither taking its project down nor
    # removing the image frees it.
    docker.held.add(image('case-a', 'run-a-1-climb-round-1-attempt-1').removesuffix('-main'))
    monkeypatch.setattr(prune, 'ROOT', loop.root)
    assert prune.main(['--run', 'run-a']) == 1
    result = json.loads(capsys.readouterr().out)
    failed = [item for item in result['items'] if 'error' in item]
    assert [item['image'] for item in failed] == [image('case-a', 'run-a-1-climb-round-1-attempt-1')]
    assert failed[0]['error'] == 'docker image rm failed: image is in use by container c1'
    assert result['bytes_freed'] == result['bytes'] - 1000
    assert not (loop.root / 'artifacts/loop/run-a-1-climb/catalog').exists()


@pytest.mark.parametrize('marker', ['.cache/loop/logs/run-a-2', '.cache/loop/worktrees/run-a-2',
                                    'artifacts/loop/run-a-2-climb'])
def test_it_refuses_while_an_iteration_is_in_progress_unless_the_loop_calls_between_iterations(
        loop, docker, marker, monkeypatch, capsys):  # noqa: F811
    loop.run(['base'])
    (loop.root / marker).mkdir(parents=True)
    # Another run's iteration and the run's own finished ones don't count.
    (loop.root / '.cache/loop/logs/run-a-1').mkdir(parents=True, exist_ok=True)
    (loop.root / '.cache/loop/logs/run-b-7').mkdir()
    monkeypatch.setattr(prune, 'ROOT', loop.root)
    assert prune.main(['--run', 'run-a', '--dry-run']) == 2
    assert json.loads(capsys.readouterr().out)['error'].startswith('Iteration 2 of run-a has started')
    assert not docker and (loop.root / 'artifacts/loop/run-a-1-climb/catalog').is_dir()
    result = prune.prune('run-a', settings.load(**LIMITS), between_iterations=True, root=loop.root)
    assert result['bytes_freed'] > 0 and not (loop.root / 'artifacts/loop/run-a-1-climb/catalog').exists()
    assert [entry['kind'] for entry in ledger.read(loop.root / 'loop-runs/run-a')] == ['run-start', 'iteration']


def test_docker_failing_to_list_images_leaves_one_error_and_the_rest_still_goes(loop, docker, monkeypatch):  # noqa: F811
    loop.run(['base'])
    def broken(*arguments):
        return subprocess.CompletedProcess(['docker', *arguments], 1, '', 'Cannot connect to the Docker daemon')
    monkeypatch.setattr(prune, 'docker', broken)
    result = prune.prune('run-a', settings.load(**LIMITS), root=loop.root)
    assert [item['error'] for item in result['items'] if 'error' in item] == [
        'docker image ls failed: Cannot connect to the Docker daemon']
    assert not (loop.root / 'artifacts/loop/run-a-1-climb/catalog').exists()


def test_prune_works_on_its_root_from_any_working_directory(loop, docker, tmp_path, monkeypatch):  # noqa: F811
    loop.run(['base'])
    elsewhere = tmp_path / 'elsewhere'
    (elsewhere / 'artifacts/loop/run-a-1-climb/catalog').mkdir(parents=True)
    monkeypatch.chdir(elsewhere)
    prune.prune('run-a', settings.load(**LIMITS), root=loop.root)
    # The run's catalog under its root went; the like-named one under the working directory stayed.
    assert not (loop.root / 'artifacts/loop/run-a-1-climb/catalog').exists()
    assert (elsewhere / 'artifacts/loop/run-a-1-climb/catalog').is_dir()


def confirmation(root, folder, job='round-1-attempt-1'):
    """A loop.confirm side's folder under confirmations/: its summary, catalog and own jobs folder."""
    (root / folder / 'catalog/task').mkdir(parents=True)
    (root / folder / 'catalog/task/task.toml').write_text('x')
    (root / folder / f'jobs/{job}/case-a__abc').mkdir(parents=True)
    (root / folder / f'jobs/{job}/result.json').write_text('{}')
    (root / folder / 'summary.json').write_text(json.dumps(dict(jobs=[dict(round=1, job=job, state='finished')])))


def test_expired_takes_the_bulk_no_run_can_use_again_and_keeps_every_record(loop, docker):  # noqa: F811
    first = loop.run(['base'])
    assert ledger._body(first)['verdict']['verdict'] == 'rejected'
    root, later = loop.root, datetime.now(timezone.utc) + timedelta(days=30)
    # The baseline's evidence pack, read-only as loop.evidence leaves it, and one whose baseline is gone.
    for name in ('base', 'gone'):
        (root / f'.cache/loop/evidence/{name}').mkdir(parents=True, exist_ok=True)
        (root / f'.cache/loop/evidence/{name}/index.json').write_text('{}')
        evidence._set_mode(root / f'.cache/loop/evidence/{name}', 0o444, 0o555)
    held = {'confirmations/uses.json', f'confirmations/{"c" * 40}/verdict.json',
            f'confirmations/{"c" * 40}/result.json', f'confirmations/{"c" * 40}/request.json'}
    for path in held:
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text('{}')
    confirmation(root, f'confirmations/{"c" * 40}/reviewbench')
    confirmation(root, f'confirmations/baselines/{PIN}/reviewbench')
    # A confirmation still waiting for its verdict.
    confirmation(root, f'confirmations/{"d" * 40}/reviewbench')
    loaded = settings.load(**LIMITS)

    # Nothing is old enough yet.
    assert prune.expired(loaded, root=root)['items'] == []

    # The run hasn't stopped, so its folders, its baseline's and its baseline commit's held-out rounds stay.
    listed = prune.expired(loaded, root=root, at=later, dry_run=True)
    assert {(item['name'], item['kind']) for item in listed['items']} == {
        (f'confirmations/{"c" * 40}/reviewbench', 'catalog'), (f'confirmations/{"c" * 40}/reviewbench', 'job'),
        ('.cache/loop/evidence/gone', 'evidence')}
    assert listed['bytes_freed'] == 0 and (root / '.cache/loop/evidence/gone').is_dir()

    ledger.append(root / 'loop-runs/run-a', 'stop', dict(reason='plateau'))
    # Stopped, but being resumed: still in use.
    assert {item['name'] for item in prune.expired(loaded, root=root, at=later, dry_run=True, resuming='run-a')[
        'items']} == {item['name'] for item in listed['items']}
    before = files(root)
    removed = prune.expired(loaded, root=root, at=later)
    images = {image('case-a', 'run-a-1-climb-round-1-attempt-1'), image('case-b', 'run-a-1-climb-round-1-attempt-1'),
              image('case-a', 'base-round-1-attempt-1')}
    assert {item['image'] for item in removed['items'] if item['kind'] == 'image'} == images
    assert all('error' not in item for item in removed['items']) and removed['bytes_freed'] == removed['bytes'] > 0
    left = files(root)
    for gone in ('artifacts/loop/base/catalog', 'artifacts/loop/run-a-1-climb/catalog',
                 'artifacts/loop/base/jobs', 'artifacts/loop/run-a-1-climb/jobs',
                 '.cache/loop/evidence', f'confirmations/{"c" * 40}/reviewbench/catalog',
                 f'confirmations/{"c" * 40}/reviewbench/jobs', f'confirmations/baselines/{PIN}/reviewbench/jobs'):
        assert under(before, gone) and not under(left, gone), gone
    # Every record stays, and the confirmation with no verdict keeps everything.
    assert {'loop-runs/run-a/ledger.jsonl', 'loop-runs/run-a/patches/1.patch', 'artifacts/loop/base/summary.json',
            'artifacts/loop/run-a-1-climb/summary.json', f'confirmations/{"c" * 40}/reviewbench/summary.json',
            f'confirmations/baselines/{PIN}/reviewbench/summary.json', *held,
            *under(before, f'confirmations/{"d" * 40}')} <= left
    assert prune.expired(loaded, root=root, at=later)['items'] == []


def test_expired_from_the_command_line(loop, docker, monkeypatch, capsys):  # noqa: F811
    loop.run(['base'])
    monkeypatch.setattr(prune, 'ROOT', loop.root)
    assert prune.main(['--expired', '--dry-run']) == 0
    assert json.loads(capsys.readouterr().out) == dict(dry_run=True, items=[], bytes=0, bytes_freed=0)
    with pytest.raises(SystemExit):
        prune.main(['--expired', '--run', 'run-a'])


def test_referenced_snapshot_survives_every_prune_mode(loop, docker, pinned_wheel):  # noqa: F811
    """Snapshots referenced by any ledger entry survive both --run and --expired pruning."""
    del pinned_wheel
    root = loop.root
    loaded = settings.load(**LIMITS, keep_rejected_jobs=0)
    run_dir = root / 'loop-runs/run-a'

    # Store a baseline snapshot and record a second run whose run-start references it.
    rejected = ledger._body(loop.run(['base']))
    accepted = ledger._body(loop.run(['win'] * 4))
    assert rejected['verdict']['verdict'] == 'rejected'
    assert accepted['verdict']['verdict'] == 'accepted-on-dev'

    # Also test a run-start with baseline_snapshot_sha256 and a referenced snapshot under .cache/daydream-candidates.
    ref_dir = root / '.cache/daydream-candidates' / rejected['candidate']['commit']
    assert ref_dir.is_dir()
    wheel_bytes = b'baseline-wheel-bytes'
    wheel_file = root / 'base-wheel.whl'
    wheel_file.write_bytes(wheel_bytes)
    base_manifest, _ = restore.store_baseline_snapshot(
        run_dir,
        loaded,
        contract.BuildResult(
            build_id='pinned',
            commit=PIN,
            harness_layout='external_repo',
            artifacts=(
                contract.ArtifactEntry(
                    path=str(wheel_file),
                    sha256=hashlib.sha256(wheel_bytes).hexdigest(),
                    size_bytes=len(wheel_bytes),
                    kind='wheel',
                ),
            ),
        ),
        root=root,
    )
    snap_run = root / 'loop-runs/run-snap'
    ledger.append(
        snap_run,
        'run-start',
        {
            'settings': loaded.effective(),
            'comparable_slots': loaded.comparable_slots(),
            'suite_commit': 'a' * 40,
            'baseline': {'commit': PIN, 'build_id': 'pinned'},
            'baseline_commit': PIN,
            'baseline_snapshot_sha256': base_manifest.manifest_sha256,
            'baseline_summary_sha256': '0' * 64,
        },
        agent='review',
    )
    # A snapshot manifest stored in a run-snap directory referenced by an iteration entry.
    snap_iter_manifest, _ = restore.store_candidate_snapshot(
        snap_run,
        loaded,
        1,
        contract.BuildResult(
            build_id='cand-snap',
            commit='f' * 40,
            harness_layout='external_repo',
            artifacts=(
                contract.ArtifactEntry(
                    path=str(wheel_file),
                    sha256=hashlib.sha256(wheel_bytes).hexdigest(),
                    size_bytes=len(wheel_bytes),
                    kind='wheel',
                ),
            ),
        ),
        role='winner',
        keep_artifacts=True,
        root=root,
    )
    ledger.append(
        snap_run,
        'iteration',
        {
            'iteration': 1,
            'verdict': {'verdict': 'rejected', 'reasons': ['keep referenced snapshot']},
            'candidate': {'commit': 'f' * 40, 'patch_id': 'e' * 40, 'snapshot_sha256': snap_iter_manifest.manifest_sha256},
            'snapshot': restore.ledger_snapshot_summary(snap_iter_manifest, stored=True),
        },
        patch='diff\n',
        agent='review',
    )

    # Prune mode 1: --run (even with keep_rejected_jobs=0).
    prune.prune('run-a', loaded, root=root)
    prune.prune('run-snap', loaded, root=root)

    # Prune mode 2: --expired (even after stop and past baseline_max_age_days).
    ledger.append(run_dir, 'stop', {'reason': 'plateau'}, agent='review')
    ledger.append(snap_run, 'stop', {'reason': 'plateau'}, agent='review')
    later = datetime.now(timezone.utc) + timedelta(days=30)
    prune.expired(loaded, root=root, at=later)

    # Every referenced snapshot manifest and stored artifact must still exist and verify cleanly.
    assert (run_dir / 'snapshots/iter-1/manifest.json').is_file()
    assert (run_dir / 'snapshots/iter-2/manifest.json').is_file()
    assert (run_dir / 'snapshots/iter-2/artifacts').is_dir()
    loaded_iter2, _, _ = restore.load_and_verify_snapshot(run_dir, 2, expected_agent='review')
    assert loaded_iter2.manifest_sha256 == accepted['snapshot']['manifest_sha256']

    loaded_base, _, _ = restore.load_and_verify_snapshot(
        run_dir,
        'baseline',
        expected_agent='review',
        expected_manifest_sha256=base_manifest.manifest_sha256,
    )
    assert loaded_base.manifest_sha256 == base_manifest.manifest_sha256

    loaded_snap_iter, _, _ = restore.load_and_verify_snapshot(
        snap_run,
        1,
        expected_agent='review',
        expected_manifest_sha256=snap_iter_manifest.manifest_sha256,
    )
    assert loaded_snap_iter.manifest_sha256 == snap_iter_manifest.manifest_sha256
