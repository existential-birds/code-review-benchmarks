"""loop.land and adapters.review.land on stand-in repositories with the real Git.

Signing goes through a stand-in ``gpg.program``, pushing goes to the local bare origin, and
``gh`` is a stand-in that records its arguments. Nothing reaches a network remote.
"""
import hashlib
import json
import os
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

from adapters.review import land as review_land
from adapters.review.adapter import ReviewAdapter
from loop import __main__ as loop_cli, contract, decide, guard, land, ledger, paths as loop_paths, run as looprun, sets, settings
from real_git import commit
from test_loop_decide import BASE, WIN, summary
from test_loop_general import FakeAgentAdapter

REPO = Path(__file__).resolve().parents[1]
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
# A stand-in gpg: it signs, and when Git asks it to verify, it reports a good signature from a trusted key.
SIGNER = ('#!/bin/sh\n'
          'case " $* " in *" --verify "*) cat >/dev/null 2>&1\n'
          '  printf \'[GNUPG:] GOODSIG K Person\\n[GNUPG:] VALIDSIG K\\n[GNUPG:] TRUST_ULTIMATE 0 pgp\\n\'\n'
          '  exit 0;; esac\n'
          'cat >/dev/null\nprintf \'[GNUPG:] SIG_CREATED D 1 8 00 0 K\\n\' >&2\n'
          'printf -- \'-----BEGIN PGP SIGNATURE-----\\n\\nc3R1Yg==\\n-----END PGP SIGNATURE-----\\n\'\n')


PR = 'https://github.com/existential-birds/daydream/pull/2001'
GH = f'''#!{sys.executable}
import json, pathlib, sys
folder = pathlib.Path(__file__).parent
with (folder / 'calls').open('a') as calls:
    calls.write(json.dumps(sys.argv[1:]) + '\\n')
print((folder / 'answer').read_text())
'''


@pytest.fixture
def gh(tmp_path, monkeypatch):
    """A stand-in gh first on PATH, which fails until it is given an answer to print."""
    folder = tmp_path / 'gh'
    folder.mkdir()
    (folder / 'gh').write_text(GH)
    (folder / 'gh').chmod(0o755)
    monkeypatch.setenv('PATH', f'{folder}{os.pathsep}{os.environ["PATH"]}')
    calls = folder / 'calls'
    return SimpleNamespace(
        opens=lambda url: (folder / 'answer').write_text(f'Creating pull request\n{url}\n'),
        shows=lambda url, state='MERGED': (folder / 'answer').write_text(json.dumps(
            dict(url=url, state=state, mergeCommit=dict(oid='m' * 40) if state == 'MERGED' else None))),
        calls=lambda: [json.loads(line) for line in calls.read_text().splitlines()] if calls.exists() else [])


def scores():
    """Real loop.decide results, as loop.iterate records them."""
    climb = decide.decide(summary([BASE] * 10), summary([WIN] * 10, cost=2.6), 'climb', LOADED)
    check = decide.decide(summary([BASE] * 10), summary([WIN] * 9 + [BASE]), 'check', LOADED)
    return dict(climb=climb, check=check)


