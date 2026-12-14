"""Validate the plug-in contract interfaces, JSON Schemas, and committed examples."""
from __future__ import annotations

import ast
from dataclasses import asdict
import json
from pathlib import Path

from jsonschema import Draft202012Validator, FormatChecker, ValidationError
import pytest

from loop import contract

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / 'tests/fixtures/loop_contract'
DAYDREAM_RUN = ROOT / 'tests/fixtures/daydream-run'

SCHEMA_EXAMPLES = (
    ('trial_record', 'trial_record.partial.json'),
    ('round_summary', 'round_summary.json'),
    ('ledger_entry', 'ledger_entry.json'),
    ('proposal', 'proposal.json'),
    ('evidence_pack', 'evidence_pack.json'),
    ('noise_record', 'noise_record.json'),
    ('strength_report', 'strength_report.json'),
    ('snapshot_manifest', 'snapshot_manifest.json'),
    ('records_manifest', 'records_manifest.json'),
)


def _validate(schema_name: str, instance: dict) -> None:
    schema = contract.load_schema(schema_name)
    Draft202012Validator.check_schema(schema)
    Draft202012Validator(schema, format_checker=FormatChecker()).validate(instance)


@pytest.mark.parametrize('schema_name,filename', SCHEMA_EXAMPLES)
def test_every_schema_validates_its_committed_example(schema_name: str, filename: str) -> None:
    example = json.loads((FIXTURES / filename).read_text(encoding='utf-8'))
    assert example['schema_version'] == contract.SCHEMA_VERSIONS[schema_name]
    _validate(schema_name, example)


def test_review_trial_record_built_from_existing_fixture_validates() -> None:
    review_result = json.loads((DAYDREAM_RUN / 'result.json').read_text(encoding='utf-8'))
    usage = review_result['usage']
    record = contract.TrialRecord(
        schema_version=contract.SCHEMA_VERSIONS['trial_record'],
        trial_id=f"review-fixture-{review_result['session_id']}",
        run_id='review-fixture-run',
        iteration=0,
        round_number=1,
        stage='climb',
        case_id='fixture_repo_pr_1',
        build_id=review_result['daydream_version'],
        status='complete',
        scored=True,
        usage=contract.TrialUsage(
            cost_usd=0.05,
            seconds=12.4,
            tokens=contract.TokenUsage(
                input_tokens=usage['prompt_tokens'],
                cache_tokens=usage['cached_tokens'],
                output_tokens=usage['completion_tokens'],
                total_tokens=usage['total_tokens'],
            ),
        ),
        metrics={'grounded_f1': 0.5, 'grounded_precision': 1.0, 'grounded_recall': 0.3333},
        started_at='2026-12-14T17:00:00Z',
        finished_at='2026-12-14T17:00:12Z',
        agent_payload={
            'result_schema_version': review_result['schema_version'],
            'session_id': review_result['session_id'],
            'findings': review_result['findings'],
            'reason_codes': review_result['reason_codes'],
        },
    )
    payload = asdict(record)
    _validate('trial_record', payload)
    assert payload['scored'] is True
    assert payload['agent_payload']['session_id'] == review_result['session_id']


def test_partial_unscored_trial_record_example_round_trips() -> None:
    raw = json.loads((FIXTURES / 'trial_record.partial.json').read_text(encoding='utf-8'))
    record = contract.TrialRecord(
        schema_version=raw['schema_version'],
        trial_id=raw['trial_id'],
        run_id=raw['run_id'],
        iteration=raw['iteration'],
        round_number=raw['round_number'],
        stage=raw['stage'],
        case_id=raw['case_id'],
        build_id=raw['build_id'],
        status=raw['status'],
        scored=raw['scored'],
        usage=contract.TrialUsage(
            cost_usd=raw['usage']['cost_usd'],
            seconds=raw['usage']['seconds'],
            tokens=contract.TokenUsage(**raw['usage']['tokens']),
        ),
        metrics=raw['metrics'],
        started_at=raw['started_at'],
        finished_at=raw['finished_at'],
        agent_payload=raw['agent_payload'],
    )
    assert record.status == 'incomplete'
    assert record.scored is False
    _validate('trial_record', asdict(record))


