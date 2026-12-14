"""Tests for Ledger v2 (loop.ledger-entry.v2), Schema 1 compatibility, and chain integrity."""
from __future__ import annotations

import ast
import fcntl
import hashlib
import json
from pathlib import Path
import re

import pytest

from loop import contract, ledger

ROOT = Path(__file__).resolve().parents[1]
PATCH = 'diff --git a/harness.py b/harness.py\n--- a/harness.py\n+++ b/harness.py\n@@ -1 +1 @@\n-old\n+new\n'

RUN_START_V2 = {
    'settings': {'name': 'toy', 'primary_metric': {'name': 'accuracy', 'direction': 'maximize'}},
    'slots': {'agent': {'model': 'gpt-x'}, 'proposer': {'model': 'gpt-y'}},
    'baseline': {'commit': 'b' * 40, 'build_id': 'build-0'},
    'suite_commit': 'a' * 40,
}


def iteration_v2(
    n: int,
    verdict: str = 'rejected',
    reasons: tuple[str, ...] = ('gain below threshold',),
    *,
    with_candidate: bool = True,
    **extra: object,
) -> dict:
    payload: dict = {
        'iteration': n,
        'verdict': {'verdict': verdict, 'reasons': list(reasons)},
        'proposal': {
            'hypothesis': f'Hypothesis {n}.',
            'category': 'routing',
            'evidence': ['cases/case-1.json#L1'],
            'prediction': 'accuracy up',
            'rejection_criterion': 'gain below threshold',
            'files': ['harness.py'],
        },
        'scores': {'climb': {'gain': 0.004, 'threshold': 0.02}},
        'cost': {'trials': 10},
    }
    if with_candidate:
        payload['candidate'] = {'commit': 'c' * 40, 'patch_id': f'{n}' * 40}
    payload.update(extra)
    return payload


def _write_v1_ledger(run_dir: Path) -> Path:
    """Write a hash-chained Schema 1 ledger with review-era fields directly."""
    run_dir.mkdir(parents=True, exist_ok=True)
    raw_entries = [
        {
            'schema_version': 1,
            'run': run_dir.name,
            'time': '2026-12-10T10:00:00+00:00',
            'prev_sha256': None,
            'kind': 'run-start',
            'settings': {'concurrency': 2},
            'suite_commit': 'a' * 40,
            'judge': 'pi/gpt-6.1-sol',
            'baseline_commit': 'b' * 40,
            'baseline_summary_sha256': '0' * 64,
            'canary': {'verdict': 'stable'},
            'slots': {'reviewer': {'backend': 'pi'}, 'judge': {'harness': 'pi'}},
        },
        {
            'schema_version': 1,
            'run': run_dir.name,
            'time': '2026-12-10T10:05:00+00:00',
            'prev_sha256': None,
            'kind': 'iteration',
            'iteration': 1,
            'verdict': {'verdict': 'accepted-on-dev', 'reasons': ['gain 0.03 over threshold 0.02']},
            'proposal': {
                'hypothesis': 'Keep hunk context.',
                'category': 'handoff_loss',
                'evidence': ['run:1'],
                'prediction': 'recall up',
                'rejection_criterion': 'gain below threshold',
                'files': ['prompts/review.md'],
            },
            'candidate': {'commit': 'c' * 40, 'patch_id': '1' * 40, 'wheel_sha256': '2' * 64},
            'gate': {'guard': 'passed', 'make_check': 'passed', 'seconds': 40},
            'scores': {'climb': {'gain': {'grounded_f1': 0.03}}},
            'cost': {'trials': 12},
        },
        {
            'schema_version': 1,
            'run': run_dir.name,
            'time': '2026-12-10T10:06:00+00:00',
            'prev_sha256': None,
            'kind': 'confirmation',
            'iteration': 1,
            'verdict': 'confirmed',
        },
        {
            'schema_version': 1,
            'run': run_dir.name,
            'time': '2026-12-10T10:07:00+00:00',
            'prev_sha256': None,
            'kind': 'landing',
            'iteration': 1,
            'url': 'https://github.com/existential-birds/daydream/pull/1',
            'branch': 'loop/keep-hunk',
            'commit': 'd' * 40,
        },
        {
            'schema_version': 1,
            'run': run_dir.name,
            'time': '2026-12-10T10:08:00+00:00',
            'prev_sha256': None,
            'kind': 'merge',
            'iteration': 1,
            'url': 'https://github.com/existential-birds/daydream/pull/1',
            'merge_commit': 'e' * 40,
        },
        {
            'schema_version': 1,
            'run': run_dir.name,
            'time': '2026-12-10T10:09:00+00:00',
            'prev_sha256': None,
            'kind': 'stop',
            'reason': 'winner-merged',
        },
    ]
    prev_hash: str | None = None
    lines: list[bytes] = []
    for entry in raw_entries:
        entry['prev_sha256'] = prev_hash
        encoded = json.dumps(entry, allow_nan=False).encode()
        prev_hash = hashlib.sha256(encoded).hexdigest()
        lines.append(encoded)
    path = run_dir / 'ledger.jsonl'
    path.write_bytes(b'\n'.join(lines) + b'\n')
    return run_dir


