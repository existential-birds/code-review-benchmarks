"""Code-review landing specifics: Daydream PR template, changelog rule, commit signing, and pin bump."""
from __future__ import annotations

from collections.abc import Mapping, Sequence
import json
from pathlib import Path
import re
import shlex
import sys
from typing import Any

from adapters.review import metrics as review_metrics
from benchmarks.daydream import build
from loop import guard, land, sets, settings, slots

ROOT = Path(__file__).resolve().parents[2]
CLONE = Path('.cache/loop/daydream')
DAYDREAM = 'existential-birds/daydream'
SUITE_URL = 'https://github.com/existential-birds/code-review-benchmarks'
TEMPLATE = '.github/PULL_REQUEST_TEMPLATE.md'
SUITE_TEMPLATE = Path('.github/pull_request_template.md')
BUMPS = Path('.cache/loop/bump')
PIN = Path('benchmarks/daydream/build.json')
CONFIRMED = 'Confirmed on the held-out split.'
# The package Daydream ships: a change there changes what its users get, so it is notable.
PACKAGE = 'daydream/'
COMMENT = re.compile(r'<!--.*?-->', re.DOTALL)
SIGNING = """No signing key: Daydream's pre-push hook refuses unsigned commits. Set one up, then run this again:

    git config --global gpg.format ssh
    git config --global user.signingkey ~/.ssh/<your-key>.pub
    ssh-add ~/.ssh/<your-key>        # ssh-add -l must list it

or a GPG key with git config --global user.signingkey <key-id>. Daydream's CONTRIBUTING.md,
"SSH signing", has the details."""

LOOP_IDENTITY = {
    f'GIT_{role}_{key}': value
    for role in ('AUTHOR', 'COMMITTER')
    for key, value in (('NAME', 'Daydream loop proposer'), ('EMAIL', 'proposer@daydream-loop.invalid'))
}


def _config(repository: Path, *key: str) -> str:
    """A setting as the person's Git reads it; the loop's own Git reads no global settings."""
    try:
        return land.person_git(repository, 'config', '--get', *key).strip()
    except RuntimeError:
        return ''


def check_signing_key(clone: Path) -> None:
    if not _config(clone, 'user.signingkey'):
        raise land.Stop(SIGNING)


def changelog(text: str, line: str) -> str:
    """CHANGELOG.md with the line added under [Unreleased]'s Changed, made if absent."""
    lines = text.split('\n')
    try:
        at = next(number for number, value in enumerate(lines) if value.startswith('## [Unreleased]'))
    except StopIteration:
        raise ValueError('CHANGELOG.md has no [Unreleased] section') from None
    end = next((number for number in range(at + 1, len(lines)) if lines[number].startswith('## ')), len(lines))
    changed = next((number for number in range(at + 1, end) if lines[number].strip() == '### Changed'), None)
    if changed is None:
        lines[at + 1:at + 1] = ['', '### Changed', '', line]
    else:
        lines.insert(changed + 2 if lines[changed + 1:changed + 2] == [''] else changed + 1, line)
    return '\n'.join(lines)


def sign(clone: Path, worktree: Path) -> str:
    """Amend the commit signed, with the person as committer when global settings name one; return it."""
    identity: list[str] = []
    for key in ('user.name', 'user.email'):
        if value := _config(clone, '--global', key):
            identity += ['-c', f'{key}={value}']
    try:
        land.person_git(worktree, *identity, 'commit', '--quiet', '--amend', '--no-edit', '--gpg-sign')
    except RuntimeError as error:
        raise land.Stop(f'Signing the commit failed: {error}\n\n{SIGNING}') from None
    # A good signature, as Daydream's pre-push gate requires (%G? is G), not just a signature header.
    if (status := land.person_git(worktree, 'log', '-1', '--format=%G?').strip()) != 'G':
        raise land.Stop(f'The commit is not signed with a key Git can verify (signature status {status!r}).\n\n{SIGNING}')
    return guard.git(worktree, 'rev-parse', 'HEAD').strip()


