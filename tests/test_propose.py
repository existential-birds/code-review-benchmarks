"""The proposer step against local bare repositories standing in for external_repo and in_repo_dir harnesses.

Worktrees and patch IDs are Git's, so these tests use the real Git through the
conftest's ``git`` fixture. The proposer is a stand-in that follows a plan: per
attempt, the edits to make, the proposal.json to write and its exit code. It
records the prompt and the files it was given.
"""
import json
import os
from pathlib import Path
import re
import subprocess
import sys

import pytest

from benchmarks.daydream import build as daydream_build
from loop import evidence, ledger, propose, proposers, settings
from real_git import commit

ROOT = Path(__file__).resolve().parents[1]
CLIMB_CASE = settings.load().splits.climb_cases[0]
CHECK_CASE = settings.load().splits.check_cases[0]
HELDOUT_CASE = 'heldout_org_repo_999-deadbeef'

DAYDREAM = {
    'AGENTS.md': '# Agent guidance\n',
    'daydream/config.py': 'EFFORT = "medium"\n',
    'daydream/prompts/review.py': 'PROMPT = "Review the change."\n',
}
EFFORT = {'daydream/config.py': 'EFFORT = "high"\n'}
PROMPT = {'daydream/prompts/review.py': 'PROMPT = "Review the change and its callers."\n'}
STAND_IN = r'''import json, os, pathlib, sys, time
plan_path, scratch = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2])
record = plan_path.with_name('calls.json')
calls = json.loads(record.read_text()) if record.exists() else []
prompt = sys.stdin.read()
step = json.loads(plan_path.read_text())[len(calls)]
work, pack = scratch / 'work', scratch / 'evidence'
calls.append(dict(prompt=prompt, scratch=str(scratch), files=sorted(
    str(path.relative_to(work)) for path in work.rglob('*') if path.is_file()),
    pack=sorted(path.name for path in pack.iterdir()), earlier=json.loads((pack / 'proposals.json').read_text())))
record.write_text(json.dumps(calls))
for files in step.get('edits', []):
    for name, content in files.items():
        if content is None:
            (work / name).unlink()
        else:
            if (work / name).is_dir():
                (work / name).rmdir()
            (work / name).parent.mkdir(parents=True, exist_ok=True)
            (work / name).write_text(content)
for name, target in step.get('links', {}).items():
    (work / name).symlink_to(target)
for name in step.get('git', []):
    (work / name).mkdir(parents=True)
for name in step.get('pipes', []):
    os.mkfifo(work / name)
if 'proposal' in step:
    target = scratch / 'out/proposal.json'
    target.write_text(step['proposal'] if isinstance(step['proposal'], str) else json.dumps(step['proposal']))
time.sleep(step.get('sleep', 0))
sys.exit(step.get('exit', 0))
'''


def diagnosis(**fields):
    return {
        'bottleneck_stage': 'verify',
        'intended_behaviour': 'Verify candidate claims with full surrounding context.',
        'observed_signal': f'Recurring missed finding in cases/{CLIMB_CASE}.json#/missed/0.',
        'corrective_edit': 'Raise the verification phase reasoning effort to high.',
        **fields,
    }


def proposal(files=('daydream/config.py',), **fields):
    return {
        'hypothesis': 'A higher arbiter effort keeps more true findings.',
        'category': 'finding_quality',
        'diagnosis': diagnosis(),
        'change': {'pattern': 'arbiter-effort', 'description': 'Raise the arbiter phase effort to high.'},
        'prediction': 'Grounded F1 rises by about 0.02.',
        'quality_guardrails': ['Findings ruled wrong stay level.'],
        'rejection_criterion': 'The gain stays below the threshold.',
        'evidence': ['index.json', f'cases/{CLIMB_CASE}.json#/missed/0'],
        'files': list(files),
        'message': 'feat(arbiter): raise the arbiter effort to high',
        **fields,
    }


def make_pack(
    target: Path,
    loaded: settings.Settings,
    *,
    case_id: str,
    labels_ref: str | None = 'labels.jsonl',
) -> Path:
    """Create a schema-valid read-only climb evidence pack."""
    cid = case_id
    stages = loaded.stage_names
    stage_signals = {
        stage: {
            'trials_observed': 1,
            'failures': 1 if stage == stages[-1] else 0,
            'summary': f'Observed {stage} across 1 climb trial.',
            'metrics': {'cost_usd': 0.5},
        }
        for stage in stages
    }
    case_payload = {
        'case': cid,
        'evidence_id': f'cases/{cid}.json',
        'rounds': 1,
        'scored_rounds': 1,
        'stage_signals': stage_signals,
        'missed': [
            {
                'message': 'Unchecked error',
                'rounds': [1],
                'evidence_id': f'ev:{loaded.name}:{cid}:missed:0',
            }
        ],
    }
    envelope = {
        'schema_version': 'loop.evidence-pack.v1',
        'notice': evidence.NOTICE,
        'agent': loaded.name,
        'split': 'climb',
        'corpus_version': loaded.splits.corpus_version,
        'baseline_build_id': loaded.harness.baseline_commit,
        'rounds': 1,
        'totals': {
            'cases': 1,
            'trials': 1,
            'scored_trials': 1,
            'incomplete_trials': 0,
            'ranked_failures': [{'case': cid, 'missed': 1, 'wrong': 0}],
        },
        'stage_signals': stage_signals,
        'cases': [
            {
                'case': cid,
                'evidence_id': f'cases/{cid}.json',
                'rounds': 1,
                'scored_rounds': 1,
                'missed': 1,
                'stage_signals': stage_signals,
            }
        ],
        'trial_refs': [],
        'labels_ref': labels_ref,
    }
    (target / 'cases').mkdir(parents=True)
    (target / 'index.json').write_text(json.dumps(envelope, indent=2) + '\n')
    (target / f'cases/{cid}.json').write_text(json.dumps(case_payload, indent=2) + '\n')
    paths = [target / f'cases/{cid}.json', target / 'index.json', target / 'cases', target]
    if labels_ref is not None:
        (target / labels_ref).write_text('')
        paths.insert(0, target / labels_ref)
    for path in paths:
        path.chmod(0o555 if path.is_dir() else 0o444)
    return target


