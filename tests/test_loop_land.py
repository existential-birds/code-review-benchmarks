"""loop.land and adapters.review.land on stand-in repositories with the real Git.

Signing goes through a stand-in ``gpg.program``; pushing goes to the local bare origin, and
``gh`` is always replaced. Nothing reaches a network remote.
"""
import ast
import hashlib
import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest

from adapters.review import land as review_land
from loop import __main__ as loop_cli, contract, decide, guard, land, ledger, noise, paths as loop_paths, run as looprun, sets, settings
from real_git import commit
from test_loop_decide import BASE, WIN, summary
from test_loop_general import FakeAgentAdapter

DERIVED = dict(sigma=0.02, rounds=3, precision_margin=0.03, wrong_findings_margin=0.2, incomplete_margin=0.5)
LOADED = settings.load(**DERIVED)
TEMPLATE = """## Summary

<!-- 1-3 bullet points. -->

-

## Motivation

## Changes

### Added
-

## Test Plan

- [ ]

## Checklist

<!-- Keep every checklist item. -->

- [ ] Repository PR template followed and every required section completed
- [ ] Root and workflow gate `make check` completed successfully
- [ ] Run `$test-audit` on all test files created or updated in this PR (N/A if no test files changed)
- [ ] Documentation updated (if applicable)
- [ ] Semantic Versioning compatibility impact stated in the PR (or N/A with a reason)
- [ ] Notable changes recorded under `CHANGELOG.md`'s `[Unreleased]` in an appropriate Keep a Changelog category (or N/A with a reason)

## Additional Context
"""
CHANGELOG = '# Changelog\n\n## [Unreleased]\n\n## [0.37.0] - 2026-11-23\n\n### Changed\n\n- Earlier.\n'
DESCRIPTION = 'The reviewer restates each handoff\'s open questions before it reviews.'
# Held-out figures and a held-out case that loop.confirm leaves on disk, which no body may show.
HELD_OUT = dict(reviewbench=dict(grounded_f1=0.6123, cases=['held-out-case-7']))
# The real step that leaves the machine, kept for the test that pushes to the local bare origin.
PUSH = land.push
# A stand-in gpg: it signs, and when Git asks it to verify, it reports a good signature from a trusted key.
SIGNER = ('#!/bin/sh\n'
          'case " $* " in *" --verify "*) cat >/dev/null 2>&1\n'
          '  printf \'[GNUPG:] GOODSIG K Person\\n[GNUPG:] VALIDSIG K\\n[GNUPG:] TRUST_ULTIMATE 0 pgp\\n\'\n'
          '  exit 0;; esac\n'
          'cat >/dev/null\nprintf \'[GNUPG:] SIG_CREATED D 1 8 00 0 K\\n\' >&2\n'
          'printf -- \'-----BEGIN PGP SIGNATURE-----\\n\\nc3R1Yg==\\n-----END PGP SIGNATURE-----\\n\'\n')


def scores():
    """Real loop.decide results, as loop.iterate records them."""
    climb = decide.decide(summary([BASE] * 10), summary([WIN] * 10, cost=2.6), 'climb', LOADED)
    check = decide.decide(summary([BASE] * 10), summary([WIN] * 9 + [BASE]), 'check', LOADED)
    return dict(climb=climb, check=check)


@pytest.fixture
def daydream(git, tmp_path, monkeypatch, request):
    """A Daydream origin, the loop's clone with the scored commit, and a run whose iteration 2 is confirmed,
    with auto_open_pr on unless the test's parameter turns it off."""
    origin, work, root = tmp_path / 'origin.git', tmp_path / 'work', tmp_path / 'suite'
    git(tmp_path, 'init', '-q', '--bare', '-b', 'main', str(origin))
    git(tmp_path, 'init', '-q', '-b', 'main', str(work))
    base = commit(git, work, {'CHANGELOG.md': CHANGELOG, '.github/PULL_REQUEST_TEMPLATE.md': TEMPLATE,
                              'daydream/review.py': 'PROMPT = "review"\n', 'README.md': 'Daydream\n'})
    git(work, 'remote', 'add', 'origin', str(origin))
    git(work, 'push', '-q', 'origin', 'main')
    clone = root / review_land.CLONE
    git(tmp_path, 'clone', '-q', str(origin), str(clone))
    git(clone, 'checkout', '-q', '-b', 'loop/run-a/2')
    scored = commit(git, clone, {'daydream/review.py': 'PROMPT = "review; restate open questions"\n'})
    git(clone, 'checkout', '-q', '--detach', base)
    signer = tmp_path / 'signer'
    signer.write_text(SIGNER)
    signer.chmod(0o755)
    git(clone, 'config', 'user.signingkey', 'K')
    git(clone, 'config', 'gpg.program', str(signer))

    folder = root / 'loop-runs/run-a'
    effective = {name: LOADED[name] for name in (*settings.SETTINGS, *settings.DERIVED)}
    effective['auto_open_pr'] = getattr(request, 'param', True)
    ledger.append(folder, 'run-start', dict(settings=effective, suite_commit='s' * 40, judge='pi/judge-model',
                                            baseline_commit=base, baseline_summary_sha256='0' * 64, canary={}))
    ledger.append(folder, 'iteration', dict(iteration=1, verdict=dict(verdict='accepted-on-dev', reasons=[])))
    ledger.append(folder, 'confirmation', dict(iteration=1, verdict='not-confirmed'))
    proposal = dict(hypothesis='Restating open questions keeps handoffs from losing findings.',
                    category='handoff_loss', change=dict(pattern='restate-open-questions', description=DESCRIPTION),
                    prediction='Recall rises.', rejection_criterion='No gain in grounded F1.',
                    quality_guardrails=['Precision holds.'], evidence=['labels.jsonl#L4', 'cases/case-1.json'],
                    files=['daydream/review.py'])
    ledger.append(folder, 'iteration', dict(
        iteration=2, verdict=dict(verdict='accepted-on-dev', reasons=['gain']), proposal=proposal,
        candidate=dict(commit=scored, patch_id='p' * 40, baseline=base, branch='loop/run-a/2',
                       diff=dict(files=1, lines=2), build='build.json', wheel_sha256='w' * 64),
        gate=dict(accepted=True, commit=scored, gate=dict(returncode=0, seconds=81.5), refusals=[]),
        scores=scores(), cost=dict(trials=60, cost_usd_equiv=151.25, reviewer_seconds=7200, wall_seconds=10800)),
        patch='diff\n')
    ledger.append(folder, 'confirmation', dict(iteration=2, verdict='confirmed'))
    (root / 'confirmations' / scored).mkdir(parents=True)
    (root / 'confirmations' / scored / 'result.json').write_text(json.dumps(HELD_OUT))

    checked, opened = [], []
    monkeypatch.setattr(guard, 'benchmark_names', lambda *_, **__: {'held-out-case-7', 'owner/repo'})

    def check(worktree, base, commit, loaded, names):
        checked.append((base, commit))
        return dict(accepted=True, commit=commit, gate=dict(returncode=0, seconds=90.0), refusals=[])
    monkeypatch.setattr(guard, 'check', check)

    def leaves(*arguments):
        raise AssertionError(f'a dry run left the machine: {arguments}')
    monkeypatch.setattr(land, 'push', leaves)
    monkeypatch.setattr(land, 'open_pr', leaves)
    monkeypatch.setattr(land, 'pr_state', leaves)
    monkeypatch.setattr(land, 'ROOT', root)

    return SimpleNamespace(git=git, origin=origin, work=work, root=root, clone=clone, base=base, scored=scored,
                           folder=folder, checked=checked, opened=opened)


def upstream(daydream, files):
    """A commit to Daydream's main after the baseline."""
    commit(daydream.git, daydream.work, files)
    daydream.git(daydream.work, 'push', '-q', 'origin', 'main')
    return daydream.git(daydream.work, 'rev-parse', 'HEAD')


