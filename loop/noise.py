"""Measure run-to-run baseline variance and manage ``loop.noise-record.v1`` records (#779).

    .venv/bin/python -m loop noise --agent adapters/review/agent.toml [--rounds N]

Runs ``N`` rounds of the configured baseline on ``splits.climb_cases`` through the
agent's adapter, derives ``sigma`` (with a binomial floor for rates or a Poisson floor
for counts when observed spread is zero), ``recommended_rounds``, ``accept_thresholds``
for ``R = 1..rounds_max``, and margins for every ``noise_derived`` guard, and writes
the canonical ``loop.noise-record.v1`` record at ``noise_record_path``.

Core loop modules import nothing from ``benchmarks/`` or ``adapters/``.
"""
from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
from dataclasses import asdict
from datetime import datetime, timezone
import hashlib
import json
import math
from pathlib import Path
import statistics
import sys
from typing import Any

from loop import contract, decide, paths as loop_paths, rounds, settings, slots

ROOT = Path(__file__).resolve().parents[1]

_RATE_TOKENS = ('rate', 'precision', 'recall', 'f1', 'accuracy', 'fraction', 'ratio', 'score', 'pass')
_COUNT_TOKENS = ('count', 'unfinished', 'failed', 'incomplete', 'missing', 'errors', 'failures', 'omitted')


def chi2_lower(probability: float, df: int) -> float:
    """The chi-square quantile with ``probability`` below it, by bisection on its CDF."""

    def cdf(x: float) -> float:
        a, z = df / 2, x / 2
        term = total = 1 / a
        n = 0
        while n < z or term > total * 1e-17:
            n += 1
            term *= z / (a + n)
            total += term
        return min(1.0, total * math.exp(-z + a * math.log(z) - math.lgamma(a)))

    low, high = 1e-12, df + 10 * math.sqrt(2 * df) + 10
    for _ in range(200):
        middle = (low + high) / 2
        low, high = (middle, high) if cdf(middle) < probability else (low, middle)
    return (low + high) / 2


def spread(values: Sequence[float]) -> dict[str, Any]:
    """Mean, sample SD, and its one-sided 80% upper bound."""
    clean = [float(v) for v in values]
    n = len(clean)
    if n < 2:
        return dict(n=n, mean=statistics.fmean(clean) if clean else None, sd=None, sd_upper=None)
    sd = statistics.stdev(clean)
    return dict(
        n=n,
        mean=statistics.fmean(clean),
        sd=sd,
        sd_upper=sd * math.sqrt((n - 1) / chi2_lower(0.2, n - 1)),
    )


def cases_sha256(cases: Sequence[str]) -> str:
    """Canonical SHA-256 hex digest of the ordered case list."""
    payload = json.dumps(list(cases), separators=(',', ':'), allow_nan=False).encode('utf-8')
    return hashlib.sha256(payload).hexdigest()


def resolve_record_path(
    loaded: settings.Settings | contract.AgentSettings,
    *,
    root: Path | None = None,
) -> Path:
    """Resolve the target path for writing or locating ``noise_record_path``."""
    raw = loaded.noise_record_path
    if not raw:
        raise ValueError('Agent setting noise_record_path must be non-empty')
    target = Path(raw)
    if target.is_absolute():
        return target
    active_root = Path(root) if root is not None else ROOT
    config_dir = loaded.path.parent if isinstance(loaded, settings.Settings) else active_root
    if (config_dir / target).exists():
        return config_dir / target
    if (active_root / target).exists():
        return active_root / target
    if target.parent != Path('.') and (active_root / target.parent).is_dir():
        return active_root / target
    if isinstance(loaded, settings.Settings):
        return config_dir / target
    return active_root / target


