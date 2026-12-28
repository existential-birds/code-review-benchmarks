"""The judge gets only a host-refreshed copy of its Pi login, or scoring never starts."""
import asyncio
import json
from pathlib import Path
import shutil
import tempfile
import threading
import time
from types import SimpleNamespace

import pytest

from benchmarks.daydream.verifier import HOST_RECEIPT, CompletedReviewVerifier, DaydreamVerifier
from benchmarks.pi import verifier as judge_verifier
from harbor.verifier.verifier import Verifier

HOUR_MS = 3600 * 1000


def login(expires_ms, **extra):
    return {'openai': {'type': 'oauth', 'access': 'old-access', 'refresh': 'old-refresh',
                             'accountId': 'account', 'expires': expires_ms}, **extra}


class Environment:
    def __init__(self):
        self.calls = []
        self.uploads = {}
        self.login_folder_exists = False

    async def exec(self, command, **kwargs):
        self.calls.append(('exec', command, kwargs.get('user')))
        failed = command.startswith('mkdir') and self.login_folder_exists
        return SimpleNamespace(return_code=1 if failed else 0, stdout='', stderr='')

    async def upload_file(self, source_path, target_path):
        source = Path(source_path)
        self.calls.append(('upload', target_path))
        self.uploads[target_path] = (json.loads(source.read_text()), source.stat().st_mode & 0o777, source)


@pytest.fixture
def judge(tmp_path, monkeypatch):
    """A verifier over a real host login folder, recording when Harbor's own verification runs."""
    home = tmp_path / 'pi-agent'
    home.mkdir()
    (home / 'auth.json').write_text(json.dumps(login(int(time.time() * 1000) - 1000,
        anthropic={'type': 'oauth', 'access': 'other-provider', 'refresh': 'r', 'expires': 1})))
    monkeypatch.setenv('JUDGE_PI_AUTH_DIR', str(home))
    scratch = tmp_path / 'host-tmp'
    scratch.mkdir()
    monkeypatch.setattr(tempfile, 'tempdir', str(scratch))
    environment = Environment()
    async def harbor_verify(self):
        environment.calls.append(('harbor-verify',))
        return 'scored'
    monkeypatch.setattr(Verifier, 'verify', harbor_verify)
    refreshes = []
    async def refresh(auth_path, min_validity_ms):
        refreshes.append((auth_path, min_validity_ms))
        data = json.loads(auth_path.read_text())
        data['openai'].update(access='new-access', refresh='new-refresh',
                                    expires=int(time.time() * 1000) + 10 * HOUR_MS)
        auth_path.write_text(json.dumps(data))
    monkeypatch.setattr(judge_verifier, 'refresh_host_login', refresh)
    verifier = judge_verifier.PiJudgeVerifier(task=None, trial_paths=None, environment=environment)
    return SimpleNamespace(home=home, environment=environment, refreshes=refreshes, verifier=verifier,
                           scratch=scratch)


def test_uploads_only_the_refreshed_openai_access_before_scoring(judge):
    verifier = judge_verifier.PiJudgeVerifier(task=None, trial_paths=None, environment=judge.environment,
                                              min_judge_validity_sec='2400')
    assert asyncio.run(verifier.verify()) == 'scored'
    assert judge.refreshes == [(judge.home / 'auth.json', 40 * 60 * 1000)]
    assert judge.environment.calls == [('exec', 'mkdir -m 700 /run/judge-pi', 'root'),
                                       ('upload', '/run/judge-pi/auth.json'), ('harbor-verify',)]
    uploaded, mode, source = judge.environment.uploads['/run/judge-pi/auth.json']
    host = json.loads((judge.home / 'auth.json').read_text())['openai']
    assert host['refresh'] == 'new-refresh'
    # Without a refresh token the container can't rotate the host login.
    assert uploaded == {'openai': dict(host, refresh='')}
    assert mode == 0o600
    assert source.parent == judge.scratch
    assert list(judge.scratch.iterdir()) == []


@pytest.mark.parametrize('failure,message', [
    ('refresh-fails', r'refresh failed \(authentication\)'),
    ('still-short', 'too little validity left'),
    ('api-key', r'no openai \(ChatGPT subscription\) login'),
    ('no-variable', 'Set JUDGE_PI_AUTH_DIR'),
    ('no-login', 'No Pi login found'),
    ('old-task-mount', 'judge container already has /run/judge-pi'),
])
def test_any_login_failure_stops_the_trial_before_scoring(judge, monkeypatch, failure, message):
    async def refresh(auth_path, min_validity_ms):
        judge.refreshes.append((auth_path, min_validity_ms))
        if failure == 'refresh-fails':
            raise judge_verifier.JudgeLoginError('Host Pi login refresh failed (authentication)')
        auth_path.write_text(json.dumps({'openai': {'type': 'api_key', 'key': 'k'}} if failure == 'api-key'
                                        else login(int(time.time() * 1000) + 10 * 60 * 1000)))
    if failure in ('refresh-fails', 'still-short', 'api-key'):
        monkeypatch.setattr(judge_verifier, 'refresh_host_login', refresh)
    elif failure == 'no-variable':
        monkeypatch.delenv('JUDGE_PI_AUTH_DIR')
    elif failure == 'no-login':
        monkeypatch.setenv('JUDGE_PI_AUTH_DIR', str(judge.home.parent / 'missing'))
    else:
        # An old task's compose file mounts the host login at /run/judge-pi.
        judge.environment.login_folder_exists = True
    with pytest.raises(judge_verifier.JudgeLoginError, match=message):
        asyncio.run(judge.verifier.verify())
    assert judge.environment.calls == ([('exec', 'mkdir -m 700 /run/judge-pi', 'root')]
                                       if failure == 'old-task-mount' else [])
    # Pi would create an empty login where there is none, so it is never asked to refresh one.
    assert len(judge.refreshes) == (failure not in ('no-variable', 'no-login'))


