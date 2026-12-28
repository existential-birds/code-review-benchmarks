"""The ledger: an append-only hash-chained record of every iteration of a loop run.

A run keeps ``ledger.jsonl`` and ``patches/<n>.patch`` under its run folder inside
``runs_dir``. Each line under schema ``loop.ledger-entry.v2`` is one JSON object with
``schema_version``, ``agent``, ``run``, ``time`` (UTC, ISO 8601), ``prev_sha256`` (the
SHA-256 of the previous line's bytes without its newline; ``null`` on the first line),
``kind`` and ``payload``:

- ``run-start``: ``settings``, ``slots`` (or ``comparable_slots``), ``baseline`` identity
  (or ``baseline_commit``), ``suite_commit``, optional snapshot/summary/noise hashes,
  optional ``strength_report``, optional ``forced_weak_judge``, optional ``stop_reasons``
  declared by the agent, and optional ``agent_payload`` validated by an adapter schema or
  callable.
- ``iteration``: ``iteration`` (positive int) and ``verdict`` (``verdict`` in
  ``accepted-on-dev`` / ``rejected`` / ``invalid`` and ``reasons`` list). Optional fields
  as reached: ``proposer``, ``proposal``, ``candidate`` (whose patch is saved as
  ``patches/<n>.patch``), ``scores`` (``climb`` and optional ``check``), ``cost``,
  reserved fields (``validation``, ``diagnosis``, ``snapshot``, ``change_summary``,
  ``judge_unverified`` / ``unverified_judge``), and ``agent_payload``.
- ``confirmation``: ``iteration`` and ``verdict`` (``confirmed``, ``not-confirmed`` or
  ``regressed``) with no held-out scores.
- ``stop``: ``reason`` (one of ``CORE_STOPS`` or an agent-declared stop reason) and
  optional ``detail``.
- ``landing``: ``iteration``, ``url``, ``branch``, ``commit``, and optional
  ``judge_unverified`` / ``unverified_judge``.
- ``merge``: ``iteration``, ``url``, and ``merge_commit``.
- ``refusal``: declined to start or continue unattended, recording ``precondition`` (or
  ``gate``), ``reason``, and optional ``detail`` / ``report`` / ``missing`` /
  ``iteration``.
- ``override`` (also accepted as ``forced-run``): operator forced a run, recording
  ``override``, the failing ``report`` (or ``strength_report``), and optional
  ``reason`` / ``operator`` / ``gate`` / ``detail``.

Schema 1 ledgers remain readable and verifiable for ``verify``, ``show``, and ``ideas``,
while resuming a Schema 1 run is refused with an error naming ``schema_version`` 1.

    python -m loop.ledger verify | show | ideas [--runs-dir DIR] <run>...
"""
from __future__ import annotations

import argparse
from collections.abc import Callable, Mapping, Sequence
from contextvars import ContextVar
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import sys
from typing import Any

SCHEMA_VERSION = 'loop.ledger-entry.v2'
LEGACY_SCHEMA_VERSION = 1
RUNS = Path(__file__).resolve().parents[1] / 'loop-runs'

V1_KINDS = ('run-start', 'iteration', 'confirmation', 'stop', 'landing', 'merge')
KINDS = (*V1_KINDS, 'refusal', 'override', 'forced-run', 'strength')
VERDICTS = ('accepted-on-dev', 'rejected', 'invalid')
CONFIRMATIONS = ('confirmed', 'not-confirmed', 'regressed')
CORE_STOPS = (
    'plateau',
    'budget',
    'held-out-regression',
    'judge-drift',
    'strength-check-failed',
    'winner-awaiting-merge',
    'winner-merged',
    'held-out-worn',
    'infrastructure',
)
STOPS = CORE_STOPS

DIAGNOSIS_FIELDS = ('bottleneck_stage', 'intended_behaviour', 'observed_signal', 'corrective_edit')
PROPOSAL_STRINGS = ('hypothesis', 'category', 'prediction', 'rejection_criterion')
PROPOSAL_LISTS = ('evidence', 'files')
PROPOSAL_OPTIONAL = {'schema_version', 'diagnosis', 'change', 'quality_guardrails', 'message', 'differs_from'}
ENVELOPE_KEYS = frozenset({'schema_version', 'agent', 'run', 'time', 'prev_sha256', 'kind', 'payload'})

# Generic field sets kept for callers inspecting legacy required keys.
FIELDS: dict[str, tuple[set[str], set[str]]] = {
    'run-start': ({'settings', 'suite_commit', 'baseline_commit', 'baseline_summary_sha256'}, {'slots'}),
    'iteration': ({'iteration', 'verdict'}, {'proposal', 'proposer', 'candidate', 'scores', 'cost'}),
    'confirmation': ({'iteration', 'verdict'}, set()),
    'stop': ({'reason'}, {'detail'}),
    'landing': ({'iteration', 'url', 'branch', 'commit'}, set()),
    'merge': ({'iteration', 'url', 'merge_commit'}, set()),
}

RUN_START_OPTIONAL = frozenset({
    'slots',
    'comparable_slots',
    'baseline',
    'baseline_commit',
    'baseline_snapshot_sha256',
    'baseline_summary_sha256',
    'noise_record_sha256',
    'strength_report',
    'forced_weak_judge',
    'stop_reasons',
    'agent_payload',
})
RUN_START_ALLOWED = frozenset({'settings', 'suite_commit'}) | RUN_START_OPTIONAL

