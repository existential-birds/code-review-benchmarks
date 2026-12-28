# Code Review Benchmarks

<p align="center">
  <a href="https://github.com/existential-birds/code-review-benchmarks/tags"><img alt="Latest version" src="https://img.shields.io/github/v/tag/existential-birds/code-review-benchmarks?sort=semver&amp;label=Version&amp;color=FFD64D&amp;style=for-the-badge&amp;logo=github&amp;logoColor=FFD64D&amp;labelColor=16132B"></a>
  <a href="https://github.com/existential-birds/code-review-benchmarks/blob/main/.github/workflows/tests.yml"><img alt="CI disabled" src="https://img.shields.io/badge/CI-Disabled-B7BCCB?style=for-the-badge&amp;logo=githubactions&amp;logoColor=B7BCCB&amp;labelColor=16132B"></a>
  <a href="https://github.com/existential-birds/code-review-benchmarks/blob/main/LICENSE"><img alt="Apache 2.0 license" src="https://img.shields.io/badge/License-Apache_2.0-E39DFD?style=for-the-badge&amp;logo=apache&amp;logoColor=E39DFD&amp;labelColor=16132B"></a>
</p>

Measures how well [Daydream](https://github.com/existential-birds/daydream) reviews
code, so we can tell whether a new version or configuration is actually better.
Each pull request in a benchmark becomes a [Harbor](https://github.com/harbor-framework/harbor)
task: Daydream's committed review, its only reviewer since 0.35.0, reviews it in a
sandbox, then a separate judge matches the findings against human-reviewed reference
findings. The benchmarks are
[AACR-Bench](benchmarks/aacr/README.md), [ReviewBench](benchmarks/reviewbench/README.md)
and [Validation Bench](benchmarks/validationbench/README.md).

Scores are precision, recall and their F1, pooled across review cases. AACR-Bench and
ReviewBench scores aren't comparable with those benchmarks' published results, because the
judge differs. Validation Bench runs its publisher's own judges, to compare Daydream with
the published reviewers. See [score equivalence](docs/citing.md#score-equivalence).

Every benchmark runs the one Daydream build pinned in
[`benchmarks/daydream/build.json`](benchmarks/daydream/build.json), currently the
[Daydream `0.64.0`](https://github.com/existential-birds/daydream/releases/tag/v0.64.0) release at `5cfc118`. To measure another
version, change that file, run `make setup` and regenerate the catalogs; Harbor
refuses to run a task generated for a different pin. To score an unreleased commit
without changing the pin, build it with `--candidate <commit>` and pass the
`build.json` it prints to a converter's `--build`.

Who reviews, who judges and who proposes changes for the code-review [loop](loop/) are
three **slots** in [`adapters/review/agent.toml`](adapters/review/agent.toml):
`[slots.reviewer.config]`, `[slots.judge.config]` and `[slots.proposer.config]`. The
reviewer is a harness, backend, provider, model and effort (plus `system1`); the judge a
harness, provider, model and effort; the proposer a CLI, model and effort. By default
Daydream reviews on its Pi backend through OpenRouter with
`deepseek/deepseek-v4.1-flash-1017`, `gpt-6.1-sol` judges through Pi on a ChatGPT
subscription, and Codex with `gpt-6.2-sol` proposes. The converters bake the reviewer
and judge slots into each catalog, so regenerate a catalog after changing them, and the
loop compares only scores made under the same comparable slots.

## Quick start

You need Docker, Git LFS, [`uv`](https://docs.astral.sh/uv/), Node 22.19+ and `make`,
plus the reviewer's key and the judge's login: `OPENROUTER_API_KEY` set in your shell
for the default Pi reviewer (or, with a Codex reviewer slot, [Codex](https://github.com/openai/codex)
signed in with a ChatGPT subscription, `codex login`), and [Pi](https://github.com/earendil-works/pi)
1.6 or later logged in with your ChatGPT subscription (`/login`, "Sign in with ChatGPT") for
the judge.

```sh
git clone https://github.com/existential-birds/code-review-benchmarks
cd code-review-benchmarks
make quickstart
```

This installs the pinned Harbor and Daydream into `.venv`, generates one AACR review
case and runs it: Daydream reviews the pull request in a container, the judge scores
its findings, and Harbor prints the scores. `make view` opens the viewer on the
result, and `make help` lists the other commands.

Harbor hands `OPENROUTER_API_KEY` to the reviewer agent's commands only, never the
judge's, from the experiments' agent `env`, and saves `${OPENROUTER_API_KEY}` in a job's configuration in
place of its value. The judge uses the login Pi already keeps, in `~/.pi/agent` unless
`PI_CODING_AGENT_DIR` says otherwise; a Codex reviewer slot uses Codex's, in `~/.codex` unless
`CODEX_HOME` does. To point elsewhere, set `JUDGE_PI_AUTH_DIR` and `REVIEWER_CODEX_AUTH_DIR` to the real folders,
not copies ([what each container sees](benchmarks/aacr/README.md#logins)). Add
`CASE=<name>` to review a different AACR case.

The [AACR guide](benchmarks/aacr/README.md) covers full runs, reruns and reading
results. The [ReviewBench guide](benchmarks/reviewbench/README.md) runs the same
reviewer and logins on ReviewBench's pull requests. The
[Validation Bench guide](benchmarks/validationbench/README.md) runs it on Validation
Bench's, and needs Anthropic and OpenAI API keys for the judges.

To tune Daydream or any other adapter with the general loop, which proposes changes,
scores them on dev cases and confirms kept ones on held-out, see [Run the loop](docs/loop.md).
To plug a new agent into the loop behind the [plug-in contract](docs/loop-contract.md),
see [Add an agent](docs/loop-add-an-agent.md).

See [CHANGELOG.md](CHANGELOG.md) for release notes and [CONTRIBUTING.md](CONTRIBUTING.md)
for contribution, versioning and release conventions.
