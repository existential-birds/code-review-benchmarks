"""The offline conformance kit: the public adapters pass it, and an adapter that breaks one rule fails that check.

Each broken adapter is a public one with a single thing wrong, so its other nine checks still pass.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
from typing import Any

import pytest

from adapters.review import ReviewAdapter
from adapters.toy import ToyAdapter
from loop import __main__ as loop_cli, conformance, contract, settings

ROOT = Path(__file__).resolve().parents[1]
AGENTS = {name: ROOT / f'adapters/{name}/agent.toml' for name in ('review', 'toy')}


@pytest.mark.parametrize('name', AGENTS)
def test_the_public_adapters_pass_every_check_without_the_network(name: str, git: Any, monkeypatch: pytest.MonkeyPatch,
                                                                  capsys: pytest.CaptureFixture[str]) -> None:
    def refuse(*arguments: object, **options: object) -> None:
        raise AssertionError('The conformance kit reached for the network')

    monkeypatch.setattr(socket, 'getaddrinfo', refuse)
    monkeypatch.setattr(socket.socket, 'connect', refuse)
    code = loop_cli.main(['conformance', '--agent', str(AGENTS[name]), '--json'])
    report = json.loads(capsys.readouterr().out)
    assert [check for check in report['checks'] if check['status'] != 'pass'] == []
    assert (code, report['agent'], report['passed']) == (0, name, True)


Fixtures = contract.ConformanceFixtures


def _failed(report: contract.ConformanceReport) -> dict[str, str]:
    return {check.name: check.detail for check in report.checks if not check.passed}


def _broken(base: type, change: Callable[[Fixtures], Fixtures] = lambda fixtures: fixtures, **methods: Any) -> Any:
    """An adapter of ``base`` with ``methods`` in place of its own and its fixtures passed through ``change``."""
    def conformance_fixtures(self: Any, settings: contract.AgentSettings, work_dir: Path) -> Fixtures:
        return change(base.conformance_fixtures(self, settings, work_dir))

    return type('Broken', (base,), {**methods, 'conformance_fixtures': conformance_fixtures})()


def _scores_change_order(self: Any, settings: contract.AgentSettings, records: Any, split: Any) -> contract.RoundSummary:
    summary = ToyAdapter.score_trial_records(self, settings, records, split)
    again, self.scored = records is getattr(self, 'scored', None), records
    # Equal to the first scoring as a value, but not as bytes.
    return replace(summary, cases=dict(reversed(summary.cases.items()))) if again else summary


def _scores_online(self: Any, *arguments: Any) -> contract.RoundSummary:
    with socket.socket():
        return ToyAdapter.score_trial_records(self, *arguments)


def _pack_holds_a_check_case(self: Any, settings: contract.AgentSettings, *arguments: Any) -> Any:
    pack = ToyAdapter.fill_evidence_pack(self, settings, *arguments)
    return replace(pack, cases=(*pack.cases, {**pack.cases[0], 'case_id': settings.splits.check_cases[0]}))


def _policy(**fields: Any) -> Callable[[Fixtures], Fixtures]:
    return lambda fixtures: replace(fixtures, guard_policy=replace(fixtures.guard_policy, **fields))


def _confirms(word: str, files: dict[str, str] | None = None, output: str = '') -> Callable[[Fixtures], Fixtures]:
    def confirm(settings: object, baseline: object, candidate: object, out_dir: Path) -> str:
        for name, content in (files or {}).items():
            (out_dir / name).write_text(content, encoding='utf-8')
        print(output, end='')
        return word

    return lambda fixtures: replace(fixtures, confirm_fn=confirm)  # type: ignore[arg-type]


def _confirms_online(fixtures: Fixtures) -> Fixtures:
    def confirm(*arguments: Any) -> str:
        with socket.socket():
            return fixtures.confirm_fn(*arguments)  # type: ignore[misc]

    return replace(fixtures, confirm_fn=confirm)  # type: ignore[arg-type]


def _judge_always_agrees(fixtures: Fixtures) -> Fixtures:
    def strength(settings: contract.AgentSettings, out_dir: Path) -> contract.StrengthReport:
        report = fixtures.strength_fn(settings, out_dir)  # type: ignore[misc]
        return replace(report, details={**report.details, 'constant_verdicts': True})

    return replace(fixtures, strength_fn=strength)


def _keeps(name: str, content: str) -> Callable[[Fixtures], Fixtures]:
    def keep(fixtures: Fixtures) -> Fixtures:
        file = fixtures.run_dir / name
        file.parent.mkdir(parents=True)
        file.write_text(content, encoding='utf-8')
        return fixtures

    return keep


def _rewrites_the_ledger(fixtures: Fixtures) -> Fixtures:
    ledger = fixtures.run_dir / 'ledger.jsonl'
    ledger.write_text(ledger.read_text(encoding='utf-8').replace('"accepted-on-dev"', '"rejected"', 1),
                      encoding='utf-8')
    return fixtures


@pytest.mark.parametrize('check, detail, adapter', [
    ('deterministic_scorer', 'non-byte-equal output', _broken(ToyAdapter, score_trial_records=_scores_change_order)),
    ('evidence_pack', "toy-check-01", _broken(ToyAdapter, fill_evidence_pack=_pack_holds_a_check_case)),
    ('validate_step', 'accepted the malformed fixture candidate', _broken(
        ToyAdapter, validate_candidate=lambda self, *arguments, **options: contract.ValidationResult(accepted=True))),
    ('validate_step', 'without structured refusals', _broken(
        ToyAdapter, validate_candidate=lambda self, *arguments, **options: contract.ValidationResult(accepted=False))),
    ('guard_policy', 'No path exists outside editable_paths', _broken(ToyAdapter, _policy(editable_paths=('*',)))),
    ('guard_policy', 'non-empty protected_paths', _broken(ToyAdapter, _policy(protected_paths=()))),
    ('confirmation', "returned 'maybe'", _broken(ToyAdapter, _confirms('maybe'))),
    ('confirmation', "'holdout_score': 0.9", _broken(ToyAdapter, _confirms(
        'confirmed', {'verdict.json': '{"verdict": "confirmed", "holdout_score": 0.9}'}))),
    ('confirmation', 'scores.json', _broken(ToyAdapter, _confirms('confirmed', {'scores.json': '{}'}))),
    ('confirmation', "leaks held-out score key 'scores'", _broken(ToyAdapter, _confirms(
        'confirmed', {'request.json': '{"sets": [{"scores": [0.9]}]}'}))),
    ('confirmation', "unexpected stdout output ('0.9')", _broken(ToyAdapter, _confirms('confirmed', output='0.9'))),
    ('confirmation', 'Network sockets are blocked', _broken(ToyAdapter, _confirms_online)),
    ('judge_strength', 'constant_verdicts is true', _broken(ReviewAdapter, _judge_always_agrees)),
    ('record_cleanliness', 'transcripts', _broken(ToyAdapter, _keeps('transcripts/case.json', '{}'))),
    ('record_cleanliness', 'holdout trial record in run records: artifacts/extra/trials.jsonl', _broken(
        ToyAdapter, _keeps('artifacts/extra/trials.jsonl', '{"stage": "holdout"}\n'))),
    ('replay', 'sha256', _broken(ToyAdapter, _rewrites_the_ledger)),
], ids=['scorer-order', 'pack-check-case', 'accepts-malformed', 'refuses-without-reason', 'edits-anything',
        'protects-nothing', 'confirms-in-other-words', 'verdict-with-score', 'score-file', 'request-with-score',
        'prints-score', 'confirms-online', 'constant-judge', 'transcript', 'held-out-trial', 'rewritten-ledger'])
def test_an_adapter_that_breaks_one_rule_fails_that_check_alone(check: str, detail: str, adapter: Any, git: Any) -> None:
    report = conformance.run_conformance(AGENTS['review' if isinstance(adapter, ReviewAdapter) else 'toy'],
                                         adapter=adapter)
    failed = _failed(report)
    assert list(failed) == [check] and detail in failed[check]
    assert not report.passed


def test_a_record_folder_with_a_held_out_summary_is_refused(git: Any) -> None:
    def keep(fixtures: Fixtures) -> Fixtures:
        file = fixtures.run_dir / 'artifacts/baseline/summary.json'
        summary = {**json.loads(file.read_text(encoding='utf-8')), 'catalog_identity': {'split': 'holdout'}}
        file.write_text(json.dumps(summary), encoding='utf-8')
        return fixtures

    failed = _failed(conformance.run_conformance(AGENTS['toy'], adapter=_broken(ToyAdapter, keep)))
    assert 'holdout summary in run records: artifacts/baseline/summary.json' in failed['record_cleanliness']


def test_a_scorer_that_goes_online_fails_wherever_it_is_used(git: Any) -> None:
    failed = _failed(conformance.run_conformance(AGENTS['toy'],
                                                 adapter=_broken(ToyAdapter, score_trial_records=_scores_online)))
    assert list(failed) == ['deterministic_scorer', 'evidence_pack', 'replay']
    assert all('Network sockets are blocked' in detail for detail in failed.values())


def test_a_noise_record_measured_on_another_corpus_fails_its_check_alone(tmp_path: Path, git: Any) -> None:
    noise = json.loads((ROOT / 'adapters/toy/noise.json').read_text(encoding='utf-8'))
    (tmp_path / 'adapters/toy').mkdir(parents=True)
    (tmp_path / 'adapters/toy/noise.json').write_text(json.dumps({**noise, 'corpus_version': 'other'}))
    failed = _failed(conformance.run_conformance(AGENTS['toy'], root=tmp_path))
    assert list(failed) == ['noise_record'] and "corpus_version 'other'" in failed['noise_record']


def test_broken_settings_fail_the_command_and_leave_the_other_checks_to_run(
    tmp_path: Path, git: Any, capsys: pytest.CaptureFixture[str],
) -> None:
    lines = AGENTS['toy'].read_text(encoding='utf-8').splitlines()
    agent = tmp_path / 'agent.toml'
    agent.write_text('\n'.join(line for line in lines if not line.startswith('records_dataset')), encoding='utf-8')
    assert loop_cli.main(['conformance', '--agent', str(agent)]) == 1
    failed = [line for line in capsys.readouterr().out.splitlines() if line.startswith('[FAIL]')]
    assert len(failed) == 1 and "Missing required setting: 'records_dataset'" in failed[0]


def test_a_downstream_suite_checks_its_adapter_through_the_installed_plugin(tmp_path: Path, git: Any,
                                                                            real_git: Path) -> None:
    """The suite brings its adapter and a fixtures folder; pytest finds the plugin through its entry point."""
    fixtures = ToyAdapter().conformance_fixtures(settings.load(AGENTS['toy']).agent, tmp_path)
    assert fixtures.malformed_candidate is not None
    (tmp_path / 'fixtures.json').write_text(json.dumps({
        'run_dir': fixtures.run_dir.relative_to(tmp_path).as_posix(),
        'malformed_candidate': {'base_files': dict(fixtures.malformed_candidate.base_files),
                                'candidate_files': dict(fixtures.malformed_candidate.candidate_files)},
    }), encoding='utf-8')
    (tmp_path / 'downstream.py').write_text(
        'from adapters.toy import ToyAdapter\n'
        'class Adapter(ToyAdapter):\n'
        '    def confirm(self, *arguments):\n'
        '        return "confirmed"\n'
        'class Unsure(ToyAdapter):\n'
        '    def confirm(self, *arguments):\n'
        '        return "maybe"\n', encoding='utf-8')
    (tmp_path / 'test_downstream.py').write_text(
        'import pytest\n'
        '@pytest.mark.loop_conformance\n'
        '@pytest.mark.parametrize("adapter", ["Adapter", "Unsure"])\n'
        'def test_adapter(loop_conformance, adapter):\n'
        f'    loop_conformance({str(AGENTS["toy"])!r}, adapter_spec=f"downstream:{{adapter}}",\n'
        f'                     fixtures_dir={str(tmp_path)!r})\n', encoding='utf-8')
    result = subprocess.run(
        [sys.executable, '-m', 'pytest', '-q', '--strict-markers', 'test_downstream.py'], cwd=tmp_path,
        env={**os.environ, 'PYTHONPATH': f'{ROOT}{os.pathsep}{tmp_path}',
             'PATH': f'{real_git.parent}{os.pathsep}{os.environ["PATH"]}'},
        capture_output=True, text=True, check=False)
    assert '1 failed, 1 passed' in result.stdout, result.stdout + result.stderr
    assert "Confirmation returned 'maybe'" in result.stdout and '9/10 conformance checks passed' in result.stdout
