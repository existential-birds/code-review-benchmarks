"""Daydream/Pi backend-specific model slot validation for the review adapter (#81, #768).

Each slot is a table in ``adapters/review/agent.toml`` under ``[slots.<role>.config]``:

- ``reviewer``: ``harness``, ``backend``, ``provider``, ``model``, ``effort``, ``system1``.
  Daydream is the only harness; its ``codex`` backend uses the Codex ChatGPT login, its
  ``pi`` backend a provider's API key from the environment. ``system1`` turns on Daydream's
  System 1 (Jev, through OpenRouter's Decisions API with the Pi reviewer's OpenRouter key):
  ``off``, the default; ``base``, what ``DAYDREAM_SYSTEM1_ENABLED`` alone turns on; or
  ``all``, that and every on/off opt-in of a committed review.
- ``judge``: ``harness``, ``provider``, ``model``, ``effort``. Pi on the ``openai``
  provider's ChatGPT subscription login is the only judge whose login the suite can hand
  over, so the model and effort are what can change.
- ``proposer``: ``cli``, ``model``, ``effort``, one of ``loop.proposers``'s adapters.
"""
from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType

DEFAULT = 'default'
# The levels Daydream forwards to Codex's model_reasoning_effort and Pi's --thinking.
EFFORTS = ('off', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max')
# What the judge's openai-responses API takes as reasoningEffort (Pi SDK 1.6.0); it has no 'off'.
JUDGE_EFFORTS = ('minimal', 'low', 'medium', 'high', 'xhigh', 'max')
REVIEWER_FIELDS = ('harness', 'backend', 'provider', 'model', 'effort', 'system1')
SYSTEM1 = ('off', 'base', 'all')
JUDGE_FIELDS = ('harness', 'provider', 'model', 'effort')
PROPOSER_FIELDS = ('cli', 'model', 'effort')
# What each Daydream backend needs to reach its model from a task container: the hosts its
# agent phase may reach, and the environment variable holding its provider's key. Codex
# reaches its subscription endpoints with the mounted login instead of a key.
REVIEWER_BACKENDS = MappingProxyType({
    'codex': MappingProxyType({'openai': dict(hosts=('chatgpt.com', 'auth.openai.com'), key=None)}),
    # Daydream's Pi backend maps these providers to Pi's native key variables
    # (daydream/backends/pi.py, _PI_PROVIDER_API_KEY_ENV); only OpenRouter's host is known here.
    'pi': MappingProxyType({'openrouter': dict(hosts=('openrouter.ai',), key='OPENROUTER_API_KEY')}),
})
# Every key a reviewer backend may be given; the agent admits no other variable.
REVIEWER_KEYS = tuple(sorted({entry['key'] for providers in REVIEWER_BACKENDS.values()
                              for entry in providers.values() if entry['key']}))
# The reviewer every run made before slots existed: Daydream's defaults on Codex.
LEGACY_REVIEWER = MappingProxyType(dict(harness='daydream', backend='codex', provider='openai',
                                        model=DEFAULT, effort=DEFAULT, system1='off'))


def _table(value: object, fields: tuple[str, ...], name: str) -> dict[str, str]:
    if not isinstance(value, dict):
        raise ValueError(f'[{name}] must be a table')
    if missing := sorted(set(fields) - set(value)):
        raise ValueError(f'[{name}] lacks {missing}')
    if unknown := sorted(set(value) - set(fields)):
        raise ValueError(f'[{name}] has unknown fields {unknown}')
    if bad := sorted(key for key in fields if not isinstance(value[key], str) or not value[key].strip()
                     or value[key] != value[key].strip()):
        raise ValueError(f'[{name}] fields must be nonblank text: {bad}')
    if value['effort'] != DEFAULT and value['effort'] not in EFFORTS:
        raise ValueError(f'[{name}] effort must be {DEFAULT!r} or one of {list(EFFORTS)}')
    return {key: value[key] for key in fields}


def reviewer(value: object) -> dict[str, str]:
    """A checked ``[reviewer]`` table; one without ``system1``, from before it existed, has it off."""
    slot = _table(dict(system1='off') | value if isinstance(value, dict) else value, REVIEWER_FIELDS, 'reviewer')
    if slot['harness'] != 'daydream':
        raise ValueError("[reviewer] harness must be 'daydream', the system the loop improves")
    providers = REVIEWER_BACKENDS.get(slot['backend'])
    if providers is None:
        raise ValueError(f"[reviewer] backend must be one of {sorted(REVIEWER_BACKENDS)}")
    if slot['provider'] not in providers:
        raise ValueError(f"[reviewer] the {slot['backend']} backend takes provider {sorted(providers)}")
    if slot['backend'] == 'pi' and slot['model'] == DEFAULT:
        # Without a model, Daydream's Pi backend falls back to its own DEFAULT_PI_MODEL.
        raise ValueError('[reviewer] the pi backend needs an explicit model')
    if slot['system1'] not in SYSTEM1:
        raise ValueError(f'[reviewer] system1 must be one of {list(SYSTEM1)}')
    if slot['system1'] != 'off' and (slot['backend'], slot['provider']) != ('pi', 'openrouter'):
        raise ValueError("[reviewer] system1 calls OpenRouter with the reviewer's OpenRouter key: it needs "
                         "backend 'pi' and provider 'openrouter'")
    return slot


def judge(value: object) -> dict[str, str]:
    """A checked ``[judge]`` table."""
    slot = _table(value, JUDGE_FIELDS, 'judge')
    if slot['harness'] != 'pi' or slot['provider'] != 'openai':
        raise ValueError("[judge] must be harness 'pi' and provider 'openai': the judge's login is Pi's "
                         'ChatGPT subscription login, and no other is handed to the verifier')
    if slot['model'] == DEFAULT:
        raise ValueError('[judge] needs an explicit model')
    if slot['effort'] != DEFAULT and slot['effort'] not in JUDGE_EFFORTS:
        raise ValueError(f"[judge] effort must be {DEFAULT!r} or one of {list(JUDGE_EFFORTS)}")
    return slot


def proposer(value: object) -> dict[str, str]:
    """A checked ``[proposer]`` table; ``loop.proposers`` checks the CLI and its own rules."""
    return _table(value, PROPOSER_FIELDS, 'proposer')


def reviewer_access(slot: Mapping[str, str]) -> dict[str, object]:
    """The hosts the reviewer's agent phase reaches, and the variable holding its key, if any."""
    return REVIEWER_BACKENDS[slot['backend']][slot['provider']]


def judge_name(slot: Mapping[str, str]) -> str:
    """The judge as catalogs and summaries record it: ``provider/model``, with ``@effort`` if one is set."""
    name = f"{slot['provider']}/{slot['model']}"
    return name if slot['effort'] == DEFAULT else f"{name}@{slot['effort']}"


def recorded_reviewer(identity: Mapping[str, object]) -> dict[str, str]:
    """The reviewer slot a catalog or summary identity records; one made before slots ran Codex."""
    return reviewer(dict(identity.get('reviewer') or LEGACY_REVIEWER))  # type: ignore[arg-type]


def recorded_slots(given: Mapping[str, object]) -> dict[str, dict[str, str]]:
    """The reviewer and judge slots a ledger's run-start records, as the configured ones compare."""
    return dict(reviewer=reviewer(given['reviewer']), judge=dict(given['judge']))  # type: ignore[arg-type]


def check_measured(identity: Mapping[str, object], loaded_reviewer: Mapping[str, str],
                   loaded_judge: Mapping[str, str], what: str) -> None:
    """Refuse scores or noise figures made under another reviewer or judge slot than the configured ones."""
    made = recorded_reviewer(identity)
    if made != dict(loaded_reviewer):
        raise ValueError(f'{what} was made under the reviewer slot {made}, not the configured {dict(loaded_reviewer)}; '
                         'measure it again under this reviewer')
    if identity.get('judge') != judge_name(loaded_judge):
        raise ValueError(f"{what} was judged by {identity.get('judge')!r}, not the configured "
                         f'{judge_name(loaded_judge)!r}; measure it again under this judge')
