"""Build the pinned Daydream reviewer that every benchmark runs, or a candidate.

``build.json`` is the only place the Daydream version is set. ``make setup`` runs
this module to build that commit's two wheels, the core Daydream package (``daydream``
through 0.53.0, ``daydream-review`` from 0.54.0) and ``daydream-atif`` (its Harbor ATIF
export), and the dependency lock into ``.cache/daydream``; converters bake those exact
bytes into each generated task.

To score an unreleased commit without touching the pin, build it as a candidate from
a Daydream clone. It goes to ``.cache/daydream-candidates/<commit>/`` beside its own
``build.json``, which the converters' ``--build`` takes::

    .venv/bin/python -m benchmarks.daydream.build <daydream-clone> --candidate <commit>
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import tomllib

# Re-exported so converters and the agent read the image layout from one place.
from adapters.review import slots
from benchmarks.daydream.entrypoint import CASE_DIR as CASE_DIR, CODEX_LOGIN_DIR as CODEX_LOGIN_DIR

PACKAGE = Path(__file__).resolve().parent
BUILD = json.loads((PACKAGE / 'build.json').read_text())
CACHE = PACKAGE.parents[1] / '.cache/daydream'
CANDIDATES = PACKAGE.parents[1] / '.cache/daydream-candidates'
LOCK_NAME = 'runtime-requirements.lock'
# Debian trixie, because Daydream needs Git 2.40 or later.
NODE_IMAGE = 'node:24.18.1-trixie-slim@sha256:ac39e4b5fcb2b1b34b20364fd58b2e898f3bb80731ee6f62a7536f9df3d6aadc'
UV_IMAGE = 'ghcr.io/astral-sh/uv:0.11.29@sha256:eb2843a1e56fd9e30c7276ce1a52cba86e64c7b385f5e3279a0e08e02dd058fc'
PYTHON = '3.14.3'
SITE_PACKAGES = '/opt/daydream/lib/python3.14/site-packages'
ATIF_PACKAGE = 'daydream-atif'
# Each wheel a build names, as its file-name and SHA-256 keys: the core Daydream package
# (``daydream`` through 0.53.0, ``daydream-review`` from 0.54.0) and ``daydream-atif``.
WHEEL_KEYS = (('wheel_name', 'wheel_sha256'), ('atif_wheel_name', 'atif_wheel_sha256'))
# What a pin names about its build; the CLI versions are this repository's choice.
PIN_KEYS = ('source_commit', 'version', *(key for keys in WHEEL_KEYS for key in keys))


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _core_package(tree: Path) -> str:
    """The core Daydream distribution name declared in an archived checkout's pyproject.toml."""
    project = tomllib.loads((tree / 'pyproject.toml').read_text(encoding='utf-8')).get('project')
    name = project.get('name') if isinstance(project, dict) else None
    if not isinstance(name, str) or not name.strip():
        raise ValueError(f'{tree / "pyproject.toml"} declares no [project].name')
    return name.strip()


def _wheel_stem(package: str) -> str:
    """Normalize a PEP 503 distribution name to its PEP 427 wheel filename prefix."""
    return re.sub(r'[-_.]+', '_', package).lower()


def built_wheels(build_file: Path | None = None) -> tuple[dict, list[Path], Path]:
    """Return a build's identity, wheels and lock, refusing a wheel that differs from it.

    The pin by default; a candidate's wheels and lock sit beside its ``build.json``.
    """
    identity = BUILD if build_file is None else json.loads(Path(build_file).read_text())
    folder = CACHE if build_file is None else Path(build_file).parent
    wheels, lock = [folder / identity[name] for name, _ in WHEEL_KEYS], folder / LOCK_NAME
    if not all(wheel.is_file() for wheel in wheels) or not lock.is_file():
        raise FileNotFoundError('Build Daydream first: make setup, or for a candidate '
                                'python -m benchmarks.daydream.build <daydream-clone> --candidate <commit>')
    for wheel, (_, digest) in zip(wheels, WHEEL_KEYS, strict=True):
        if _sha256(wheel) != identity[digest]:
            raise ValueError(f'{wheel.name} SHA-256 differs from {build_file or "benchmarks/daydream/build.json"}')
    return identity, wheels, lock


