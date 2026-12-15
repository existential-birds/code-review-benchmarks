import ast
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from adapters.review import slots as review_slots
from benchmarks.reviewbench import convert
from loop import contract, rounds, sets, settings

ROOT = Path(__file__).resolve().parents[1]
REVIEWBENCH = ROOT / '.cache/src/ReviewBench'

# Exact resolved settings snapshot on main (cbd31bc) before #768, excluding the two removed
# unread settings (`climb_benchmark`, `aacr_in_climb`) and with `primary_metric` upgraded to MetricSpec.
MAIN_RESOLVED_SETTINGS = {
    'accept_z': 2.0,
    'auto_open_pr': True,
    'baseline_max_age_days': 14,
    'canary_cases': 10,
    'canary_every': 5,
    'check_set_size': 50,
    'climb_set_size': 50,
    'concurrency': 2,
    'futility_stop': True,
    'gate_deselect_macos': [
        'tests/test_artifact_visibility.py::test_closing_session_bounds_finished_runs_and_drops_finalized_live_copies',
    ],
    'gate_timeout_seconds': 300,
    'holdout_max_uses': 10,
    'holdout_rounds': 3,
    'holdout_rule': 'no-worse-and-reviewbench-test-gain',
    'incomplete_margin': 1.2649110640673518,
    'invalid_streak_stop': 3,
    'iteration_max_cost_usd_equiv': 1500,
    'iteration_max_wall_hours': 48,
    'judge': {
        'effort': 'default',
        'harness': 'pi',
        'model': 'gpt-6.1-sol',
        'provider': 'openai',
    },
    'keep_rejected_jobs': 3,
    'limit_backoff_minutes': 60,
    'max_cost_ratio': 1.25,
    'max_diff_files': 5,
    'max_diff_lines': 500,
    'max_findings_ratio': 2.0,
    'max_proposal_attempts': 3,
    'max_unmerged_winners': 1,
    'min_matched_fraction': 0.8,
    'plateau_iterations': 5,
    'precision_margin': 0.0491416137315116,
    'primary_metric': 'grounded_f1',
    'proposer': {
        'cli': 'codex',
        'effort': 'high',
        'model': 'gpt-6.2-sol',
    },
    'reviewer': {
        'backend': 'pi',
        'effort': 'default',
        'harness': 'daydream',
        'model': 'deepseek/deepseek-v4.1-flash-1017',
        'provider': 'openrouter',
        'system1': 'off',
    },
    'rounds': 5,
    'rounds_max': 5,
    'run_max_cost_usd_equiv': 6500,
    'run_max_iterations': 10,
    'run_max_wall_hours': 120,
    'sigma': 0.041192679604331296,
    'target_gain': 0.02,
    'trial_retries': 1,
    'wrong_findings_margin': 0.17401214759988276,
}


def test_committed_sets_follow_the_rule_on_the_pinned_dev_split():
    if not (ROOT / f'.cache/src/.ReviewBench-{convert.REVIEWBENCH_REVISION}').exists():
        pytest.fail('Fetch the pinned ReviewBench first: make reviewbench-source')
    loaded = settings.load()
    climb, check = sets.read(sets.CLIMB), sets.read(sets.CHECK)
    dev = sets.dev_cases(REVIEWBENCH, loaded)
    assert (climb, check) == sets.select(dev, loaded['climb_set_size'], loaded['check_set_size'])
    assert len(climb) == loaded['climb_set_size'] and len(check) == loaded['check_set_size']
    assert not set(climb) & set(check) and set(climb + check) <= set(dev)
    assert list(loaded.splits.climb_cases) == climb
    assert list(loaded.splits.check_cases) == check


def test_a_larger_climb_set_keeps_the_smaller_one():
    names = [f'case-{number}' for number in range(30)]
    small, after_small = sets.select(names, 5, 5)
    large, _ = sets.select(names, 8, 5)
    assert large[:5] == small and large[5:8] == after_small[:3]
    with pytest.raises(ValueError, match='exceed the 30 dev cases'):
        sets.select(names, 20, 11)
    with pytest.raises(ValueError, match='cannot be negative'):
        sets.select(names, -1, 5)


