"""The proposer step against local bare repositories standing in for external_repo and in_repo_dir harnesses.

Worktrees and patch IDs are Git's, so these tests use the real Git through the
conftest's ``git`` fixture. The proposer is a stand-in that follows a plan: per
attempt, the commits to make, the proposal.json to write and its exit code. It
records the prompt, environment and directory it was given.
"""
import ast
import json
from pathlib import Path
import re
import sys

import pytest

from adapters.review import evidence as review_evidence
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
work = scratch / 'work'
calls.append(dict(prompt=prompt, directory=os.getcwd(), files=sorted(
    str(path.relative_to(work)) for path in work.rglob('*') if path.is_file()),
    login=sorted(p.name for p in (scratch / 'login').iterdir()), pack=sorted(p.name for p in (scratch / 'evidence').iterdir())))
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
    case_id: str | None = None,
    stage_names: tuple[str, ...] | None = None,
    labels_ref: str | None = 'labels.jsonl',
) -> Path:
    """Create a schema-valid read-only climb evidence pack."""
    cid = case_id or loaded.splits.climb_cases[0]
    stages = stage_names or loaded.stage_names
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


def stand_in(folder, plan, *, expected_slot=None):
    """A launcher running a stand-in proposer on the host that follows the plan, and its calls."""
    folder.mkdir()
    (folder / 'plan.json').write_text(json.dumps(plan))
    (folder / 'stand_in.py').write_text(STAND_IN)
    expected = expected_slot if expected_slot is not None else settings.load()['proposer']

    def launch(slot, scratch, name):
        assert slot == expected and name.startswith('loop-propose-')
        return [sys.executable, str(folder / 'stand_in.py'), str(folder / 'plan.json'), str(scratch)]

    return launch, lambda: json.loads((folder / 'calls.json').read_text())


@pytest.fixture
def step(tmp_path, remote, pack, monkeypatch):
    """Run the step with a stand-in proposer following a plan; returns its result and calls."""
    monkeypatch.setattr(propose, 'ROOT', tmp_path / 'suite')
    monkeypatch.setattr(propose, 'stop', lambda name: None)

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
    assert git(root / '.cache/loop/daydream', 'remote', 'get-url', 'origin') == str(bare)

    # The proposer saw a copy of the baseline's files, the pack (including proposals.json), and an empty login folder.
    call = calls[0]
    scratch = Path(call['directory'])
    assert not scratch.is_relative_to(root) and not scratch.exists()
    assert call['files'] == sorted(DAYDREAM) and call['login'] == []
    assert call['pack'] == ['cases', 'index.json', 'labels.jsonl', 'proposals.json']
    told = call['prompt']
    review_prompt = (ROOT / 'adapters/review/proposer.md').read_text(encoding='utf-8').strip()
    review_seeds = (ROOT / 'adapters/review/seeds.md').read_text(encoding='utf-8').strip()
    assert told.startswith(propose.PROMPT.read_text().rstrip())
    assert review_prompt in told and review_seeds in told
    assert '    WORK=/work\n' in told and '    PACK=/pack\n' in told and '    PROPOSAL=/out/proposal.json\n' in told
    assert 'ANALYSIS=' not in told
    assert 'At most 5 files and 500 lines changed' in told and '`uv.lock`' in told and 'None yet.' in told
    assert (root / '.cache/loop/logs/run-a-1/attempt-1.prompt.md').read_text() == told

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
    assert '- run-a #1 rejected [finding_quality] A higher arbiter effort' in calls()[0]['prompt']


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
    assert calls[1]['files'] == sorted(DAYDREAM)
    assert git(result['worktree'], 'status', '--porcelain') == ''
    assert '## Refused attempts' not in calls[0]['prompt']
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
    assert result['refusals'] == [
        dict(
            attempt=1,
            reason=(
                "Category finding_quality and files ['daydream/config.py'] are those of rejected run-a #1; change "
                'something else, or name it in differs_from and say how this differs'
            ),
        )
    ]
    assert result['proposal']['differs_from'] == differs and result['iteration'] == 4


