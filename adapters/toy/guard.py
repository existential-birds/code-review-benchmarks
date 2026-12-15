"""Candidate guard policy and static ``loop_spec`` validation for the toy agent."""
from __future__ import annotations

from dataclasses import replace
import io
import json
import os
from pathlib import Path, PurePosixPath
import subprocess
import tarfile
import tempfile
import time
from typing import Any

from loop import contract, guard
import loop_spec


def _with_prompt_templates(spec: loop_spec.GraphSpec, base_dir: Path) -> loop_spec.GraphSpec:
    templates = dict(spec.prompt_templates)
    resolved_base = base_dir.resolve()
    for node in spec.nodes:
        if node.template is None and node.prompt_template not in templates:
            target = (resolved_base / PurePosixPath(node.prompt_template)).resolve()
            if target.is_relative_to(resolved_base) and target.is_file():
                templates[node.prompt_template] = target.read_text(encoding='utf-8')
    return replace(spec, prompt_templates=templates)


def toy_policy(agent_settings: contract.AgentSettings) -> guard.GuardPolicy:
    """Build the declarative ``GuardPolicy`` from ``AgentSettings`` and dev case IDs."""
    disallowed = frozenset(agent_settings.splits.climb_cases) | frozenset(agent_settings.splits.check_cases)
    return guard.policy_from_settings(
        agent_settings,
        disallowed_names=disallowed,
        disallowed_name_detail='names a toy benchmark case',
    )


def _export_harness_at_commit(
    worktree: Path,
    commit: str,
    subdir: str,
    dest: Path,
) -> Path | None:
    proc = subprocess.run(
        [guard.GIT, *guard.GIT_OPTIONS, '-C', str(worktree), 'archive', '--format=tar', commit, '--', subdir],
        capture_output=True,
        env=os.environ | guard.ISOLATED,
        check=False,
    )
    if proc.returncode or not proc.stdout:
        return None
    with tarfile.open(fileobj=io.BytesIO(proc.stdout)) as tar:
        tar.extractall(dest, filter='tar')
    harness_dir = dest / subdir
    return harness_dir if harness_dir.is_dir() else None