ITERATION_ALLOWED = frozenset({
    'iteration',
    'verdict',
    'proposer',
    'proposal',
    'candidate',
    'scores',
    'cost',
    'validation',
    'diagnosis',
    'snapshot',
    'change_summary',
    'judge_unverified',
    'unverified_judge',
    'agent_payload',
})
LANDING_ALLOWED = frozenset({'iteration', 'url', 'branch', 'commit', 'judge_unverified', 'unverified_judge'})
MERGE_ALLOWED = frozenset({'iteration', 'url', 'merge_commit'})
STOP_ALLOWED = frozenset({'reason', 'detail'})
REFUSAL_ALLOWED = frozenset({'precondition', 'gate', 'reason', 'detail', 'report', 'missing', 'iteration'})
OVERRIDE_ALLOWED = frozenset({'override', 'report', 'strength_report', 'reason', 'operator', 'gate', 'detail'})
STRENGTH_ALLOWED = frozenset({'report', 'strength_report', 'trigger', 'iteration', 'verdict', 'detail'})

_HEX64 = re.compile(r'^[0-9a-f]{64}$')
_SCHEMA_KEYWORDS = frozenset({'$schema', '$id', 'type', 'properties', 'required', 'additionalProperties', 'allOf',
                              'oneOf', 'anyOf'})
_AFTER_APPEND: ContextVar[Callable[[Path, str], None] | None] = ContextVar('_AFTER_LEDGER_APPEND', default=None)

PayloadValidator = Mapping[str, Any] | Callable[[dict[str, Any]], Any]


def _sha256(line: bytes) -> str:
    return hashlib.sha256(line).hexdigest()


def _strings(value: object) -> bool:
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


def _nonempty_str(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _is_hex64(value: object) -> bool:
    return isinstance(value, str) and bool(_HEX64.fullmatch(value))


def _refuse_constant(name: str) -> None:
    raise ValueError(f'{name} is not strict JSON')


def _body(entry: Mapping[str, Any]) -> Mapping[str, Any]:
    return entry['payload'] if entry.get('schema_version') == SCHEMA_VERSION else entry


def _run_name(name: str) -> str:
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]*', name):
        raise argparse.ArgumentTypeError(f'A run is a folder name (no path separators): {name!r}')
    return name


def run_path(run: str | Path, runs_dir: Path | None = None) -> Path:
    """Resolve a run directory, validating the run name when ``runs_dir`` is supplied."""
    if runs_dir is None:
        return Path(run)
    name = run.name if isinstance(run, Path) and run.parent == Path('.') else str(run)
    try:
        validated = _run_name(name)
    except argparse.ArgumentTypeError as error:
        raise ValueError(str(error)) from None
    return Path(runs_dir) / validated


def _validate_agent_payload(kind: str, agent_payload: Any, validator: PayloadValidator | None) -> None:
    if not isinstance(agent_payload, dict):
        raise ValueError('agent_payload must be a JSON object')
    if validator is None:
        return
    chosen: Any = validator
    if isinstance(validator, Mapping) and validator and set(validator) <= set(KINDS) and not (
            set(validator) & _SCHEMA_KEYWORDS):
        chosen = validator.get(kind)
        if chosen is None:
            return
    if isinstance(chosen, Mapping):
        from jsonschema import (  # type: ignore[import-untyped]
            Draft202012Validator,
            ValidationError as JsonSchemaValidationError,
        )

        try:
            Draft202012Validator.check_schema(chosen)
            Draft202012Validator(chosen).validate(agent_payload)
        except JsonSchemaValidationError as error:
            raise ValueError(f'agent_payload failed schema validation: {error.message}') from None
        return
    if callable(chosen):
        outcome = chosen(agent_payload)
        if outcome is False:
            raise ValueError('agent_payload failed adapter validation')
        return
    raise TypeError(f'payload_validator must be a JSON Schema mapping or callable, got {type(chosen).__name__}')


def _check_verdict(verdict: object) -> None:
    if (not isinstance(verdict, dict) or set(verdict) != {'verdict', 'reasons'}
            or verdict['verdict'] not in VERDICTS or not _strings(verdict['reasons'])):
        raise ValueError(f'An iteration verdict is exactly {{"verdict": one of {VERDICTS}, "reasons": [str]}}: '
                         f'{verdict!r}')


def _check_proposal(proposal: object) -> None:
    required = set(PROPOSAL_STRINGS) | set(PROPOSAL_LISTS)
    if (not isinstance(proposal, dict) or not required <= set(proposal)
            or not all(isinstance(proposal[key], str) for key in PROPOSAL_STRINGS)
            or not all(_strings(proposal[key]) for key in PROPOSAL_LISTS)):
        raise ValueError(f'A proposal needs {sorted(required)}: strings, with lists of strings for '
                         f'{list(PROPOSAL_LISTS)}')


def _check_candidate(candidate: object) -> None:
    if (not isinstance(candidate, dict) or not {'commit', 'patch_id'} <= set(candidate)
            or not _nonempty_str(candidate['commit']) or not _nonempty_str(candidate['patch_id'])):
        raise ValueError('A candidate needs non-empty commit and patch_id')
    if 'snapshot_sha256' in candidate and candidate['snapshot_sha256'] is not None and not _is_hex64(
            candidate['snapshot_sha256']):
        raise ValueError('candidate.snapshot_sha256 must be a 64-character lowercase hex SHA-256')


