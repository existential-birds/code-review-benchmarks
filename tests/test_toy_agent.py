"""The toy date-normalization agent, run offline through the real loop on recorded responses."""
from __future__ import annotations

from dataclasses import asdict, replace
import json
import os
from pathlib import Path
import shutil
import socket
import sys
from typing import Any

from jsonschema import Draft202012Validator, FormatChecker
import pytest

from adapters.toy import (
    ToyAdapter,
    confirm as toy_confirm,
    corpus as toy_corpus,
    evidence as toy_evidence,
    guard as toy_guard,
    runner as toy_runner,
)
from loop import (
    contract,
    ledger,
    paths as loop_paths,
    propose,
    records,
    replay,
    rounds,
    run as loop_run,
    settings,
)

ROOT = Path(__file__).resolve().parents[1]
TOY_AGENT_TOML = ROOT / 'adapters/toy/agent.toml'
HARNESS = 'adapters/toy/harness'
SOLVER, FORMATTER, GRAPH = f'{HARNESS}/prompts/solver.md', f'{HARNESS}/prompts/formatter.md', f'{HARNESS}/graph.json'
MODEL = 'deepseek/deepseek-v4.1-flash-1017'

IMPROVED_SOLVER = 'Write the date in {{ task }} as YYYY-MM-DD.\n'
IMPROVED_FORMATTER = 'Output only the date YYYY-MM-DD from {{ draft_date }}.\n'
WORSENED_FORMATTER = 'Explain the date in {{ draft_date }} in a sentence.\n'


def _write_responses(path: Path) -> None:
    """Record what the improved and worsened prompts get back, for every case of the three splits."""
    recorded = toy_runner.RecordedBackend()
    responses: dict[str, dict[str, Any]] = {}

    def answer(prompt: str, name: str, value: str, content: str) -> None:
        rendered = prompt.replace('{{ ' + name + ' }}', value)
        responses[toy_runner.prompt_hash(MODEL, rendered)] = {
            'content': content, 'input_tokens': 16, 'output_tokens': 4, 'cost_usd': 0.0001}

    solver = (ROOT / SOLVER).read_text(encoding='utf-8')
    for case in (case for cases in toy_corpus.generate_corpus().values() for case in cases):
        answer(IMPROVED_SOLVER, 'task', case.input_text, case.expected)
        answer(IMPROVED_FORMATTER, 'draft_date', case.expected, case.expected)
        draft = recorded.complete(MODEL, solver.replace('{{ task }}', case.input_text)).content.strip()
        answer(WORSENED_FORMATTER, 'draft_date', draft, f'The date is {draft}, as far as can be told.')
    path.write_text(json.dumps({'responses': responses}), encoding='utf-8')


def _copy_toy(destination: Path) -> None:
    shutil.copytree(ROOT / 'adapters/toy', destination / 'adapters/toy', ignore=shutil.ignore_patterns('__pycache__'))


def _commit(git: Any, repo: Path) -> str:
    git(repo, 'add', '-A')
    git(repo, 'commit', '-q', '-m', 'Change')
    return git(repo, 'rev-parse', 'HEAD')


def _propose(monkeypatch: pytest.MonkeyPatch, *plans: dict[str, str]) -> None:
    """Have each proposer in turn make the next plan's edits."""
    remaining = list(plans)

    def launch(slot: dict[str, str], scratch: Path, name: str) -> list[str]:
        del slot, name
        edits = remaining.pop(0)
        for file, content in edits.items():
            (scratch / 'work' / file).write_text(content, encoding='utf-8')
        (scratch / 'out/proposal.json').write_text(json.dumps({
            'schema_version': contract.SCHEMA_VERSIONS['proposal'],
            'hypothesis': 'Stating the format resolves the missed dates.',
            'category': f'category-{len(remaining)}',
            'diagnosis': {
                'bottleneck_stage': 'solver',
                'intended_behaviour': 'Every date comes back as YYYY-MM-DD.',
                'observed_signal': 'index.json ranks the dotted and ordinal dates as missed.',
                'corrective_edit': 'State the format in the prompts.',
            },
            'change': {'pattern': f'pattern-{len(remaining)}', 'description': 'State the format.'},
            'prediction': 'Accuracy rises.',
            'quality_guardrails': ['output_length stays under 32'],
            'rejection_criterion': 'Accuracy does not rise.',
            'evidence': ['index.json'],
            'files': sorted(edits),
            'message': 'feat(toy): state the date format',
        }), encoding='utf-8')
        return [sys.executable, '-c', '']

    monkeypatch.setattr(propose, 'launch', launch)
    monkeypatch.setattr(propose, 'stop', lambda name: None)


