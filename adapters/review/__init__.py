"""Code-review adapter package and default settings helpers."""
from __future__ import annotations

from pathlib import Path
import tomllib

from adapters.review import slots

AGENT_TOML = Path(__file__).with_name('agent.toml')


def default_slots(path: Path = AGENT_TOML) -> tuple[dict[str, str], dict[str, str]]:
    """Return the configured ``(reviewer, judge)`` slot dicts from ``adapters/review/agent.toml``."""
    data = tomllib.loads(Path(path).read_text(encoding='utf-8'))
    raw_slots = data['slots']
    return (
        slots.reviewer(raw_slots['reviewer']['config']),
        slots.judge(raw_slots['judge']['config']),
    )
