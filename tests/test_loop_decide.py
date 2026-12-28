"""loop.decide on made-up round summaries in the shape loop.rounds writes, plus a made-up agent with its own metrics (#769)."""
import json
from pathlib import Path
import statistics

import pytest

from adapters.review import slots as review_slots
from loop import contract, decide, settings, slots
from test_loop_rounds import counts

LIMITS = settings.load(sigma=0.02, rounds=3, precision_margin=0.03, wrong_findings_margin=0.2,
                       incomplete_margin=0.5)
JUDGE = slots.judge_name(LIMITS['judge'])
# Every case of the baseline: 1 of 2 matched findings true, 1 of 2 reference findings covered, and one
# unmatched finding judged valid. A winner covers both reference findings with the same findings.
BASE, WIN = counts(3, 2, 1, 1, 2, 1), counts(3, 2, 1, 1, 2, 2)
# The baseline's hard cases: nothing covered, and its unmatched finding judged wrong.
HARD = counts(3, 2, 0, 0, 2, 0)


def summary(per_case: list, rounds: int = 3, judge: str = JUDGE, cost: float | None = 2.5, seconds: float = 60,
            lost: str = 'failed') -> dict:
    """A summary over case-0, case-1, ...: each item is a case's counts in every round, or a list per round.
    A null is a trial that left no score, counted under ``lost``: failed, incomplete or missing from the job.
    Each round's cost and time are per scored trial."""
    cases = {f'case-{number}': item if isinstance(item, list) else [item] * rounds
             for number, item in enumerate(per_case)}
    entries = []
    for number in range(rounds):
        scored = sum(counts[number] is not None for counts in cases.values())
        entries.append(dict(round=number + 1, expected=len(cases), evaluated=scored,
                            **dict(dict(failed=0, incomplete=0, missing=0), **{lost: len(cases) - scored}),
                            cost_usd=None if cost is None else cost * scored, cost_trials=scored,
                            elapsed_seconds=seconds * scored))
    return dict(catalog_identity=dict(reviewbench_revision='r', split='dev', judge=judge, daydream={'version': 'v'},
                                      reviewer=LIMITS['reviewer']),
                side='s' * 40, rounds=entries, cases=cases)


def failed_guards(result: dict) -> list[str]:
    return [name for name, guard in result['guards'].items() if not guard['passed']]


def test_a_real_gain_is_accepted_and_reports_recall_and_precision_apart():
    result = decide.decide(summary([BASE] * 10), summary([WIN] * 10), 'climb', LIMITS)
    assert result['verdict'] == 'accept' and failed_guards(result) == []
    # Two standard deviations of the difference between two means of three rounds, at sigma 0.02.
    assert result['needed_gain'] == pytest.approx(2 * .02 * (2 / 3) ** .5)
    # Recall rose from 0.5 to 1 with precision unchanged, so grounded F1 rose from 0.5 to 2/3.
    assert result['gain']['grounded_recall'] == pytest.approx(.5)
    assert result['gain']['grounded_precision'] == result['gain']['augmented_precision'] == 0
    assert result['gain']['grounded_f1'] == pytest.approx(1 / 6)
    assert result['matched'] == dict(cases=10, of=10, fraction=1, min_fraction=.8)
    assert result['candidate']['mean']['cost_per_case'] == 2.5 and result['candidate']['mean']['seconds_per_case'] == 60


