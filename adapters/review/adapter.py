"""Code-review ``AgentAdapter`` composing the review adapter modules (#768–#775)."""
from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import hashlib
import inspect
import json
import os
from pathlib import Path
import re
import subprocess
from typing import Any, cast

from adapters.review import (
    confirm as review_confirm,
    evidence as review_evidence,
    guard as review_guard,
    land as review_land,
    metrics as review_metrics,
    rounds as review_rounds,
    snapshots as review_snapshots,
    strength as review_strength,
)
from benchmarks.daydream import build as daydream_build
from loop import confirm as loop_confirm, contract, guard, land, settings as settings_mod

AGENT_TOML = Path(__file__).with_name('agent.toml')
REPO_ROOT = Path(__file__).resolve().parents[2]

USAGE_LIMIT_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r'hit your usage limit|requires more credits|openrouter_key_limit|openrouter_credits|'
        r'rate limit exceeded|individual quota reached',
        re.IGNORECASE,
    ),
)


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _slot_config(agent_settings: contract.AgentSettings, role: str) -> dict[str, str]:
    for slot in agent_settings.slots:
        if slot.role == role:
            return dict(slot.config)
    raise KeyError(f'Unknown slot role: {role!r}')


def _to_settings(agent_settings: contract.AgentSettings | settings_mod.Settings) -> settings_mod.Settings:
    if isinstance(agent_settings, settings_mod.Settings):
        return agent_settings
    config_path = AGENT_TOML if AGENT_TOML.is_file() else settings_mod.FILE
    return settings_mod.Settings(agent_settings, path=config_path)


