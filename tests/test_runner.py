import json
import os
import signal
import subprocess
import sys
from unittest.mock import Mock, call, patch

from tests.support import HEADER, ProjectTest
from workflows import cli, engine, herdr, runner
from workflows.runner import report

# Run the supplied argv synchronously and return a labeled receipt on get.
HC = '''
import subprocess, json, sys, os
from pathlib import Path
cmd, *args = sys.argv[1:]
if cmd == "run":
    name = args[args.index("--name")+1]
    labels = [args[i+1] for i, a in enumerate(args) if a=="--label"]
    result = subprocess.run(args[args.index("--")+1:], cwd=args[args.index("--cwd")+1], stderr=subprocess.PIPE)
    if os.getenv("MIRROR"):
        assert b"diagnostic" in result.stderr, "Herdr must see child stderr to observe blocked signals"
    receipt = dict(address=name, name=name, state="finished", exit_code=result.returncode, labels=labels)
    (Path.home() / name).write_text(json.dumps(receipt))
    print(json.dumps(dict(address=name)))
elif cmd == "get":
    receipt = json.loads((Path.home() / args[0]).read_text())
    if os.getenv("STRANGER"):
        receipt["labels"] = ["attempt=other"]
    print(json.dumps(receipt))
elif cmd in ("kill","rm"):
    (Path.home() / "cleanup").touch()
    print("{}")
else:
    assert cmd == "wait"
    print("{}")
'''

RETRY = '''
print("diagnostic", file=sys.stderr)
if role == "producer":
    output.write_text("valid document")
    print("wrong document")
elif refuting or role == "coverage":
    print(json.dumps(answer()))
elif "_retry" not in output.name:
    output.write_text("{bad")
    print(json.dumps(dict(lens=role, comments=[])))
elif not os.getenv("SILENT"):
    print(json.dumps(dict(lens=role, comments=[])))
'''


