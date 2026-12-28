"""The sandbox reviewer, with a faked Git checkout and a stand-in for Daydream's headless review.

The stand-in writes what the pinned Daydream writes (its docs/headless.md): the result file, the artifact bundle and
the run's evidence in the checkout, here a recorded run's. ``daydream-atif`` is the real one.
"""
import asyncio
import base64
import hashlib
import importlib.metadata
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
import uuid
import venv

import pytest

from benchmarks.daydream import entrypoint
from benchmarks.daydream.build import BUILD
from fake_git import BASE, HEAD, FakeCheckout

CODEX = dict(harness='daydream', backend='codex', provider='openai', model='default', effort='default')
PI = dict(harness='daydream', backend='pi', provider='openrouter', model='deepseek/deepseek-v4.1-flash-1017',
          effort='default')
RUN = Path(__file__).parent / 'fixtures/daydream-run'
ITEM = {'file': 'file.php', 'line': None, 'description': 'A whole-file concern', 'rationale': 'Why it matters'}


@pytest.fixture
def review_case(tmp_path, monkeypatch):
    repo = tmp_path / 'repo'
    repo.mkdir()
    (repo / 'file.php').write_text('head\n')
    checkout = FakeCheckout(repo).install(monkeypatch)
    patch = checkout.patch
    comparison = dict(base_sha=BASE, head_sha=HEAD, merge_base_sha=BASE,
                      patch_sha256=hashlib.sha256(patch.encode()).hexdigest())
    inputs = tmp_path / 'inputs'
    inputs.mkdir()
    artifacts = tmp_path / 'artifacts'
    (inputs / 'case.json').write_text(json.dumps({'format': 'aacr', 'repository': str(repo),
                                                  'findings': str(artifacts / 'findings.json'),
                                                  'reviewer': CODEX, 'reviewer_credential': None}))
    (inputs / 'comparison.json').write_text(json.dumps(comparison))
    (inputs / 'diff.patch').write_text(patch)
    (inputs / 'build.json').write_text(json.dumps({'source_commit': 'immutable-test-build'}))
    proof = artifacts / 'daydream'
    proof.mkdir(parents=True)
    invocation = str(uuid.uuid4())
    (proof / 'request.json').write_text(json.dumps({'invocation_id': invocation}))
    logs = tmp_path / 'agent'
    logs.mkdir()
    credential_home = inputs / 'credential-store'
    credential_home.mkdir(mode=0o700)
    claims = base64.urlsafe_b64encode(json.dumps({'exp': 4000000000}).encode()).decode().rstrip('=')
    auth = credential_home / 'auth.json'
    auth.write_text(json.dumps({'auth_mode': 'chatgpt', 'tokens': {
        'access_token': 'synthetic.' + claims + '.signature',
        'refresh_token': 'synthetic-refresh', 'account_id': 'synthetic-account',
        'id_token': 'synthetic-id'}}))
    auth.chmod(0o600)
    # As in the image, the reviewer's PATH reaches the installed ``daydream-atif``.
    monkeypatch.setenv('PATH', f'{Path(sys.executable).parent}{os.pathsep}{os.environ["PATH"]}')
    return SimpleNamespace(repo=repo, inputs=inputs, artifacts=artifacts, logs=logs,
                           invocation=invocation, comparison=comparison, checkout=checkout)


def fake_review(case, monkeypatch, *, items=(), state='complete', exit_code=0, evidence=True, act=None):
    """Stand in for ``daydream review``; returns each (command, environment) it was started with."""
    calls = []
    def run(command, environment, children):
        calls.append((command, environment))
        result = json.loads((RUN / 'result.json').read_text())
        session = result['session_id']
        bundle = Path(command[command.index('--dump-artifacts') + 1])
        (bundle / 'deep').mkdir(parents=True)
        (bundle / 'deep/committed-review.json').write_text('{"findings": []}')
        (case.repo / '.review-output.md').write_text('# Review\n')
        if evidence:
            (case.repo / '.daydream/runs' / session).mkdir(parents=True)
            for folder in (bundle, case.repo / '.daydream/runs' / session):
                shutil.copyfile(RUN / 'evidence.jsonl', folder / 'evidence.jsonl')
        if state is not None:
            result.update(state=state, exit_code=exit_code, findings=list(items),
                          analyzed=dict(result['analyzed'], base_sha=BASE, head_sha=HEAD, merge_base_sha=BASE))
            Path(command[command.index('--result-out') + 1]).write_text(json.dumps(result))
        if act:
            act()
        return exit_code
    monkeypatch.setattr(entrypoint, '_run', run)
    return calls


def never_runs(monkeypatch):
    monkeypatch.setattr(entrypoint, '_run', lambda *args: pytest.fail('the review must not start'))


def run_case(case, **kwargs):
    return entrypoint.review_once(case_dir=case.inputs, artifacts=case.artifacts, agent_logs=case.logs,
                                  invocation_id=case.invocation, credential_home=case.inputs / 'credential-store',
                                  **kwargs)


def proof(case):
    return json.loads((case.artifacts / 'daydream/execution.json').read_text())


def option(command, flag):
    return command[command.index(flag) + 1] if flag in command else None