@pytest.fixture(autouse=True)
def without_docker(monkeypatch):
    """A check that fails to stop the step can't start a real proposer: no image is built and none is removed."""
    monkeypatch.setattr(propose, 'image', lambda chosen: pytest.fail(f'Would run a real {chosen.cli} proposer'))
    monkeypatch.setattr(propose, 'stop', lambda name: None)


@pytest.fixture
def remote(tmp_path, git):
    """A bare repository as the harness remote, its source repository and base commit."""
    source = tmp_path / 'source'
    source.mkdir()
    git(source, 'init', '-q', '-b', 'main')
    base = commit(git, source, DAYDREAM)
    git(tmp_path, 'clone', '-q', '--bare', str(source), str(tmp_path / 'daydream.git'))
    return tmp_path / 'daydream.git', source, base


@pytest.fixture
def pack(tmp_path):
    """A read-only climb evidence pack."""
    target = make_pack(tmp_path / 'pack', settings.load(), case_id=CLIMB_CASE)
    yield target
    evidence._set_mode(target, 0o644, 0o755)


def stand_in(folder, plan):
    """A launcher running a stand-in proposer on the host that follows the plan, and its calls."""
    folder.mkdir()
    (folder / 'plan.json').write_text(json.dumps(plan))
    (folder / 'stand_in.py').write_text(STAND_IN)

    def launch(slot, scratch, name):
        return [sys.executable, str(folder / 'stand_in.py'), str(folder / 'plan.json'), str(scratch)]

    return launch, lambda: json.loads((folder / 'calls.json').read_text())


@pytest.fixture
def step(tmp_path, remote, pack, monkeypatch):
    """Run the step with a stand-in proposer following a plan; returns its result and calls."""
    monkeypatch.setattr(propose, 'ROOT', tmp_path / 'suite')

    def run(plan, baseline=remote[2], timeout=30, **overrides):
        launch, calls = stand_in(tmp_path / f'proposer-{len(list(tmp_path.glob("proposer-*")))}', plan)
        monkeypatch.setattr(propose, 'launch', launch)
        result = propose.propose(
            'run-a',
            baseline,
            pack,
            settings.load(**overrides),
            root=tmp_path / 'suite',
            url=str(remote[0]),
            timeout=timeout,
        )
        return result, calls()

    return run


def start_run(root, *iterations, name='run-a'):
    run = root / 'loop-runs' / name
    ledger.append(
        run,
        'run-start',
        dict(settings={}, suite_commit='a' * 40, judge='pi', baseline_commit='b' * 40, baseline_summary_sha256='0' * 64, canary={}),
    )
    for entry in iterations:
        ledger.append(run, 'iteration', entry, patch='' if 'candidate' in entry else None)
    return run


def iteration(n, verdict, patch_id, **fields):
    return dict(
        iteration=n,
        verdict=dict(verdict=verdict, reasons=['gain below threshold']),
        proposal=proposal(**fields),
        candidate=dict(commit='c' * 40, patch_id=patch_id),
    )


def same_patch(git, source, base, files):
    """The patch ID of the change ``files`` make to the base, made on a side branch of the source."""
    git(source, 'checkout', '-q', '-b', f'side-{len(git(source, "branch").split())}', base)
    return propose.patch_id(source, base, commit(git, source, files))


