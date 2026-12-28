"""Run records sync to private Hugging Face datasets: push, pull, list, and automatic sync (#782).

    .venv/bin/python -m loop records push --agent <agent> [<run>]
    .venv/bin/python -m loop records pull --agent <agent> <run> [--runs-dir DIR] [--output DIR]
    .venv/bin/python -m loop records list --agent <agent> [<run>]

A run's record folder stores only non-held-out records:

- ``ledger.jsonl``, ``resumes.jsonl``, ``MANIFEST.json`` (when present), ``settings.toml``,
  ``noise.json``, ``strength_report.json`` / ``strength/*.json``, ``patches/*.patch``
- ``artifacts/<eval>/summary.json`` and ``artifacts/<eval>/trials/...`` (non-holdout)
- ``snapshots/<target>/manifest.json``, ``meta.json``, and kept ``artifacts/``
- ``confirmations/uses.json``, ``confirmations/<cand>/verdict.json``, ``request.json``
- ``records_manifest.json`` (``loop.records-manifest.v1`` SHA-256 manifest)

Transcripts, repository checkouts, evidence packs, held-out scores, and held-out case lists
are never staged or uploaded. The machine's existing Hugging Face login is used by the
host process only and is never logged or passed to any proposer container or trial.
"""
from __future__ import annotations

import argparse
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import sys
import tempfile
from typing import Any, Protocol, runtime_checkable

from huggingface_hub import HfApi
from huggingface_hub.errors import EntryNotFoundError, RepositoryNotFoundError

from loop import contract, guard, ledger, noise, paths as loop_paths, settings

ROOT = Path(__file__).resolve().parents[1]
SCHEMA_VERSION = contract.SCHEMA_VERSIONS['records_manifest']
MANIFEST_FILENAME = 'records_manifest.json'
ENV_LOCAL_HUB_DIR = 'LOOP_RECORDS_HUB_DIR'
DEFAULT_MAX_CONSECUTIVE_FAILURES = 3

_HEX64_RE = re.compile(r'^[0-9a-f]{64}$')
_ROUND_DIR_RE = re.compile(r'^round-\d+$')
_EVAL_RUN_RE = re.compile(r'^(?P<run>.+)-(?:baseline(?:-check)?|\d+-(?:climb|check))$')
_SNAPSHOT_TARGET_RE = re.compile(r'^(?:baseline|iter-\d+)$')

_EXCLUDED_PATH_TOKENS = (
    'holdout',
    'heldout',
    'held-out',
    'held_out',
    'transcript',
    'trajectory',
    'trajectories',
)
_EXCLUDED_DIR_PARTS = frozenset({
    '.git',
    'worktrees',
    'checkout',
    'checkouts',
    'repo',
    'evidence',
    'catalog',
    'jobs',
    'logs',
    'baselines',
    'land',
    'restored',
})
_EXCLUDED_FILENAMES = frozenset({
    'proposals.json',
    'labels.jsonl',
    'state.json',
    'result.json',
    'confirm.log',
    'agent.log',
    'iteration.json',
})
_EXCLUDED_SUFFIXES = ('.log', '.txt', '.atif.json')


class RecordsError(RuntimeError):
    """Base error for run-record staging, push, pull, and verification."""


class PublicDatasetError(RecordsError, ValueError):
    """Raised when a target Hugging Face dataset exists without private visibility."""


class RecordsPushLimitError(RecordsError):
    """Raised when consecutive automatic record pushes fail three times in a row."""


class RecordsNotPushedError(RecordsError):
    """Raised when pruning records that have not been pushed to the dataset."""


class RecordsManifestMismatchError(RecordsError):
    """Raised when local records differ from the pushed dataset manifest."""


@runtime_checkable
class RecordsHub(Protocol):
    """Storage backend protocol for private run-record datasets."""

    def ensure_private_dataset(self, repo_id: str) -> None:
        """Create ``repo_id`` as private if missing; refuse loudly if existing and not private."""
        ...

    def dataset_visibility(self, repo_id: str) -> bool:
        """Return ``True`` when ``repo_id`` exists and is private; raise if missing."""
        ...

    def upload_run_folder(
        self,
        repo_id: str,
        run_id: str,
        staging_dir: Path,
        commit_message: str,
    ) -> None:
        """Upload staged run records under ``runs/<run_id>`` in ``repo_id``."""
        ...

    def download_run_folder(
        self,
        repo_id: str,
        run_id: str,
        staging_dir: Path,
    ) -> Path:
        """Download ``runs/<run_id>`` from ``repo_id`` into ``staging_dir`` and return its folder."""
        ...

    def fetch_manifest(self, repo_id: str, run_id: str) -> dict[str, Any] | None:
        """Fetch and parse ``runs/<run_id>/records_manifest.json``, or return ``None``."""
        ...

    def list_runs(self, repo_id: str) -> list[dict[str, Any]]:
        """List runs recorded in ``repo_id``."""
        ...