def test_after_max_proposal_attempts_refusals_it_reports_no_proposal(tmp_path, remote, step, git):
    result, calls = step(
        [
            dict(proposal=proposal()),
            dict(edits=[EFFORT], proposal=proposal(), exit=3),
            dict(edits=[EFFORT], proposal=proposal(), sleep=30),
        ],
        timeout=1,
        max_proposal_attempts=3,
    )
    assert [refusal['reason'] for refusal in result['refusals']] == [
        'The proposer changed nothing; change one thing in $WORK',
        'The proposer exited 3',
        'The proposer ran past 1 seconds',
    ]
    assert result | dict(refusals=None) == dict(
        run='run-a',
        iteration=1,
        proposer=CODEX,
        baseline=remote[2],
        branch='loop/run-a/1',
        worktree=result['worktree'],
        logs=result['logs'],
        proposal=None,
        commit=None,
        patch_id=None,
        diff=None,
        attempts=3,
        refusals=None,
        reason='No proposal: all 3 attempts were refused',
    )
    assert len(calls) == 3 and git(result['worktree'], 'rev-parse', 'HEAD') == remote[2]


@pytest.mark.parametrize(
    'extra, reason',
    [
        (dict(links={'daydream/escape.py': '/etc/passwd'}), 'adds or alters a link: daydream/escape.py'),
        (dict(git=['.git/hooks']), 'adds a .git entry: .git'),
        (dict(git=['daydream/.git']), 'adds a .git entry: daydream/.git'),
        # On a disk that ignores case, as macOS's does by default, .GIT would be the worktree's .git file.
        (dict(edits=[{'.GIT': 'gitdir: elsewhere\n'}]), 'adds a .git entry: .GIT'),
    ],
)
def test_a_link_or_git_folder_left_in_the_copy_is_refused_and_never_reaches_the_worktree(step, extra, reason):
    result, _ = step([dict(dict(edits=[EFFORT], proposal=proposal()), **extra)], max_proposal_attempts=1)
    assert result['proposal'] is None and reason in result['refusals'][0]['reason']
    worktree = Path(result['worktree'])
    assert not (worktree / 'daydream/escape.py').exists() and not (worktree / 'daydream/.git').exists()


def test_a_deleted_file_is_committed_as_a_deletion(step, git):
    result, _ = step([
        dict(
            edits=[{'daydream/prompts/review.py': None}],
            proposal=proposal(files=['daydream/prompts/review.py']),
        )
    ])
    assert git(result['worktree'], 'show', '--name-status', '--format=', 'HEAD') == 'D\tdaydream/prompts/review.py'


@pytest.mark.parametrize(
    'written, reason',
    [
        (None, 'No proposal.json at '),
        ('{"hypothesis": NaN}', 'proposal.json is not strict JSON'),
        (proposal(category=''), 'category must be nonempty text'),
        (proposal(files=['daydream/prompts/review.py']), 'files must list exactly the files the change touches'),
        (proposal(evidence=['../jobs/result.json']), "evidence '../jobs/result.json' names no file or evidence_id"),
        (proposal(change={'pattern': 'Arbiter Effort', 'description': 'Raise it.'}), 'change.pattern must be a lowercase'),
        (proposal(quality_guardrails=[]), 'quality_guardrails must be a nonempty list'),
        (proposal(message='Raise the arbiter effort'), 'message must start with a Conventional Commit line'),
        (proposal(heldout_workloads=['a']), "unknown fields ['heldout_workloads']"),
        ({key: value for key, value in proposal().items() if key != 'prediction'}, "lacks ['prediction']"),
        ({key: value for key, value in proposal().items() if key != 'diagnosis'}, "lacks ['diagnosis']"),
        (proposal(diagnosis={k: v for k, v in diagnosis().items() if k != 'bottleneck_stage'}), "diagnosis lacks ['bottleneck_stage']"),
        (proposal(diagnosis={k: v for k, v in diagnosis().items() if k != 'intended_behaviour'}), "diagnosis lacks ['intended_behaviour']"),
        (proposal(diagnosis={k: v for k, v in diagnosis().items() if k != 'observed_signal'}), "diagnosis lacks ['observed_signal']"),
        (proposal(diagnosis={k: v for k, v in diagnosis().items() if k != 'corrective_edit'}), "diagnosis lacks ['corrective_edit']"),
        (proposal(diagnosis=diagnosis(intended_behaviour='   ')), 'diagnosis.intended_behaviour must be nonempty text'),
        (proposal(diagnosis=diagnosis(corrective_edit='')), 'diagnosis.corrective_edit must be nonempty text'),
        (proposal(diagnosis=diagnosis(bottleneck_stage='undeclared_stage')), 'diagnosis.bottleneck_stage'),
        (proposal(diagnosis=diagnosis(bottleneck_stage='explore->undeclared')), 'diagnosis.bottleneck_stage'),
        (proposal(diagnosis=diagnosis(observed_signal='Claims were dropped before delivery.')), 'must cite at least one evidence_id'),
        (proposal(diagnosis=diagnosis(observed_signal='See ev:review:missing:0 for details.')), "cites non-existent evidence_id 'ev:review:missing:0'"),
        (proposal(diagnosis=diagnosis(observed_signal='See cases/nonexistent.json#/missed/0.')), 'cites non-existent evidence_id'),
        (proposal(diagnosis=diagnosis(observed_signal=f'See cases/{CLIMB_CASE}.json#/missed/99.')), 'cites non-existent evidence_id'),
    ],
)
def test_an_invalid_proposal_is_refused(step, written, reason):
    result, _ = step(
        [dict(edits=[EFFORT], **({} if written is None else dict(proposal=written)))],
        max_proposal_attempts=1,
    )
    assert result['proposal'] is None and result['attempts'] == 1
    assert reason in result['refusals'][0]['reason']


