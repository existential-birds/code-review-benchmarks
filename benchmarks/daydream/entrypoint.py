"""Run one Daydream review inside the task sandbox and write its findings.

Each task's case directory names the repository, where its findings go, in which
benchmark's format, and the reviewer slot (#81): Daydream's backend, provider, model
and effort. The review itself is the same for every benchmark: Daydream's supported
headless review (its docs/headless.md), a local review pinned to the case's head commit
that reports through its versioned result file. ``daydream-atif`` then derives the ATIF
trajectory Harbor reads from the run's evidence. The Codex backend uses the mounted Codex
login; the Pi backend gets its provider's key from the environment Harbor hands the agent
phase, and passes it to Pi alone.
"""
from __future__ import annotations

import argparse
import base64
from contextlib import contextmanager
import hashlib
import importlib.metadata
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import signal
import subprocess
import tempfile
import time
import tomllib
import uuid

CASE_DIR = Path('/opt/daydream-case')
CODEX_LOGIN_DIR = Path('/run/reviewer-codex')
DEFAULT = 'default'
# The result file's schema this entrypoint reads (Daydream's docs/headless.md).
RESULT_SCHEMA = 'daydream.review-result.v1'
# Daydream's exit code for a review that SIGINT or SIGTERM cancelled.
EXIT_CANCELLED = 130
# The only variables the reviewer process starts from; the slot's backend adds its own.
CONTROLS = ('PATH', 'HOME', 'TMPDIR', 'LANG', 'LC_ALL', 'SSL_CERT_FILE', 'SSL_CERT_DIR')
# What a local review writes into the checkout it reviews.
REVIEW_OUTPUTS = ('.daydream', '.review-output.md')
# Pi makes no update checks, downloads or install telemetry from a task container.
PI_QUIET = {'PI_OFFLINE': '1', 'PI_TELEMETRY': '0', 'PI_SKIP_VERSION_CHECK': '1'}
# The reviewer slot's system1 (loop/slots.py) as Daydream's flags: base is what DAYDREAM_SYSTEM1_ENABLED alone turns
# on; all adds every on/off opt-in of a committed review (Daydream 0.39.0's changelog). Jev, Daydream's default
# System 1 model, reads the Pi reviewer's OpenRouter key, which the Pi slot already passes.
SYSTEM1 = {'off': {}, 'base': {'DAYDREAM_SYSTEM1_ENABLED': '1'},
           'all': {'DAYDREAM_SYSTEM1_ENABLED': '1', 'DAYDREAM_SYSTEM1_SKIP_NON_BEHAVIORAL': '1',
                   'DAYDREAM_SYSTEM1_FAST_REJECT_CLAIMS': '1', 'DAYDREAM_SYSTEM1_GATE_CROSS_ASSIGNMENT': '1'}}


class Cancelled(Exception):
    """SIGINT or SIGTERM arrived while no review process was running to pass it to."""


