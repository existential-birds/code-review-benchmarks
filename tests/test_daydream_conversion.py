"""Generated Daydream task boundaries, using real task assets and a faked Git checkout."""
import hashlib
import json
import shlex
import sys
import tomllib

import pytest
import yaml

from benchmarks.aacr import convert, score
from benchmarks.daydream.verifier import HOST_RECEIPT
from benchmarks.pi.verifier import DEFAULT_MIN_VALIDITY_SEC
from fake_git import BASE, HEAD, PATCH, FakeCheckout
from loop import settings

CODEX = dict(harness='daydream', backend='codex', provider='openai', model='default', effort='default')


def daydream_case(tmp_path, monkeypatch, pr_url=convert.PR_URL, comments=()):
    """A rendered review case whose checkout Git would report at BASE..HEAD."""
    task = tmp_path / 'task'
    convert.render_task({'githubPrUrl': pr_url, 'project_main_language': 'PHP',
        'source_commit': convert.BASE, 'target_commit': convert.HEAD, 'comments': list(comments)}, task)
    repo = task / 'environment/repo'
    repo.mkdir()
    (repo / 'file.php').write_text('head\n')
    metadata = (task / 'task.toml').read_text().replace(convert.BASE, BASE).replace(convert.HEAD, HEAD)
    (task / 'task.toml').write_text(metadata)
    return task, FakeCheckout(repo).install(monkeypatch)


def scorer_inputs(task, monkeypatch):
    """What the task's test.sh has AACR's scorer read, besides the review case and its findings."""
    seen = {}
    async def score_case(*paths, **options):
        seen.update(options)
    monkeypatch.setattr(score, 'score_case', score_case)
    command = (task / 'tests/test.sh').read_text().replace('\\\n', ' ').split('benchmarks.aacr.score', 1)[1]
    monkeypatch.setattr(sys, 'argv', ['score', *shlex.split(command)])
    score.main()
    return {name: str(path) for name, path in seen.items()}


@pytest.mark.parametrize('pr_url', [convert.PR_URL, 'https://github.com/owner/project/pull/17'])
def test_daydream_task_freezes_runtime_comparison_and_keeps_oracle_separate(tmp_path, monkeypatch, pinned_wheel, pr_url):
    task, _ = daydream_case(tmp_path, monkeypatch, pr_url,
                            [{'path': 'file.php', 'note': 'verifier only annotation'}])
    convert.configure_daydream_task(task, reviewer=CODEX)
    case = task / 'environment/daydream-case'
    assert (case / 'diff.patch').read_text() == PATCH
    assert json.loads((case / 'comparison.json').read_text()) == dict(base_sha=BASE, head_sha=HEAD, merge_base_sha=BASE,
        patch_sha256=hashlib.sha256(PATCH.encode()).hexdigest())
    assert (task / 'tests/comparison.json').read_bytes() == (case / 'comparison.json').read_bytes()
    assert json.loads((case / 'case.json').read_text()) == {
        'format': 'aacr', 'repository': '/workspace/repo', 'findings': '/logs/artifacts/findings.json',
        'reviewer': CODEX, 'reviewer_credential': None}
    config = tomllib.loads((task / 'task.toml').read_text())
    # The template's limits are the Oracle's: a minute, without a network.
    assert config['agent']['timeout_sec'] >= 1800
    assert config['environment']['network_mode'] == 'public'
    assert config['task']['keywords'] == ['code-review', 'aacr', 'daydream']
    assert config['metadata']['daydream_wheel_sha256'] == hashlib.sha256(pinned_wheel.read_bytes()).hexdigest()
    assert 'daydream_candidate' not in config['metadata']
    # The default judge login outlasts the verifier's timeout plus Pi's five-minute refresh threshold.
    assert DEFAULT_MIN_VALIDITY_SEC >= config['verifier']['timeout_sec'] + 300
    # The reviewer sees only the host's Codex login file, and the judge's login is uploaded, never mounted.
    compose = yaml.safe_load((task / 'environment/docker-compose.yaml').read_text())
    assert compose['services']['main']['security_opt'] == ['seccomp=unconfined']
    assert compose['services']['main']['volumes'] == [{'type': 'bind',
        'source': '${REVIEWER_CODEX_AUTH_DIR:?set to your Codex login folder, usually ~/.codex}/auth.json',
        'target': '/run/reviewer-codex/auth.json', 'bind': {'create_host_path': False}}]
    assert not (task / 'tests/docker-compose.yaml').exists()
    # Only the verifier gets the reference annotations.
    holders = {path.relative_to(task).parts[0] for path in task.rglob('*')
               if path.is_file() and b'verifier only annotation' in path.read_bytes()}
    assert holders == {'tests'} and not (task / 'solution').exists()
    assert json.loads((task / 'tests/judge.json').read_text()) == settings.load()['judge']
    assert scorer_inputs(task, monkeypatch) == {
        'daydream_proof': '/logs/artifacts/daydream', 'comparison_path': '/tests/comparison.json',
        'host_receipt_path': HOST_RECEIPT, 'judge_slot': '/tests/judge.json'}
    # Each image's build folder holds everything its Dockerfile copies.
    for folder in (task / 'environment', task / 'tests'):
        copied = [line.split()[1] for line in (folder / 'Dockerfile').read_text().splitlines()
                  if line.startswith('COPY ') and '--from=' not in line]
        assert copied and [name for name in copied if not (folder / name).exists()] == []
    assert (task / 'environment/daydream-suite/benchmarks/daydream/entrypoint.py').is_file()