class HuggingFaceRecordsHub:
    """Private Hugging Face dataset backend using the machine's existing login."""

    def __init__(self, api: Any | None = None) -> None:
        self._api = api

    @property
    def api(self) -> Any:
        if self._api is None:
            # Uses the machine's existing Hugging Face login token; never logged or forwarded.
            self._api = HfApi(token=None)
        return self._api

    def dataset_visibility(self, repo_id: str) -> bool:
        info = self.api.dataset_info(repo_id=repo_id)
        return bool(getattr(info, 'private', False))

    def ensure_private_dataset(self, repo_id: str) -> None:
        try:
            info = self.api.dataset_info(repo_id=repo_id)
        except RepositoryNotFoundError:
            self.api.create_repo(
                repo_id=repo_id,
                repo_type='dataset',
                private=True,
                exist_ok=True,
            )
            info = self.api.dataset_info(repo_id=repo_id)
        if not bool(getattr(info, 'private', False)):
            raise PublicDatasetError(
                f'Refusing to push run records to non-private Hugging Face dataset {repo_id!r}'
            )

    def upload_run_folder(
        self,
        repo_id: str,
        run_id: str,
        staging_dir: Path,
        commit_message: str,
    ) -> None:
        self.api.upload_folder(
            repo_id=repo_id,
            repo_type='dataset',
            folder_path=staging_dir,
            path_in_repo=f'runs/{run_id}',
            commit_message=commit_message,
            delete_patterns='*',
        )

    def download_run_folder(
        self,
        repo_id: str,
        run_id: str,
        staging_dir: Path,
    ) -> Path:
        prefix = f'runs/{run_id}'
        self.api.snapshot_download(
            repo_id=repo_id,
            repo_type='dataset',
            allow_patterns=[f'{prefix}/*', f'{prefix}/**'],
            local_dir=staging_dir,
            force_download=True,
        )
        target = staging_dir / 'runs' / run_id
        if not target.is_dir():
            raise RecordsError(f'Run {run_id!r} not found in dataset {repo_id!r}')
        return target

    def fetch_manifest(self, repo_id: str, run_id: str) -> dict[str, Any] | None:
        with tempfile.TemporaryDirectory(prefix='loop-records-manifest-') as tmp:
            try:
                downloaded = self.api.hf_hub_download(
                    repo_id=repo_id,
                    filename=f'runs/{run_id}/{MANIFEST_FILENAME}',
                    repo_type='dataset',
                    local_dir=tmp,
                    force_download=True,
                )
            except (RepositoryNotFoundError, EntryNotFoundError):
                return None
            raw = json.loads(Path(downloaded).read_text(encoding='utf-8'))
            if not isinstance(raw, dict):
                raise RecordsError(f'Remote {MANIFEST_FILENAME} for {run_id!r} is not a JSON object')
            return raw

    def list_runs(self, repo_id: str) -> list[dict[str, Any]]:
        try:
            self.api.dataset_info(repo_id=repo_id)
        except RepositoryNotFoundError as error:
            raise LookupError(f'Dataset {repo_id!r} does not exist') from error
        try:
            entries = list(
                self.api.list_repo_tree(
                    repo_id=repo_id,
                    path_in_repo='runs',
                    repo_type='dataset',
                    recursive=False,
                )
            )
        except (RepositoryNotFoundError, EntryNotFoundError):
            return []
        run_ids = sorted(
            PurePosixPath(entry.path).name
            for entry in entries
            if getattr(entry, 'path', '').startswith('runs/') and not hasattr(entry, 'size')
        )
        if not run_ids:
            # Fallback if RepoFolder/RepoFile shape differs across mocks.
            run_ids = sorted(
                {
                    PurePosixPath(entry.path).parts[1]
                    for entry in entries
                    if len(PurePosixPath(entry.path).parts) >= 2
                    and PurePosixPath(entry.path).parts[0] == 'runs'
                }
            )
        results: list[dict[str, Any]] = []
        for run_id in run_ids:
            manifest = self.fetch_manifest(repo_id, run_id)
            results.append(_run_summary_from_manifest(run_id, manifest))
        return results


class LocalRecordsHub:
    """Local filesystem fake/mirror hub implementing ``RecordsHub`` with zero network calls."""

    def __init__(self, root: Path) -> None:
        self.root = Path(root)

    def _repo_dir(self, repo_id: str) -> Path:
        parts = PurePosixPath(repo_id.strip('/')).parts
        if len(parts) != 2 or any(p in ('', '.', '..') for p in parts):
            raise ValueError(f'Invalid dataset repo_id: {repo_id!r}')
        return self.root / parts[0] / parts[1]

    def _meta_path(self, repo_id: str) -> Path:
        return self._repo_dir(repo_id) / '_dataset.json'

    def set_visibility(self, repo_id: str, *, private: bool) -> None:
        repo_dir = self._repo_dir(repo_id)
        repo_dir.mkdir(parents=True, exist_ok=True)
        self._meta_path(repo_id).write_text(
            json.dumps({'repo_id': repo_id, 'private': bool(private)}, indent=2) + '\n',
            encoding='utf-8',
        )

    def dataset_visibility(self, repo_id: str) -> bool:
        meta_path = self._meta_path(repo_id)
        if not meta_path.is_file():
            raise LookupError(f'Dataset {repo_id!r} does not exist')
        meta = json.loads(meta_path.read_text(encoding='utf-8'))
        return bool(meta.get('private', False))

    def ensure_private_dataset(self, repo_id: str) -> None:
        meta_path = self._meta_path(repo_id)
        if not meta_path.is_file():
            self.set_visibility(repo_id, private=True)
            return
        if not self.dataset_visibility(repo_id):
            raise PublicDatasetError(
                f'Refusing to push run records to non-private Hugging Face dataset {repo_id!r}'
            )

    def upload_run_folder(
        self,
        repo_id: str,
        run_id: str,
        staging_dir: Path,
        commit_message: str,
    ) -> None:
        del commit_message
        if not self._meta_path(repo_id).is_file():
            raise LookupError(f'Dataset {repo_id!r} does not exist')
        dest = self._repo_dir(repo_id) / 'runs' / run_id
        tmp_dest = dest.with_name(f'.tmp-{run_id}-{os.getpid()}')
        if tmp_dest.exists():
            shutil.rmtree(tmp_dest)
        shutil.copytree(staging_dir, tmp_dest)
        if dest.exists():
            shutil.rmtree(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp_dest.rename(dest)

    def download_run_folder(
        self,
        repo_id: str,
        run_id: str,
        staging_dir: Path,
    ) -> Path:
        if not self._meta_path(repo_id).is_file():
            raise LookupError(f'Dataset {repo_id!r} does not exist')
        src = self._repo_dir(repo_id) / 'runs' / run_id
        if not src.is_dir():
            raise RecordsError(f'Run {run_id!r} not found in dataset {repo_id!r}')
        dest = staging_dir / 'runs' / run_id
        shutil.copytree(src, dest)
        return dest

    def fetch_manifest(self, repo_id: str, run_id: str) -> dict[str, Any] | None:
        manifest_path = self._repo_dir(repo_id) / 'runs' / run_id / MANIFEST_FILENAME
        if not manifest_path.is_file():
            return None
        raw = json.loads(manifest_path.read_text(encoding='utf-8'))
        if not isinstance(raw, dict):
            raise RecordsError(f'Remote {MANIFEST_FILENAME} for {run_id!r} is not a JSON object')
        return raw

    def list_runs(self, repo_id: str) -> list[dict[str, Any]]:
        if not self._meta_path(repo_id).is_file():
            raise LookupError(f'Dataset {repo_id!r} does not exist')
        runs_root = self._repo_dir(repo_id) / 'runs'
        if not runs_root.is_dir():
            return []
        results: list[dict[str, Any]] = []
        for child in sorted(runs_root.iterdir()):
            if not child.is_dir() or child.name.startswith('.'):
                continue
            manifest = self.fetch_manifest(repo_id, child.name)
            results.append(_run_summary_from_manifest(child.name, manifest))
        return results


def _run_summary_from_manifest(run_id: str, manifest: Mapping[str, Any] | None) -> dict[str, Any]:
    if manifest is None:
        return {'run_id': run_id, 'has_manifest': False}
    files = manifest.get('files')
    return {
        'run_id': run_id,
        'has_manifest': True,
        'agent': manifest.get('agent'),
        'dataset': manifest.get('dataset'),
        'synced_at': manifest.get('synced_at'),
        'suite_commit': manifest.get('suite_commit'),
        'files': len(files) if isinstance(files, list) else 0,
    }


def default_hub() -> RecordsHub:
    """Return the active ``RecordsHub`` (``LocalRecordsHub`` when ``LOOP_RECORDS_HUB_DIR`` is set)."""
    local_dir = os.environ.get(ENV_LOCAL_HUB_DIR)
    if local_dir:
        return LocalRecordsHub(Path(local_dir))
    return HuggingFaceRecordsHub()


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec='seconds').replace('+00:00', 'Z')


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _safe_rel_posix(raw: str) -> str:
    posix = PurePosixPath(raw)
    if not raw or posix.is_absolute() or '..' in posix.parts or '.' in posix.parts or '\\' in raw or '\x00' in raw:
        raise ValueError(f'Unsafe relative record path: {raw!r}')
    return posix.as_posix()


