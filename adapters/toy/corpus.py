"""Deterministic seeded corpus generator and dev-split loader for the toy date-normalization agent.

Held-out cases live in their own separate file and are loaded ONLY by
``adapters/toy/confirm.py`` inside ``ConfirmContext``.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
import json
from pathlib import Path
import random
from typing import Any, Literal

DEFAULT_SEED = 784
CORPUS_VERSION = 'toy-dates-v1'
CASES_PATH = Path(__file__).with_name('cases.json')

FORMAT_KINDS: tuple[str, ...] = (
    'iso_clean',
    'month_day_year',
    'abbr_dash',
    'dmy_full',
    'slash_ymd',
    'dot_ymd',
    'ordinal_dmy',
    'weekday_prefix',
    'compact_ymd',
    'parenthetical_note',
)

_MONTHS_FULL = (
    'January',
    'February',
    'March',
    'April',
    'May',
    'June',
    'July',
    'August',
    'September',
    'October',
    'November',
    'December',
)
_MONTHS_ABBR = ('Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec')
_WEEKDAYS = ('Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun')
_NOTES = ('confirmed', 'tentative', 'EST', 'updated', 'approx')


@dataclass(frozen=True)
class DateCase:
    """One messy-date normalization case."""

    case_id: str
    input_text: str
    expected: str
    format_kind: str


def _ordinal(day: int) -> str:
    if 11 <= (day % 100) <= 13:
        return f'{day}th'
    suffix = {1: 'st', 2: 'nd', 3: 'rd'}.get(day % 10, 'th')
    return f'{day}{suffix}'


def _format_messy_date(d: date, kind: str, rng: random.Random) -> str:
    month_full = _MONTHS_FULL[d.month - 1]
    month_abbr = _MONTHS_ABBR[d.month - 1]
    weekday = _WEEKDAYS[d.weekday()]
    if kind == 'iso_clean':
        return d.isoformat()
    if kind == 'month_day_year':
        return f'{month_full} {d.day}, {d.year}'
    if kind == 'abbr_dash':
        return f'{d.day:02d}-{month_abbr}-{d.year}'
    if kind == 'dmy_full':
        return f'{d.day} {month_full} {d.year}'
    if kind == 'slash_ymd':
        return f'{d.year}/{d.month}/{d.day}'
    if kind == 'dot_ymd':
        return f'{d.year}.{d.month:02d}.{d.day:02d}'
    if kind == 'ordinal_dmy':
        return f'{_ordinal(d.day)} {month_full}, {d.year}'
    if kind == 'weekday_prefix':
        return f'{weekday}, {month_abbr} {d.day} {d.year}'
    if kind == 'compact_ymd':
        return f'{d.year}{d.month:02d}{d.day:02d}'
    if kind == 'parenthetical_note':
        note = rng.choice(_NOTES)
        return f'{d.day} {month_abbr} {d.year} ({note})'
    raise ValueError(f'Unknown date format kind: {kind!r}')


def generate_corpus(seed: int = DEFAULT_SEED) -> dict[str, tuple[DateCase, ...]]:
    """Deterministically generate 30 climb, 30 check, and 30 holdout date-normalization cases."""
    rng = random.Random(seed)
    start = date(2005, 1, 1)
    used_dates: set[date] = set()

    def _next_date(*, require_single_digit: bool = False) -> date:
        while True:
            offset = rng.randint(0, 7500)
            cand = start + timedelta(days=offset)
            if cand in used_dates:
                continue
            if require_single_digit and cand.month >= 10 and cand.day >= 10:
                continue
            used_dates.add(cand)
            return cand

    splits: dict[str, tuple[DateCase, ...]] = {}
    for split_name in ('climb', 'check', 'holdout'):
        kinds: list[str] = []
        for kind in FORMAT_KINDS:
            kinds.extend([kind, kind, kind])
        rng.shuffle(kinds)
        cases: list[DateCase] = []
        for idx, kind in enumerate(kinds, 1):
            d = _next_date(require_single_digit=(kind == 'slash_ymd'))
            case_id = f'toy-{split_name}-{idx:02d}'
            cases.append(
                DateCase(
                    case_id=case_id,
                    input_text=_format_messy_date(d, kind, rng),
                    expected=d.isoformat(),
                    format_kind=kind,
                )
            )
        splits[split_name] = tuple(cases)
    return splits


def load_cases(
    split: Literal['climb', 'check', 'smoke'],
    *,
    cases_path: Path = CASES_PATH,
) -> dict[str, DateCase]:
    """Load non-held-out cases for ``climb``, ``check``, or ``smoke`` from ``cases.json``."""
    if split not in ('climb', 'check', 'smoke'):
        raise ValueError(f'Refusing non-dev split {split!r} in corpus.load_cases; holdout belongs to confirm')
    raw: dict[str, Any] = json.loads(Path(cases_path).read_text(encoding='utf-8'))
    target_splits = ('climb',) if split in ('climb', 'smoke') else ('check',)
    result: dict[str, DateCase] = {}
    for s_name in target_splits:
        for entry in raw[s_name]:
            case = DateCase(
                case_id=str(entry['case_id']),
                input_text=str(entry['input']),
                expected=str(entry['expected']),
                format_kind=str(entry['format_kind']),
            )
            result[case.case_id] = case
    return result
