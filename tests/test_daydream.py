"""The sandbox reviewer, with a faked Git checkout and a stand-in for Daydream's headless review.

The stand-in writes what the pinned Daydream writes (its docs/headless.md): the result file, the artifact bundle and
the run's evidence in the checkout, here a recorded run's. ``daydream-atif`` is the real one.
"""
import asyncio
import base64
import hashlib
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


def configure(case, **fields):
    path = case.inputs / 'case.json'
    path.write_text(json.dumps({**json.loads(path.read_text()), **fields}))


def proof(case):
    return json.loads((case.artifacts / 'daydream/execution.json').read_text())


def option(command, flag):
    return command[command.index(flag) + 1] if flag in command else None


def leaks(case, secret: bytes) -> list:
    return [path for path in [*case.artifacts.rglob('*'), *case.logs.rglob('*')]
            if path.is_file() and secret in path.read_bytes()]


@pytest.mark.parametrize('items,capture_data', [([], False), ([ITEM], True)])
def test_completed_review_runs_the_headless_review_of_the_pinned_head(review_case, monkeypatch, items, capture_data):
    case = review_case
    for name in ('DAYDREAM_REVIEW_PROFILE', 'DAYDREAM_FANOUT_CONCURRENCY', 'OPENAI_API_KEY', 'DAYDREAM_TRAJECTORY_HUB_REPO'):
        monkeypatch.setenv(name, 'from-the-operator')
    homes = []
    def look():
        home = Path(calls[0][1]['CODEX_HOME'])
        homes.append((home, (home / 'auth.json').resolve()))
    calls = fake_review(case, monkeypatch, items=items, act=look)
    assert run_case(case, capture_data=capture_data) == 0
    [(command, environment)] = calls
    # The committed head, offline and untraced, with the slot's defaults and none of the operator's settings.
    assert command[:3] == ['daydream', 'review', str(case.repo)]
    assert {'--non-interactive', '--no-tracing'} <= set(command)
    assert (option(command, '--base'), option(command, '--approved-head-sha')) == (BASE, HEAD)
    assert option(command, '--backend') == 'codex' and '--model' not in command and '--reasoning-effort' not in command
    assert option(command, '--capture-data') == (str(case.logs / 'dataset') if capture_data else None)
    assert 'from-the-operator' not in environment.values()
    # Codex refreshes the mounted login itself, through a private folder that doesn't outlive the review.
    [(codex_home, login)] = homes
    assert login == (case.inputs / 'credential-store/auth.json').resolve() and not codex_home.exists()
    assert json.loads((case.artifacts / 'findings.json').read_text()) == {'review_output': [
        {'file': 'file.php', 'start_line': None, 'end_line': None, 'summary': '',
         'description': 'A whole-file concern\n\nWhy it matters'} for _ in items]}
    record = proof(case)
    assert record['status'] == ('complete' if items else 'completed_empty') and record['exit_code'] == 0
    assert record['command'] == command and record['build'] == {'source_commit': 'immutable-test-build'}
    assert record['analyzed_comparison'] == record['post_comparison'] == case.comparison
    assert record['usage']['prompt_tokens'] == 300 and record['retained_findings'] == items
    assert record['findings_sha256'] == hashlib.sha256((case.artifacts / 'findings.json').read_bytes()).hexdigest()
    # The run's bundle is kept, and Harbor's own validator accepts the ATIF derived from its evidence.
    kept = case.logs / 'daydream/runs' / record['result']['session_id']
    assert (kept / 'deep/committed-review.json').read_text() == '{"findings": []}'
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
    assert run_case(case) == 1
    assert 'needs a Codex ChatGPT subscription login' in ' '.join(proof(case)['diagnostics'])