def is_excluded_rel_path(rel_posix: str) -> bool:
    """Return ``True`` if ``rel_posix`` matches any excluded record kind or unsafe path."""
    if not rel_posix or '\\' in rel_posix or '\x00' in rel_posix:
        return True
    posix = PurePosixPath(rel_posix)
    if posix.is_absolute() or '..' in posix.parts or '.' in posix.parts:
        return True
    lowered_parts = [part.casefold() for part in posix.parts]
    if any(part in _EXCLUDED_DIR_PARTS for part in lowered_parts):
        return True
    if any(token in part for part in lowered_parts for token in _EXCLUDED_PATH_TOKENS):
        return True
    name_lower = posix.name.casefold()
    if name_lower in _EXCLUDED_FILENAMES:
        return True
    is_snapshot_artifact = (
        len(posix.parts) >= 4
        and posix.parts[0] == 'snapshots'
        and _SNAPSHOT_TARGET_RE.fullmatch(posix.parts[1]) is not None
        and posix.parts[2] == 'artifacts'
    )
    blocked_suffixes = ('.log', '.atif.json') if is_snapshot_artifact else _EXCLUDED_SUFFIXES
    if name_lower.endswith(blocked_suffixes):
        return True
    if name_lower.startswith('attempt-') and (name_lower.endswith('.prompt.md') or name_lower.endswith('.json')):
        return True
    return False


def _is_held_out(data: object) -> bool:
    """Whether a trial, a summary or a summary's catalog says it comes from held-out cases."""
    return isinstance(data, Mapping) and (
        data.get('stage') == 'holdout' or data.get('split') in ('holdout', 'test'))


def _validate_record_file_content(rel_posix: str, path: Path) -> None:
    """Refuse excluded or held-out content even if placed under an allowed path."""
    if path.is_symlink() or not path.is_file():
        raise RecordsError(f'Refusing non-regular file or symlink in records: {rel_posix}')
    parts = PurePosixPath(rel_posix).parts
    if parts[0] == 'snapshots':
        # A snapshot keeps the agent's own files, so only what says it is held-out is refused.
        if parts[-1] in ('summary.json', 'trials.jsonl') or parts[-3] == 'trials' and parts[-1].endswith('.json'):
            text = path.read_text(encoding='utf-8')
            for data in map(json.loads, filter(str.strip, text.splitlines() if parts[-1].endswith('l') else [text])):
                if _is_held_out(data) or isinstance(data, Mapping) and _is_held_out(data.get('catalog_identity')):
                    raise RecordsError(f'Refusing holdout results in run records: {rel_posix}')
    elif len(parts) == 3 and parts[0] == 'artifacts' and parts[2] == 'summary.json':
        data = json.loads(path.read_text(encoding='utf-8'))
        if not isinstance(data, Mapping) or _is_held_out(data) or _is_held_out(data.get('catalog_identity')):
            raise RecordsError(f'Refusing holdout summary in run records: {rel_posix}')
    elif len(parts) == 3 and parts[0] == 'artifacts' and parts[2] == 'trials.jsonl':
        for line in path.read_text(encoding='utf-8').splitlines():
            data = json.loads(line) if line.strip() else {}
            if not isinstance(data, Mapping) or _is_held_out(data):
                raise RecordsError(f'Refusing holdout trial record in run records: {rel_posix}')
    elif len(parts) == 5 and parts[0] == 'artifacts' and parts[2] == 'trials' and parts[4].endswith('.json'):
        data = json.loads(path.read_text(encoding='utf-8'))
        if not isinstance(data, Mapping) or _is_held_out(data):
            raise RecordsError(f'Refusing holdout trial record in run records: {rel_posix}')
    elif len(parts) == 3 and parts[0] == 'confirmations' and parts[2] == 'verdict.json':
        data = json.loads(path.read_text(encoding='utf-8'))
        if not isinstance(data, Mapping) or set(data) != {'verdict'} or data['verdict'] not in ledger.CONFIRMATIONS:
            raise RecordsError(f'Refusing malformed confirmation verdict in run records: {rel_posix}')
    elif len(parts) == 3 and parts[0] == 'confirmations' and parts[2] == 'request.json':
        data = json.loads(path.read_text(encoding='utf-8'))
        if not isinstance(data, Mapping) or not set(data) <= {'baseline', 'candidate', 'limit'}:
            raise RecordsError(f'Refusing unexpected confirmation request payload in run records: {rel_posix}')