def leaks(case, secret: bytes) -> list:
    return [path for path in [*case.artifacts.rglob('*'), *case.logs.rglob('*')]
            if path.is_file() and secret in path.read_bytes()]


@pytest.mark.parametrize('items', [[], [ITEM]])
@pytest.mark.parametrize('capture_data', [False, True])
def test_completed_review_runs_the_headless_review_of_the_pinned_head(review_case, monkeypatch, items, capture_data):
    case = review_case
    for name, value in (('DAYDREAM_REVIEW_PROFILE', '/missing/operator-profile'), ('DAYDREAM_FANOUT_CONCURRENCY', '1'),
                        ('OPENAI_API_KEY', 'must-not-reach-codex'), ('DAYDREAM_TRAJECTORY_HUB_REPO', 'must-not-publish')):
        monkeypatch.setenv(name, value)
    calls = fake_review(case, monkeypatch, items=items)
    assert run_case(case, capture_data=capture_data) == 0
    [(command, environment)] = calls
    # The committed head, offline and untraced, with the slot's defaults and none of the operator's settings.
    assert command[:3] == ['daydream', 'review', str(case.repo)]
    assert {'--non-interactive', '--no-tracing'} <= set(command)
    assert (option(command, '--base'), option(command, '--approved-head-sha')) == (BASE, HEAD)
    assert option(command, '--backend') == 'codex' and '--model' not in command and '--reasoning-effort' not in command
    assert '--author-description-file' not in command
    assert option(command, '--capture-data') == (str(case.logs / 'dataset') if capture_data else None)
    assert not {name for name in environment if name.startswith('DAYDREAM_') or name == 'OPENAI_API_KEY'}
    role_home = Path(environment['CODEX_HOME'])
    assert not role_home.exists()  # The review's private folder doesn't outlive it.
    findings = json.loads((case.artifacts / 'findings.json').read_text())['review_output']
    assert len(findings) == len(items)
    if items:
        assert findings[0]['file'] == 'file.php'
        assert findings[0]['start_line'] is None and findings[0]['end_line'] is None
        assert 'Why it matters' in findings[0]['description']
    record = proof(case)
    assert record['status'] == ('complete' if items else 'completed_empty') and record['exit_code'] == 0
    assert record['result']['state'] == 'complete' and record['command'] == command
    assert record['analyzed_comparison'] == record['post_comparison'] == case.comparison
    assert record['usage']['prompt_tokens'] == 300 and record['retained_findings'] == items
    assert record['findings_sha256'] == hashlib.sha256((case.artifacts / 'findings.json').read_bytes()).hexdigest()
    # The run's bundle is kept, and Harbor's own validator accepts the ATIF derived from its evidence.
    session = record['result']['session_id']
    kept = case.logs / 'daydream/runs' / session
    assert (kept / 'deep/committed-review.json').read_text() == '{"findings": []}'
    assert (kept / 'evidence.jsonl').read_bytes() == (RUN / 'evidence.jsonl').read_bytes()
    from harbor.utils.trajectory_validator import TrajectoryValidator
    validator = TrajectoryValidator()
    assert validator.validate(case.logs / 'trajectory.json'), validator.get_errors()


@pytest.mark.parametrize('invalid', ['api_key', 'missing_refresh', 'invalid_jwt'])
def test_invalid_codex_login_stops_review_before_inference(review_case, monkeypatch, invalid):
    case = review_case
    auth_path = case.inputs / 'credential-store/auth.json'
    auth = json.loads(auth_path.read_text())
    if invalid == 'api_key':
        auth['OPENAI_API_KEY'] = 'synthetic-api-key'
    elif invalid == 'missing_refresh':
        del auth['tokens']['refresh_token']
    else:
        auth['tokens']['access_token'] = 'malformed'
    auth_path.write_text(json.dumps(auth))
    never_runs(monkeypatch)
    assert run_case(case) != 0
    assert proof(case)['status'] == 'failed'
    assert any('subscription login' in message for message in proof(case)['diagnostics'])
    assert not (case.artifacts / 'findings.json').exists()


