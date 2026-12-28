"""Isolated held-out confirmation runner and use-cap enforcement (#54, #774).

    .venv/bin/python -m loop.confirm --baseline <build> --candidate <build> [--agent <path>]

Only confirmation loads held-out case lists, through ``ConfirmContext``. The
command runs in its own process, redirects adapter output to
``confirmations/<candidate>/confirm.log``, prints only one word (``confirmed``,
``not-confirmed``, or ``regressed``) to stdout, writes only ``{"verdict": "<word>"}``
to ``verdict.json``, and never writes held-out scores to the ledger, run
records, or any proposer-readable log.

Use counting: ``uses.json`` tracks verdicts per declared held-out set. Once any
set reaches ``holdout_max_uses``, confirmation refuses with ``held-out-worn``.
Each candidate gets one verdict; re-confirming via ``confirm_isolated`` returns
the stored word without running.

``--limit-cases N`` runs a pilot of a build against itself on up to
``PILOT_MAX_CASES`` cases under ``confirmations/pilots/<N>/`` and stays out of
the use count.
"""
from __future__ import annotations

import argparse
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from contextvars import ContextVar
from dataclasses import dataclass
import fcntl
import importlib
import inspect
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import traceback
from typing import Any, cast

from loop import contract, rounds, settings
from loop.ledger import CONFIRMATIONS as WORDS

CONFIRMATIONS = Path('confirmations')
FRESH_CASES_ISSUE = 'https://github.com/existential-birds/code-review-benchmarks/issues/58'
PILOT_MAX_CASES = 2
CANDIDATE_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]*')

_ACTIVE_CONTEXT: ContextVar[ConfirmContext | None] = ContextVar('_ACTIVE_CONFIRM_CONTEXT', default=None)


class HeldOutWornError(ValueError):
    """Raised when one or more held-out sets have reached ``holdout_max_uses``."""


@dataclass(frozen=True)
class HeldOutSet:
    """Declaration of one held-out set and its initial verdict count."""

    name: str
    first_uses: int = 0


def _validate_candidate_id(candidate: str) -> str:
    if not isinstance(candidate, str) or candidate in ('.', '..') or not CANDIDATE_ID.fullmatch(candidate):
        raise ValueError(f'A candidate identifier must be a plain folder name: {candidate!r}')
    return candidate


def home(candidate: str, limit: int | None = None, root: Path = CONFIRMATIONS) -> Path:
    """The candidate's folder: ``confirmations/<candidate>``, or a pilot's under ``pilots/<N>``."""
    _validate_candidate_id(candidate)
    if limit is not None and not 1 <= limit <= PILOT_MAX_CASES:
        raise ValueError(f'--limit-cases must be from 1 to {PILOT_MAX_CASES}')
    return (root if limit is None else root / 'pilots' / str(limit)) / candidate


def verdict(candidate: str, root: Path = CONFIRMATIONS) -> str | None:
    """The loop's only read of a confirmation: its word, or None before one is given."""
    path = home(candidate, root=root) / 'verdict.json'
    if not path.exists():
        return None
    written = json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(written, dict) or set(written) != {'verdict'} or written['verdict'] not in WORDS:
        raise ValueError(f'{path} must hold {{"verdict": one of {WORDS}}} and nothing else')
    return str(written['verdict'])


def uses(root: Path = CONFIRMATIONS, initial_uses: Mapping[str, int] | None = None) -> dict[str, int]:
    """The verdicts given on each held-out set so far."""
    path = root / 'uses.json'
    if path.exists():
        loaded = json.loads(path.read_text(encoding='utf-8'))
        if not isinstance(loaded, dict):
            raise ValueError(f'{path} must hold a JSON object')
        return {str(key): int(val) for key, val in loaded.items()}
    return dict(initial_uses or {})


