"""loop.confirm over recorded Harbor jobs from a stand-in harbor run. Every number is made up."""
import json
import os
from pathlib import Path
import shutil
import subprocess
from types import SimpleNamespace

import pytest

from adapters.review import confirm as review_confirm
from benchmarks.aacr import convert as aacr_convert
from benchmarks.daydream import build
from benchmarks.reviewbench import convert
from loop import confirm, decide, evidence, ledger, rounds, settings
from test_aacr_report import write_job as write_aacr_job
from test_loop_rounds import argument, counts, write_job
from test_reviewbench import exported_task

PINNED, CANDIDATE, OTHER = build.BUILD['source_commit'], 'c' * 40, 'd' * 40
RB_CASES, AACR_CASES = ('case-t', 'case-u'), ('owner-project-2', 'owner-project-3')


def rb(covered: int, sent: int = 4) -> dict:
    """Two true matched findings of four reference findings, one valid unmatched one, and the rest judged wrong."""
    return counts(sent, 2, 2, 1, 4, covered)


# Each side's rounds: ReviewBench counts and AACR counts (expected, generated, matched, matched references).
BASELINE = dict(reviewbench=[rb(2), rb(2), rb(1)], aacr=[(4, 2, 2, 2), (4, 2, 1, 1), (4, 2, 2, 2)])
GAIN = [rb(3)] * 3


@pytest.fixture
def held_out(tmp_path, monkeypatch, pinned_wheel, candidate_build):
    """A repository root with stand-in sources: ReviewBench's test set is case-t and case-u; AACR holds out
    owner-project-2 to 4, and owner-project-4's commit is gone upstream, so it never converts."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(build, 'CANDIDATES', candidate_build.parents[1])
    exported = {'full': ['case-a', *RB_CASES], 'test': list(RB_CASES)}

    def export(upstream, destination, split, reviewer, judge):
        for name in exported[split]:
            exported_task(destination / name, name)
            (destination / name / 'tests/task.json').write_text(
                json.dumps({'task_id': exported['full'].index(name) + 1, 'evaluation_id': 7}))
        (destination / 'dataset.toml').write_text('')
        (destination / 'metric.py').write_text('')
    monkeypatch.setattr(convert, 'check_source', lambda upstream: None)
    monkeypatch.setattr(convert, 'export', export)

    records = [{'githubPrUrl': f'https://github.com/owner/project/pull/{number}', 'project_main_language': 'Go',
                'source_commit': 'a' * 40, 'target_commit': 'b' * 40,
                'comments': [{'path': 'main.go', 'note': 'verifier only reference', 'from_line': 1, 'to_line': 1}]}
               for number in (1, 2, 3, 4)]

    def write_task(record, output, daydream, build_file, reviewer=None, judge=None):
        task = output / aacr_convert.task_name(record)
        if task.name == 'owner-project-4':
            raise RuntimeError('commit unavailable')
        identity = build.BUILD if build_file is None else json.loads(Path(build_file).read_text())
        (task / 'tests').mkdir(parents=True)
        (task / 'tests/build.json').write_text(json.dumps({'source_commit': identity['source_commit']}))
        return task
    (tmp_path / 'holdout.txt').write_text('# held out\nowner-project-2\nowner-project-3\nowner-project-4\n')
    monkeypatch.setattr(aacr_convert, 'HOLDOUT', tmp_path / 'holdout.txt')
    monkeypatch.setattr(aacr_convert, 'load_records', lambda upstream: records)
    monkeypatch.setattr(aacr_convert, 'write_task', write_task)
    for name in rounds.LOGINS:
        (tmp_path / name).mkdir()
        monkeypatch.setenv(name, str(tmp_path / name))
    return tmp_path


def another_build(commit: str) -> None:
    """A second candidate build of ``commit``, beside the first."""
    folder = build.CANDIDATES / commit
    shutil.copytree(build.CANDIDATES / CANDIDATE, folder)
    identity = json.loads((folder / 'build.json').read_text())
    (folder / 'build.json').write_text(json.dumps({**identity, 'source_commit': commit}))


def harbor(monkeypatch, candidate: dict, *, broken: set = frozenset(), scored=(RB_CASES, AACR_CASES)) -> list[str]:
    """A stand-in harbor run that records each round of the ``scored`` cases as its side scored it. A
    (benchmark, round) in ``broken`` loses every trial of the candidate's first attempt, as a lost login would."""
    jobs = []

    def run(command, check):
        catalog, job = Path(argument(command, '-p')), argument(command, '--job-name')
        side = 'baseline' if 'baselines' in catalog.parts else 'candidate'
        benchmark, number = catalog.parent.name, int(job.split('-round-')[1].split('-')[0])
        commit = PINNED if side == 'baseline' else catalog.parents[1].name
        outcome = (BASELINE if side == 'baseline' else candidate)[benchmark][number - 1]
        lost = side == 'candidate' and (benchmark, number) in broken and job.endswith('attempt-1')
        cases = scored[benchmark == 'aacr']
        trials = {case: None if lost else outcome for case in cases}
        # Harbor's own table goes to the terminal; the command keeps it in its log.
        os.write(1, f'harbor {job} mean 0.123\n'.encode())
        if benchmark == 'reviewbench':
            write_job(Path(argument(command, '-o')) / job, catalog, trials, build=commit)
        else:
            write_aacr_job(Path(argument(command, '-o')) / job, catalog,
                           {case: 'raised' if lost else outcome for case in cases}, commit)
        jobs.append(job)
    monkeypatch.setattr(rounds, 'subprocess', SimpleNamespace(run=run))
    return jobs


