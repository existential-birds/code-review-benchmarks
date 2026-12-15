"""Comprehensive offline tests for the toy date-normalization agent (#784).

Covers:
1. Full offline iteration (scripted proposer -> guard -> validate -> build -> smoke ->
   climb -> check -> isolated confirm -> dry-run land -> ledger -> snapshot ->
   LocalRecordsHub push/pull -> offline replay) with network sockets blocked,
   ending ``accepted-on-dev`` and ``confirmed``.
2. Second scripted proposer that worsens the prompt -> ends ``rejected``.
3. Third scripted proposer that breaks the ``loop_spec`` graph -> refused before
   any trial (``invalid`` / validation refusal).
4. ``python -m loop conformance --agent adapters/toy/agent.toml`` passing both
   via ``loop_conformance`` pytest plugin and CLI subprocess with sockets blocked.
5. Held-out isolation, static ``validate_candidate`` refusals, and live-readiness checks.
"""
from __future__ import annotations

import ast
from datetime import date
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
from typing import Any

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
    __main__ as loop_cli,
    confirm as loop_confirm,
    contract,
    ledger,
    paths as loop_paths,
    propose,
    records,
    replay,
    restore,
    run as loop_run,
    settings,
)

ROOT = Path(__file__).resolve().parents[1]
TOY_AGENT_TOML = ROOT / 'adapters/toy/agent.toml'
TOY_FILES = (
    'adapters/toy/__init__.py',
    'adapters/toy/adapter.py',
    'adapters/toy/agent.toml',
    'adapters/toy/cases.json',
    'adapters/toy/confirm.py',
    'adapters/toy/corpus.py',
    'adapters/toy/evidence.py',
    'adapters/toy/guard.py',
    'adapters/toy/holdout.json',
    'adapters/toy/metrics.py',
    'adapters/toy/noise.json',
    'adapters/toy/recorded_responses.json',
    'adapters/toy/runner.py',
    'adapters/toy/harness/graph.json',
    'adapters/toy/harness/prompts/solver.md',
    'adapters/toy/harness/prompts/formatter.md',
)

IMPROVED_SOLVER_PROMPT = (
    'Parse the calendar date in {{ task }} into strict ISO 8601 format (YYYY-MM-DD).\n'
    'Strip weekdays, ordinal suffixes (st/nd/rd/th), and parenthetical notes.\n'
    'Zero-pad month and day, and convert dot/slash/compact YYYYMMDD forms to YYYY-MM-DD.\n'
)
IMPROVED_FORMATTER_PROMPT = (
    'Output ONLY the exact 10-character ISO 8601 date YYYY-MM-DD from {{ draft_date }}.\n'
)
WORSENED_FORMATTER_PROMPT = (
    'Wrap the normalized date in a full verbose explanation sentence for {{ draft_date }}.\n'
)

STAND_IN_PROPOSER = r'''import json, pathlib, sys
plan_path, scratch = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2])
step = json.loads(plan_path.read_text(encoding='utf-8'))
prompt = sys.stdin.read()
assert '$WORK' in prompt and '$PACK' in prompt
work = scratch / 'work'
for rel, content in step.get('edits', {}).items():
    target = work / rel
    if content is None:
        target.unlink()
    else:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding='utf-8')
(scratch / 'out' / 'proposal.json').write_text(json.dumps(step['proposal']), encoding='utf-8')
'''


def _block_sockets(monkeypatch: pytest.MonkeyPatch) -> None:
    class _BlockedSocket(socket.socket):
        def __init__(self, *args: object, **kwargs: object) -> None:
            raise AssertionError(f'Network sockets are blocked in offline toy test: {args!r} {kwargs!r}')

    def _deny(*args: object, **kwargs: object) -> object:
        raise AssertionError(f'Network sockets are blocked in offline toy test: {args!r} {kwargs!r}')

    monkeypatch.setattr(socket, 'socket', _BlockedSocket)
    monkeypatch.setattr(socket, 'create_connection', _deny)


