.DEFAULT_GOAL := help
.DELETE_ON_ERROR:
.PHONY: help setup quickstart view test aacr-source reviewbench-source validation-bench-source prereqs

HARBOR_COMMIT := 6099b8cf2bfbbb3e7ff1eb2163bfc4524dbd9ba5
# The other pins live in the code that checks them.
DAYDREAM_COMMIT := $(shell sed -n 's/.*"source_commit": "\([0-9a-f]*\)".*/\1/p' benchmarks/daydream/build.json)
DAYDREAM_WHEEL := $(shell sed -n 's/.*"wheel_name": "\([^"]*\)".*/\1/p' benchmarks/daydream/build.json)
DAYDREAM_ATIF_WHEEL := $(shell sed -n 's/.*"atif_wheel_name": "\([^"]*\)".*/\1/p' benchmarks/daydream/build.json)
AACR_COMMIT := $(shell sed -n "s/^AACR_REVISION = '\([0-9a-f]*\)'/\1/p" benchmarks/aacr/convert.py)
REVIEWBENCH_COMMIT := $(shell sed -n "s/^REVIEWBENCH_REVISION = '\([0-9a-f]*\)'/\1/p" benchmarks/reviewbench/convert.py)
VALIDATION_BENCH_COMMIT := $(shell sed -n "s/^VALIDATION_BENCH_REVISION = '\([0-9a-f]*\)'/\1/p" benchmarks/validationbench/convert.py)

# The reviewer slot's backend, which decides the reviewer's login or key.
REVIEWER_BACKEND := $(shell sed -n '/^\[slots\.reviewer\.config\]/,/^\[/s/^backend = "\(.*\)"/\1/p' adapters/review/agent.toml)

# Where Codex and Pi keep their logins, unless set.
REVIEWER_CODEX_AUTH_DIR ?= $(or $(CODEX_HOME),$(HOME)/.codex)
JUDGE_PI_AUTH_DIR ?= $(or $(PI_CODING_AGENT_DIR),$(HOME)/.pi/agent)
export REVIEWER_CODEX_AUTH_DIR JUDGE_PI_AUTH_DIR

CASE ?= bluewave-labs-checkmate-1897
QUICKSTART := artifacts/aacr/quickstart/$(CASE)
SRC := .cache/src
# What a generated task holds besides the pinned sources.
SUITE := $(shell git ls-files benchmarks)
PY := .venv/bin/python
SETUP := .venv/.setup

# $(call fetch,<repository>,<commit>,<name>): a clean checkout of one commit in $(SRC)/<name>.
# It drops the stamps of earlier commits, which the checkout no longer holds.
define fetch
rm -rf $(SRC)/$(3) $(SRC)/.$(3)-* && git init -q $(SRC)/$(3) && git -C $(SRC)/$(3) fetch -q --depth 1 $(1) $(2) \
	&& git -C $(SRC)/$(3) checkout -q FETCH_HEAD
endef

help:
	@echo 'make quickstart          Review and score one AACR case with the pinned Daydream (CASE=<name> for another)'
	@echo 'make view                Open the Harbor viewer on past jobs'
	@echo 'make setup               Build the pinned Daydream and install the suite into .venv'
	@echo 'make aacr-source         Fetch the pinned AACR-Bench into $(SRC)/aacr-bench'
	@echo 'make reviewbench-source  Fetch the pinned ReviewBench into $(SRC)/ReviewBench'
	@echo 'make validation-bench-source  Fetch the pinned Validation Bench into $(SRC)/validation-bench, and install its judge'
	@echo 'make test                Lint and run the tests'

quickstart: prereqs $(QUICKSTART)/catalog.json
	.venv/bin/harbor run -c experiments/aacr-baseline.yaml -p $(QUICKSTART) --job-name quickstart-$$(date +%Y%m%d-%H%M%S)

view: $(SETUP)
	.venv/bin/harbor view jobs

setup: $(SETUP)

aacr-source: $(SRC)/.aacr-bench-$(AACR_COMMIT)

reviewbench-source: $(SRC)/.ReviewBench-$(REVIEWBENCH_COMMIT)

validation-bench-source: $(SRC)/.validation-bench-$(VALIDATION_BENCH_COMMIT)