@pytest.mark.parametrize('candidate, expected', [
    # A ReviewBench gain, with AACR as before.
    (dict(reviewbench=GAIN, aacr=BASELINE['aacr']), 'confirmed'),
    # The same gain, but AACR's balanced score falls to nothing.
    (dict(reviewbench=GAIN, aacr=[(4, 4, 0, 0)] * 3), 'regressed'),
    # The gain comes with twice the findings, so augmented precision falls from 3/4 to 3/8.
    (dict(reviewbench=[rb(3, sent=8)] * 3, aacr=BASELINE['aacr']), 'not-confirmed'),
    # No gain on ReviewBench, and no loss anywhere.
    (BASELINE, 'not-confirmed'),
])
def test_each_verdict_from_recorded_rounds_of_both_held_out_sets(held_out, monkeypatch, capfd, candidate, expected):
    jobs = harbor(monkeypatch, candidate)
    assert confirm.main(['--baseline', 'pinned', '--candidate', CANDIDATE]) == 0
    out, err = capfd.readouterr()
    assert (out, err) == (expected + '\n', '')
    assert len(jobs) == 12 and all(job.endswith('attempt-1') for job in jobs)
    here = held_out / 'confirmations' / CANDIDATE
    # Everything the command and Harbor printed is in its log, never on stdout.
    assert 'mean 0.123' in (here / 'confirm.log').read_text()
    # verdict.json holds the word and nothing else; the loop reads it through verdict().
    assert json.loads((here / 'verdict.json').read_text()) == {'verdict': expected}
    assert confirm.verdict(CANDIDATE) == expected
    result = json.loads((here / 'result.json').read_text())
    assert result['verdict'] == expected and result['baseline'] == PINNED and result['counted']
    # AACR's case whose commit is gone never converted, on either side, so both compare on the other two.
    assert {name: entry['matched'] for name, entry in result['benchmarks'].items()} == {
        'reviewbench': {'cases': 2, 'of': 2}, 'aacr': {'cases': 2, 'of': 2}}
    f1 = result['benchmarks']['reviewbench']['rule']['grounded_f1']
    assert f1['baseline'] == pytest.approx((2 / 3 + 2 / 3 + 2 / 5) / 3)
    # Twice the standard error of the difference; the candidate's three rounds agree unless it is the baseline again.
    assert f1['margin'] == pytest.approx(8 / 45 * (2 ** .5 if candidate is BASELINE else 1))
    # Baseline rounds are kept per baseline commit, and every job stays under confirmations/.
    for benchmark, split in (('reviewbench', 'test'), ('aacr', 'holdout')):
        summary = json.loads((held_out / f'confirmations/baselines/{PINNED}/{benchmark}/summary.json').read_text())
        assert summary['catalog_identity']['split'] == split and len(summary['rounds']) == 3
        assert len(list((here / benchmark / 'jobs').iterdir())) == 3
    assert not (held_out / 'jobs').exists() and not (held_out / 'artifacts').exists()
    assert json.loads((held_out / 'confirmations/uses.json').read_text()) == {'reviewbench-test': 2, 'aacr-holdout': 1}


