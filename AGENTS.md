# Agent guidance

Read [CONTRIBUTING.md](CONTRIBUTING.md) before making changes or working on a PR.
Tracked skills live in `.agents/skills/`, linked from `.claude/skills/`.

- **Never bypass Git hooks.** Don't use `--no-verify` or disable hooks, even for
  unrelated failures; fix the cause and retry normally, or report the blocker.
- **Fix first, then answer.** When asked for a fix, make and verify it before
  replying; don't stop to propose a plan or ask what the repo can answer.
- **Report whole-session status.** Before saying "done" or handing off, check the
  whole session: say "done" only when nothing remains open; otherwise list every
  unmerged PR, unfinished step and running job with what it needs.
- **Fix root causes upstream.** Fix defects in Daydream or other owner-controlled
  dependencies there; never mask them with workarounds here unless asked by name.
- **Preserve committed work and live runs.** Don't revert changes unasked; when a
  better fix lands, say so and let the owner decide. Let healthy live jobs finish
  (resuming can delete trials), and use a worktree to edit alongside a live job or
  active branch.

## General improvement loop layout and boundaries

- **Package isolation (`loop/`, `loop_spec/`)**: `loop/` is the agent-independent loop
  core (`general-loop`) and **must never import `adapters/` or `benchmarks/`**.
  `loop_spec/` is standalone and **must never import `loop/`, `adapters/`, or
  `benchmarks/`**.
- **Public vs. closed adapters**: Public adapters (`adapters/review/`, `adapters/toy/`)
  live under `adapters/` behind [`loop/contract.py`](loop/contract.py). Closed agent
  corpora, held-out lists, harnesses, settings, and seeds belong in private downstream
  repositories (`daydream-enterprise/<feature>/loop/`), never here.
- **Authoritative docs**: [Plug-in contract](docs/loop-contract.md), [Operator guide](docs/loop.md),
  [Add an agent](docs/loop-add-an-agent.md), [Noise measurement](docs/loop-noise.md),
  [Graph spec](docs/loop-spec.md), and [Glossary](GLOSSARY.md).
- **Verification**: Run `make test` (`ruff`, `mypy --strict loop/contract.py`,
  `mypy --strict loop_spec`, `pytest tests`, `node --test tests/*.test.mjs`) and
  `python -m loop conformance --agent <path>` when touching adapters or loop contracts.

## Writing tests

Write a test only when it passes every step:

1. **Name the bug.** It must be realistic, hurt a user or operator, and slip past
   every type, guard and existing test. If you can't name one, don't write the test.
2. **Take the expected result from the requirement,** never from reading the code.
3. **Go in through the public entry point** and check what the caller or other
   system receives. Fake only what we don't control, such as the network or clock.
4. **Break the exact branch it covers.** The test must fail on its own assertion.
   Then restore the code and see it pass.
5. **Refactor-proof it.** A change that keeps behavior must not break the test.

Extend an existing test before adding one. Never add a test to satisfy or pre-empt
a review comment. For each new test, give the bug and the step 4 failure in the PR.
