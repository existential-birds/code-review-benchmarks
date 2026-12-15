"""Climb-only evidence pack builder for the toy date-normalization agent."""
from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
import statistics
from typing import Any

from loop import contract, evidence


def fill_evidence_pack(
    agent_settings: contract.AgentSettings,
    records: Sequence[contract.TrialRecord],
    summary: contract.RoundSummary,
    out_dir: Path,
) -> contract.EvidencePackEnvelope:
    """Build a read-only climb-only ``EvidencePackEnvelope`` from baseline trial records."""
    climb_set = set(agent_settings.splits.climb_cases)
    if summary.split != 'climb':
        raise ValueError(f'Refusing non-climb summary split {summary.split!r} in fill_evidence_pack')
    for cid in summary.cases:
        if cid not in climb_set:
            raise ValueError(f'Refusing non-climb summary case {cid!r} in fill_evidence_pack')

    by_case: dict[str, list[contract.TrialRecord]] = {}
    for rec in sorted(records, key=lambda item: (item.case_id, item.round_number)):
        if rec.stage != 'climb' or rec.case_id not in climb_set:
            raise ValueError(
                f'Refusing non-climb record ({rec.case_id!r}, stage={rec.stage!r}) in fill_evidence_pack'
            )
        by_case.setdefault(rec.case_id, []).append(rec)

    if not by_case:
        raise ValueError('fill_evidence_pack requires at least one climb TrialRecord')

    total_trials = len(records)
    scored_trials = sum(1 for rec in records if rec.scored)
    incomplete_trials = total_trials - scored_trials
    all_acc: list[float] = []
    all_len: list[float] = []
    for rec in records:
        if not rec.scored:
            continue
        acc_val = rec.metrics.get('accuracy')
        if acc_val is not None:
            all_acc.append(float(acc_val))
        len_val = rec.metrics.get('output_length')
        if len_val is not None:
            all_len.append(float(len_val))

    stage_totals_failures: dict[str, int] = {stage: 0 for stage in agent_settings.stage_names}
    case_entries: list[dict[str, Any]] = []
    case_files: dict[str, dict[str, Any]] = {}
    ranked_failures: list[dict[str, Any]] = []

    for cid in sorted(by_case):
        case_recs = sorted(by_case[cid], key=lambda item: item.round_number)
        scored_case = [rec for rec in case_recs if rec.scored]
        acc_vals: list[float] = []
        len_vals: list[float] = []
        for rec in scored_case:
            acc_val = rec.metrics.get('accuracy')
            if acc_val is not None:
                acc_vals.append(float(acc_val))
            len_val = rec.metrics.get('output_length')
            if len_val is not None:
                len_vals.append(float(len_val))
        case_acc = statistics.fmean(acc_vals) if acc_vals else 0.0
        case_len = statistics.fmean(len_vals) if len_vals else 0.0
        case_failures = sum(1 for val in acc_vals if val < 1.0) + (len(case_recs) - len(scored_case))

        first_payload = dict(case_recs[0].agent_payload or {})
        input_text = str(first_payload.get('input', ''))
        expected_text = str(first_payload.get('expected', ''))
        format_kind = str(first_payload.get('format_kind', 'unknown'))

        round_outputs: list[dict[str, Any]] = []
        case_stage_signals: dict[str, dict[str, Any]] = {}

        for stage in agent_settings.stage_names:
            stage_fail = 0
            if stage == agent_settings.stage_names[-1]:
                stage_fail = case_failures
            else:
                for rec in case_recs:
                    payload = rec.agent_payload or {}
                    stage_out = (payload.get('stage_outputs') or {}).get(stage)
                    if not rec.scored or not isinstance(stage_out, str) or not stage_out.strip():
                        stage_fail += 1
                    elif expected_text and expected_text not in stage_out and rec.metrics.get('accuracy', 0.0) == 0.0:
                        stage_fail += 1
            stage_totals_failures[stage] = stage_totals_failures.get(stage, 0) + stage_fail
            case_stage_signals[stage] = {
                'trials_observed': len(case_recs),
                'failures': stage_fail,
                'summary': (
                    f'{stage} observed {len(case_recs)} trial(s), {stage_fail} failure(s) '
                    f'on {format_kind}'
                ),
                'metrics': {'accuracy': case_acc, 'avg_output_length': case_len},
            }

        for rec in case_recs:
            payload = dict(rec.agent_payload or {})
            round_outputs.append({
                'round_number': rec.round_number,
                'scored': rec.scored,
                'status': rec.status,
                'output': payload.get('output'),
                'stage_outputs': dict(payload.get('stage_outputs') or {}),
                'accuracy': rec.metrics.get('accuracy'),
                'output_length': rec.metrics.get('output_length'),
                'evidence_id': f'ev:toy:{cid}:r{rec.round_number}',
            })

        case_entry: dict[str, Any] = {
            'case_id': cid,
            'evidence_id': f'cases/{cid}.json',
            'format_kind': format_kind,
            'input': input_text,
            'expected': expected_text,
            'rounds': len(case_recs),
            'scored_rounds': len(scored_case),
            'accuracy': case_acc,
            'avg_output_length': case_len,
            'failures': case_failures,
            'stage_signals': case_stage_signals,
            'outputs': round_outputs,
        }
        case_entries.append(case_entry)
        case_files[cid] = case_entry
        if case_failures > 0:
            ranked_failures.append({
                'case_id': cid,
                'evidence_id': f'cases/{cid}.json',
                'format_kind': format_kind,
                'accuracy': case_acc,
                'avg_output_length': case_len,
                'failures': case_failures,
            })

    ranked_failures.sort(key=lambda item: (float(item['accuracy']), -float(item['avg_output_length']), str(item['case_id'])))

    stage_signals = {
        stage: contract.StageSignal(
            trials_observed=total_trials,
            failures=stage_totals_failures[stage],
            summary=(
                f'Stage {stage!r}: {total_trials} climb trial(s), '
                f'{stage_totals_failures[stage]} failure(s)'
            ),
            metrics={
                'accuracy': statistics.fmean(all_acc) if all_acc else 0.0,
                'avg_output_length': statistics.fmean(all_len) if all_len else 0.0,
            },
        )
        for stage in agent_settings.stage_names
    }

    totals: dict[str, Any] = {
        'cases': len(case_entries),
        'trials': total_trials,
        'scored_trials': scored_trials,
        'incomplete_trials': incomplete_trials,
        'accuracy': statistics.fmean(all_acc) if all_acc else 0.0,
        'avg_output_length': statistics.fmean(all_len) if all_len else 0.0,
        'ranked_failures': ranked_failures,
    }

    envelope_dict = evidence.build_envelope(
        agent_settings,
        baseline_build_id=summary.build_id,
        rounds_count=len(summary.rounds),
        totals=totals,
        stage_signals=stage_signals,
        cases=case_entries,
    )
    if not Path(out_dir).exists():
        evidence.write_pack(
            agent_settings,
            out_dir,
            envelope=envelope_dict,
            case_files=case_files,
            readme=(
                '# Toy Date-Normalization Evidence Pack\n\n'
                f'{evidence.NOTICE}\n\n'
                'Built strictly from climb-split baseline trials.\n'
            ),
        )

    return contract.EvidencePackEnvelope(
        schema_version=str(envelope_dict['schema_version']),
        notice=str(envelope_dict['notice']),
        agent=str(envelope_dict['agent']),
        split='climb',
        corpus_version=str(envelope_dict['corpus_version']),
        baseline_build_id=str(envelope_dict['baseline_build_id']),
        rounds=int(envelope_dict['rounds']),
        totals=dict(envelope_dict['totals']),
        stage_signals=stage_signals,
        cases=tuple(envelope_dict['cases']),
        trial_refs=tuple(envelope_dict['trial_refs']),
        labels_ref=envelope_dict['labels_ref'],
    )