def figure(baseline, candidate, margin):
    return dict(baseline=baseline, candidate=candidate, margin=margin)


@pytest.mark.parametrize('reviewbench, aacr, expected', [
    # Within the margins everywhere, and a ReviewBench gain.
    ((figure(.5, .51, .05), figure(.6, .56, .05)), (figure(.5, .46, .05), figure(.6, .56, .05)), 'confirmed'),
    # A ReviewBench gain of exactly nothing is no gain.
    ((figure(.5, .5, .05), figure(.6, .6, .05)), (figure(.5, .5, .05), figure(.6, .6, .05)), 'not-confirmed'),
    # AACR's match rate falls beyond its margin while its balanced score holds.
    ((figure(.5, .6, .05), figure(.6, .6, .05)), (figure(.5, .5, .05), figure(.6, .5, .05)), 'not-confirmed'),
    # ReviewBench's grounded F1 falls beyond its margin.
    ((figure(.5, .44, .05), figure(.6, .6, .05)), (figure(.5, .6, .05), figure(.6, .6, .05)), 'regressed'),
])
def test_the_rule_reads_each_figure_against_its_margin(reviewbench, aacr, expected):
    comparisons = dict(reviewbench=dict(rule=dict(zip(review_confirm.READS['reviewbench'], reviewbench))),
                       aacr=dict(rule=dict(zip(review_confirm.READS['aacr'], aacr))))
    assert review_confirm.rule(comparisons) == expected


def test_a_failed_round_gives_no_verdict_and_the_rerun_resumes_against_the_same_baseline(held_out, monkeypatch,
                                                                                       capfd):
    jobs = harbor(monkeypatch, dict(reviewbench=GAIN, aacr=BASELINE['aacr']), broken={('aacr', 2)})
    arguments = ['--baseline', 'pinned', '--candidate', CANDIDATE]
    assert confirm.main(arguments) == 2
    out, err = capfd.readouterr()
    here = held_out / 'confirmations' / CANDIDATE
    assert out == '' and 'confirm.log' in err
    assert 'Round 2 failed (candidate-aacr-round-2-attempt-1)' in (here / 'confirm.log').read_text()
    assert not (here / 'verdict.json').exists() and not (here / 'result.json').exists()
    assert not (held_out / 'confirmations/uses.json').exists() and confirm.verdict(CANDIDATE) is None
    # Started against the pinned build, it keeps that baseline.
    another_build(OTHER)
    with pytest.raises(ValueError, match='a confirmation keeps its baseline'):
        confirm.confirm(OTHER, CANDIDATE, limits=settings.load())
    finished = len(jobs)
    assert confirm.main(arguments) == 0 and capfd.readouterr().out == 'confirmed\n'
    # Only the failed round ran again, as a fresh job.
    assert jobs[finished:] == ['candidate-aacr-round-2-attempt-2', 'candidate-aacr-round-3-attempt-1']
    assert json.loads((held_out / 'confirmations/uses.json').read_text()) == {'reviewbench-test': 2, 'aacr-holdout': 1}


