"""Judge strength gate: report evaluation, MCC/false-admit metrics, and CLI (#780).

Evaluates a judge slot before unattended iterations and periodically on resume /
every ``strength_every`` iterations:

- Refuses when ``constant_verdicts`` is true (even if raw accuracy is high).
- Refuses when Matthews correlation (``mcc``) is below ``min_agreement``.
- Refuses when ``false_admit_rate`` exceeds ``max_false_admit_rate``.
- Refuses when ``judge_slot``, ``prompt_hash``, or ``settings_hash`` differs from
  the configured judge (stale / unmeasured configuration).
- Refuses when planted-item, mutation, or adapter threshold checks fail.
- Skips cleanly (``skipped_no_judge``) when ``settings.judge_slot`` is ``None``.

    .venv/bin/python -m loop strength --agent <path> [--adapter <spec>]
"""
from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
import hashlib
import json
import math
from pathlib import Path
import sys
import tempfile
import tomllib
from typing import Any

from loop import contract, paths as loop_paths, settings

SCHEMA_VERSION = contract.SCHEMA_VERSIONS['strength_report']


@dataclass(frozen=True)
class StrengthEvaluation:
    """Result of validating a ``StrengthReport`` against ``Settings`` and provenance."""

    passed: bool
    report: contract.StrengthReport
    reasons: tuple[str, ...]
    reason_text: str


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def matthews_corrcoef(tp: int, fp: int, tn: int, fn: int) -> float:
    """Compute Matthews correlation coefficient; returns ``0.0`` when denominator is zero."""
    denom = (tp + fp) * (tp + fn) * (tn + fp) * (tn + fn)
    if denom <= 0:
        return 0.0
    return float((tp * tn - fp * fn) / math.sqrt(denom))


def evaluate_labelled_set(predictions: Sequence[bool], references: Sequence[bool]) -> dict[str, Any]:
    """Score binary judge verdicts against trusted boolean references.

    Returns ``mcc``, ``false_admit_rate`` (``fp / (fp + tn)``), ``constant_verdicts``,
    ``raw_accuracy``, and confusion matrix counts.
    """
    if len(predictions) != len(references):
        raise ValueError(
            f'predictions ({len(predictions)}) and references ({len(references)}) must have equal length'
        )
    if not predictions:
        raise ValueError('Labelled strength set must be non-empty')
    preds = [bool(p) for p in predictions]
    refs = [bool(r) for r in references]
    tp = sum(1 for p, r in zip(preds, refs) if p and r)
    fp = sum(1 for p, r in zip(preds, refs) if p and not r)
    tn = sum(1 for p, r in zip(preds, refs) if not p and not r)
    fn = sum(1 for p, r in zip(preds, refs) if not p and r)
    total = len(preds)
    negatives = fp + tn
    false_admit_rate = float(fp / negatives) if negatives > 0 else (1.0 if fp > 0 else 0.0)
    constant_verdicts = len(set(preds)) <= 1
    mcc = 0.0 if constant_verdicts else matthews_corrcoef(tp, fp, tn, fn)
    raw_accuracy = float((tp + tn) / total)
    return {
        'mcc': mcc,
        'false_admit_rate': false_admit_rate,
        'constant_verdicts': constant_verdicts,
        'raw_accuracy': raw_accuracy,
        'tp': tp,
        'fp': fp,
        'tn': tn,
        'fn': fn,
        'total': total,
    }


def _judge_slot_config(agent_settings: contract.AgentSettings) -> dict[str, str] | None:
    if agent_settings.judge_slot is None:
        return None
    for slot in agent_settings.slots:
        if slot.role == agent_settings.judge_slot:
            return dict(slot.config)
    raise KeyError(f'Unknown judge_slot {agent_settings.judge_slot!r}')


