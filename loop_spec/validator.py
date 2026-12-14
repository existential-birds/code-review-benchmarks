"""Iterative, linear-time static validator for ``loop_spec`` graphs."""
from __future__ import annotations

from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from loop_spec.schema import GraphSpec, NodeSpec, parse_spec
from loop_spec.templates import extract_template_variables

RULE_UNRESOLVED_VARIABLE = 'unresolved_template_variable'
RULE_UNREFERENCED_EDGE_OUTPUT = 'unreferenced_edge_output'
RULE_UNREACHABLE_NODE = 'unreachable_node'
RULE_DUPLICATE_ROLE = 'duplicate_role'
RULE_UNKNOWN_TOOL = 'unknown_tool'
RULE_INVALID_FAN_OUT = 'invalid_fan_out'
RULE_INVALID_GUARD = 'invalid_guard'
RULE_UNKNOWN_EDGE_ENDPOINT = 'unknown_edge_endpoint'
RULE_UNKNOWN_SOURCE = 'unknown_source'

VALID_GUARDS: frozenset[str] = frozenset(('ok', 'fail'))


@dataclass(frozen=True)
class SpecRefusal:
    """One structured validation refusal naming rule, target node/edge, and offending identifier."""

    rule: str
    target: str
    target_kind: Literal['node', 'edge']
    identifier: str
    detail: str


@dataclass(frozen=True)
class ValidationReport:
    """Static validation outcome for a :class:`GraphSpec`."""

    valid: bool
    refusals: tuple[SpecRefusal, ...]
    nodes_checked: int
    edges_checked: int
    template_vars_checked: int


def _resolve_node_template(
    node: NodeSpec,
    spec: GraphSpec,
    *,
    templates: Mapping[str, str] | None,
    base_dir: Path | None,
    file_cache: dict[str, str],
) -> str:
    if node.template is not None:
        return node.template
    ref = node.prompt_template
    if templates is not None and ref in templates:
        return templates[ref]
    if ref in spec.prompt_templates:
        return spec.prompt_templates[ref]
    if base_dir is not None:
        cached = file_cache.get(ref)
        if cached is not None:
            return cached
        candidate = base_dir / ref
        if candidate.is_file():
            text = candidate.read_text(encoding='utf-8')
            file_cache[ref] = text
            return text
    return ref