def test_one_verdict_per_candidate_and_none_once_a_set_is_used_up(held_out, monkeypatch, capfd):
    jobs = harbor(monkeypatch, BASELINE)
    (held_out / 'confirmations').mkdir()
    (held_out / 'confirmations/uses.json').write_text(json.dumps({'reviewbench-test': 9, 'aacr-holdout': 8}))
    assert confirm.confirm('pinned', CANDIDATE, limits=settings.load()) == 'not-confirmed'
    assert json.loads((held_out / 'confirmations/uses.json').read_text()) == {'reviewbench-test': 10,
                                                                             'aacr-holdout': 9}
    # No retry after not-confirmed, whatever the baseline.
    ran = len(jobs)
    another_build(OTHER)
    for baseline in ('pinned', OTHER):
        assert confirm.main(['--baseline', baseline, '--candidate', CANDIDATE]) == 2
        assert 'already has a verdict' in capfd.readouterr().err
    # ReviewBench's test set has given holdout_max_uses verdicts, so a new candidate is refused.
    assert confirm.main(['--baseline', 'pinned', '--candidate', OTHER]) == 2
    assert f'reviewbench-test gave 10 verdicts, holdout_max_uses: fresh held-out cases are needed ' \
           f'({confirm.FRESH_CASES_ISSUE})' in capfd.readouterr().err
    assert len(jobs) == ran and confirm.verdict(OTHER) is None
    # A verdict.json holding anything but the word is refused rather than read.
    (held_out / 'confirmations' / CANDIDATE / 'verdict.json').write_text(
        json.dumps({'verdict': 'not-confirmed', 'grounded_f1': .5}))
    with pytest.raises(ValueError, match='and nothing else'):
        confirm.verdict(CANDIDATE)


def test_a_pilot_scores_the_pinned_build_against_itself_on_the_first_cases_and_stays_out_of_the_count(
        held_out, monkeypatch, capfd):
    harbor(monkeypatch, BASELINE, scored=(['case-t'], ['owner-project-2']))
    assert confirm.main(['--baseline', 'pinned', '--candidate', PINNED, '--limit-cases', '1']) == 0
    assert capfd.readouterr().out == 'not-confirmed\n'
    pilot = held_out / 'confirmations/pilots/1'
    assert json.loads((pilot / PINNED / 'verdict.json').read_text()) == {'verdict': 'not-confirmed'}
    assert not json.loads((pilot / PINNED / 'result.json').read_text())['counted']
    for benchmark, case in (('reviewbench', 'case-t'), ('aacr', 'owner-project-2')):
        assert json.loads((pilot / 'baselines' / PINNED / benchmark / 'summary.json').read_text())['request'][
            'cases'] == [case]
    # The loop never sees it, and nothing was counted.
    assert confirm.verdict(PINNED) is None and not (held_out / 'confirmations/uses.json').exists()


@pytest.mark.parametrize('baseline, candidate, limit, message', [
    # A pilot of a candidate against the baseline would be a held-out verdict nobody counts.
    ('pinned', CANDIDATE, 1, 'the candidate is not the baseline'),
    ('pinned', PINNED, None, 'the candidate is the baseline'),
    ('pinned', PINNED, confirm.PILOT_MAX_CASES + 1, '--limit-cases must be from 1 to 2'),
])
def test_a_pilot_is_only_a_build_against_itself_on_a_few_cases(held_out, baseline, candidate, limit, message):
    with pytest.raises(ValueError, match=message):
        confirm.confirm(baseline, candidate, limits=settings.load(), limit=limit)
    assert not (held_out / 'confirmations/uses.json').exists()