def test_diagnosis_accepts_stage_edge_and_explicit_evidence_id(step):
    valid = proposal(
        diagnosis=diagnosis(
            bottleneck_stage='explore->verify',
            observed_signal=f'Claim dropped across handoff in ev:review:{CLIMB_CASE}:missed:0.',
        )
    )
    result, _ = step([dict(edits=[EFFORT], proposal=valid)], max_proposal_attempts=1)
    assert result['proposal'] == valid and result['refusals'] == []


def test_review_categories_can_be_enforced_when_passed(tmp_path, pack):
    bad = tmp_path / 'bad.json'
    bad.write_text(json.dumps(proposal(category='prompts')))
    with pytest.raises(ValueError, match='category must be one of'):
        propose.read_proposal(bad, pack, settings.load(), categories=review_evidence.CATEGORIES)


@pytest.mark.parametrize(
    'message',
    [
        'fix(harness): standardize the date handoff',
        'fix: standardize the date handoff',
    ],
)
def test_read_proposal_accepts_fix_conventional_commit_messages(tmp_path, pack, message):
    valid = tmp_path / 'proposal.json'
    payload = proposal(message=message)
    valid.write_text(json.dumps(payload))
    assert propose.read_proposal(valid, pack, settings.load()) == payload


@pytest.mark.parametrize(
    'message',
    [
        'Raise the arbiter effort',
        'unknown: standardize the date handoff',
    ],
)
def test_read_proposal_rejects_non_conventional_commit_messages(tmp_path, pack, message):
    invalid = tmp_path / 'proposal.json'
    invalid.write_text(json.dumps(proposal(message=message)))
    with pytest.raises(ValueError, match='message must start with a Conventional Commit line'):
        propose.read_proposal(invalid, pack, settings.load())


@pytest.mark.parametrize('outside_case', [CHECK_CASE, HELDOUT_CASE], ids=['check-case', 'held-out-case'])
def test_pack_containing_non_climb_case_is_refused(tmp_path, remote, monkeypatch, outside_case):
    loaded = settings.load()
    # 1) Case id inside index.json cases / totals
    bad_pack = make_pack(tmp_path / f'bad-index-{outside_case}', loaded, case_id=outside_case)
    monkeypatch.setattr(propose, 'ROOT', tmp_path / 'suite')
    monkeypatch.setattr(propose, 'stop', lambda name: None)
    with pytest.raises(ValueError, match=f'Refusing evidence pack case {outside_case!r}'):
        propose.propose('run-a', remote[2], bad_pack, loaded, root=tmp_path / 'suite', url=str(remote[0]))
    evidence._set_mode(bad_pack, 0o644, 0o755)

    # 2) Valid index.json, but stray non-climb case file in cases/
    stray_pack = make_pack(tmp_path / f'bad-file-{outside_case}', loaded, case_id=CLIMB_CASE)
    evidence._set_mode(stray_pack, 0o644, 0o755)
    (stray_pack / f'cases/{outside_case}.json').write_text(json.dumps({'case': outside_case}))
    with pytest.raises(ValueError, match=f'Refusing evidence pack case {outside_case!r}'):
        propose.copy_pack(stray_pack, tmp_path / f'copy-{outside_case}', loaded)


