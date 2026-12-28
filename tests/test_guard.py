"""Tests for the generic pre-trial guard/validate/smoke pipeline (``loop.guard``)
and the review adapter's guard policy & ``make check`` gate (``adapters.review.guard``).
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import shlex
import sys
import time
from typing import Any

import pytest

from adapters.review import guard as review_guard
from benchmarks.aacr import convert as aacr
from benchmarks.reviewbench import convert as reviewbench
from loop import contract, guard, settings
from real_git import commit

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
    assert result | dict(gate=None, validation=None) == dict(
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
    # The operator's own HOME would still be there.
    home = Path(seen['environment']['HOME'])
    assert not home.exists() and not Path(seen['directory']).exists()
    deselect = settings.load()['gate_deselect_macos'] if sys.platform == 'darwin' else []
    assert seen['environment'] == (
        {name: os.environ[name] for name in review_guard.GATE_ENVIRONMENT if name in os.environ}
        | UV
        | {'UV_OFFLINE': '1', 'HOME': str(home)}
        | ({'PYTEST_ADDOPTS': shlex.join(f'--deselect={test}' for test in deselect)} if deselect else {})
    )
    assert seen['review'] == 'def review():\n    return ["acme", "widgets"]\n'


def test_nothing_in_the_worktree_but_its_commits_reaches_the_checks_or_the_gate(repo, git, gate):
    path, base = repo
    head = commit(git, path, {'daydream/review.py': 'def review():\n    return [1]\n'})
    git(path, 'checkout', '-q', base)
    (path / 'pytest.ini').write_text('[pytest]\naddopts = -k nothing\n')
    (path / 'untracked.py').write_text('x = 1\n')
    # The guard's command, then the validation step the loop runs.
    for checked in (lambda: review_guard.check(path, base, head, settings.load(), NAMES)['accepted'],
                    lambda: review_guard.validate_candidate(settings.load().agent, path, base, head).accepted):
        assert checked()
        seen = json.loads(gate[1].read_text())
        assert seen['files'] == ['.git', '.gitignore', 'Makefile', 'daydream', 'pyproject.toml', 'tests']
        assert seen['review'] == 'def review():\n    return [1]\n'
        gate[1].unlink()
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
    ({'scripts/ci_shard.py': 'pass\n'}, 'paths', 'scripts/ci_shard.py may not change'),
    ({'docs/notes.md': 'Outside editable paths.\n'}, 'paths',
     "docs/notes.md is outside editable_paths ['daydream/', 'tests/']"),
    # Inside the editable folders.
    ({'daydream/benchmarks/atif/models.py': 'pass\n'}, 'paths', 'daydream/benchmarks/atif/models.py may not change'),
    ({'daydream/ruff.toml': 'lint.ignore = ["F"]\n'}, 'paths', 'daydream/ruff.toml may not change'),
    ({'tests/pytest.toml': '[pytest]\naddopts = ["-k", "nothing"]\n'}, 'paths', 'tests/pytest.toml may not change'),
    ({'tests/.coveragerc': '[report]\nfail_under = 0\n'}, 'paths', 'tests/.coveragerc may not change'),
    ({'daydream/.GitAttributes': '*.md text\n'}, 'paths', 'daydream/.GitAttributes may not change'),
    ({'daydream/logo.png': b'\x89PNG\0\0'}, 'shape', 'daydream/logo.png is binary'),
    ({'tests/test_review.py': None}, 'tests', 'tests/test_review.py is deleted'),
    ({'tests/test_review.py': TESTS.replace('test_two', 'test_one')},
     'tests', 'tests/test_review.py has 1 test functions, fewer than its 2'),
    # The second class hides the first one's test.
    ({'tests/test_review.py': 'class TestReview:\n    def test_one(self):\n        pass\n\n\n'
                              'class TestReview:\n    def test_two(self):\n        pass\n'},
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
])
def test_each_unsafe_change_is_refused_before_the_gate(repo, git, gate, changes, kind, detail):
    path, base = repo
    result = review_guard.check(path, base, commit(git, path, changes), settings.load(), NAMES)
    assert result['refusals'] == [dict(check=kind, detail=detail)]
    assert (result['accepted'], result['stage'], result['gate']) == (False, 'guard', None) and not gate[1].exists()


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
    assert failed['validation'] == dict(
        stage='validate', ok=False, accepted=False, check='gate', detail='make check exited 3', smoke_cost=None,
        refusals=[dict(stage='validate', check='gate', detail='make check exited 3')])
    assert (failed['gate']['returncode'], failed['gate']['timed_out']) == (3, False)
    validated = review_guard.validate_candidate(settings.load().agent, path, base, head)
    assert not validated.accepted and [refusal.detail for refusal in validated.refusals] == ['make check exited 3']
    use('hang')
    overran = review_guard.check(path, base, head, settings.load(gate_timeout_seconds=1), NAMES)
    assert overran['refusals'] == [dict(check='gate', detail='make check ran past 1 seconds')]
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
    assert result['accepted'] is False and 'f' * 40 in result['error']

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
    # The loop's validation step has only the typed settings, and takes the list from agent.toml.
    assert review_guard.validate_candidate(settings.load().agent, path, base, head).accepted
    seen = json.loads(gate[1].read_text())['environment']
    assert shlex.split(seen['PYTEST_ADDOPTS']) == [f'--deselect={test}' for test in settings.load()['gate_deselect_macos']]
    monkeypatch.setattr(review_guard.sys, 'platform', 'linux')
    assert review_guard.check(path, base, head, settings.load(gate_deselect_macos=tests), NAMES)['accepted']
    assert 'PYTEST_ADDOPTS' not in json.loads(gate[1].read_text())['environment']


# ---------------------------------------------------------------------------
# Generic core pipeline tests with a fake agent (guard -> validate -> build -> smoke)
# ---------------------------------------------------------------------------


def _agent(smoke_case: str | None = 'case-smoke') -> settings.Settings:
    return settings.load(**{
        'harness.editable_paths': ['agent/'],
        'harness.protected_paths': ['agent/locked.py'],
        'harness.smoke_case': smoke_case,
        'splits.climb_cases': ['case-first', 'case-smoke'],
        'splits.check_cases': ['case-check'],
    })


def _trial_record(
    case_id: str, *, scored: bool = True, status: contract.TrialStatus = 'complete',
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
            cost_usd=0.04,
            seconds=1.25,
            tokens=contract.TokenUsage(input_tokens=100, cache_tokens=20, output_tokens=30, total_tokens=150),
        ),
        metrics={'accuracy': 1.0 if scored else None},
        started_at='2026-12-14T20:00:00Z',
        finished_at='2026-12-14T20:00:01Z',
    )


@pytest.fixture
def fake_repo(tmp_path, git):
    """A repository with a harness, its base commit and a harmless candidate."""
    path = tmp_path / 'fake-harness'
    path.mkdir()
    git(path, 'init', '-q')
    base = commit(git, path, {'agent/solver.py': 'def solve(x):\n    return x\n', 'agent/locked.py': 'LOCKED = True\n'})
    return path, base, commit(git, path, {'agent/solver.py': 'def solve(x):\n    return x + 1\n'})


def pretrial(repo, agent, *, validation=None, smoke=None):
    """The pipeline's result with stand-in stages, and which stages ran."""
    path, base, head = repo
    ran: list[Any] = []

    def validate(agent_settings, worktree, base, candidate, smoke_case=None):
        ran.append(('validate', smoke_case))
        return validation or contract.ValidationResult(accepted=True, smoke_case=smoke_case)

    def build(agent_settings, worktree, candidate, out_dir):
        ran.append(('build', candidate))
        return contract.BuildResult(build_id='build-1', commit=candidate, harness_layout='in_repo_dir', artifacts=())

    def round_runner(agent_settings, build_result, cases, split, round_number, out_dir):
        ran.append((split, list(cases), round_number))
        return smoke() if smoke else [_trial_record(cases[0])]

    return guard.run_pretrial(agent, path, base, head, validate=validate, build=build, round_runner=round_runner), ran


