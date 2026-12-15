"""Two-node prompt harness runner supporting OpenAI-compatible and offline recorded backends."""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
from typing import Any, Protocol
import urllib.error
import urllib.request

from loop import contract
import loop_spec

RECORDED_RESPONSES_PATH = Path(__file__).with_name('recorded_responses.json')
ENV_TOY_BACKEND = 'TOY_BACKEND'
ENV_TOY_CASSETTE = 'TOY_RECORDED_RESPONSES'
DEFAULT_OPENROUTER_BASE_URL = 'https://openrouter.ai/api/v1'
DEFAULT_OPENAI_BASE_URL = 'https://api.openai.com/v1'


@dataclass(frozen=True)
class ModelResponse:
    """Normalized model completion response and usage."""

    content: str
    input_tokens: int
    output_tokens: int
    cost_usd: float


class ModelBackend(Protocol):
    """Chat-completion backend protocol shared by live HTTP and offline recorded modes."""

    def complete(self, model: str, prompt: str) -> ModelResponse:
        """Run one single-turn user prompt completion and return response + usage."""
        ...


def prompt_hash(model: str, prompt: str) -> str:
    """Canonical SHA-256 key for a ``(model, prompt)`` completion request."""
    payload = f'{model}\n{prompt}'.encode('utf-8')
    return hashlib.sha256(payload).hexdigest()


class RecordedBackend:
    """Offline deterministic model backend backed by SHA-256-keyed JSON cassettes."""

    def __init__(
        self,
        cassette_paths: Sequence[Path] | None = None,
        extra_entries: Mapping[str, Mapping[str, Any]] | None = None,
    ) -> None:
        self._entries: dict[str, dict[str, Any]] = {}
        paths = list(cassette_paths) if cassette_paths is not None else [RECORDED_RESPONSES_PATH]
        env_extra = os.environ.get(ENV_TOY_CASSETTE, '').strip()
        if env_extra:
            for item in env_extra.split(os.pathsep):
                if item.strip():
                    paths.append(Path(item.strip()))
        for path in paths:
            if not path.is_file():
                raise FileNotFoundError(f'Missing recorded response cassette: {path}')
            raw = json.loads(path.read_text(encoding='utf-8'))
            responses = raw.get('responses') if isinstance(raw, Mapping) and 'responses' in raw else raw
            if not isinstance(responses, Mapping):
                raise ValueError(f'Recorded cassette {path} must be a JSON object')
            for key, val in responses.items():
                if isinstance(val, Mapping):
                    self._entries[str(key)] = dict(val)
        if extra_entries:
            for key, val in extra_entries.items():
                self._entries[str(key)] = dict(val)

    def complete(self, model: str, prompt: str) -> ModelResponse:
        key = prompt_hash(model, prompt)
        entry = self._entries.get(key)
        if entry is None:
            fallback_key = hashlib.sha256(prompt.encode('utf-8')).hexdigest()
            entry = self._entries.get(fallback_key)
        if entry is None:
            raise KeyError(
                f'No recorded response found for model={model!r} prompt_sha256={key}'
            )
        return ModelResponse(
            content=str(entry['content']),
            input_tokens=int(entry.get('input_tokens', 0)),
            output_tokens=int(entry.get('output_tokens', 0)),
            cost_usd=float(entry.get('cost_usd', 0.0)),
        )


def _live_api_key_and_base_url(solver_config: Mapping[str, str]) -> tuple[str, str, str]:
    provider = solver_config.get('provider', 'openrouter').strip().lower()
    env_base = os.environ.get('OPENAI_BASE_URL', '').strip()
    if provider == 'openrouter':
        base_url = env_base or solver_config.get('base_url', DEFAULT_OPENROUTER_BASE_URL).strip()
        key_name = 'OPENROUTER_API_KEY' if os.environ.get('OPENROUTER_API_KEY') else (
            'OPENAI_API_KEY' if env_base and os.environ.get('OPENAI_API_KEY') else 'OPENROUTER_API_KEY'
        )
        return os.environ.get(key_name, '').strip(), key_name, base_url.rstrip('/')
    base_url = env_base or solver_config.get('base_url', DEFAULT_OPENAI_BASE_URL).strip()
    return os.environ.get('OPENAI_API_KEY', '').strip(), 'OPENAI_API_KEY', base_url.rstrip('/')


