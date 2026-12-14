"""Tests for the standalone ``loop_spec`` graph-spec library."""
from __future__ import annotations

import ast
import gc
import json
from pathlib import Path
import random
import sys
import time
from typing import Any

from jsonschema import Draft202012Validator, FormatChecker
import pytest

import loop_spec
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
    FanOut,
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

ROOT = Path(__file__).resolve().parents[1]


def _paper_example_dict() -> dict[str, Any]:
    """Return the AgentFlow paper example: analyst, 8 explorers, validator with retry edge."""
    return {
        'schema_version': SCHEMA_VERSION,
        'sources': ['analyst'],
        'channels': ['task', 'retry_feedback'],
        'tool_registry': ['read_file', 'grep', 'git_diff', 'run_tests'],
        'prompt_templates': {
            'prompts/analyst.md': 'Plan the investigation for {{ task }}. Prior feedback: {{ retry_feedback }}.',
            'prompts/explorer.md': 'Explore the codebase using plan: {{ analysis }}.',
            'prompts/validator.md': 'Validate the explorer findings: {{ findings }}.',
        },
        'nodes': [
            {
                'role': 'analyst',
                'prompt_template': 'prompts/analyst.md',
                'model': 'claude-sonnet-4-5',
                'tools': ['read_file', 'grep'],
                'output': 'analysis',
            },
            {
                'role': 'explorer',
                'prompt_template': 'prompts/explorer.md',
                'model': 'claude-haiku-4-5',
                'tools': ['read_file', 'grep', 'git_diff'],
                'fan_out': {'k': 8},
                'output': 'findings',
            },
            {
                'role': 'validator',
                'prompt_template': 'prompts/validator.md',
                'model': 'claude-sonnet-4-5',
                'tools': ['read_file', 'run_tests'],
                'status_only': True,
            },
        ],
        'edges': [
            {'source': 'analyst', 'target': 'explorer', 'kind': 'data'},
            {'source': 'explorer', 'target': 'validator', 'kind': 'data'},
            {'source': 'validator', 'target': 'analyst', 'kind': 'guarded', 'guard': 'fail'},
        ],
    }


def _single_node_dict() -> dict[str, Any]:
    return {
        'schema_version': SCHEMA_VERSION,
        'sources': ['worker'],
        'channels': ['task'],
        'tool_registry': ['read_file'],
        'prompt_templates': {
            'prompts/worker.md': 'Solve {{ task }} carefully.',
        },
        'nodes': [
            {
                'role': 'worker',
                'prompt_template': 'prompts/worker.md',
                'model': 'claude-sonnet-4-5',
                'tools': ['read_file'],
                'output': 'result',
            },
        ],
        'edges': [],
    }


def _assert_refused(spec: GraphSpec | dict[str, Any], *, rule: str, target: str, identifier: str) -> None:
    report = validate_spec(spec)
    assert report.valid is False
    matching = [r for r in report.refusals if r.rule == rule and r.target == target and r.identifier == identifier]
    assert matching, f'Expected refusal ({rule!r}, {target!r}, {identifier!r}), got {report.refusals}'
    for refusal in matching:
        assert rule in refusal.detail
        assert target in refusal.detail
        assert identifier in refusal.detail


# ---------------------------------------------------------------------------
# Schema, valid reference specs, and template extraction
# ---------------------------------------------------------------------------


def test_schema_is_valid_and_accepts_paper_example_and_single_node() -> None:
    schema = load_schema()
    Draft202012Validator.check_schema(schema)
    validator = Draft202012Validator(schema, format_checker=FormatChecker())

    for raw in (_paper_example_dict(), _single_node_dict()):
        validator.validate(raw)
        report = validate_spec(raw)
        assert report.valid is True
        assert report.refusals == ()
        round_tripped = parse_spec(raw).to_dict()
        validator.validate(round_tripped)


