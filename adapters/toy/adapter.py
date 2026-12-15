"""Toy date-normalization ``AgentAdapter`` and ``ConformanceAdapter`` implementation."""
from __future__ import annotations

from collections.abc import Mapping, Sequence
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import tarfile
import tempfile
from typing import Any, cast

from adapters.toy import (
    confirm as toy_confirm,
    corpus as toy_corpus,
    evidence as toy_evidence,
    guard as toy_guard,
    metrics as toy_metrics,
    runner as toy_runner,
)
from loop import (
    confirm as loop_confirm,
    contract,
    decide,
    guard,
    land,
    ledger,
    paths as loop_paths,
    rounds,
    settings as settings_mod,
)

AGENT_TOML = Path(__file__).with_name('agent.toml')
REPO_ROOT = Path(__file__).resolve().parents[2]

USAGE_LIMIT_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r'hit your usage limit|requires more credits|openrouter_key_limit|openrouter_credits|'
        r'rate limit exceeded|quota exceeded|too many requests',
        re.IGNORECASE,
    ),
)


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _to_settings(agent_settings: contract.AgentSettings | settings_mod.Settings) -> settings_mod.Settings:
    if isinstance(agent_settings, settings_mod.Settings):
        return agent_settings
    config_path = AGENT_TOML if AGENT_TOML.is_file() else settings_mod.FILE
    return settings_mod.Settings(agent_settings, path=config_path)


def _discover_git_repo(root_hint: Path) -> Path:
    for probe in (Path.cwd(), root_hint):
        if probe.exists():
            try:
                top = guard.git(probe, 'rev-parse', '--show-toplevel').strip()
                if top:
                    return Path(top)
            except RuntimeError:
                continue
    raise RuntimeError(f'Unable to locate git repository from {Path.cwd()} or {root_hint}')


_SHA_RE = re.compile(r'[0-9a-f]{7,64}')


def _resolve_git_commit(repo: Path, ref: str) -> str:
    if _SHA_RE.fullmatch(ref) or ref == 'HEAD' or ref.startswith(('refs/', 'origin/')):
        probes = (f'{ref}^{{commit}}', f'refs/remotes/origin/{ref}^{{commit}}', f'refs/tags/{ref}^{{commit}}')
    else:
        probes = (f'refs/remotes/origin/{ref}^{{commit}}', f'{ref}^{{commit}}', f'refs/tags/{ref}^{{commit}}')
    for probe in probes:
        try:
            return guard.git(repo, 'rev-parse', '--verify', '--end-of-options', probe).strip()
        except RuntimeError:
            continue
    raise ValueError(f'Commit or ref {ref!r} not found in {repo}')


def _package_harness(
    repo_or_worktree: Path,
    commit: str,
    subdir: str,
    out_dir: Path,
) -> contract.BuildResult:
    out_dir.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        [guard.GIT, *guard.GIT_OPTIONS, '-C', str(repo_or_worktree), 'archive', '--format=tar.gz', commit, '--', subdir],
        capture_output=True,
        env=os.environ | guard.ISOLATED,
        check=False,
    )
    if proc.returncode or not proc.stdout:
        stderr = proc.stderr.decode(errors='replace').strip()
        raise RuntimeError(f'git archive failed for {commit}:{subdir}: {stderr}')

    archive_path = out_dir / 'harness.tar.gz'
    archive_path.write_bytes(proc.stdout)
    archive_sha = _sha256_file(archive_path)

    build_meta = {
        'build_id': commit,
        'commit': commit,
        'harness_subdir': subdir,
        'harness_archive': archive_path.name,
        'harness_archive_sha256': archive_sha,
    }
    build_json_path = out_dir / 'build.json'
    build_json_path.write_text(json.dumps(build_meta, indent=2, allow_nan=False) + '\n', encoding='utf-8')

    artifacts = (
        contract.ArtifactEntry(
            path=str(archive_path),
            sha256=archive_sha,
            size_bytes=archive_path.stat().st_size,
            kind='harness_archive',
        ),
        contract.ArtifactEntry(
            path=str(build_json_path),
            sha256=_sha256_file(build_json_path),
            size_bytes=build_json_path.stat().st_size,
            kind='build_json',
        ),
    )
    return contract.BuildResult(
        build_id=commit,
        commit=commit,
        harness_layout='in_repo_dir',
        artifacts=artifacts,
        metadata={'build_file': str(build_json_path), **build_meta},
    )