def _build_test_cassette(dest: Path) -> Path:
    """Create a recorded-response cassette covering improved and worsened prompts across all 90 cases."""
    model = 'deepseek/deepseek-v4.1-flash-1017'
    splits = toy_corpus.generate_corpus(seed=toy_corpus.DEFAULT_SEED)
    responses: dict[str, dict[str, Any]] = {}

    for split_cases in splits.values():
        for case in split_cases:
            # Improved solver + formatter -> exact YYYY-MM-DD
            s_prompt_good = toy_runner._render_template(IMPROVED_SOLVER_PROMPT, {'task': case.input_text})
            f_prompt_good = toy_runner._render_template(IMPROVED_FORMATTER_PROMPT, {'draft_date': case.expected})
            responses[toy_runner.prompt_hash(model, s_prompt_good)] = {
                'content': case.expected,
                'input_tokens': 30,
                'output_tokens': 4,
                'cost_usd': 0.0001,
            }
            responses[toy_runner.prompt_hash(model, f_prompt_good)] = {
                'content': case.expected,
                'input_tokens': 16,
                'output_tokens': 4,
                'cost_usd': 0.0001,
            }

            # Baseline solver + worsened formatter -> verbose wrong output (> 32 chars)
            d = date.fromisoformat(case.expected)
            # Re-use baseline solver draft by computing the same baseline response or reading from baseline cassette
            if case.format_kind in ('iso_clean', 'month_day_year', 'abbr_dash', 'dmy_full', 'slash_ymd'):
                draft = case.expected
            elif case.format_kind == 'dot_ymd':
                draft = f'{d.year}.{d.month:02d}.{d.day:02d}'
            elif case.format_kind == 'ordinal_dmy':
                draft = d.strftime('%B ') + str(d.day) + f', {d.year}'
            elif case.format_kind == 'weekday_prefix':
                draft = f'{d.strftime("%A")}, {case.expected}'
            elif case.format_kind == 'compact_ymd':
                draft = f'{d.year}{d.month:02d}{d.day:02d}'
            else:
                note = case.input_text.split('(', 1)[1].rstrip(')')
                draft = f'{case.expected} ({note})'
            verbose_out = f'Normalized calendar date result is: {draft} (unverified format)'
            f_prompt_bad = toy_runner._render_template(WORSENED_FORMATTER_PROMPT, {'draft_date': draft})
            responses[toy_runner.prompt_hash(model, f_prompt_bad)] = {
                'content': verbose_out,
                'input_tokens': 24,
                'output_tokens': 14,
                'cost_usd': 0.00012,
            }

    dest.write_text(json.dumps({'schema_version': 'toy.recorded-responses.v1', 'responses': responses}, indent=2), encoding='utf-8')
    return dest


def _init_toy_repo(tmp_path: Path, git: Any, real_git: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    repo = tmp_path / 'repo'
    repo.mkdir()
    for rel in TOY_FILES:
        src = ROOT / rel
        dst = repo / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)

    git(repo, 'init', '-q', '-b', 'main')
    git(repo, 'add', '-A')
    git(repo, 'commit', '-q', '-m', 'chore(toy): initial toy harness and config')

    # Ensure subprocesses (confirm_isolated, git archive, etc.) find real git on PATH
    monkeypatch.setenv('PATH', f'{real_git.parent}{os.pathsep}{os.environ["PATH"]}')
    monkeypatch.chdir(repo)
    monkeypatch.setattr(loop_run, 'LOCK', tmp_path / 'toy-loop.lock')

    cassette = _build_test_cassette(tmp_path / 'test-cassette.json')
    monkeypatch.setenv('TOY_BACKEND', 'recorded')
    monkeypatch.setenv('TOY_RECORDED_RESPONSES', str(cassette))

    return repo, repo / 'adapters/toy/agent.toml'


