"""loop.iterate with ReviewAdapter and stand-ins for harbor subprocess, proposer, guard, and build.

The worktree, its commit and the patch are Git's, so the stand-in proposer commits
with the real Git through the conftest's ``git`` fixture. The stand-in harbor run
writes job folders with Harbor's own models, as in test_loop_rounds.py: the pinned
build scores as the baseline, and a candidate's rounds follow a plan.
"""
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
from types import SimpleNamespace

import pytest

from adapters.review import ReviewAdapter, rounds as review_rounds, slots as review_slots
from benchmarks.daydream import build
from loop import contract, guard, iterate, ledger, propose, rounds, sets, settings
from real_git import commit
from stand_in_build import stand_in_wheels
from test_loop_decide import BASE, WIN
from test_loop_rounds import workspace, write_job  # noqa: F401 (workspace is a fixture)
from test_propose import proposal

PIN = build.BUILD['source_commit']
LIMITS = {
    'sigma': 0.02,
    'rounds': 2,
    'precision_margin': 0.03,
    'wrong_findings_margin': 0.2,
    'incomplete_margin': 0.5,
    'splits.climb_cases': ['case-a', 'case-b'],
    'splits.check_cases': ['case-b', 'case-a'],
    'harness.smoke_case': 'case-a',
}
# What a candidate round's trials score: as well as the baseline, better, or not at all.
REWARDS = {'base': BASE, 'win': WIN, 'fail': None}
REFUSAL = dict(check='benchmark', detail='daydream/config.py:1 names a review case or its repository')


def candidate_folder(root: Path, commit: str) -> Path:
    """A candidate build as ``build --candidate`` leaves it, beside its build.json."""
    folder = root / '.cache/daydream-candidates' / commit
    folder.mkdir(parents=True)
    identity = stand_in_wheels(folder, '0.38.0', f'Summary: {commit}\n')
    (folder / build.LOCK_NAME).write_text('candidate-dependency==1.0 --hash=sha256:' + '1' * 64 + '\n')
    (folder / 'build.json').write_text(json.dumps({
        'source_commit': commit, 'version': '0.38.0', **identity, 'codex_cli': build.BUILD['codex_cli'],
        'pi_cli': build.BUILD['pi_cli'], 'candidate': True}))
    return folder / 'build.json'