def test_a_change_the_guard_refuses_is_never_validated_built_or_run(fake_repo, git):
    path, base, _ = fake_repo
    git(path, 'checkout', '-q', base)
    locked = commit(git, path, {'agent/locked.py': 'LOCKED = False\n'})
    result, ran = pretrial((path, base, locked), _agent())
    refusal = dict(stage='guard', check='paths', detail='agent/locked.py may not change')
    assert (result['ok'], result['stage'], result['refusals']) == (False, 'guard', [refusal])
    assert ran == []


def test_a_change_validation_refuses_is_never_built_or_run(fake_repo):
    refusal = contract.ValidationRefusal(check='graph_spec', detail='unreachable node')
    result, ran = pretrial(fake_repo, _agent(),
                           validation=contract.ValidationResult(accepted=False, refusals=(refusal,)))
    assert (result['ok'], result['stage'], result['check'], result['detail']) == (
        False, 'validate', 'graph_spec', 'unreachable node')
    assert ran == [('validate', 'case-smoke')]


def _raise(error):
    raise error


@pytest.mark.parametrize('smoke, status, cost', [
    (lambda: _raise(RuntimeError('container crashed')), 'errored', None),
    (lambda: _raise(TimeoutError('smoke timed out after 30s')), 'cancelled', None),
    (lambda: [_trial_record('case-smoke', scored=False, status='failed')], 'failed', 0.04),
    # Partial output isn't a pass, even with a score.
    (lambda: [_trial_record('case-smoke', status='incomplete')], 'incomplete', 0.04),
    (lambda: [], 'incomplete', None),
    (lambda: [_trial_record('case-first')], 'incomplete', None),
], ids=['error', 'timeout', 'unscored', 'partial', 'no-record', 'another-case'])
def test_a_smoke_trial_that_fails_refuses_the_candidate_and_keeps_its_cost(fake_repo, smoke, status, cost):
    result, _ = pretrial(fake_repo, _agent(), smoke=smoke)
    assert (result['ok'], result['stage']) == (False, 'smoke')
    spent = result['validation']['smoke_cost']
    assert (spent['case_id'], spent['status'], spent['cost_usd']) == ('case-smoke', status, cost)


