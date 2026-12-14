"""Template variable extraction without template rendering."""
from __future__ import annotations

import re

TEMPLATE_VAR_PATTERN: re.Pattern[str] = re.compile(r'\{\{\s*([^{}\s]+)\s*\}\}')


def extract_template_variables(template: str) -> tuple[str, ...]:
    """Extract unique ``{{ name }}`` variables in first-appearance order without rendering."""
    seen: set[str] = set()
    ordered: list[str] = []
    for match in TEMPLATE_VAR_PATTERN.finditer(template):
        name = match.group(1)
        if name not in seen:
            seen.add(name)
            ordered.append(name)
    return tuple(ordered)
