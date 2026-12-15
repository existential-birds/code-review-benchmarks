"""Offline replay tests against the Schema 1 fixture (tests/fixtures/loop-replay/replay-fixture-1/).

Covers:
1. Full offline replay via ``python -m loop replay --agent adapters/review/agent.toml ...``
   with sockets blocked, reproducing every iteration's verdict, reasons, and gains
   (including multi-round early stop, ``resumes.jsonl`` override, and ``check`` stage).
2. Three tamper/mutation tests (all with sockets blocked), asserting replay exits
   non-zero and names the cause:
   - Changing one recorded per-case count (in trial records and in summary)
   - Changing one run-start setting in the ledger/settings
   - Changing one ledger byte
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys

import pytest

from loop import __main__ as loop_cli, ledger

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / 'tests/fixtures/loop-replay/replay-fixture-1'
REVIEW_AGENT = ROOT / 'adapters/review/agent.toml'


def _block_sockets(monkeypatch: pytest.MonkeyPatch) -> None:
    class _BlockedSocket(socket.socket):
        def __init__(self, *args: object, **kwargs: object) -> None:
            raise AssertionError(f'Network sockets are blocked during offline replay: {args!r} {kwargs!r}')

    def _deny(*args: object, **kwargs: object) -> object:
        raise AssertionError(f'Network sockets are blocked during offline replay: {args!r} {kwargs!r}')

    monkeypatch.setattr(socket, 'socket', _BlockedSocket)
    monkeypatch.setattr(socket, 'create_connection', _deny)


def _copy_fixture(tmp_path: Path) -> Path:
    dest = tmp_path / 'replay-fixture-1'
    shutil.copytree(FIXTURE, dest)
    return dest


def _rechain_ledger(ledger_path: Path, entries: list[dict]) -> None:
    prev: str | None = None
    lines: list[bytes] = []
    for entry in entries:
        item = dict(entry)
        item['prev_sha256'] = prev
        encoded = json.dumps(item, allow_nan=False).encode('utf-8')
        prev = hashlib.sha256(encoded).hexdigest()
        lines.append(encoded)
    ledger_path.write_bytes(b'\n'.join(lines) + b'\n')


def _refresh_manifest(run_dir: Path, rel_paths: list[str]) -> None:
    manifest_path = run_dir / 'MANIFEST.json'
    manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
    for rel in rel_paths:
        manifest['files'][rel] = hashlib.sha256((run_dir / rel).read_bytes()).hexdigest()
    manifest_path.write_text(json.dumps(manifest, indent=2) + '\n', encoding='utf-8')


def test_replay_fixture_reproduces_verdicts_reasons_and_gains_with_sockets_blocked(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _block_sockets(monkeypatch)
    code = loop_cli.main(['replay', '--agent', str(REVIEW_AGENT), str(FIXTURE)])
    captured = capsys.readouterr()
    assert code == 0, captured.err

    report = json.loads(captured.out)
    assert report['ok'] is True
    assert report['run'] == 'replay-fixture-1'
    assert report['schema_version'] == 1
    assert report['agent'] == 'review'
    assert report['ledger_entries'] == 5
    assert report['resumes'] == 1
    assert len(report['verified_summaries']) == 5
    assert len(report['verified_patches']) == 2

    entries = ledger.read(FIXTURE)
    iter_entries = {e['iteration']: e for e in entries if e['kind'] == 'iteration'}
    replayed = {item['iteration']: item for item in report['iterations']}
    assert sorted(replayed) == [1, 2]

    # Iteration 1: multi-round early stop (round 1 continue -> round 2 reject before 3 planned)
    it1_rec, it1_rep = iter_entries[1], replayed[1]
    assert it1_rep['verdict'] == it1_rec['verdict']['verdict'] == 'rejected'
    assert it1_rep['reasons'] == it1_rec['verdict']['reasons']
    assert it1_rep['gains']['climb'] == pytest.approx(it1_rec['scores']['climb']['gain'])
    assert [r['verdict'] for r in it1_rep['stages']['climb']['rounds_replayed']] == ['continue', 'reject']

    # Iteration 2: resumed with max_cost_ratio=1.35, climb accept (3 rounds) + check accept (3 rounds)
    it2_rec, it2_rep = iter_entries[2], replayed[2]
    assert it2_rep['verdict'] == it2_rec['verdict']['verdict'] == 'accepted-on-dev'
    assert it2_rep['reasons'] == it2_rec['verdict']['reasons']
    for stage in ('climb', 'check'):
        assert it2_rep['gains'][stage] == pytest.approx(it2_rec['scores'][stage]['gain'])
        assert [r['verdict'] for r in it2_rep['stages'][stage]['rounds_replayed']] == [
            'continue',
            'continue',
            'accept',
        ]


def test_replay_fixture_cli_subprocess_with_sockets_blocked(tmp_path: Path) -> None:
    env = dict(os.environ)
    env['PYTHONPATH'] = str(ROOT)
    script = (
        'import runpy, socket, sys\n'
        'class _BlockedSocket(socket.socket):\n'
        '    def __init__(self, *a, **kw):\n'
        '        raise AssertionError("network blocked")\n'
        'def _deny(*a, **kw):\n'
        '    raise AssertionError("network blocked")\n'
        'socket.socket = _BlockedSocket\n'
        'socket.create_connection = _deny\n'
        f'sys.argv = ["loop", "replay", "--agent", {str(REVIEW_AGENT)!r}, {str(FIXTURE)!r}]\n'
        'runpy.run_module("loop", run_name="__main__")\n'
    )
    proc = subprocess.run(
        [sys.executable, '-c', script],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload['ok'] is True
    assert [item['verdict'] for item in payload['iterations']] == ['rejected', 'accepted-on-dev']


def test_tamper_per_case_count_fails_and_names_cause(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _block_sockets(monkeypatch)
    run_dir = _copy_fixture(tmp_path)

    # 1a. Mutate one per-case count in trial records without updating MANIFEST.json
    trials_rel = 'artifacts/iter-2-climb/trials.jsonl'
    trials_path = run_dir / trials_rel
    lines = [json.loads(line) for line in trials_path.read_text(encoding='utf-8').splitlines() if line.strip()]
    original_lines = list(lines)
    lines[0] = {
        **lines[0],
        'reward': {**lines[0]['reward'], 'overall.matched_tp_count': 3},
        'ratios': None,
    }
    trials_path.write_text('\n'.join(json.dumps(item) for item in lines) + '\n', encoding='utf-8')
    code = loop_cli.main(['replay', '--agent', str(REVIEW_AGENT), str(run_dir)])
    err = capsys.readouterr().err
    assert code != 0
    assert trials_rel in err and 'SHA-256 mismatch' in err

    # 1b. Even with MANIFEST.json refreshed, recomputing summary from trial records catches the count change
    _refresh_manifest(run_dir, [trials_rel])
    code = loop_cli.main(['replay', '--agent', str(REVIEW_AGENT), str(run_dir)])
    err = capsys.readouterr().err
    assert code != 0
    assert 'Recomputed summary disagrees' in err
    assert 'iter-2-climb/summary.json' in err

    # 1c. Mutate one per-case count directly in summary.json with manifest + ledger hash updated -> recompute catches it
    trials_path.write_text('\n'.join(json.dumps(item) for item in original_lines) + '\n', encoding='utf-8')
    _refresh_manifest(run_dir, [trials_rel])
    summary_rel = 'artifacts/iter-2-climb/summary.json'
    summary_path = run_dir / summary_rel
    summary_data = json.loads(summary_path.read_text(encoding='utf-8'))
    first_case = next(iter(summary_data['cases']))
    summary_data['cases'][first_case][0]['matched_tp_count'] = 3
    summary_path.write_text(json.dumps(summary_data, indent=2) + '\n', encoding='utf-8')
    new_summary_sha = hashlib.sha256(summary_path.read_bytes()).hexdigest()
    entries = ledger.read(run_dir)
    entries[2]['scores']['climb']['summary_sha256'] = new_summary_sha
    _rechain_ledger(run_dir / 'ledger.jsonl', entries)
    _refresh_manifest(run_dir, [summary_rel, 'ledger.jsonl'])

    code = loop_cli.main(['replay', '--agent', str(REVIEW_AGENT), str(run_dir)])
    err = capsys.readouterr().err
    assert code != 0
    assert 'Recomputed summary disagrees' in err
    assert f'cases.{first_case}[0].matched_tp_count' in err


def test_tamper_run_start_setting_fails_and_names_cause(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _block_sockets(monkeypatch)
    run_dir = _copy_fixture(tmp_path)

    # Mutate accept_z in run-start settings AND re-chain ledger + refresh manifest,
    # proving replay uses run-start settings and catches decision/threshold mismatch.
    entries = ledger.read(run_dir)
    entries[0]['settings']['accept_z'] = 5.0
    _rechain_ledger(run_dir / 'ledger.jsonl', entries)
    _refresh_manifest(run_dir, ['ledger.jsonl'])

    code = loop_cli.main(['replay', '--agent', str(REVIEW_AGENT), str(run_dir)])
    err = capsys.readouterr().err
    assert code != 0
    assert 'Iteration 1 climb' in err and ('reasons mismatch' in err or 'verdict mismatch' in err)


def test_tamper_ledger_byte_fails_and_names_cause(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _block_sockets(monkeypatch)
    run_dir = _copy_fixture(tmp_path)

    ledger_path = run_dir / 'ledger.jsonl'
    raw = bytearray(ledger_path.read_bytes())
    idx = raw.index(b'Skipping unchanged test fixtures')
    raw[idx] = ord('X')
    ledger_path.write_bytes(bytes(raw))

    # Ledger chain verification runs before manifest and names exact line and prev_sha256 failure.
    code = loop_cli.main(['replay', '--agent', str(REVIEW_AGENT), str(run_dir)])
    err = capsys.readouterr().err
    assert code != 0
    assert 'ledger.jsonl: line 3:' in err and 'prev_sha256' in err

    # Even editing the last line (no downstream prev_sha256) is caught by MANIFEST.json.
    run_dir2 = _copy_fixture(tmp_path / 'sub')
    ledger_path2 = run_dir2 / 'ledger.jsonl'
    raw2 = bytearray(ledger_path2.read_bytes())
    idx2 = raw2.index(b'winner-awaiting-merge')
    raw2[idx2] = ord('W')
    ledger_path2.write_bytes(bytes(raw2))

    code2 = loop_cli.main(['replay', '--agent', str(REVIEW_AGENT), str(run_dir2)])
    err2 = capsys.readouterr().err
    assert code2 != 0
    assert 'ledger.jsonl' in err2
