"""Verify standalone packaging of the ``loop`` and ``loop_spec`` core distribution."""
from __future__ import annotations

import configparser
from email.parser import Parser
import importlib.metadata
import json
from pathlib import Path
import re
import subprocess
import sys
import tomllib
import zipfile

ROOT = Path(__file__).resolve().parents[1]
PYPROJECT = ROOT / 'pyproject.toml'
FORBIDDEN_PREFIXES = ('adapters/', 'benchmarks/', 'tests/', 'docs/', 'experiments/')
FORBIDDEN_SUBSTRINGS = ('harbor', 'reviewbench', 'aacr', 'daydream')


def _build_wheel(out_dir: Path) -> Path:
    subprocess.run(
        ['uv', 'build', '--wheel', '--quiet', '--out-dir', str(out_dir), str(ROOT)],
        check=True,
    )
    wheels = list(out_dir.glob('*.whl'))
    assert len(wheels) == 1
    return wheels[0]


def test_pyproject_declares_core_distribution_metadata() -> None:
    manifest = tomllib.loads(PYPROJECT.read_text(encoding='utf-8'))
    project = manifest['project']
    assert project['name'] == 'general-loop'
    assert re.fullmatch(r'\d+\.\d+\.\d+', project['version'])
    assert project['requires-python'] == '>=3.11'
    assert project['entry-points']['pytest11'] == {'loop_conformance': 'loop.conformance_plugin'}

    deps = {re.split(r'[<>=!~;\s\[]', dep, maxsplit=1)[0].lower() for dep in project['dependencies']}
    assert {'huggingface-hub', 'jsonschema', 'typing-extensions'} <= deps
    for forbidden in FORBIDDEN_SUBSTRINGS:
        assert all(forbidden not in dep for dep in deps)


def test_built_wheel_contains_only_loop_and_loop_spec_with_markers_and_schemas(tmp_path: Path) -> None:
    wheel = _build_wheel(tmp_path / 'dist')
    with zipfile.ZipFile(wheel) as zf:
        names = set(zf.namelist())
        top_levels = {name.split('/', 1)[0] for name in names}
        dist_infos = [entry for entry in top_levels if entry.endswith('.dist-info')]
        assert len(dist_infos) == 1
        assert top_levels == {'loop', 'loop_spec', dist_infos[0]}

        for name in names:
            assert not name.startswith(FORBIDDEN_PREFIXES), f'Forbidden path in wheel: {name}'
            assert not any(bad in name.lower() for bad in FORBIDDEN_SUBSTRINGS), (
                f'Forbidden component reference in wheel path: {name}'
            )

        assert 'loop/py.typed' in names
        assert 'loop_spec/py.typed' in names
        assert 'loop/proposer.md' in names
        assert 'loop/seeds.md' in names
        for txt in ('canary.txt', 'check.txt', 'climb.txt'):
            assert f'loop/{txt}' in names
        for schema in (ROOT / 'loop/schemas').glob('*.json'):
            assert f'loop/schemas/{schema.name}' in names
        for schema in (ROOT / 'loop_spec/schemas').glob('*.json'):
            assert f'loop_spec/schemas/{schema.name}' in names

        dist_info = dist_infos[0]
        metadata = Parser().parsestr(zf.read(f'{dist_info}/METADATA').decode('utf-8'))
        assert metadata['Name'] == 'general-loop'
        assert metadata['Version'] == '0.1.0'
        assert metadata['Requires-Python'] == '>=3.11'
        requires_dist = [item.lower() for item in metadata.get_all('Requires-Dist', [])]
        assert any(item.startswith('huggingface-hub') for item in requires_dist)
        assert any(item.startswith('jsonschema') for item in requires_dist)
        assert any(item.startswith('typing-extensions') for item in requires_dist)
        for bad in (*FORBIDDEN_SUBSTRINGS, 'code-review-benchmarks'):
            assert all(bad not in item for item in requires_dist)

        entry_points = configparser.ConfigParser()
        entry_points.read_string(zf.read(f'{dist_info}/entry_points.txt').decode('utf-8'))
        assert entry_points.get('pytest11', 'loop_conformance') == 'loop.conformance_plugin'


def test_built_wheel_imports_core_without_repo_packages(tmp_path: Path) -> None:
    wheel = _build_wheel(tmp_path / 'dist')
    unpacked = tmp_path / 'site'
    with zipfile.ZipFile(wheel) as zf:
        zf.extractall(unpacked)
    probe = (
        'import importlib, json, pathlib, sys; '
        f'root = pathlib.Path({str(ROOT)!r}).resolve(); '
        'sys.path[:] = [p for p in sys.path if p and pathlib.Path(p).resolve() != root]; '
        f'sys.path.insert(0, {str(unpacked)!r}); '
        'import loop.contract, loop.evidence, loop.conformance, loop.conformance_plugin, loop_spec; '
        'missing = []; '
        '\nfor name in ("adapters", "benchmarks"):\n'
        '    try:\n'
        '        importlib.import_module(name)\n'
        '    except ModuleNotFoundError:\n'
        '        missing.append(name)\n'
        'print(json.dumps({'
        '"contract": loop.contract.__file__, '
        '"schema_version": loop.contract.load_schema("trial_record")["$id"] '
        'if "$id" in loop.contract.load_schema("trial_record") else "ok", '
        '"proposer_md": (pathlib.Path(loop.contract.__file__).with_name("proposer.md")).is_file(), '
        '"graph_schema": bool(loop_spec.load_schema()), '
        '"missing": missing'
        '}))'
    )
    proc = subprocess.run(
        [sys.executable, '-I', '-c', probe],
        cwd=tmp_path,
        check=True,
        capture_output=True,
        text=True,
    )
    result = json.loads(proc.stdout)
    assert str(unpacked) in result['contract']
    assert result['proposer_md'] is True
    assert result['graph_schema'] is True
    assert result['missing'] == ['adapters', 'benchmarks']


def test_pytest11_entry_point_registered() -> None:
    eps = importlib.metadata.entry_points(group='pytest11')
    matches = [ep for ep in eps if ep.name == 'loop_conformance']
    assert matches
    assert {ep.value for ep in matches} == {'loop.conformance_plugin'}