def test_a_passing_candidate_runs_one_smoke_trial_on_the_first_climb_case_by_default(fake_repo):
    result, ran = pretrial(fake_repo, _agent(smoke_case=None))
    assert (result['ok'], result['stage']) == (True, 'smoke')
    assert result['validation']['smoke_cost'] == {
        'case_id': 'case-first',
        'cost_usd': 0.04,
        'seconds': 1.25,
        'tokens': {'input_tokens': 100, 'cache_tokens': 20, 'output_tokens': 30, 'total_tokens': 150},
        'scored': True,
        'status': 'complete',
    }
    assert ran == [('validate', 'case-first'), ('build', fake_repo[2]), ('smoke', ['case-first'], 1)]


@pytest.mark.parametrize('file, mention', [
    ('acme_widgets_7-0123abcd.py', 'acme/widgets'),
    ('acme_widgets_7-0123abcd.test.py', 'acme_widgets_7-0123abcd.py'),
    ('old.acme_widgets_7-0123abcd.py', 'old.acme_widgets_7-0123abcd'),
    ('test_acme_widgets_7-0123abcd-notes.py', 'acme/widgets-based'),
], ids=['alone', 'before-extensions', 'after-a-dot', 'inside-a-name'])
def test_a_case_name_in_the_commit_message_or_a_file_name_is_refused_without_repeating_it(
    repo, git, gate, file, mention,
):
    # The message becomes a pull request, and the refusal goes in the run's pushed ledger.
    path, base = repo
    commit(git, path, {f'daydream/{file}': 'x = 1\n'})
    git(path, 'commit', '-q', '--amend', '-m', f'fix: tune reviews\n\nHelps harbor runs of {mention}.')
    head = git(path, 'rev-parse', 'HEAD').strip()
    assert review_guard.check(path, base, head, settings.load(), NAMES)['refusals'] == [
        dict(check='benchmark', detail="the commit message adds 'harbor'"),
        dict(check='benchmark', detail='the commit message names a review case or its repository'),
        dict(check='benchmark', detail='a file name names a review case or its repository'),
    ]