def test_a_dry_run_writes_an_unsigned_branch_and_a_body_with_the_dev_numbers_and_no_held_out_one(daydream):
    before = (daydream.folder / 'ledger.jsonl').read_bytes()
    result = land.land('run-a', 2, loaded=LOADED, dry_run=True, root=daydream.root)
    git, clone = daydream.git, daydream.clone
    assert result['branch'] == 'loop/restate-open-questions' and result['dry_run'] and result['url'] is None
    assert git(clone, 'rev-parse', result['branch']) == result['commit']
    # Rebased onto the unmoved main and the changelog line added; a dry run uses no key, so nothing is signed,
    # pushed or recorded.
    assert git(clone, 'rev-parse', f'{result["commit"]}^') == daydream.base
    assert 'gpgsig ' not in git(clone, 'cat-file', 'commit', result['commit'])
    assert git(clone, 'show', f'{result["commit"]}:CHANGELOG.md') == (
        f'# Changelog\n\n## [Unreleased]\n\n### Changed\n\n- {DESCRIPTION}\n\n## [0.37.0] - 2026-11-23\n\n'
        '### Changed\n\n- Earlier.').strip()
    assert git(daydream.origin, 'branch', '--list', result['branch']) == ''
    assert (daydream.folder / 'ledger.jsonl').read_bytes() == before and daydream.checked == []

    text = Path(result['body']).read_text()
    entry = ledger.read(daydream.folder)[3]
    climb, check = entry['scores']['climb'], entry['scores']['check']
    for figure in (climb['candidate']['mean']['grounded_f1'], climb['baseline']['rounds'][0]['grounded_f1'],
                   climb['needed_gain'], climb['candidate']['mean']['cost_per_case'],
                   climb['candidate']['mean']['seconds_per_case'], climb['guards']['cost_per_case']['limit']):
        assert f'{figure:.4f}' in text
    for gain in (climb['gain']['grounded_f1'], check['gain']['grounded_f1'], climb['gain']['grounded_recall']):
        assert f'{gain:+.4f}' in text
    assert all(f'| {name} |' in text for name in climb['guards'])
    lines = (daydream.folder / 'ledger.jsonl').read_bytes().split(b'\n')
    for expected in ('Confirmed on the held-out split.', 'restate-open-questions', 'labels.jsonl#L4',
                     'cases/case-1.json', entry['proposal']['hypothesis'], 's' * 40, 'pi/judge-model', 'w' * 64,
                     hashlib.sha256(lines[3]).hexdigest(), f'--candidate {daydream.scored}',
                     'python -m loop.rounds', 'python -m loop replay --agent adapters/review/agent.toml run-a',
                     '151.2500 USD-equivalent', '## Motivation', '## Test Plan'):
        assert expected in text
    assert '0.6123' not in text and 'held-out-case-7' not in text and '<!--' not in text
    # Unsigned, so the body claims no signature.
    assert f'the scored commit `{daydream.scored}` with the changelog line added;' in text and 'signature' not in text
    # The checklist: answered with evidence, or N/A with a reason, every item kept.
    assert '- [x] Repository PR template followed' in text
    assert '- [x] Root and workflow gate `make check` completed successfully' in text and '81.5 seconds' in text
    assert '(N/A if no test files changed) N/A: no test files changed' in text
    assert '- [ ] Documentation updated (if applicable) (for a person' in text
    assert '- [x] Semantic Versioning' in text and 'a patch release under 0.y.z' in text
    assert '- [x] Notable changes recorded' in text and f'added under `[Unreleased]` → `Changed`: {DESCRIPTION}' in text

    # A second dry run starts the branch again.
    assert land.land('run-a', 2, loaded=LOADED, dry_run=True, root=daydream.root)['branch'] == result['branch']


def test_main_moved_runs_the_guard_and_gate_again_and_the_body_says_so(daydream):
    main = upstream(daydream, {'README.md': 'Daydream, moved on\n'})
    result = land.land('run-a', 2, loaded=LOADED, dry_run=True, root=daydream.root)
    assert daydream.git(daydream.clone, 'rev-parse', f'{result["commit"]}^') == main
    rebased = daydream.checked[0][1]
    assert daydream.checked == [(main, rebased)] and rebased != daydream.scored
    text = Path(result['body']).read_text()
    assert f'The scored commit `{daydream.scored}` and the proposed commit `{result["commit"]}` differ by a rebase' in text
    assert f'clean clone of `{rebased}` in 90.0 seconds' in text


def test_a_conflict_stops_for_a_person_and_leaves_the_scored_commit(daydream, capsys):
    upstream(daydream, {'daydream/review.py': 'PROMPT = "review differently"\n'})
    assert land.main(['--run', 'run-a', '--iteration', '2', '--dry-run']) == 1
    assert 'does not rebase cleanly onto origin/main' in capsys.readouterr().err
    worktree = daydream.root / land.WORKTREES / 'land-run-a-2'
    assert daydream.git(worktree, 'rev-parse', 'HEAD') == daydream.scored
    assert daydream.git(worktree, 'status', '--porcelain') == '' and daydream.checked == []


def test_without_a_signing_key_it_stops_and_says_what_to_set_up(daydream, capsys):
    daydream.git(daydream.clone, 'config', '--unset', 'user.signingkey')
    assert land.main(['--run', 'run-a', '--iteration', '2', '--dry-run']) == 1
    err = capsys.readouterr().err
    assert 'No signing key' in err and 'git config --global user.signingkey' in err
    assert not (daydream.folder / 'land').exists()
    # A key that can't sign stops the same way.
    daydream.git(daydream.clone, 'config', 'user.signingkey', 'K')
    daydream.git(daydream.clone, 'config', 'gpg.program', '/bin/false')
    with pytest.raises(land.Stop, match='Signing the commit failed'):
        review_land.sign(daydream.clone, daydream.clone)


@pytest.mark.parametrize('n, why', [(1, 'not confirmed on held-out \\(not-confirmed\\)'),
                                    (3, 'not confirmed on held-out \\(no confirmation\\)')])
def test_an_iteration_not_confirmed_is_never_landed(daydream, n, why, capsys):
    if n == 3:
        ledger.append(daydream.folder, 'iteration', dict(iteration=3, verdict=dict(verdict='accepted-on-dev',
                                                                                   reasons=[])))
    with pytest.raises(ValueError, match=why):
        land.land('run-a', n, loaded=LOADED, dry_run=True, root=daydream.root)
    assert land.main(['--run', 'run-a', '--iteration', str(n)]) == 2
    assert not (daydream.root / land.WORKTREES).exists()


def test_a_changelog_line_naming_a_review_case_stops_for_a_person(daydream, monkeypatch):
    monkeypatch.setattr(guard, 'benchmark_names', lambda *_, **__: {'open'})
    with pytest.raises(land.Stop, match='would name a benchmark or a review case'):
        land.land('run-a', 2, loaded=LOADED, dry_run=True, root=daydream.root)


def test_landing_pushes_with_hooks_opens_a_draft_and_records_its_url(daydream, monkeypatch):
    url = 'https://github.com/existential-birds/daydream/pull/2001'
    monkeypatch.setattr(land, 'push', PUSH)
    monkeypatch.setattr(land, 'open_pr', lambda worktree, branch, title, body: daydream.opened.append(
        (branch, title, Path(body).read_text())) or url)
    result = land.land('run-a', 2, loaded=LOADED, root=daydream.root)
    assert result['url'] == url and not result['dry_run']
    assert daydream.git(daydream.origin, 'rev-parse', result['branch']) == result['commit']
    assert daydream.opened == [(result['branch'], 'Change', Path(result['body']).read_text())]
    assert ledger.read(daydream.folder)[-1] | dict(time=None, prev_sha256=None) == dict(
        schema_version=1, run='run-a', time=None, prev_sha256=None, kind='landing', iteration=2, url=url,
        branch=result['branch'], commit=result['commit'])
    with pytest.raises(ValueError, match='already landed'):
        land.land('run-a', 2, loaded=LOADED, dry_run=True, root=daydream.root)


