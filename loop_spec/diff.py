"""Structural diff between two ``loop_spec`` graph specifications."""
from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal

from loop_spec.schema import EdgeSpec, GraphSpec, NodeSpec, parse_spec


@dataclass(frozen=True)
class EdgeRewire:
    """An edge whose source or target endpoint changed while preserving its counterpart."""

    before: EdgeSpec
    after: EdgeSpec
    changed_endpoint: Literal['source', 'target']


@dataclass(frozen=True)
class RoleToolChange:
    """Tools added or removed for an existing role."""

    role: str
    added: tuple[str, ...]
    removed: tuple[str, ...]


@dataclass(frozen=True)
class RolePromptChange:
    """Prompt template reference or template body change for an existing role."""

    role: str
    before_ref: str
    after_ref: str
    template_changed: bool


@dataclass(frozen=True)
class CoordinationChange:
    """Change in fan-out, status-only semantics, edge guards, sources, or feedback channels."""

    kind: Literal['fan_out', 'status_only', 'edge_guard', 'source', 'channel']
    target: str
    before: Any
    after: Any


@dataclass(frozen=True)
class RoleModelChange:
    """Model change for an existing role."""

    role: str
    before: str
    after: str


@dataclass(frozen=True)
class SpecDiff:
    """Structured difference between two graph specifications."""

    roles_added: tuple[str, ...]
    roles_removed: tuple[str, ...]
    edges_added: tuple[EdgeSpec, ...]
    edges_removed: tuple[EdgeSpec, ...]
    edges_rewired: tuple[EdgeRewire, ...]
    tools_changed: tuple[RoleToolChange, ...]
    prompts_changed: tuple[RolePromptChange, ...]
    coordination_changed: tuple[CoordinationChange, ...]
    models_changed: tuple[RoleModelChange, ...] = ()

    @property
    def has_changes(self) -> bool:
        """Return ``True`` if any structural difference exists."""
        return any(
            (
                self.roles_added,
                self.roles_removed,
                self.edges_added,
                self.edges_removed,
                self.edges_rewired,
                self.tools_changed,
                self.prompts_changed,
                self.coordination_changed,
                self.models_changed,
            )
        )

    def to_dict(self) -> dict[str, Any]:
        """Serialize this diff to a JSON-compatible dictionary."""
        return {
            'roles_added': list(self.roles_added),
            'roles_removed': list(self.roles_removed),
            'edges_added': [e.to_dict() for e in self.edges_added],
            'edges_removed': [e.to_dict() for e in self.edges_removed],
            'edges_rewired': [
                {
                    'before': rw.before.to_dict(),
                    'after': rw.after.to_dict(),
                    'changed_endpoint': rw.changed_endpoint,
                }
                for rw in self.edges_rewired
            ],
            'tools_changed': [
                {'role': tc.role, 'added': list(tc.added), 'removed': list(tc.removed)}
                for tc in self.tools_changed
            ],
            'prompts_changed': [
                {
                    'role': pc.role,
                    'before_ref': pc.before_ref,
                    'after_ref': pc.after_ref,
                    'template_changed': pc.template_changed,
                }
                for pc in self.prompts_changed
            ],
            'coordination_changed': [
                {
                    'kind': cc.kind,
                    'target': cc.target,
                    'before': cc.before,
                    'after': cc.after,
                }
                for cc in self.coordination_changed
            ],
            'models_changed': [
                {'role': mc.role, 'before': mc.before, 'after': mc.after}
                for mc in self.models_changed
            ],
        }

    def change_summary(self) -> str:
        """Render a concise one-line summary suitable for an adapter's ledger ``change_summary``."""
        if not self.has_changes:
            return 'no structural changes'
        parts: list[str] = []
        if self.roles_added:
            parts.append(f"roles added: {', '.join(self.roles_added)}")
        if self.roles_removed:
            parts.append(f"roles removed: {', '.join(self.roles_removed)}")
        if self.edges_added:
            parts.append(f"edges added: {', '.join(e.label() for e in self.edges_added)}")
        if self.edges_removed:
            parts.append(f"edges removed: {', '.join(e.label() for e in self.edges_removed)}")
        if self.edges_rewired:
            parts.append(
                f"edges rewired: {', '.join(f'{rw.before.label()} => {rw.after.label()}' for rw in self.edges_rewired)}"
            )
        if self.tools_changed:
            tool_strs = []
            for tc in self.tools_changed:
                segs = []
                if tc.added:
                    segs.append(f"+[{', '.join(tc.added)}]")
                if tc.removed:
                    segs.append(f"-[{', '.join(tc.removed)}]")
                tool_strs.append(f"{tc.role} ({' '.join(segs)})")
            parts.append(f"tools changed: {', '.join(tool_strs)}")
        if self.prompts_changed:
            parts.append(f"prompts changed: {', '.join(pc.role for pc in self.prompts_changed)}")
        if self.coordination_changed:
            parts.append(
                f"coordination changed: {', '.join(f'{cc.kind}({cc.target})' for cc in self.coordination_changed)}"
            )
        if self.models_changed:
            parts.append(
                f"models changed: {', '.join(f'{mc.role} ({mc.before} -> {mc.after})' for mc in self.models_changed)}"
            )
        return '; '.join(parts)