@pytest.mark.parametrize('candidate, failed', [
    # Two cases match three findings with one true: pooled grounded precision 10/22 against 1/2.
    (summary([WIN] * 8 + [counts(6, 3, 1, 3, 2, 2)] * 2), ['grounded_precision']),
    # The unmatched valid finding dropped: augmented precision 1/2 against 2/3.
    (summary([counts(2, 2, 1, 0, 2, 2)] * 10), ['augmented_precision']),
    # Half the cases add an unmatched finding judged wrong, with enough valid ones to hold augmented precision.
    (summary([WIN] * 5 + [counts(6, 2, 1, 3, 2, 2)] * 5), ['wrong_findings_per_case']),
    # Seven findings per case, all valid, against three.
    (summary([counts(7, 2, 1, 5, 2, 2)] * 10), ['findings_per_case']),
    # A flood of ten wrong unmatched findings per case, which grounded precision ignores.
    (summary([counts(13, 2, 1, 1, 2, 2)] * 10), ['augmented_precision', 'wrong_findings_per_case', 'findings_per_case']),
    # One case is left unscored in every round: one unfinished review per round against none.
    (summary([WIN] * 9 + [None], lost='failed'), ['unfinished']),
    (summary([WIN] * 9 + [None], lost='incomplete'), ['unfinished']),
    (summary([WIN] * 9 + [None], lost='missing'), ['unfinished']),
    # A quarter more than the baseline's 2.5 and 60 is allowed.
    (summary([WIN] * 10, cost=3.2), ['cost_per_case']),
    (summary([WIN] * 10, seconds=80), ['seconds_per_case']),
])
def test_a_gain_is_rejected_for_exactly_the_guards_it_breaks(candidate, failed):
    result = decide.decide(summary([BASE] * 10), candidate, 'climb', LIMITS)
    assert result['gain']['grounded_f1'] > result['needed_gain']
    assert result['verdict'] == 'reject' and failed_guards(result) == failed
    assert [reason.split()[0] for reason in result['reasons']] == failed


def test_a_candidate_that_fails_on_the_baselines_worst_cases_is_rejected_or_invalid():
    # Pooled over the cases each side scored, this copy of the baseline would gain about 0.1: 1/2 against 2/5.
    # It fails on one hard case in every round, and on the other in the first alone.
    dodger = summary([BASE] * 8 + [None, [None, HARD, HARD]], lost='missing')
    result = decide.decide(summary([BASE] * 8 + [HARD] * 2), dodger, 'climb', LIMITS)
    assert (result['matched']['cases'], result['matched']['fraction']) == (8, .8)
    assert result['verdict'] == 'reject' and result['gain']['grounded_f1'] == 0
    assert failed_guards(result) == ['unfinished']
    # Trials that never ran don't make the others look cheaper or faster.
    assert result['candidate']['mean']['cost_per_case'] == 2.5 and result['candidate']['mean']['seconds_per_case'] == 60
    # Failing on a third case leaves too few to compare, after its first round already.
    worse = [BASE] * 7 + [None] * 3
    for rounds in (1, 3):
        result = decide.decide(summary([BASE] * 7 + [HARD] * 3), summary(worse, rounds=rounds), 'climb', LIMITS)
        assert result['verdict'] == 'invalid' and 'Only 7 of 10 cases' in result['reasons'][0]


def test_a_gain_inside_the_threshold_is_rejected_and_the_check_stage_needs_a_gain_above_zero():
    baseline, small = summary([BASE] * 10), summary([WIN] + [BASE] * 9)
    climb = decide.decide(baseline, small, 'climb', LIMITS)
    assert 0 < climb['gain']['grounded_f1'] < climb['needed_gain']
    assert climb['verdict'] == 'reject' and climb['reasons'][0].startswith('The grounded F1 gain')
    assert failed_guards(climb) == []
    check = decide.decide(baseline, small, 'check', LIMITS)
    assert check['needed_gain'] == 0 and check['verdict'] == 'accept'
    same = decide.decide(baseline, summary([BASE] * 10), 'check', LIMITS)
    assert same['gain']['grounded_f1'] == 0 and same['verdict'] == 'reject'