def test_load_spec_resolves_prompt_files_from_base_dir(tmp_path: Path) -> None:
    prompts_dir = tmp_path / 'prompts'
    prompts_dir.mkdir()
    (prompts_dir / 'a.md').write_text('Start {{ task }}', encoding='utf-8')
    (prompts_dir / 'b.md').write_text('Consume {{ plan }}', encoding='utf-8')

    spec_path = tmp_path / 'spec.json'
    spec_data = {
        'schema_version': SCHEMA_VERSION,
        'sources': ['planner'],
        'channels': ['task'],
        'tool_registry': ['search'],
        'nodes': [
            {
                'role': 'planner',
                'prompt_template': 'prompts/a.md',
                'model': 'm1',
                'tools': ['search'],
                'output': 'plan',
            },
            {
                'role': 'executor',
                'prompt_template': 'prompts/b.md',
                'model': 'm1',
                'tools': [],
                'output': 'done',
            },
        ],
        'edges': [{'source': 'planner', 'target': 'executor', 'kind': 'data'}],
    }
    spec_path.write_text(json.dumps(spec_data), encoding='utf-8')

    loaded_spec, base_dir = load_spec(spec_path)
    report = validate_spec(loaded_spec, base_dir=base_dir)
    assert report.valid is True
    assert report.template_vars_checked == 2


def test_extract_template_variables_without_rendering() -> None:
    template = 'Use {{ alpha }}, {{beta}}, {{ alpha }}, and {{ 1 / 0 }} without {{  gamma_2  }}.'
    # Scans {{ name }} tokens without rendering or evaluating `1 / 0`, deduplicated in order.
    assert extract_template_variables(template) == ('alpha', 'beta', 'gamma_2')

    text = 'Hello {{ first_var }}, {{  second_var  }}, {{ first_var }}, {not_a_var}, {{third.var}}'
    assert extract_template_variables(text) == ('first_var', 'second_var', 'third.var')

    dangerous = "Do {{ __import__('os').system('false') }} and {{ safe_input }}"
    assert extract_template_variables(dangerous) == ("__import__('os').system('false')", 'safe_input')


def test_parse_spec_rejects_non_structural_shapes() -> None:
    with pytest.raises(SpecFormatError):
        parse_spec({'nodes': 'not-a-list'})
    with pytest.raises(SpecFormatError):
        parse_spec({'nodes': [{'role': 'a', 'prompt_template': 'p', 'model': 'm', 'fan_out': {'k': True}}]})


# ---------------------------------------------------------------------------
# Malformed spec corpus: at least 2 cases per rule
# ---------------------------------------------------------------------------


def test_corpus_unresolved_template_variable() -> None:
    # Case 1: typo in upstream variable name on downstream node.
    s1 = _paper_example_dict()
    s1['prompt_templates']['prompts/explorer.md'] = 'Explore using {{ analysis }} and {{ missing_hint }}.'
    _assert_refused(s1, rule=RULE_UNRESOLVED_VARIABLE, target='explorer', identifier='missing_hint')

    # Case 2: source node references undeclared channel.
    s2 = _single_node_dict()
    s2['prompt_templates']['prompts/worker.md'] = 'Solve {{ task }} with {{ secret_channel }}.'
    _assert_refused(s2, rule=RULE_UNRESOLVED_VARIABLE, target='worker', identifier='secret_channel')


def test_corpus_unreferenced_edge_output() -> None:
    # Case 1: data edge source output omitted from target template.
    s1 = _paper_example_dict()
    s1['prompt_templates']['prompts/explorer.md'] = 'Explore freely without referencing upstream.'
    _assert_refused(s1, rule=RULE_UNREFERENCED_EDGE_OUTPUT, target='analyst -> explorer', identifier='analysis')

    # Case 2: guarded edge from non-status-only node whose output is omitted by target.
    s2 = _paper_example_dict()
    s2['nodes'][2]['status_only'] = False
    s2['nodes'][2]['output'] = 'critique'
    _assert_refused(
        s2,
        rule=RULE_UNREFERENCED_EDGE_OUTPUT,
        target='validator -> analyst [fail]',
        identifier='critique',
    )