def test_a_comparison_the_rule_cannot_make_is_counted_as_not_confirmed(held_out, monkeypatch):
    # The candidate sends no findings at all: its grounded F1 is undefined in every round.
    harbor(monkeypatch, dict(reviewbench=[counts(0, 0, 0, 0, 4, 0)] * 3, aacr=BASELINE['aacr']))
    assert confirm.confirm('pinned', CANDIDATE, limits=settings.load()) == 'not-confirmed'
    result = json.loads((held_out / f'confirmations/{CANDIDATE}/result.json').read_text())
    assert 'undefined' in result['benchmarks']['reviewbench']['unusable']
    assert confirm.uses(held_out / 'confirmations') == {'reviewbench-test': 2, 'aacr-holdout': 1}


def test_a_held_out_case_that_fails_to_convert_once_is_neither_left_out_nor_named(held_out, monkeypatch, capfd):
    real, failures = aacr_convert.write_task, ['owner-project-3']
    def flaky(record, output, daydream, build_file, *slots):
        if aacr_convert.task_name(record) in failures:
            failures.remove(aacr_convert.task_name(record))
            raise OSError('disk full')
        return real(record, output, daydream, build_file, *slots)
    monkeypatch.setattr(aacr_convert, 'write_task', flaky)
    harbor(monkeypatch, dict(reviewbench=GAIN, aacr=BASELINE['aacr']))
    assert confirm.main(['--baseline', 'pinned', '--candidate', CANDIDATE]) == 2
    # The loop records this error and pushes it; only the log, which stays here, names the case.
    log = Path('confirmations') / CANDIDATE / 'confirm.log'
    out, err = capfd.readouterr()
    assert out == '' and str(log) in err and 'owner-project-3' not in err
    assert "These cases failed to convert: {'owner-project-3'" in (held_out / log).read_text()
    # Nothing was counted and no partial catalog stays: the next run converts every case.
    assert not (held_out / 'confirmations/uses.json').exists()
    assert not (held_out / f'confirmations/baselines/{PINNED}/aacr/catalog').exists()
    assert confirm.confirm('pinned', CANDIDATE, limits=settings.load()) == 'confirmed'


def test_the_loop_cannot_be_pointed_at_confirmations_or_a_held_out_catalog(held_out, monkeypatch, capsys):
    harbor(monkeypatch, dict(reviewbench=GAIN, aacr=BASELINE['aacr']))
    loaded = settings.load()
    assert confirm.confirm('pinned', CANDIDATE, limits=loaded) == 'confirmed'
    summaries = [held_out / f'confirmations/baselines/{PINNED}/reviewbench/summary.json',
                 held_out / f'confirmations/{CANDIDATE}/reviewbench/summary.json']

    # loop.rounds: a held-out case is refused, and a name can't leave artifacts/loop/.
    (held_out / 'cases.txt').write_text('case-a\ncase-t\n')
    with pytest.raises(ValueError, match=r"Unknown ReviewBench task names in the dev set: \['case-t'\]"):
        rounds.run('pinned', held_out / 'cases.txt', 1, 'held-out', loaded=loaded)
    for name in ('../../confirmations', f'../../confirmations/{CANDIDATE}/reviewbench', '/tmp/x'):
        with pytest.raises(ValueError, match='plain folder name'):
            rounds.run('pinned', held_out / 'cases.txt', 1, name, loaded=loaded)
    # loop.decide: a held-out summary is refused, even with every setting it needs.
    limits = settings.load(sigma=.02, rounds=3, precision_margin=.03, wrong_findings_margin=.2, incomplete_margin=.5)
    monkeypatch.setattr(settings, 'load', lambda: limits)
    capsys.readouterr()
    assert decide.main(['--baseline', str(summaries[0]), '--candidate', str(summaries[1]), '--stage', 'climb']) == 2
    assert 'held-out rounds belong to loop.confirm' in json.loads(capsys.readouterr().out)['error']
    # loop.evidence: a held-out summary is refused and nothing is written.
    assert evidence.main(['--summary', str(summaries[0]), '--out', str(held_out / 'pack')]) == 1
    assert "the proposer reads the dev split's climb set only" in capsys.readouterr().err
    assert not (held_out / 'pack').exists()
    # The ledger: a run is a folder under loop-runs/, so confirmations/ can't be named.
    monkeypatch.setattr(ledger, 'RUNS', held_out / 'loop-runs')
    with pytest.raises(SystemExit):
        ledger.main(['show', '../confirmations'])
    assert 'A run is a folder name (no path separators)' in capsys.readouterr().err
    (held_out / 'confirmations/ledger.jsonl').write_text('')
    assert ledger.main(['verify', 'confirmations']) == 1
    assert str(held_out / 'loop-runs/confirmations') in capsys.readouterr().err