@pytest.fixture
def daydream(git, gh, tmp_path, monkeypatch):
    """A Daydream origin, the loop's clone with the scored commit, and a run whose iteration 2 is confirmed."""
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

    def record(kind, fields, patch=None):
        return ledger.append(folder, kind, fields, patch=patch, agent='review')
    # auto_open_pr governs only what loop.run does by itself: a person's landing never depends on it.
    record('run-start', dict(settings=LOADED.effective() | dict(auto_open_pr=False), slots=LOADED.comparable_slots(),
                             suite_commit='s' * 40, baseline_commit=base, baseline_summary_sha256='0' * 64))
    record('iteration', dict(iteration=1, verdict=dict(verdict='accepted-on-dev', reasons=[])))
    record('confirmation', dict(iteration=1, verdict='not-confirmed'))
    proposal = dict(hypothesis='Restating open questions keeps handoffs from losing findings.',
                    category='handoff_loss', change=dict(pattern='restate-open-questions', description=DESCRIPTION),
                    prediction='Recall rises.', rejection_criterion='No gain in grounded F1.',
                    quality_guardrails=['Precision holds.'], evidence=['labels.jsonl#L4', 'cases/case-1.json'],
                    files=['daydream/review.py'])
    record('iteration', dict(
        iteration=2, verdict=dict(verdict='accepted-on-dev', reasons=['gain']), proposal=proposal,
        candidate=dict(commit=scored, patch_id='p' * 40, baseline=base, branch='loop/run-a/2',
                       diff=dict(files=1, lines=2), build='build.json', wheel_sha256='w' * 64),
        agent_payload=dict(gate=dict(command='make check', returncode=0, timed_out=False, seconds=81.5, output_tail='')),
        scores=scores(), cost=dict(trials=60, cost_usd_equiv=151.25, reviewer_seconds=7200, wall_seconds=10800)),
        patch='diff\n')
    record('confirmation', dict(iteration=2, verdict='confirmed'))
    (root / 'confirmations' / scored).mkdir(parents=True)
    (root / 'confirmations' / scored / 'result.json').write_text(json.dumps(HELD_OUT))

    checked = []
    monkeypatch.setattr(guard, 'benchmark_names', lambda *_, **__: {'held-out-case-7', 'owner/repo'})

    def check(worktree, base, commit, loaded, names):
        checked.append((base, commit))
        return dict(accepted=True, commit=commit, gate=dict(returncode=0, seconds=90.0), refusals=[])
    monkeypatch.setattr(guard, 'check', check)
    monkeypatch.setattr(land, 'ROOT', root)
    return SimpleNamespace(git=git, origin=origin, work=work, root=root, clone=clone, base=base, scored=scored,
                           folder=folder, record=record, checked=checked)


def upstream(daydream, files):
    """A commit to Daydream's main after the baseline."""
    commit(daydream.git, daydream.work, files)
    daydream.git(daydream.work, 'push', '-q', 'origin', 'main')
    return daydream.git(daydream.work, 'rev-parse', 'HEAD')


def last(folder):
    """The kind and fields of the ledger's last entry."""
    entry = ledger.read(folder)[-1]
    return entry['kind'], ledger._body(entry)


def rows(text):
    """The cells of every table row of a body, by the row's first two cells."""
    cells = [[cell.strip() for cell in line.strip('|').split('|')] for line in text.splitlines() if line.startswith('|')]
    return {(row[0], row[1]): row[2:] for row in reversed(cells)}