CODEX = dict(cli='codex', model='gpt-6.2-sol', effort='high')


def volumes(command: list[str]) -> list[str]:
    return [command[at + 1] for at, part in enumerate(command) if part == '--volume']


def env_args(command: list[str]) -> list[str]:
    return [command[at + 1] for at, part in enumerate(command) if part == '--env']


def test_the_container_mounts_only_the_proposers_folders_and_the_codex_login(tmp_path, monkeypatch):
    login = tmp_path / 'codex-login'
    login.mkdir()
    (login / 'auth.json').write_text('{}')
    monkeypatch.setenv('REVIEWER_CODEX_AUTH_DIR', str(login))
    monkeypatch.setattr(propose, 'image', lambda chosen: f'image-{chosen.cli}')
    scratch = tmp_path / 'scratch'
    (scratch / 'login').mkdir(parents=True)
    command = propose.container(CODEX, scratch, 'loop-propose-run-a-1-1')
    assert volumes(command) == [
        f'{scratch}/work:/work:rw',
        f'{scratch}/evidence:/pack:ro',
        f'{scratch}/out:/out:rw',
        f'{scratch}/login/codex:/codex:rw',
        f'{login}/auth.json:/codex/auth.json:rw',
    ]
    assert (scratch / 'login/codex/config.toml').read_text() == proposers.CODEX_CONFIG
    assert command[command.index('image-codex'):] == [
        'image-codex',
        'codex',
        'exec',
        '--dangerously-bypass-approvals-and-sandbox',
        '--skip-git-repo-check',
        '-m',
        'gpt-6.2-sol',
        '-c',
        'model_reasoning_effort=high',
    ]
    assert '--rm' in command and 'CODEX_HOME=/codex' in command and not any('GITHUB' in part for part in command)
    # The image is the reviewer's pinned Node and Python with the pinned Codex CLI, and no Daydream.
    dockerfile = proposers.ADAPTERS['codex'].dockerfile
    assert daydream_build.NODE_IMAGE in dockerfile and f"@openai/codex@{daydream_build.BUILD['codex_cli']}" in dockerfile
    # Defaults pass no model or effort, so the CLI's own apply.
    assert proposers.ADAPTERS['codex'].command(dict(CODEX, model='default', effort='default'))[-1] == '--skip-git-repo-check'
    (login / 'auth.json').unlink()
    with pytest.raises(ValueError, match='No Codex login'):
        propose.container(CODEX, scratch, 'x')


def test_container_launch_spec_holds_no_extra_env_or_mounts(tmp_path, monkeypatch):
    login = tmp_path / 'codex-login'
    login.mkdir()
    (login / 'auth.json').write_text('{}')
    monkeypatch.setenv('REVIEWER_CODEX_AUTH_DIR', str(login))
    for var in (
        'GITHUB_TOKEN',
        'GH_TOKEN',
        'OPENAI_API_KEY',
        'ANTHROPIC_API_KEY',
        'OPENROUTER_API_KEY',
        'JUDGE_PI_AUTH_DIR',
        'CHECK_CASES',
        'HOLDOUT_CASES',
    ):
        monkeypatch.setenv(var, f'secret-{var}')
    monkeypatch.setattr(propose, 'image', lambda chosen: f'image-{chosen.cli}')
    scratch = tmp_path / 'scratch'
    (scratch / 'login').mkdir(parents=True)
    command = propose.container(CODEX, scratch, 'loop-propose-run-a-1-1')
    assert volumes(command) == [
        f'{scratch}/work:/work:rw',
        f'{scratch}/evidence:/pack:ro',
        f'{scratch}/out:/out:rw',
        f'{scratch}/login/codex:/codex:rw',
        f'{login}/auth.json:/codex/auth.json:rw',
    ]
    envs = env_args(command)
    env_keys = {item.split('=', 1)[0] for item in envs}
    allowed_keys = {'HOME', 'WORK', 'PACK', 'PROPOSAL', 'CODEX_HOME', *propose.ENVIRONMENT}
    assert env_keys <= allowed_keys
    for forbidden in ('GITHUB_TOKEN', 'GH_TOKEN', 'OPENAI_API_KEY', 'ANTHROPIC_API_KEY', 'OPENROUTER_API_KEY',
                      'JUDGE_PI_AUTH_DIR', 'CHECK_CASES', 'HOLDOUT_CASES', 'ANALYSIS'):
        assert forbidden not in env_keys