def test_an_early_stop_rejects_once_the_threshold_is_out_of_reach_and_never_accepts():
    baseline = summary([BASE] * 10)
    # The same build: after one round the two remaining could still add 2/3 * 2 * 0.02 * sqrt(2) = 0.038,
    # above the threshold of 0.033; after two rounds the last could add only 0.019.
    first = decide.decide(baseline, summary([BASE] * 10, rounds=1), 'climb', LIMITS)
    assert first['verdict'] == 'continue' and first['early_stop']['best_final_gain'] == pytest.approx(
        2 / 3 * 2 * .02 * 2 ** .5)
    second = decide.decide(baseline, summary([BASE] * 10, rounds=2), 'climb', LIMITS)
    assert second['verdict'] == 'reject' and second['reasons'][0].startswith('After 2 of 3 rounds')
    # A clearly worse build stops after one round; a winner, even with every guard failing, continues.
    worse = decide.decide(baseline, summary([counts(3, 2, 1, 1, 2, 0)] * 10, rounds=1), 'climb', LIMITS)
    assert worse['verdict'] == 'reject'
    for rounds in (1, 2):
        winner = decide.decide(baseline, summary([counts(13, 2, 1, 1, 2, 2)] * 10, rounds=rounds), 'climb', LIMITS)
        assert winner['verdict'] == 'continue'
    off = settings.load(sigma=.02, rounds=3, precision_margin=.03, wrong_findings_margin=.2, incomplete_margin=.5,
                        futility_stop=False)
    assert decide.decide(baseline, summary([BASE] * 10, rounds=2), 'climb', off)['verdict'] == 'continue'


def test_summaries_that_cannot_be_compared_are_refused():
    baseline = summary([BASE] * 10)
    other_build = summary([WIN] * 10)
    other_build['catalog_identity']['daydream'] = {'version': 'candidate'}
    assert decide.decide(baseline, other_build, 'climb', LIMITS)['verdict'] == 'accept'
    for key in ('reviewbench_revision', 'split', 'judge'):
        other = summary([WIN] * 10)
        other['catalog_identity'][key] = 'other'
        with pytest.raises(ValueError, match=f'Refusing to compare summaries of different {key}'):
            decide.decide(baseline, other, 'climb', LIMITS)
    other = summary([WIN] * 10)
    other['catalog_identity']['reviewer'] = dict(LIMITS['reviewer'], model='deepseek/deepseek-v4-flash-0731')
    with pytest.raises(ValueError, match='Refusing to compare summaries of different reviewer'):
        decide.decide(baseline, other, 'climb', LIMITS)
    # Two summaries from before slots lack a recorded reviewer, so they cannot compare to the configured reviewer.
    legacy = [summary(per_case) for per_case in ([BASE] * 10, [WIN] * 10)]
    for side in legacy:
        del side['catalog_identity']['reviewer']
    with pytest.raises(ValueError, match=r"The baseline was made under the reviewer slot None"):
        decide.decide(*legacy, 'climb', LIMITS)
    for side in legacy:
        side['catalog_identity']['reviewer'] = dict(review_slots.LEGACY_REVIEWER)
        side['catalog_identity']['judge'] = 'openai/gpt-6.1-sol'
    with pytest.raises(ValueError, match=r'The baseline was judged by .* not the configured'):
        decide.decide(*legacy, 'climb', settings.load(reviewer=dict(review_slots.LEGACY_REVIEWER), judge=dict(
            LIMITS['judge'], model='gpt-7'), sigma=.02, rounds=3, precision_margin=.03, wrong_findings_margin=.2,
            incomplete_margin=.5))
    with pytest.raises(ValueError, match='different review cases'):
        decide.decide(baseline, summary([WIN] * 11), 'climb', LIMITS)
    with pytest.raises(ValueError, match='baseline needs 3 rounds and the candidate at most 3, not 3 and 4'):
        decide.decide(baseline, summary([WIN] * 10, rounds=4), 'climb', LIMITS)
    with pytest.raises(ValueError, match='not 2 and 2'):
        decide.decide(summary([BASE] * 10, rounds=2), summary([WIN] * 10, rounds=2), 'climb', LIMITS)
    # A figure no round can define makes the comparison invalid rather than guessed.
    unpriced = decide.decide(baseline, summary([WIN] * 10, cost=None), 'climb', LIMITS)
    assert unpriced['verdict'] == 'invalid' and unpriced['reasons'] == [
        'Undefined in some round on the matched cases: cost_per_case']