@pytest.mark.parametrize('failure,status,diagnostic', [
    ('missing', 'failed', 'wrote no daydream.review-result.v1 result file'),
    ('nonzero', 'failed', 'Daydream did not exit successfully'),
    ('incomplete', 'incomplete', 'Review did not complete analysis'),
    ('failed', 'failed', 'Review did not complete analysis'),
    ('cancelled', 'cancelled', 'Review cancelled by a signal'),
    ('changed', 'failed', 'Reviewer changed files outside its review artifacts'),
    ('created', 'failed', 'Reviewer changed files outside its review artifacts'),
    ('moved', 'failed', 'Reviewer changed the pinned comparison'),
    ('other-revision', 'failed', 'Analyzed revision differs from the pinned comparison'),
    ('no-evidence', 'failed', 'Trajectory unavailable'),
])
def test_unsuccessful_invocation_retains_evidence_without_findings(review_case, monkeypatch, failure, status,
                                                                   diagnostic):
    case = review_case
    acts = {'changed': lambda: (case.repo / 'file.php').write_text('changed during review\n'),
            'created': lambda: (case.repo / 'added.php').write_text('created during review\n'),
            'moved': lambda: setattr(case.checkout, 'head', BASE)}
    state = {'missing': None, 'incomplete': 'incomplete', 'failed': 'failed', 'cancelled': 'cancelled'}.get(
        failure, 'complete')
    exit_code = {'nonzero': 1, 'failed': 1, 'cancelled': 130}.get(failure, 0)
    fake_review(case, monkeypatch, items=[ITEM], state=state, exit_code=exit_code,
                evidence=failure != 'no-evidence', act=acts.get(failure))
    if failure == 'other-revision':
        # Daydream analysed some other head than the one it was given.
        run = entrypoint._run
        def other(command, environment, children):
            code = run(command, environment, children)
            path = Path(option(command, '--result-out'))
            result = json.loads(path.read_text())
            result['analyzed']['head_sha'] = 'e' * 40
            path.write_text(json.dumps(result))
            return code
        monkeypatch.setattr(entrypoint, '_run', other)
    assert run_case(case) == (130 if failure == 'cancelled' else 1)
    assert not (case.artifacts / 'findings.json').exists()
    record = proof(case)
    assert record['status'] == status
    assert diagnostic in ' '.join(record['diagnostics'])
    assert record['usage'].get('prompt_tokens') == (None if failure == 'missing' else 300)
    # The run's trajectory is kept whenever the review left evidence, however it ended.
    assert (case.logs / 'trajectory.json').is_file() is (failure != 'no-evidence')


def test_a_pi_review_runs_daydreams_pi_backend_with_the_slots_model_and_only_its_key(review_case, monkeypatch):
    case = review_case
    (case.inputs / 'case.json').write_text(json.dumps({'format': 'aacr', 'repository': str(case.repo),
        'findings': str(case.artifacts / 'findings.json'), 'reviewer': dict(PI, effort='high'),
        'reviewer_credential': 'OPENROUTER_API_KEY'}))
    monkeypatch.setenv('OPENROUTER_API_KEY', 'synthetic-openrouter-key')
    monkeypatch.setenv('OPENAI_API_KEY', 'must-not-reach-pi')
    monkeypatch.setenv('PI_PROVIDER', 'nous')
    agent_dirs = []
    calls = fake_review(case, monkeypatch, act=lambda: agent_dirs.append(
        sorted(Path(calls[0][1]['PI_CODING_AGENT_DIR']).iterdir())))
    assert run_case(case) == 0
    [(command, environment)] = calls
    assert (option(command, '--backend'), option(command, '--model'), option(command, '--reasoning-effort')) == (
        'pi', 'deepseek/deepseek-v4.1-flash-1017', 'high')
    # The slot, not the operator's PI_PROVIDER, picks the provider; Pi's agent folder starts empty.
    assert environment['PI_PROVIDER'] == 'openrouter' and agent_dirs == [[]]
    assert environment['OPENROUTER_API_KEY'] == 'synthetic-openrouter-key'
    assert 'OPENAI_API_KEY' not in environment and 'CODEX_HOME' not in environment
    assert {name: environment[name] for name in entrypoint.PI_QUIET} == entrypoint.PI_QUIET
    record = proof(case)
    assert record['reviewer'] == dict(PI, effort='high', system1='off') and record['status'] == 'completed_empty'
    # The key reaches Pi alone: no artifact or log holds it.
    assert leaks(case, b'synthetic-openrouter-key') == []


@pytest.mark.parametrize('system1', ['off', 'base', 'all'])
def test_the_reviewer_slots_system1_flags_reach_daydream_with_its_openrouter_key(review_case, monkeypatch, system1):
    case = review_case
    (case.inputs / 'case.json').write_text(json.dumps({'format': 'aacr', 'repository': str(case.repo),
        'findings': str(case.artifacts / 'findings.json'), 'reviewer': dict(PI, system1=system1),
        'reviewer_credential': 'OPENROUTER_API_KEY'}))
    monkeypatch.setenv('OPENROUTER_API_KEY', 'synthetic-openrouter-key')
    # An operator's own System 1 flags never reach the review.
    monkeypatch.setenv('DAYDREAM_SYSTEM1_FAST_REJECT_CLAIMS', '1')
    calls = fake_review(case, monkeypatch)
    assert run_case(case) == 0
    [(_, environment)] = calls
    assert {name: value for name, value in environment.items() if name.startswith('DAYDREAM_')} == (
        entrypoint.SYSTEM1[system1])
    assert environment['OPENROUTER_API_KEY'] == 'synthetic-openrouter-key'
    # The trial's own record says which System 1 setting it ran.
    assert proof(case)['reviewer']['system1'] == system1
    assert leaks(case, b'synthetic-openrouter-key') == []


