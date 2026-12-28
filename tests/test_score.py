"""Scoring through AACR's real builder, scorer and summary functions."""
import asyncio
from contextlib import nullcontext
import hashlib
import json
from pathlib import Path
import shutil
import time
from types import SimpleNamespace
import uuid

import pytest
import yaml

from harbor.models.agent.context import AgentContext
from harbor.models.task.config import TaskOS
from harbor.models.task.task import Task
from harbor.models.trial.config import VerifierConfig
from harbor.models.trial.paths import TrialPaths
from harbor.verifier.factory import VerifierFactory

from benchmarks.aacr import score


class JudgeTransport:
    """Only the completion transport is replaced; matching remains AACR code."""
    def __init__(self, *responses):
        self.responses = iter(responses)
        self.requests = []
        self.failures = []
        self.chat = self.completions = self

    async def create(self, **request):
        self.requests.append(request)
        response = next(self.responses)
        if isinstance(response, Exception):
            raise response
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=response))])


def fixture(tmp_path, findings, references=2):
    instance = tmp_path / 'instance.jsonl'
    instance.write_text(json.dumps({
        'instance_id': 'owner__repo@abcdef0', 'repo': 'owner/repo',
        'base_commit': 'a' * 40, 'head_commit': 'b' * 40,
        'reference_comments': [
            {'path': 'src/file.php', 'text': f'Concern {i}', 'start_line': None, 'end_line': None}
            for i in range(references)
        ],
    }) + '\n')
    path = tmp_path / 'findings.json'
    path.write_text(json.dumps({'review_output': findings}))
    return instance, path, tmp_path / 'evidence'


def finding(file='src/file.php'):
    return {'file': file, 'start_line': None, 'end_line': None,
            'summary': 'A concern', 'description': 'Details of the failure'}


def run(paths, client, **options):
    return asyncio.run(score.score_case(*paths, client=client, **options))


def refused(paths, client, cause, **options):
    """The review is refused for ``cause`` and leaves a failed diagnostic, never a reward."""
    with pytest.raises(score.VerificationError) as error:
        run(paths, client, **options)
    assert cause in str(error.value.__cause__)
    assert not (paths[2] / 'reward.json').exists()
    diagnostic = json.loads((paths[2] / 'diagnostic.json').read_text())
    assert diagnostic['status'] == 'failed'
    return diagnostic


def test_duplicate_hit_and_one_to_many_keep_both_distinct_counts(tmp_path):
    paths = fixture(tmp_path, [finding(), finding(), finding('other.php')], references=3)
    responses = ['Reason ' * 120 + '\n[1, 2]', 'Duplicate coverage\n[1, 2]']  # none for a different file
    result = run(paths, JudgeTransport(*responses))
    assert [r['hit_new_gt'] for r in result['eval_res'][0]['generated_comments']] == [True, False, False]
    # One of three findings hit something new and two of three references are covered: 2 * .333 * .667 / 1.
    assert json.loads((paths[2] / 'reward.json').read_text()) == {
        'expected_notes': 3, 'generated_notes': 3, 'matched_generated_notes': 1, 'matched_file_semantic_notes': 2,
        'file_semantic_match_rate': .333, 'file_semantic_recall_rate': .667, 'balanced_score': .444}
    # AACR truncates the judge's reasons; the evidence keeps every response whole.
    assert [entry['response'] for entry in json.loads((paths[2] / 'verdicts.json').read_text())] == responses


def test_normalized_files_and_final_recognized_verdict_use_upstream_parser(tmp_path):
    paths = fixture(tmp_path, [finding('src\\file.php')])
    result = run(paths, JudgeTransport('Draft [1,], final coverage:\n[1, 2]'))
    assert result['summary']['balanced_score'] == 1


def test_the_judge_slots_model_is_the_one_asked(tmp_path):
    client = JudgeTransport('[1]')
    run(fixture(tmp_path, [finding()]), client, judge_slot={'model': 'another-judge'})
    assert [request['model'] for request in client.requests] == ['another-judge']


@pytest.mark.parametrize('findings,responses', [([], []), ([finding()], ['No shared concern\n[]'])])
def test_completed_empty_review_and_valid_nonmatch_are_scored(tmp_path, findings, responses):
    paths = fixture(tmp_path, findings)
    run(paths, JudgeTransport(*responses))
    reward = json.loads((paths[2] / 'reward.json').read_text())
    assert (reward['generated_notes'], reward['expected_notes'], reward['balanced_score']) == (len(findings), 2, 0)