def test_the_command_prints_the_verdict_or_why_it_could_not_compare(tmp_path, monkeypatch, capsys):
    paths = {}
    for name, per_case in (('baseline', [BASE] * 10), ('candidate', [WIN] * 10)):
        paths[name] = tmp_path / f'{name}.json'
        paths[name].write_text(json.dumps(summary(per_case)))
    arguments = ['--baseline', str(paths['baseline']), '--candidate', str(paths['candidate']), '--stage', 'climb']
    # Without a noise record, no verdict is given.
    unmeasured = tmp_path / 'settings.toml'
    unmeasured.write_text(settings.FILE.read_text().replace('adapters/review/noise.json', 'missing-noise.json'))
    real_load = settings.load
    monkeypatch.setattr(settings, 'load', lambda: real_load(unmeasured))
    assert decide.main(arguments) == 2 and 'Missing noise record' in json.loads(capsys.readouterr().out)['error']
    monkeypatch.setattr(settings, 'load', lambda: LIMITS)
    assert decide.main(arguments) == 0
    assert json.loads(capsys.readouterr().out)['verdict'] == 'accept'


def test_self_check_counts_how_often_a_build_beats_itself():
    # Rounds that differ by one covered reference finding, inside the noise of sigma = 0.02.
    steady = summary([[WIN, BASE, WIN, BASE, WIN]] + [BASE] * 9, rounds=5)
    result = decide.self_check(steady, LIMITS)
    # Five rounds give 5 * 4 / 2 first pairs, each against the 3 pairs left.
    assert result['group_rounds'] == 2 and result['verdicts'] == {'reject': 30}
    assert result['beats_itself'] == result['beats_itself_on_gain'] == 0
    # Rounds that drift upwards: each covers two more of the 20 reference findings, so round r's F1 is
    # R / (0.5 + R) with R = 0.5 + 0.1r: 0.5, 0.545, 0.583, 0.615 and 0.643. By hand, the later pair's mean is
    # more than 2 * 0.02 above the earlier's for 01-23, 01-24, 01-34, 02-14, 02-34, 03-24 and 12-34.
    def drifting(better):
        return summary([[BASE] * (5 - number) + [better] * number for number in range(5)] * 2, rounds=5)
    drift = decide.self_check(drifting(WIN), LIMITS)
    assert drift['verdicts'] == {'accept': 7, 'reject': 23}
    assert drift['beats_itself'] == drift['beats_itself_on_gain'] == 7
    # The same gains with ten wrong findings each: the guards reject them, and the gain alone still counts.
    flood = decide.self_check(drifting(counts(13, 2, 1, 1, 2, 2)), LIMITS)
    assert (flood['beats_itself'], flood['beats_itself_on_gain']) == (0, 7)
    with pytest.raises(ValueError, match='at least two rounds'):
        decide.self_check(summary([BASE] * 10, rounds=1), LIMITS)


def test_a_candidate_that_matched_nothing_is_rejected_not_invalid():
    # Every review of a round came back empty: recall 0, and no matched finding to give a precision.
    empty = counts(0, 0, 0, 0, 2, 0)
    for candidate in (summary([empty] * 10, rounds=1), summary([[WIN, empty, WIN]] * 10)):
        result = decide.decide(summary([BASE] * 10), candidate, 'climb', LIMITS)
        assert result['verdict'] == 'reject' and 'matched no findings' in result['reasons'][0]


def test_two_summaries_without_cases_are_invalid_not_a_crash():
    result = decide.decide(summary([]), summary([]), 'climb', LIMITS)
    assert result['verdict'] == 'invalid' and result['matched']['fraction'] == 0


MINIMIZED = [
    dict(name='error_rate', metric='error_rate', direction='minimize',
         margin_kind='noise_derived', noise_key='error_margin'),
    dict(name='cost_usd', metric='cost_usd', direction='minimize', margin_kind='ratio', margin_value=1.25),
    dict(name='memory_mb', metric='memory_mb', direction='minimize', margin_kind='absolute', margin_value=512.0),
]
MAXIMIZED = [
    dict(name='precision', metric='precision', direction='maximize',
         margin_kind='noise_derived', noise_key='precision_margin'),
    dict(name='throughput', metric='throughput', direction='maximize', margin_kind='ratio', margin_value=0.8),
    dict(name='min_coverage', metric='coverage', direction='maximize', margin_kind='absolute', margin_value=0.75),
]