class RunnerTests(ProjectTest):
    def test_codex_stdout_never_publishes_a_document(self):
        self.program("codex", "#!/bin/sh\necho diagnostic\n")
        result = self.command("research", "task")
        self.assertEqual(result.returncode, 2)
        self.assertFalse((self.root / "RESEARCH.md").exists())
        self.assertTrue((self.latest("research") / "iter_1/producer_retry.stdout").exists())

    def test_dangling_output_never_selects_stdout(self):
        self.agent('output.symlink_to("missing")\nprint("valid document")')
        result = self.command("research", "task")
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("regular response file", result.stderr)
        self.assertFalse((self.root / "RESEARCH.md").exists())

    def test_duplicate_scope_and_nested_keys(self):
        self.agent('''
if refuting:
    print('{"verdict":"PASS","scope":"inspected","comments":[]}')
else:
    print('{"scope":"unavailable","scope":"inspected","lens":"' + role + '","comments":[]}')
''')
        result = self.command("review")
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("duplicate JSON key", result.stderr)
        self.assertFalse((self.latest("review") / "iter_1/merged.json").exists())
        with self.assertRaisesRegex(ValueError, "duplicate JSON key"):
            report('{"verdict":"PASS","comments":[{"lens":"a","id":"1","id":"2"}]}',
                   "refuter", [], False)

    def test_terminal_scope_precedes_format_retry(self):
        self.agent('''
if role != "factual_validity" or "_retry" in output.name:
    print(json.dumps(answer()))
else:
    print(os.environ["RESPONSE"])
''')
        for response in ({'scope': "unavailable"}, {'scope': "empty", 'comments': [], 'lesson': 1}):
            os.environ["RESPONSE"] = json.dumps(response)
            result = self.command("review")
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertIn(response["scope"] + " scope", result.stderr)
            self.assertFalse(list(self.latest("review").glob("iter_1/prompts/*retry*")))

    def test_separate_attempts_and_stdout_fallback(self):
        self.program("hc", f"#!{sys.executable}\n" + HC)
        self.agent(RETRY)
        os.environ["MIRROR"] = "1"
        for backend in ("local", "herdr"):
            for silent in ("", "yes"):
                with self.subTest(runner=backend, silent=silent):
                    os.environ["SILENT"] = silent
                    result = self.command("research", "--runner", backend, "--check", "task")
                    self.assertEqual(result.returncode, 2 if silent else 0, result.stderr)
                    step = self.latest("research") / "iter_1"
                    self.assertEqual((step / "RESEARCH.md").read_text(), "valid document")
                    self.assertEqual((step / "accuracy.response").read_text(), "{bad")
                    self.assertIn("diagnostic", (step / "accuracy_retry.stderr.log").read_text())
                    calls = (self.home / "invocations").read_text().splitlines()
                    self.assertEqual(sum(c.startswith("accuracy ") for c in calls), 2)
                    (self.home / "invocations").unlink()
                    canonical = step / "comments_accuracy.json"
                    self.assertEqual(canonical.exists(), not silent)
                    if not silent:
                        self.assertEqual(json.loads(canonical.read_text()), {'lens': "accuracy", 'comments': []})

    def test_runner_selection_and_parent_progress(self):
        hc = self.program("hc", f"#!{sys.executable}\n" + HC)
        self.agent(RETRY)
        cleanup = self.home / "cleanup"
        for flags, terminal, installed, expected in (
            ((), "parent", True, "local"),
            (("--runner", "herdr"), "", True, "herdr"),
            (("--runner", "auto"), "parent", True, "herdr"),
            (("--runner", "auto"), "", True, "local"),
            (("--runner", "auto"), "parent", False, "local"),
        ):
            with self.subTest(flags=flags, terminal=terminal, installed=installed):
                cleanup.unlink(missing_ok=True)
                os.environ["HC_TERMINAL_ID"] = terminal
                if not installed:
                    hc.unlink()
                    os.environ["PATH"] = str(self.bin)
                result = self.command("research", "task", *flags)
                self.assertEqual(result.returncode, 0, result.stderr)
                meta = json.loads((self.latest("research") / "run_meta.json").read_text())
                self.assertEqual(meta["runner"], expected)
                self.assertEqual(cleanup.exists(), expected == "herdr")
                for state in ("working", "done"):
                    osc = f"\x1b]7501;state={state}:app=research\x1b\\"
                    self.assertEqual(osc in result.stdout, bool(terminal) or expected == "herdr")

    def test_auto_runner_wont_remove_foreign_receipt(self):
        self.program("hc", f"#!{sys.executable}\n" + HC)
        self.agent(RETRY)
        os.environ.update(HC_TERMINAL_ID="parent", STRANGER="1")
        result = self.command("research", "task", "--runner", "auto")
        self.assertEqual(result.returncode, 2)
        self.assertIn("cannot confirm ownership", result.stderr)
        self.assertFalse((self.home / "cleanup").exists())

    def test_herdr_verification_runs_in_local_shell(self):
        self.program("hc", f"#!{sys.executable}\n" + HC)
        self.agent(RETRY)
        result = self.command("build", "task", "--runner", "herdr", "--max-iters", "1",
                              "--verify", "printf local; exit 5")
        self.assertEqual(result.returncode, 1, result.stderr)
        step = self.latest("build") / "iter_1"
        self.assertEqual((step / "verify.log").read_bytes(), b"local")
        self.assertEqual(json.loads((step / "run_meta.json").read_text())["verify_exit"], 5)

    def test_cleanup_rechecks_an_empty_scan_and_confirms_group_ownership(self):
        proc = Mock(pid=40)
        proc.poll.return_value = 0
        # PID 41 disappears during the first enumeration, leaving 42 in
        # a new group. 43 is a zombie and 44 changes identity before signal.
        snapshots = [b"41 S\n", b"42 S\n43 Z+\n44 R\n", b"42 Z\n", b"42 Z\n"]
        with (
            patch.object(runner, "snapshot", side_effect=snapshots) as ps,
            patch("os.getsid", side_effect=[ProcessLookupError(), 40, 40, 40, 99]),
            patch("os.getpgid", side_effect=[42, 44]),
            patch("os.killpg") as kill,
        ):
            workers = runner.stop_local(proc, native=False)
        self.assertEqual(workers, {42, 44})
        self.assertEqual(ps.call_count, 4)
        kill.assert_called_once_with(42, signal.SIGKILL)
        self.assertLessEqual(proc.wait.call_args.kwargs["timeout"], 2)

    def test_reaped_leader_group_requires_a_surviving_session_member(self):
        proc = Mock(pid=40, returncode=0)
        proc.poll.return_value = 0
        for rows, session, owned in (
            (b"41 S\n", 99, False),
            (b"40 S\n41 S\n", 40, False),
            (b"41 S\n", 40, True),
        ):
            with (
                self.subTest(rows=rows, session=session),
                patch.object(runner, "snapshot", side_effect=[rows, b"", b""]),
                patch("os.getsid", return_value=session),
                patch("os.getpgid", return_value=40),
                patch("os.killpg") as kill,
            ):
                runner.stop_local(proc, native=False)
                self.assertEqual(kill.call_args_list, [call(40, signal.SIGKILL)] if owned else [])

    def test_group_signal_error_still_sweeps_and_reaps(self):
        proc = Mock(pid=40)
        proc.poll.return_value = None
        with (
            patch.object(runner, "snapshot", side_effect=[b"41 S\n", b"", b""]),
            patch("os.getsid", return_value=40),
            patch("os.getpgid", return_value=41),
            patch("os.killpg", side_effect=[PermissionError("denied"), None]) as kill,
            self.assertRaisesRegex(RuntimeError, "40.*denied"),
        ):
            runner.stop_local(proc, native=False)
        self.assertEqual(kill.call_args_list, [call(40, signal.SIGKILL), call(41, signal.SIGKILL)])
        proc.kill.assert_called_once()
        self.assertLessEqual(proc.wait.call_args.kwargs["timeout"], 2)

    def test_snapshot_timeout_never_waits_past_cleanup_deadline(self):
        proc = Mock(pid=40)
        proc.poll.return_value = 0
        ps = Mock(pid=42)
        ps.communicate.side_effect = ps.wait.side_effect = subprocess.TimeoutExpired("ps", 2)
        with (
            patch("subprocess.Popen", return_value=ps) as launch,
            patch("time.monotonic", side_effect=[0, 0, .5, 2, 2]),
            self.assertRaisesRegex(RuntimeError, "ps PID 42"),
        ):
            runner.stop_local(proc, native=False)
        self.assertIn("-A", launch.call_args.args[0])  # session members can change UID
        ps.communicate.assert_called_once_with(timeout=1.5)
        ps.kill.assert_called_once()
        ps.stdout.close.assert_called_once()
        ps.wait.assert_called_once_with(timeout=0)
        proc.wait.assert_called_once_with(timeout=0)

    def test_cleanup_deadline_includes_processing_the_last_scan(self):
        proc = Mock(pid=40, returncode=0)
        proc.poll.return_value = 0
        now = [0]

        def slow_lookup(pid):
            now[0] = 3
            return 99

        with (
            patch.object(runner, "snapshot", side_effect=[b"", b"41 S\n"]),
            patch("time.monotonic", side_effect=lambda: now[0]),
            patch("os.getsid", side_effect=slow_lookup),
            self.assertRaisesRegex(RuntimeError, "cleanup timed out"),
        ):
            runner.stop_local(proc, native=False)
        proc.wait.assert_called_once_with(timeout=0)

    def test_native_schema_argv_and_sandbox(self):
        self.repository()
        self.program("codex", f"#!{sys.executable}\n" + HEADER + '''
assert "exec" in sys.argv and "review" not in sys.argv
assert sys.argv[sys.argv.index("-o")+1] == str(output)
code = "Working directory:" in body
assert sys.argv[sys.argv.index("--sandbox")+1] == ("workspace-write" if code and role=="producer" else "read-only")
if role == "producer":
    assert "--output-schema" not in sys.argv
    output.write_text("document")
else:
    schema = json.loads(Path(sys.argv[sys.argv.index("--output-schema")+1]).read_text())
    data = answer()
    if refuting:
        keys = {"lens","id","reason","evidence","decision","duplicate_of"}
        item = schema["properties"]["decisions"]["items"]
        assert schema["properties"]["lens"]["enum"] == [role]
        choices = item["properties"]["decision"]["enum"]
        assert json.dumps(choices) in body and "$decisions" not in body
        if role == "factual_validity":
            assert set(choices) == {"CONFIRMED", "REFUTED", "UNRESOLVED"}
            assert item["properties"]["duplicate_of"] == {"type": "null"}
            if "_retry" not in output.name:
                output.write_text("malformed")
                sys.exit(0)
        else:
            assert set(choices) == {"CONFIRMED", "ADVISORY", "UNRESOLVED", "DUPLICATE"}
            assert "anyOf" in item["properties"]["duplicate_of"]
    else:
        keys = set(issue())
        item = schema["properties"]["comments"]["items"]
        assert set(item["properties"]["evidence"]["required"]) == set(issue()["evidence"])
    assert set(item["required"]) == set(item["properties"]) == keys
    assert set(schema["properties"]["scope"]["enum"]) == {"inspected","empty","unavailable"}
    assert set(schema["required"]) == set(data) == set(schema["properties"])
    output.write_text(json.dumps(data))
''')
        for workflow in ("build", "write"):
            result = self.command(workflow, "task")
            self.assertEqual(result.returncode, 0, result.stderr)
            step = self.latest(workflow) / "iter_1"
            self.assertEqual((step / "factual_validity.schema.json").read_bytes(),
                             (step / "factual_validity_retry.schema.json").read_bytes())

    def test_invalid_fields_and_references(self):
        proof = {"type": "demonstrated", "trigger": "x", "expected": "ok", "observed": "error", "reproduction": ""}
        issue = {"id": "1", "location": "here", "claim": "problem", "suggested_fix": "fix",
                 "severity": "major", "category": "usability", "evidence": proof}
        review = {'lens': "accuracy", 'comments': [issue]}
        for data in (dict(review, comments=[issue, issue]), dict(review, lens="other"),
                     dict(review, comments=[dict(issue, location="")]),
                     dict(review, comments=[dict(issue, severity="nice")])):
            with self.subTest(data=data), self.assertRaises(ValueError):
                report(json.dumps(data), "accuracy", [], False)

        ref = {"lens": "accuracy", "id": "1", "reason": "checked", "evidence": "trace",
               "decision": "CONFIRMED", "duplicate_of": None}
        merged = [dict(issue, lens="accuracy")]
        for rows in ([dict(ref, lens="other")], [{"id": "1"}], [ref, ref], [], [dict(ref, decision="maybe")]):
            data = {"lens": "factual_validity", "decisions": rows, "criteria": []}
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                report(json.dumps(data), "factual_validity", merged, False)

    def test_invalid_role_retries_once(self):
        self.agent('''
if role == "producer":
    print("document")
elif role == "accuracy":
    print(json.dumps(dict(lens=os.environ["LENS"], comments=[])))
elif role == "factual_validity":
    print(json.dumps(dict(verdict="REVISE", comments=[])))
else:
    print(json.dumps(answer()))
''')
        for lens, role in (("wrong", "accuracy"), ("accuracy", "factual_validity")):
            os.environ["LENS"] = lens
            result = self.command("research", "--check", "task")
            self.assertEqual(result.returncode, 2, result.stderr)
            step = self.latest("research") / "iter_1"
            self.assertFalse((step / "accepted.json").exists())
            self.assertEqual(list(step.glob("prompts/*retry*")), [step / f"prompts/{role}_retry.md"])

    def test_cancellation_prevents_retry_and_new_processes(self):
        args = cli.parser().parse_args(["review", "--runner", "local", "--agent-cmd", "answer"])
        run = engine.Run(cli.WORKFLOWS["review"], args)
        run.step = self.root
        (self.root / "prompts").mkdir()

        def malformed(run, role, prompt, output, stdout, writable):
            output.write_text("invalid")
            run.cancel(RuntimeError("workflow cancelled"))

        with patch.object(runner, "invoke", side_effect=malformed) as invoke:
            with self.assertRaisesRegex(RuntimeError, "cancelled"):
                runner.agent(run, "correctness", "review")
            invoke.assert_called_once()
        with patch("subprocess.Popen") as popen:
            with self.assertRaisesRegex(RuntimeError, "cancelled"):
                herdr.hc("run", run=run)
            with self.assertRaisesRegex(RuntimeError, "cancelled"):
                runner.invoke(run, "correctness", self.root / "prompts/correctness.md",
                              self.root / "response", self.root / "stdout", False)
            popen.assert_not_called()

    def test_no_retry_for_execution_failure_or_writable_producer(self):
        self.repository()
        for workflow, code in (("build", "print('')"), ("research", "sys.exit(5)")):
            self.agent(code)
            result = self.command(workflow, "task")
            self.assertEqual(result.returncode, 2)
            self.assertEqual(len((self.home / "invocations").read_text().splitlines()), 1)
            (self.home / "invocations").unlink()