def judge_settings_hash(agent_settings: contract.AgentSettings) -> str:
    """Deterministic SHA-256 over the configured judge slot and strength thresholds."""
    payload = {
        'judge_slot_name': agent_settings.judge_slot,
        'judge_slot': _judge_slot_config(agent_settings),
        'min_agreement': agent_settings.strength.min_agreement,
        'max_false_admit_rate': agent_settings.strength.max_false_admit_rate,
        'strength_every': agent_settings.strength.strength_every,
        'canary_cases': agent_settings.splits.canary_cases,
        'canary_every': agent_settings.splits.canary_every,
    }
    encoded = json.dumps(payload, sort_keys=True, allow_nan=False).encode('utf-8')
    return hashlib.sha256(encoded).hexdigest()


def judge_provenance(
    agent_settings: contract.AgentSettings,
    *,
    prompt_hash: str | None = None,
    settings_hash: str | None = None,
) -> dict[str, Any]:
    """Build a canonical judge provenance mapping for ``StrengthReport.details``."""
    prov: dict[str, Any] = {
        'judge_slot': _judge_slot_config(agent_settings),
        'settings_hash': settings_hash or judge_settings_hash(agent_settings),
    }
    if prompt_hash is not None:
        prov['prompt_hash'] = prompt_hash
    return prov


def expected_provenance(agent_settings: contract.AgentSettings, adapter: Any = None) -> dict[str, Any]:
    """Resolve the current expected judge provenance from ``agent_settings`` and optional ``adapter``."""
    prov = judge_provenance(agent_settings)
    if adapter is not None:
        hook = getattr(adapter, 'judge_provenance', None)
        if callable(hook):
            raw = hook(agent_settings)
            if isinstance(raw, Mapping):
                merged = dict(prov)
                for key in ('judge_slot', 'prompt_hash', 'settings_hash'):
                    if key in raw and raw[key] is not None:
                        merged[key] = dict(raw[key]) if isinstance(raw[key], Mapping) else raw[key]
                return merged
        prompt_hook = getattr(adapter, 'judge_prompt_hash', None)
        if callable(prompt_hook):
            ph = prompt_hook(agent_settings)
            if ph is not None:
                prov['prompt_hash'] = str(ph)
    return prov


def to_dict(report: contract.StrengthReport | Mapping[str, Any]) -> dict[str, Any]:
    """Normalize a ``StrengthReport`` dataclass or mapping into a JSON-ready dict."""
    raw = dict(report) if isinstance(report, Mapping) else asdict(report)
    raw['schema_version'] = str(raw.get('schema_version') or SCHEMA_VERSION)
    raw['judge_slot'] = dict(raw['judge_slot']) if isinstance(raw.get('judge_slot'), Mapping) else None
    raw['canary_cases'] = list(raw.get('canary_cases') or ())
    thresholds: list[dict[str, Any]] = []
    for item in raw.get('thresholds') or ():
        entry = dict(item) if isinstance(item, Mapping) else asdict(item)
        thresholds.append({
            'name': str(entry['name']),
            'observed': float(entry['observed']),
            'limit': float(entry['limit']),
            'direction': str(entry['direction']),
            'passed': bool(entry['passed']),
        })
    raw['thresholds'] = thresholds
    raw['details'] = dict(raw.get('details') or {})
    raw['reasons'] = [str(r) for r in (raw.get('reasons') or ())]
    return raw


def from_dict(raw: Mapping[str, Any]) -> contract.StrengthReport:
    """Construct a typed ``StrengthReport`` from a dictionary."""
    thresholds = tuple(
        contract.ThresholdCheck(
            name=str(item['name']),
            observed=float(item['observed']),
            limit=float(item['limit']),
            direction=item['direction'],
            passed=bool(item['passed']),
        )
        for item in (raw.get('thresholds') or ())
    )
    judge_slot = raw.get('judge_slot')
    return contract.StrengthReport(
        schema_version=str(raw.get('schema_version') or SCHEMA_VERSION),
        agent=str(raw['agent']),
        checked_at=str(raw['checked_at']),
        judge_slot={str(k): str(v) for k, v in judge_slot.items()} if isinstance(judge_slot, Mapping) else None,
        verdict=raw['verdict'],
        canary_cases=tuple(str(c) for c in (raw.get('canary_cases') or ())),
        thresholds=thresholds,
        details=dict(raw.get('details') or {}),
        reasons=tuple(str(r) for r in (raw.get('reasons') or ())),
    )


