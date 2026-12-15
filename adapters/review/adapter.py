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

    def conformance_fixtures(
        self,
        settings: contract.AgentSettings,
        work_dir: Path,
    ) -> contract.ConformanceFixtures:
        """Supply strictly offline fixtures for ``python -m loop conformance``."""
        del work_dir
        from adapters.review import canary as review_canary

        run_dir = self.root / 'tests/fixtures/loop-replay/replay-fixture-1'
        trials_path = run_dir / 'artifacts/baseline/trials.jsonl'
        trial_records: list[contract.TrialRecord] = []
        if trials_path.is_file():
            for raw_line in trials_path.read_text(encoding='utf-8').splitlines():
                if not raw_line.strip():
                    continue
                row = json.loads(raw_line)
                usage = row.get('usage') or {}
                in_tok = int(usage.get('prompt_tokens') or 0)
                cache_tok = int(usage.get('cached_tokens') or 0)
                out_tok = int(usage.get('completion_tokens') or 0)
                reward = row.get('reward')
                ratios = row.get('ratios') or {}
                trial_records.append(
                    contract.TrialRecord(
                        schema_version=contract.SCHEMA_VERSIONS['trial_record'],
                        trial_id=str(row['trial']),
                        run_id=run_dir.name,
                        iteration=0,
                        round_number=int(row['round']),
                        stage='climb',
                        case_id=str(row['task']),
                        build_id=str(row.get('side') or settings.harness.baseline_commit),
                        status=cast(contract.TrialStatus, str(row.get('status') or 'complete')),
                        scored=reward is not None,
                        usage=contract.TrialUsage(
                            cost_usd=float(usage['cost_usd']) if usage.get('cost_usd') is not None else None,
                            seconds=float(row['elapsed_seconds']) if row.get('elapsed_seconds') is not None else None,
                            tokens=contract.TokenUsage(
                                input_tokens=in_tok,
                                cache_tokens=cache_tok,
                                output_tokens=out_tok,
                                total_tokens=in_tok + out_tok,
                            ),
                        ),
                        metrics={str(k): (float(v) if v is not None else None) for k, v in ratios.items()},
                        started_at='2026-12-10T10:00:00Z',
                        finished_at='2026-12-10T10:02:00Z',
                        agent_payload={
                            'benchmark': self.benchmark,
                            'job_id': str(row.get('job') or ''),
                            'side': row.get('side'),
                            'reward': reward,
                            'omitted_findings': int(row.get('omitted_findings') or 0),
                            'review_summary': None,
                        },
                    )
                )

        malformed = contract.MalformedCandidateFixture(
            base_files={
                'Makefile': 'check:\n\t@echo ok\n',
                'daydream/__init__.py': '__version__ = "0.0.1"\n',
                'tests/test_ok.py': 'def test_ok() -> None:\n    assert True\n',
            },
            candidate_files={
                'Makefile': 'check:\n\t@echo "malformed candidate: gate failed" >&2; exit 1\n',
                'daydream/__init__.py': 'def broken(:\n',
            },
        )

        offline_policy = review_guard.review_policy(
            settings,
            names=frozenset(settings.splits.climb_cases) | frozenset(settings.splits.check_cases),
        )

        def offline_confirm(
            agent_settings: contract.AgentSettings,
            baseline: contract.BuildResult,
            candidate: contract.BuildResult,
            out_dir: Path,
        ) -> contract.ConfirmationVerdict:
            del baseline, candidate, out_dir
            loaded = _to_settings(agent_settings)
            rb_base_case = {
                'candidate_count': 4,
                'golden_tp_count': 4,
                'matched_count': 3,
                'matched_tp_count': 2,
                'unmatched_count': 1,
                'unmatched_tp_count': 1,
                'unmatched_fp_count': 0,
                'golden_covered_count': 2,
            }
            rb_cand_case = {
                'candidate_count': 4,
                'golden_tp_count': 4,
                'matched_count': 3,
                'matched_tp_count': 3,
                'unmatched_count': 1,
                'unmatched_tp_count': 1,
                'unmatched_fp_count': 0,
                'golden_covered_count': 3,
            }
            round_meta = [
                {
                    'round': n,
                    'failed': 0,
                    'incomplete': 0,
                    'missing': 0,
                    'cost_usd': 2.0,
                    'cost_trials': 1,
                    'elapsed_seconds': 10.0,
                    'expected': 1,
                }
                for n in range(1, 4)
            ]
            rb_base = {'agent': 'review', 'rounds': round_meta, 'cases': {'conformance-rb-1': [rb_base_case] * 3}}
            rb_cand = {'agent': 'review', 'rounds': round_meta, 'cases': {'conformance-rb-1': [rb_cand_case] * 3}}
            aacr_case = {
                'expected_notes': 4,
                'generated_notes': 2,
                'matched_generated_notes': 2,
                'matched_file_semantic_notes': 2,
            }
            aacr_rounds = [{'round': n} for n in range(1, 4)]
            aacr_base = {'rounds': aacr_rounds, 'cases': {'conformance-aacr-1': [aacr_case] * 3}}
            aacr_cand = {'rounds': aacr_rounds, 'cases': {'conformance-aacr-1': [aacr_case] * 3}}
            comparisons = {
                'reviewbench': review_confirm.compare(rb_base, rb_cand, 'reviewbench', loaded),
                'aacr': review_confirm.compare(aacr_base, aacr_cand, 'aacr', loaded),
            }
            return cast(contract.ConfirmationVerdict, review_confirm.rule(comparisons))

        def offline_strength(agent_settings: contract.AgentSettings, out_dir: Path) -> contract.StrengthReport:
            target_noise = self._noise_path if self._noise_path is not None else review_canary.NOISE
            raw_noise = json.loads(Path(target_noise).read_text(encoding='utf-8'))
            block = review_canary.canary_block(target_noise)
            catalog = raw_noise.get('catalog') or {}
            offline_summary = {
                'request': {'build': 'oracle'},
                'catalog_identity': {
                    'reviewbench_revision': catalog.get('reviewbench_revision'),
                    'split': catalog.get('split', 'dev'),
                    'judge': block.get('judge'),
                },
                'rounds': [{'job': 'conformance-canary-round-1'}],
                'cases': {case: [dict(block['reference'][case])] for case in block['cases']},
            }
            return review_strength.check_judge_strength(
                agent_settings,
                out_dir,
                noise_path=target_noise,
                summary=offline_summary,
            )

        return contract.ConformanceFixtures(
            run_dir=run_dir,
            trial_records=tuple(trial_records),
            trial_split='climb',
            climb_records=tuple(trial_records),
            malformed_candidate=malformed,
            guard_policy=offline_policy,
            confirm_fn=offline_confirm,
            strength_fn=offline_strength,
            run_root=self.root,
        )


def get_adapter(agent_settings: contract.AgentSettings | None = None) -> ReviewAdapter:
    """Adapter factory discovered by ``loop.paths.resolve_adapter``."""
    del agent_settings
    return ReviewAdapter()
