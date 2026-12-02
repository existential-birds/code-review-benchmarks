"""Run one Daydream review inside the task sandbox and write its findings.

Each task's case directory names the repository, where its findings go, in which
benchmark's format, and the reviewer slot (#81): Daydream's backend, provider, model
and effort. The review itself is the same for every benchmark. The Codex backend uses
the mounted Codex login; the Pi backend gets its provider's key from the environment
Harbor hands the agent phase, and passes it to Pi alone.
"""
from __future__ import annotations

import argparse
import asyncio
import base64
from contextlib import contextmanager
from dataclasses import asdict
import hashlib
import importlib.metadata
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import signal
import subprocess
import tempfile
import time
import uuid

CASE_DIR = Path('/opt/daydream-case')
CODEX_LOGIN_DIR = Path('/run/reviewer-codex')
DEFAULT = 'default'
# Pi makes no update checks, downloads or install telemetry from a task container.
PI_QUIET = {'PI_OFFLINE': '1', 'PI_TELEMETRY': '0', 'PI_SKIP_VERSION_CHECK': '1'}
# The reviewer slot's system1 (loop/slots.py) as Daydream's flags: base is what DAYDREAM_SYSTEM1_ENABLED alone turns
# on; all adds every on/off opt-in of a committed review (Daydream 0.39.0's changelog). Jev, Daydream's default
# System 1 model, reads the Pi reviewer's OpenRouter key.
SYSTEM1 = {'off': {}, 'base': {'DAYDREAM_SYSTEM1_ENABLED': '1'},
           'all': {'DAYDREAM_SYSTEM1_ENABLED': '1', 'DAYDREAM_SYSTEM1_SKIP_NON_BEHAVIORAL': '1',
                   'DAYDREAM_SYSTEM1_FAST_REJECT_CLAIMS': '1', 'DAYDREAM_SYSTEM1_GATE_CROSS_ASSIGNMENT': '1'}}


def _write_json(path: Path, value) -> None:
    from daydream.redaction import redact_structured_text
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix('.tmp')
    temporary.write_text(redact_structured_text(json.dumps(value, indent=2, default=str)) + '\n')
    temporary.replace(path)


def verify_build(path: Path) -> dict:
    """Check the baked wheel, dependency lock, Codex CLI and Pi CLI against the build."""
    build = json.loads(path.read_text())
    wheel = Path('/opt') / build['wheel_name']
    if hashlib.sha256(wheel.read_bytes()).hexdigest() != build['wheel_sha256']:
        raise ValueError('Daydream wheel hash differs')
    if hashlib.sha256(Path('/opt/reviewer-runtime.lock').read_bytes()).hexdigest() != build['reviewer_runtime_lock_sha256']:
        raise ValueError('Daydream dependency lock differs')
    if importlib.metadata.version('daydream') != build['version']:
        raise ValueError('Installed Daydream version differs')
    actual = subprocess.check_output(['codex', '--version'], text=True).strip()
    if actual != 'codex-cli ' + build['codex_cli']:
        raise ValueError('Codex CLI version differs')
    if subprocess.check_output(['pi', '--version'], text=True).strip() != build['pi_cli']:
        raise ValueError('Pi CLI version differs')
    return build


def _comparison(repository: Path, base: str) -> tuple[dict, str]:
    from daydream import git_ops
    from daydream.deep.artifacts import diff_key
    head = git_ops.head_sha(repository)
    patch = git_ops.diff(repository, base)
    return dict(base_sha=base, head_sha=head,
        merge_base_sha=git_ops.resolve_diff_merge_base(repository, base, head),
        diff_key=diff_key(patch), patch_sha256=hashlib.sha256(patch.encode()).hexdigest()), patch


def freeze_comparison(case_dir: Path) -> dict:
    """Record the comparison a task image holds, for benchmarks that fetch it at build time.

    Daydream reviews the working tree's bytes as they are, so the checkout is first made to
    hold its commit's bytes. Attributes in ``.git/info`` outrank the repository's own, so no
    end-of-line, ident, filter or encoding conversion applies, and checking every file out
    again from an empty index rewrites the ones that were converted.
    """
    from daydream import git_ops
    case = json.loads((case_dir / 'case.json').read_text())
    repository = Path(case['repository'])
    (repository / '.git/info').mkdir(exist_ok=True)
    (repository / '.git/info/attributes').write_text('* -text -ident -filter -working-tree-encoding\n')
    for command in (['read-tree', '--empty'], ['reset', '--quiet', '--hard']):
        subprocess.run(['git', '-C', str(repository), *command], check=True)
    if git_ops.status_porcelain(repository).strip():
        raise ValueError('Task checkout is not clean')
    comparison, patch = _comparison(repository, case['base'])
    (case_dir / 'comparison.json').write_text(json.dumps(comparison, indent=2) + '\n')
    (case_dir / 'diff.patch').write_text(patch)
    return comparison