class ConfirmContext:
    """Isolated held-out access context; the only way an adapter may load a held-out list."""

    def __init__(
        self,
        *,
        settings: contract.AgentSettings | settings.Settings,
        baseline: str,
        candidate: str,
        out_dir: Path,
        baselines_dir: Path,
        root: Path,
        held_out_sets: Sequence[HeldOutSet] = (),
        uses_snapshot: Mapping[str, int] | None = None,
        limit_cases: int | None = None,
        concurrency: int | None = None,
        upstreams: Mapping[str, Path] | None = None,
    ) -> None:
        self.settings = settings
        self.agent_settings: contract.AgentSettings = cast(
            contract.AgentSettings,
            settings.agent if hasattr(settings, 'agent') else settings,
        )
        self.baseline = baseline
        self.candidate = candidate
        self.out_dir = Path(out_dir)
        self.baselines_dir = Path(baselines_dir)
        self.root = Path(root)
        self.held_out_sets = tuple(held_out_sets)
        self._declared_names = {item.name for item in self.held_out_sets}
        self._uses = dict(uses_snapshot or {})
        self.limit_cases = limit_cases
        self.concurrency = concurrency
        self.upstreams = dict(upstreams) if upstreams is not None else None
        self.accessed_sets: list[str] = []
        self._token: Any = None

    @property
    def is_pilot(self) -> bool:
        return self.limit_cases is not None

    @property
    def max_uses(self) -> int:
        return int(self.agent_settings.splits.holdout_max_uses)

    @classmethod
    def current(cls) -> ConfirmContext | None:
        return _ACTIVE_CONTEXT.get()

    @classmethod
    def require(cls) -> ConfirmContext:
        ctx = _ACTIVE_CONTEXT.get()
        if ctx is None:
            raise RuntimeError('Held-out lists may only be loaded inside an active ConfirmContext')
        return ctx

    def __enter__(self) -> ConfirmContext:
        if self._token is not None:
            raise RuntimeError('ConfirmContext is already active')
        self._token = _ACTIVE_CONTEXT.set(self)
        return self

    def __exit__(self, *_: object) -> None:
        if self._token is not None:
            _ACTIVE_CONTEXT.reset(self._token)
            self._token = None

    def load_holdout_list(
        self,
        set_name: str,
        source: Path | str | Callable[[], Sequence[str]],
        *,
        limit: int | None = None,
        sort: bool = False,
    ) -> tuple[str, ...]:
        """Load a held-out case list inside the active confirmation context and enforce use caps."""
        if _ACTIVE_CONTEXT.get() is not self:
            raise RuntimeError('Held-out lists may only be loaded inside an active ConfirmContext')
        if self._declared_names and set_name not in self._declared_names:
            raise ValueError(f'Unknown held-out set {set_name!r}; declared: {sorted(self._declared_names)}')
        if not self.is_pilot and self._uses.get(set_name, 0) >= self.max_uses:
            raise HeldOutWornError(
                f'held-out-worn: {set_name} gave {self.max_uses} verdicts, holdout_max_uses: '
                f'fresh held-out cases are needed ({FRESH_CASES_ISSUE})'
            )
        if set_name not in self.accessed_sets:
            self.accessed_sets.append(set_name)
        if callable(source):
            names = [str(item).strip() for item in source() if str(item).strip()]
        else:
            raw_lines = Path(source).read_text(encoding='utf-8').splitlines()
            names = [line.strip() for line in raw_lines if line.strip() and not line.strip().startswith('#')]
        if sort:
            names = sorted(names)
        effective_limit = self.limit_cases if limit is None else limit
        if effective_limit is not None:
            names = names[:effective_limit]
        return tuple(names)


def _resolve_adapter(adapter_spec: str | None, agent_name: str | None) -> Any:
    if adapter_spec:
        module_name, sep, attr_name = adapter_spec.partition(':')
        module = importlib.import_module(module_name)
        if not sep:
            return module
        target = getattr(module, attr_name)
        if isinstance(target, type):
            return target()
        if callable(target) and not hasattr(target, 'confirm') and not hasattr(target, 'run_confirm'):
            return target()
        return target
    if not agent_name:
        raise ValueError('Cannot resolve confirmation adapter without an agent name or --adapter')
    module_slug = agent_name.replace('-', '_')
    if not module_slug.isidentifier():
        raise ValueError(f'Invalid agent name for adapter resolution: {agent_name!r}')
    module_name = f'adapters.{module_slug}.confirm'
    try:
        return importlib.import_module(module_name)
    except ModuleNotFoundError as error:
        if error.name in ('adapters', f'adapters.{module_slug}', module_name):
            raise LookupError(f'No confirmation adapter module {module_name!r} for agent {agent_name!r}') from None
        raise


