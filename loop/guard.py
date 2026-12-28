"""Candidate checks before any trial: generic guard policy, validate step, and one-case smoke test.

``python -m loop.guard <worktree> <base> <commit> [--agent <settings.toml>]`` runs the
declarative guard checks against an isolated clone of ``worktree`` at ``commit`` and
prints JSON. The full pre-trial pipeline runs in strict order:

    guard -> validate -> build -> one-case smoke test

The first failing stage stops immediately without running later stages or scheduling
any climb trial. All agent-specific paths, test-integrity rules, forbidden patterns,
disallowed benchmark names, and static validation gates come from ``AgentSettings``
and the agent's adapter.
"""
from __future__ import annotations

import argparse
from collections.abc import Callable, Iterator, Mapping, Sequence, Set as AbstractSet
import contextlib
from dataclasses import asdict, dataclass, field, is_dataclass
import fnmatch
import importlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import signal
import subprocess
import sys
import tempfile
import time
import tomllib
from typing import Any

from loop import contract, settings

GIT = 'git'
# No system or global configuration, so no filter, diff or merge driver of the operator's runs on files a
# candidate commits.
ISOLATED = {'GIT_ATTR_NOSYSTEM': '1', 'GIT_CONFIG_NOSYSTEM': '1', 'GIT_CONFIG_GLOBAL': os.devnull}
# No hooks, filesystem monitor or global attributes file, which could hide content from the diff: nothing a
# repository holds runs.
GIT_OPTIONS = ('-c', 'core.attributesFile=/dev/null', '-c', 'core.fsmonitor=', '-c', 'core.hooksPath=/dev/null')
HUNK = re.compile(r'^@@ -\d+(?:,\d+)? \+(\d+)')
DIFF = ('--no-renames', '--no-ext-diff', '--no-textconv', '--no-color')
# Git settings files that can rewrite diff behavior (.gitattributes) or pull remote hooks/objects
# (.lfsconfig, .gitmodules) when a winner is checked out or landed.
GIT_SETTINGS_FILES = frozenset({'.gitattributes', '.lfsconfig', '.gitmodules'})


@dataclass(frozen=True)
class ForbiddenPattern:
    """One regex rule checked against every added line of a candidate commit."""

    check: str
    pattern: re.Pattern[str]
    detail: str | Callable[[re.Match[str]], str]
    path_predicate: Callable[[str], bool] | None = None


FileIntegrityRule = Callable[[Path, str, str, str, str], Sequence[tuple[str, str]]]


@dataclass(frozen=True)
class GuardPolicy:
    """Declarative candidate guard policy supplied from agent settings and adapter rules."""

    editable_paths: tuple[str, ...] = ()
    protected_paths: tuple[str, ...] = ()
    protected_basenames: frozenset[str] = GIT_SETTINGS_FILES
    max_diff_files: int = 1
    max_diff_lines: int = 1
    disallowed_names: frozenset[str] = frozenset()
    disallowed_name_detail: str = 'names a benchmark case or its repository'
    forbidden_patterns: tuple[ForbiddenPattern, ...] = ()
    file_rules: tuple[FileIntegrityRule, ...] = field(default=())


def git(
    repository: Path,
    *arguments: str,
    input: str | None = None,
    environment: dict[str, str] | None = None,
) -> str:
    result = subprocess.run(
        [GIT, *GIT_OPTIONS, '-C', str(repository), *arguments],
        capture_output=True,
        input=input,
        encoding='utf-8',
        errors='surrogateescape',
        env=os.environ | ISOLATED | (environment or {}),
    )
    if result.returncode:
        raise RuntimeError(f'git {" ".join(arguments)} failed: {result.stderr.strip()}')
    return result.stdout


def name_pattern(names: AbstractSet[str]) -> re.Pattern[str]:
    """Whole names in any letter case, so a short name never matches inside a longer one.

    A full stop or ``.git`` may follow, but not a longer dotted name such as ``next.js``.
    """
    if not names:
        raise ValueError('No names to match; an empty pattern would match every line')
    alternatives = '|'.join(re.escape(name) for name in sorted(names, key=len, reverse=True))
    return re.compile(rf'(?<![\w.-])(?:{alternatives})(?![\w-]|\.(?!git\b)\w)', re.IGNORECASE)