def _relative_file(item: dict) -> str:
    file = item.get('file')
    if (not isinstance(file, str) or not file.strip() or '\\' in file
            or PurePosixPath(file).is_absolute() or '..' in PurePosixPath(file).parts):
        raise ValueError('Finalized finding has no repository-relative file context')
    return file


def _description(item: dict) -> str:
    return '\n\n'.join(value.strip() for key in ('description', 'rationale', 'evidence')
                       if isinstance(value := item.get(key), str) and value.strip())


def _line(item: dict) -> int | None:
    line = item.get('line')
    # File-level findings have a null or nonpositive line.
    if line is not None and type(line) is not int:
        raise ValueError('Finalized finding line is malformed')
    return line if line is not None and line > 0 else None


def _aacr_findings(items: list[dict], case: dict) -> tuple[dict, int, int]:
    """AACR accepts file-level findings, so every finding is kept."""
    findings = []
    for item in items:
        file, description, line = _relative_file(item), _description(item), _line(item)
        summary = item.get('summary', item.get('title', ''))
        if not isinstance(summary, str) or not (summary.strip() or description):
            raise ValueError('Finalized finding has no text')
        findings.append(dict(file=file, start_line=line, end_line=line,
                             summary=summary, description=description))
    return {'review_output': findings}, len(findings), 0


def _reviewbench_findings(items: list[dict], case: dict) -> tuple[dict, int, int]:
    """ReviewBench requires a HEAD line, so file-level findings are counted, not sent."""
    findings, omitted = [], 0
    for item in items:
        file, line = _relative_file(item), _line(item)
        if line is None:
            omitted += 1
            continue
        summary = item.get('summary', item.get('title', ''))
        message = '\n\n'.join(text for text in (summary.strip() if isinstance(summary, str) else '',
                                                _description(item)) if text)
        if not message:
            raise ValueError('Finalized finding has no text')
        findings.append(dict(producer='daydream', file=file, start_line=line, end_line=line, message=message))
    return {'pr': case['pr'], 'agent': 'daydream', 'findings': findings}, len(findings), omitted


FORMATS = {'aacr': _aacr_findings, 'reviewbench': _reviewbench_findings}


def _configuration(config, backend) -> dict:
    from daydream.config import PHASE_DEFAULT_MODELS
    from daydream.run_config import resolved_phase_settings
    # Codex's table names every phase; Pi has none, so its phases resolve to the slot's model.
    return {
        **{name: getattr(config, name) for name in ('backend', 'output_mode', 'flow_name',
            'non_interactive', 'dataset_capture', 'dataset_capture_disabled',
            'dataset_store_path', 'trajectory_hub_repo', 'run_eval',
            'discover_github_provenance', 'base', 'approved_head_sha', 'model', 'reasoning_effort')},
        'file_config': asdict(config.file_config),
        'review_profile': {'source_kind': config.review_profile.source_kind,
                           'digest': config.review_profile.digest,
                           'profile': asdict(config.review_profile.profile)},
        'phase_defaults': resolved_phase_settings(config, sorted(PHASE_DEFAULT_MODELS['codex'])),
        'pi_provider': backend.pi_provider,
        'fanout_concurrency': backend.fanout_concurrency,
        'retry_policy': asdict(backend.retry_policy),
    }


