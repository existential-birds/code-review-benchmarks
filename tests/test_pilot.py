"""AACR experiment settings as Harbor composes them into a job plan."""
import asyncio
from pathlib import Path

from harbor.cli.config_sources import load_config_source, merge_config
from harbor.cli.jobs import _APPEND_CONFIG_PATHS
from harbor.job_plan import JobPlan
from harbor.models.job.config import JobConfig


def test_the_pilot_runs_each_of_its_cases_once_with_the_shared_settings(tmp_path):
    root = Path(__file__).resolve().parents[1]
    baseline = load_config_source(root / 'experiments/aacr-baseline.yaml')
    pilot = load_config_source(root / 'experiments/aacr-pilot.yaml')
    config = JobConfig.model_validate(merge_config(baseline, pilot, append_paths=_APPEND_CONFIG_PATHS))
    [dataset] = pilot['datasets']
    # Held-out cases are only for confirming a change.
    assert not set(dataset['task_names']) & set((root / 'benchmarks/aacr/holdout.txt').read_text().split())
    for name in [*dataset['task_names'], 'unselected-case']:
        task = tmp_path / name
        (task / 'environment').mkdir(parents=True)
        (task / 'tests').mkdir()
        (task / 'instruction.md').write_text('Review the comparison.\n')
        (task / 'task.toml').write_text('[agent]\ntimeout_sec = 5400.0\n')
        (task / 'environment/Dockerfile').write_text('FROM scratch\n')
        (task / 'tests/test.sh').write_text('#!/bin/sh\nexit 0\n')
    config.datasets[0].path = tmp_path
    config.jobs_dir = tmp_path / 'jobs'
    trials = asyncio.run(JobPlan.from_config(config)).trial_configs
    assert sorted(trial.task.path.name for trial in trials) == sorted(dataset['task_names'])
    for trial in trials:
        assert trial.agent.kwargs['capture_data'] is True and trial.environment.kwargs['auto_mounting'] is True
        assert trial.verifier.import_path == 'benchmarks.daydream.verifier:DaydreamVerifier'
        # A Pi reviewer's key, by reference: the saved configuration never holds its value.
        assert trial.agent.env == {'OPENROUTER_API_KEY': '${OPENROUTER_API_KEY:-}'}