@pytest.mark.parametrize('failure,status,diagnostic', [
    ('missing', 'failed', 'wrote no daydream.review-result.v1 result file'),
    ('nonzero', 'failed', 'Daydream did not exit successfully'),
    ('incomplete', 'incomplete', 'Review did not complete analysis'),
    ('failed', 'failed', 'Review did not complete analysis'),
    ('cancelled', 'cancelled', 'Review cancelled by a signal'),
    ('changed', 'failed', 'Reviewer changed files outside its review artifacts'),
    ('moved', 'failed', 'Reviewer changed the pinned comparison'),
    ('other-revision', 'failed', 'Analyzed revision differs from the pinned comparison'),
    ('no-evidence', 'failed', 'Trajectory unavailable'),
])
def test_unsuccessful_invocation_retains_evidence_without_findings(review_case, monkeypatch, failure, status,
                                                                   diagnostic):
    case = review_case
    def other_revision():
        path = Path(option(calls[0][0], '--result-out'))
        result = json.loads(path.read_text())
        result['analyzed']['head_sha'] = 'e' * 40
        path.write_text(json.dumps(result))
    acts = {'changed': lambda: (case.repo / 'file.php').write_text('changed during review\n'),
            'moved': lambda: setattr(case.checkout, 'head', BASE), 'other-revision': other_revision}
    state = {'missing': None, 'incomplete': 'incomplete', 'failed': 'failed', 'cancelled': 'cancelled'}.get(
        failure, 'complete')
    exit_code = {'nonzero': 1, 'failed': 1, 'cancelled': 130}.get(failure, 0)
    calls = fake_review(case, monkeypatch, items=[ITEM], state=state, exit_code=exit_code,
                        evidence=failure != 'no-evidence', act=acts.get(failure))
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
    configure(case, reviewer=dict(PI, effort='high'), reviewer_credential='OPENROUTER_API_KEY')
    monkeypatch.setenv('OPENROUTER_API_KEY', 'synthetic-openrouter-key')
    monkeypatch.setenv('OPENAI_API_KEY', 'from-the-operator')
    monkeypatch.setenv('PI_PROVIDER', 'from-the-operator')
    agent_dirs = []
    calls = fake_review(case, monkeypatch, act=lambda: agent_dirs.append(
        list(Path(calls[0][1]['PI_CODING_AGENT_DIR']).iterdir())))
    assert run_case(case) == 0
    [(command, environment)] = calls
    assert (option(command, '--backend'), option(command, '--model'), option(command, '--reasoning-effort')) == (
        'pi', 'deepseek/deepseek-v4.1-flash-1017', 'high')
    # The slot picks the provider, Pi's agent folder starts empty, and Pi downloads nothing.
    assert (environment['PI_PROVIDER'], environment['OPENROUTER_API_KEY'], environment['PI_OFFLINE']) == (
        'openrouter', 'synthetic-openrouter-key', '1')
    assert agent_dirs == [[]]
    assert 'from-the-operator' not in environment.values() and 'CODEX_HOME' not in environment
    assert proof(case)['reviewer'] == dict(PI, effort='high', system1='off')
    # The key reaches Pi alone: no artifact or log holds it.
    assert leaks(case, b'synthetic-openrouter-key') == []


@pytest.mark.parametrize('system1,gates', [
    ('base', set()), ('all', {'skip_non_behavioral', 'fast_reject_claims', 'gate_cross_assignment'})])
def test_the_reviewer_slots_system1_turns_on_daydreams_own_settings(review_case, monkeypatch, system1, gates):
    from daydream.system1_config import System1Config
    case = review_case
    configure(case, reviewer=dict(PI, system1=system1), reviewer_credential='OPENROUTER_API_KEY')
    monkeypatch.setenv('OPENROUTER_API_KEY', 'synthetic-openrouter-key')
    # An operator's own System 1 flags never reach the review.
    monkeypatch.setenv('DAYDREAM_SYSTEM1_IMPROVE_PREFILTER', '1')
    calls = fake_review(case, monkeypatch)
    assert run_case(case) == 0
    # As the pinned Daydream reads the environment it was started with.
    settings = System1Config.from_environment(calls[0][1])
    assert settings.client.enabled and {name for name, value in settings.gates if value is True} == gates
    # The trial's own record says which System 1 setting it ran.
    assert proof(case)['reviewer']['system1'] == system1