def _publish_evidence(staged: Path, logs: Path) -> None:
    """Copy Daydream's run artifacts, keeping their layout so cross-references resolve, and hand
    Harbor its ATIF trajectory.

    Daydream records local OpenTelemetry evidence (``evidence.otlp.jsonl`` and ``forks/``);
    ``daydream.benchmarks.harbor`` exports it as ``trajectory.json`` with embedded subagent
    trajectories plus flat ``trajectory.subagent-*.json`` files."""
    evidence = logs / 'daydream'
    evidence.mkdir(parents=True, exist_ok=False)
    run, session_id = _run_evidence(staged)
    bundle = evidence if session_id is None else evidence / 'runs' / session_id
    for source in sorted(staged.rglob('*')):
        if source.is_symlink():
            raise ValueError('Unexpected symlink in run artifacts')
        if source.is_file():
            target = bundle / source.relative_to(staged)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)
    if run is not None:
        from daydream.benchmarks.harbor import export_run_directory, write_export
        exported = export_run_directory(run)
        write_export(exported, evidence)
        write_export(exported, logs)


def _run_evidence(staged: Path) -> tuple[Path | None, str | None]:
    """The directory holding the run's evidence, if it left any, and its session id when the dump
    holds a bundle."""
    document = staged / 'evidence.otlp.jsonl'
    if document.is_file():
        from daydream.trajectory import read_document_view
        session_id = read_document_view(document.read_bytes())['session_id']
        if str(uuid.UUID(session_id)) != session_id:
            raise ValueError('Invalid run session ID')
        return staged, session_id
    # Otherwise the evidence is in its run's own folder, which the copy keeps.
    runs = list(staged.glob('runs/*'))
    if len(runs) == 1 and (runs[0] / 'evidence.otlp.jsonl').is_file():
        return runs[0], None
    return None, None


def _changed_outside_review(status: str) -> bool:
    """Whether ``git status --porcelain`` names a path outside Daydream's own review output."""
    from daydream.config import REVIEW_OUTPUT_FILE
    return any(path != REVIEW_OUTPUT_FILE and path != '.daydream' and not path.startswith('.daydream/')
               for line in status.splitlines() for path in line[3:].split(' -> '))


@contextmanager
def _isolated_environment():
    previous = dict(os.environ)
    controls = {key: value for key, value in previous.items()
        if key in {'PATH', 'HOME', 'TMPDIR', 'LANG', 'LC_ALL', 'SSL_CERT_FILE', 'SSL_CERT_DIR'}}
    os.environ.clear()
    os.environ.update(controls)
    try:
        yield controls
    finally:
        os.environ.clear()
        os.environ.update(previous)


def _check_codex_login(auth: Path) -> None:
    """Admit a refreshable ChatGPT subscription login, never an API key."""
    try:
        value = json.loads(auth.read_text()) if auth.is_file() and not auth.is_symlink() else None
        tokens = value['tokens']
        if value['auth_mode'] != 'chatgpt' or value.get('OPENAI_API_KEY') or not all(
                isinstance(tokens.get(key), str) and tokens[key]
                for key in ('access_token', 'refresh_token', 'account_id', 'id_token')):
            raise ValueError
        payload = tokens['access_token'].split('.')[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + '=' * (-len(payload) % 4)))
        if type(claims.get('exp')) not in (int, float):
            raise ValueError
    except (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError):
        raise ValueError('The reviewer needs a Codex ChatGPT subscription login, not an API key') from None


def _setting(value: str) -> str | None:
    return None if value == DEFAULT else value


@contextmanager
def _reviewer_controls(reviewer: dict, credential: str | None, login: Path, private: Path, source: dict):
    """What the slot's backend adds to the reviewer's isolated environment: a Codex home linked to the
    mounted login, or for Pi an empty agent folder, the provider and its key."""
    if reviewer['backend'] == 'codex':
        with _codex_home(login, private) as home:
            yield {'CODEX_HOME': str(home)}
        return
    if reviewer['backend'] != 'pi':
        raise ValueError(f"Unsupported reviewer slot {reviewer['backend']}/{reviewer['provider']}")
    if not credential:
        raise ValueError('The task names no key variable for the Pi reviewer; regenerate it')
    key = source.get(credential)
    if not key:
        raise ValueError(f'The Pi reviewer needs {credential} from the agent environment')
    agent_dir = private / 'pi'
    # No operator settings, models or logins: the slot and the key are everything Pi gets.
    agent_dir.mkdir(mode=0o700)
    yield {'PI_CODING_AGENT_DIR': str(agent_dir), 'PI_PROVIDER': reviewer['provider'], credential: key, **PI_QUIET}