def _classify_allowed_rel_path(rel_posix: str, path: Path | None = None) -> str | None:
    """Return the record kind if ``rel_posix`` is strictly allowlisted, else ``None``."""
    if rel_posix == MANIFEST_FILENAME or is_excluded_rel_path(rel_posix):
        return None
    parts = PurePosixPath(rel_posix).parts
    if parts == ('ledger.jsonl',):
        return 'ledger'
    if parts == ('resumes.jsonl',):
        return 'resumes'
    if parts == ('MANIFEST.json',):
        return 'legacy_manifest'
    if parts == ('settings.toml',):
        return 'settings'
    if parts == ('noise.json',):
        return 'noise_record'
    if parts == ('strength_report.json',) or (
        len(parts) == 2 and parts[0] == 'strength' and parts[1].endswith('.json') and not parts[1].startswith('.')
    ):
        return 'strength_report'
    if len(parts) == 2 and parts[0] == 'patches' and parts[1].endswith('.patch') and not parts[1].startswith('.'):
        return 'patch'
    if len(parts) >= 3 and parts[0] == 'snapshots' and _SNAPSHOT_TARGET_RE.fullmatch(parts[1]):
        if parts[2:] == ('manifest.json',):
            return 'snapshot_manifest'
        if parts[2:] == ('meta.json',):
            return 'snapshot_meta'
        if len(parts) >= 4 and parts[2] == 'artifacts':
            if path is not None:
                _validate_record_file_content(rel_posix, path)
            return 'snapshot_artifact'
        return None
    if len(parts) == 3 and parts[0] == 'artifacts' and parts[2] == 'summary.json':
        if path is not None:
            _validate_record_file_content(rel_posix, path)
        return 'round_summary'
    if len(parts) == 3 and parts[0] == 'artifacts' and parts[2] == 'trials.jsonl':
        if path is not None:
            _validate_record_file_content(rel_posix, path)
        return 'trial_record'
    if (
        len(parts) == 5
        and parts[0] == 'artifacts'
        and parts[2] == 'trials'
        and _ROUND_DIR_RE.fullmatch(parts[3])
        and parts[4].endswith('.json')
        and not parts[4].startswith('.')
    ):
        if path is not None:
            _validate_record_file_content(rel_posix, path)
        return 'trial_record'
    if parts == ('confirmations', 'uses.json'):
        return 'confirmation_uses'
    if len(parts) == 3 and parts[0] == 'confirmations' and parts[2] == 'verdict.json':
        if path is not None:
            _validate_record_file_content(rel_posix, path)
        return 'confirmation_verdict'
    if len(parts) == 3 and parts[0] == 'confirmations' and parts[2] == 'request.json':
        if path is not None:
            _validate_record_file_content(rel_posix, path)
        return 'confirmation_request'
    return None


def _read_ledger_hints(run_dir: Path) -> dict[str, Any]:
    """Read ledger metadata tolerantly (also supporting in-progress or Schema 1 ledgers)."""
    ledger_path = run_dir / 'ledger.jsonl'
    if not ledger_path.is_file():
        return {
            'suite_commit': None,
            'summary_shas': set(),
            'summary_names': set(),
            'commits': set(),
            'noise_sha': None,
            'has_confirmations': False,
        }
    suite_commit: str | None = None
    summary_shas: set[str] = set()
    summary_names: set[str] = set()
    commits: set[str] = set()
    noise_sha: str | None = None
    has_confirmations = False

    for raw_line in ledger_path.read_text(encoding='utf-8', errors='replace').splitlines():
        if not raw_line.strip():
            continue
        try:
            entry = json.loads(raw_line)
        except ValueError:
            continue
        if not isinstance(entry, Mapping):
            continue
        body = ledger._body(entry)
        kind = entry.get('kind')
        if kind == 'run-start':
            if isinstance(body.get('suite_commit'), str) and body['suite_commit']:
                suite_commit = body['suite_commit']
            if isinstance(body.get('baseline_summary_sha256'), str) and body['baseline_summary_sha256']:
                summary_shas.add(body['baseline_summary_sha256'])
            if isinstance(body.get('noise_record_sha256'), str) and body['noise_record_sha256']:
                noise_sha = body['noise_record_sha256']
        elif kind == 'iteration':
            cand = body.get('candidate')
            if isinstance(cand, Mapping) and isinstance(cand.get('commit'), str) and cand['commit']:
                commits.add(cand['commit'])
            scores = body.get('scores')
            if isinstance(scores, Mapping):
                for stage_name in ('climb', 'check'):
                    stage_data = scores.get(stage_name)
                    if not isinstance(stage_data, Mapping):
                        continue
                    for sha_key in ('summary_sha256', 'baseline_summary_sha256'):
                        sha = stage_data.get(sha_key)
                        if isinstance(sha, str) and sha:
                            summary_shas.add(sha)
                    for path_key in ('summary', 'baseline_summary'):
                        raw_p = stage_data.get(path_key)
                        if isinstance(raw_p, str) and raw_p:
                            parent_name = Path(raw_p).parent.name
                            if parent_name:
                                summary_names.add(parent_name)
        elif kind == 'confirmation':
            has_confirmations = True

    return {
        'suite_commit': suite_commit,
        'summary_shas': summary_shas,
        'summary_names': summary_names,
        'commits': commits,
        'noise_sha': noise_sha,
        'has_confirmations': has_confirmations,
    }


def _resolve_suite_commit(run_dir: Path, hints: Mapping[str, Any], root: Path) -> str:
    raw = hints.get('suite_commit')
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    if (root / '.git').exists():
        try:
            head = guard.git(root, 'rev-parse', 'HEAD').strip()
            if head:
                return head
        except RuntimeError:
            pass
    return 'unknown'


def _resolve_run_dir(
    run: str | Path,
    loaded: settings.Settings,
    *,
    runs_dir: Path | None = None,
    root: Path = ROOT,
) -> Path:
    if runs_dir is not None:
        return ledger.run_path(run, runs_dir)
    raw_path = Path(run)
    if raw_path.is_dir() or (raw_path / 'ledger.jsonl').exists():
        return raw_path
    return loop_paths.agent_paths(root, loaded.name).run_dir(str(run))