def skipped_report(agent_settings: contract.AgentSettings) -> contract.StrengthReport:
    """Build a ``skipped_no_judge`` report when the agent declares no ``judge_slot``."""
    return contract.StrengthReport(
        schema_version=SCHEMA_VERSION,
        agent=agent_settings.name,
        checked_at=_utc_now(),
        judge_slot=None,
        verdict='skipped_no_judge',
        canary_cases=(),
        thresholds=(),
        details={'reason': 'no judge_slot configured'},
        reasons=('no judge_slot configured',),
    )


def effective_strength_every(loaded: settings.Settings) -> int:
    """Return the iteration cadence for judge strength checks, honoring ``--set`` overrides."""
    overridden = getattr(loaded, '_overridden', frozenset())
    if 'strength_every' in overridden:
        return int(loaded.strength.strength_every)
    if 'canary_every' in overridden:
        return int(loaded.splits.canary_every)
    return int(loaded.strength.strength_every or loaded.splits.canary_every)


def _lookup_metric(
    report: contract.StrengthReport,
    detail_key: str,
    threshold_names: tuple[str, ...],
) -> float | None:
    value = report.details.get(detail_key)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    for check in report.thresholds:
        if check.name in threshold_names:
            return float(check.observed)
    return None


def evaluate(
    report_or_dict: contract.StrengthReport | Mapping[str, Any],
    loaded: settings.Settings,
    *,
    adapter: Any = None,
) -> StrengthEvaluation:
    """Validate ``report`` against ``loaded`` thresholds, constant-verdict checks, and provenance."""
    report = from_dict(report_or_dict) if isinstance(report_or_dict, Mapping) else report_or_dict
    if loaded.judge_slot is None:
        return StrengthEvaluation(passed=True, report=report, reasons=(), reason_text='')

    failures: list[str] = []
    if report.schema_version != SCHEMA_VERSION:
        failures.append(
            f'schema_version {report.schema_version!r} does not match expected {SCHEMA_VERSION!r}'
        )
    if report.agent != loaded.name:
        failures.append(
            f'strength report agent {report.agent!r} does not match configured agent {loaded.name!r}'
        )
    if report.verdict == 'skipped_no_judge':
        failures.append(
            f'strength report verdict {report.verdict!r} is invalid when judge_slot {loaded.judge_slot!r} is configured'
        )

    configured_slot = loaded.slot(loaded.judge_slot)
    if report.judge_slot != configured_slot:
        failures.append(
            f'judge_slot {report.judge_slot!r} does not match configured judge_slot {configured_slot!r}'
        )

    details = dict(report.details)
    prov = details.get('provenance') if isinstance(details.get('provenance'), Mapping) else {}
    expected_prov = expected_provenance(loaded.agent, adapter=adapter)

    if 'judge_slot' in prov and prov['judge_slot'] != configured_slot:
        failures.append(
            f'provenance.judge_slot {prov["judge_slot"]!r} does not match configured judge_slot {configured_slot!r}'
        )

    report_prompt_hash = prov.get('prompt_hash') if 'prompt_hash' in prov else details.get('prompt_hash')
    expected_prompt_hash = expected_prov.get('prompt_hash')
    if expected_prompt_hash is not None:
        if report_prompt_hash is not None and report_prompt_hash != expected_prompt_hash:
            failures.append(
                f'prompt_hash {report_prompt_hash!r} does not match configured prompt_hash {expected_prompt_hash!r}'
            )
        elif prov and 'prompt_hash' not in prov and 'prompt_hash' not in details:
            failures.append(
                f'prompt_hash is missing (expected configured prompt_hash {expected_prompt_hash!r})'
            )

    report_settings_hash = prov.get('settings_hash') if 'settings_hash' in prov else details.get('settings_hash')
    expected_settings_hash = expected_prov.get('settings_hash')
    if expected_settings_hash is not None:
        if report_settings_hash is not None and report_settings_hash != expected_settings_hash:
            failures.append(
                f'settings_hash {report_settings_hash!r} does not match configured settings_hash '
                f'{expected_settings_hash!r}'
            )

    constant_verdicts = bool(details.get('constant_verdicts', False))
    mcc = _lookup_metric(report, 'mcc', ('min_agreement', 'mcc'))
    false_admit_rate = _lookup_metric(report, 'false_admit_rate', ('max_false_admit_rate', 'false_admit_rate'))
    min_agreement = loaded.strength.min_agreement
    max_false_admit_rate = loaded.strength.max_false_admit_rate

    if constant_verdicts:
        mcc_val = 0.0 if mcc is None else mcc
        raw_acc = details.get('raw_accuracy')
        acc_note = f', raw_accuracy={float(raw_acc):.4g}' if isinstance(raw_acc, (int, float)) else ''
        if min_agreement is not None:
            failures.append(
                f'constant_verdicts is true (mcc {mcc_val:.4g} is below min_agreement threshold '
                f'{min_agreement:.4g}{acc_note})'
            )
        else:
            failures.append(
                f'constant_verdicts is true (mcc {mcc_val:.4g}{acc_note}, expected non-constant verdicts)'
            )

    if min_agreement is not None:
        if mcc is None:
            failures.append(f'mcc is missing (below min_agreement threshold {min_agreement:.4g})')
        elif mcc < min_agreement and not constant_verdicts:
            failures.append(f'mcc {mcc:.4g} is below min_agreement threshold {min_agreement:.4g}')

    if max_false_admit_rate is not None:
        if false_admit_rate is None:
            failures.append(
                f'false_admit_rate is missing (exceeds max_false_admit_rate threshold {max_false_admit_rate:.4g})'
            )
        elif false_admit_rate > max_false_admit_rate:
            failures.append(
                f'false_admit_rate {false_admit_rate:.4g} exceeds max_false_admit_rate threshold '
                f'{max_false_admit_rate:.4g}'
            )

    for check_key in ('planted_item_check', 'mutation_check'):
        check_obj = details.get(check_key)
        if isinstance(check_obj, Mapping) and check_obj.get('passed') is False:
            detail_msg = check_obj.get('reason') or check_obj.get('detail') or 'failed'
            failures.append(f'{check_key} failed ({detail_msg})')

    updated_thresholds: list[contract.ThresholdCheck] = []
    seen_threshold_names: set[str] = set()
    for check in report.thresholds:
        seen_threshold_names.add(check.name)
        passed = check.passed
        limit = check.limit
        if check.name == 'min_agreement' and min_agreement is not None:
            limit = min_agreement
            passed = (not constant_verdicts) and check.observed >= min_agreement
        elif check.name == 'max_false_admit_rate' and max_false_admit_rate is not None:
            limit = max_false_admit_rate
            passed = check.observed <= max_false_admit_rate
        updated = replace(check, limit=limit, passed=passed)
        updated_thresholds.append(updated)
        if not updated.passed:
            if updated.name == 'min_agreement' and (constant_verdicts or (min_agreement is not None)):
                continue
            if updated.name == 'max_false_admit_rate' and max_false_admit_rate is not None:
                continue
            op = 'below' if updated.direction == 'maximize' else 'above'
            failures.append(f'{updated.name} {updated.observed:g} is {op} threshold {updated.limit:g}')

    if min_agreement is not None and 'min_agreement' not in seen_threshold_names and mcc is not None:
        updated_thresholds.append(
            contract.ThresholdCheck(
                name='min_agreement',
                observed=mcc,
                limit=min_agreement,
                direction='maximize',
                passed=(not constant_verdicts) and mcc >= min_agreement,
            )
        )
    if (
        max_false_admit_rate is not None
        and 'max_false_admit_rate' not in seen_threshold_names
        and false_admit_rate is not None
    ):
        updated_thresholds.append(
            contract.ThresholdCheck(
                name='max_false_admit_rate',
                observed=false_admit_rate,
                limit=max_false_admit_rate,
                direction='minimize',
                passed=false_admit_rate <= max_false_admit_rate,
            )
        )

    if report.verdict != 'pass':
        for reason in report.reasons:
            if reason and reason not in failures:
                failures.append(reason)
        if not failures:
            failures.append(f'strength report verdict is {report.verdict!r}')

    passed = len(failures) == 0
    final_reasons = tuple(failures) if not passed else ()
    final_report = replace(
        report,
        verdict='pass' if passed else 'fail',
        thresholds=tuple(updated_thresholds),
        reasons=final_reasons,
    )
    reason_text = '; '.join(final_reasons)
    return StrengthEvaluation(
        passed=passed,
        report=final_report,
        reasons=final_reasons,
        reason_text=reason_text,
    )