def _check_scores(scores: object) -> None:
    if (not isinstance(scores, dict) or 'climb' not in scores or not set(scores) <= {'climb', 'check'}
            or not all(isinstance(score, dict) for score in scores.values())):
        raise ValueError(f'Scores hold the climb set and, when run, the check set only: {scores!r}')


def _check_diagnosis(diagnosis: object) -> None:
    if (not isinstance(diagnosis, dict) or set(diagnosis) != set(DIAGNOSIS_FIELDS)
            or not all(_nonempty_str(diagnosis[key]) for key in DIAGNOSIS_FIELDS)):
        raise ValueError(f'diagnosis must hold non-empty strings {list(DIAGNOSIS_FIELDS)}: {diagnosis!r}')


def _check_validation(validation: object) -> None:
    if not isinstance(validation, dict):
        raise ValueError(f'validation must be a JSON object: {validation!r}')
    if 'accepted' in validation and type(validation['accepted']) is not bool:
        raise ValueError('validation.accepted must be a boolean')
    if 'refusals' in validation and not isinstance(validation['refusals'], list):
        raise ValueError('validation.refusals must be a list')
    if 'stage' in validation and validation['stage'] is not None and not _nonempty_str(validation['stage']):
        raise ValueError('validation.stage must be a non-empty string')


def _check_snapshot(snapshot: object) -> None:
    if not isinstance(snapshot, dict):
        raise ValueError(f'snapshot must be a JSON object: {snapshot!r}')
    if 'manifest_sha256' in snapshot and snapshot['manifest_sha256'] is not None and not _is_hex64(
            snapshot['manifest_sha256']):
        raise ValueError('snapshot.manifest_sha256 must be a 64-character lowercase hex SHA-256')
    if 'artifacts' in snapshot and not isinstance(snapshot['artifacts'], list):
        raise ValueError('snapshot.artifacts must be a list')


def _declared_stop_reasons(earlier: Sequence[Mapping[str, Any]], extra: Sequence[str] | None = None) -> set[str]:
    reasons = set(CORE_STOPS)
    if extra:
        reasons.update(extra)
    for entry in earlier:
        if entry.get('kind') == 'run-start':
            declared = _body(entry).get('stop_reasons')
            if isinstance(declared, list):
                reasons.update(item for item in declared if isinstance(item, str))
    return reasons


def _check_v1(kind: object, fields: dict[str, Any], earlier: list[dict[str, Any]],
              stop_reasons: Sequence[str] | None = None) -> None:
    """Validate a Schema 1 entry using generic structural invariants."""
    if not isinstance(kind, str) or kind not in V1_KINDS:
        raise ValueError(f'Unknown ledger entry kind: {kind}')
    if bool(earlier) == (kind == 'run-start'):
        raise ValueError('A ledger starts with one run-start entry, and only there')
    if kind == 'run-start':
        required = {'settings', 'suite_commit', 'baseline_commit', 'baseline_summary_sha256'}
        if not required <= set(fields):
            raise ValueError(f'A run-start entry holds {sorted(required)}: got {sorted(fields)}')
        if not isinstance(fields['settings'], dict):
            raise ValueError('run-start settings must be a JSON object')
        for key in ('suite_commit', 'baseline_commit', 'baseline_summary_sha256'):
            if not _nonempty_str(fields[key]):
                raise ValueError(f'run-start {key} must be a non-empty string')
        if 'slots' in fields and not isinstance(fields['slots'], dict):
            raise ValueError('run-start slots must be a JSON object')
        return
    if kind == 'stop':
        if not set(fields) <= {'reason', 'detail'} or 'reason' not in fields:
            raise ValueError(f"A stop entry holds ['reason'] and may add ['detail']: got {sorted(fields)}")
        if not isinstance(fields['reason'], str) or not isinstance(fields.get('detail', ''), str):
            raise ValueError(f'A stop reason is a string: {fields["reason"]!r}')
        allowed_stops = _declared_stop_reasons(earlier, stop_reasons)
        if fields['reason'] not in allowed_stops:
            raise ValueError(f'A stop reason is one of {tuple(sorted(allowed_stops))}: {fields["reason"]!r}')
        return
    n = fields.get('iteration')
    if type(n) is not int or n < 1:
        raise ValueError(f'An iteration number is a positive integer: {n!r}')
    iterations = {entry['iteration']: entry for entry in earlier if entry['kind'] == 'iteration'}
    if kind == 'iteration':
        if not {'iteration', 'verdict'} <= set(fields):
            raise ValueError(f'An iteration entry holds iteration and verdict: got {sorted(fields)}')
        if n in iterations:
            raise ValueError(f'Iteration {n} is already in the ledger')
        _check_verdict(fields['verdict'])
        if 'proposal' in fields and fields['proposal'] is not None:
            _check_proposal(fields['proposal'])
        if 'candidate' in fields and fields['candidate'] is not None:
            _check_candidate(fields['candidate'])
        if 'scores' in fields and fields['scores'] is not None:
            _check_scores(fields['scores'])
    elif kind == 'confirmation':
        if set(fields) != {'iteration', 'verdict'}:
            raise ValueError(f"A confirmation entry holds ['iteration', 'verdict'] only: got {sorted(fields)}")
        if fields['verdict'] not in CONFIRMATIONS:
            raise ValueError(f'A confirmation is one word, {CONFIRMATIONS}: {fields["verdict"]!r}')
        if iterations.get(n, {}).get('verdict', {}).get('verdict') != 'accepted-on-dev':
            raise ValueError(f'Only an iteration accepted on dev is confirmed, and iteration {n} is not')
        if any(entry['kind'] == 'confirmation' and entry['iteration'] == n for entry in earlier):
            raise ValueError(f'Iteration {n} is already confirmed')
    elif kind in ('landing', 'merge'):
        req = {'iteration', 'url', 'branch', 'commit'} if kind == 'landing' else {'iteration', 'url', 'merge_commit'}
        if set(fields) != req:
            raise ValueError(f'A {kind} entry holds {sorted(req)} only: got {sorted(fields)}')
        if not all(_nonempty_str(fields[key]) for key in req - {'iteration'}):
            raise ValueError(f'A {kind} entry holds strings besides its iteration number')
        landed = [entry['url'] for entry in earlier if entry['kind'] == 'landing' and entry['iteration'] == n]
        if kind == 'landing':
            if not any(entry['kind'] == 'confirmation' and entry['iteration'] == n and entry['verdict'] == 'confirmed'
                       for entry in earlier):
                raise ValueError(f'Only a confirmed iteration is landed, and iteration {n} is not')
            if landed:
                raise ValueError(f'Iteration {n} is already landed: {landed[0]}')
        else:
            if landed != [fields['url']]:
                raise ValueError(f'Iteration {n} was not landed as {fields["url"]}')
            if any(entry['kind'] == 'merge' and entry['iteration'] == n for entry in earlier):
                raise ValueError(f'Iteration {n} is already merged')