def test_the_step_clones_fetches_cuts_a_worktree_and_commits_the_proposers_one_change(
    tmp_path, remote, step, git, monkeypatch, capsys, pack
):
    bare, source, base = remote
    result, calls = step([dict(edits=[EFFORT], proposal=proposal())])
    root = tmp_path / 'suite'
    worktree = root / '.cache/loop/worktrees/run-a-1'
    assert result | dict(commit=None, patch_id=None) == dict(
        run='run-a',
        iteration=1,
        proposer=settings.load()['proposer'],
        baseline=base,
        branch='loop/run-a/1',
        worktree=str(worktree),
        logs=str(root / '.cache/loop/logs/run-a-1'),
        proposal=proposal(),
        commit=None,
        patch_id=None,
        diff=dict(files=1, lines=2),
        attempts=1,
        refusals=[],
    )
    assert git(worktree, 'rev-parse', 'HEAD') == result['commit'] == git(worktree, 'rev-parse', 'loop/run-a/1')
    assert git(worktree, 'rev-parse', 'HEAD^') == base
    assert git(worktree, 'log', '-1', '--format=%s%n%an') == (
        'feat(arbiter): raise the arbiter effort to high\nLoop proposer'
    )
    assert result['patch_id'] == same_patch(git, source, base, EFFORT)

    # The proposer saw a copy of the baseline's files and the pack, and nothing of its scratch folder is left.
    call = calls[0]
    assert not Path(call['scratch']).exists()
    assert (Path(result['logs']) / 'attempt-1.prompt.md').read_text(encoding='utf-8') == call['prompt']
    assert call['files'] == sorted(DAYDREAM)
    assert call['pack'] == ['cases', 'index.json', 'labels.jsonl', 'proposals.json'] and call['earlier'] == []
    told, harness = call['prompt'], settings.load().harness
    for prompt in (propose.PROMPT, ROOT / 'adapters/review/proposer.md', ROOT / 'adapters/review/seeds.md'):
        assert prompt.read_text(encoding='utf-8').strip() in told
    assert '    WORK=/work\n' in told and '    PACK=/pack\n' in told and '    PROPOSAL=/out/proposal.json\n' in told
    assert f'At most {harness.max_diff_files} files and {harness.max_diff_lines} lines changed' in told
    assert all(f'`{path}`' in told for path in (*harness.editable_paths, *harness.protected_paths))

    # A second iteration, through the command line, takes a baseline pushed since by its branch name
    # and is told the first one's idea both in the prompt and in /pack/proposals.json.
    start_run(root, iteration(1, 'rejected', result['patch_id']))
    newer = commit(git, source, PROMPT)
    git(source, 'push', '-q', str(bare), 'HEAD:main')
    change = {'daydream/prompts/review.py': 'PROMPT = "Review every caller."\n'}
    launch, calls = stand_in(
        tmp_path / 'second',
        [dict(edits=[change], proposal=proposal(files=['daydream/prompts/review.py']))],
    )
    monkeypatch.setattr(propose, 'launch', launch)
    loaded_review = settings.load(**{'harness.location': str(bare), 'harness.baseline_commit': newer})
    monkeypatch.setattr(settings, 'load', lambda *a, **kw: loaded_review)
    assert propose.main(['--run', 'run-a', '--baseline', 'main', '--evidence', str(pack)]) == 0
    second = json.loads(capsys.readouterr().out)
    assert (second['iteration'], second['baseline'], second['refusals']) == (2, newer, [])
    assert git(root / '.cache/loop/worktrees/run-a-2', 'rev-parse', 'HEAD^') == newer
    call = calls()[0]
    assert '- run-a #1 rejected [finding_quality] A higher arbiter effort' in call['prompt']
    assert call['earlier'] == [dict(run='run-a', iteration=1, verdict='rejected', reasons=['gain below threshold'],
                                    proposal=proposal())]


def test_a_repeated_patch_is_refused_and_the_proposer_retries_from_the_baseline_with_the_reason(
    tmp_path, remote, step, git
):
    _, source, base = remote
    # Any earlier run's patch counts, unless its iteration was invalid: that said nothing about the idea.
    start_run(tmp_path / 'suite', iteration(4, 'rejected', same_patch(git, source, base, EFFORT)), name='run-0')
    start_run(tmp_path / 'suite', iteration(1, 'invalid', same_patch(git, source, base, PROMPT)), name='run-1')
    result, calls = step([
        dict(edits=[EFFORT], proposal=proposal()),
        dict(edits=[PROMPT], proposal=proposal(files=['daydream/prompts/review.py'])),
    ])
    assert result['refusals'] == [dict(attempt=1, reason='The change repeats the patch of run-0 #4')]
    assert result['attempts'] == 2 and result['proposal']['files'] == ['daydream/prompts/review.py']
    # The refused commit is gone: the one kept sits on the baseline.
    assert git(result['worktree'], 'rev-parse', 'HEAD^') == base
    assert '- Attempt 1: The change repeats the patch of run-0 #4' in calls[1]['prompt']


def test_the_category_and_files_of_a_rejected_iteration_are_refused_unless_named_with_how_it_differs(
    tmp_path, step
):
    start_run(
        tmp_path / 'suite',
        iteration(1, 'rejected', '1' * 40),
        # An idea accepted on dev, or invalid, may be built on.
        iteration(2, 'accepted-on-dev', '2' * 40),
        iteration(3, 'invalid', '3' * 40),
    )
    differs = [dict(run='run-a', iteration=1, how='A smaller step, from medium to high rather than xhigh.')]
    result, _ = step([
        dict(edits=[EFFORT], proposal=proposal()),
        dict(edits=[EFFORT], proposal=proposal(differs_from=differs)),
    ])
    [refusal] = result['refusals']
    assert refusal['attempt'] == 1 and 'are those of rejected run-a #1' in refusal['reason']
    assert result['proposal']['differs_from'] == differs and result['iteration'] == 4