def _build_commit(source: Path, commit: str, staged: Path) -> tuple[Path, tuple[str, str]]:
    """Build one commit's wheels and dependency lock into a fresh folder under ``staged``.

    ``daydream-atif`` depends on nothing the core package doesn't, so the core lock serves both."""
    tree, output = staged / 'source', staged / 'build'
    tree.mkdir()
    archive = subprocess.run(['git', '-C', str(source), 'archive', commit], capture_output=True, check=True).stdout
    subprocess.run(['tar', '-x', '-C', str(tree)], input=archive, check=True)
    packages = (_core_package(tree), ATIF_PACKAGE)
    for package in packages:
        subprocess.run(['uv', 'build', '--quiet', '--wheel', '--package', package, '--out-dir', str(output)],
                       cwd=tree, check=True)
    (output / LOCK_NAME).write_bytes(subprocess.run(
        ['uv', 'export', '--quiet', '--frozen', '--no-dev', '--no-emit-project',
         '--format', 'requirements-txt'], cwd=tree, capture_output=True, check=True).stdout)
    return output, packages


def build(source: Path, cache: Path | None = None) -> Path:
    """Build the pinned commit from a Daydream clone, replacing any earlier build."""
    cache = CACHE if cache is None else cache
    cache.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='.daydream-build-', dir=cache.parent) as temporary:
        output, _ = _build_commit(source, BUILD['source_commit'], Path(temporary))
        for name, digest in WHEEL_KEYS:
            wheel = output / BUILD[name]
            if not wheel.is_file() or _sha256(wheel) != BUILD[digest]:
                raise ValueError(f'The built {BUILD[name]} differs from benchmarks/daydream/build.json')
        shutil.rmtree(cache, ignore_errors=True)
        output.rename(cache)
    return cache / BUILD['wheel_name']


def build_candidate(source: Path, commit: str, root: Path | None = None) -> Path:
    """Build any Daydream commit as a candidate, leaving the pin and its cache alone.

    Returns the candidate's ``build.json``. A rebuild of the same commit replaces it.
    """
    root = CANDIDATES if root is None else root
    # A full commit ID, so a branch that moves later can't change what was measured.
    commit = subprocess.run(['git', '-C', str(source), 'rev-parse', '--verify', commit + '^{commit}'],
                            capture_output=True, text=True, check=True).stdout.strip()
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='.daydream-build-', dir=root) as temporary:
        output, packages = _build_commit(source, commit, Path(temporary))
        identity = {'source_commit': commit}
        for package, (name, digest) in zip(packages, WHEEL_KEYS, strict=True):
            wheels = sorted(output.glob(_wheel_stem(package) + '-*.whl'))
            if len(wheels) != 1:
                raise ValueError(f'Expected one {package} wheel from {commit}')
            identity.update({name: wheels[0].name, digest: _sha256(wheels[0])})
        identity = {'source_commit': commit, 'version': identity['wheel_name'].split('-')[1],
                    **{key: identity[key] for key in PIN_KEYS[2:]}, 'codex_cli': BUILD['codex_cli'],
                    'pi_cli': BUILD['pi_cli'], 'candidate': True}
        (output / 'build.json').write_text(json.dumps(identity, indent=2) + '\n')
        shutil.rmtree(root / commit, ignore_errors=True)
        output.rename(root / commit)
    return root / commit / 'build.json'


