import ast
import json
from pathlib import Path
import tomllib
from types import SimpleNamespace

import pytest

from adapters.review import slots as review_slots
from benchmarks.reviewbench import convert
from loop import rounds, sets, settings

ROOT = Path(__file__).resolve().parents[1]
REVIEWBENCH = ROOT / '.cache/src/ReviewBench'

def test_committed_sets_follow_the_rule_on_the_pinned_dev_split():
    if not (ROOT / f'.cache/src/.ReviewBench-{convert.REVIEWBENCH_REVISION}').exists():
        pytest.fail('Fetch the pinned ReviewBench first: make reviewbench-source')
    loaded = settings.load()
    climb, check = sets.read(sets.CLIMB), sets.read(sets.CHECK)
    assert (climb, check) == sets.select(sets.dev_cases(REVIEWBENCH, loaded), len(climb), len(check))
    assert (list(loaded.splits.climb_cases), list(loaded.splits.check_cases)) == (climb, check)


def test_a_larger_climb_set_keeps_the_smaller_one():
    names = [f'case-{number}' for number in range(30)]
    small, after_small = sets.select(names, 5, 5)
    large, _ = sets.select(names, 8, 5)
    assert large[:5] == small and large[5:8] == after_small[:3]
    with pytest.raises(ValueError, match='exceed the 30 dev cases'):
        sets.select(names, 20, 11)
    with pytest.raises(ValueError, match='cannot be negative'):
        sets.select(names, -1, 5)


def test_each_setting_is_read_from_the_file_until_overridden():
    written = tomllib.loads(settings.FILE.read_text())
    loaded = settings.load()
    for table in ('budgets', 'splits', 'harness'):
        for name, value in written[table].items():
            read = loaded[name]
            assert (list(read) if isinstance(read, tuple) else read) == value, name
    assert loaded.comparable_slots() == {role: written['slots'][role]['config'] for role in ('reviewer', 'judge')}
    assert loaded['proposer'] == written['slots']['proposer']['config']

    # Each override changes its own setting and leaves the file's other values alone.
    changes = dict(concurrency=7, auto_open_pr=False, max_cost_ratio=1.5, max_seconds_ratio=1.75, max_findings_ratio=3.5)
    changed = settings.load(**changes)
    assert {name: changed[name] for name in changes} == changes
    assert [changed.guard(name).margin_value for name in ('cost_per_case', 'seconds_per_case', 'findings_per_case')] == [
        1.5, 1.75, 3.5]
    assert {name for name, value in changed.effective().items() if value != loaded.effective()[name]} == set(changes)
    # What a run records at its start gives replay the same settings back.
    assert settings.apply_recorded(loaded, changed.effective()).effective() == changed.effective()
    with pytest.raises(KeyError, match='Unknown loop setting: climb_size'):
        loaded['climb_size']


def test_loader_rejects_unknown_missing_and_mistyped_settings(tmp_path):
    text = settings.FILE.read_text()
    for written, overrides, message in (
            (text.replace('concurrency = 2', 'concurency = 2'), {}, r"Unknown loop settings in budgets: \['concurency'\]"),
            ('temperature = 0\n' + text, {}, r"Unknown loop settings in settings: \['temperature'\]"),
            (text, {'rounds_maximum': 4}, r'Unknown loop settings in overrides'),
            (text.replace('concurrency = 2\n', ''), {}, r"Missing required setting: 'budgets\.concurrency'"),
            (text, {'concurrency': True}, r"Setting 'budgets\.concurrency' has wrong type"),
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


def test_reviewer_and_judge_slots_the_suite_cannot_run_are_refused():
    configured = settings.load()['reviewer']
    with pytest.raises(ValueError, match=r'\[reviewer\] lacks'):
        review_slots.reviewer({'harness': 'daydream'})
    with pytest.raises(ValueError, match=r'\[reviewer\] system1 must be one of'):
        review_slots.reviewer({**configured, 'system1': 'on'})
    with pytest.raises(ValueError, match=r"system1 .* needs backend 'pi'"):
        review_slots.reviewer({**review_slots.LEGACY_REVIEWER, 'system1': 'base'})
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


def test_only_a_command_loads_settings_and_no_benchmark_reads_them():
    """A module that loaded its own settings would ignore --agent and every override."""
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


def test_the_settings_concurrency_and_retries_reach_harbor(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / 'cases.txt').write_text('case-a\n')
    commands: list[list[str]] = []
    monkeypatch.setattr(rounds, 'check_logins', lambda *args, **kwargs: None)
    monkeypatch.setattr(rounds, '_generate', lambda *args, **kwargs: (tmp_path / 'artifacts/loop/r/catalog').mkdir(parents=True))
    monkeypatch.setattr(rounds, 'outcome', lambda *args, **kwargs: 'finished')
    monkeypatch.setattr(rounds, 'summarise', lambda *args, **kwargs: {'side': 'p' * 40, 'rounds': [], 'scores': {}})
    monkeypatch.setattr(rounds, 'subprocess', SimpleNamespace(run=lambda command, check: commands.append(command)))
    rounds.run('pinned', tmp_path / 'cases.txt', 1, 'r', loaded=settings.load(concurrency=5, trial_retries=3))
    (command,) = commands
    assert (command[command.index('-n') + 1], command[command.index('-r') + 1]) == ('5', '3')


def test_slots_may_be_written_as_a_list(tmp_path):
    text = settings.FILE.read_text()
    for role in ('reviewer', 'judge', 'proposer'):
        text = text.replace(f'[slots.{role}]', f'[[slots]]\nrole = "{role}"').replace(f'[slots.{role}.config]', '[slots.config]')
    path = tmp_path / 'agent.toml'
    path.write_text(text)
    assert settings.load(path).agent.slots == settings.load().agent.slots