def _edge_sort_key(edge: EdgeSpec) -> tuple[str, str, str, str]:
    return (edge.source, edge.target, edge.kind, edge.guard or '')


def _resolved_template_body(node: NodeSpec, spec: GraphSpec) -> str | None:
    if node.template is not None:
        return node.template
    if node.prompt_template in spec.prompt_templates:
        return spec.prompt_templates[node.prompt_template]
    return None


def diff_specs(
    before: GraphSpec | Mapping[str, Any],
    after: GraphSpec | Mapping[str, Any],
) -> SpecDiff:
    """Compute the structural diff between ``before`` and ``after`` graph specs."""
    before_spec = before if isinstance(before, GraphSpec) else parse_spec(before)
    after_spec = after if isinstance(after, GraphSpec) else parse_spec(after)

    before_nodes = {node.role: node for node in before_spec.nodes}
    after_nodes = {node.role: node for node in after_spec.nodes}

    roles_added = tuple(sorted(set(after_nodes) - set(before_nodes)))
    roles_removed = tuple(sorted(set(before_nodes) - set(after_nodes)))
    shared_roles = sorted(set(before_nodes) & set(after_nodes))

    tools_changed: list[RoleToolChange] = []
    prompts_changed: list[RolePromptChange] = []
    coordination_changed: list[CoordinationChange] = []
    models_changed: list[RoleModelChange] = []

    for role in shared_roles:
        b_node = before_nodes[role]
        a_node = after_nodes[role]

        b_tools = set(b_node.tools)
        a_tools = set(a_node.tools)
        if b_tools != a_tools:
            tools_changed.append(
                RoleToolChange(
                    role=role,
                    added=tuple(sorted(a_tools - b_tools)),
                    removed=tuple(sorted(b_tools - a_tools)),
                )
            )

        b_body = _resolved_template_body(b_node, before_spec)
        a_body = _resolved_template_body(a_node, after_spec)
        ref_changed = b_node.prompt_template != a_node.prompt_template
        body_changed = b_body != a_body
        if ref_changed or body_changed:
            prompts_changed.append(
                RolePromptChange(
                    role=role,
                    before_ref=b_node.prompt_template,
                    after_ref=a_node.prompt_template,
                    template_changed=body_changed,
                )
            )

        b_k = b_node.fan_out.k if b_node.fan_out is not None else None
        a_k = a_node.fan_out.k if a_node.fan_out is not None else None
        if b_k != a_k:
            coordination_changed.append(
                CoordinationChange(kind='fan_out', target=role, before=b_k, after=a_k)
            )

        if b_node.status_only != a_node.status_only:
            coordination_changed.append(
                CoordinationChange(
                    kind='status_only',
                    target=role,
                    before=b_node.status_only,
                    after=a_node.status_only,
                )
            )

        if b_node.model != a_node.model:
            models_changed.append(RoleModelChange(role=role, before=b_node.model, after=a_node.model))

    # Sources and channels coordination changes.
    b_sources = set(before_spec.sources)
    a_sources = set(after_spec.sources)
    for src in sorted(a_sources - b_sources):
        coordination_changed.append(CoordinationChange(kind='source', target=src, before=False, after=True))
    for src in sorted(b_sources - a_sources):
        coordination_changed.append(CoordinationChange(kind='source', target=src, before=True, after=False))

    b_channels = set(before_spec.channels)
    a_channels = set(after_spec.channels)
    for ch in sorted(a_channels - b_channels):
        coordination_changed.append(CoordinationChange(kind='channel', target=ch, before=False, after=True))
    for ch in sorted(b_channels - a_channels):
        coordination_changed.append(CoordinationChange(kind='channel', target=ch, before=True, after=False))

    # Edge diffing: exact match -> same (source, target) coordination change -> rewire -> added/removed.
    b_counts = Counter(before_spec.edges)
    a_counts = Counter(after_spec.edges)
    unmatched_removed: list[EdgeSpec] = sorted((b_counts - a_counts).elements(), key=_edge_sort_key)
    unmatched_added: list[EdgeSpec] = sorted((a_counts - b_counts).elements(), key=_edge_sort_key)

    used_removed: set[int] = set()
    used_added: set[int] = set()

    # 1. Pair edges with identical (source, target) whose kind/guard changed.
    for r_idx, r_edge in enumerate(unmatched_removed):
        for a_idx, a_edge in enumerate(unmatched_added):
            if a_idx in used_added:
                continue
            if (r_edge.source, r_edge.target) == (a_edge.source, a_edge.target):
                used_removed.add(r_idx)
                used_added.add(a_idx)
                coordination_changed.append(
                    CoordinationChange(
                        kind='edge_guard',
                        target=f'{r_edge.source} -> {r_edge.target}',
                        before={'kind': r_edge.kind, 'guard': r_edge.guard},
                        after={'kind': a_edge.kind, 'guard': a_edge.guard},
                    )
                )
                break

    # 2. Pair rewired edges sharing source (target changed) or sharing target (source changed).
    edges_rewired: list[EdgeRewire] = []
    for r_idx, r_edge in enumerate(unmatched_removed):
        if r_idx in used_removed:
            continue
        for a_idx, a_edge in enumerate(unmatched_added):
            if a_idx in used_added:
                continue
            if (r_edge.source, r_edge.kind, r_edge.guard) == (a_edge.source, a_edge.kind, a_edge.guard):
                used_removed.add(r_idx)
                used_added.add(a_idx)
                edges_rewired.append(EdgeRewire(before=r_edge, after=a_edge, changed_endpoint='target'))
                break

    for r_idx, r_edge in enumerate(unmatched_removed):
        if r_idx in used_removed:
            continue
        for a_idx, a_edge in enumerate(unmatched_added):
            if a_idx in used_added:
                continue
            if (r_edge.target, r_edge.kind, r_edge.guard) == (a_edge.target, a_edge.kind, a_edge.guard):
                used_removed.add(r_idx)
                used_added.add(a_idx)
                edges_rewired.append(EdgeRewire(before=r_edge, after=a_edge, changed_endpoint='source'))
                break

    edges_removed = tuple(e for idx, e in enumerate(unmatched_removed) if idx not in used_removed)
    edges_added = tuple(e for idx, e in enumerate(unmatched_added) if idx not in used_added)

    return SpecDiff(
        roles_added=roles_added,
        roles_removed=roles_removed,
        edges_added=edges_added,
        edges_removed=edges_removed,
        edges_rewired=tuple(edges_rewired),
        tools_changed=tuple(tools_changed),
        prompts_changed=tuple(prompts_changed),
        coordination_changed=tuple(coordination_changed),
        models_changed=tuple(models_changed),
    )
