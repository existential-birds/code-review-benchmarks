"""Unified CLI entrypoint for the general improvement loop: ``python -m loop <command> ...``."""
from __future__ import annotations

import importlib
import sys

from loop import contract

_IMPLEMENTED = {
    'run': 'loop.run',
    'iterate': 'loop.iterate',
    'noise': 'loop.noise',
    'strength': 'loop.strength',
    'replay': 'loop.replay',
    'records': 'loop.records',
    'restore': 'loop.restore',
    'land': 'loop.land',
    'ledger': 'loop.ledger',
    'prune': 'loop.prune',
    'conformance': 'loop.conformance',
}


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    commands = ', '.join(contract.CLI_COMMANDS)
    if not args or args[0] in ('-h', '--help'):
        print(
            f'Usage: python -m loop <command> [options]\n\nCommands: {commands}',
            file=sys.stdout if args else sys.stderr,
        )
        return 0 if args else 2
    command, rest = args[0], args[1:]
    if command not in contract.CLI_COMMANDS:
        print(f'Unknown loop command {command!r}; expected one of: {commands}', file=sys.stderr)
        return 2
    module_name = _IMPLEMENTED.get(command)
    if module_name is None:
        print(f'Command {command!r} is not yet implemented in this release', file=sys.stderr)
        return 2
    module = importlib.import_module(module_name)
    result = module.main(rest)
    return 0 if result is None else int(result)


if __name__ == '__main__':
    sys.exit(main())
