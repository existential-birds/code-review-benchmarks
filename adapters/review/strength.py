"""Review judge strength gate: wraps ``adapters.review.canary`` into ``StrengthReport`` (#780)."""
from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
from typing import Any

from adapters.review import canary
from loop import contract, rounds, settings as settings_mod, strength

REPO_ROOT = Path(__file__).resolve().parents[2]
PI_JUDGE_SCRIPT = REPO_ROOT / 'benchmarks/pi/pi_judge.mjs'
AGENT_TOML = Path(__file__).with_name('agent.toml')


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def _slot_config(agent_settings: contract.AgentSettings, role: str) -> dict[str, str]:
    for slot in agent_settings.slots:
        if slot.role == role:
            return dict(slot.config)
    raise KeyError(f'Unknown slot role: {role!r}')


def _to_settings(agent_settings: contract.AgentSettings | settings_mod.Settings) -> settings_mod.Settings:
    if isinstance(agent_settings, settings_mod.Settings):
        return agent_settings
    config_path = AGENT_TOML if AGENT_TOML.is_file() else settings_mod.FILE
    return settings_mod.Settings(agent_settings, path=config_path)


def judge_prompt_hash(agent_settings: contract.AgentSettings) -> str:
    """Hash the pinned Pi judge script (plus judge slot config) for strength provenance."""
    h = hashlib.sha256()
    if PI_JUDGE_SCRIPT.is_file():
        h.update(PI_JUDGE_SCRIPT.read_bytes())
    if agent_settings.judge_slot is not None:
        h.update(json.dumps(_slot_config(agent_settings, agent_settings.judge_slot), sort_keys=True).encode('utf-8'))
    return h.hexdigest()


def judge_provenance(agent_settings: contract.AgentSettings) -> dict[str, Any]:
    """Return review's expected judge provenance mapping."""
    return strength.judge_provenance(
        agent_settings,
        prompt_hash=judge_prompt_hash(agent_settings),
    )


def report_from_canary(
    agent_settings: contract.AgentSettings,
    canary_result: Mapping[str, Any],
    *,
    canary_cases: tuple[str, ...] = (),
) -> contract.StrengthReport:
    """Convert a ``canary.compare`` (or error) dict into ``loop.strength-report.v1``."""
    judge_cfg = _slot_config(agent_settings, agent_settings.judge_slot) if agent_settings.judge_slot else None
    provenance = judge_provenance(agent_settings)
    verdict_word = str(canary_result.get('verdict') or 'invalid')

    if verdict_word in ('stable', 'drifted'):
        tolerance = float(canary_result['tolerance'])
        cases_map = canary_result.get('cases') or {}
        moved = list(canary_result.get('moved') or ())
        unscored = list(canary_result.get('unscored') or ())
        numeric_deltas = [
            abs(float(entry['delta']))
            for case_counts in cases_map.values()
            if isinstance(case_counts, Mapping)
            for entry in case_counts.values()
            if isinstance(entry, Mapping) and entry.get('delta') is not None
        ]
        max_delta = max(numeric_deltas, default=0.0)
        delta_passed = max_delta <= tolerance and not [c for c in moved if c not in unscored]
        unscored_passed = len(unscored) == 0

        thresholds = (
            contract.ThresholdCheck(
                name='max_canary_delta',
                observed=max_delta,
                limit=tolerance,
                direction='minimize',
                passed=delta_passed,
            ),
            contract.ThresholdCheck(
                name='unscored_cases',
                observed=float(len(unscored)),
                limit=0.0,
                direction='minimize',
                passed=unscored_passed,
            ),
        )

        reasons: list[str] = []
        if not unscored_passed:
            reasons.append(f'unscored canary cases {unscored} (unscored_cases {len(unscored)} > 0)')
        for case in moved:
            if case in unscored:
                continue
            case_entries = cases_map.get(case) or {}
            over = [
                f'{key} delta {entry["delta"]:+g}'
                for key, entry in case_entries.items()
                if isinstance(entry, Mapping)
                and entry.get('delta') is not None
                and abs(float(entry['delta'])) > tolerance
            ]
            detail = ', '.join(over) if over else f'max_canary_delta {max_delta:g}'
            reasons.append(f'canary case {case} moved ({detail}, tolerance {tolerance:g})')

        planted_passed = unscored_passed and all(
            isinstance(entry, Mapping) and entry.get('observed') is not None and float(entry['observed']) >= 0
            for case_counts in cases_map.values()
            if isinstance(case_counts, Mapping)
            for entry in case_counts.values()
        )
        mutation_passed = len(moved) == 0 and unscored_passed

        return contract.StrengthReport(
            schema_version=strength.SCHEMA_VERSION,
            agent=agent_settings.name,
            checked_at=_utc_now(),
            judge_slot=judge_cfg,
            verdict='pass' if verdict_word == 'stable' else 'fail',
            canary_cases=canary_cases or tuple(cases_map.keys()),
            thresholds=thresholds,
            details={
                'canary': dict(canary_result),
                'constant_verdicts': False,
                'planted_item_check': {'passed': planted_passed, 'cases': len(cases_map)},
                'mutation_check': {'passed': mutation_passed, 'moved': moved, 'tolerance': tolerance},
                'provenance': provenance,
            },
            reasons=tuple(reasons),
        )

    error_msg = str(canary_result.get('error') or f'canary check returned {verdict_word}')
    return contract.StrengthReport(
        schema_version=strength.SCHEMA_VERSION,
        agent=agent_settings.name,
        checked_at=_utc_now(),
        judge_slot=judge_cfg,
        verdict='fail',
        canary_cases=canary_cases,
        thresholds=(),
        details={
            'canary': dict(canary_result),
            'constant_verdicts': False,
            'planted_item_check': {'passed': False, 'reason': error_msg},
            'mutation_check': {'passed': False, 'reason': error_msg},
            'provenance': provenance,
        },
        reasons=(error_msg,),
    )


