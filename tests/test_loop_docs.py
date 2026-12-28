"""The loop guides' commands and links, checked against the command line and the files they name."""
from __future__ import annotations

import argparse
from pathlib import Path
import re
import shlex
from typing import Any

import pytest

from loop import __main__ as loop_cli, conformance

ROOT = Path(__file__).resolve().parents[1]
RUNNABLE = ('docs/loop.md', 'docs/loop-add-an-agent.md')
GUIDES = (*RUNNABLE, 'docs/loop-contract.md', 'docs/loop-spec.md')


def _read(name: str) -> str:
    return (ROOT / name).read_text(encoding='utf-8')


def _commands() -> list[str]:
    blocks = [block for guide in RUNNABLE for block in re.findall(r'^```sh\n(.*?)^```', _read(guide), re.M | re.S)]
    lines = '\n'.join(blocks).replace('\\\n', ' ').splitlines()
    return sorted({line.split(' -m loop ', 1)[1] for line in lines if ' -m loop ' in line})


@pytest.mark.parametrize('command', _commands())
def test_the_command_line_takes_each_command_the_guides_give(command: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Each command is parsed, not run."""
    class Parsed(Exception):
        pass

    parse = argparse.ArgumentParser.parse_args

    def parse_only(*arguments: Any, **options: Any) -> None:
        parse(*arguments, **options)
        raise Parsed

    monkeypatch.setattr(argparse.ArgumentParser, 'parse_args', parse_only)
    try:
        code = loop_cli.main(shlex.split(command))
    except Parsed:
        code = 0
    except SystemExit as stopped:
        code = stopped.code
    assert code == 0


def test_the_links_of_the_guides_and_of_the_conformance_report_lead_somewhere() -> None:
    links = [(guide, link) for guide in GUIDES
             for link in re.findall(r'\]\((?!https?:)([^)\s]+)\)', _read(guide))]
    links += [('README.md', section) for _, _, section in conformance.CHECK_SPECS]
    broken = []
    for source, link in links:
        name, _, anchor = link.partition('#')
        target = (ROOT / source).parent / name if name else ROOT / source
        if not target.exists():
            broken.append((source, link))
        elif anchor:
            headings = re.findall(r'^#+ (.+)$', target.read_text(encoding='utf-8'), re.M)
            if anchor not in {re.sub(r'[^\w\- ]', '', heading.lower()).replace(' ', '-') for heading in headings}:
                broken.append((source, link))
    assert broken == []