@pytest.fixture
def run_v2(tmp_path: Path) -> tuple[Path, str]:
    runs_dir = tmp_path / 'runs'
    run_name = 'run-v2'
    ledger.append(run_name, 'run-start', RUN_START_V2, runs_dir=runs_dir, agent='toy')
    ledger.append(
        run_name,
        'override',
        {'override': 'force-weak-judge', 'reason': 'operator override', 'report': {'verdict': 'fail'}},
        runs_dir=runs_dir,
        agent='toy',
    )
    ledger.append(run_name, 'iteration', iteration_v2(1), patch=PATCH, runs_dir=runs_dir, agent='toy')
    ledger.append(
        run_name,
        'iteration',
        iteration_v2(
            2,
            'accepted-on-dev',
            ['gain 0.05 over threshold 0.02'],
            validation={'accepted': True, 'stage': 'smoke', 'refusals': []},
            diagnosis={
                'bottleneck_stage': 'planner',
                'intended_behaviour': 'Emit valid step',
                'observed_signal': 'Step omitted field',
                'corrective_edit': 'Add field check',
            },
            snapshot={'manifest_sha256': '3' * 64, 'artifacts': [{'path': 'a.tar.gz', 'sha256': '4' * 64}]},
            change_summary={'roles_added': [], 'edges_rewired': 1},
            judge_unverified=True,
        ),
        patch=PATCH,
        runs_dir=runs_dir,
        agent='toy',
    )
    ledger.append(run_name, 'confirmation', {'iteration': 2, 'verdict': 'confirmed'}, runs_dir=runs_dir, agent='toy')
    ledger.append(
        run_name,
        'landing',
        {
            'iteration': 2,
            'url': 'https://github.com/existential-birds/toy/pull/1',
            'branch': 'loop/routing',
            'commit': 'd' * 40,
            'judge_unverified': True,
        },
        runs_dir=runs_dir,
        agent='toy',
    )
    ledger.append(
        run_name,
        'merge',
        {
            'iteration': 2,
            'url': 'https://github.com/existential-birds/toy/pull/1',
            'merge_commit': 'e' * 40,
        },
        runs_dir=runs_dir,
        agent='toy',
    )
    ledger.append(
        run_name,
        'refusal',
        {'precondition': 'noise_record', 'reason': 'noise record stale'},
        runs_dir=runs_dir,
        agent='toy',
    )
    ledger.append(run_name, 'stop', {'reason': 'winner-merged', 'detail': 'PR #1 merged'}, runs_dir=runs_dir, agent='toy')
    return runs_dir, run_name