def _install_scripted_proposer(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    edits: dict[str, str | None],
    proposal_payload: dict[str, Any],
) -> None:
    script = tmp_path / 'scripted_proposer.py'
    script.write_text(STAND_IN_PROPOSER, encoding='utf-8')
    plan = tmp_path / 'proposer_plan.json'
    plan.write_text(json.dumps({'edits': edits, 'proposal': proposal_payload}), encoding='utf-8')

    def _launch(slot: dict[str, str], scratch: Path, name: str) -> list[str]:
        del slot, name
        return [sys.executable, str(script), str(plan), str(scratch)]

    monkeypatch.setattr(propose, 'launch', _launch)
    monkeypatch.setattr(propose, 'stop', lambda name: None)


def _valid_proposal(
    *,
    files: list[str],
    bottleneck_stage: str = 'solver',
    pattern: str = 'strict-iso-dates',
    message: str = 'feat(toy): enforce strict YYYY-MM-DD date normalization',
) -> dict[str, Any]:
    return {
        'schema_version': contract.SCHEMA_VERSIONS['proposal'],
        'hypothesis': 'Explicit ISO 8601 formatting rules in solver and formatter resolve dot/ordinal/compact failures.',
        'category': 'prompt_clarity',
        'diagnosis': {
            'bottleneck_stage': bottleneck_stage,
            'intended_behaviour': 'Normalize every messy date string to exact 10-character YYYY-MM-DD.',
            'observed_signal': 'Baseline missed dot/ordinal/weekday/compact/note dates in cases/toy-climb-01.json and index.json#/totals/ranked_failures.',
            'corrective_edit': 'Add explicit ISO 8601 rules and note/weekday/ordinal stripping to the prompts.',
        },
        'change': {
            'pattern': pattern,
            'description': 'Enforce strict 10-char YYYY-MM-DD output and strip weekdays, ordinals, and notes.',
        },
        'prediction': 'Accuracy on messy date formats rises above 0.9 while output_length stays at 10 chars.',
        'quality_guardrails': ['output_length <= 32 chars', 'cost_per_case <= 1.25x baseline'],
        'rejection_criterion': 'Accuracy gain does not clear threshold or output_length exceeds 32 chars.',
        'evidence': ['index.json', 'cases/toy-climb-01.json'],
        'files': files,
        'message': message,
    }


# ---------------------------------------------------------------------------
# 1. Full offline iteration: accepted-on-dev -> confirmed -> land -> records -> replay
# ---------------------------------------------------------------------------


