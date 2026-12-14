"""Daydream code-review candidate guard policy, benchmark-name extraction, and ``make check`` gate.

Moves review-specific rules out of :mod:`loop.guard` into ``adapters/review/``:

- Daydream's ``PROTECTED`` paths and Python/pytest tool ``SETTINGS_FILES``;
- Pytest test-integrity rules (deleted test files, fewer collected tests, skip/xfail
  imports, escape patterns, and ``# pragma: no cover`` exclusions);
- Review benchmark keywords (``reviewbench|aacr|harbor``) and pinned task/repository
  names from ReviewBench and AACR-Bench;
- Daydream's ``make check`` validation gate with throwaway ``HOME``, allow-listed
  environment, offline ``uv``, macOS deselections, and ``gate_timeout_seconds``.
"""
from __future__ import annotations

import argparse
import ast
from collections.abc import Iterator, Mapping, Sequence, Set as AbstractSet
import contextlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shlex
import subprocess
import sys
import tempfile
import tomllib
from typing import Any

from benchmarks.aacr import convert as aacr
from benchmarks.aacr.upstream.converters.aacr_bench import parse_repo_from_pr_url
from benchmarks.reviewbench import convert as reviewbench
from loop import contract, guard, settings

ROOT = Path(__file__).resolve().parents[2]
AGENT_TOML = Path(__file__).with_name('agent.toml')
REVIEWBENCH = ROOT / '.cache/src/ReviewBench'
AACR = ROOT / '.cache/src/aacr-bench'

GATE = ('make', 'check')
# The only variables the gate sees, besides HOME and uv's cache, Pythons and offline switch.
GATE_ENVIRONMENT = ('PATH', 'LANG', 'LC_ALL', 'TERM', 'TMPDIR')

# Paths from the repository root. Make reads GNUmakefile or makefile before Makefile,
# and `make check` runs the scripts named here.
PROTECTED = (
    'Makefile',
    'GNUmakefile',
    'makefile',
    'uv.lock',
    '.python-version',
    'scripts/hooks/*',
    'scripts/ci_*',
    'scripts/check-naming.sh',
    'scripts/check-packaged-runtimes.sh',
    '.github/*',
    'docs/coverage.md',
    'daydream/benchmarks/*',
    '.agents/*',
    'AGENTS.md',
    'CONTRIBUTING.md',
)

# Wherever they sit: tool settings, files that take precedence over pyproject.toml's,
# .gitattributes, and Git settings read when a winner is landed.
SETTINGS_FILES = frozenset({
    'pyproject.toml',
    'uv.toml',
    'ruff.toml',
    '.ruff.toml',
    'mypy.ini',
    '.mypy.ini',
    'pytest.toml',
    '.pytest.toml',
    'pytest.ini',
    '.pytest.ini',
    'tox.ini',
    'setup.cfg',
    '.coveragerc',
    '.gitattributes',
    '.lfsconfig',
    '.gitmodules',
})

KEYWORDS = re.compile('reviewbench|aacr|harbor', re.IGNORECASE)
# Ways to skip, expect failure, deselect or rewrite results in pytest and unittest.
# The bare word "skip" is common in Daydream's tests, so only call and marker forms count.
ESCAPE = re.compile(
    r'\bpytest\.(?:skip|xfail|importorskip)|\bmark\.(?:skip|xfail)|\.skip(?:if|unless|test)?\s*\('
    r'|\bskip(?:if)?\(|xfail|importorskip|skiptest|expectedfailure|deselect|collect_ignore'
    r'|^\s*(?:async\s+)?def\s+pytest_|pytest_plugins|__test__',
    re.IGNORECASE,
)
SKIP_IMPORTS = frozenset({'skip', 'skipif', 'skipIf', 'skipUnless', 'xfail', 'importorskip', 'expectedFailure', 'SkipTest'})
NO_COVER = re.compile(r'#\s*pragma[:\s]?\s*no\s*cover', re.IGNORECASE)


@contextlib.contextmanager
def _stdout_to_stderr() -> Iterator[None]:
    """Keep a child's progress off stdout, which carries the JSON."""
    sys.stdout.flush()
    saved = os.dup(1)
    os.dup2(2, 1)
    try:
        yield
    finally:
        os.dup2(saved, 1)
        os.close(saved)