def test_loader_reads_defaults_and_applies_overrides():
    loaded = settings.load()
    assert isinstance(loaded.agent, contract.AgentSettings)
    assert loaded.name == 'review'
    assert loaded.primary_metric == contract.MetricSpec(name='grounded_f1', direction='maximize', target_gain=0.02)
    assert loaded['auto_open_pr'] is True
    assert loaded['max_cost_ratio'] == 1.25 and loaded['max_seconds_ratio'] == 1.25
    assert loaded.budgets.trial_max_wall_seconds == 5400
    assert settings.load(auto_open_pr=False, concurrency=3)['concurrency'] == 3
    assert settings.load(trial_retries=3)['trial_retries'] == 3
    with pytest.raises(KeyError, match='Unknown loop setting: climb_size'):
        loaded['climb_size']
    for removed in ('climb_benchmark', 'aacr_in_climb'):
        with pytest.raises(KeyError, match=f'Unknown loop setting: {removed}'):
            loaded[removed]


def test_review_settings_resolve_to_same_values_as_main():
    loaded = settings.load()
    for key, expected in MAIN_RESOLVED_SETTINGS.items():
        assert loaded[key] == expected, f'mismatch on {key}'
    assert loaded.comparable_slots() == {
        'reviewer': MAIN_RESOLVED_SETTINGS['reviewer'],
        'judge': MAIN_RESOLVED_SETTINGS['judge'],
    }
    assert loaded.guard('cost_per_case').margin_value == 1.25
    assert loaded.guard('seconds_per_case').margin_value == 1.25
    assert loaded.guard('findings_per_case').margin_value == 2.0


def test_loader_rejects_unknown_missing_and_mistyped_settings(tmp_path):
    text = settings.FILE.read_text()
    for written, overrides, message in (
            (text.replace('concurrency = 2', 'concurency = 2'), {}, r"Unknown loop settings in budgets: \['concurency'\]"),
            ('[derived]\nsigma = 0.01\n' + text, {}, r"Unknown loop settings in settings: \['derived'\]"),
            ('temperature = 0\n' + text, {}, r"Unknown loop settings in settings: \['temperature'\]"),
            ('derived = 1\n' + text, {}, r"Unknown loop settings in settings: \['derived'\]"),
            (text, {'rounds_maximum': 4}, r'Unknown loop settings in overrides'),
            (text.replace('concurrency = 2\n', ''), {}, r"Missing required setting: 'budgets\.concurrency'"),
            (text, {'concurrency': True}, r"Setting 'budgets\.concurrency' has wrong type"),
            (text.replace('[slots.judge]', '[slots.judges]'), {}, r"Missing required setting: 'slots\.judges\.config'"),
            (text.replace('[slots.judge]', '[slots.judges]').replace('[slots.judge.config]', '[slots.judges.config]'),
             {}, r"Setting 'judge_slot' names unknown slot 'judge'"),
            (text.replace('direction = "maximize"\n', '', 1), {},
             r"Missing required setting: 'primary_metric\.direction'"),
            (text.replace('direction = "maximize"', 'direction = "up"', 1), {},
             r"Setting 'primary_metric\.direction' must be one of"),
            (text.replace('margin_kind = "noise_derived"', 'margin_kind = "weird"', 1), {},
             r"Setting 'guards\[0\]\.margin_kind' must be one of"),
            (text.replace('margin_value = 2.0\n', ''), {},
             r"Missing required setting: 'guards\[3\]\.margin_value'"),
            (text.replace('comparable = true\n', '', 1), {},
             r"Missing required setting: 'slots\.reviewer\.comparable'"),
            (text.replace('comparable = true', 'comparable = "yes"', 1), {},
             r"Setting 'slots\.reviewer\.comparable' has wrong type"),
            (text, {'proposer': {'cli': 'agy', 'model': 'm', 'effort': 'extreme'}}, r'\[proposer\] effort must be'),
            (text, {'holdout_rounds': 5}, r'Refusing to override held-out rule setting: holdout_rounds'),
            (text, {'holdout_rule': 'other'}, r'Refusing to override held-out rule setting: holdout_rule'),
            (text, {'holdout_max_uses': 99}, r'Refusing to override held-out rule setting: holdout_max_uses'),
    ):
        path = tmp_path / 'agent.toml'
        path.write_text(written)
        with pytest.raises(ValueError, match=message):
            settings.load(path, **overrides)


def test_review_adapter_slot_checks_moved_out_of_loop():
    with pytest.raises(ValueError, match=r'\[reviewer\] lacks'):
        review_slots.reviewer({'harness': 'daydream'})
    with pytest.raises(ValueError, match=r'\[reviewer\] system1 must be one of'):
        review_slots.reviewer({**MAIN_RESOLVED_SETTINGS['reviewer'], 'system1': 'on'})
    with pytest.raises(ValueError, match=r"system1 .* needs backend 'pi'"):
        review_slots.reviewer({'harness': 'daydream', 'backend': 'codex', 'provider': 'openai',
                               'model': 'default', 'effort': 'default', 'system1': 'base'})
    with pytest.raises(ValueError, match=r'\[judge\] effort must be'):
        review_slots.judge({'harness': 'pi', 'provider': 'openai', 'model': 'gpt-6.1-sol', 'effort': 'off'})
    with pytest.raises(ValueError, match=r"\[judge\] must be harness 'pi' and provider 'openai'"):
        review_slots.judge({'harness': 'pi', 'provider': 'openrouter', 'model': 'gpt-6.1-sol', 'effort': 'default'})


