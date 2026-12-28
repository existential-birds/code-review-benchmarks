"""Tests for the standalone ``loop_spec`` graph-spec library."""
from __future__ import annotations

from collections.abc import Callable
import json
from pathlib import Path
import time
from typing import Any

from jsonschema import Draft202012Validator
import pytest

from loop_spec import (
    RULE_DUPLICATE_ROLE,
    RULE_INVALID_FAN_OUT,
    RULE_INVALID_GUARD,
    RULE_UNKNOWN_EDGE_ENDPOINT,
    RULE_UNKNOWN_SOURCE,
    RULE_UNKNOWN_TOOL,
    RULE_UNREACHABLE_NODE,
    RULE_UNREFERENCED_EDGE_OUTPUT,
    RULE_UNRESOLVED_VARIABLE,
    SCHEMA_VERSION,
    EdgeSpec,
    GraphSpec,
    NodeSpec,
    SpecFormatError,
    diff_specs,
    extract_template_variables,
    load_schema,
    load_spec,
    parse_spec,
    validate_spec,
)

Spec = dict[str, Any]


def _node(role: str, template: str, **fields: Any) -> Spec:
    return {'role': role, 'prompt_template': f'prompts/{role}.md', 'template': template, 'model': 'm1',
            'tools': [], **fields}


def _edge(source: str, target: str, guard: str | None = None) -> Spec:
    return {'source': source, 'target': target, 'kind': 'data'} if guard is None else {
        'source': source, 'target': target, 'kind': 'guarded', 'guard': guard}


def _review_graph() -> Spec:
    """An analyst, eight explorers, and a validator that sends failures back to the analyst."""
    return {
        'schema_version': SCHEMA_VERSION,
        'sources': ['analyst'],
        'channels': ['task', 'retry_feedback'],
        'tool_registry': ['read_file', 'grep', 'run_tests'],
        'prompt_templates': {'prompts/explorer.md': 'Explore the codebase using plan: {{ analysis }}.'},
        'nodes': [
            _node('analyst', 'Plan {{ task }}. Prior feedback: {{ retry_feedback }}.', tools=['read_file', 'grep'],
                  output='analysis'),
            {'role': 'explorer', 'prompt_template': 'prompts/explorer.md', 'model': 'm1', 'tools': ['grep'],
             'fan_out': {'k': 8}, 'output': 'findings'},
            _node('validator', 'Validate {{ findings }}.', tools=['run_tests'], status_only=True),
        ],
        'edges': [_edge('analyst', 'explorer'), _edge('explorer', 'validator'), _edge('validator', 'analyst', 'fail')],
    }


def _joined_graph() -> Spec:
    """Three nodes feeding one, which reads each output, and an output named after its role."""
    return {
        'schema_version': SCHEMA_VERSION,
        'sources': ['a', 'b'],
        'channels': ['task'],
        'tool_registry': [],
        'nodes': [
            _node('a', '{{ task }}'),
            _node('b', '{{ task }}', output='b_out', fan_out={'k': 1}),
            _node('c', '{{ b_out }}', output='c_out'),
            _node('join', '{{ a }} {{ b_out }} {{ c_out }} {{ task }}', output='done'),
        ],
        'edges': [_edge('b', 'c', 'ok'), _edge('a', 'join'), _edge('b', 'join'), _edge('c', 'join')],
    }


@pytest.mark.parametrize('graph', [_review_graph, _joined_graph])
def test_a_valid_graph_passes_the_schema_and_the_rules_and_survives_a_round_trip(graph: Callable[[], Spec]) -> None:
    Draft202012Validator(load_schema()).validate(graph())
    assert validate_spec(graph()).refusals == ()
    parsed = parse_spec(graph())
    Draft202012Validator(load_schema()).validate(parsed.to_dict())
    assert parse_spec(parsed.to_dict()) == parsed


