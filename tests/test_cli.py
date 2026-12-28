"""End-to-end checks with a fresh, local fixture process for each answer."""
import json
import os
import shlex
import signal
import subprocess
import sys
import time

from tests.support import ProjectTest
from workflows.configs import WORKFLOWS

AGENT = r'''
sys.stderr.buffer.write(b"diagnostic-" + role.encode() + b"!" * 1800 + b"\xff")
if role == "producer":
    Path("tracked").write_text("attempt " + step.name + "\n")
    print("Changed tracked\nWF-LESSON: agent-private-marker")
elif refuting:
    assert Path("generated").read_text().strip() == "generated-by-check"
    advice = os.environ["SCENARIO"] != "revise" and role == "materiality"
    print(json.dumps(answer(decision="ADVISORY" if advice else "CONFIRMED")))
else:
    print(json.dumps(answer([issue()])))
'''

VERIFY = '''
if [ "$SCENARIO" = failure ] ||
   { [ "$SCENARIO" = repair ] && grep -q iter_1 tracked; }; then
    echo failed-snapshot > tracked
    echo verifier-private-diagnostic >&2
    exit 4
fi
echo generated-by-check > generated
echo verified
'''


class CliTests(ProjectTest):
    def test_version_without_starting_a_run(self):
        from workflows import __version__

        result = self.command("--version")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), f"wf {__version__}")
        self.assertFalse((self.root / ".runs").exists())

    def test_invalid_command_precedes_worktree_setup(self):
        self.repository()
        for command in (" ", "'", "''"):
            result = self.command("build", "task", "--worktree", "--agent-cmd", command)
            self.assertEqual(result.returncode, 2)
            self.assertFalse((self.root / ".runs").exists())
        self.assertEqual(self.command("build", "--dry-run", "--agent-cmd", "'").returncode, 0)

    def test_dry_workflows(self):
        os.environ["WF_LESSONS"] = str(self.home / "missing/unused")
        for name in WORKFLOWS:
            result = self.command(name, "--dry-run")
            self.assertEqual(result.returncode, 1 if name == "review" else 0, result.stderr)
        first = self.latest("plan") / "iter_1"
        self.assertEqual(len(json.loads((first / "merged.json").read_text())), 2)
        self.assertEqual(len(json.loads((first / "accepted.json").read_text())["comments"]), 1)
        for name, verdict in (("plan", "PASS"), ("review", "REVISE"), ("research", None)):
            self.assertEqual(json.loads((self.latest(name) / "run_meta.json").read_text())["verdict"], verdict)
        checked = self.command("research", "--dry-run", "--check")
        self.assertEqual(checked.returncode, 1)
        self.assertIn("ESCALATE", checked.stdout)
        self.assertIn("This is a simulated escalation. No action is needed.", checked.stdout)
        self.assertFalse((self.home / "missing").exists())
        self.assertFalse((self.root / ".runs/lessons.md").exists())

    def test_research_escalation_hands_off_missing_evidence_and_draft(self):
        self.agent('''
if role == "producer":
    print("The repository defines defaults. The deployed value is unknown.")
elif refuting:
    data = answer()
    if role == "factual_validity":
        data["decisions"][0].update(decision="UNRESOLVED", reason="Deployed overrides are unavailable.",
                                    evidence="Provide the effective retry limit in production.")
        data["criteria"][-1].update(status="UNRESOLVED", evidence="Which deployment should the report cover?")
    print(json.dumps(data))
else:
    items = [issue(claim="The report cannot establish deployed behavior")] if role == "accuracy" else []
    print(json.dumps(answer(items)))
''')
        result = self.command("research", "--check", "Trace retries", "--criterion", "Identify deployed behavior")
        self.assertEqual(result.returncode, 1, result.stderr)
        run = self.latest("research")
        step = run / "iter_1"
        for message in ("High-risk finding", "Before another pass", "Provide the effective retry limit in production.",
                        "Which deployment should the report cover?", str(step / "RESEARCH.md")):
            self.assertIn(message, result.stdout)
        self.assertEqual(json.loads((step / "accepted.json").read_text())["stop_cause"], "unresolved")
        self.assertFalse((self.root / "RESEARCH.md").exists())
        self.assertFalse((run / "iter_2").exists())

    def start_writer_fixture(self):
        self.repository()
        (self.root / "tracked").write_text("change")
        self.program("reviewer", f"#!{sys.executable}\n" + """
import os, subprocess, sys, time
from pathlib import Path

mode = os.environ["WRITER_MODE"]
sibling = mode.startswith("sibling")
started = Path("started-" + mode)
if len(sys.argv) > 1:
    if mode == "sibling-group":
        os.setpgrp()
    started.touch()
    time.sleep(1)
    Path("late-write-" + mode).touch()
    sys.exit(0)
if os.environ["WF_ROLE"] in ("producer", "correctness"):
    child = subprocess.Popen([sys.executable, __file__, "child"],
                             stdout=None if mode == "inherit" else subprocess.DEVNULL)
    if sibling:
        sys.exit(child.wait())
elif not sibling:
    time.sleep(5)
for _ in range(500):
    if started.exists():
        if sibling:
            sys.exit("sibling failed")
        sys.exit(0 if mode == "invalid" else 3)
    time.sleep(.01)
sys.exit("child failed to start")
""")

    def test_failing_reviewer_cancels_sibling_process_group(self):
        self.start_writer_fixture()
        for mode in ("sibling", "sibling-group"):
            os.environ["WRITER_MODE"] = mode
            result = self.command("review", "--runner", "local", "--agent-cmd", "reviewer")
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertIn("simplicity exited with 1", result.stderr)
            self.assertIn("sibling failed", result.stderr)
            self.assertTrue((self.root / f"started-{mode}").exists())
            self.assertFalse((self.latest("review") / "iter_1/merged.json").exists())
        time.sleep(1.1)
        self.assertEqual(list(self.root.glob("late-write-*")), [])

    def test_nonzero_reviewer_stops_own_descendants_with_or_without_stdout(self):
        self.start_writer_fixture()
        for mode in ("inherit", "redirect"):
            os.environ["WRITER_MODE"] = mode
            result = self.command("review", "--runner", "local", "--agent-cmd", "reviewer")
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertIn("exited with 3", result.stderr)
            self.assertTrue((self.root / f"started-{mode}").exists())
        time.sleep(1.1)
        self.assertEqual(list(self.root.glob("late-write-*")), [])

    def test_invalid_successful_agent_cannot_keep_writing(self):
        self.start_writer_fixture()
        os.environ["WRITER_MODE"] = "invalid"
        result = self.command("build", "task", "--runner", "local", "--agent-cmd", "reviewer")
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("empty producer response", result.stderr)
        self.assertTrue((self.root / "started-invalid").exists())
        time.sleep(1.1)
        self.assertFalse((self.root / "late-write-invalid").exists())

    def test_interrupting_cli_stops_nested_verification(self):
        self.check_interruption("sh -c 'touch started; sleep 1; touch late-write' & wait")

    def test_interrupting_cli_stops_verifier_in_another_process_group(self):
        worker = """
import os, time
from pathlib import Path
os.setpgrp()
Path("started").touch()
time.sleep(1)
Path("late-write").touch()
"""
        self.check_interruption(shlex.join([sys.executable, "-B", "-c", worker]) + " & wait")

    def check_interruption(self, check):
        self.agent('print("edited")')
        self.interrupt("build", "edit", "--verify", check)
        step = self.latest("build") / "iter_1"
        self.assertTrue((step / "verify.log.partial").exists())
        self.assertFalse((step / "verify.log").exists())
        time.sleep(1.1)
        self.assertFalse((self.root / "late-write").exists())

    def interrupt(self, *args):
        main = """
import signal, sys
from workflows import cli
signal.signal(signal.SIGINT, signal.default_int_handler)
sys.exit(cli.main())
"""
        with subprocess.Popen([sys.executable, "-B", "-c", main, *args],
                              cwd=self.root, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
            try:
                for _ in range(500):
                    if (self.root / "started").exists():
                        break
                    if proc.poll() is not None:
                        self.fail(proc.communicate())
                    time.sleep(.01)
                else:
                    self.fail("fixture did not start")
                proc.send_signal(signal.SIGINT)
                _, err = proc.communicate(timeout=5)
            finally:
                if proc.poll() is None:
                    proc.kill()
        self.assertEqual(proc.returncode, 130, err)

    def test_only_cancelled_native_agent_gets_one_grace_period(self):
        self.program("codex", f"#!{sys.executable}\n" + """
import os, signal, sys, time
from pathlib import Path
mode = os.environ["MODE"]
def interrupt(*_):
    with Path("signals").open("a") as log:
        print("INT", file=log)
    if mode == "cooperate":
        time.sleep(.06)
        Path("finished").touch()
        sys.exit(0)
signal.signal(signal.SIGINT, interrupt)
Path(os.environ["WF_OUTPUT"]).write_text("document")
Path("started").touch()
if mode != "normal":
    time.sleep(1)
    Path("late-write").touch()
""")
        signals = self.root / "signals"
        for mode in ("cooperate", "ignore", "custom", "normal"):
            with self.subTest(mode=mode):
                os.environ["MODE"] = mode
                for name in ("signals", "started", "finished"):
                    (self.root / name).unlink(missing_ok=True)
                if mode == "normal":
                    result = self.command("research", "task")
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual((self.root / "RESEARCH.md").read_text(), "document")
                else:
                    args = ("--agent-cmd", "codex") if mode == "custom" else ()
                    self.interrupt("research", "task", *args)
                    self.assertFalse((self.root / "RESEARCH.md").exists())
                    step = self.latest("research") / "iter_1"
                    self.assertFalse((step / "RESEARCH.md").exists())
                    self.assertFalse((step / "accepted.json").exists())
                self.assertEqual((self.root / "finished").exists(), mode == "cooperate")
                if mode in ("cooperate", "ignore"):
                    self.assertEqual(signals.read_text(), "INT\n")
                else:
                    self.assertFalse(signals.exists())
        time.sleep(1.1)
        self.assertFalse((self.root / "late-write").exists())

    def test_live_verifier_invalidates_both_shell_outcomes(self):
        self.agent('assert role == "producer"\nprint("edited")')
        self.program("writer", f"#!{sys.executable}\n" + """
import os, time
from pathlib import Path
if os.environ["GROUP"] == "separate":
    os.setpgrp()
print("started", flush=True)
Path("ready").touch()
time.sleep(1)
Path("late-write").touch()
""")
        for group in ("original", "separate"):
            for code in (0, 7):
                with self.subTest(group=group, code=code):
                    os.environ["GROUP"] = group
                    (self.root / "ready").unlink(missing_ok=True)
                    check = f"""
writer &
i=0
while [ ! -f ready ] && [ "$i" -lt 200 ]; do sleep .01; i=$((i+1)); done
exit {code}
"""
                    result = self.command("build", "edit", "--verify", check)
                    self.assertEqual(result.returncode, 2, result.stderr)
                    self.assertIn("incomplete", result.stderr)
                    step = self.latest("build") / "iter_1"
                    meta = json.loads((step / "run_meta.json").read_text())
                    self.assertEqual(meta["verify_exit"], code)
                    self.assertEqual((step / "verify.log.partial").read_bytes(), b"started\n")
                    self.assertFalse((step / "verify.log").exists())
                    self.assertFalse((step / "accepted.json").exists())
        self.assertEqual(len((self.home / "invocations").read_text().splitlines()), 4)
        time.sleep(1.1)
        self.assertFalse((self.root / "late-write").exists())

    def test_verification_stalls_only_on_matching_bytes_and_exit_code(self):
        self.agent('''
assert role == "producer"
Path("attempt").write_text(step.name)
print("edited")
''')
        check = r"""
case $(cat attempt) in
    iter_1) printf '\376'; exit 4 ;;
    iter_2) printf '\377'; exit 4 ;;
    *)      printf '\377'; exit 5 ;;
esac
"""
        result = self.command("build", "edit", "--verify", check, "--max-iters", "5")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("No progress", result.stdout)
        self.assertIn("choose a different approach", result.stdout)
        run = self.latest("build")
        self.assertIn(str(run / "iter_4/verify.log"), result.stdout)
        self.assertIn(f"Continue in the edited checkout at `{self.root}`.", result.stdout)
        self.assertEqual(json.loads((run / "iter_4/accepted.json").read_text())["stop_cause"], "stalled")
        self.assertEqual((run / "iter_1/verify.log").read_bytes(), b"\xfe")
        self.assertEqual((run / "iter_2/verify.log").read_bytes(), b"\xff")
        self.assertIn("\ufffd", (run / "iter_3/prompts/producer.md").read_text())
        self.assertEqual((self.root / "attempt").read_text(), "iter_4")

    def test_final_verification_failure_reports_pending_review_separately(self):
        self.agent('''
if role == "producer":
    Path("attempt").write_text(step.name)
    print("edited")
elif refuting:
    data = answer()
    if role == "materiality":
        data["decisions"][1]["decision"] = "UNRESOLVED"
        data["decisions"][2]["decision"] = "ADVISORY"
        data["criteria"][0].update(status="UNMET", evidence="missing test")
    print(json.dumps(data))
else:
    items = [issue("1", "loses data", "blocker"), issue("2", "uncertain risk", "minor"),
             issue("3", "optional polish", "minor")]
    print(json.dumps(answer(items if role == "correctness" else [])))
''')
        check = 'grep -q iter_1 attempt || { cat attempt; exit 4; }'
        result = self.command("build", "edit", "--verify", check, "--max-iters", "3")
        self.assertEqual(result.returncode, 1, result.stderr)
        for text in ("ESCALATE", "Iteration limit", "Verification failed", "Awaiting reassessment",
                     "iter_1/accepted.json", "loses data", "uncertain risk", "missing test",
                     "focused follow-up", "Verification exited with code 4", "iter_3/verify.log"):
            self.assertIn(text, result.stdout)
        self.assertNotIn("optional polish", result.stdout)
        run = self.latest("build")
        report = json.loads((run / "iter_3/accepted.json").read_text())
        self.assertEqual(report["stop_cause"], "iteration_limit")
        self.assertEqual((report["comments"], report["criteria"]), ([], []))
        pending = report["awaiting_reassessment"]
        self.assertEqual(pending["source"], str(run / "iter_1/accepted.json"))
        self.assertEqual([c["decision"] for c in pending["comments"]], ["CONFIRMED", "UNRESOLVED"])
        self.assertEqual([c["status"] for c in pending["criteria"]], ["UNMET"])

    def test_release_build_and_caps(self):
        self.repository()
        self.agent(AGENT)
        log = self.root / "notes[1]"
        log.write_text("- [x] older-private-marker\n")
        (self.root / "other").write_text("staged edit\n")
        self.git("add", ".")
        (self.root / "ignored-by-build").write_text("unrelated-private-marker")
        index = self.root / ".git/index"
        before = index.read_bytes()
        os.environ.update(WF_LESSONS=log.name, WF_AGENT_CMD="answer")
        for mode, status in (("repair", "passed"), ("failure", "escalated"), ("revise", "escalated")):
            os.environ["SCENARIO"] = mode
            (self.root / "tracked").write_text("base\n")
            (self.root / "generated").unlink(missing_ok=True)
            result = self.command("build", "--runner", "local", "--verify", VERIFY, "edit source")
            self.assertEqual(result.returncode, 0 if mode == "repair" else 1, result.stderr)
            directory = max((self.root / ".runs").glob("build-*"))
            meta = json.loads((directory / "run_meta.json").read_text())
            self.assertEqual(meta["status"], status)
            self.assertEqual(meta["iteration"], 2)
            self.assertEqual(meta["verdict"], "PASS" if mode == "repair" else "ESCALATE")
            self.assertEqual(index.read_bytes(), before)
            first = directory / "iter_1"
            if mode == "repair":
                self.assertFalse((first / "merged.json").exists())
                revision = (directory / "iter_2/prompts/producer.md").read_text()
                self.assertIn("edit source", revision)
                self.assertIn("verifier-private-diagnostic", revision)
                self.assertNotIn("+attempt iter_1", revision)
                last = directory / "iter_2"
                for role in ("correctness", "simplicity", "factual_validity", "materiality"):
                    body = (last / f"prompts/{role}.md").read_text()
                    self.assertIn("verification-generated edits", body)
                    self.assertIn("edit source", body)
                    self.assertIn("notes[1]", body)
                self.assertFalse((last / "diff.patch").exists())
            if mode == "failure":
                self.assertFalse(list(directory.glob("iter_*/merged.json")))
            for prompt in directory.glob("iter_*/prompts/*"):
                step = prompt.parent.parent
                self.assertNotIn("-private-marker", prompt.read_text())
                self.assertEqual((step / f"{prompt.stem}.stderr.log").read_bytes(),
                                 b"diagnostic-" + prompt.stem.encode() + b"!" * 1800 + b"\xff")
            self.assertIn("agent-private-marker", log.read_text())
            self.assertNotIn("verifier-private-diagnostic", log.read_text())
            self.assertTrue(log.read_text().startswith("- [x] older-private-marker"))

    def test_usage_and_dry_isolation(self):
        for args in (("build",), ("plan", "x", "--max-iters", "0"), ("review", "--criterion", " "),
                     ("write", "x", "--max-iters", "-2"), ("plan", "--multi-phase", "--small"),
                     ("review", "--pr", "1", "--untracked", "a"), ("review", "--pr", "oops"),
                     ("review", "--pr", "-1"), ("review", "--untracked", "../x")):
            self.assertEqual(self.command(*args).returncode, 2, args)
        for name in ("git", "hc", "codex", "gh"):
            self.program(name, "#!/bin/sh\ntouch unexpected\nexit 1\n")
        result = self.command("build", "--worktree", "--verify", "touch unexpected",
                              "--runner", "herdr", "--dry-run")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.root / "unexpected").exists())
        self.assertFalse((self.root / ".runs/lessons.md").exists())

    def test_stdin_brief_and_optional_accuracy(self):
        (self.root / "brief").write_text("original evidence")
        self.agent("""
assert 'question' in body and 'original evidence' in body
if role == 'producer':
    print('result')
else:
    print(json.dumps(answer()))
""")
        for args in ((), ("--check",)):
            result = self.command("research", "-", "--file", "brief", *args, stdin="question")
            self.assertEqual(result.returncode, 0, result.stderr)
            step = self.latest("research") / "iter_1"
            self.assertEqual((step / "comments_accuracy.json").exists(), bool(args))
            self.assertEqual((self.root / "RESEARCH.md").read_text(), "result\n")
