"""Command-line entry point for wf."""

import argparse
import json
import os
import re
import shlex
import shutil
import sys
from dataclasses import replace
from pathlib import Path

from . import __version__
from .configs import MULTIPHASE, REFUTERS, WORKFLOWS
from .decisions import LIMIT, key
from .engine import Run


def parser():
    cli = argparse.ArgumentParser(prog="wf", description="Run an engineering workflow.")
    cli.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    cli.set_defaults(task="", file=None, check=False, multi_phase=False, worktree=False,
                     verify_cmd=None, pr=None, untracked=None, max_iters=1)
    commands = cli.add_subparsers(dest="workflow", required=True)
    for name, wf in WORKFLOWS.items():
        cmd = commands.add_parser(name)
        cmd.add_argument("--runner", choices=("auto", "herdr", "local"), default="local",
                         help="agent runner (default: local, even inside Herdr)")
        cmd.add_argument("--agent-cmd", default=os.getenv("WF_AGENT_CMD"), help="one-shot stdin command")
        cmd.add_argument("--criterion", action="append", default=[], help="mandatory acceptance condition (repeatable)")
        cmd.add_argument("--keep-children", action="store_true")
        cmd.add_argument("--dry-run", action="store_true", help="use synthetic artifacts and agents")
        if not wf.producer:
            target = cmd.add_mutually_exclusive_group()
            target.add_argument("--pr", help="PR number or URL instead of local changes")
            target.add_argument("--untracked", action="append", metavar="FILE",
                                help="inspect only this untracked file (repeatable)")
            continue
        cmd.add_argument("task", nargs="?", default="", help="task or - for stdin")
        cmd.add_argument("--file", type=Path, help="include a plan or brief")
        if wf.max_iters > 1:
            cmd.add_argument("--max-iters", type=int, default=wf.max_iters)
        if name == "research":
            cmd.add_argument("--check", action="store_true", help="review the evidence once")
        elif name == "plan":
            size = cmd.add_mutually_exclusive_group()
            size.add_argument("--small", action="store_true", help="PLAN.md (default)")
            size.add_argument("--multi-phase", action="store_true", help="SPEC.md and PHASES.md")
        elif name == "build":
            cmd.add_argument("--worktree", action="store_true", help="fresh detached checkout of HEAD")
            cmd.add_argument("--verify-cmd", "--verify", action="append", help="trusted shell command before review")
    return cli


def _handoff(run, report, path):
    print("### Before another pass\n")
    if run.args.dry_run:
        print("This is a simulated escalation. No action is needed.\n")
        return

    guidance = {
        "unresolved": "Resolve the missing evidence or decision described below.",
        "stalled": "Diagnose the repeated problem below and choose a different approach.",
        "iteration_limit": "Carry the remaining fixes below into a focused follow-up.",
    }
    print(guidance[report["stop_cause"]])
    if code := run.meta.get("verify_exit"):
        print(f"Verification exited with code {code}. See `{run.step / 'verify.log'}`.")
    if run.wf.outputs:
        drafts = ", ".join(f"`{run.step / name}`" for name in run.wf.outputs)
        print(f"Continue from {drafts}.")
    elif run.wf.producer:
        print(f"Continue in the edited checkout at `{run.cwd}`.")
    print(f"Decision details in `{path}`.\n")


def _summary(run):
    path = run.step / "accepted.json"
    report = json.loads(path.read_text(encoding="utf-8"))
    print(f"\n## {run.wf.name.title()} — {report['verdict']}\n")
    if report.get("reason"):
        print(report["reason"], "\n")
    if report["verdict"] == "ESCALATE":
        _handoff(run, report, path)
    judgments = {}
    if report.get("stop_cause") == "unresolved":
        audit = json.loads((run.step / "refuter.json").read_text(encoding="utf-8"))
        judgments = {key(row): row for row in audit["decisions"] if row["decision"] == "UNRESOLVED"}
    if pending := report.get("awaiting_reassessment"):
        print(f"Awaiting reassessment from {pending['source']} (review skipped)\n")
    details = pending or report
    for check in details["criteria"]:
        if check["status"] != "MET":
            criterion = run.criteria[check["id"]]
            print(f"- **{check['status']}** {check['id']} ({check['lens']}) — {criterion}")
            print(f"  - {check['evidence']}")
    findings = [c for c in details["comments"] if c["decision"] in ("CONFIRMED", "UNRESOLVED")]
    advice = [c for c in details["comments"] if c["decision"] == "ADVISORY"]
    for c in findings + advice[:LIMIT]:
        lens = c.get("origin", c)["lens"]
        print(f"- **{c['decision']} · {c['severity']}** `{c['location']}` ({lens}) — {c['claim']}")
        proof = c["evidence"]
        print(f"  - {proof['type']} — {proof['observed']}")
        if proof["reproduction"]:
            print(f"  - Reproduction — `{proof['reproduction']}`")
        print(f"  - Suggested fix — {c['suggested_fix']}")
        if judgment := judgments.get(key(c)):
            for role in REFUTERS:
                row = judgment[role]
                label = role.replace("_", " ").capitalize()
                print(f"  - {label} ({row['decision']}) — {row['reason']}")
                print(f"    - {row['evidence']}")
    if len(advice) > LIMIT:
        print(f"Further advisory findings in {path} ({len(advice) - LIMIT} more).")
    if not report["comments"] and report["verdict"] == "PASS":
        print("No surviving findings.")


def main(argv=None):
    args = parser().parse_args(argv)
    wf = MULTIPHASE if args.multi_phase else WORKFLOWS[args.workflow]
    unchecked = wf.name == "research" and not (args.check or args.criterion)
    commands = args.verify_cmd or [wf.verify_cmd]
    try:
        if not unchecked and not wf.reviewers:
            raise ValueError(f"{wf.name} requires at least one configured reviewer")
        if any(command is not None and not command.strip() for command in commands):
            raise ValueError("empty verification command")
        wf = replace(wf, max_iters=args.max_iters, reviewers=() if unchecked else wf.reviewers,
                     verify_cmd=commands[-1])
        if any(not item.strip() for item in args.criterion):
            raise ValueError("empty acceptance criterion")
        if args.max_iters < 1:
            raise ValueError("max_iters must be positive")
        if not args.dry_run and args.agent_cmd is not None:
            args.agent_cmd = shlex.split(args.agent_cmd)
            if not args.agent_cmd or not args.agent_cmd[0]:
                raise ValueError("empty agent command")
        if args.pr is not None:
            args.pr = args.pr.strip() if args.pr else ""
            if not re.fullmatch(r"[1-9][0-9]*|https?://[^/\s]+/[^\s]+/pull/[1-9][0-9]*(?:[/?#]\S*)?", args.pr):
                raise ValueError("provide a PR number or URL")
        if args.runner == "auto":
            args.runner = "herdr" if os.getenv("HC_TERMINAL_ID") and shutil.which("hc") else "local"
        if args.untracked:
            # Python 3.10 argparse turns the literal value in --untracked=-- into [].
            args.untracked = ["--" if name == [] else name for name in args.untracked]
        task = sys.stdin.read() if args.task == "-" else args.task
        if args.file:
            task += "\n" + args.file.read_text(encoding="utf-8")
        if wf.producer and not task.strip() and not args.dry_run:
            raise ValueError("provide a task or --file")
        run = Run(wf, args)
        meta = run.execute(task)
        if not wf.producer or meta["status"] == "escalated" or meta["finding_count"]:
            _summary(run)
        return 0 if meta["status"] in ("passed", "completed") else 1
    except (ValueError, OSError, RuntimeError) as error:
        print(f"wf: {error}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130