def test_each_proposer_adapter_builds_its_command_and_container(tmp_path, monkeypatch):
    monkeypatch.setattr(propose, 'image', lambda chosen: f'image-{chosen.cli}')
    scratch = tmp_path / 'scratch'
    (scratch / 'login').mkdir(parents=True)
    # agy: its own login folder as ~/.gemini, since the macOS Keychain doesn't reach the container.
    agy = dict(cli='agy', model='gemini-4-neon-xhigh', effort='xhigh')
    with pytest.raises(ValueError, match='set AGY_LOGIN_DIR'):
        propose.container(agy, scratch, 'x')
    (tmp_path / 'agy').mkdir()
    monkeypatch.setenv('AGY_LOGIN_DIR', str(tmp_path / 'agy'))
    command = propose.container(agy, scratch, 'x')
    assert command[command.index('image-agy'):] == [
        'image-agy',
        'sh',
        '-c',
        'exec agy --dangerously-skip-permissions --print-timeout 24h --add-dir "$PWD" '
        '--model gemini-4-neon-xhigh --prompt="$(cat)"',
    ]
    assert proposers.ADAPTERS['agy'].command(dict(agy, model='gemini-4-neon'))[-1].endswith(
        '--model gemini-4-neon --effort xhigh --prompt="$(cat)"'
    )
    assert volumes(command)[-1] == f'{tmp_path}/agy:/tmp/.gemini:rw'
    install = proposers.ADAPTERS['agy'].dockerfile
    for url, digest in proposers.AGY_BUILDS.values():
        assert url in install and digest in install
    assert 'sha512sum -c' in install and f'= {proposers.AGY_VERSION}' in install
    # claude: its credentials file only.
    claude = dict(cli='claude', model='claude-opus-5-5', effort='default')
    (tmp_path / 'claude').mkdir()
    monkeypatch.setenv('CLAUDE_LOGIN_DIR', str(tmp_path / 'claude'))
    with pytest.raises(ValueError, match='No Claude Code login in'):
        propose.container(claude, scratch, 'x')
    (tmp_path / 'claude/.credentials.json').write_text('{}')
    command = propose.container(claude, scratch, 'x')
    assert command[command.index('image-claude'):] == [
        'image-claude',
        'claude',
        '-p',
        '--dangerously-skip-permissions',
        '--model',
        'claude-opus-5-5',
    ]
    assert volumes(command)[-1] == f'{tmp_path}/claude:/claude:rw'
    assert 'CLAUDE_CONFIG_DIR=/claude' in command
    assert f'@anthropic-ai/claude-code@{proposers.CLAUDE_VERSION}' in proposers.ADAPTERS['claude'].dockerfile
    # pi: the provider's key passed by name, never by value.
    pi = dict(cli='pi', model='openrouter/deepseek/deepseek-v4.1-flash-1017', effort='low')
    monkeypatch.delenv('OPENROUTER_API_KEY', raising=False)
    with pytest.raises(ValueError, match='Set OPENROUTER_API_KEY'):
        propose.container(pi, scratch, 'x')
    monkeypatch.setenv('OPENROUTER_API_KEY', 'secret-value')
    command = propose.container(pi, scratch, 'x')
    assert command[command.index('image-pi'):] == [
        'image-pi',
        'pi',
        '-p',
        '--provider',
        'openrouter',
        '--model',
        'deepseek/deepseek-v4.1-flash-1017',
        '--thinking',
        'low',
        '--no-session',
    ]
    assert '--env' in command and 'OPENROUTER_API_KEY' in command and not any('secret-value' in part for part in command)
    assert f"@earendil-works/pi-coding-agent@{daydream_build.BUILD['pi_cli']}" in proposers.ADAPTERS['pi'].dockerfile
    # Every CLI's image differs, and none holds Daydream.
    assert len({adapter.image for adapter in proposers.ADAPTERS.values()}) == len(proposers.ADAPTERS)