def test_a_pi_reviewer_task_mounts_no_codex_login(tmp_path, monkeypatch, pinned_wheel):
    task, _ = daydream_case(tmp_path, monkeypatch)
    convert.configure_daydream_task(task)
    case = json.loads((task / 'environment/daydream-case/case.json').read_text())
    assert case['reviewer'] == settings.load()['reviewer'] and case['reviewer_credential'] == 'OPENROUTER_API_KEY'
    assert not (task / 'environment/docker-compose.yaml').exists()
    assert tomllib.loads((task / 'task.toml').read_text())['metadata']['reviewer_backend'] == 'pi'


def test_candidate_task_installs_the_candidate_for_reviewer_and_verifier(tmp_path, monkeypatch, candidate_build):
    task, _ = daydream_case(tmp_path, monkeypatch)
    convert.configure_daydream_task(task, candidate_build)
    candidate = json.loads(candidate_build.read_text())
    wheel = (candidate_build.parent / candidate['wheel_name']).read_bytes()
    # The verifier imports Daydream too, so both images must hold the same build.
    assert (task / 'environment' / candidate['wheel_name']).read_bytes() == wheel
    assert (task / 'tests' / candidate['wheel_name']).read_bytes() == wheel
    baked = json.loads((task / 'environment/daydream-case/build.json').read_text())
    assert {key: baked[key] for key in candidate} == candidate
    assert (task / 'tests/build.json').read_bytes() == (task / 'environment/daydream-case/build.json').read_bytes()
    metadata = tomllib.loads((task / 'task.toml').read_text())['metadata']
    assert metadata['daydream_candidate'] is True and metadata['daydream_source_commit'] == 'c' * 40


def test_daydream_task_refuses_a_checkout_that_is_not_the_clean_pinned_head(tmp_path, monkeypatch, pinned_wheel):
    task, checkout = daydream_case(tmp_path, monkeypatch)
    for change in ('head', 'dirty'):
        if change == 'head':
            checkout.head = BASE
        else:
            checkout.head = HEAD
            (task / 'environment/repo/file.php').write_text('operator edit\n')
        with pytest.raises(ValueError, match='clean pinned head'):
            convert.configure_daydream_task(task)
        assert not (task / 'environment/daydream-case').exists()


@pytest.mark.parametrize('reviewer', ['plain', 'daydream'])
def test_review_image_materializes_lfs_before_copying_the_checkout(tmp_path, monkeypatch, pinned_wheel, reviewer):
    # The host checkout holds real LFS objects; the image needs LFS filters before
    # the copy, or Git in the container reports every LFS file as modified.
    task, _ = daydream_case(tmp_path, monkeypatch, 'https://github.com/owner/project/pull/17')
    if reviewer == 'daydream':
        convert.configure_daydream_task(task)
    lines = (task / 'environment/Dockerfile').read_text().splitlines()
    install = next(index for index, line in enumerate(lines) if 'apt-get install' in line)
    assert 'git-lfs' in lines[install]
    lfs = lines.index('RUN git lfs install --system')
    copy = next(index for index, line in enumerate(lines) if line.startswith('COPY repo/'))
    assert install < lfs < copy


def test_frozen_patch_ignores_host_system_git_attributes(tmp_path, pinned_wheel, monkeypatch):
    """Apple Git's system attributes change `.mm` hunk headers; the reviewer's Git has none."""
    monkeypatch.delenv('GIT_ATTR_NOSYSTEM', raising=False)
    task, checkout = daydream_case(tmp_path, monkeypatch)
    convert.configure_daydream_task(task)
    assert [environment.get('GIT_ATTR_NOSYSTEM') for environment in checkout.diff_environments] == ['1']