def test_prompt_files_are_read_from_beside_the_spec(tmp_path: Path) -> None:
    (tmp_path / 'prompts').mkdir()
    (tmp_path / 'prompts/a.md').write_text('Start {{ task }}', encoding='utf-8')
    (tmp_path / 'prompts/b.md').write_text('Use {{ plan }} and {{ typo }}', encoding='utf-8')
    node = {'model': 'm1', 'tools': []}
    (tmp_path / 'spec.json').write_text(json.dumps({
        'sources': ['a'],
        'channels': ['task'],
        'nodes': [{**node, 'role': 'a', 'prompt_template': 'prompts/a.md', 'output': 'plan'},
                  {**node, 'role': 'b', 'prompt_template': 'prompts/b.md'}],
        'edges': [{'source': 'a', 'target': 'b'}],
    }), encoding='utf-8')
    spec, base_dir = load_spec(tmp_path / 'spec.json')
    report = validate_spec(spec, base_dir=base_dir)
    assert [(r.rule, r.identifier) for r in report.refusals] == [(RULE_UNRESOLVED_VARIABLE, 'typo')]


@pytest.mark.parametrize('beside_a_folder', [False, True])
def test_a_reference_to_no_prompt_or_file_is_itself_the_prompt(tmp_path: Path, beside_a_folder: bool) -> None:
    spec = parse_spec({'sources': ['a'], 'channels': ['task'], 'edges': [], 'nodes': [
        {'role': 'a', 'prompt_template': 'Solve {{ task }} and {{ typo }}', 'model': 'm1', 'tools': []}]})
    report = validate_spec(spec, base_dir=tmp_path if beside_a_folder else None)
    assert [(r.rule, r.identifier) for r in report.refusals] == [(RULE_UNRESOLVED_VARIABLE, 'typo')]


def test_template_variables_are_listed_once_in_order() -> None:
    text = '{{ first }}, {{second}}, {{  third.var  }}, {{ first }}, {not_a_var}, {{ two words }}'
    assert extract_template_variables(text) == ('first', 'second', 'third.var')


@pytest.mark.parametrize('broken, message', [
    ({'nodes': 'not-a-list'}, 'nodes must be a list'),
    ({'nodes': [_node('', 'x')]}, r'nodes\[0\].role must be a non-empty string'),
    ({'nodes': [_node('a', 'x', tools='grep')]}, r'nodes\[0\].tools must be a list'),
    ({'nodes': [_node('a', 'x', fan_out={'k': True})]}, r'nodes\[0\].fan_out.k must be an integer'),
    ({'nodes': [], 'edges': [{'source': 'a'}]}, r'edges\[0\].target must be a non-empty string'),
])
def test_a_spec_of_the_wrong_shape_is_refused_naming_the_field(broken: Spec, message: str) -> None:
    with pytest.raises(SpecFormatError, match=message):
        parse_spec(broken)


def _set_node(index: int, **fields: Any) -> Callable[[Spec], object]:
    return lambda spec: spec['nodes'][index].update(fields)


def _set_edge(index: int, **fields: Any) -> Callable[[Spec], object]:
    return lambda spec: spec['edges'][index].update(fields)


