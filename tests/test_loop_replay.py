"""Offline replay of runs recorded in the current ledger schema, for an agent that is not the reviewer."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import socket
from types import SimpleNamespace

import pytest

from loop import __main__ as loop_cli, contract, decide, ledger, noise, paths as loop_paths, rounds, settings

BASE = '0' * 40
PATCH = 'diff --git a/h.py b/h.py\n'


def _block_sockets(monkeypatch: pytest.MonkeyPatch) -> None:
    class _BlockedSocket(socket.socket):
        def __init__(self, *args: object, **kwargs: object) -> None:
            raise AssertionError(f'Network sockets are blocked during offline replay: {args!r} {kwargs!r}')

    def _deny(*args: object, **kwargs: object) -> object:
        raise AssertionError(f'Network sockets are blocked during offline replay: {args!r} {kwargs!r}')

    monkeypatch.setattr(socket, 'socket', _BlockedSocket)
    monkeypatch.setattr(socket, 'create_connection', _deny)


def _write_generic_plugin(plugin_dir: Path) -> str:
    plugin_dir.mkdir(parents=True, exist_ok=True)
    (plugin_dir / 'replay_generic_adapter.py').write_text(
        'from pathlib import Path\n'
        'from loop import contract\n'
        'class GenericAdapter:\n'
        '    round_mode = "batch"\n'
        '    primary_metric_label = "pass rate"\n'
        '    def check_prerequisites(self, s): pass\n'
        '    def build_candidate(self, s, w, c, o): return contract.BuildResult(build_id=c, commit=c, harness_layout=s.harness.layout, artifacts=())\n'
        '    def validate_candidate(self, s, w, b, c, smoke_case=None): return contract.ValidationResult(accepted=True)\n'
        '    def run_round(self, s, b, cases, split, r, out_dir): return []\n'
        '    def score_trial_records(self, s, records, split):\n'
        '        m = s.primary_metric.name\n'
        '        by_r = {}\n'
        '        for rec in records: by_r.setdefault(rec.round_number, []).append(rec)\n'
        '        entries = []\n'
        '        round_scores = []\n'
        '        cases_map = {}\n'
        '        for rn, rs in sorted(by_r.items()):\n'
        '            rs_sorted = sorted(rs, key=lambda x: x.case_id)\n'
        '            vals = [float(r.metrics[m]) for r in rs_sorted if r.scored and r.metrics.get(m) is not None]\n'
        '            mean_v = sum(vals) / len(vals)\n'
        '            cost_v = sum(float(r.metrics["cost_per_case"]) for r in rs_sorted if r.scored) / len(vals)\n'
        '            sec_v = sum(float(r.metrics["seconds_per_case"]) for r in rs_sorted if r.scored) / len(vals)\n'
        '            round_scores.append(mean_v)\n'
        '            entries.append(contract.RoundEntry(\n'
        '                round_number=rn, job_id=f"{records[0].build_id}-r{rn}",\n'
        '                expected=len(rs_sorted), missing=0, evaluated=len(vals),\n'
        '                failed=len(rs_sorted)-len(vals), incomplete=0, completed_empty=0,\n'
        '                elapsed_seconds=sum(r.usage.seconds or 0.0 for r in rs_sorted),\n'
        '                cost_usd=sum(r.usage.cost_usd or 0.0 for r in rs_sorted),\n'
        '                cost_trials=len(rs_sorted), tokens=contract.TokenUsage(),\n'
        '                metrics={m: mean_v, "cost_per_case": cost_v, "seconds_per_case": sec_v},\n'
        '            ))\n'
        '            for rec in rs_sorted:\n'
        '                cases_map.setdefault(rec.case_id, []).append(dict(rec.metrics) if rec.scored else None)\n'
        '        return contract.RoundSummary(\n'
        '            schema_version="loop.round-summary.v1",\n'
        '            agent=s.name, split=split, build_id=records[0].build_id,\n'
        '            comparable_slots=s.comparable_slots(), corpus_version=s.splits.corpus_version,\n'
        '            rounds=tuple(entries),\n'
        '            scores={m: contract.MetricSpread(defined_rounds=len(round_scores), mean=sum(round_scores)/len(round_scores), stddev=0.0)},\n'
        '            cases={k: tuple(v) for k, v in sorted(cases_map.items())},\n'
        '        )\n'
        '    def fill_evidence_pack(self, s, records, summary, out_dir): raise NotImplementedError\n'
        '    def confirm(self, s, b, c, out_dir): return "confirmed"\n'
        '    def land_winner(self, s, r, i, p, c, sc, out_dir, *, dry_run=False): raise NotImplementedError\n'
        '    def usage_limit_patterns(self, s): return ()\n'
        'def get_adapter(s=None): return GenericAdapter()\n',
        encoding='utf-8',
    )
    return 'replay_generic_adapter:get_adapter'


def _write_generic_toml(tmp_path: Path) -> tuple[Path, Path]:
    climb_cases = ['c1', 'c2']
    check_cases = ['k1', 'k2']
    noise_path = tmp_path / 'toy-noise.json'
    noise_record = {
        'schema_version': contract.SCHEMA_VERSIONS['noise_record'],
        'agent': 'toy-replay',
        'measured_at': '2026-12-14T12:00:00Z',
        'corpus_version': 'toy-v1',
        'build_id': BASE,
        'cases': climb_cases,
        'cases_sha256': noise.cases_sha256(climb_cases),
        'comparable_slots': {'solver': {'model': 'toy-1'}},
        'rounds_measured': 2,
        'primary_metric': 'pass_rate',
        'sigma': 0.02,
        'recommended_rounds': 2,
        'accept_z': 2.0,
        'target_gain': 0.05,
        'accept_thresholds': {'1': 0.02 * 2.0 * (2 ** 0.5), '2': 0.04},
        'guard_margins': {'pass_rate_floor': 0.05},
        'canary_reference': None,
    }
    noise_path.write_text(json.dumps(noise_record), encoding='utf-8')
    toml_path = tmp_path / 'toy.toml'
    toml_path.write_text(
        f'''name = "toy-replay"
records_dataset = "existentialbirds/loop-runs-toy"
noise_record_path = {json.dumps(str(noise_path))}
stage_names = ["solve"]

[primary_metric]
name = "pass_rate"
direction = "maximize"
target_gain = 0.05

[[guards]]
name = "pass_rate_floor"
metric = "pass_rate"
direction = "maximize"
margin_kind = "noise_derived"

[[guards]]
name = "cost_per_case"
metric = "cost_per_case"
direction = "minimize"
margin_kind = "ratio"
margin_value = 1.25

[[guards]]
name = "seconds_per_case"
metric = "seconds_per_case"
direction = "minimize"
margin_kind = "ratio"
margin_value = 1.5

[slots.solver]
comparable = true
[slots.solver.config]
model = "toy-1"

[slots.proposer]
comparable = false
[slots.proposer.config]
cli = "codex"
model = "gpt-fake"
effort = "low"

[budgets]
rounds_max = 2
iteration_max_cost_usd_equiv = 50.0
iteration_max_wall_hours = 2.0
run_max_iterations = 5
run_max_cost_usd_equiv = 200.0
run_max_wall_hours = 10.0
plateau_iterations = 3
invalid_streak_stop = 3
limit_backoff_minutes = 5.0
max_unmerged_winners = 1
concurrency = 1
trial_retries = 0

[splits]
corpus_version = "toy-v1"
min_matched_fraction = 1.0
holdout_rounds = 1
holdout_max_uses = 5
baseline_max_age_days = 14.0
keep_rejected_jobs = 2
futility_stop = true
accept_z = 2.0
climb_cases = {json.dumps(climb_cases)}
check_cases = {json.dumps(check_cases)}

[harness]
layout = "in_repo_dir"
location = "harness"
baseline_commit = {json.dumps(BASE)}
editable_paths = ["harness/"]
protected_paths = ["tests/"]
max_diff_files = 3
max_diff_lines = 100
gate_timeout_seconds = 30
''',
        encoding='utf-8',
    )
    return toml_path, noise_path


def toy_agent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """The generic agent's settings and adapter, installed as a plug-in."""
    spec = _write_generic_plugin(tmp_path / 'plugins')
    monkeypatch.syspath_prepend(str(tmp_path / 'plugins'))
    toml, noise_path = _write_generic_toml(tmp_path)
    loaded = settings.load(toml)
    return SimpleNamespace(toml=toml, noise=noise_path, loaded=loaded, spec=spec,
                           adapter=loop_paths.resolve_adapter(loaded, adapter_spec=spec))


