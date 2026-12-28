"""Offline replay of the committed review run, recorded in ledger schema 1, and of tampered copies of it."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import shutil

import pytest

from loop import __main__ as loop_cli, ledger
from test_loop_replay import _block_sockets, rechain

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / 'tests/fixtures/loop-replay/replay-fixture-1'
REVIEW_AGENT = ROOT / 'adapters/review/agent.toml'


def _copy_fixture(tmp_path: Path) -> Path:
    dest = tmp_path / 'replay-fixture-1'
    shutil.copytree(FIXTURE, dest)
    return dest


def _refresh_manifest(run_dir: Path, rel_paths: list[str]) -> None:
    manifest_path = run_dir / 'MANIFEST.json'
    manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
    for rel in rel_paths:
        manifest['files'][rel] = hashlib.sha256((run_dir / rel).read_bytes()).hexdigest()
    manifest_path.write_text(json.dumps(manifest, indent=2) + '\n', encoding='utf-8')


def test_replay_reproduces_each_recorded_verdict_reason_and_gain_offline(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _block_sockets(monkeypatch)
    code = loop_cli.main(['replay', '--agent', str(REVIEW_AGENT), str(FIXTURE)])
    captured = capsys.readouterr()
    assert code == 0, captured.err

    report = json.loads(captured.out)
    entries = ledger.read(FIXTURE)
    iter_entries = {e['iteration']: e for e in entries if e['kind'] == 'iteration'}
    replayed = {item['iteration']: item for item in report['iterations']}
    assert sorted(replayed) == [1, 2]

    # Rejected after two of its three planned rounds.
    it1_rec, it1_rep = iter_entries[1], replayed[1]
    assert it1_rep['verdict'] == it1_rec['verdict']['verdict'] == 'rejected'
    assert it1_rep['reasons'] == it1_rec['verdict']['reasons']
    assert it1_rep['gains']['climb'] == pytest.approx(it1_rec['scores']['climb']['gain'])
    assert [r['verdict'] for r in it1_rep['stages']['climb']['rounds_replayed']] == ['continue', 'reject']

    # Accepted on both sets, after a resume that raised max_cost_ratio.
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


def _replay(run_dir: Path, capsys: pytest.CaptureFixture[str]) -> tuple[int, str]:
    code = loop_cli.main(['replay', '--agent', str(REVIEW_AGENT), str(run_dir)])
    return code, capsys.readouterr().err


def test_a_changed_count_is_caught_by_the_manifest_then_by_rescoring(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    run_dir = _copy_fixture(tmp_path)
    trials_rel, summary_rel = 'artifacts/iter-2-climb/trials.jsonl', 'artifacts/iter-2-climb/summary.json'
    trials_path, summary_path = run_dir / trials_rel, run_dir / summary_rel
    original = trials_path.read_text()
    first, *rest = original.splitlines()
    trial = json.loads(first)
    trial['reward']['overall.matched_tp_count'] = 3
    trials_path.write_text('\n'.join([json.dumps(trial | {'ratios': None}), *rest]) + '\n')
    code, err = _replay(run_dir, capsys)
    assert code == 1 and f'MANIFEST.json SHA-256 mismatch for {trials_rel}' in err

    # With the manifest made to match, the trials no longer add up to their summary.
    _refresh_manifest(run_dir, [trials_rel])
    code, err = _replay(run_dir, capsys)
    assert code == 1 and 'Recomputed summary disagrees' in err and summary_rel in err

    # Nor does a changed summary match the trials, with the manifest and the ledger made to match it.
    trials_path.write_text(original)
    summary = json.loads(summary_path.read_text())
    case = next(iter(summary['cases']))
    summary['cases'][case][0]['matched_tp_count'] = 3
    summary_path.write_text(json.dumps(summary, indent=2) + '\n')
    entries = ledger.read(run_dir)
    entries[2]['scores']['climb']['summary_sha256'] = hashlib.sha256(summary_path.read_bytes()).hexdigest()
    rechain(run_dir, entries)
    _refresh_manifest(run_dir, [trials_rel, summary_rel, 'ledger.jsonl'])
    code, err = _replay(run_dir, capsys)
    assert code == 1 and f'cases.{case}[0].matched_tp_count' in err


def test_a_changed_run_start_setting_changes_the_replayed_decision(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    run_dir = _copy_fixture(tmp_path)
    entries = ledger.read(run_dir)
    entries[0]['settings']['accept_z'] = 5.0
    rechain(run_dir, entries)
    _refresh_manifest(run_dir, ['ledger.jsonl'])
    code, err = _replay(run_dir, capsys)
    assert code == 1 and 'Iteration 1 climb reasons mismatch' in err


@pytest.mark.parametrize('text, code, cause', [
    # The next line's hash shows it.
    (b'Skipping unchanged test fixtures', 2, 'ledger.jsonl: line 3: its prev_sha256'),
    # No line follows the last one, so the manifest has to.
    (b'1 confirmed and not merged', 1, 'MANIFEST.json SHA-256 mismatch for ledger.jsonl'),
])
def test_one_changed_ledger_byte_is_caught(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], text: bytes, code: int, cause: str
) -> None:
    run_dir = _copy_fixture(tmp_path)
    ledger_path = run_dir / 'ledger.jsonl'
    raw = ledger_path.read_bytes()
    assert text in raw
    ledger_path.write_bytes(raw.replace(text, b'X' + text[1:], 1))
    got, err = _replay(run_dir, capsys)
    assert got == code and cause in err