def test_sides_whose_catalogs_differ_by_a_dropped_case_are_compared_on_the_cases_both_hold():
    limits = settings.load(sigma=.02, rounds=3, precision_margin=.03, wrong_findings_margin=.2, incomplete_margin=.5)
    def side(cases):
        rows = {case: [rb(2), rb(2), rb(1)] for case in cases}
        return dict(catalog_identity=dict(reviewbench_revision='r', split='test', judge='j', daydream={}),
                    rounds=[dict(round=n + 1) for n in range(3)], cases=rows)
    # The candidate's catalog lost case-c, as a commit gone upstream would leave it.
    result = review_confirm.compare(side(['case-a', 'case-b', 'case-c']), side(['case-a', 'case-b']), 'reviewbench', limits)
    assert result['matched'] == dict(cases=2, of=3) and 'unusable' in result


def test_a_held_out_list_loads_only_inside_its_own_active_confirmation(tmp_path):
    holdout_file = tmp_path / 'holdout.txt'
    holdout_file.write_text('# secret held-out cases\nh1\nh2\nh3\n', encoding='utf-8')

    with pytest.raises(RuntimeError, match='active ConfirmContext'):
        confirm.ConfirmContext.require()

    loaded = settings.load()
    ctx = confirm.ConfirmContext(
        settings=loaded,
        baseline='b' * 40,
        candidate='c' * 40,
        out_dir=tmp_path / 'out',
        baselines_dir=tmp_path / 'baselines',
        root=tmp_path,
        held_out_sets=(confirm.HeldOutSet('fake-holdout', first_uses=0),),
        uses_snapshot={'fake-holdout': 0},
    )
    with pytest.raises(RuntimeError, match='active ConfirmContext'):
        ctx.load_holdout_list('fake-holdout', holdout_file)

    with ctx:
        assert confirm.ConfirmContext.require() is ctx
        with pytest.raises(ValueError, match='Unknown held-out set'):
            ctx.load_holdout_list('other-set', holdout_file)
        assert ctx.load_holdout_list('fake-holdout', holdout_file) == ('h1', 'h2', 'h3')

    worn_ctx = confirm.ConfirmContext(
        settings=loaded,
        baseline='b' * 40,
        candidate='c' * 40,
        out_dir=tmp_path / 'out2',
        baselines_dir=tmp_path / 'baselines',
        root=tmp_path,
        held_out_sets=(confirm.HeldOutSet('fake-holdout', first_uses=0),),
        uses_snapshot={'fake-holdout': loaded.splits.holdout_max_uses},
    )
    with worn_ctx, pytest.raises(confirm.HeldOutWornError, match='held-out-worn'):
        worn_ctx.load_holdout_list('fake-holdout', holdout_file)