def test_corpus_unreachable_node() -> None:
    # Case 1: disconnected orphan node with no incoming path from sources.
    s1 = _single_node_dict()
    s1['nodes'].append(
        {
            'role': 'orphan',
            'prompt_template': 'prompts/orphan.md',
            'model': 'm1',
            'tools': [],
            'output': 'orphan_out',
        }
    )
    s1['prompt_templates']['prompts/orphan.md'] = 'Do orphan work.'
    _assert_refused(s1, rule=RULE_UNREACHABLE_NODE, target='orphan', identifier='orphan')

    # Case 2: cycle detached from declared source.
    s2 = _single_node_dict()
    s2['nodes'].extend(
        [
            {'role': 'a', 'prompt_template': 'Use {{ b_out }}', 'model': 'm', 'tools': [], 'output': 'a_out'},
            {'role': 'b', 'prompt_template': 'Use {{ a_out }}', 'model': 'm', 'tools': [], 'output': 'b_out'},
        ]
    )
    s2['edges'].extend(
        [
            {'source': 'a', 'target': 'b', 'kind': 'data'},
            {'source': 'b', 'target': 'a', 'kind': 'data'},
        ]
    )
    _assert_refused(s2, rule=RULE_UNREACHABLE_NODE, target='a', identifier='a')
    _assert_refused(s2, rule=RULE_UNREACHABLE_NODE, target='b', identifier='b')


def test_corpus_duplicate_role() -> None:
    # Case 1: two nodes share role 'analyst'.
    s1 = _paper_example_dict()
    s1['nodes'].append(
        {
            'role': 'analyst',
            'prompt_template': 'prompts/analyst.md',
            'model': 'm2',
            'tools': [],
            'output': 'analysis2',
        }
    )
    _assert_refused(s1, rule=RULE_DUPLICATE_ROLE, target='analyst', identifier='analyst')

    # Case 2: two single-node entries share role 'worker'.
    s2 = _single_node_dict()
    s2['nodes'].append(dict(s2['nodes'][0]))
    _assert_refused(s2, rule=RULE_DUPLICATE_ROLE, target='worker', identifier='worker')


def test_corpus_unknown_tool() -> None:
    # Case 1: node references tool not in populated registry.
    s1 = _paper_example_dict()
    s1['nodes'][1]['tools'] = ['read_file', 'shell_exec']
    _assert_refused(s1, rule=RULE_UNKNOWN_TOOL, target='explorer', identifier='shell_exec')

    # Case 2: node references tool when registry is empty.
    s2 = _single_node_dict()
    s2['tool_registry'] = []
    _assert_refused(s2, rule=RULE_UNKNOWN_TOOL, target='worker', identifier='read_file')


def test_corpus_invalid_fan_out() -> None:
    # Case 1: k = 0.
    s1 = _paper_example_dict()
    s1['nodes'][1]['fan_out'] = {'k': 0}
    _assert_refused(s1, rule=RULE_INVALID_FAN_OUT, target='explorer', identifier='0')

    # Case 2: negative k = -4.
    s2 = _single_node_dict()
    s2['nodes'][0]['fan_out'] = {'k': -4}
    _assert_refused(s2, rule=RULE_INVALID_FAN_OUT, target='worker', identifier='-4')


def test_corpus_invalid_guard() -> None:
    # Case 1: guarded edge with invalid guard value 'maybe'.
    s1 = _paper_example_dict()
    s1['edges'][2]['guard'] = 'maybe'
    _assert_refused(
        s1,
        rule=RULE_INVALID_GUARD,
        target='validator -> analyst [maybe]',
        identifier='maybe',
    )

    # Case 2: guarded edge missing guard (None).
    s2 = _paper_example_dict()
    s2['edges'][2]['guard'] = None
    _assert_refused(
        s2,
        rule=RULE_INVALID_GUARD,
        target='validator -> analyst [None]',
        identifier='<missing>',
    )

    # Case 3: data edge with a non-null guard.
    s3 = _paper_example_dict()
    s3['edges'][0]['guard'] = 'ok'
    _assert_refused(
        s3,
        rule=RULE_INVALID_GUARD,
        target='analyst -> explorer [ok]',
        identifier='ok',
    )