def _names_any(pattern: re.Pattern[str], text: str) -> bool:
    """Whether the text holds a name, on its own or followed by file extensions."""
    for word in text.split():
        parts = word.split('.')
        if any(pattern.search('.'.join(parts[:end])) for end in range(1, len(parts) + 1)):
            return True
    return False


def added_lines(repository: Path, base: str, commit: str, path: str) -> Iterator[tuple[int, str]]:
    """The new file's line number and text of each line the commit adds to ``path``, binary or not."""
    number: int | None = None
    for line in git(repository, 'diff', '-U0', '--text', *DIFF, base, commit, '--', f':(literal){path}').splitlines():
        if hunk := HUNK.match(line):
            number = int(hunk[1])
        elif number is not None and line.startswith('+'):
            yield number, line[1:]
            number += 1


def run_bounded(
    command: Sequence[str],
    directory: Path,
    environment: Mapping[str, str],
    log: Path,
    timeout: float,
    stdin: Path | None = None,
) -> tuple[int | None, float]:
    """Run a command in a session of its own, output to log and input from stdin, and kill whatever it
    leaves behind. Return its exit code, None if it ran past the timeout, and its seconds."""
    started, timed_out = time.monotonic(), False
    # Files, not pipes: a descendant that leaves the process group can't hold them open.
    with log.open('wb') as output, (stdin.open('rb') if stdin else open(os.devnull, 'rb')) as source:
        process = subprocess.Popen(
            command,
            cwd=directory,
            env=dict(environment),
            stdin=source,
            stdout=output,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    try:
        process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        process.wait()
    return None if timed_out else process.returncode, time.monotonic() - started


def _as_agent_settings(loaded: contract.AgentSettings | settings.Settings) -> contract.AgentSettings:
    if isinstance(loaded, contract.AgentSettings):
        return loaded
    return loaded.agent


def policy_from_settings(
    loaded: contract.AgentSettings | settings.Settings,
    *,
    extra_protected_paths: Sequence[str] = (),
    extra_protected_basenames: AbstractSet[str] = frozenset(),
    disallowed_names: AbstractSet[str] = frozenset(),
    disallowed_name_detail: str = 'names a benchmark case or its repository',
    forbidden_patterns: Sequence[ForbiddenPattern] = (),
    file_rules: Sequence[FileIntegrityRule] = (),
) -> GuardPolicy:
    """Build a :class:`GuardPolicy` from typed agent settings and adapter-supplied rules."""
    agent = _as_agent_settings(loaded)
    harness = agent.harness
    return GuardPolicy(
        editable_paths=tuple(harness.editable_paths),
        protected_paths=tuple(harness.protected_paths) + tuple(extra_protected_paths),
        protected_basenames=GIT_SETTINGS_FILES | frozenset(extra_protected_basenames),
        max_diff_files=harness.max_diff_files,
        max_diff_lines=harness.max_diff_lines,
        disallowed_names=frozenset(disallowed_names),
        disallowed_name_detail=disallowed_name_detail,
        forbidden_patterns=tuple(forbidden_patterns),
        file_rules=tuple(file_rules),
    )


def _matches_path_rule(path: str, rule: str) -> bool:
    # Casefolded: on a disk that ignores case, .GITATTRIBUTES is .gitattributes.
    folded = path.casefold().lstrip('/')
    rule_folded = rule.casefold().lstrip('/')
    if not rule_folded:
        return False
    if any(ch in rule_folded for ch in ('*', '?', '[')):
        return fnmatch.fnmatchcase(folded, rule_folded)
    if rule_folded.endswith('/'):
        return folded.startswith(rule_folded)
    return folded == rule_folded or folded.startswith(rule_folded + '/')


def is_protected(path: str, policy: GuardPolicy) -> bool:
    """Whether ``path`` matches a protected path rule or protected basename."""
    folded = path.casefold()
    basenames = {name.casefold() for name in policy.protected_basenames}
    return (
        PurePosixPath(folded).name in basenames
        or any(_matches_path_rule(path, rule) for rule in policy.protected_paths)
    )


def is_editable(path: str, policy: GuardPolicy) -> bool:
    """Whether ``path`` falls inside the policy's declared ``editable_paths``."""
    if not policy.editable_paths:
        return False
    return any(_matches_path_rule(path, rule) for rule in policy.editable_paths)


def check_checkout(checkout: Path, base: str, commit: str, policy: GuardPolicy) -> dict[str, Any]:
    """Run all static guard checks against an isolated checkout at ``commit``."""
    refusals: list[dict[str, str]] = []

    def refuse(kind: str, detail: str) -> None:
        refusals.append(dict(check=kind, detail=detail))

    parents = git(checkout, 'rev-list', '--parents', '-n', '1', commit).split()[1:]
    if parents != [base]:
        refuse('shape', f'Expected one commit on top of {base}; its parents are {parents}')
    fields = git(checkout, 'diff', '--name-status', '-z', *DIFF, base, commit).split('\0')[:-1]
    changes = dict(zip(fields[1::2], fields[::2]))
    counts = {
        path: (added, deleted)
        for added, deleted, path in (
            record.split('\t', 2)
            for record in git(checkout, 'diff', '--numstat', '-z', *DIFF, base, commit).split('\0')
            if record
        )
    }
    lines = sum(int(count) for pair in counts.values() for count in pair if count != '-')
    if not changes:
        refuse('shape', 'The commit changes no file')
    if len(changes) > policy.max_diff_files:
        refuse('shape', f'{len(changes)} files changed; at most {policy.max_diff_files} may change')
    if lines > policy.max_diff_lines:
        refuse('shape', f'{lines} lines changed; at most {policy.max_diff_lines} may change')
    pattern = name_pattern(policy.disallowed_names) if policy.disallowed_names else None
    # The message becomes a pull request's title, so it follows the rules that hold in every file.
    message = git(checkout, 'log', '-1', '--format=%B', commit)
    for fp in policy.forbidden_patterns:
        if fp.path_predicate is None and (match := fp.pattern.search(message)):
            refuse(fp.check, f'the commit message {fp.detail(match) if callable(fp.detail) else fp.detail}')
    if pattern is not None and _names_any(pattern, message):
        refuse('benchmark', f'the commit message {policy.disallowed_name_detail}')
    if pattern is not None and any(_names_any(pattern, path) for path in changes):
        refuse('benchmark', f'a file name {policy.disallowed_name_detail}')
    for path, status in sorted(changes.items()):
        if '-' in counts.get(path, ()):
            refuse('shape', f'{path} is binary')
        if is_protected(path, policy):
            refuse('paths', f'{path} may not change')
        elif not is_editable(path, policy):
            refuse('paths', f'{path} is outside editable_paths {list(policy.editable_paths)}')
        for rule in policy.file_rules:
            for kind, detail in rule(checkout, base, commit, path, status):
                refuse(kind, detail)
        found: dict[tuple[str, str], list[int]] = {}
        for number, line in added_lines(checkout, base, commit, path):
            for fp in policy.forbidden_patterns:
                if fp.path_predicate is not None and not fp.path_predicate(path):
                    continue
                if match := fp.pattern.search(line):
                    msg = fp.detail(match) if callable(fp.detail) else fp.detail
                    found.setdefault((fp.check, msg), []).append(number)
            if pattern is not None and pattern.search(line):
                found.setdefault(('benchmark', policy.disallowed_name_detail), []).append(number)
        for (kind, finding), numbers in found.items():
            more = f' (and {len(numbers) - 1} more lines)' if len(numbers) > 1 else ''
            refuse(kind, f'{path}:{numbers[0]} {finding}{more}')
    return dict(files=len(changes), lines=lines, refusals=refusals)


def _default_agent_name() -> str:
    data = tomllib.loads(Path(settings.FILE).read_text(encoding='utf-8'))
    return str(data['name'])


def benchmark_names(
    *args: Any,
    loaded: contract.AgentSettings | settings.Settings | None = None,
    **kwargs: Any,
) -> set[str]:
    """Delegate legacy benchmark-name discovery to the active agent's adapter guard module."""
    agent_name = loaded.name if loaded is not None else _default_agent_name()
    module = importlib.import_module(f'adapters.{agent_name}.guard')
    if loaded is not None:
        kwargs['loaded'] = loaded
    names: set[str] = module.benchmark_names(*args, **kwargs)
    return names


def check(
    worktree: Path,
    base: str,
    commit: str,
    policy_or_settings: GuardPolicy | contract.AgentSettings | settings.Settings,
    names: AbstractSet[str] | None = None,
) -> dict[str, Any]:
    """Clone ``worktree`` at ``commit`` into an isolated folder and run candidate guard checks."""
    if names is not None and not isinstance(policy_or_settings, GuardPolicy):
        agent_name = _as_agent_settings(policy_or_settings).name
        module = importlib.import_module(f'adapters.{agent_name}.guard')
        delegated: dict[str, Any] = module.check(worktree, base, commit, policy_or_settings, names)
        return delegated
    policy = (
        policy_or_settings
        if isinstance(policy_or_settings, GuardPolicy)
        else policy_from_settings(policy_or_settings)
    )
    resolved = Path(worktree).resolve()
    base_sha, commit_sha = (
        git(resolved, 'rev-parse', '--verify', '--end-of-options', f'{revision}^{{commit}}').strip()
        for revision in (base, commit)
    )
    with tempfile.TemporaryDirectory(prefix='loop-guard-', ignore_cleanup_errors=True) as temporary:
        scratch = Path(temporary)
        checkout = scratch / 'candidate'
        git(scratch, 'clone', '--quiet', '--no-checkout', str(resolved), str(checkout))
        git(checkout, 'checkout', '--quiet', '--detach', commit_sha)
        result = check_checkout(checkout, base_sha, commit_sha, policy)
    return dict(accepted=not result['refusals'], worktree=str(resolved), base=base_sha, commit=commit_sha) | result


def _normalize_validation_result(raw: Any) -> tuple[bool, list[dict[str, Any]], dict[str, Any]]:
    if isinstance(raw, contract.ValidationResult):
        refusals = [{'stage': 'validate', 'check': r.check, 'detail': r.detail} for r in raw.refusals]
        return raw.accepted and not refusals, refusals, dict(raw.details)
    if isinstance(raw, Mapping):
        accepted = bool(raw.get('accepted', raw.get('ok', False)))
        raw_refusals = raw.get('refusals') or ()
        refusals = []
        for item in raw_refusals:
            if isinstance(item, contract.ValidationRefusal):
                refusals.append({'stage': 'validate', 'check': item.check, 'detail': item.detail})
            elif isinstance(item, Mapping):
                refusals.append({
                    'stage': 'validate',
                    'check': str(item.get('check') or 'validate'),
                    'detail': str(item.get('detail') or ''),
                })
        if not accepted and not refusals:
            refusals = [{
                'stage': 'validate',
                'check': str(raw.get('check') or 'validate'),
                'detail': str(raw.get('detail') or 'Candidate validation failed'),
            }]
        return accepted and not refusals, refusals, dict(raw.get('details') or raw.get('gate') or {})
    raise TypeError(f'validate_candidate must return ValidationResult or mapping, got {type(raw).__name__}')


def _zero_tokens() -> dict[str, int]:
    return {'input_tokens': 0, 'cache_tokens': 0, 'output_tokens': 0, 'total_tokens': 0}


def _extract_smoke_cost(record: Any, case_id: str, elapsed: float) -> tuple[bool, str, dict[str, Any]]:
    if isinstance(record, contract.TrialRecord):
        usage = record.usage
        tokens = asdict(usage.tokens)
        cost_usd = usage.cost_usd
        seconds = usage.seconds if usage.seconds is not None else round(elapsed, 3)
        scored = bool(record.scored)
        status = str(record.status)
    elif isinstance(record, Mapping):
        raw_usage = record.get('usage')
        if isinstance(raw_usage, contract.TrialUsage):
            cost_usd = raw_usage.cost_usd
            seconds = raw_usage.seconds if raw_usage.seconds is not None else round(elapsed, 3)
            tokens = asdict(raw_usage.tokens)
        elif isinstance(raw_usage, Mapping):
            cost_usd = raw_usage.get('cost_usd')
            raw_seconds = raw_usage.get('seconds')
            seconds = raw_seconds if raw_seconds is not None else round(elapsed, 3)
            raw_tokens = raw_usage.get('tokens')
            if isinstance(raw_tokens, contract.TokenUsage):
                tokens = asdict(raw_tokens)
            elif isinstance(raw_tokens, Mapping):
                tokens = {
                    'input_tokens': int(raw_tokens.get('input_tokens', 0)),
                    'cache_tokens': int(raw_tokens.get('cache_tokens', 0)),
                    'output_tokens': int(raw_tokens.get('output_tokens', 0)),
                    'total_tokens': int(raw_tokens.get('total_tokens', 0)),
                }
            else:
                tokens = _zero_tokens()
        else:
            cost_usd = record.get('cost_usd')
            seconds = record.get('seconds', round(elapsed, 3))
            tokens = _zero_tokens()
        scored = bool(record.get('scored', False))
        status = str(record.get('status', 'failed' if not scored else 'complete'))
    else:
        raise TypeError(f'Smoke trial must be a TrialRecord or mapping, got {type(record).__name__}')

    smoke_cost = {
        'case_id': case_id,
        'cost_usd': cost_usd,
        'seconds': seconds,
        'tokens': tokens,
        'scored': scored,
        'status': status,
    }
    return scored, status, smoke_cost


def _validation_record(
    *,
    stage: str,
    ok: bool,
    check_name: str | None,
    detail: str | None,
    smoke_cost: dict[str, Any] | None,
    refusals: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    return {
        'stage': stage,
        'ok': ok,
        'accepted': ok,
        'check': check_name,
        'detail': detail,
        'smoke_cost': smoke_cost,
        'refusals': [dict(item) for item in refusals],
    }


def _make_failure(
    *,
    stage: str,
    check_name: str,
    detail: str,
    smoke_cost: dict[str, Any] | None = None,
    refusals: Sequence[Mapping[str, Any]] | None = None,
    files: int = 0,
    lines: int = 0,
    build: Any = None,
    gate: dict[str, Any] | None = None,
) -> dict[str, Any]:
    refusal_list = list(refusals) if refusals else [{'stage': stage, 'check': check_name, 'detail': detail}]
    validation = _validation_record(
        stage=stage,
        ok=False,
        check_name=check_name,
        detail=detail,
        smoke_cost=smoke_cost,
        refusals=refusal_list,
    )
    return {
        'ok': False,
        'accepted': False,
        'stage': stage,
        'check': check_name,
        'detail': detail,
        'smoke_cost': smoke_cost,
        'refusals': refusal_list,
        'files': files,
        'lines': lines,
        'build': build,
        'gate': gate,
        'validation': validation,
    }


def run_pretrial(
    loaded: contract.AgentSettings | settings.Settings,
    worktree: Path,
    base_commit: str,
    candidate_commit: str,
    *,
    policy: GuardPolicy | None = None,
    adapter: contract.AgentAdapter | None = None,
    validate: Callable[..., Any] | None = None,
    build: Callable[..., Any] | None = None,
    round_runner: Callable[..., Sequence[Any]] | None = None,
    out_dir: Path | None = None,
    smoke_case: str | None = None,
) -> dict[str, Any]:
    """Run the mandatory pre-trial check pipeline in strict order:

    1. Candidate guard (shape, paths, disallowed names, forbidden patterns, test-integrity rules)
    2. Adapter validate step (static gate)
    3. Candidate build
    4. One-case smoke test on a climb case through ``round_runner``

    Stops at the first failing stage and returns a structured result including ``validation``
    ready for the ledger's ``validation`` field.
    """
    agent = _as_agent_settings(loaded)
    effective_policy = policy if policy is not None else policy_from_settings(agent)
    validate_fn = validate if validate is not None else (adapter.validate_candidate if adapter is not None else None)
    build_fn = build if build is not None else (adapter.build_candidate if adapter is not None else None)
    runner_fn = round_runner if round_runner is not None else (adapter.run_round if adapter is not None else None)

    if validate_fn is None:
        raise ValueError('validate step is required (pass validate= or adapter=)')
    if build_fn is None:
        raise ValueError('build step is required (pass build= or adapter=)')
    if runner_fn is None:
        raise ValueError('round_runner step is required for smoke testing (pass round_runner= or adapter=)')

    resolved = Path(worktree).resolve()
    chosen_smoke = smoke_case if smoke_case is not None else (
        agent.harness.smoke_case or agent.splits.climb_cases[0]
    )

    # 1. Guard
    guard_result = check(resolved, base_commit, candidate_commit, effective_policy)
    if not guard_result['accepted']:
        guard_refusals = [{'stage': 'guard', **r} for r in guard_result['refusals']]
        first = guard_refusals[0]
        return _make_failure(
            stage='guard',
            check_name=first['check'],
            detail=first['detail'],
            refusals=guard_refusals,
            files=guard_result['files'],
            lines=guard_result['lines'],
        )

    # 2. Validate
    try:
        raw_validation = validate_fn(
            agent,
            resolved,
            guard_result['base'],
            guard_result['commit'],
            smoke_case=chosen_smoke,
        )
    except Exception as error:
        return _make_failure(
            stage='validate',
            check_name='validate',
            detail=f'Validation failed with {type(error).__name__}: {error}',
            files=guard_result['files'],
            lines=guard_result['lines'],
        )
    val_ok, val_refusals, val_details = _normalize_validation_result(raw_validation)
    if not val_ok:
        first = val_refusals[0]
        return _make_failure(
            stage='validate',
            check_name=first['check'],
            detail=first['detail'],
            refusals=val_refusals,
            files=guard_result['files'],
            lines=guard_result['lines'],
            gate=val_details or None,
        )

    # 3. Build
    with contextlib.ExitStack() as stack:
        if out_dir is None:
            work_out = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix='loop-pretrial-')))
        else:
            work_out = Path(out_dir)
            work_out.mkdir(parents=True, exist_ok=True)
        build_out = work_out / 'build'
        build_out.mkdir(parents=True, exist_ok=True)
        try:
            build_result = build_fn(agent, resolved, guard_result['commit'], build_out)
        except Exception as error:
            return _make_failure(
                stage='build',
                check_name='build',
                detail=f'The candidate build failed: {error}',
                files=guard_result['files'],
                lines=guard_result['lines'],
                gate=val_details or None,
            )

        # 4. One-case smoke test
        if chosen_smoke not in agent.splits.climb_cases:
            return _make_failure(
                stage='smoke',
                check_name='smoke',
                detail=f'Smoke case {chosen_smoke!r} is not in climb_cases',
                files=guard_result['files'],
                lines=guard_result['lines'],
                build=build_result,
                gate=val_details or None,
            )
        smoke_out = work_out / 'smoke'
        smoke_out.mkdir(parents=True, exist_ok=True)
        started = time.monotonic()
        try:
            records = list(runner_fn(agent, build_result, [chosen_smoke], 'smoke', 1, smoke_out))
        except (TimeoutError, subprocess.TimeoutExpired) as error:
            elapsed = round(time.monotonic() - started, 3)
            smoke_cost = {
                'case_id': chosen_smoke,
                'cost_usd': None,
                'seconds': elapsed,
                'tokens': _zero_tokens(),
                'scored': False,
                'status': 'cancelled',
            }
            return _make_failure(
                stage='smoke',
                check_name='smoke',
                detail=f'Smoke test timed out on {chosen_smoke}: {error}',
                smoke_cost=smoke_cost,
                files=guard_result['files'],
                lines=guard_result['lines'],
                build=build_result,
                gate=val_details or None,
            )
        except Exception as error:
            elapsed = round(time.monotonic() - started, 3)
            smoke_cost = {
                'case_id': chosen_smoke,
                'cost_usd': None,
                'seconds': elapsed,
                'tokens': _zero_tokens(),
                'scored': False,
                'status': 'errored',
            }
            return _make_failure(
                stage='smoke',
                check_name='smoke',
                detail=f'Smoke test failed on {chosen_smoke}: {error}',
                smoke_cost=smoke_cost,
                files=guard_result['files'],
                lines=guard_result['lines'],
                build=build_result,
                gate=val_details or None,
            )

        elapsed = time.monotonic() - started
        matching = [
            rec for rec in records
            if (rec.case_id if isinstance(rec, contract.TrialRecord) else rec.get('case_id')) == chosen_smoke
        ]
        if not matching:
            smoke_cost = {
                'case_id': chosen_smoke,
                'cost_usd': None,
                'seconds': round(elapsed, 3),
                'tokens': _zero_tokens(),
                'scored': False,
                'status': 'incomplete',
            }
            return _make_failure(
                stage='smoke',
                check_name='smoke',
                detail=f'Smoke test returned no trial record for {chosen_smoke}',
                smoke_cost=smoke_cost,
                files=guard_result['files'],
                lines=guard_result['lines'],
                build=build_result,
                gate=val_details or None,
            )

        scored, status, smoke_cost = _extract_smoke_cost(matching[0], chosen_smoke, elapsed)

        wall_limit = agent.budgets.trial_max_wall_seconds
        if wall_limit is not None and elapsed > wall_limit:
            return _make_failure(
                stage='smoke',
                check_name='smoke',
                detail=f'Smoke test timed out on {chosen_smoke} after {elapsed:.2f}s (limit {wall_limit:g}s)',
                smoke_cost=smoke_cost,
                files=guard_result['files'],
                lines=guard_result['lines'],
                build=build_result,
                gate=val_details or None,
            )

        if not scored or status in ('failed', 'errored', 'incomplete', 'cancelled'):
            return _make_failure(
                stage='smoke',
                check_name='smoke',
                detail=f'Smoke test produced an unscored trial on {chosen_smoke} (status={status})',
                smoke_cost=smoke_cost,
                files=guard_result['files'],
                lines=guard_result['lines'],
                build=build_result,
                gate=val_details or None,
            )

    validation = _validation_record(
        stage='smoke',
        ok=True,
        check_name=None,
        detail=None,
        smoke_cost=smoke_cost,
        refusals=[],
    )
    return {
        'ok': True,
        'accepted': True,
        'stage': 'smoke',
        'check': None,
        'detail': None,
        'smoke_cost': smoke_cost,
        'refusals': [],
        'files': guard_result['files'],
        'lines': guard_result['lines'],
        'build': asdict(build_result) if is_dataclass(build_result) and not isinstance(build_result, type) else build_result,
        'build_result': build_result,
        'gate': val_details or None,
        'validation': validation,
    }