def write_rounds(toy: SimpleNamespace, folder: Path, build_id: str, split: contract.SplitName,
                 scores: list[tuple[float, float]]) -> Path:
    """Trial records and their summary for rounds of (pass rate, cost per case)."""
    time = '2026-12-14T12:00:00+00:00'
    records = [
        contract.TrialRecord(
            schema_version=contract.SCHEMA_VERSIONS['trial_record'],
            trial_id=f'{build_id}-r{number}-{case}',
            run_id='toy-run',
            iteration=0,
            round_number=number,
            stage=split,
            case_id=case,
            build_id=build_id,
            status='complete',
            scored=True,
            usage=contract.TrialUsage(cost_usd=cost, seconds=10.0),
            metrics={'pass_rate': score, 'cost_per_case': cost, 'seconds_per_case': 10.0},
            started_at=time,
            finished_at=time,
        )
        for number, (score, cost) in enumerate(scores, 1)
        for case in getattr(toy.loaded.splits, f'{split}_cases')
    ]
    for record in records:
        rounds.write_trial_record(folder, record)
    summary = toy.adapter.score_trial_records(toy.loaded.agent, records, split)
    return rounds.write_summary(folder, rounds._with_trial_refs(summary, records))


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def start_run(toy: SimpleNamespace, run_dir: Path, baseline: Path, noise_record: Path, **recorded: object) -> None:
    ledger.append(run_dir, 'run-start', {
        'settings': toy.loaded.effective() | recorded,
        'comparable_slots': toy.loaded.comparable_slots(),
        'suite_commit': 's' * 40,
        'baseline': {'commit': BASE, 'build_id': BASE},
        'baseline_commit': BASE,
        'baseline_summary_sha256': _sha(baseline),
        'noise_record_sha256': _sha(noise_record),
    }, agent=toy.loaded.name)


