"""Tests for Ledger v2 (loop.ledger-entry.v2), Schema 1 compatibility, and chain integrity."""
from __future__ import annotations

import fcntl
import hashlib
import json
from collections.abc import Iterator
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from loop import contract, ledger

ROOT = Path(__file__).resolve().parents[1]
PATCH = 'diff --git a/harness.py b/harness.py\n--- a/harness.py\n+++ b/harness.py\n@@ -1 +1 @@\n-old\n+new\n'

RUN_START_V2 = {
    'settings': {'name': 'toy', 'primary_metric': {'name': 'accuracy', 'direction': 'maximize'}},
    'slots': {'agent': {'model': 'gpt-x'}, 'proposer': {'model': 'gpt-y'}},
    'baseline': {'commit': 'b' * 40, 'build_id': 'build-0'},
    'suite_commit': 'a' * 40,
}
LANDED = 'https://github.com/existential-birds/toy/pull/1'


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
            'url': LANDED,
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
            'url': LANDED,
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


def test_the_hash_chain_shows_an_edited_removed_or_torn_line(
    run_v2: tuple[Path, str], capsys: pytest.CaptureFixture[str]
) -> None:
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
    assert [entry['prev_sha256'] for entry in entries] == [
        None, *(hashlib.sha256(line).hexdigest() for line in raw_lines[:-1])
    ]
    assert (run_dir / 'patches/1.patch').read_text() == (run_dir / 'patches/2.patch').read_text() == PATCH

    # Both commands print the last line's hash, the only thing that shows an edit to that line.
    head_sha = hashlib.sha256(raw_lines[-1]).hexdigest()
    for command in ('verify', 'show'):
        assert ledger.main([command, '--runs-dir', str(runs_dir), run_name]) == 0
        assert head_sha in capsys.readouterr().out

    # A byte changed on line 2 breaks the chain at line 3.
    ledger_path = run_dir / 'ledger.jsonl'
    original = ledger_path.read_bytes()
    lines_with_nl = original.splitlines(keepends=True)
    mutated_line = bytearray(lines_with_nl[1])
    pos = mutated_line.index(b'operator override')
    mutated_line[pos] = ord('X')
    ledger_path.write_bytes(b''.join([lines_with_nl[0], bytes(mutated_line), *lines_with_nl[2:]]))
    with pytest.raises(ValueError, match=r'line 3: .*prev_sha256'):
        ledger.read(run_name, runs_dir=runs_dir)

    # So does a removed line, at the line that follows it.
    ledger_path.write_bytes(b''.join([lines_with_nl[0], *lines_with_nl[2:]]))
    with pytest.raises(ValueError, match=r'line 2: .*edited, removed or inserted'):
        ledger.read(run_name, runs_dir=runs_dir)

    # A last line without its newline is refused, for reading and for appending.
    ledger_path.write_bytes(original + b'{"schema_version": "loop.ledger-entry.v2"')
    with pytest.raises(ValueError, match='line 10 is torn'):
        ledger.read(run_name, runs_dir=runs_dir)
    with pytest.raises(ValueError, match='line 10 is torn'):
        ledger.append(run_name, 'stop', {'reason': 'budget'}, runs_dir=runs_dir, agent='toy')