def _slot_configs(loaded: contract.AgentSettings | settings.Settings) -> tuple[dict[str, str], dict[str, str]]:
    if isinstance(loaded, settings.Settings):
        return loaded['reviewer'], loaded['judge']
    by_role = {slot.role: dict(slot.config) for slot in loaded.slots}
    judge_role = loaded.judge_slot or 'judge'
    return by_role['reviewer'], by_role[judge_role]


def benchmark_names(
    reviewbench_source: Path = REVIEWBENCH,
    aacr_source: Path = AACR,
    *,
    loaded: contract.AgentSettings | settings.Settings,
) -> set[str]:
    """Every review case's task name and its repository's owner/name, from both pinned sources."""
    source = Path(reviewbench_source).resolve()
    reviewbench.check_source(source)
    reviewer_slot, judge_slot = _slot_configs(loaded)
    names: set[str | None] = set()
    with tempfile.TemporaryDirectory(prefix='loop-guard-') as temporary, _stdout_to_stderr():
        reviewbench.export(source, Path(temporary) / 'full', 'full', reviewer_slot, judge_slot)
        for task in (Path(temporary) / 'full').iterdir():
            if task.is_dir():
                pr = json.loads((task / 'environment/pr.json').read_text())
                names |= {task.name, parse_repo_from_pr_url(pr['pr_url'])}
    for record in aacr.load_records(aacr_source):
        names |= {aacr.task_name(record), parse_repo_from_pr_url(record['githubPrUrl'])}
    if None in names:
        raise ValueError('A review case has no GitHub repository')
    cleaned = {name for name in names if name is not None}
    if not cleaned:
        raise ValueError('The pinned sources gave no review case names')
    return cleaned


def is_test_file(path: str) -> bool:
    name = PurePosixPath(path)
    return bool(name.parts) and name.parts[0] == 'tests' and (
        name.name.startswith('test_') and name.name.endswith('.py') or name.name.endswith('_test.py')
    )


def is_test_code(path: str) -> bool:
    name = PurePosixPath(path)
    return bool(name.parts) and name.suffix == '.py' and (name.parts[0] == 'tests' or name.name == 'conftest.py')


def _parse(source: str) -> ast.Module:
    try:
        return ast.parse(source)
    except SyntaxError:
        return ast.Module(body=[], type_ignores=[])


def collected_tests(body: list[ast.stmt], prefix: str = '') -> set[str]:
    """The tests pytest collects by name: ``test*`` functions, and ``test*`` methods of ``Test*`` classes."""
    names: set[str] = set()

    def rebind(name: str) -> None:
        names.difference_update(
            {known for known in names if known == prefix + name or known.startswith(f'{prefix}{name}.')}
        )

    for node in body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            rebind(node.name)
            if isinstance(node, ast.ClassDef) and node.name.startswith('Test'):
                names |= collected_tests(node.body, f'{prefix}{node.name}.')
            elif not isinstance(node, ast.ClassDef) and node.name.startswith('test'):
                names.add(prefix + node.name)
            continue
        for child in ast.walk(node):
            if isinstance(child, ast.Name) and not isinstance(child.ctx, ast.Load):
                rebind(child.id)
            elif isinstance(child, ast.alias):
                rebind((child.asname or child.name).split('.')[0])
    return names


def skip_imports(tree: ast.Module) -> set[tuple[str | None, str]]:
    """Skip and xfail helpers imported by name from pytest or unittest, under any alias."""
    return {
        (node.module, alias.name)
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom)
        and (node.module or '').split('.')[0] in ('pytest', '_pytest', 'unittest')
        for alias in node.names
        if alias.name in SKIP_IMPORTS
    }


def test_integrity_rule(checkout: Path, base: str, commit: str, path: str, status: str) -> list[tuple[str, str]]:
    """Refuse deleted test files, fewer collected tests, or newly imported skip/xfail helpers."""
    refusals: list[tuple[str, str]] = []
    if is_test_file(path) and status == 'D':
        refusals.append(('tests', f'{path} is deleted'))
    elif is_test_code(path) and status != 'D':
        before, after = (
            _parse(guard.git(checkout, 'show', f'{revision}:{path}')) if exists else _parse('')
            for revision, exists in ((base, status != 'A'), (commit, True))
        )
        tests_before, tests_after = len(collected_tests(before.body)), len(collected_tests(after.body))
        if is_test_file(path) and tests_after < tests_before:
            refusals.append(('tests', f'{path} has {tests_after} test functions, fewer than its {tests_before}'))
        if skip_imports(after) - skip_imports(before):
            refusals.append(('tests', f'{path} imports a skip or xfail helper by name'))
    return refusals


