"""The sandbox reviewer, with a faked Git checkout and Daydream's terminal results."""
import asyncio
import base64
import hashlib
import json
import os
from pathlib import Path
import runpy
import signal
import subprocess
import sys
from types import SimpleNamespace
import uuid

import pytest

from benchmarks.daydream import entrypoint
from benchmarks.daydream.build import BUILD
from fake_git import BASE, HEAD, FakeCheckout

CODEX = dict(harness='daydream', backend='codex', provider='openai', model='default', effort='default')
PI = dict(harness='daydream', backend='pi', provider='openrouter', model='deepseek/deepseek-v4.1-flash-1017',
          effort='default')


@pytest.fixture
def review_case(tmp_path, monkeypatch):
    repo = tmp_path / 'repo'
    repo.mkdir()
    (repo / 'file.php').write_text('head\n')
    checkout = FakeCheckout(repo).install(monkeypatch)
    patch = checkout.patch
    comparison = dict(base_sha=BASE, head_sha=HEAD, merge_base_sha=BASE,
                      diff_key=hashlib.sha256(patch.encode()).hexdigest(),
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
    return SimpleNamespace(repo=repo, inputs=inputs, artifacts=artifacts, logs=logs,
                           invocation=invocation, comparison=comparison, checkout=checkout)


def finalized(case, items, *, complete=True):
    from daydream.review_result import AnalyzedRevision, FinalizedReview, ReviewCoverage
    coverage = ReviewCoverage(str(uuid.uuid4()), AnalyzedRevision(case.comparison['head_sha'],
        case.comparison['merge_base_sha'], case.comparison['diff_key']), [], ['no_diff'])
    coverage.record_phase('no_diff', 'complete', noop=True)
    terminal = coverage.finalize(pipeline_state='completed', projection_valid=True)
    if not complete:
        terminal['pipeline_state'] = 'cancelled'
        terminal['analysis_state'] = 'incomplete'
        terminal['reason_codes'] = ['interruption']
    return FinalizedReview(terminal, items,
        {'prompt_tokens': 120, 'cached_tokens': 70, 'completion_tokens': 11})


async def record_evidence(stage, *, forks=('reviewer-a', 'reviewer-b')):
    """Record a real run's local evidence into a dump stage, one forked reviewer per descriptor."""
    session = str(uuid.uuid4())
    stage.mkdir(exist_ok=True)
    from daydream.backends import MetricsEvent, ResultEvent, TextEvent
    from daydream.trajectory import RUN_DOCUMENT_NAME, DaydreamPhase, DaydreamRunFlow, EvidenceRecorder
    recorder = EvidenceRecorder(path=stage / RUN_DOCUMENT_NAME, run_flow=DaydreamRunFlow.DEEP, target_dir=stage,
                                agent_model_name='codex', session_id=session, artifact_run_dir=stage)
    async with recorder:
        for index, descriptor in enumerate(forks):
            async with recorder.fork(descriptor) as child:
                async with child.invocation(phase=DaydreamPhase.REVIEW) as invocation:
                    invocation.observe_user_step(f'Review assignment {index}')
                    invocation.observe(TextEvent(f'reviewed {descriptor}'))
                    invocation.observe(MetricsEvent(prompt_tokens=100, completion_tokens=10, cached_tokens=40,
                                                    cost_usd=None, message_id=f'm{index}', model_name='gpt-test'))
                    invocation.observe(ResultEvent(structured_output=None, continuation=None))
    return session


def run_case(case, **kwargs):
    return asyncio.run(entrypoint.review_once(case_dir=case.inputs, artifacts=case.artifacts, agent_logs=case.logs, invocation_id=case.invocation,
        credential_home=case.inputs / 'credential-store', **kwargs))


@pytest.mark.parametrize('items', [[], [{'file': 'file.php', 'line': None,
    'description': 'A whole-file concern', 'rationale': 'Why it matters'}]])
@pytest.mark.parametrize('capture_data', [False, True])
def test_completed_review_exports_only_finalized_items_and_isolated_defaults(review_case, monkeypatch, items, capture_data):
    from daydream import runner
    case = review_case
    monkeypatch.setenv('DAYDREAM_REVIEW_PROFILE', '/missing/operator-profile')
    monkeypatch.setenv('DAYDREAM_FANOUT_CONCURRENCY', '1')
    monkeypatch.setenv('OPENAI_API_KEY', 'must-not-reach-codex')
    monkeypatch.setenv('DAYDREAM_TRAJECTORY_HUB_REPO', 'must-not-publish/benchmark-data')
    calls = []
    async def inference(config, *, review_result_handler, execution):
        calls.append(config)
        # The default flow, which on this build is the committed review.
        assert config.backend == 'codex' and config.flow_name is None and config.output_mode == 'review'
        assert config.model is None and config.reasoning_effort is None
        assert config.file_config.phases == {}
        assert config.review_profile.source_kind == 'default'
        assert config.dataset_capture is capture_data
        assert config.dataset_capture_disabled is not capture_data
        assert config.dataset_store_path == (case.logs / 'dataset' if capture_data else None)
        assert config.trajectory_hub_repo is None
        assert 'DAYDREAM_TRAJECTORY_HUB_REPO' not in os.environ
        assert not config.run_eval
        assert not config.discover_github_provenance
        assert execution.backend.fanout_concurrency == 8
        assert 'OPENAI_API_KEY' not in execution.backend.child_environment()
        role_home = Path(execution.backend.child_environment()['CODEX_HOME'])
        assert (role_home / 'auth.json').is_symlink()
        assert (role_home / 'auth.json').resolve() == case.inputs / 'credential-store/auth.json'
        assert 'cli_auth_credentials_store = "file"' in (role_home / 'config.toml').read_text()
        stage = Path(config.dump_artifacts)
        (stage / 'deep').mkdir(parents=True)
        (stage / 'deep/committed-review.json').write_text('{"findings": []}')
        await record_evidence(stage)
        review_result_handler(finalized(case, items))
        return 0
    monkeypatch.setattr(runner, 'run', inference)
    assert run_case(case, capture_data=capture_data) == 0
    # The sealed result is kept as the trial's evidence.
    assert [path.read_text() for path in (case.logs / 'daydream').rglob('deep/committed-review.json')] == [
        '{"findings": []}']
    assert len(calls) == 1
    findings = json.loads((case.artifacts / 'findings.json').read_text())['review_output']
    assert len(findings) == len(items)
    if items:
        assert findings[0]['file'] == 'file.php'
        assert findings[0]['start_line'] is None and findings[0]['end_line'] is None
        assert 'Why it matters' in findings[0]['description']
    proof = json.loads((case.artifacts / 'daydream/execution.json').read_text())
    assert proof['terminal_result']['analysis_state'] == 'complete'
    assert proof['analyzed_comparison'] == proof['post_comparison'] == case.comparison
    assert proof['usage']['prompt_tokens'] == 120
    assert proof['cost_interpretation'] == 'API-equivalent estimate when available; subscription charges unknown'
    assert proof['retained_findings'] == items
    assert proof['resolved_configuration']['dataset_capture'] is capture_data
    assert proof['resolved_configuration']['dataset_store_path'] == (str(case.logs / 'dataset') if capture_data else None)
    assert proof['findings_sha256'] == hashlib.sha256((case.artifacts / 'findings.json').read_bytes()).hexdigest()
    # Harbor's own readers accept the ATIF exported from local evidence: every file validates, the
    # trace extraction finds one flat file per reviewer, and usage counts each reviewer once.
    from harbor.utils.trajectory_utils import load_model_usage_from_trajectory
    from harbor.utils.trajectory_validator import TrajectoryValidator
    exported = sorted(case.logs.glob('trajectory*.json'))
    assert [path.name for path in exported] == [
        'trajectory.json', 'trajectory.subagent-reviewer-a.json', 'trajectory.subagent-reviewer-b.json']
    assert all(TrajectoryValidator().validate(json.loads(path.read_text())) for path in exported)
    usage = load_model_usage_from_trajectory(case.logs / 'trajectory.json')
    assert {model: (value.n_input_tokens, value.n_cache_tokens, value.n_output_tokens)
            for model, value in usage.items()} == {'gpt-test': (200, 80, 20)}
    assert sorted(path.name for path in (case.logs / 'daydream').glob('runs/*/*')) == ['deep', 'evidence.otlp.jsonl', 'forks']


@pytest.mark.parametrize('invalid', ['api_key', 'missing_refresh', 'invalid_jwt'])
def test_invalid_codex_login_stops_review_before_inference(review_case, monkeypatch, invalid):
    from daydream import runner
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
    async def unexpected(*args, **kwargs):
        pytest.fail('an invalid login must stop the review before inference')
    monkeypatch.setattr(runner, 'run', unexpected)
    assert run_case(case) != 0
    proof = json.loads((case.artifacts / 'daydream/execution.json').read_text())
    assert proof['status'] == 'failed'
    assert any('subscription login' in message for message in proof['diagnostics'])
    assert not (case.artifacts / 'findings.json').exists()


@pytest.mark.parametrize('failure', ['missing', 'nonzero', 'incomplete', 'exception', 'cancelled', 'changed', 'created',
                                     'moved', 'other-revision', 'no-trajectory'])
def test_unsuccessful_invocation_retains_evidence_without_findings(review_case, monkeypatch, failure):
    from daydream import runner
    case = review_case
    async def inference(config, *, review_result_handler, execution):
        stage = Path(config.dump_artifacts)
        stage.mkdir(exist_ok=True)
        if failure != 'no-trajectory':
            await record_evidence(stage, forks=('reviewer-a',))
        review = finalized(case, [], complete=failure != 'incomplete')
        if failure == 'other-revision':
            review.terminal_result['analyzed_revision']['diff_key'] = 'f' * 64
        if failure != 'missing':
            review_result_handler(review)
        if failure == 'exception':
            raise RuntimeError('provider failed after callback')
        if failure == 'cancelled':
            raise asyncio.CancelledError
        if failure == 'changed':
            (case.repo / 'file.php').write_text('changed during review\n')
        if failure == 'created':
            (case.repo / 'added.php').write_text('created during review\n')
        if failure == 'moved':
            case.checkout.head = BASE
        return 1 if failure == 'nonzero' else 0
    monkeypatch.setattr(runner, 'run', inference)
    assert run_case(case) != 0
    assert not (case.artifacts / 'findings.json').exists()
    proof = json.loads((case.artifacts / 'daydream/execution.json').read_text())
    assert proof['status'] not in {'complete', 'completed_empty'}
    assert proof['diagnostics']
    assert proof['usage'].get('prompt_tokens') == (None if failure == 'missing' else 120)
    # The run's trajectory is kept whenever the review left one, also when it raised afterwards.
    assert (case.logs / 'trajectory.json').is_file() is (failure != 'no-trajectory')
    diagnostic = {'moved': 'Reviewer changed the pinned comparison',
                  'other-revision': 'Analyzed revision differs from the pinned comparison',
                  'no-trajectory': 'Trajectory unavailable'}.get(failure)
    assert diagnostic is None or diagnostic in ' '.join(proof['diagnostics'])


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


def test_a_pi_review_runs_daydreams_pi_backend_with_the_slots_model_and_only_its_key(review_case, monkeypatch):
    from daydream import runner
    case = review_case
    (case.inputs / 'case.json').write_text(json.dumps({'format': 'aacr', 'repository': str(case.repo),
        'findings': str(case.artifacts / 'findings.json'), 'reviewer': dict(PI, effort='high'),
        'reviewer_credential': 'OPENROUTER_API_KEY'}))
    monkeypatch.setenv('OPENROUTER_API_KEY', 'synthetic-openrouter-key')
    monkeypatch.setenv('OPENAI_API_KEY', 'must-not-reach-pi')
    monkeypatch.setenv('PI_PROVIDER', 'nous')
    seen = {}
    async def inference(config, *, review_result_handler, execution):
        child = execution.backend.child_environment()
        seen.update(backend=config.backend, model=config.model, effort=config.reasoning_effort,
                    backends=sorted(execution.backends), provider=execution.backend.pi_provider,
                    key=child.get('OPENROUTER_API_KEY'), openai='OPENAI_API_KEY' in child, codex='CODEX_HOME' in child,
                    agent_dir=sorted(Path(child['PI_CODING_AGENT_DIR']).iterdir()),
                    quiet={name: child.get(name) for name in entrypoint.PI_QUIET})
        stage = Path(config.dump_artifacts)
        await record_evidence(stage)
        review_result_handler(finalized(case, []))
        return 0
    monkeypatch.setattr(runner, 'run', inference)
    assert run_case(case) == 0
    # Every phase gets the slot's model, since Daydream has no per-phase table on Pi; the slot, not
    # the operator's PI_PROVIDER, picks the provider, and Pi's agent folder starts empty.
    assert seen == dict(backend='pi', model='deepseek/deepseek-v4.1-flash-1017', effort='high', backends=['pi'],
                        provider='openrouter', key='synthetic-openrouter-key', openai=False, codex=False,
                        agent_dir=[], quiet=entrypoint.PI_QUIET)
    proof = (case.artifacts / 'daydream/execution.json').read_text()
    record = json.loads(proof)
    assert record['reviewer'] == dict(PI, effort='high', system1='off') and record['status'] == 'completed_empty'
    assert record['resolved_configuration']['backend'] == 'pi'
    assert record['resolved_configuration']['pi_provider'] == 'openrouter'
    # The key reaches Pi alone: no artifact or log holds it.
    for path in [*case.artifacts.rglob('*'), *case.logs.rglob('*')]:
        assert not path.is_file() or b'synthetic-openrouter-key' not in path.read_bytes(), path


@pytest.mark.parametrize('system1, flags', [
    ('off', dict(enabled=False, skip_non_behavioral=False, fast_reject_claims=False, gate_cross_assignment=False)),
    ('base', dict(enabled=True, skip_non_behavioral=False, fast_reject_claims=False, gate_cross_assignment=False)),
    ('all', dict(enabled=True, skip_non_behavioral=True, fast_reject_claims=True, gate_cross_assignment=True))])
def test_the_reviewer_slots_system1_is_what_daydream_reads_with_its_openrouter_key(review_case, monkeypatch,
                                                                                    system1, flags):
    from daydream import runner
    from daydream.system1 import System1Config
    case = review_case
    (case.inputs / 'case.json').write_text(json.dumps({'format': 'aacr', 'repository': str(case.repo),
        'findings': str(case.artifacts / 'findings.json'), 'reviewer': dict(PI, system1=system1),
        'reviewer_credential': 'OPENROUTER_API_KEY'}))
    monkeypatch.setenv('OPENROUTER_API_KEY', 'synthetic-openrouter-key')
    # An operator's own System 1 flags never reach the review, and the slot's leave with it.
    monkeypatch.setenv('DAYDREAM_SYSTEM1_FAST_REJECT_CLAIMS', '1')
    monkeypatch.delenv('DAYDREAM_SYSTEM1_ENABLED', raising=False)
    seen = {}
    async def inference(config, *, review_result_handler, execution):
        # Outside a hosted review Daydream builds System 1 from the process environment.
        read = System1Config.from_environment()
        seen.update({name: getattr(read, name) for name in flags}, key=read.api_key)
        await record_evidence(Path(config.dump_artifacts))
        review_result_handler(finalized(case, []))
        return 0
    monkeypatch.setattr(runner, 'run', inference)
    assert run_case(case) == 0
    assert seen == dict(flags, key='synthetic-openrouter-key' if system1 != 'off' else None)
    # The trial's own record says which System 1 setting it ran.
    assert json.loads((case.artifacts / 'daydream/execution.json').read_text())['reviewer']['system1'] == system1
    assert 'DAYDREAM_SYSTEM1_ENABLED' not in os.environ
    for path in [*case.artifacts.rglob('*'), *case.logs.rglob('*')]:
        assert not path.is_file() or b'synthetic-openrouter-key' not in path.read_bytes(), path


def test_a_pi_review_without_its_key_never_starts(review_case, monkeypatch):
    from daydream import runner
    case = review_case
    (case.inputs / 'case.json').write_text(json.dumps({'format': 'aacr', 'repository': str(case.repo),
        'findings': str(case.artifacts / 'findings.json'), 'reviewer': PI, 'reviewer_credential': 'OPENROUTER_API_KEY'}))
    monkeypatch.delenv('OPENROUTER_API_KEY', raising=False)
    monkeypatch.setattr(runner, 'run', lambda *args, **kwargs: pytest.fail('must not start'))
    assert run_case(case) == 1
    record = json.loads((case.artifacts / 'daydream/execution.json').read_text())
    assert any('needs OPENROUTER_API_KEY' in line for line in record['diagnostics'])
    (case.artifacts / 'daydream/execution.json').unlink()
    (case.inputs / 'case.json').write_text(json.dumps({'format': 'aacr', 'repository': str(case.repo),
        'findings': str(case.artifacts / 'findings.json'), 'reviewer': PI, 'reviewer_credential': None}))
    monkeypatch.setenv('OPENROUTER_API_KEY', 'synthetic-openrouter-key')
    assert run_case(case) == 1
    record = json.loads((case.artifacts / 'daydream/execution.json').read_text())
    assert any('names no key variable for the Pi reviewer' in line for line in record['diagnostics'])


@pytest.mark.parametrize('mismatch', ['stale', 'head', 'patch', 'request'])
def test_stale_or_mismatched_inputs_never_invoke_reviewer(review_case, monkeypatch, mismatch):
    from daydream import runner
    case = review_case
    if mismatch == 'stale':
        (case.artifacts / 'findings.json').write_text('{"review_output": []}')
    elif mismatch == 'head':
        case.checkout.head = case.comparison['base_sha']
    elif mismatch == 'patch':
        (case.inputs / 'diff.patch').write_text('a different patch')
    else:
        (case.artifacts / 'daydream/request.json').write_text(json.dumps({'invocation_id': str(uuid.uuid4())}))
    async def unexpected(*args, **kwargs):
        pytest.fail('reviewer must not run for an invalid invocation')
    monkeypatch.setattr(runner, 'run', unexpected)
    assert run_case(case) != 0


def test_sigterm_waits_for_finalization_and_flushes_partial_recorders(monkeypatch):
    import anyio
    from daydream import trajectory
    observed, options = [], {}
    async def review(**kwargs):
        options.update(kwargs)
        try:
            await anyio.sleep_forever()
        finally:
            observed.append('finalized')
    monkeypatch.setattr(entrypoint, 'review_once', review)
    monkeypatch.setattr(trajectory, 'flush_active_signal_recorders', lambda: observed.append('flushed'))
    async def run():
        asyncio.get_running_loop().call_soon(os.kill, os.getpid(), signal.SIGTERM)
        return await entrypoint._main(str(uuid.uuid4()), True)
    assert asyncio.run(run()) == 130
    assert observed == ['flushed', 'finalized']
    # The reviewer's options reach that review, and reach it from the module's command line.
    assert options['capture_data'] is True
    monkeypatch.setattr(sys, 'argv', ['entrypoint', '--invocation', 'issued', '--capture-data'])
    monkeypatch.setattr(asyncio, 'run', lambda main: (dict(main.cr_frame.f_locals), main.close())[0])
    with pytest.raises(SystemExit) as exited:
        runpy.run_path(entrypoint.__file__, run_name='__main__')
    assert exited.value.code == {'invocation': 'issued', 'capture_data': True}


def test_reviewbench_format_sends_line_findings_and_counts_file_level_ones(review_case, monkeypatch):
    from daydream import runner
    case = review_case
    codex_home = os.environ.get('CODEX_HOME')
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
    async def inference(config, *, review_result_handler, execution):
        assert config.frozen_author_description.head_sha == HEAD
        assert config.frozen_author_description.description == 'Title\n\nBody'
        await record_evidence(Path(config.dump_artifacts))
        review_result_handler(finalized(case, items))
        return 0
    monkeypatch.setenv('OPENAI_API_KEY', 'must-not-reach-codex')
    monkeypatch.setattr(runner, 'run', inference)
    assert run_case(case) == 0
    assert json.loads(output.read_text()) == {'pr': pr, 'agent': 'daydream', 'findings': [
        {'producer': 'daydream', 'file': 'file.php', 'start_line': 3, 'end_line': 3,
         'message': 'Off by one\n\nSkips the last row\n\n**Trigger:** Trigger'}]}
    proof = json.loads((case.artifacts / 'daydream/execution.json').read_text())
    # A finding without a line in the head is left out and counted.
    assert proof['status'] == 'complete'
    assert (proof['omitted_findings'], len(proof['retained_findings'])) == (1, 2)
    # The review's own CODEX_HOME doesn't outlive it.
    assert os.environ.get('CODEX_HOME') == codex_home
    assert len(proof['resolved_configuration']['review_profile']['digest']) == 64


def test_freeze_comparison_pins_the_bytes_daydream_reviews(tmp_path, monkeypatch, real_git):
    from daydream.git_ops.captured_source import capture_source
    # Daydream refuses inherited Git configuration variables, so its reads shut out only the
    # operator's attributes and global configuration; the fixture's own Git sees neither config.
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
    # Daydream reviews the checkout's bytes, which now hold only the pull request's change.
    captured = capture_source(repo, tmp_path / 'capture', base_sha=base, head_sha=head, local=True)
    assert captured.files == ('file.cs',)
    assert captured.diff == (inputs / 'diff.patch').read_text()
    # Rewriting the line endings still changes the pinned comparison.
    (repo / 'App.sln').write_bytes(b'Project\r\nEndProject\r\n')
    assert entrypoint._comparison(repo, base)[0] != comparison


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