@pytest.fixture
def loop(workspace, git, monkeypatch):  # noqa: F811
    """A run whose baseline's climb rounds are scored, and a function running one iteration."""
    root = workspace
    (root / 'check.txt').write_text('# check\ncase-b\ncase-a\n')
    monkeypatch.setattr(sets, 'CLIMB', root / 'cases.txt')
    monkeypatch.setattr(sets, 'CHECK', root / 'check.txt')
    clone = root / iterate.CLONE
    clone.mkdir(parents=True)
    git(clone, 'init', '-q', '-b', 'main')
    base = commit(git, clone, {'daydream/config.py': 'EFFORT = "medium"\n'})
    done = SimpleNamespace(plan=[], jobs=[], packs=[], builds=[], root=root, clone=clone, base=base)

    def harbor(command, check=False):
        del check
        job = command[command.index('--job-name') + 1]
        catalog = Path(command[command.index('-p') + 1])
        jobs_out = Path(command[command.index('-o') + 1])
        listing = json.loads((catalog / 'catalog.json').read_text())
        side = listing['daydream']['source_commit']
        if job == 'smoke':
            write_job(jobs_out / job, catalog, {case: REWARDS['win'] for case in listing['tasks']}, build=side)
            return SimpleNamespace(returncode=0)
        outcome = 'base' if side == PIN else done.plan.pop(0)
        done.jobs.append(job)
        if outcome == 'interrupt':
            raise KeyboardInterrupt
        write_job(jobs_out / job, catalog, {case: REWARDS[outcome] for case in listing['tasks']}, build=side)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(
        ReviewAdapter,
        '_round_adapter',
        lambda self, run_id='review', iteration=0: review_rounds.ReviewRoundAdapter(
            benchmark=self.benchmark,
            subprocess_run=harbor,
            run_id=run_id,
            iteration=iteration,
        ),
    )
    monkeypatch.setattr(ReviewAdapter, 'check_prerequisites', lambda self, s: None)
    monkeypatch.setattr(
        ReviewAdapter,
        'guard_policy',
        lambda self, s: guard.policy_from_settings(s, disallowed_names={'owner/project'}),
    )
    monkeypatch.setattr(
        ReviewAdapter,
        'validate_candidate',
        lambda self, s, wt, base_c, cand_c, smoke_case=None: contract.ValidationResult(
            accepted=True,
            gate_seconds=80.0,
            smoke_case=smoke_case,
            details={'command': 'make check', 'returncode': 0, 'timed_out': False, 'seconds': 80.0},
        ),
    )

    loaded_base = settings.load(**LIMITS)
    base_adapter = ReviewAdapter(root=root)
    base_build = base_adapter.baseline_build(loaded_base.agent)
    base_sched = rounds.schedule_rounds(
        base_adapter,
        loaded_base,
        base_build,
        loaded_base.splits.climb_cases,
        'climb',
        LIMITS['rounds'],
        root / 'artifacts/loop/base',
        run_id='base',
        iteration=0,
        stage='climb',
    )
    done.jobs.clear()
    summary = base_sched.summary_path
    assert summary is not None
    ledger.append(
        root / 'loop-runs/run-a',
        'run-start',
        dict(
            settings=loaded_base.effective(),
            comparable_slots=loaded_base.comparable_slots(),
            slots=loaded_base.comparable_slots(),
            suite_commit='a' * 40,
            baseline={'commit': PIN, 'build_id': 'pinned'},
            baseline_commit=PIN,
            baseline_summary_sha256=hashlib.sha256(summary.read_bytes()).hexdigest(),
            agent_payload={'canary': {}, 'judge': 'pi'},
        ),
        agent='review',
    )

    def fake_fill_pack(self, s, records, summary_obj, out_dir):
        done.packs.append((out_dir, len(records), summary_obj.split))
        out_dir.mkdir(parents=True)
        return contract.EvidencePackEnvelope(
            schema_version=contract.SCHEMA_VERSIONS['evidence_pack'],
            notice='notice',
            agent=s.name,
            split='climb',
            corpus_version=s.splits.corpus_version,
            baseline_build_id=summary_obj.build_id,
            rounds=len(summary_obj.rounds),
            totals={'cases': len(summary_obj.cases)},
            stage_signals={
                name: contract.StageSignal(trials_observed=1, failures=0, summary='ok')
                for name in s.stage_names
            },
            cases=(),
        )

    monkeypatch.setattr(ReviewAdapter, 'fill_evidence_pack', fake_fill_pack)

    def stand_in_proposer(run, baseline, pack, loaded, *, root):
        assert baseline == PIN and pack == root / '.cache/loop/evidence/base'
        n = 1 + sum(entry['kind'] == 'iteration' for entry in ledger.read(root / 'loop-runs' / run))
        branch, worktree = f'loop/{run}/{n}', root / '.cache/loop/worktrees' / f'{run}-{n}'
        git(clone, 'worktree', 'add', '-q', '-b', branch, str(worktree), base)
        result = dict(run=run, iteration=n, baseline=base, branch=branch, worktree=str(worktree), refusals=[])
        if not done.propose:
            return result | dict(
                proposal=None, commit=None, patch_id=None, diff=None, attempts=3,
                refusals=[dict(attempt=1, reason='The proposer made no commit')],
                reason='No proposal: all 3 attempts were refused',
            )
        head = commit(git, worktree, {'daydream/config.py': f'EFFORT = "high-{n}"\n'})
        return result | dict(
            proposal=proposal(), commit=head, patch_id=propose.patch_id(worktree, base, head),
            diff=dict(files=1, lines=2), attempts=1,
        )

    monkeypatch.setattr(propose, 'propose', stand_in_proposer)

    real_guard_check = guard.check

    def guard_check(worktree, base_c, head, policy, names=None):
        if done.refusals:
            return dict(accepted=False, worktree=str(worktree), base=base_c, commit=head,
                        files=1, lines=2, refusals=list(done.refusals))
        return real_guard_check(worktree, base_c, head, policy, names)

    monkeypatch.setattr(guard, 'check', guard_check)

    def build_candidate(source, head):
        assert Path(source).resolve().name.startswith(('run-a-', 'daydream'))
        done.builds.append(head)
        if done.build_fails:
            raise subprocess.CalledProcessError(1, ['uv', 'build'])
        return candidate_folder(root, head)

    monkeypatch.setattr(build, 'build_candidate', build_candidate)

    def run(plan=(), *, propose=True, refusals=(), build_fails=False, **overrides):
        done.plan[:], done.jobs[:] = plan, []
        done.propose, done.refusals, done.build_fails = propose, list(refusals), build_fails
        entry = iterate.iterate('run-a', settings.load(**LIMITS | overrides), root=root)
        assert not done.plan
        return entry

    done.run = run
    return done


