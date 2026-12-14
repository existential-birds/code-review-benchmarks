"""Typed graph-spec dataclasses, JSON Schema loading, and JSON parsing."""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
import json
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 'loop.graph-spec.v1'
SCHEMAS_DIR = Path(__file__).resolve().parent / 'schemas'


class SpecFormatError(ValueError):
    """Raised when a graph-spec document has an invalid structural shape."""


def load_schema() -> dict[str, Any]:
    """Load the JSON Schema for ``loop.graph-spec.v1``."""
    path = SCHEMAS_DIR / 'graph_spec.schema.json'
    loaded: dict[str, Any] = json.loads(path.read_text(encoding='utf-8'))
    return loaded


@dataclass(frozen=True)
class FanOut:
    """Fan-out multiplier splitting a node into ``k`` parallel copies."""

    k: int


@dataclass(frozen=True)
class NodeSpec:
    """One agent role node in a harness graph specification."""

    role: str
    prompt_template: str
    model: str
    tools: tuple[str, ...] = ()
    output: str | None = None
    status_only: bool = False
    fan_out: FanOut | None = None
    template: str | None = None

    @property
    def effective_output(self) -> str | None:
        """Return the output variable name carried on outgoing edges, if any."""
        if self.status_only:
            return self.output
        return self.output if self.output is not None else self.role

    def to_dict(self) -> dict[str, Any]:
        """Serialize this node to a JSON-compatible dictionary."""
        data: dict[str, Any] = {
            'role': self.role,
            'prompt_template': self.prompt_template,
            'model': self.model,
            'tools': list(self.tools),
        }
        if self.template is not None:
            data['template'] = self.template
        if self.output is not None:
            data['output'] = self.output
        if self.status_only:
            data['status_only'] = True
        if self.fan_out is not None:
            data['fan_out'] = {'k': self.fan_out.k}
        return data


@dataclass(frozen=True)
class EdgeSpec:
    """Directed data or guarded edge between two roles."""

    source: str
    target: str
    kind: str = 'data'
    guard: str | None = None

    def label(self) -> str:
        """Human-readable edge identifier for diagnostics and diffs."""
        if self.kind == 'guarded' or self.guard is not None:
            return f'{self.source} -> {self.target} [{self.guard}]'
        return f'{self.source} -> {self.target}'

    def to_dict(self) -> dict[str, Any]:
        """Serialize this edge to a JSON-compatible dictionary."""
        data: dict[str, Any] = {
            'source': self.source,
            'target': self.target,
            'kind': self.kind,
        }
        if self.guard is not None:
            data['guard'] = self.guard
        return data


@dataclass(frozen=True)
class GraphSpec:
    """Typed harness graph specification."""

    nodes: tuple[NodeSpec, ...]
    edges: tuple[EdgeSpec, ...] = ()
    sources: tuple[str, ...] = ()
    channels: tuple[str, ...] = ()
    tool_registry: tuple[str, ...] = ()
    prompt_templates: Mapping[str, str] = field(default_factory=dict)
    schema_version: str = SCHEMA_VERSION

    def to_dict(self) -> dict[str, Any]:
        """Serialize this spec to a JSON-compatible dictionary matching the schema."""
        data: dict[str, Any] = {
            'schema_version': self.schema_version,
            'sources': list(self.sources),
            'channels': list(self.channels),
            'tool_registry': list(self.tool_registry),
            'nodes': [node.to_dict() for node in self.nodes],
            'edges': [edge.to_dict() for edge in self.edges],
        }
        if self.prompt_templates:
            data['prompt_templates'] = dict(self.prompt_templates)
        return data