def test_derived_values_are_refused_until_measured(tmp_path):
    unmeasured = tmp_path / 'settings.toml'
    unmeasured.write_text(settings.FILE.read_text().replace('adapters/review/noise.json', 'missing-noise.json'))
    loaded = settings.load(unmeasured)
    for name in settings.DERIVED:
        with pytest.raises(LookupError, match='Missing noise record'):
            loaded[name]
    for asked in (lambda: loaded.accept_threshold(3), lambda: loaded['accept_threshold']):
        with pytest.raises(LookupError, match='Missing noise record'):
            asked()
    measured = settings.load(sigma=0.01, rounds=2)
    assert measured.accept_threshold() == measured['accept_threshold'] == pytest.approx(0.02)
    assert measured.accept_threshold(8) == pytest.approx(0.01)


def test_derived_values_measured_under_other_slots_are_refused(tmp_path):
    # The committed values measured the configured Pi reviewer (#82); Codex (#45) is refused.
    assert settings.load()['sigma'] > 0
    with pytest.raises(LookupError, match=r"reviewer slot .*'pi'.* not the configured .*'codex'"):
        settings.load(reviewer=dict(review_slots.LEGACY_REVIEWER))['sigma']
    other_judge = dict(settings.load()['judge'], model='gpt-7')
    with pytest.raises(LookupError, match=r"judge slot .*'gpt-6\.1-sol'.* not the configured .*'gpt-7'"):
        settings.load(judge=other_judge)['rounds']
    # A noise record lacking the configured comparable slots is refused; a caller's override still applies.
    base_record = json.loads((ROOT / 'adapters/review/noise.json').read_text(encoding='utf-8'))
    bad_record = {**base_record, 'comparable_slots': {'judge': base_record['comparable_slots']['judge']}}
    (tmp_path / 'noise.json').write_text(json.dumps(bad_record), encoding='utf-8')
    unrecorded = tmp_path / 'settings.toml'
    unrecorded.write_text(settings.FILE.read_text().replace('adapters/review/noise.json', 'noise.json'))
    with pytest.raises(LookupError, match='was made under the reviewer slot None'):
        settings.load(unrecorded)['sigma']
    assert settings.load(unrecorded, sigma=0.5)['sigma'] == 0.5


def test_the_committed_derived_values_are_the_noise_measurements():
    noise_data = json.loads((ROOT / 'loop/noise.json').read_text())
    record_data = json.loads((ROOT / 'adapters/review/noise.json').read_text())
    derived = noise_data['derived']
    loaded = settings.load()
    measured = noise_data['measured']
    assert {'reviewer': review_slots.reviewer(measured['reviewer']), 'judge': measured['judge']} == {
        'reviewer': loaded['reviewer'], 'judge': review_slots.judge_name(loaded['judge'])}
    assert record_data['sigma'] == derived['sigma']
    assert record_data['recommended_rounds'] == derived['rounds']
    for name in settings.DERIVED:
        assert loaded[name] == derived[name]
    for rounds_count, threshold in derived['accept_threshold'].items():
        assert record_data['accept_thresholds'][rounds_count] == derived['accept_threshold'][rounds_count]
        assert loaded.accept_threshold(int(rounds_count)) == pytest.approx(threshold)