@pytest.mark.skipif(shutil.which('node') is None
                    or not (judge_verifier.PACKAGE / 'node_modules/@earendil-works/pi-coding-agent').is_dir(),
                    reason='host refresh needs Node and the pinned Pi SDK in benchmarks/pi/node_modules')
def test_pinned_sdk_leaves_a_fresh_login_untouched_and_rejects_a_missing_one(tmp_path):
    auth_path = tmp_path / 'auth.json'
    auth_path.write_text(json.dumps(login(int(time.time() * 1000) + 10 * HOUR_MS)))
    before = auth_path.stat()
    asyncio.run(judge_verifier.refresh_host_login(auth_path, 30 * 60 * 1000))
    after = auth_path.stat()
    assert (after.st_ino, after.st_mtime_ns) == (before.st_ino, before.st_mtime_ns)
    auth_path.write_text(json.dumps({'anthropic': {'type': 'api_key', 'key': 'k'}}))
    with pytest.raises(judge_verifier.JudgeLoginError, match=r'\(authentication\)'):
        asyncio.run(judge_verifier.refresh_host_login(auth_path, 30 * 60 * 1000))


def test_waits_out_another_process_rewriting_the_login(tmp_path):
    # Pi rewrites auth.json in place (truncate, then write), so a read can land in between.
    auth_path = tmp_path / 'auth.json'
    auth_path.write_text('{"openai-co')
    writer = threading.Timer(0.1, auth_path.write_text, [json.dumps(login(5))])
    writer.start()
    try:
        assert judge_verifier.read_login(auth_path) == login(5)['openai']
    finally:
        writer.join()


def test_a_validity_longer_than_the_logins_tokens_is_refused():
    with pytest.raises(ValueError, match='min_judge_validity_sec can be at most'):
        judge_verifier.PiJudgeVerifier(task=None, trial_paths=None, environment=None,
                                       min_judge_validity_sec=judge_verifier.MAX_VALIDITY_SEC + 1)


@pytest.mark.parametrize('status', ['succeeded', 'failed'])
@pytest.mark.parametrize('verifier_class', [CompletedReviewVerifier, DaydreamVerifier])
@pytest.mark.parametrize('regraded', [False, True])
def test_only_a_completed_review_is_scored_and_only_the_pi_judge_gets_a_login(
        judge, tmp_path, status, verifier_class, regraded):
    trial = tmp_path / 'trial'
    trial.mkdir()
    reviewed = tmp_path / 'reviewed' if regraded else trial
    reviewed.mkdir(exist_ok=True)
    (trial / 'config.json').write_text(json.dumps({'source_trial': {'path': str(reviewed)} if regraded else None}))
    (reviewed / 'daydream-receipt.json').write_text(json.dumps({'status': status, 'return_code': 0}))
    rewards = [trial / 'reward.json', trial / 'reward.txt']
    for reward in rewards:
        reward.write_text('1')
    environment = judge.environment
    environment.environment_dir = tmp_path / 'tests'
    environment.is_path_mounted = lambda *mount: False
    verifier = verifier_class(
        task=SimpleNamespace(paths=SimpleNamespace(tests_dir=tmp_path / 'tests')), environment=environment,
        trial_paths=SimpleNamespace(trial_dir=trial, agent_dir=trial, artifacts_dir=trial,
                                    reward_json_path=rewards[0], reward_text_path=rewards[1]))
    if status == 'failed':
        with pytest.raises(RuntimeError, match='did not finish successfully'):
            asyncio.run(verifier.verify())
        assert environment.calls == [] and judge.refreshes == []
    else:
        assert asyncio.run(verifier.verify()) == 'scored'
        logins = [f'{judge_verifier.JUDGE_AUTH_DIR}/auth.json'] if verifier_class is DaydreamVerifier else []
        assert list(environment.uploads) == [HOST_RECEIPT, *logins]
        assert environment.calls[-1] == ('harbor-verify',)
    # Whatever the reviewer left as a reward is gone.
    assert not any(reward.exists() for reward in rewards)