def reviewer_image(build_file: Path | None = None, *, entrypoint: bool = True) -> tuple[str, dict[str, bytes], dict]:
    """Dockerfile lines and build-context files installing the pinned reviewer, or a candidate.

    The lines go after a Debian Node base's package setup and use only shared
    assets, so Docker reuses one cached layer stack for every task. Without
    ``entrypoint`` they install Daydream alone, for a verifier that imports it.
    """
    identity, wheels, lock = built_wheels(build_file)
    assets = {**{wheel.name: wheel.read_bytes() for wheel in wheels}, 'reviewer-runtime.lock': lock.read_bytes()}
    installed = ' '.join(f'/opt/{wheel.name}' for wheel in wheels)
    lines = (
        f'COPY --from={UV_IMAGE} /uv /usr/local/bin/uv\n'
        'ENV UV_PYTHON_INSTALL_DIR=/opt/python UV_LINK_MODE=copy UV_NO_CACHE=1\n'
        f'RUN uv python install {PYTHON} && uv venv --python {PYTHON} /opt/daydream\n'
        'COPY reviewer-runtime.lock /opt/reviewer-runtime.lock\n'
        + ''.join(f'COPY {wheel.name} /opt/{wheel.name}\n' for wheel in wheels) +
        'RUN uv pip install --no-cache --require-hashes --python /opt/daydream/bin/python '
        '-r /opt/reviewer-runtime.lock\n'
        f'RUN uv pip install --no-cache --no-deps --python /opt/daydream/bin/python {installed} '
        '&& uv pip check --python /opt/daydream/bin/python\n'
        # Pi's find and grep tools run fd (Debian's fdfind) and ripgrep and, offline, never download
        # them. Installed here, since AACR's verifier image takes these lines too and has neither.
        'RUN apt-get update && apt-get install -y --no-install-recommends fd-find ripgrep '
        '&& rm -rf /var/lib/apt/lists/*\n'
        # Both reviewer backends' CLIs, so one image serves either reviewer slot.
        f'RUN npm install --global --ignore-scripts @openai/codex@{identity["codex_cli"]} '
        f'@earendil-works/pi-coding-agent@{identity["pi_cli"]}\n'
        'ENV PATH="/opt/daydream/bin:${PATH}"\n'
        'RUN python --version && codex --version && pi --version && fdfind --version && rg --version '
        '&& python -c "import daydream, daydream_atif" && daydream-atif --help >/dev/null\n'
    )
    if entrypoint:
        for name in ('benchmarks/__init__.py', 'benchmarks/daydream/__init__.py', 'benchmarks/daydream/entrypoint.py'):
            assets['daydream-suite/' + name] = (PACKAGE.parents[1] / name).read_bytes()
        lines += ('COPY daydream-suite/ /opt/daydream-suite/\n'
                  f'RUN cp -r /opt/daydream-suite/benchmarks {SITE_PACKAGES}/\n')
    identity = {**identity, 'reviewer_runtime_lock_sha256': _sha256(lock), 'python': PYTHON,
                'node_image': NODE_IMAGE, 'uv_image': UV_IMAGE}
    return lines, assets, identity


def task_metadata(identity: dict, reviewer: dict) -> str:
    """The task.toml ``[metadata]`` lines naming the Daydream build a task runs and its reviewer slot."""
    lines = ''.join(f'daydream_{key} = {json.dumps(identity[key])}\n'
                    for key in ('source_commit', 'wheel_sha256', 'atif_wheel_sha256', 'codex_cli', 'pi_cli',
                                'reviewer_runtime_lock_sha256'))
    lines += ''.join(f'reviewer_{key} = {json.dumps(value)}\n' for key, value in slots.reviewer(reviewer).items())
    return lines + ('daydream_candidate = true\n' if identity.get('candidate') else '')


def reviewer_compose(reviewer: dict) -> str | None:
    """The reviewer container's compose override: the Codex login for Codex, nothing for a keyed provider.

    A provider's key reaches the agent phase alone, through Harbor's agent ``env`` (see
    ``experiments/*.yaml``), never through the task."""
    return codex_login_compose() if reviewer['backend'] == 'codex' else None


def codex_login_compose(env_var: str = 'REVIEWER_CODEX_AUTH_DIR') -> str:
    """Mount only the host Codex login file, writable, into the reviewer container."""
    # Codex rewrites auth.json in place without a lock file, so a refresh in the
    # container reaches the host. Its namespace sandbox needs seccomp unconfined.
    return ('services:\n  main:\n    security_opt:\n      - seccomp=unconfined\n'
            '    volumes:\n      - type: bind\n'
            f'        source: ${{{env_var}:?set to your Codex login folder, usually ~/.codex}}/auth.json\n'
            f'        target: {CODEX_LOGIN_DIR}/auth.json\n        bind:\n          create_host_path: false\n')


def write_assets(directory: Path, assets: dict[str, bytes]) -> None:
    for name, contents in assets.items():
        path = directory / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(contents)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('source', type=Path, help='Daydream clone containing the commit to build')
    parser.add_argument('--candidate', metavar='COMMIT',
                        help='Build this commit into .cache/daydream-candidates instead of building the pin')
    arguments = parser.parse_args()
    print(build_candidate(arguments.source, arguments.candidate) if arguments.candidate
          else build(arguments.source))


if __name__ == '__main__':
    main()