class ToyAdapter:
    """``AgentAdapter`` + ``PerCaseAdapter`` + ``ConformanceAdapter`` for the toy date agent."""

    round_mode = 'per_case'
    primary_metric_label = toy_metrics.PRIMARY_METRIC_LABEL

    def __init__(
        self,
        *,
        root: Path | None = None,
        backend: toy_runner.ModelBackend | None = None,
    ) -> None:
        self.root = Path(root) if root is not None else REPO_ROOT
        self._backend = backend

    def check_prerequisites(self, settings: contract.AgentSettings) -> None:
        toy_runner.check_prerequisites(settings, backend=self._backend)

    def baseline_build(self, settings: contract.AgentSettings) -> contract.BuildResult:
        repo = _discover_git_repo(self.root)
        commit_sha = _resolve_git_commit(repo, settings.harness.baseline_commit)
        subdir = PurePosixPath(settings.harness.location.strip('/')).as_posix()
        paths = loop_paths.agent_paths(repo, settings.name)
        out_dir = paths.builds_dir / commit_sha
        return _package_harness(repo, commit_sha, subdir, out_dir)

    def guard_policy(self, settings: contract.AgentSettings) -> guard.GuardPolicy:
        return toy_guard.toy_policy(settings)

    def build_candidate(
        self,
        settings: contract.AgentSettings,
        worktree: Path,
        commit: str,
        out_dir: Path,
    ) -> contract.BuildResult:
        subdir = PurePosixPath(settings.harness.location.strip('/')).as_posix()
        return _package_harness(Path(worktree), commit, subdir, Path(out_dir))

    def validate_candidate(
        self,
        settings: contract.AgentSettings,
        worktree: Path,
        base_commit: str,
        candidate_commit: str,
        smoke_case: str | None = None,
    ) -> contract.ValidationResult:
        return toy_guard.validate_candidate(
            settings,
            worktree,
            base_commit,
            candidate_commit,
            smoke_case=smoke_case,
        )

    def _extract_harness(
        self,
        settings: contract.AgentSettings,
        build: contract.BuildResult,
        dest: Path,
    ) -> Path:
        subdir = PurePosixPath(settings.harness.location.strip('/')).as_posix()
        for artifact in build.artifacts:
            if artifact.kind == 'harness_archive':
                archive_path = Path(artifact.path)
                if archive_path.is_file():
                    with tarfile.open(archive_path, 'r:gz') as tar:
                        tar.extractall(dest, filter='tar')
                    harness_dir = dest / subdir
                    if harness_dir.is_dir():
                        return harness_dir
        repo = _discover_git_repo(self.root)
        commit_sha = _resolve_git_commit(repo, build.commit or settings.harness.baseline_commit)
        proc = subprocess.run(
            [guard.GIT, *guard.GIT_OPTIONS, '-C', str(repo), 'archive', '--format=tar', commit_sha, '--', subdir],
            capture_output=True,
            env=os.environ | guard.ISOLATED,
            check=False,
        )
        if proc.returncode or not proc.stdout:
            raise RuntimeError(f'Unable to extract harness {subdir!r} for build {build.build_id!r}')
        with tarfile.open(fileobj=io.BytesIO(proc.stdout)) as tar:
            tar.extractall(dest, filter='tar')
        return dest / subdir

    def run_case(
        self,
        settings: contract.AgentSettings,
        build: contract.BuildResult,
        case_id: str,
        split: contract.SplitName,
        round_number: int,
        out_dir: Path,
    ) -> contract.TrialRecord:
        if split == 'holdout':
            raise ValueError('ToyAdapter.run_case refuses holdout split; held-out cases belong to confirm')
        cases_by_id = toy_corpus.load_cases(split)
        if case_id not in cases_by_id:
            raise KeyError(f'Unknown {split} case_id: {case_id!r}')
        case = cases_by_id[case_id]
        backend = toy_runner.resolve_backend(settings, backend=self._backend)
        out_dir.mkdir(parents=True, exist_ok=True)
        ts = '2026-12-15T00:00:00Z'

        with tempfile.TemporaryDirectory(prefix='toy-case-', dir=out_dir) as tmp:
            harness_dir = self._extract_harness(settings, build, Path(tmp))
            exec_res = toy_runner.run_harness_case(harness_dir, case.input_text, backend=backend)

        metrics = toy_metrics.evaluate_output(
            exec_res.final_output,
            case.expected,
            scored=True,
            cost_usd=exec_res.cost_usd,
        )
        return contract.TrialRecord(
            schema_version=contract.SCHEMA_VERSIONS['trial_record'],
            trial_id=f'{build.build_id}-r{round_number}-{case_id}',
            run_id=out_dir.parent.name,
            iteration=0,
            round_number=round_number,
            stage='smoke' if split == 'smoke' else split,
            case_id=case_id,
            build_id=build.build_id,
            status='complete',
            scored=True,
            usage=contract.TrialUsage(
                cost_usd=exec_res.cost_usd,
                seconds=0.01,
                tokens=contract.TokenUsage(
                    input_tokens=exec_res.input_tokens,
                    cache_tokens=0,
                    output_tokens=exec_res.output_tokens,
                    total_tokens=exec_res.total_tokens,
                ),
            ),
            metrics=metrics,
            started_at=ts,
            finished_at=ts,
            agent_payload={
                'input': case.input_text,
                'expected': case.expected,
                'format_kind': case.format_kind,
                'output': exec_res.final_output,
                'stage_outputs': dict(exec_res.stage_outputs),
            },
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
        return [
            self.run_case(settings, build, case_id, split, round_number, out_dir / case_id)
            for case_id in cases
        ]

    def score_trial_records(
        self,
        settings: contract.AgentSettings,
        records: Sequence[contract.TrialRecord],
        split: contract.SplitName,
    ) -> contract.RoundSummary:
        return toy_metrics.score_trial_records(settings, records, split)

    def fill_evidence_pack(
        self,
        settings: contract.AgentSettings,
        records: Sequence[contract.TrialRecord],
        summary: contract.RoundSummary,
        out_dir: Path,
    ) -> contract.EvidencePackEnvelope:
        return toy_evidence.fill_evidence_pack(settings, records, summary, out_dir)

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
            return toy_confirm.run_confirm(
                context,
                baseline_build=baseline,
                candidate_build=candidate,
                backend=self._backend,
            )
        loaded = _to_settings(settings)
        base_arg = baseline.commit or baseline.build_id
        cand_arg = candidate.commit or candidate.build_id
        word = loop_confirm.confirm(
            base_arg,
            cand_arg,
            limits=loaded,
            root=out_dir.parent,
            adapter=toy_confirm,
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
        run_root = self.root
        for parent in (out_dir, *out_dir.parents):
            if loop_paths.agent_paths(parent, settings.name).run_dir(run_id) == out_dir.parent:
                run_root = parent
                break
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

    def usage_limit_patterns(self, settings: contract.AgentSettings) -> Sequence[re.Pattern[str]]:
        del settings
        return USAGE_LIMIT_PATTERNS

    def conformance_fixtures(
        self,
        settings: contract.AgentSettings,
        work_dir: Path,
    ) -> contract.ConformanceFixtures:
        """Supply strictly offline fixtures for ``python -m loop conformance``."""
        loaded = _to_settings(settings)
        noise_src = Path(settings.noise_record_path)
        if not noise_src.is_absolute():
            noise_src = AGENT_TOML.parent.parent.parent / noise_src
        if not noise_src.is_file():
            noise_src = Path(__file__).with_name('noise.json')

        run_dir = work_dir / 'fixture-run'
        run_dir.mkdir(parents=True, exist_ok=True)
        run_noise = run_dir / 'noise.json'
        run_noise.write_text(noise_src.read_text(encoding='utf-8'), encoding='utf-8')
        noise_sha = hashlib.sha256(run_noise.read_bytes()).hexdigest()

        climb_cases_map = toy_corpus.load_cases('climb')
        check_cases_map = toy_corpus.load_cases('check')
        base_id = settings.harness.baseline_commit
        cand_id = '1' * 40
        rounds_count = int(json.loads(run_noise.read_text(encoding='utf-8'))['recommended_rounds'])

        def _make_eval(
            eval_name: str,
            *,
            iteration: int,
            build_id: str,
            split: contract.SplitName,
            cases_map: Mapping[str, toy_corpus.DateCase],
            case_ids: Sequence[str],
            accurate: bool,
        ) -> tuple[Path, str, list[contract.TrialRecord]]:
            eval_dir = run_dir / 'artifacts' / eval_name
            recs: list[contract.TrialRecord] = []
            ts = '2026-12-15T00:00:00Z'
            for r_num in range(1, rounds_count + 1):
                for idx, cid in enumerate(case_ids):
                    c = cases_map[cid]
                    is_ok = True if accurate else (idx % 2 == 0)
                    output = c.expected if is_ok else f'{c.input_text} (draft)'
                    cost = 0.0002
                    rec = contract.TrialRecord(
                        schema_version=contract.SCHEMA_VERSIONS['trial_record'],
                        trial_id=f'{build_id}-r{r_num}-{cid}',
                        run_id=run_dir.name,
                        iteration=iteration,
                        round_number=r_num,
                        stage=split,
                        case_id=cid,
                        build_id=build_id,
                        status='complete',
                        scored=True,
                        usage=contract.TrialUsage(
                            cost_usd=cost,
                            seconds=0.01,
                            tokens=contract.TokenUsage(input_tokens=40, output_tokens=10, total_tokens=50),
                        ),
                        metrics=toy_metrics.evaluate_output(output, c.expected, scored=True, cost_usd=cost),
                        started_at=ts,
                        finished_at=ts,
                        agent_payload={
                            'input': c.input_text,
                            'expected': c.expected,
                            'format_kind': c.format_kind,
                            'output': output,
                            'stage_outputs': {'solver': output, 'formatter': output},
                        },
                    )
                    rounds.write_trial_record(eval_dir, rec)
                    recs.append(rec)
            summary_obj = self.score_trial_records(settings, recs, split)
            enriched = rounds._with_trial_refs(summary_obj, recs)
            summary_path = rounds.write_summary(eval_dir, enriched)
            return summary_path, _sha256_file(summary_path), recs

        base_climb_path, base_climb_sha, base_climb_recs = _make_eval(
            'baseline',
            iteration=0,
            build_id=base_id,
            split='climb',
            cases_map=climb_cases_map,
            case_ids=settings.splits.climb_cases,
            accurate=False,
        )
        base_check_path, base_check_sha, _ = _make_eval(
            'baseline-check',
            iteration=0,
            build_id=base_id,
            split='check',
            cases_map=check_cases_map,
            case_ids=settings.splits.check_cases,
            accurate=False,
        )
        cand_climb_path, cand_climb_sha, _ = _make_eval(
            'iter-1-climb',
            iteration=1,
            build_id=cand_id,
            split='climb',
            cases_map=climb_cases_map,
            case_ids=settings.splits.climb_cases,
            accurate=True,
        )
        cand_check_path, cand_check_sha, _ = _make_eval(
            'iter-1-check',
            iteration=1,
            build_id=cand_id,
            split='check',
            cases_map=check_cases_map,
            case_ids=settings.splits.check_cases,
            accurate=True,
        )

        climb_dec = decide.decide(
            json.loads(base_climb_path.read_text(encoding='utf-8')),
            json.loads(cand_climb_path.read_text(encoding='utf-8')),
            'climb',
            loaded,
            primary_metric_label=self.primary_metric_label,
        )
        check_dec = decide.decide(
            json.loads(base_check_path.read_text(encoding='utf-8')),
            json.loads(cand_check_path.read_text(encoding='utf-8')),
            'check',
            loaded,
            primary_metric_label=self.primary_metric_label,
        )

        ledger.append(
            run_dir,
            'run-start',
            {
                'settings': loaded.effective(),
                'comparable_slots': loaded.comparable_slots(),
                'slots': loaded.comparable_slots(),
                'suite_commit': 'a' * 40,
                'baseline': {'commit': base_id, 'build_id': base_id},
                'baseline_commit': base_id,
                'baseline_summary_sha256': base_climb_sha,
                'noise_record_sha256': noise_sha,
            },
            agent=settings.name,
        )
        ledger.append(
            run_dir,
            'iteration',
            {
                'iteration': 1,
                'verdict': {'verdict': 'accepted-on-dev', 'reasons': list(check_dec['reasons'])},
                'candidate': {'commit': cand_id, 'patch_id': 'p' * 40},
                'scores': {
                    'climb': {
                        **climb_dec,
                        'baseline_summary': str(base_climb_path.relative_to(run_dir)),
                        'baseline_summary_sha256': base_climb_sha,
                        'summary': str(cand_climb_path.relative_to(run_dir)),
                        'summary_sha256': cand_climb_sha,
                    },
                    'check': {
                        **check_dec,
                        'baseline_summary': str(base_check_path.relative_to(run_dir)),
                        'baseline_summary_sha256': base_check_sha,
                        'summary': str(cand_check_path.relative_to(run_dir)),
                        'summary_sha256': cand_check_sha,
                    },
                },
            },
            patch='diff --git a/adapters/toy/harness/prompts/solver.md b/adapters/toy/harness/prompts/solver.md\n',
            agent=settings.name,
        )
        ledger.append(run_dir, 'confirmation', {'iteration': 1, 'verdict': 'confirmed'}, agent=settings.name)
        ledger.append(run_dir, 'stop', {'reason': 'winner-awaiting-merge', 'detail': '#1'}, agent=settings.name)

        harness_dir = Path(__file__).with_name('harness')
        subdir = PurePosixPath(settings.harness.location.strip('/')).as_posix()
        base_files = {
            f'{subdir}/graph.json': (harness_dir / 'graph.json').read_text(encoding='utf-8'),
            f'{subdir}/prompts/solver.md': (harness_dir / 'prompts/solver.md').read_text(encoding='utf-8'),
            f'{subdir}/prompts/formatter.md': (harness_dir / 'prompts/formatter.md').read_text(encoding='utf-8'),
        }
        malformed_graph = json.loads((harness_dir / 'graph.json').read_text(encoding='utf-8'))
        malformed = contract.MalformedCandidateFixture(
            base_files=base_files,
            candidate_files={
                **base_files,
                f'{subdir}/prompts/formatter.md': 'Return date: {{ undeclared_variable }}\n',
                f'{subdir}/graph.json': json.dumps(malformed_graph, indent=2) + '\n',
            },
        )

        def offline_confirm(
            agent_settings: contract.AgentSettings,
            baseline: contract.BuildResult,
            candidate: contract.BuildResult,
            out_dir: Path,
        ) -> contract.ConfirmationVerdict:
            del baseline, candidate
            base_s = toy_metrics.score_trial_records(
                agent_settings,
                [
                    contract.TrialRecord(
                        schema_version=contract.SCHEMA_VERSIONS['trial_record'],
                        trial_id=f'conf-base-r{rn}-h{i}',
                        run_id='conformance-confirm',
                        iteration=0,
                        round_number=rn,
                        stage='holdout',
                        case_id=f'conformance-holdout-{i:02d}',
                        build_id='base',
                        status='complete',
                        scored=True,
                        usage=contract.TrialUsage(cost_usd=0.0002, seconds=0.01),
                        metrics=toy_metrics.evaluate_output(
                            '2024-03-15' if i % 2 == 0 else '2024.03.15',
                            '2024-03-15',
                            scored=True,
                            cost_usd=0.0002,
                        ),
                        started_at='2026-12-15T00:00:00Z',
                        finished_at='2026-12-15T00:00:00Z',
                    )
                    for rn in range(1, agent_settings.splits.holdout_rounds + 1)
                    for i in range(1, 5)
                ],
                'holdout',
            )
            cand_s = toy_metrics.score_trial_records(
                agent_settings,
                [
                    contract.TrialRecord(
                        schema_version=contract.SCHEMA_VERSIONS['trial_record'],
                        trial_id=f'conf-cand-r{rn}-h{i}',
                        run_id='conformance-confirm',
                        iteration=1,
                        round_number=rn,
                        stage='holdout',
                        case_id=f'conformance-holdout-{i:02d}',
                        build_id='cand',
                        status='complete',
                        scored=True,
                        usage=contract.TrialUsage(cost_usd=0.0002, seconds=0.01),
                        metrics=toy_metrics.evaluate_output(
                            '2024-03-15',
                            '2024-03-15',
                            scored=True,
                            cost_usd=0.0002,
                        ),
                        started_at='2026-12-15T00:00:00Z',
                        finished_at='2026-12-15T00:00:00Z',
                    )
                    for rn in range(1, agent_settings.splits.holdout_rounds + 1)
                    for i in range(1, 5)
                ],
                'holdout',
            )
            del out_dir
            return toy_confirm._decide_confirmation(base_s, cand_s, agent_settings)

        return contract.ConformanceFixtures(
            run_dir=run_dir,
            trial_records=tuple(base_climb_recs),
            trial_split='climb',
            climb_records=tuple(base_climb_recs),
            malformed_candidate=malformed,
            guard_policy=toy_guard.toy_policy(settings),
            confirm_fn=offline_confirm,
            run_root=self.root,
        )


def get_adapter(agent_settings: contract.AgentSettings | None = None) -> ToyAdapter:
    """Adapter factory discovered by ``loop.paths.resolve_adapter``."""
    del agent_settings
    return ToyAdapter()
