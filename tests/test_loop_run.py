"""loop.run with stand-ins for loop.iterate, loop.confirm, the canary round, the checks and the clock.

The stand-in iteration appends the entry loop.iterate would, with the verdict and cost the
test plans; the stand-in confirmation gives the planned word, and the stand-in for loop.land
records what it was asked. The ledger, the stop rules and the lock are the real ones.
"""
from datetime import datetime, timedelta, timezone
import fcntl
from functools import partial
import hashlib
import json
import re
from pathlib import Path
import shutil
import sys
from types import SimpleNamespace

from jsonschema import Draft202012Validator
import pytest

from adapters.review import ReviewAdapter, rounds as review_rounds, strength as review_strength
from benchmarks.daydream import build
from loop import (
    confirm as confirmation, contract, land as landing, ledger, noise, proposers, rounds, run as looprun, settings,
)
from real_git import commit
from test_loop_rounds import argument, counts, write_job

PIN = build.BUILD['source_commit']
COMMITTED_NOISE = Path(__file__).resolve().parents[1] / 'adapters/review/noise.json'
STABLE = dict(verdict='stable', job='canary-job', judge='pi/judge', tolerance=1, moved=[], unscored=[],
              cases={'case-a': {'matched': {'observed': 4, 'delta': 0}}})
DRIFTED = STABLE | dict(verdict='drifted', moved=['case-a'], cases={'case-a': {'matched': {'observed': 1, 'delta': -3}}})
MOVED = 'canary case case-a moved (matched delta -3, tolerance 1)'
LEDGER_ENTRY = Draft202012Validator(contract.load_schema('ledger_entry'))
LIMIT = "Error: You've hit your usage limit. Upgrade to Pro or try again later."
WORN = (f'reviewbench-test gave 10 verdicts, holdout_max_uses: fresh held-out cases are needed '
        f'({confirmation.FRESH_CASES_ISSUE})')


class Killed(BaseException):
    """The process dying without recording anything."""


def write_noise_record(path: Path, cases) -> None:
    """The committed record as if measured on ``cases``: two rounds, sigma 0.02."""
    path.write_text(json.dumps(json.loads(COMMITTED_NOISE.read_text()) | dict(
        sigma=0.02, recommended_rounds=2, cases=list(cases), cases_sha256=noise.cases_sha256(cases))))