class OpenAICompatBackend:
    """OpenAI-compatible ``/chat/completions`` HTTP backend (OpenRouter or ``OPENAI_BASE_URL``)."""

    def __init__(
        self,
        *,
        api_key: str,
        base_url: str = DEFAULT_OPENROUTER_BASE_URL,
        timeout_seconds: float = 60.0,
    ) -> None:
        if not api_key:
            raise ValueError('OpenAICompatBackend requires a non-empty API key')
        self.api_key = api_key
        self.base_url = base_url.rstrip('/')
        self.timeout_seconds = timeout_seconds

    def build_request(self, model: str, prompt: str) -> urllib.request.Request:
        url = f'{self.base_url}/chat/completions'
        body = json.dumps(
            {
                'model': model,
                'messages': [{'role': 'user', 'content': prompt}],
                'temperature': 0.0,
                'max_tokens': 128,
            },
            allow_nan=False,
        ).encode('utf-8')
        headers = {
            'Authorization': f'Bearer {self.api_key}',
            'Content-Type': 'application/json',
            'Accept': 'application/json',
        }
        return urllib.request.Request(url, data=body, headers=headers, method='POST')

    def complete(self, model: str, prompt: str) -> ModelResponse:
        req = self.build_request(model, prompt)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_seconds) as resp:
                raw = json.loads(resp.read().decode('utf-8'))
        except urllib.error.HTTPError as error:
            detail = error.read().decode('utf-8', errors='replace')
            raise RuntimeError(f'HTTP {error.code} from {self.base_url}: {detail}') from error
        choices = raw.get('choices') or []
        if not choices:
            raise RuntimeError(f'OpenAI-compatible response returned no choices: {raw!r}')
        content = str((choices[0].get('message') or {}).get('content') or '')
        usage = raw.get('usage') or {}
        in_tok = int(usage.get('prompt_tokens') or 0)
        out_tok = int(usage.get('completion_tokens') or 0)
        raw_cost = usage.get('cost')
        if raw_cost is not None:
            cost_usd = float(raw_cost)
        else:
            # Conservative fallback estimate ($0.50 / 1M input, $1.50 / 1M output).
            cost_usd = (in_tok * 0.50 + out_tok * 1.50) / 1_000_000.0
        return ModelResponse(
            content=content,
            input_tokens=in_tok,
            output_tokens=out_tok,
            cost_usd=cost_usd,
        )


def _solver_config(agent_settings: contract.AgentSettings) -> dict[str, str]:
    for slot in agent_settings.slots:
        if slot.role == 'solver':
            return dict(slot.config)
    raise KeyError("Toy settings lack required 'solver' slot")


def is_recorded_mode() -> bool:
    mode = os.environ.get(ENV_TOY_BACKEND, '').strip().lower()
    if mode == 'recorded':
        return True
    if mode and mode not in ('live', 'openai', 'openrouter', 'openai_compat'):
        raise ValueError(f'Unsupported {ENV_TOY_BACKEND}: {mode!r}')
    return bool(os.environ.get(ENV_TOY_CASSETTE, '').strip()) and mode == ''


def resolve_backend(
    agent_settings: contract.AgentSettings,
    *,
    backend: ModelBackend | None = None,
) -> ModelBackend:
    """Resolve the active model backend (explicit, offline recorded, or live OpenAI-compatible)."""
    if backend is not None:
        return backend
    if is_recorded_mode():
        return RecordedBackend()
    solver_cfg = _solver_config(agent_settings)
    api_key, key_name, base_url = _live_api_key_and_base_url(solver_cfg)
    if not api_key:
        raise RuntimeError(
            f'Missing {key_name} for toy solver slot ({solver_cfg.get("model", "unknown")}); '
            f'set {key_name} (or set {ENV_TOY_BACKEND}=recorded for offline runs)'
        )
    return OpenAICompatBackend(api_key=api_key, base_url=base_url)