def run_canary_round(
    agent_settings: contract.AgentSettings,
    name: str,
    *,
    noise_path: Path | None = None,
    cases_path: Path | None = None,
) -> tuple[dict[str, Any], tuple[str, ...]]:
    """Run one oracle canary round and compare it with ``noise_path``."""
    target_noise = noise_path if noise_path is not None else canary.NOISE
    target_cases = cases_path if cases_path is not None else canary.CASES
    loaded = _to_settings(agent_settings)
    try:
        block = canary.canary_block(target_noise)
        summary = rounds.run(
            'oracle',
            target_cases,
            1,
            name,
            loaded=loaded,
            concurrency=agent_settings.budgets.concurrency,
        )
        return dict(canary.compare(block, summary)), tuple(block['cases'])
    except canary.NoReference as error:
        return dict(verdict='no-reference', error=str(error)), ()
    except (ValueError, RuntimeError, OSError) as error:
        return dict(verdict='invalid', error=f'{type(error).__name__}: {error}'), ()


def check_judge_strength(
    agent_settings: contract.AgentSettings,
    out_dir: Path,
    *,
    noise_path: Path | None = None,
    cases_path: Path | None = None,
    summary: Mapping[str, Any] | None = None,
    name: str | None = None,
) -> contract.StrengthReport:
    """Evaluate review's judge strength via the oracle canary round (or recorded ``summary``)."""
    if agent_settings.judge_slot is None:
        return strength.skipped_report(agent_settings)

    target_noise = noise_path if noise_path is not None else canary.NOISE
    if summary is not None:
        try:
            block = canary.canary_block(target_noise)
            result = dict(canary.compare(block, dict(summary)))
            cases = tuple(block['cases'])
        except canary.NoReference as error:
            result, cases = dict(verdict='no-reference', error=str(error)), ()
        except (ValueError, RuntimeError, OSError) as error:
            result, cases = dict(verdict='invalid', error=f'{type(error).__name__}: {error}'), ()
        return report_from_canary(agent_settings, result, canary_cases=cases)

    round_name = name or (out_dir.name if out_dir.name else f'{agent_settings.name}-canary')
    result, cases = run_canary_round(
        agent_settings,
        round_name,
        noise_path=target_noise,
        cases_path=cases_path,
    )
    return report_from_canary(agent_settings, result, canary_cases=cases)
