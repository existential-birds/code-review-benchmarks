# /// script
# requires-python = ">=3.11"
# ///
"""Pool scored Validation Bench rewards into one metric; Harbor runs this as a uv script.

The ratios are upstream's own ``aggregate``. Until ``judge.py`` has judged the comments that
matched no labelled bug, ``precision`` counts every one of them as wrong, and there is no
``judged_precision`` or ``f1``. A null reward is a trial that produced no score.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

# uv runs this file in its own environment, from any working directory.
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from benchmarks.validationbench.upstream.metrics import aggregate


def compute(rewards: list[dict | None]) -> dict[str, int | float]:
    scored = [reward for reward in rewards if reward is not None]
    return {'total_trials': len(rewards), 'missing_trials': len(rewards) - len(scored), **aggregate(scored)}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('-i', '--input-path', type=Path, required=True)
    parser.add_argument('-o', '--output-path', type=Path, required=True)
    args = parser.parse_args()
    rewards = [json.loads(line) for line in args.input_path.read_text().splitlines()]
    args.output_path.write_text(json.dumps(compute(rewards)) + '\n')