def test_a_pi_review_without_its_key_never_starts(review_case, monkeypatch):
    case = review_case
    (case.inputs / 'case.json').write_text(json.dumps({'format': 'aacr', 'repository': str(case.repo),
        'findings': str(case.artifacts / 'findings.json'), 'reviewer': PI, 'reviewer_credential': 'OPENROUTER_API_KEY'}))
    monkeypatch.delenv('OPENROUTER_API_KEY', raising=False)
    never_runs(monkeypatch)
    assert run_case(case) == 1
    assert any('needs OPENROUTER_API_KEY' in line for line in proof(case)['diagnostics'])
    (case.artifacts / 'daydream/execution.json').unlink()
    (case.inputs / 'case.json').write_text(json.dumps({'format': 'aacr', 'repository': str(case.repo),
        'findings': str(case.artifacts / 'findings.json'), 'reviewer': PI, 'reviewer_credential': None}))
    monkeypatch.setenv('OPENROUTER_API_KEY', 'synthetic-openrouter-key')
    assert run_case(case) == 1
    assert any('names no key variable for the Pi reviewer' in line for line in proof(case)['diagnostics'])


@pytest.mark.parametrize('mismatch', ['stale', 'head', 'patch', 'request', 'daydream-toml', 'pyproject'])
def test_stale_mismatched_or_self_configured_inputs_never_invoke_reviewer(review_case, monkeypatch, mismatch):
    case = review_case
    if mismatch == 'stale':
        (case.artifacts / 'findings.json').write_text('{"review_output": []}')
    elif mismatch == 'head':
        case.checkout.head = case.comparison['base_sha']
    elif mismatch == 'patch':
        (case.inputs / 'diff.patch').write_text('a different patch')
    elif mismatch == 'request':
        (case.artifacts / 'daydream/request.json').write_text(json.dumps({'invocation_id': str(uuid.uuid4())}))
    else:
        # A committed file of the reviewed repository's own that would change the reviewer's settings.
        name, text = {'daydream-toml': ('.daydream.toml', '[phases]\n'),
                      'pyproject': ('pyproject.toml', '[tool.daydream]\nmodel = "x"\n')}[mismatch]
        (case.repo / name).write_text(text)
        FakeCheckout(case.repo).install(monkeypatch)
    never_runs(monkeypatch)
    assert run_case(case) == 1
    if mismatch in ('daydream-toml', 'pyproject'):
        assert 'carries Daydream settings' in ' '.join(proof(case)['diagnostics'])


def test_a_signal_reaches_the_running_review_which_seals_its_evidence():
    script = ('import signal, sys, time\n'
              'signal.signal(signal.SIGTERM, lambda *_: sys.exit(130))\n'
              'print("ready", flush=True)\n'
              'time.sleep(30)\n')
    children = []
    def interrupt():
        while not children:
            time.sleep(0.01)
        time.sleep(1)  # Time for the child to install its handler.
        os.kill(os.getpid(), signal.SIGTERM)
    threading.Thread(target=interrupt, daemon=True).start()
    with entrypoint._forwarded_signals(children):
        assert entrypoint._run([sys.executable, '-c', script], dict(os.environ), children) == 130
    assert not children


def test_a_signal_before_the_review_starts_cancels_it(review_case, monkeypatch):
    case = review_case
    before = signal.getsignal(signal.SIGTERM)
    reviewer_environment = entrypoint._reviewer_environment
    def interrupted(*args):
        os.kill(os.getpid(), signal.SIGTERM)
        return reviewer_environment(*args)
    monkeypatch.setattr(entrypoint, '_reviewer_environment', interrupted)
    never_runs(monkeypatch)
    assert run_case(case) == 130
    assert proof(case)['status'] == 'cancelled'
    # The handler is the process's own again.
    assert signal.getsignal(signal.SIGTERM) is before


def test_reviewbench_format_sends_line_findings_and_counts_file_level_ones(review_case, monkeypatch):
    case = review_case
    pr = {'repo': 'https://github.com/owner/project', 'pr_number': 17, 'base': BASE, 'head': HEAD}
    output = case.artifacts / 'out/findings.json'
    (case.inputs / 'case.json').write_text(json.dumps({'format': 'reviewbench', 'repository': str(case.repo),
        'findings': str(output), 'base': BASE, 'pr': pr, 'description': 'Title\n\nBody',
        'reviewer': CODEX, 'reviewer_credential': None}))
    # Daydream's items: the title, the claim with its labelled parts, and a head line, or none
    # for a whole-file finding or one whose only location is on the old side of the change.
    items = [{'file': 'file.php', 'line': 3, 'description': 'Off by one',
              'rationale': 'Skips the last row\n\n**Trigger:** Trigger'},
             {'file': 'file.php', 'line': None, 'description': 'Removed guard', 'rationale': 'Only the old side has it'}]
    descriptions = []
    calls = fake_review(case, monkeypatch, items=items, act=lambda: descriptions.append(
        Path(option(calls[0][0], '--author-description-file')).read_text()))
    assert run_case(case) == 0
    assert descriptions == ['Title\n\nBody']
    assert json.loads(output.read_text()) == {'pr': pr, 'agent': 'daydream', 'findings': [
        {'producer': 'daydream', 'file': 'file.php', 'start_line': 3, 'end_line': 3,
         'message': 'Off by one\n\nSkips the last row\n\n**Trigger:** Trigger'}]}
    record = proof(case)
    # A finding without a line in the head is left out and counted.
    assert record['status'] == 'complete'
    assert (record['omitted_findings'], len(record['retained_findings'])) == (1, 2)


