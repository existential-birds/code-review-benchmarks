"""Per-agent directory layout and dynamic adapter loading for the general improvement loop."""
from __future__ import annotations

from dataclasses import dataclass
import importlib
import inspect
from pathlib import Path
from typing import Any

from loop import contract, settings


@dataclass(frozen=True)
class AgentPaths:
    """Resolved per-agent root directories for runs, caches, builds, and confirmations."""

    agent: str
    root: Path
    runs_dir: Path
    cache_dir: Path
    worktrees_dir: Path
    logs_dir: Path
    evidence_dir: Path
    builds_dir: Path
    artifacts_dir: Path
    jobs_dir: Path
    confirmations_dir: Path

    def run_dir(self, run: str) -> Path:
        return self.runs_dir / run


def clone_dir(root: Path, loaded: contract.AgentSettings | settings.Settings) -> Path:
    """Return the isolated git clone directory for ``loaded``'s harness."""
    agent = loaded.agent if isinstance(loaded, settings.Settings) else loaded
    paths = agent_paths(root, agent.name)
    harness = agent.harness
    if harness.layout == 'external_repo':
        repo_name = harness.location.rstrip('/').split('/')[-1].removesuffix('.git') or agent.name
        return paths.cache_dir / (repo_name if agent.name == 'review' else repo_name)
    return paths.cache_dir / (agent.name if agent.name == 'review' else 'repo')


def agent_paths(root: Path, agent: str) -> AgentPaths:
    """Return isolated directories for ``agent`` under ``root`` (preserving review's legacy layout)."""
    resolved = Path(root)
    if agent == 'review':
        cache = resolved / '.cache/loop'
        return AgentPaths(
            agent=agent,
            root=resolved,
            runs_dir=resolved / 'loop-runs',
            cache_dir=cache,
            worktrees_dir=cache / 'worktrees',
            logs_dir=cache / 'logs',
            evidence_dir=cache / 'evidence',
            builds_dir=resolved / '.cache/daydream-candidates',
            artifacts_dir=resolved / 'artifacts/loop',
            jobs_dir=resolved / 'jobs',
            confirmations_dir=resolved / 'confirmations',
        )
    cache = resolved / '.cache/loop' / agent
    return AgentPaths(
        agent=agent,
        root=resolved,
        runs_dir=resolved / 'loop-runs' / agent,
        cache_dir=cache,
        worktrees_dir=cache / 'worktrees',
        logs_dir=cache / 'logs',
        evidence_dir=cache / 'evidence',
        builds_dir=cache / 'builds',
        artifacts_dir=resolved / 'artifacts/loop' / agent,
        jobs_dir=resolved / 'jobs' / agent,
        confirmations_dir=resolved / 'confirmations' / agent,
    )


def _instantiate_adapter(target: Any, agent_settings: contract.AgentSettings) -> Any:
    if isinstance(target, contract.AgentAdapter) and not isinstance(target, type):
        return target
    if isinstance(target, type):
        sig = inspect.signature(target)
        params = [
            p for p in sig.parameters.values()
            if p.default is inspect.Parameter.empty and p.kind not in (
                inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD
            )
        ]
        return target(agent_settings) if params else target()
    if callable(target):
        sig = inspect.signature(target)
        params = [
            p for p in sig.parameters.values()
            if p.default is inspect.Parameter.empty and p.kind not in (
                inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD
            )
        ]
        return target(agent_settings) if params else target()
    return target


def resolve_adapter(
    loaded: contract.AgentSettings | settings.Settings,
    adapter_spec: str | None = None,
) -> contract.AgentAdapter:
    """Dynamically load and validate the ``AgentAdapter`` for ``loaded``."""
    agent_settings = loaded.agent if isinstance(loaded, settings.Settings) else loaded
    if adapter_spec:
        module_name, sep, attr_name = adapter_spec.partition(':')
        module = importlib.import_module(module_name)
        target = getattr(module, attr_name) if sep else None
        if target is None:
            for candidate_name in ('get_adapter', 'ADAPTER', 'Adapter'):
                if hasattr(module, candidate_name):
                    target = getattr(module, candidate_name)
                    break
        if target is None:
            target = module
        adapter = _instantiate_adapter(target, agent_settings)
    else:
        slug = agent_settings.name.replace('-', '_')
        if not slug.isidentifier():
            raise ValueError(f'Invalid agent name for adapter resolution: {agent_settings.name!r}')
        module_name = f'adapters.{slug}'
        try:
            module = importlib.import_module(module_name)
        except ModuleNotFoundError as error:
            if error.name in ('adapters', module_name):
                raise LookupError(
                    f'No adapter module {module_name!r} for agent {agent_settings.name!r}'
                ) from None
            raise
        target = None
        for candidate_name in ('get_adapter', 'ADAPTER'):
            if hasattr(module, candidate_name):
                target = getattr(module, candidate_name)
                break
        if target is None:
            for attr in vars(module).values():
                if isinstance(attr, type) and issubclass(attr, contract.AgentAdapter) and attr is not contract.AgentAdapter:
                    target = attr
                    break
        if target is None:
            target = module
        adapter = _instantiate_adapter(target, agent_settings)
    if not isinstance(adapter, contract.AgentAdapter):
        raise TypeError(
            f'Resolved adapter {adapter!r} for agent {agent_settings.name!r} does not implement AgentAdapter'
        )
    return adapter


def adapter_spec_for(adapter: contract.AgentAdapter, agent_name: str) -> str | None:
    """Return a ``module:qualname`` spec for ``adapter`` when it lives outside ``adapters.<agent>``."""
    cls = type(adapter)
    mod_name = cls.__module__
    slug = agent_name.replace('-', '_')
    if mod_name in (f'adapters.{slug}', f'adapters.{slug}.adapter') or '<locals>' in cls.__qualname__:
        return None
    try:
        mod = importlib.import_module(mod_name)
        if getattr(mod, cls.__name__, None) is cls:
            sig = inspect.signature(cls)
            required = [
                p for p in sig.parameters.values()
                if p.default is inspect.Parameter.empty and p.kind not in (
                    inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD
                )
            ]
            if not required:
                return f'{mod_name}:{cls.__name__}'
    except Exception:
        return None
    return None