@pytest.mark.parametrize('response,failure', [
    ('No verdict here', {'category': 'verdict', 'error_type': 'VerificationError'}),
    ('Invalid array [1,]', {'category': 'verdict', 'error_type': 'JSONDecodeError'}),
    (None, {'category': 'verdict', 'error_type': 'VerificationError'}),
    (RuntimeError('authentication failed'), {'category': 'judge_call', 'error_type': 'RuntimeError'}),
])
def test_judge_failures_aacr_swallows_leave_diagnostics_without_reward(tmp_path, response, failure):
    diagnostic = refused(fixture(tmp_path, [finding()]), JudgeTransport(response), 'Judge failed')
    assert diagnostic['failures'] == [failure]


@pytest.mark.parametrize('payload,cause', [
    (None, 'No such file'),
    ([], 'review_output array'), ({}, 'review_output array'),
    ({'review_output': [{}]}, 'requires file context'),
    ({'review_output': [dict(finding(), file=' ')]}, 'requires file context'),
    ({'review_output': [dict(finding(), start_line=0)]}, 'Line anchors'),
    ({'review_output': [dict(finding(), description=4)]}, 'must be a string'),
    # AACR would drop it without counting it against precision.
    ({'review_output': [dict(finding(), summary='', description=' ')]}, 'requires text'),
])
def test_missing_or_invalid_findings_fail_before_scoring(tmp_path, payload, cause):
    paths = fixture(tmp_path, [])
    paths[1].unlink()
    if payload is not None:
        paths[1].write_text(json.dumps(payload))
    refused(paths, JudgeTransport(), cause)


def test_verdict_evidence_write_failure_withholds_reward(tmp_path):
    paths = fixture(tmp_path, [finding()], references=1)
    (paths[2] / 'verdicts.json').mkdir(parents=True)
    diagnostic = refused(paths, JudgeTransport('Matched\n[1]'), 'Judge failed')
    assert [failure['category'] for failure in diagnostic['failures']] == ['evidence_write']


def test_upstream_missing_case_cannot_publish_reward(tmp_path, monkeypatch):
    from benchmarks.aacr.upstream import evaluate
    monkeypatch.setattr(evaluate, 'load_target_comments', lambda *args: None)
    refused(fixture(tmp_path, []), JudgeTransport(), 'not evaluated exactly once')


def test_transport_sticky_failure_is_checked_even_with_valid_verdict(tmp_path):
    client = JudgeTransport('[1]')
    client.failures.append({'category': 'transport'})
    refused(fixture(tmp_path, [finding()]), client, 'Judge failed')


def test_failed_reverification_removes_prior_rewards(tmp_path):
    paths = fixture(tmp_path, [])
    run(paths, JudgeTransport())
    assert (paths[2] / 'reward.json').is_file()
    (paths[2] / 'reward.txt').write_text('1')
    paths[1].unlink()
    refused(paths, JudgeTransport(), 'No such file')
    assert not (paths[2] / 'reward.txt').exists()


def daydream_artifacts(tmp_path, findings):
    """Daydream's completion evidence for one review: its result file, execution record and receipts."""
    paths = fixture(tmp_path, findings)
    proof = tmp_path / 'daydream'
    proof.mkdir()
    invocation = str(uuid.uuid4())
    comparison = {'base_sha': 'a' * 40, 'head_sha': 'b' * 40, 'merge_base_sha': 'a' * 40, 'patch_sha256': 'c' * 64}
    result = {'schema_version': 'daydream.review-result.v1', 'state': 'complete', 'exit_code': 0,
              'daydream_version': '0.50.1', 'session_id': str(uuid.uuid4()), 'evidence': 'complete',
              'analyzed': {**{key: comparison[key] for key in ('base_sha', 'head_sha', 'merge_base_sha')},
                           'diff_key': 'd' * 64, 'source_id': None},
              'reason_codes': []}
    execution = {
        'schema_version': 3, 'invocation_id': invocation,
        'status': 'complete' if findings else 'completed_empty', 'exit_code': 0, 'result': result,
        'analyzed_comparison': comparison, 'post_comparison': comparison, 'usage': {}, 'retained_findings': findings,
        'command': ['daydream', 'review'], 'build': {}, 'diagnostics': [], 'elapsed_seconds': 1,
        'findings_sha256': hashlib.sha256(paths[1].read_bytes()).hexdigest(),
    }
    for name, value in {
        'request.json': {'invocation_id': invocation},
        'host-receipt.json': {'invocation_id': invocation, 'status': 'succeeded', 'return_code': 0},
        'execution.json': execution,
    }.items():
        (proof / name).write_text(json.dumps(value))
    expected = tmp_path / 'comparison.json'
    expected.write_text(json.dumps(comparison))
    host_receipt = tmp_path / 'verifier-host-receipt.json'
    host_receipt.write_bytes((proof / 'host-receipt.json').read_bytes())
    return paths, proof, expected, host_receipt