def review_forbidden_patterns() -> tuple[guard.ForbiddenPattern, ...]:
    """Review-specific added-line regexes: benchmark keywords, pytest escapes, and coverage exclusions."""
    return (
        guard.ForbiddenPattern(
            check='benchmark',
            pattern=KEYWORDS,
            detail=lambda match: f'adds {match[0].lower()!r}',
        ),
        guard.ForbiddenPattern(
            check='tests',
            pattern=ESCAPE,
            detail='adds a skip, xfail, deselection or pytest hook',
            path_predicate=is_test_code,
        ),
        guard.ForbiddenPattern(
            check='tests',
            pattern=NO_COVER,
            detail='adds a coverage exclusion',
        ),
    )


def review_policy(
    loaded: contract.AgentSettings | settings.Settings,
    names: AbstractSet[str] = frozenset(),
) -> guard.GuardPolicy:
    """Build the review adapter's :class:`loop.guard.GuardPolicy`."""
    return guard.policy_from_settings(
        loaded,
        extra_protected_paths=PROTECTED,
        extra_protected_basenames=SETTINGS_FILES,
        disallowed_names=names,
        disallowed_name_detail='names a review case or its repository',
        forbidden_patterns=review_forbidden_patterns(),
        file_rules=(test_integrity_rule,),
    )


def uv_directories() -> dict[str, str]:
    """The operator's uv cache and Pythons, so the gate needs no downloads."""
    return {
        name: subprocess.run(['uv', *command], check=True, capture_output=True, text=True).stdout.strip()
        for name, command in (('UV_CACHE_DIR', ('cache', 'dir')), ('UV_PYTHON_INSTALL_DIR', ('python', 'dir')))
    }


def _gate_deselect_macos(loaded: contract.AgentSettings | settings.Settings) -> list[str]:
    if sys.platform != 'darwin':
        return []
    if isinstance(loaded, settings.Settings):
        return list(loaded['gate_deselect_macos'])
    if AGENT_TOML.is_file():
        data = tomllib.loads(AGENT_TOML.read_text(encoding='utf-8'))
        raw = data.get('gate_deselect_macos')
        if isinstance(raw, list) and all(isinstance(item, str) for item in raw):
            return list(raw)
    return []


def run_gate(checkout: Path, scratch: Path, timeout: int, deselect: Sequence[str] = ()) -> dict[str, Any]:
    """Run Daydream's gate with a throwaway HOME, less the deselected tests, and kill whatever it leaves behind."""
    home, log = scratch / 'home', scratch / 'gate.log'
    home.mkdir()
    # uv works offline from the operator's cache, so the gate needs no proxy or credentials.
    environment = (
        {name: os.environ[name] for name in GATE_ENVIRONMENT if name in os.environ}
        | uv_directories()
        | {'UV_OFFLINE': '1', 'HOME': str(home)}
    )
    if deselect:
        # Daydream's `make test` passes PYTEST_ADDOPTS through to pytest.
        environment['PYTEST_ADDOPTS'] = shlex.join(f'--deselect={test}' for test in deselect)
    returncode, seconds = guard.run_bounded(GATE, checkout, environment, log, timeout)
    return dict(
        command=' '.join(GATE),
        returncode=returncode,
        timed_out=returncode is None,
        seconds=round(seconds, 1),
        output_tail=log.read_text(encoding='utf-8', errors='replace')[-4000:],
    )


def _gate_to_validation_result(
    gate: Mapping[str, Any],
    timeout: int,
    smoke_case: str | None,
) -> contract.ValidationResult:
    refusals: list[contract.ValidationRefusal] = []
    if gate['timed_out']:
        refusals.append(contract.ValidationRefusal(check='gate', detail=f'make check ran past {timeout} seconds'))
    elif gate['returncode']:
        refusals.append(contract.ValidationRefusal(check='gate', detail=f'make check exited {gate["returncode"]}'))
    return contract.ValidationResult(
        accepted=not refusals,
        refusals=tuple(refusals),
        gate_seconds=float(gate['seconds']),
        smoke_case=smoke_case,
        details=dict(gate),
    )