def test_schema_2_round_trip_hash_chain_and_single_byte_tamper_detection(run_v2: tuple[Path, str], capsys: pytest.CaptureFixture[str]) -> None:
    runs_dir, run_name = run_v2
    run_dir = runs_dir / run_name
    raw_lines = (run_dir / 'ledger.jsonl').read_bytes().splitlines()
    entries = ledger.read(run_name, runs_dir=runs_dir)

    assert [entry['kind'] for entry in entries] == [
        'run-start',
        'override',
        'iteration',
        'iteration',
        'confirmation',
        'landing',
        'merge',
        'refusal',
        'stop',
    ]
    assert entries[0]['prev_sha256'] is None
    assert [entry['prev_sha256'] for entry in entries[1:]] == [
        hashlib.sha256(line).hexdigest() for line in raw_lines[:-1]
    ]
    assert all(
        entry['schema_version'] == contract.SCHEMA_VERSIONS['ledger_entry']
        and entry['agent'] == 'toy'
        and entry['run'] == run_name
        and entry['time']
        for entry in entries
    )
    assert (run_dir / 'patches/1.patch').read_text() == (run_dir / 'patches/2.patch').read_text() == PATCH

    head_sha = hashlib.sha256(raw_lines[-1]).hexdigest()
    assert ledger.main(['verify', '--runs-dir', str(runs_dir), run_name]) == 0
    assert capsys.readouterr().out == f'{run_name}: 9 entries, chain intact, last line sha256 {head_sha}\n'
    assert ledger.main(['show', run_name], runs_dir=runs_dir) == 0
    assert f'# {run_name} line 9 sha256 {head_sha}\n' in capsys.readouterr().out

    # Mutate one byte on line 2 (override reason) and verify chain failure names the downstream line.
    ledger_path = run_dir / 'ledger.jsonl'
    original = ledger_path.read_bytes()
    lines_with_nl = original.splitlines(keepends=True)
    mutated_line = bytearray(lines_with_nl[1])
    pos = mutated_line.index(b'operator override')
    mutated_line[pos] = ord('X')
    ledger_path.write_bytes(b''.join([lines_with_nl[0], bytes(mutated_line), *lines_with_nl[2:]]))
    with pytest.raises(ValueError, match=r'line 3: .*prev_sha256'):
        ledger.read(run_name, runs_dir=runs_dir)

    # Removing or inserting lines also breaks the chain naming the affected line.
    ledger_path.write_bytes(b''.join([lines_with_nl[0], *lines_with_nl[2:]]))
    with pytest.raises(ValueError, match=r'line 2: .*edited, removed or inserted'):
        ledger.read(run_name, runs_dir=runs_dir)

    # Restore original and test torn last line.
    ledger_path.write_bytes(original + b'{"schema_version": "loop.ledger-entry.v2"')
    with pytest.raises(ValueError, match='line 10 is torn'):
        ledger.read(run_name, runs_dir=runs_dir)
    with pytest.raises(ValueError, match='line 10 is torn'):
        ledger.append(run_name, 'stop', {'reason': 'budget'}, runs_dir=runs_dir, agent='toy')


