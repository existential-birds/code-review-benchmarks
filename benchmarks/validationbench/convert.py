"""Turn the pinned Validation Bench tasks into Harbor tasks reviewed by Daydream.

Upstream publishes one Harbor task per pull request. This keeps its snapshot of the
pull request, ground truth and unchanged grader, and swaps in the pinned Daydream
reviewer, or a candidate build, under the configured reviewer slot. The grader moves to
its own container with a second checkout of the pull request, where ``judge.mjs`` runs it
and upstream's precision instruction on ``JUDGE``, through a Pi subscription login.
"""
from __future__ import annotations

import argparse
import ast
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import tomllib

from adapters.review import default_slots, slots
from benchmarks.daydream import build

PACKAGE = Path(__file__).resolve().parent
VALIDATION_BENCH_REVISION = '96e5d54709397244b9b21899fdb4e7fa8e823dd3'
# What upstream's task images run the grader with.
BUN = 'bun@1.3.14'
# Upstream's image up to its snapshot step, which Daydream's image replaces.
SNAPSHOT_STEP = 'COPY snapshot.sh /usr/local/bin/validation-bench-snapshot\n'
AGENT_HOSTS = 'allowed_hosts = ["api.anthropic.com", "api.openai.com"]\n'
GRADER_HOSTS = 'allowed_hosts = ["api.anthropic.com"]\n'
GRADER_KEY = '[verifier.env]\nANTHROPIC_API_KEY = "${ANTHROPIC_API_KEY}"\n'
# The judge's subscription token goes straight to OpenAI's API.
JUDGE_HOSTS = 'allowed_hosts = ["api.openai.com"]\n'
# Its own judge, not the loop's: the loop's baselines and noise record are tied to the slot in agent.toml.
JUDGE = dict(harness='pi', provider='openai', model='gpt-6.2-sol', effort='default')
# Within the login's validity in experiments/validationbench.yaml.
JUDGE_TIMEOUT_SEC = 2100.0
BASE_IMAGE = (f'FROM {build.NODE_IMAGE}\n'
              'RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates curl git ripgrep '
              'procps unzip && rm -rf /var/lib/apt/lists/*\n')


def check_source(upstream: Path) -> None:
    """Admit only the clean pinned checkout, whose metric is the copy this suite scores with."""
    revision = subprocess.run(['git', '-C', str(upstream), 'rev-parse', 'HEAD'], text=True, capture_output=True)
    if revision.returncode or revision.stdout.strip() != VALIDATION_BENCH_REVISION:
        raise ValueError(f'Expected Validation Bench revision {VALIDATION_BENCH_REVISION}')
    if subprocess.check_output(['git', '-C', str(upstream), 'status', '--porcelain'], text=True):
        raise ValueError('Expected a clean Validation Bench checkout; preserve operator changes')
    if ((upstream / 'judge/src/validation_bench_judge/metrics.py').read_bytes()
            != (PACKAGE / 'upstream/metrics.py').read_bytes()):
        raise ValueError("Validation Bench's metrics differ from benchmarks/validationbench/upstream/metrics.py")


def _replace(text: str, old: str, new: str, task: Path) -> str:
    if text.count(old) != 1:
        raise ValueError(f'Unexpected Validation Bench task: {task.name}')
    return text.replace(old, new)


def precision_instruction(upstream: Path) -> str:
    """Upstream's instruction to its precision judges, asking for the verdicts as the reply, not a file."""
    module = ast.parse((upstream / 'judge/src/validation_bench_judge/judge.py').read_text())
    [instruction] = [ast.literal_eval(node.value) for node in module.body if isinstance(node, ast.Assign)
                     and [target.id for target in node.targets if isinstance(target, ast.Name)] == ['INSTRUCTION']]
    old = 'Write /logs/artifacts/judgments.json with exactly one'
    if instruction.count(old) != 1:
        raise ValueError('Unexpected Validation Bench precision instruction')
    return instruction.replace(old, 'Reply with only a JSON object giving exactly one')


def configure_judge(tests: Path, pr: dict, snapshot: str, instruction: str, judge: dict) -> None:
    """Add this suite's judge and the pull request's checkout to the grader's container."""
    for folder, names in {'pi': ('pi_judge.mjs', 'package.json', 'package-lock.json'),
                          'validationbench': ('judge.mjs',)}.items():
        destination = tests / 'suite/benchmarks' / folder
        destination.mkdir(parents=True)
        for name in names:
            shutil.copy2(PACKAGE.parent / folder / name, destination / name)
    shutil.copy2(tests.parent / 'environment/snapshot.sh', tests / 'snapshot.sh')
    (tests / 'precision.md').write_text(instruction)
    (tests / 'pr.json').write_text(json.dumps({key: pr[key] for key in ('title', 'description')}, indent=2) + '\n')
    (tests / 'judge.json').write_text(json.dumps(judge, indent=2) + '\n')
    (tests / 'test.sh').write_text('#!/bin/bash\nexec node /tests/suite/benchmarks/validationbench/judge.mjs\n')
    (tests / 'Dockerfile').write_text(
        BASE_IMAGE + f'RUN npm install --global {BUN}\n'
        'COPY suite/benchmarks/pi/ /tests/suite/benchmarks/pi/\n'
        'RUN npm ci --omit=dev --prefix /tests/suite/benchmarks/pi\n' + SNAPSHOT_STEP + snapshot +
        # The judge's agent reads the checkout as another user.
        'RUN git config --system --add safe.directory /app\nCOPY . /tests/\n')