def find_record_path(
    loaded: settings.Settings | contract.AgentSettings,
    *,
    root: Path | None = None,
) -> Path | None:
    """Find an existing noise record file matching ``noise_record_path``, or return ``None``."""
    raw = loaded.noise_record_path
    if not raw:
        return None
    target = Path(raw)
    if target.is_absolute():
        return target if target.is_file() else None
    active_root = Path(root) if root is not None else ROOT
    candidates: list[Path] = []
    if isinstance(loaded, settings.Settings):
        candidates.append(loaded.path.parent / target)
    candidates.extend([active_root / target, target, settings.ROOT / target])
    seen: set[Path] = set()
    for candidate in candidates:
        resolved = candidate.resolve()
        if resolved in seen:
            continue
        seen.add(resolved)
        if candidate.is_file():
            return candidate
    return None


def _validate_record_structure(record: Mapping[str, Any], source: str = 'noise record') -> dict[str, Any]:
    if not isinstance(record, Mapping):
        raise LookupError(f'{source} must be a JSON object')
    data = dict(record)
    expected_version = contract.SCHEMA_VERSIONS['noise_record']
    if data.get('schema_version') != expected_version:
        raise LookupError(
            f'{source} has schema_version {data.get("schema_version")!r}, expected {expected_version!r}'
        )
    try:
        from jsonschema import (  # type: ignore[import-untyped]
            Draft202012Validator,
            FormatChecker,
            ValidationError as JsonSchemaValidationError,
        )
    except ModuleNotFoundError:
        required = {
            'schema_version',
            'agent',
            'measured_at',
            'corpus_version',
            'build_id',
            'cases',
            'comparable_slots',
            'rounds_measured',
            'primary_metric',
            'sigma',
            'recommended_rounds',
            'accept_z',
            'target_gain',
            'accept_thresholds',
            'guard_margins',
            'canary_reference',
        }
        missing = sorted(required - set(data))
        if missing:
            raise LookupError(f'{source} is missing required fields: {missing}')
    else:
        schema = contract.load_schema('noise_record')
        try:
            Draft202012Validator(schema, format_checker=FormatChecker()).validate(data)
        except JsonSchemaValidationError as error:
            raise LookupError(f'{source} failed schema validation: {error.message}') from None
    return data


def verify_record(
    loaded: settings.Settings,
    *,
    root: Path | None = None,
) -> tuple[Path, dict[str, Any]]:
    """Load ``loaded.noise_record_path`` and verify provenance matches ``loaded``.

    Raises ``LookupError`` naming the difference when missing, malformed, or stale.
    """
    path = find_record_path(loaded, root=root)
    if path is None:
        expected = resolve_record_path(loaded, root=root)
        raise LookupError(
            f'Missing noise record at {expected} (noise_record_path={loaded.noise_record_path!r}); '
            f'measure it with: python -m loop noise --agent {loaded.path}'
        )
    try:
        raw = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError) as error:
        raise LookupError(f'Unreadable noise record at {path}: {error}') from None

    record = _validate_record_structure(raw, f'Noise record {path}')

    if record['agent'] != loaded.name:
        raise LookupError(
            f'Noise record {path} is for agent {record["agent"]!r}, not configured {loaded.name!r}'
        )

    configured_slots = loaded.comparable_slots()
    recorded_slots = record.get('comparable_slots')
    if not isinstance(recorded_slots, Mapping):
        raise LookupError(f'Noise record {path} has invalid comparable_slots: {recorded_slots!r}')
    try:
        slots.check_comparable(
            recorded_slots,
            configured_slots,
            f'Noise record {path}',
            judge_role=loaded.judge_slot,
        )
    except ValueError as error:
        raise LookupError(str(error)) from None
    if set(recorded_slots) != set(configured_slots):
        raise LookupError(
            f'Noise record {path} comparable_slots {sorted(recorded_slots)} differ from '
            f'configured {sorted(configured_slots)}'
        )

    if record['corpus_version'] != loaded.splits.corpus_version:
        raise LookupError(
            f'Noise record {path} has corpus_version {record["corpus_version"]!r}, '
            f'not configured {loaded.splits.corpus_version!r}'
        )

    configured_cases = list(loaded.splits.climb_cases)
    expected_hash = cases_sha256(configured_cases)
    recorded_hash = record.get('cases_sha256')
    if recorded_hash is not None and recorded_hash != expected_hash:
        raise LookupError(
            f'Noise record {path} case list SHA-256 {recorded_hash} differs from '
            f'configured climb_cases SHA-256 {expected_hash}'
        )
    if list(record['cases']) != configured_cases:
        raise LookupError(
            f'Noise record {path} case list differs from configured climb_cases '
            f'(expected SHA-256 {expected_hash})'
        )

    if record['primary_metric'] != loaded.primary_metric.name:
        raise LookupError(
            f'Noise record {path} measured primary_metric {record["primary_metric"]!r}, '
            f'not configured {loaded.primary_metric.name!r}'
        )

    if float(record['sigma']) <= 0.0 or int(record['recommended_rounds']) < 1:
        raise LookupError(f'Noise record {path} must have positive sigma and recommended_rounds')

    margins = record['guard_margins']
    for guard in loaded.guards:
        if guard.margin_kind != 'noise_derived':
            continue
        keys = tuple(k for k in (guard.name, guard.noise_key) if k is not None)
        if not any(k in margins for k in keys):
            raise LookupError(
                f'Noise record {path} lacks guard_margins entry for noise_derived guard {guard.name!r}'
            )

    return path, record