@pytest.mark.parametrize(
    'slot, message',
    [
        (dict(cli='agy', model='gemini-4-neon-xhigh', effort='high'), 'names effort xhigh, but the slot.s effort is high'),
        (dict(cli='agy', model='default', effort='xhigh'), 'agy needs an explicit model'),
        (dict(cli='claude', model='claude-opus-5-5', effort='high'), 'passes no effort'),
        (dict(cli='pi', model='deepseek-v4.1-flash', effort='default'), 'a pi model is <provider>/<model id>'),
        (dict(cli='cursor', model='m', effort='default'), 'cli must be one of'),
    ],
)
def test_proposer_settings_an_adapter_cant_take_are_refused(slot, message):
    with pytest.raises(ValueError, match=message):
        proposers.adapter(slot)
    assert proposers.agy_effort(dict(cli='agy', model='gemini-4-neon-xhigh', effort='default')) == 'xhigh'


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
    assert result['proposal'], result['refusals']
    assert git(result['worktree'], 'show', '--name-status', '--format=', 'HEAD').split('\n') == [
        'A\tdaydream/prompts',
        'D\tdaydream/prompts/review.py',
    ]


def test_a_link_in_the_baseline_is_kept_and_a_folder_may_replace_it(tmp_path, git, pack, monkeypatch):
    source = tmp_path / 'linked'
    source.mkdir()
    git(source, 'init', '-q', '-b', 'main')
    (source / 'docs').mkdir()
    (source / 'docs/guide.md').write_text('Guide\n')
    (source / 'CLAUDE.md').symlink_to('AGENTS.md')
    base = commit(git, source, DAYDREAM)
    git(tmp_path, 'clone', '-q', '--bare', str(source), str(tmp_path / 'linked.git'))
    for number, edits, files in (
        (1, [EFFORT], ['daydream/config.py']),
        (2, [{'CLAUDE.md': None}, {'CLAUDE.md/notes.md': 'Notes\n'}], ['CLAUDE.md', 'CLAUDE.md/notes.md']),
    ):
        launch, _ = stand_in(tmp_path / f'linked-{number}', [dict(edits=edits, proposal=proposal(files=files))])
        monkeypatch.setattr(propose, 'launch', launch)
        monkeypatch.setattr(propose, 'stop', lambda name: None)
        result = propose.propose(
            f'run-{number}',
            base,
            pack,
            settings.load(),
            root=tmp_path / 'suite',
            url=str(tmp_path / 'linked.git'),
            timeout=30,
        )
        assert result['proposal'] and result['diff']['files'] == len(files)
    assert git(Path(result['worktree']), 'show', '--name-status', '--format=', 'HEAD').split('\n') == [
        'D\tCLAUDE.md',
        'A\tCLAUDE.md/notes.md',
    ]