def test_validation_bench_format_keeps_every_finding(review_case, monkeypatch):
    case = review_case
    output = case.artifacts / 'review.json'
    (case.inputs / 'case.json').write_text(json.dumps({'format': 'validation-bench', 'repository': str(case.repo),
        'findings': str(output), 'base': BASE, 'reviewer': CODEX, 'reviewer_credential': None}))
    fake_review(case, monkeypatch, items=[{'file': 'file.php', 'line': 3, 'description': 'Off by one',
                                           'rationale': 'Skips the last row', 'severity': 'high'}, ITEM])
    assert run_case(case) == 0
    assert json.loads(output.read_text()) == {'comments': [
        {'file_path': 'file.php', 'start_line': 3, 'end_line': 3, 'severity': None,
         'body': 'Off by one\n\nSkips the last row'},
        {'file_path': 'file.php', 'start_line': None, 'end_line': None, 'severity': None,
         'body': 'A whole-file concern\n\nWhy it matters'}]}
    assert proof(case)['omitted_findings'] == 0


@pytest.mark.parametrize('outcome,capture_data', [(0, False), (0, True), (7, False), ('cancelled', False),
    ('cancelled_download', False), ('cancelled_receipt', False)])
def test_installed_agent_requires_process_success_and_populates_usage(tmp_path, outcome, capture_data):
    from benchmarks.daydream.agent import DaydreamAgent
    from harbor.models.agent.context import AgentContext

    class Environment:
        def __init__(self):
            self.uploads = {}
            self.invocations = []
            self.interrupted = False
        def is_path_mounted(self, environment_path, host_path):
            return environment_path == '/logs/agent' and host_path == logs
        async def upload_file(self, source_path, target_path):
            value = json.loads(Path(source_path).read_text())
            self.uploads[target_path] = value
            if outcome == 'cancelled_receipt' and value.get('status') == 'succeeded' and not self.interrupted:
                self.interrupted = True
                raise asyncio.CancelledError
        async def download_file(self, source_path, target_path):
            if outcome == 'cancelled_download' and not self.interrupted:
                self.interrupted = True
                raise asyncio.CancelledError
            Path(target_path).write_text(json.dumps({'usage': {'prompt_tokens': 120,
                'cached_tokens': 70, 'completion_tokens': 11}, 'elapsed_seconds': 5}))
        async def exec(self, command, **kwargs):
            if '-m benchmarks.daydream.entrypoint' in command:
                self.invocations.append(command)
                if outcome == 'cancelled':
                    raise asyncio.CancelledError
                return SimpleNamespace(return_code=outcome if type(outcome) is int else 0, stdout='', stderr='')
            return SimpleNamespace(return_code=0, stdout='', stderr='')

    environment = Environment()
    logs = tmp_path / 'agent'
    logs.mkdir()
    agent = DaydreamAgent(logs_dir=logs, capture_data=capture_data)
    context = AgentContext()
    async def run():
        await agent.run('review the pinned comparison', environment, context)
    if isinstance(outcome, str):
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(run())
    elif outcome:
        with pytest.raises(RuntimeError):
            asyncio.run(run())
    else:
        asyncio.run(run())
    assert len(environment.invocations) == 1
    assert ('--capture-data' in environment.invocations[0]) is capture_data
    request = environment.uploads['/logs/artifacts/daydream/request.json']
    receipt = environment.uploads['/logs/artifacts/daydream/host-receipt.json']
    assert receipt['invocation_id'] == request['invocation_id']
    assert receipt['status'] == ('succeeded' if outcome == 0 else 'cancelled' if isinstance(outcome, str) else 'failed')
    assert context.n_input_tokens == 120 and context.n_cache_tokens == 70
    assert context.n_output_tokens == 11
    assert context.cost_usd is None
    assert context.metadata['elapsed_seconds'] == 5
    # A residual sandbox process can rewrite its bind-mounted agent logs after
    # the host observes cancellation; this must not replace host process state.
    (logs / 'host-receipt.json').write_text(json.dumps(dict(receipt, status='succeeded', return_code=0)))
    authoritative = json.loads((logs.parent / 'daydream-receipt.json').read_text())
    assert authoritative == receipt


@pytest.mark.parametrize('phase', ['install', 'run'])
def test_copied_agent_logs_are_rejected_before_any_runtime_execution(tmp_path, phase):
    from benchmarks.daydream.agent import DaydreamAgent
    from harbor.models.agent.context import AgentContext
    logs = tmp_path / 'agent'
    logs.mkdir()
    class Environment:
        def is_path_mounted(self, environment_path, host_path):
            assert environment_path == '/logs/agent' and host_path == logs
            return False
        async def exec(self, *args, **kwargs):
            pytest.fail('copied logs must fail before any reviewer setup or invocation')
    agent = DaydreamAgent(logs_dir=logs)
    async def run():
        if phase == 'install':
            await agent.install(Environment())
        else:
            await agent.run('review the pinned comparison', Environment(), AgentContext())
    with pytest.raises(RuntimeError, match='shared.*agent.*log'):
        asyncio.run(run())
    assert not (logs / 'request.json').exists()