def test_a_dry_run_writes_an_unsigned_branch_and_a_body_with_the_dev_numbers_and_no_held_out_one(daydream, gh):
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
    assert (daydream.folder / 'ledger.jsonl').read_bytes() == before and daydream.checked == [] == gh.calls()

    text = Path(result['body']).read_text()
    climb, check = (rows(part) for part in text.split('**Check set**'))
    assert climb['baseline', 'mean'] == ['0.5000'] * 3 + ['0.6667'] * 3 + ['2.5000', '60.0000']
    assert climb['candidate', 'mean'] == [
        '0.5000', '1.0000', '0.6667', '0.6667', '1.0000', '0.8000', '2.6000', '60.0000']
    assert check['candidate', '3'][:3] == ['0.5000', '0.9500', '0.6552']
    # Each guard's baseline, candidate, limit and result.
    assert climb['cost_per_case', '2.5000'] == ['2.6000', '3.1250', 'yes']
    assert ('grounded F1 gain of +0.1667 on the climb set (threshold 0.0327) and +0.1552 on the check set. '
            'Confirmed on the held-out split.') in text
    ledger_line = (daydream.folder / 'ledger.jsonl').read_bytes().split(b'\n')[3]
    for expected in ('Restating open questions keeps handoffs from losing findings.', '`labels.jsonl#L4`', 's' * 40,
                     'judge `openai/gpt-6.1-sol`', 'w' * 64, hashlib.sha256(ledger_line).hexdigest(),
                     f'--candidate {daydream.scored}', 'python -m loop replay --agent adapters/review/agent.toml run-a',
                     '151.2500 USD-equivalent'):
        assert expected in text
    assert '0.6123' not in text and 'held-out-case-7' not in text and '<!--' not in text
    # Unsigned, so the body claims no signature.
    assert f'the scored commit `{daydream.scored}` with the changelog line added;' in text and 'signature' not in text
    # The checklist: answered with evidence, or N/A with a reason, every item kept.
    assert '- [x] Repository PR template followed' in text
    assert '- [x] Root and workflow gate `make check` completed successfully' in text
    assert f'clean clone of `{daydream.scored}` in 81.5 seconds' in text
    assert review_land.answer('`make check` completed', dict(gate=False)).startswith('- [ ] ')
    assert '(N/A if no test files changed) N/A: no test files changed' in text
    assert '- [ ] Documentation updated (if applicable) (for a person' in text
    assert '- [x] Semantic Versioning' in text and 'a patch release under 0.y.z' in text
    assert '- [x] Notable changes recorded' in text and f'added under `[Unreleased]` → `Changed`: {DESCRIPTION}' in text

    # A second dry run starts the branch again.
    assert land.land('run-a', 2, loaded=LOADED, dry_run=True, root=daydream.root)['branch'] == result['branch']


def test_main_moved_runs_the_guard_and_gate_again_and_the_body_says_so(daydream, monkeypatch):
    main = upstream(daydream, {'README.md': 'Daydream, moved on\n'})
    result = land.land('run-a', 2, loaded=LOADED, dry_run=True, root=daydream.root)
    assert daydream.git(daydream.clone, 'rev-parse', f'{result["commit"]}^') == main
    rebased = daydream.checked[0][1]
    assert daydream.checked == [(main, rebased)] and rebased != daydream.scored
    text = Path(result['body']).read_text()
    assert f'The scored commit `{daydream.scored}` and the proposed commit `{result["commit"]}` differ by a rebase' in text
    assert f'clean clone of `{rebased}` in 90.0 seconds' in text
    assert '- [x] Root and workflow gate `make check` completed successfully' in text
    # What the rebased change breaks stops it for a person.
    monkeypatch.setattr(guard, 'check', lambda *_: dict(accepted=False, refusals=[dict(check='gate', detail='exited 2')]))
    with pytest.raises(land.Stop, match='the guard refused it: gate: exited 2'):
        land.land('run-a', 2, loaded=LOADED, dry_run=True, root=daydream.root)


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
def test_an_iteration_not_confirmed_is_never_landed(daydream, gh, n, why):
    if n == 3:
        daydream.record('iteration', dict(iteration=3, verdict=dict(verdict='accepted-on-dev', reasons=[])))
    with pytest.raises(ValueError, match=why):
        land.land('run-a', n, loaded=LOADED, dry_run=True, root=daydream.root)
    assert land.main(['--run', 'run-a', '--iteration', str(n)]) == 2
    assert not (daydream.root / land.WORKTREES).exists() and gh.calls() == []


def test_a_changelog_line_naming_a_review_case_stops_for_a_person(daydream, monkeypatch):
    monkeypatch.setattr(guard, 'benchmark_names', lambda *_, **__: {'open'})
    with pytest.raises(land.Stop, match='would name a benchmark or a review case'):
        land.land('run-a', 2, loaded=LOADED, dry_run=True, root=daydream.root)