def synthetic_agent(folder: Path, primary: str, direction: str, guards: list[dict], futility_stop: bool = True) -> Path:
    """Settings for an agent with its own primary metric and guards; its noise record is ``noise.json`` beside them."""
    path = folder / f'synthetic-{futility_stop}.toml'
    path.write_text(f'''
name = "synthetic"
records_dataset = "existentialbirds/loop-runs-synthetic"
noise_record_path = {json.dumps(str(folder / 'noise.json'))}
stage_names = ["solve"]

[primary_metric]
name = {json.dumps(primary)}
direction = {json.dumps(direction)}
target_gain = 10.0
''' + ''.join('\n[[guards]]\n' + ''.join(f'{key} = {json.dumps(value)}\n' for key, value in guard.items())
                 for guard in guards) + f'''
[[slots]]
role = "solver"
comparable = true
[slots.config]
model = "synth-1"

[budgets]
rounds_max = 3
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
corpus_version = "synth-v1"
min_matched_fraction = 0.8
holdout_rounds = 2
holdout_max_uses = 5
baseline_max_age_days = 7.0
keep_rejected_jobs = 1
futility_stop = {str(futility_stop).lower()}
accept_z = 2.0
climb_cases = ["c0", "c1", "c2", "c3", "c4"]
check_cases = ["k0", "k1", "k2", "k3", "k4"]

[harness]
layout = "in_repo_dir"
location = "adapters/synth/harness"
baseline_commit = "abc1234"
editable_paths = ["adapters/synth/harness/"]
protected_paths = ["adapters/synth/harness/tests/"]
max_diff_files = 2
max_diff_lines = 50
gate_timeout_seconds = 30
''')
    return path


def synthetic_summary(per_case: list, rounds: int = 3, split: str = 'climb', build: str = 'candidate',
                      model: str = 'synth-1', metrics: dict | None = None) -> dict:
    """A summary over c0, c1, ...: each item is a case's metrics in every round, or None for a case left unscored.
    ``metrics`` is what each round recorded for the whole set of cases."""
    return dict(schema_version=contract.SCHEMA_VERSIONS['round_summary'], agent='synthetic', split=split,
                build_id=build, comparable_slots={'solver': {'model': model}}, corpus_version='synth-v1',
                rounds=[dict(round_number=number + 1, metrics=metrics or {}) for number in range(rounds)],
                cases={f'c{number}': [item] * rounds for number, item in enumerate(per_case)})


def synthetic_scorer(summary: dict, cases: list[str]) -> list[dict]:
    """Each round's mean of every metric over the cases, undefined where a case leaves it out."""
    result = []
    for number in range(len(summary['rounds'])):
        rows = [summary['cases'][case][number] for case in cases]
        result.append({key: None if any(row[key] is None for row in rows) else statistics.fmean(row[key] for row in rows)
                       for key in rows[0]})
    return result