def check_strength(
    loaded: settings.Settings,
    adapter: contract.AgentAdapter,
    out_dir: Path,
) -> StrengthEvaluation:
    """Invoke ``adapter.check_judge_strength`` (or skip when no ``judge_slot``) and evaluate it."""
    if loaded.judge_slot is None:
        report = skipped_report(loaded.agent)
        return StrengthEvaluation(passed=True, report=report, reasons=(), reason_text='')
    if not isinstance(adapter, contract.JudgeStrengthChecker):
        raise TypeError(
            f'Adapter for agent {loaded.name!r} declares judge_slot {loaded.judge_slot!r} '
            'but does not implement JudgeStrengthChecker.check_judge_strength'
        )
    out_dir.mkdir(parents=True, exist_ok=True)
    report = adapter.check_judge_strength(loaded.agent, out_dir)
    return evaluate(report, loaded, adapter=adapter)


def _setting(text: str) -> tuple[str, object]:
    key, equals, value = text.partition('=')
    if not equals or not key.strip():
        raise argparse.ArgumentTypeError(f'A setting is key=value: {text!r}')
    try:
        return key.strip(), tomllib.loads(f'value = {value}')['value']
    except tomllib.TOMLDecodeError:
        return key.strip(), value


def main(
    argv: list[str] | None = None,
    *,
    adapter: contract.AgentAdapter | None = None,
    root: Path | None = None,
) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--agent', type=Path, default=None, help='Path to agent settings TOML')
    parser.add_argument('--adapter', default=None, help='Optional adapter module[:attr] specification')
    parser.add_argument('--out-dir', type=Path, default=None, help='Output directory for strength check artifacts')
    parser.add_argument(
        '--set',
        type=_setting,
        action='append',
        default=[],
        dest='overrides',
        metavar='KEY=VALUE',
        help='Override a loop setting for this check; repeatable',
    )
    arguments = parser.parse_args(argv)
    overrides = dict(arguments.overrides)
    try:
        settings.reject_holdout_overrides(overrides)
        loaded = (
            settings.load(**overrides)
            if arguments.agent is None
            else settings.load(arguments.agent, **overrides)
        )
        if loaded.judge_slot is None:
            report = skipped_report(loaded.agent)
            print(json.dumps(to_dict(report), indent=2, allow_nan=False))
            return 0
        active = adapter or loop_paths.resolve_adapter(loaded, adapter_spec=arguments.adapter)
        if arguments.out_dir is not None:
            evaluation = check_strength(loaded, active, arguments.out_dir)
        else:
            active_root = root or Path.cwd()
            paths = loop_paths.agent_paths(active_root, loaded.name)
            with tempfile.TemporaryDirectory(prefix='loop-strength-') as tmp:
                out_dir = paths.artifacts_dir / Path(tmp).name if root is not None else Path(tmp)
                evaluation = check_strength(loaded, active, out_dir)
    except (OSError, LookupError, RuntimeError, ValueError, TypeError) as error:
        print(json.dumps({'error': str(error)}, indent=2, allow_nan=False), file=sys.stderr)
        return 2

    print(json.dumps(to_dict(evaluation.report), indent=2, allow_nan=False))
    if not evaluation.passed:
        print(f'Judge strength check failed: {evaluation.reason_text}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