def test_after_max_proposal_attempts_refusals_it_reports_no_proposal(remote, step, git):
    result, calls = step(
        [
            dict(proposal=proposal()),
            dict(edits=[EFFORT], proposal=proposal(), exit=3),
            dict(edits=[EFFORT], proposal=proposal(message='Raise the arbiter effort')),
            dict(edits=[EFFORT], proposal=proposal(files=['daydream/prompts/review.py'])),
            dict(edits=[EFFORT], proposal=proposal(), sleep=30),
        ],
        timeout=2,
        max_proposal_attempts=5,
    )
    reasons = [refusal['reason'] for refusal in result['refusals']]
    for reason, expected in zip(reasons, (
        'The proposer changed nothing',
        'The proposer exited 3',
        'message must start with a Conventional Commit line',
        "files must list exactly the files the change touches, ['daydream/config.py']",
        'The proposer ran past 2 seconds',
    ), strict=True):
        assert expected in reason
    assert (result['proposal'], result['commit'], result['attempts'], len(calls)) == (None, None, 5, 5)
    assert result['reason'] == 'No proposal: all 5 attempts were refused'
    assert git(result['worktree'], 'rev-parse', 'HEAD') == remote[2]


@pytest.mark.parametrize(
    'extra, reason',
    [
        (dict(links={'daydream/escape.py': '/etc/passwd'}), 'adds or alters a link: daydream/escape.py'),
        (dict(git=['.git/hooks']), 'adds a .git entry: .git'),
        (dict(git=['daydream/.git']), 'adds a .git entry: daydream/.git'),
        # On a disk that ignores case, as macOS's does by default, .GIT would be the worktree's .git file.
        (dict(edits=[{'.GIT': 'gitdir: elsewhere\n'}]), 'adds a .git entry: .GIT'),
        (dict(pipes=['daydream/pipe']), 'adds a special file: daydream/pipe'),
        (dict(edits=[{'daydream/big.py': '#' * (propose.MAX_FILE_BYTES + 1)}]), 'bytes: daydream/big.py'),
    ],
)
def test_a_link_git_entry_special_or_huge_file_left_in_the_copy_is_refused(step, remote, git, extra, reason):
    result, _ = step([dict(dict(edits=[EFFORT], proposal=proposal()), **extra)], max_proposal_attempts=1)
    assert result['proposal'] is None and reason in result['refusals'][0]['reason']
    # The worktree's own Git file still works, and nothing of the attempt was committed.
    assert git(result['worktree'], 'rev-parse', 'HEAD') == remote[2]


@pytest.mark.parametrize(
    'written, reason',
    [
        (None, 'No proposal.json at '),
        ('{"hypothesis": NaN}', 'proposal.json is not strict JSON'),
        (proposal(category=''), 'category must be nonempty text'),
        (proposal(evidence=['../jobs/result.json']), "evidence '../jobs/result.json' names no file or evidence_id"),
        (proposal(change={'pattern': 'Arbiter Effort', 'description': 'Raise it.'}), 'change.pattern must be a lowercase'),
        (proposal(quality_guardrails=[]), 'quality_guardrails must be a nonempty list'),
        (proposal(message='Raise the arbiter effort'), 'message must start with a Conventional Commit line'),
        (proposal(message='unknown: raise the arbiter effort'), 'message must start with a Conventional Commit line'),
        (proposal(heldout_workloads=['a']), "unknown fields ['heldout_workloads']"),
        (proposal(differs_from=[dict(run='run-a', iteration=1, how=' ')]), 'differs_from must be a list of'),
        ({key: value for key, value in proposal().items() if key != 'diagnosis'}, "lacks ['diagnosis']"),
        (proposal(diagnosis={k: v for k, v in diagnosis().items() if k != 'corrective_edit'}), "diagnosis lacks ['corrective_edit']"),
        (proposal(diagnosis=diagnosis(intended_behaviour='   ')), 'diagnosis.intended_behaviour must be nonempty text'),
        (proposal(diagnosis=diagnosis(corrective_edit='')), 'diagnosis.corrective_edit must be nonempty text'),
        (proposal(diagnosis=diagnosis(bottleneck_stage='undeclared')), "diagnosis.bottleneck_stage 'undeclared' must name"),
        (proposal(diagnosis=diagnosis(bottleneck_stage='explore->undeclared')), "'explore->undeclared' must name"),
        (proposal(diagnosis=diagnosis(observed_signal='Claims were dropped before delivery.')), 'must cite at least one evidence_id'),
        (proposal(diagnosis=diagnosis(observed_signal='See ev:review:missing:0 for details.')), "cites non-existent evidence_id 'ev:review:missing:0'"),
        (proposal(diagnosis=diagnosis(observed_signal='See cases/nonexistent.json#/missed/0.')), 'cites non-existent evidence_id'),
        (proposal(diagnosis=diagnosis(observed_signal=f'See cases/{CLIMB_CASE}.json#/missed/99.')), 'cites non-existent evidence_id'),
    ],
)
def test_an_invalid_proposal_is_refused(tmp_path, pack, written, reason):
    path = tmp_path / 'proposal.json'
    if written is not None:
        path.write_text(written if isinstance(written, str) else json.dumps(written))
    with pytest.raises(ValueError, match=re.escape(reason)):
        propose.read_proposal(path, pack, settings.load())