def test_corpus_unknown_endpoints_and_sources() -> None:
    s1 = _single_node_dict()
    s1['edges'].append({'source': 'worker', 'target': 'ghost', 'kind': 'data'})
    _assert_refused(s1, rule=RULE_UNKNOWN_EDGE_ENDPOINT, target='worker -> ghost', identifier='ghost')

    s2 = _single_node_dict()
    s2['sources'] = ['missing_source']
    _assert_refused(s2, rule=RULE_UNKNOWN_SOURCE, target='missing_source', identifier='missing_source')


# ---------------------------------------------------------------------------
# Linear-time scaling & iterative reachability up to 100,000 nodes
# ---------------------------------------------------------------------------


def _build_chain_spec(n: int) -> GraphSpec:
    nodes = [
        NodeSpec(
            role='n0',
            prompt_template='t0',
            template='Start {{ task }}',
            model='m',
            tools=('t1',),
            output='o0',
        )
    ]
    edges: list[EdgeSpec] = []
    for i in range(1, n):
        role = f'n{i}'
        prev_out = f'o{i - 1}'
        nodes.append(
            NodeSpec(
                role=role,
                prompt_template=f't{i}',
                template=f'Use {{{{ {prev_out} }}}}',
                model='m',
                tools=('t1',),
                output=f'o{i}',
            )
        )
        edges.append(EdgeSpec(source=f'n{i - 1}', target=role, kind='data'))
    return GraphSpec(
        nodes=tuple(nodes),
        edges=tuple(edges),
        sources=('n0',),
        channels=('task',),
        tool_registry=('t1',),
    )


def test_linear_time_scaling_up_to_100k_nodes_without_recursion_limit() -> None:
    assert sys.getrecursionlimit() < 100_000
    sizes = (1_000, 10_000, 50_000, 100_000)
    timings: dict[int, float] = {}

    # Warm up regex/allocator paths before measuring.
    validate_spec(_build_chain_spec(100))

    for size in sizes:
        spec = _build_chain_spec(size)
        gc.collect()
        start = time.perf_counter()
        report = validate_spec(spec)
        elapsed = time.perf_counter() - start
        timings[size] = elapsed
        assert report.valid is True
        assert report.nodes_checked == size
        assert report.edges_checked == size - 1
        assert report.template_vars_checked == size

    # Quadratic growth would be 100x for 10k->100k and 10,000x for 1k->100k.
    ratio_10k_to_100k = timings[100_000] / max(timings[10_000], 1e-6)
    ratio_1k_to_100k = timings[100_000] / max(timings[1_000], 1e-6)
    print(f'\nloop_spec scaling timings (s): {timings} (10k->100k: {ratio_10k_to_100k:.2f}x)')
    assert ratio_10k_to_100k < 25.0, f'Expected linear scaling 10k->100k, got {ratio_10k_to_100k:.2f}x ({timings})'
    assert ratio_1k_to_100k < 400.0, f'Expected linear scaling 1k->100k, got {ratio_1k_to_100k:.2f}x ({timings})'
    assert timings[100_000] < 10.0, f'100k validation took too long: {timings[100_000]:.3f}s'


# ---------------------------------------------------------------------------
# Property test: random valid graph generator + structural mutations
# ---------------------------------------------------------------------------


