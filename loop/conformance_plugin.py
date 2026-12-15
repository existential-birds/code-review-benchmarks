"""Pytest plugin exposing the loop adapter conformance kit to any adapter test suite (#783).

Registered via ``[project.entry-points.pytest11]`` in ``pyproject.toml`` so
downstream repositories pinning ``loop`` automatically receive the
``loop_conformance`` fixture, ``assert_adapter_conformance`` helper, and
``loop_conformance`` marker.

This module imports nothing from ``benchmarks/`` or ``adapters/``.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from loop import conformance, contract


def assert_adapter_conformance(
    agent: Path | str,
    *,
    adapter: contract.AgentAdapter | None = None,
    adapter_spec: str | None = None,
    fixtures: contract.ConformanceFixtures | None = None,
    fixtures_dir: Path | str | None = None,
    root: Path | None = None,
) -> contract.ConformanceReport:
    """Run all 10 offline conformance checks and fail the test if any check fails."""
    report = conformance.run_conformance(
        agent,
        adapter=adapter,
        adapter_spec=adapter_spec,
        fixtures=fixtures,
        fixtures_dir=fixtures_dir,
        root=root,
    )
    if not report.passed:
        pytest.fail(conformance.format_report(report), pytrace=False)
    return report


class ConformanceHelper:
    """Callable pytest fixture object wrapping :func:`run_conformance` and :func:`assert_adapter_conformance`."""

    def run(
        self,
        agent: Path | str,
        *,
        adapter: contract.AgentAdapter | None = None,
        adapter_spec: str | None = None,
        fixtures: contract.ConformanceFixtures | None = None,
        fixtures_dir: Path | str | None = None,
        root: Path | None = None,
    ) -> contract.ConformanceReport:
        """Run the conformance suite and return the structured :class:`ConformanceReport` without asserting."""
        return conformance.run_conformance(
            agent,
            adapter=adapter,
            adapter_spec=adapter_spec,
            fixtures=fixtures,
            fixtures_dir=fixtures_dir,
            root=root,
        )

    def __call__(
        self,
        agent: Path | str,
        *,
        adapter: contract.AgentAdapter | None = None,
        adapter_spec: str | None = None,
        fixtures: contract.ConformanceFixtures | None = None,
        fixtures_dir: Path | str | None = None,
        root: Path | None = None,
    ) -> contract.ConformanceReport:
        """Run the conformance suite and assert all 10 checks pass."""
        return assert_adapter_conformance(
            agent,
            adapter=adapter,
            adapter_spec=adapter_spec,
            fixtures=fixtures,
            fixtures_dir=fixtures_dir,
            root=root,
        )


def pytest_configure(config: pytest.Config) -> None:
    """Register the ``loop_conformance`` marker."""
    config.addinivalue_line(
        'markers',
        'loop_conformance: mark test as verifying adapter conformance against docs/loop-contract.md',
    )


@pytest.fixture
def loop_conformance() -> ConformanceHelper:
    """Pytest fixture providing offline loop adapter conformance verification."""
    return ConformanceHelper()