def worktree(loop, n):
    return loop.root / f'.cache/loop/worktrees/run-a-{n}'


def test_a_change_accepted_on_the_climb_set_is_scored_on_the_check_set_against_the_baselines(loop, git):
    pin = (iterate.ROOT / 'benchmarks/daydream/build.json').read_bytes()
    first_env = loop.run(['win', 'win', 'base', 'base'])
    first = ledger._body(first_env)
    # Accepted on the climb set, then no better than the baseline on the check set.
    assert first['verdict'] == dict(verdict='rejected', reasons=['The grounded F1 gain 0 does not exceed 0'])
    assert first['scores']['climb']['verdict'] == 'accept' and first['scores']['check']['rounds']['candidate'] == 2
    # The baseline's check-set rounds were made with the pinned build when first needed.
    assert loop.jobs == [
        'run-a-1-climb-round-1-attempt-1', 'run-a-1-climb-round-2-attempt-1',
        'base-check-round-1-attempt-1', 'base-check-round-2-attempt-1',
        'run-a-1-check-round-1-attempt-1', 'run-a-1-check-round-2-attempt-1',
    ]
    check = loop.root / 'artifacts/loop/base-check/summary.json'
    assert Path(first['scores']['check']['baseline_summary']).resolve() == check.resolve()
    assert sorted(json.loads(check.read_text())['cases']) == ['case-a', 'case-b']
    # Four rounds of two trials at 2.5 each; the baseline's two check rounds are reported apart.
    assert first['cost']['rounds'] == {'run-a-1-climb': 2, 'run-a-1-check': 2}
    assert first['cost']['cost_usd_equiv'] == 20 and first['cost']['trials'] == 8
    assert first['cost']['baseline_check'] | dict(wall_seconds=0) == dict(
        rounds=2, cost_usd_equiv=10, reviewer_seconds=240, wall_seconds=0,
    )
    assert not worktree(loop, 1).exists() and git(loop.clone, 'rev-parse', 'loop/run-a/1') == first['candidate']['commit']
    # The entry records who proposed it (#81).
    assert first['proposer'] == settings.load()['proposer']

    second_env = loop.run(['win'] * 4)
    second = ledger._body(second_env)
    assert second['verdict']['verdict'] == 'accepted-on-dev'
    assert [second['scores'][stage]['verdict'] for stage in ('climb', 'check')] == ['accept', 'accept']
    # The baseline's check rounds are reused, and cost this iteration nothing.
    assert loop.jobs == [f'run-a-2-{stage}-round-{n}-attempt-1' for stage in ('climb', 'check') for n in (1, 2)]
    assert second['cost']['rounds'] == {'run-a-2-climb': 2, 'run-a-2-check': 2}
    assert second['cost']['baseline_check']['rounds'] == 0
    # Its worktree, build and jobs stay; the evidence pack was built once.
    candidate = second['candidate']
    build_file = candidate['build']['metadata']['build_file']
    assert worktree(loop, 2).is_dir() and Path(build_file).is_file()
    assert (loop.root / 'artifacts/loop/run-a-2-check/jobs').is_dir()
    assert candidate['wheel_sha256'] == json.loads(Path(build_file).read_text())['wheel_sha256']
    assert loop.packs == [(loop.root / '.cache/loop/evidence/base', 4, 'climb')]
    patch = (loop.root / 'loop-runs/run-a/patches/2.patch').read_text()
    assert patch == git(worktree(loop, 2), 'diff', loop.base, candidate['commit']) + '\n'
    assert second['scores']['climb']['summary_sha256'] == hashlib.sha256(
        Path(second['scores']['climb']['summary']).read_bytes()
    ).hexdigest()
    assert second['proposal'] == proposal() and second['agent_payload']['gate']['returncode'] == 0
    assert second['validation']['accepted'] is True
    assert [entry['kind'] for entry in ledger.read(loop.root / 'loop-runs/run-a')] == [
        'run-start', 'iteration', 'iteration',
    ]
    # The pin is never touched, and the candidate doesn't become the baseline.
    assert (iterate.ROOT / 'benchmarks/daydream/build.json').read_bytes() == pin and build.BUILD['source_commit'] == PIN


