# ystack

ystack runs engineering tasks through a small Python CLI called `wf`. Give it a
question, a plan, a change to review, or a writing brief. Each agent starts fresh.
You can inspect the evidence behind a decision and see what still needs your judgment.

```sh
wf plan --small "Make payment retries safe" \
  --criterion "Retrying the same request cannot create a second charge"
```

## How it works

**Markdown describes the work.** The [five workflow prompts](workflows/prompts)
define the task and its acceptance criteria. Each [lens](workflows/prompts/lenses)
gives an independent reviewer or refuter a specific question to answer. Agents
choose what to inspect, how to implement a change and how to test a claim.

**Python controls the loop.** The [engine](workflows/engine.py) freezes the
criteria before the first attempt, starts the jobs, runs trusted checks, validates
responses and saves the result. A producer cannot approve its own work.

```mermaid
flowchart TD
    P[Produce or revise] --> V{Verification}
    V -->|Passed or omitted| R[Two independent reviewers in parallel]
    V -->|Failed| B{Progress and attempts left?}
    R --> F[Factual and materiality checks in parallel]
    F --> D{Apply approval rules}
    D -->|Pass| A[Save approved result]
    D -->|Revise| B
    D -->|High-risk uncertainty| E[Escalate for judgment]
    B -->|Yes| P
    B -->|No| E
```

This is the loop for `plan`, `build` and `write`. Only `build` accepts a verification
command. Standalone `review` starts with the reviewers and stops after one verdict.
Plain `research` stops after producing its report. Add `--check` or a criterion
for one reviewed research attempt.

## Install and try it

Use Python 3.10 or newer. The CLI uses only the standard library at runtime.
Run these commands in the ystack checkout.

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -e .
wf --version
wf plan --small --dry-run "Make payment retries safe"
```

The dry run writes simulated attempts under `.runs/`. Two reviewers flag the
same problem, the refuters keep one copy and the next attempt clears it. Dry
runs skip agents, Git, verification, lessons and document publication. A dry
`review` returns `REVISE`. A dry `research --check` returns `ESCALATE` because
it has only one attempt. Both exit with code 1 by design.

To try the CLI without installing, use `python3 -m workflows` in place of `wf`
from this checkout.

For real runs, install and authenticate the [Codex CLI](https://learn.chatgpt.com/docs/non-interactive-mode)
and make sure `codex` is on PATH. The native command targets Codex 0.180.0.
Use Git for repository workflows and authenticate GitHub CLI (`gh`) for PRs.
For individual agent terminals, install Herdr (`hc`) with `/bin/bash` and
`tee` available. The examples assume a POSIX shell. Local process cleanup
also uses `ps` on POSIX.

### Ask Codex to run a workflow

The [ystack skill](.agents/skills/ystack/SKILL.md) explains how to choose a
command, pass a brief, interpret a verdict and inspect the run. Codex can find
it in this repository. To use it across projects, link it once from the ystack
checkout if you don't already have a skill named `ystack`.

```sh
mkdir -p "$HOME/.agents/skills"
ln -s "$PWD/.agents/skills/ystack" "$HOME/.agents/skills/"
```

Start Codex in the project you want to work on with `wf` on PATH. If the skill
doesn't appear, restart Codex. See [Codex skill discovery](https://learn.chatgpt.com/docs/build-skills)
for project and user locations. The Python wheel supplies the CLI. The skill
lives in the repository.

> $ystack Use the plan workflow to make payment retries safe. Require a test
> showing that a timeout after a successful charge cannot lead to a second charge.

## Run a task end to end

Run `wf` from the **target project**. Keep `.runs/` private and add it to that
project's Git ignore rules. The example assumes a Python service with a unittest
suite. Read each result before starting the next command.

```sh
wf research --check "Trace a payment from the first request through a retry"
wf plan --small --file RESEARCH.md "Make retries idempotent" \
  --criterion "A retry after a timeout cannot create another charge"
wf build --file PLAN.md --verify-cmd 'python3 -m unittest discover' \
  --criterion "A retry after a timeout cannot create another charge"
