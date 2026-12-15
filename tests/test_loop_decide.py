"""loop.decide on made-up round summaries in the shape loop.rounds writes, plus generic agent tests (#769)."""
import ast
import json
from pathlib import Path
import random
import statistics

import pytest

from adapters.review import metrics as review_metrics
from adapters.review import slots as review_slots
from loop import contract, decide, settings, slots
from test_loop_rounds import counts

ROOT = Path(__file__).resolve().parents[1]

LIMITS = settings.load(sigma=0.02, rounds=3, precision_margin=0.03, wrong_findings_margin=0.2,
                       incomplete_margin=0.5)
JUDGE = slots.judge_name(LIMITS['judge'])
# Every case of the baseline: 1 of 2 matched findings true, 1 of 2 reference findings covered, and one
# unmatched finding judged valid. A winner covers both reference findings with the same findings.
BASE, WIN = counts(3, 2, 1, 1, 2, 1), counts(3, 2, 1, 1, 2, 2)
# The baseline's hard cases: nothing covered, and its unmatched finding judged wrong.
HARD = counts(3, 2, 0, 0, 2, 0)


def summary(per_case: list, rounds: int = 3, judge: str = JUDGE, cost: float | None = 2.5, seconds: float = 60,
            missing: int = 0) -> dict:
    """A summary over case-0, case-1, ...: each item is a case's counts in every round, or a list per round.
    A null is a trial that left no score (failed, or missing from the job when ``missing`` says so);
    each round's cost and time are per scored trial."""
    cases = {f'case-{number}': item if isinstance(item, list) else [item] * rounds
             for number, item in enumerate(per_case)}
    entries = []
    for number in range(rounds):
        scored = sum(counts[number] is not None for counts in cases.values())
        entries.append(dict(round=number + 1, expected=len(cases), failed=len(cases) - scored - missing,
                            missing=missing, incomplete=0,
                            evaluated=scored,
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
    assert result['needed_gain'] == pytest.approx(LIMITS.accept_threshold(3))
    # Recall rose from 0.5 to 1 with precision unchanged, so grounded F1 rose from 0.5 to 2/3.
    assert result['gain']['grounded_recall'] == pytest.approx(.5)
    assert result['gain']['grounded_precision'] == result['gain']['augmented_precision'] == 0
    assert result['gain']['grounded_f1'] == pytest.approx(1 / 6)
    assert result['matched'] == dict(cases=10, of=10, fraction=1, min_fraction=.8)
    assert len(result['candidate']['rounds']) == 3 and result['candidate']['mean']['cost_per_case'] == 2.5
    json.dumps(result, allow_nan=False)


@pytest.mark.parametrize('candidate, failed', [
    # Two cases match three findings with one true: pooled grounded precision 10/22 against 1/2.
    (summary([WIN] * 8 + [counts(6, 3, 1, 3, 2, 2)] * 2), ['grounded_precision']),
    # The unmatched valid finding dropped: augmented precision 1/2 against 2/3.
    (summary([counts(2, 2, 1, 0, 2, 2)] * 10), ['augmented_precision']),
    # Half the cases add an unmatched finding judged wrong, with enough valid ones to hold augmented precision.
    (summary([WIN] * 5 + [counts(6, 2, 1, 3, 2, 2)] * 5), ['wrong_findings_per_case']),
    # Seven findings per case, all valid, against three.
    (summary([counts(7, 2, 1, 5, 2, 2)] * 10), ['findings_per_case']),
    # One case fails in every round: one failed review per round against none.
    (summary([WIN] * 9 + [None]), ['unfinished']),
    (summary([WIN] * 9 + [None], missing=1), ['unfinished']),
    (summary([WIN] * 10, cost=3.2), ['cost_per_case']),
    (summary([WIN] * 10, seconds=80), ['seconds_per_case']),
])
def test_each_guard_rejects_a_gain_on_its_own(candidate, failed):
    result = decide.decide(summary([BASE] * 10), candidate, 'climb', LIMITS)
    assert result['gain']['grounded_f1'] > result['needed_gain']
    assert result['verdict'] == 'reject' and failed_guards(result) == failed and len(result['reasons']) == 1
    assert result['reasons'][0].startswith(failed[0])


def test_a_flood_raises_recall_and_f1_but_is_rejected():
    flood = summary([counts(13, 2, 1, 1, 2, 2)] * 10)
    result = decide.decide(summary([BASE] * 10), flood, 'climb', LIMITS)
    # Grounded precision ignores the ten unmatched findings judged wrong in every case.
    assert result['gain']['grounded_recall'] == pytest.approx(.5) and result['gain']['grounded_precision'] == 0
    assert result['gain']['grounded_f1'] > result['needed_gain']
    assert result['verdict'] == 'reject'
    assert failed_guards(result) == ['augmented_precision', 'wrong_findings_per_case', 'findings_per_case']
    assert result['guards']['wrong_findings_per_case']['candidate'] == 10


def test_a_candidate_that_fails_on_the_baselines_worst_cases_is_rejected_or_invalid():
    baseline = summary([BASE] * 8 + [HARD] * 2)
    dodger = summary([BASE] * 8 + [None] * 2)
    # Pooled over the cases each scored, the dodger would look better than the baseline it copies.
    every, easy = sorted(baseline['cases']), sorted(baseline['cases'])[:8]
    assert decide.means(decide.side_rounds(dodger, easy))['grounded_f1'] > decide.means(
        decide.side_rounds(baseline, every))['grounded_f1']
    result = decide.decide(baseline, dodger, 'climb', LIMITS)
    assert decide.matched_cases(baseline, dodger) == easy and result['matched']['fraction'] == .8
    assert result['verdict'] == 'reject' and result['gain']['grounded_f1'] == 0
    assert failed_guards(result) == ['unfinished'] and len(result['reasons']) == 2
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
    assert 'guards' not in second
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
    assert result['group_rounds'] == 2 and result['decisions'] == 10 * 3
    assert result['beats_itself'] == result['beats_itself_on_gain'] == 0 and result['verdicts'] == {'reject': 30}
    # Rounds that drift upwards well beyond it: the later rounds beat the earlier ones.
    drifting = summary([[BASE] * (5 - number) + [WIN] * number for number in range(5)] * 2, rounds=5)
    drift = decide.self_check(drifting, LIMITS)
    assert 0 < drift['beats_itself'] < 30 and drift['verdicts']['accept'] == drift['beats_itself']
    assert drift['beats_itself_on_gain'] >= drift['beats_itself']
    with pytest.raises(ValueError, match='at least two rounds'):
        decide.self_check(summary([BASE] * 10, rounds=1), LIMITS)


def test_a_candidate_that_matched_nothing_is_rejected_not_invalid():
    # Every review came back empty: recall 0, and no matched finding to give a precision.
    empty = counts(0, 0, 0, 0, 2, 0)
    for stage, rounds in (('climb', 3), ('check', 3), ('climb', 1)):
        result = decide.decide(summary([BASE] * 10), summary([empty] * 10, rounds=rounds), stage, LIMITS)
        assert result['verdict'] == 'reject' and 'matched no findings' in result['reasons'][0]
        assert 'grounded_precision' in result['reasons'][0]


def test_two_summaries_without_cases_are_invalid_not_a_crash():
    empty = summary([])
    result = decide.decide(empty, summary([]), 'climb', LIMITS)
    assert result['verdict'] == 'invalid' and result['matched']['fraction'] == 0


def test_loop_decide_imports_nothing_from_benchmarks_or_adapters_and_has_no_review_metric_names():
    source = (ROOT / 'loop/decide.py').read_text(encoding='utf-8')
    tree = ast.parse(source, filename='loop/decide.py')
    imported: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.append(node.module)
    forbidden = [name for name in imported if name == 'benchmarks' or name.startswith(('benchmarks.', 'adapters'))]
    assert forbidden == []
    for metric_name in (
        *review_metrics.METRICS,
        'findings_per_case',
        'wrong_findings_per_case',
        'unfinished',
        'cost_per_case',
        'seconds_per_case',
        'precision_margin',
        'wrong_findings_margin',
        'incomplete_margin',
    ):
        assert metric_name not in source


def test_review_adapter_metrics_matches_explicit_scorer_call():
    base = summary([BASE] * 10)
    cand = summary([WIN] * 10)
    compat = decide.decide(base, cand, 'climb', LIMITS)
    explicit = decide.decide(
        base,
        cand,
        'climb',
        LIMITS,
        scorer=review_metrics.side_rounds,
        differing_identity_keys=review_metrics.DIFFERING_IDENTITY_KEYS,
        score_metrics=review_metrics.METRICS,
        gain_metrics=review_metrics.METRICS,
        primary_metric_label=review_metrics.PRIMARY_METRIC_LABEL,
        undefined_candidate_reason=review_metrics.UNDEFINED_CANDIDATE_REASON,
    )
    assert explicit == compat


def _write_synthetic_agent(
    tmp_path: Path,
    *,
    primary_name: str = 'latency_ms',
    primary_direction: str = 'minimize',
    guards: list[dict[str, object]] | None = None,
    noise_record: dict[str, object] | None = None,
    futility_stop: bool = True,
    min_matched_fraction: float = 0.8,
) -> Path:
    noise_path = tmp_path / 'noise.json'
    if noise_record is not None:
        noise_path.write_text(json.dumps(noise_record), encoding='utf-8')
    guard_blocks = guards or [
        dict(name='error_rate', metric='error_rate', direction='minimize',
             margin_kind='noise_derived', noise_key='error_margin'),
        dict(name='cost_usd', metric='cost_usd', direction='minimize',
             margin_kind='ratio', margin_value=1.25),
        dict(name='memory_mb', metric='memory_mb', direction='minimize',
             margin_kind='absolute', margin_value=512.0),
    ]
    guards_toml = '\n'.join(
        '\n'.join([
            '[[guards]]',
            f'name = {json.dumps(g["name"])}',
            f'metric = {json.dumps(g["metric"])}',
            f'direction = {json.dumps(g["direction"])}',
            f'margin_kind = {json.dumps(g["margin_kind"])}',
            *( [f'margin_value = {g["margin_value"]}'] if 'margin_value' in g and g['margin_value'] is not None else [] ),
            *( [f'noise_key = {json.dumps(g["noise_key"])}'] if 'noise_key' in g and g['noise_key'] is not None else [] ),
        ])
        for g in guard_blocks
    )
    agent_path = tmp_path / 'synthetic.toml'
    agent_path.write_text(
        f'''
name = "synthetic"
records_dataset = "existentialbirds/loop-runs-synthetic"
noise_record_path = {json.dumps(str(noise_path))}
stage_names = ["solve"]

[primary_metric]
name = {json.dumps(primary_name)}
direction = {json.dumps(primary_direction)}
target_gain = 10.0

{guards_toml}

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
min_matched_fraction = {min_matched_fraction}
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
''',
        encoding='utf-8',
    )
    return agent_path


def _synthetic_summary(
    per_case: list[dict[str, float | None] | list[dict[str, float | None] | None] | None],
    *,
    rounds: int = 3,
    split: str = 'climb',
    build_id: str = 'base-build',
    corpus_version: str = 'synth-v1',
    model: str = 'synth-1',
) -> dict:
    cases = {
        f'c{i}': item if isinstance(item, list) else [item] * rounds
        for i, item in enumerate(per_case)
    }
    round_entries = []
    for r in range(rounds):
        scored = sum(records[r] is not None for records in cases.values())
        round_entries.append(
            dict(
                round_number=r + 1,
                job_id=f'job-{r + 1}',
                expected=len(cases),
                missing=0,
                evaluated=scored,
                failed=len(cases) - scored,
                incomplete=0,
                completed_empty=0,
                elapsed_seconds=10.0 * scored,
                cost_usd=1.0 * scored,
                cost_trials=scored,
                tokens=dict(input_tokens=0, cache_tokens=0, output_tokens=0, total_tokens=0),
                metrics={},
                trial_record_refs=[],
            )
        )
    return dict(
        schema_version=contract.SCHEMA_VERSIONS['round_summary'],
        agent='synthetic',
        split=split,
        build_id=build_id,
        comparable_slots={'solver': {'model': model}},
        corpus_version=corpus_version,
        rounds=round_entries,
        scores={},
        cases=cases,
    )


def _synthetic_scorer(summary: dict, cases: list[str]) -> list[dict[str, float | None]]:
    metric_keys = sorted({k for c in cases for r in summary['cases'][c] if r is not None for k in r})
    out: list[dict[str, float | None]] = []
    for idx in range(len(summary['rounds'])):
        rows = [summary['cases'][c][idx] for c in cases]
        out.append({
            key: None
            if any(row is None or row.get(key) is None for row in rows)
            else statistics.fmean(float(row[key]) for row in rows)  # type: ignore[index,arg-type]
            for key in metric_keys
        })
    return out


def test_synthetic_agent_lower_is_better_and_all_guard_kinds(tmp_path):
    noise_record = dict(
        schema_version=contract.SCHEMA_VERSIONS['noise_record'],
        agent='synthetic',
        measured_at='2026-12-14T00:00:00Z',
        corpus_version='synth-v1',
        build_id='base-build',
        cases=['c0', 'c1', 'c2', 'c3', 'c4'],
        comparable_slots={'solver': {'model': 'synth-1'}},
        rounds_measured=3,
        primary_metric='latency_ms',
        sigma=5.0,
        recommended_rounds=3,
        accept_z=2.0,
        target_gain=10.0,
        accept_thresholds={'3': 2.0 * 5.0 * (2 / 3) ** 0.5},
        guard_margins={'error_rate': 0.05},
        canary_reference=None,
    )
    agent_path = _write_synthetic_agent(tmp_path, noise_record=noise_record)
    limits = settings.load(agent_path)

    base_case = dict(latency_ms=100.0, error_rate=0.10, cost_usd=2.0, memory_mb=400.0)
    win_case = dict(latency_ms=85.0, error_rate=0.12, cost_usd=2.4, memory_mb=500.0)
    base = _synthetic_summary([base_case] * 5, build_id='base-build')

    # Accept: latency dropped by 15ms (> ~8.16ms threshold) and all 3 guards pass.
    accepted = decide.decide(
        base,
        _synthetic_summary([win_case] * 5, build_id='cand-win'),
        'climb',
        limits,
        scorer=_synthetic_scorer,
    )
    assert accepted['verdict'] == 'accept'
    assert accepted['gain']['latency_ms'] == pytest.approx(15.0)
    assert all(g['passed'] for g in accepted['guards'].values())
    assert accepted['guards']['error_rate']['limit'] == pytest.approx(0.15)
    assert accepted['guards']['cost_usd']['limit'] == pytest.approx(2.5)
    assert accepted['guards']['memory_mb']['limit'] == pytest.approx(512.0)

    # Reject on primary metric (improved by 5ms, inside ~8.16ms threshold); check stage accepts (> 0).
    small_case = dict(latency_ms=95.0, error_rate=0.10, cost_usd=2.0, memory_mb=400.0)
    small_reject = decide.decide(
        base,
        _synthetic_summary([small_case] * 5, build_id='cand-small'),
        'climb',
        limits,
        scorer=_synthetic_scorer,
    )
    assert small_reject['verdict'] == 'reject'
    assert small_reject['reasons'] == [
        f"The latency_ms gain 5 does not exceed {small_reject['needed_gain']:.4g}"
    ]
    check_accept = decide.decide(
        _synthetic_summary([base_case] * 5, split='check', build_id='base-build'),
        _synthetic_summary([small_case] * 5, split='check', build_id='cand-small'),
        'check',
        limits,
        scorer=_synthetic_scorer,
    )
    assert check_accept['verdict'] == 'accept'

    # Reject on each guard kind independently.
    for case_override, failed_guard in (
        (dict(win_case, error_rate=0.16), 'error_rate'),     # noise_derived: 0.16 > 0.15
        (dict(win_case, cost_usd=2.6), 'cost_usd'),         # ratio: 2.6 > 2.5
        (dict(win_case, memory_mb=520.0), 'memory_mb'),     # absolute: 520 > 512
    ):
        res = decide.decide(
            base,
            _synthetic_summary([case_override] * 5, build_id='cand-guard'),
            'climb',
            limits,
            scorer=_synthetic_scorer,
        )
        assert res['verdict'] == 'reject'
        assert [k for k, v in res['guards'].items() if not v['passed']] == [failed_guard]
        assert len(res['reasons']) == 1 and res['reasons'][0].startswith(failed_guard)

    # Invalid on low matched fraction (3/5 = 0.6 < 0.8).
    low_match = decide.decide(
        base,
        _synthetic_summary([win_case] * 3 + [None, None], build_id='cand-low-match'),
        'climb',
        limits,
        scorer=_synthetic_scorer,
    )
    assert low_match['verdict'] == 'invalid'
    assert 'Only 3 of 5 cases' in low_match['reasons'][0]

    # Reject when candidate leaves primary metric undefined while baseline defines it.
    undef_cand = decide.decide(
        base,
        _synthetic_summary([dict(win_case, latency_ms=None)] * 5, build_id='cand-undef'),
        'climb',
        limits,
        scorer=_synthetic_scorer,
    )
    assert undef_cand['verdict'] == 'reject'
    assert 'latency_ms' in undef_cand['reasons'][0]

    # Early futility reject (after 2 of 3 rounds, 0 gain + 1/3 * 2 * 5 * sqrt(2) = 4.71 <= 8.16)
    # and continue (after 1 of 3 rounds, 0 gain + 2/3 * 2 * 5 * sqrt(2) = 9.43 > 8.16).
    early_continue = decide.decide(
        base,
        _synthetic_summary([base_case] * 5, rounds=1, build_id='cand-r1'),
        'climb',
        limits,
        scorer=_synthetic_scorer,
    )
    assert early_continue['verdict'] == 'continue'
    early_reject = decide.decide(
        base,
        _synthetic_summary([base_case] * 5, rounds=2, build_id='cand-r2'),
        'climb',
        limits,
        scorer=_synthetic_scorer,
    )
    assert early_reject['verdict'] == 'reject'
    assert early_reject['reasons'][0].startswith('After 2 of 3 rounds')

    # futility_stop = false always continues before planned rounds.
    nofut_dir = tmp_path / 'nofut'
    nofut_dir.mkdir()
    no_futility = settings.load(
        _write_synthetic_agent(nofut_dir, futility_stop=False, noise_record=noise_record)
    )
    assert decide.decide(
        base,
        _synthetic_summary([base_case] * 5, rounds=2, build_id='cand-r2'),
        'climb',
        no_futility,
        scorer=_synthetic_scorer,
    )['verdict'] == 'continue'

    # RoundSummary with precomputed per-round metrics works without a custom scorer when all cases match.
    pre_base = _synthetic_summary([base_case] * 5, build_id='pre-base')
    pre_win = _synthetic_summary([win_case] * 5, build_id='pre-win')
    for entry in pre_base['rounds']:
        entry['metrics'] = dict(base_case)
    for entry in pre_win['rounds']:
        entry['metrics'] = dict(win_case)
    assert decide.decide(pre_base, pre_win, 'climb', limits)['verdict'] == 'accept'

    # Held-out split is refused; mismatched split is refused; comparable slot change is refused.
    with pytest.raises(ValueError, match='held-out rounds belong to loop.confirm'):
        decide.decide(
            _synthetic_summary([base_case] * 5, split='holdout'),
            _synthetic_summary([win_case] * 5, split='holdout', build_id='cand'),
            'climb',
            limits,
            scorer=_synthetic_scorer,
        )
    with pytest.raises(ValueError, match='Refusing to compare'):
        decide.decide(
            _synthetic_summary([base_case] * 5, split='check'),
            _synthetic_summary([win_case] * 5, split='check', build_id='cand'),
            'climb',
            limits,
            scorer=_synthetic_scorer,
        )
    with pytest.raises(ValueError, match='Refusing to compare summaries of different solver'):
        decide.decide(
            base,
            _synthetic_summary([win_case] * 5, build_id='cand', model='other-model'),
            'climb',
            limits,
            scorer=_synthetic_scorer,
        )

    # self_check uses declared primary_metric.name, not hardcoded review metrics.
    steady = _synthetic_summary([base_case] * 5, rounds=4)
    sc = decide.self_check(steady, limits, scorer=_synthetic_scorer)
    assert sc['group_rounds'] == 2 and sc['verdicts'] == {'reject': 6} and sc['beats_itself'] == 0


def test_maximize_guards_for_noise_ratio_and_absolute(tmp_path):
    agent_path = _write_synthetic_agent(
        tmp_path,
        primary_name='score',
        primary_direction='maximize',
        guards=[
            dict(name='precision', metric='precision', direction='maximize',
                 margin_kind='noise_derived', noise_key='precision_margin'),
            dict(name='throughput', metric='throughput', direction='maximize',
                 margin_kind='ratio', margin_value=0.8),
            dict(name='min_coverage', metric='coverage', direction='maximize',
                 margin_kind='absolute', margin_value=0.75),
        ],
    )
    limits = settings.load(agent_path, sigma=0.02, rounds=3, precision_margin=0.05)
    base_case = dict(score=0.50, precision=0.80, throughput=100.0, coverage=0.80)
    win_case = dict(score=0.60, precision=0.76, throughput=82.0, coverage=0.75)
    base = _synthetic_summary([base_case] * 5, build_id='base')
    assert decide.decide(
        base,
        _synthetic_summary([win_case] * 5, build_id='win'),
        'climb',
        limits,
        scorer=_synthetic_scorer,
    )['verdict'] == 'accept'
    for override, guard_name in (
        (dict(win_case, precision=0.74), 'precision'),
        (dict(win_case, throughput=79.0), 'throughput'),
        (dict(win_case, coverage=0.74), 'min_coverage'),
    ):
        res = decide.decide(
            base,
            _synthetic_summary([override] * 5, build_id='fail'),
            'climb',
            limits,
            scorer=_synthetic_scorer,
        )
        assert res['verdict'] == 'reject'
        assert [k for k, v in res['guards'].items() if not v['passed']] == [guard_name]
        assert 'below its limit' in res['reasons'][0]


def test_verdict_is_invariant_to_metric_names(tmp_path):
    base_guards = [
        dict(name='g_noise', metric='m_noise', direction='minimize',
             margin_kind='noise_derived', noise_key='n_margin'),
        dict(name='g_ratio', metric='m_ratio', direction='minimize',
             margin_kind='ratio', margin_value=1.25),
        dict(name='g_abs', metric='m_abs', direction='maximize',
             margin_kind='absolute', margin_value=0.7),
    ]
    scenarios = [
        # (primary_direction, stage, cand_rounds, base_row, cand_row, missing_cand_cases)
        ('minimize', 'climb', 3,
         dict(m_primary=100.0, m_noise=0.10, m_ratio=2.0, m_abs=0.8),
         dict(m_primary=80.0, m_noise=0.12, m_ratio=2.4, m_abs=0.75), 0),
        ('minimize', 'climb', 3,
         dict(m_primary=100.0, m_noise=0.10, m_ratio=2.0, m_abs=0.8),
         dict(m_primary=96.0, m_noise=0.12, m_ratio=2.4, m_abs=0.75), 0),
        ('minimize', 'climb', 3,
         dict(m_primary=100.0, m_noise=0.10, m_ratio=2.0, m_abs=0.8),
         dict(m_primary=80.0, m_noise=0.20, m_ratio=2.6, m_abs=0.65), 0),
        ('minimize', 'climb', 3,
         dict(m_primary=100.0, m_noise=0.10, m_ratio=2.0, m_abs=0.8),
         dict(m_primary=80.0, m_noise=0.10, m_ratio=2.0, m_abs=0.8), 2),
        ('minimize', 'climb', 2,
         dict(m_primary=100.0, m_noise=0.10, m_ratio=2.0, m_abs=0.8),
         dict(m_primary=100.0, m_noise=0.10, m_ratio=2.0, m_abs=0.8), 0),
        ('minimize', 'climb', 1,
         dict(m_primary=100.0, m_noise=0.10, m_ratio=2.0, m_abs=0.8),
         dict(m_primary=100.0, m_noise=0.10, m_ratio=2.0, m_abs=0.8), 0),
        ('maximize', 'climb', 3,
         dict(m_primary=0.50, m_noise=0.10, m_ratio=2.0, m_abs=0.8),
         dict(m_primary=0.70, m_noise=0.12, m_ratio=2.4, m_abs=0.75), 0),
        ('maximize', 'check', 3,
         dict(m_primary=0.50, m_noise=0.10, m_ratio=2.0, m_abs=0.8),
         dict(m_primary=None, m_noise=0.10, m_ratio=2.0, m_abs=0.8), 0),
    ]

    rng = random.Random(769)
    for idx, (direction, stage, cand_rounds, base_row, cand_row, missing_cand) in enumerate(scenarios):
        sigma = 5.0 if direction == 'minimize' else 0.02
        orig_dir = tmp_path / f'orig_{idx}'
        orig_dir.mkdir()
        orig_limits = settings.load(
            _write_synthetic_agent(
                orig_dir,
                primary_name='m_primary',
                primary_direction=direction,
                guards=base_guards,
            ),
            sigma=sigma,
            rounds=3,
        )
        orig_base = _synthetic_summary([base_row] * 5, split=stage, build_id='b0')
        cand_rows = [cand_row] * (5 - missing_cand) + [None] * missing_cand
        orig_cand = _synthetic_summary(cand_rows, rounds=cand_rounds, split=stage, build_id='c0')
        orig_res = decide.decide(
            orig_base, orig_cand, stage, orig_limits,
            scorer=_synthetic_scorer, guard_margins={'n_margin': 0.05},
        )

        # Rename every metric, guard, and noise key randomly and confirm identical decision semantics.
        for trial in range(3):
            tokens = [f'metric_{rng.randint(1000, 9999)}_{k}' for k in range(8)]
            rename = {
                'm_primary': tokens[0],
                'm_noise': tokens[1],
                'm_ratio': tokens[2],
                'm_abs': tokens[3],
                'g_noise': tokens[4],
                'g_ratio': tokens[5],
                'g_abs': tokens[6],
                'n_margin': tokens[7],
            }
            ren_dir = tmp_path / f'ren_{idx}_{trial}'
            ren_dir.mkdir()
            ren_guards = [
                {
                    **g,
                    'name': rename[str(g['name'])],
                    'metric': rename[str(g['metric'])],
                    **({'noise_key': rename[str(g['noise_key'])]} if 'noise_key' in g else {}),
                }
                for g in base_guards
            ]
            ren_limits = settings.load(
                _write_synthetic_agent(
                    ren_dir,
                    primary_name=rename['m_primary'],
                    primary_direction=direction,
                    guards=ren_guards,
                ),
                sigma=sigma,
                rounds=3,
            )
            ren_base_row = {rename[k]: v for k, v in base_row.items()}
            ren_cand_row = {rename[k]: v for k, v in cand_row.items()}
            ren_base = _synthetic_summary([ren_base_row] * 5, split=stage, build_id='b0')
            ren_cand = _synthetic_summary(
                [ren_cand_row] * (5 - missing_cand) + [None] * missing_cand,
                rounds=cand_rounds,
                split=stage,
                build_id='c0',
            )
            ren_res = decide.decide(
                ren_base, ren_cand, stage, ren_limits,
                scorer=_synthetic_scorer, guard_margins={rename['n_margin']: 0.05},
            )
            assert ren_res['verdict'] == orig_res['verdict']
            assert ren_res['matched'] == orig_res['matched']
            if 'needed_gain' in orig_res:
                assert ren_res['needed_gain'] == pytest.approx(orig_res['needed_gain'])
                assert ren_res['gain'][rename['m_primary']] == pytest.approx(orig_res['gain']['m_primary'])
            if 'guards' in orig_res:
                for orig_g in ('g_noise', 'g_ratio', 'g_abs'):
                    assert ren_res['guards'][rename[orig_g]] == orig_res['guards'][orig_g]