def validate_spec(
    spec: GraphSpec | Mapping[str, Any],
    *,
    templates: Mapping[str, str] | None = None,
    base_dir: Path | None = None,
) -> ValidationReport:
    """Validate a graph spec in one iterative traversal linear in ``nodes + edges + template variables``."""
    parsed = spec if isinstance(spec, GraphSpec) else parse_spec(spec)

    refusals: list[SpecRefusal] = []
    registry_set = frozenset(parsed.tool_registry)
    channel_set = frozenset(parsed.channels)

    n_nodes = len(parsed.nodes)
    role_to_idx: dict[str, int] = {}
    node_vars: list[tuple[str, ...]] = [()] * n_nodes
    node_var_sets: list[frozenset[str]] = [frozenset()] * n_nodes
    total_template_vars = 0

    file_cache: dict[str, str] = {}
    ref_vars_cache: dict[str, tuple[tuple[str, ...], frozenset[str]]] = {}

    # Pass over nodes: duplicate roles, fan-out k >= 1, tool registry membership, template extraction.
    for idx, node in enumerate(parsed.nodes):
        if node.role in role_to_idx:
            refusals.append(
                SpecRefusal(
                    rule=RULE_DUPLICATE_ROLE,
                    target=node.role,
                    target_kind='node',
                    identifier=node.role,
                    detail=f'[{RULE_DUPLICATE_ROLE}] node {node.role!r}: duplicate role {node.role!r}',
                )
            )
        else:
            role_to_idx[node.role] = idx

        if node.fan_out is not None and node.fan_out.k < 1:
            k_id = str(node.fan_out.k)
            refusals.append(
                SpecRefusal(
                    rule=RULE_INVALID_FAN_OUT,
                    target=node.role,
                    target_kind='node',
                    identifier=k_id,
                    detail=f'[{RULE_INVALID_FAN_OUT}] node {node.role!r}: fan-out k={k_id} must be >= 1',
                )
            )

        for tool in node.tools:
            if tool not in registry_set:
                refusals.append(
                    SpecRefusal(
                        rule=RULE_UNKNOWN_TOOL,
                        target=node.role,
                        target_kind='node',
                        identifier=tool,
                        detail=f'[{RULE_UNKNOWN_TOOL}] node {node.role!r}: tool {tool!r} is not in tool_registry',
                    )
                )

        if node.template is None and node.prompt_template in ref_vars_cache:
            vars_tuple, vars_set = ref_vars_cache[node.prompt_template]
        else:
            tmpl_text = _resolve_node_template(
                node,
                parsed,
                templates=templates,
                base_dir=base_dir,
                file_cache=file_cache,
            )
            vars_tuple = extract_template_variables(tmpl_text)
            vars_set = frozenset(vars_tuple)
            if node.template is None:
                ref_vars_cache[node.prompt_template] = (vars_tuple, vars_set)

        node_vars[idx] = vars_tuple
        node_var_sets[idx] = vars_set
        total_template_vars += len(vars_tuple)

    # Pass over edges: endpoint existence, guard validity, flat forward-star adjacency,
    # incoming outputs, and edge output reference check.
    n_edges = len(parsed.edges)
    head = [-1] * n_nodes
    next_edge = [-1] * n_edges
    to_node = [0] * n_edges
    single_in: list[str | None] = [None] * n_nodes
    multi_in: dict[int, set[str]] = {}

    for e_idx, edge in enumerate(parsed.edges):
        edge_label = edge.label()

        if edge.kind == 'guarded':
            if edge.guard not in VALID_GUARDS:
                guard_id = edge.guard if edge.guard is not None else '<missing>'
                refusals.append(
                    SpecRefusal(
                        rule=RULE_INVALID_GUARD,
                        target=edge_label,
                        target_kind='edge',
                        identifier=guard_id,
                        detail=(
                            f"[{RULE_INVALID_GUARD}] edge {edge_label!r}: guard {guard_id!r} must be 'ok' or 'fail'"
                        ),
                    )
                )
        elif edge.kind == 'data':
            if edge.guard is not None:
                refusals.append(
                    SpecRefusal(
                        rule=RULE_INVALID_GUARD,
                        target=edge_label,
                        target_kind='edge',
                        identifier=edge.guard,
                        detail=(
                            f'[{RULE_INVALID_GUARD}] edge {edge_label!r}: data edge must not set guard {edge.guard!r}'
                        ),
                    )
                )
        else:
            guard_id = edge.guard if edge.guard is not None else edge.kind
            refusals.append(
                SpecRefusal(
                    rule=RULE_INVALID_GUARD,
                    target=edge_label,
                    target_kind='edge',
                    identifier=guard_id,
                    detail=f"[{RULE_INVALID_GUARD}] edge {edge_label!r}: invalid edge kind {edge.kind!r}",
                )
            )

        src_idx = role_to_idx.get(edge.source)
        tgt_idx = role_to_idx.get(edge.target)
        if src_idx is None:
            refusals.append(
                SpecRefusal(
                    rule=RULE_UNKNOWN_EDGE_ENDPOINT,
                    target=edge_label,
                    target_kind='edge',
                    identifier=edge.source,
                    detail=f'[{RULE_UNKNOWN_EDGE_ENDPOINT}] edge {edge_label!r}: unknown source node {edge.source!r}',
                )
            )
        if tgt_idx is None:
            refusals.append(
                SpecRefusal(
                    rule=RULE_UNKNOWN_EDGE_ENDPOINT,
                    target=edge_label,
                    target_kind='edge',
                    identifier=edge.target,
                    detail=f'[{RULE_UNKNOWN_EDGE_ENDPOINT}] edge {edge_label!r}: unknown target node {edge.target!r}',
                )
            )
        if src_idx is None or tgt_idx is None:
            continue

        to_node[e_idx] = tgt_idx
        next_edge[e_idx] = head[src_idx]
        head[src_idx] = e_idx

        src_node = parsed.nodes[src_idx]
        src_output = src_node.effective_output
        if src_output is not None:
            existing_set = multi_in.get(tgt_idx)
            if existing_set is not None:
                existing_set.add(src_output)
            else:
                first = single_in[tgt_idx]
                if first is None:
                    single_in[tgt_idx] = src_output
                elif first != src_output:
                    multi_in[tgt_idx] = {first, src_output}
        if not src_node.status_only:
            assert src_output is not None
            if src_output not in node_var_sets[tgt_idx]:
                refusals.append(
                    SpecRefusal(
                        rule=RULE_UNREFERENCED_EDGE_OUTPUT,
                        target=edge_label,
                        target_kind='edge',
                        identifier=src_output,
                        detail=(
                            f'[{RULE_UNREFERENCED_EDGE_OUTPUT}] edge {edge_label!r}: '
                            f'source output {src_output!r} is not referenced by target {edge.target!r} template'
                        ),
                    )
                )

    # Check template variables resolve to an incoming upstream output or declared channel.
    for idx, node in enumerate(parsed.nodes):
        vars_tuple = node_vars[idx]
        if not vars_tuple:
            continue
        multi = multi_in.get(idx)
        single = single_in[idx]
        for var in vars_tuple:
            if var in channel_set:
                continue
            if multi is not None:
                if var in multi:
                    continue
            elif single == var:
                continue
            refusals.append(
                SpecRefusal(
                    rule=RULE_UNRESOLVED_VARIABLE,
                    target=node.role,
                    target_kind='node',
                    identifier=var,
                    detail=(
                        f'[{RULE_UNRESOLVED_VARIABLE}] node {node.role!r}: '
                        f'template variable {var!r} resolves to neither an upstream output nor a declared channel'
                    ),
                )
            )

    # Iterative BFS reachability from declared sources (zero recursion).
    visited = [False] * n_nodes
    queue: deque[int] = deque()
    for src_role in parsed.sources:
        src_idx = role_to_idx.get(src_role)
        if src_idx is None:
            refusals.append(
                SpecRefusal(
                    rule=RULE_UNKNOWN_SOURCE,
                    target=src_role,
                    target_kind='node',
                    identifier=src_role,
                    detail=f'[{RULE_UNKNOWN_SOURCE}] source {src_role!r}: unknown role {src_role!r}',
                )
            )
        elif not visited[src_idx]:
            visited[src_idx] = True
            queue.append(src_idx)

    while queue:
        curr = queue.popleft()
        e_idx = head[curr]
        while e_idx != -1:
            nxt = to_node[e_idx]
            if not visited[nxt]:
                visited[nxt] = True
                queue.append(nxt)
            e_idx = next_edge[e_idx]

    for idx, node in enumerate(parsed.nodes):
        canonical_idx = role_to_idx[node.role]
        if idx == canonical_idx and not visited[canonical_idx]:
            refusals.append(
                SpecRefusal(
                    rule=RULE_UNREACHABLE_NODE,
                    target=node.role,
                    target_kind='node',
                    identifier=node.role,
                    detail=f'[{RULE_UNREACHABLE_NODE}] node {node.role!r}: not reachable from any source',
                )
            )

    return ValidationReport(
        valid=len(refusals) == 0,
        refusals=tuple(refusals),
        nodes_checked=n_nodes,
        edges_checked=len(parsed.edges),
        template_vars_checked=total_template_vars,
    )
