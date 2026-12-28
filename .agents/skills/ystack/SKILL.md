---
name: ystack
description: Run the ystack wf CLI when the user asks to use a research, plan, build, review or write workflow, or asks for a weekly review of wf lessons.
---

Run from the target directory. Code agents inspect live changes under it.
Use `wf` if installed, or `python3 -m workflows` inside the ystack checkout.
From another project without an installed command, use
`uv run --project <ystack-checkout> wf` to keep the target working directory.

Pass the user's objective, constraints and relevant paths in the first task.
Each agent starts fresh. Use `--file` for an existing brief. Translate explicit
requirements into observable checks with repeated `--criterion` flags, e.g.
`--criterion "A retry cannot duplicate a charge"`. Keep preferences optional.
The run saves the workflow defaults and added conditions in `criteria.json`
before invoking any agent.

- `wf research "question"` investigates once without an approval verdict.
  Add `--check` or a criterion for a single accuracy and coverage review.
- `wf plan "task"` writes PLAN.md. Use `--multi-phase` for SPEC.md and PHASES.md.
- `wf build --file PLAN.md --verify-cmd '...'` edits the checkout. Use a trusted
  project check or omit the flag. If repeated, only the last command runs.
  Any blank value fails before setup.
  Checks run locally under either runner. Replace background launches with
  foreground commands or wait for every worker and propagate failures. Finish
  output, report write errors and leave capture files and flags alone.
  A completed nonzero check uses an attempt and skips review. Launch or
  capture failure, detected leftover workers or unresolved cleanup stop the
  run with exit 2. Inspect any `verify.log.partial` as incomplete evidence.
  Review includes new files and edits made by checks. Prefer `--worktree`
  on shared checkouts. The corresponding directory
  must exist without symlinks at HEAD. The detached checkout is retained.
- `wf review` examines staged and unstaged tracked changes separately.
  `--pr NUMBER` or a PR URL requires authenticated gh. To review only selected
  untracked files, even before a first commit, repeat `--untracked 'path'`.
  Inspect and quote each relative filename first. Never switch targets.
- `wf write "brief"` produces a draft.

Agents run locally by default even in Herdr, with parent progress signals.
Use `--runner herdr` for labeled terminals. Explicit `--runner auto` selects
Herdr only with `hc` on PATH and a nonempty `HC_TERMINAL_ID`. Agents must
finish their foreground work before returning.

Let wf manage its children. After Ctrl-C, wait for cleanup and inspect edits
and partial output before retrying. Only cancelled built-in local Codex jobs
get a short SIGINT grace period on POSIX. Process snapshots can miss workers,
especially if they detach or wf itself dies. Recheck PID ownership before
acting on unresolved local sessions. Relay blocked attach hints and needed
decisions to the user. Never relaunch a live workflow. If cleanup is unresolved,
report the exact identities from stderr or metadata. For Herdr, inspect with
`hc get` and confirm the attempt label before acting on a terminal.

Respect the working directory and exclusions in run metadata. Keep the launch
directory's `.runs/` and lesson file out of inspection and scope accounting.
Empty or unavailable code scope stops with exit 2. Live inspection gives no
exact replay, privacy, authorship or general no-op guarantee. Document review
uses only the supplied artifact, intent and criteria. Custom agents should write to
`WF_OUTPUT`. Only an absent file selects that invocation's stdout.

Read `run_meta.json`, the latest artifact or checkout and the last iteration's
`accepted.json`. Report changes, checks, outstanding issues and the output
path. Consult `refuter.json` for independent factual and materiality evidence,
matching candidates by both lens and ID. Report a grouped defect once and
check `confirmed_duplicates` in `accepted.json` for other affected inputs.
A demonstrated maintenance burden or unnecessary complexity can prevent
approval even with green tests.

PASS can include advice. Show up to five optional suggestions. Always report
material defects, unmet criteria and unresolved risks. REVISE on standalone
review means changes are required.
If verification skipped review, report any `awaiting_reassessment` findings
and unmet criteria as last seen in the linked review. Their current status
is unknown.
Do not treat an unchecked research result as approved. Exit 1 means revision
or escalation, 2 indicates an input or execution error and 130 an interruption.

On ESCALATE, lead your reply with a handoff as soon as the run returns. For a
dry run, say that the escalation is simulated and needs no action. Otherwise
use the saved result and evidence to give the user these three things.

- **What stopped the run** — Give the reason and the most important remaining
  finding, unmet criterion or failed verification. Link the saved artifact
  or edited checkout and the evidence.
- **What I need from you** — Ask the smallest specific question that would
  unblock the run. Request only evidence or decisions you cannot obtain
  yourself. If you can investigate or apply a clear fix, say what you can
  do when the user asks you to continue.
- **What happens next** — Describe the focused correction or check you can
  do with that answer. A stalled run needs a different approach. An exhausted
  budget with a known fix needs a focused correction.

Wait for the user's direction before starting another pass. Use their answer
with the original intent, saved draft or edited checkout, and outstanding
findings. Start a fresh run in the saved checkout for build, including a
retained worktree if one was used. A fresh worktree at HEAD would omit the
edits from the escalated run.

An existing destination keeps the whole
set in the iteration directory. After a publication failure or interruption,
compare the stderr inventory and destinations with that complete set. Install
only missing or deliberately reconciled versions. Never blindly roll back.

For weekly review, treat `.runs/lessons.md` (or `WF_LESSONS`) as unverified
observations. Check linked iterations, group recurring errors and propose
a small prompt, lens or test change for each. Leave policy changes and checkboxes
to the user unless asked to apply them. To measure review quality, use
independently human-labeled defects and compare them with `merged.json`
and `accepted.json` as described in the README. Never infer accuracy from the
number of surviving claims alone.
