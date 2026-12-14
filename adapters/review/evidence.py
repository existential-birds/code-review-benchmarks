"""Build the review adapter's climb-only evidence pack from recorded baseline trials.

    .venv/bin/python -m adapters.review.evidence --summary artifacts/loop/<baseline>/summary.json --out <folder>

This module moves the review-specific evidence collection out of ``loop.evidence``
and fills the core ``EvidencePackEnvelope`` (``loop.evidence-pack.v1``) with
Daydream's declared phases (``explore``, ``verify``, ``synthesize``).
"""
from __future__ import annotations

import argparse
from collections import Counter
from collections.abc import Mapping, Sequence
import json
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile
from typing import Any

from benchmarks.daydream import rounds as shared
from benchmarks.daydream.entrypoint import _line
from benchmarks.reviewbench import report
from loop import contract, evidence, rounds, settings

RUN_ID = re.compile(r'[A-Za-z0-9._-]+')
RUN_SCHEMA = 'daydream.run.v6'
# The trace-analysis skill refuses label text longer than this (cohort.py's MAX_LABEL_TEXT).
MAX_LABEL_TEXT = 2000
# A ruling in ReviewBench's scores.details.json, as the skill's labels name it.
LABELS = {'matched_tp': 'matched', 'novel_tp': 'valid_unmatched', 'matched_fp': 'wrong', 'novel_fp': 'wrong'}
COPIES = ('committed-review.json', 'review-summary.json')
SUMMARY = ('counts', 'budget_stops', 'retries', 'phases')
CATEGORIES = (
    'environment_scope',
    'investigation_loop',
    'handoff_loss',
    'verification_gap',
    'budget_allocation',
    'finding_quality',
    'backend_lifecycle',
    'capture_failure',
)
NOTICE = evidence.NOTICE
README = f"""# Evidence pack

{NOTICE}

Built by `python -m adapters.review.evidence` from the climb set's baseline rounds only.

- `index.json`: `EvidencePackEnvelope` (`loop.evidence-pack.v1`) with totals, per-stage
  signals (`explore`, `verify`, `synthesize`), and cases ranked by reference findings missed
  and by findings ruled wrong.
- `cases/<case>.json`: what each case missed, sent wrong and matched over its scored
  rounds (missed or wrong in at least half of them), its incomplete rounds, per-stage
  signals, and each round's counts and usage from Daydream's `review-summary.json`.
- `trials/<case>/round-<n>/`: the trial's run record, sealed review and review summary.
- `proposals.json`: earlier proposals and their verdicts in the current run set.
- `labels.jsonl`: the judge's rulings as independent labels. Freeze them with every
  trial folder, since each label names its run:

      python3 "$SKILL/scripts/cohort.py" select trials/*/* --labels labels.jsonl

A missed reference finding's text longer than {MAX_LABEL_TEXT} characters is cut to fit.
"""


def _json(path: Path) -> Any:
    return json.loads(path.read_text(encoding='utf-8'))


def _recurring(seen: set[int], scored: int) -> bool:
    """Seen in at least half of the case's scored rounds."""
    return scored > 0 and 2 * len(seen) >= scored


def _record(trial: Path) -> tuple[Path, str, set[str] | None] | None:
    """The trial's one run record: its file, run ID and finding item UIDs."""
    lines = [
        (path, line)
        for path in sorted((trial / 'agent/dataset/runs').glob('*.jsonl'))
        for line in path.read_text(encoding='utf-8').splitlines()
        if line.strip()
    ]
    if not lines:
        return None
    if len(lines) != 1:
        raise ValueError(f'{trial}: expected one run record, found {len(lines)}')
    path, line = lines[0]
    record = json.loads(line)
    if record.get('schema_version') != RUN_SCHEMA:
        raise ValueError(f'{trial}: its run record is not {RUN_SCHEMA}, the format of Daydream 0.46.0 and later')
    run_id = record['run_id']
    # The run record is written inside the reviewer's sandbox: its run_id names one folder, never a path.
    if not isinstance(run_id, str) or not RUN_ID.fullmatch(run_id) or run_id in ('.', '..'):
        raise ValueError(f'{trial}: refusing a run_id that is not a plain folder name: {run_id!r}')
    findings = record.get('findings') or {}
    if findings.get('status') != 'available':
        # Withheld, failed or unavailable: the skill would refuse any label for this run, so it gets none.
        return path, run_id, None
    items = (findings.get('value') or {}).get('items') or []
    return path, run_id, {item.get('item_uid') for item in items}