def test_a_pi_review_without_its_key_never_starts(review_case, monkeypatch):
    case = review_case
    never_runs(monkeypatch)
    configure(case, reviewer=PI, reviewer_credential='OPENROUTER_API_KEY')
    monkeypatch.delenv('OPENROUTER_API_KEY')
    assert run_case(case) == 1
    assert any('needs OPENROUTER_API_KEY' in line for line in proof(case)['diagnostics'])
    (case.artifacts / 'daydream/execution.json').unlink()
    configure(case, reviewer_credential=None)
    monkeypatch.setenv('OPENROUTER_API_KEY', 'synthetic-openrouter-key')
    assert run_case(case) == 1
    assert any('names no key variable for the Pi reviewer' in line for line in proof(case)['diagnostics'])


@pytest.mark.parametrize('mismatch,diagnostic', [
    ('stale', 'Prior reviewer artifacts exist'),
    ('request', 'Invocation request identity differs'),
    ('head', 'Pinned comparison differs from repository'),
    ('patch', 'Pinned comparison differs from repository'),
    ('dirty', 'Reviewer repository is not clean'),
    ('daydream-toml', 'carries Daydream settings'),
    ('pyproject', 'carries Daydream settings'),
])
def test_stale_mismatched_or_self_configured_inputs_never_invoke_reviewer(review_case, monkeypatch, mismatch,
                                                                          diagnostic):
    case = review_case
    if mismatch == 'stale':
        (case.artifacts / 'findings.json').write_text('{"review_output": []}')
    elif mismatch == 'head':
        case.checkout.head = 'e' * 40
    elif mismatch == 'patch':
        (case.inputs / 'diff.patch').write_text('a different patch')
    elif mismatch == 'request':
        (case.artifacts / 'daydream/request.json').write_text(json.dumps({'invocation_id': str(uuid.uuid4())}))
    elif mismatch == 'dirty':
        (case.repo / 'file.php').write_text('changed before the review\n')
    else:
        # A committed file of the reviewed repository's own that would change the reviewer's settings.
        name, text = {'daydream-toml': ('.daydream.toml', '[phases]\n'),
                      'pyproject': ('pyproject.toml', '[tool.daydream]\nmodel = "x"\n')}[mismatch]
        (case.repo / name).write_text(text)
        FakeCheckout(case.repo).install(monkeypatch)
    never_runs(monkeypatch)
    assert run_case(case) == 1
    assert diagnostic in ' '.join(proof(case)['diagnostics'])


def test_a_signal_reaches_the_running_review_and_its_exit_code_is_returned(tmp_path):
    script = ('import pathlib, signal, sys, time\n'
              'signal.signal(signal.SIGTERM, lambda *_: sys.exit(130))\n'
              'pathlib.Path(sys.argv[1]).touch()\n'
              'time.sleep(30)\n')
    ready, children = tmp_path / 'ready', []
    def interrupt():
        while not ready.exists():
            time.sleep(0.01)
        os.kill(os.getpid(), signal.SIGTERM)
    threading.Thread(target=interrupt, daemon=True).start()
    with entrypoint._forwarded_signals(children):
        assert entrypoint._run([sys.executable, '-c', script, str(ready)], dict(os.environ), children) == 130
    # A later signal cancels the trial instead of going to the finished review.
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
    configure(case, format='reviewbench', findings=str(output), base=BASE, pr=pr, description='Title\n\nBody')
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
    # A finding without a line in the head is left out and counted.
    assert (proof(case)['omitted_findings'], proof(case)['retained_findings']) == (1, items)


def test_validation_bench_format_keeps_every_finding(review_case, monkeypatch):
    case = review_case
    output = case.artifacts / 'review.json'
    configure(case, format='validation-bench', findings=str(output), base=BASE)
    fake_review(case, monkeypatch, items=[{'file': 'file.php', 'line': 3, 'description': 'Off by one',
                                           'rationale': 'Skips the last row', 'severity': 'high'}, ITEM])
    assert run_case(case) == 0
    assert json.loads(output.read_text()) == {'comments': [
        {'file_path': 'file.php', 'start_line': 3, 'end_line': 3, 'severity': None,
         'body': 'Off by one\n\nSkips the last row'},
        {'file_path': 'file.php', 'start_line': None, 'end_line': None, 'severity': None,
         'body': 'A whole-file concern\n\nWhy it matters'}]}