def test_ledger_v2_validates_all_entry_kinds_and_blocks_heldout_leakage() -> None:
    base = dict(
        schema_version=contract.SCHEMA_VERSIONS['ledger_entry'],
        agent='review',
        run='review-run-01',
        time='2026-12-14T18:10:00Z',
        prev_sha256='0' * 64,
    )
    valid_entries = [
        contract.LedgerEntry(
            kind='iteration',
            payload={
                'iteration': 1,
                'verdict': {'verdict': 'accepted-on-dev', 'reasons': ['gain exceeded threshold']},
                'scores': {'climb': {'gain': 0.06}, 'check': {'gain': 0.03}},
                'unverified_judge': True,
                'agent_payload': {'memorization_gap': 0.03},
            },
            **base,
        ),
        contract.LedgerEntry(kind='confirmation', payload={'iteration': 1, 'verdict': 'confirmed'}, **base),
        contract.LedgerEntry(
            kind='landing',
            payload={
                'iteration': 1,
                'url': 'https://github.com/existential-birds/daydream/pull/999',
                'branch': 'loop/preserve-verify-hunk-context',
                'commit': 'b' * 40,
                'unverified_judge': True,
            },
            **base,
        ),
        contract.LedgerEntry(
            kind='merge',
            payload={
                'iteration': 1,
                'url': 'https://github.com/existential-birds/daydream/pull/999',
                'merge_commit': 'c' * 40,
            },
            **base,
        ),
        contract.LedgerEntry(kind='stop', payload={'reason': 'winner-merged', 'detail': '#1 merged'}, **base),
        contract.LedgerEntry(
            kind='refusal',
            payload={'gate': 'strength', 'reason': 'judge failed canary sensitivity check'},
            **base,
        ),
        contract.LedgerEntry(
            kind='forced-run',
            payload={
                'override': 'force-weak-judge',
                'reason': 'operator audit approved temporary override',
                'strength_report': {'verdict': 'fail'},
            },
            **base,
        ),
    ]
    for entry in valid_entries:
        _validate('ledger_entry', asdict(entry))

    with pytest.raises(ValidationError):
        _validate(
            'ledger_entry',
            asdict(
                contract.LedgerEntry(
                    kind='confirmation',
                    payload={'iteration': 1, 'verdict': 'confirmed', 'holdout_score': 0.9},
                    **base,
                )
            ),
        )
    with pytest.raises(ValidationError):
        _validate(
            'ledger_entry',
            asdict(
                contract.LedgerEntry(
                    kind='iteration',
                    payload={
                        'iteration': 2,
                        'verdict': {'verdict': 'rejected', 'reasons': ['guard']},
                        'scores': {'climb': {}, 'holdout': {}},
                    },
                    **base,
                )
            ),
        )


def test_proposal_requires_four_field_diagnosis_and_evidence_pack_rejects_non_climb() -> None:
    proposal = json.loads((FIXTURES / 'proposal.json').read_text(encoding='utf-8'))
    for field in ('bottleneck_stage', 'intended_behaviour', 'observed_signal', 'corrective_edit'):
        broken = json.loads(json.dumps(proposal))
        del broken['diagnosis'][field]
        with pytest.raises(ValidationError):
            _validate('proposal', broken)

    pack = json.loads((FIXTURES / 'evidence_pack.json').read_text(encoding='utf-8'))
    for forbidden_split in ('check', 'holdout'):
        with pytest.raises(ValidationError):
            _validate('evidence_pack', {**pack, 'split': forbidden_split})


def test_loop_contract_imports_nothing_from_benchmarks() -> None:
    tree = ast.parse((ROOT / 'loop/contract.py').read_text(encoding='utf-8'))
    imported: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.append(node.module)
    assert not [name for name in imported if name == 'benchmarks' or name.startswith('benchmarks.')]


def test_contract_doc_covers_all_schemas_and_cli_commands() -> None:
    doc = (ROOT / 'docs/loop-contract.md').read_text(encoding='utf-8')
    for schema_version in contract.SCHEMA_VERSIONS.values():
        assert schema_version in doc
    for command in contract.CLI_COMMANDS:
        assert f'`{command}`' in doc
