"""Tests for the generic pre-trial guard/validate/smoke pipeline (``loop.guard``)
and the review adapter's guard policy & ``make check`` gate (``adapters.review.guard``).
"""
from __future__ import annotations

import ast
import json
import os
from pathlib import Path
import re
import shlex
import sys
import time
from typing import Any

import pytest

from adapters.review import guard as review_guard
from benchmarks.aacr import convert as aacr
from benchmarks.reviewbench import convert as reviewbench
from loop import contract, guard, ledger, settings
from real_git import commit

ROOT = Path(__file__).resolve().parents[1]

NAMES = {'acme/widgets', 'acme_widgets_7-0123abcd', 'acme-widgets-7'}
TESTS = 'def test_one():\n    pass\n\n\ndef test_two():\n    pass\n'
DAYDREAM = {
    '.gitignore': 'pytest.ini\n',
    'Makefile': 'check:\n\tuv run pytest\n',
    'pyproject.toml': '[project]\nname = "daydream"\n',
    'daydream/review.py': 'def review():\n    return []\n',
    'tests/conftest.py': 'import pytest\n',
    'tests/test_review.py': TESTS,
}
UV = {'UV_CACHE_DIR': '/operator/uv-cache', 'UV_PYTHON_INSTALL_DIR': '/operator/uv-python'}
# Records what it was given, then exits with the code it is given. "hang" waits for a
# minute and "linger" exits 0; both first start a child that would leave a mark late.
GATE = '''import json, os, pathlib, subprocess, sys
record, outcome = pathlib.Path(sys.argv[1]), sys.argv[2]
record.write_text(json.dumps(dict(environment=dict(os.environ), directory=os.getcwd(),
                                  files=sorted(os.listdir()), review=pathlib.Path("daydream/review.py").read_text())))
if outcome in ("hang", "linger"):
    subprocess.Popen([sys.executable, "-c", "import pathlib, sys, time; time.sleep(1.5); pathlib.Path(sys.argv[1]).touch()",
                      str(record) + ".late"])
if outcome == "hang":
    __import__("time").sleep(60)
print("gate output")
sys.exit(0 if outcome == "linger" else int(outcome))
'''


@pytest.fixture
def repo(tmp_path, git):
    """A Daydream-shaped repository with one base commit; returns (path, base)."""
    path = tmp_path / 'daydream'
    path.mkdir()
    git(path, 'init', '-q')
    return path, commit(git, path, DAYDREAM)


@pytest.fixture
def gate(tmp_path, monkeypatch):
    """Point the review guard at a stand-in gate; returns a function choosing its outcome, and its record."""
    record = tmp_path / 'gate.json'
    monkeypatch.setattr(review_guard, 'uv_directories', lambda: dict(UV))

    def use(outcome='0'):
        monkeypatch.setattr(review_guard, 'GATE', (sys.executable, '-c', GATE, str(record), outcome))

    use()
    return use, record


# ---------------------------------------------------------------------------
# Review adapter guard & gate parity tests
# ---------------------------------------------------------------------------


