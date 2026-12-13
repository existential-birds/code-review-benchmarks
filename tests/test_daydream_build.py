"""The one Daydream pin and candidate builds: building them, and refusing any other wheel."""
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from benchmarks.daydream import build


def test_converters_get_only_the_wheels_their_build_names(pinned_wheel, candidate_build):
    _, wheels, lock = build.built_wheels()
    assert wheels[0] == pinned_wheel and wheels[1].name == build.BUILD['atif_wheel_name']
    assert lock.name == build.LOCK_NAME
    lines, assets, identity = build.reviewer_image()
    assert identity['reviewer_runtime_lock_sha256'] == hashlib.sha256(lock.read_bytes()).hexdigest()
    assert all(assets[wheel.name] == wheel.read_bytes() and f'/opt/{wheel.name}' in lines for wheel in wheels)
    assert 'candidate' not in identity

    named = json.loads(candidate_build.read_text())
    candidates = [candidate_build.parent / named[name] for name, _ in build.WHEELS.values()]
    lines, assets, identity = build.reviewer_image(candidate_build)
    assert identity['candidate'] is True and identity['source_commit'] == 'c' * 40
    assert all(assets[wheel.name] == wheel.read_bytes() and f'/opt/{wheel.name}' in lines for wheel in candidates)
    assert not {wheel.name for wheel in wheels} & set(assets)
    assert assets['reviewer-runtime.lock'] == (candidate_build.parent / build.LOCK_NAME).read_bytes()
    # Either wheel differing from the build that names it is refused.
    for wheel in candidates:
        original = wheel.read_bytes()
        wheel.write_bytes(original + b'changed wheel bytes')
        with pytest.raises(ValueError, match=f'{wheel.name} SHA-256 differs from {candidate_build}'):
            build.reviewer_image(candidate_build)
        wheel.write_bytes(original)

    pinned_wheel.write_bytes(pinned_wheel.read_bytes() + b'changed wheel bytes')
    with pytest.raises(ValueError, match='SHA-256 differs from benchmarks/daydream/build.json'):
        build.built_wheels()
    pinned_wheel.unlink()
    with pytest.raises(FileNotFoundError, match='Build Daydream first'):
        build.reviewer_image()


def fake_tools(monkeypatch, wheels):
    """Git and uv as a Daydream clone would answer them, building ``wheels`` (package to file name and
    bytes); returns the commands run."""
    commands = []
    def run(command, cwd=None, text=False, **_):
        commands.append(command)
        if command[:2] == ['uv', 'build']:
            output = Path(command[command.index('--out-dir') + 1])
            output.mkdir(exist_ok=True)
            name, built = wheels[command[command.index('--package') + 1]]
            (output / name).write_bytes(built)
        if 'rev-parse' in command:
            return SimpleNamespace(stdout='d' * 40 + '\n')
        return SimpleNamespace(stdout='locked==1.0\n' if text else b'locked==1.0\n')
    monkeypatch.setattr(build, 'subprocess', SimpleNamespace(run=run))
    return commands


@pytest.mark.parametrize('pinned', [True, False])
def test_build_replaces_the_cache_only_with_the_pinned_wheel(tmp_path, monkeypatch, pinned):
    """The hash check is the suite's own."""
    built = {package: (build.BUILD[name], f'{package} bytes from the pinned commit'.encode())
             for package, (name, _) in build.WHEELS.items()}
    for package, (_, digest) in build.WHEELS.items():
        monkeypatch.setitem(build.BUILD, digest, hashlib.sha256(built[package][1]).hexdigest())
    if not pinned:
        built['daydream-atif'] = (built['daydream-atif'][0], b'other bytes')
    commands = fake_tools(monkeypatch, built)
    cache = tmp_path / '.cache/daydream'
    cache.mkdir(parents=True)
    (cache / 'previous.whl').write_text('earlier build')
    if pinned:
        assert build.build(tmp_path / 'daydream', cache) == cache / build.BUILD['wheel_name']
        assert sorted(path.name for path in cache.iterdir()) == sorted(
            [build.BUILD['wheel_name'], build.BUILD['atif_wheel_name'], build.LOCK_NAME])
        assert (cache / build.LOCK_NAME).read_bytes() == b'locked==1.0\n'
    else:
        with pytest.raises(ValueError, match=f"built {build.BUILD['atif_wheel_name']} differs"):
            build.build(tmp_path / 'daydream', cache)
        assert [path.name for path in cache.iterdir()] == ['previous.whl']
    assert commands[0][:3] == ['git', '-C', str(tmp_path / 'daydream')]
    assert commands[0][3:] == ['archive', build.BUILD['source_commit']]


def test_candidate_builds_any_commit_beside_its_own_identity_and_leaves_the_pin(tmp_path, monkeypatch):
    cache = tmp_path / '.cache/daydream'
    cache.mkdir(parents=True)
    (cache / 'pinned.whl').write_text('the pinned build')
    monkeypatch.setattr(build, 'CACHE', cache)
    root, commit = tmp_path / '.cache/daydream-candidates', 'd' * 40
    names = {'daydream': 'daydream-0.35.0.dev1-py3-none-any.whl',
             'daydream-atif': 'daydream_atif-0.35.0.dev1-py3-none-any.whl'}
    for built in (b'first candidate bytes', b'rebuilt candidate bytes'):
        commands = fake_tools(monkeypatch, {package: (name, package.encode() + built) for package, name in names.items()})
        assert build.build_candidate(tmp_path / 'daydream', 'my-branch', root) == root / commit / 'build.json'
    # The branch is resolved once, so the build names a commit that can't move.
    assert commands[0][-1] == 'my-branch^{commit}'
    assert ['git', '-C', str(tmp_path / 'daydream'), 'archive', commit] in commands
    assert json.loads((root / commit / 'build.json').read_text()) == {
        'source_commit': commit, 'version': '0.35.0.dev1', 'wheel_name': names['daydream'],
        'wheel_sha256': hashlib.sha256(b'daydreamrebuilt candidate bytes').hexdigest(),
        'atif_wheel_name': names['daydream-atif'],
        'atif_wheel_sha256': hashlib.sha256(b'daydream-atifrebuilt candidate bytes').hexdigest(),
        'codex_cli': build.BUILD['codex_cli'], 'pi_cli': build.BUILD['pi_cli'], 'candidate': True}
    assert sorted(path.name for path in root.iterdir()) == [commit]
    assert sorted(path.name for path in (root / commit).iterdir()) == sorted(['build.json', *names.values(),
                                                                              build.LOCK_NAME])
    assert [wheel.read_bytes() for wheel in build.built_wheels(root / commit / 'build.json')[1]] == [
        b'daydreamrebuilt candidate bytes', b'daydream-atifrebuilt candidate bytes']
    assert [path.name for path in cache.iterdir()] == ['pinned.whl']