def completion(proof, expected, host_receipt):
    return dict(daydream_proof=proof, comparison_path=expected, host_receipt_path=host_receipt)


@pytest.mark.parametrize('findings,responses', [([], []), ([finding()], ['One agreement\n[1]'])])
def test_daydream_completed_review_with_its_process_proof_is_scored(tmp_path, findings, responses):
    paths, *evidence = daydream_artifacts(tmp_path, findings)
    result = run(paths, JudgeTransport(*responses), **completion(*evidence))
    assert result['summary']['matched_generated_notes'] == len(findings)
    assert (paths[2] / 'reward.json').is_file()


UNFINISHED = 'did not finish successfully'
UNTRUSTED = 'host receipt is missing or differs'
STALE = 'stale or mismatched'
OTHER_CASE = 'expected comparison does not match the review case'
OTHER_COMPARISON = 'comparison or finalized findings differ'
INCOMPLETE = 'did not complete the expected comparison'


@pytest.mark.parametrize('files,field,value,cause', [
    # The sandbox's receipt and the host's own copy disagree, whichever one says it succeeded.
    ('sandbox', 'status', 'failed', UNTRUSTED), ('host', 'status', 'cancelled', UNTRUSTED),
    ('host', 'return_code', 1, UNTRUSTED), ('host', 'invocation_id', str(uuid.UUID(int=1)), UNTRUSTED),
    # They agree that the process failed or belonged to another invocation.
    ('sandbox host', 'status', 'cancelled', UNFINISHED), ('sandbox host', 'return_code', 1, UNFINISHED),
    ('sandbox host', 'invocation_id', str(uuid.UUID(int=1)), STALE),
    ('request', 'invocation_id', str(uuid.UUID(int=1)), STALE),
    ('execution', 'invocation_id', str(uuid.UUID(int=1)), STALE),
    ('execution', 'schema_version', 2, UNFINISHED), ('execution', 'exit_code', 1, UNFINISHED),
    ('execution', 'status', 'incomplete', UNFINISHED), ('execution', 'status', 'completed_empty', UNFINISHED),
    ('execution', 'findings_sha256', '0' * 64, OTHER_COMPARISON),
    ('execution', 'analyzed_comparison.merge_base_sha', 'e' * 40, OTHER_COMPARISON),
    ('execution', 'post_comparison.head_sha', 'e' * 40, OTHER_COMPARISON),
    ('execution', 'result', None, INCOMPLETE), ('execution', 'result.state', 'incomplete', INCOMPLETE),
    # A complete result of another schema version is refused as surely as an unfinished one.
    ('execution', 'result.schema_version', 'daydream.review-result.v2', INCOMPLETE),
    ('execution', 'result.analyzed.base_sha', 'e' * 40, INCOMPLETE),
    ('execution', 'result.analyzed.head_sha', 'e' * 40, INCOMPLETE),
    ('execution', 'result.analyzed.merge_base_sha', 'e' * 40, INCOMPLETE),
    ('expected', 'base_sha', 'e' * 40, OTHER_CASE), ('expected', 'head_sha', 'e' * 40, OTHER_CASE),
])
def test_daydream_failed_partial_stale_or_mismatched_evidence_fails_before_judging(
        tmp_path, files, field, value, cause):
    paths, proof, expected, host_receipt = daydream_artifacts(tmp_path, [finding()])
    locations = {'sandbox': proof / 'host-receipt.json', 'host': host_receipt, 'request': proof / 'request.json',
                 'execution': proof / 'execution.json', 'expected': expected}
    for path in (locations[name] for name in files.split()):
        document = json.loads(path.read_text())
        *parents, key = field.split('.')
        target = document
        for parent in parents:
            target = target[parent]
        target[key] = value
        path.write_text(json.dumps(document))
    client = JudgeTransport('[1]')
    refused(paths, client, cause, **completion(proof, expected, host_receipt))
    assert not client.requests


