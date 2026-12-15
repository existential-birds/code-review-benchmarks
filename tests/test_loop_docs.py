"""Documentation consistency tests for the general improvement loop guides (#787)."""
from __future__ import annotations

from pathlib import Path
import re

from loop import contract, ledger

ROOT = Path(__file__).resolve().parents[1]


def _extract_sh_commands(markdown_text: str) -> list[str]:
    commands: list[str] = []
    in_sh = False
    current: list[str] = []
    for line in markdown_text.splitlines():
        stripped = line.strip()
        if not in_sh and stripped == '```sh':
            in_sh = True
            current = []
        elif in_sh and stripped == '```':
            in_sh = False
            cmd = '\n'.join(current).strip()
            if cmd:
                commands.append(cmd)
        elif in_sh:
            current.append(line)
    return commands


def test_operator_guide_covers_all_commands_stops_and_runnable_blocks() -> None:
    doc = (ROOT / 'docs/loop.md').read_text(encoding='utf-8')
    assert 'loop/settings.toml' not in doc
    for command in contract.CLI_COMMANDS:
        assert f'`{command}`' in doc
    for stop_reason in ledger.CORE_STOPS:
        assert f'`{stop_reason}`' in doc
    for term in ('--force-weak-judge', '--resume', 'records_dataset', 'SnapshotManifest', 'holdout_*'):
        assert term in doc

    sh_commands = _extract_sh_commands(doc)
    assert sh_commands
    for cmd in sh_commands:
        assert not re.search(r'<[^>]+>', cmd), f'docs/loop.md ```sh block contains placeholder: {cmd}'


def test_add_an_agent_guide_covers_toy_example_and_conformance_finish_line() -> None:
    doc = (ROOT / 'docs/loop-add-an-agent.md').read_text(encoding='utf-8')
    for expected in (
        'adapters/toy/',
        'agent.toml',
        'loop_spec',
        'ConfirmContext',
        'loop noise',
        'loop strength',
        'loop conformance',
        'loop_conformance',
    ):
        assert expected in doc

    sh_commands = _extract_sh_commands(doc)
    assert sh_commands
    for cmd in sh_commands:
        assert not re.search(r'<[^>]+>', cmd), f'docs/loop-add-an-agent.md ```sh block contains placeholder: {cmd}'


def test_readme_glossary_and_agents_are_current() -> None:
    readme = (ROOT / 'README.md').read_text(encoding='utf-8')
    assert 'loop/settings.toml' not in readme
    assert 'adapters/review/agent.toml' in readme
    assert 'docs/loop.md' in readme
    assert 'docs/loop-add-an-agent.md' in readme

    glossary = (ROOT / 'GLOSSARY.md').read_text(encoding='utf-8')
    for term in ('**Adapter**', '**Agent settings**', '**Trial record**', '**Strength check**', '**Forced run**', '**Conformance kit**'):
        assert term in glossary

    agents_md = (ROOT / 'AGENTS.md').read_text(encoding='utf-8')
    assert 'docs/loop-contract.md' in agents_md
    assert 'docs/loop-add-an-agent.md' in agents_md