def _check_v2(
    kind: object,
    payload: object,
    earlier: list[dict[str, Any]],
    *,
    agent: object,
    payload_validator: PayloadValidator | None = None,
    stop_reasons: Sequence[str] | None = None,
) -> None:
    """Validate a Schema 2 entry payload and ordering invariants."""
    if not _nonempty_str(agent):
        raise ValueError(f'A {SCHEMA_VERSION} entry requires a non-empty agent name: {agent!r}')
    if earlier and earlier[0].get('agent') != agent:
        raise ValueError(f'Entry agent {agent!r} does not match run agent {earlier[0].get("agent")!r}')
    if not isinstance(kind, str) or kind not in KINDS:
        raise ValueError(f'Unknown ledger entry kind: {kind}')
    if not isinstance(payload, dict):
        raise ValueError(f'A {kind} payload must be a JSON object')

    has_start = any(entry['kind'] == 'run-start' for entry in earlier)
    if kind == 'run-start':
        if has_start:
            raise ValueError('A ledger starts with one run-start entry, and only there')
        unknown = set(payload) - RUN_START_ALLOWED
        if unknown:
            raise ValueError(f'A run-start entry has unknown fields {sorted(unknown)}; put agent-specific data in '
                             'agent_payload')
        if not isinstance(payload.get('settings'), dict):
            raise ValueError('A run-start entry requires a settings object')
        if not _nonempty_str(payload.get('suite_commit')):
            raise ValueError('A run-start entry requires a non-empty suite_commit')
        if 'slots' not in payload and 'comparable_slots' not in payload:
            raise ValueError('A run-start entry requires slots (or comparable_slots)')
        if 'slots' in payload and not isinstance(payload['slots'], (dict, list)):
            raise ValueError('run-start slots must be a JSON object or list')
        if 'comparable_slots' in payload and not isinstance(payload['comparable_slots'], dict):
            raise ValueError('run-start comparable_slots must be a JSON object')
        baseline = payload.get('baseline')
        baseline_commit = payload.get('baseline_commit')
        if baseline is None and baseline_commit is None:
            raise ValueError('A run-start entry requires baseline identity (baseline or baseline_commit)')
        if baseline is not None:
            if isinstance(baseline, dict):
                if not any(_nonempty_str(val) for val in baseline.values()):
                    raise ValueError('run-start baseline must contain at least one non-empty identity field')
            elif not _nonempty_str(baseline):
                raise ValueError('run-start baseline must be a non-empty string or object')
        if baseline_commit is not None and not _nonempty_str(baseline_commit):
            raise ValueError('run-start baseline_commit must be a non-empty string')
        for hash_key in ('baseline_snapshot_sha256', 'baseline_summary_sha256', 'noise_record_sha256'):
            if hash_key in payload and payload[hash_key] is not None and not _is_hex64(payload[hash_key]):
                raise ValueError(f'run-start {hash_key} must be a 64-character lowercase hex SHA-256')
        if 'strength_report' in payload and payload['strength_report'] is not None and not isinstance(
                payload['strength_report'], dict):
            raise ValueError('run-start strength_report must be a JSON object or null')
        if 'forced_weak_judge' in payload and payload['forced_weak_judge'] is not None and (
                type(payload['forced_weak_judge']) is not bool):
            raise ValueError('run-start forced_weak_judge must be a boolean')
        if 'stop_reasons' in payload and payload['stop_reasons'] is not None:
            declared = payload['stop_reasons']
            if not isinstance(declared, list) or not all(_nonempty_str(item) for item in declared):
                raise ValueError('run-start stop_reasons must be a list of non-empty strings')
        if 'agent_payload' in payload and payload['agent_payload'] is not None:
            _validate_agent_payload(kind, payload['agent_payload'], payload_validator)
        elif payload_validator is not None:
            _validate_agent_payload(kind, {}, payload_validator)
        return

    if not has_start and kind != 'refusal':
        raise ValueError('A ledger starts with a run-start entry before recording other events')

    if kind == 'refusal':
        unknown = set(payload) - REFUSAL_ALLOWED
        if unknown:
            raise ValueError(f'A refusal entry has unknown fields {sorted(unknown)}')
        if not _nonempty_str(payload.get('reason')):
            raise ValueError('A refusal entry requires a non-empty reason')
        if 'precondition' not in payload and 'gate' not in payload:
            raise ValueError('A refusal entry requires precondition (or gate)')
        if 'precondition' in payload and not _nonempty_str(payload['precondition']):
            raise ValueError('refusal precondition must be a non-empty string')
        if 'gate' in payload and not _nonempty_str(payload['gate']):
            raise ValueError('refusal gate must be a non-empty string')
        if 'detail' in payload and payload['detail'] is not None and not isinstance(payload['detail'], str):
            raise ValueError('refusal detail must be a string')
        if 'report' in payload and payload['report'] is not None and not isinstance(payload['report'], dict):
            raise ValueError('refusal report must be a JSON object or null')
        if 'missing' in payload and payload['missing'] is not None and not (
                isinstance(payload['missing'], str) or _strings(payload['missing'])):
            raise ValueError('refusal missing must be a string or list of strings')
        if 'iteration' in payload and payload['iteration'] is not None and (
                type(payload['iteration']) is not int or payload['iteration'] < 1):
            raise ValueError('refusal iteration must be a positive integer')
        return

    if kind in ('override', 'forced-run'):
        unknown = set(payload) - OVERRIDE_ALLOWED
        if unknown:
            raise ValueError(f'An {kind} entry has unknown fields {sorted(unknown)}')
        if not _nonempty_str(payload.get('override')):
            raise ValueError(f'An {kind} entry requires a non-empty override field')
        reports = [payload[key] for key in ('report', 'strength_report') if key in payload]
        if not reports or not all(isinstance(report, dict) for report in reports):
            raise ValueError(f'An {kind} entry requires a failing report (report or strength_report) object')
        for text_key in ('reason', 'operator', 'gate', 'detail'):
            if text_key in payload and payload[text_key] is not None and not isinstance(payload[text_key], str):
                raise ValueError(f'{kind} {text_key} must be a string')
        return

    if kind == 'strength':
        unknown = set(payload) - STRENGTH_ALLOWED
        if unknown:
            raise ValueError(f'A strength entry has unknown fields {sorted(unknown)}')
        reports = [payload[key] for key in ('report', 'strength_report') if key in payload]
        if not reports or not all(isinstance(report, dict) for report in reports):
            raise ValueError('A strength entry requires a report (report or strength_report) object')
        for text_key in ('trigger', 'verdict'):
            if text_key in payload and payload[text_key] is not None and not _nonempty_str(payload[text_key]):
                raise ValueError(f'strength {text_key} must be a non-empty string')
        if 'detail' in payload and payload['detail'] is not None and not isinstance(payload['detail'], str):
            raise ValueError('strength detail must be a string')
        if 'iteration' in payload and payload['iteration'] is not None and (
                type(payload['iteration']) is not int or payload['iteration'] < 0):
            raise ValueError('strength iteration must be a non-negative integer')
        return

    if kind == 'stop':
        unknown = set(payload) - STOP_ALLOWED
        if unknown or 'reason' not in payload:
            raise ValueError(f"A stop entry holds ['reason'] and may add ['detail']: got {sorted(payload)}")
        if not _nonempty_str(payload['reason']) or not isinstance(payload.get('detail', ''), str):
            raise ValueError(f'A stop reason is a non-empty string: {payload["reason"]!r}')
        allowed_stops = _declared_stop_reasons(earlier, stop_reasons)
        if payload['reason'] not in allowed_stops:
            raise ValueError(f'A stop reason is one of {tuple(sorted(allowed_stops))}: {payload["reason"]!r}')
        return

    n = payload.get('iteration')
    if type(n) is not int or n < 1:
        raise ValueError(f'An iteration number is a positive integer: {n!r}')
    iterations = {entry['payload']['iteration']: entry['payload']
                  for entry in earlier if entry['kind'] == 'iteration'}

    if kind == 'iteration':
        unknown = set(payload) - ITERATION_ALLOWED
        if unknown or not {'iteration', 'verdict'} <= set(payload):
            raise ValueError(f'An iteration entry requires iteration and verdict (unknown: {sorted(unknown)})')
        if n in iterations:
            raise ValueError(f'Iteration {n} is already in the ledger')
        _check_verdict(payload['verdict'])
        if 'proposer' in payload and payload['proposer'] is not None and not isinstance(payload['proposer'], dict):
            raise ValueError('iteration proposer must be a JSON object or null')
        if 'proposal' in payload and payload['proposal'] is not None:
            _check_proposal(payload['proposal'])
        if 'candidate' in payload and payload['candidate'] is not None:
            _check_candidate(payload['candidate'])
        if 'scores' in payload and payload['scores'] is not None:
            _check_scores(payload['scores'])
        if 'cost' in payload and payload['cost'] is not None and not isinstance(payload['cost'], dict):
            raise ValueError('iteration cost must be a JSON object or null')
        if 'validation' in payload and payload['validation'] is not None:
            _check_validation(payload['validation'])
        if 'diagnosis' in payload and payload['diagnosis'] is not None:
            _check_diagnosis(payload['diagnosis'])
        if 'snapshot' in payload and payload['snapshot'] is not None:
            _check_snapshot(payload['snapshot'])
        if 'change_summary' in payload and payload['change_summary'] is not None and not isinstance(
                payload['change_summary'], dict):
            raise ValueError('iteration change_summary must be a JSON object or null')
        for flag_key in ('judge_unverified', 'unverified_judge'):
            if flag_key in payload and payload[flag_key] is not None and type(payload[flag_key]) is not bool:
                raise ValueError(f'iteration {flag_key} must be a boolean or null')
        if 'agent_payload' in payload and payload['agent_payload'] is not None:
            _validate_agent_payload(kind, payload['agent_payload'], payload_validator)
        return

    if kind == 'confirmation':
        if set(payload) != {'iteration', 'verdict'}:
            raise ValueError(f"A confirmation entry holds ['iteration', 'verdict'] only: got {sorted(payload)}")
        if payload['verdict'] not in CONFIRMATIONS:
            raise ValueError(f'A confirmation is one word, {CONFIRMATIONS}: {payload["verdict"]!r}')
        if iterations.get(n, {}).get('verdict', {}).get('verdict') != 'accepted-on-dev':
            raise ValueError(f'Only an iteration accepted on dev is confirmed, and iteration {n} is not')
        if any(entry['kind'] == 'confirmation' and entry['payload']['iteration'] == n for entry in earlier):
            raise ValueError(f'Iteration {n} is already confirmed')
        return

    if kind == 'landing':
        unknown = set(payload) - LANDING_ALLOWED
        required = {'iteration', 'url', 'branch', 'commit'}
        if unknown or not required <= set(payload):
            raise ValueError(f'A landing entry holds {sorted(required)} (unknown: {sorted(unknown)})')
        if not all(_nonempty_str(payload[key]) for key in required - {'iteration'}):
            raise ValueError('A landing entry holds non-empty strings besides its iteration number')
        for flag_key in ('judge_unverified', 'unverified_judge'):
            if flag_key in payload and payload[flag_key] is not None and type(payload[flag_key]) is not bool:
                raise ValueError(f'landing {flag_key} must be a boolean or null')
        if not any(entry['kind'] == 'confirmation' and entry['payload']['iteration'] == n
                   and entry['payload']['verdict'] == 'confirmed' for entry in earlier):
            raise ValueError(f'Only a confirmed iteration is landed, and iteration {n} is not')
        landed = [entry['payload']['url'] for entry in earlier
                  if entry['kind'] == 'landing' and entry['payload']['iteration'] == n]
        if landed:
            raise ValueError(f'Iteration {n} is already landed: {landed[0]}')
        return

    if kind == 'merge':
        if set(payload) != MERGE_ALLOWED:
            raise ValueError(f'A merge entry holds {sorted(MERGE_ALLOWED)} only: got {sorted(payload)}')
        if not all(_nonempty_str(payload[key]) for key in MERGE_ALLOWED - {'iteration'}):
            raise ValueError('A merge entry holds non-empty strings besides its iteration number')
        landed = [entry['payload']['url'] for entry in earlier
                  if entry['kind'] == 'landing' and entry['payload']['iteration'] == n]
        if landed != [payload['url']]:
            raise ValueError(f'Iteration {n} was not landed as {payload["url"]}')
        if any(entry['kind'] == 'merge' and entry['payload']['iteration'] == n for entry in earlier):
            raise ValueError(f'Iteration {n} is already merged')