def test_landing_pushes_a_signed_commit_with_hooks_opens_a_draft_and_records_its_url(daydream, gh, capsys):
    hook = daydream.clone / '.git/hooks/pre-push'
    hook.write_text('#!/bin/sh\ntouch "$(git rev-parse --git-common-dir)/pushed"\n'.replace('git ', f'{guard.GIT} '))
    hook.chmod(0o755)
    gh.opens(PR)
    assert land.main(['--run', 'run-a', '--iteration', '2']) == 0
    result = json.loads(capsys.readouterr().out)
    assert result['url'] == PR and not result['dry_run']
    assert daydream.git(daydream.origin, 'rev-parse', result['branch']) == result['commit']
    assert 'gpgsig ' in daydream.git(daydream.clone, 'cat-file', 'commit', result['commit'])
    assert (daydream.clone / '.git/pushed').exists()
    assert gh.calls() == [['pr', 'create', '--draft', '--repo', 'existential-birds/daydream', '--base', 'main',
                           '--head', result['branch'], '--title', 'Change', '--body-file', result['body']]]
    assert 'with the changelog line and the signature added' in Path(result['body']).read_text()
    assert last(daydream.folder) == (
        'landing', dict(iteration=2, url=PR, branch=result['branch'], commit=result['commit']))
    with pytest.raises(ValueError, match='already landed'):
        land.land('run-a', 2, loaded=LOADED, dry_run=True, root=daydream.root)


def test_merged_records_the_merge_and_clears_the_winner(daydream, gh):
    daydream.record('landing', dict(iteration=2, url=PR, branch='loop/x', commit=daydream.scored))
    assert looprun.due(ledger.read(daydream.folder), LOADED, looprun.now())[0] == 'winner-awaiting-merge'
    gh.shows(PR, 'OPEN')
    # A bare number is one of Daydream's.
    assert land.main(['--merged', '2001']) == 1
    assert gh.calls()[0][:5] == ['pr', 'view', '2001', '--repo', 'existential-birds/daydream']
    assert last(daydream.folder)[0] == 'landing'
    gh.shows(PR)
    assert land.main(['--merged', PR]) == 0
    assert last(daydream.folder) == ('merge', dict(iteration=2, url=PR, merge_commit='m' * 40))
    # Merged, the winner no longer holds the run; the run ends, since its baseline is now stale.
    assert looprun.due(ledger.read(daydream.folder), LOADED, looprun.now())[0] == 'winner-merged'


def test_bump_prepares_the_pin_change_on_a_branch_and_runs_nothing(git, tmp_path, monkeypatch, capsys):
    root = tmp_path / 'suite'
    git(tmp_path, 'init', '-q', '-b', 'main', str(root))
    pin = json.loads((REPO / review_land.PIN).read_text())
    template = (REPO / review_land.SUITE_TEMPLATE).read_text()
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
    # Nothing ran, so no item is checked and every result is left to fill in.
    assert '- [ ] Ran the relevant documented repository checks' in body and '`make test` — [result]' in body
    assert '- [x]' not in body
    # The pilot is a climb-set case on the dev split; no held-out case is scored for a bump.
    steps = json.loads(capsys.readouterr().out)['steps']
    assert steps[-1].startswith('gh pr create --draft ')
    [pilot] = [step for step in steps if '--task' in step]
    assert pilot.endswith(f'--split dev --task {sets.read(sets.CLIMB)[0]}')