def _held_out_sets(
    adapter: Any,
    loaded: contract.AgentSettings | settings.Settings,
) -> tuple[HeldOutSet, ...]:
    if hasattr(adapter, 'held_out_sets'):
        raw = adapter.held_out_sets(loaded) if callable(adapter.held_out_sets) else adapter.held_out_sets
    elif hasattr(adapter, 'HELD_OUT_SETS'):
        raw = adapter.HELD_OUT_SETS
    elif hasattr(adapter, 'FIRST_USES'):
        raw = [HeldOutSet(name=str(name), first_uses=int(count)) for name, count in adapter.FIRST_USES.items()]
    else:
        agent_name = loaded.agent.name if hasattr(loaded, 'agent') else loaded.name
        return (HeldOutSet(name=f'{agent_name}-holdout', first_uses=0),)
    result: list[HeldOutSet] = []
    for item in raw:
        if isinstance(item, HeldOutSet):
            result.append(item)
        elif isinstance(item, str):
            result.append(HeldOutSet(name=item, first_uses=0))
        elif isinstance(item, Mapping):
            result.append(HeldOutSet(name=str(item['name']), first_uses=int(item.get('first_uses', 0))))
        else:
            raise TypeError(f'Invalid held-out set declaration: {item!r}')
    if not result:
        raise ValueError('Confirmation adapter must declare at least one held-out set')
    return tuple(result)


def _resolve_build(adapter: Any, arg: str) -> tuple[str, str]:
    if hasattr(adapter, 'resolve_build'):
        commit, build_ref = adapter.resolve_build(arg)
        return str(commit), str(build_ref)
    return arg, arg


def _invoke_adapter(
    adapter: Any,
    ctx: ConfirmContext,
    loaded: contract.AgentSettings | settings.Settings,
    base_id: str,
    base_build: str,
    cand_id: str,
    cand_build: str,
) -> str:
    if hasattr(adapter, 'run_confirm'):
        verdict_word = adapter.run_confirm(ctx)
    elif hasattr(adapter, 'confirm'):
        agent_settings = loaded.agent if hasattr(loaded, 'agent') else loaded
        layout = agent_settings.harness.layout
        base_res = contract.BuildResult(
            build_id=base_build,
            commit=base_id,
            harness_layout=layout,
            artifacts=(),
        )
        cand_res = contract.BuildResult(
            build_id=cand_build,
            commit=cand_id,
            harness_layout=layout,
            artifacts=(),
        )
        sig = inspect.signature(adapter.confirm)
        if 'context' in sig.parameters:
            verdict_word = adapter.confirm(agent_settings, base_res, cand_res, ctx.out_dir, context=ctx)
        else:
            verdict_word = adapter.confirm(agent_settings, base_res, cand_res, ctx.out_dir)
    else:
        raise TypeError(f'Confirmation adapter {adapter!r} must define run_confirm(ctx) or confirm(...)')
    if not isinstance(verdict_word, str) or verdict_word not in WORDS:
        raise ValueError(f'Confirmation verdict must be one of {WORDS}, got {verdict_word!r}')
    return verdict_word