def _write_json(path: Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix('.tmp')
    temporary.write_text(json.dumps(value, indent=2, default=str) + '\n')
    temporary.replace(path)


# PEP 427 wheel filename: {distribution}-{version}(-{build tag})?-{py}-{abi}-{platform}.whl
WHEEL_FILENAME = re.compile(
    r'^(?P<distribution>[A-Za-z0-9](?:[A-Za-z0-9._]*[A-Za-z0-9])?)'
    r'-(?P<version>[0-9][A-Za-z0-9.+!_]*)'
    r'(?:-(?P<build>[0-9][A-Za-z0-9_]*))?'
    r'-(?P<py>[A-Za-z0-9_.]+)-(?P<abi>[A-Za-z0-9_.]+)-(?P<plat>[A-Za-z0-9_.]+)\.whl\Z'
)


def _wheel_distribution(wheel_name: str) -> str:
    """The canonical PEP 503 distribution name encoded in a PEP 427 wheel filename."""
    match = WHEEL_FILENAME.match(wheel_name) if isinstance(wheel_name, str) else None
    if match is None:
        raise ValueError(f'Invalid wheel filename: {wheel_name!r}')
    return re.sub(r'[_.]+', '-', match.group('distribution')).lower()


def verify_build(path: Path, *, opt: Path = Path('/opt')) -> dict:
    """Check the baked wheels, dependency lock, Codex CLI and Pi CLI against the build."""
    build = json.loads(path.read_text())
    for name, digest in (('wheel_name', 'wheel_sha256'),
                         ('atif_wheel_name', 'atif_wheel_sha256')):
        package = _wheel_distribution(build[name])
        if hashlib.sha256((opt / build[name]).read_bytes()).hexdigest() != build[digest]:
            raise ValueError(f'{package} wheel hash differs')
        if importlib.metadata.version(package) != build['version']:
            raise ValueError(f'Installed {package} version differs')
    if hashlib.sha256((opt / 'reviewer-runtime.lock').read_bytes()).hexdigest() != build['reviewer_runtime_lock_sha256']:
        raise ValueError('Daydream dependency lock differs')
    actual = subprocess.check_output(['codex', '--version'], text=True).strip()
    if actual != 'codex-cli ' + build['codex_cli']:
        raise ValueError('Codex CLI version differs')
    if subprocess.check_output(['pi', '--version'], text=True).strip() != build['pi_cli']:
        raise ValueError('Pi CLI version differs')
    return build


def _git(repository: Path, *arguments: str) -> bytes:
    return subprocess.run(['git', '-C', str(repository), *arguments], capture_output=True, check=True).stdout


def worktree_status(repository: Path) -> str:
    return _git(repository, 'status', '--porcelain').decode()


def comparison(repository: Path, base: str) -> tuple[dict, bytes]:
    """The pinned comparison a checkout holds: its base, head and merge base, and the patch between them."""
    head = _git(repository, 'rev-parse', 'HEAD').decode().strip()
    merge_base = _git(repository, 'merge-base', base, head).decode().strip()
    patch = _git(repository, 'diff', '--no-color', '--no-ext-diff', '--no-textconv', merge_base, head)
    return dict(base_sha=base, head_sha=head, merge_base_sha=merge_base,
                patch_sha256=hashlib.sha256(patch).hexdigest()), patch


def freeze_comparison(case_dir: Path) -> dict:
    """Record the comparison a task image holds, for benchmarks that fetch it at build time.

    The checkout is first made to hold its commit's bytes. Attributes in ``.git/info``
    outrank the repository's own, so no end-of-line, ident, filter or encoding conversion
    applies, and checking every file out again from an empty index rewrites the ones that
    were converted. Files the image hid from the reviewer (removed and marked
    skip-worktree, as Validation Bench does) stay hidden.

    Daydream ignores replacement refs, so a head grafted onto its merge base with
    ``git replace`` becomes the graft commit itself: the same tree, with the parent it
    was given.
    """
    case = json.loads((case_dir / 'case.json').read_text())
    repository = Path(case['repository'])
    head = _git(repository, 'rev-parse', 'HEAD').decode().strip()
    graft = _git(repository, 'for-each-ref', '--format=%(objectname)', f'refs/replace/{head}').decode().strip()
    if graft:
        _git(repository, 'update-ref', '--no-deref', 'HEAD', graft)
        _git(repository, 'replace', '-d', head)
    hidden = [os.fsdecode(entry[2:]) for entry in _git(repository, 'ls-files', '-v', '-z').split(b'\0')
              if entry.startswith(b'S ')]
    (repository / '.git/info').mkdir(exist_ok=True)
    (repository / '.git/info/attributes').write_text('* -text -ident -filter -working-tree-encoding\n')
    for command in (['read-tree', '--empty'], ['reset', '--quiet', '--hard']):
        _git(repository, *command)
    if hidden:
        _git(repository, 'update-index', '--skip-worktree', '--', *hidden)
        for name in hidden:
            (repository / name).unlink()
    if worktree_status(repository).strip():
        raise ValueError('Task checkout is not clean')
    pinned, patch = comparison(repository, case['base'])
    (case_dir / 'comparison.json').write_text(json.dumps(pinned, indent=2) + '\n')
    (case_dir / 'diff.patch').write_bytes(patch)
    return pinned


def _refuse_repository_policy(repository: Path) -> None:
    """Refuse a checkout that carries its own Daydream settings, which a local review would apply."""
    try:
        policy = tomllib.loads((repository / 'pyproject.toml').read_text()).get('tool', {}).get('daydream')
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        policy = None
    if policy is not None or (repository / '.daydream.toml').exists():
        raise ValueError('The checkout carries Daydream settings (.daydream.toml or [tool.daydream]), '
                         'which would change the reviewer; this case cannot be measured as is')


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


def _message(item: dict) -> str:
    """A finding as one text: its summary, then its description."""
    summary = item.get('summary', item.get('title', ''))
    message = '\n\n'.join(text for text in (summary.strip() if isinstance(summary, str) else '',
                                            _description(item)) if text)
    if not message:
        raise ValueError('Finalized finding has no text')
    return message


def _reviewbench_findings(items: list[dict], case: dict) -> tuple[dict, int, int]:
    """ReviewBench requires a HEAD line, so file-level findings are counted, not sent."""
    findings, omitted = [], 0
    for item in items:
        file, line = _relative_file(item), _line(item)
        if line is None:
            omitted += 1
            continue
        findings.append(dict(producer='daydream', file=file, start_line=line, end_line=line, message=_message(item)))
    return {'pr': case['pr'], 'agent': 'daydream', 'findings': findings}, len(findings), omitted


def _validation_bench_findings(items: list[dict], case: dict) -> tuple[dict, int, int]:
    """Validation Bench accepts comments without a line, so every finding is kept. Its scores
    don't read a comment's severity, and Daydream's scale isn't its P0 to P2, so none is given."""
    comments = [dict(file_path=_relative_file(item), start_line=_line(item), end_line=_line(item),
                     severity=None, body=_message(item)) for item in items]
    return {'comments': comments}, len(comments), 0


FORMATS = {'aacr': _aacr_findings, 'reviewbench': _reviewbench_findings,
           'validation-bench': _validation_bench_findings}


def _changed_outside_review(status: str) -> bool:
    """Whether ``git status --porcelain`` names a path outside Daydream's own review output."""
    return any(path not in REVIEW_OUTPUTS and not path.startswith('.daydream/')
               for line in status.splitlines() for path in line[3:].split(' -> '))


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


def _reviewer_environment(reviewer: dict, credential: str | None, login: Path, private: Path, source: dict) -> dict:
    """What the slot's backend adds to the reviewer's environment: a Codex home linked to the mounted
    login, or for Pi an empty agent folder, the provider and its key, plus the slot's System 1 flags."""
    flags = SYSTEM1[reviewer.get('system1', 'off')]
    if reviewer['backend'] == 'codex':
        return {'CODEX_HOME': str(_codex_home(login, private)), **flags}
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
    return {'PI_CODING_AGENT_DIR': str(agent_dir), 'PI_PROVIDER': reviewer['provider'], credential: key,
            **PI_QUIET, **flags}


def _codex_home(login: Path, private: Path) -> Path:
    """A disposable Codex home whose only state is a link to the mounted login."""
    auth = login / 'auth.json'
    _check_codex_login(auth)
    home = private / 'codex'
    home.mkdir(mode=0o700)
    # Codex rewrites the linked file in place, so a refresh reaches the host login.
    (home / 'auth.json').symlink_to(auth)
    (home / 'config.toml').write_text('model_provider = "openai"\ncli_auth_credentials_store = "file"\n')
    return home


def _review_command(repository: Path, expected: dict, reviewer: dict, private: Path, description: str | None,
                    dataset: Path | None) -> list[str]:
    """The headless review of the pinned head, with the slot's model and nothing from the operator."""
    command = ['daydream', 'review', str(repository), '--non-interactive', '--no-tracing',
               '--base', expected['base_sha'], '--approved-head-sha', expected['head_sha'],
               '--result-out', str(private / 'result.json'), '--dump-artifacts', str(private / 'bundle'),
               '--backend', reviewer['backend']]
    for flag, value in (('--model', _setting(reviewer['model'])), ('--reasoning-effort', _setting(reviewer['effort']))):
        if value is not None:
            command += [flag, value]
    if description:
        (private / 'author-description.txt').write_text(description)
        command += ['--author-description-file', str(private / 'author-description.txt')]
    return command + (['--capture-data', str(dataset)] if dataset else [])


@contextmanager
def _forwarded_signals(children: list):
    """Pass SIGINT and SIGTERM to the running review, which seals its evidence and exits 130."""
    def forward(signum, frame):
        if not children:
            raise Cancelled
        children[-1].send_signal(signum)
    previous = {sig: signal.signal(sig, forward) for sig in (signal.SIGINT, signal.SIGTERM)}
    try:
        yield
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def _run(command: list[str], environment: dict, children: list) -> int:
    child = subprocess.Popen(command, env=environment, stdin=subprocess.DEVNULL)
    children.append(child)
    try:
        return child.wait()
    finally:
        children.remove(child)


def _publish_evidence(repository: Path, bundle: Path, session_id: str | None, logs: Path, environment: dict) -> None:
    """Keep the run's bundle in the agent logs and hand Harbor the ATIF trajectory derived from its evidence.

    A review that wrote no result file names no session, but the fresh checkout holds only its own run.
    """
    runs = repository / '.daydream/runs'
    if session_id is None:
        found = [path.name for path in runs.iterdir()] if runs.is_dir() else []
        session_id = found[0] if len(found) == 1 else None
    if session_id is None:
        return
    if str(uuid.UUID(session_id)) != session_id:
        raise ValueError('Invalid run session ID')
    kept = logs / 'daydream/runs' / session_id
    kept.mkdir(parents=True)
    for source in sorted(bundle.rglob('*')) if bundle.is_dir() else []:
        if source.is_symlink():
            raise ValueError('Unexpected symlink in run artifacts')
        if source.is_file():
            target = kept / source.relative_to(bundle)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)
    run = runs / session_id
    if (run / 'evidence.jsonl').is_file():
        subprocess.run(['daydream-atif', 'export', str(run), str(logs)], env=environment,
                       stdin=subprocess.DEVNULL, capture_output=True, check=True)