test: $(SETUP) $(SRC)/.ReviewBench-$(REVIEWBENCH_COMMIT)
	uvx ruff@0.14.0 check
	$(PY) -m mypy --strict loop/contract.py
	$(PY) -m mypy --strict loop_spec
	$(PY) -m pytest tests -q
	node --test tests/pi_judge.test.mjs

prereqs:
	@docker info >/dev/null 2>&1 || { echo 'Docker is not running.'; exit 1; }
	@if [ "$(REVIEWER_BACKEND)" = codex ]; then test -f "$(REVIEWER_CODEX_AUTH_DIR)/auth.json" || { echo 'No Codex login in $(REVIEWER_CODEX_AUTH_DIR): run codex login, or set REVIEWER_CODEX_AUTH_DIR.'; exit 1; }; \
	else test -n "$$OPENROUTER_API_KEY" || { echo 'The $(REVIEWER_BACKEND) reviewer in adapters/review/agent.toml needs OPENROUTER_API_KEY set.'; exit 1; }; fi
	@test -f "$(JUDGE_PI_AUTH_DIR)/auth.json" || { echo 'No Pi login in $(JUDGE_PI_AUTH_DIR): run /login in Pi, or set JUDGE_PI_AUTH_DIR.'; exit 1; }
	@node -e 'process.exit(JSON.parse(require("fs").readFileSync(process.argv[1], "utf8")).openai?.type === "oauth" ? 0 : 1)' "$(JUDGE_PI_AUTH_DIR)/auth.json" \
		|| { echo 'No ChatGPT subscription login in Pi: run /login in Pi and choose Sign in with ChatGPT.'; exit 1; }

$(QUICKSTART)/catalog.json: $(SETUP) $(SRC)/.aacr-bench-$(AACR_COMMIT) $(SUITE) adapters/review/agent.toml
	rm -rf $(QUICKSTART)
	$(PY) -m benchmarks.aacr.convert --upstream $(SRC)/aacr-bench --output $(QUICKSTART) --task $(CASE)

$(SETUP): benchmarks/daydream/build.json pyproject.toml benchmarks/pi/package-lock.json $(SRC)/.daydream-$(DAYDREAM_COMMIT)
	uv venv --clear --quiet --python 3.14 .venv
	$(PY) -m benchmarks.daydream.build $(SRC)/daydream
	uv pip install --python $(PY) --require-hashes -r .cache/daydream/runtime-requirements.lock
	uv pip install --python $(PY) "harbor @ git+https://github.com/harbor-framework/harbor@$(HARBOR_COMMIT)"
	uv pip install --python $(PY) --no-deps ".cache/daydream/$(DAYDREAM_WHEEL)" ".cache/daydream/$(DAYDREAM_ATIF_WHEEL)"
	uv pip install --python $(PY) -C editable_mode=compat -e '.[test]'
	npm ci --omit=dev --prefix benchmarks/pi
	touch $@

$(SRC)/.daydream-$(DAYDREAM_COMMIT):
	$(call fetch,https://github.com/existential-birds/daydream,$(DAYDREAM_COMMIT),daydream)
	touch $@

$(SRC)/.aacr-bench-$(AACR_COMMIT):
	$(call fetch,https://github.com/alibaba/aacr-bench,$(AACR_COMMIT),aacr-bench)
	touch $@

$(SRC)/.ReviewBench-$(REVIEWBENCH_COMMIT):
	$(call fetch,https://github.com/review-bench/ReviewBench,$(REVIEWBENCH_COMMIT),ReviewBench)
	npm ci --prefix $(SRC)/ReviewBench
	touch $@

# Its judge pins a later Harbor than this suite, so it gets its own environment.
$(SRC)/.validation-bench-$(VALIDATION_BENCH_COMMIT):
	$(call fetch,https://github.com/greptileai/validation-bench,$(VALIDATION_BENCH_COMMIT),validation-bench)
	uv venv --clear --quiet --python 3.14 .cache/validation-bench-judge
	uv pip install --python .cache/validation-bench-judge/bin/python $(SRC)/validation-bench/harness $(SRC)/validation-bench/judge
	touch $@