def test_an_entry_the_run_cannot_hold_is_refused(tmp_path: Path, run_v2: tuple[Path, str]) -> None:
    def start(**changes: object) -> dict:
        return {key: value for key, value in (RUN_START_V2 | changes).items() if value is not None}

    for kind, payload, agent, match in (
        ('pause', {}, 'toy', 'Unknown ledger entry kind'),
        ('run-start', start(), '', 'non-empty agent'),
        ('run-start', start(), None, 'non-empty agent'),
        ('stop', {'reason': 'budget'}, 'toy', 'starts with a run-start'),
        ('run-start', start(settings=None), 'toy', 'requires a settings object'),
        ('run-start', start(slots=None), 'toy', 'requires slots'),
        ('run-start', start(baseline=None), 'toy', 'requires baseline identity'),
        ('run-start', start(suite_commit=None), 'toy', 'non-empty suite_commit'),
        ('run-start', start(extra_agent_data=1), 'toy', r"unknown fields \['extra_agent_data'\]"),
        ('refusal', {'reason': 'missing key'}, 'toy', 'requires precondition'),
        ('refusal', {'precondition': 'api_key'}, 'toy', 'non-empty reason'),
    ):
        with pytest.raises(ValueError, match=match):
            ledger.append('r1', kind, payload, runs_dir=tmp_path / 'fresh', agent=agent)

    # The run holds iteration 1, rejected, and iteration 2, accepted, confirmed, landed and merged.
    runs_dir, run_name = run_v2
    before = (runs_dir / run_name / 'ledger.jsonl').read_bytes()
    landing = {'url': 'https://example.invalid/pr/1', 'branch': 'loop/routing', 'commit': 'd' * 40}
    merge = {'url': 'https://example.invalid/pr/1', 'merge_commit': 'e' * 40}
    for kind, payload, agent, patch, match in (
        ('run-start', RUN_START_V2, 'toy', None, 'starts with one run-start'),
        ('stop', {'reason': 'budget'}, 'other-agent', None, 'does not match run agent'),
        ('override', {'reason': 'forced', 'report': {'verdict': 'fail'}}, 'toy', None, 'requires a non-empty override'),
        ('override', {'override': 'force-weak-judge'}, 'toy', None, 'failing report'),
        ('iteration', iteration_v2(1), 'toy', PATCH, 'Iteration 1 is already in the ledger'),
        ('iteration', iteration_v2(3), 'toy', None, 'saves its patch'),
        ('iteration', iteration_v2(3, with_candidate=False), 'toy', PATCH, 'saves its patch'),
        ('iteration', iteration_v2(3, 'kept'), 'toy', PATCH, 'iteration verdict'),
        ('iteration', iteration_v2(3) | {'scores': {'climb': {}, 'holdout': {}}}, 'toy', PATCH, 'check set only'),
        ('confirmation', {'iteration': 1, 'verdict': 'confirmed'}, 'toy', None, 'iteration 1 is not'),
        ('confirmation', {'iteration': 2, 'verdict': 'confirmed', 'holdout_score': 0.9}, 'toy', None, 'holdout_score'),
        ('confirmation', {'iteration': 2, 'verdict': 'confirmed 0.9'}, 'toy', None, 'is one word'),
        ('confirmation', {'iteration': 2, 'verdict': 'confirmed'}, 'toy', None, 'already confirmed'),
        ('landing', {'iteration': 1, **landing}, 'toy', None, 'Only a confirmed iteration is landed'),
        ('landing', {'iteration': 2, **landing}, 'toy', None, 'already landed'),
        ('merge', {'iteration': 1, **merge}, 'toy', None, 'was not landed as'),
        ('merge', {'iteration': 2, **merge, 'url': LANDED}, 'toy', None, 'already merged'),
        ('stop', {'reason': 'unknown-stop'}, 'toy', None, 'stop reason is one of'),
    ):
        with pytest.raises(ValueError, match=match):
            ledger.append(run_name, kind, payload, runs_dir=runs_dir, agent=agent, patch=patch)
    assert (runs_dir / run_name / 'ledger.jsonl').read_bytes() == before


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
    # Reading checks the recorded payloads too.
    ledger.read('run-val', runs_dir=runs_dir, payload_validator={'run-start': schema, 'iteration': iter_validator})
    schema['properties']['corpus_tag'] = {'const': 'v2'}
    with pytest.raises(ValueError, match='line 1: agent_payload failed schema validation'):
        ledger.read('run-val', runs_dir=runs_dir, payload_validator={'run-start': schema})


def test_a_run_can_declare_its_own_stop_reasons(tmp_path: Path) -> None:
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


def test_refusal_can_start_a_ledger_when_run_declines_to_start(tmp_path: Path) -> None:
    runs_dir = tmp_path / 'runs'
    entry = ledger.append(
        'run-refused',
        'refusal',
        {'gate': 'strength', 'reason': 'constant judge output'},
        runs_dir=runs_dir,
        agent='toy',
    )
    assert ledger.read('run-refused', runs_dir=runs_dir) == [entry]


def test_schema_1_can_be_read_but_not_resumed(
    run_v2: tuple[Path, str], capsys: pytest.CaptureFixture[str]
) -> None:
    runs_dir, v2_name = run_v2
    _write_v1_ledger(runs_dir / 'run-v1')

    assert ledger.main(['verify', '--runs-dir', str(runs_dir), 'run-v1']) == 0
    assert 'run-v1: 6 entries' in capsys.readouterr().out

    assert ledger.main(['ideas', '--runs-dir', str(runs_dir), 'run-v1', v2_name]) == 0
    idea_lines = capsys.readouterr().out.splitlines()
    assert idea_lines[0] == (
        'run-v1 #1 accepted-on-dev, then confirmed on held-out [handoff_loss] '
        'Keep hunk context. | files: prompts/review.md | reason: gain 0.03 over threshold 0.02'
    )
    assert [line.split(' [')[0] for line in idea_lines[1:]] == [
        f'{v2_name} #1 rejected', f'{v2_name} #2 accepted-on-dev, then confirmed on held-out']

    with pytest.raises(ValueError, match=r'schema_version 1'):
        ledger.read_for_resume('run-v1', runs_dir=runs_dir)
    with pytest.raises(ValueError, match=r'schema_version 1'):
        ledger.append('run-v1', 'stop', {'reason': 'plateau'}, runs_dir=runs_dir, agent='review')