def add_iteration(toy: SimpleNamespace, run_dir: Path, n: int, verdict: str, *,
                  decided_under: settings.Settings | None = None, **stages: tuple[Path, Path]) -> None:
    """Record iteration ``n`` as the loop does, from each stage's (baseline, candidate) summaries."""
    scores = {}
    for stage, (baseline, candidate) in stages.items():
        decision = decide.decide(json.loads(baseline.read_text()), json.loads(candidate.read_text()), stage,
                                 decided_under or toy.loaded, primary_metric_label='pass rate')
        scores[stage] = {**decision, 'summary': str(candidate), 'summary_sha256': _sha(candidate),
                         'baseline_summary': str(baseline), 'baseline_summary_sha256': _sha(baseline)}
    ledger.append(run_dir, 'iteration', {
        'iteration': n,
        'verdict': {'verdict': verdict, 'reasons': list(decision['reasons'])},
        'candidate': {'commit': str(n) * 40, 'patch_id': 'a' * 40},
        'scores': scores,
    }, patch=PATCH, agent=toy.loaded.name)


def rechain(run_dir: Path, entries: list[dict]) -> None:
    """Write edited entries back with a valid hash chain."""
    prev: str | None = None
    lines: list[bytes] = []
    for entry in entries:
        lines.append(json.dumps(entry | {'prev_sha256': prev}, allow_nan=False).encode())
        prev = hashlib.sha256(lines[-1]).hexdigest()
    (run_dir / 'ledger.jsonl').write_bytes(b'\n'.join(lines) + b'\n')


def _replay(toy: SimpleNamespace, run_dir: Path, capsys: pytest.CaptureFixture[str]) -> tuple[int, dict, str]:
    code = loop_cli.main(['replay', '--agent', str(toy.toml), '--adapter', toy.spec, str(run_dir)])
    out, err = capsys.readouterr()
    return code, json.loads(out) if out else {}, err


def _verdicts(report: dict) -> list[str]:
    return [iteration['verdict'] for iteration in report['iterations']]