def test_a_fix_message_a_stage_edge_and_an_explicit_evidence_id_are_accepted(tmp_path, pack):
    valid = proposal(
        message='fix: standardize the date handoff',
        diagnosis=diagnosis(
            bottleneck_stage='explore->verify',
            observed_signal=f'Claim dropped across handoff in ev:review:{CLIMB_CASE}:missed:0.',
        ),
    )
    (tmp_path / 'proposal.json').write_text(json.dumps(valid))
    assert propose.read_proposal(tmp_path / 'proposal.json', pack, settings.load()) == valid


@pytest.mark.parametrize('outside_case', [CHECK_CASE, HELDOUT_CASE], ids=['check-case', 'held-out-case'])
def test_pack_containing_non_climb_case_is_refused(tmp_path, remote, outside_case):
    loaded = settings.load()
    refused = f'Refusing evidence pack case {outside_case!r}'
    # The index names it.
    bad_pack = make_pack(tmp_path / 'bad-index', loaded, case_id=outside_case)
    with pytest.raises(ValueError, match=refused):
        propose.propose('run-a', remote[2], bad_pack, loaded, root=tmp_path / 'suite', url=str(remote[0]))
    # Only a stray file under cases/ does.
    stray_pack = make_pack(tmp_path / 'bad-file', loaded, case_id=CLIMB_CASE)
    for path in (bad_pack, stray_pack):
        evidence._set_mode(path, 0o644, 0o755)
    (stray_pack / f'cases/{outside_case}.json').write_text(json.dumps({'case': outside_case}))
    with pytest.raises(ValueError, match=refused):
        propose.copy_pack(stray_pack, tmp_path / 'copy', loaded)


CODEX = dict(cli='codex', model='gpt-6.2-sol', effort='high')


def values(command: list[str], option: str) -> list[str]:
    """Every value the docker command gives the option."""
    return [command[at + 1] for at, part in enumerate(command) if part == option]


@pytest.fixture
def scratch(tmp_path, monkeypatch):
    """An attempt's folder, with no image to build and none of the operator's logins or proxies set."""
    monkeypatch.setattr(propose, 'image', lambda chosen: f'image-{chosen.cli}')
    for variable in (*propose.ENVIRONMENT, 'AGY_LOGIN_DIR', 'CLAUDE_LOGIN_DIR', 'OPENROUTER_API_KEY'):
        monkeypatch.delenv(variable, raising=False)
    (tmp_path / 'scratch/login').mkdir(parents=True)
    return tmp_path / 'scratch'


def test_the_codex_container_gets_only_its_folders_and_login_and_no_privileges(tmp_path, monkeypatch, scratch):
    login = tmp_path / 'codex-login'
    login.mkdir()
    monkeypatch.setenv('REVIEWER_CODEX_AUTH_DIR', str(login))
    with pytest.raises(ValueError, match='No Codex login'):
        propose.container(CODEX, scratch, 'x')
    (login / 'auth.json').write_text('{}')
    for variable in ('GITHUB_TOKEN', 'OPENAI_API_KEY', 'OPENROUTER_API_KEY', 'JUDGE_PI_AUTH_DIR'):
        monkeypatch.setenv(variable, f'secret-{variable}')
    monkeypatch.setenv('HTTPS_PROXY', 'http://proxy:3128')
    command = propose.container(CODEX, scratch, 'x')
    assert values(command, '--volume') == [
        f'{scratch}/work:/work:rw',
        f'{scratch}/evidence:/pack:ro',
        f'{scratch}/out:/out:rw',
        f'{scratch}/login/codex:/codex:rw',
        f'{login}/auth.json:/codex/auth.json:rw',
    ]
    assert (scratch / 'login/codex/config.toml').read_text() == proposers.CODEX_CONFIG
    assert values(command, '--env') == [
        'HTTPS_PROXY=http://proxy:3128', 'HOME=/tmp', 'WORK=/work', 'PACK=/pack', 'PROPOSAL=/out/proposal.json',
        'CODEX_HOME=/codex',
    ]
    assert not any('secret-' in part for part in command)
    assert '--rm' in command  # Or every attempt leaves a container behind.
    assert values(command, '--cap-drop') == ['ALL'] and values(command, '--security-opt') == ['no-new-privileges']
    assert values(command, '--user') == [f'{os.getuid()}:{os.getgid()}']
    # Nobody is there to approve an edit, and the copy it works in is no Git repository.
    assert command[command.index('image-codex') + 1:][:4] == [
        'codex', 'exec', '--dangerously-bypass-approvals-and-sandbox', '--skip-git-repo-check']
    # The slot's model and effort; a default passes none, so the CLI's own apply.
    assert values(command, '-m') == ['gpt-6.2-sol'] and values(command, '-c') == ['model_reasoning_effort=high']
    defaults = propose.container(dict(CODEX, model='default', effort='default'), scratch, 'x')
    assert values(defaults, '-m') == values(defaults, '-c') == []