def _require_str(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not value:
        raise SpecFormatError(f'{field_name} must be a non-empty string')
    return value


def _require_str_tuple(value: Any, field_name: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(item, str) and item for item in value):
        raise SpecFormatError(f'{field_name} must be a list of non-empty strings')
    return tuple(value)


def parse_spec(data: Mapping[str, Any]) -> GraphSpec:
    """Parse a raw JSON mapping into a :class:`GraphSpec` without running static graph rules."""
    if not isinstance(data, Mapping):
        raise SpecFormatError('graph spec must be a mapping')

    schema_version = data.get('schema_version', SCHEMA_VERSION)
    if not isinstance(schema_version, str) or not schema_version:
        raise SpecFormatError('schema_version must be a non-empty string')

    raw_nodes = data.get('nodes')
    if not isinstance(raw_nodes, list):
        raise SpecFormatError('nodes must be a list')

    nodes: list[NodeSpec] = []
    for idx, raw_node in enumerate(raw_nodes):
        if not isinstance(raw_node, Mapping):
            raise SpecFormatError(f'nodes[{idx}] must be a mapping')
        role = _require_str(raw_node.get('role'), f'nodes[{idx}].role')
        prompt_template = _require_str(raw_node.get('prompt_template'), f'nodes[{idx}].prompt_template')
        model = _require_str(raw_node.get('model'), f'nodes[{idx}].model')
        tools = _require_str_tuple(raw_node.get('tools', []), f'nodes[{idx}].tools')

        raw_output = raw_node.get('output')
        if raw_output is not None and (not isinstance(raw_output, str) or not raw_output):
            raise SpecFormatError(f'nodes[{idx}].output must be a non-empty string or null')

        raw_status_only = raw_node.get('status_only', False)
        if not isinstance(raw_status_only, bool):
            raise SpecFormatError(f'nodes[{idx}].status_only must be a boolean')

        raw_template = raw_node.get('template')
        if raw_template is not None and not isinstance(raw_template, str):
            raise SpecFormatError(f'nodes[{idx}].template must be a string or null')

        fan_out: FanOut | None = None
        raw_fan_out = raw_node.get('fan_out')
        if raw_fan_out is not None:
            if not isinstance(raw_fan_out, Mapping):
                raise SpecFormatError(f'nodes[{idx}].fan_out must be a mapping')
            k = raw_fan_out.get('k')
            if isinstance(k, bool) or not isinstance(k, int):
                raise SpecFormatError(f'nodes[{idx}].fan_out.k must be an integer')
            fan_out = FanOut(k=k)

        nodes.append(
            NodeSpec(
                role=role,
                prompt_template=prompt_template,
                model=model,
                tools=tools,
                output=raw_output,
                status_only=raw_status_only,
                fan_out=fan_out,
                template=raw_template,
            )
        )

    raw_edges = data.get('edges', [])
    if not isinstance(raw_edges, list):
        raise SpecFormatError('edges must be a list')

    edges: list[EdgeSpec] = []
    for idx, raw_edge in enumerate(raw_edges):
        if not isinstance(raw_edge, Mapping):
            raise SpecFormatError(f'edges[{idx}] must be a mapping')
        source = _require_str(raw_edge.get('source'), f'edges[{idx}].source')
        target = _require_str(raw_edge.get('target'), f'edges[{idx}].target')
        raw_guard = raw_edge.get('guard')
        if raw_guard is not None and not isinstance(raw_guard, str):
            raise SpecFormatError(f'edges[{idx}].guard must be a string or null')
        raw_kind = raw_edge.get('kind')
        if raw_kind is None:
            kind = 'guarded' if raw_guard is not None else 'data'
        elif isinstance(raw_kind, str) and raw_kind:
            kind = raw_kind
        else:
            raise SpecFormatError(f'edges[{idx}].kind must be a non-empty string')
        edges.append(EdgeSpec(source=source, target=target, kind=kind, guard=raw_guard))

    sources = _require_str_tuple(data.get('sources', []), 'sources')
    channels = _require_str_tuple(data.get('channels', []), 'channels')
    tool_registry = _require_str_tuple(data.get('tool_registry', []), 'tool_registry')

    raw_prompt_templates = data.get('prompt_templates', {})
    if not isinstance(raw_prompt_templates, Mapping) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in raw_prompt_templates.items()
    ):
        raise SpecFormatError('prompt_templates must be a string-to-string mapping')

    return GraphSpec(
        nodes=tuple(nodes),
        edges=tuple(edges),
        sources=sources,
        channels=channels,
        tool_registry=tool_registry,
        prompt_templates=dict(raw_prompt_templates),
        schema_version=schema_version,
    )


def load_spec(path: str | Path) -> tuple[GraphSpec, Path]:
    """Load and parse a graph spec JSON file, returning ``(spec, base_dir)``."""
    spec_path = Path(path)
    loaded = json.loads(spec_path.read_text(encoding='utf-8'))
    if not isinstance(loaded, Mapping):
        raise SpecFormatError(f'{spec_path} must contain a JSON object')
    return parse_spec(loaded), spec_path.parent