def _generate_valid_graph(rng: random.Random, num_nodes: int) -> GraphSpec:
    tools_pool = ('read', 'grep', 'diff', 'test', 'lint')
    channels = ('task', 'feedback')
    nodes: list[NodeSpec] = []
    edges: list[EdgeSpec] = []
    incoming_outs: list[list[str]] = [[] for _ in range(num_nodes)]

    # Build a connected DAG rooted at node 0.
    for i in range(1, num_nodes):
        num_parents = rng.randint(1, min(3, i))
        parents = rng.sample(range(i), num_parents)
        for p in parents:
            kind = 'guarded' if rng.random() < 0.25 else 'data'
            guard = rng.choice(('ok', 'fail')) if kind == 'guarded' else None
            edges.append(EdgeSpec(source=f'r{p}', target=f'r{i}', kind=kind, guard=guard))
            incoming_outs[i].append(f'out_{p}')

    # Optional retry edge from last node back to node 0 or node 1 (status_only=True on last node).
    last_status_only = num_nodes >= 2 and rng.random() < 0.5
    if last_status_only:
        retry_target = rng.randint(0, num_nodes - 2)
        edges.append(EdgeSpec(source=f'r{num_nodes - 1}', target=f'r{retry_target}', kind='guarded', guard='fail'))

    for i in range(num_nodes):
        is_last_status = last_status_only and i == num_nodes - 1
        vars_needed = list(dict.fromkeys(incoming_outs[i]))
        if i == 0:
            vars_needed.append('task')
        if rng.random() < 0.4:
            vars_needed.append('feedback')
        tmpl = ' '.join(f'{{{{ {v} }}}}' for v in vars_needed) or 'Do work'
        node_tools = tuple(sorted(rng.sample(tools_pool, rng.randint(0, 3))))
        fan_out = FanOut(k=rng.randint(2, 8)) if rng.random() < 0.3 else None
        nodes.append(
            NodeSpec(
                role=f'r{i}',
                prompt_template=f'prompts/r{i}.md',
                template=tmpl,
                model='m1',
                tools=node_tools,
                output=None if is_last_status else f'out_{i}',
                status_only=is_last_status,
                fan_out=fan_out,
            )
        )

    return GraphSpec(
        nodes=tuple(nodes),
        edges=tuple(edges),
        sources=('r0',),
        channels=channels,
        tool_registry=tools_pool,
    )


def test_property_valid_graphs_pass_and_mutations_fail() -> None:
    schema_validator = Draft202012Validator(load_schema(), format_checker=FormatChecker())
    rng = random.Random(20261214)

    for _ in range(40):
        n = rng.randint(3, 18)
        spec = _generate_valid_graph(rng, n)
        schema_validator.validate(spec.to_dict())
        report = validate_spec(spec)
        assert report.valid is True, f'Generated valid graph failed: {report.refusals}'

        # Mutation 1: remove a referenced node (remove r0, referenced by edges and templates).
        without_r0 = GraphSpec(
            nodes=spec.nodes[1:],
            edges=spec.edges,
            sources=spec.sources,
            channels=spec.channels,
            tool_registry=spec.tool_registry,
        )
        assert validate_spec(without_r0).valid is False

        # Mutation 2: remove an edge's output reference from its target's template.
        data_edge_idx = next(idx for idx, e in enumerate(spec.edges) if not spec.nodes[int(e.source[1:])].status_only)
        target_edge = spec.edges[data_edge_idx]
        src_out = f"out_{target_edge.source[1:]}"
        mutated_nodes = list(spec.nodes)
        tgt_i = int(target_edge.target[1:])
        orig_node = mutated_nodes[tgt_i]
        assert orig_node.template is not None
        stripped_tmpl = orig_node.template.replace(f'{{{{ {src_out} }}}}', '').strip() or 'No refs'
        mutated_nodes[tgt_i] = NodeSpec(
            role=orig_node.role,
            prompt_template=orig_node.prompt_template,
            template=stripped_tmpl,
            model=orig_node.model,
            tools=orig_node.tools,
            output=orig_node.output,
            status_only=orig_node.status_only,
            fan_out=orig_node.fan_out,
        )
        unreferenced_spec = GraphSpec(
            nodes=tuple(mutated_nodes),
            edges=spec.edges,
            sources=spec.sources,
            channels=spec.channels,
            tool_registry=spec.tool_registry,
        )
        unreferenced_report = validate_spec(unreferenced_spec)
        assert unreferenced_report.valid is False
        assert any(r.rule == RULE_UNREFERENCED_EDGE_OUTPUT for r in unreferenced_report.refusals)

        # Mutation 3: remove a source link (remove edges out of r0, disconnecting r1..).
        no_source_links = GraphSpec(
            nodes=spec.nodes,
            edges=tuple(e for e in spec.edges if e.source != 'r0'),
            sources=spec.sources,
            channels=spec.channels,
            tool_registry=spec.tool_registry,
        )
        unreachable_report = validate_spec(no_source_links)
        assert unreachable_report.valid is False
        assert any(r.rule == RULE_UNREACHABLE_NODE for r in unreachable_report.refusals)