def test_unknown_kind_and_missing_required_fields_are_refused(tmp_path: Path, run_v2: tuple[Path, str]) -> None:
    runs_dir, run_name = run_v2
    fresh_dir = tmp_path / 'fresh'

    # Unknown kind, empty/missing agent, missing run-start, duplicate run-start.
    for target_name, kind, payload, agent, patch, match in (
        ('r1', 'pause', {}, 'toy', None, 'Unknown ledger entry kind'),
        ('r1', 'run-start', RUN_START_V2, '', None, 'non-empty agent'),
        ('r1', 'run-start', RUN_START_V2, None, None, 'non-empty agent'),
        ('r1', 'stop', {'reason': 'budget'}, 'toy', None, 'starts with a run-start'),
        ('r1', 'run-start', {'slots': {}, 'baseline': {'commit': 'b' * 40}, 'suite_commit': 'a' * 40}, 'toy', None, 'settings'),
        ('r1', 'run-start', {'settings': {}, 'baseline': {'commit': 'b' * 40}, 'suite_commit': 'a' * 40}, 'toy', None, 'slots'),
        ('r1', 'run-start', {'settings': {}, 'slots': {}, 'suite_commit': 'a' * 40}, 'toy', None, 'baseline'),
        ('r1', 'run-start', {'settings': {}, 'slots': {}, 'baseline': {'commit': 'b' * 40}}, 'toy', None, 'suite_commit'),
        ('r1', 'run-start', RUN_START_V2 | {'extra_agent_data': 1}, 'toy', None, 'agent_payload'),
        ('r1', 'refusal', {'reason': 'missing key'}, 'toy', None, 'precondition'),
        ('r1', 'refusal', {'precondition': 'api_key'}, 'toy', None, 'reason'),
    ):
        with pytest.raises(ValueError, match=match):
            ledger.append(target_name, kind, payload, runs_dir=fresh_dir, agent=agent, patch=patch)

    # Duplicate run-start, agent mismatch, bad iterations, overrides, stops, held-out leakage.
    for kind, payload, agent, patch, match in (
        ('run-start', RUN_START_V2, 'toy', None, 'starts with one run-start'),
        ('stop', {'reason': 'budget'}, 'other-agent', None, 'does not match run agent'),
        ('override', {'reason': 'forced', 'report': {'verdict': 'fail'}}, 'toy', None, 'requires a non-empty override'),
        ('override', {'override': 'force-weak-judge'}, 'toy', None, 'failing report'),
        ('iteration', iteration_v2(1), 'toy', PATCH, 'Iteration 1 is already in the ledger'),
        ('iteration', iteration_v2(3), 'toy', None, 'saves its patch'),
        ('iteration', iteration_v2(3, with_candidate=False), 'toy', PATCH, 'saves its patch'),
        ('iteration', iteration_v2(3, 'kept'), 'toy', PATCH, 'iteration verdict'),
        ('iteration', iteration_v2(3) | {'scores': {'climb': {}, 'holdout': {}}}, 'toy', PATCH, 'climb set'),
        ('confirmation', {'iteration': 1, 'verdict': 'confirmed'}, 'toy', None, 'iteration 1 is not'),
        ('confirmation', {'iteration': 2, 'verdict': 'confirmed', 'holdout_score': 0.9}, 'toy', None, 'only'),
        ('stop', {'reason': 'unknown-stop'}, 'toy', None, 'stop reason is one of'),
    ):
        with pytest.raises(ValueError, match=match):
            ledger.append(run_name, kind, payload, runs_dir=runs_dir, agent='toy' if agent == 'toy' else agent, patch=patch)