def _write_fake_agent(tmp_path: Path) -> tuple[Path, Path, Path, Path]:
    agent_toml = tmp_path / 'fake_agent.toml'
    holdout_file = tmp_path / 'secret_holdout.txt'
    holdout_file.write_text('# private held-out cases\nho-case-1\nho-case-2\nho-case-3\n', encoding='utf-8')
    adapter_file = tmp_path / 'fake_confirm_adapter.py'
    calls_log = tmp_path / 'adapter_calls.jsonl'
    verdict_plan = tmp_path / 'verdict_plan.txt'
    verdict_plan.write_text('confirmed\n', encoding='utf-8')

    agent_toml.write_text(
        '''
name = "fake-agent"
records_dataset = "existentialbirds/loop-runs-fake"
noise_record_path = "fake/noise.json"
stage_names = ["solve"]
holdout_rule = "fake-rule"

[primary_metric]
name = "pass_rate"
direction = "maximize"
target_gain = 0.05

[[guards]]
name = "cost_per_case"
metric = "cost_per_case"
direction = "minimize"
margin_kind = "ratio"
margin_value = 1.25

[[slots]]
role = "solver"
comparable = true
[slots.config]
model = "fake-1"

[budgets]
rounds_max = 2
iteration_max_cost_usd_equiv = 10.0
iteration_max_wall_hours = 1.0
run_max_iterations = 5
run_max_cost_usd_equiv = 50.0
run_max_wall_hours = 2.0
plateau_iterations = 2
invalid_streak_stop = 2
limit_backoff_minutes = 5.0
max_unmerged_winners = 1
concurrency = 1
trial_retries = 0

[splits]
corpus_version = "fake-v1"
min_matched_fraction = 0.8
holdout_rounds = 2
holdout_max_uses = 2
baseline_max_age_days = 7.0
keep_rejected_jobs = 1
futility_stop = false
accept_z = 2.0
climb_cases = ["c1", "c2"]
check_cases = ["c3"]

[harness]
layout = "in_repo_dir"
location = "fake/harness"
baseline_commit = "base-0"
editable_paths = ["fake/harness/"]
protected_paths = ["fake/harness/tests/"]
max_diff_files = 2
max_diff_lines = 50
gate_timeout_seconds = 30
''',
        encoding='utf-8',
    )

    adapter_file.write_text(
        f'''
import json
from pathlib import Path
from loop import confirm as loop_confirm

HELD_OUT_SETS = (loop_confirm.HeldOutSet('fake-holdout', first_uses=0),)
HOLDOUT_PATH = Path({str(holdout_file)!r})
CALLS_LOG = Path({str(calls_log)!r})
VERDICT_PLAN = Path({str(verdict_plan)!r})


def run_confirm(ctx: loop_confirm.ConfirmContext) -> str:
    cases = ctx.load_holdout_list('fake-holdout', HOLDOUT_PATH)
    private_score = 0.9123
    with open(CALLS_LOG, 'a', encoding='utf-8') as handle:
        handle.write(json.dumps({{'candidate': ctx.candidate, 'cases': list(cases), 'score': private_score}}) + '\\n')
    print(f'internal heldout score={{private_score}} cases={{cases}}')
    return VERDICT_PLAN.read_text(encoding='utf-8').strip()


class ProtocolAdapter:
    HELD_OUT_SETS = HELD_OUT_SETS

    def confirm(self, agent_settings, baseline, candidate, out_dir):
        ctx = loop_confirm.ConfirmContext.require()
        cases = ctx.load_holdout_list('fake-holdout', HOLDOUT_PATH)
        with open(CALLS_LOG, 'a', encoding='utf-8') as handle:
            handle.write(json.dumps({{'candidate': candidate.commit, 'cases': list(cases)}}) + '\\n')
        return VERDICT_PLAN.read_text(encoding='utf-8').strip()
''',
        encoding='utf-8',
    )
    return agent_toml, holdout_file, calls_log, verdict_plan


def _trap_holdout_opens(monkeypatch, holdout_file: Path) -> None:
    import builtins

    target = holdout_file.resolve()
    real_open = builtins.open
    real_path_open = Path.open

    def guarded_open(file, *args, **kwargs):
        try:
            resolved = Path(file).resolve()
        except (TypeError, OSError):
            resolved = None
        if resolved == target:
            raise AssertionError(f'Run process must never open held-out file: {file}')
        return real_open(file, *args, **kwargs)

    def guarded_path_open(self, *args, **kwargs):
        if self.resolve() == target:
            raise AssertionError(f'Run process must never open held-out file: {self}')
        return real_path_open(self, *args, **kwargs)

    monkeypatch.setattr(builtins, 'open', guarded_open)
    monkeypatch.setattr(Path, 'open', guarded_path_open)


