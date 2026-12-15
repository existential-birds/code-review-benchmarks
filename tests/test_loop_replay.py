"""Generic Schema 2 replay tests, import isolation, and unit checks (#777)."""
from __future__ import annotations

import ast
import hashlib
import json
from pathlib import Path
import socket
import subprocess
import sys

import pytest

from loop import __main__ as loop_cli, contract, decide, ledger, noise, paths as loop_paths, rounds, settings

ROOT = Path(__file__).resolve().parents[1]


def _block_sockets(monkeypatch: pytest.MonkeyPatch) -> None:
    class _BlockedSocket(socket.socket):
        def __init__(self, *args: object, **kwargs: object) -> None:
            raise AssertionError(f'Network sockets are blocked during offline replay: {args!r} {kwargs!r}')

    def _deny(*args: object, **kwargs: object) -> object:
        raise AssertionError(f'Network sockets are blocked during offline replay: {args!r} {kwargs!r}')

    monkeypatch.setattr(socket, 'socket', _BlockedSocket)
    monkeypatch.setattr(socket, 'create_connection', _deny)


def test_loop_replay_has_no_benchmarks_or_adapters_imports() -> None:
    replay_path = ROOT / 'loop/replay.py'
    tree = ast.parse(replay_path.read_text(encoding='utf-8'), filename=str(replay_path))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith(('benchmarks', 'adapters')), alias.name
        elif isinstance(node, ast.ImportFrom) and node.module:
            assert not node.module.startswith(('benchmarks', 'adapters')), node.module

    proc = subprocess.run(
        [
            sys.executable,
            '-c',
            'import importlib, sys; importlib.import_module("loop.replay"); '
            'bad = [k for k in sys.modules if k == "benchmarks" or k.startswith("benchmarks.") '
            'or k == "adapters" or k.startswith("adapters.")]; '
            'assert not bad, bad',
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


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


def _write_generic_toml(tmp_path: Path, *, base_commit: str) -> tuple[Path, Path]:
    climb_cases = ['c1', 'c2']
    check_cases = ['k1', 'k2']
    noise_path = tmp_path / 'toy-noise.json'
    noise_record = {
        'schema_version': contract.SCHEMA_VERSIONS['noise_record'],
        'agent': 'toy-replay',
        'measured_at': '2026-12-14T12:00:00Z',
        'corpus_version': 'toy-v1',
        'build_id': base_commit,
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
baseline_commit = {json.dumps(base_commit)}
editable_paths = ["harness/"]
protected_paths = ["tests/"]
max_diff_files = 3
max_diff_lines = 100
gate_timeout_seconds = 30
''',
        encoding='utf-8',
    )
    return toml_path, noise_path


def _write_records_and_summary(
    adapter: object,
    loaded: settings.Settings,
    eval_dir: Path,
    *,
    run_id: str,
    iteration: int,
    build_id: str,
    split: contract.SplitName,
    cases: list[str],
    rounds_scores: list[tuple[float, float, float]],
) -> tuple[Path, str]:
    records: list[contract.TrialRecord] = []
    ts = '2026-12-14T12:00:00+00:00'
    for r_num, (score, cost, sec) in enumerate(rounds_scores, 1):
        for case_id in cases:
            rec = contract.TrialRecord(
                schema_version=contract.SCHEMA_VERSIONS['trial_record'],
                trial_id=f'{build_id}-r{r_num}-{case_id}',
                run_id=run_id,
                iteration=iteration,
                round_number=r_num,
                stage=split,
                case_id=case_id,
                build_id=build_id,
                status='complete',
                scored=True,
                usage=contract.TrialUsage(cost_usd=cost, seconds=sec),
                metrics={'pass_rate': score, 'cost_per_case': cost, 'seconds_per_case': sec},
                started_at=ts,
                finished_at=ts,
            )
            rounds.write_trial_record(eval_dir, rec)
            records.append(rec)
    summary_obj = adapter.score_trial_records(loaded.agent, records, split)  # type: ignore[attr-defined]
    enriched = rounds._with_trial_refs(summary_obj, records)
    summary_path = rounds.write_summary(eval_dir, enriched)
    return summary_path, hashlib.sha256(summary_path.read_bytes()).hexdigest()


def test_schema2_replay_via_generic_adapter_with_resumes_and_tamper_checks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _block_sockets(monkeypatch)
    plugin_dir = tmp_path / 'plugins'
    adapter_spec = _write_generic_plugin(plugin_dir)
    monkeypatch.syspath_prepend(str(plugin_dir))

    base_commit = '0' * 40
    toml_path, noise_path = _write_generic_toml(tmp_path, base_commit=base_commit)
    loaded = settings.load(toml_path)
    adapter = loop_paths.resolve_adapter(loaded, adapter_spec=adapter_spec)

    runs_dir = tmp_path / 'runs'
    run_name = 'toy-run-1'
    run_dir = runs_dir / run_name
    artifacts = tmp_path / 'artifacts'

    base_climb_path, base_climb_sha = _write_records_and_summary(
        adapter, loaded, artifacts / 'base-climb',
        run_id=run_name, iteration=0, build_id=base_commit, split='climb',
        cases=['c1', 'c2'], rounds_scores=[(0.50, 1.0, 10.0), (0.50, 1.0, 10.0)],
    )
    base_check_path, base_check_sha = _write_records_and_summary(
        adapter, loaded, artifacts / 'base-check',
        run_id=run_name, iteration=0, build_id=base_commit, split='check',
        cases=['k1', 'k2'], rounds_scores=[(0.50, 1.0, 10.0), (0.50, 1.0, 10.0)],
    )

    # Iter 1: early-stop reject on round 1
    it1_path, it1_sha = _write_records_and_summary(
        adapter, loaded, artifacts / 'it1-climb',
        run_id=run_name, iteration=1, build_id='1' * 40, split='climb',
        cases=['c1', 'c2'], rounds_scores=[(0.40, 1.0, 10.0)],
    )
    it1_dec = decide.decide(
        json.loads(base_climb_path.read_text()),
        json.loads(it1_path.read_text()),
        'climb',
        loaded,
        scorer=None,
        primary_metric_label='pass rate',
    )
    assert it1_dec['verdict'] == 'reject'

    # Iter 2: after resume overrides max_cost_ratio=1.5, cost=1.40 passes!
    resumed_loaded = settings.apply_recorded(loaded, {'max_cost_ratio': 1.5})
    it2_climb_path, it2_climb_sha = _write_records_and_summary(
        adapter, loaded, artifacts / 'it2-climb',
        run_id=run_name, iteration=2, build_id='2' * 40, split='climb',
        cases=['c1', 'c2'], rounds_scores=[(0.75, 1.4, 10.0), (0.75, 1.4, 10.0)],
    )
    it2_check_path, it2_check_sha = _write_records_and_summary(
        adapter, loaded, artifacts / 'it2-check',
        run_id=run_name, iteration=2, build_id='2' * 40, split='check',
        cases=['k1', 'k2'], rounds_scores=[(0.70, 1.4, 10.0), (0.70, 1.4, 10.0)],
    )
    it2_climb_dec = decide.decide(
        json.loads(base_climb_path.read_text()),
        json.loads(it2_climb_path.read_text()),
        'climb',
        resumed_loaded,
        primary_metric_label='pass rate',
    )
    it2_check_dec = decide.decide(
        json.loads(base_check_path.read_text()),
        json.loads(it2_check_path.read_text()),
        'check',
        resumed_loaded,
        primary_metric_label='pass rate',
    )
    assert it2_climb_dec['verdict'] == 'accept' and it2_check_dec['verdict'] == 'accept'

    ledger.append(
        run_name,
        'run-start',
        {
            'settings': loaded.effective(),
            'comparable_slots': loaded.comparable_slots(),
            'suite_commit': 's' * 40,
            'baseline': {'commit': base_commit, 'build_id': base_commit},
            'baseline_commit': base_commit,
            'baseline_summary_sha256': base_climb_sha,
            'noise_record_sha256': hashlib.sha256(noise_path.read_bytes()).hexdigest(),
        },
        runs_dir=runs_dir,
        agent='toy-replay',
    )
    ledger.append(
        run_name,
        'iteration',
        {
            'iteration': 1,
            'verdict': {'verdict': 'rejected', 'reasons': list(it1_dec['reasons'])},
            'candidate': {'commit': '1' * 40, 'patch_id': 'a' * 40},
            'scores': {
                'climb': {
                    **it1_dec,
                    'summary': str(it1_path),
                    'summary_sha256': it1_sha,
                    'baseline_summary': str(base_climb_path),
                    'baseline_summary_sha256': base_climb_sha,
                },
            },
        },
        patch='diff --git a/h.py b/h.py\n',
        runs_dir=runs_dir,
        agent='toy-replay',
    )
    # Write resume entry timed after iteration 1 and before iteration 2
    (run_dir / 'resumes.jsonl').write_text(
        json.dumps({'time': '2099-01-01T00:00:00+00:00', 'suite_commit': 's' * 40, 'overrides': {'max_cost_ratio': 1.5}})
        + '\n',
        encoding='utf-8',
    )
    # Ensure iteration 2 timestamp is >= resume time? Actually ledger.append uses now(); let's use past resume time!
    (run_dir / 'resumes.jsonl').write_text(
        json.dumps({'time': '2020-01-01T00:00:00+00:00', 'suite_commit': 's' * 40, 'overrides': {'max_cost_ratio': 1.5}})
        + '\n',
        encoding='utf-8',
    )
    # Note: iteration 1 didn't use max_cost_ratio because it rejected at round 1 before guards;
    # iteration 2 uses the resume override max_cost_ratio=1.5!
    ledger.append(
        run_name,
        'iteration',
        {
            'iteration': 2,
            'verdict': {'verdict': 'accepted-on-dev', 'reasons': list(it2_check_dec['reasons'])},
            'candidate': {'commit': '2' * 40, 'patch_id': 'b' * 40},
            'scores': {
                'climb': {
                    **it2_climb_dec,
                    'summary': str(it2_climb_path),
                    'summary_sha256': it2_climb_sha,
                    'baseline_summary': str(base_climb_path),
                    'baseline_summary_sha256': base_climb_sha,
                },
                'check': {
                    **it2_check_dec,
                    'summary': str(it2_check_path),
                    'summary_sha256': it2_check_sha,
                    'baseline_summary': str(base_check_path),
                    'baseline_summary_sha256': base_check_sha,
                },
            },
        },
        patch='diff --git a/h.py b/h.py\n',
        runs_dir=runs_dir,
        agent='toy-replay',
    )

    code = loop_cli.main(
        [
            'replay',
            '--agent',
            str(toml_path),
            '--adapter',
            adapter_spec,
            '--runs-dir',
            str(runs_dir),
            run_name,
        ]
    )
    captured = capsys.readouterr()
    assert code == 0, captured.err
    report = json.loads(captured.out)
    assert report['ok'] is True
    assert report['schema_version'] == contract.SCHEMA_VERSIONS['ledger_entry']
    assert [it['verdict'] for it in report['iterations']] == ['rejected', 'accepted-on-dev']

    # Mutate one TrialRecord metric in Schema 2 -> replay fails naming recomputed summary mismatch
    trial_file = artifacts / 'it2-climb' / 'trials' / 'round-1' / 'c1.json'
    trial_obj = json.loads(trial_file.read_text(encoding='utf-8'))
    trial_obj['metrics']['pass_rate'] = 0.99
    trial_file.write_text(json.dumps(trial_obj, indent=2) + '\n', encoding='utf-8')
    bad_code = loop_cli.main(
        [
            'replay',
            '--agent',
            str(toml_path),
            '--adapter',
            adapter_spec,
            '--runs-dir',
            str(runs_dir),
            run_name,
        ]
    )
    bad_err = capsys.readouterr().err
    assert bad_code != 0
    assert 'Recomputed summary disagrees' in bad_err


def test_replay_uses_run_dir_noise_json_when_recorded_noise_record_path_is_missing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _block_sockets(monkeypatch)
    plugin_dir = tmp_path / 'plugins'
    adapter_spec = _write_generic_plugin(plugin_dir)
    monkeypatch.syspath_prepend(str(plugin_dir))

    base_commit = '0' * 40
    toml_path, noise_path = _write_generic_toml(tmp_path, base_commit=base_commit)
    loaded = settings.load(toml_path)
    adapter = loop_paths.resolve_adapter(loaded, adapter_spec=adapter_spec)

    runs_dir = tmp_path / 'runs'
    run_name = 'toy-pulled-noise'
    run_dir = runs_dir / run_name
    run_dir.mkdir(parents=True)
    artifacts = run_dir / 'artifacts'

    # Capture effective settings while the original noise file exists, then move it into run_dir.
    missing_cache_noise = '.cache/loop/toy-replay/noise-live.json'
    effective = loaded.effective()
    effective['noise_record_path'] = missing_cache_noise

    pulled_noise = run_dir / 'noise.json'
    pulled_noise.write_text(noise_path.read_text(encoding='utf-8'), encoding='utf-8')
    noise_sha = hashlib.sha256(pulled_noise.read_bytes()).hexdigest()
    noise_path.unlink()

    base_climb_path, base_climb_sha = _write_records_and_summary(
        adapter, loaded, artifacts / 'base-climb',
        run_id=run_name, iteration=0, build_id=base_commit, split='climb',
        cases=['c1', 'c2'], rounds_scores=[(0.50, 1.0, 10.0), (0.50, 1.0, 10.0)],
    )
    cand_climb_path, cand_climb_sha = _write_records_and_summary(
        adapter, loaded, artifacts / 'it1-climb',
        run_id=run_name, iteration=1, build_id='1' * 40, split='climb',
        cases=['c1', 'c2'], rounds_scores=[(0.40, 1.0, 10.0)],
    )
    it1_dec = decide.decide(
        json.loads(base_climb_path.read_text()),
        json.loads(cand_climb_path.read_text()),
        'climb',
        settings.apply_recorded(loaded, {'noise_record_path': str(pulled_noise)}),
        primary_metric_label='pass rate',
    )
    assert it1_dec['verdict'] == 'reject'

    ledger.append(
        run_name,
        'run-start',
        {
            'settings': effective,
            'comparable_slots': loaded.comparable_slots(),
            'suite_commit': 's' * 40,
            'baseline': {'commit': base_commit, 'build_id': base_commit},
            'baseline_commit': base_commit,
            'baseline_summary_sha256': base_climb_sha,
            'noise_record_sha256': noise_sha,
        },
        runs_dir=runs_dir,
        agent='toy-replay',
    )
    ledger.append(
        run_name,
        'iteration',
        {
            'iteration': 1,
            'verdict': {'verdict': 'rejected', 'reasons': list(it1_dec['reasons'])},
            'candidate': {'commit': '1' * 40, 'patch_id': 'a' * 40},
            'scores': {
                'climb': {
                    **it1_dec,
                    'summary': str(cand_climb_path.relative_to(run_dir)),
                    'summary_sha256': cand_climb_sha,
                    'baseline_summary': str(base_climb_path.relative_to(run_dir)),
                    'baseline_summary_sha256': base_climb_sha,
                },
            },
        },
        patch='diff --git a/h.py b/h.py\n',
        runs_dir=runs_dir,
        agent='toy-replay',
    )

    clean_toml = tmp_path / 'clean-toy.toml'
    clean_toml.write_text(
        toml_path.read_text(encoding='utf-8').replace(str(noise_path), missing_cache_noise),
        encoding='utf-8',
    )

    code = loop_cli.main(
        [
            'replay',
            '--agent',
            str(clean_toml),
            '--adapter',
            adapter_spec,
            '--runs-dir',
            str(runs_dir),
            run_name,
        ]
    )
    captured = capsys.readouterr()
    assert code == 0, captured.err
    report = json.loads(captured.out)
    assert report['ok'] is True
    assert report['noise_record'] == str(pulled_noise)
    assert [it['verdict'] for it in report['iterations']] == ['rejected']

    # Verify recorded run-start noise overrides (e.g. tampered sigma) still take precedence over noise.json.
    entries = ledger.read(run_dir)
    ledger._body(entries[0])['settings']['sigma'] = 0.25
    prev: str | None = None
    rechained: list[bytes] = []
    for entry in entries:
        item = dict(entry)
        item['prev_sha256'] = prev
        encoded = json.dumps(item, allow_nan=False).encode('utf-8')
        prev = hashlib.sha256(encoded).hexdigest()
        rechained.append(encoded)
    (run_dir / 'ledger.jsonl').write_bytes(b'\n'.join(rechained) + b'\n')

    tamper_code = loop_cli.main(
        [
            'replay',
            '--agent',
            str(clean_toml),
            '--adapter',
            adapter_spec,
            '--runs-dir',
            str(runs_dir),
            run_name,
        ]
    )
    tamper_err = capsys.readouterr().err
    assert tamper_code != 0
    assert 'reasons mismatch' in tamper_err or 'needed_gain' in tamper_err

    # Even without cached sigma/rounds in run-start settings, replay resolves run_dir/noise.json.
    stripped_entries = ledger.read(run_dir)
    ledger._body(stripped_entries[0])['settings'] = {'noise_record_path': missing_cache_noise}
    prev = None
    rechained_stripped: list[bytes] = []
    for entry in stripped_entries:
        item = dict(entry)
        item['prev_sha256'] = prev
        encoded = json.dumps(item, allow_nan=False).encode('utf-8')
        prev = hashlib.sha256(encoded).hexdigest()
        rechained_stripped.append(encoded)
    (run_dir / 'ledger.jsonl').write_bytes(b'\n'.join(rechained_stripped) + b'\n')

    stripped_code = loop_cli.main(
        [
            'replay',
            '--agent',
            str(clean_toml),
            '--adapter',
            adapter_spec,
            '--runs-dir',
            str(runs_dir),
            run_name,
        ]
    )
    stripped_cap = capsys.readouterr()
    assert stripped_code == 0, stripped_cap.err
    assert json.loads(stripped_cap.out)['noise_record'] == str(pulled_noise)