@pytest.mark.parametrize('daydream', [False], indirect=True)
def test_with_auto_open_pr_off_a_person_still_lands_it_and_can_record_the_merge(daydream, monkeypatch):
    # auto_open_pr governs only what loop.run does by itself; a person's loop.land lands unless --dry-run.
    url = 'https://github.com/existential-birds/daydream/pull/2002'
    monkeypatch.setattr(land, 'push', PUSH)
    monkeypatch.setattr(land, 'open_pr', lambda *_: url)
    assert land.main(['--run', 'run-a', '--iteration', '2']) == 0
    assert ledger.read(daydream.folder)[-1]['kind'] == 'landing'
    monkeypatch.setattr(land, 'pr_state', lambda pr: dict(url=url, state='MERGED', merge_commit='m' * 40))
    assert land.main(['--merged', url]) == 0 and ledger.read(daydream.folder)[-1]['kind'] == 'merge'


def test_merged_records_the_merge_and_clears_the_winner(daydream, monkeypatch):
    url = 'https://github.com/existential-birds/daydream/pull/2001'
    ledger.append(daydream.folder, 'landing', dict(iteration=2, url=url, branch='loop/x', commit=daydream.scored))
    loaded = settings.load(**DERIVED)
    entries = ledger.read(daydream.folder)
    assert looprun.due(entries, loaded, looprun.now())[0] == 'winner-awaiting-merge'
    monkeypatch.setattr(land, 'pr_state', lambda pr: dict(url=url, state='OPEN', merge_commit=None))
    assert land.main(['--merged', '2001']) == 1
    monkeypatch.setattr(land, 'pr_state', lambda pr: dict(url=url, state='MERGED', merge_commit='m' * 40))
    assert land.main(['--merged', url]) == 0
    entries = ledger.read(daydream.folder)
    assert entries[-1] | dict(time=None, prev_sha256=None) == dict(
        schema_version=1, run='run-a', time=None, prev_sha256=None, kind='merge', iteration=2, url=url,
        merge_commit='m' * 40)
    # Merged, the winner no longer holds the run; the run ends, since its baseline is now stale.
    assert looprun.due(entries, loaded, looprun.now())[0] == 'winner-merged'
    assert land.main(['--merged', url]) == 2


def test_bump_prepares_the_pin_change_on_a_branch_and_runs_nothing(git, tmp_path, monkeypatch, capsys):
    root = tmp_path / 'suite'
    git(tmp_path, 'init', '-q', '-b', 'main', str(root))
    pin = json.loads((Path(__file__).parents[1] / review_land.PIN).read_text())
    template = (Path(__file__).parents[1] / review_land.SUITE_TEMPLATE).read_text()
    commit(git, root, {str(review_land.PIN): json.dumps(pin, indent=2) + '\n', str(review_land.SUITE_TEMPLATE): template})
    # The person's identity is in their global Git settings only, as on a usual machine.
    for role in ('AUTHOR', 'COMMITTER'):
        for key in ('NAME', 'EMAIL'):
            monkeypatch.delenv(f'GIT_{role}_{key}')
    (tmp_path / 'gitconfig').write_text('[user]\n\tname = Person\n\temail = person@example.com\n')
    monkeypatch.setenv('GIT_CONFIG_GLOBAL', str(tmp_path / 'gitconfig'))
    origin = tmp_path / 'origin.git'
    git(tmp_path, 'init', '-q', '--bare', '-b', 'main', str(origin))
    git(tmp_path, 'clone', '-q', str(origin), str(root / review_land.CLONE))
    built = []

    def build_candidate(source, tag, candidates):
        built.append((source, tag))
        path = candidates / ('n' * 40) / 'build.json'
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(dict(source_commit='n' * 40, version='0.54.0',
                                        wheel_name='daydream_review-0.54.0-py3-none-any.whl',
                                        wheel_sha256='h' * 64,
                                        atif_wheel_name='daydream_atif-0.54.0-py3-none-any.whl',
                                        atif_wheel_sha256='a' * 64, codex_cli='0.1.0', pi_cli='1.6.0',
                                        candidate=True)))
        return path
    monkeypatch.setattr(review_land.build, 'build_candidate', build_candidate)
    monkeypatch.setattr(land, 'ROOT', root)
    before = (root / review_land.PIN).read_text()
    assert land.main(['--bump', 'v0.54.0']) == 0
    assert built == [(root / review_land.CLONE, 'v0.54.0')]
    worktree = root / review_land.BUMPS / '0.54.0'
    assert json.loads((worktree / review_land.PIN).read_text()) == dict(
        source_commit='n' * 40, version='0.54.0', wheel_name='daydream_review-0.54.0-py3-none-any.whl',
        wheel_sha256='h' * 64, atif_wheel_name='daydream_atif-0.54.0-py3-none-any.whl', atif_wheel_sha256='a' * 64,
        codex_cli=pin['codex_cli'], pi_cli=pin['pi_cli'])
    assert (root / review_land.PIN).read_text() == before
    assert git(root, 'log', '-1', '--format=%s %an', 'pin/daydream-0.54.0') == 'Pin Daydream 0.54.0 Person'
    assert git(root, 'diff', '--name-only', 'main', 'pin/daydream-0.54.0') == str(review_land.PIN)
    body = (root / review_land.BUMPS / '0.54.0.md').read_text()
    for heading in ('## Summary', '## Added', '## Changed', '## Removed', '## Verification steps'):
        assert heading in body
    assert '- [ ] Ran the relevant documented repository checks' in body and '`make test` — [result]' in body
    assert '- [ ] Updated `CHANGELOG.md` under `[Unreleased]`' in body
    err = capsys.readouterr().err
    # The pilot is a climb-set case on the dev split; no held-out case is scored for a bump.
    climb = sets.read(sets.CLIMB)[0]
    for step in ('make setup', 'make test', f'--split dev --task {climb}', 'make quickstart', 'gh pr create --draft'):
        assert step in err


def test_the_first_run_on_a_new_pin_reports_a_gap_beyond_the_noise(daydream, tmp_path):
    url = 'https://github.com/existential-birds/daydream/pull/2001'
    ledger.append(daydream.folder, 'landing', dict(iteration=2, url=url, branch='loop/x', commit=daydream.scored))
    ledger.append(daydream.folder, 'merge', dict(iteration=2, url=url, merge_commit='m' * 40))
    winner = ledger.read(daydream.folder)[3]['scores']['climb']['candidate']['mean']['grounded_f1']
    path = tmp_path / 'summary.json'
    # The new pin scores as the winner did: within the noise.
    path.write_text(json.dumps(summary([WIN] * 10)))
    gap = land.pin_gap(path, LOADED, root=daydream.root, pin='n' * 40)
    assert gap['winner_mean'] == winner and gap['gap'] == pytest.approx(0) and not gap['beyond_noise']
    assert 'within the noise margin' in land.gap_text(gap)
    # Scoring as the old baseline did is a gap larger than the noise.
    path.write_text(json.dumps(summary([BASE] * 10)))
    gap = land.pin_gap(path, LOADED, root=daydream.root, pin='n' * 40)
    assert gap['beyond_noise'] and gap['margin'] == pytest.approx(LOADED.accept_threshold())
    assert f'{gap["gap"]:+.4f}' in land.gap_text(gap) and 'larger than the noise margin' in land.gap_text(gap)
    # Only the first run on the pin: one that already started on it, or on the old pin, compares nothing.
    assert land.pin_gap(path, LOADED, root=daydream.root, pin=daydream.base) is None


# ---------------------------------------------------------------------------
# General landing handshake (#776): isolation, in_repo_dir, and forced runs
# ---------------------------------------------------------------------------