@contextmanager
def _codex_home(login: Path, private: Path):
    """A disposable Codex home whose only state is a link to the mounted login."""
    auth = login / 'auth.json'
    _check_codex_login(auth)
    home = private / 'codex'
    home.mkdir(mode=0o700)
    # Codex rewrites the linked file in place, so a refresh reaches the host login.
    (home / 'auth.json').symlink_to(auth)
    (home / 'config.toml').write_text('model_provider = "openai"\ncli_auth_credentials_store = "file"\n')
    yield home


async def review_once(*, case_dir: Path, artifacts: Path, agent_logs: Path,
                      invocation_id: str, credential_home: Path, capture_data: bool = False) -> int:
    """Run Daydream's committed review once; write findings only if it finishes cleanly."""
    from daydream import git_ops, runner
    from daydream.backends import BackendExecutionInput
    from daydream.config_file import DaydreamFileConfig
    from daydream.git_ops import StaticGitHubAuth
    from daydream.github_app import GitHubExecutionInput
    from daydream.review_profile import ResolvedProfile, build_default_profile
    from daydream.review_result import validate_terminal_result
    from daydream.run_config import FrozenAuthorDescription, RunConfig
    from daydream.runner import RunnerExecutionInput

    started = time.monotonic()
    proof = artifacts / 'daydream'
    execution_path = proof / 'execution.json'
    prior_execution = execution_path.exists()
    record = dict(schema_version=2, invocation_id=invocation_id, status='failed', reviewer=None,
        runner_exit_code=None, terminal_result=None, analyzed_comparison={}, post_comparison={},
        usage={}, retained_findings=[], omitted_findings=0, resolved_configuration={}, build={},
        findings_sha256=None, diagnostics=[], elapsed_seconds=0,
        cost_interpretation='API-equivalent estimate when available; subscription charges unknown')
    try:
        if str(uuid.UUID(invocation_id)) != invocation_id:
            raise ValueError('Invalid invocation identity')
        case = json.loads((case_dir / 'case.json').read_text())
        repository, output, translate = Path(case['repository']), Path(case['findings']), FORMATS[case['format']]
        reviewer = case['reviewer']
        record['reviewer'] = {**{key: reviewer[key] for key in ('harness', 'backend', 'provider', 'model', 'effort')},
                              'system1': reviewer.get('system1', 'off')}
        backend_name = reviewer['backend']
        if prior_execution or output.exists() or (agent_logs / 'daydream').exists():
            raise ValueError('Prior reviewer artifacts exist; use a fresh trial')
        if json.loads((proof / 'request.json').read_text()) != {'invocation_id': invocation_id}:
            raise ValueError('Invocation request identity differs')
        expected = json.loads((case_dir / 'comparison.json').read_text())
        record['build'] = json.loads((case_dir / 'build.json').read_text())
        actual, patch = _comparison(repository, expected['base_sha'])
        record['analyzed_comparison'] = actual
        if actual != expected or patch.encode() != (case_dir / 'diff.patch').read_bytes():
            raise ValueError('Pinned comparison differs from repository')
        if git_ops.status_porcelain(repository).strip():
            raise ValueError('Reviewer repository is not clean')
        description = case.get('description')
        finalized = []
        with tempfile.TemporaryDirectory(prefix='daydream-review-') as temporary:
            private = Path(temporary)
            staged = private / 'run-artifacts'
            staged.mkdir()
            source = dict(os.environ)
            with (_isolated_environment() as controls,
                  _reviewer_controls(reviewer, case.get('reviewer_credential'), credential_home,
                                     private, source) as added):
                controls.update(added)
                if flags := SYSTEM1[reviewer.get('system1', 'off')]:
                    # Outside a hosted review Daydream's System 1 reads the process environment, not the
                    # backend's: the flags and the OpenRouter key Jev is called with go there, and only then.
                    os.environ.update(flags | {'OPENROUTER_API_KEY': controls['OPENROUTER_API_KEY']})
                backend = BackendExecutionInput.from_environment(controls, backend=backend_name)
                config = RunConfig(target=str(repository), backend=backend_name, output_mode='review',
                    model=_setting(reviewer['model']), reasoning_effort=_setting(reviewer['effort']),
                    non_interactive=True, dataset_capture=capture_data, dataset_capture_disabled=not capture_data,
                    dataset_store_path=agent_logs / 'dataset' if capture_data else None,
                    run_eval=False,
                    discover_github_provenance=False, base=expected['base_sha'],
                    approved_head_sha=expected['head_sha'], file_config=DaydreamFileConfig(),
                    review_profile=ResolvedProfile(profile=build_default_profile(), source_kind='default'),
                    dump_artifacts=str(staged),
                    frozen_author_description=FrozenAuthorDescription(expected['head_sha'], description)
                        if description else None)
                execution = RunnerExecutionInput(backend, GitHubExecutionInput(auth=StaticGitHubAuth(controls)),
                    backends={backend_name: backend})
                try:
                    record['runner_exit_code'] = await runner.run(config,
                        review_result_handler=finalized.append, execution=execution)
                except BaseException as error:
                    record['status'] = 'cancelled' if isinstance(error, asyncio.CancelledError) else 'failed'
                    record['diagnostics'].append('Daydream raised ' + type(error).__name__)
                finally:
                    record['resolved_configuration'] = _configuration(config, backend)
                    if finalized:
                        result = finalized[-1]
                        record.update(terminal_result=result.terminal_result, usage=result.usage,
                                      retained_findings=result.items)
                    record['post_comparison'], _ = _comparison(repository, expected['base_sha'])
                    _publish_evidence(staged, agent_logs)
                if len(finalized) != 1:
                    raise ValueError('Expected exactly one finalized review')
                terminal = record['terminal_result']
                validate_terminal_result(terminal, expected_head_sha=expected['head_sha'])
                revision = terminal['analyzed_revision']
                if any(revision.get(key) != expected[key] for key in ('head_sha', 'merge_base_sha', 'diff_key')):
                    raise ValueError('Analyzed revision differs from the pinned comparison')
                if record['post_comparison'] != expected:
                    raise ValueError('Reviewer changed the pinned comparison')
                if _changed_outside_review(git_ops.status_porcelain(repository)):
                    raise ValueError('Reviewer changed files outside its review artifacts')
                if terminal['analysis_state'] != 'complete' or terminal['pipeline_state'] != 'completed':
                    record['status'] = 'incomplete'
                    raise ValueError('Review did not complete analysis')
                if record['runner_exit_code'] != 0 or record['diagnostics']:
                    raise ValueError('Daydream did not exit successfully')
                if not (agent_logs / 'trajectory.json').is_file():
                    raise ValueError('Trajectory unavailable')
                findings, count, record['omitted_findings'] = translate(record['retained_findings'], case)
                _write_json(output, findings)
                record['findings_sha256'] = hashlib.sha256(output.read_bytes()).hexdigest()
                record['status'] = 'complete' if count else 'completed_empty'
        return 0
    except BaseException as error:
        record['diagnostics'].append(type(error).__name__ + ': ' + str(error))
        return 130 if record['status'] == 'cancelled' else 1
    finally:
        record['elapsed_seconds'] = time.monotonic() - started
        if not prior_execution:
            _write_json(execution_path, record)


