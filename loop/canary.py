"""Backward-compatibility wrapper for review's canary CLI (#780).

Review's canary logic now lives in ``adapters.review.canary`` and powers
``ReviewAdapter.check_judge_strength`` via ``adapters.review.strength``.
This module imports nothing from ``adapters`` or ``benchmarks`` at import time.
"""
from __future__ import annotations

import importlib
from pathlib import Path
import sys
from typing import Any


def _review_canary() -> Any:
    return importlib.import_module('adapters.review.canary')


class NoReference(LookupError):
    pass


def canary_block(noise: Path, referenced: bool = True) -> dict[str, Any]:
    mod = _review_canary()
    try:
        result: dict[str, Any] = mod.canary_block(noise, referenced=referenced)
        return result
    except mod.NoReference as error:
        raise NoReference(str(error)) from None


def observed(summary: dict[str, Any], cases: list[str]) -> tuple[str, str, dict[str, Any]]:
    result: tuple[str, str, dict[str, Any]] = _review_canary().observed(summary, cases)
    return result


def compare(block: dict[str, Any], summary: dict[str, Any]) -> dict[str, Any]:
    result: dict[str, Any] = _review_canary().compare(block, summary)
    return result


def record(noise: Path, summary: dict[str, Any], source: Path) -> dict[str, Any]:
    result: dict[str, Any] = _review_canary().record(noise, summary, source)
    return result


def main(argv: list[str] | None = None) -> int:
    code: int = _review_canary().main(argv)
    return code


def __getattr__(name: str) -> Any:
    if name in ('NOISE', 'CASES', 'IDENTITY'):
        return getattr(_review_canary(), name)
    raise AttributeError(f'module {__name__!r} has no attribute {name!r}')


if __name__ == '__main__':
    sys.exit(main())