def _verified(
    run: str | Path,
    *,
    runs_dir: Path | None = None,
    payload_validator: PayloadValidator | None = None,
    stop_reasons: Sequence[str] | None = None,
) -> tuple[list[dict[str, Any]], list[bytes]]:
    folder = run_path(run, runs_dir)
    path = folder / 'ledger.jsonl'
    lines = (path.read_bytes() if path.exists() else b'').split(b'\n')
    if lines[-1]:
        raise ValueError(f'{path}: line {len(lines)} is torn (no newline), probably by a crash while '
                         f'writing. The ledger is append-only, so a person must decide what to do with it: '
                         f'{lines[-1][:200]!r}')
    lines.pop()
    entries: list[dict[str, Any]] = []
    ledger_version: int | str | None = None
    for number, line in enumerate(lines, 1):
        try:
            try:
                entry = json.loads(line, parse_constant=_refuse_constant)
            except json.JSONDecodeError:
                entry = None
            if not isinstance(entry, dict):
                raise ValueError('it is not a JSON object')
            if entry.get('prev_sha256') != (_sha256(lines[number - 2]) if number > 1 else None):
                raise ValueError("its prev_sha256 is not the previous line's SHA-256, so a line was "
                                 'edited, removed or inserted')
            if entry.get('run') != folder.name:
                raise ValueError(f'it is not an entry of run {folder.name}')
            if not _nonempty_str(entry.get('time')):
                raise ValueError('it has no time')
            version = entry.get('schema_version')
            if version not in (LEGACY_SCHEMA_VERSION, SCHEMA_VERSION):
                raise ValueError(f'unsupported schema_version {version!r}; expected {SCHEMA_VERSION!r} or '
                                 f'{LEGACY_SCHEMA_VERSION}')
            if ledger_version is None:
                ledger_version = version
            elif version != ledger_version:
                raise ValueError(f'mixed schema_version {version!r} in a {ledger_version!r} ledger')

            if version == LEGACY_SCHEMA_VERSION:
                fields = {key: value for key, value in entry.items()
                          if key not in ('schema_version', 'run', 'time', 'prev_sha256', 'kind')}
                _check_v1(entry.get('kind'), fields, entries, stop_reasons=stop_reasons)
            else:
                unknown_env = set(entry) - ENVELOPE_KEYS
                missing_env = ENVELOPE_KEYS - set(entry)
                if unknown_env or missing_env:
                    raise ValueError(f'invalid envelope keys (missing {sorted(missing_env)}, '
                                     f'unknown {sorted(unknown_env)})')
                _check_v2(
                    entry.get('kind'),
                    entry.get('payload'),
                    entries,
                    agent=entry.get('agent'),
                    payload_validator=payload_validator,
                    stop_reasons=stop_reasons,
                )
        except ValueError as error:
            raise ValueError(f'{path}: line {number}: {error}') from None
        entries.append(entry)
    return entries, lines