def _stage_eval_dir(
    eval_dir: Path,
    staged: dict[str, tuple[Path, str]],
) -> None:
    if eval_dir.is_symlink() or not eval_dir.is_dir():
        return
    if is_excluded_rel_path(f'artifacts/{eval_dir.name}'):
        return
    summary_path = eval_dir / 'summary.json'
    if summary_path.is_file() and not summary_path.is_symlink():
        rel = f'artifacts/{eval_dir.name}/summary.json'
        if rel not in staged:
            kind = _classify_allowed_rel_path(rel, summary_path)
            if kind is not None:
                staged[rel] = (summary_path, kind)
    trials_jsonl = eval_dir / 'trials.jsonl'
    if trials_jsonl.is_file() and not trials_jsonl.is_symlink():
        rel = f'artifacts/{eval_dir.name}/trials.jsonl'
        if rel not in staged:
            kind = _classify_allowed_rel_path(rel, trials_jsonl)
            if kind is not None:
                staged[rel] = (trials_jsonl, kind)
    trials_root = eval_dir / 'trials'
    if trials_root.is_dir() and not trials_root.is_symlink():
        for round_dir in sorted(trials_root.iterdir()):
            if (
                round_dir.is_symlink()
                or not round_dir.is_dir()
                or not _ROUND_DIR_RE.fullmatch(round_dir.name)
            ):
                continue
            for trial_file in sorted(round_dir.iterdir()):
                if trial_file.is_symlink() or not trial_file.is_file():
                    continue
                rel = f'artifacts/{eval_dir.name}/trials/{round_dir.name}/{trial_file.name}'
                if rel not in staged:
                    try:
                        kind = _classify_allowed_rel_path(rel, trial_file)
                    except RecordsError:
                        continue
                    if kind is not None:
                        staged[rel] = (trial_file, kind)


def collect_record_files(
    run_dir: Path,
    loaded: settings.Settings,
    *,
    root: Path = ROOT,
) -> tuple[dict[str, tuple[Path, str]], dict[str, Any]]:
    """Collect every allowed local record file for ``run_dir`` without following symlinks or leaking exclusions."""
    if not run_dir.is_dir():
        raise FileNotFoundError(f'Run directory does not exist: {run_dir}')

    run_id = run_dir.name
    hints = _read_ledger_hints(run_dir)
    staged: dict[str, tuple[Path, str]] = {}

    for dirpath, dirnames, filenames in os.walk(run_dir, followlinks=False):
        current_dir = Path(dirpath)
        kept_dirs: list[str] = []
        for dirname in sorted(dirnames):
            candidate_dir = current_dir / dirname
            if candidate_dir.is_symlink():
                continue
            rel_dir = candidate_dir.relative_to(run_dir).as_posix()
            if is_excluded_rel_path(rel_dir):
                continue
            kept_dirs.append(dirname)
        dirnames[:] = kept_dirs

        for filename in sorted(filenames):
            file_path = current_dir / filename
            if file_path.is_symlink() or not file_path.is_file():
                continue
            rel = file_path.relative_to(run_dir).as_posix()
            try:
                kind = _classify_allowed_rel_path(rel, file_path)
            except RecordsError:
                continue
            if kind is not None:
                staged[rel] = (file_path, kind)

    paths = loop_paths.agent_paths(root, loaded.name)

    if 'noise.json' not in staged:
        found_noise = noise.find_record_path(loaded, root=root)
        if found_noise is not None and found_noise.is_file() and not found_noise.is_symlink():
            staged['noise.json'] = (found_noise, 'noise_record')

    if 'settings.toml' not in staged and loaded.path.is_file() and not loaded.path.is_symlink():
        staged['settings.toml'] = (loaded.path, 'settings')

    if paths.artifacts_dir.is_dir() and not paths.artifacts_dir.is_symlink():
        summary_shas: set[str] = set(hints['summary_shas'])
        summary_names: set[str] = set(hints['summary_names'])
        for eval_dir in sorted(paths.artifacts_dir.iterdir()):
            if eval_dir.is_symlink() or not eval_dir.is_dir():
                continue
            name = eval_dir.name
            matches_name = (
                name == f'{run_id}-baseline'
                or name == f'{run_id}-baseline-check'
                or name in summary_names
                or (
                    (match := _EVAL_RUN_RE.fullmatch(name)) is not None
                    and match.group('run') == run_id
                )
            )
            matches_sha = False
            summary_file = eval_dir / 'summary.json'
            if not matches_name and summary_shas and summary_file.is_file() and not summary_file.is_symlink():
                matches_sha = _sha256_bytes(summary_file.read_bytes()) in summary_shas
            if matches_name or matches_sha:
                _stage_eval_dir(eval_dir, staged)

    commits: set[str] = set(hints['commits'])
    if (hints['has_confirmations'] or commits) and paths.confirmations_dir.is_dir():
        uses_file = paths.confirmations_dir / 'uses.json'
        if 'confirmations/uses.json' not in staged and uses_file.is_file() and not uses_file.is_symlink():
            staged['confirmations/uses.json'] = (uses_file, 'confirmation_uses')
        for commit_ref in sorted(commits):
            if is_excluded_rel_path(f'confirmations/{commit_ref}'):
                continue
            cand_dir = paths.confirmations_dir / commit_ref
            if cand_dir.is_symlink() or not cand_dir.is_dir():
                continue
            for fname, kind in (('verdict.json', 'confirmation_verdict'), ('request.json', 'confirmation_request')):
                rel = f'confirmations/{commit_ref}/{fname}'
                fpath = cand_dir / fname
                if rel not in staged and fpath.is_file() and not fpath.is_symlink():
                    try:
                        checked_kind = _classify_allowed_rel_path(rel, fpath)
                    except RecordsError:
                        continue
                    if checked_kind == kind:
                        staged[rel] = (fpath, kind)

    return staged, hints


def manifest_to_dict(manifest: contract.RecordsManifest) -> dict[str, Any]:
    return {
        'schema_version': manifest.schema_version,
        'agent': manifest.agent,
        'dataset': manifest.dataset,
        'run_id': manifest.run_id,
        'synced_at': manifest.synced_at,
        'suite_commit': manifest.suite_commit,
        'files': [asdict(entry) for entry in manifest.files],
    }