def _rulings(trial: Path, execution: dict[str, Any], uids: set[str] | None) -> list[tuple[dict[str, Any], str]]:
    """Each finding the judge ruled on, with the item_uid of the retained finding it was sent from."""
    details = _json(trial / 'verifier/scores.details.json')
    if len(details) != 1:
        raise ValueError(f'{trial}: expected the details of one pull request')
    judged = details[0]['candidate_findings']
    # The entrypoint sends every retained finding with a line, in order, and omits the rest.
    sent = [item for item in execution['retained_findings'] if _line(item) is not None]
    if len(sent) != len(judged) or any(
        (item['file'], item['line']) != (finding['file'], finding['start_line'])
        for item, finding in zip(sent, judged)
    ):
        raise ValueError(f"{trial}: the judged findings don't match the retained findings sent")
    if uids is not None and not {item['item_uid'] for item in sent} <= uids:
        raise ValueError(f"{trial}: a retained finding is not in the run record's findings")
    return [(finding, item['item_uid']) for item, finding in zip(sent, judged)]


def _trial(
    trial: Path,
    outcome: dict[str, Any],
    number: int,
    golden: list[dict[str, Any]],
    source: str,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """One trial's outcome, rulings, missed reference findings and labels."""
    try:
        execution = _json(trial / 'agent/execution.json')
    except (OSError, ValueError):
        execution = {}
    found = _record(trial)
    run_id = found[1] if found else None
    deep = trial / 'agent/daydream/runs' / str(run_id) / 'deep'
    for path in ([found[0], deep] if found else []):
        # A linked folder could point at another trial's evidence, held out or check-set.
        if not path.resolve().is_relative_to(trial.resolve()):
            raise ValueError(f'{trial}: refusing evidence from outside the trial: {path}')
    summary = _json(deep / 'review-summary.json') if found and (deep / 'review-summary.json').is_file() else None
    # Daydream's result file, as the entrypoint kept it: its state and why the review is incomplete.
    result = execution.get('result') or {}
    entry: dict[str, Any] = dict(
        round=number,
        run_id=run_id,
        status=outcome['status'],
        scored=outcome['reward'] is not None,
        analysis_state=result.get('state'),
        reason_codes=result.get('reason_codes'),
        folder=f'trials/{outcome["task"]}/round-{number}' if found else None,
        review_summary={key: summary[key] for key in SUMMARY} if summary else None,
        omitted_findings=int(execution.get('omitted_findings') or 0),
    )
    entry['copies'] = [found[0]] + [deep / name for name in COPIES if (deep / name).is_file()] if found else []
    # A scored trial whose run record wasn't captured keeps its rulings; it just gets no labels.
    entry['rulings'] = _rulings(trial, execution, found[2] if found else None) if entry['scored'] else []
    covered = {index for finding, _ in entry['rulings'] for index in finding['covered_golden_indices']}
    entry['missed'] = [
        index for index, reference in enumerate(golden)
        if entry['scored'] and reference['tp_fp'] == 'tp' and index not in covered
    ]
    labels = []
    if found and found[2] is not None:
        labels = [
            dict(run_id=run_id, item_uid=uid, label=LABELS[finding['status']], source=source)
            for finding, uid in entry['rulings']
        ]
        issues = {_issue(golden[index]['message']) for index in entry['missed']} - {''}
        labels += [dict(run_id=run_id, label='missed', issue=issue, source=source) for issue in sorted(issues)]
    return entry, labels


def _issue(text: str) -> str:
    text = text.strip()
    return text if len(text) <= MAX_LABEL_TEXT else text[:MAX_LABEL_TEXT - 1] + '…'


def _phase_entry(review_summary: Mapping[str, Any] | None, *names: str) -> Mapping[str, Any]:
    if not isinstance(review_summary, Mapping):
        return {}
    phases = review_summary.get('phases')
    if not isinstance(phases, Mapping):
        return {}
    for name in names:
        if isinstance(phases.get(name), Mapping):
            return phases[name]
    return {}


def _stage_signals_for(
    trials: Sequence[Mapping[str, Any]],
    *,
    missed_count: int,
    wrong_count: int,
    matched_count: int,
    stage_names: Sequence[str],
) -> dict[str, dict[str, Any]]:
    """Build per-stage signals for Daydream's phases (``explore``, ``verify``, ``synthesize``)."""
    signals: dict[str, dict[str, Any]] = {}
    trials_count = len(trials)
    for stage in stage_names:
        if stage == 'explore':
            phases = [_phase_entry(t.get('review_summary'), 'review', 'explore') for t in trials]
            targets = [
                ((t.get('review_summary') or {}).get('counts') or {}).get('targets') or {}
                for t in trials
            ]
            claims = [
                ((t.get('review_summary') or {}).get('counts') or {}).get('claims') or {}
                for t in trials
            ]
            stops = sum(
                int(sum(((t.get('review_summary') or {}).get('budget_stops') or {}).values()))
                for t in trials
            )
            failures = sum(
                1 for t in trials
                if t.get('status') == 'incomplete'
                or sum(((t.get('review_summary') or {}).get('budget_stops') or {}).values()) > 0
            )
            planned = sum(int(tg.get('planned') or 0) for tg in targets)
            reviewed = sum(int(tg.get('reviewed') or 0) for tg in targets)
            not_reviewed = sum(int(tg.get('not_reviewed') or 0) for tg in targets)
            proposed = sum(int(cl.get('proposed') or 0) for cl in claims)
            signals[stage] = {
                'trials_observed': trials_count,
                'failures': failures,
                'summary': (
                    f'{trials_count} trial(s), {reviewed}/{planned} targets reviewed, '
                    f'{proposed} claims proposed, {failures} incomplete/budget stops.'
                ),
                'metrics': {
                    'cost_usd': round(sum(float(p.get('cost_usd') or 0.0) for p in phases), 6),
                    'wall_seconds': round(sum(float(p.get('wall_seconds') or 0.0) for p in phases), 3),
                    'targets_planned': float(planned),
                    'targets_reviewed': float(reviewed),
                    'targets_not_reviewed': float(not_reviewed),
                    'claims_proposed': float(proposed),
                    'budget_stops': float(stops),
                },
            }
        elif stage == 'verify':
            phases = [_phase_entry(t.get('review_summary'), 'arbiter', 'verify') for t in trials]
            claims = [
                ((t.get('review_summary') or {}).get('counts') or {}).get('claims') or {}
                for t in trials
            ]
            confirmed = sum(int(cl.get('confirmed') or 0) for cl in claims)
            rejected = sum(int(cl.get('rejected') or 0) for cl in claims)
            unresolved = sum(int(cl.get('unresolved') or 0) for cl in claims)
            signals[stage] = {
                'trials_observed': trials_count,
                'failures': wrong_count,
                'summary': (
                    f'{confirmed} confirmed, {rejected} rejected, {unresolved} unresolved claims; '
                    f'{wrong_count} recurring wrong finding(s).'
                ),
                'metrics': {
                    'cost_usd': round(sum(float(p.get('cost_usd') or 0.0) for p in phases), 6),
                    'wall_seconds': round(sum(float(p.get('wall_seconds') or 0.0) for p in phases), 3),
                    'claims_confirmed': float(confirmed),
                    'claims_rejected': float(rejected),
                    'claims_unresolved': float(unresolved),
                    'wrong_findings': float(wrong_count),
                },
            }
        elif stage == 'synthesize':
            findings = [
                ((t.get('review_summary') or {}).get('counts') or {}).get('findings') or {}
                for t in trials
            ]
            confirmed = sum(int(f.get('confirmed') or 0) for f in findings)
            delivered = sum(int(f.get('delivered') or 0) for f in findings)
            omitted = sum(int(t.get('omitted_findings') or 0) for t in trials)
            signals[stage] = {
                'trials_observed': trials_count,
                'failures': missed_count,
                'summary': (
                    f'{confirmed} confirmed, {delivered} delivered, {omitted} omitted; '
                    f'{missed_count} recurring missed and {matched_count} matched reference finding(s).'
                ),
                'metrics': {
                    'findings_confirmed': float(confirmed),
                    'findings_delivered': float(delivered),
                    'omitted_findings': float(omitted),
                    'missed_findings': float(missed_count),
                    'matched_findings': float(matched_count),
                },
            }
        else:
            signals[stage] = {
                'trials_observed': trials_count,
                'failures': 0,
                'summary': f'Stage {stage!r} observed across {trials_count} trial(s).',
                'metrics': {},
            }
    return signals


def _case(
    case: str,
    trials: list[dict[str, Any]],
    golden: list[dict[str, Any]],
    rounds_count: int,
    *,
    stage_names: Sequence[str],
) -> dict[str, Any]:
    """A case's evidence over its scored rounds."""
    scored = sum(trial['scored'] for trial in trials)
    missed: dict[int, set[int]] = {}
    wrong: dict[tuple[str, int], list[dict[str, Any]]] = {}
    matched: dict[int, list[dict[str, Any]]] = {}
    for trial in trials:
        for index in trial['missed']:
            missed.setdefault(index, set()).add(trial['round'])
        for finding, uid in trial['rulings']:
            sent = dict(
                round=trial['round'],
                run_id=trial['run_id'],
                item_uid=uid,
                ruling=finding['status'],
                message=finding['message'],
            )
            if LABELS[finding['status']] == 'wrong':
                wrong.setdefault((finding['file'], finding['start_line']), []).append(sent)
            elif finding['status'] == 'matched_tp':
                matched.setdefault(finding['matched_golden_index'], []).append(sent)

    def reference(index: int) -> dict[str, Any]:
        return dict(
            reference=index,
            **{
                key: golden[index].get(key)
                for key in ('file', 'start_line', 'end_line', 'severity', 'category', 'message')
            },
        )

    missed_list = [
        dict(
            **reference(index),
            rounds=sorted(seen),
            evidence_id=f'ev:review:{case}:missed:{index}',
        )
        for index, seen in sorted(missed.items())
        if _recurring(seen, scored)
    ]
    wrong_list = [
        dict(
            file=file,
            line=line,
            rounds=sorted({sent['round'] for sent in findings}),
            findings=findings,
            evidence_id=f'ev:review:{case}:wrong:{file}:{line}',
        )
        for (file, line), findings in sorted(wrong.items())
        if _recurring({sent['round'] for sent in findings}, scored)
    ]
    matched_list = [
        dict(
            **reference(index),
            rounds=sorted({sent['round'] for sent in findings}),
            findings=findings,
            evidence_id=f'ev:review:{case}:matched:{index}',
        )
        for index, findings in sorted(matched.items())
    ]

    stage_signals = _stage_signals_for(
        trials,
        missed_count=len(missed_list),
        wrong_count=len(wrong_list),
        matched_count=len(matched_list),
        stage_names=stage_names,
    )

    return dict(
        case=case,
        evidence_id=f'cases/{case}.json',
        rounds=rounds_count,
        scored_rounds=scored,
        stage_signals=stage_signals,
        missed=missed_list,
        wrong=wrong_list,
        matched=matched_list,
        incomplete=[
            {key: trial[key] for key in ('round', 'run_id', 'analysis_state', 'reason_codes')}
            for trial in trials
            if trial['status'] == 'incomplete'
        ],
        trials=[
            {key: trial[key] for key in ('round', 'run_id', 'status', 'scored', 'folder', 'review_summary')}
            for trial in trials
        ],
    )


def collect(
    summary_path: Path,
    *,
    loaded: settings.Settings | None = None,
) -> tuple[dict[str, Any], dict[str, dict[str, Any]], list[dict[str, Any]], dict[str, list[Path]]]:
    """Read and check everything before anything is written: the envelope index, each case, the labels and the copies."""
    active_settings = settings.load() if loaded is None else loaded
    summary = _json(Path(summary_path))
    catalog = Path(summary['catalog'])
    listing = _json(catalog / 'catalog.json')
    if summary['catalog_identity'].get('split') != 'dev' or listing.get('split') != 'dev':
        raise ValueError(f"Refusing {catalog}: the proposer reads the dev split's climb set only")
    climb = set(active_settings.splits.climb_cases)
    if outside := sorted(set(listing['tasks']) - climb):
        raise ValueError(f'Refusing cases outside loop/climb.txt: {outside}')
    if not summary.get('rounds'):
        raise ValueError(f'{summary_path} has no finished rounds')
    source = f'ReviewBench judge {listing["judge"]}'
    golden: dict[str, list[dict[str, Any]]] = {}
    for case in listing['tasks']:
        files = list((catalog / case / 'tests/golden').glob('*.json'))
        if len(files) != 1:
            raise ValueError(f'{catalog / case}: expected one golden file')
        golden[case] = _json(files[0])['findings']
    trials: dict[str, list[dict[str, Any]]] = {case: [] for case in listing['tasks']}
    labels: list[dict[str, Any]] = []
    for entry in summary['rounds']:
        for result in sorted((rounds.JOBS / entry['job']).glob('*/result.json')):
            outcome = shared.read_trial(result.parent, report.trial_ratios)
            case = outcome['task']
            if case not in climb or case not in trials:
                raise ValueError(f'Refusing {result.parent}: {case} is outside loop/climb.txt or the catalog')
            if any(trial['round'] == entry['round'] for trial in trials[case]):
                raise ValueError(f'{entry["job"]} is not one pass (-k 1) over the catalog')
            trial, found = _trial(result.parent, outcome, entry['round'], golden[case], source)
            trials[case].append(trial)
            labels += found

    stage_names = active_settings.stage_names
    rounds_count = len(summary['rounds'])
    cases = {
        case: _case(case, found, golden[case], rounds_count, stage_names=stage_names)
        for case, found in trials.items()
    }
    copies = {
        f'trials/{case}/round-{trial["round"]}': trial['copies']
        for case, found in trials.items()
        for trial in found
        if trial['copies']
    }

    def ranking(first: str, second: str) -> list[dict[str, Any]]:
        return [
            dict(case=case, missed=len(cases[case]['missed']), wrong=len(cases[case]['wrong']))
            for case in sorted(cases, key=lambda name: (-len(cases[name][first]), -len(cases[name][second]), name))
        ]

    every = [trial for found in trials.values() for trial in found]
    total_missed = sum(len(case['missed']) for case in cases.values())
    total_wrong = sum(len(case['wrong']) for case in cases.values())
    total_matched = sum(len(case['matched']) for case in cases.values())
    pack_stage_signals = _stage_signals_for(
        every,
        missed_count=total_missed,
        wrong_count=total_wrong,
        matched_count=total_matched,
        stage_names=stage_names,
    )
    by_missed = ranking('missed', 'wrong')
    by_wrong = ranking('wrong', 'missed')
    case_summaries = [
        {
            'case': item['case'],
            'evidence_id': f'cases/{item["case"]}.json',
            'rounds': cases[item['case']]['rounds'],
            'scored_rounds': cases[item['case']]['scored_rounds'],
            'missed': item['missed'],
            'wrong': item['wrong'],
            'matched': len(cases[item['case']]['matched']),
            'incomplete': len(cases[item['case']]['incomplete']),
            'stage_signals': cases[item['case']]['stage_signals'],
        }
        for item in by_missed
    ]
    totals = dict(
        cases=len(cases),
        trials=len(every),
        scored_trials=sum(trial['scored'] for trial in every),
        incomplete_trials=sum(trial['status'] == 'incomplete' for trial in every),
        missed=total_missed,
        wrong=total_wrong,
        matched=total_matched,
        labels=dict(sorted(Counter(label['label'] for label in labels).items())),
        ranked_failures=by_missed,
        by_missed=by_missed,
        by_wrong=by_wrong,
        rule="missed and wrong list what recurs in at least half of a case's scored rounds; "
             'wrong findings recur at the same file and line',
        catalog_identity=summary['catalog_identity'],
        side=summary.get('side'),
    )
    index = evidence.build_envelope(
        active_settings,
        baseline_build_id=str(summary.get('side') or active_settings.harness.baseline_commit),
        rounds_count=rounds_count,
        totals=totals,
        stage_signals=pack_stage_signals,
        cases=case_summaries,
        trial_refs=sorted(copies.keys()),
        labels_ref='labels.jsonl',
        notice=NOTICE,
    )
    return index, cases, labels, copies


def fill_evidence_pack(
    agent_settings: contract.AgentSettings,
    records: Sequence[contract.TrialRecord],
    summary: contract.RoundSummary,
    out_dir: Path,
) -> contract.EvidencePackEnvelope:
    """Implement ``AgentAdapter.fill_evidence_pack`` from persisted climb-split ``TrialRecord``s."""
    if summary.split != 'climb':
        raise ValueError(f'Refusing summary split {summary.split!r}: only climb is permitted')
    climb = set(agent_settings.splits.climb_cases)
    if outside := sorted(set(summary.cases) - climb):
        raise ValueError(f'Refusing cases outside climb_cases: {outside}')
    if not summary.rounds:
        raise ValueError('RoundSummary has no finished rounds')

    trials_by_case: dict[str, list[dict[str, Any]]] = {}
    for record in records:
        if record.stage != 'climb':
            raise ValueError(f'Refusing trial {record.trial_id!r} stage {record.stage!r}: only climb is permitted')
        if record.case_id not in climb:
            raise ValueError(f'Refusing trial {record.trial_id!r}: {record.case_id} is outside climb_cases')
        payload = dict(record.agent_payload)
        trials_by_case.setdefault(record.case_id, []).append(
            {
                'round': record.round_number,
                'run_id': payload.get('session_id') or record.trial_id,
                'status': record.status,
                'scored': record.scored,
                'folder': None,
                'review_summary': payload.get('review_summary'),
                'omitted_findings': int(payload.get('omitted_findings') or 0),
                'missed_count': int(payload.get('missed_count') or 0),
                'wrong_count': int(payload.get('wrong_count') or 0),
                'matched_count': int(payload.get('matched_count') or 0),
            }
        )

    all_trials = [t for found in trials_by_case.values() for t in found]
    rounds_count = len(summary.rounds)
    case_files: dict[str, dict[str, Any]] = {}
    case_entries: list[dict[str, Any]] = []
    total_missed = 0
    total_wrong = 0
    total_matched = 0
    for cid in sorted(trials_by_case):
        case_trials = trials_by_case[cid]
        missed_c = max((t['missed_count'] for t in case_trials), default=0)
        wrong_c = max((t['wrong_count'] for t in case_trials), default=0)
        matched_c = max((t['matched_count'] for t in case_trials), default=0)
        total_missed += missed_c
        total_wrong += wrong_c
        total_matched += matched_c
        stage_signals = _stage_signals_for(
            case_trials,
            missed_count=missed_c,
            wrong_count=wrong_c,
            matched_count=matched_c,
            stage_names=agent_settings.stage_names,
        )
        case_files[cid] = {
            'case': cid,
            'evidence_id': f'cases/{cid}.json',
            'rounds': rounds_count,
            'scored_rounds': sum(1 for t in case_trials if t['scored']),
            'stage_signals': stage_signals,
            'trials': [
                {k: t[k] for k in ('round', 'run_id', 'status', 'scored', 'folder', 'review_summary')}
                for t in case_trials
            ],
        }
        case_entries.append(
            {
                'case': cid,
                'evidence_id': f'cases/{cid}.json',
                'rounds': rounds_count,
                'scored_rounds': case_files[cid]['scored_rounds'],
                'missed': missed_c,
                'wrong': wrong_c,
                'matched': matched_c,
                'stage_signals': stage_signals,
            }
        )

    case_entries.sort(key=lambda item: (-item['missed'], -item['wrong'], item['case']))
    ranked = [{'case': item['case'], 'missed': item['missed'], 'wrong': item['wrong']} for item in case_entries]
    pack_stage_signals = _stage_signals_for(
        all_trials,
        missed_count=total_missed,
        wrong_count=total_wrong,
        matched_count=total_matched,
        stage_names=agent_settings.stage_names,
    )
    envelope = evidence.build_envelope(
        agent_settings,
        baseline_build_id=summary.build_id,
        rounds_count=rounds_count,
        totals={
            'cases': len(case_entries),
            'trials': len(all_trials),
            'scored_trials': sum(1 for t in all_trials if t['scored']),
            'incomplete_trials': sum(1 for t in all_trials if t['status'] == 'incomplete'),
            'missed': total_missed,
            'wrong': total_wrong,
            'matched': total_matched,
            'ranked_failures': ranked,
            'by_missed': ranked,
            'by_wrong': sorted(ranked, key=lambda x: (-x['wrong'], -x['missed'], x['case'])),
        },
        stage_signals=pack_stage_signals,
        cases=case_entries,
        trial_refs=(),
        labels_ref=None,
        notice=NOTICE,
    )
    evidence.write_pack(
        agent_settings,
        out_dir,
        envelope=envelope,
        case_files=case_files,
        readme=README,
    )
    return contract.EvidencePackEnvelope(
        schema_version=envelope['schema_version'],
        notice=envelope['notice'],
        agent=envelope['agent'],
        split='climb',
        corpus_version=envelope['corpus_version'],
        baseline_build_id=envelope['baseline_build_id'],
        rounds=envelope['rounds'],
        totals=envelope['totals'],
        stage_signals={
            name: contract.StageSignal(
                trials_observed=sig['trials_observed'],
                failures=sig['failures'],
                summary=sig['summary'],
                metrics=sig['metrics'],
            )
            for name, sig in envelope['stage_signals'].items()
        },
        cases=tuple(envelope['cases']),
        trial_refs=tuple(envelope['trial_refs']),
        labels_ref=envelope['labels_ref'],
    )


def _copy(source: Path, target: Path) -> None:
    evidence._copy(source, target)


def _write_json(path: Path, value: Any) -> None:
    evidence._write_json(path, value)


def _set_mode(folder: Path, files: int, folders: int) -> None:
    evidence._set_mode(folder, files, folders)


def build(summary_path: Path, out: Path, *, loaded: settings.Settings | None = None) -> dict[str, Any]:
    """Write the pack to ``out``, which must not exist, and return its envelope index."""
    active_settings = settings.load() if loaded is None else loaded
    out = Path(out).absolute()
    out.parent.mkdir(parents=True, exist_ok=True)
    try:
        # Claimed now, so nothing made after this check is replaced; the finished pack replaces it.
        out.mkdir()
    except FileExistsError:
        raise FileExistsError(f'Refusing to replace {out}') from None
    try:
        index, cases, labels, copies = collect(summary_path) if loaded is None else collect(summary_path, loaded=loaded)
        evidence.validate_envelope(index, active_settings)
    except BaseException:
        out.rmdir()
        raise
    staged = Path(tempfile.mkdtemp(prefix='.evidence-', dir=out.parent))
    try:
        (staged / 'README.md').write_text(README, encoding='utf-8')
        _write_json(staged / 'index.json', index)
        for case, case_data in cases.items():
            _write_json(staged / 'cases' / f'{case}.json', case_data)
        _write_json(staged / 'proposals.json', [])
        (staged / 'labels.jsonl').write_text(
            ''.join(json.dumps(label, ensure_ascii=False) + '\n' for label in labels),
            encoding='utf-8',
        )
        for folder, sources in copies.items():
            for source in sources:
                _copy(source, staged / folder / source.name)
        evidence.validate_pack(staged, active_settings)
        # Moved into place first: macOS won't rename a folder that is itself read-only.
        os.rename(staged, out)
        staged = out
        _set_mode(out, 0o444, 0o555)
    except BaseException:
        _set_mode(staged, 0o644, 0o755)
        shutil.rmtree(staged)
        if out.is_dir() and not any(out.iterdir()):
            out.rmdir()
        raise
    return index


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--summary', required=True, type=Path, help="The baseline's climb-set summary.json")
    parser.add_argument('--out', required=True, type=Path, help='A new folder for the pack')
    parser.add_argument('--agent', type=Path, default=None, help='Path to agent settings TOML')
    arguments = parser.parse_args(argv)
    try:
        loaded = settings.load() if arguments.agent is None else settings.load(arguments.agent)
        index = build(arguments.summary, arguments.out, loaded=loaded)
    except (ValueError, OSError, KeyError) as error:
        # A refused or unreadable trial; nothing was written.
        print(f'{type(error).__name__}: {error}', file=sys.stderr)
        return 1
    print(json.dumps(index['totals'], indent=2))
    return 0


if __name__ == '__main__':
    sys.exit(main())
