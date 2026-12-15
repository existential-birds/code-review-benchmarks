"""Load and validate typed agent settings once per run from TOML (#768, #779).

Each agent supplies a TOML settings file passed via ``--agent <path>`` (defaulting to
``adapters/review/agent.toml``). Every field is validated against the contract schema in
``loop.contract`` at load time: any missing or mistyped required key fails loudly and
names the key.

Acceptance values (``sigma``, ``rounds``, ``accept_threshold``, and ``noise_derived``
guard margins) are read directly from the agent's ``noise_record_path``
(``loop.noise-record.v1``), never duplicated in settings TOML.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import replace
import math
from pathlib import Path
import re
import tomllib
from typing import Any

from loop import contract, slots

ROOT = Path(__file__).resolve().parents[1]
FILE = ROOT / 'adapters/review/agent.toml'
NOISE_ISSUE = 'https://github.com/existential-birds/code-review-benchmarks/issues/82'

AGENT_NAME_RE = re.compile(r'^[a-z0-9][a-z0-9_-]*$')
DIRECTIONS: tuple[contract.Direction, ...] = ('maximize', 'minimize')
MARGIN_KINDS: tuple[contract.MarginKind, ...] = ('noise_derived', 'ratio', 'absolute')
HARNESS_LAYOUTS: tuple[contract.HarnessLayout, ...] = ('external_repo', 'in_repo_dir')

# Held-out / confirmation rule keys that may never be changed via --set.
HOLDOUT_KEYS = frozenset({'holdout_rounds', 'holdout_rule', 'holdout_max_uses'})

DERIVED: dict[str, type] = {
    'sigma': float,
    'rounds': int,
    'precision_margin': float,
    'wrong_findings_margin': float,
    'incomplete_margin': float,
}

# Flat effective settings keys exposed for run-start ledger recording and resume parity
# until #771 / #775 migrate run-start payloads to Ledger v2.
SETTINGS: dict[str, type] = {
    'name': str,
    'primary_metric': str,
    'climb_set_size': int,
    'check_set_size': int,
    'target_gain': float,
    'accept_z': float,
    'rounds_max': int,
    'futility_stop': bool,
    'max_cost_ratio': float,
    'max_seconds_ratio': float,
    'max_findings_ratio': float,
    'max_diff_files': int,
    'max_diff_lines': int,
    'gate_timeout_seconds': int,
    'concurrency': int,
    'trial_retries': int,
    'trial_max_wall_seconds': float,
    'iteration_max_wall_hours': float,
    'iteration_max_cost_usd_equiv': float,
    'run_max_iterations': int,
    'run_max_cost_usd_equiv': float,
    'run_max_wall_hours': float,
    'plateau_iterations': int,
    'max_unmerged_winners': int,
    'auto_open_pr': bool,
    'holdout_rounds': int,
    'holdout_rule': str,
    'holdout_max_uses': int,
    'canary_cases': int,
    'canary_every': int,
    'baseline_max_age_days': float,
    'keep_rejected_jobs': int,
    'min_matched_fraction': float,
    'max_proposal_attempts': int,
    'invalid_streak_stop': int,
    'limit_backoff_minutes': float,
    'gate_deselect_macos': list,
}

BUDGET_KEYS = frozenset({
    'rounds_max',
    'iteration_max_cost_usd_equiv',
    'iteration_max_wall_hours',
    'run_max_iterations',
    'run_max_cost_usd_equiv',
    'run_max_wall_hours',
    'plateau_iterations',
    'invalid_streak_stop',
    'limit_backoff_minutes',
    'max_unmerged_winners',
    'concurrency',
    'trial_retries',
    'trial_max_wall_seconds',
})

SPLIT_KEYS = frozenset({
    'climb_cases',
    'check_cases',
    'corpus_version',
    'min_matched_fraction',
    'holdout_rounds',
    'holdout_max_uses',
    'baseline_max_age_days',
    'keep_rejected_jobs',
    'futility_stop',
    'accept_z',
    'canary_cases',
    'canary_every',
})

HARNESS_KEYS = frozenset({
    'layout',
    'location',
    'baseline_commit',
    'editable_paths',
    'protected_paths',
    'max_diff_files',
    'max_diff_lines',
    'gate_timeout_seconds',
    'smoke_case',
})

STRENGTH_KEYS = frozenset({
    'min_agreement',
    'max_false_admit_rate',
    'strength_every',
})

GUARD_RATIO_TO_GUARD = {
    'max_cost_ratio': 'cost_per_case',
    'max_seconds_ratio': 'seconds_per_case',
    'max_findings_ratio': 'findings_per_case',
}


def reject_holdout_overrides(overrides: Mapping[str, object]) -> None:
    """Refuse any override targeting held-out or confirmation rules."""
    for key in overrides:
        leaf = key.split('.')[-1]
        if leaf in HOLDOUT_KEYS or leaf.startswith('holdout_'):
            raise ValueError(f'Refusing to override held-out rule setting: {key}')


def _is_bool(value: object) -> bool:
    return isinstance(value, bool)


def _require_str(value: object, key: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f'Setting {key!r} must be a non-empty string')
    return value


def _require_bool(value: object, key: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f'Setting {key!r} has wrong type: expected bool')
    return value


def _require_int(value: object, key: str, *, minimum: int | None = None) -> int:
    if _is_bool(value) or not isinstance(value, int):
        raise ValueError(f'Setting {key!r} has wrong type: expected int')
    if minimum is not None and value < minimum:
        raise ValueError(f'Setting {key!r} must be >= {minimum}, got {value}')
    return value


def _require_float(
    value: object,
    key: str,
    *,
    minimum: float | None = None,
    exclusive_minimum: float | None = None,
    maximum: float | None = None,
) -> float:
    if _is_bool(value) or not isinstance(value, (int, float)):
        raise ValueError(f'Setting {key!r} has wrong type: expected number')
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f'Setting {key!r} must be finite, got {value!r}')
    if minimum is not None and number < minimum:
        raise ValueError(f'Setting {key!r} must be >= {minimum}, got {value}')
    if exclusive_minimum is not None and number <= exclusive_minimum:
        raise ValueError(f'Setting {key!r} must be > {exclusive_minimum}, got {value}')
    if maximum is not None and number > maximum:
        raise ValueError(f'Setting {key!r} must be <= {maximum}, got {value}')
    return number


def _require_str_list(value: object, key: str, *, nonempty: bool = False) -> tuple[str, ...]:
    if not isinstance(value, list) or any(not isinstance(item, str) or not item.strip() for item in value):
        raise ValueError(f'Setting {key!r} has wrong type: expected list of non-empty strings')
    if nonempty and not value:
        raise ValueError(f'Setting {key!r} must be non-empty')
    return tuple(value)


def _require_table(data: Mapping[str, object], key: str) -> dict[str, object]:
    if key not in data:
        raise ValueError(f'Missing required setting: {key!r}')
    value = data[key]
    if not isinstance(value, dict):
        raise ValueError(f'Setting {key!r} must be a table')
    return dict(value)


def _require_key(table: Mapping[str, object], key: str, prefix: str = '') -> object:
    full = f'{prefix}.{key}' if prefix else key
    if key not in table:
        raise ValueError(f'Missing required setting: {full!r}')
    return table[key]


def _check_unknown(table: Mapping[str, object], allowed: set[str] | frozenset[str], source: str) -> None:
    if unknown := sorted(set(table) - set(allowed)):
        raise ValueError(f'Unknown loop settings in {source}: {unknown}')


def _parse_primary_metric(raw: object) -> contract.MetricSpec:
    if not isinstance(raw, dict):
        raise ValueError("Setting 'primary_metric' must be a table")
    _check_unknown(raw, {'name', 'direction', 'target_gain', 'judged'}, 'primary_metric')
    name = _require_str(_require_key(raw, 'name', 'primary_metric'), 'primary_metric.name')
    direction = _require_str(_require_key(raw, 'direction', 'primary_metric'), 'primary_metric.direction')
    if direction not in DIRECTIONS:
        raise ValueError(
            f"Setting 'primary_metric.direction' must be one of {list(DIRECTIONS)}, got {direction!r}"
        )
    target_gain = _require_float(
        _require_key(raw, 'target_gain', 'primary_metric'),
        'primary_metric.target_gain',
        exclusive_minimum=0.0,
    )
    judged = _require_bool(raw.get('judged', False), 'primary_metric.judged')
    return contract.MetricSpec(
        name=name,
        direction=direction,  # type: ignore[arg-type]
        target_gain=target_gain,
        judged=judged,
    )


def _parse_guards(raw: object) -> tuple[contract.GuardSpec, ...]:
    if not isinstance(raw, list) or not raw:
        raise ValueError("Setting 'guards' must be a non-empty list of tables")
    parsed: list[contract.GuardSpec] = []
    seen_names: set[str] = set()
    for index, entry in enumerate(raw):
        prefix = f'guards[{index}]'
        if not isinstance(entry, dict):
            raise ValueError(f'Setting {prefix!r} must be a table')
        _check_unknown(entry, {'name', 'metric', 'direction', 'margin_kind', 'margin_value', 'noise_key', 'judged'}, prefix)
        name = _require_str(_require_key(entry, 'name', prefix), f'{prefix}.name')
        if name in seen_names:
            raise ValueError(f'Duplicate guard name in {prefix}.name: {name!r}')
        seen_names.add(name)
        metric = _require_str(_require_key(entry, 'metric', prefix), f'{prefix}.metric')
        direction = _require_str(_require_key(entry, 'direction', prefix), f'{prefix}.direction')
        if direction not in DIRECTIONS:
            raise ValueError(f'Setting {prefix + ".direction"!r} must be one of {list(DIRECTIONS)}, got {direction!r}')
        margin_kind = _require_str(_require_key(entry, 'margin_kind', prefix), f'{prefix}.margin_kind')
        if margin_kind not in MARGIN_KINDS:
            raise ValueError(
                f'Setting {prefix + ".margin_kind"!r} must be one of {list(MARGIN_KINDS)}, got {margin_kind!r}'
            )
        margin_value: float | None = None
        if 'margin_value' in entry and entry['margin_value'] is not None:
            margin_value = _require_float(
                entry['margin_value'],
                f'{prefix}.margin_value',
                exclusive_minimum=0.0 if margin_kind == 'ratio' else None,
            )
        elif margin_kind in ('ratio', 'absolute'):
            raise ValueError(
                f'Missing required setting: {prefix + ".margin_value"!r} (required for margin_kind={margin_kind!r})'
            )
        noise_key: str | None = None
        if 'noise_key' in entry and entry['noise_key'] is not None:
            noise_key = _require_str(entry['noise_key'], f'{prefix}.noise_key')
        judged = _require_bool(entry.get('judged', False), f'{prefix}.judged')
        parsed.append(
            contract.GuardSpec(
                name=name,
                metric=metric,
                direction=direction,  # type: ignore[arg-type]
                margin_kind=margin_kind,  # type: ignore[arg-type]
                margin_value=margin_value,
                noise_key=noise_key,
                judged=judged,
            )
        )
    return tuple(parsed)


def _validate_slot_config(role: str, config: object) -> dict[str, str]:
    validated = slots.slot_table(config, role)
    if role == 'proposer':
        return slots.proposer(validated)
    return validated


def _parse_slots(raw: object) -> tuple[contract.SlotSpec, ...]:
    parsed: list[contract.SlotSpec] = []
    if isinstance(raw, dict):
        if not raw:
            raise ValueError("Setting 'slots' must declare at least one slot")
        for role, entry in raw.items():
            prefix = f'slots.{role}'
            if not isinstance(role, str) or not role.strip():
                raise ValueError("Setting 'slots' keys must be non-empty role names")
            if not isinstance(entry, dict):
                raise ValueError(f'Setting {prefix!r} must be a table')
            _check_unknown(entry, {'comparable', 'config'}, prefix)
            comparable = _require_bool(_require_key(entry, 'comparable', prefix), f'{prefix}.comparable')
            config = _validate_slot_config(role, _require_key(entry, 'config', prefix))
            parsed.append(contract.SlotSpec(role=role, comparable=comparable, config=config))
    elif isinstance(raw, list):
        if not raw:
            raise ValueError("Setting 'slots' must be a non-empty list of tables")
        seen_roles: set[str] = set()
        for index, entry in enumerate(raw):
            prefix = f'slots[{index}]'
            if not isinstance(entry, dict):
                raise ValueError(f'Setting {prefix!r} must be a table')
            _check_unknown(entry, {'role', 'comparable', 'config'}, prefix)
            role = _require_str(_require_key(entry, 'role', prefix), f'{prefix}.role')
            if role in seen_roles:
                raise ValueError(f'Duplicate slot role in {prefix}.role: {role!r}')
            seen_roles.add(role)
            comparable = _require_bool(_require_key(entry, 'comparable', prefix), f'{prefix}.comparable')
            config = _validate_slot_config(role, _require_key(entry, 'config', prefix))
            parsed.append(contract.SlotSpec(role=role, comparable=comparable, config=config))
    else:
        raise ValueError("Setting 'slots' must be a table of slots or a list of slot tables")
    return tuple(parsed)


def _parse_budgets(raw: object) -> contract.BudgetsSpec:
    if not isinstance(raw, dict):
        raise ValueError("Setting 'budgets' must be a table")
    _check_unknown(raw, BUDGET_KEYS, 'budgets')
    trial_wall: float | None = None
    if 'trial_max_wall_seconds' in raw and raw['trial_max_wall_seconds'] is not None:
        trial_wall = _require_float(
            raw['trial_max_wall_seconds'],
            'budgets.trial_max_wall_seconds',
            exclusive_minimum=0.0,
        )
    return contract.BudgetsSpec(
        rounds_max=_require_int(_require_key(raw, 'rounds_max', 'budgets'), 'budgets.rounds_max', minimum=1),
        iteration_max_cost_usd_equiv=_require_float(
            _require_key(raw, 'iteration_max_cost_usd_equiv', 'budgets'),
            'budgets.iteration_max_cost_usd_equiv',
            minimum=0.0,
        ),
        iteration_max_wall_hours=_require_float(
            _require_key(raw, 'iteration_max_wall_hours', 'budgets'),
            'budgets.iteration_max_wall_hours',
            minimum=0.0,
        ),
        run_max_iterations=_require_int(
            _require_key(raw, 'run_max_iterations', 'budgets'),
            'budgets.run_max_iterations',
            minimum=0,
        ),
        run_max_cost_usd_equiv=_require_float(
            _require_key(raw, 'run_max_cost_usd_equiv', 'budgets'),
            'budgets.run_max_cost_usd_equiv',
            minimum=0.0,
        ),
        run_max_wall_hours=_require_float(
            _require_key(raw, 'run_max_wall_hours', 'budgets'),
            'budgets.run_max_wall_hours',
            minimum=0.0,
        ),
        plateau_iterations=_require_int(
            _require_key(raw, 'plateau_iterations', 'budgets'),
            'budgets.plateau_iterations',
            minimum=1,
        ),
        invalid_streak_stop=_require_int(
            _require_key(raw, 'invalid_streak_stop', 'budgets'),
            'budgets.invalid_streak_stop',
            minimum=1,
        ),
        limit_backoff_minutes=_require_float(
            _require_key(raw, 'limit_backoff_minutes', 'budgets'),
            'budgets.limit_backoff_minutes',
            minimum=0.0,
        ),
        max_unmerged_winners=_require_int(
            _require_key(raw, 'max_unmerged_winners', 'budgets'),
            'budgets.max_unmerged_winners',
            minimum=1,
        ),
        concurrency=_require_int(_require_key(raw, 'concurrency', 'budgets'), 'budgets.concurrency', minimum=1),
        trial_retries=_require_int(_require_key(raw, 'trial_retries', 'budgets'), 'budgets.trial_retries', minimum=0),
        trial_max_wall_seconds=trial_wall,
    )


def _parse_splits(raw: object) -> contract.SplitsSpec:
    if not isinstance(raw, dict):
        raise ValueError("Setting 'splits' must be a table")
    _check_unknown(raw, SPLIT_KEYS | {'strength_every'}, 'splits')
    if 'strength_every' in raw and raw['strength_every'] is not None:
        _require_int(raw['strength_every'], 'splits.strength_every', minimum=0)
    return contract.SplitsSpec(
        climb_cases=_require_str_list(
            _require_key(raw, 'climb_cases', 'splits'), 'splits.climb_cases', nonempty=True
        ),
        check_cases=_require_str_list(_require_key(raw, 'check_cases', 'splits'), 'splits.check_cases'),
        corpus_version=_require_str(_require_key(raw, 'corpus_version', 'splits'), 'splits.corpus_version'),
        min_matched_fraction=_require_float(
            _require_key(raw, 'min_matched_fraction', 'splits'),
            'splits.min_matched_fraction',
            exclusive_minimum=0.0,
            maximum=1.0,
        ),
        holdout_rounds=_require_int(
            _require_key(raw, 'holdout_rounds', 'splits'), 'splits.holdout_rounds', minimum=1
        ),
        holdout_max_uses=_require_int(
            _require_key(raw, 'holdout_max_uses', 'splits'), 'splits.holdout_max_uses', minimum=1
        ),
        baseline_max_age_days=_require_float(
            _require_key(raw, 'baseline_max_age_days', 'splits'),
            'splits.baseline_max_age_days',
            minimum=0.0,
        ),
        keep_rejected_jobs=_require_int(
            _require_key(raw, 'keep_rejected_jobs', 'splits'), 'splits.keep_rejected_jobs', minimum=0
        ),
        futility_stop=_require_bool(_require_key(raw, 'futility_stop', 'splits'), 'splits.futility_stop'),
        accept_z=_require_float(_require_key(raw, 'accept_z', 'splits'), 'splits.accept_z', exclusive_minimum=0.0),
        canary_cases=_require_int(raw.get('canary_cases', 0), 'splits.canary_cases', minimum=0),
        canary_every=_require_int(raw.get('canary_every', 0), 'splits.canary_every', minimum=0),
    )


def _parse_harness(raw: object) -> contract.HarnessSpec:
    if not isinstance(raw, dict):
        raise ValueError("Setting 'harness' must be a table")
    _check_unknown(raw, HARNESS_KEYS, 'harness')
    layout = _require_str(_require_key(raw, 'layout', 'harness'), 'harness.layout')
    if layout not in HARNESS_LAYOUTS:
        raise ValueError(f"Setting 'harness.layout' must be one of {list(HARNESS_LAYOUTS)}, got {layout!r}")
    smoke_case: str | None = None
    if 'smoke_case' in raw and raw['smoke_case'] is not None:
        smoke_case = _require_str(raw['smoke_case'], 'harness.smoke_case')
    return contract.HarnessSpec(
        layout=layout,  # type: ignore[arg-type]
        location=_require_str(_require_key(raw, 'location', 'harness'), 'harness.location'),
        baseline_commit=_require_str(_require_key(raw, 'baseline_commit', 'harness'), 'harness.baseline_commit'),
        editable_paths=_require_str_list(_require_key(raw, 'editable_paths', 'harness'), 'harness.editable_paths'),
        protected_paths=_require_str_list(_require_key(raw, 'protected_paths', 'harness'), 'harness.protected_paths'),
        max_diff_files=_require_int(_require_key(raw, 'max_diff_files', 'harness'), 'harness.max_diff_files', minimum=1),
        max_diff_lines=_require_int(_require_key(raw, 'max_diff_lines', 'harness'), 'harness.max_diff_lines', minimum=1),
        gate_timeout_seconds=_require_int(
            _require_key(raw, 'gate_timeout_seconds', 'harness'),
            'harness.gate_timeout_seconds',
            minimum=1,
        ),
        smoke_case=smoke_case,
    )


def _parse_strength(raw: object, *, fallback_every: int = 0) -> contract.StrengthSpec:
    if raw is None:
        return contract.StrengthSpec(strength_every=fallback_every)
    if not isinstance(raw, dict):
        raise ValueError("Setting 'strength' must be a table")
    _check_unknown(raw, STRENGTH_KEYS, 'strength')
    min_agreement: float | None = None
    if 'min_agreement' in raw and raw['min_agreement'] is not None:
        min_agreement = _require_float(raw['min_agreement'], 'strength.min_agreement', minimum=0.0, maximum=1.0)
    max_false_admit_rate: float | None = None
    if 'max_false_admit_rate' in raw and raw['max_false_admit_rate'] is not None:
        max_false_admit_rate = _require_float(
            raw['max_false_admit_rate'], 'strength.max_false_admit_rate', minimum=0.0, maximum=1.0
        )
    strength_every = fallback_every
    if 'strength_every' in raw and raw['strength_every'] is not None:
        strength_every = _require_int(raw['strength_every'], 'strength.strength_every', minimum=0)
    return contract.StrengthSpec(
        min_agreement=min_agreement,
        max_false_admit_rate=max_false_admit_rate,
        strength_every=strength_every,
    )


def _build_agent(data: Mapping[str, object]) -> contract.AgentSettings:
    name = _require_str(_require_key(data, 'name'), 'name')
    if not AGENT_NAME_RE.fullmatch(name):
        raise ValueError(f"Setting 'name' must match {AGENT_NAME_RE.pattern!r}, got {name!r}")
    primary_metric = _parse_primary_metric(_require_table(data, 'primary_metric'))
    guards = _parse_guards(_require_key(data, 'guards'))
    parsed_slots = _parse_slots(_require_key(data, 'slots'))
    budgets = _parse_budgets(_require_table(data, 'budgets'))
    raw_splits = _require_table(data, 'splits')
    splits = _parse_splits(raw_splits)
    split_strength_every = (
        int(raw_splits['strength_every'])
        if 'strength_every' in raw_splits and raw_splits['strength_every'] is not None
        else 0
    )
    stage_names = _require_str_list(_require_key(data, 'stage_names'), 'stage_names', nonempty=True)
    if len(set(stage_names)) != len(stage_names):
        raise ValueError("Setting 'stage_names' must not contain duplicates")
    harness = _parse_harness(_require_table(data, 'harness'))
    records_dataset = _require_str(_require_key(data, 'records_dataset'), 'records_dataset')
    noise_record_path = _require_str(_require_key(data, 'noise_record_path'), 'noise_record_path')
    judge_slot: str | None = None
    if 'judge_slot' in data and data['judge_slot'] is not None:
        judge_slot = _require_str(data['judge_slot'], 'judge_slot')
        slot_roles = {slot.role for slot in parsed_slots}
        if judge_slot not in slot_roles:
            raise ValueError(f"Setting 'judge_slot' names unknown slot {judge_slot!r}; declared slots: {sorted(slot_roles)}")
    has_judged_metric = primary_metric.judged or any(guard.judged for guard in guards)
    if has_judged_metric and judge_slot is None:
        judged_names = ([primary_metric.name] if primary_metric.judged else []) + [
            guard.name for guard in guards if guard.judged
        ]
        raise ValueError(
            f"Settings declare judged metric(s) {judged_names} without a 'judge_slot'"
        )
    auto_open_pr = _require_bool(data.get('auto_open_pr', True), 'auto_open_pr')
    max_proposal_attempts = _require_int(
        data.get('max_proposal_attempts', 3), 'max_proposal_attempts', minimum=1
    )
    strength = _parse_strength(data.get('strength'), fallback_every=split_strength_every)
    return contract.AgentSettings(
        name=name,
        primary_metric=primary_metric,
        guards=guards,
        slots=parsed_slots,
        budgets=budgets,
        splits=splits,
        stage_names=stage_names,
        harness=harness,
        records_dataset=records_dataset,
        noise_record_path=noise_record_path,
        judge_slot=judge_slot,
        auto_open_pr=auto_open_pr,
        max_proposal_attempts=max_proposal_attempts,
        strength=strength,
    )


class Settings:
    """Loaded agent settings plus noise-record resolution and transition extras."""

    def __init__(
        self,
        agent: contract.AgentSettings,
        *,
        path: Path = FILE,
        extra: dict[str, Any] | None = None,
        noise_overrides: dict[str, Any] | None = None,
        overridden: frozenset[str] = frozenset(),
    ) -> None:
        self.agent = agent
        self.path = Path(path)
        self._extra = dict(extra or {})
        self._noise_overrides = dict(noise_overrides or {})
        self._overridden = overridden
        self._slots_by_role = {slot.role: slot for slot in agent.slots}
        self._guards_by_name = {guard.name: guard for guard in agent.guards}
        self._noise_guard_keys = frozenset(
            key
            for guard in agent.guards
            if guard.margin_kind == 'noise_derived'
            for key in (guard.name, guard.noise_key)
            if key is not None
        )

    @property
    def name(self) -> str:
        return self.agent.name

    @property
    def primary_metric(self) -> contract.MetricSpec:
        return self.agent.primary_metric

    @property
    def guards(self) -> tuple[contract.GuardSpec, ...]:
        return self.agent.guards

    @property
    def slots(self) -> tuple[contract.SlotSpec, ...]:
        return self.agent.slots

    @property
    def budgets(self) -> contract.BudgetsSpec:
        return self.agent.budgets

    @property
    def splits(self) -> contract.SplitsSpec:
        return self.agent.splits

    @property
    def stage_names(self) -> tuple[str, ...]:
        return self.agent.stage_names

    @property
    def harness(self) -> contract.HarnessSpec:
        return self.agent.harness

    @property
    def records_dataset(self) -> str:
        return self.agent.records_dataset

    @property
    def noise_record_path(self) -> str:
        return self.agent.noise_record_path

    @property
    def judge_slot(self) -> str | None:
        return self.agent.judge_slot

    @property
    def auto_open_pr(self) -> bool:
        return self.agent.auto_open_pr

    @property
    def max_proposal_attempts(self) -> int:
        return self.agent.max_proposal_attempts

    @property
    def strength(self) -> contract.StrengthSpec:
        return self.agent.strength

    def comparable_slots(self) -> dict[str, dict[str, str]]:
        return self.agent.comparable_slots()

    def slot(self, role: str) -> dict[str, str]:
        if role not in self._slots_by_role:
            raise KeyError(f'Unknown slot role: {role!r}')
        return dict(self._slots_by_role[role].config)

    def guard(self, name: str) -> contract.GuardSpec:
        if name not in self._guards_by_name:
            raise KeyError(f'Unknown guard: {name!r}')
        return self._guards_by_name[name]

    def _noise_value(self, name: str) -> Any:
        if name in self._noise_overrides:
            return self._noise_overrides[name]
        from loop import noise

        path, record = noise.verify_record(self)
        if name == 'sigma':
            return float(record['sigma'])
        if name == 'rounds':
            return int(record['recommended_rounds'])
        margins = record.get('guard_margins') or {}
        if name in margins:
            return float(margins[name])
        matched = [
            float(margins[guard.name])
            for guard in self.agent.guards
            if guard.margin_kind == 'noise_derived' and guard.noise_key == name and guard.name in margins
        ]
        if matched:
            return max(matched)
        raise LookupError(f'Noise record {path} lacks value for {name!r}')

    def __getitem__(self, name: str) -> Any:
        if name == 'accept_threshold':
            return self.accept_threshold()
        if name in self._slots_by_role:
            return dict(self._slots_by_role[name].config)
        if name in DERIVED or name in self._noise_guard_keys or name in self._noise_overrides:
            return self._noise_value(name)
        if name == 'name':
            return self.agent.name
        if name == 'primary_metric':
            return self.agent.primary_metric.name
        if name == 'target_gain':
            return self.agent.primary_metric.target_gain
        if name == 'climb_set_size':
            return len(self.agent.splits.climb_cases)
        if name == 'check_set_size':
            return len(self.agent.splits.check_cases)
        if name in GUARD_RATIO_TO_GUARD:
            guard_name = GUARD_RATIO_TO_GUARD[name]
            if guard_name not in self._guards_by_name or self._guards_by_name[guard_name].margin_value is None:
                raise KeyError(f'Unknown loop setting: {name}')
            return self._guards_by_name[guard_name].margin_value
        if name in BUDGET_KEYS:
            return getattr(self.agent.budgets, name)
        if name in SPLIT_KEYS:
            return getattr(self.agent.splits, name)
        if name in HARNESS_KEYS:
            return getattr(self.agent.harness, name)
        if name in ('records_dataset', 'noise_record_path', 'judge_slot', 'auto_open_pr',
                    'max_proposal_attempts', 'stage_names'):
            return getattr(self.agent, name)
        if name == 'min_agreement':
            return self.agent.strength.min_agreement
        if name == 'max_false_admit_rate':
            return self.agent.strength.max_false_admit_rate
        if name == 'strength_every':
            return self.agent.strength.strength_every or self.agent.splits.canary_every
        if name in self._extra:
            return self._extra[name]
        raise KeyError(f'Unknown loop setting: {name}')

    def accept_threshold(self, rounds: int | None = None) -> float:
        """The gain two R-round means of one build reach by chance about 1 time in 40."""
        rounds_count = self['rounds'] if rounds is None else rounds
        return float(self['accept_z']) * float(self['sigma']) * math.sqrt(2 / rounds_count)

    def effective(self) -> dict[str, Any]:
        """Return a flat JSON-serializable snapshot of effective settings for run-start recording."""
        snapshot: dict[str, Any] = {}
        for key in SETTINGS:
            if key in ('holdout_rule', 'gate_deselect_macos') and key not in self._extra:
                continue
            if key in self._extra or key not in GUARD_RATIO_TO_GUARD:
                value = self[key]
                snapshot[key] = list(value) if isinstance(value, tuple) else value
            else:
                guard_name = GUARD_RATIO_TO_GUARD[key]
                if guard_name in self._guards_by_name and self._guards_by_name[guard_name].margin_value is not None:
                    snapshot[key] = self._guards_by_name[guard_name].margin_value
        snapshot['sigma'] = self['sigma']
        snapshot['rounds'] = self['rounds']
        for guard in self.agent.guards:
            if guard.margin_kind == 'noise_derived':
                key = guard.noise_key or guard.name
                if key not in snapshot:
                    snapshot[key] = self[key]
        for key, value in self._noise_overrides.items():
            snapshot.setdefault(key, value)
        if self.agent.strength.min_agreement is not None:
            snapshot['min_agreement'] = self.agent.strength.min_agreement
        if self.agent.strength.max_false_admit_rate is not None:
            snapshot['max_false_admit_rate'] = self.agent.strength.max_false_admit_rate
        if self.agent.strength.strength_every:
            snapshot['strength_every'] = self.agent.strength.strength_every
        return snapshot


def _noise_guard_keys(guards: Sequence[Any]) -> set[str]:
    keys: set[str] = set()
    for guard in guards:
        if isinstance(guard, Mapping) and guard.get('margin_kind') == 'noise_derived':
            for field in ('name', 'noise_key'):
                val = guard.get(field)
                if isinstance(val, str) and val:
                    keys.add(val)
    return keys


def _apply_override(
    raw: dict[str, Any],
    noise_overrides: dict[str, Any],
    extra: dict[str, Any],
    key: str,
    value: object,
) -> str:
    """Apply one validated override into ``raw``/``noise_overrides``/``extra`` and return its category."""
    if '.' in key:
        section, field = key.split('.', 1)
        if section == 'budgets' and field in BUDGET_KEYS:
            raw['budgets'][field] = value
            return field
        if section == 'splits' and field in SPLIT_KEYS:
            raw['splits'][field] = value
            return field
        if section == 'harness' and field in HARNESS_KEYS:
            raw['harness'][field] = value
            return field
        if section == 'primary_metric' and field in {'name', 'direction', 'target_gain', 'judged'}:
            raw['primary_metric'][field] = value
            return field
        if section == 'strength' and field in STRENGTH_KEYS:
            raw.setdefault('strength', {})[field] = value
            return field
        raise ValueError(f'Unknown loop settings in overrides: {[key]}')
    if key in DERIVED or key in _noise_guard_keys(raw.get('guards', ())):
        kind = DERIVED.get(key, float)
        if kind is int:
            noise_overrides[key] = _require_int(value, key, minimum=1)
        else:
            noise_overrides[key] = _require_float(value, key, exclusive_minimum=0.0 if key == 'sigma' else None)
        return key
    if key in BUDGET_KEYS:
        raw['budgets'][key] = value
        return key
    if key in SPLIT_KEYS:
        raw['splits'][key] = value
        return key
    if key in HARNESS_KEYS:
        raw['harness'][key] = value
        return key
    if key == 'target_gain':
        raw['primary_metric']['target_gain'] = value
        return key
    if key == 'primary_metric':
        if isinstance(value, str):
            raw['primary_metric']['name'] = value
        elif isinstance(value, dict):
            raw['primary_metric'] = dict(value)
        else:
            raise ValueError("Setting 'primary_metric' has wrong type: expected string or table")
        return key
    if key in GUARD_RATIO_TO_GUARD:
        guard_name = GUARD_RATIO_TO_GUARD[key]
        ratio = _require_float(value, key, exclusive_minimum=0.0)
        for guard in raw['guards']:
            if isinstance(guard, dict) and guard.get('name') == guard_name:
                guard['margin_value'] = ratio
                return key
        raise ValueError(f'Unknown loop settings in overrides: {[key]}')
    if key in raw.get('slots', {}):
        raw['slots'][key] = {'comparable': raw['slots'][key]['comparable'], 'config': value}
        return key
    if key in STRENGTH_KEYS:
        raw.setdefault('strength', {})[key] = value
        return key
    if key in ('name', 'records_dataset', 'noise_record_path', 'judge_slot',
               'auto_open_pr', 'max_proposal_attempts', 'stage_names'):
        raw[key] = value
        return key
    if key in ('holdout_rule', 'gate_deselect_macos'):
        extra[key] = value
        return key
    if key in ('climb_set_size', 'check_set_size'):
        expected = len(raw['splits']['climb_cases' if key == 'climb_set_size' else 'check_cases'])
        given = _require_int(value, key, minimum=0)
        if given != expected:
            raise ValueError(f'Setting {key!r} ({given}) conflicts with splits case list length ({expected})')
        return key
    raise ValueError(f'Unknown loop settings in overrides: {[key]}')


def _load_file(
    path: Path = FILE,
    *,
    allow_holdout_overrides: bool = False,
    **overrides: object,
) -> Settings:
    """Read an agent settings TOML file, apply overrides, and validate every contract field."""
    if not allow_holdout_overrides:
        reject_holdout_overrides(overrides)
    data = tomllib.loads(Path(path).read_text(encoding='utf-8'))

    raw_extra: dict[str, Any] = {}
    for extra_key in ('holdout_rule', 'gate_deselect_macos'):
        if extra_key in data:
            raw_extra[extra_key] = data.pop(extra_key)

    known_root = {
        'name',
        'primary_metric',
        'guards',
        'slots',
        'budgets',
        'splits',
        'stage_names',
        'harness',
        'records_dataset',
        'noise_record_path',
        'judge_slot',
        'auto_open_pr',
        'max_proposal_attempts',
        'strength',
    }
    _check_unknown(data, known_root, 'settings')

    # Validate the base file before applying overrides so missing/mistyped file keys fail clearly.
    agent = _build_agent(data)

    if 'gate_deselect_macos' in raw_extra:
        raw_extra['gate_deselect_macos'] = list(
            _require_str_list(raw_extra['gate_deselect_macos'], 'gate_deselect_macos', nonempty=True)
        )
    if 'holdout_rule' in raw_extra:
        raw_extra['holdout_rule'] = _require_str(raw_extra['holdout_rule'], 'holdout_rule')

    noise_overrides: dict[str, Any] = {}
    overridden: set[str] = set()
    if overrides:
        # Deep-copy mutable nested structures for override application & re-validation.
        mutable_raw: dict[str, Any] = {
            **data,
            'primary_metric': dict(data['primary_metric']),
            'guards': [dict(g) for g in data['guards']],
            'slots': (
                {role: dict(entry) for role, entry in data['slots'].items()}
                if isinstance(data['slots'], dict)
                else {s.role: {'comparable': s.comparable, 'config': dict(s.config)} for s in agent.slots}
            ),
            'budgets': dict(data['budgets']),
            'splits': dict(data['splits']),
            'harness': dict(data['harness']),
            **({'strength': dict(data['strength'])} if isinstance(data.get('strength'), dict) else {}),
        }
        for okey, oval in overrides.items():
            overridden.add(_apply_override(mutable_raw, noise_overrides, raw_extra, okey, oval))
        if 'gate_deselect_macos' in raw_extra:
            raw_extra['gate_deselect_macos'] = list(
                _require_str_list(raw_extra['gate_deselect_macos'], 'gate_deselect_macos', nonempty=True)
            )
        if 'holdout_rule' in raw_extra:
            raw_extra['holdout_rule'] = _require_str(raw_extra['holdout_rule'], 'holdout_rule')
        agent = _build_agent(mutable_raw)
        # Re-sync guards in case ratio overrides updated margin_value.
        if any(k in GUARD_RATIO_TO_GUARD for k in overrides):
            updated_guards = tuple(
                replace(g, margin_value=float(next(
                    item['margin_value'] for item in mutable_raw['guards'] if item['name'] == g.name
                )))
                if g.name in GUARD_RATIO_TO_GUARD.values() else g
                for g in agent.guards
            )
            agent = replace(agent, guards=updated_guards)

    return Settings(
        agent,
        path=Path(path),
        extra=raw_extra,
        noise_overrides=noise_overrides,
        overridden=frozenset(overridden),
    )


def validate_file(path: Path = FILE) -> Settings:
    """Validate an agent settings TOML file without overrides (for conformance and fixture checks)."""
    return _load_file(path)


def load(
    path: Path = FILE,
    *,
    allow_holdout_overrides: bool = False,
    **overrides: object,
) -> Settings:
    """Read an agent settings TOML file, apply overrides, and validate every contract field."""
    return _load_file(path, allow_holdout_overrides=allow_holdout_overrides, **overrides)


def _agent_to_raw(agent: contract.AgentSettings) -> dict[str, Any]:
    raw: dict[str, Any] = {
        'name': agent.name,
        'primary_metric': {
            'name': agent.primary_metric.name,
            'direction': agent.primary_metric.direction,
            'target_gain': agent.primary_metric.target_gain,
            'judged': agent.primary_metric.judged,
        },
        'guards': [
            {
                'name': g.name,
                'metric': g.metric,
                'direction': g.direction,
                'margin_kind': g.margin_kind,
                **({'margin_value': g.margin_value} if g.margin_value is not None else {}),
                **({'noise_key': g.noise_key} if g.noise_key is not None else {}),
                'judged': g.judged,
            }
            for g in agent.guards
        ],
        'slots': {
            s.role: {'comparable': s.comparable, 'config': dict(s.config)}
            for s in agent.slots
        },
        'budgets': {
            k: getattr(agent.budgets, k)
            for k in BUDGET_KEYS
            if getattr(agent.budgets, k) is not None
        },
        'splits': {
            k: list(v) if isinstance(v, tuple) else v
            for k, v in ((key, getattr(agent.splits, key)) for key in SPLIT_KEYS)
        },
        'stage_names': list(agent.stage_names),
        'harness': {
            k: list(v) if isinstance(v, tuple) else v
            for k, v in ((key, getattr(agent.harness, key)) for key in HARNESS_KEYS)
            if v is not None
        },
        'records_dataset': agent.records_dataset,
        'noise_record_path': agent.noise_record_path,
        'auto_open_pr': agent.auto_open_pr,
        'max_proposal_attempts': agent.max_proposal_attempts,
        'strength': {
            'strength_every': agent.strength.strength_every,
            **({'min_agreement': agent.strength.min_agreement} if agent.strength.min_agreement is not None else {}),
            **(
                {'max_false_admit_rate': agent.strength.max_false_admit_rate}
                if agent.strength.max_false_admit_rate is not None
                else {}
            ),
        },
    }
    if agent.judge_slot is not None:
        raw['judge_slot'] = agent.judge_slot
    return raw


def apply_recorded(
    base: Settings,
    recorded: Mapping[str, Any],
    *,
    drop_legacy_v1: bool = False,
) -> Settings:
    """Reconstruct ``Settings`` by applying recorded ``run-start``/``resumes.jsonl`` values over ``base``."""
    if not recorded:
        return base
    mutable_raw = _agent_to_raw(base.agent)
    raw_extra = dict(base._extra)
    noise_overrides = dict(base._noise_overrides)
    overridden = set(base._overridden)
    legacy_ignored = frozenset({'climb_benchmark', 'aacr_in_climb'})

    for key, value in recorded.items():
        if key in ('climb_set_size', 'check_set_size'):
            continue
        if drop_legacy_v1 and key in legacy_ignored:
            continue
        if key == 'trial_max_wall_seconds' and value is None:
            continue
        if key == 'primary_metric' and isinstance(value, Mapping):
            mutable_raw['primary_metric'] = dict(value)
            overridden.add('primary_metric')
            continue
        if key == 'budgets' and isinstance(value, Mapping):
            for bk, bv in value.items():
                overridden.add(_apply_override(mutable_raw, noise_overrides, raw_extra, f'budgets.{bk}', bv))
            continue
        if key == 'splits' and isinstance(value, Mapping):
            for sk, sv in value.items():
                overridden.add(_apply_override(mutable_raw, noise_overrides, raw_extra, f'splits.{sk}', sv))
            continue
        if key == 'harness' and isinstance(value, Mapping):
            for hk, hv in value.items():
                overridden.add(_apply_override(mutable_raw, noise_overrides, raw_extra, f'harness.{hk}', hv))
            continue
        if key == 'strength' and isinstance(value, Mapping):
            for stk, stv in value.items():
                overridden.add(_apply_override(mutable_raw, noise_overrides, raw_extra, f'strength.{stk}', stv))
            continue
        overridden.add(_apply_override(mutable_raw, noise_overrides, raw_extra, key, value))

    if 'gate_deselect_macos' in raw_extra:
        raw_extra['gate_deselect_macos'] = list(
            _require_str_list(raw_extra['gate_deselect_macos'], 'gate_deselect_macos', nonempty=True)
        )
    if 'holdout_rule' in raw_extra:
        raw_extra['holdout_rule'] = _require_str(raw_extra['holdout_rule'], 'holdout_rule')

    agent = _build_agent(mutable_raw)
    if any(k in GUARD_RATIO_TO_GUARD for k in recorded):
        updated_guards = tuple(
            replace(
                g,
                margin_value=float(
                    next(item['margin_value'] for item in mutable_raw['guards'] if item['name'] == g.name)
                ),
            )
            if g.name in GUARD_RATIO_TO_GUARD.values()
            else g
            for g in agent.guards
        )
        agent = replace(agent, guards=updated_guards)

    return Settings(
        agent,
        path=base.path,
        extra=raw_extra,
        noise_overrides=noise_overrides,
        overridden=frozenset(overridden),
    )