def read(
    run: str | Path,
    *,
    runs_dir: Path | None = None,
    payload_validator: PayloadValidator | None = None,
    stop_reasons: Sequence[str] | None = None,
    allow_v1: bool = True,
) -> list[dict[str, Any]]:
    """Every entry of a run's ledger, after verifying the chain and each entry."""
    entries = _verified(
        run,
        runs_dir=runs_dir,
        payload_validator=payload_validator,
        stop_reasons=stop_reasons,
    )[0]
    if not allow_v1 and entries and entries[0].get('schema_version') == LEGACY_SCHEMA_VERSION:
        folder = run_path(run, runs_dir)
        raise ValueError(f'Cannot use {folder.name} on {SCHEMA_VERSION}: ledger uses schema_version 1')
    return entries


def read_for_resume(
    run: str | Path,
    *,
    runs_dir: Path | None = None,
    agent: str | None = None,
    payload_validator: PayloadValidator | None = None,
    stop_reasons: Sequence[str] | None = None,
) -> list[dict[str, Any]]:
    """Verify and return a ledger for resuming, refusing Schema 1 runs."""
    folder = run_path(run, runs_dir)
    entries = _verified(
        folder,
        payload_validator=payload_validator,
        stop_reasons=stop_reasons,
    )[0]
    if not entries:
        raise ValueError(f'No ledger at {folder / "ledger.jsonl"}; start a run before resuming')
    version = entries[0].get('schema_version')
    if version == LEGACY_SCHEMA_VERSION:
        raise ValueError(f'Cannot resume run {folder.name}: ledger uses schema_version 1, which cannot be resumed '
                         f'on {SCHEMA_VERSION} (cutover happens between runs)')
    if agent is not None and entries[0].get('agent') != agent:
        raise ValueError(f'Cannot resume run {folder.name}: started for agent {entries[0].get("agent")!r}, '
                         f'not {agent!r}')
    return entries