def validate_candidate(
    agent_settings: contract.AgentSettings,
    worktree: Path,
    base_commit: str,
    candidate_commit: str,
    smoke_case: str | None = None,
) -> contract.ValidationResult:
    """Validate the candidate's ``loop_spec`` graph and prompt files statically before any trial."""
    started = time.monotonic()
    subdir = PurePosixPath(agent_settings.harness.location.strip('/')).as_posix()
    resolved_worktree = Path(worktree).resolve()

    def _refuse(refusals: list[contract.ValidationRefusal], details: dict[str, Any] | None = None) -> contract.ValidationResult:
        return contract.ValidationResult(
            accepted=False,
            refusals=tuple(refusals),
            gate_seconds=round(time.monotonic() - started, 4),
            smoke_case=smoke_case,
            details=details or {},
        )

    with tempfile.TemporaryDirectory(prefix='toy-validate-') as tmp:
        tmp_path = Path(tmp)
        cand_root = tmp_path / 'cand'
        cand_root.mkdir()
        cand_dir = _export_harness_at_commit(resolved_worktree, candidate_commit, subdir, cand_root)
        if cand_dir is None:
            return _refuse([
                contract.ValidationRefusal(
                    check='harness_dir',
                    detail=f'Harness directory {subdir!r} missing at candidate commit {candidate_commit}',
                )
            ])

        for item in cand_dir.rglob('*'):
            if item.is_symlink():
                return _refuse([
                    contract.ValidationRefusal(
                        check='symlink',
                        detail=f'Refusing symlink in harness directory: {item.relative_to(cand_dir).as_posix()}',
                    )
                ])

        graph_path = cand_dir / 'graph.json'
        if not graph_path.is_file():
            return _refuse([
                contract.ValidationRefusal(
                    check='graph_spec',
                    detail=f'Missing {subdir}/graph.json in candidate',
                )
            ])

        try:
            cand_spec, base_dir = loop_spec.load_spec(graph_path)
        except (OSError, json.JSONDecodeError, loop_spec.SpecFormatError) as error:
            return _refuse([
                contract.ValidationRefusal(
                    check='graph_spec.format',
                    detail=f'Malformed graph spec {subdir}/graph.json: {error}',
                )
            ])

        if cand_spec.schema_version != loop_spec.SCHEMA_VERSION:
            return _refuse([
                contract.ValidationRefusal(
                    check='graph_spec.schema_version',
                    detail=(
                        f'graph.json schema_version {cand_spec.schema_version!r} '
                        f'must be {loop_spec.SCHEMA_VERSION!r}'
                    ),
                )
            ])

        if not cand_spec.nodes or not cand_spec.sources:
            return _refuse([
                contract.ValidationRefusal(
                    check='graph_spec.empty',
                    detail='graph.json must declare non-empty nodes and sources',
                )
            ])

        report = loop_spec.validate_spec(cand_spec, base_dir=base_dir)
        if not report.valid:
            return _refuse(
                [
                    contract.ValidationRefusal(check=f'graph_spec.{r.rule}', detail=r.detail)
                    for r in report.refusals
                ],
                details={
                    'nodes_checked': report.nodes_checked,
                    'edges_checked': report.edges_checked,
                    'template_vars_checked': report.template_vars_checked,
                },
            )

        declared_stages = set(agent_settings.stage_names)
        refusals: list[contract.ValidationRefusal] = []
        resolved_base = base_dir.resolve()
        for node in cand_spec.nodes:
            if node.role not in declared_stages:
                refusals.append(
                    contract.ValidationRefusal(
                        check='graph_spec.stage_name',
                        detail=(
                            f'Node role {node.role!r} is not in declared stage_names '
                            f'{list(agent_settings.stage_names)}'
                        ),
                    )
                )
            if node.template is None and node.prompt_template not in cand_spec.prompt_templates:
                rel_template = PurePosixPath(node.prompt_template)
                if rel_template.is_absolute() or '..' in rel_template.parts:
                    refusals.append(
                        contract.ValidationRefusal(
                            check='prompt_template',
                            detail=f'Unsafe prompt_template path for role {node.role!r}: {node.prompt_template!r}',
                        )
                    )
                    continue
                target_file = (resolved_base / rel_template).resolve()
                if not target_file.is_relative_to(resolved_base) or not target_file.is_file():
                    refusals.append(
                        contract.ValidationRefusal(
                            check='prompt_template',
                            detail=f'Missing prompt file {node.prompt_template!r} for role {node.role!r}',
                        )
                    )
                    continue
                if not target_file.read_text(encoding='utf-8').strip():
                    refusals.append(
                        contract.ValidationRefusal(
                            check='prompt_template',
                            detail=f'Prompt file {node.prompt_template!r} for role {node.role!r} is empty',
                        )
                    )

        if refusals:
            return _refuse(refusals)

        spec_diff_summary = ''
        spec_diff_dict: dict[str, Any] = {}
        base_root = tmp_path / 'base'
        base_root.mkdir()
        base_dir_export = _export_harness_at_commit(resolved_worktree, base_commit, subdir, base_root)
        if base_dir_export is not None and (base_dir_export / 'graph.json').is_file():
            try:
                base_spec, _ = loop_spec.load_spec(base_dir_export / 'graph.json')
                diff = loop_spec.diff_specs(
                    _with_prompt_templates(base_spec, base_dir_export),
                    _with_prompt_templates(cand_spec, base_dir),
                )
                spec_diff_summary = diff.change_summary()
                spec_diff_dict = diff.to_dict()
            except (OSError, json.JSONDecodeError, loop_spec.SpecFormatError):
                spec_diff_summary = 'baseline graph unavailable'

    return contract.ValidationResult(
        accepted=True,
        refusals=(),
        gate_seconds=round(time.monotonic() - started, 4),
        smoke_case=smoke_case,
        details={
            'nodes_checked': report.nodes_checked,
            'edges_checked': report.edges_checked,
            'template_vars_checked': report.template_vars_checked,
            'spec_diff_summary': spec_diff_summary,
            'spec_diff': spec_diff_dict,
        },
    )