def test_the_ledger_stays_locked_from_verifying_it_to_writing_the_line(
    run_v2: tuple[Path, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    runs_dir, run_name = run_v2
    steps: list[str] = []

    def while_locked(name: str) -> None:
        real = getattr(ledger, name)

        def step(*args: object, **kwargs: object) -> object:
            with open(runs_dir / run_name / 'ledger.jsonl', 'rb') as other_writer:
                with pytest.raises(BlockingIOError):
                    fcntl.flock(other_writer, fcntl.LOCK_EX | fcntl.LOCK_NB)
            steps.append(name)
            return real(*args, **kwargs)

        monkeypatch.setattr(ledger, name, step)

    while_locked('_verified')
    while_locked('_write')
    ledger.append(run_name, 'stop', {'reason': 'budget'}, runs_dir=runs_dir, agent='toy')
    assert steps == ['_verified', '_write']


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
    assert [entry['kind'] for entry in ledger.read(fixture['run'], runs_dir=runs_dir)] == [fixture['kind'], 'forced-run']


HASH = 'a' * 64
START = {
    'settings': {}, 'suite_commit': 'x', 'slots': {}, 'comparable_slots': {}, 'baseline': {'commit': 'x'},
    'baseline_commit': 'x', 'baseline_snapshot_sha256': HASH, 'baseline_summary_sha256': HASH,
    'noise_record_sha256': HASH, 'strength_report': {}, 'forced_weak_judge': False, 'stop_reasons': ['x'],
    'agent_payload': {},
}
ITERATION = {
    'iteration': 1, 'verdict': {'verdict': 'accepted-on-dev', 'reasons': []}, 'proposer': {},
    'proposal': {'hypothesis': 'x', 'category': 'x', 'prediction': 'x', 'rejection_criterion': 'x', 'evidence': [],
                 'files': []},
    'candidate': {'commit': 'x', 'patch_id': 'x', 'snapshot_sha256': HASH}, 'scores': {'climb': {}, 'check': {}},
    'cost': {}, 'validation': {'accepted': True, 'refusals': [], 'stage': 'x'},
    'diagnosis': {'bottleneck_stage': 'x', 'intended_behaviour': 'x', 'observed_signal': 'x', 'corrective_edit': 'x'},
    'snapshot': {'manifest_sha256': HASH, 'artifacts': []}, 'change_summary': {}, 'judge_unverified': True,
    'unverified_judge': True, 'agent_payload': {},
}
REPORTS = {'report': {}, 'strength_report': {}, 'detail': 'x'}
# In an order the ledger accepts: each kind is checked after the ones before it.
FULL_PAYLOADS = [
    ('run-start', START),
    ('iteration', ITERATION),
    ('confirmation', {'iteration': 1, 'verdict': 'confirmed'}),
    ('landing', {'iteration': 1, 'url': 'x', 'branch': 'x', 'commit': 'x', 'judge_unverified': True,
                 'unverified_judge': True}),
    ('merge', {'iteration': 1, 'url': 'x', 'merge_commit': 'x'}),
    ('refusal', {'precondition': 'x', 'gate': 'x', 'reason': 'x', 'detail': 'x', 'report': {}, 'missing': [],
                 'iteration': 1}),
    ('override', {'override': 'x', 'reason': 'x', 'operator': 'x', 'gate': 'x', **REPORTS}),
    ('forced-run', {'override': 'x', 'reason': 'x', 'operator': 'x', 'gate': 'x', **REPORTS}),
    ('strength', {'trigger': 'x', 'iteration': 1, 'verdict': 'x', **REPORTS}),
    ('stop', {'reason': 'x', 'detail': 'x'}),
]


def altered(payload: dict) -> Iterator[dict]:
    """The payload with a field added, and with each field, however deep, removed or given another value."""
    yield {**payload, 'unknown': 1}
    for key, value in payload.items():
        yield {name: kept for name, kept in payload.items() if name != key}
        for other in (None, True, 0, -1, 1.5, '', ' ', 'x', [], ['x'], [' '], [1], {}, {'a': ' '}, {'a': 'x'}):
            yield {**payload, key: other}
        if isinstance(value, dict):
            yield from ({**payload, key: inner} for inner in altered(value))


def test_the_published_schema_accepts_exactly_the_payloads_the_ledger_does() -> None:
    schema = Draft202012Validator(contract.load_schema('ledger_entry'))
    earlier: list[dict] = []
    disagreements = []
    for kind, full in FULL_PAYLOADS:
        # Without each field in turn as well, since some fields are only needed when another is absent.
        fuller = [full, *({name: kept for name, kept in full.items() if name != key} for key in full)]
        for payload in (full, *(changed for start in fuller for changed in altered(start))):
            entry = {'schema_version': ledger.SCHEMA_VERSION, 'agent': 'toy', 'run': 'run-1', 'prev_sha256': None,
                     'time': '2026-01-01T00:00:00Z', 'kind': kind, 'payload': payload}
            try:
                ledger._check_v2(kind, payload, earlier, agent='toy')
                accepted = True
            except ValueError:
                accepted = False
            assert accepted or payload is not full, kind
            if schema.is_valid(entry) != accepted:
                disagreements.append((kind, 'ledger' if accepted else 'schema', payload))
        earlier.append({'schema_version': ledger.SCHEMA_VERSION, 'kind': kind, 'agent': 'toy', 'payload': full})
    assert disagreements == []