def _isolated(tmp_path: Path, agent_toml: Path, candidate: str, adapter: str = 'fake_confirm_adapter') -> str:
    env = {**os.environ, 'PYTHONPATH': os.pathsep.join([str(tmp_path), os.environ.get('PYTHONPATH', '')])}
    return confirm.confirm_isolated('base-0', candidate, agent_path=agent_toml, adapter_spec=adapter,
                                    root=tmp_path / 'confirmations', cwd=tmp_path, env=env)


def test_an_isolated_confirmation_gives_the_run_one_word_once_per_candidate_until_the_set_is_worn(
        tmp_path, monkeypatch):
    agent_toml, holdout_file, calls_log, verdict_plan = _write_fake_agent(tmp_path)
    _trap_holdout_opens(monkeypatch, holdout_file)
    folder = tmp_path / 'confirmations'
    printed = []
    real_run = subprocess.run

    def run(*args, **kwargs):
        result = real_run(*args, **kwargs)
        printed.append((result.stdout, result.stderr))
        return result
    monkeypatch.setattr(confirm.subprocess, 'run', run)

    def confirmed() -> list[str]:
        return [json.loads(line)['candidate'] for line in calls_log.read_text().splitlines()]

    # An adapter with the contract's confirm() method.
    assert _isolated(tmp_path, agent_toml, 'cand-1', 'fake_confirm_adapter:ProtocolAdapter') == 'confirmed'
    # Asked again, the stored word comes back, whatever the adapter would now say.
    verdict_plan.write_text('regressed\n')
    assert _isolated(tmp_path, agent_toml, 'cand-1', 'fake_confirm_adapter:ProtocolAdapter') == 'confirmed'
    assert confirmed() == ['cand-1'] and confirm.uses(folder) == {'fake-holdout': 1}

    # A run_confirm() adapter that prints its score and cases: they stay in the confirmation's own log.
    verdict_plan.write_text('not-confirmed\n')
    assert _isolated(tmp_path, agent_toml, 'cand-2') == 'not-confirmed'
    assert printed[-1] == ('not-confirmed\n', '')
    assert json.loads((folder / 'cand-2/verdict.json').read_text()) == {'verdict': 'not-confirmed'}
    log = (folder / 'cand-2/confirm.log').read_text()
    assert 'score=0.9123' in log and 'ho-case-1' in log

    # That was the last use holdout_max_uses allows.
    with pytest.raises(confirm.HeldOutWornError, match='held-out-worn'):
        _isolated(tmp_path, agent_toml, 'cand-3')
    assert confirmed() == ['cand-1', 'cand-2'] and confirm.uses(folder) == {'fake-holdout': 2}
    assert confirm.verdict('cand-3', root=folder) is None


def test_an_adapter_that_returns_more_than_the_word_gets_no_verdict(tmp_path):
    agent_toml, _, _, verdict_plan = _write_fake_agent(tmp_path)
    verdict_plan.write_text('{"verdict": "confirmed", "score": 0.9}\n')
    with pytest.raises(RuntimeError, match='Confirmation failed') as failure:
        _isolated(tmp_path, agent_toml, 'cand-bad')
    # Its held-out score stays in the log.
    assert '0.9' not in str(failure.value)
    assert 'Confirmation verdict must be one of' in (tmp_path / 'confirmations/cand-bad/confirm.log').read_text()
    assert not (tmp_path / 'confirmations/cand-bad/verdict.json').exists()
    assert not (tmp_path / 'confirmations/uses.json').exists()