def test_settings_load_only_called_from_entry_points_and_boundaries_hold():
    def is_settings_load(node: ast.Call) -> bool:
        func = node.func
        return isinstance(func, ast.Attribute) and func.attr == 'load' and isinstance(func.value, ast.Name) and (
            func.value.id == 'settings'
        )

    for path in sorted((ROOT / 'loop').glob('*.py')):
        tree = ast.parse(path.read_text(encoding='utf-8'), filename=str(path))
        parents: dict[ast.AST, ast.AST] = {}
        for parent in ast.walk(tree):
            for child in ast.iter_child_nodes(parent):
                parents[child] = parent
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and is_settings_load(node):
                cur: ast.AST | None = node
                enclosing_funcs: list[str] = []
                while cur in parents:
                    cur = parents[cur]
                    if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        enclosing_funcs.append(cur.name)
                assert enclosing_funcs == ['main'], (
                    f'{path.relative_to(ROOT)}:{node.lineno} calls settings.load() outside main(): {enclosing_funcs}'
                )
        if path.name in ('contract.py', 'settings.py', 'slots.py'):
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    assert not any(a.name.startswith(('benchmarks', 'adapters')) for a in node.names)
                elif isinstance(node, ast.ImportFrom) and node.module:
                    assert not node.module.startswith(('benchmarks', 'adapters'))

    for path in sorted((ROOT / 'benchmarks').rglob('*.py')):
        tree = ast.parse(path.read_text(encoding='utf-8'), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                assert not any(a.name in ('loop.settings', 'loop.slots') for a in node.names), path
            elif isinstance(node, ast.ImportFrom):
                if node.module == 'loop':
                    assert not any(a.name in ('settings', 'slots') for a in node.names), path
                elif node.module:
                    assert node.module not in ('loop.settings', 'loop.slots'), path


def test_rounds_receives_concurrency_and_trial_retries_from_cli(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / 'cases.txt').write_text('case-a\n')
    custom_agent = tmp_path / 'agent.toml'
    custom_agent.write_text(settings.FILE.read_text().replace('trial_retries = 1', 'trial_retries = 4'))
    seen_commands: list[list[str]] = []

    monkeypatch.setattr(rounds, 'check_logins', lambda *args, **kwargs: None)
    monkeypatch.setattr(rounds, '_generate', lambda *args, **kwargs: (tmp_path / 'artifacts/loop/r/catalog').mkdir(
        parents=True, exist_ok=True
    ))
    monkeypatch.setattr(rounds, 'outcome', lambda *args, **kwargs: 'finished')
    monkeypatch.setattr(rounds, 'summarise', lambda *args, **kwargs: {'side': 'p' * 40, 'rounds': [], 'scores': {}})
    monkeypatch.setattr(
        rounds,
        'subprocess',
        SimpleNamespace(run=lambda command, check=False: seen_commands.append(command)),
    )
    loaded = settings.load(custom_agent, concurrency=5, trial_retries=3)
    rounds.run('pinned', tmp_path / 'cases.txt', 1, 'r', loaded=loaded)
    assert len(seen_commands) == 1
    cmd = seen_commands[0]
    assert cmd[cmd.index('-r') + 1] == '3'
    assert cmd[cmd.index('-n') + 1] == '5'


def test_generic_agent_without_judge_slot_and_with_list_slots_and_absolute_guard(tmp_path):
    agent_toml = tmp_path / 'toy-agent.toml'
    agent_toml.write_text('''
name = "toy"
records_dataset = "existentialbirds/loop-runs-toy"
noise_record_path = "toy/noise.json"
stage_names = ["solve"]

[primary_metric]
name = "pass_rate"
direction = "maximize"
target_gain = 0.05

[[guards]]
name = "latency"
metric = "seconds_per_case"
direction = "minimize"
margin_kind = "absolute"
margin_value = 10.0

[[slots]]
role = "solver"
comparable = true
[slots.config]
model = "toy-1"

[[slots]]
role = "proposer"
comparable = false
[slots.config]
cli = "codex"
model = "gpt-6.2-sol"
effort = "default"

[budgets]
rounds_max = 3
iteration_max_cost_usd_equiv = 5.0
iteration_max_wall_hours = 1.0
run_max_iterations = 5
run_max_cost_usd_equiv = 20.0
run_max_wall_hours = 2.0
plateau_iterations = 2
invalid_streak_stop = 2
limit_backoff_minutes = 5.0
max_unmerged_winners = 1
concurrency = 1
trial_retries = 0
trial_max_wall_seconds = 30

[splits]
corpus_version = "toy-v1"
min_matched_fraction = 1.0
holdout_rounds = 2
holdout_max_uses = 5
baseline_max_age_days = 7.0
keep_rejected_jobs = 1
futility_stop = false
accept_z = 2.0
climb_cases = ["c1", "c2"]
check_cases = ["c3"]

[harness]
layout = "in_repo_dir"
location = "adapters/toy/harness"
baseline_commit = "abc1234"
editable_paths = ["adapters/toy/harness/"]
protected_paths = ["adapters/toy/harness/tests/"]
max_diff_files = 2
max_diff_lines = 50
gate_timeout_seconds = 30
''')
    loaded = settings.load(agent_toml)
    assert loaded.judge_slot is None
    assert loaded.comparable_slots() == {'solver': {'model': 'toy-1'}}
    assert loaded.harness.layout == 'in_repo_dir'
    assert loaded.guard('latency').margin_kind == 'absolute'
    assert loaded.guard('latency').margin_value == 10.0