def validate_candidate(
    loaded: contract.AgentSettings | settings.Settings,
    worktree: Path,
    base_commit: str,
    candidate_commit: str,
    smoke_case: str | None = None,
) -> contract.ValidationResult:
    """Run Daydream's isolated ``make check`` gate on ``candidate_commit``."""
    del base_commit
    agent = loaded if isinstance(loaded, contract.AgentSettings) else loaded.agent
    timeout = agent.harness.gate_timeout_seconds
    deselect = _gate_deselect_macos(loaded)
    resolved = Path(worktree).resolve()
    commit_sha = guard.git(resolved, 'rev-parse', '--verify', '--end-of-options', f'{candidate_commit}^{{commit}}').strip()
    with tempfile.TemporaryDirectory(prefix='loop-validate-', ignore_cleanup_errors=True) as temporary:
        scratch = Path(temporary)
        checkout = scratch / 'daydream'
        guard.git(scratch, 'clone', '--quiet', '--no-checkout', str(resolved), str(checkout))
        guard.git(checkout, 'checkout', '--quiet', '--detach', commit_sha)
        gate = run_gate(checkout, scratch, timeout, deselect)
    return _gate_to_validation_result(gate, timeout, smoke_case)


def check(
    worktree: Path,
    base: str,
    commit: str,
    loaded: contract.AgentSettings | settings.Settings,
    names: AbstractSet[str] | None = None,
) -> dict[str, Any]:
    """Refuse an unsafe or benchmark-specific commit; only then run Daydream's ``make check`` gate."""
    resolved = Path(worktree).resolve()
    base_sha, commit_sha = (
        guard.git(resolved, 'rev-parse', '--verify', '--end-of-options', f'{revision}^{{commit}}').strip()
        for revision in (base, commit)
    )
    agent = loaded if isinstance(loaded, contract.AgentSettings) else loaded.agent
    resolved_names = benchmark_names(loaded=loaded) if names is None else names
    policy = review_policy(loaded, resolved_names)
    deselect = _gate_deselect_macos(loaded)
    timeout = agent.harness.gate_timeout_seconds

    with tempfile.TemporaryDirectory(prefix='loop-guard-', ignore_cleanup_errors=True) as temporary:
        scratch = Path(temporary)
        checkout = scratch / 'daydream'
        guard.git(scratch, 'clone', '--quiet', '--no-checkout', str(resolved), str(checkout))
        guard.git(checkout, 'checkout', '--quiet', '--detach', commit_sha)
        result = guard.check_checkout(checkout, base_sha, commit_sha, policy)
        refusals = list(result['refusals'])
        gate = None
        stage = 'guard' if refusals else 'validate'
        if not refusals:
            gate = run_gate(checkout, scratch, timeout, deselect)
            validation = _gate_to_validation_result(gate, timeout, agent.harness.smoke_case)
            for item in validation.refusals:
                refusals.append(dict(check=item.check, detail=item.detail))

    accepted = not refusals
    first = refusals[0] if refusals else None
    validation_record = {
        'stage': stage,
        'ok': accepted,
        'accepted': accepted,
        'check': first['check'] if first else None,
        'detail': first['detail'] if first else None,
        'smoke_cost': None,
        'refusals': [{'stage': stage, **r} for r in refusals],
    }
    return {
        'accepted': accepted,
        'worktree': str(resolved),
        'base': base_sha,
        'commit': commit_sha,
        'files': result['files'],
        'lines': result['lines'],
        'refusals': refusals,
        'gate': gate,
        'stage': stage,
        'validation': validation_record,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('worktree', type=Path, help="A Daydream worktree whose repository holds the commit")
    parser.add_argument('base', help='The Daydream commit the candidate builds on')
    parser.add_argument('commit', help="The proposer's commit")
    parser.add_argument('--reviewbench', type=Path, default=REVIEWBENCH, help='Clean checkout of the pinned ReviewBench')
    parser.add_argument('--aacr', type=Path, default=AACR, help='Clean checkout of the pinned AACR-Bench')
    parser.add_argument('--agent', type=Path, default=None, help='Path to agent settings TOML')
    arguments = parser.parse_args(argv)
    try:
        loaded = settings.load() if arguments.agent is None else settings.load(arguments.agent)
        names = benchmark_names(arguments.reviewbench, arguments.aacr, loaded=loaded)
        result = check(arguments.worktree, arguments.base, arguments.commit, loaded, names)
    except (OSError, RuntimeError, ValueError) as error:
        # Not a refusal of the change: the guard couldn't check it. The ledger still gets JSON.
        print(json.dumps(dict(accepted=False, error=str(error)), indent=2))
        return 2
    print(json.dumps(result, indent=2))
    return 0 if result['accepted'] else 1


if __name__ == '__main__':
    sys.exit(main())
