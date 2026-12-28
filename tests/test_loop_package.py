"""The ``general-loop`` distribution: what ``loop`` and ``loop_spec`` may import, and what the built wheel holds."""
from __future__ import annotations

import ast
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tomllib

import pytest

ROOT = Path(__file__).resolve().parents[1]
PACKAGES = ('loop', 'loop_spec')


def _imports(path: Path) -> set[str]:
    found: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding='utf-8'))):
        if isinstance(node, ast.Import):
            found |= {alias.name.split('.')[0] for alias in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            found.add(node.module.split('.')[0])
    return found


def test_the_core_imports_only_itself_and_what_it_declares() -> None:
    """Neither package may reach ``adapters`` or ``benchmarks``, nor the other package."""
    declared = {re.split(r'[^\w-]', requirement)[0].replace('-', '_') for requirement
                in tomllib.loads((ROOT / 'pyproject.toml').read_text(encoding='utf-8'))['project']['dependencies']}
    undeclared = {
        str(path.relative_to(ROOT)): extra
        for package in PACKAGES for path in (ROOT / package).rglob('*.py')
        if (extra := _imports(path) - sys.stdlib_module_names - {package} - declared)
    }
    # Only pytest loads the plugin.
    assert undeclared == {'loop/conformance_plugin.py': {'pytest'}}


@pytest.fixture(scope='module')
def installed(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The wheel, built from a copy beside the packages it must leave out, and unpacked."""
    source, dist, site = (tmp_path_factory.mktemp(name) for name in ('source', 'dist', 'site'))
    shutil.copy(ROOT / 'pyproject.toml', source)
    for package in (*PACKAGES, 'adapters'):
        shutil.copytree(ROOT / package, source / package, ignore=shutil.ignore_patterns('__pycache__'))
    for folder in ('benchmarks', 'tests', 'docs', 'experiments'):
        (source / folder).mkdir()
        (source / folder / '__init__.py').touch()
    subprocess.run(['uv', 'build', '--wheel', '--quiet', '--out-dir', str(dist), str(source)], check=True)
    wheel, = dist.glob('*.whl')
    shutil.unpack_archive(wheel, site, 'zip')
    return site


def test_the_wheel_holds_the_files_of_the_core_and_nothing_else(installed: Path) -> None:
    def files(root: Path, *folders: str) -> set[str]:
        return {path.relative_to(root).as_posix() for folder in folders for path in (root / folder).rglob('*')
                if path.is_file() and '__pycache__' not in path.parts}

    packaged = {name for name in files(installed, '.') if '.dist-info/' not in name}
    # The review adapter's measurement, which it reads from this repository.
    assert packaged == files(ROOT, *PACKAGES) - {'loop/noise.json'}


def test_the_installed_core_runs_away_from_this_repository(installed: Path, tmp_path: Path) -> None:
    """Every module imports, and pytest finds the conformance plugin, with only the wheel's own packages there."""
    probe = '''
import importlib, importlib.metadata, json, pathlib, pkgutil, sys
site, repository = sys.argv[1:]
sys.path[:] = [site, *(entry for entry in sys.path if pathlib.Path(entry).resolve() != pathlib.Path(repository))]
for package in ("loop", "loop_spec"):
    for module in pkgutil.walk_packages(importlib.import_module(package).__path__, package + "."):
        importlib.import_module(module.name)
plugin, = next(importlib.metadata.distributions(path=[site])).entry_points.select(group="pytest11")
print(json.dumps([plugin.load().__file__, hasattr(plugin.load(), "loop_conformance")]))
'''
    result = subprocess.run([sys.executable, '-I', '-c', probe, str(installed), str(ROOT)], cwd=tmp_path, check=True,
                            capture_output=True, text=True)
    assert json.loads(result.stdout) == [str(installed / 'loop/conformance_plugin.py'), True]