def test_adapter_agent_payload_validator_and_reserved_iteration_fields(tmp_path: Path) -> None:
    runs_dir = tmp_path / 'runs'
    schema = {
        'type': 'object',
        'additionalProperties': False,
        'required': ['corpus_tag'],
        'properties': {'corpus_tag': {'type': 'string', 'minLength': 1}},
    }

    with pytest.raises(ValueError, match='agent_payload failed schema validation'):
        ledger.append('run-val', 'run-start', RUN_START_V2, runs_dir=runs_dir, agent='sec', payload_validator=schema)
    with pytest.raises(ValueError, match='agent_payload failed schema validation'):
        ledger.append(
            'run-val',
            'run-start',
            RUN_START_V2 | {'agent_payload': {'corpus_tag': ''}},
            runs_dir=runs_dir,
            agent='sec',
            payload_validator=schema,
        )

    ledger.append(
        'run-val',
        'run-start',
        RUN_START_V2 | {'agent_payload': {'corpus_tag': 'v1'}},
        runs_dir=runs_dir,
        agent='sec',
        payload_validator=schema,
    )

    # Reserved iteration fields accept None or valid structured values, and refuse invalid shapes.
    ledger.append(
        'run-val',
        'iteration',
        iteration_v2(
            1,
            with_candidate=False,
            validation=None,
            diagnosis=None,
            snapshot=None,
            change_summary=None,
            judge_unverified=None,
        ),
        runs_dir=runs_dir,
        agent='sec',
    )
    for bad_field, match in (
        ({'validation': {'accepted': 'yes'}}, 'validation.accepted'),
        ({'diagnosis': {'bottleneck_stage': 's'}}, 'diagnosis'),
        ({'snapshot': {'manifest_sha256': 'bad'}}, 'snapshot.manifest_sha256'),
        ({'change_summary': 'not-a-dict'}, 'change_summary'),
        ({'judge_unverified': 'yes'}, 'judge_unverified'),
    ):
        with pytest.raises(ValueError, match=match):
            ledger.append(
                'run-val',
                'iteration',
                iteration_v2(2, with_candidate=False) | bad_field,
                runs_dir=runs_dir,
                agent='sec',
            )

    def iter_validator(payload: dict) -> None:
        if payload.get('pair_mode') not in ('vuln_then_fix', 'single'):
            raise ValueError('invalid pair_mode')

    with pytest.raises(ValueError, match='invalid pair_mode'):
        ledger.append(
            'run-val',
            'iteration',
            iteration_v2(2, with_candidate=False, agent_payload={'pair_mode': 'bad'}),
            runs_dir=runs_dir,
            agent='sec',
            payload_validator={'iteration': iter_validator},
        )
    ledger.append(
        'run-val',
        'iteration',
        iteration_v2(2, with_candidate=False, agent_payload={'pair_mode': 'vuln_then_fix'}),
        runs_dir=runs_dir,
        agent='sec',
        payload_validator={'iteration': iter_validator},
    )
    entries = ledger.read('run-val', runs_dir=runs_dir, payload_validator={'run-start': schema, 'iteration': iter_validator})
    assert len(entries) == 3


def test_stop_reasons_support_core_set_plus_agent_declared_reasons(tmp_path: Path) -> None:
    runs_dir = tmp_path / 'runs'
    ledger.append(
        'run-stops',
        'run-start',
        RUN_START_V2 | {'stop_reasons': ['corpus-exhausted', 'solver-timeout']},
        runs_dir=runs_dir,
        agent='inv',
    )
    ledger.append('run-stops', 'stop', {'reason': 'corpus-exhausted', 'detail': '0 cases left'}, runs_dir=runs_dir, agent='inv')
    with pytest.raises(ValueError, match='stop reason is one of'):
        ledger.append('run-stops', 'stop', {'reason': 'undeclared-stop'}, runs_dir=runs_dir, agent='inv')

    entries = ledger.read('run-stops', runs_dir=runs_dir)
    assert entries[-1]['payload']['reason'] == 'corpus-exhausted'


def test_refusal_can_start_a_ledger_when_run_declines_to_start(tmp_path: Path) -> None:
    runs_dir = tmp_path / 'runs'
    entry = ledger.append(
        'run-refused',
        'refusal',
        {'gate': 'strength', 'reason': 'constant judge output'},
        runs_dir=runs_dir,
        agent='toy',
    )
    assert entry['kind'] == 'refusal'
    assert ledger.read('run-refused', runs_dir=runs_dir) == [entry]