def recheck_rebased(loaded: settings.Settings, worktree: Path, main: str, commit: str) -> dict[str, Any]:
    """Re-run review guard and gate after rebasing onto a moved ``origin/main``."""
    names = guard.benchmark_names(loaded=loaded)
    checked = guard.check(worktree, main, commit, loaded, names)
    if not checked['accepted']:
        raise land.Stop(
            'After the rebase onto origin/main the guard refused it: '
            + '; '.join(f'{refusal["check"]}: {refusal["detail"]}' for refusal in checked['refusals'])
        )
    return {**checked['gate'], 'commit': checked['commit']}


def finalize_commit(
    loaded: settings.Settings,
    clone: Path,
    worktree: Path,
    files: Sequence[str],
    proposal: Mapping[str, Any],
    *,
    dry_run: bool,
) -> tuple[str, dict[str, Any]]:
    """Apply Daydream's CHANGELOG.md rule and commit signing."""
    notable = any(path.startswith(PACKAGE) for path in files)
    line = ''
    if notable:
        line = '- ' + ' '.join(proposal.get('change', {}).get('description', proposal['hypothesis']).split())
        names = guard.benchmark_names(loaded=loaded)
        pattern = guard.name_pattern(names)
        if guard.KEYWORDS.search(line) or pattern.search(line):
            raise land.Stop(
                f'The changelog line would name a benchmark or a review case; write it by hand in {worktree} '
                f'under [Unreleased], then sign: git commit --amend -S. The line: {line}'
            )
        path = worktree / 'CHANGELOG.md'
        path.write_text(changelog(path.read_text(), line))
        guard.git(worktree, 'add', 'CHANGELOG.md')
    if dry_run:
        # A dry run takes no step that needs the person's key: the changelog goes in unsigned, as the loop.
        guard.git(worktree, 'commit', '--quiet', '--amend', '--no-edit', environment=LOOP_IDENTITY)
        commit = guard.git(worktree, 'rev-parse', 'HEAD').strip()
    else:
        commit = sign(clone, worktree)
    return commit, dict(notable=notable, signed=not dry_run, changelog=line.removeprefix('- '))


def _number(value: object, sign_prefix: bool = False) -> str:
    return '–' if value is None else f'{value:+.4f}' if sign_prefix else f'{value:.4f}'


def scores_text(stage: str, scores: Mapping[str, Any]) -> str:
    """One stage's dev scores for both builds: every round, the means, the gain, the threshold and each guard."""
    matched = scores['matched']
    lines = [
        f'**{stage.capitalize()} set** (`loop/{stage}.txt`): {matched["cases"]} of {matched["of"]} cases '
        f'scored in every round of both builds; {scores["rounds"]["candidate"]} rounds each.',
        '',
        '| Build | Round | ' + ' | '.join(review_metrics.METRICS) + ' | cost per case (USD) | seconds per case |',
        '| --- | --- |' + ' --- |' * (len(review_metrics.METRICS) + 2),
    ]
    for side in ('baseline', 'candidate'):
        rows = [(str(number), entry) for number, entry in enumerate(scores[side]['rounds'], 1)]
        for label, entry in [*rows, ('mean', scores[side]['mean'])]:
            figures = [_number(entry.get(key)) for key in (*review_metrics.METRICS, 'cost_per_case', 'seconds_per_case')]
            lines.append(f'| {side} | {label} | ' + ' | '.join(figures) + ' |')
    gains = ', '.join(f'{key} {_number(value, True)}' for key, value in scores['gain'].items())
    lines += [
        '',
        f'Gain in grounded F1: {_number(scores["gain"]["grounded_f1"], True)}, against a threshold of '
        f'{_number(scores["needed_gain"])}. Every gain: {gains}.',
    ]
    if scores.get('guards'):
        lines += ['', '| Guard | Baseline | Candidate | Limit | Passed |', '| --- | --- | --- | --- | --- |']
        lines += [
            f'| {key} | {_number(guard_["baseline"])} | {_number(guard_["candidate"])} | '
            f'{_number(guard_["limit"])} | {"yes" if guard_["passed"] else "no"} |'
            for key, guard_ in scores['guards'].items()
        ]
    return '\n'.join(lines)


