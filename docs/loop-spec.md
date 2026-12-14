# Graph-Spec Library (`loop_spec`)

`loop_spec` is a standalone, dependency-light library defining a reference typed graph specification format (`loop.graph-spec.v1`), a linear-time iterative static validator, `{{ name }}` template variable extraction without rendering, and a structural diff for harness topologies.

It lives at [`loop_spec/`](../loop_spec/) and is independent of the general improvement loop:

- `loop_spec/` imports nothing from `loop/`, `benchmarks/`, or `adapters/`.
- `loop/` imports nothing from `loop_spec/`.
- Adapters whose harness uses a typed graph call `loop_spec.validate_spec` inside `validate_candidate` and record `loop_spec.diff_specs(before, after).change_summary()` in the ledger's `change_summary`.

## Format and JSON Schema

The JSON Schema lives at [`loop_spec/schemas/graph_spec.schema.json`](../loop_spec/schemas/graph_spec.schema.json) (`schema_version`: `"loop.graph-spec.v1"`).

| Field | Type | Meaning |
| --- | --- | --- |
| `schema_version` | `str` | Must be `"loop.graph-spec.v1"`. |
| `sources` | `list[str]` | Entry roles where execution starts; reachability is checked from these roles. |
| `channels` | `list[str]` | Declared feedback/input channels available to any node template via `{{ name }}`. |
| `tool_registry` | `list[str]` | Declared tool identifiers allowed in `node.tools`. |
| `prompt_templates` | `dict[str, str]` | Optional map from `prompt_template` reference to template text (or supply inline `node.template` / files relative to `base_dir`). |
| `nodes` | `list[NodeSpec]` | Agent nodes with `role`, `prompt_template`, `model`, `tools`, optional `output`, optional `status_only` (`bool`), and optional `fan_out: {"k": int}`. |
| `edges` | `list[EdgeSpec]` | Directed edges (`source`, `target`, `kind`: `"data"` or `"guarded"` with `guard`: `"ok"` or `"fail"`). |

## Paper example: analyst, eight explorers, and validator with retry edge

Inspired by [AgentFlow (arXiv:2604.20801)](https://www.alphaxiv.org/abs/2604.20801), a multi-agent review or search harness with an `analyst`, eight `explorer` copies (`fan_out.k = 8`), and a `validator` with a `fail` retry edge back to `analyst`:

```json
{
  "schema_version": "loop.graph-spec.v1",
  "sources": ["analyst"],
  "channels": ["task", "retry_feedback"],
  "tool_registry": ["read_file", "grep", "git_diff", "run_tests"],
  "prompt_templates": {
    "prompts/analyst.md": "Plan the investigation for {{ task }}. Prior feedback: {{ retry_feedback }}.",
    "prompts/explorer.md": "Explore the codebase using plan: {{ analysis }}.",
    "prompts/validator.md": "Validate the explorer findings: {{ findings }}."
  },
  "nodes": [
    {
      "role": "analyst",
      "prompt_template": "prompts/analyst.md",
      "model": "claude-sonnet-4-5",
      "tools": ["read_file", "grep"],
      "output": "analysis"
    },
    {
      "role": "explorer",
      "prompt_template": "prompts/explorer.md",
      "model": "claude-haiku-4-5",
      "tools": ["read_file", "grep", "git_diff"],
      "fan_out": { "k": 8 },
      "output": "findings"
    },
    {
      "role": "validator",
      "prompt_template": "prompts/validator.md",
      "model": "claude-sonnet-4-5",
      "tools": ["read_file", "run_tests"],
      "status_only": true
    }
  ],
  "edges": [
    { "source": "analyst", "target": "explorer", "kind": "data" },
    { "source": "explorer", "target": "validator", "kind": "data" },
    { "source": "validator", "target": "analyst", "kind": "guarded", "guard": "fail" }
  ]
}
```

Here:
- `analyst` is in `sources`, so reachability still holds even with the `validator -> analyst` retry cycle.
- `explorer` fans out into `k = 8` copies and references `{{ analysis }}` from `analyst`.
- `validator` references `{{ findings }}` from `explorer` and sets `"status_only": true`, so its `fail` retry edge back to `analyst` does not require `analyst` to interpolate a payload variable from `validator` (while `analyst` reads `{{ task }}` and `{{ retry_feedback }}` from declared `channels`).

## Static validation rules

`loop_spec.validate_spec` performs a single iterative traversal in $O(|V| + |E| + |T|)$ time (nodes + edges + template variables), making zero model calls and using no recursion (safe on graphs with 100,000+ nodes). Every refusal (`SpecRefusal`) names the `rule`, the offending `target` (node role or edge label), and the offending `identifier`:

| Rule | Condition refused |
| --- | --- |
| `unresolved_template_variable` | A template variable `{{ name }}` resolves to neither an incoming edge's source output nor a declared channel. |
| `unreferenced_edge_output` | An edge's source node output is not referenced by its target's template (unless the source sets `status_only: true`). |
| `unreachable_node` | A node is not reachable from any role in `sources`. |
| `duplicate_role` | Two or more nodes share the same `role`. |
| `unknown_tool` | A node's `tools` lists a tool missing from `tool_registry`. |
| `invalid_fan_out` | A node's `fan_out.k` is below `1`. |
| `invalid_guard` | A guarded edge's `guard` is neither `"ok"` nor `"fail"`, a data edge sets a `guard`, or an edge `kind` is invalid. |
| `unknown_edge_endpoint` | An edge's `source` or `target` names a role not present in `nodes`. |
| `unknown_source` | `sources` names a role not present in `nodes`. |

Template variables are extracted with `extract_template_variables(template)` by scanning `{{ name }}` placeholders without rendering.

## Structural diff

`loop_spec.diff_specs(before, after)` returns a `SpecDiff` capturing:

- `roles_added` / `roles_removed`
- `edges_added` / `edges_removed` / `edges_rewired`
- `tools_changed` per role
- `prompts_changed` per role (template reference or body)
- `coordination_changed` (`fan_out`, `status_only`, edge `guard`/`kind`, `sources`, `channels`)
- `models_changed` per role

Call `diff.change_summary()` for a concise summary string (or `diff.to_dict()` for structured metadata).