@pytest.mark.parametrize('missing', ['daydream/request.json', 'daydream/host-receipt.json', 'daydream/execution.json',
                                     'comparison.json', 'verifier-host-receipt.json'])
def test_daydream_missing_proof_fails_before_judging(tmp_path, missing):
    paths, *evidence = daydream_artifacts(tmp_path, [finding()])
    (tmp_path / missing).unlink()
    client = JudgeTransport('[1]')
    refused(paths, client, missing, **completion(*evidence))
    assert not client.requests


@pytest.mark.parametrize('missing', ['daydream_proof', 'comparison_path', 'host_receipt_path'])
def test_daydream_completion_options_cannot_silently_select_oracle_boundary(tmp_path, missing):
    paths, *evidence = daydream_artifacts(tmp_path, [])
    refused(paths, JudgeTransport(), 'Daydream requires completion proof',
            **{**completion(*evidence), missing: None})


def test_the_sandboxs_own_receipt_cannot_stand_in_for_the_hosts(tmp_path):
    paths, proof, expected, _ = daydream_artifacts(tmp_path, [])
    refused(paths, JudgeTransport(), UNTRUSTED, **completion(proof, expected, proof / 'host-receipt.json'))


@pytest.mark.parametrize('outcome,cause', [
    ('timeout', 'host invocation did not finish successfully'), ('missing', 'daydream-receipt.json'),
    ('shared_agent', 'separate verifier environment'), ('shared_artifacts', 'separate verifier environment'),
    ('wrong_image', 'separate verifier environment'),
    ('judge_failure', 'No reward file'), ('scored', None),
])
def test_verifier_trusts_host_receipt_over_forged_sandbox_logs(tmp_path, monkeypatch, outcome, cause):
    """Agent.run, then the configured verifier, then the real scorer, with forged sandbox logs."""
    from benchmarks.aacr import convert
    from benchmarks.daydream.agent import DaydreamAgent
    from benchmarks.pi import verifier as judge_verifier

    paths, proof, expected, _ = daydream_artifacts(tmp_path, [finding()])
    trial = TrialPaths(tmp_path / 'trial')
    trial.mkdir()
    paths = (paths[0], paths[1], trial.verifier_dir)
    task_dir = tmp_path / 'task'
    convert.render_task({'githubPrUrl': convert.PR_URL, 'project_main_language': 'PHP',
        'source_commit': convert.BASE, 'target_commit': convert.HEAD,
        'comments': [{'path': 'file.php', 'note': 'reference'}]}, task_dir)
    task = Task(task_dir)

    class ReviewerEnvironment:
        def is_path_mounted(self, environment_path, host_path):
            return environment_path == '/logs/agent' and host_path == trial.agent_dir
        async def upload_file(self, source_path, target_path):
            shutil.copyfile(source_path, proof / Path(target_path).name)
        async def download_file(self, source_path, target_path):
            shutil.copyfile(proof / 'execution.json', target_path)
        async def exec(self, command, **kwargs):
            if outcome == 'timeout' and '-m benchmarks.daydream.entrypoint' in command:
                await asyncio.Event().wait()
            return SimpleNamespace(return_code=0)

    async def review():
        agent = DaydreamAgent(logs_dir=trial.agent_dir)
        await asyncio.wait_for(agent.run('review', ReviewerEnvironment(), AgentContext()),
                               timeout=0.01 if outcome == 'timeout' else 5)
    with pytest.raises(TimeoutError) if outcome == 'timeout' else nullcontext():
        asyncio.run(review())

    # A leftover reviewer process forges a success in both places it can write, and
    # leaves a forged reward in the reviewer-writable verifier log mount.
    invocation = json.loads((proof / 'request.json').read_text())['invocation_id']
    forged = {'invocation_id': invocation, 'status': 'succeeded', 'return_code': 0}
    (proof / 'host-receipt.json').write_text(json.dumps(forged))
    # This one differs from the host's receipt, so a verifier that passed it on couldn't score.
    (trial.agent_dir / 'host-receipt.json').write_text(json.dumps(dict(forged, invocation_id=str(uuid.uuid4()))))
    execution = json.loads((proof / 'execution.json').read_text())
    (proof / 'execution.json').write_text(json.dumps(dict(execution, invocation_id=invocation)))
    trial.reward_json_path.write_text('{"balanced_score": 1.0}')
    trial.reward_text_path.write_text('1')
    if outcome == 'missing':
        (trial.trial_dir / 'daydream-receipt.json').unlink()

    pi_home = tmp_path / 'pi-agent'
    pi_home.mkdir()
    (pi_home / 'auth.json').write_text(json.dumps({'openai': {'type': 'oauth', 'access': 'a',
        'refresh': 'r', 'accountId': 'account', 'expires': (time.time() + 3600) * 1000}}))
    monkeypatch.setenv('JUDGE_PI_AUTH_DIR', str(pi_home))
    async def fresh_login(auth_path, min_validity_ms):
        pass
    monkeypatch.setattr(judge_verifier, 'refresh_host_login', fresh_login)

    class VerifierEnvironment:
        os = TaskOS.LINUX
        environment_dir = task.paths.environment_dir if outcome == 'wrong_image' else task.paths.tests_dir
        receipt = tmp_path / 'isolated-verifier-receipt.json'
        judge_login = False
        def is_path_mounted(self, environment_path, host_path):
            return ((str(environment_path) == '/logs/verifier' and host_path == trial.verifier_dir)
                or (outcome == 'shared_agent' and str(environment_path) == '/logs/agent'
                    and host_path == trial.agent_dir)
                or (outcome == 'shared_artifacts' and str(environment_path) == '/logs/artifacts'
                    and host_path == trial.artifacts_dir / 'logs/artifacts'))
        async def upload_file(self, source_path, target_path):
            if target_path == '/run/judge-pi/auth.json':
                self.judge_login = True
            else:
                assert target_path == '/tmp/daydream-host-receipt.json'
                shutil.copyfile(source_path, self.receipt)
        async def upload_dir(self, source_dir, target_dir):
            pass
        async def exec(self, command, **kwargs):
            if '/tests/test.sh' in command and not command.startswith('chmod'):
                response = RuntimeError('judge authentication failed') if outcome == 'judge_failure' else 'Match\n[1]'
                try:
                    await score.score_case(*paths, client=JudgeTransport(response),
                                           **completion(proof, expected, self.receipt))
                except score.VerificationError as error:
                    # Exit like the real test.sh.
                    return SimpleNamespace(return_code=1, stdout='', stderr=str(error))
            return SimpleNamespace(return_code=0, stdout='', stderr='')

    config = yaml.safe_load((Path(__file__).resolve().parents[1] / 'experiments/aacr-baseline.yaml').read_text())
    environment = VerifierEnvironment()
    verifier = VerifierFactory.create_verifier_from_config(VerifierConfig(**config['verifier']),
        task=task, trial_paths=trial, environment=environment)
    if outcome == 'scored':
        # One of two references covered by the only finding: 2 * 1 * .5 / 1.5.
        assert asyncio.run(verifier.verify()).rewards['balanced_score'] == .667
    else:
        with pytest.raises((RuntimeError, FileNotFoundError), match=cause):
            asyncio.run(verifier.verify())
        assert not trial.reward_json_path.exists()
        assert not trial.reward_text_path.exists()
    # A rejected host receipt stops the trial before the judge gets a login.
    assert environment.judge_login is (outcome in {'judge_failure', 'scored'})


@pytest.mark.parametrize('written', [None, '{not json'])
def test_an_unreadable_judge_slot_fails_through_the_diagnostic_before_judging(tmp_path, written):
    slot = tmp_path / 'judge.json'
    if written is not None:
        slot.write_text(written)
    client = JudgeTransport('[1]')
    diagnostic = refused(fixture(tmp_path, [finding()]), client, 'Unreadable judge slot', judge_slot=slot)
    assert diagnostic['stage'] == 'judge_slot' and not client.requests