def answer(item: str, facts: Mapping[str, Any]) -> str:
    """One checklist item of Daydream's template, checked only with its evidence, else why not."""
    low = item.lower()
    if 'template' in low:
        return f'- [x] {item}'
    if 'make check' in low:
        return (
            f'- [x] {item}'
            if facts['gate']
            else f'- [ ] {item} (not run on this commit by the loop: a person runs it, and the pre-push hook does)'
        )
    if 'test-audit' in low:
        return (
            f'- [ ] {item} (blocked: the change touches tests, so a person runs it)'
            if facts['tests']
            else f'- [ ] {item} N/A: no test files changed'
        )
    if 'semantic versioning' in low:
        return f'- [x] {item}'
    if 'changelog' in low:
        return (
            f'- [x] {item}'
            if facts['notable']
            else f'- [ ] {item} N/A: no file under `{PACKAGE}` changed, so what users get is unchanged'
        )
    return f'- [ ] {item} (for a person to answer before this is ready for review)'


def fill(template: str, sections: Mapping[str, str], facts: Mapping[str, Any]) -> str:
    """The template with its comments removed, the sections given filled and its checklist answered."""
    parts = re.split(r'^(## .*)$', COMMENT.sub('', template), flags=re.MULTILINE)
    out = [parts[0].strip()] if parts[0].strip() else []
    for heading, text in zip(parts[1::2], parts[2::2]):
        name = heading[3:].strip()
        if name in sections:
            text = sections[name]
        elif name == 'Checklist':
            text = '\n'.join(
                answer(line[6:].strip(), facts) if line.startswith('- [ ] ') else line
                for line in text.strip().split('\n')
            )
        out.append(f'{heading}\n\n{text.strip()}')
    return '\n\n'.join(out) + '\n'


def added(landed: Mapping[str, Any]) -> str:
    """What landing added to the scored commit: the changelog line when notable, the signature unless a dry run."""
    parts = [part for part, done in (('the changelog line', landed['notable']), ('the signature', landed['signed'])) if done]
    return f'with {" and ".join(parts)} added' if parts else 'unchanged but for its committer, unsigned for a dry run'