def parse_manifest_dict(
    data: Mapping[str, Any],
    *,
    expected_run_id: str | None = None,
    expected_agent: str | None = None,
) -> contract.RecordsManifest:
    """Validate and parse a ``loop.records-manifest.v1`` dictionary, refusing excluded or unsafe paths."""
    required = {'schema_version', 'agent', 'dataset', 'run_id', 'synced_at', 'suite_commit', 'files'}
    if set(data) != required:
        raise RecordsError(
            f'Invalid records manifest keys: missing={sorted(required - set(data))}, '
            f'unknown={sorted(set(data) - required)}'
        )
    if data['schema_version'] != SCHEMA_VERSION:
        raise RecordsError(f'Unsupported records manifest schema_version: {data["schema_version"]!r}')
    for key in ('agent', 'dataset', 'run_id', 'synced_at', 'suite_commit'):
        val = data[key]
        if not isinstance(val, str) or not val.strip():
            raise RecordsError(f'Records manifest {key!r} must be a non-empty string')
    run_id = str(data['run_id'])
    agent = str(data['agent'])
    if expected_run_id is not None and run_id != expected_run_id:
        raise RecordsError(f'Records manifest run_id {run_id!r} does not match expected {expected_run_id!r}')
    if expected_agent is not None and agent != expected_agent:
        raise RecordsError(f'Records manifest agent {agent!r} does not match expected {expected_agent!r}')

    raw_files = data['files']
    if not isinstance(raw_files, list) or not raw_files:
        raise RecordsError('Records manifest must contain at least one file entry')
    prefix = f'runs/{run_id}/'
    entries: list[contract.RecordFileEntry] = []
    seen_paths: set[str] = set()
    for item in raw_files:
        if not isinstance(item, Mapping) or set(item) != {'path', 'sha256', 'size_bytes', 'kind'}:
            raise RecordsError(f'Invalid records manifest file entry: {item!r}')
        raw_path = _safe_rel_posix(str(item['path']))
        if not raw_path.startswith(prefix):
            raise RecordsError(f'Records manifest path {raw_path!r} must live under {prefix!r}')
        rel_in_run = raw_path[len(prefix):]
        if _classify_allowed_rel_path(rel_in_run, None) is None:
            raise RecordsError(f'Records manifest contains excluded or disallowed path: {rel_in_run!r}')
        sha = str(item['sha256'])
        if not _HEX64_RE.fullmatch(sha):
            raise RecordsError(f'Invalid SHA-256 in records manifest for {raw_path!r}: {sha!r}')
        size_raw = item['size_bytes']
        if isinstance(size_raw, bool) or not isinstance(size_raw, int) or size_raw < 0:
            raise RecordsError(f'Invalid size_bytes in records manifest for {raw_path!r}: {size_raw!r}')
        kind = str(item['kind'])
        if not kind.strip():
            raise RecordsError(f'Empty kind in records manifest for {raw_path!r}')
        if raw_path in seen_paths:
            raise RecordsError(f'Duplicate path in records manifest: {raw_path!r}')
        seen_paths.add(raw_path)
        entries.append(
            contract.RecordFileEntry(
                path=raw_path,
                sha256=sha,
                size_bytes=size_raw,
                kind=kind,
            )
        )
    return contract.RecordsManifest(
        schema_version=SCHEMA_VERSION,
        agent=agent,
        dataset=str(data['dataset']),
        run_id=run_id,
        synced_at=str(data['synced_at']),
        suite_commit=str(data['suite_commit']),
        files=tuple(entries),
    )


def build_manifest(
    run_dir: Path,
    loaded: settings.Settings,
    *,
    root: Path = ROOT,
    synced_at: str | None = None,
) -> contract.RecordsManifest:
    """Compute the deterministic ``RecordsManifest`` for ``run_dir`` without uploading."""
    staged, hints = collect_record_files(run_dir, loaded, root=root)
    if not staged:
        raise RecordsError(f'No allowed record files found in {run_dir}')
    run_id = run_dir.name
    entries: list[contract.RecordFileEntry] = []
    for rel in sorted(staged):
        src_path, kind = staged[rel]
        data = src_path.read_bytes()
        entries.append(
            contract.RecordFileEntry(
                path=f'runs/{run_id}/{rel}',
                sha256=_sha256_bytes(data),
                size_bytes=len(data),
                kind=kind,
            )
        )
    return contract.RecordsManifest(
        schema_version=SCHEMA_VERSION,
        agent=loaded.name,
        dataset=loaded.records_dataset,
        run_id=run_id,
        synced_at=synced_at or _utc_now(),
        suite_commit=_resolve_suite_commit(run_dir, hints, root),
        files=tuple(entries),
    )


def stage_run_records(
    run_dir: Path,
    loaded: settings.Settings,
    staging_dir: Path,
    *,
    root: Path = ROOT,
    synced_at: str | None = None,
) -> contract.RecordsManifest:
    """Stage only allowed record files into ``staging_dir`` and write ``records_manifest.json``."""
    staged, hints = collect_record_files(run_dir, loaded, root=root)
    if not staged:
        raise RecordsError(f'No allowed record files found in {run_dir}')
    run_id = run_dir.name
    entries: list[contract.RecordFileEntry] = []
    for rel in sorted(staged):
        if is_excluded_rel_path(rel):
            raise RecordsError(f'Excluded file slipped into staging: {rel!r}')
        src_path, kind = staged[rel]
        data = src_path.read_bytes()
        dest = staging_dir / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)
        entries.append(
            contract.RecordFileEntry(
                path=f'runs/{run_id}/{rel}',
                sha256=_sha256_bytes(data),
                size_bytes=len(data),
                kind=kind,
            )
        )
    manifest = contract.RecordsManifest(
        schema_version=SCHEMA_VERSION,
        agent=loaded.name,
        dataset=loaded.records_dataset,
        run_id=run_id,
        synced_at=synced_at or _utc_now(),
        suite_commit=_resolve_suite_commit(run_dir, hints, root),
        files=tuple(entries),
    )
    manifest_payload = manifest_to_dict(manifest)
    parse_manifest_dict(manifest_payload, expected_run_id=run_id, expected_agent=loaded.name)
    (staging_dir / MANIFEST_FILENAME).write_text(
        json.dumps(manifest_payload, indent=2, allow_nan=False) + '\n',
        encoding='utf-8',
    )
    return manifest