class ReviewAdapter:
    """``AgentAdapter`` implementation for Daydream code review."""

    round_mode = 'batch'
    primary_metric_label = review_metrics.PRIMARY_METRIC_LABEL

    def __init__(
        self,
        *,
        root: Path | None = None,
        benchmark: str = 'reviewbench',
        subprocess_run: Callable[..., Any] | None = None,
        noise_path: Path | None = None,
        canary_cases_path: Path | None = None,
    ) -> None:
        self.root = Path(root) if root is not None else REPO_ROOT
        self.benchmark = benchmark
        self._subprocess_run = subprocess_run
        self._noise_path = noise_path
        self._canary_cases_path = canary_cases_path

    def check_prerequisites(self, settings: contract.AgentSettings) -> None:
        os.environ.setdefault('REVIEWER_CODEX_AUTH_DIR', os.environ.get('CODEX_HOME') or str(Path.home() / '.codex'))
        os.environ.setdefault('JUDGE_PI_AUTH_DIR', os.environ.get('PI_CODING_AGENT_DIR') or str(Path.home() / '.pi/agent'))
        result = subprocess.run(
            ['make', '--no-print-directory', 'prereqs'],
            cwd=self.root,
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode:
            raise RuntimeError(f'make prereqs failed: {(result.stdout + result.stderr).strip()}')
        review_rounds.check_logins(_slot_config(settings, 'reviewer'))

    def baseline_build(self, settings: contract.AgentSettings) -> contract.BuildResult:
        return review_snapshots.baseline_build(settings)

    def prepare_restore_pin(
        self,
        settings: contract.AgentSettings,
        run: str,
        target_label: str,
        manifest: contract.SnapshotManifest,
        meta: Mapping[str, Any],
        artifacts_dest: Path,
        root: Path,
    ) -> dict[str, Any]:
        return review_snapshots.prepare_restore_pin(
            settings,
            run,
            target_label,
            manifest,
            meta,
            artifacts_dest,
            root,
        )

    def guard_policy(self, settings: contract.AgentSettings) -> guard.GuardPolicy:
        names = review_guard.benchmark_names(loaded=settings)
        return review_guard.review_policy(settings, names)

    def build_candidate(
        self,
        settings: contract.AgentSettings,
        worktree: Path,
        commit: str,
        out_dir: Path,
    ) -> contract.BuildResult:
        del out_dir
        build_file = daydream_build.build_candidate(worktree, commit)
        identity = json.loads(build_file.read_text(encoding='utf-8'))
        artifacts: list[contract.ArtifactEntry] = [
            contract.ArtifactEntry(
                path=str(build_file),
                sha256=_sha256_file(build_file),
                size_bytes=build_file.stat().st_size,
                kind='build_json',
            )
        ]
        for key, kind in (('wheel_name', 'wheel'), ('atif_wheel_name', 'atif_wheel')):
            name = identity.get(key)
            if isinstance(name, str) and name:
                path = build_file.parent / name
                if path.is_file():
                    artifacts.append(
                        contract.ArtifactEntry(
                            path=str(path),
                            sha256=_sha256_file(path),
                            size_bytes=path.stat().st_size,
                            kind=kind,
                        )
                    )
        lock_file = build_file.parent / daydream_build.LOCK_NAME
        if lock_file.is_file():
            artifacts.append(
                contract.ArtifactEntry(
                    path=str(lock_file),
                    sha256=_sha256_file(lock_file),
                    size_bytes=lock_file.stat().st_size,
                    kind='lockfile',
                )
            )
        return contract.BuildResult(
            build_id=commit,
            commit=commit,
            harness_layout=settings.harness.layout,
            artifacts=tuple(artifacts),
            metadata={'build_file': str(build_file), **identity},
        )

    def validate_candidate(
        self,
        settings: contract.AgentSettings,
        worktree: Path,
        base_commit: str,
        candidate_commit: str,
        smoke_case: str | None = None,
    ) -> contract.ValidationResult:
        return review_guard.validate_candidate(
            settings,
            worktree,
            base_commit,
            candidate_commit,
            smoke_case=smoke_case,
        )

    def _round_adapter(self, run_id: str = 'review', iteration: int = 0) -> review_rounds.ReviewRoundAdapter:
        return review_rounds.ReviewRoundAdapter(
            benchmark=self.benchmark,
            subprocess_run=self._subprocess_run,
            run_id=run_id,
            iteration=iteration,
        )

    def run_round(
        self,
        settings: contract.AgentSettings,
        build: contract.BuildResult,
        cases: Sequence[str],
        split: contract.SplitName,
        round_number: int,
        out_dir: Path,
    ) -> Sequence[contract.TrialRecord]:
        return self._round_adapter(run_id=out_dir.parent.parent.name).run_round(
            settings,
            build,
            cases,
            split,
            round_number,
            out_dir,
        )

    def reconcile_round(
        self,
        settings: contract.AgentSettings,
        build: contract.BuildResult,
        cases: Sequence[str],
        split: contract.SplitName,
        round_number: int,
        out_dir: Path,
    ) -> tuple[bool, Sequence[contract.TrialRecord]]:
        return self._round_adapter(run_id=out_dir.parent.parent.name).reconcile_round(
            settings,
            build,
            cases,
            split,
            round_number,
            out_dir,
        )

    def score_trial_records(
        self,
        settings: contract.AgentSettings,
        records: Sequence[contract.TrialRecord],
        split: contract.SplitName,
    ) -> contract.RoundSummary:
        return self._round_adapter().score_trial_records(settings, records, split)

    def rescore_summary(
        self,
        settings: contract.AgentSettings,
        summary_path: Path,
        summary_data: Mapping[str, Any],
        split: contract.SplitName,
        *,
        run_dir: Path | None = None,
    ) -> Mapping[str, Any]:
        """Recompute either a v1 ``RoundSummary`` or a Schema 1 review summary from trial records."""
        if summary_data.get('schema_version') == contract.SCHEMA_VERSIONS['round_summary']:
            from dataclasses import asdict
            from loop import rounds as loop_rounds

            records = loop_rounds.load_all_records(summary_path.parent)
            if not records:
                raise ValueError(f'No persisted TrialRecord files under {summary_path.parent}')
            summary = self.score_trial_records(settings, records, split)
            return asdict(loop_rounds._with_trial_refs(summary, records))
        return review_rounds.rescore_schema1_summary(
            summary_path,
            summary_data,
            benchmark=self.benchmark,
            run_dir=run_dir,
        )

    def fill_evidence_pack(
        self,
        settings: contract.AgentSettings,
        records: Sequence[contract.TrialRecord],
        summary: contract.RoundSummary,
        out_dir: Path,
    ) -> contract.EvidencePackEnvelope:
        return review_evidence.fill_evidence_pack(settings, records, summary, out_dir)

    def confirm(
        self,
        settings: contract.AgentSettings,
        baseline: contract.BuildResult,
        candidate: contract.BuildResult,
        out_dir: Path,
        *,
        context: loop_confirm.ConfirmContext | None = None,
    ) -> contract.ConfirmationVerdict:
        if context is not None:
            return cast(contract.ConfirmationVerdict, review_confirm.run_confirm(context))
        loaded = _to_settings(settings)
        base_arg = 'pinned' if baseline.build_id == 'pinned' else (baseline.commit or baseline.build_id)
        cand_arg = candidate.commit or candidate.build_id
        word = loop_confirm.confirm(
            base_arg,
            cand_arg,
            limits=loaded,
            root=out_dir.parent,
            adapter=review_confirm,
        )
        return cast(contract.ConfirmationVerdict, word)

    def land_winner(
        self,
        settings: contract.AgentSettings,
        run_id: str,
        iteration: int,
        proposal: contract.Proposal | Mapping[str, Any],
        candidate: contract.BuildResult,
        scores: Mapping[str, Any],
        out_dir: Path,
        *,
        dry_run: bool = False,
    ) -> contract.LandingResult:
        del proposal, candidate, scores
        loaded = _to_settings(settings)
        # Keep compatibility with run_dir under self.root or out_dir.parent.
        run_root = out_dir.parent.parent.parent if out_dir.name == 'land' else self.root
        if not (run_root / 'loop-runs' / run_id / 'ledger.jsonl').exists():
            run_root = self.root
        result = land.land(run_id, iteration, loaded=loaded, dry_run=dry_run, root=run_root, adapter=self)
        return contract.LandingResult(
            run_id=run_id,
            iteration=iteration,
            branch=str(result['branch']),
            commit=str(result['commit']),
            body_path=str(result['body']),
            title=str(result['title']),
            dry_run=dry_run,
            url=result.get('url'),
        )

    def pr_repo(self, settings: contract.AgentSettings) -> str:
        del settings
        return review_land.DAYDREAM

    def check_landing_prerequisites(
        self,
        settings: contract.AgentSettings,
        clone: Path,
        *,
        dry_run: bool = False,
    ) -> None:
        del settings, dry_run
        review_land.check_signing_key(clone)

    def recheck_rebased(
        self,
        loaded: settings_mod.Settings,
        worktree: Path,
        main: str,
        commit: str,
    ) -> dict[str, Any]:
        return review_land.recheck_rebased(loaded, worktree, main, commit)

    def finalize_landing_commit(
        self,
        loaded: settings_mod.Settings,
        clone: Path,
        worktree: Path,
        files: Sequence[str],
        proposal: Mapping[str, Any],
        *,
        dry_run: bool = False,
    ) -> tuple[str, dict[str, Any]]:
        return review_land.finalize_commit(loaded, clone, worktree, files, proposal, dry_run=dry_run)

    def render_landing_body(
        self,
        loaded: settings_mod.Settings,
        clone: Path,
        run_id: str,
        iteration: int,
        start: Mapping[str, Any],
        entry: Mapping[str, Any],
        line_sha256: str,
        landed: Mapping[str, Any],
    ) -> str:
        return review_land.render_body(
            clone,
            run_id,
            iteration,
            start,
            entry,
            line_sha256,
            landed,
            agent_path=loaded.path,
        )

    def bump(self, tag: str, *, root: Path | None = None) -> dict[str, Any]:
        return review_land.bump(tag, root=self.root if root is None else root)

    def usage_limit_patterns(self, settings: contract.AgentSettings) -> Sequence[re.Pattern[str]]:
        del settings
        return USAGE_LIMIT_PATTERNS

    def judge_provenance(self, settings: contract.AgentSettings) -> dict[str, Any]:
        return review_strength.judge_provenance(settings)

    def check_judge_strength(self, settings: contract.AgentSettings, out_dir: Path) -> contract.StrengthReport:
        return review_strength.check_judge_strength(
            settings,
            out_dir,
            noise_path=self._noise_path,
            cases_path=self._canary_cases_path,
        )

    def run_canary(self, settings: contract.AgentSettings, name: str, out_dir: Path) -> dict[str, Any]:
        del out_dir
        result, _ = review_strength.run_canary_round(
            settings,
            name,
            noise_path=self._noise_path,
            cases_path=self._canary_cases_path,
        )
        return result

    def pin_gap(self, summary_path: Path, settings: contract.AgentSettings, root: Path) -> str | None:
        loaded = _to_settings(settings)
        params = inspect.signature(land.pin_gap).parameters
        has_varkw = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())
        if has_varkw or 'adapter' in params:
            gap = land.pin_gap(summary_path, loaded, root=root, adapter=self)
        else:
            gap = land.pin_gap(summary_path, loaded, root=root)
        return land.gap_text(gap) if gap else None


def get_adapter(agent_settings: contract.AgentSettings | None = None) -> ReviewAdapter:
    """Adapter factory discovered by ``loop.paths.resolve_adapter``."""
    del agent_settings
    return ReviewAdapter()