def body(
    template: str,
    run: str,
    n: int,
    start: Mapping[str, Any],
    entry: Mapping[str, Any],
    line_sha256: str,
    landed: Mapping[str, Any],
    *,
    agent_path: Path | None = None,
) -> str:
    """The pull request's body, from Daydream's template: everything but held-out numbers and cases."""
    proposal, candidate, cost = entry['proposal'], entry['candidate'], entry.get('cost', {})
    change, scores = proposal.get('change', {}), entry['scores']
    description = change.get('description') or proposal['hypothesis']
    climb = scores['climb']
    check = f' and {_number(scores["check"]["gain"]["grounded_f1"], True)} on the check set' if 'check' in scores else ''
    scored = candidate['commit']
    rebased = (
        f'The scored commit `{scored}` and the proposed commit `{landed["commit"]}` differ by a rebase onto '
        f'`origin/main` at `{landed["main"]}`, which moved since the baseline `{candidate["baseline"]}`; '
        'the guard and the gate passed again on the rebased change.'
        if landed['moved']
        else f'The proposed commit `{landed["commit"]}` is the scored commit `{scored}` {added(landed)}; `main` '
        'has not moved since the baseline.'
    )
    name = f'{run}-{n}-rescore'
    build_file = f'.cache/daydream-candidates/{scored}/build.json'
    planned = climb['rounds']['planned']
    resolved_agent: Path | str = Path('adapters/review/agent.toml') if agent_path is None else agent_path
    try:
        resolved_agent = Path(resolved_agent).resolve().relative_to(ROOT.resolve())
    except ValueError:
        pass
    replay_command = (
        f'.venv/bin/python -m loop replay --agent {shlex.quote(str(resolved_agent))} {shlex.quote(run)}'
    )
    commands = '\n'.join((
        f'git clone {SUITE_URL} && cd code-review-benchmarks && git checkout {start["suite_commit"]}',
        'make setup && make reviewbench-source',
        f'.venv/bin/python -m benchmarks.daydream.build <daydream-clone> --candidate {scored}',
        f'.venv/bin/python -m loop.rounds --build pinned --cases loop/climb.txt --rounds {planned} --name {name}-base',
        f'.venv/bin/python -m loop.rounds --build {build_file} --cases loop/climb.txt --rounds {planned} --name {name}',
        f'.venv/bin/python -m loop.decide --baseline artifacts/loop/{name}-base/summary.json '
        f'--candidate artifacts/loop/{name}/summary.json --stage climb',
    ))
    semver = (
        f'Compatibility: a compatible change to review behaviour in {", ".join(f"`{path}`" for path in landed["files"])}, '
        'with no change meant to a public contract (API, CLI, configuration or result format): a patch '
        'release under 0.y.z. A reviewer confirms.'
    )
    changelog_answer = (
        f'Changelog: added under `[Unreleased]` → `Changed`: {landed["changelog"]}'
        if landed['notable']
        else f'Changelog: N/A, since no file under `{PACKAGE}` changed.'
    )
    gate = landed['gate']
    gate_passed = gate.get('returncode') == 0 and not gate.get('timed_out')
    gate_line = (
        f'- `make check` passed in the guard\'s clean clone of `{gate.get("commit", scored)}` in '
        f'{gate.get("seconds")} seconds, with a throwaway HOME (`loop.guard`).'
        if gate_passed
        else '- `make check` was not run by the loop on this commit.'
    )
    judge_label = start.get('judge') or (
        slots.judge_name(start['slots']['judge']) if 'judge' in (start.get('slots') or {}) else 'unknown'
    )
    sections = {
        'Summary': '\n'.join((
            f'- {proposal["hypothesis"]}',
            f'- {description}',
            f'- Kept on dev with a grounded F1 gain of {_number(climb["gain"]["grounded_f1"], True)} on the climb set '
            f'(threshold {_number(climb["needed_gain"])}){check}. {CONFIRMED}',
        )),
        'Motivation': '\n'.join((
            f'Proposed by the Daydream tuning loop from dev review evidence (run `{run}`, iteration {n}).',
            '',
            f'- Hypothesis: {proposal["hypothesis"]}',
            f'- Pattern: `{change.get("pattern", "unnamed")}` ({proposal["category"]})',
            f'- Prediction: {proposal["prediction"]}',
            f'- Rejected if: {proposal["rejection_criterion"]}',
            '- Evidence pointers, in the evidence pack of the baseline\'s climb-set rounds:',
            *(f'  - `{pointer}`' for pointer in proposal['evidence']),
        )),
        'Changes': '\n'.join(('### Changed', '', f'- {description}', *(f'  - `{path}`' for path in landed['files']))),
        'Test Plan': '\n'.join((
            gate_line,
            '',
            'Dev scores of the baseline (the pinned build) and the candidate, from the iteration\'s ledger entry. '
            'Each round is one trial per review case.',
            '',
            scores_text('climb', climb),
            *(('', scores_text('check', scores['check'])) if 'check' in scores else ()),
            '',
            f'Cost of the iteration: {cost.get("trials", "–")} trials, '
            f'{_number(cost.get("cost_usd_equiv"))} USD-equivalent, '
            f'{round((cost.get("reviewer_seconds") or 0) / 3600, 1)} reviewer-hours, '
            f'{round((cost.get("wall_seconds") or 0) / 3600, 1)} hours of wall time.',
            '',
            CONFIRMED,
        )),
        'Additional Context': '\n'.join((
            f'- {rebased}',
            f'- Suite: {SUITE_URL} at `{start["suite_commit"]}`; judge `{judge_label}`.',
            f'- Candidate wheel SHA-256 (the scored commit): `{candidate.get("wheel_sha256")}`.',
            f'- Ledger: run `{run}`, iteration {n}, line SHA-256 `{line_sha256}` '
            f'(`python -m loop.ledger show {run}` prints it).',
            f'- {semver}',
            f'- {changelog_answer}',
            '',
            'To replay offline from the run records:',
            '',
            '```sh',
            replay_command,
            '```',
            '',
            'To score it again:',
            '',
            '```sh',
            commands,
            '```',
        )),
    }
    tests = any(path.startswith('tests/') for path in landed['files'])
    return fill(template, sections, dict(gate=gate_passed, tests=tests, notable=landed['notable']))