def _write(file: Any, data: bytes) -> None:
    file.write(data)
    file.flush()
    os.fsync(file.fileno())


def _is_legacy_v1_start(kind: str, fields: Mapping[str, Any]) -> bool:
    return (
        kind == 'run-start'
        and 'agent' not in fields
        and 'baseline' not in fields
        and 'comparable_slots' not in fields
        and {'settings', 'suite_commit', 'baseline_commit', 'baseline_summary_sha256'} <= set(fields)
    )


def append(
    run: str | Path,
    kind: str,
    fields: Mapping[str, Any],
    patch: str | None = None,
    *,
    runs_dir: Path | None = None,
    agent: str | None = None,
    payload_validator: PayloadValidator | None = None,
    stop_reasons: Sequence[str] | None = None,
    schema_version: str | int | None = None,
) -> dict[str, Any]:
    """Check and append one entry, saving an iteration's patch first; return the entry.

    The ledger stays locked from verifying it to writing the line, so two writers
    can't both chain to the same line.
    """
    folder = run_path(run, runs_dir)
    folder.mkdir(parents=True, exist_ok=True)
    with open(folder / 'ledger.jsonl', 'ab') as ledger_file:
        fcntl.flock(ledger_file, fcntl.LOCK_EX)
        entries, lines = _verified(
            folder,
            payload_validator=payload_validator,
            stop_reasons=stop_reasons,
        )
        explicit_v2 = (
            agent is not None
            or schema_version in (SCHEMA_VERSION, 2)
            or runs_dir is not None
            or payload_validator is not None
            or stop_reasons is not None
            or kind in ('refusal', 'override', 'forced-run', 'strength')
        )
        if entries:
            existing_version = entries[0]['schema_version']
            if existing_version == LEGACY_SCHEMA_VERSION:
                if explicit_v2:
                    raise ValueError(f'Cannot resume or append {SCHEMA_VERSION} entry to {folder.name}: ledger uses '
                                     'schema_version 1, which cannot be resumed')
                use_v2 = False
            else:
                if schema_version == LEGACY_SCHEMA_VERSION:
                    raise ValueError(f'Cannot append schema_version 1 entry to {SCHEMA_VERSION} ledger {folder.name}')
                use_v2 = True
        elif schema_version == LEGACY_SCHEMA_VERSION:
            use_v2 = False
        elif explicit_v2:
            use_v2 = True
        else:
            use_v2 = not _is_legacy_v1_start(kind, fields)

        payload_dict = dict(fields)
        if use_v2:
            effective_agent = agent
            if effective_agent is None and entries:
                effective_agent = entries[0].get('agent')
            if effective_agent is None and 'agent' in payload_dict and kind == 'run-start':
                effective_agent = payload_dict.pop('agent')
            _check_v2(
                kind,
                payload_dict,
                entries,
                agent=effective_agent,
                payload_validator=payload_validator,
                stop_reasons=stop_reasons,
            )
            has_candidate = kind == 'iteration' and payload_dict.get('candidate') is not None
            if (patch is None) != (not has_candidate):
                raise ValueError('An iteration with a candidate saves its patch, and only then')
            entry: dict[str, Any] = {
                'schema_version': SCHEMA_VERSION,
                'agent': effective_agent,
                'run': folder.name,
                'time': datetime.now(timezone.utc).isoformat(timespec='seconds'),
                'prev_sha256': _sha256(lines[-1]) if lines else None,
                'kind': kind,
                'payload': payload_dict,
            }
            iteration_num = payload_dict.get('iteration')
        else:
            _check_v1(kind, payload_dict, entries, stop_reasons=stop_reasons)
            has_candidate = kind == 'iteration' and payload_dict.get('candidate') is not None
            if (patch is None) != (not has_candidate):
                raise ValueError('An iteration with a candidate saves its patch, and only then')
            entry = {
                'schema_version': LEGACY_SCHEMA_VERSION,
                'run': folder.name,
                'time': datetime.now(timezone.utc).isoformat(timespec='seconds'),
                'prev_sha256': _sha256(lines[-1]) if lines else None,
                'kind': kind,
                **payload_dict,
            }
            iteration_num = payload_dict.get('iteration')

        line = json.dumps(entry, allow_nan=False).encode()
        if patch is not None:
            (folder / 'patches').mkdir(exist_ok=True)
            with open(folder / 'patches' / f'{iteration_num}.patch', 'wb') as file:
                # The bytes Git gave, even those that aren't UTF-8 and were read back as surrogates.
                _write(file, patch.encode('utf-8', 'surrogateescape'))
        _write(ledger_file, line + b'\n')
    after_append = _AFTER_APPEND.get()
    if after_append is not None:
        after_append(folder, kind)
    return entry