def review_once(*, case_dir: Path, artifacts: Path, agent_logs: Path,
                invocation_id: str, credential_home: Path, capture_data: bool = False) -> int:
    """Run Daydream's headless review once; write findings only if it finishes cleanly."""
    started = time.monotonic()
    proof = artifacts / 'daydream'
    execution_path = proof / 'execution.json'
    prior_execution = execution_path.exists()
    record = dict(schema_version=3, invocation_id=invocation_id, status='failed', reviewer=None, command=None,
        exit_code=None, result=None, analyzed_comparison={}, post_comparison={}, usage={}, retained_findings=[],
        omitted_findings=0, build={}, findings_sha256=None, diagnostics=[], elapsed_seconds=0,
        cost_interpretation='API-equivalent estimate when available; subscription charges unknown')
    children = []
    try:
        with _forwarded_signals(children):
            if str(uuid.UUID(invocation_id)) != invocation_id:
                raise ValueError('Invalid invocation identity')
            case = json.loads((case_dir / 'case.json').read_text())
            repository, output, translate = Path(case['repository']), Path(case['findings']), FORMATS[case['format']]
            reviewer = case['reviewer']
            record['reviewer'] = {**{key: reviewer[key] for key in ('harness', 'backend', 'provider', 'model',
                                                                    'effort')},
                                  'system1': reviewer.get('system1', 'off')}
            if prior_execution or output.exists() or (agent_logs / 'daydream').exists():
                raise ValueError('Prior reviewer artifacts exist; use a fresh trial')
            if json.loads((proof / 'request.json').read_text()) != {'invocation_id': invocation_id}:
                raise ValueError('Invocation request identity differs')
            expected = json.loads((case_dir / 'comparison.json').read_text())
            record['build'] = json.loads((case_dir / 'build.json').read_text())
            actual, patch = comparison(repository, expected['base_sha'])
            record['analyzed_comparison'] = actual
            if actual != expected or patch != (case_dir / 'diff.patch').read_bytes():
                raise ValueError('Pinned comparison differs from repository')
            if worktree_status(repository).strip():
                raise ValueError('Reviewer repository is not clean')
            _refuse_repository_policy(repository)
            with tempfile.TemporaryDirectory(prefix='daydream-review-') as temporary:
                private = Path(temporary)
                controls = {key: value for key, value in os.environ.items() if key in CONTROLS}
                environment = {**controls, **_reviewer_environment(
                    reviewer, case.get('reviewer_credential'), credential_home, private, dict(os.environ))}
                command = record['command'] = _review_command(
                    repository, expected, reviewer, private, case.get('description'),
                    agent_logs / 'dataset' if capture_data else None)
                try:
                    record['exit_code'] = _run(command, environment, children)
                finally:
                    if (private / 'result.json').is_file():
                        # Its findings and usage are the record's own fields, as consumers read them.
                        result = json.loads((private / 'result.json').read_text())
                        record.update(usage=result.pop('usage', None) or {},
                                      retained_findings=result.pop('findings', None) or [], result=result)
                    record['post_comparison'], _ = comparison(repository, expected['base_sha'])
                    _publish_evidence(repository, private / 'bundle', (record['result'] or {}).get('session_id'),
                                      agent_logs, controls)
            result = record['result']
            if record['exit_code'] == EXIT_CANCELLED or (result or {}).get('state') == 'cancelled':
                raise Cancelled
            if result is None or result.get('schema_version') != RESULT_SCHEMA:
                raise ValueError(f'Daydream wrote no {RESULT_SCHEMA} result file')
            analyzed = result.get('analyzed') or {}
            if any(analyzed.get(key) != expected[key] for key in ('base_sha', 'head_sha', 'merge_base_sha')):
                raise ValueError('Analyzed revision differs from the pinned comparison')
            if record['post_comparison'] != expected:
                raise ValueError('Reviewer changed the pinned comparison')
            if _changed_outside_review(worktree_status(repository)):
                raise ValueError('Reviewer changed files outside its review artifacts')
            if result['state'] != 'complete':
                record['status'] = 'incomplete' if result['state'] == 'incomplete' else 'failed'
                raise ValueError('Review did not complete analysis')
            if record['exit_code'] != 0:
                raise ValueError('Daydream did not exit successfully')
            if not (agent_logs / 'trajectory.json').is_file():
                raise ValueError('Trajectory unavailable')
            findings, count, record['omitted_findings'] = translate(record['retained_findings'], case)
            _write_json(output, findings)
            record['findings_sha256'] = hashlib.sha256(output.read_bytes()).hexdigest()
            record['status'] = 'complete' if count else 'completed_empty'
        return 0
    except Cancelled:
        record['status'] = 'cancelled'
        record['diagnostics'].append('Review cancelled by a signal')
        return EXIT_CANCELLED
    except Exception as error:
        record['diagnostics'].append(type(error).__name__ + ': ' + str(error))
        return 1
    finally:
        record['elapsed_seconds'] = time.monotonic() - started
        if not prior_execution:
            _write_json(execution_path, record)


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
        raise SystemExit(review_once(case_dir=CASE_DIR, artifacts=Path('/logs/artifacts'),
                                     agent_logs=Path('/logs/agent'), invocation_id=args.invocation,
                                     credential_home=CODEX_LOGIN_DIR, capture_data=args.capture_data))