@pytest.mark.parametrize('plan, options, verdict, reason, scored', [
    ([], dict(propose=False), 'invalid', 'No proposal: all 3 attempts were refused', None),
    ([], dict(refusals=[REFUSAL]), 'invalid', f'The guard refused it: benchmark: {REFUSAL["detail"]}', None),
    ([], dict(build_fails=True), 'invalid', 'The candidate build failed: Command', None),
    (['base'], {}, 'rejected', 'After 1 of 2 rounds the grounded F1 gain is 0', 1),
    (['base', 'base'], dict(futility_stop=False), 'rejected', 'The grounded F1 gain 0 does not exceed 0.04', 2),
    # Too few trials scored is a lost login or an outage, not a verdict on the change.
    (['fail'], {}, 'invalid', 'RoundFailedError: Round 1 failed', None),
    (['win', 'win'], dict(iteration_max_cost_usd_equiv=7), 'invalid', 'The iteration cost 10.00 USD-equivalent', 2),
    ([], dict(iteration_max_wall_hours=0), 'invalid', 'The iteration ran 0.00 hours, past', None),
], ids=['no-proposal', 'guard-refusal', 'build-failure', 'early-reject', 'full-reject', 'failed-round',
        'over-cost', 'over-time'])
def test_every_other_way_out_records_the_iteration_and_removes_its_worktree(loop, plan, options, verdict, reason,
                                                                            scored):
    env = loop.run(plan, **options)
    entry = ledger._body(env)
    assert entry['verdict']['verdict'] == verdict and entry['verdict']['reasons'][0].startswith(reason)
    assert ledger.read(loop.root / 'loop-runs/run-a')[-1] == env and entry['iteration'] == 1
    assert not worktree(loop, 1).exists()
    assert ('candidate' in entry) == (loop.root / 'loop-runs/run-a/patches/1.patch').exists() == bool(
        options.get('propose', True))
    has_gate = 'gate' in (entry.get('agent_payload') or {})
    assert has_gate == ('iteration_max_wall_hours' not in options and 'candidate' in entry and not options.get('refusals'))
    assert bool(loop.builds) == (has_gate and not options.get('refusals'))
    assert len(loop.jobs) == len(plan)
    assert entry.get('scores', {}).get('climb', {}).get('rounds', {}).get('candidate') == scored
    assert entry['cost']['proposer_attempts'] == (1 if options.get('propose', True) else 3)


def test_an_interrupt_is_recorded_and_raised_again(loop):
    with pytest.raises(KeyboardInterrupt):
        loop.run(['win', 'interrupt'])
    entry = ledger._body(ledger.read(loop.root / 'loop-runs/run-a')[-1])
    assert entry['verdict'] == dict(verdict='invalid', reasons=['Interrupted: KeyboardInterrupt'])
    assert entry['scores']['climb']['verdict'] == 'continue' and entry['cost']['rounds'] == {'run-a-1-climb': 1}
    assert not worktree(loop, 1).exists()
    # The next iteration is the next number; nothing was lost.
    assert ledger._body(loop.run(['base']))['iteration'] == 2