def _infer_metric_kind(
    metric_name: str,
    values: Sequence[float],
    *,
    explicit_kind: str | None = None,
    trial_values: Sequence[float] = (),
    is_primary: bool = False,
    target_gain: float | None = None,
) -> str:
    if explicit_kind in ('rate', 'count'):
        return explicit_kind
    observed = [*values, *trial_values]
    if any(v < 0.0 or v > 1.0 for v in observed):
        return 'count'
    if any(v != int(v) for v in observed):
        return 'rate'
    lower = metric_name.lower()
    if any(tok in lower for tok in _COUNT_TOKENS) and not any(tok in lower for tok in ('rate', 'fraction', 'ratio')):
        return 'count'
    if any(tok in lower for tok in _RATE_TOKENS):
        return 'rate'
    if is_primary and target_gain is not None and 0.0 < target_gain < 1.0:
        return 'rate'
    if trial_values and len(trial_values) > len(values):
        return 'rate'
    return 'count'


def binomial_floor(mean_rate: float, n_cases: float) -> float:
    """Non-zero binomial SE floor for a rate metric over ``n_cases`` trials per round."""
    n_eff = max(float(n_cases), 1.0)
    if 0.0 < mean_rate < 1.0:
        return math.sqrt(mean_rate * (1.0 - mean_rate) / n_eff)
    # Boundary (0.0 or 1.0 across all rounds): Laplace-smoothed p ensures a positive floor.
    p_smooth = 1.0 / (n_eff + 2.0)
    return math.sqrt(p_smooth * (1.0 - p_smooth) / n_eff)


def poisson_floor(mean_count: float, n_cases: float, *, per_case: bool = False) -> float:
    """Non-zero Poisson SD floor of at least one event per round."""
    if per_case:
        n_eff = max(float(n_cases), 1.0)
        return math.sqrt(max(float(mean_count) * n_eff, 1.0)) / n_eff
    return math.sqrt(max(float(mean_count), 1.0))


def _is_zero_spread(sp: Mapping[str, Any]) -> bool:
    sd_upper = sp.get('sd_upper')
    if sd_upper is None:
        return True
    mean = abs(float(sp['mean'])) if sp.get('mean') is not None else 0.0
    return float(sd_upper) <= 1e-12 * max(1.0, mean)


def _baseline_build_result(
    adapter: contract.AgentAdapter,
    loaded: settings.Settings,
) -> contract.BuildResult:
    hook = getattr(adapter, 'baseline_build', None)
    if callable(hook):
        built = hook(loaded.agent)
        if isinstance(built, contract.BuildResult):
            return built
    return contract.BuildResult(
        build_id=loaded.harness.baseline_commit,
        commit=loaded.harness.baseline_commit,
        harness_layout=loaded.agent.harness.layout,
        artifacts=(),
    )


