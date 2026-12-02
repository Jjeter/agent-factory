# Planning archive (v0.1.0)

These are the GSD planning files from building v0.1.0 (2026-02-28 to 2026-03-10). They record
what was decided, why, and what research backed it. They are history, not instructions: nothing
here describes the current state or tells an agent what to do next. For that, see
`docs/HANDOFF-2026-12-02.md` and `docs/known-issues.md`.

Restored here on 2026-12-02 after briefly being deleted. They lived at `.planning/` until then,
so paths inside the files still point there. Code comments no longer carry the requirement IDs
(SEC-01, HB-04 and so on); search `REQUIREMENTS.md` by topic instead.

- `PROJECT.md`: the original goal, scope and constraints.
- `REQUIREMENTS.md`: requirements with their IDs.
- `ROADMAP.md`: the seven phases and what each delivered.
- `STATE.md`: the session log, newest first, with the key decisions from each session.
- `phases/NN-*/`: per phase, `CONTEXT.md` (decisions gathered before planning), `RESEARCH.md`,
  `VALIDATION.md` (the test strategy), each plan's `PLAN.md` and `SUMMARY.md`, and
  `VERIFICATION.md`. Gaps: no summary for plans 06-02 and 07-01, and no verification for phase 7,
  which stopped at the release checkpoint.
- `config.json`: GSD's settings for this project.

`STATE.md` stops at the PyPI release checkpoint. The release did happen: v0.1.0 is on PyPI and
TestPyPI as `agent-cluster-factory`.