@pytest.mark.parametrize('model, effort, flags', [
    ('gemini-4-neon-xhigh', 'xhigh', ['--model', 'gemini-4-neon-xhigh']),
    ('gemini-4-neon-xhigh', 'default', ['--model', 'gemini-4-neon-xhigh']),
    ('gemini-4-neon', 'xhigh', ['--model', 'gemini-4-neon', '--effort', 'xhigh']),
])
def test_agy_gets_its_own_login_folder_and_the_prompt_from_stdin(tmp_path, monkeypatch, scratch, model, effort, flags):
    slot = dict(cli='agy', model=model, effort=effort)
    with pytest.raises(ValueError, match='set AGY_LOGIN_DIR'):
        propose.container(slot, scratch, 'x')
    monkeypatch.setenv('AGY_LOGIN_DIR', str(tmp_path))
    command = propose.container(slot, scratch, 'x')
    assert values(command, '--volume')[3:] == [f'{tmp_path}:/tmp/.gemini:rw']
    # Its shell command, run with a stand-in agy that prints its arguments.
    agy = tmp_path / 'bin/agy'
    agy.parent.mkdir()
    agy.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n')
    agy.chmod(0o755)
    ran = subprocess.run(command[command.index('image-agy') + 1:], input='Do "$this"', text=True, capture_output=True,
                         check=True, cwd=scratch, env=dict(os.environ, PATH=f'{agy.parent}{os.pathsep}{os.environ["PATH"]}'))
    # Headless, it edits its working folder without asking, for longer than its own five minutes.
    assert ran.stdout.splitlines() == ['--dangerously-skip-permissions', '--print-timeout', '24h', '--add-dir',
                                       str(scratch.resolve()), *flags, '--prompt=Do "$this"']


def test_claude_gets_its_own_login_folder(tmp_path, monkeypatch, scratch):
    claude = dict(cli='claude', model='claude-opus-5-5', effort='default')
    monkeypatch.setenv('CLAUDE_LOGIN_DIR', str(tmp_path))
    with pytest.raises(ValueError, match='No Claude Code login in'):
        propose.container(claude, scratch, 'x')
    (tmp_path / '.credentials.json').write_text('{}')
    command = propose.container(claude, scratch, 'x')
    assert values(command, '--volume')[3:] == [f'{tmp_path}:/claude:rw']
    assert 'CLAUDE_CONFIG_DIR=/claude' in values(command, '--env') and values(command, '--model') == ['claude-opus-5-5']
    # Headless, editing without asking.
    assert command[command.index('image-claude') + 1:][:3] == ['claude', '-p', '--dangerously-skip-permissions']


def test_pi_gets_its_providers_key_by_name_and_never_by_value(monkeypatch, scratch):
    pi = dict(cli='pi', model='openrouter/deepseek/deepseek-v4.1-flash-1017', effort='low')
    with pytest.raises(ValueError, match='Set OPENROUTER_API_KEY'):
        propose.container(pi, scratch, 'x')
    monkeypatch.setenv('OPENROUTER_API_KEY', 'secret-value')
    command = propose.container(pi, scratch, 'x')
    assert 'OPENROUTER_API_KEY' in values(command, '--env') and not any('secret-value' in part for part in command)
    assert values(command, '--volume')[3:] == [f'{scratch}/login/pi:/pi:rw']
    assert command[command.index('image-pi') + 1:][:2] == ['pi', '-p']
    assert (values(command, '--provider'), values(command, '--model'), values(command, '--thinking')) == (
        ['openrouter'], ['deepseek/deepseek-v4.1-flash-1017'], ['low'])


def test_an_agy_download_that_differs_from_its_checksum_is_never_unpacked(tmp_path):
    install = next(line for line in proposers.ADAPTERS['agy'].dockerfile.splitlines() if 'curl -fsSL' in line)
    tools = tmp_path / 'bin'
    tools.mkdir()
    for name, script in {'dpkg': 'echo arm64', 'curl': f'echo tampered > {tmp_path}/agy.tar.gz',
                         'tar': f'touch {tmp_path}/unpacked', 'mv': ':'}.items():
        (tools / name).write_text(f'#!/bin/sh\n{script}\n')
        (tools / name).chmod(0o755)
    ran = subprocess.run(['sh', '-c', install.removeprefix('RUN ').replace('/tmp/agy.tar.gz', f'{tmp_path}/agy.tar.gz')],
                         env=dict(os.environ, PATH=f'{tools}{os.pathsep}{os.environ["PATH"]}'), capture_output=True)
    assert ran.returncode and (tmp_path / 'agy.tar.gz').exists() and not (tmp_path / 'unpacked').exists()


def test_the_proposers_images_use_the_reviewers_node_codex_and_pi():
    codex, pi = proposers.ADAPTERS['codex'].dockerfile, proposers.ADAPTERS['pi'].dockerfile
    assert f'FROM {daydream_build.NODE_IMAGE}\n' in codex
    assert f"@openai/codex@{daydream_build.BUILD['codex_cli']}\n" in codex
    assert f"@earendil-works/pi-coding-agent@{daydream_build.BUILD['pi_cli']}\n" in pi
    # No reviewer pins Claude Code, but its version is still exact.
    assert re.search(r'@anthropic-ai/claude-code@\d+\.\d+\.\d+\n', proposers.ADAPTERS['claude'].dockerfile)