def test_loop_land_has_no_daydream_or_build_json_or_forbidden_imports():
    repo_root = Path(__file__).resolve().parents[1]
    land_path = repo_root / 'loop/land.py'
    source = land_path.read_text(encoding='utf-8')
    assert 'existential-birds/daydream' not in source
    assert 'build.json' not in source

    for py_file in sorted((repo_root / 'loop').rglob('*.py')):
        tree = ast.parse(py_file.read_text(encoding='utf-8'), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not (alias.name == 'benchmarks' or alias.name.startswith('benchmarks.'))
                    assert not (alias.name == 'adapters' or alias.name.startswith('adapters.'))
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ''
                assert not (mod == 'benchmarks' or mod.startswith('benchmarks.'))
                assert not (mod == 'adapters' or mod.startswith('adapters.'))

    proc = subprocess.run(
        [
            sys.executable,
            '-c',
            'import importlib, sys; importlib.import_module("loop.land"); '
            'bad = [k for k in sys.modules if k == "benchmarks" or k.startswith("benchmarks.") '
            'or k == "adapters" or k.startswith("adapters.")]; '
            'assert not bad, bad',
        ],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


def _write_in_repo_toml(
    path: Path,
    *,
    name: str,
    base_commit: str,
    location: str = 'harness',
    auto_open_pr: bool = True,
) -> Path:
    noise_name = f'{name}-noise.json'
    climb_cases = ['case-1', 'case-2']
    lines = [
        f'name = {json.dumps(name)}',
        f'records_dataset = {json.dumps(f"fake/{name}")}',
        f'noise_record_path = {json.dumps(noise_name)}',
        f'auto_open_pr = {"true" if auto_open_pr else "false"}',
        'max_proposal_attempts = 2',
        'stage_names = ["plan", "solve"]',
        '',
        '[primary_metric]',
        'name = "accuracy"',
        'direction = "maximize"',
        'target_gain = 0.1',
        '',
        '[[guards]]',
        'name = "cost_per_case"',
        'metric = "cost_per_case"',
        'direction = "minimize"',
        'margin_kind = "ratio"',
        'margin_value = 2.0',
        '',
        '[[guards]]',
        'name = "seconds_per_case"',
        'metric = "seconds_per_case"',
        'direction = "minimize"',
        'margin_kind = "ratio"',
        'margin_value = 2.0',
        '',
        '[slots.solver]',
        'comparable = true',
        '[slots.solver.config]',
        'model = "fake-solver-1"',
        '',
        '[slots.proposer]',
        'comparable = false',
        '[slots.proposer.config]',
        'cli = "codex"',
        'model = "gpt-fake"',
        'effort = "low"',
        '',
        '[budgets]',
        'rounds_max = 2',
        'iteration_max_cost_usd_equiv = 50.0',
        'iteration_max_wall_hours = 2.0',
        'run_max_iterations = 10',
        'run_max_cost_usd_equiv = 500.0',
        'run_max_wall_hours = 24.0',
        'plateau_iterations = 3',
        'invalid_streak_stop = 3',
        'limit_backoff_minutes = 5.0',
        'max_unmerged_winners = 1',
        'concurrency = 1',
        'trial_retries = 0',
        'trial_max_wall_seconds = 60.0',
        '',
        '[splits]',
        'corpus_version = "fake-v1"',
        'min_matched_fraction = 0.8',
        'holdout_rounds = 1',
        'holdout_max_uses = 5',
        'baseline_max_age_days = 14.0',
        'keep_rejected_jobs = 2',
        'futility_stop = false',
        'accept_z = 2.0',
        'canary_cases = 0',
        'canary_every = 0',
        'climb_cases = ["case-1", "case-2"]',
        'check_cases = ["case-2", "case-1"]',
        '',
        '[harness]',
        'layout = "in_repo_dir"',
        f'location = {json.dumps(location)}',
        f'baseline_commit = {json.dumps(base_commit)}',
        f'editable_paths = [{json.dumps(location + "/")}]',
        'protected_paths = ["tests/"]',
        'max_diff_files = 5',
        'max_diff_lines = 200',
        'gate_timeout_seconds = 30',
        'smoke_case = "case-1"',
        '',
    ]
    path.write_text('\n'.join(lines), encoding='utf-8')
    noise_record = {
        'schema_version': contract.SCHEMA_VERSIONS['noise_record'],
        'agent': name,
        'measured_at': '2026-12-14T12:00:00Z',
        'corpus_version': 'fake-v1',
        'build_id': base_commit,
        'cases': climb_cases,
        'cases_sha256': noise.cases_sha256(climb_cases),
        'comparable_slots': {'solver': {'model': 'fake-solver-1'}},
        'rounds_measured': 2,
        'primary_metric': 'accuracy',
        'sigma': 0.02,
        'recommended_rounds': 2,
        'accept_z': 2.0,
        'target_gain': 0.1,
        'accept_thresholds': {'1': 0.02 * 2.0 * (2 ** 0.5), '2': 0.02 * 2.0},
        'guard_margins': {},
        'canary_reference': None,
    }
    (path.parent / noise_name).write_text(json.dumps(noise_record), encoding='utf-8')
    return path


def _fake_accuracy_scores(loaded: settings.Settings) -> dict[str, dict]:
    def _summary(split: str, build_id: str, val: float) -> dict:
        return {
            'schema_version': contract.SCHEMA_VERSIONS['round_summary'],
            'agent': loaded.name,
            'split': split,
            'build_id': build_id,
            'comparable_slots': loaded.comparable_slots(),
            'corpus_version': loaded.splits.corpus_version,
            'rounds': [
                {'round_number': 1, 'metrics': {'accuracy': val, 'cost_per_case': 1.0, 'seconds_per_case': 1.0}},
                {'round_number': 2, 'metrics': {'accuracy': val, 'cost_per_case': 1.0, 'seconds_per_case': 1.0}},
            ],
            'cases': {'case-1': [{'accuracy': val}, {'accuracy': val}], 'case-2': [{'accuracy': val}, {'accuracy': val}]},
        }

    climb = decide.decide(_summary('climb', 'base', 0.50), _summary('climb', 'cand', 0.80), 'climb', loaded)
    check = decide.decide(_summary('check', 'base', 0.50), _summary('check', 'cand', 0.75), 'check', loaded)
    return dict(climb=climb, check=check)


class _RecordingInRepoAdapter(FakeAgentAdapter):
    """Fake ``AgentAdapter`` on ``in_repo_dir`` that records re-checks and uses core ``loop.land``."""

    def __init__(self, *, validate_ok: bool = True, smoke_ok: bool = True, **kwargs):
        super().__init__(**kwargs)
        self.validate_ok = validate_ok
        self.smoke_ok = smoke_ok
        self.validate_calls: list[tuple[str, str, str | None]] = []
        self.smoke_calls: list[tuple[str, str]] = []
        self.root_override: Path | None = None

    def validate_candidate(self, agent_settings, worktree, base_commit, candidate_commit, smoke_case=None):
        self.validate_calls.append((base_commit, candidate_commit, smoke_case))
        if not self.validate_ok:
            return contract.ValidationResult(
                accepted=False,
                refusals=(contract.ValidationRefusal(check='static', detail='validate failed after rebase'),),
            )
        return contract.ValidationResult(accepted=True)

    def run_round(self, agent_settings, build, cases, split, round_number, out_dir):
        if split == 'smoke':
            self.smoke_calls.append((build.commit, cases[0]))
            if not self.smoke_ok:
                return [
                    contract.TrialRecord(
                        schema_version=contract.SCHEMA_VERSIONS['trial_record'],
                        trial_id=f'smoke-{cases[0]}',
                        run_id='smoke',
                        iteration=0,
                        round_number=1,
                        stage='smoke',
                        case_id=cases[0],
                        build_id=build.build_id,
                        status='failed',
                        scored=False,
                        usage=contract.TrialUsage(seconds=0.5, cost_usd=0.0),
                        metrics={},
                        started_at='2026-12-14T00:00:00Z',
                        finished_at='2026-12-14T00:00:01Z',
                    )
                ]
        return super().run_round(agent_settings, build, cases, split, round_number, out_dir)

    def land_winner(self, agent_settings, run_id, iteration, proposal, candidate, scores, out_dir, *, dry_run=False):
        del agent_settings, proposal, candidate, scores
        root = self.root_override or out_dir.parent.parent.parent.parent
        loaded = settings.load(root / 'inrepo.toml')
        result = land.land(run_id, iteration, loaded=loaded, dry_run=dry_run, root=root, adapter=self)
        self.landings.append((run_id, iteration, dry_run))
        return contract.LandingResult(
            run_id=run_id,
            iteration=iteration,
            branch=str(result['branch']),
            commit=str(result['commit']),
            body_path=str(result['body']),
            title=str(result['title']),
            dry_run=dry_run,
            url=result.get('url'),
        )


@pytest.fixture
def in_repo_env(git, tmp_path, monkeypatch):
    origin, work, root = tmp_path / 'origin.git', tmp_path / 'work', tmp_path / 'suite'
    git(tmp_path, 'init', '-q', '--bare', '-b', 'main', str(origin))
    git(tmp_path, 'init', '-q', '-b', 'main', str(work))
    base = commit(
        git,
        work,
        {
            'README.md': 'In-repo harness repo\n',
            'harness/agent.py': 'PROMPT = "base"\n',
            'tests/test_agent.py': 'def test_ok():\n    assert True\n',
        },
    )
    git(work, 'remote', 'add', 'origin', str(origin))
    git(work, 'push', '-q', 'origin', 'main')

    root.mkdir()
    toml_path = _write_in_repo_toml(root / 'inrepo.toml', name='inrepo-agent', base_commit=base)
    loaded = settings.load(toml_path)
    clone = loop_paths.clone_dir(root, loaded)
    clone.parent.mkdir(parents=True, exist_ok=True)
    git(tmp_path, 'clone', '-q', str(origin), str(clone))
    git(clone, 'checkout', '-q', '-b', 'loop/run-inrepo/2')
    scored = commit(git, clone, {'harness/agent.py': 'PROMPT = "improved"\n'})
    git(clone, 'checkout', '-q', '--detach', base)

    paths = loop_paths.agent_paths(root, loaded.name)
    folder = paths.run_dir('run-inrepo')
    ledger.append(
        folder,
        'run-start',
        {
            'settings': loaded.effective(),
            'comparable_slots': loaded.comparable_slots(),
            'suite_commit': 's' * 40,
            'baseline': {'commit': base, 'build_id': base},
            'baseline_commit': base,
            'baseline_summary_sha256': '0' * 64,
        },
        agent=loaded.name,
    )
    ledger.append(
        folder,
        'iteration',
        {'iteration': 1, 'verdict': {'verdict': 'accepted-on-dev', 'reasons': ['gain']}},
        agent=loaded.name,
    )
    ledger.append(folder, 'confirmation', {'iteration': 1, 'verdict': 'not-confirmed'}, agent=loaded.name)
    proposal = {
        'schema_version': contract.SCHEMA_VERSIONS['proposal'],
        'hypothesis': 'Prompt improvement boosts accuracy.',
        'category': 'prompt_clarity',
        'diagnosis': {
            'bottleneck_stage': 'solve',
            'intended_behaviour': 'Emit exact solution.',
            'observed_signal': 'ev:case-1 failed on formatting.',
            'corrective_edit': 'Clarify prompt instructions.',
        },
        'change': {'pattern': 'improve-prompt', 'description': 'Clarify prompt instructions.'},
        'prediction': 'Accuracy increases.',
        'quality_guardrails': ['Cost stays within 2x.'],
        'rejection_criterion': 'No gain in accuracy.',
        'evidence': ['ev:case-1'],
        'files': ['harness/agent.py'],
        'message': 'feat(harness): clarify prompt',
        'differs_from': [],
    }
    ledger.append(
        folder,
        'iteration',
        {
            'iteration': 2,
            'verdict': {'verdict': 'accepted-on-dev', 'reasons': ['gain']},
            'proposal': proposal,
            'candidate': {
                'commit': scored,
                'patch_id': 'p' * 40,
                'baseline': base,
                'branch': 'loop/run-inrepo/2',
                'build_id': scored,
            },
            'scores': _fake_accuracy_scores(loaded),
            'cost': {'trials': 8, 'cost_usd_equiv': 4.0, 'wall_seconds': 360.0},
        },
        patch='diff\n',
        agent=loaded.name,
    )
    ledger.append(folder, 'confirmation', {'iteration': 2, 'verdict': 'confirmed'}, agent=loaded.name)

    # Seed private held-out confirmation result with a sentinel number that must NEVER reach the PR body.
    priv_dir = paths.confirmations_dir / scored
    priv_dir.mkdir(parents=True)
    (priv_dir / 'result.json').write_text(
        json.dumps({'accuracy': 0.987654, 'cases': ['secret-holdout-case-42']}),
        encoding='utf-8',
    )

    opened: list[tuple[str, str, str]] = []

    def leaves(*args):
        raise AssertionError(f'dry run left the machine: {args}')

    monkeypatch.setattr(land, 'push', leaves)
    monkeypatch.setattr(land, 'open_pr', leaves)
    monkeypatch.setattr(land, 'pr_state', leaves)
    monkeypatch.setattr(land, 'ROOT', root)
    return SimpleNamespace(
        git=git,
        origin=origin,
        work=work,
        root=root,
        toml=toml_path,
        loaded=loaded,
        clone=clone,
        base=base,
        scored=scored,
        paths=paths,
        folder=folder,
        opened=opened,
    )


def test_in_repo_dir_dry_run_writes_branch_and_body_without_held_out_numbers(in_repo_env):
    before = (in_repo_env.folder / 'ledger.jsonl').read_bytes()
    code = loop_cli.main(
        ['land', '--agent', str(in_repo_env.toml), '--run', 'run-inrepo', '--iteration', '2', '--dry-run']
    )
    assert code == 0
    branch = 'loop/improve-prompt'
    commit_sha = in_repo_env.git(in_repo_env.clone, 'rev-parse', branch)
    assert in_repo_env.git(in_repo_env.clone, 'rev-parse', f'{commit_sha}^') == in_repo_env.base
    assert in_repo_env.git(in_repo_env.origin, 'branch', '--list', branch) == ''
    assert (in_repo_env.folder / 'ledger.jsonl').read_bytes() == before

    body_text = (in_repo_env.folder / 'land' / '2.md').read_text(encoding='utf-8')
    assert '0.8000' in body_text and '+0.3000' in body_text and '+0.2500' in body_text
    assert 'confirmed' in body_text.lower()
    assert 'in_repo_dir' in body_text and 'moves the baseline directly' in body_text
    assert 'python -m loop replay --agent inrepo.toml run-inrepo' in body_text
    assert '0.987654' not in body_text and 'secret-holdout-case-42' not in body_text


def test_in_repo_dir_unconfirmed_iteration_refuses(in_repo_env):
    ledger.append(
        in_repo_env.folder,
        'iteration',
        {'iteration': 3, 'verdict': {'verdict': 'accepted-on-dev', 'reasons': ['gain']}},
        agent=in_repo_env.loaded.name,
    )
    for n in (1, 3):
        with pytest.raises(ValueError, match='not confirmed on held-out'):
            land.land('run-inrepo', n, loaded=in_repo_env.loaded, dry_run=True, root=in_repo_env.root)
        assert (
            loop_cli.main(
                ['land', '--agent', str(in_repo_env.toml), '--run', 'run-inrepo', '--iteration', str(n), '--dry-run']
            )
            == 2
        )


def test_in_repo_dir_main_moved_reruns_guard_validate_and_smoke(in_repo_env):
    commit(in_repo_env.git, in_repo_env.work, {'README.md': 'upstream moved\n'})
    in_repo_env.git(in_repo_env.work, 'push', '-q', 'origin', 'main')
    moved_main = in_repo_env.git(in_repo_env.work, 'rev-parse', 'HEAD')

    adapter = _RecordingInRepoAdapter()
    result = land.land(
        'run-inrepo',
        2,
        loaded=in_repo_env.loaded,
        dry_run=True,
        root=in_repo_env.root,
        adapter=adapter,
    )
    assert in_repo_env.git(in_repo_env.clone, 'rev-parse', f'{result["commit"]}^') == moved_main
    assert adapter.validate_calls == [(moved_main, result['commit'], 'case-1')]
    assert adapter.builds == [result['commit']]
    assert adapter.smoke_calls == [(result['commit'], 'case-1')]
    body_text = Path(result['body']).read_text(encoding='utf-8')
    assert 'differ by a rebase' in body_text and 'guard, validate, and smoke passed again' in body_text

    # Failure in validate or smoke after rebase stops for a person.
    failing_validate = _RecordingInRepoAdapter(validate_ok=False)
    with pytest.raises(land.Stop, match='validate refused it'):
        land.land('run-inrepo', 2, loaded=in_repo_env.loaded, dry_run=True, root=in_repo_env.root, adapter=failing_validate)

    failing_smoke = _RecordingInRepoAdapter(smoke_ok=False)
    with pytest.raises(land.Stop, match='smoke refused it'):
        land.land('run-inrepo', 2, loaded=in_repo_env.loaded, dry_run=True, root=in_repo_env.root, adapter=failing_smoke)


def test_in_repo_dir_landing_merged_and_bump_refuses(in_repo_env, monkeypatch):
    url = 'https://github.com/example/repo/pull/77'
    monkeypatch.setattr(land, 'push', PUSH)
    monkeypatch.setattr(
        land,
        'open_pr',
        lambda worktree, branch, title, body_path: in_repo_env.opened.append(
            (branch, title, Path(body_path).read_text(encoding='utf-8'))
        )
        or url,
    )
    assert loop_cli.main(['land', '--agent', str(in_repo_env.toml), '--run', 'run-inrepo', '--iteration', '2']) == 0
    assert len(in_repo_env.opened) == 1
    assert in_repo_env.git(in_repo_env.origin, 'rev-parse', 'loop/improve-prompt')
    entries = ledger.read(in_repo_env.folder)
    assert entries[-1]['schema_version'] == ledger.SCHEMA_VERSION
    assert entries[-1]['kind'] == 'landing'
    assert ledger._body(entries[-1])['url'] == url

    # in_repo_dir has no pin: --bump refuses cleanly.
    assert loop_cli.main(['land', '--agent', str(in_repo_env.toml), '--bump', 'v1.0.0']) == 2

    # --merged records v2 merge entry.
    monkeypatch.setattr(land, 'pr_state', lambda pr: {'url': url, 'state': 'MERGED', 'merge_commit': 'm' * 40})
    assert loop_cli.main(['land', '--agent', str(in_repo_env.toml), '--merged', url]) == 0
    entries = ledger.read(in_repo_env.folder)
    assert entries[-1]['kind'] == 'merge'
    assert ledger._body(entries[-1]) == {'iteration': 2, 'url': url, 'merge_commit': 'm' * 40}


def test_in_repo_dir_second_winner_while_one_unmerged_stops_run_and_refuses_land(tmp_path, git, monkeypatch):
    origin, suite_root = tmp_path / 'origin.git', tmp_path / 'suite'
    git(tmp_path, 'init', '-q', '--bare', '-b', 'main', str(origin))
    suite_root.mkdir()
    git(suite_root, 'init', '-q', '-b', 'main')
    base = commit(
        git,
        suite_root,
        {
            'README.md': 'suite\n',
            '.gitignore': 'artifacts/\nloop-runs/\n.cache/\nconfirmations/\njobs/\n',
            'harness/solver.py': 'VALUE = 0\n',
            'tests/test_solver.py': 'assert True\n',
        },
    )
    git(suite_root, 'remote', 'add', 'origin', str(origin))
    git(suite_root, 'push', '-q', 'origin', 'main')

    toml_path = _write_in_repo_toml(tmp_path / 'inrepo.toml', name='inrepo-run', base_commit=base)
    loaded = settings.load(toml_path)
    clone = loop_paths.clone_dir(suite_root, loaded)
    clone.parent.mkdir(parents=True, exist_ok=True)
    git(tmp_path, 'clone', '-q', str(origin), str(clone))

    # Fake proposer writes inside harness/solver.py
    script_dir = tmp_path / '.fake-proposer'
    script_dir.mkdir()
    proposer_script = script_dir / 'propose_inrepo.py'
    proposer_script.write_text(
        'import json, pathlib, sys\n'
        'scratch = pathlib.Path(sys.argv[1])\n'
        'idx = int(sys.argv[2])\n'
        '(scratch / "work/harness/solver.py").write_text(f"VALUE = {idx}\\n", encoding="utf-8")\n'
        'proposal = {\n'
        '    "schema_version": "loop.proposal.v1",\n'
        '    "hypothesis": f"Hypothesis #{idx}",\n'
        '    "category": f"category-{idx}",\n'
        '    "diagnosis": {\n'
        '        "bottleneck_stage": "solve",\n'
        '        "intended_behaviour": "Improve accuracy",\n'
        '        "observed_signal": "index.json Base score is 0.50",\n'
        '        "corrective_edit": f"Set VALUE = {idx}",\n'
        '    },\n'
        '    "change": {"pattern": f"value-{idx}", "description": f"Set VALUE = {idx}"},\n'
        '    "prediction": "accuracy increases",\n'
        '    "quality_guardrails": ["No regressions in cost_per_case"],\n'
        '    "rejection_criterion": "Reject if accuracy stays flat",\n'
        '    "evidence": ["index.json"],\n'
        '    "files": ["harness/solver.py"],\n'
        '    "message": f"feat(harness): try value {idx}",\n'
        '    "differs_from": [],\n'
        '}\n'
        '(scratch / "out/proposal.json").write_text(json.dumps(proposal), encoding="utf-8")\n',
        encoding='utf-8',
    )
    counter = [0]
    from loop import propose

    def fake_launch(slot, scratch, name):
        del slot, name
        counter[0] += 1
        return [sys.executable, str(proposer_script), str(scratch), str(counter[0])]

    monkeypatch.setattr(propose, 'launch', fake_launch)
    monkeypatch.setattr(propose, 'stop', lambda name: None)
    monkeypatch.setattr(looprun, 'ROOT', suite_root)
    monkeypatch.setattr(looprun, 'LOCK', tmp_path / 'locks/loop.lock')
    monkeypatch.setattr(land, 'ROOT', suite_root)
    monkeypatch.setattr(land, 'push', PUSH)
    monkeypatch.setattr(land, 'open_pr', lambda worktree, branch, title, body: 'https://example.invalid/pr/1')

    class _RunAdapter(_RecordingInRepoAdapter):
        def land_winner(self, agent_settings, run_id, iteration, proposal, candidate, scores, out_dir, *, dry_run=False):
            del agent_settings, proposal, candidate, scores, out_dir
            res = land.land(run_id, iteration, loaded=loaded, dry_run=dry_run, root=suite_root, adapter=self)
            self.landings.append((run_id, iteration, dry_run))
            return contract.LandingResult(
                run_id=run_id,
                iteration=iteration,
                branch=str(res['branch']),
                commit=str(res['commit']),
                body_path=str(res['body']),
                title=str(res['title']),
                dry_run=dry_run,
                url=res.get('url'),
            )

    adapter = _RunAdapter(outcomes=['win', 'win', 'win', 'win'], confirm_words=['confirmed'])

    assert looprun.main(['--run', 'r1', '--agent', str(toml_path)], adapter=adapter, root=suite_root) == 0
    folder = loop_paths.agent_paths(suite_root, 'inrepo-run').run_dir('r1')
    entries = ledger.read(folder)
    assert [e['kind'] for e in entries] == ['run-start', 'iteration', 'confirmation', 'landing', 'stop']
    assert ledger._body(entries[-1])['reason'] == 'winner-awaiting-merge'

    # Attempting to resume while winner #1 is unmerged stops immediately without running a second iteration.
    assert looprun.main(['--resume', 'r1', '--agent', str(toml_path)], adapter=adapter, root=suite_root) == 0
    entries_after = ledger.read(folder)
    assert [e['kind'] for e in entries_after] == ['run-start', 'iteration', 'confirmation', 'landing', 'stop', 'stop']
    assert ledger._body(entries_after[-1])['reason'] == 'winner-awaiting-merge'

    # Direct land of a second confirmed winner while #1 is unmerged also refuses (max_unmerged_winners=1).
    ledger.append(
        folder,
        'iteration',
        {
            'iteration': 2,
            'verdict': {'verdict': 'accepted-on-dev', 'reasons': ['gain']},
            'proposal': ledger._body(entries[1])['proposal'],
            'candidate': ledger._body(entries[1])['candidate'],
            'scores': ledger._body(entries[1])['scores'],
        },
        patch='diff\n',
        agent='inrepo-run',
    )
    ledger.append(folder, 'confirmation', {'iteration': 2, 'verdict': 'confirmed'}, agent='inrepo-run')
    with pytest.raises(ValueError, match='max_unmerged_winners=1'):
        land.land('r1', 2, loaded=loaded, dry_run=True, root=suite_root, adapter=adapter)


def test_forced_run_winner_body_starts_with_audit_line_in_repo(in_repo_env, monkeypatch):
    expected_first_line = 'Judge unverified: audit precision by hand before merging.'

    # Clear the fixture's unmerged winner so max_unmerged_winners allows landing the forced run.
    ledger.append(
        in_repo_env.folder,
        'landing',
        {'iteration': 2, 'url': 'https://example.invalid/pr/prior', 'branch': 'loop/prior', 'commit': in_repo_env.scored},
        agent=in_repo_env.loaded.name,
    )
    ledger.append(
        in_repo_env.folder,
        'merge',
        {'iteration': 2, 'url': 'https://example.invalid/pr/prior', 'merge_commit': 'm' * 40},
        agent=in_repo_env.loaded.name,
    )

    folder = in_repo_env.paths.run_dir('run-forced')
    entries = ledger.read(in_repo_env.folder)
    start_body = dict(ledger._body(entries[0]))
    iter2_body = dict(ledger._body(entries[3]))
    iter2_body['iteration'] = 1
    iter2_body['judge_unverified'] = True
    ledger.append(folder, 'run-start', start_body, agent=in_repo_env.loaded.name)
    ledger.append(folder, 'iteration', iter2_body, patch='diff\n', agent=in_repo_env.loaded.name)
    ledger.append(folder, 'confirmation', {'iteration': 1, 'verdict': 'confirmed'}, agent=in_repo_env.loaded.name)

    monkeypatch.setattr(land, 'push', PUSH)
    monkeypatch.setattr(land, 'open_pr', lambda *_: 'https://example.invalid/pr/forced')
    res = land.land('run-forced', 1, loaded=in_repo_env.loaded, dry_run=False, root=in_repo_env.root)
    body_text = Path(res['body']).read_text(encoding='utf-8')
    assert body_text.splitlines()[0] == expected_first_line
    assert ledger._body(ledger.read(folder)[-1])['unverified_judge'] is True


def test_forced_run_winner_body_starts_with_audit_line_review(daydream):
    expected_first_line = 'Judge unverified: audit precision by hand before merging.'

    # Clear the fixture's unmerged winner before starting the forced run.
    ledger.append(
        daydream.folder,
        'landing',
        {'iteration': 2, 'url': 'https://example.invalid/pr/prior', 'branch': 'loop/prior', 'commit': daydream.scored},
    )
    ledger.append(
        daydream.folder,
        'merge',
        {'iteration': 2, 'url': 'https://example.invalid/pr/prior', 'merge_commit': 'm' * 40},
    )

    raw_iter = ledger._body(ledger.read(daydream.folder)[3])
    rev_folder = daydream.root / 'loop-runs/run-rev-forced'
    rev_start = {
        'settings': {name: LOADED[name] for name in (*settings.SETTINGS, *settings.DERIVED)},
        'comparable_slots': LOADED.comparable_slots(),
        'suite_commit': 's' * 40,
        'baseline_commit': daydream.base,
        'baseline_summary_sha256': '0' * 64,
        'forced_weak_judge': True,
    }
    ledger.append(rev_folder, 'run-start', rev_start, agent='review')
    rev_iter = {
        'iteration': 1,
        'verdict': raw_iter['verdict'],
        'proposal': raw_iter['proposal'],
        'candidate': raw_iter['candidate'],
        'scores': raw_iter['scores'],
        'cost': raw_iter['cost'],
        'judge_unverified': True,
        'agent_payload': {'gate': raw_iter['gate']},
    }
    ledger.append(rev_folder, 'iteration', rev_iter, patch='diff\n', agent='review')
    ledger.append(rev_folder, 'confirmation', {'iteration': 1, 'verdict': 'confirmed'}, agent='review')
    rev_res = land.land('run-rev-forced', 1, loaded=LOADED, dry_run=True, root=daydream.root)
    assert Path(rev_res['body']).read_text(encoding='utf-8').splitlines()[0] == expected_first_line


class _CustomDryRunAdapter(_RecordingInRepoAdapter):
    """Top-level adapter outside ``adapters.<slug>`` for testing ``--adapter`` in dry-run output."""


def test_legacy_merged_without_agent_or_adapter_passes_default_review_repo(daydream, monkeypatch):
    review_url = 'https://github.com/existential-birds/daydream/pull/2001'
    ledger.append(
        daydream.folder,
        'landing',
        dict(iteration=2, url=review_url, branch='loop/x', commit=daydream.scored),
    )
    calls: list[tuple[str, str | None]] = []

    def fake_pr_state(pr: str, *, repo: str | None = None):
        calls.append((pr, repo))
        return dict(url=review_url, state='MERGED', merge_commit='m' * 40)

    monkeypatch.setattr(land, 'pr_state', fake_pr_state)
    assert land.main(['--merged', '2001']) == 0
    assert calls == [('2001', 'existential-birds/daydream')]
    assert ledger.read(daydream.folder)[-1]['kind'] == 'merge'

    # Full PR URL without --agent resolves owner/repo from the URL and finds non-review agent ledgers.
    other_url = 'https://github.com/example/other-repo/pull/77'
    other_folder = loop_paths.agent_paths(daydream.root, 'other-agent').run_dir('run-other')
    ledger.append(
        other_folder,
        'run-start',
        {
            'settings': LOADED.effective(),
            'comparable_slots': LOADED.comparable_slots(),
            'suite_commit': 's' * 40,
            'baseline': {'commit': daydream.base, 'build_id': daydream.base},
            'baseline_commit': daydream.base,
            'baseline_summary_sha256': '0' * 64,
        },
        agent='other-agent',
    )
    ledger.append(
        other_folder,
        'iteration',
        {'iteration': 1, 'verdict': {'verdict': 'accepted-on-dev', 'reasons': ['gain']}},
        agent='other-agent',
    )
    ledger.append(other_folder, 'confirmation', {'iteration': 1, 'verdict': 'confirmed'}, agent='other-agent')
    ledger.append(
        other_folder,
        'landing',
        {'iteration': 1, 'url': other_url, 'branch': 'loop/improve-prompt', 'commit': daydream.scored},
        agent='other-agent',
    )
    calls.clear()

    def fake_other_pr_state(pr: str, *, repo: str | None = None):
        calls.append((pr, repo))
        return dict(url=other_url, state='MERGED', merge_commit='n' * 40)

    monkeypatch.setattr(land, 'pr_state', fake_other_pr_state)
    assert land.main(['--merged', other_url]) == 0
    assert calls == [(other_url, 'example/other-repo')]
    assert ledger.read(other_folder)[-1]['kind'] == 'merge'


def test_open_pr_uses_origin_head_base_branch_when_origin_main_absent(git, tmp_path, monkeypatch):
    origin, work, root = tmp_path / 'origin.git', tmp_path / 'work', tmp_path / 'suite'
    git(tmp_path, 'init', '-q', '--bare', '-b', 'master', str(origin))
    git(tmp_path, 'init', '-q', '-b', 'master', str(work))
    base = commit(
        git,
        work,
        {'README.md': 'Master repo\n', 'harness/agent.py': 'PROMPT = "base"\n'},
    )
    git(work, 'remote', 'add', 'origin', str(origin))
    git(work, 'push', '-q', 'origin', 'master')

    root.mkdir()
    toml_path = _write_in_repo_toml(root / 'inrepo.toml', name='master-agent', base_commit=base)
    loaded = settings.load(toml_path)
    clone = loop_paths.clone_dir(root, loaded)
    clone.parent.mkdir(parents=True, exist_ok=True)
    git(tmp_path, 'clone', '-q', str(origin), str(clone))
    git(clone, 'checkout', '-q', '-b', 'loop/run-m/1')
    scored = commit(git, clone, {'harness/agent.py': 'PROMPT = "better"\n'})
    git(clone, 'checkout', '-q', '--detach', base)

    folder = loop_paths.agent_paths(root, loaded.name).run_dir('run-m')
    ledger.append(
        folder,
        'run-start',
        {
            'settings': loaded.effective(),
            'comparable_slots': loaded.comparable_slots(),
            'suite_commit': 's' * 40,
            'baseline': {'commit': base, 'build_id': base},
            'baseline_commit': base,
            'baseline_summary_sha256': '0' * 64,
        },
        agent=loaded.name,
    )
    ledger.append(
        folder,
        'iteration',
        {
            'iteration': 1,
            'verdict': {'verdict': 'accepted-on-dev', 'reasons': ['gain']},
            'proposal': {
                'schema_version': contract.SCHEMA_VERSIONS['proposal'],
                'hypothesis': 'Improve prompt.',
                'category': 'prompt_clarity',
                'diagnosis': {
                    'bottleneck_stage': 'solve',
                    'intended_behaviour': 'Emit solution.',
                    'observed_signal': 'ev:case-1 failed.',
                    'corrective_edit': 'Update prompt.',
                },
                'change': {'pattern': 'master-win', 'description': 'Update prompt.'},
                'prediction': 'Accuracy rises.',
                'quality_guardrails': ['Cost holds.'],
                'rejection_criterion': 'No gain.',
                'evidence': ['ev:case-1'],
                'files': ['harness/agent.py'],
                'message': 'feat(harness): update prompt',
                'differs_from': [],
            },
            'candidate': {'commit': scored, 'patch_id': 'p' * 40, 'baseline': base, 'branch': 'loop/run-m/1'},
            'scores': _fake_accuracy_scores(loaded),
            'cost': {'trials': 4, 'cost_usd_equiv': 2.0, 'wall_seconds': 60.0},
        },
        patch='diff\n',
        agent=loaded.name,
    )
    ledger.append(folder, 'confirmation', {'iteration': 1, 'verdict': 'confirmed'}, agent=loaded.name)

    opened: list[tuple[str | None, str]] = []
    monkeypatch.setattr(land, 'push', PUSH)

    def fake_open_pr(worktree, branch, title, body_path, *, repo=None, base_branch='main'):
        opened.append((repo, base_branch))
        return 'https://github.com/example/master-repo/pull/12'

    monkeypatch.setattr(land, 'open_pr', fake_open_pr)
    res = land.land('run-m', 1, loaded=loaded, dry_run=False, root=root)
    assert res['url'] == 'https://github.com/example/master-repo/pull/12'
    assert opened == [(None, 'master')]


def test_review_adapter_pin_gap_passes_self_under_custom_agent_name(daydream, tmp_path):
    from adapters.review.adapter import ReviewAdapter

    custom_loaded = settings.load(name='custom-review', **DERIVED)
    paths = loop_paths.agent_paths(daydream.root, 'custom-review')
    folder = paths.run_dir('run-0')
    url = 'https://github.com/existential-birds/daydream/pull/2001'
    raw_iter = ledger._body(ledger.read(daydream.folder)[3])
    v2_start = {
        'settings': {name: LOADED[name] for name in (*settings.SETTINGS, *settings.DERIVED)},
        'comparable_slots': LOADED.comparable_slots(),
        'suite_commit': 's' * 40,
        'baseline_commit': 'b' * 40,
        'baseline_summary_sha256': '0' * 64,
    }
    ledger.append(folder, 'run-start', v2_start, agent='custom-review')
    v2_iter = {
        'iteration': 2,
        'verdict': raw_iter['verdict'],
        'proposal': raw_iter['proposal'],
        'candidate': raw_iter['candidate'],
        'scores': raw_iter['scores'],
        'cost': raw_iter['cost'],
        'agent_payload': {'gate': raw_iter['gate']},
    }
    ledger.append(folder, 'iteration', v2_iter, patch='diff\n', agent='custom-review')
    ledger.append(folder, 'confirmation', {'iteration': 2, 'verdict': 'confirmed'}, agent='custom-review')
    ledger.append(folder, 'landing', {'iteration': 2, 'url': url, 'branch': 'loop/x', 'commit': 'c' * 40},
                  agent='custom-review')
    ledger.append(folder, 'merge', {'iteration': 2, 'url': url, 'merge_commit': 'm' * 40}, agent='custom-review')

    summary_path = tmp_path / 'summary.json'
    summary_path.write_text(json.dumps(summary([BASE] * 10)), encoding='utf-8')

    seen_calls: list[str] = []
    new_pin = 'f' * 40

    class _CustomReviewAdapter(ReviewAdapter):
        def baseline_build(self, agent_settings):
            seen_calls.append(agent_settings.name)
            return contract.BuildResult(
                build_id='pinned',
                commit=new_pin,
                harness_layout=agent_settings.harness.layout,
                artifacts=(),
            )

    text = _CustomReviewAdapter().pin_gap(summary_path, custom_loaded.agent, daydream.root)
    assert seen_calls == ['custom-review']
    assert text is not None and f'The new pin {new_pin}' in text and 'larger than the noise margin' in text


def test_dry_run_follow_up_command_includes_agent_and_adapter(in_repo_env, capsys):
    code = loop_cli.main(
        ['land', '--agent', str(in_repo_env.toml), '--run', 'run-inrepo', '--iteration', '2', '--dry-run']
    )
    assert code == 0
    err = capsys.readouterr().err
    assert f'python -m loop land --agent {in_repo_env.toml} --run run-inrepo --iteration 2' in err

    code = loop_cli.main(
        [
            'land',
            '--agent',
            str(in_repo_env.toml),
            '--adapter',
            f'{_CustomDryRunAdapter.__module__}:{_CustomDryRunAdapter.__name__}',
            '--run',
            'run-inrepo',
            '--iteration',
            '2',
            '--dry-run',
        ]
    )
    assert code == 0
    err = capsys.readouterr().err
    assert (
        f'python -m loop land --agent {in_repo_env.toml} '
        f'--adapter {_CustomDryRunAdapter.__module__}:{_CustomDryRunAdapter.__name__} '
        '--run run-inrepo --iteration 2'
    ) in err


