"""Generic model slot validation and comparability checks for the general loop (#81, #768).

Each agent's settings file declares named model slots under ``[slots.<role>]`` with
``comparable = true | false`` and a string-valued ``config`` table. Comparable slots
(for example, an agent/reviewer slot and an optional judge slot) govern whether scores,
baselines, and noise figures may be compared; non-comparable slots (such as ``proposer``)
may change freely, even on resume.

Agent-specific backend, provider, and harness rules live in each agent's adapter (for
example, ``adapters/review/slots.py``), not here.
"""
from __future__ import annotations

from collections.abc import Mapping
import json

DEFAULT = 'default'
# Standard reasoning effort levels shared by CLI proposer adapters and slot configs.
EFFORTS = ('off', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max')
PROPOSER_FIELDS = ('cli', 'model', 'effort')


def slot_table(value: object, role: str) -> dict[str, str]:
    """Validate a generic slot configuration table as a non-empty mapping of non-blank strings."""
    if not isinstance(value, dict) or not value:
        raise ValueError(f'[{role}] must be a nonempty table')
    bad = sorted(
        key for key, item in value.items()
        if not isinstance(key, str) or not key.strip() or key != key.strip()
        or not isinstance(item, str) or not item.strip() or item != item.strip()
    )
    if bad:
        raise ValueError(f'[{role}] fields must be nonblank text: {bad}')
    return {key: str(item) for key, item in value.items()}


def proposer(value: object) -> dict[str, str]:
    """A checked ``[proposer]`` slot table; ``loop.proposers`` checks the CLI and its own rules."""
    if not isinstance(value, dict):
        raise ValueError('[proposer] must be a table')
    if missing := sorted(set(PROPOSER_FIELDS) - set(value)):
        raise ValueError(f'[proposer] lacks {missing}')
    if unknown := sorted(set(value) - set(PROPOSER_FIELDS)):
        raise ValueError(f'[proposer] has unknown fields {unknown}')
    slot = slot_table(value, 'proposer')
    if slot['effort'] != DEFAULT and slot['effort'] not in EFFORTS:
        raise ValueError(f'[proposer] effort must be {DEFAULT!r} or one of {list(EFFORTS)}')
    return slot


def judge_name(slot: Mapping[str, str]) -> str:
    """Format a judge slot as ``provider/model`` (with ``@effort`` if set), or canonical JSON."""
    if 'provider' in slot and 'model' in slot:
        name = f"{slot['provider']}/{slot['model']}"
        effort = slot.get('effort', DEFAULT)
        return name if effort == DEFAULT else f'{name}@{effort}'
    return json.dumps(dict(slot), sort_keys=True)


def recorded_slot(identity: Mapping[str, object], role: str) -> dict[str, str] | None:
    """Return a copy of the slot mapping recorded under ``role`` in ``identity``, or None."""
    value = identity.get(role)
    if value is None:
        return None
    if not isinstance(value, Mapping):
        raise ValueError(f'Recorded {role} slot must be a table: {value!r}')
    return {str(key): str(item) for key, item in value.items()}


def recorded_slots(given: Mapping[str, object]) -> dict[str, dict[str, str]]:
    """Validate and copy a mapping of comparable slot role -> config table."""
    if not isinstance(given, Mapping) or not given:
        raise ValueError(f'Recorded slots must be a nonempty table: {given!r}')
    return {str(role): slot_table(value, str(role)) for role, value in given.items()}


def check_comparable(
    recorded: Mapping[str, object],
    configured: Mapping[str, Mapping[str, str]],
    what: str,
    *,
    judge_role: str | None = 'judge',
) -> None:
    """Refuse scores or noise figures made under different comparable slots than configured."""
    for role, expected in configured.items():
        actual = recorded.get(role)
        expected_dict = dict(expected)
        if actual is None:
            raise ValueError(
                f'{what} was made under the {role} slot {actual!r}, not the configured {expected_dict}; '
                f'measure it again under this {role}'
            )
        if role == judge_role and isinstance(actual, str):
            expected_name = judge_name(expected_dict)
            if actual != expected_name:
                raise ValueError(
                    f'{what} was judged by {actual!r}, not the configured {expected_name!r}; '
                    f'measure it again under this {role}'
                )
            continue
        if not isinstance(actual, Mapping):
            raise ValueError(
                f'{what} has invalid {role} slot {actual!r}, expected {expected_dict}'
            )
        actual_dict = {str(key): str(item) for key, item in actual.items()}
        if actual_dict != expected_dict:
            raise ValueError(
                f'{what} was made under the {role} slot {actual_dict}, not the configured {expected_dict}; '
                f'measure it again under this {role}'
            )