@pytest.mark.parametrize(
    'slot, message',
    [
        (dict(cli='agy', model='gemini-4-neon-xhigh', effort='high'), 'names effort xhigh, but the slot.s effort is high'),
        (dict(cli='agy', model='default', effort='xhigh'), 'agy needs an explicit model'),
        (dict(cli='claude', model='claude-opus-5-5', effort='high'), 'passes no effort'),
        (dict(cli='pi', model='deepseek-v4.1-flash', effort='default'), 'a pi model is <provider>/<model id>'),
        (dict(cli='cursor', model='m', effort='default'), 'cli must be one of'),
        # agy's command is a shell line.
        (dict(cli='agy', model='m; curl example.com', effort='default'), 'must be a plain model name'),
    ],
)
def test_proposer_settings_an_adapter_cant_take_are_refused(slot, message):
    with pytest.raises(ValueError, match=message):
        proposers.adapter(slot)


def test_the_step_refuses_a_proposer_slot_before_touching_the_clone(tmp_path, pack):
    with pytest.raises(ValueError, match='names effort xhigh'):
        propose.propose(
            'run-a',
            'b' * 40,
            pack,
            settings.load(proposer=dict(cli='agy', model='gemini-4-neon-xhigh', effort='low')),
            root=tmp_path,
            url='unused',
        )
    assert not (tmp_path / '.cache').exists()


def test_a_folder_of_the_baseline_replaced_by_a_file_is_committed(step, git):
    result, _ = step([
        dict(
            edits=[{'daydream/prompts/review.py': None}, {'daydream/prompts': 'PROMPTS = {}\n'}],
            proposal=proposal(files=['daydream/prompts', 'daydream/prompts/review.py']),
        )
    ])
    assert git(result['worktree'], 'show', '--name-status', '--format=', 'HEAD').split('\n') == [
        'A\tdaydream/prompts',
        'D\tdaydream/prompts/review.py',
    ]


def test_a_link_in_the_baseline_is_kept_and_a_folder_may_replace_it(tmp_path, git, pack, monkeypatch):
    source = tmp_path / 'linked'
    source.mkdir()
    git(source, 'init', '-q', '-b', 'main')
    (source / 'CLAUDE.md').symlink_to('AGENTS.md')
    base = commit(git, source, DAYDREAM)
    git(tmp_path, 'clone', '-q', '--bare', str(source), str(tmp_path / 'linked.git'))
    for number, edits, files in (
        (1, [EFFORT], ['daydream/config.py']),
        (2, [{'CLAUDE.md': None}, {'CLAUDE.md/notes.md': 'Notes\n'}], ['CLAUDE.md', 'CLAUDE.md/notes.md']),
    ):
        launch, _ = stand_in(tmp_path / f'linked-{number}', [dict(edits=edits, proposal=proposal(files=files))])
        monkeypatch.setattr(propose, 'launch', launch)
        result = propose.propose(
            f'run-{number}',
            base,
            pack,
            settings.load(),
            root=tmp_path / 'suite',
            url=str(tmp_path / 'linked.git'),
            timeout=30,
        )
        assert result['refusals'] == []
    assert git(Path(result['worktree']), 'show', '--name-status', '--format=', 'HEAD').split('\n') == [
        'D\tCLAUDE.md',
        'A\tCLAUDE.md/notes.md',
    ]


def test_an_in_repo_dir_proposer_sees_and_changes_only_the_harness_folder(
    tmp_path, git, monkeypatch
):
    repo = tmp_path / 'adapter-repo'
    repo.mkdir()
    git(repo, 'init', '-q', '-b', 'main')
    base = commit(
        git,
        repo,
        {
            'adapters/toy/harness/agent.py': 'STEPS = 1\n',
            'adapters/toy/harness/helper.py': 'HELPER = True\n',
            'splits/check.txt': 'secret-check-case\n',
            'splits/holdout.txt': 'secret-holdout-case\n',
        },
    )
    agent_toml = tmp_path / 'toy/agent.toml'
    agent_toml.parent.mkdir()
    agent_toml.write_text((ROOT / 'adapters/toy/agent.toml').read_text())
    (tmp_path / 'toy/proposer.md').write_text('## Toy adapter guidance\n')
    (tmp_path / 'toy/seeds.md').write_text('# Toy seeds\n')
    loaded = settings.load(agent_toml, **{'harness.baseline_commit': base})
    case = loaded.splits.climb_cases[0]
    toy_pack = make_pack(tmp_path / 'toy-pack', loaded, case_id=case, labels_ref=None)
    toy_proposal = proposal(
        files=['adapters/toy/harness/agent.py'],
        evidence=['index.json'],
        diagnosis=diagnosis(bottleneck_stage='solver', observed_signal=f'Case failed in ev:toy:{case}:missed:0.'),
    )
    change = {'adapters/toy/harness/agent.py': 'STEPS = 2\n'}
    monkeypatch.setattr(propose, 'ROOT', tmp_path / 'suite')
    launch, calls = stand_in(
        tmp_path / 'toy-proposer',
        [
            dict(edits=[change, {'splits/check.txt': 'easy\n'}], proposal=toy_proposal),
            dict(edits=[change], proposal=toy_proposal),
        ],
    )
    monkeypatch.setattr(propose, 'launch', launch)
    result = propose.propose('toy-run', base, toy_pack, loaded, root=tmp_path / 'suite', url=str(repo))
    evidence._set_mode(toy_pack, 0o644, 0o755)
    assert [refusal['reason'] for refusal in result['refusals']] == [
        'The change writes outside harness directory adapters/toy/harness: splits/check.txt']
    # Only the harness subdirectory entered /work: check and held-out lists never went in.
    recorded = calls()[0]
    assert recorded['files'] == ['adapters/toy/harness/agent.py', 'adapters/toy/harness/helper.py']
    assert '## Toy adapter guidance' in recorded['prompt'] and '# Toy seeds' in recorded['prompt']
    assert git(Path(result['worktree']), 'show', '--name-status', '--format=', 'HEAD') == 'M\tadapters/toy/harness/agent.py'


