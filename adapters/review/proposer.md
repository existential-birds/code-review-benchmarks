## Review adapter guidance

The harness in `$WORK` is Daydream's code review engine, scored on ReviewBench climb
cases across the declared stages `explore`, `verify`, and `synthesize`.

The suite runs Daydream's default profile with no options, on the backend, provider, and
model its reviewer slot names. A prompt, budget, or profile change happens by editing
Daydream's defaults; the reviewer's model belongs to the slot configuration, not the
harness defaults.

### Review-specific steps

1. Read Daydream's `AGENTS.md` and `CONTRIBUTING.md` in `$WORK`, and the owner its
   "Read before changing a subsystem" table names for what you change.
2. Run this revision's `daydream-trace-analysis` skill
   (`$WORK/.agents/skills/daydream-trace-analysis/SKILL.md`) against `$PACK`:

       mkdir -p /tmp/analysis
       python3 "$WORK/.agents/skills/daydream-trace-analysis/scripts/cohort.py" select \
         "$PACK"/trials/*/* --labels "$PACK/labels.jsonl" > /tmp/analysis/cohort.json

   Follow the skill's `references/cohorts.md` and `references/reports.md` to inspect
   batches and synthesize patterns, keeping scratch files in `/tmp/analysis` (never in
   `$WORK`).
3. Choose one supported pattern (ranked by recurrence, impact, confidence, and quality
   risk), preferring a seed below when the climb evidence supports it.
4. Set `category` to one of the trace-analysis skill's categories:
   `environment_scope`, `investigation_loop`, `handoff_loss`, `verification_gap`,
   `budget_allocation`, `finding_quality`, `backend_lifecycle`, or `capture_failure`.
5. Keep benchmark keywords (`harbor`, `reviewbench`, `aacr`) and review case names out
   of code, comments, tests, commit messages, `hypothesis`, `change`, and `prediction`.
   Cite cases only through `evidence` and `diagnosis.observed_signal`.
6. Include truthful incomplete coverage and findings ruled wrong in `quality_guardrails`.
   Run focused tests in `$WORK` before finishing so `make check` passes cleanly.