def propose_and_check(
    loaded: contract.AgentSettings | settings.Settings,
    worktree: Path,
    base_commit: str,
    proposer: Callable[[int, list[dict[str, Any]]], str | Mapping[str, Any]],
    *,
    policy: GuardPolicy | None = None,
    adapter: contract.AgentAdapter | None = None,
    validate: Callable[..., Any] | None = None,
    build: Callable[..., Any] | None = None,
    round_runner: Callable[..., Sequence[Any]] | None = None,
    out_dir: Path | None = None,
    smoke_case: str | None = None,
) -> dict[str, Any]:
    """Propose and run pre-trial checks with retries up to ``max_proposal_attempts``.

    Refused attempts pass their structured ``(stage, check, detail)`` back to ``proposer``.
    If all ``max_proposal_attempts`` fail, returns ``ok=False``, ``incumbent_stands=True``,
    and ``verdict='invalid'`` with the final refusal stage recorded in ``validation``.
    """
    agent = _as_agent_settings(loaded)
    attempt_refusals: list[dict[str, Any]] = []
    smoke_costs: list[dict[str, Any]] = []
    last_result: dict[str, Any] | None = None

    with contextlib.ExitStack() as stack:
        root_out = (
            Path(stack.enter_context(tempfile.TemporaryDirectory(prefix='loop-attempts-')))
            if out_dir is None
            else Path(out_dir)
        )
        for attempt in range(1, agent.max_proposal_attempts + 1):
            proposed = proposer(attempt, list(attempt_refusals))
            commit_sha = proposed['commit'] if isinstance(proposed, Mapping) else str(proposed)
            attempt_result = run_pretrial(
                agent,
                worktree,
                base_commit,
                commit_sha,
                policy=policy,
                adapter=adapter,
                validate=validate,
                build=build,
                round_runner=round_runner,
                out_dir=root_out / f'attempt-{attempt}',
                smoke_case=smoke_case,
            )
            last_result = attempt_result
            if attempt_result['smoke_cost'] is not None:
                smoke_costs.append(attempt_result['smoke_cost'])
            if attempt_result['ok']:
                validation = dict(attempt_result['validation'])
                validation['attempts'] = attempt
                if attempt_refusals:
                    validation['attempt_refusals'] = attempt_refusals
                if smoke_costs:
                    validation['smoke_costs'] = smoke_costs
                return attempt_result | {
                    'commit': commit_sha,
                    'attempts': attempt,
                    'attempt_refusals': attempt_refusals,
                    'smoke_costs': smoke_costs,
                    'incumbent_stands': False,
                    'validation': validation,
                }
            attempt_refusals.append({
                'attempt': attempt,
                'stage': attempt_result['stage'],
                'check': attempt_result['check'],
                'detail': attempt_result['detail'],
            })

    assert last_result is not None
    validation = dict(last_result['validation'])
    validation['attempts'] = agent.max_proposal_attempts
    validation['attempt_refusals'] = attempt_refusals
    if smoke_costs:
        validation['smoke_costs'] = smoke_costs
    return last_result | {
        'attempts': agent.max_proposal_attempts,
        'attempt_refusals': attempt_refusals,
        'smoke_costs': smoke_costs,
        'incumbent_stands': True,
        'verdict': 'invalid',
        'validation': validation,
    }