def push_run(
    run: str | Path,
    loaded: settings.Settings,
    *,
    runs_dir: Path | None = None,
    root: Path = ROOT,
    hub: RecordsHub | None = None,
) -> contract.RecordsManifest:
    """Stage allowed records for ``run`` and push them to the private dataset."""
    run_dir = _resolve_run_dir(run, loaded, runs_dir=runs_dir, root=root)
    active_hub = hub or default_hub()
    active_hub.ensure_private_dataset(loaded.records_dataset)
    with tempfile.TemporaryDirectory(prefix='loop-records-push-') as tmp:
        staging_dir = Path(tmp)
        manifest = stage_run_records(run_dir, loaded, staging_dir, root=root)
        active_hub.upload_run_folder(
            loaded.records_dataset,
            manifest.run_id,
            staging_dir,
            f'Sync loop records for {loaded.name}/{manifest.run_id}',
        )
    return manifest


def pull_run(
    run: str,
    loaded: settings.Settings,
    *,
    runs_dir: Path | None = None,
    output_dir: Path | None = None,
    root: Path = ROOT,
    hub: RecordsHub | None = None,
) -> dict[str, Any]:
    """Pull ``run`` from ``loaded.records_dataset``, verify SHA-256s, and write to the local run folder."""
    validated_run = ledger._run_name(run)
    active_hub = hub or default_hub()
    raw_manifest = active_hub.fetch_manifest(loaded.records_dataset, validated_run)
    if raw_manifest is None:
        raise RecordsNotPushedError(
            f'No {MANIFEST_FILENAME} found for run {validated_run!r} in dataset {loaded.records_dataset!r}'
        )
    manifest = parse_manifest_dict(raw_manifest, expected_run_id=validated_run, expected_agent=loaded.name)

    if output_dir is not None:
        target_dir = Path(output_dir)
    elif runs_dir is not None:
        target_dir = ledger.run_path(validated_run, runs_dir)
    else:
        target_dir = loop_paths.agent_paths(root, loaded.name).run_dir(validated_run)

    prefix = f'runs/{validated_run}/'
    with tempfile.TemporaryDirectory(prefix='loop-records-pull-') as tmp:
        downloaded_run = active_hub.download_run_folder(loaded.records_dataset, validated_run, Path(tmp))
        verified_files: list[tuple[str, bytes]] = []
        for entry in manifest.files:
            rel = entry.path[len(prefix):]
            if is_excluded_rel_path(rel):
                raise RecordsError(f'Refusing excluded path in pulled records: {rel!r}')
            src = (downloaded_run / rel).resolve()
            try:
                src.relative_to(downloaded_run.resolve())
            except ValueError:
                raise RecordsError(f'Pulled path escapes run folder: {rel!r}') from None
            if not src.is_file() or src.is_symlink():
                raise RecordsError(f'Pulled record file missing or symlink: {rel}')
            data = src.read_bytes()
            if len(data) != entry.size_bytes:
                raise RecordsError(
                    f'Pulled record {rel} size {len(data)} does not match manifest {entry.size_bytes}'
                )
            actual_sha = _sha256_bytes(data)
            if actual_sha != entry.sha256:
                raise RecordsError(
                    f'Pulled record {rel} SHA-256 {actual_sha} does not match manifest {entry.sha256}'
                )
            verified_files.append((rel, data))

        target_dir.mkdir(parents=True, exist_ok=True)
        for rel, data in verified_files:
            dest = target_dir / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)
        (target_dir / MANIFEST_FILENAME).write_text(
            json.dumps(raw_manifest, indent=2, allow_nan=False) + '\n',
            encoding='utf-8',
        )

    return {
        'ok': True,
        'agent': loaded.name,
        'dataset': loaded.records_dataset,
        'run_id': validated_run,
        'run_dir': str(target_dir),
        'files': len(manifest.files),
        'synced_at': manifest.synced_at,
    }


def list_runs(
    loaded: settings.Settings,
    *,
    run: str | None = None,
    hub: RecordsHub | None = None,
) -> dict[str, Any]:
    """List runs (or inspect one run's manifest) in ``loaded.records_dataset``."""
    active_hub = hub or default_hub()
    private = active_hub.dataset_visibility(loaded.records_dataset)
    if run is not None:
        validated_run = ledger._run_name(run)
        raw_manifest = active_hub.fetch_manifest(loaded.records_dataset, validated_run)
        if raw_manifest is None:
            raise LookupError(
                f'Run {validated_run!r} not found in dataset {loaded.records_dataset!r}'
            )
        manifest = parse_manifest_dict(raw_manifest, expected_run_id=validated_run)
        return {
            'agent': loaded.name,
            'dataset': loaded.records_dataset,
            'private': private,
            'run': _run_summary_from_manifest(validated_run, raw_manifest),
            'manifest': manifest_to_dict(manifest),
        }
    runs = active_hub.list_runs(loaded.records_dataset)
    return {
        'agent': loaded.name,
        'dataset': loaded.records_dataset,
        'private': private,
        'runs': runs,
    }


def verify_pushed_manifest(
    run_dir: Path,
    loaded: settings.Settings,
    *,
    root: Path = ROOT,
    hub: RecordsHub | None = None,
) -> contract.RecordsManifest:
    """Verify that a pushed manifest exists in the hub and matches local run records byte-for-byte."""
    active_hub = hub or default_hub()
    run_id = run_dir.name
    raw_remote = active_hub.fetch_manifest(loaded.records_dataset, run_id)
    if raw_remote is None:
        raise RecordsNotPushedError(
            f'Refusing to prune records for {run_id!r}: no pushed {MANIFEST_FILENAME} found in '
            f'{loaded.records_dataset!r}'
        )
    remote_manifest = parse_manifest_dict(raw_remote, expected_run_id=run_id, expected_agent=loaded.name)
    local_manifest = build_manifest(run_dir, loaded, root=root, synced_at=remote_manifest.synced_at)

    remote_map = {entry.path: (entry.sha256, entry.size_bytes, entry.kind) for entry in remote_manifest.files}
    local_map = {entry.path: (entry.sha256, entry.size_bytes, entry.kind) for entry in local_manifest.files}
    if remote_map != local_map:
        missing_remote = sorted(set(local_map) - set(remote_map))
        extra_remote = sorted(set(remote_map) - set(local_map))
        changed = sorted(
            path for path in (set(local_map) & set(remote_map)) if local_map[path] != remote_map[path]
        )
        raise RecordsManifestMismatchError(
            f'Refusing to prune records for {run_id!r}: local records do not match pushed manifest '
            f'(unpushed={missing_remote}, remote_only={extra_remote}, modified={changed})'
        )
    return remote_manifest