def _round_metrics_from_summary(
    summary_dict: Mapping[str, Any],
    cases: Sequence[str],
    required_metrics: set[str],
    *,
    agent_name: str,
    scorer: decide.Scorer | None = None,
) -> list[dict[str, float | None]]:
    raw_rounds = summary_dict.get('rounds') or ()
    if raw_rounds and all(isinstance(entry, Mapping) and isinstance(entry.get('metrics'), Mapping) for entry in raw_rounds):
        present = set().union(*(entry['metrics'].keys() for entry in raw_rounds))
        if required_metrics <= present and scorer is None:
            return [
                {str(k): None if v is None else float(v) for k, v in entry['metrics'].items()}
                for entry in raw_rounds
            ]
    if scorer is not None:
        return scorer(summary_dict, cases)
    adapter = decide._load_adapter_metrics(agent_name)
    if adapter is not None and hasattr(adapter, 'side_rounds'):
        scored: list[dict[str, float | None]] = adapter.side_rounds(summary_dict, cases)
        return scored
    if raw_rounds and all(isinstance(entry, Mapping) and isinstance(entry.get('metrics'), Mapping) for entry in raw_rounds):
        return [
            {str(k): None if v is None else float(v) for k, v in entry['metrics'].items()}
            for entry in raw_rounds
        ]
    raise ValueError('Summary rounds do not include metrics and no scorer is available')