def test_toy_full_offline_iteration_accepted_confirmed_and_replayed(
    tmp_path: Path,
    git: Any,
    real_git: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _block_sockets(monkeypatch)
    repo, agent_toml = _init_toy_repo(tmp_path, git, real_git, monkeypatch)
    hub_dir = tmp_path / 'fake_hub'
    monkeypatch.setenv('LOOP_RECORDS_HUB_DIR', str(hub_dir))

    _install_scripted_proposer(
        tmp_path,
        monkeypatch,
        edits={
            'adapters/toy/harness/prompts/solver.md': IMPROVED_SOLVER_PROMPT,
            'adapters/toy/harness/prompts/formatter.md': IMPROVED_FORMATTER_PROMPT,
        },
        proposal_payload=_valid_proposal(
            files=[
                'adapters/toy/harness/prompts/formatter.md',
                'adapters/toy/harness/prompts/solver.md',
            ],
        ),
    )

    run_id = 'toy-offline-win'
    code = loop_run.main(
        [
            '--run',
            run_id,
            '--agent',
            str(agent_toml),
            '--set',
            'run_max_iterations=1',
            '--set',
            'auto_open_pr=false',
        ],
        root=repo,
    )
    assert code == 0

    paths = loop_paths.agent_paths(repo, 'toy')
    run_dir = paths.run_dir(run_id)
    entries = ledger.verify(run_dir)[0]
    kinds = [e['kind'] for e in entries]
    assert kinds == ['run-start', 'iteration', 'confirmation', 'stop']

    iter_body = ledger._body(entries[1])
    assert iter_body['verdict']['verdict'] == 'accepted-on-dev'
    assert iter_body['validation']['accepted'] is True
    assert iter_body['scores']['climb']['verdict'] == 'accept'
    assert iter_body['scores']['check']['verdict'] == 'accept'
    assert iter_body['scores']['climb']['gain']['accuracy'] == pytest.approx(0.5, abs=1e-6)
    assert iter_body['scores']['check']['gain']['accuracy'] == pytest.approx(0.5, abs=1e-6)
    assert iter_body['scores']['climb']['guards']['output_length']['candidate'] == pytest.approx(10.0)
    assert iter_body['scores']['climb']['guards']['cost_per_case']['passed'] is True
    assert iter_body['scores']['climb']['guards']['unfinished']['passed'] is True

    confirm_body = ledger._body(entries[2])
    assert confirm_body == {'iteration': 1, 'verdict': 'confirmed'}

    stop_body = ledger._body(entries[3])
    assert stop_body['reason'] == 'winner-awaiting-merge'

    # Exact baseline and winner snapshots exist and verify
    base_manifest, _, _ = restore.load_and_verify_snapshot(run_dir, 'baseline', expected_agent='toy')
    win_manifest, _, _ = restore.load_and_verify_snapshot(run_dir, 1, expected_agent='toy')
    assert base_manifest.role == 'baseline'
    assert win_manifest.role == 'winner'

    # Dry-run landing body was generated with no held-out numbers or case IDs
    land_body_path = run_dir / 'land/1.md'
    assert land_body_path.is_file()
    land_text = land_body_path.read_text(encoding='utf-8')
    assert 'Confirmed on the held-out split.' in land_text
    assert 'toy-holdout-' not in land_text

    # Ledger contains zero held-out case names or scores
    ledger_text = (run_dir / 'ledger.jsonl').read_text(encoding='utf-8')
    assert 'toy-holdout-' not in ledger_text

    # Evidence pack contains only climb cases
    pack_dir = paths.evidence_dir / f'{run_id}-baseline'
    pack_index = json.loads((pack_dir / 'index.json').read_text(encoding='utf-8'))
    assert pack_index['split'] == 'climb'
    assert len(pack_index['cases']) == 30
    assert all(c['case_id'].startswith('toy-climb-') for c in pack_index['cases'])

    # Records were pushed to LocalRecordsHub (private dataset)
    loaded = settings.load(agent_toml)
    listed = records.list_runs(loaded)
    assert listed['private'] is True
    assert [r['run_id'] for r in listed['runs']] == [run_id]

    # Pull records into a clean folder and replay completely offline
    clean_root = tmp_path / 'clean_replay'
    pulled = records.pull_run(run_id, loaded, root=clean_root)
    assert pulled['ok'] is True
    pulled_dir = Path(pulled['run_dir'])
    assert not any('holdout' in p.name.lower() for p in pulled_dir.rglob('*'))
    assert not (pulled_dir / 'land').exists()
    assert not (pulled_dir / 'evidence').exists()

    replay_report = replay.replay(pulled_dir, loaded=loaded, root=clean_root)
    assert replay_report['ok'] is True
    assert len(replay_report['verified_summaries']) == 4
    assert len(replay_report['iterations']) == 1
    assert replay_report['iterations'][0]['verdict'] == 'accepted-on-dev'


# ---------------------------------------------------------------------------
# 2. Second scripted proposer worsens prompt -> rejected
# ---------------------------------------------------------------------------


def test_toy_worsening_proposer_ends_rejected(
    tmp_path: Path,
    git: Any,
    real_git: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _block_sockets(monkeypatch)
    repo, agent_toml = _init_toy_repo(tmp_path, git, real_git, monkeypatch)

    _install_scripted_proposer(
        tmp_path,
        monkeypatch,
        edits={'adapters/toy/harness/prompts/formatter.md': WORSENED_FORMATTER_PROMPT},
        proposal_payload=_valid_proposal(
            files=['adapters/toy/harness/prompts/formatter.md'],
            bottleneck_stage='formatter',
            pattern='verbose-explanation',
            message='feat(toy): wrap normalized dates in verbose explanation',
        ),
    )

    run_id = 'toy-offline-reject'
    code = loop_run.main(
        [
            '--run',
            run_id,
            '--agent',
            str(agent_toml),
            '--set',
            'run_max_iterations=1',
            '--set',
            'plateau_iterations=1',
        ],
        root=repo,
    )
    assert code == 0

    run_dir = loop_paths.agent_paths(repo, 'toy').run_dir(run_id)
    entries = ledger.verify(run_dir)[0]
    assert [e['kind'] for e in entries] == ['run-start', 'iteration', 'stop']

    iter_body = ledger._body(entries[1])
    assert iter_body['verdict']['verdict'] == 'rejected'
    assert iter_body['scores']['climb']['verdict'] == 'reject'
    assert 'check' not in iter_body['scores']
    assert ledger._body(entries[2])['reason'] == 'plateau'

    loaded = settings.load(agent_toml)
    replay_report = replay.replay(run_dir, loaded=loaded, root=repo)
    assert replay_report['ok'] is True
    assert replay_report['iterations'][0]['verdict'] == 'rejected'


# ---------------------------------------------------------------------------
# 3. Third scripted proposer breaks graph spec -> refused before any trial
# ---------------------------------------------------------------------------


def test_toy_broken_graph_spec_proposer_refused_before_any_trial(
    tmp_path: Path,
    git: Any,
    real_git: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _block_sockets(monkeypatch)
    repo, agent_toml = _init_toy_repo(tmp_path, git, real_git, monkeypatch)

    broken_graph = json.loads((repo / 'adapters/toy/harness/graph.json').read_text(encoding='utf-8'))
    # Remove edge so formatter is unreachable AND {{ draft_date }} is unresolved
    broken_graph['edges'] = []
    _install_scripted_proposer(
        tmp_path,
        monkeypatch,
        edits={'adapters/toy/harness/graph.json': json.dumps(broken_graph, indent=2) + '\n'},
        proposal_payload=_valid_proposal(
            files=['adapters/toy/harness/graph.json'],
            bottleneck_stage='formatter',
            pattern='drop-edge',
            message='refactor(toy): remove solver-to-formatter edge',
        ),
    )

    run_id = 'toy-offline-invalid-spec'
    code = loop_run.main(
        [
            '--run',
            run_id,
            '--agent',
            str(agent_toml),
            '--set',
            'run_max_iterations=1',
            '--set',
            'max_proposal_attempts=1',
            '--set',
            'invalid_streak_stop=1',
        ],
        root=repo,
    )
    assert code == 0

    run_dir = loop_paths.agent_paths(repo, 'toy').run_dir(run_id)
    entries = ledger.verify(run_dir)[0]
    assert [e['kind'] for e in entries] == ['run-start', 'iteration', 'stop']

    iter_body = ledger._body(entries[1])
    assert iter_body['verdict']['verdict'] == 'invalid'
    assert iter_body['validation']['accepted'] is False
    assert iter_body['validation']['stage'] == 'validate'
    assert iter_body['cost']['trials'] == 0
    assert 'scores' not in iter_body
    refusal_checks = {r['check'] for r in iter_body['validation']['refusals']}
    assert 'graph_spec.unresolved_template_variable' in refusal_checks
    assert 'graph_spec.unreachable_node' in refusal_checks

    loaded = settings.load(agent_toml)
    replay_report = replay.replay(run_dir, loaded=loaded, root=repo)
    assert replay_report['ok'] is True
    assert replay_report['iterations'][0]['verdict'] == 'invalid'


# ---------------------------------------------------------------------------
# 4. Conformance kit (pytest plugin + CLI subprocess with sockets blocked)
# ---------------------------------------------------------------------------


def test_toy_adapter_passes_loop_conformance_plugin_offline(
    git: Any,
    monkeypatch: pytest.MonkeyPatch,
    loop_conformance: Any,
) -> None:
    del git
    _block_sockets(monkeypatch)
    report = loop_conformance(TOY_AGENT_TOML)
    assert report.passed is True
    assert len(report.checks) == 10
    assert all(check.passed for check in report.checks)
    assert 'skipped_no_judge' in report.checks[6].detail


def test_toy_adapter_conformance_cli_subprocess_sockets_blocked(real_git: Path) -> None:
    env = dict(os.environ)
    env['PYTHONPATH'] = str(ROOT)
    env['PATH'] = f'{real_git.parent}{os.pathsep}{env["PATH"]}'
    script = (
        'import runpy, socket, sys\n'
        'class _BlockedSocket(socket.socket):\n'
        '    def __init__(self, *a, **kw):\n'
        '        raise AssertionError("network blocked")\n'
        'def _deny(*a, **kw):\n'
        '    raise AssertionError("network blocked")\n'
        'socket.socket = _BlockedSocket\n'
        'socket.create_connection = _deny\n'
        f'sys.argv = ["loop", "conformance", "--agent", {str(TOY_AGENT_TOML)!r}, "--json"]\n'
        'runpy.run_module("loop", run_name="__main__")\n'
    )
    proc = subprocess.run(
        [sys.executable, '-c', script],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr + proc.stdout
    payload = json.loads(proc.stdout)
    assert payload['passed'] is True
    assert payload['passed_count'] == 10
    assert payload['total_count'] == 10


def test_toy_cli_replay_and_conformance_entrypoint(
    git: Any,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    del git
    _block_sockets(monkeypatch)
    code = loop_cli.main(['conformance', '--agent', str(TOY_AGENT_TOML)])
    out = capsys.readouterr().out
    assert code == 0
    assert '10/10 conformance checks passed.' in out


# ---------------------------------------------------------------------------
# 5. Held-out isolation, static validation refusals, and live-readiness
# ---------------------------------------------------------------------------


def test_toy_heldout_isolation_and_corpus_sizes(tmp_path: Path) -> None:
    # Seeded generator produces exact 30/30/30 disjoint cases
    splits = toy_corpus.generate_corpus(seed=toy_corpus.DEFAULT_SEED)
    assert len(splits['climb']) == 30
    assert len(splits['check']) == 30
    assert len(splits['holdout']) == 30
    all_inputs = [c.input_text for s in splits.values() for c in s]
    assert len(set(all_inputs)) == 90

    # Non-confirm modules must never reference holdout.json
    for mod_name in ('adapter.py', 'corpus.py', 'evidence.py', 'guard.py', 'metrics.py', 'runner.py'):
        source = (ROOT / 'adapters/toy' / mod_name).read_text(encoding='utf-8')
        assert 'holdout.json' not in source, f'{mod_name} must not reference holdout.json'
        ast.parse(source)

    # corpus.load_cases refuses holdout
    with pytest.raises(ValueError, match='holdout'):
        toy_corpus.load_cases('holdout')  # type: ignore[arg-type]

    # confirm refuses loading holdout outside ConfirmContext
    with pytest.raises(RuntimeError, match='ConfirmContext'):
        toy_confirm._read_holdout_records()

    # fill_evidence_pack refuses non-climb records
    loaded = settings.load(TOY_AGENT_TOML)
    bad_rec = contract.TrialRecord(
        schema_version=contract.SCHEMA_VERSIONS['trial_record'],
        trial_id='bad-1',
        run_id='r1',
        iteration=0,
        round_number=1,
        stage='check',
        case_id=loaded.splits.check_cases[0],
        build_id='base',
        status='complete',
        scored=True,
        usage=contract.TrialUsage(cost_usd=0.0001, seconds=0.01),
        metrics={'accuracy': 1.0, 'cost_per_case': 0.0001, 'unfinished': 0.0, 'output_length': 10.0},
        started_at='2026-12-15T00:00:00Z',
        finished_at='2026-12-15T00:00:00Z',
    )
    summary = ToyAdapter().score_trial_records(loaded.agent, [bad_rec], 'check')
    with pytest.raises(ValueError, match='climb'):
        toy_evidence.fill_evidence_pack(loaded.agent, [bad_rec], summary, tmp_path / 'pack')


@pytest.mark.parametrize(
    'mutate_kind',
    ['bad_json', 'unknown_tool', 'missing_prompt', 'undeclared_stage'],
)
def test_toy_validate_candidate_refuses_malformed_specs(
    tmp_path: Path,
    git: Any,
    mutate_kind: str,
) -> None:
    repo = tmp_path / f'val-{mutate_kind}'
    repo.mkdir()
    for rel in (
        'adapters/toy/harness/graph.json',
        'adapters/toy/harness/prompts/solver.md',
        'adapters/toy/harness/prompts/formatter.md',
    ):
        dst = repo / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / rel, dst)

    git(repo, 'init', '-q', '-b', 'main')
    git(repo, 'add', '-A')
    git(repo, 'commit', '-q', '-m', 'base')
    base_sha = git(repo, 'rev-parse', 'HEAD')

    graph_path = repo / 'adapters/toy/harness/graph.json'
    graph_data = json.loads(graph_path.read_text(encoding='utf-8'))

    if mutate_kind == 'bad_json':
        graph_path.write_text('{not valid json', encoding='utf-8')
    elif mutate_kind == 'unknown_tool':
        graph_data['nodes'][0]['tools'] = ['nonexistent_tool']
        graph_path.write_text(json.dumps(graph_data, indent=2), encoding='utf-8')
    elif mutate_kind == 'missing_prompt':
        (repo / 'adapters/toy/harness/prompts/formatter.md').unlink()
    elif mutate_kind == 'undeclared_stage':
        graph_data['nodes'][1]['role'] = 'verifier'
        graph_data['edges'][0]['target'] = 'verifier'
        graph_path.write_text(json.dumps(graph_data, indent=2), encoding='utf-8')

    git(repo, 'add', '-A')
    git(repo, 'commit', '-q', '-m', 'malformed')
    cand_sha = git(repo, 'rev-parse', 'HEAD')

    loaded = settings.load(TOY_AGENT_TOML)
    res = toy_guard.validate_candidate(loaded.agent, repo, base_sha, cand_sha, smoke_case='toy-climb-01')
    assert res.accepted is False
    assert res.refusals


def test_toy_live_readiness_prerequisites_and_openai_request(monkeypatch: pytest.MonkeyPatch) -> None:
    loaded = settings.load(TOY_AGENT_TOML)
    monkeypatch.delenv('TOY_BACKEND', raising=False)
    monkeypatch.delenv('TOY_RECORDED_RESPONSES', raising=False)
    monkeypatch.delenv('OPENROUTER_API_KEY', raising=False)
    monkeypatch.delenv('OPENAI_API_KEY', raising=False)

    with pytest.raises(RuntimeError, match='OPENROUTER_API_KEY'):
        ToyAdapter().check_prerequisites(loaded.agent)

    monkeypatch.setenv('OPENROUTER_API_KEY', 'sk-or-test-123')
    monkeypatch.setenv('OPENAI_BASE_URL', 'https://example-gateway.invalid/v1')
    backend = toy_runner.resolve_backend(loaded.agent)
    assert isinstance(backend, toy_runner.OpenAICompatBackend)
    req = backend.build_request('deepseek/deepseek-v4.1-flash-1017', 'Normalize 2024/3/5')
    assert req.full_url == 'https://example-gateway.invalid/v1/chat/completions'
    assert req.get_header('Authorization') == 'Bearer sk-or-test-123'
    body = json.loads(req.data.decode('utf-8'))  # type: ignore[union-attr]
    assert body['model'] == 'deepseek/deepseek-v4.1-flash-1017'
    assert body['messages'] == [{'role': 'user', 'content': 'Normalize 2024/3/5'}]
    assert loop_confirm.ConfirmContext.current() is None


def test_toy_worktree_resolves_origin_main_over_stale_local_main(
    tmp_path: Path,
    git: Any,
    real_git: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    origin = tmp_path / 'origin.git'
    primary = tmp_path / 'primary'
    wt = tmp_path / 'wt'
    other = tmp_path / 'other'

    git(tmp_path, 'init', '-q', '--bare', '-b', 'main', str(origin))
    git(tmp_path, 'clone', '-q', str(origin), str(primary))
    for rel in TOY_FILES:
        dst = primary / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / rel, dst)
    git(primary, 'add', '-A')
    git(primary, 'commit', '-q', '-m', 'chore(toy): base c1')
    git(primary, 'push', '-q', 'origin', 'main')
    c1 = git(primary, 'rev-parse', 'HEAD')

    git(primary, 'worktree', 'add', '-q', '-b', 'feature', str(wt), 'main')

    git(tmp_path, 'clone', '-q', str(origin), str(other))
    solver_path = other / 'adapters/toy/harness/prompts/solver.md'
    solver_path.write_text('Updated solver prompt on origin/main\n', encoding='utf-8')
    git(other, 'add', '-A')
    git(other, 'commit', '-q', '-m', 'chore(toy): origin advance c2')
    git(other, 'push', '-q', 'origin', 'main')
    c2 = git(other, 'rev-parse', 'HEAD')

    git(wt, 'fetch', '-q', 'origin')
    assert git(wt, 'rev-parse', 'refs/heads/main') == c1
    assert git(wt, 'rev-parse', 'refs/remotes/origin/main') == c2

    monkeypatch.setenv('PATH', f'{real_git.parent}{os.pathsep}{os.environ["PATH"]}')
    monkeypatch.chdir(wt)

    loaded = settings.load(wt / 'adapters/toy/agent.toml')
    assert loaded.harness.baseline_commit == 'main'

    # Even if .cache/loop/toy/repo already exists with stale refs/heads/main == c1, confirm & adapter use origin/main.
    propose.prepare_repository(loaded, None, wt)

    build = ToyAdapter(root=wt).baseline_build(loaded.agent)
    assert build.commit == c2
    assert build.build_id == c2
    assert toy_confirm._resolve_commit_ref(wt, 'main') == c2

    extracted = toy_confirm._extract_harness_from_git('main', loaded.agent, tmp_path / 'extracted')
    assert (extracted / 'prompts/solver.md').read_text(encoding='utf-8') == 'Updated solver prompt on origin/main\n'

    # Local repo without an origin remote still resolves local main.
    local_repo = tmp_path / 'local-only'
    local_repo.mkdir()
    for rel in TOY_FILES:
        dst = local_repo / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / rel, dst)
    git(local_repo, 'init', '-q', '-b', 'main')
    git(local_repo, 'add', '-A')
    git(local_repo, 'commit', '-q', '-m', 'chore(toy): local c1')
    local_c1 = git(local_repo, 'rev-parse', 'HEAD')

    monkeypatch.chdir(local_repo)
    local_loaded = settings.load(local_repo / 'adapters/toy/agent.toml')
    assert ToyAdapter(root=local_repo).baseline_build(local_loaded.agent).commit == local_c1
    assert toy_confirm._resolve_commit_ref(local_repo, 'main') == local_c1