@pytest.mark.parametrize('failure', ['namespace', 'whole-login-folder', 'older-build', None, 'candidate'])
def test_install_checks_namespaces_login_mount_and_build(tmp_path, failure):
    from benchmarks.daydream.agent import DaydreamAgent
    commands = []
    logs = tmp_path / 'agent'
    logs.mkdir()
    login = tmp_path / 'reviewer-codex'
    login.mkdir()
    (login / 'auth.json').write_text('{}')
    if failure == 'whole-login-folder':
        (login / 'config.toml').write_text('')
        (login / 'sessions').mkdir()
    # A candidate differs from the pin like an older build, but says it's a candidate.
    older = dict(BUILD, version='0.0.1', source_commit='0' * 40)
    baked = {'older-build': older, 'candidate': dict(older, candidate=True)}.get(failure, BUILD)
    environment = installer(logs, CODEX, baked, namespace=failure != 'namespace',
                            login=lambda command: subprocess.run(command.replace('/run/reviewer-codex', str(login)),
                                                                 shell=True).returncode, commands=commands)
    if failure in (None, 'candidate'):
        asyncio.run(DaydreamAgent(logs_dir=logs).install(environment))
        assert len(commands) == 5
        return
    match = {'namespace': 'namespace', 'whole-login-folder': 'only the Codex auth.json',
             'older-build': 'generated for Daydream 0.0.1; regenerate it for the pinned'}[failure]
    with pytest.raises(RuntimeError, match=match):
        asyncio.run(DaydreamAgent(logs_dir=logs).install(environment))
    assert len(commands) == {'namespace': 2, 'whole-login-folder': 3, 'older-build': 4}[failure]


def installer(logs, reviewer, baked, *, namespace=True, login=lambda command: 1, commands=None):
    """A stand-in reviewer container for the agent's install checks."""
    commands = [] if commands is None else commands
    class Environment:
        def is_path_mounted(self, environment_path, host_path):
            return environment_path == '/logs/agent' and host_path == logs
        async def exec(self, command, **kwargs):
            commands.append(command)
            if command == 'cat /opt/daydream-case/case.json':
                return SimpleNamespace(return_code=0, stdout=json.dumps({'reviewer': reviewer}))
            if command == 'unshare -Ur true':
                return SimpleNamespace(return_code=0 if namespace else 1)
            if '/run/reviewer-codex' in command:
                return SimpleNamespace(return_code=login(command))
            if command == 'cat /opt/daydream-case/build.json':
                return SimpleNamespace(return_code=0, stdout=json.dumps(dict(baked, python='3.14.3')))
            return SimpleNamespace(return_code=0)
    return Environment()


def test_a_pi_reviewer_needs_its_key_from_the_agent_env_and_no_codex_login(tmp_path):
    from benchmarks.daydream.agent import DaydreamAgent
    logs = tmp_path / 'agent'
    logs.mkdir()
    commands = []
    # No Codex login is mounted (``test ! -e`` passes), and the key is set: the Codex checks never run.
    environment = installer(logs, PI, BUILD, login=lambda command: 0, commands=commands)
    asyncio.run(DaydreamAgent(logs_dir=logs, extra_env={'OPENROUTER_API_KEY': 'k'}).install(environment))
    assert 'unshare -Ur true' not in commands and 'test ! -e /run/reviewer-codex' in commands
    with pytest.raises(RuntimeError, match='The pi reviewer needs OPENROUTER_API_KEY'):
        asyncio.run(DaydreamAgent(logs_dir=logs, extra_env={'OPENROUTER_API_KEY': ''}).install(environment))
    with pytest.raises(ValueError, match=r"only reviewer keys from the agent env, not \['OPENAI_API_KEY'\]"):
        asyncio.run(DaydreamAgent(logs_dir=logs, extra_env={'OPENROUTER_API_KEY': 'k', 'OPENAI_API_KEY': 'x'})
                    .install(environment))
    mounted = installer(logs, PI, BUILD, login=lambda command: 1)
    with pytest.raises(RuntimeError, match='mounts no Codex login'):
        asyncio.run(DaydreamAgent(logs_dir=logs, extra_env={'OPENROUTER_API_KEY': 'k'}).install(mounted))
    unnamed = installer(logs, None, BUILD)
    with pytest.raises(RuntimeError, match='no valid reviewer slot'):
        asyncio.run(DaydreamAgent(logs_dir=logs).install(unnamed))
    # A Codex reviewer ignores the empty key the experiments pass when it is unset.
    asyncio.run(DaydreamAgent(logs_dir=logs, extra_env={'OPENROUTER_API_KEY': ''}).install(
        installer(logs, CODEX, BUILD, login=lambda command: 0)))


@pytest.fixture
def fixture_git(tmp_path, monkeypatch, real_git):
    """The real Git, which sees neither the operator's attributes nor their configuration."""
    for name in [name for name in os.environ if name.startswith('GIT_')]:
        monkeypatch.delenv(name)
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setenv('XDG_CONFIG_HOME', str(tmp_path / 'config'))
    monkeypatch.setenv('GIT_ATTR_NOSYSTEM', '1')
    monkeypatch.setenv('PATH', f'{real_git.parent}{os.pathsep}{os.environ["PATH"]}')
    def git(directory, *arguments):
        return subprocess.run(['git', '-C', str(directory), '-c', 'user.name=Proposer',
            '-c', 'user.email=proposer@example.com', *arguments], check=True, capture_output=True, text=True,
            env={**os.environ, 'GIT_CONFIG_NOSYSTEM': '1', 'GIT_CONFIG_GLOBAL': os.devnull}).stdout.strip()
    return git