def _one_line(text: str) -> str:
    return ' '.join(text.split())


def ideas(runs: Sequence[str | Path], *, runs_dir: Path | None = None) -> list[str]:
    """One line per past proposal: hypothesis, category, files touched, verdict and reason.

    Works on both Schema 1 and Schema 2 ledgers. A run with no ledger yet has no proposals.
    """
    lines: list[str] = []
    for run in runs:
        folder = run_path(run, runs_dir)
        entries = read(folder)
        confirmed = {
            _body(entry)['iteration']: _body(entry)['verdict']
            for entry in entries if entry['kind'] == 'confirmation'
        }
        for entry in entries:
            if entry['kind'] != 'iteration':
                continue
            body = _body(entry)
            proposal = body.get('proposal')
            if not proposal:
                continue
            verdict_obj = body['verdict']
            verdict = verdict_obj['verdict']
            iteration_num = body['iteration']
            if iteration_num in confirmed:
                verdict += f', then {confirmed[iteration_num]} on held-out'
            lines.append(_one_line(
                f'{folder.name} #{iteration_num} {verdict} [{proposal["category"]}] '
                f'{proposal["hypothesis"]} | files: {", ".join(proposal["files"])} '
                f'| reason: {"; ".join(verdict_obj["reasons"]) or "none given"}'
            ))
    return lines


def verify(
    run: str | Path,
    *,
    runs_dir: Path | None = None,
    payload_validator: PayloadValidator | None = None,
    stop_reasons: Sequence[str] | None = None,
) -> tuple[list[dict[str, Any]], list[bytes]]:
    """Verify a run's ledger chain and entries, refusing empty ledgers."""
    folder = run_path(run, runs_dir)
    entries, lines = _verified(
        folder,
        payload_validator=payload_validator,
        stop_reasons=stop_reasons,
    )
    if not entries:
        raise ValueError(f'No ledger entries in {folder / "ledger.jsonl"}')
    return entries, lines


def show(run: str | Path, *, runs_dir: Path | None = None) -> str:
    """Format a verified ledger with line numbers and SHA-256 digests."""
    folder = run_path(run, runs_dir)
    entries, lines = verify(folder)
    return '\n'.join(
        f'# {folder.name} line {number} sha256 {_sha256(line)}\n{json.dumps(entry, indent=2)}'
        for number, (line, entry) in enumerate(zip(lines, entries), 1)
    )


def main(argv: list[str] | None = None, *, runs_dir: Path | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('command', choices=('verify', 'show', 'ideas'))
    parser.add_argument('--runs-dir', type=Path, default=None, help='Directory holding run folders')
    parser.add_argument('runs', nargs='+', type=_run_name, metavar='run')
    arguments = parser.parse_args(argv)
    base_dir = arguments.runs_dir if arguments.runs_dir is not None else (runs_dir if runs_dir is not None else RUNS)
    runs = [base_dir / name for name in arguments.runs]
    try:
        if arguments.command == 'ideas':
            for line in ideas(runs):
                print(line)
            return 0
        for run in runs:
            entries, lines = verify(run)
            if arguments.command == 'verify':
                print(f'{run.name}: {len(entries)} entries, chain intact, last line sha256 {_sha256(lines[-1])}')
            else:
                print(show(run))
    except ValueError as error:
        print(error, file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