# ---------------------------------------------------------------------------
# Structural diff tests
# ---------------------------------------------------------------------------


def test_diff_no_changes() -> None:
    base = _paper_example_dict()
    diff = diff_specs(base, _paper_example_dict())
    assert diff.has_changes is False
    assert diff.change_summary() == 'no structural changes'


def test_diff_roles_added_and_removed() -> None:
    before = _paper_example_dict()
    after = _paper_example_dict()
    after['nodes'].append(
        {
            'role': 'synthesizer',
            'prompt_template': 'prompts/synth.md',
            'model': 'claude-sonnet-4-5',
            'tools': [],
            'output': 'final',
        }
    )
    added_diff = diff_specs(before, after)
    assert added_diff.has_changes is True
    assert added_diff.roles_added == ('synthesizer',)
    assert 'roles added: synthesizer' in added_diff.change_summary()

    removed_diff = diff_specs(after, before)
    assert removed_diff.roles_removed == ('synthesizer',)
    assert 'roles removed: synthesizer' in removed_diff.change_summary()


def test_diff_edges_added_removed_and_rewired() -> None:
    before = _paper_example_dict()

    # Edge added.
    with_added = _paper_example_dict()
    with_added['edges'].append({'source': 'analyst', 'target': 'validator', 'kind': 'data'})
    d_add = diff_specs(before, with_added)
    assert d_add.edges_added == (EdgeSpec(source='analyst', target='validator', kind='data', guard=None),)
    assert 'edges added' in d_add.change_summary()

    # Edge removed.
    d_rem = diff_specs(with_added, before)
    assert d_rem.edges_removed == (EdgeSpec(source='analyst', target='validator', kind='data', guard=None),)
    assert 'edges removed' in d_rem.change_summary()

    # Edge rewired (target changed: validator -> explorer instead of validator -> analyst).
    rewired_target = _paper_example_dict()
    rewired_target['edges'][2] = {'source': 'validator', 'target': 'explorer', 'kind': 'guarded', 'guard': 'fail'}
    d_rw_target = diff_specs(before, rewired_target)
    assert len(d_rw_target.edges_rewired) == 1
    assert d_rw_target.edges_rewired[0].changed_endpoint == 'target'
    assert d_rw_target.edges_rewired[0].before.target == 'analyst'
    assert d_rw_target.edges_rewired[0].after.target == 'explorer'
    assert 'edges rewired' in d_rw_target.change_summary()

    # Edge rewired (source changed: analyst -> validator instead of explorer -> validator).
    rewired_source = _paper_example_dict()
    rewired_source['edges'][1] = {'source': 'analyst', 'target': 'validator', 'kind': 'data'}
    d_rw_source = diff_specs(before, rewired_source)
    assert len(d_rw_source.edges_rewired) == 1
    assert d_rw_source.edges_rewired[0].changed_endpoint == 'source'
    assert d_rw_source.edges_rewired[0].before.source == 'explorer'
    assert d_rw_source.edges_rewired[0].after.source == 'analyst'