wf review
wf write --file RESEARCH.md "Explain the retry behavior to API clients"
```

A new command starts a new run. Use `--file` for the previous artifact and repeat
mandatory criteria you want enforced in the new run. You can also pipe a brief
to a producer with `-` as the task. If a destination already exists, use the
new file inside the printed attempt directory for the next step. The old file
stays put.

| Workflow | Output | Reviewers | Additional refuter lens |
| --- | --- | --- | --- |
| `research` | `RESEARCH.md` | Accuracy and coverage when checked | Evidence |
| `plan` | `PLAN.md` by default, or `SPEC.md` and `PHASES.md` with `--multi-phase` | Simplicity and edge cases | Feasibility |
| `build` | Checkout edits and a producer summary | Correctness and simplicity | Reproducibility |
| `review` | Markdown summary on stdout | Correctness and simplicity | Reproducibility |
| `write` | `DRAFT.md` | Voice and structure | Reader impact |

### Choose the scope

- `wf review` examines staged and unstaged **tracked** changes separately under
  the current directory. To examine only named untracked files, use
  `wf review --untracked 'src/new.py' --untracked 'tests/test_new.py'`.
  Inspect and quote each relative path. This works before a first commit.
- `wf review --pr 42` accepts a number or PR URL. Agents use `gh` to inspect the
  requested PR and its description. An unavailable PR stops the run.
- `wf build` edits in place. Its review includes new files and verification
  changes. `wf build --worktree --file PLAN.md` starts at committed `HEAD` in a
  retained detached checkout under the run directory. Uncommitted edits stay
  in the original tree. The corresponding directory must exist at `HEAD`
  without symlink traversal.

Code agents inspect the live workspace. They exclude the local run directory
and lesson log from inspection and scope accounting. Local exclusions never
filter remote PRs. Empty or inaccessible code scope stops with exit 2. Document
reviewers use only the supplied artifact, intent and criteria. Live inspection
cannot guarantee exact replay, isolation from concurrent edits or attribution
of changes. The CLI saves no source patch.

### Verify a build

Supply a trusted foreground shell command with `--verify-cmd` or `--verify`.
The last value wins and any blank value is rejected. Omit the flag to skip
verification. Under either runner the check runs locally in the build directory.
It must wait for all workers, finish writing, preserve output descriptor flags
and propagate failures. For example, run `make test` in the foreground.

A completed nonzero exit consumes an attempt and sends the output directly to
the producer. Review is skipped. A launch failure, incomplete capture, detected
live verifier worker or unresolved cleanup stops the run. Inspect
`verify.log.partial` if present. Only validated combined stdout and stderr
become `verify.log`. A regular file cannot reveal every detached writer or
a command that swallowed its own write error.

## How approval works

Reviewers explain the trigger, expected behavior, outcome, evidence and smallest
fix. Each refuter independently checks **every** candidate and every mandatory
criterion, even if the reviewers found nothing.

- [Factual validity](workflows/prompts/lenses/factual_validity.md) asks whether
  the claim holds. It can confirm, refute or leave the claim unresolved.
- [Materiality](workflows/prompts/lenses/materiality.md) asks what would break
  if the claim were true. It can confirm material impact, mark advice, identify
  a duplicate or leave impact unresolved. Only this role groups duplicates.

[Python applies the verdict](workflows/decisions.py) after checking the reports.
One demonstrated maintainability or simplicity defect can block approval with
green tests. Ten optional suggestions can still pass. For example, two paths
that apply different cancellation rules can lose the original failure, while a
preference for shorter variable names is usually optional.

| Outcome | Meaning | Exit |
| --- | --- | --- |
| `PASS` | All required criteria met, no confirmed material defect or high-risk uncertainty. Advice can remain. | 0 |
| Unchecked research | Report produced with no approval verdict. | 0 |
| `REVISE` | A check failed, a criterion was unmet or a material issue survived. Standalone review ends here. | 1 for standalone review |
| `ESCALATE` | A required decision remains uncertain, progress stalled or attempts ran out. Inspect the evidence before proceeding. | 1 |
| Execution error | Invalid input, unusable response, unavailable scope or execution failure. | 2 |
| Interrupted | Ctrl-C initiated cancellation. | 130 |

Plan, build and write default to three attempts. Set a positive `--max-iters N`
to change the cap. Two consecutive identical verification failures (status and
raw bytes) or unchanged confirmed findings and unmet checks trigger early
escalation. Rewording a finding can defeat this heuristic. The cap still applies.

A revision carries the original intent and the current artifact or checkout.
The producer receives unmet criteria, up to five confirmed findings and any
additional blockers. The reviewers start fresh. Refuters recheck outstanding
claims, including confirmed duplicates and findings beyond the feedback limit.

### When a workflow escalates

`ESCALATE` ends the run. The CLI shows why it stopped, the evidence and the
next step. In Codex, the ystack skill presents the handoff in chat, including the
specific evidence or decision it needs from you. If the fix is already clear,
you can tell Codex to continue with that fix. It uses the saved draft or edited
checkout and the remaining issues for a focused follow-up.

## Agents and execution

Each native job starts a fresh, ephemeral `codex exec` process with memory reads
and nested subagents disabled. Only the build producer gets workspace write
access. A malformed read-only response gets one format retry. A writable
producer is never repeated just to repair its output.

| Runner | Behavior |
| --- | --- |
| `local` (default) | Run foreground jobs locally, including inside Herdr. The parent still emits OSC 7501 progress in Herdr. |
| `herdr` | Start labeled child terminals. Follow the printed `hc attach` hint for blocked work. The parent stays blocked until all blocked children resume or finish. Use `--keep-children` for inspection. |
| `auto` | Select Herdr when `hc` is on PATH and `HC_TERMINAL_ID` is nonempty. Otherwise use local execution. |

Agent runtime is uncapped. Ctrl-C or a worker failure cancels siblings. The
first cause determines the exit status. On POSIX, cancelled local Codex jobs
get one SIGINT and up to 250 ms for shutdown. Custom agents and verifiers go
straight to forced cleanup. The two-second local cleanup budget includes that
grace period. The runner checks for surviving groups in its private session
and confirms ownership before signaling groups after the leader exits.
Explicitly ignoring SIGCHLD prevents reliable exit reporting and stops setup.
On other platforms local cleanup covers only the direct child.

After interruption, check edits and unresolved identities in stderr and
`run_meta.json`. Recheck PID ownership or the Herdr attempt label before acting.
Process snapshots can miss workers. Detached sessions and abrupt parent loss can
leave writes in progress. Confirm they have stopped before retrying.

### Customize the workflow

- Edit [prompts and lenses](workflows/prompts) for engineering guidance. Keep
  the level-two headings in [review.md](workflows/prompts/review.md) and put
  one mandatory condition per line under `## Acceptance criteria`.