def check_prerequisites(
    agent_settings: contract.AgentSettings,
    *,
    backend: ModelBackend | None = None,
) -> None:
    """Verify either offline recorded cassette availability or live API credentials."""
    if backend is not None:
        return
    if is_recorded_mode():
        RecordedBackend()
        return
    solver_cfg = _solver_config(agent_settings)
    api_key, key_name, _ = _live_api_key_and_base_url(solver_cfg)
    if not api_key:
        raise RuntimeError(
            f'Missing {key_name} for toy solver slot; export {key_name} before running'
        )


def _render_template(template: str, variables: Mapping[str, str]) -> str:
    rendered = template
    for name, value in variables.items():
        rendered = rendered.replace('{{ ' + name + ' }}', value)
        rendered = rendered.replace('{{' + name + '}}', value)
    return rendered


@dataclass(frozen=True)
class HarnessExecution:
    """Execution trace and aggregate usage from running the 2-node graph on one case."""

    final_output: str
    stage_outputs: Mapping[str, str]
    input_tokens: int
    output_tokens: int
    total_tokens: int
    cost_usd: float


def run_harness_case(
    harness_dir: Path,
    case_input: str,
    *,
    backend: ModelBackend,
    model_override: str | None = None,
) -> HarnessExecution:
    """Execute the validated ``loop_spec`` graph (``solver`` -> ``formatter``) on one input."""
    spec_path = harness_dir / 'graph.json'
    spec, base_dir = loop_spec.load_spec(spec_path)
    report = loop_spec.validate_spec(spec, base_dir=base_dir)
    if not report.valid:
        details = '; '.join(refusal.detail for refusal in report.refusals)
        raise ValueError(f'Invalid toy graph spec at {spec_path}: {details}')

    nodes_by_role = {node.role: node for node in spec.nodes}
    incoming_from: dict[str, list[tuple[str, str]]] = {node.role: [] for node in spec.nodes}
    outgoing_to: dict[str, list[str]] = {node.role: [] for node in spec.nodes}
    in_degree: dict[str, int] = {node.role: 0 for node in spec.nodes}

    for edge in spec.edges:
        src_node = nodes_by_role[edge.source]
        if src_node.effective_output is not None:
            incoming_from[edge.target].append((edge.source, src_node.effective_output))
        outgoing_to[edge.source].append(edge.target)
        in_degree[edge.target] += 1

    queue = [role for role, deg in in_degree.items() if deg == 0]
    order: list[str] = []
    while queue:
        role = queue.pop(0)
        order.append(role)
        for nxt in outgoing_to[role]:
            in_degree[nxt] -= 1
            if in_degree[nxt] == 0:
                queue.append(nxt)

    if len(order) != len(spec.nodes):
        raise ValueError('Toy harness graph contains a cycle')

    stage_outputs: dict[str, str] = {}
    in_tokens = 0
    out_tokens = 0
    total_cost = 0.0
    last_output = ''

    for role in order:
        node = nodes_by_role[role]
        template_path = (base_dir / node.prompt_template).resolve()
        if not template_path.is_relative_to(base_dir.resolve()) or not template_path.is_file():
            raise FileNotFoundError(f'Missing prompt template for role {role!r}: {node.prompt_template}')
        template_text = template_path.read_text(encoding='utf-8')
        variables: dict[str, str] = {'task': case_input}
        for src_role, var_name in incoming_from[role]:
            variables[var_name] = stage_outputs[src_role]
        rendered = _render_template(template_text, variables)
        model_name = model_override or node.model
        resp = backend.complete(model_name, rendered)
        cleaned = resp.content.strip()
        stage_outputs[role] = cleaned
        last_output = cleaned
        in_tokens += resp.input_tokens
        out_tokens += resp.output_tokens
        total_cost += resp.cost_usd

    return HarnessExecution(
        final_output=last_output,
        stage_outputs=stage_outputs,
        input_tokens=in_tokens,
        output_tokens=out_tokens,
        total_tokens=in_tokens + out_tokens,
        cost_usd=total_cost,
    )
