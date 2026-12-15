"""Code-review adapter package and default settings helpers."""
from __future__ import annotations

from pathlib import Path
import tomllib
from typing import Any

from adapters.review import slots

AGENT_TOML = Path(__file__).with_name('agent.toml')

__all__ = ['AGENT_TOML', 'ReviewAdapter', 'default_slots', 'get_adapter']


def default_slots(path: Path = AGENT_TOML) -> tuple[dict[str, str], dict[str, str]]:
    """Return the configured ``(reviewer, judge)`` slot dicts from ``adapters/review/agent.toml``."""
    data = tomllib.loads(Path(path).read_text(encoding='utf-8'))
    raw_slots = data['slots']
    return (
        slots.reviewer(raw_slots['reviewer']['config']),
        slots.judge(raw_slots['judge']['config']),
    )


def get_adapter(agent_settings: Any = None) -> Any:
    """Return a configured ``ReviewAdapter`` instance."""
    from adapters.review.adapter import get_adapter as _get_adapter

    return _get_adapter(agent_settings)


def __getattr__(name: str) -> Any:
    if name == 'ReviewAdapter':
        from adapters.review.adapter import ReviewAdapter

        return ReviewAdapter
    raise AttributeError(f'module {__name__!r} has no attribute {name!r}')