def test_the_first_run_on_a_new_pin_reports_a_gap_beyond_the_noise(daydream, tmp_path):
    daydream.record('landing', dict(iteration=2, url=PR, branch='loop/x', commit=daydream.scored))
    daydream.record('merge', dict(iteration=2, url=PR, merge_commit='m' * 40))
    winner = ledger._body(ledger.read(daydream.folder)[3])['scores']['climb']['candidate']['mean']['grounded_f1']
    path = tmp_path / 'summary.json'
    # The new pin scores as the winner did: within the noise.
    path.write_text(json.dumps(summary([WIN] * 10)))
    gap = land.pin_gap(path, LOADED, root=daydream.root, pin='n' * 40)
    assert gap['winner_mean'] == winner and gap['gap'] == pytest.approx(0) and not gap['beyond_noise']
    assert 'within the noise margin' in land.gap_text(gap)
    # Scoring as the old baseline did is a gap larger than the noise. The pin comes from the adapter's own build.
    path.write_text(json.dumps(summary([BASE] * 10)))

    class NewPin(ReviewAdapter):
        def baseline_build(self, agent_settings):
            return contract.BuildResult(build_id='pinned', commit='f' * 40, harness_layout='external_repo', artifacts=())

    text = NewPin().pin_gap(path, LOADED.agent, daydream.root)
    assert f'The new pin {"f" * 40} scores' in text and f'a gap of {0.5 - winner:+.4f}, larger than the noise' in text
    # Only the first run on the pin: one that already started on it, or on the old pin, compares nothing.
    assert land.pin_gap(path, LOADED, root=daydream.root, pin=daydream.base) is None


def _accuracy_scores(loaded):
    """Real loop.decide results for a gain of 0.3 on climb and 0.25 on check."""
    def rounds(split, value):
        metrics = dict(accuracy=value, cost_per_case=1.0, output_length=10.0, unfinished=0.0)
        return dict(schema_version=contract.SCHEMA_VERSIONS['round_summary'], agent=loaded.name, split=split,
                    build_id='build', comparable_slots=loaded.comparable_slots(),
                    corpus_version=loaded.splits.corpus_version,
                    rounds=[dict(round_number=number, metrics=metrics) for number in (1, 2)],
                    cases={'case-1': [dict(accuracy=value)] * 2, 'case-2': [dict(accuracy=value)] * 2})
    return {split: decide.decide(rounds(split, .5), rounds(split, candidate), split, loaded)
            for split, candidate in (('climb', .8), ('check', .75))}


class RecheckAdapter(FakeAgentAdapter):
    """Records what is checked again, and refuses at the stage it is told to."""

    def __init__(self, refuses=None):
        super().__init__()
        self.refuses, self.ran = refuses, []

    def validate_candidate(self, agent_settings, worktree, base_commit, candidate_commit, smoke_case=None):
        self.ran.append(('validate', base_commit, candidate_commit))
        refusals = (contract.ValidationRefusal(check='static', detail='broken'),) if self.refuses == 'validate' else ()
        return contract.ValidationResult(accepted=not refusals, refusals=refusals)

    def run_round(self, agent_settings, build, cases, split, round_number, out_dir):
        self.ran.append((split, build.commit, list(cases)))
        return [] if self.refuses == 'smoke' else super().run_round(
            agent_settings, build, cases, split, round_number, out_dir)