def configure_task(task: Path, pr: dict, image: tuple[str, dict[str, bytes], dict], reviewer: dict,
                   judge: dict, instruction: str) -> None:
    """Run Daydream in an upstream task, and its grader and this suite's judge in a separate container."""
    suffix, assets, identity = image
    access = slots.reviewer_access(reviewer)
    environment = task / 'environment'
    case = environment / 'daydream-case'
    case.mkdir()
    # The snapshot holds the pull request down to its merge base, not the base branch's tip.
    (case / 'case.json').write_text(json.dumps(dict(
        format='validation-bench', repository='/app', findings='/logs/artifacts/review.json',
        base=pr['merge_base_sha'], description=pr['title'] + '\n\n' + pr['description'],
        reviewer=reviewer, reviewer_credential=access['key']), indent=2) + '\n')
    (case / 'build.json').write_text(json.dumps(identity, indent=2) + '\n')
    build.write_assets(environment, assets)
    docker = (environment / 'Dockerfile').read_text()
    if docker.count(SNAPSHOT_STEP) != 1:
        raise ValueError(f'Unexpected Validation Bench task: {task.name}')
    snapshot = docker.split(SNAPSHOT_STEP)[1]
    # Daydream goes before the per-task snapshot so every task shares its layers.
    (environment / 'Dockerfile').write_text(
        BASE_IMAGE + suffix + SNAPSHOT_STEP + snapshot +
        f'COPY daydream-case/ {build.CASE_DIR}/\nRUN python -I -m benchmarks.daydream.entrypoint --freeze-comparison\n')
    if compose := build.reviewer_compose(reviewer):
        (environment / 'docker-compose.yaml').write_text(compose)
    configure_judge(task / 'tests', pr, snapshot, instruction, judge)
    config = (task / 'task.toml').read_text()
    config = _replace(config, AGENT_HOSTS, f'allowed_hosts = {json.dumps(list(access["hosts"]))}\n', task)
    config = _replace(config, GRADER_KEY, '', task)
    config = _replace(config, GRADER_HOSTS, JUDGE_HOSTS, task)
    config = _replace(config, '[verifier]\ntimeout_sec = 900.0\n',
                      f'[verifier]\nenvironment_mode = "separate"\ntimeout_sec = {JUDGE_TIMEOUT_SEC}\n', task)
    config = _replace(config, '[metadata]\n', '[metadata]\n' + build.task_metadata(identity, reviewer), task)
    # Large repositories take longer than Harbor's default ten minutes to fetch and check out.
    config = _replace(config, '[environment]\n', '[environment]\nbuild_timeout_sec = 1800.0\n', task)
    config += '\n[verifier.environment]\nbuild_timeout_sec = 1800.0\nnetwork_mode = "allowlist"\n' + JUDGE_HOSTS
    if tomllib.loads(config)['verifier']['allowed_hosts'] != ['api.openai.com']:
        raise ValueError(f'Unexpected Validation Bench task: {task.name}')
    (task / 'task.toml').write_text(config)


def generate_catalog(upstream: Path, output: Path, *, task_names: list[str] | None = None,
                     build_file: Path | None = None, reviewer: dict | None = None,
                     judge: dict | None = None) -> list[Path]:
    """Every pull request, or the named ones, under the reviewer slot, by default that in
    ``adapters/review/agent.toml``, and the judge slot, by default ``JUDGE``."""
    reviewer = slots.reviewer(reviewer if reviewer is not None else default_slots()[0])
    judge = slots.judge(judge if judge is not None else JUDGE)
    upstream, output = Path(upstream).resolve(), Path(output).resolve()
    check_source(upstream)
    image = build.reviewer_image(build_file)
    instruction = precision_instruction(upstream)
    prs = {pr['task']: pr for pr in map(json.loads, (upstream / 'data/validation-bench-v0.1.jsonl').read_text().splitlines())}
    names = sorted(prs if task_names is None else set(task_names))
    if unknown := set(names) - set(prs):
        raise ValueError(f'Unknown Validation Bench task names: {sorted(unknown)}')
    if output.exists():
        raise FileExistsError(f'Refusing to replace generated catalog: {output}')
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='.validationbench-', dir=output.parent) as temporary:
        staged = Path(temporary) / 'catalog'
        for name in names:
            shutil.copytree(upstream / 'tasks' / name, staged / name)
            configure_task(staged / name, prs[name], image, reviewer, judge, instruction)
        (staged / 'catalog.json').write_text(json.dumps(dict(
            validation_bench_revision=VALIDATION_BENCH_REVISION, reviewer=reviewer, judge=slots.judge_name(judge),
            daydream=image[2], tasks=names), indent=2) + '\n')
        staged.rename(output)
    return [output / name for name in names]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--upstream', type=Path, default=Path('.cache/src/validation-bench'),
                        help='Clean checkout of the pinned Validation Bench source')
    parser.add_argument('--output', type=Path, default=Path('artifacts/validationbench/tasks'))
    parser.add_argument('--task', action='append', dest='task_names',
                        help='Exact task to generate; repeat to select several')
    parser.add_argument('--build', type=Path, dest='build_file',
                        help="A candidate's build.json from benchmarks.daydream.build --candidate; omit for the pin")
    arguments = parser.parse_args()
    tasks = generate_catalog(arguments.upstream, arguments.output, task_names=arguments.task_names,
                             build_file=arguments.build_file)
    print(f'{len(tasks)} tasks in {arguments.output}')


if __name__ == '__main__':
    main()