@pytest.mark.parametrize('outcome,capture_data', [(0, True), (7, False), ('cancelled', False),
    ('cancelled_download', False), ('cancelled_receipt', False)])
def test_installed_agent_records_success_only_after_a_finished_review_and_always_its_usage(tmp_path, outcome, capture_data):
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
                # A host that dies during the review leaves a record that never counts as success.
                assert json.loads((tmp_path / 'daydream-receipt.json').read_text())['status'] == 'failed'
                if outcome == 'cancelled':
                    raise asyncio.CancelledError
                return SimpleNamespace(return_code=outcome if type(outcome) is int else 0, stdout='', stderr='')
            return SimpleNamespace(return_code=0, stdout='', stderr='')

    environment = Environment()
    logs = tmp_path / 'agent'
    logs.mkdir()
    agent = DaydreamAgent(logs_dir=logs, capture_data=capture_data)
    context = AgentContext()
    run = agent.run('review the pinned comparison', environment, context)
    if outcome == 0:
        asyncio.run(run)
    else:
        error, message = ((asyncio.CancelledError, None) if isinstance(outcome, str)
                          else (RuntimeError, 'Daydream invocation failed'))
        with pytest.raises(error, match=message):
            asyncio.run(run)
    [command] = environment.invocations
    assert ('--capture-data' in command) is capture_data
    request = environment.uploads['/logs/artifacts/daydream/request.json']
    receipt = environment.uploads['/logs/artifacts/daydream/host-receipt.json']
    assert receipt['invocation_id'] == request['invocation_id'] and request['invocation_id'] in command
    assert receipt['status'] == ('succeeded' if outcome == 0 else 'cancelled' if isinstance(outcome, str) else 'failed')
    # The host's own copy, which the verifier trusts, is outside the logs the reviewer can write.
    assert json.loads((tmp_path / 'daydream-receipt.json').read_text()) == receipt
    assert (context.n_input_tokens, context.n_cache_tokens, context.n_output_tokens) == (120, 70, 11)
    assert context.metadata['elapsed_seconds'] == 5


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
    with pytest.raises(RuntimeError, match='requires shared agent logs'):
        asyncio.run(agent.install(Environment()) if phase == 'install'
                    else agent.run('review the pinned comparison', Environment(), AgentContext()))


def installer(logs, reviewer, login, baked=BUILD, *, namespace=True, verified=True):
    """A stand-in reviewer container for the agent's install checks, with ``login`` at /run/reviewer-codex."""
    class Environment:
        def is_path_mounted(self, environment_path, host_path):
            return environment_path == '/logs/agent' and host_path == logs
        async def exec(self, command, **kwargs):
            if command == 'cat /opt/daydream-case/case.json':
                return SimpleNamespace(return_code=0, stdout=json.dumps({'reviewer': reviewer}))
            if command == 'cat /opt/daydream-case/build.json':
                return SimpleNamespace(return_code=0, stdout=json.dumps(dict(baked, python='3.14.3')))
            if command.startswith('unshare'):
                return SimpleNamespace(return_code=0 if namespace else 1)
            if '/run/reviewer-codex' in command:
                shell = subprocess.run(command.replace('/run/reviewer-codex', str(login)), shell=True)
                return SimpleNamespace(return_code=shell.returncode)
            assert 'verify_build' in command, command
            return SimpleNamespace(return_code=0 if verified else 1)
    return Environment()


@pytest.fixture
def codex_login(tmp_path):
    login = tmp_path / 'reviewer-codex'
    login.mkdir()
    (login / 'auth.json').write_text('{}')
    return login