def test_an_agents_lower_is_better_metric_and_guards_decide(tmp_path):
    (tmp_path / 'noise.json').write_text(json.dumps(dict(
        schema_version=contract.SCHEMA_VERSIONS['noise_record'], agent='synthetic', measured_at='2026-12-14T00:00:00Z',
        corpus_version='synth-v1', build_id='base', cases=['c0', 'c1', 'c2', 'c3', 'c4'],
        comparable_slots={'solver': {'model': 'synth-1'}}, rounds_measured=3, primary_metric='latency_ms', sigma=5.0,
        recommended_rounds=3, accept_z=2.0, target_gain=10.0, accept_thresholds={'3': 2.0 * 5.0 * (2 / 3) ** 0.5},
        guard_margins={'error_rate': 0.05}, canary_reference=None)))
    limits = settings.load(synthetic_agent(tmp_path, 'latency_ms', 'minimize', MINIMIZED))
    base = dict(latency_ms=100.0, error_rate=0.10, cost_usd=2.0, memory_mb=400.0)
    win = dict(latency_ms=85.0, error_rate=0.12, cost_usd=2.4, memory_mb=500.0)
    small = dict(base, latency_ms=95.0)

    def decided(candidate, stage='climb', limits=limits, **options):
        return decide.decide(synthetic_summary([base] * 5, split=stage, build='base'),
                             synthetic_summary(candidate, split=stage, **options), stage, limits, scorer=synthetic_scorer)

    # 15 ms faster, above the 2 * 5 * sqrt(2 / 3) = 8.16 needed, within every guard's limit.
    accepted = decided([win] * 5)
    assert accepted['verdict'] == 'accept' and accepted['needed_gain'] == pytest.approx(8.165, abs=.001)
    assert accepted['gain'] == {'latency_ms': 15}
    assert {name: guard['limit'] for name, guard in accepted['guards'].items()} == pytest.approx(
        {'error_rate': .15, 'cost_usd': 2.5, 'memory_mb': 512})
    # 5 ms faster is inside the noise, but any gain passes the check stage.
    rejected = decided([small] * 5)
    assert rejected['verdict'] == 'reject' and failed_guards(rejected) == []
    assert decided([small] * 5, stage='check')['verdict'] == 'accept'
    for change, guard in ((dict(error_rate=0.16), 'error_rate'), (dict(cost_usd=2.6), 'cost_usd'),
                          (dict(memory_mb=520.0), 'memory_mb')):
        over = decided([win | change] * 5)
        assert over['verdict'] == 'reject' and failed_guards(over) == [guard]

    low = decided([win] * 3 + [None] * 2)
    assert low['verdict'] == 'invalid' and 'Only 3 of 5 cases' in low['reasons'][0]
    undefined = decided([win | dict(latency_ms=None)] * 5)
    assert undefined['verdict'] == 'reject' and 'latency_ms' in undefined['reasons'][0]

    # No faster so far: noise could still give 2/3 * 2 * 5 * sqrt(2) = 9.43 after one round, only 4.71 after two.
    assert decided([base] * 5, rounds=1)['verdict'] == 'continue'
    assert decided([base] * 5, rounds=2)['verdict'] == 'reject'
    patient = settings.load(synthetic_agent(tmp_path, 'latency_ms', 'minimize', MINIMIZED, futility_stop=False))
    assert decided([base] * 5, rounds=2, limits=patient)['verdict'] == 'continue'

    # Without a scorer, the metrics each round recorded stand when every case matched, and only then.
    recorded = synthetic_summary([base] * 5, build='base', metrics=base)
    assert decide.decide(recorded, synthetic_summary([win] * 5, metrics=win), 'climb', limits)['verdict'] == 'accept'
    with pytest.raises(ValueError, match='matched subset of cases requires a scorer'):
        decide.decide(recorded, synthetic_summary([win] * 4 + [None], metrics=win), 'climb', limits)

    with pytest.raises(ValueError, match='Refusing to compare summaries of different solver'):
        decided([win] * 5, model='other-model')
    for split, message in (('holdout', 'held-out rounds belong to loop.confirm'),
                           ('check', "Refusing to compare 'check' rounds at stage 'climb'")):
        with pytest.raises(ValueError, match=message):
            decide.decide(synthetic_summary([base] * 5, split=split, build='base'),
                          synthetic_summary([win] * 5, split=split), 'climb', limits, scorer=synthetic_scorer)

    checked = decide.self_check(synthetic_summary([base] * 5, rounds=4), limits, scorer=synthetic_scorer)
    assert checked['verdicts'] == {'reject': 6}


def test_a_higher_is_better_guard_is_a_floor_of_each_kind(tmp_path):
    limits = settings.load(synthetic_agent(tmp_path, 'score', 'maximize', MAXIMIZED),
                           sigma=0.02, rounds=3, precision_margin=0.05)
    base = dict(score=0.50, precision=0.80, throughput=100.0, coverage=0.80)
    win = dict(score=0.60, precision=0.76, throughput=82.0, coverage=0.75)

    def decided(candidate):
        return decide.decide(synthetic_summary([base] * 5, build='base'), synthetic_summary([candidate] * 5),
                             'climb', limits, scorer=synthetic_scorer)

    assert decided(win)['verdict'] == 'accept'
    for change, guard in ((dict(precision=0.74), 'precision'), (dict(throughput=79.0), 'throughput'),
                          (dict(coverage=0.74), 'min_coverage')):
        under = decided(win | change)
        assert under['verdict'] == 'reject' and failed_guards(under) == [guard]
