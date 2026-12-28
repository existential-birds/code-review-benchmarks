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
    lines, assets, identity = build.reviewer_image()
    assert identity['reviewer_runtime_lock_sha256'] == hashlib.sha256(lock.read_bytes()).hexdigest()
    assert all(assets[wheel.name] == wheel.read_bytes() and f'/opt/{wheel.name}' in lines for wheel in wheels)
    assert 'candidate' not in identity

    named = json.loads(candidate_build.read_text())
    candidates = [candidate_build.parent / named[name] for name, _ in build.WHEEL_KEYS]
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


def fake_tools(monkeypatch, wheels, *, manifest='[project]\nname = "daydream-review"\n'):
    """Git and uv as a Daydream clone would answer them, building ``wheels`` (package to file name and
    bytes); returns the commands run."""
    commands = []
    def run(command, cwd=None, text=False, **_):
        commands.append(command)
        if command[:2] == ['tar', '-x']:
            tree = Path(command[command.index('-C') + 1])
            (tree / 'pyproject.toml').write_text(manifest, encoding='utf-8')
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


@pytest.mark.parametrize('differing', [None, 0, 1])
def test_build_replaces_the_cache_only_with_the_pinned_wheels(tmp_path, monkeypatch, differing):
    packages = ('daydream-review', build.ATIF_PACKAGE)
    built = {}
    for number, (package, (name, digest)) in enumerate(zip(packages, build.WHEEL_KEYS, strict=True)):
        pinned = f'{package} bytes from the pinned commit'.encode()
        monkeypatch.setitem(build.BUILD, digest, hashlib.sha256(pinned).hexdigest())
        built[package] = (build.BUILD[name], b'other bytes' if number == differing else pinned)
    commands = fake_tools(monkeypatch, built)
    cache = tmp_path / '.cache/daydream'
    cache.mkdir(parents=True)
    (cache / 'previous.whl').write_text('earlier build')
    if differing is None:
        assert build.build(tmp_path / 'daydream', cache) == cache / build.BUILD['wheel_name']
        assert {path.name: path.read_bytes() for path in cache.iterdir()} == {
            **dict(built.values()), build.LOCK_NAME: b'locked==1.0\n'}
    else:
        with pytest.raises(ValueError, match=f'built {built[packages[differing]][0]} differs'):
            build.build(tmp_path / 'daydream', cache)
        assert [path.name for path in cache.iterdir()] == ['previous.whl']
    assert commands[0] == ['git', '-C', str(tmp_path / 'daydream'), 'archive', build.BUILD['source_commit']]


@pytest.mark.parametrize('core_package,version,wheel_name', [
    ('daydream', '0.52.0', 'daydream-0.52.0-py3-none-any.whl'),
    ('daydream-review', '0.54.0.dev1', 'daydream_review-0.54.0.dev1-py3-none-any.whl'),
])
def test_candidate_builds_any_commit_beside_its_own_identity_and_leaves_the_pin(
        tmp_path, monkeypatch, core_package, version, wheel_name):
    cache = tmp_path / '.cache/daydream'
    cache.mkdir(parents=True)
    (cache / 'pinned.whl').write_text('the pinned build')
    monkeypatch.setattr(build, 'CACHE', cache)
    root, commit = tmp_path / '.cache/daydream-candidates', 'd' * 40
    names = {core_package: wheel_name,
             build.ATIF_PACKAGE: f'daydream_atif-{version}-py3-none-any.whl'}
    for built in (b'first candidate bytes', b'rebuilt candidate bytes'):
        commands = fake_tools(monkeypatch, {package: (name, package.encode() + built) for package, name in names.items()},
                              manifest=f'[project]\nname = "{core_package}"\n')
        assert build.build_candidate(tmp_path / 'daydream', 'my-branch', root) == root / commit / 'build.json'
    # The branch is resolved once, so the build names a commit that can't move.
    assert commands[0][-1] == 'my-branch^{commit}'
    assert ['git', '-C', str(tmp_path / 'daydream'), 'archive', commit] in commands
    assert json.loads((root / commit / 'build.json').read_text()) == {
        'source_commit': commit, 'version': version, 'wheel_name': names[core_package],
        'wheel_sha256': hashlib.sha256(core_package.encode() + b'rebuilt candidate bytes').hexdigest(),
        'atif_wheel_name': names[build.ATIF_PACKAGE],
        'atif_wheel_sha256': hashlib.sha256(build.ATIF_PACKAGE.encode() + b'rebuilt candidate bytes').hexdigest(),
        'codex_cli': build.BUILD['codex_cli'], 'pi_cli': build.BUILD['pi_cli'], 'candidate': True}
    assert sorted(path.name for path in root.iterdir()) == [commit]
    assert [wheel.read_bytes() for wheel in build.built_wheels(root / commit / 'build.json')[1]] == [
        core_package.encode() + b'rebuilt candidate bytes', build.ATIF_PACKAGE.encode() + b'rebuilt candidate bytes']
    assert [path.name for path in cache.iterdir()] == ['pinned.whl']


def test_build_refuses_pyproject_without_project_name(tmp_path, monkeypatch):
    fake_tools(monkeypatch, {}, manifest='[project]\n')
    with pytest.raises(ValueError, match=r'declares no \[project\]\.name'):
        build.build_candidate(tmp_path / 'daydream', 'my-branch', tmp_path / 'candidates')