def confirm(
    baseline: str,
    candidate: str,
    *,
    limits: contract.AgentSettings | settings.Settings,
    limit: int | None = None,
    concurrency: int | None = None,
    upstreams: Mapping[str, Path] | None = None,
    root: Path = CONFIRMATIONS,
    adapter: Any = None,
) -> str:
    """Score both builds on every held-out set inside ``ConfirmContext``, record the verdict word, and return it."""
    agent_settings = limits.agent if hasattr(limits, 'agent') else limits
    resolved_adapter = _resolve_adapter(None, agent_settings.name) if adapter is None else adapter
    if hasattr(resolved_adapter, 'validate_settings'):
        resolved_adapter.validate_settings(limits)

    here = home(candidate, limit, root)
    base_id, base_build = _resolve_build(resolved_adapter, baseline)
    cand_id, cand_build = _resolve_build(resolved_adapter, candidate)
    if (base_id == cand_id) != (limit is not None):
        raise ValueError(
            'A pilot (--limit-cases) scores a build against itself, and only a pilot does: '
            + ('the candidate is the baseline' if limit is None else 'the candidate is not the baseline')
        )

    declared_sets = _held_out_sets(resolved_adapter, limits)
    initial_uses = {item.name: item.first_uses for item in declared_sets}
    max_uses = int(agent_settings.splits.holdout_max_uses)

    root.mkdir(parents=True, exist_ok=True)
    with open(root / 'lock', 'w', encoding='utf-8') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError('Another loop.confirm is running') from None
        if (here / 'verdict.json').exists():
            raise ValueError(f'{candidate} already has a verdict; a candidate is confirmed once, with no retry')
        count = uses(root, initial_uses=initial_uses)
        for name, first in initial_uses.items():
            count.setdefault(name, first)
        if spent := sorted(name for name, used in count.items() if used >= max_uses):
            raise HeldOutWornError(
                f'held-out-worn: {", ".join(spent)} gave {max_uses} verdicts, holdout_max_uses: '
                f'fresh held-out cases are needed ({FRESH_CASES_ISSUE})'
            )

        here.mkdir(parents=True, exist_ok=True)
        request = dict(baseline=base_id, candidate=cand_id, limit=limit)
        request_path = here / 'request.json'
        if request_path.exists() and json.loads(request_path.read_text(encoding='utf-8')) != request:
            raise ValueError(
                f'{candidate} was started as {json.loads(request_path.read_text(encoding="utf-8"))}; '
                'a confirmation keeps its baseline'
            )
        rounds._write(request_path, request)

        ctx = ConfirmContext(
            settings=limits,
            baseline=baseline,
            candidate=candidate,
            out_dir=here,
            baselines_dir=here.parent / 'baselines' / base_id,
            root=root,
            held_out_sets=declared_sets,
            uses_snapshot=count,
            limit_cases=limit,
            concurrency=concurrency,
            upstreams=upstreams,
        )
        with ctx:
            try:
                word = _invoke_adapter(resolved_adapter, ctx, limits, base_id, base_build, cand_id, cand_build)
            except HeldOutWornError:
                raise
            except Exception:
                # The adapter's error can name held-out cases, and this one goes in the run's pushed ledger.
                log = here / 'confirm.log'
                with open(log, 'a', encoding='utf-8') as file:
                    traceback.print_exc(file=file)
                raise RuntimeError(f'Confirmation failed; the cause is in {log}') from None

        if limit is None:
            # Counted before the verdict is written, so a crash between the two can only over-count.
            rounds._write(root / 'uses.json', {name: used + 1 for name, used in count.items()})
        rounds._write(here / 'verdict.json', {'verdict': word})
    return word


def _build_id_arg(value: str | contract.BuildResult) -> str:
    if isinstance(value, contract.BuildResult):
        if value.build_id == 'pinned':
            return 'pinned'
        return value.commit or value.build_id
    return value