@pytest.fixture
def loop(tmp_path, monkeypatch, pinned_wheel):
    """A repository root with the noise record set, and stand-ins that follow plans."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(looprun, 'ROOT', tmp_path)
    monkeypatch.setattr(looprun, 'LOCKS', tmp_path)
    write_noise_record(tmp_path / 'noise.json', settings.load().splits.climb_cases)
    derived = tmp_path / 'settings.toml'
    derived.write_text(settings.FILE.read_text().replace('adapters/review/noise.json', 'noise.json'))
    monkeypatch.setattr(settings, 'load', partial(settings.load, derived))
    done = SimpleNamespace(iterations=[], confirms=[], canaries=[], canary_names=[], sleeps=[], prereqs=0,
                           confirmed=[], landed=[], root=tmp_path, clock=None,
                           real=dict(confirm=looprun.confirm, baseline=looprun.baseline,
                                     repository=looprun.repository))

    def prereqs(loaded, *, adapter):
        done.prereqs += 1
    monkeypatch.setattr(looprun, 'prereqs', prereqs)
    monkeypatch.setattr(looprun, 'repository', lambda: 's' * 40)

    def canary_round(agent_settings, name, **_):
        # Each canary name is stamped fresh; the tests read it without the stamp.
        done.canary_names.append(re.sub(r'-\d{8}T\d{6}$', '', name))
        return done.canaries.pop(0) if done.canaries else STABLE, ('case-a',)
    monkeypatch.setattr(review_strength, 'run_canary_round', canary_round)

    def baseline(run, name, loaded, *, adapter):
        path = tmp_path / 'artifacts/loop' / (name or f'{run}-baseline') / 'summary.json'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(dict(side=PIN)))
        return path
    monkeypatch.setattr(looprun, 'baseline', baseline)

    def iterate(run, loaded, *, check_strength, **_):
        # The run has checked the judge itself.
        assert check_strength is False
        folder = tmp_path / 'loop-runs' / run
        n = 1 + sum(entry['kind'] == 'iteration' for entry in ledger.read(folder))
        planned = done.iterations.pop(0)
        if planned == 'kill':
            raise Killed
        verdict = dict(accepted='accepted-on-dev', limit='invalid').get(planned, planned)
        reasons = [LIMIT] if planned == 'limit' else [f'{planned} #{n}']
        fields = dict(iteration=n, verdict=dict(verdict=verdict, reasons=reasons),
                      cost=dict(cost_usd_equiv=10, trials=8, reviewer_seconds=3600))
        patch = None
        if verdict != 'invalid':
            fields['candidate'] = dict(commit=f'{n:x}' * 40, patch_id='p' * 40)
            fields['scores'] = dict(climb=dict(gain=dict(grounded_f1=0.01 * n)))
            patch = f'diff {n}\n'
        return ledger.append(folder, 'iteration', fields, patch=patch)
    monkeypatch.setattr(looprun, 'iterate', iterate)

    def confirm(baseline, candidate, loaded, *, adapter):
        assert baseline == PIN
        done.confirmed.append(candidate)
        planned = done.confirms.pop(0)
        if planned == 'kill':
            raise Killed
        return (planned, '') if planned in ledger.CONFIRMATIONS else (None, planned)
    monkeypatch.setattr(looprun, 'confirm', confirm)
    def fake_land(run, n, dry_run, root, **_):
        done.landed.append((run, n, dry_run, root))
        return dict(branch=f'loop/{run}-{n}', commit=f'{n:x}' * 40, body='body.md', title=f'iter {n}')

    monkeypatch.setattr(landing, 'land', fake_land)
    monkeypatch.setattr(looprun, 'sleep', done.sleeps.append)
    real_now = looprun.now
    monkeypatch.setattr(looprun, 'now', lambda: done.clock or real_now())

    def run(*arguments, iterations=(), confirms=(), canaries=()):
        done.iterations[:], done.confirms[:], done.canaries[:] = iterations, confirms, canaries
        code = looprun.main(list(arguments))
        assert not done.iterations and not done.confirms and not done.canaries
        # Whatever the run recorded is what the published schema describes.
        for path in (tmp_path / 'loop-runs').glob('*/ledger.jsonl'):
            for line in path.read_text().splitlines():
                LEDGER_ENTRY.validate(json.loads(line))
        return code
    done.run = run
    done.entries = lambda name='run-a': ledger.read(tmp_path / 'loop-runs' / name)
    return done


def kinds(entries):
    out = []
    for entry in entries:
        body = ledger._body(entry)
        kind = entry['kind']
        if kind in ('run-start', 'strength', 'refusal', 'stop'):
            out.append(kind)
        elif kind == 'confirmation':
            out.append(f'{kind} {body["iteration"]} {body["verdict"]}')
        else:
            out.append(f'#{body["iteration"]} {body["verdict"]["verdict"]}')
    return out


def test_a_run_starts_with_the_effective_settings_and_stops_on_a_plateau(loop, capsys):
    assert loop.run('--run', 'run-a', '--set', 'plateau_iterations=2', '--set', 'auto_open_pr=false',
                    iterations=['rejected', 'invalid']) == 0
    entries = loop.entries()
    assert kinds(entries) == ['run-start', '#1 rejected', '#2 invalid', 'stop']
    start, stop = ledger._body(entries[0]), ledger._body(entries[-1])
    recorded = start['settings']
    assert (recorded['plateau_iterations'], recorded['auto_open_pr'], recorded['sigma']) == (2, False, 0.02)
    assert start['slots'] == dict(reviewer=settings.load()['reviewer'], judge=settings.load()['judge'])
    assert (start['baseline_commit'], start['suite_commit'],
            start['agent_payload']['judge'], start['agent_payload']['canary']) == (PIN, 's' * 40, 'pi/judge', STABLE)
    assert stop['reason'] == 'plateau' and stop['detail'].startswith('2 iterations in a row')
    assert loop.prereqs == 1 and loop.canary_names == ['run-a-canary-0']
    out = capsys.readouterr().out
    assert '  #1 rejected: rejected #1' in out and 'Stopped: plateau' in out
    assert 'Best grounded F1 gain on dev: +0.0100 on the climb set, #1' in out
    assert 'Spend: 20.00 USD-equivalent, 16 trials, 2.0 reviewer-hours' in out


@pytest.mark.parametrize('overrides, iterations, detail', [
    (['run_max_iterations=2'], ['rejected', 'rejected'], '2 iterations, run_max_iterations'),
    (['run_max_cost_usd_equiv=15'], ['rejected', 'rejected'], '20.00 USD-equivalent spent, run_max_cost_usd_equiv'),
    (['run_max_wall_hours=2'], [], ' hours since the run started, run_max_wall_hours'),
], ids=['iterations', 'cost', 'wall-hours'])
def test_each_budget_stops_the_run(loop, overrides, iterations, detail):
    loop.clock = datetime.now(timezone.utc) + timedelta(hours=2.5)
    arguments = [part for override in overrides for part in ('--set', override)]
    assert loop.run('--run', 'run-a', *arguments, iterations=iterations) == 0
    stop = ledger._body(loop.entries()[-1])
    assert stop['reason'] == 'budget' and detail in stop['detail']
    assert len(loop.entries()) == 2 + len(iterations)


def test_a_winner_is_landed_when_auto_open_pr_is_on_and_stops_the_run_awaiting_merge(loop):
    assert loop.run('--run', 'run-a', iterations=['accepted', 'accepted'],
                    confirms=['not-confirmed', 'confirmed']) == 0
    assert kinds(loop.entries()) == ['run-start', '#1 accepted-on-dev', 'confirmation 1 not-confirmed',
                                     '#2 accepted-on-dev', 'confirmation 2 confirmed', 'stop']
    assert ledger._body(loop.entries()[-1])['reason'] == 'winner-awaiting-merge'
    assert loop.confirmed == ['1' * 40, '2' * 40]
    assert loop.landed == [('run-a', 2, False, loop.root)]


def test_a_landing_the_land_step_recorded_is_not_recorded_again(loop, monkeypatch):
    def recorded(run, n, dry_run, root, **_):
        opened = dict(url='https://github.com/existential-birds/daydream/pull/1', branch='loop/x', commit='1' * 40)
        ledger.append(root / 'loop-runs' / run, 'landing', dict(iteration=n, **opened))
        return dict(opened, body='body.md', title='iter 1')
    monkeypatch.setattr(landing, 'land', recorded)
    assert loop.run('--run', 'run-a', iterations=['accepted'], confirms=['confirmed']) == 0
    assert [entry['kind'] for entry in loop.entries()] == ['run-start', 'iteration', 'confirmation', 'landing', 'stop']
    # The ledger refuses a second landing, which would stop the run as a failure.
    assert ledger._body(loop.entries()[-1])['reason'] == 'winner-awaiting-merge'


def test_with_auto_open_pr_off_a_winner_is_landed_as_a_dry_run(loop):
    assert loop.run('--run', 'run-a', '--set', 'auto_open_pr=false', iterations=['accepted'],
                    confirms=['confirmed']) == 0
    assert ledger._body(loop.entries()[-1])['reason'] == 'winner-awaiting-merge'
    assert loop.landed == [('run-a', 1, True, loop.root)]


def test_a_landing_that_stops_is_reported_and_the_run_goes_on_to_its_stop(loop, monkeypatch, capsys):
    def stopped(run, n, dry_run, root, **_):
        raise landing.Stop('No signing key')
    monkeypatch.setattr(landing, 'land', stopped)
    assert loop.run('--run', 'run-a', iterations=['accepted'], confirms=['confirmed']) == 0
    assert ledger._body(loop.entries()[-1])['reason'] == 'winner-awaiting-merge'
    assert ('#1 is a winner, but loop.land stopped: No signing key\nLand it by hand: python -m loop.land --run '
            'run-a --iteration 1') in capsys.readouterr().err


def test_a_merged_winner_ends_the_run_since_its_baseline_is_stale(loop):
    assert loop.run('--run', 'run-a', iterations=['accepted'], confirms=['confirmed']) == 0
    url = 'https://github.com/existential-birds/daydream/pull/1'
    folder = loop.root / 'loop-runs/run-a'
    ledger.append(folder, 'landing', dict(iteration=1, url=url, branch='loop/x', commit='1' * 40))
    ledger.append(folder, 'merge', dict(iteration=1, url=url, merge_commit='m' * 40))
    # No more iterations against the old baseline: the merge reaches the next run through the pin bump.
    assert loop.run('--resume', 'run-a', iterations=[]) == 0
    stop = ledger._body(loop.entries()[-1])
    assert stop['reason'] == 'winner-merged' and 'loop.land --bump' in stop['detail']


def test_the_first_run_on_a_new_pin_reports_its_gap_from_the_merged_winner(loop, monkeypatch, capsys):
    asked = []
    gap = dict(pin='n' * 40, baseline_mean=0.5, baseline_rounds=[0.5], run='run-0', iteration=3, merge_commit='m' * 40,
               winner_mean=0.6, winner_rounds=[0.6], gap=-0.1, margin=0.03, beyond_noise=True)
    monkeypatch.setattr(landing, 'pin_gap', lambda summary, loaded, root, adapter: asked.append((summary, root)) or gap)
    assert loop.run('--run', 'run-a', '--set', 'run_max_iterations=0') == 0
    assert asked == [(loop.root / 'artifacts/loop/run-a-baseline/summary.json', loop.root)]
    assert 'a gap of -0.1000, larger than the noise margin 0.0300' in capsys.readouterr().err


@pytest.mark.parametrize('word, reason, kinds_after', [
    ('regressed', 'held-out-regression', ['confirmation 1 regressed']),
    (WORN, 'held-out-worn', []),
    ('Round 2 failed (job); fix the cause', 'infrastructure', []),
], ids=['regressed', 'worn', 'no-verdict'])
def test_a_confirmation_that_regressed_or_was_refused_stops_the_run(loop, word, reason, kinds_after):
    assert loop.run('--run', 'run-a', iterations=['accepted'], confirms=[word]) == 0
    assert kinds(loop.entries()) == ['run-start', '#1 accepted-on-dev', *kinds_after, 'stop']
    assert ledger._body(loop.entries()[-1])['reason'] == reason


def test_the_canary_runs_every_canary_every_iterations_and_its_drift_stops_the_run(loop):
    assert loop.run('--run', 'run-a', '--set', 'canary_every=2', '--set', 'plateau_iterations=9',
                    iterations=['rejected'] * 4,
                    canaries=[STABLE, STABLE, DRIFTED]) == 0
    assert kinds(loop.entries()) == ['run-start', '#1 rejected', '#2 rejected', 'strength', '#3 rejected',
                                     '#4 rejected', 'refusal', 'stop']
    stop = ledger._body(loop.entries()[-1])
    assert stop['reason'] == 'strength-check-failed' and MOVED in stop['detail']
    # Named by the ledger's length, so each is a fresh round.
    assert loop.canary_names == ['run-a-canary-0', 'run-a-canary-3', 'run-a-canary-6']


def test_a_drifted_or_unscored_canary_keeps_the_run_from_starting(loop, capsys):
    assert loop.run('--run', 'run-a', canaries=[DRIFTED]) == 1
    assert json.loads(capsys.readouterr().out)['reasons'][-1] == MOVED
    assert loop.run('--run', 'run-b', canaries=[dict(verdict='no-reference', error='No loop/noise.json')]) == 1
    assert 'refused run run-b: planted_item_check failed (No loop/noise.json)' in capsys.readouterr().err
    assert kinds(loop.entries()) == kinds(loop.entries('run-b')) == ['refusal']


def test_invalid_iterations_in_a_row_stop_the_run_for_infrastructure(loop):
    assert loop.run('--run', 'run-a', '--set', 'invalid_streak_stop=3',
                    iterations=['invalid', 'rejected', 'invalid', 'invalid', 'invalid']) == 0
    stop = ledger._body(loop.entries()[-1])
    assert stop['reason'] == 'infrastructure' and stop['detail'].startswith('3 invalid iterations in a row')
    assert loop.sleeps == []


def test_a_subscription_limit_gets_one_wait_and_stops_the_run_when_still_there(loop):
    # Once, then a normal iteration: the wait is spent and the run goes on.
    assert loop.run('--run', 'run-a', '--set', 'run_max_iterations=4', '--set', 'limit_backoff_minutes=30',
                    iterations=['limit', 'rejected', 'limit', 'limit']) == 0
    assert loop.sleeps == [1800, 1800]
    stop = ledger._body(loop.entries()[-1])
    assert stop['reason'] == 'infrastructure'
    assert stop['detail'].startswith('#4 hit a subscription limit, still there after waiting 30 minutes')


def test_a_limit_shows_in_the_proposer_logs_and_the_trial_logs(loop):
    logs = loop.root / '.cache/loop/logs/run-a-1'
    logs.mkdir(parents=True)
    (logs / 'attempt-1.log').write_text('thinking\n')
    assert not looprun.limited(['The proposer exited 1'], ['run-a-1-climb'], logs)
    (logs / 'attempt-2.log').write_text(LIMIT)
    assert looprun.limited(['The proposer exited 1'], [], logs)
    summary = loop.root / 'artifacts/loop/run-a-1-climb/summary.json'
    summary.parent.mkdir(parents=True)
    summary.write_text(json.dumps(dict(jobs=[dict(job='run-a-1-climb-round-1-attempt-1')])))
    trial = loop.root / 'jobs/run-a-1-climb-round-1-attempt-1/case-a__x/agent'
    trial.mkdir(parents=True)
    (trial / 'daydream.stderr.log').write_text(f'codex failed: {LIMIT}\n')
    assert looprun.limited(['RuntimeError: Round 1 failed'], ['run-a-1-climb'])


@pytest.mark.parametrize('cli, message', [
    ('codex', LIMIT),
    ('pi', '║ PiError: 402: {"message":"This request requires more credits, or fewer       ║\n'
           '║ max_tokens. You requested up to 32768 tokens, but can only afford 2048.     ║\n'),
    ('pi', 'PiError: 402: {"error":{"metadata":{"limit_source":"openrouter_key_limit"}}}'),
    ('pi', 'PiError: 402: {"error":{"metadata":{"limit_source":"openrouter_credits"}}}'),
    ('pi', 'Error 429: Rate limit exceeded: free-models-per-min.'),
    ('agy', '⚠ Individual quota reached. Please upgrade your subscription or try again later.'),
], ids=['codex', 'openrouter-402-box', 'openrouter-key', 'openrouter-credits', 'openrouter-429', 'agy'])
def test_each_providers_limit_message_is_known_to_its_proposer_and_to_the_review_agent(cli, message):
    for patterns in (proposers.usage_limit_patterns(dict(cli=cli)), ReviewAdapter().usage_limit_patterns(None)):
        assert looprun.limited([message], patterns=patterns)
        assert not looprun.limited(['The proposer exited 1'], patterns=patterns)


def test_a_confirmation_limit_gets_one_wait_too(loop):
    assert loop.run('--run', 'run-a', '--set', 'auto_open_pr=false', iterations=['accepted'],
                    confirms=[LIMIT, 'confirmed']) == 0
    assert len(loop.sleeps) == 1 and ledger._body(loop.entries()[-1])['reason'] == 'winner-awaiting-merge'


def test_resume_after_a_stop_starts_the_streaks_again_and_keeps_the_budgets(loop, capsys):
    assert loop.run('--run', 'run-a', '--set', 'plateau_iterations=2', iterations=['rejected', 'rejected']) == 0
    # The run-start's settings, with what this resumption sets.
    assert loop.run('--resume', 'run-a', '--set', 'run_max_iterations=3', iterations=['rejected']) == 0
    assert kinds(loop.entries()) == ['run-start', '#1 rejected', '#2 rejected', 'stop', 'strength', '#3 rejected', 'stop']
    assert [ledger._body(entry)['reason'] for entry in loop.entries() if entry['kind'] == 'stop'] == [
        'plateau', 'budget']
    resumes = [json.loads(line) for line in (loop.root / 'loop-runs/run-a/resumes.jsonl').read_text().splitlines()]
    assert [(entry['overrides'], entry['suite_commit']) for entry in resumes] == [({'run_max_iterations': 3},
                                                                                   's' * 40)]
    # The canary ran again before going on.
    assert loop.canary_names == ['run-a-canary-0', 'run-a-canary-4'] and loop.prereqs == 2
    assert 'Run run-a: 3 iterations' in capsys.readouterr().out


def test_resume_after_a_crash_confirms_the_accepted_iteration_it_left(loop):
    with pytest.raises(Killed):
        loop.run('--run', 'run-a', iterations=['accepted'], confirms=['kill'])
    assert kinds(loop.entries()) == ['run-start', '#1 accepted-on-dev']
    # The lock went with the process, and the resumed run confirms #1 before anything else.
    assert loop.run('--resume', 'run-a', '--set', 'plateau_iterations=1',
                    iterations=['rejected'], confirms=['not-confirmed']) == 0
    assert kinds(loop.entries()) == ['run-start', '#1 accepted-on-dev', 'strength', 'confirmation 1 not-confirmed',
                                     '#2 rejected', 'stop']
    assert loop.confirmed == ['1' * 40, '1' * 40]


def test_a_drifted_canary_at_resumption_is_a_stop(loop):
    with pytest.raises(Killed):
        loop.run('--run', 'run-a', iterations=['rejected', 'kill'])
    assert loop.run('--resume', 'run-a', canaries=[DRIFTED]) == 0
    assert kinds(loop.entries()) == ['run-start', '#1 rejected', 'refusal', 'stop']
    assert ledger._body(loop.entries()[-1])['reason'] == 'strength-check-failed'


def test_an_error_inside_the_loop_is_an_infrastructure_stop(loop, monkeypatch):
    def broken(run, loaded, **_):
        raise ValueError('the summary is gone')
    monkeypatch.setattr(looprun, 'iterate', broken)
    assert loop.run('--run', 'run-a') == 0
    stop = ledger._body(loop.entries()[-1])
    assert (stop['reason'], stop['detail']) == ('infrastructure', 'ValueError: the summary is gone')


def test_one_loop_per_machine(loop, capsys):
    with open(looprun.lock_path('review'), 'w') as held:
        held.write('run run-x, process 1\n')
        held.flush()
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert loop.run('--run', 'run-a') == 2
        assert 'Another loop is running on this machine (run run-x, process 1)' in capsys.readouterr().err
    assert not (loop.root / 'loop-runs/run-a').exists() and loop.canary_names == []
    assert loop.run('--run', 'run-a', '--set', 'run_max_iterations=0') == 0


def test_resume_refuses_mismatched_reviewer_or_judge_slots_before_canary(loop, capsys):
    with pytest.raises(Killed):
        loop.run('--run', 'run-a', iterations=['kill'])
    started = ledger._body(loop.entries()[0])['slots']
    proposer = settings.load()['proposer']
    original = (loop.root / 'settings.toml').read_text()
    loop.prereqs, loop.canary_names[:] = 0, []

    for role, old, new in (('reviewer', '\neffort = "default"\n', '\neffort = "medium"\n'),
                           ('judge', 'model = "gpt-6.1-sol"', 'model = "gpt-5.4"')):
        (loop.root / 'settings.toml').write_text(original.replace(old, new, 1))
        assert settings.load()[role] != started[role]
        assert loop.run('--resume', 'run-a') == 2
        assert 'The run started under the slots' in capsys.readouterr().err
        assert loop.prereqs == 0 and loop.canary_names == []
        assert not (loop.root / 'loop-runs/run-a/resumes.jsonl').exists()
        assert kinds(loop.entries()) == ['run-start']

    # Changing [proposer] leaves reviewer and judge slots unchanged, so the run resumes.
    (loop.root / 'settings.toml').write_text(
        original.replace('cli = "codex"\nmodel = "gpt-6.2-sol"\neffort = "high"',
                         'cli = "agy"\nmodel = "gemini-4-neon-xhigh"\neffort = "xhigh"', 1))
    assert settings.load()['proposer'] != proposer
    assert loop.run('--resume', 'run-a', '--set', 'run_max_iterations=1', iterations=['rejected']) == 0
    assert kinds(loop.entries()) == ['run-start', 'strength', '#1 rejected', 'stop']


def test_what_keeps_a_run_from_starting_or_resuming(loop, capsys):
    with pytest.raises(SystemExit):
        looprun.main(['--resume', 'run-a', '--baseline-name', 'base'])
    assert 'a resumed run keeps its baseline' in capsys.readouterr().err
    assert loop.run('--resume', 'run-a') == 2
    assert 'No ledger' in capsys.readouterr().err
    assert loop.run('--run', 'run-a', '--set', 'no_such_setting=1') == 2
    assert 'Unknown loop settings' in capsys.readouterr().err
    assert loop.run('--run', 'run-a', '--set', 'run_max_iterations=two') == 2
    assert 'wrong type' in capsys.readouterr().err
    assert loop.run('--run', 'run-a', '--set', 'run_max_iterations=0') == 0
    assert loop.run('--run', 'run-a') == 2
    assert 'continue it with --resume run-a' in capsys.readouterr().err


def test_a_run_records_the_suites_commit_and_refuses_uncommitted_changes(loop, git, monkeypatch, capsys):
    monkeypatch.setattr(looprun, 'repository', loop.real['repository'])
    git(loop.root, 'init', '-q', '-b', 'main')
    head = commit(git, loop.root, {'.gitignore': '*\n!suite.py\n', 'suite.py': 'X = 1\n'})
    assert loop.run('--run', 'run-a', '--set', 'run_max_iterations=0') == 0
    assert ledger._body(loop.entries()[0])['suite_commit'] == head
    (loop.root / 'suite.py').write_text('X = 2\n')
    git(loop.root, 'add', '-f', 'suite.py')
    assert loop.run('--run', 'run-b') == 2
    assert 'Commit or remove these changes first:\nM  suite.py' in capsys.readouterr().err
    assert not (loop.root / 'loop-runs/run-b').exists()


def test_settings_on_the_command_line_are_typed_as_toml():
    assert looprun._setting('auto_open_pr=false') == ('auto_open_pr', False)
    assert looprun._setting('run_max_iterations=2') == ('run_max_iterations', 2)
    assert looprun._setting('climb_benchmark=reviewbench') == ('climb_benchmark', 'reviewbench')
    assert looprun._setting('proposer_command=["codex", "exec"]') == ('proposer_command', ['codex', 'exec'])


def test_confirmation_runs_as_its_own_process_and_only_its_word_is_read(loop, monkeypatch):
    calls = []

    def process(command, **options):
        calls.append((command, options['cwd']))
        candidate = argument(command, '--candidate')
        if candidate == 'b' * 40:
            return SimpleNamespace(returncode=2, stdout='', stderr=WORN + '\n')
        folder = Path(argument(command, '--root')) / candidate
        folder.mkdir(parents=True)
        (folder / 'verdict.json').write_text(json.dumps(dict(verdict='confirmed')))
        return SimpleNamespace(returncode=0, stdout='confirmed\n', stderr='grounded F1 0.61 on case-t')
    monkeypatch.setattr(confirmation, 'subprocess', SimpleNamespace(run=process))
    confirm, loaded = loop.real['confirm'], settings.load(concurrency=7)
    assert confirm(PIN, 'a' * 40, loaded) == ('confirmed', '')
    (command, cwd), = calls
    assert command[:3] == [sys.executable, '-m', 'loop.confirm'] and cwd == loop.root
    assert [argument(command, flag) for flag in ('--baseline', '--concurrency', '--agent')] == [
        PIN, '7', str(loaded.path)]
    # A verdict already given is read, not asked for again.
    assert confirm(PIN, 'a' * 40, loaded) == ('confirmed', '') and len(calls) == 1
    assert confirm(PIN, 'b' * 40, loaded) == (None, WORN)


def test_a_start_and_a_resume_first_prune_what_no_run_can_use_again(loop, monkeypatch):
    swept = []

    def expired(loaded, **options):
        # Before the canary: the ledger has no run-start yet, or only the stop a resume continues from.
        assert options == dict(root=loop.root, resuming='run-a')
        swept.append(kinds(loop.entries()) if (loop.root / 'loop-runs/run-a/ledger.jsonl').exists() else [])
        return {}
    monkeypatch.setitem(sys.modules, 'loop.prune', SimpleNamespace(
        prune=lambda run, loaded, **options: {}, expired=expired))
    assert loop.run('--run', 'run-a', '--set', 'run_max_iterations=1', iterations=['rejected']) == 0
    assert loop.run('--resume', 'run-a', '--set', 'run_max_iterations=2', iterations=['rejected']) == 0
    assert swept == [[], ['run-start', '#1 rejected', 'stop']]


def test_the_run_prunes_after_the_limit_check_has_read_the_trial_logs(loop, monkeypatch):
    # An invalid iteration whose limit shows only in its trial logs, and a prune that removes every job at once,
    # as keep_rejected_jobs = 0 would: the run still sees the limit and waits.
    stand_in, pruned = looprun.iterate, []

    def iterate(run, loaded, **options):
        entry = stand_in(run, loaded, **options)
        n = ledger._body(entry)['iteration']
        job = f'{run}-{n}-climb-round-1-attempt-1'
        summary = loop.root / f'artifacts/loop/{run}-{n}-climb/summary.json'
        summary.parent.mkdir(parents=True)
        summary.write_text(json.dumps(dict(jobs=[dict(job=job)])))
        trial = loop.root / 'jobs' / job / 'case-a__x/agent'
        trial.mkdir(parents=True)
        (trial / 'daydream.stderr.log').write_text(f'codex failed: {LIMIT}\n' if n == 1 else 'done\n')
        return entry

    def prune(run, loaded, **options):
        assert options == dict(between_iterations=True, root=loop.root)
        pruned.append(sorted(path.name for path in (loop.root / 'jobs').iterdir()))
        shutil.rmtree(loop.root / 'jobs')
        return {}
    monkeypatch.setattr(looprun, 'iterate', iterate)
    monkeypatch.setitem(sys.modules, 'loop.prune', SimpleNamespace(prune=prune, expired=lambda loaded, **options: {}))
    assert loop.run('--run', 'run-a', '--set', 'run_max_iterations=2', iterations=['invalid', 'rejected']) == 0
    assert loop.sleeps == [3600]
    assert pruned == [['run-a-1-climb-round-1-attempt-1'], ['run-a-2-climb-round-1-attempt-1']]
    assert kinds(loop.entries())[-3:] == ['#1 invalid', '#2 rejected', 'stop']


@pytest.fixture
def summaries(loop, monkeypatch):
    """A baseline summary of the pinned build on the climb set, and a stand-in for measuring one."""
    monkeypatch.setattr(looprun, 'baseline', loop.real['baseline'])
    measured = []
    base_load = settings.load
    write_noise_record(loop.root / 'noise.json', ['case-a', 'case-b'])
    monkeypatch.setattr(
        settings,
        'load',
        lambda *args, **kwargs: base_load(
            *args,
            **({'splits.climb_cases': ['case-a', 'case-b'], 'splits.check_cases': ['case-b', 'case-a'],
                'harness.smoke_case': 'case-a'} | kwargs),
        ),
    )

    def schedule_rounds(adapter, loaded, build_result, cases, split, planned, artifacts_dir, **kwargs):
        measured.append((build_result.build_id, list(cases), planned, kwargs['name']))
        eval_dir = artifacts_dir / kwargs['name']
        eval_dir.mkdir(parents=True, exist_ok=True)
        summary_path = eval_dir / 'summary.json'
        summary_path.write_text('{}')
        return SimpleNamespace(status='finished', summary_path=summary_path, stop_detail=None)

    monkeypatch.setattr(rounds, 'schedule_rounds', schedule_rounds)

    def write(name, rounds_done=2, finished=None, **changed):
        path = loop.root / 'artifacts/loop' / name / 'summary.json'
        path.parent.mkdir(parents=True)
        jobs, loaded = [f'{name}-round-{n}' for n in range(1, rounds_done + 1)], settings.load()
        path.write_text(json.dumps(dict(
            schema_version=contract.SCHEMA_VERSIONS['round_summary'], agent=loaded.name, split='climb',
            corpus_version=loaded.splits.corpus_version, build_id=PIN, comparable_slots=loaded.comparable_slots(),
            cases={'case-a': [], 'case-b': []}, rounds=[dict(job_id=job) for job in jobs]) | changed))
        for job in jobs if finished else ():
            (loop.root / 'jobs' / job).mkdir(parents=True)
            # Harbor writes the local time without a zone.
            (loop.root / 'jobs' / job / 'result.json').write_text(json.dumps(dict(
                finished_at=finished.astimezone().replace(tzinfo=None).isoformat())))
        return path
    return SimpleNamespace(write=write, measured=measured)


def test_a_young_baseline_is_used_and_an_old_or_unfit_one_measured_again(loop, summaries, capsys):
    loaded = settings.load(baseline_max_age_days=14)
    loop.clock = datetime(2026, 11, 23, 12, tzinfo=timezone.utc)
    # Before the loop had summary schemas, a summary held its request and the build its trials recorded.
    old_format = dict(schema_version=None, request=dict(build='pinned', cases=['case-a', 'case-b']))
    for name, changed in (('young', {}), ('young-old-format', old_format | dict(side=PIN))):
        young = summaries.write(name, finished=loop.clock - timedelta(days=13), **changed)
        assert looprun.baseline('run-a', name, loaded) == young
    assert summaries.measured == []
    summaries.write('old', finished=loop.clock - timedelta(days=15))
    unfit = [('old', 'is 15.0 days old, past baseline_max_age_days 14'), ('missing', 'there is no')]
    for name, changed, why in (
            ('short', dict(rounds_done=1), 'has 1 rounds, not 2'),
            ('agent', dict(agent='toy'), "is for agent 'toy'"),
            ('split', dict(split='check'), "is for split 'check'"),
            ('corpus', dict(corpus_version='other'), "corpus_version 'other'"),
            ('cases', dict(cases={'case-a': []}), 'cases do not match'),
            ('build', dict(build_id='o' * 40), f"is build '{'o' * 40}'"),
            ('slots', dict(comparable_slots={}), 'comparable_slots differ'),
            ('build-old-format', old_format | dict(side='o' * 40), 'is not the pinned build')):
        summaries.write(name, finished=loop.clock, **changed)
        unfit.append((name, why))
    for name, why in unfit:
        assert looprun.baseline('run-a', name, loaded) == loop.root / 'artifacts/loop/run-a-baseline/summary.json'
        assert why in capsys.readouterr().err
    assert summaries.measured == [('pinned', ['case-a', 'case-b'], 2, 'run-a-baseline')] * len(unfit)
    # Without its jobs, a summary is as old as its file.
    (loop.root / 'jobs').rename(loop.root / 'gone')
    loop.clock = None
    assert looprun.baseline('run-a', 'old', loaded) == loop.root / 'artifacts/loop/old/summary.json'


def test_the_run_start_records_the_summary_iterate_finds(loop, summaries):
    summaries.write('young', finished=datetime.now(timezone.utc))
    assert loop.run('--run', 'run-a', '--baseline-name', 'young', '--set', 'run_max_iterations=0') == 0
    assert ledger._body(loop.entries()[0])['baseline_summary_sha256'] == hashlib.sha256(
        (loop.root / 'artifacts/loop/young/summary.json').read_bytes()).hexdigest()
    assert summaries.measured == []


def test_the_runs_spend_counts_the_baselines_check_rounds_an_iteration_made():
    assert looprun.spend(dict(cost_usd_equiv=20, baseline_check=dict(rounds=2, cost_usd_equiv=10))) == 30
    assert looprun.spend(dict(cost_usd_equiv=20)) == 20 and looprun.spend({}) == 0


def test_a_canary_name_is_fresh_each_time_and_a_confirmation_limit_is_found_in_its_logs(tmp_path, monkeypatch):
    assert re.fullmatch(r'run-a-canary-3-\d{8}T\d{6}', looprun.canary_name('run-a', 3))
    monkeypatch.setattr(confirmation, 'CONFIRMATIONS', tmp_path / 'confirmations')
    trial = tmp_path / 'confirmations' / ('c' * 40) / 'reviewbench/jobs/job-1/trial/agent'
    trial.mkdir(parents=True)
    assert not looprun.confirmation_limited('c' * 40, 'Round 1 failed (job-1)')
    (trial / 'daydream.stdout.log').write_text("error: You've hit your usage limit. Try again later.\n")
    assert looprun.confirmation_limited('c' * 40, 'Round 1 failed (job-1)')


@pytest.mark.parametrize('override', ['holdout_rounds=5', 'splits.holdout_max_uses=99'])
def test_set_refuses_held_out_rule_keys_on_start_and_resume(loop, capsys, override):
    assert loop.run('--run', 'run-a', '--set', override) == 2
    assert 'Refusing to override held-out rule setting' in capsys.readouterr().err
    assert not (loop.root / 'loop-runs/run-a').exists()
    assert loop.run('--run', 'run-a', '--set', 'run_max_iterations=0') == 0
    assert loop.run('--resume', 'run-a', '--set', override) == 2
    assert 'Refusing to override held-out rule setting' in capsys.readouterr().err


def test_set_concurrency_and_trial_retries_reach_the_round_runner_and_agent_flag_loads_custom_toml(
        tmp_path, monkeypatch, pinned_wheel):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(looprun, 'ROOT', tmp_path)
    monkeypatch.setattr(looprun, 'LOCKS', tmp_path)
    custom = tmp_path / 'custom-agent.toml'
    custom.write_text(settings.FILE.read_text().replace('adapters/review/noise.json', 'custom-noise.json'))
    write_noise_record(tmp_path / 'custom-noise.json', ['case-a'])
    seen_commands = []
    monkeypatch.setattr(looprun, 'prereqs', lambda loaded, adapter: None)
    monkeypatch.setattr(looprun, 'repository', lambda: 's' * 40)
    monkeypatch.setattr(review_strength, 'run_canary_round', lambda *_, **__: (STABLE, ('case-a',)))
    monkeypatch.setattr(looprun, 'prune', lambda *args, **kwargs: None)
    monkeypatch.setattr(looprun, 'pin_gap', lambda *args, **kwargs: None)
    monkeypatch.setattr(review_rounds, 'check_logins', lambda *args, **kwargs: None)

    def fake_generate(bench, upstream, catalog, request, split, build_file=None):
        del bench, upstream, split, build_file
        catalog.mkdir(parents=True, exist_ok=True)
        for index, case in enumerate(request['cases'], 1):
            (catalog / case / 'tests').mkdir(parents=True, exist_ok=True)
            (catalog / case / 'tests/task.json').write_text(json.dumps({'task_id': index, 'evaluation_id': index}))
        (catalog / 'catalog.json').write_text(json.dumps({
            'reviewbench_revision': 'rev-1',
            'split': 'dev',
            'judge': 'openai/gpt-6.1-sol',
            'daydream': {'source_commit': PIN},
            'reviewer': settings.load()['reviewer'],
            'tasks': request['cases'],
        }))

    def harbor(cmd, check=False):
        del check
        seen_commands.append(cmd)
        job = cmd[cmd.index('--job-name') + 1]
        catalog = Path(cmd[cmd.index('-p') + 1])
        jobs_out = Path(cmd[cmd.index('-o') + 1])
        write_job(jobs_out / job, catalog, {'case-a': counts(1, 1, 1, 0, 1, 1)}, build=PIN)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(review_rounds, '_generate', fake_generate)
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

    assert looprun.main([
        '--run', 'run-b', '--agent', str(custom),
        '--set', 'splits.climb_cases=["case-a"]',
        '--set', 'concurrency=4', '--set', 'trial_retries=3', '--set', 'run_max_iterations=0',
    ]) == 0
    assert len(seen_commands) == 2
    for cmd in seen_commands:
        assert cmd[cmd.index('-n') + 1] == '4'
        assert cmd[cmd.index('-r') + 1] == '3'
    start = ledger._body(ledger.read(tmp_path / 'loop-runs/run-b')[0])
    assert start['settings']['concurrency'] == 4 and start['settings']['trial_retries'] == 3