@pytest.fixture
def toy_repo(tmp_path: Path, git: Any, real_git: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A repository holding the toy agent, with recorded responses in place of the model and the network cut off."""
    def refuse(*arguments: object, **options: object) -> None:
        raise AssertionError('The toy agent reached for the network')

    monkeypatch.setattr(socket, 'getaddrinfo', refuse)
    monkeypatch.setattr(socket.socket, 'connect', refuse)
    repo = tmp_path / 'repo'
    _copy_toy(repo)
    git(repo, 'init', '-q', '-b', 'main')
    _commit(git, repo)
    # The held-out confirmation is its own process, and finds Git on PATH.
    monkeypatch.setenv('PATH', f'{real_git.parent}{os.pathsep}{os.environ["PATH"]}')
    monkeypatch.chdir(repo)
    monkeypatch.setattr(loop_run, 'LOCKS', tmp_path)
    _write_responses(tmp_path / 'responses.json')
    monkeypatch.setenv('TOY_BACKEND', 'recorded')
    monkeypatch.setenv('TOY_RECORDED_RESPONSES', str(tmp_path / 'responses.json'))
    return repo


def test_a_run_refuses_a_broken_graph_rejects_a_worse_prompt_and_confirms_a_better_one(
    tmp_path: Path, toy_repo: Path, local_records_hub: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    graph = json.loads((toy_repo / GRAPH).read_text(encoding='utf-8'))
    _propose(monkeypatch, {GRAPH: json.dumps({**graph, 'edges': []})}, {FORMATTER: WORSENED_FORMATTER},
             {SOLVER: IMPROVED_SOLVER, FORMATTER: IMPROVED_FORMATTER})
    agent_toml = toy_repo / 'adapters/toy/agent.toml'
    assert loop_run.main(['--run', 'toy-run', '--agent', str(agent_toml), '--set', 'max_proposal_attempts=1',
                          '--set', 'run_max_iterations=3'], root=toy_repo) == 0

    paths = loop_paths.agent_paths(toy_repo, 'toy')
    run_dir = paths.run_dir('toy-run')
    entries, _ = ledger.verify(run_dir)
    assert [entry['kind'] for entry in entries] == [
        'run-start', 'iteration', 'iteration', 'iteration', 'confirmation', 'stop']
    broken, worse, better, confirmation, stop = (ledger._body(entry) for entry in entries[1:])

    assert broken['verdict']['verdict'] == 'invalid' and broken['cost']['trials'] == 0
    assert {refusal['check'] for refusal in broken['validation']['refusals']} == {
        'graph_spec.unresolved_template_variable', 'graph_spec.unreachable_node'}
    assert worse['verdict']['verdict'] == 'rejected'
    assert worse['scores']['climb']['gain']['accuracy'] == pytest.approx(-0.5) and 'check' not in worse['scores']
    assert better['verdict']['verdict'] == 'accepted-on-dev'
    assert [better['scores'][split]['gain']['accuracy'] for split in ('climb', 'check')] == pytest.approx([0.5, 0.5])
    assert {name: guard['candidate'] for name, guard in better['scores']['check']['guards'].items()} == pytest.approx(
        {'cost_per_case': 0.0002, 'unfinished': 0, 'output_length': 10})
    assert confirmation == {'iteration': 3, 'verdict': 'confirmed'}
    assert stop['reason'] == 'winner-awaiting-merge' and (run_dir / 'land/3.md').is_file()

    # The records a clean machine pulls replay to the same verdicts.
    loaded = settings.load(agent_toml)
    pulled = Path(records.pull_run('toy-run', loaded, root=tmp_path / 'clean')['run_dir'])
    replayed = replay.replay(pulled, loaded=loaded, root=tmp_path / 'clean')
    assert [item['verdict'] for item in replayed['iterations']] == ['invalid', 'rejected', 'accepted-on-dev']

    # Nothing the run leaves names a held-out case or quotes its input; the climb cases show the search works.
    left = [path.read_bytes() for folder in (run_dir, paths.artifacts_dir, paths.evidence_dir, paths.logs_dir,
                                             paths.confirmations_dir, local_records_hub, pulled)
            for path in folder.rglob('*') if path.is_file()]
    corpus = toy_corpus.generate_corpus()
    assert all(any(case.case_id.encode() in data for data in left) for case in corpus['climb'])
    held_out = [text.encode() for case in corpus['holdout'] for text in (case.case_id, case.input_text)]
    assert [text for text in held_out if any(text in data for data in left)] == []

    # What the run wrote is what the published schemas describe, and none takes a held-out score.
    trial = rounds.read_trial_record(next((paths.artifacts_dir / 'toy-run-3-climb').rglob('trials/*/*.json')))
    written = {
        'trial_record': asdict(trial),
        'round_summary': json.loads((paths.artifacts_dir / 'toy-run-3-climb/summary.json').read_text()),
        'evidence_pack': json.loads((paths.evidence_dir / 'toy-run-baseline/index.json').read_text()),
        'proposal': better['proposal'],
        'snapshot_manifest': json.loads((run_dir / 'snapshots/iter-3/manifest.json').read_text()),
        'ledger_entry': entries[4],
    }
    for name, record in written.items():
        schema = Draft202012Validator(contract.load_schema(name), format_checker=FormatChecker())
        schema.validate(json.loads(json.dumps(record)))
        assert not schema.is_valid({**record, 'holdout_score': 0.9}), name
    for entry in entries:
        Draft202012Validator(contract.load_schema('ledger_entry'), format_checker=FormatChecker()).validate(entry)
    scores = {**better['scores'], 'holdout': better['scores']['check']}
    leaking = [('ledger_entry', {**entries[4], 'payload': {**confirmation, 'holdout_score': 0.9}}),
               ('ledger_entry', {**entries[3], 'payload': {**better, 'scores': scores}}),
               ('evidence_pack', {**written['evidence_pack'], 'split': 'check'}),
               # Nor a run whose baseline is unknown.
               *(('ledger_entry', {**entries[0], 'payload': {
                   **ledger._body(entries[0]), 'baseline': unknown, 'baseline_commit': None}})
                 for unknown in (None, {}, {'build_id': ''}))]
    for name, record in leaking:
        assert not Draft202012Validator(contract.load_schema(name)).is_valid(record), name

    # A proposal names all four parts of its diagnosis, and a trial may be left incomplete.
    proposal = Draft202012Validator(contract.load_schema('proposal'))
    diagnosis = better['proposal']['diagnosis']
    for part in diagnosis:
        kept = {name: text for name, text in diagnosis.items() if name != part}
        assert not proposal.is_valid({**better['proposal'], 'diagnosis': kept}), part
    unfinished = json.loads(json.dumps(asdict(replace(trial, status='incomplete', scored=False))))
    Draft202012Validator(contract.load_schema('trial_record')).validate(unfinished)


def test_the_held_out_cases_are_apart_from_the_dev_cases_and_only_confirmation_reads_them(tmp_path: Path) -> None:
    dev = json.loads((ROOT / 'adapters/toy/cases.json').read_text(encoding='utf-8'))
    held_out = json.loads(toy_confirm.HOLDOUT_PATH.read_text(encoding='utf-8'))['cases']
    for key in ('case_id', 'input', 'expected'):
        assert not {case[key] for case in dev['climb'] + dev['check']} & {case[key] for case in held_out}

    with pytest.raises(ValueError, match="Refusing non-dev split 'holdout'"):
        toy_corpus.load_cases('holdout')  # type: ignore[arg-type]
    with pytest.raises(RuntimeError, match='ConfirmContext'):
        toy_confirm._read_holdout_records()

    agent = settings.load(TOY_AGENT_TOML).agent
    adapter = ToyAdapter()
    climb = adapter.conformance_fixtures(agent, tmp_path).climb_records
    check = contract.TrialRecord(**{**vars(climb[0]), 'stage': 'check', 'case_id': agent.splits.check_cases[0]})
    with pytest.raises(ValueError, match='Refusing non-climb record'):
        toy_evidence.fill_evidence_pack(agent, [*climb, check], adapter.score_trial_records(agent, climb, 'climb'),
                                        tmp_path / 'pack')


def test_a_failed_or_missing_trial_is_unfinished_and_never_scored(tmp_path: Path) -> None:
    agent = settings.load(TOY_AGENT_TOML).agent
    adapter = ToyAdapter()
    wrong = [replace(record, metrics={**record.metrics, 'accuracy': 0.0}) for record
             in adapter.conformance_fixtures(agent, tmp_path).climb_records if record.round_number == 1]
    failed = replace(wrong[0], status='failed', scored=False, metrics={**wrong[0].metrics, 'accuracy': 1.0})
    summary = adapter.score_trial_records(agent, [failed, *wrong[2:]], 'climb')
    entry, = summary.rounds
    assert (entry.expected, entry.evaluated, entry.failed, entry.missing) == (30, 28, 1, 1)
    assert (entry.metrics['accuracy'], entry.metrics['unfinished']) == (0.0, 2.0)
    assert {case for case, (score,) in summary.cases.items() if score is None} == {
        wrong[0].case_id, wrong[1].case_id}


@pytest.mark.parametrize('right, changes, cases, verdict', [
    (17, {'output_length': 32.0}, 30, 'confirmed'),
    (16, {}, 30, 'not-confirmed'),
    (14, {}, 30, 'not-confirmed'),
    (13, {}, 30, 'regressed'),
    (30, {'output_length': 33.0}, 30, 'not-confirmed'),
    (30, {'cost_per_case': 0.0003}, 30, 'not-confirmed'),
    (30, {}, 15, 'not-confirmed'),
], ids=['better', 'better-within-noise', 'worse-within-noise', 'worse', 'too-long', 'too-dear', 'half-unfinished'])
def test_confirmation_takes_a_gain_beyond_noise_within_every_guard(
    tmp_path: Path, right: int, changes: dict[str, float], cases: int, verdict: str,
) -> None:
    """Against a baseline right on 14, 15 and 16 of 30 cases in its rounds, whose noise is worth 1.2 cases."""
    agent = settings.load(TOY_AGENT_TOML).agent
    adapter = ToyAdapter()
    records = adapter.conformance_fixtures(agent, tmp_path).climb_records
    order = sorted({record.case_id for record in records})

    def score(right: tuple[int, ...], cases: int = 30, **metrics: float) -> contract.RoundSummary:
        return adapter.score_trial_records(agent, [
            replace(record, metrics={
                **record.metrics, 'accuracy': float(order.index(record.case_id) < right[record.round_number - 1]),
                **metrics})
            for record in records if order.index(record.case_id) >= 30 - cases], 'climb')

    assert toy_confirm._decide_confirmation(
        score((14, 15, 16)), score((right,) * 3, cases, **changes), agent) == verdict


@pytest.mark.parametrize('edit, checks', [
    (lambda harness, graph: (harness / 'graph.json').write_text('{not json'), ['graph_spec.format']),
    (lambda harness, graph: graph['nodes'][0].update(tools=['shell']), ['graph_spec.unknown_tool']),
    (lambda harness, graph: (harness / 'prompts/solver.md').unlink(), ['prompt_template']),
    (lambda harness, graph: (harness / 'prompts/solver.md').write_text(' \n'), ['prompt_template']),
    (lambda harness, graph: graph['nodes'][0].update(prompt_template='../solver.md'), ['prompt_template']),
    (lambda harness, graph: (graph['nodes'][1].update(role='verifier'), graph['edges'][0].update(target='verifier')),
     ['graph_spec.stage_name']),
    (lambda harness, graph: (harness / 'link.md').symlink_to('/etc/hosts'), ['symlink']),
], ids=['bad-json', 'unknown-tool', 'missing-prompt', 'empty-prompt', 'prompt-outside', 'undeclared-stage', 'link'])
def test_a_malformed_harness_is_refused_for_what_is_wrong_with_it(tmp_path: Path, git: Any, edit: Any,
                                                                  checks: list[str]) -> None:
    repo = tmp_path / 'repo'
    _copy_toy(repo)
    git(repo, 'init', '-q', '-b', 'main')
    base = _commit(git, repo)
    graph_path = repo / GRAPH
    graph = json.loads(graph_path.read_text(encoding='utf-8'))
    before = json.dumps(graph)
    edit(repo / HARNESS, graph)
    if json.dumps(graph) != before:
        graph_path.write_text(json.dumps(graph), encoding='utf-8')
    result = toy_guard.validate_candidate(settings.load(TOY_AGENT_TOML).agent, repo, base, _commit(git, repo))
    assert not result.accepted and [refusal.check for refusal in result.refusals] == checks


def test_a_live_run_needs_the_key_and_sends_it_to_the_configured_gateway(monkeypatch: pytest.MonkeyPatch) -> None:
    agent = settings.load(TOY_AGENT_TOML).agent
    for name in ('TOY_BACKEND', 'TOY_RECORDED_RESPONSES', 'OPENROUTER_API_KEY', 'OPENAI_API_KEY'):
        monkeypatch.delenv(name, raising=False)
    with pytest.raises(RuntimeError, match='export OPENROUTER_API_KEY'):
        ToyAdapter().check_prerequisites(agent)

    monkeypatch.setenv('OPENROUTER_API_KEY', 'sk-or-test-123')
    monkeypatch.setenv('OPENAI_BASE_URL', 'https://gateway.invalid/v1')
    ToyAdapter().check_prerequisites(agent)
    request = toy_runner.resolve_backend(agent).build_request(MODEL, 'Normalize 2024/3/5')  # type: ignore[attr-defined]
    assert request.full_url == 'https://gateway.invalid/v1/chat/completions'
    assert request.get_header('Authorization') == 'Bearer sk-or-test-123'
    body = json.loads(request.data)
    assert (body['model'], body['messages']) == (MODEL, [{'role': 'user', 'content': 'Normalize 2024/3/5'}])


def test_the_baseline_is_origin_main_even_where_local_main_is_behind(tmp_path: Path, git: Any, real_git: Path,
                                                                     monkeypatch: pytest.MonkeyPatch) -> None:
    primary, worktree = tmp_path / 'primary', tmp_path / 'worktree'
    git(tmp_path, 'init', '-q', '--bare', '-b', 'main', 'origin.git')
    git(tmp_path, 'clone', '-q', 'origin.git', 'primary')
    _copy_toy(primary)
    behind = _commit(git, primary)
    (primary / SOLVER).write_text('Solve {{ task }} as origin has it.\n', encoding='utf-8')
    ahead = _commit(git, primary)
    git(primary, 'push', '-q', 'origin', 'main')
    git(primary, 'reset', '-q', '--hard', behind)
    git(primary, 'worktree', 'add', '-q', '-b', 'feature', str(worktree), 'main')

    monkeypatch.setenv('PATH', f'{real_git.parent}{os.pathsep}{os.environ["PATH"]}')
    monkeypatch.chdir(worktree)
    loaded = settings.load(worktree / 'adapters/toy/agent.toml')
    # The loop's own clone takes its main from the local one.
    propose.prepare_repository(loaded, None, worktree)
    assert ToyAdapter(root=worktree).baseline_build(loaded.agent).commit == ahead
    harness = toy_confirm._extract_harness_from_git(loaded.agent.harness.baseline_commit, loaded.agent,
                                                    tmp_path / 'extracted')
    assert (harness / 'prompts/solver.md').read_text(encoding='utf-8') == 'Solve {{ task }} as origin has it.\n'