_LEGACY_ADAPTER_ATTRS = frozenset({
    'PROTECTED',
    'SETTINGS_FILES',
    'KEYWORDS',
    'GATE',
    'GATE_ENVIRONMENT',
    'SKIP_IMPORTS',
    'ESCAPE',
    'NO_COVER',
})


def __getattr__(name: str) -> Any:
    if name in _LEGACY_ADAPTER_ATTRS:
        module = importlib.import_module(f'adapters.{_default_agent_name()}.guard')
        return getattr(module, name)
    raise AttributeError(f'module {__name__!r} has no attribute {name!r}')


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('worktree', type=Path, help='A worktree whose repository holds the candidate commit')
    parser.add_argument('base', help='The base commit the candidate builds on')
    parser.add_argument('commit', help='The candidate commit')
    parser.add_argument('--agent', type=Path, default=None, help='Path to agent settings TOML')
    arguments = parser.parse_args(argv)
    try:
        loaded = settings.load() if arguments.agent is None else settings.load(arguments.agent)
        result = check(arguments.worktree, arguments.base, arguments.commit, policy_from_settings(loaded))
    except (OSError, RuntimeError, ValueError) as error:
        print(json.dumps(dict(accepted=False, error=str(error)), indent=2))
        return 2
    print(json.dumps(result, indent=2))
    return 0 if result['accepted'] else 1


if __name__ == '__main__':
    sys.exit(main())