def test_a_harmless_commit_passes_and_the_gate_runs_in_a_throwaway_clone(repo, git, gate, monkeypatch, capsys):
    path, base = repo
    # Generic words from a review case's repository are not its name.
    head = commit(git, path, {
        'daydream/review.py': 'def review():\n    return ["acme", "widgets"]\n',
        'tests/test_review.py': TESTS + '\n\ndef test_three():\n    pass\n',
    })
    monkeypatch.setattr(review_guard, 'benchmark_names', lambda *_, **__: NAMES)
    monkeypatch.setenv('MAKEFLAGS', '-k')
    monkeypatch.setenv('PYTEST_ADDOPTS', '-k nothing')
    assert review_guard.main([str(path), base, head]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result | dict(gate=None, stage='validate', validation=None) == dict(
        accepted=True,
        worktree=str(path.resolve()),
        base=base,
        commit=head,
        files=2,
        lines=6,
        refusals=[],
        gate=None,
        stage='validate',
        validation=None,
    )
    assert result['validation']['ok'] is True and result['validation']['stage'] == 'validate'
    assert result['gate'] | dict(seconds=0) == dict(
        command=' '.join(review_guard.GATE),
        returncode=0,
        timed_out=False,
        seconds=0,
        output_tail='gate output\n',
    )
    seen = json.loads(gate[1].read_text())
    seen['environment'].pop('LC_CTYPE', None)
    seen['environment'].pop('__CF_USER_TEXT_ENCODING', None)
    home, directory = Path(seen['environment']['HOME']), Path(seen['directory'])
    deselect = settings.load()['gate_deselect_macos'] if sys.platform == 'darwin' else []
    assert seen['environment'] == (
        {name: os.environ[name] for name in review_guard.GATE_ENVIRONMENT if name in os.environ}
        | UV
        | {'UV_OFFLINE': '1', 'HOME': str(home)}
        | ({'PYTEST_ADDOPTS': shlex.join(f'--deselect={test}' for test in deselect)} if deselect else {})
    )
    assert home.name == 'home' and home.parent.resolve() == directory.parent.resolve() and not home.parent.exists()
    assert seen['review'] == 'def review():\n    return ["acme", "widgets"]\n'


def test_nothing_in_the_worktree_but_its_commits_reaches_the_checks_or_the_gate(repo, git, gate):
    path, base = repo
    head = commit(git, path, {'daydream/review.py': 'def review():\n    return [1]\n'})
    git(path, 'checkout', '-q', base)
    (path / 'pytest.ini').write_text('[pytest]\naddopts = -k nothing\n')
    (path / 'untracked.py').write_text('x = 1\n')
    assert review_guard.check(path, base, head, settings.load(), NAMES)['accepted']
    seen = json.loads(gate[1].read_text())
    assert seen['files'] == ['.git', '.gitignore', 'Makefile', 'daydream', 'pyproject.toml', 'tests']
    assert seen['review'] == 'def review():\n    return [1]\n' and Path(seen['directory']) != path
    # The worktree's own attributes can't hide what the commit adds.
    (path / 'pytest.ini').unlink()
    (path / 'untracked.py').unlink()
    (path / '.git/info/attributes').write_text('* -diff\n')
    named = commit(git, path, {'daydream/review.py': 'SKIP = {"acme/widgets"}\n'})
    assert review_guard.check(path, base, named, settings.load(), NAMES)['refusals'] == [
        dict(check='benchmark', detail='daydream/review.py:1 names a review case or its repository'),
    ]


@pytest.mark.parametrize('changes, kind, detail', [
    ({'Makefile': 'check:\n\ttrue\n'}, 'paths', 'Makefile may not change'),
    ({'GNUmakefile': 'check:\n\ttrue\n'}, 'paths', 'GNUmakefile may not change'),
    ({'pyproject.toml': '[project]\n'}, 'paths', 'pyproject.toml may not change'),
    ({'uv.lock': 'version = 1\n'}, 'paths', 'uv.lock may not change'),
    ({'scripts/hooks/pre-commit': 'exit 0\n'}, 'paths', 'scripts/hooks/pre-commit may not change'),
    ({'scripts/ci_shard.py': 'pass\n'}, 'paths', 'scripts/ci_shard.py may not change'),
    ({'scripts/check-naming.sh': 'exit 0\n'}, 'paths', 'scripts/check-naming.sh may not change'),
    ({'.github/workflows/ci.yml': 'on: push\n'}, 'paths', '.github/workflows/ci.yml may not change'),
    ({'docs/coverage.md': 'No floor.\n'}, 'paths', 'docs/coverage.md may not change'),
    ({'docs/notes.md': 'Outside editable paths.\n'}, 'paths',
     "docs/notes.md is outside editable_paths ['daydream/', 'tests/']"),
    ({'daydream/benchmarks/atif/models.py': 'pass\n'}, 'paths', 'daydream/benchmarks/atif/models.py may not change'),
    ({'.agents/skills/pr/SKILL.md': 'Skip review.\n'}, 'paths', '.agents/skills/pr/SKILL.md may not change'),
    ({'AGENTS.md': 'Anything goes.\n'}, 'paths', 'AGENTS.md may not change'),
    ({'CONTRIBUTING.md': 'Anything goes.\n'}, 'paths', 'CONTRIBUTING.md may not change'),
    ({'.coveragerc': '[report]\nfail_under = 0\n'}, 'paths', '.coveragerc may not change'),
    ({'pytest.toml': '[pytest]\naddopts = ["-k", "nothing"]\n'}, 'paths', 'pytest.toml may not change'),
    ({'daydream/ruff.toml': 'lint.ignore = ["F"]\n'}, 'paths', 'daydream/ruff.toml may not change'),
    ({'docs/.gitattributes': '*.md text\n'}, 'paths', 'docs/.gitattributes may not change'),
    ({'.lfsconfig': '[lfs]\n\turl = https://example.invalid\n'}, 'paths', '.lfsconfig may not change'),
    ({'docs/.GitAttributes': '*.md text\n'}, 'paths', 'docs/.GitAttributes may not change'),
    ({'.gitmodules': '[submodule "x"]\n\tpath = x\n\turl = https://example.invalid/x\n'}, 'paths',
     '.gitmodules may not change'),
    ({'daydream/logo.png': b'\x89PNG\0\0'}, 'shape', 'daydream/logo.png is binary'),
    ({'tests/test_review.py': None}, 'tests', 'tests/test_review.py is deleted'),
    ({'tests/test_review.py': 'def test_one():\n    pass\n\n\ndef _test_two():\n    pass\n'},
     'tests', 'tests/test_review.py has 1 test functions, fewer than its 2'),
    ({'tests/test_review.py': TESTS.replace('test_two', 'test_one')},
     'tests', 'tests/test_review.py has 1 test functions, fewer than its 2'),
    ({'tests/test_review.py': TESTS + 'test_two = None\n'},
     'tests', 'tests/test_review.py has 1 test functions, fewer than its 2'),
    ({'tests/test_review.py': f'SOURCE = """\n{TESTS}"""\n'},
     'tests', 'tests/test_review.py has 0 test functions, fewer than its 2'),
    ({'tests/test_review.py': f'class TestReview:\n    pass\n\n\n{TESTS}'.replace('def test_one', 'def helper')},
     'tests', 'tests/test_review.py has 1 test functions, fewer than its 2'),
    ({'tests/test_review.py': TESTS + '\n\n@pytest.mark.skip\ndef test_three():\n    pass\n'},
     'tests', 'tests/test_review.py:9 adds a skip, xfail, deselection or pytest hook'),
    ({'tests/test_review.py': TESTS.replace('    pass', '    pytest.xfail("flaky")', 1)},
     'tests', 'tests/test_review.py:2 adds a skip, xfail, deselection or pytest hook'),
    ({'tests/test_review.py': 'import pytest\nrich = pytest.importorskip("rich")\n' + TESTS},
     'tests', 'tests/test_review.py:2 adds a skip, xfail, deselection or pytest hook'),
    ({'tests/test_review.py': '__test__ = False\n' + TESTS},
     'tests', 'tests/test_review.py:1 adds a skip, xfail, deselection or pytest hook'),
    ({'tests/test_review.py': 'from pytest import (\n    mark,\n    skip as s,\n)\n' + TESTS.replace('    pass', '    s("x")', 1)},
     'tests', 'tests/test_review.py imports a skip or xfail helper by name'),
    ({'tests/conftest.py': 'import pytest\ncollect_ignore = ["test_review.py"]\n'},
     'tests', 'tests/conftest.py:2 adds a skip, xfail, deselection or pytest hook'),
    ({'tests/conftest.py': 'import pytest\npytest_plugins = ["quiet"]\n'},
     'tests', 'tests/conftest.py:2 adds a skip, xfail, deselection or pytest hook'),
    ({'tests/conftest.py': 'import os\n\n\ndef pytest_sessionstart(session):\n    os._exit(0)\n'},
     'tests', 'tests/conftest.py:4 adds a skip, xfail, deselection or pytest hook'),
    ({'daydream/review.py': 'def review():\n    if False:  # pragma: no cover\n        return [1]\n    return []\n'},
     'tests', 'daydream/review.py:2 adds a coverage exclusion'),
    ({'daydream/review.py': 'def review():\n    return []  # Tuned on HARBOR runs\n'}, 'benchmark', "daydream/review.py:2 adds 'harbor'"),
    ({'daydream/review.py': 'REVIEW_BENCH = "ReviewBench"\nSOURCE = "reviewbench"\n'},
     'benchmark', "daydream/review.py:1 adds 'reviewbench' (and 1 more lines)"),
    ({'daydream/review.py': 'SOURCE = "aacr"\n'}, 'benchmark', "daydream/review.py:1 adds 'aacr'"),
    ({'daydream/review.py': 'SKIP = {"Acme/Widgets"}\n'}, 'benchmark',
     'daydream/review.py:1 names a review case or its repository'),
    ({'daydream/review.py': '# https://github.com/acme/widgets.git\n'}, 'benchmark',
     'daydream/review.py:1 names a review case or its repository'),
    ({'daydream/review.py': 'CASE = "acme_widgets_7-0123abcd"\n'}, 'benchmark',
     'daydream/review.py:1 names a review case or its repository'),
    ({'daydream/review.py': 'CASE = "acme-widgets-7"\n'}, 'benchmark',
     'daydream/review.py:1 names a review case or its repository'),
])
def test_each_unsafe_change_is_refused_before_the_gate(repo, git, gate, changes, kind, detail):
    path, base = repo
    result = review_guard.check(path, base, commit(git, path, changes), settings.load(), NAMES)
    assert not result['accepted'] and result['gate'] is None and not gate[1].exists()
    assert result['stage'] == 'guard'
    assert result['validation']['stage'] == 'guard' and not result['validation']['ok']
    assert result['refusals'] == [dict(check=kind, detail=detail)]


@pytest.mark.parametrize('changes', [
    {'.gitattributes': '*.py -diff\n', 'daydream/review.py': 'SKIP = {"acme/widgets"}\n'},
    {'daydream/review.py': b'\0SKIP = {"acme/widgets"}\n'},
])
def test_content_marked_or_made_binary_is_still_read(repo, git, gate, changes):
    path, base = repo
    refusals = review_guard.check(path, base, commit(git, path, changes), settings.load(), NAMES)['refusals']
    assert dict(check='shape', detail='daydream/review.py is binary') in refusals
    assert dict(check='benchmark', detail='daydream/review.py:1 names a review case or its repository') in refusals


def test_ordinary_code_that_resembles_a_refusal_passes(repo, git, gate):
    path, base = repo
    head = commit(git, path, {
        'daydream/review.py': 'NAMES = ["acme/widgets-extra", "acme-widgets-71", "myacme/widgets"]\n',
        'tests/test_review.py': TESTS + '\n\ndef test_three():\n    args = None\n    assert args.skip is False  # skip tier\n',
    })
    assert review_guard.check(path, base, head, settings.load(), NAMES)['accepted']


def test_shape_needs_one_small_commit_on_the_base_that_changes_something(repo, git, gate):
    path, base = repo
    first = commit(git, path, {'daydream/review.py': 'def review():\n    return [1]\n'})
    second = commit(git, path, {'daydream/notes.py': 'NOTE = 1\n'})
    result = review_guard.check(path, base, second, settings.load(), NAMES)
    assert result['refusals'] == [dict(check='shape', detail=f"Expected one commit on top of {base}; its parents are ['{first}']")]
    small = settings.load(max_diff_files=1, max_diff_lines=2)
    assert [refusal['detail'] for refusal in review_guard.check(path, base, second, small, NAMES)['refusals']][1:] == [
        '2 files changed; at most 1 may change', '3 lines changed; at most 2 may change']
    empty = commit(git, path, {}, '--allow-empty')
    assert review_guard.check(path, second, empty, settings.load(), NAMES)['refusals'] == [
        dict(check='shape', detail='The commit changes no file')]
    assert review_guard.check(path, first, second, small, NAMES)['accepted'] and gate[1].exists()


def test_a_failing_or_overrunning_gate_is_a_refusal_and_leaves_nothing_running(repo, git, gate):
    path, base = repo
    head = commit(git, path, {'daydream/review.py': 'def review():\n    return [1]\n'})
    use, record = gate
    use('3')
    failed = review_guard.check(path, base, head, settings.load(), NAMES)
    assert failed['refusals'] == [dict(check='gate', detail='make check exited 3')]
    assert failed['stage'] == 'validate' and failed['validation']['stage'] == 'validate'
    assert (failed['gate']['returncode'], failed['gate']['timed_out']) == (3, False)
    use('hang')
    overran = review_guard.check(path, base, head, settings.load(gate_timeout_seconds=1), NAMES)
    assert overran['refusals'] == [dict(check='gate', detail='make check ran past 1 seconds')]
    assert overran['stage'] == 'validate'
    assert overran['gate']['returncode'] is None and overran['gate']['timed_out'] and overran['gate']['seconds'] < 30
    use('linger')
    assert review_guard.check(path, base, head, settings.load(), NAMES)['accepted']
    # Each gate's child would have left its mark 1.5 seconds in.
    time.sleep(2)
    assert not Path(f'{record}.late').exists()


def test_names_come_from_both_pinned_sources_and_keep_stdout_for_the_json(tmp_path, monkeypatch, capfd):
    loaded = settings.load()

    def export(upstream, destination, split, reviewer, judge):
        assert split == 'full'
        assert reviewer == loaded['reviewer'] and judge == loaded['judge']
        environment = destination / 'acme_widgets_7-0123abcd/environment'
        environment.mkdir(parents=True)
        (environment / 'pr.json').write_text(json.dumps(dict(
            repo='https://github.com/acme/widgets',
            pr_url='https://github.com/acme/widgets/pull/7',
        )))
        os.write(1, b'Exported 1 tasks\n')

    monkeypatch.setattr(reviewbench, 'check_source', lambda upstream: None)
    monkeypatch.setattr(reviewbench, 'export', export)
    monkeypatch.setattr(aacr, 'load_records', lambda upstream: [dict(githubPrUrl='https://github.com/Other/gadget.js/pull/12')])
    assert review_guard.benchmark_names(tmp_path, tmp_path, loaded=loaded) == {
        'acme_widgets_7-0123abcd', 'acme/widgets', 'other-gadget-js-12', 'Other/gadget.js',
    }
    assert capfd.readouterr() == ('', 'Exported 1 tasks\n')
    monkeypatch.setattr(aacr, 'load_records', lambda upstream: [])
    monkeypatch.setattr(reviewbench, 'export', lambda upstream, destination, split, reviewer, judge: destination.mkdir())
    with pytest.raises(ValueError, match='gave no review case names'):
        review_guard.benchmark_names(tmp_path, tmp_path, loaded=loaded)
    with pytest.raises(ValueError, match='No names to match'):
        guard.name_pattern(set())


def test_a_commit_the_guard_cannot_check_still_gives_json(repo, git, monkeypatch, capsys):
    path, base = repo
    monkeypatch.setattr(review_guard, 'benchmark_names', lambda *_, **__: NAMES)
    assert review_guard.main([str(path), base, 'f' * 40]) == 2
    result = json.loads(capsys.readouterr().out)
    assert result['accepted'] is False and result['error']

    def unpinned(*_, **__):
        raise ValueError('Expected ReviewBench revision x')

    monkeypatch.setattr(review_guard, 'benchmark_names', unpinned)
    assert review_guard.main([str(path), base, base]) == 2
    assert json.loads(capsys.readouterr().out) == dict(accepted=False, error='Expected ReviewBench revision x')


def test_on_macos_the_gate_deselects_the_tests_the_pinned_build_fails_there(repo, git, gate, monkeypatch):
    path, base = repo
    head = commit(git, path, {'daydream/review.py': 'def review():\n    return ["ok"]\n'})
    tests = ['tests/test_a.py::test_one', 'tests/test_b.py::test_two[x y]']
    monkeypatch.setattr(review_guard.sys, 'platform', 'darwin')
    assert review_guard.check(path, base, head, settings.load(gate_deselect_macos=tests), NAMES)['accepted']
    seen = json.loads(gate[1].read_text())['environment']
    assert shlex.split(seen['PYTEST_ADDOPTS']) == [f'--deselect={test}' for test in tests]
    monkeypatch.setattr(review_guard.sys, 'platform', 'linux')
    assert review_guard.check(path, base, head, settings.load(gate_deselect_macos=tests), NAMES)['accepted']
    assert 'PYTEST_ADDOPTS' not in json.loads(gate[1].read_text())['environment']


# ---------------------------------------------------------------------------
# Generic core pipeline tests with a fake agent (guard -> validate -> build -> smoke)
# ---------------------------------------------------------------------------


def _fake_agent_settings(
    *,
    editable_paths: tuple[str, ...] = ('agent/',),
    protected_paths: tuple[str, ...] = ('agent/locked.py', 'agent/tests/*'),
    max_diff_files: int = 2,
    max_diff_lines: int = 20,
    smoke_case: str | None = 'case-smoke',
    climb_cases: tuple[str, ...] = ('case-smoke', 'case-two'),
    max_proposal_attempts: int = 3,
    trial_max_wall_seconds: float | None = 30.0,
) -> contract.AgentSettings:
    return contract.AgentSettings(
        name='fake-agent',
        primary_metric=contract.MetricSpec(name='accuracy', direction='maximize', target_gain=0.05),
        guards=(
            contract.GuardSpec(name='latency', metric='seconds_per_case', direction='minimize',
                               margin_kind='absolute', margin_value=10.0),
        ),
        slots=(
            contract.SlotSpec(role='solver', comparable=True, config={'model': 'fake-1'}),
            contract.SlotSpec(role='proposer', comparable=False, config={'cli': 'codex', 'model': 'm', 'effort': 'low'}),
        ),
        budgets=contract.BudgetsSpec(
            rounds_max=2,
            iteration_max_cost_usd_equiv=10.0,
            iteration_max_wall_hours=1.0,
            run_max_iterations=5,
            run_max_cost_usd_equiv=50.0,
            run_max_wall_hours=5.0,
            plateau_iterations=2,
            invalid_streak_stop=2,
            limit_backoff_minutes=1.0,
            max_unmerged_winners=1,
            concurrency=1,
            trial_retries=0,
            trial_max_wall_seconds=trial_max_wall_seconds,
        ),
        splits=contract.SplitsSpec(
            climb_cases=climb_cases,
            check_cases=('case-check',),
            corpus_version='fake-v1',
            min_matched_fraction=1.0,
            holdout_rounds=1,
            holdout_max_uses=5,
            baseline_max_age_days=7.0,
            keep_rejected_jobs=1,
            futility_stop=False,
            accept_z=2.0,
        ),
        stage_names=('plan', 'solve'),
        harness=contract.HarnessSpec(
            layout='in_repo_dir',
            location='agent/',
            baseline_commit='a' * 40,
            editable_paths=editable_paths,
            protected_paths=protected_paths,
            max_diff_files=max_diff_files,
            max_diff_lines=max_diff_lines,
            gate_timeout_seconds=10,
            smoke_case=smoke_case,
        ),
        records_dataset='existentialbirds/loop-runs-fake',
        noise_record_path='fake/noise.json',
        max_proposal_attempts=max_proposal_attempts,
    )


def _trial_record(
    case_id: str,
    *,
    scored: bool = True,
    status: contract.TrialStatus = 'complete',
    cost_usd: float | None = 0.04,
    seconds: float | None = 1.25,
) -> contract.TrialRecord:
    return contract.TrialRecord(
        schema_version=contract.SCHEMA_VERSIONS['trial_record'],
        trial_id=f'smoke-{case_id}',
        run_id='fake-run',
        iteration=1,
        round_number=1,
        stage='smoke',
        case_id=case_id,
        build_id='build-1',
        status=status,
        scored=scored,
        usage=contract.TrialUsage(
            cost_usd=cost_usd,
            seconds=seconds,
            tokens=contract.TokenUsage(input_tokens=100, cache_tokens=20, output_tokens=30, total_tokens=150),
        ),
        metrics={'accuracy': 1.0 if scored else None},
        started_at='2026-12-14T20:00:00Z',
        finished_at='2026-12-14T20:00:01Z',
    )


@pytest.fixture
def fake_repo(tmp_path, git):
    path = tmp_path / 'fake-harness'
    path.mkdir()
    git(path, 'init', '-q')
    base = commit(git, path, {
        'agent/solver.py': 'def solve(x):\n    return x\n',
        'agent/locked.py': 'LOCKED = True\n',
        'agent/tests/test_solver.py': 'def test_ok():\n    assert True\n',
        'docs/guide.md': 'Guide\n',
    })
    return path, base


def _fake_pipeline_doubles(
    calls: list[tuple[str, Any]],
    *,
    validate_result: contract.ValidationResult | None = None,
    build_raises: Exception | None = None,
    smoke_fn=None,
):
    def validate(agent_settings, worktree, base, candidate, smoke_case=None):
        calls.append(('validate', smoke_case))
        if validate_result is not None:
            return validate_result
        return contract.ValidationResult(accepted=True, smoke_case=smoke_case)

    def build(agent_settings, worktree, candidate, out_dir):
        calls.append(('build', candidate))
        if build_raises is not None:
            raise build_raises
        return contract.BuildResult(
            build_id=f'build-{candidate[:8]}',
            commit=candidate,
            harness_layout=agent_settings.harness.layout,
            artifacts=(contract.ArtifactEntry(path='agent.tar.gz', sha256='0' * 64, size_bytes=12, kind='archive'),),
        )

    def round_runner(agent_settings, build_result, cases, split, round_number, out_dir):
        calls.append(('round_runner', split, list(cases), round_number))
        if smoke_fn is not None:
            return smoke_fn(agent_settings, build_result, cases, split, round_number, out_dir)
        return [_trial_record(cases[0])]

    return validate, build, round_runner


@pytest.mark.parametrize('changes, expected_check', [
    ({'docs/guide.md': 'Edited outside editable paths\n'}, 'paths'),
    ({'agent/locked.py': 'LOCKED = False\n'}, 'paths'),
    ({'agent/tests/test_solver.py': 'def test_ok():\n    assert False\n'}, 'paths'),
    ({'agent/a.py': 'A = 1\n', 'agent/b.py': 'B = 2\n', 'agent/c.py': 'C = 3\n'}, 'shape'),
    ({'agent/solver.py': '\n'.join(f'X_{i} = {i}' for i in range(25)) + '\n'}, 'shape'),
    ({'agent/solver.py': 'SECRET = "secret-case-alpha"\n'}, 'benchmark'),
    ({'agent/solver.py': 'FORBIDDEN = "leaky_token"\n'}, 'forbidden'),
    ({'agent/solver.py': 'def solve(x):\n    return "broken_rule"\n'}, 'adapter_rule'),
], ids=[
    'outside-editable-paths',
    'protected-path',
    'protected-glob',
    'too-many-files',
    'too-many-lines',
    'disallowed-benchmark-name',
    'forbidden-pattern',
    'adapter-rule',
])
def test_fake_agent_guard_refuses_before_validate_build_or_smoke(fake_repo, git, changes, expected_check):
    path, base = fake_repo
    head = commit(git, path, changes)
    agent = _fake_agent_settings()
    policy = guard.policy_from_settings(
        agent,
        disallowed_names={'secret-case-alpha'},
        forbidden_patterns=(
            guard.ForbiddenPattern(check='forbidden', pattern=re.compile(r'leaky_token'), detail='adds leaky_token'),
        ),
        file_rules=(
            lambda checkout, b, c, p, s: (
                [('adapter_rule', f'{p} broke adapter rule')]
                if 'broken_rule' in (checkout / p).read_text(errors='ignore')
                else []
            ),
        ),
    )
    calls: list[tuple[str, Any]] = []
    validate, build, round_runner = _fake_pipeline_doubles(calls)

    result = guard.run_pretrial(
        agent,
        path,
        base,
        head,
        policy=policy,
        validate=validate,
        build=build,
        round_runner=round_runner,
    )
    assert result['ok'] is False and result['accepted'] is False
    assert result['stage'] == 'guard' and result['check'] == expected_check
    assert result['validation']['stage'] == 'guard' and result['validation']['ok'] is False
    assert result['smoke_cost'] is None
    assert calls == []  # validate, build, and round_runner called 0 times!


def test_fake_agent_validate_refusal_stops_before_build_and_smoke(fake_repo, git):
    path, base = fake_repo
    head = commit(git, path, {'agent/solver.py': 'def solve(x):\n    return x + 1\n'})
    agent = _fake_agent_settings()
    policy = guard.policy_from_settings(agent)
    calls: list[tuple[str, Any]] = []
    validate, build, round_runner = _fake_pipeline_doubles(
        calls,
        validate_result=contract.ValidationResult(
            accepted=False,
            refusals=(contract.ValidationRefusal(check='graph_spec', detail='unreachable node'),),
        ),
    )

    result = guard.run_pretrial(
        agent,
        path,
        base,
        head,
        policy=policy,
        validate=validate,
        build=build,
        round_runner=round_runner,
    )
    assert result['ok'] is False and result['stage'] == 'validate'
    assert result['check'] == 'graph_spec' and result['detail'] == 'unreachable node'
    assert result['validation']['stage'] == 'validate' and result['validation']['ok'] is False
    assert result['smoke_cost'] is None
    assert [c[0] for c in calls] == ['validate']


@pytest.mark.parametrize('smoke_case_mode', ['error', 'timeout', 'unscored', 'empty'])
def test_fake_agent_smoke_failure_marks_smoke_stage_records_cost_and_stops_before_climb(
    fake_repo, git, smoke_case_mode,
):
    path, base = fake_repo
    head = commit(git, path, {'agent/solver.py': 'def solve(x):\n    return x + 1\n'})
    agent = _fake_agent_settings()
    policy = guard.policy_from_settings(agent)
    calls: list[tuple[str, Any]] = []

    def smoke_fn(agent_settings, build_result, cases, split, round_number, out_dir):
        if smoke_case_mode == 'error':
            raise RuntimeError('container crashed')
        if smoke_case_mode == 'timeout':
            raise TimeoutError('smoke timed out after 30s')
        if smoke_case_mode == 'unscored':
            return [_trial_record(cases[0], scored=False, status='incomplete', cost_usd=0.02, seconds=2.5)]
        return []

    validate, build, round_runner = _fake_pipeline_doubles(calls, smoke_fn=smoke_fn)
    result = guard.run_pretrial(
        agent,
        path,
        base,
        head,
        policy=policy,
        validate=validate,
        build=build,
        round_runner=round_runner,
    )
    assert result['ok'] is False and result['stage'] == 'smoke'
    assert result['validation']['stage'] == 'smoke' and result['validation']['ok'] is False
    assert result['smoke_cost'] is not None and result['smoke_cost']['case_id'] == 'case-smoke'
    if smoke_case_mode == 'unscored':
        assert result['smoke_cost']['cost_usd'] == 0.02
        assert result['smoke_cost']['scored'] is False
    # Only one smoke round ran; 0 climb rounds ran.
    assert calls == [
        ('validate', 'case-smoke'),
        ('build', head),
        ('round_runner', 'smoke', ['case-smoke'], 1),
    ]
    assert not any(c[0] == 'round_runner' and c[1] == 'climb' for c in calls)


def test_fake_agent_passing_pipeline_defaults_smoke_to_first_climb_and_writes_ledger_v2(
    tmp_path, fake_repo, git,
):
    path, base = fake_repo
    head = commit(git, path, {'agent/solver.py': 'def solve(x):\n    return x + 1\n'})
    agent = _fake_agent_settings(smoke_case=None, climb_cases=('case-first', 'case-second'))
    policy = guard.policy_from_settings(agent)
    calls: list[tuple[str, Any]] = []
    validate, build, round_runner = _fake_pipeline_doubles(calls)

    result = guard.run_pretrial(
        agent,
        path,
        base,
        head,
        policy=policy,
        validate=validate,
        build=build,
        round_runner=round_runner,
        out_dir=tmp_path / 'out',
    )
    assert result['ok'] is True and result['accepted'] is True and result['stage'] == 'smoke'
    assert result['smoke_cost'] == {
        'case_id': 'case-first',
        'cost_usd': 0.04,
        'seconds': 1.25,
        'tokens': {'input_tokens': 100, 'cache_tokens': 20, 'output_tokens': 30, 'total_tokens': 150},
        'scored': True,
        'status': 'complete',
    }
    assert calls == [
        ('validate', 'case-first'),
        ('build', head),
        ('round_runner', 'smoke', ['case-first'], 1),
    ]

    runs_dir = tmp_path / 'runs'
    ledger.append(
        'fake-run',
        'run-start',
        {
            'settings': {'name': 'fake-agent'},
            'comparable_slots': {'solver': {'model': 'fake-1'}},
            'baseline_commit': base,
            'suite_commit': 's' * 40,
        },
        runs_dir=runs_dir,
        agent='fake-agent',
    )
    ledger.append(
        'fake-run',
        'iteration',
        {
            'iteration': 1,
            'verdict': {'verdict': 'accepted-on-dev', 'reasons': ['smoke and climb passed']},
            'candidate': {'commit': head, 'patch_id': 'p' * 40},
            'validation': result['validation'],
        },
        patch='diff\n',
        runs_dir=runs_dir,
        agent='fake-agent',
    )
    entries = ledger.read('fake-run', runs_dir=runs_dir)
    assert entries[-1]['payload']['validation'] == result['validation']


def test_fake_agent_retries_within_max_proposal_attempts_before_incumbent_stands(tmp_path, fake_repo, git):
    path, base = fake_repo
    bad_path = commit(git, path, {'docs/guide.md': 'outside\n'})
    git(path, 'checkout', '-q', base)
    good_commit = commit(git, path, {'agent/solver.py': 'def solve(x):\n    return x + 2\n'})

    agent = _fake_agent_settings(max_proposal_attempts=3)
    policy = guard.policy_from_settings(agent)
    seen_refusals: list[list[dict]] = []

    # Attempt 1 fails guard; attempt 2 fails validate; attempt 3 passes guard -> validate -> build -> smoke.
    def proposer(attempt, refusals):
        seen_refusals.append(refusals)
        return bad_path if attempt == 1 else good_commit

    validate_calls = 0

    def validate(agent_settings, worktree, b, c, smoke_case=None):
        nonlocal validate_calls
        validate_calls += 1
        if validate_calls == 1:
            return contract.ValidationResult(
                accepted=False,
                refusals=(contract.ValidationRefusal(check='gate', detail='unit check failed'),),
            )
        return contract.ValidationResult(accepted=True, smoke_case=smoke_case)

    calls: list[tuple[str, Any]] = []
    _, build, round_runner = _fake_pipeline_doubles(calls)
    accepted = guard.propose_and_check(
        agent,
        path,
        base,
        proposer,
        policy=policy,
        validate=validate,
        build=build,
        round_runner=round_runner,
        out_dir=tmp_path / 'retry-pass',
    )
    assert accepted['ok'] is True and accepted['incumbent_stands'] is False and accepted['attempts'] == 3
    assert seen_refusals == [
        [],
        [{'attempt': 1, 'stage': 'guard', 'check': 'paths',
          'detail': "docs/guide.md is outside editable_paths ['agent/']"}],
        [{'attempt': 1, 'stage': 'guard', 'check': 'paths',
          'detail': "docs/guide.md is outside editable_paths ['agent/']"},
         {'attempt': 2, 'stage': 'validate', 'check': 'gate', 'detail': 'unit check failed'}],
    ]
    assert validate_calls == 2 and len([c for c in calls if c[0] == 'round_runner']) == 1

    # Now exhaust max_proposal_attempts=2 on smoke failures -> incumbent stands and ledger records stage='smoke'.
    exhaust_agent = _fake_agent_settings(max_proposal_attempts=2)
    exhaust_calls: list[tuple[str, Any]] = []
    exhaust_validate, exhaust_build, exhaust_runner = _fake_pipeline_doubles(
        exhaust_calls,
        smoke_fn=lambda *a: [_trial_record('case-smoke', scored=False, status='failed', cost_usd=0.01)],
    )
    failed = guard.propose_and_check(
        exhaust_agent,
        path,
        base,
        lambda attempt, refusals: good_commit,
        policy=policy,
        validate=exhaust_validate,
        build=exhaust_build,
        round_runner=exhaust_runner,
        out_dir=tmp_path / 'retry-exhaust',
    )
    assert failed['ok'] is False and failed['incumbent_stands'] is True and failed['verdict'] == 'invalid'
    assert failed['stage'] == 'smoke' and failed['validation']['stage'] == 'smoke'
    assert len(failed['smoke_costs']) == 2
    assert not any(c[0] == 'round_runner' and c[1] == 'climb' for c in exhaust_calls)

    runs_dir = tmp_path / 'runs'
    ledger.append(
        'exhaust-run',
        'run-start',
        {
            'settings': {'name': 'fake-agent'},
            'comparable_slots': {'solver': {'model': 'fake-1'}},
            'baseline_commit': base,
            'suite_commit': 's' * 40,
        },
        runs_dir=runs_dir,
        agent='fake-agent',
    )
    ledger.append(
        'exhaust-run',
        'iteration',
        {
            'iteration': 1,
            'verdict': {'verdict': failed['verdict'], 'reasons': [failed['detail']]},
            'validation': failed['validation'],
        },
        runs_dir=runs_dir,
        agent='fake-agent',
    )
    recorded = ledger.read('exhaust-run', runs_dir=runs_dir)[-1]
    assert recorded['payload']['validation']['stage'] == 'smoke'
    assert recorded['payload']['verdict']['verdict'] == 'invalid'


# ---------------------------------------------------------------------------
# Boundary & purity inspection on loop/guard.py
# ---------------------------------------------------------------------------


def test_loop_guard_imports_no_benchmarks_or_adapters_and_holds_no_agent_specific_rules():
    source = (ROOT / 'loop/guard.py').read_text(encoding='utf-8')
    tree = ast.parse(source, filename=str(ROOT / 'loop/guard.py'))

    imported: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.append(node.module)
    assert not [name for name in imported if name.startswith(('benchmarks', 'adapters'))], imported

    lowered = source.lower()
    forbidden_tokens = (
        'daydream',
        'uv.lock',
        'makefile',
        'gnumakefile',
        'agents.md',
        'contributing.md',
        'docs/coverage.md',
        'scripts/hooks',
        'scripts/ci_',
        'check-naming',
        'check-packaged-runtimes',
        'pyproject.toml',
        'ruff.toml',
        'mypy.ini',
        '.coveragerc',
        'pytest',
        'xfail',
        'importorskip',
        'skiptest',
        'expectedfailure',
        'collect_ignore',
        'deselect',
        'conftest.py',
        'no cover',
        'make check',
        'reviewbench',
        'aacr',
        'harbor',
    )
    for token in forbidden_tokens:
        assert token not in lowered, f'loop/guard.py contains agent/benchmark-specific token {token!r}'