@pytest.mark.parametrize('failure,message', [
    ('namespace', 'needs user namespaces'),
    ('whole-login-folder', 'only the Codex auth.json'),
    ('older-build', 'generated for Daydream 0.0.1; regenerate it for the pinned'),
    ('failed-checks', 'baked Daydream build failed its checks'),
    (None, None), ('candidate', None),
])
def test_install_checks_namespaces_login_mount_and_build(tmp_path, codex_login, failure, message):
    from benchmarks.daydream.agent import DaydreamAgent
    if failure == 'whole-login-folder':
        (codex_login / 'config.toml').write_text('')
    # A candidate differs from the pin like an older build, but says it's a candidate.
    older = dict(BUILD, version='0.0.1', source_commit='0' * 40)
    baked = {'older-build': older, 'candidate': dict(older, candidate=True)}.get(failure, BUILD)
    install = DaydreamAgent(logs_dir=tmp_path).install(installer(
        tmp_path, CODEX, codex_login, baked, namespace=failure != 'namespace', verified=failure != 'failed-checks'))
    if message is None:
        asyncio.run(install)
    else:
        with pytest.raises(RuntimeError, match=message):
            asyncio.run(install)


def test_a_pi_reviewer_needs_its_key_from_the_agent_env_and_no_codex_login(tmp_path, codex_login):
    from benchmarks.daydream.agent import DaydreamAgent
    def install(reviewer, login, **env):
        # Without user namespaces, which only Codex needs.
        asyncio.run(DaydreamAgent(logs_dir=tmp_path, extra_env=env).install(
            installer(tmp_path, reviewer, login, namespace=reviewer == CODEX)))
    unmounted = tmp_path / 'missing'
    install(PI, unmounted, OPENROUTER_API_KEY='k')
    with pytest.raises(RuntimeError, match='The pi reviewer needs OPENROUTER_API_KEY'):
        install(PI, unmounted, OPENROUTER_API_KEY='')
    with pytest.raises(ValueError, match=r"only reviewer keys from the agent env, not \['OPENAI_API_KEY'\]"):
        install(PI, unmounted, OPENROUTER_API_KEY='k', OPENAI_API_KEY='x')
    with pytest.raises(RuntimeError, match='mounts no Codex login'):
        install(PI, codex_login, OPENROUTER_API_KEY='k')
    with pytest.raises(RuntimeError, match='no valid reviewer slot'):
        install(None, unmounted)
    # A Codex reviewer ignores the empty key the experiments pass when it is unset.
    install(CODEX, codex_login, OPENROUTER_API_KEY='')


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
    # The checkout now holds its commit's bytes, and its patch only the pull request's change.
    assert (repo / 'App.sln').read_bytes() == b'Project\nEndProject\n'
    assert git(repo, 'status', '--porcelain') == ''
    assert (inputs / 'diff.patch').read_text().endswith('--- a/file.cs\n+++ b/file.cs\n@@ -1 +1 @@\n-base\n+head\n')
    assert comparison['patch_sha256'] == hashlib.sha256((inputs / 'diff.patch').read_bytes()).hexdigest()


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
    ('?? .daydream/\n', False),
    ('R  .daydream/a -> .daydream/b\n', False),
    ('?? .review-output.md.bak\n', True),
    ('?? .daydreamy\n', True),
    ('R  .daydream/a -> file.php\n', True),
])
def test_only_daydreams_own_output_may_change(status, outside):
    assert entrypoint._changed_outside_review(status) is outside