@pytest.fixture
def in_repo(git, gh, tmp_path, monkeypatch, request):
    """An agent whose harness is a folder of its own repository, with iteration 2 confirmed. The repository's
    default branch is main unless the test's parameter names another."""
    branch = getattr(request, 'param', 'main')
    origin, work, root = tmp_path / 'origin.git', tmp_path / 'work', tmp_path / 'suite'
    git(tmp_path, 'init', '-q', '--bare', '-b', branch, str(origin))
    git(tmp_path, 'init', '-q', '-b', branch, str(work))
    prompt = 'adapters/toy/harness/prompt.md'
    base = commit(git, work, {'README.md': 'In-repo harness\n', prompt: 'Base\n'})
    git(work, 'remote', 'add', 'origin', str(origin))
    git(work, 'push', '-q', 'origin', branch)

    # The toy agent's settings under a name with no adapter of its own.
    root.mkdir()
    toml = root / 'inrepo.toml'
    toml.write_text((REPO / 'adapters/toy/agent.toml').read_text().replace('name = "toy"', 'name = "inrepo-agent"'))
    loaded = settings.load(toml, **{'sigma': 0.02, 'rounds': 2, 'incomplete_margin': 0.5,
                                    'harness.baseline_commit': base})
    clone = loop_paths.clone_dir(root, loaded)
    clone.parent.mkdir(parents=True)
    git(tmp_path, 'clone', '-q', str(origin), str(clone))
    git(clone, 'checkout', '-q', '-b', 'loop/run-inrepo/2')
    scored = commit(git, clone, {prompt: 'Improved\n'})
    git(clone, 'checkout', '-q', '--detach', base)

    paths = loop_paths.agent_paths(root, loaded.name)

    def record(kind, fields, patch=None, run='run-inrepo'):
        return ledger.append(paths.run_dir(run), kind, fields, patch=patch, agent=loaded.name)
    start = dict(settings=loaded.effective(), comparable_slots=loaded.comparable_slots(), suite_commit='s' * 40,
                 baseline_commit=base, baseline_summary_sha256='0' * 64)
    winner = dict(
        iteration=2, verdict=dict(verdict='accepted-on-dev', reasons=['gain']),
        proposal=dict(hypothesis='Prompt improvement boosts accuracy.', category='prompt_clarity',
                      change=dict(pattern='improve-prompt', description='Clarify prompt instructions.'),
                      prediction='Accuracy increases.', rejection_criterion='No gain in accuracy.',
                      quality_guardrails=['Cost holds.'], evidence=['index.json'], files=[prompt]),
        candidate=dict(commit=scored, patch_id='p' * 40, baseline=base, branch='loop/run-inrepo/2', build_id=scored),
        scores=_accuracy_scores(loaded), cost=dict(trials=8, cost_usd_equiv=4.0, wall_seconds=360.0))
    record('run-start', start)
    record('iteration', dict(iteration=1, verdict=dict(verdict='rejected', reasons=['no gain'])))
    record('iteration', winner, patch='diff\n')
    record('confirmation', dict(iteration=2, verdict='confirmed'))
    # Private held-out results, which must never reach the body.
    private = paths.confirmations_dir / scored
    private.mkdir(parents=True)
    (private / 'result.json').write_text(json.dumps(dict(accuracy=0.987654, cases=['secret-holdout-case-42'])))
    monkeypatch.setattr(land, 'ROOT', root)
    return SimpleNamespace(git=git, origin=origin, work=work, root=root, toml=toml, loaded=loaded, clone=clone, base=base,
                           scored=scored, folder=paths.run_dir('run-inrepo'), record=record, start=start, winner=winner)


def test_in_repo_dir_dry_run_writes_branch_and_body_without_held_out_numbers(in_repo, gh, capsys):
    before = (in_repo.folder / 'ledger.jsonl').read_bytes()
    command = ['land', '--agent', str(in_repo.toml), '--run', 'run-inrepo', '--iteration', '2', '--dry-run']
    assert loop_cli.main(command) == 0
    assert f'python -m loop land --agent {in_repo.toml} --run run-inrepo --iteration 2' in capsys.readouterr().err
    branch = 'loop/improve-prompt'
    assert in_repo.git(in_repo.clone, 'rev-parse', branch) == in_repo.scored
    assert in_repo.git(in_repo.origin, 'branch', '--list', branch) == '' and gh.calls() == []
    assert (in_repo.folder / 'ledger.jsonl').read_bytes() == before

    text = (in_repo.folder / 'land/2.md').read_text()
    assert 'Kept on dev with a `accuracy` gain of +0.3000 on the climb set' in text
    assert 'and +0.2500 on the check set. Confirmed on the held-out split.' in text
    assert 'moves the baseline directly' in text
    assert 'python -m loop replay --agent inrepo.toml run-inrepo' in text
    assert '0.987654' not in text and 'secret-holdout-case-42' not in text

    # The command to land it repeats an adapter given by name.
    adapter = f'{FakeAgentAdapter.__module__}:{FakeAgentAdapter.__name__}'
    assert loop_cli.main([*command, '--adapter', adapter]) == 0
    assert f'--agent {in_repo.toml} --adapter {adapter} --run run-inrepo --iteration 2' in capsys.readouterr().err