async def _main(invocation: str, capture_data: bool = False) -> int:
    import anyio
    from daydream.trajectory import flush_active_signal_recorders

    loop = asyncio.get_running_loop()
    requested = False
    result = 130
    try:
        with anyio.CancelScope() as shutdown:
            def interrupt():
                nonlocal requested
                if not requested:
                    requested = True
                    shutdown.cancel()
                    flush_active_signal_recorders()
            loop.add_signal_handler(signal.SIGTERM, interrupt)
            try:
                result = await review_once(case_dir=CASE_DIR, artifacts=Path('/logs/artifacts'),
                    agent_logs=Path('/logs/agent'), invocation_id=invocation,
                    credential_home=CODEX_LOGIN_DIR, capture_data=capture_data)
            finally:
                loop.remove_signal_handler(signal.SIGTERM)
    except asyncio.CancelledError:
        return 130
    return 130 if requested else result


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--invocation', help='Review once for this host-issued invocation')
    mode.add_argument('--freeze-comparison', action='store_true',
                      help="Record the task image's comparison in its case directory")
    parser.add_argument('--capture-data', action='store_true',
                        help="Keep Daydream's JSONL data capture in the trial's agent logs")
    args = parser.parse_args()
    if args.freeze_comparison:
        print(json.dumps(freeze_comparison(CASE_DIR)))
    else:
        raise SystemExit(asyncio.run(_main(args.invocation, args.capture_data)))