def derive_from_summary(
    summary: contract.RoundSummary | Mapping[str, Any],
    loaded: settings.Settings,
    *,
    build_id: str | None = None,
    measured_at: str | None = None,
    records: Sequence[contract.TrialRecord] = (),
    scorer: decide.Scorer | None = None,
    metric_kinds: Mapping[str, str] | None = None,
    canary_reference: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Derive a ``loop.noise-record.v1`` record from baseline rounds on ``climb_cases``."""
    summary_dict = asdict(summary) if not isinstance(summary, Mapping) else dict(summary)
    rounds_list = summary_dict.get('rounds') or ()
    rounds_measured = len(rounds_list)
    if rounds_measured < 2:
        raise ValueError(f'Noise measurement requires at least 2 rounds, got {rounds_measured}')

    cases = tuple(loaded.splits.climb_cases)
    primary_name = loaded.primary_metric.name
    noise_guards = [g for g in loaded.guards if g.margin_kind == 'noise_derived']
    required_metrics = {primary_name, *(g.metric for g in noise_guards)}

    per_round = _round_metrics_from_summary(
        summary_dict,
        cases,
        required_metrics,
        agent_name=loaded.name,
        scorer=scorer,
    )
    all_metric_names = list(dict.fromkeys([
        primary_name,
        *(g.metric for g in noise_guards),
        *(k for entry in per_round for k in entry),
    ]))

    eval_counts = [
        int(entry['evaluated'])
        for entry in rounds_list
        if isinstance(entry, Mapping) and entry.get('evaluated') is not None and int(entry['evaluated']) > 0
    ]
    n_cases = statistics.fmean(eval_counts) if eval_counts else float(len(cases))

    trial_values_by_metric: dict[str, list[float]] = {}
    for rec in records:
        if not rec.scored:
            continue
        for mname, mval in rec.metrics.items():
            if mval is not None:
                trial_values_by_metric.setdefault(str(mname), []).append(float(mval))

    spreads: dict[str, dict[str, Any]] = {}
    values_by_metric: dict[str, list[float]] = {}
    for mname in all_metric_names:
        vals = [float(entry[mname]) for entry in per_round if entry.get(mname) is not None]
        if vals:
            spreads[mname] = spread(vals)
            values_by_metric[mname] = vals

    if primary_name not in spreads or spreads[primary_name]['mean'] is None:
        raise ValueError(f'Primary metric {primary_name!r} has no scored round values')

    primary_vals = values_by_metric[primary_name]
    primary_sp = spreads[primary_name]
    primary_kind = _infer_metric_kind(
        primary_name,
        primary_vals,
        explicit_kind=(metric_kinds or {}).get(primary_name),
        trial_values=trial_values_by_metric.get(primary_name, ()),
        is_primary=True,
        target_gain=loaded.primary_metric.target_gain,
    )
    if _is_zero_spread(primary_sp):
        sigma = (
            binomial_floor(float(primary_sp['mean']), n_cases)
            if primary_kind == 'rate'
            else poisson_floor(float(primary_sp['mean']), n_cases, per_case='per_case' in primary_name.lower())
        )
    else:
        sigma = float(primary_sp['sd_upper'])

    z = float(loaded.splits.accept_z)
    target = float(loaded.primary_metric.target_gain)
    rounds_max = int(loaded.budgets.rounds_max)

    def _threshold(sd: float, r: int) -> float:
        return z * sd * math.sqrt(2.0 / r)

    recommended_rounds = next(
        (r for r in range(1, rounds_max + 1) if _threshold(sigma, r) <= target),
        rounds_max,
    )
    accept_thresholds = {str(r): _threshold(sigma, r) for r in range(1, rounds_max + 1)}

    raw_guard_margins: dict[str, float] = {}
    for g in noise_guards:
        mname = g.metric
        if mname not in spreads or spreads[mname]['mean'] is None:
            raise ValueError(f'Guard metric {mname!r} for guard {g.name!r} has no scored round values')
        g_vals = values_by_metric[mname]
        g_sp = spreads[mname]
        g_kind = _infer_metric_kind(
            mname,
            g_vals,
            explicit_kind=(metric_kinds or {}).get(mname),
            trial_values=trial_values_by_metric.get(mname, ()),
        )
        if g_kind == 'count':
            floor = poisson_floor(float(g_sp['mean']), n_cases, per_case='per_case' in mname.lower())
            g_sd = max(float(g_sp['sd_upper'] or 0.0), floor)
        else:
            g_sd = (
                binomial_floor(float(g_sp['mean']), n_cases)
                if _is_zero_spread(g_sp)
                else float(g_sp['sd_upper'])
            )
        raw_guard_margins[g.name] = _threshold(g_sd, recommended_rounds)

    # Guards sharing a noise_key (such as grounded/augmented precision) share the widest margin.
    grouped_by_key: dict[str, float] = {}
    for g in noise_guards:
        if g.noise_key:
            prev = grouped_by_key.get(g.noise_key)
            val = raw_guard_margins[g.name]
            grouped_by_key[g.noise_key] = val if prev is None else max(prev, val)
    guard_margins: dict[str, float] = {
        g.name: grouped_by_key[g.noise_key] if g.noise_key else raw_guard_margins[g.name]
        for g in noise_guards
    }

    resolved_build = str(build_id or summary_dict.get('build_id') or loaded.harness.baseline_commit)
    timestamp = measured_at or datetime.now(timezone.utc).isoformat(timespec='seconds').replace('+00:00', 'Z')
    record = contract.NoiseRecord(
        schema_version=contract.SCHEMA_VERSIONS['noise_record'],
        agent=loaded.name,
        measured_at=timestamp,
        corpus_version=loaded.splits.corpus_version,
        build_id=resolved_build,
        cases=cases,
        comparable_slots=loaded.comparable_slots(),
        rounds_measured=rounds_measured,
        primary_metric=primary_name,
        sigma=sigma,
        recommended_rounds=recommended_rounds,
        accept_z=z,
        target_gain=target,
        accept_thresholds=accept_thresholds,
        guard_margins=guard_margins,
        canary_reference=dict(canary_reference) if canary_reference is not None else None,
        cases_sha256=cases_sha256(cases),
        spreads=spreads,
    )
    payload = asdict(record)
    payload['cases'] = list(record.cases)
    return _validate_record_structure(payload, 'derived noise record')


def register_record(
    record: Mapping[str, Any] | contract.NoiseRecord,
    loaded: settings.Settings,
    *,
    output_path: Path | None = None,
    root: Path | None = None,
) -> Path:
    """Validate an externally measured/converted ``loop.noise-record.v1`` and write it for ``loaded``."""
    raw = asdict(record) if isinstance(record, contract.NoiseRecord) else dict(record)
    if isinstance(raw.get('cases'), tuple):
        raw['cases'] = list(raw['cases'])
    if 'cases_sha256' not in raw or raw['cases_sha256'] is None:
        if isinstance(raw.get('cases'), list):
            raw['cases_sha256'] = cases_sha256(raw['cases'])
    validated = _validate_record_structure(raw, 'registered noise record')
    target = Path(output_path) if output_path is not None else resolve_record_path(loaded, root=root)
    rounds._write(target, validated)
    return target


def measure(
    loaded: settings.Settings,
    *,
    adapter: contract.AgentAdapter | None = None,
    adapter_spec: str | None = None,
    rounds_count: int | None = None,
    output_path: Path | None = None,
    root: Path | None = None,
    name: str | None = None,
) -> dict[str, Any]:
    """Run ``rounds_count`` baseline rounds on ``climb_cases`` and write ``noise_record_path``."""
    active_root = Path(root) if root is not None else ROOT
    planned = loaded.budgets.rounds_max if rounds_count is None else int(rounds_count)
    if planned < 2:
        raise ValueError(f'--rounds must be >= 2 to measure noise spread, got {planned}')
    active = adapter or loop_paths.resolve_adapter(loaded, adapter_spec=adapter_spec)
    active.check_prerequisites(loaded.agent)
    base_build = _baseline_build_result(active, loaded)
    agent_paths = loop_paths.agent_paths(active_root, loaded.name)
    eval_name = name or f'noise-{datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")}'
    sched = rounds.schedule_rounds(
        active,
        loaded,
        base_build,
        loaded.splits.climb_cases,
        'climb',
        planned,
        agent_paths.artifacts_dir,
        name=eval_name,
        run_id=eval_name,
        iteration=0,
        stage='noise',
    )
    if sched.status != 'finished' or sched.summary is None:
        raise RuntimeError(sched.stop_detail or f'Noise measurement in {eval_name} did not finish')

    metric_kinds = getattr(active, 'metric_kinds', None)
    record = derive_from_summary(
        sched.summary,
        loaded,
        build_id=base_build.build_id,
        records=sched.trial_records,
        metric_kinds=metric_kinds if isinstance(metric_kinds, Mapping) else None,
    )
    register_record(record, loaded, output_path=output_path, root=active_root)
    return record


def main(
    argv: list[str] | None = None,
    *,
    adapter: contract.AgentAdapter | None = None,
    root: Path | None = None,
) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--agent', type=Path, default=None, help='Path to agent settings TOML')
    parser.add_argument('--rounds', type=int, default=None, help='Number of baseline rounds to run (default: rounds_max)')
    parser.add_argument('--adapter', default=None, help='Optional adapter module[:attr] specification')
    parser.add_argument('--output', type=Path, default=None, help='Output path (default: noise_record_path)')
    parser.add_argument('--name', default=None, help='Artifacts evaluation directory name')
    arguments = parser.parse_args(argv)
    try:
        loaded = settings.load() if arguments.agent is None else settings.load(arguments.agent)
        record = measure(
            loaded,
            adapter=adapter,
            adapter_spec=arguments.adapter,
            rounds_count=arguments.rounds,
            output_path=arguments.output,
            root=root,
            name=arguments.name,
        )
    except (OSError, LookupError, RuntimeError, ValueError, TypeError) as error:
        print(error, file=sys.stderr)
        return 2
    print(json.dumps(record, indent=2, allow_nan=False))
    return 0


if __name__ == '__main__':
    sys.exit(main())