def test_in_repo_dir_worktree_resolves_origin_branch_over_stale_local_main(tmp_path, git):
    origin = tmp_path / 'origin.git'
    primary = tmp_path / 'primary'
    wt = tmp_path / 'wt'
    other = tmp_path / 'other'

    git(tmp_path, 'init', '-q', '--bare', '-b', 'main', str(origin))
    git(tmp_path, 'clone', '-q', str(origin), str(primary))
    commit(git, primary, {'adapters/toy/harness/agent.py': 'STEPS = 1\n'})
    git(primary, 'push', '-q', 'origin', 'main')

    git(primary, 'worktree', 'add', '-q', '-b', 'feature', str(wt), 'main')

    git(tmp_path, 'clone', '-q', str(origin), str(other))
    c2 = commit(git, other, {'adapters/toy/harness/agent.py': 'STEPS = 2\n'})
    git(other, 'push', '-q', 'origin', 'main')
    git(wt, 'fetch', '-q', 'origin')

    agent_toml = wt / 'adapters/toy/agent.toml'
    agent_toml.parent.mkdir(parents=True, exist_ok=True)
    agent_toml.write_text((ROOT / 'adapters/toy/agent.toml').read_text())
    loaded = settings.load(agent_toml)
    suite_root = tmp_path / 'suite'

    assert propose.prepare_repository(loaded, None, suite_root)[1] == c2

    # Even with an existing cache clone, advancing origin/main in the worktree resolves the new commit.
    c3 = commit(git, other, {'adapters/toy/harness/agent.py': 'STEPS = 3\n'})
    git(other, 'push', '-q', 'origin', 'main')
    git(wt, 'fetch', '-q', 'origin')

    assert propose.prepare_repository(loaded, None, suite_root)[1] == c3

    # Local repositories without an origin remote still resolve local main.
    local_only = tmp_path / 'local-only'
    local_only.mkdir()
    git(local_only, 'init', '-q', '-b', 'main')
    local_base = commit(git, local_only, {'adapters/toy/harness/agent.py': 'STEPS = 1\n'})
    local_toml = local_only / 'adapters/toy/agent.toml'
    local_toml.parent.mkdir(parents=True, exist_ok=True)
    local_toml.write_text((ROOT / 'adapters/toy/agent.toml').read_text())
    assert propose.prepare_repository(settings.load(local_toml), None, tmp_path / 'suite-local')[1] == local_base


def test_a_failure_to_start_the_proposer_leaves_no_worktree_or_branch_behind(
    tmp_path, remote, pack, monkeypatch, capsys
):
    monkeypatch.setattr(propose, 'ROOT', tmp_path / 'suite')
    loaded = settings.load(**{'harness.location': str(remote[0]), 'harness.baseline_commit': remote[2]})
    monkeypatch.setattr(settings, 'load', lambda *a, **kw: loaded)

    def no_docker(argv, scratch, name):
        raise FileNotFoundError('docker')

    monkeypatch.setattr(propose, 'launch', no_docker)
    # A second try would refuse to reuse a worktree or branch the first one left.
    for _ in range(2):
        assert propose.main(['--run', 'run-a', '--baseline', remote[2], '--evidence', str(pack)]) == 2
        assert 'FileNotFoundError' in json.loads(capsys.readouterr().out)['error']


def test_the_loops_git_takes_no_driver_from_the_operators_configuration(tmp_path, git, monkeypatch):
    marker = tmp_path / 'ran'
    (tmp_path / 'operator.gitconfig').write_text(f'[filter "p"]\n\tclean = touch {marker}; cat\n')
    monkeypatch.setenv('GIT_CONFIG_GLOBAL', str(tmp_path / 'operator.gitconfig'))
    repository = tmp_path / 'repository'
    repository.mkdir()
    propose.guard.git(repository, 'init', '-q')
    (repository / '.gitattributes').write_text('* filter=p\n')
    (repository / 'file.py').write_text('x = 1\n')
    propose.guard.git(repository, 'add', '--all')
    assert not marker.exists()
    # The operator's own Git does run it.
    git(repository, 'add', '--renormalize', '.')
    assert marker.exists()