def test_diff_tools_prompts_and_coordination_changed() -> None:
    before = _paper_example_dict()
    after = _paper_example_dict()

    # Tools changed per role.
    after['nodes'][0]['tools'] = ['read_file', 'run_tests']  # -grep, +run_tests
    # Prompt changed (body edit under same reference).
    after['prompt_templates']['prompts/explorer.md'] = 'Deeply explore {{ analysis }} with tests.'
    # Prompt changed (reference change).
    after['nodes'][2]['prompt_template'] = 'prompts/validator_v2.md'
    after['prompt_templates']['prompts/validator_v2.md'] = 'Strictly validate {{ findings }}.'
    # Coordination changed: fan_out k 8 -> 4, status_only True -> False, edge guard fail -> ok, source & channel added.
    after['nodes'][1]['fan_out'] = {'k': 4}
    after['nodes'][2]['status_only'] = False
    after['edges'][2] = {'source': 'validator', 'target': 'analyst', 'kind': 'guarded', 'guard': 'ok'}
    after['sources'] = ['analyst', 'explorer']
    after['channels'] = ['task', 'retry_feedback', 'escalation']

    diff = diff_specs(before, after)
    assert diff.has_changes is True

    assert len(diff.tools_changed) == 1
    assert diff.tools_changed[0].role == 'analyst'
    assert diff.tools_changed[0].added == ('run_tests',)
    assert diff.tools_changed[0].removed == ('grep',)

    prompt_roles = {p.role: p for p in diff.prompts_changed}
    assert set(prompt_roles) == {'explorer', 'validator'}
    assert prompt_roles['explorer'].template_changed is True
    assert prompt_roles['validator'].before_ref == 'prompts/validator.md'
    assert prompt_roles['validator'].after_ref == 'prompts/validator_v2.md'

    coord_kinds = {(c.kind, c.target) for c in diff.coordination_changed}
    assert ('fan_out', 'explorer') in coord_kinds
    assert ('status_only', 'validator') in coord_kinds
    assert ('edge_guard', 'validator -> analyst') in coord_kinds
    assert ('source', 'explorer') in coord_kinds
    assert ('channel', 'escalation') in coord_kinds

    payload = diff.to_dict()
    assert payload['tools_changed'][0]['role'] == 'analyst'
    summary = diff.change_summary()
    assert 'tools changed:' in summary
    assert 'prompts changed:' in summary
    assert 'coordination changed:' in summary


# ---------------------------------------------------------------------------
# Independence / import boundary tests in both directions
# ---------------------------------------------------------------------------


def _collect_imports(directory: Path) -> list[tuple[Path, str]]:
    imports: list[tuple[Path, str]] = []
    for py_file in sorted(directory.rglob('*.py')):
        tree = ast.parse(py_file.read_text(encoding='utf-8'))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    imports.append((py_file, alias.name))
            elif isinstance(node, ast.ImportFrom) and node.module:
                imports.append((py_file, node.module))
    return imports


def test_loop_spec_imports_nothing_from_loop_benchmarks_or_adapters() -> None:
    forbidden = ('loop', 'benchmarks', 'adapters')
    violations = [
        (path.relative_to(ROOT), mod)
        for path, mod in _collect_imports(ROOT / 'loop_spec')
        if any(mod == prefix or mod.startswith(f'{prefix}.') for prefix in forbidden)
    ]
    assert not violations, f'Forbidden imports in loop_spec/: {violations}'
    assert hasattr(loop_spec, 'validate_spec')


def test_loop_imports_nothing_from_loop_spec() -> None:
    violations = [
        (path.relative_to(ROOT), mod)
        for path, mod in _collect_imports(ROOT / 'loop')
        if mod == 'loop_spec' or mod.startswith('loop_spec.')
    ]
    assert not violations, f'loop/ must not import loop_spec: {violations}'