- [configs.py](workflows/configs.py) assigns roles, lenses, outputs and budgets.
  Reviewer categories come from [reviewer.json](workflows/schemas/reviewer.json).
  Each refuter's permitted decisions drive its prompt, Python validation and
  the schema passed to Codex via [`--output-schema`](https://learn.chatgpt.com/docs/non-interactive-mode).
  [refuter.json](workflows/schemas/refuter.json) supplies the shared structure.
- For a trusted one-shot agent, set `--agent-cmd` or `WF_AGENT_CMD`. The job
  gets prompt text on stdin and `WF_ROLE`, `WF_PROMPT` and `WF_OUTPUT` in its
  environment. Write the response to `WF_OUTPUT`. Only an absent file selects
  stdout. Custom commands run with their own permissions. Use the JSON examples
  in the review prompt. Code inspections require an explicit scope.

## Inspect a run and learn from it

Look under `.runs/<workflow>-<UTC timestamp>/iter_<n>/`. Both the run and the
attempt have `run_meta.json`. The run's `criteria.json` freezes the checks.

| File in an attempt | What to look for |
| --- | --- |
| `prompts/`, `*.response`, `*.stdout`, `*.stderr.log` | Exact inputs, raw responses and diagnostics for each role and retry |
| `*.schema.json` | The role-specific output schema passed to each native Codex refuter |
| `comments_<lens>.json`, `merged.json` | New findings and prior claims brought back for checking |
| `refuter_<role>.json`, `refuter.json` | Independent judgments and the paired evidence for each decision |
| `accepted.json` | Verdict, reason, criteria and surviving findings. `confirmed_duplicates` retains grouped examples. `awaiting_reassessment` links earlier findings when verification skipped review. |
| `verify.log`, `producer.md` or named documents | Completed verification output, build summary or document artifacts when applicable |

A document stays in the attempt directory if any destination already exists.
After a partial publication, check stderr and `publication.json` when available.
Compare each destination against the complete saved set. There is no automatic
rollback. Build edits also remain in place after escalation.

Real runs append observations to **`.runs/lessons.md`** in the launch project,
including worktree builds. Producers can report a correction with a final
`WF-LESSON:` line. Reviewers and refuters use the `lesson` field. The CLI also
records malformed responses, failed checks and unresolved cleanup. Override
the path with `WF_LESSONS` using a regular, singly linked file outside Git
metadata.

Each week, follow the linked attempts, check the evidence, group recurring
mistakes and decide which prompt, lens or test to change. Tick off entries as
you review them. Lessons are unverified and never fed back automatically.

## Design references

[Cursor's pstack](https://github.com/cursor/plugins/blob/bcb1b6a7e2ff21ce0adcc5810bf5fbfb5879805a/pstack/skills/interrogate/SKILL.md)
inspired challenging findings and grouping repeated causes. [gstack](https://github.com/garrytan/gstack/blob/main/review/SKILL.md)
informed the practice of tracing affected callers and guards. [ContextCRBench](https://arxiv.org/abs/2511.07017)
motivates keeping task context with the change. [Kamoi et al.](https://arxiv.org/abs/2406.01297)
support reliable external feedback during correction, and [Cemri et al.](https://arxiv.org/abs/2503.13657)
document coordination and verification failures that motivate explicit handoffs.

Review accuracy on ystack is still unmeasured. To benchmark a lens, compare
its findings and the final survivors with independently labeled defects.
Track misses, unsupported survivors, duplicates and wrong verdicts separately.

## Development

Run `python3 -m unittest discover -v` from this checkout with Git available.
Tests use fixture agents and temporary projects. To change the version, edit
[`workflows.__version__`](workflows/__init__.py). Both `wf --version` and
the package metadata use that value.