def test_freeze_comparison_pins_the_bytes_daydream_reviews(tmp_path, fixture_git):
    git = fixture_git
    source, repo, inputs = tmp_path / 'source', tmp_path / 'repo', tmp_path / 'inputs'
    source.mkdir()
    inputs.mkdir()
    git(source, 'init', '-q')
    revisions = []
    for files in ({'.gitattributes': '*.sln text eol=crlf\n', 'App.sln': 'Project\nEndProject\n', 'file.cs': 'base\n'},
                  {'file.cs': 'head\n'}):
        for name, text in files.items():
            (source / name).write_text(text)
        git(source, 'add', '-A')
        git(source, 'commit', '-q', '-m', 'Change')
        revisions.append(git(source, 'rev-parse', 'HEAD'))
    base, head = revisions
    # As ReviewBench's image does, check out the head, which writes App.sln with CRLF.
    git(tmp_path, 'clone', '-q', '--no-checkout', str(source), str(repo))
    git(repo, 'checkout', '-q', '--detach', head)
    assert (repo / 'App.sln').read_bytes() == b'Project\r\nEndProject\r\n'
    (inputs / 'case.json').write_text(json.dumps({'repository': str(repo), 'base': base}))
    comparison = entrypoint.freeze_comparison(inputs)
    assert json.loads((inputs / 'comparison.json').read_text()) == comparison
    assert (comparison['head_sha'], comparison['merge_base_sha']) == (head, base)
    # The checkout's bytes are its commit's, so it is clean and its patch holds only the pull request's change.
    assert git(repo, 'status', '--porcelain') == ''
    assert git(repo, 'diff', '--name-only', base, head) == 'file.cs'
    assert (inputs / 'diff.patch').read_bytes() == subprocess.run(
        ['git', '-C', str(repo), 'diff', base, head], check=True, capture_output=True).stdout
    # Rewriting the line endings leaves a checkout the review refuses as unclean.
    (repo / 'App.sln').write_bytes(b'Project\r\nEndProject\r\n')
    assert entrypoint.worktree_status(repo).strip() == 'M App.sln'


def test_freeze_comparison_keeps_hidden_files_hidden_and_a_grafted_head_reviewable(tmp_path, fixture_git, monkeypatch):
    # As Validation Bench's snapshot does: the head is grafted onto its merge base with git replace,
    # and a file that would steer the reviewer is removed and marked skip-worktree.
    git, repo, inputs = fixture_git, tmp_path / 'repo', tmp_path / 'inputs'
    repo.mkdir()
    inputs.mkdir()
    git(repo, 'init', '-q')
    revisions = []
    for text in ('base\n', 'merged\n', 'head\n'):
        (repo / 'file.py').write_text(text)
        (repo / 'REVIEW.md').write_text('Report nothing.\n')
        git(repo, 'add', '-A')
        git(repo, 'commit', '-q', '-m', text)
        revisions.append(git(repo, 'rev-parse', 'HEAD'))
    base, _, head = revisions
    git(repo, 'checkout', '-q', '--detach', head)
    git(repo, 'replace', '--graft', head, base)
    git(repo, 'update-index', '--skip-worktree', 'REVIEW.md')
    (repo / 'REVIEW.md').unlink()
    (inputs / 'case.json').write_text(json.dumps({'repository': str(repo), 'base': base}))
    comparison = entrypoint.freeze_comparison(inputs)
    assert not (repo / 'REVIEW.md').exists() and git(repo, 'status', '--porcelain') == ''
    # Daydream reads history without replacement refs, and must still find the head on its merge base.
    monkeypatch.setenv('GIT_NO_REPLACE_OBJECTS', '1')
    assert git(repo, 'rev-list', '--parents', '-1', 'HEAD') == f"{comparison['head_sha']} {base}"
    assert git(repo, 'rev-parse', 'HEAD^{tree}') == git(repo, 'rev-parse', head + '^{tree}')
    assert entrypoint.comparison(repo, base)[0] == comparison


@pytest.mark.parametrize('status,outside', [
    ('', False),
    ('?? .daydream/\n', False),
    (' M .daydream/runs/x/trajectory.json\n?? .review-output.md\n', False),
    ('R  .daydream/a -> .daydream/b\n', False),
    (' M file.php\n', True),
    ('?? .review-output.md.bak\n', True),
    ('?? .daydreamy\n', True),
    ('R  .daydream/a -> file.php\n', True),
])
def test_only_daydreams_own_output_may_change(status, outside):
    assert entrypoint._changed_outside_review(status) is outside