def render_body(
    clone: Path,
    run: str,
    n: int,
    start: Mapping[str, Any],
    entry: Mapping[str, Any],
    line_sha256: str,
    landed: Mapping[str, Any],
    *,
    agent_path: Path | None = None,
) -> str:
    """Fetch Daydream's PR template at ``origin/main`` and fill it for the confirmed winner."""
    template = guard.git(clone, 'show', f'origin/main:{TEMPLATE}')
    return body(template, run, n, start, entry, line_sha256, landed, agent_path=agent_path)


def bump(tag: str, root: Path = ROOT) -> dict[str, Any]:
    """Prepare the pin change as a branch here, with a body from this repository's template; run no pilot."""
    clone = root / CLONE
    guard.git(clone, 'fetch', '--quiet', '--tags', 'origin')
    identity = json.loads(build.build_candidate(clone, tag, root / '.cache/daydream-candidates').read_text())
    current = json.loads((root / PIN).read_text())
    pin = {key: identity[key] for key in build.PIN_KEYS}
    pin['codex_cli'] = current['codex_cli']
    pin['pi_cli'] = current['pi_cli']
    version = identity['version']
    branch, worktree = f'pin/daydream-{version}', root / BUMPS / version
    # The person's commit in this repository: their identity and configuration, and its hooks on.
    land.person_git(root, 'worktree', 'add', '--quiet', '-b', branch, str(worktree), 'HEAD')
    (worktree / PIN).write_text(json.dumps(pin, indent=2) + '\n')
    land.person_git(worktree, 'add', str(PIN))
    land.person_git(worktree, 'commit', '--quiet', '-m', f'Pin Daydream {version}')
    pilot = f'artifacts/reviewbench/pin-{version}-pilot'
    body_path = root / BUMPS / f'{version}.md'
    checks = [
        'make setup',
        'make test',
        f'.venv/bin/python -m benchmarks.reviewbench.convert --upstream .cache/src/ReviewBench --output {pilot} '
        f'--split dev --task {sets.read(sets.CLIMB)[0]}',
        f'.venv/bin/harbor run -c experiments/reviewbench.yaml -p {pilot} -k 1 -n 2 -r 0 '
        f'--job-name pin-{version}-reviewbench-pilot',
        'make quickstart',
    ]
    steps = [
        f'cd {worktree}',
        *checks,
        f'git push --set-upstream origin {branch}',
        f'gh pr create --draft --base main --head {branch} --title {shlex.quote(f"Pin Daydream {version}")} '
        f'--body-file {body_path}',
    ]
    text = fill(
        (root / SUITE_TEMPLATE).read_text(),
        {
            'Summary': '\n'.join((
                f'Pins Daydream {version} (`{pin["source_commit"]}`, wheel SHA-256 `{pin["wheel_sha256"]}`), the '
                "release holding the loop's merged winners. [What make test and the pilots showed.]",
                '',
                'Issue: Related to https://github.com/existential-birds/code-review-benchmarks/issues/57',
            )),
            'Added': '- None.',
            'Changed': f'- `benchmarks/daydream/build.json` pins Daydream {version}, from {current["version"]}.',
            'Removed': '- None.',
            'Verification steps': '\n'.join((
                '- [ ] Ran the relevant documented repository checks and recorded the outcome below, or explained why '
                'they are not applicable.',
                '- [ ] For custom code, recorded the Harbor-first evidence required by `CONTRIBUTING.md`, or explained '
                'why it is not applicable. N/A: the pin only, no custom code.',
                '- [ ] Updated `CHANGELOG.md` under `[Unreleased]` and noted SemVer impact, or explained why it is not '
                'applicable.',
                '',
                'Verified revision: [commit SHA]',
                '',
                *(f'- `{check}` — [result]' for check in checks),
            )),
            'Review context': '- The ReviewBench pilot is one climb-set case from the dev split; no held-out case is '
            'scored for a pin bump.',
        },
        {},
    )
    body_path.write_text(text)
    print(
        f'Prepared {branch} in {worktree}; nothing was run or pushed. Next:\n'
        + '\n'.join(f'    {step}' for step in steps),
        file=sys.stderr,
    )
    return dict(branch=branch, worktree=str(worktree), pin=pin, body=str(body_path), steps=steps)