def test_replay_rescores_each_iteration_under_the_settings_in_force_at_the_time(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _block_sockets(monkeypatch)
    toy = toy_agent(tmp_path, monkeypatch)
    artifacts, run_dir = tmp_path / 'artifacts', tmp_path / 'runs/toy-run'
    base_climb = write_rounds(toy, artifacts / 'base-climb', BASE, 'climb', [(.5, 1.0)] * 2)
    base_check = write_rounds(toy, artifacts / 'base-check', BASE, 'check', [(.5, 1.0)] * 2)
    # Both candidates gain as much at 1.4 times the cost; the resume between them raises the limit from 1.25 to 1.5.
    first = write_rounds(toy, artifacts / 'it1-climb', '1' * 40, 'climb', [(.75, 1.4)] * 2)
    second = write_rounds(toy, artifacts / 'it2-climb', '2' * 40, 'climb', [(.75, 1.4)] * 2)
    second_check = write_rounds(toy, artifacts / 'it2-check', '2' * 40, 'check', [(.7, 1.4)] * 2)
    start_run(toy, run_dir, base_climb, toy.noise)
    add_iteration(toy, run_dir, 1, 'rejected', climb=(base_climb, first))
    add_iteration(toy, run_dir, 2, 'accepted-on-dev', climb=(base_climb, second), check=(base_check, second_check),
                  decided_under=settings.apply_recorded(toy.loaded, {'max_cost_ratio': 1.5}))
    entries = ledger.read(run_dir)
    for hour, entry in zip((1, 2, 4), entries, strict=True):
        entry['time'] = f'2026-12-14T0{hour}:00:00+00:00'
    rechain(run_dir, entries)
    (run_dir / 'resumes.jsonl').write_text(json.dumps({
        'time': '2026-12-14T03:00:00+00:00', 'suite_commit': 's' * 40, 'overrides': {'max_cost_ratio': 1.5}}) + '\n')

    code, report, err = _replay(toy, run_dir, capsys)
    assert code == 0, err
    assert _verdicts(report) == ['rejected', 'accepted-on-dev']

    # A summary that is not the recorded file is refused, even when it says the same.
    written = second.read_bytes()
    second.write_bytes(written + b'\n')
    code, _, err = _replay(toy, run_dir, capsys)
    assert code == 1 and 'iteration 2 climb candidate summary SHA-256 mismatch' in err
    second.write_bytes(written)

    # A changed trial record no longer adds up to its summary.
    trial_file = artifacts / 'it2-climb/trials/round-1/c1.json'
    trial = json.loads(trial_file.read_text())
    trial['metrics']['pass_rate'] = 0.99
    trial_file.write_text(json.dumps(trial))
    code, _, err = _replay(toy, run_dir, capsys)
    assert code == 1 and 'Recomputed summary disagrees' in err


def test_replay_reads_the_runs_own_noise_record_when_the_configured_one_is_gone(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _block_sockets(monkeypatch)
    toy = toy_agent(tmp_path, monkeypatch)
    run_dir = tmp_path / 'runs/toy-run'
    baseline = write_rounds(toy, run_dir / 'artifacts/base-climb', BASE, 'climb', [(.5, 1.0)] * 2)
    candidate = write_rounds(toy, run_dir / 'artifacts/it1-climb', '1' * 40, 'climb', [(.4, 1.0)])
    gone = '.cache/loop/toy-replay/noise-live.json'
    start_run(toy, run_dir, baseline, toy.noise, noise_record_path=gone)
    add_iteration(toy, run_dir, 1, 'rejected', climb=(baseline, candidate))
    pulled = run_dir / 'noise.json'
    toy.noise.rename(pulled)
    toy.toml.write_text(toy.toml.read_text().replace(str(toy.noise), gone))

    code, report, err = _replay(toy, run_dir, capsys)
    assert code == 0, err
    assert report['noise_record'] == str(pulled) and _verdicts(report) == ['rejected']

    # A run-start that recorded only the path still finds the measured values there.
    entries = ledger.read(run_dir)
    recorded = entries[0]['payload']['settings']
    entries[0]['payload']['settings'] = {'noise_record_path': gone}
    rechain(run_dir, entries)
    code, report, err = _replay(toy, run_dir, capsys)
    assert code == 0, err
    assert _verdicts(report) == ['rejected']

    # A noise value recorded at the start is used before the record's own.
    entries[0]['payload']['settings'] = recorded | {'sigma': 0.25}
    rechain(run_dir, entries)
    code, _, err = _replay(toy, run_dir, capsys)
    assert code == 1 and 'Iteration 1 climb reasons mismatch' in err

    pulled.write_text(pulled.read_text().replace('"sigma": 0.02', '"sigma": 0.03'))
    code, _, err = _replay(toy, run_dir, capsys)
    assert code == 1 and 'Noise record SHA-256 mismatch' in err