def test_in_repo_dir_harness_exports_only_harness_subdir_and_excludes_check_and_holdout_lists(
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
    agent_toml.parent.mkdir(parents=True)
    (tmp_path / 'toy/proposer.md').write_text('## Toy adapter guidance\n\nEdit `adapters/toy/harness/` only.\n')
    (tmp_path / 'toy/seeds.md').write_text('# Toy seeds\n\nTry 2 steps.\n')
    agent_toml.write_text(
        f'''
name = "toy"
records_dataset = "existentialbirds/loop-runs-toy"
noise_record_path = "toy/noise.json"
stage_names = ["plan", "act"]

[primary_metric]
name = "pass_rate"
direction = "maximize"
target_gain = 0.05

[[guards]]
name = "latency"
metric = "seconds_per_case"
direction = "minimize"
margin_kind = "absolute"
margin_value = 10.0

[[slots]]
role = "solver"
comparable = true
[slots.config]
model = "toy-1"

[[slots]]
role = "proposer"
comparable = false
[slots.config]
cli = "codex"
model = "gpt-6.2-sol"
effort = "default"

[budgets]
rounds_max = 3
iteration_max_cost_usd_equiv = 5.0
iteration_max_wall_hours = 1.0
run_max_iterations = 5
run_max_cost_usd_equiv = 20.0
run_max_wall_hours = 2.0
plateau_iterations = 2
invalid_streak_stop = 2
limit_backoff_minutes = 5.0
max_unmerged_winners = 1
concurrency = 1
trial_retries = 0
trial_max_wall_seconds = 30

[splits]
corpus_version = "toy-v1"
min_matched_fraction = 1.0
holdout_rounds = 2
holdout_max_uses = 5
baseline_max_age_days = 7.0
keep_rejected_jobs = 1
futility_stop = false
accept_z = 2.0
climb_cases = ["toy-c1", "toy-c2"]
check_cases = ["toy-c3"]

[harness]
layout = "in_repo_dir"
location = "adapters/toy/harness"
baseline_commit = "{base}"
editable_paths = ["adapters/toy/harness/"]
protected_paths = ["splits/*"]
max_diff_files = 2
max_diff_lines = 50
gate_timeout_seconds = 30
'''
    )
    loaded = settings.load(agent_toml)
    toy_pack = make_pack(tmp_path / 'toy-pack', loaded, case_id='toy-c1', labels_ref=None)
    toy_proposal = {
        'hypothesis': 'Two planning steps solve more cases.',
        'category': 'planning_depth',
        'diagnosis': {
            'bottleneck_stage': 'plan',
            'intended_behaviour': 'Plan sufficient steps before acting.',
            'observed_signal': 'Case failed in ev:toy:toy-c1:missed:0.',
            'corrective_edit': 'Increase STEPS from 1 to 2.',
        },
        'change': {'pattern': 'two-step-plan', 'description': 'Increase planning steps to 2.'},
        'prediction': 'pass_rate rises by 0.1.',
        'quality_guardrails': ['Keep seconds_per_case within 10s.'],
        'rejection_criterion': 'pass_rate does not improve.',
        'evidence': ['cases/toy-c1.json#/missed/0'],
        'files': ['adapters/toy/harness/agent.py'],
        'message': 'feat(toy): use two planning steps',
    }
    monkeypatch.setattr(propose, 'ROOT', tmp_path / 'suite')
    monkeypatch.setattr(propose, 'stop', lambda name: None)
    launch, calls = stand_in(
        tmp_path / 'toy-proposer',
        [dict(edits=[{'adapters/toy/harness/agent.py': 'STEPS = 2\n'}], proposal=toy_proposal)],
        expected_slot=loaded['proposer'],
    )
    monkeypatch.setattr(propose, 'launch', launch)
    result = propose.propose('toy-run', base, toy_pack, loaded, root=tmp_path / 'suite', url=str(repo))
    evidence._set_mode(toy_pack, 0o644, 0o755)
    assert result['proposal'] == toy_proposal
    recorded = calls()[0]
    # Only the harness subdirectory entered /work: check and held-out lists never went in.
    assert recorded['files'] == ['adapters/toy/harness/agent.py', 'adapters/toy/harness/helper.py']
    assert 'Toy adapter guidance' in recorded['prompt'] and 'Try 2 steps.' in recorded['prompt']
    assert (Path(result['worktree']) / 'splits/check.txt').read_text() == 'secret-check-case\n'
    assert git(Path(result['worktree']), 'show', '--name-status', '--format=', 'HEAD') == 'M\tadapters/toy/harness/agent.py'


def test_in_repo_dir_worktree_resolves_origin_branch_over_stale_local_main(tmp_path, git):
    origin = tmp_path / 'origin.git'
    primary = tmp_path / 'primary'
    wt = tmp_path / 'wt'
    other = tmp_path / 'other'

    git(tmp_path, 'init', '-q', '--bare', '-b', 'main', str(origin))
    git(tmp_path, 'clone', '-q', str(origin), str(primary))
    c1 = commit(git, primary, {'adapters/toy/harness/agent.py': 'STEPS = 1\n'})
    git(primary, 'push', '-q', 'origin', 'main')

    git(primary, 'worktree', 'add', '-q', '-b', 'feature', str(wt), 'main')

    git(tmp_path, 'clone', '-q', str(origin), str(other))
    c2 = commit(git, other, {'adapters/toy/harness/agent.py': 'STEPS = 2\n'})
    git(other, 'push', '-q', 'origin', 'main')
    git(wt, 'fetch', '-q', 'origin')

    assert git(wt, 'rev-parse', 'refs/heads/main') == c1
    assert git(wt, 'rev-parse', 'refs/remotes/origin/main') == c2

    agent_toml = wt / 'adapters/toy/agent.toml'
    agent_toml.parent.mkdir(parents=True, exist_ok=True)
    agent_toml.write_text(
        (ROOT / 'adapters/toy/agent.toml').read_text(encoding='utf-8'),
        encoding='utf-8',
    )
    loaded = settings.load(agent_toml)
    suite_root = tmp_path / 'suite'

    repo_cache, base, subdir = propose.prepare_repository(loaded, None, suite_root)
    assert base == c2
    assert subdir == 'adapters/toy/harness'
    assert repo_cache == suite_root / '.cache/loop/toy/repo'

    # Even with an existing cache clone, advancing origin/main in the worktree resolves the new commit.
    c3 = commit(git, other, {'adapters/toy/harness/agent.py': 'STEPS = 3\n'})
    git(other, 'push', '-q', 'origin', 'main')
    git(wt, 'fetch', '-q', 'origin')

    _, base_next, _ = propose.prepare_repository(loaded, None, suite_root)
    assert base_next == c3

    # Local repositories without an origin remote still resolve local main.
    local_only = tmp_path / 'local-only'
    local_only.mkdir()
    git(local_only, 'init', '-q', '-b', 'main')
    local_base = commit(git, local_only, {'adapters/toy/harness/agent.py': 'STEPS = 1\n'})
    local_toml = local_only / 'adapters/toy/agent.toml'
    local_toml.parent.mkdir(parents=True, exist_ok=True)
    local_toml.write_text(
        (ROOT / 'adapters/toy/agent.toml').read_text(encoding='utf-8'),
        encoding='utf-8',
    )
    _, fallback_base, _ = propose.prepare_repository(settings.load(local_toml), None, tmp_path / 'suite-local')
    assert fallback_base == local_base


def test_a_failure_to_start_the_proposer_leaves_no_worktree_or_branch_behind(
    tmp_path, remote, pack, monkeypatch, capsys, git
):
    monkeypatch.setattr(propose, 'ROOT', tmp_path / 'suite')
    loaded = settings.load(**{'harness.location': str(remote[0]), 'harness.baseline_commit': remote[2]})
    monkeypatch.setattr(settings, 'load', lambda *a, **kw: loaded)

    def no_docker(argv, scratch, name):
        raise FileNotFoundError('docker')

    monkeypatch.setattr(propose, 'launch', no_docker)
    monkeypatch.setattr(propose, 'stop', lambda name: None)
    for _ in range(2):
        assert propose.main(['--run', 'run-a', '--baseline', remote[2], '--evidence', str(pack)]) == 2
        assert 'FileNotFoundError' in json.loads(capsys.readouterr().out)['error']
    assert not (tmp_path / 'suite/.cache/loop/worktrees/run-a-1').exists()
    cache_repo = tmp_path / 'suite/.cache/loop/daydream'
    assert git(cache_repo, 'branch', '--list', 'loop/*') == ''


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


def test_no_daydream_url_skill_category_or_adapter_imports_in_core_propose():
    propose_source = (ROOT / 'loop/propose.py').read_text(encoding='utf-8')
    tree = ast.parse(propose_source)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            assert not any(a.name.startswith(('benchmarks', 'adapters')) for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            assert not node.module.startswith(('benchmarks', 'adapters'))

    core_prompt = (ROOT / 'loop/proposer.md').read_text(encoding='utf-8')
    core_seeds = (ROOT / 'loop/seeds.md').read_text(encoding='utf-8')
    forbidden_terms = (
        'daydream',
        'daydream-trace-analysis',
        'reviewbench',
        *review_evidence.CATEGORIES,
    )
    for label, text in (('loop/propose.py', propose_source), ('loop/proposer.md', core_prompt), ('loop/seeds.md', core_seeds)):
        for term in forbidden_terms:
            pattern = re.compile(rf'(?<![A-Za-z0-9_-]){re.escape(term)}(?![A-Za-z0-9_-])', re.IGNORECASE)
            assert not pattern.search(text), f'Forbidden review/daydream term {term!r} found in {label}'