def test_in_repo_dir_main_moved_reruns_validate_build_and_smoke(in_repo):
    moved = upstream(in_repo, {'README.md': 'Moved on\n'})

    def landed(adapter):
        return land.land('run-inrepo', 2, loaded=in_repo.loaded, dry_run=True, root=in_repo.root, adapter=adapter)
    adapter = RecheckAdapter()
    result = landed(adapter)
    assert in_repo.git(in_repo.clone, 'rev-parse', f'{result["commit"]}^') == moved
    assert adapter.ran == [('validate', moved, result['commit']), ('smoke', result['commit'], ['toy-climb-01'])]
    assert adapter.builds == [result['commit']]
    assert 'guard, validate, and smoke passed again' in Path(result['body']).read_text()
    for stage in ('validate', 'smoke'):
        with pytest.raises(land.Stop, match=f'the {stage} refused it'):
            landed(RecheckAdapter(refuses=stage))


@pytest.mark.parametrize('in_repo, base_branch', [('main', 'main'), ('master', 'master')], indirect=['in_repo'])
def test_in_repo_dir_lands_on_the_default_branch_records_the_merge_and_has_no_pin(in_repo, gh, base_branch, capsys):
    url = 'https://github.com/example/repo/pull/77'
    agent = ['land', '--agent', str(in_repo.toml)]
    gh.opens(url)
    assert loop_cli.main([*agent, '--run', 'run-inrepo', '--iteration', '2']) == 0
    assert in_repo.git(in_repo.origin, 'rev-parse', 'loop/improve-prompt') == in_repo.scored
    [opened] = gh.calls()
    assert opened[:5] == ['pr', 'create', '--draft', '--base', base_branch]
    assert last(in_repo.folder) == (
        'landing', dict(iteration=2, url=url, branch='loop/improve-prompt', commit=in_repo.scored))
    gh.shows(url)
    # Without --agent, the URL alone finds the repository and the agent's run.
    assert land.main(['--merged', url]) == 0
    assert gh.calls()[-1][:5] == ['pr', 'view', url, '--repo', 'example/repo']
    assert last(in_repo.folder) == ('merge', dict(iteration=2, url=url, merge_commit='m' * 40))
    capsys.readouterr()
    assert loop_cli.main([*agent, '--bump', 'v1.0.0']) == 2 and 'there is no pin to bump' in capsys.readouterr().err


@pytest.mark.parametrize('forced', ['run-start', 'iteration'])
def test_a_forced_runs_winner_waits_for_the_unmerged_one_and_its_body_starts_with_the_audit_line(in_repo, gh, forced):
    start, winner = dict(in_repo.start), dict(in_repo.winner, iteration=1)
    if forced == 'run-start':
        start['forced_weak_judge'] = True
    else:
        winner['judge_unverified'] = True
    in_repo.record('run-start', start, run='run-forced')
    in_repo.record('iteration', winner, patch='diff\n', run='run-forced')
    in_repo.record('confirmation', dict(iteration=1, verdict='confirmed'), run='run-forced')

    def landed():
        return land.land('run-forced', 1, loaded=in_repo.loaded, root=in_repo.root)
    with pytest.raises(ValueError, match='max_unmerged_winners=1'):
        landed()
    in_repo.record('landing', dict(iteration=2, url='https://example.invalid/pr/1', branch='b', commit=in_repo.scored))
    in_repo.record('merge', dict(iteration=2, url='https://example.invalid/pr/1', merge_commit='m' * 40))
    gh.opens('https://example.invalid/pr/2')
    result = landed()
    assert Path(result['body']).read_text().startswith('Judge unverified: audit precision by hand before merging.\n')
    assert last(in_repo.folder.with_name('run-forced'))[1]['unverified_judge'] is True