def test_schema_1_verifies_shows_and_lists_ideas_but_refuses_resume(tmp_path: Path, run_v2: tuple[Path, str], capsys: pytest.CaptureFixture[str]) -> None:
    runs_dir, v2_name = run_v2
    v1_dir = _write_v1_ledger(runs_dir / 'run-v1')

    entries = ledger.read(v1_dir)
    assert len(entries) == 6
    assert entries[0]['schema_version'] == 1

    assert ledger.main(['verify', '--runs-dir', str(runs_dir), 'run-v1']) == 0
    assert 'run-v1: 6 entries, chain intact' in capsys.readouterr().out

    assert ledger.main(['show', '--runs-dir', str(runs_dir), 'run-v1']) == 0
    assert '# run-v1 line 1 sha256 ' in capsys.readouterr().out

    assert ledger.main(['ideas', '--runs-dir', str(runs_dir), 'run-v1', v2_name]) == 0
    idea_lines = capsys.readouterr().out.splitlines()
    assert idea_lines[0] == (
        'run-v1 #1 accepted-on-dev, then confirmed on held-out [handoff_loss] '
        'Keep hunk context. | files: prompts/review.md | reason: gain 0.03 over threshold 0.02'
    )
    assert any(line.startswith(f'{v2_name} #2 accepted-on-dev, then confirmed on held-out [routing]') for line in idea_lines)

    # Resuming a Schema 1 run must refuse with a clear error naming schema_version 1.
    with pytest.raises(ValueError, match=r'schema_version 1'):
        ledger.read_for_resume('run-v1', runs_dir=runs_dir)
    with pytest.raises(ValueError, match=r'schema_version 1'):
        ledger.read('run-v1', runs_dir=runs_dir, allow_v1=False)
    with pytest.raises(ValueError, match=r'schema_version 1'):
        ledger.append('run-v1', 'stop', {'reason': 'plateau'}, runs_dir=runs_dir, agent='review')


def test_locked_from_verifying_to_appending(run_v2: tuple[Path, str], monkeypatch: pytest.MonkeyPatch) -> None:
    runs_dir, run_name = run_v2
    verified = ledger._verified
    held: list[bool] = []

    def verified_while_locked(target: Path, **kwargs: object) -> tuple[list[dict], list[bytes]]:
        with open(Path(target) / 'ledger.jsonl', 'rb') as other_writer:
            with pytest.raises(BlockingIOError):
                fcntl.flock(other_writer, fcntl.LOCK_EX | fcntl.LOCK_NB)
        held.append(True)
        return verified(target, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(ledger, '_verified', verified_while_locked)
    ledger.append(run_name, 'stop', {'reason': 'budget'}, runs_dir=runs_dir, agent='toy')
    assert held == [True]


def test_contract_v2_ledger_fixture_is_accepted_by_ledger_v2(tmp_path: Path) -> None:
    fixture = json.loads((ROOT / 'tests/fixtures/loop_contract/ledger_entry.json').read_text(encoding='utf-8'))
    runs_dir = tmp_path / 'runs'
    ledger.append(fixture['run'], fixture['kind'], fixture['payload'], runs_dir=runs_dir, agent=fixture['agent'])
    ledger.append(
        fixture['run'],
        'forced-run',
        {'override': 'force-weak-judge', 'reason': 'audit', 'strength_report': {'verdict': 'fail'}},
        runs_dir=runs_dir,
        agent=fixture['agent'],
    )
    assert len(ledger.read(fixture['run'], runs_dir=runs_dir)) == 2


def test_no_review_specific_field_names_remain_in_ledger_module() -> None:
    source = (ROOT / 'loop/ledger.py').read_text(encoding='utf-8')
    forbidden = ('reviewer', 'judge', 'canary', 'daydream', 'reviewbench', 'aacr', 'grounded_f1', 'wheel_sha256', 'make_check')
    tree = ast.parse(source)
    string_literals = {
        node.value for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
    }
    for term in forbidden:
        assert term not in string_literals, f'Review-specific string literal {term!r} found in loop/ledger.py'
        pattern = re.compile(rf'(?<![A-Za-z0-9_-]){re.escape(term)}(?![A-Za-z0-9_-])', re.IGNORECASE)
        assert not pattern.search(source), f'Review-specific token {term!r} found in loop/ledger.py'
    assert 'gate' not in ledger.RUN_START_ALLOWED
    assert 'gate' not in ledger.ITERATION_ALLOWED
    assert 'gate' not in ledger.FIELDS['iteration'][0] | ledger.FIELDS['iteration'][1]