def test_an_iteration_that_cannot_start_records_nothing(loop, tmp_path, monkeypatch, capsys):
    with pytest.raises(ValueError, match='base/summary.json has 2 rounds, not the 3 planned'):
        loop.run(rounds=3)
    with pytest.raises(ValueError, match='cases do not match configured climb_cases'):
        loop.run(**{'splits.climb_cases': ['case-a']})
    assert [entry['kind'] for entry in ledger.read(loop.root / 'loop-runs/run-a')] == ['run-start']
    assert not loop.jobs and not loop.packs and not worktree(loop, 1).exists()
    monkeypatch.setattr(iterate, 'ROOT', tmp_path / 'elsewhere')
    assert iterate.main(['--run', 'run-a']) == 2
    assert 'No ledger' in json.loads(capsys.readouterr().out)['error']


def test_a_baseline_or_run_from_other_reviewer_or_judge_slots_is_refused(loop):
    codex = dict(review_slots.LEGACY_REVIEWER)
    start = ledger._body(ledger.read(loop.root / 'loop-runs/run-a')[0])
    # Even if a run-start matches configured codex/gpt-7 slots, the baseline summary's slots are checked too.
    codex_run = loop.root / 'loop-runs/run-codex'
    ledger.append(
        codex_run,
        'run-start',
        {
            'settings': start['settings'],
            'suite_commit': start['suite_commit'],
            'baseline_commit': start['baseline_commit'],
            'baseline_summary_sha256': start['baseline_summary_sha256'],
            'comparable_slots': {'reviewer': codex, 'judge': settings.load()['judge']},
        },
        agent='review',
    )
    with pytest.raises(ValueError, match=r"The baseline .* was made under the reviewer slot .*'pi'"):
        iterate.iterate('run-codex', settings.load(**LIMITS, reviewer=codex), root=loop.root)

    gpt7 = dict(settings.load()['judge'], model='gpt-7')
    gpt7_run = loop.root / 'loop-runs/run-gpt7'
    ledger.append(
        gpt7_run,
        'run-start',
        {
            'settings': start['settings'],
            'suite_commit': start['suite_commit'],
            'baseline_commit': start['baseline_commit'],
            'baseline_summary_sha256': start['baseline_summary_sha256'],
            'comparable_slots': {'reviewer': settings.load()['reviewer'], 'judge': gpt7},
        },
        agent='review',
    )
    with pytest.raises(ValueError, match=r"was made under the judge slot .*'gpt-6.1-sol'.*'gpt-7'"):
        iterate.iterate('run-gpt7', settings.load(**LIMITS, judge=gpt7), root=loop.root)

    # A run whose start recorded other slots doesn't go on under these.
    other = loop.root / 'loop-runs/run-b'
    ledger.append(
        other,
        'run-start',
        {
            'settings': start['settings'],
            'suite_commit': start['suite_commit'],
            'baseline_commit': start['baseline_commit'],
            'baseline_summary_sha256': start['baseline_summary_sha256'],
            'slots': {'reviewer': codex, 'judge': settings.load()['judge']},
        },
        agent='review',
    )
    with pytest.raises(ValueError, match='The run started under the slots'):
        iterate.iterate('run-b', settings.load(**LIMITS), root=loop.root)
    assert not loop.jobs and not loop.packs


def test_the_baselines_check_rounds_count_against_neither_budget(loop):
    # The iteration's own four rounds cost 20; with the baseline's two check rounds it would be 30.
    entry = ledger._body(loop.run(['win'] * 4, iteration_max_cost_usd_equiv=25))
    assert entry['verdict']['verdict'] == 'accepted-on-dev'
    assert entry['cost']['cost_usd_equiv'] == 20 and entry['cost']['baseline_check']['cost_usd_equiv'] == 10


class Killed(BaseException):
    """The process dying, so that the iteration's entry is never written."""