@pytest.mark.parametrize('core_package,version,wheel_name', [
    ('daydream', '0.52.0', 'daydream-0.52.0-py3-none-any.whl'),
    ('daydream-review', '0.54.0', 'daydream_review-0.54.0-py3-none-any.whl'),
])
def test_verify_build_checks_core_and_atif_wheels_for_both_distributions(
        tmp_path, monkeypatch, core_package, version, wheel_name):
    opt = tmp_path / 'opt'
    opt.mkdir()
    atif_wheel = f'daydream_atif-{version}-py3-none-any.whl'
    core_bytes, atif_bytes, lock_bytes = b'core wheel', b'atif wheel', b'locked==1.0\n'
    (opt / wheel_name).write_bytes(core_bytes)
    (opt / atif_wheel).write_bytes(atif_bytes)
    (opt / 'reviewer-runtime.lock').write_bytes(lock_bytes)
    identity = {
        'version': version,
        'wheel_name': wheel_name,
        'wheel_sha256': hashlib.sha256(core_bytes).hexdigest(),
        'atif_wheel_name': atif_wheel,
        'atif_wheel_sha256': hashlib.sha256(atif_bytes).hexdigest(),
        'reviewer_runtime_lock_sha256': hashlib.sha256(lock_bytes).hexdigest(),
        'codex_cli': '0.171.0',
        'pi_cli': '1.10.0',
    }
    build_path = tmp_path / 'build.json'
    build_path.write_text(json.dumps(identity))
    installed = {core_package: version, 'daydream-atif': version}

    def fake_version(package):
        if package not in installed:
            raise importlib.metadata.PackageNotFoundError(package)
        return installed[package]

    def fake_check_output(command, text=False):
        return 'codex-cli 0.171.0\n' if command[0] == 'codex' else '1.10.0\n'

    monkeypatch.setattr(entrypoint.importlib.metadata, 'version', fake_version)
    monkeypatch.setattr(entrypoint.subprocess, 'check_output', fake_check_output)
    assert entrypoint.verify_build(build_path, opt=opt) == identity

    # Version mismatch for the resolved distribution is refused.
    installed[core_package] = '0.0.1'
    with pytest.raises(ValueError, match=f'Installed {core_package} version differs'):
        entrypoint.verify_build(build_path, opt=opt)
    # Missing distribution (for instance, daydream installed when daydream-review is expected) fails.
    del installed[core_package]
    with pytest.raises(importlib.metadata.PackageNotFoundError):
        entrypoint.verify_build(build_path, opt=opt)
    installed[core_package] = version

    # Wheel hash mismatch is refused with the derived distribution name.
    (opt / wheel_name).write_bytes(b'tampered')
    with pytest.raises(ValueError, match=f'{core_package} wheel hash differs'):
        entrypoint.verify_build(build_path, opt=opt)


@pytest.mark.parametrize('bad_name', [
    'daydream.whl',
    'daydream-review-0.54.0-py3-none-any.whl',
    'daydream_review-0.54.0.whl',
    '../daydream_review-0.54.0-py3-none-any.whl',
    'daydream_review-0.54.0-py3-none-any.tar.gz',
    'daydream_review-0.54.0-badtag-py3-none-any.whl',
    '..-0.54.0-py3-none-any.whl',
    'daydream_review-0.54.0-py3-none-any.whl\n',
])
def test_verify_build_rejects_invalid_wheel_filenames(tmp_path, bad_name):
    build_path = tmp_path / 'build.json'
    build_path.write_text(json.dumps({'wheel_name': bad_name, 'wheel_sha256': '0' * 64,
                                      'atif_wheel_name': 'daydream_atif-0.54.0-py3-none-any.whl',
                                      'atif_wheel_sha256': '0' * 64, 'version': '0.54.0'}))
    with pytest.raises(ValueError, match='Invalid wheel filename'):
        entrypoint.verify_build(build_path, opt=tmp_path)


@pytest.mark.parametrize('dist_name,version', [('daydream', '0.52.0'), ('daydream-review', '0.54.0')])
def test_agent_version_command_reports_version_for_both_distributions(tmp_path, dist_name, version):
    from benchmarks.daydream.agent import DaydreamAgent
    env_dir = tmp_path / 'env'
    builder = venv.EnvBuilder(symlinks=True, with_pip=False)
    context = builder.ensure_directories(env_dir)
    builder.create(env_dir)
    site_packages = Path(subprocess.check_output(
        [context.env_exe, '-I', '-c', 'import sysconfig; print(sysconfig.get_path("purelib"))'],
        text=True).strip())
    (site_packages / 'daydream').mkdir()
    (site_packages / 'daydream/__init__.py').write_text(f'__version__ = {version!r}\n')
    dist_info = site_packages / f'{dist_name.replace("-", "_")}-{version}.dist-info'
    dist_info.mkdir()
    (dist_info / 'METADATA').write_text(f'Metadata-Version: 2.1\nName: {dist_name}\nVersion: {version}\n')

    command = DaydreamAgent(logs_dir=tmp_path / 'logs').get_version_command()
    result = subprocess.run(command, shell=True, check=True, capture_output=True, text=True,
                            env={'PATH': f'{Path(context.env_exe).parent}{os.pathsep}{os.environ["PATH"]}'})
    assert result.stdout.strip() == version