@pytest.mark.parametrize('graph, breaks, refusals', [
    (_review_graph, _set_node(2, template='{{ findings }} {{ hint }}'),
     [(RULE_UNRESOLVED_VARIABLE, 'validator', 'hint')]),
    (_joined_graph, _set_node(3, template='{{ a }} {{ b_out }} {{ c_out }} {{ hint }}'),
     [(RULE_UNRESOLVED_VARIABLE, 'join', 'hint')]),
    (_review_graph, _set_node(2, template='Validate.'),
     [(RULE_UNREFERENCED_EDGE_OUTPUT, 'explorer -> validator', 'findings')]),
    (_review_graph, _set_node(2, status_only=False, output='critique'),
     [(RULE_UNREFERENCED_EDGE_OUTPUT, 'validator -> analyst [fail]', 'critique')]),
    (_review_graph, lambda spec: spec['nodes'].extend([_node('x', '{{ y }}'), _node('y', '{{ x }}')])
     or spec['edges'].extend([_edge('x', 'y'), _edge('y', 'x')]),
     [(RULE_UNREACHABLE_NODE, 'x', 'x'), (RULE_UNREACHABLE_NODE, 'y', 'y')]),
    (_review_graph, lambda spec: spec['nodes'].append(_node('analyst', '{{ task }}')),
     [(RULE_DUPLICATE_ROLE, 'analyst', 'analyst')]),
    (_review_graph, _set_node(1, tools=['grep', 'shell_exec']), [(RULE_UNKNOWN_TOOL, 'explorer', 'shell_exec')]),
    (_review_graph, _set_node(1, fan_out={'k': 0}), [(RULE_INVALID_FAN_OUT, 'explorer', '0')]),
    (_review_graph, _set_edge(2, guard='maybe'), [(RULE_INVALID_GUARD, 'validator -> analyst [maybe]', 'maybe')]),
    (_review_graph, _set_edge(2, guard=None), [(RULE_INVALID_GUARD, 'validator -> analyst [None]', '<missing>')]),
    (_review_graph, _set_edge(0, guard='ok'), [(RULE_INVALID_GUARD, 'analyst -> explorer [ok]', 'ok')]),
    (_review_graph, _set_edge(0, kind='loop'), [(RULE_INVALID_GUARD, 'analyst -> explorer', 'loop')]),
    (_review_graph, lambda spec: spec['edges'].extend([_edge('analyst', 'ghost'), _edge('phantom', 'analyst')]),
     [(RULE_UNKNOWN_EDGE_ENDPOINT, 'analyst -> ghost', 'ghost'),
      (RULE_UNKNOWN_EDGE_ENDPOINT, 'phantom -> analyst', 'phantom')]),
    (_review_graph, lambda spec: spec['sources'].append('ghost'), [(RULE_UNKNOWN_SOURCE, 'ghost', 'ghost')]),
], ids=['unknown-variable', 'unknown-variable-of-several-inputs', 'unused-output', 'unused-guarded-output',
        'detached-cycle', 'duplicate-role', 'unknown-tool', 'no-copies', 'unknown-guard', 'missing-guard',
        'guard-on-data', 'unknown-kind', 'unknown-endpoints', 'unknown-source'])
def test_each_rule_refuses_only_what_breaks_it(graph: Callable[[], Spec], breaks: Callable[[Spec], object],
                                               refusals: list[tuple[str, str, str]]) -> None:
    spec = graph()
    breaks(spec)
    found = validate_spec(spec).refusals
    assert sorted((r.rule, r.target, r.identifier) for r in found) == sorted(refusals)
    # The detail is all a proposer is shown.
    assert all(r.target in r.detail and r.identifier.strip('<>') in r.detail for r in found)


def _chain(n: int) -> GraphSpec:
    return GraphSpec(
        nodes=tuple(NodeSpec(role=f'n{i}', prompt_template='', template=f'{{{{ {f"n{i - 1}" if i else "task"} }}}}',
                             model='m1') for i in range(n)),
        edges=tuple(EdgeSpec(source=f'n{i - 1}', target=f'n{i}') for i in range(1, n)),
        sources=('n0',),
        channels=('task',),
    )


def test_validation_time_grows_linearly_and_does_not_recurse() -> None:
    def seconds(n: int) -> float:
        spec, best = _chain(n), float('inf')
        for _ in range(3):
            start = time.process_time()  # Other processes' load doesn't count.
            report = validate_spec(spec)
            best = min(best, time.process_time() - start)
        assert report.refusals == ()
        assert (report.nodes_checked, report.edges_checked, report.template_vars_checked) == (n, n - 1, n)
        return best

    # Ten times the nodes: about 10 times as long when linear, 100 when quadratic.
    assert seconds(20_000) < 40 * seconds(2_000)