@pytest.mark.parametrize('core_package,version', [('daydream', '0.52.0'), ('daydream-review', '0.54.0')])
def test_verify_build_refuses_other_wheels_locks_and_installed_versions(tmp_path, monkeypatch, core_package, version):
    core, atif = (f'{package.replace("-", "_")}-{version}-py3-none-any.whl' for package in (core_package, 'daydream-atif'))
    files = {core: b'core wheel', atif: b'atif wheel', 'reviewer-runtime.lock': b'locked==1.0\n'}
    for name, contents in files.items():
        (tmp_path / name).write_bytes(contents)
    digests = {name: hashlib.sha256(contents).hexdigest() for name, contents in files.items()}
    identity = {'version': version, 'wheel_name': core, 'wheel_sha256': digests[core], 'atif_wheel_name': atif,
                'atif_wheel_sha256': digests[atif], 'reviewer_runtime_lock_sha256': digests['reviewer-runtime.lock'],
                'codex_cli': '0.171.0', 'pi_cli': '1.10.0'}
    build_path = tmp_path / 'build.json'
    build_path.write_text(json.dumps(identity))
    installed = {core_package: version, 'daydream-atif': version, 'codex': 'codex-cli 0.171.0\n', 'pi': '1.10.0\n'}
    monkeypatch.setattr(entrypoint.importlib.metadata, 'version', lambda package: installed[package])
    monkeypatch.setattr(entrypoint.subprocess, 'check_output', lambda command, **_: installed[command[0]])
    assert entrypoint.verify_build(build_path, opt=tmp_path) == identity

    for name, message in ((core_package, f'Installed {core_package} version differs'),
                          ('daydream-atif', 'Installed daydream-atif version differs'),
                          ('codex', 'Codex CLI version differs'), ('pi', 'Pi CLI version differs')):
        with monkeypatch.context() as patch, pytest.raises(ValueError, match=message):
            patch.setitem(installed, name, '0.0.1')
            entrypoint.verify_build(build_path, opt=tmp_path)
    for name, message in ((core, f'{core_package} wheel hash differs'), (atif, 'daydream-atif wheel hash differs'),
                          ('reviewer-runtime.lock', 'Daydream dependency lock differs')):
        (tmp_path / name).write_bytes(b'tampered')
        with pytest.raises(ValueError, match=message):
            entrypoint.verify_build(build_path, opt=tmp_path)
        (tmp_path / name).write_bytes(files[name])


@pytest.mark.parametrize('bad_name', [
    'daydream.whl',
    'daydream-review-0.54.0-py3-none-any.whl',
    '../daydream_review-0.54.0-py3-none-any.whl',
])
def test_verify_build_rejects_invalid_wheel_filenames(tmp_path, bad_name):
    build_path = tmp_path / 'build.json'
    build_path.write_text(json.dumps({'wheel_name': bad_name}))
    with pytest.raises(ValueError, match='Invalid wheel filename'):
        entrypoint.verify_build(build_path, opt=tmp_path)


def test_the_agent_reports_a_candidates_version_whatever_its_package_is_called(tmp_path):
    from benchmarks.daydream.agent import DaydreamAgent
    # Daydream was packaged as daydream through 0.53.0, and as daydream-review since.
    environment = venv.EnvBuilder(symlinks=True, with_pip=False)
    environment.create(tmp_path / 'env')
    python = tmp_path / 'env/bin/python'
    site = Path(subprocess.check_output(
        [python, '-I', '-c', 'import sysconfig; print(sysconfig.get_path("purelib"))'], text=True).strip())
    (site / 'daydream.py').write_text("__version__ = '0.52.0'\n")
    (site / 'daydream-0.52.0.dist-info').mkdir()
    (site / 'daydream-0.52.0.dist-info/METADATA').write_text('Metadata-Version: 2.1\nName: daydream\nVersion: 0.52.0\n')
    result = subprocess.run(DaydreamAgent(logs_dir=tmp_path).get_version_command(), shell=True, check=True,
                            capture_output=True, text=True, env={'PATH': str(python.parent)})
    assert result.stdout.strip() == '0.52.0'


def test_the_agent_reports_the_installed_daydreams_version(tmp_path):
    from benchmarks.daydream.agent import DaydreamAgent
    # The suite's own environment holds the pinned build, as the image does.
    result = subprocess.run(DaydreamAgent(logs_dir=tmp_path).get_version_command(), shell=True, check=True,
                            capture_output=True, text=True, env={'PATH': str(Path(sys.executable).parent)})
    assert result.stdout.strip() == BUILD['version']