class SyncSession:
    """Tracks automatic post-append pushes and stops after 3 consecutive failures."""

    def __init__(
        self,
        loaded: settings.Settings,
        *,
        root: Path = ROOT,
        hub: RecordsHub | None = None,
        max_consecutive_failures: int = DEFAULT_MAX_CONSECUTIVE_FAILURES,
    ) -> None:
        self.loaded = loaded
        self.root = Path(root)
        self.hub = hub
        self.max_consecutive_failures = max_consecutive_failures
        self.consecutive_failures = 0
        self.push_count = 0

    def on_append(self, folder: Path, kind: str) -> None:
        if folder.name in ('', '.', '..'):
            return
        active_hub = self.hub or default_hub()
        try:
            push_run(folder, self.loaded, root=self.root, hub=active_hub)
        except PublicDatasetError:
            if kind == 'stop':
                print(
                    f'Warning: records push skipped on stop for non-private dataset '
                    f'{self.loaded.records_dataset!r}',
                    file=sys.stderr,
                )
                return
            raise
        except Exception as error:
            self.consecutive_failures += 1
            print(
                f'Warning: failed to push run records for {folder.name} after {kind} '
                f'({self.consecutive_failures}/{self.max_consecutive_failures}): {type(error).__name__}: {error}',
                file=sys.stderr,
            )
            if kind != 'stop' and self.consecutive_failures >= self.max_consecutive_failures:
                raise RecordsPushLimitError(
                    f'Failed to push run records {self.consecutive_failures} times in a row '
                    f'to {self.loaded.records_dataset!r}: {type(error).__name__}: {error}'
                ) from error
            return
        self.consecutive_failures = 0
        self.push_count += 1


_ACTIVE_SYNC_SESSION: ContextVar[SyncSession | None] = ContextVar('_ACTIVE_RECORDS_SYNC_SESSION', default=None)


@contextmanager
def sync_session(
    loaded: settings.Settings,
    *,
    root: Path = ROOT,
    hub: RecordsHub | None = None,
    max_consecutive_failures: int = DEFAULT_MAX_CONSECUTIVE_FAILURES,
) -> Iterator[SyncSession]:
    """Activate automatic post-append pushing for ``loaded`` inside the current context."""
    existing = _ACTIVE_SYNC_SESSION.get()
    if existing is not None and existing.loaded.name == loaded.name and existing.root == Path(root):
        yield existing
        return
    session = SyncSession(
        loaded,
        root=root,
        hub=hub,
        max_consecutive_failures=max_consecutive_failures,
    )
    token_session = _ACTIVE_SYNC_SESSION.set(session)
    token_hook = ledger._AFTER_APPEND.set(session.on_append)
    try:
        yield session
    finally:
        ledger._AFTER_APPEND.reset(token_hook)
        _ACTIVE_SYNC_SESSION.reset(token_session)


def main(
    argv: list[str] | None = None,
    *,
    hub: RecordsHub | None = None,
    root: Path | None = None,
) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest='action', required=True)

    for action in ('push', 'pull', 'list'):
        cmd = sub.add_parser(action)
        cmd.add_argument('--agent', type=Path, default=None, help='Path to agent settings TOML')
        cmd.add_argument('--root', type=Path, default=None, help='Repository/state root override')
        if action in ('push', 'pull'):
            cmd.add_argument('--runs-dir', type=Path, default=None, help='Directory holding run folders')
        if action == 'pull':
            cmd.add_argument('--output', type=Path, default=None, help='Target run directory for pulled files')
            cmd.add_argument('run', help='Run ID to pull')
        else:
            cmd.add_argument('run', nargs='?', default=None, help='Optional run ID (or path for push)')

    arguments = parser.parse_args(argv)
    active_root = arguments.root or ROOT
    try:
        loaded = settings.load() if arguments.agent is None else settings.load(arguments.agent)
        if arguments.action == 'push':
            if arguments.run is not None:
                manifest = push_run(
                    arguments.run,
                    loaded,
                    runs_dir=arguments.runs_dir,
                    root=active_root,
                    hub=hub,
                )
                print(json.dumps(manifest_to_dict(manifest), indent=2, allow_nan=False))
                return 0
            target_runs_dir = arguments.runs_dir or loop_paths.agent_paths(active_root, loaded.name).runs_dir
            run_dirs = (
                sorted(p.parent for p in target_runs_dir.glob('*/ledger.jsonl'))
                if target_runs_dir.is_dir()
                else []
            )
            if not run_dirs:
                raise FileNotFoundError(f'No runs with ledger.jsonl found under {target_runs_dir}')
            manifests = [
                manifest_to_dict(push_run(run_dir, loaded, root=active_root, hub=hub))
                for run_dir in run_dirs
            ]
            print(json.dumps({'dataset': loaded.records_dataset, 'pushed': manifests}, indent=2, allow_nan=False))
            return 0
        if arguments.action == 'pull':
            pulled = pull_run(
                arguments.run,
                loaded,
                runs_dir=arguments.runs_dir,
                output_dir=arguments.output,
                root=active_root,
                hub=hub,
            )
            print(json.dumps(pulled, indent=2, allow_nan=False))
            return 0
        listed = list_runs(loaded, run=arguments.run, hub=hub)
        print(json.dumps(listed, indent=2, allow_nan=False))
        return 0
    except (OSError, LookupError, ValueError, TypeError, RecordsError) as error:
        print(f'Records {arguments.action} failed: {error}', file=sys.stderr)
        return 1 if isinstance(error, (PublicDatasetError, RecordsNotPushedError, RecordsManifestMismatchError)) else 2


if __name__ == '__main__':
    sys.exit(main())