def test_a_diff_lists_each_kind_of_change() -> None:
    before, after = _review_graph(), _review_graph()
    after['nodes'][0].update(tools=['read_file', 'run_tests'], model='m2')
    after['prompt_templates']['prompts/explorer.md'] = 'Explore {{ analysis }} deeply.'
    after['nodes'][1]['fan_out'] = {'k': 4}
    after['nodes'][2].update(prompt_template='prompts/strict.md', status_only=False)
    after['edges'][2]['guard'] = 'ok'
    after['sources'], after['channels'] = ['explorer'], ['task', 'escalation']

    diff = diff_specs(before, after).to_dict()
    assert {key: value for key, value in diff.items() if value} == {
        'tools_changed': [{'role': 'analyst', 'added': ['run_tests'], 'removed': ['grep']}],
        'prompts_changed': [
            {'role': 'explorer', 'before_ref': 'prompts/explorer.md', 'after_ref': 'prompts/explorer.md',
             'template_changed': True},
            {'role': 'validator', 'before_ref': 'prompts/validator.md', 'after_ref': 'prompts/strict.md',
             'template_changed': False},
        ],
        'coordination_changed': [
            {'kind': 'fan_out', 'target': 'explorer', 'before': 8, 'after': 4},
            {'kind': 'status_only', 'target': 'validator', 'before': True, 'after': False},
            {'kind': 'source', 'target': 'explorer', 'before': False, 'after': True},
            {'kind': 'source', 'target': 'analyst', 'before': True, 'after': False},
            {'kind': 'channel', 'target': 'escalation', 'before': False, 'after': True},
            {'kind': 'channel', 'target': 'retry_feedback', 'before': True, 'after': False},
            {'kind': 'edge_guard', 'target': 'validator -> analyst', 'before': {'kind': 'guarded', 'guard': 'fail'},
             'after': {'kind': 'guarded', 'guard': 'ok'}},
        ],
        'models_changed': [{'role': 'analyst', 'before': 'm1', 'after': 'm2'}],
    }
    assert diff_specs(before, after).change_summary() == (
        'tools changed: analyst (+[run_tests] -[grep]); prompts changed: explorer, validator; '
        'coordination changed: fan_out(explorer), status_only(validator), source(explorer), source(analyst), '
        'channel(escalation), channel(retry_feedback), edge_guard(validator -> analyst); '
        'models changed: analyst (m1 -> m2)'
    )


@pytest.mark.parametrize('change, edges, summary', [
    (lambda spec: None, {}, 'no structural changes'),
    (lambda spec: spec['nodes'].append(_node('critic', '{{ findings }}')) or spec['edges'].append(_edge('explorer', 'critic')),
     {'edges_added': [_edge('explorer', 'critic')]}, 'roles added: critic; edges added: explorer -> critic'),
    (lambda spec: spec['nodes'].pop() and spec['edges'].__delitem__(slice(1, 3)),
     {'edges_removed': [_edge('explorer', 'validator'), _edge('validator', 'analyst', 'fail')]},
     'roles removed: validator; edges removed: explorer -> validator, validator -> analyst [fail]'),
    (lambda spec: spec['edges'][2].update(target='explorer'),
     {'edges_rewired': [{'before': _edge('validator', 'analyst', 'fail'),
                         'after': _edge('validator', 'explorer', 'fail'), 'changed_endpoint': 'target'}]},
     'edges rewired: validator -> analyst [fail] => validator -> explorer [fail]'),
    (lambda spec: spec['edges'][1].update(source='analyst'),
     {'edges_rewired': [{'before': _edge('explorer', 'validator'), 'after': _edge('analyst', 'validator'),
                         'changed_endpoint': 'source'}]},
     'edges rewired: explorer -> validator => analyst -> validator'),
], ids=['none', 'added', 'removed', 'target', 'source'])
def test_a_diff_tells_a_moved_edge_from_an_added_or_removed_one(change: Callable[[Spec], object], edges: Spec,
                                                                summary: str) -> None:
    after = _review_graph()
    change(after)
    diff = diff_specs(_review_graph(), after)
    assert {key: value for key, value in diff.to_dict().items() if key.startswith('edges_') and value} == edges
    assert diff.change_summary() == summary