def die_before_the_entry(monkeypatch):
    def killed(*arguments, **options):
        raise Killed
    monkeypatch.setattr(ledger, 'append', killed)


def test_an_iteration_that_died_without_its_entry_is_redone_from_its_last_finished_round(loop, monkeypatch):
    append = ledger.append
    die_before_the_entry(monkeypatch)
    with pytest.raises(Killed):
        loop.run(['win', 'interrupt'])
    monkeypatch.setattr(ledger, 'append', append)
    assert [entry['kind'] for entry in ledger.read(loop.root / 'loop-runs/run-a')] == ['run-start']
    state = json.loads((loop.root / 'artifacts/loop/run-a-1-climb/state.json').read_text())
    assert [entry['state'] for entry in state['jobs']] == ['finished', 'started']
    # The proposal, guard and build are kept; the climb set resumes at round 2 with a fresh job.
    entry = ledger._body(loop.run(['win', 'win', 'win']))
    assert entry['iteration'] == 1 and entry['verdict']['verdict'] == 'accepted-on-dev'
    assert loop.jobs == [
        'run-a-1-climb-round-2-attempt-2', 'base-check-round-1-attempt-1',
        'base-check-round-2-attempt-1', 'run-a-1-check-round-1-attempt-1',
        'run-a-1-check-round-2-attempt-1',
    ]
    assert loop.builds == [entry['candidate']['commit']] and entry['proposal'] == proposal()
    assert entry['scores']['climb']['rounds']['candidate'] == 2
    assert entry['cost']['rounds'] == {'run-a-1-climb': 2, 'run-a-1-check': 2}
    assert entry['cost']['baseline_check']['rounds'] == 2
    assert not (loop.root / '.cache/loop/logs/run-a-1/iteration.json').exists()
    assert (loop.root / 'loop-runs/run-a/patches/1.patch').is_file()


def test_an_iteration_that_died_before_its_proposal_was_saved_is_proposed_afresh(loop, monkeypatch, git):
    append = ledger.append
    die_before_the_entry(monkeypatch)
    with pytest.raises(Killed):
        loop.run(propose=False)
    monkeypatch.setattr(ledger, 'append', append)
    # The worktree and branch it left are removed, so the proposer can make them again.
    assert worktree(loop, 1).is_dir() and not (loop.root / '.cache/loop/logs/run-a-1/iteration.json').exists()
    entry = ledger._body(loop.run(['base']))
    assert entry['iteration'] == 1 and entry['verdict']['verdict'] == 'rejected'
    assert git(loop.clone, 'rev-parse', 'loop/run-a/1') == entry['candidate']['commit']


def test_an_iteration_whose_build_is_gone_is_built_again_before_it_is_scored(loop, monkeypatch):
    append = ledger.append
    die_before_the_entry(monkeypatch)
    with pytest.raises(Killed):
        loop.run(['interrupt'])
    monkeypatch.setattr(ledger, 'append', append)
    commit = loop.builds[0]
    shutil.rmtree(loop.root / '.cache/daydream-candidates' / commit)
    entry = ledger._body(loop.run(['base']))
    assert loop.builds == [commit, commit] and entry['agent_payload']['gate']['returncode'] == 0
    assert entry['validation']['accepted'] is True
    assert entry['verdict']['verdict'] == 'rejected'


def test_a_patch_with_bytes_that_are_not_utf8_is_saved_as_git_gave_it(loop, tmp_path):
    run = loop.root / 'loop-runs/run-x'
    ledger.append(run, 'run-start', dict(settings={}, suite_commit='a' * 40, judge='pi', baseline_commit='b' * 40,
                                         baseline_summary_sha256='0' * 64, canary={}))
    patch = b'+caf\xe9\n'.decode('utf-8', 'surrogateescape')
    ledger.append(run, 'iteration', dict(iteration=1, verdict=dict(verdict='invalid', reasons=['x']),
                                         candidate=dict(commit='c' * 40, patch_id='p' * 40)), patch=patch)
    assert (run / 'patches/1.patch').read_bytes() == b'+caf\xe9\n'