def confirm_isolated(
    baseline: str | contract.BuildResult,
    candidate: str | contract.BuildResult,
    *,
    limits: settings.Settings | None = None,
    agent_path: Path | None = None,
    adapter_spec: str | None = None,
    limit: int | None = None,
    concurrency: int | None = None,
    root: Path = CONFIRMATIONS,
    cwd: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> contract.ConfirmationVerdict:
    """Confirm ``candidate`` in a separate process and read back only its one-word verdict.

    If ``candidate`` already has a stored verdict under ``root``, returns that stored word
    immediately without spawning a confirmation process or running the adapter.
    """
    base_arg = _build_id_arg(baseline)
    cand_arg = _build_id_arg(candidate)
    if limit is None:
        stored = verdict(cand_arg, root=root)
        if stored is not None:
            return stored  # type: ignore[return-value]
    else:
        pilot_verdict = home(cand_arg, limit, root=root) / 'verdict.json'
        if pilot_verdict.exists():
            written = json.loads(pilot_verdict.read_text(encoding='utf-8'))
            if isinstance(written, dict) and set(written) == {'verdict'} and written['verdict'] in WORDS:
                return cast(contract.ConfirmationVerdict, written['verdict'])

    resolved_agent = agent_path if agent_path is not None else (limits.path if limits is not None else None)
    command = [sys.executable, '-m', 'loop.confirm', '--baseline', base_arg, '--candidate', cand_arg]
    if concurrency is not None:
        command += ['--concurrency', str(concurrency)]
    elif limits is not None:
        command += ['--concurrency', str(limits['concurrency'])]
    if limit is not None:
        command += ['--limit-cases', str(limit)]
    if resolved_agent is not None:
        command += ['--agent', str(resolved_agent)]
    if adapter_spec is not None:
        command += ['--adapter', adapter_spec]
    if root != CONFIRMATIONS:
        command += ['--root', str(root)]

    proc_env = dict(os.environ if env is None else env)
    result = subprocess.run(command, cwd=cwd, env=proc_env, capture_output=True, text=True, check=False)
    if result.returncode:
        err = result.stderr.strip() or f'loop.confirm exited {result.returncode}'
        if 'held-out-worn' in err or 'held_out_worn' in err or FRESH_CASES_ISSUE in err:
            raise HeldOutWornError(err)
        raise RuntimeError(err)

    stdout_word = result.stdout.strip()
    if stdout_word not in WORDS:
        raise ValueError(f'loop.confirm must print one word from {WORDS}, got {stdout_word!r}')
    if limit is None:
        stored = verdict(cand_arg, root=root)
        if stored is None:
            raise RuntimeError('loop.confirm exited 0 and wrote no verdict')
        if stored != stdout_word:
            raise RuntimeError(f'loop.confirm stdout {stdout_word!r} disagrees with verdict.json {stored!r}')
    return stdout_word  # type: ignore[return-value]


@contextmanager
def _quiet(log: Path) -> Iterator[None]:
    """Send this process's output, and every command's it runs, to ``log``."""
    log.parent.mkdir(parents=True, exist_ok=True)
    sys.stdout.flush()
    sys.stderr.flush()
    saved = os.dup(1), os.dup(2)
    with open(log, 'a', buffering=1, encoding='utf-8') as file, redirect_stdout(file), redirect_stderr(file):
        os.dup2(file.fileno(), 1)
        os.dup2(file.fileno(), 2)
        try:
            yield
        finally:
            for number, fd in enumerate(saved, 1):
                os.dup2(fd, number)
                os.close(fd)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--baseline', required=True, help='Baseline build identifier or commit')
    parser.add_argument('--candidate', required=True, help='Candidate build identifier or commit to confirm')
    parser.add_argument(
        '--limit-cases',
        type=int,
        metavar='N',
        help='A pilot to check the command only: the first N cases of each held-out set, '
             'under confirmations/pilots/, kept out of the use count',
    )
    parser.add_argument('--concurrency', type=int, help="Runner's concurrency; defaults to the agent setting")
    parser.add_argument('--agent', type=Path, default=None, help='Path to agent settings TOML')
    parser.add_argument(
        '--adapter',
        default=None,
        help='Optional adapter module or module:attr specification (defaults to adapters.<agent>.confirm)',
    )
    parser.add_argument('--root', type=Path, default=CONFIRMATIONS, help='Confirmations storage directory')
    arguments = parser.parse_args(argv)
    try:
        limits = settings.load() if arguments.agent is None else settings.load(arguments.agent)
        adapter = _resolve_adapter(arguments.adapter, limits.name)
        with _quiet(home(arguments.candidate, arguments.limit_cases, root=arguments.root) / 'confirm.log'):
            word = confirm(
                arguments.baseline,
                arguments.candidate,
                limits=limits,
                limit=arguments.limit_cases,
                concurrency=arguments.concurrency,
                root=arguments.root,
                adapter=adapter,
            )
    except (OSError, LookupError, ValueError, RuntimeError) as error:
        # No verdict and nothing counted.
        print(error, file=sys.stderr)
        return 2
    print(word)
    return 0


if __name__ == '__main__':
    sys.modules.setdefault('loop.confirm', sys.modules[__name__])
    sys.exit(main())
