import io
import json
import os
import signal
import subprocess
import sys
import time
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from pathlib import Path
from threading import Barrier, Event, Thread
from unittest.mock import Mock, patch

from tests.support import ProjectTest
from workflows import cli, engine, runner

DOCUMENTS = r'''
if role == "producer":
    print("spec\n<!-- PHASES.md -->\nphases")
else:
    print(json.dumps(answer()))
'''

FINDINGS = '''
claim = "claim-" + role
if refuting:
    assert "claim-correctness" in body and "claim-simplicity" in body
    data = answer()
    if role == "factual_validity":
        data["decisions"][0]["decision"] = "REFUTED"
    else:
        data["decisions"][1]["decision"] = "ADVISORY"
    print(json.dumps(data))
else:
    assert "claim-" not in body
    if role == "correctness":
        for i in range(200):
            if (step / "comments_simplicity.json").exists():
                break
            time.sleep(.01)
        else:
            sys.exit("not concurrent")
    print(json.dumps(answer([issue(claim=claim, severity="minor")], lesson="private-" + role)))
'''


class EngineTests(ProjectTest):
    def setUp(self):
        super().setUp()
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(self.root)
        self.agent(DOCUMENTS)

    def run_cli(self, *args):
        err = io.StringIO()
        with redirect_stderr(err), redirect_stdout(io.StringIO()):
            status = cli.main(list(args))
        return status, err.getvalue()

    def test_research_uses_configured_reviewers_only_when_checked(self):
        research = replace(cli.WORKFLOWS["research"], reviewers=("coverage",))
        with patch.dict(cli.WORKFLOWS, research=research):
            for flags in ((), ("--check",), ("--criterion", "cover retries")):
                with self.subTest(flags=flags):
                    status, err = self.run_cli("research", "question", *flags)
                    self.assertEqual(status, 0, err)
                    step = self.latest("research") / "iter_1"
                    self.assertEqual([p.name for p in step.glob("comments_*.json")],
                                     ["comments_coverage.json"] if flags else [])
                    self.assertEqual((step / "refuter.json").exists(), bool(flags))

    def test_checked_research_cannot_skip_review_when_lenses_are_empty(self):
        research = replace(cli.WORKFLOWS["research"], reviewers=())
        with patch.dict(cli.WORKFLOWS, research=research):
            for flags in (("--check",), ("--criterion", "cover retries")):
                with self.subTest(flags=flags):
                    status, err = self.run_cli("research", "question", *flags)
                    self.assertEqual(status, 2, err)
                    self.assertIn("configured reviewer", err)
                    self.assertFalse((self.root / ".runs").exists())
                    self.assertFalse((self.root / "RESEARCH.md").exists())
            self.assertEqual(self.run_cli("research", "question")[0], 0)
            self.assertTrue((self.root / "RESEARCH.md").is_file())

    def test_blank_verification_precedes_producer_and_worktree(self):
        for flag, other in (("--verify", "--verify-cmd"), ("--verify-cmd", "--verify")):
            for values in (("",), (" \t\n",), ("", other, "true"), (" ", other, "true")):
                with self.subTest(flag=flag, values=values):
                    status, err = self.run_cli("build", "edit", "--worktree", flag, *values)
                    self.assertEqual(status, 2, err)
                    self.assertIn("verification", err)
                    self.assertFalse((self.root / ".runs").exists())
                    self.assertFalse((self.home / "invocations").exists())
        status, err = self.run_cli("build", "edit")
        self.assertEqual(status, 0, err)
        self.assertFalse((self.latest("build") / "iter_1/verify.log").exists())

    def test_last_valid_verification_command_wins(self):
        status, err = self.run_cli("build", "edit", "--verify", "exit 1", "--verify-cmd", "echo last")
        self.assertEqual(status, 0, err)
        self.assertEqual((self.latest("build") / "iter_1/verify.log").read_text(), "last\n")

    def test_successful_verification_appends_merged_bytes_without_readback(self):
        self.program("check", "#!/bin/sh\nprintf 'out'\nprintf 'err' >&2\nexec payload\n")
        self.program("payload", f"#!{sys.executable}\n" + r"""
import os
os.lseek(2, 0, os.SEEK_SET)
os.write(1, b"\0\xff" + b"x" * 2**20)
os.write(2, b"end")
""")
        with patch.object(Path, "read_bytes", side_effect=AssertionError("unexpected readback")):
            status, err = self.run_cli("build", "edit", "--verify", "check")
        self.assertEqual(status, 0, err)
        log = self.latest("build") / "iter_1/verify.log"
        self.assertEqual(log.read_bytes(), b"outerr\0\xff" + b"x" * 2**20 + b"end")
        self.assertEqual(log.stat().st_mode & 0o077, 0)
        self.assertFalse(log.with_suffix(".log.partial").exists())

    def test_check_cannot_reuse_capture_or_disable_append(self):
        self.agent("""
if os.getenv("EXISTING"):
    (step / "verify.log.partial").write_bytes(b"original")
print("edited")
""")
        self.program("check", f"#!{sys.executable}\n" + """
import fcntl, os
os.write(1, b"output")
fcntl.fcntl(1, fcntl.F_SETFL, fcntl.fcntl(1, fcntl.F_GETFL) & ~os.O_APPEND)
""")
        for existing in ("yes", ""):
            os.environ["EXISTING"] = existing
            status, err = self.run_cli("build", "edit", "--verify", "check")
            self.assertEqual(status, 2, err)
            step = self.latest("build") / "iter_1"
            self.assertEqual((step / "verify.log.partial").read_bytes(), b"original" if existing else b"output")
            self.assertFalse((step / "verify.log").exists())
            self.assertEqual("verify_exit" in json.loads((step / "run_meta.json").read_text()), not existing)

    def test_verification_capture_failures_leave_partial_and_stop(self):
        stop = runner.stop_local
        original = open

        def alter(proc, **options):
            groups = stop(proc, **options)
            path = self.latest("build") / "iter_1/verify.log.partial"
            if path.exists():
                if fault == "cleanup":
                    raise OSError("cleanup failed")
                if fault == "replace":
                    path.rename(path.with_suffix(".old"))
                    path.write_bytes(b"out")
                if fault == "grow":
                    with path.open("ab") as stream:
                        stream.write(b"more")
            return groups

        def fail_close(path, mode, **kwargs):
            stream = original(path, mode, **kwargs)
            if mode == "xb" and Path(path).name == "verify.log.partial":
                close = stream.close

                def broken():
                    close()
                    raise OSError("close failed")
                stream.close = broken
            return stream

        for fault, injection in (
            ("grow", patch.object(runner, "stop_local", alter)),
            ("replace", patch.object(runner, "stop_local", alter)),
            ("cleanup", patch.object(runner, "stop_local", alter)),
            ("sync", patch("os.fsync", side_effect=OSError("sync failed"))),
            ("close", patch("builtins.open", fail_close)),
            ("read", patch.object(Path, "read_bytes", side_effect=OSError("read failed"))),
            ("short", patch.object(Path, "read_bytes", return_value=b"ou")),
            ("interrupt", patch("os.fsync", side_effect=lambda _: signal.raise_signal(signal.SIGINT))),
        ):
            with self.subTest(fault=fault), injection:
                code = 9 if fault in ("read", "short") else 0
                status, err = self.run_cli("build", "edit", "--verify", f"printf out; exit {code}")
                self.assertEqual(status, 130 if fault == "interrupt" else 2, err)
                step = self.latest("build") / "iter_1"
                self.assertEqual(json.loads((step / "run_meta.json").read_text())["verify_exit"], code)
                self.assertTrue((step / "verify.log.partial").exists())
                self.assertFalse((step / "verify.log").exists())
                self.assertFalse((step / "accepted.json").exists())
                calls = self.home / "invocations"
                self.assertEqual(len(calls.read_text().splitlines()), 1)
                calls.unlink()

    def test_disappearing_verifier_still_prevents_promotion_and_review(self):
        shell = Mock(pid=40, returncode=0)
        shell.poll.return_value = 0
        with (
            patch.object(engine, "agent", return_value="edited") as agent,
            patch("subprocess.Popen", return_value=shell),
            patch.object(runner, "snapshot", side_effect=[b"41 S\n", b"", b""]),
            patch("os.getsid", side_effect=[40, ProcessLookupError()]),
            patch("os.getpgid", return_value=41),
            patch("os.killpg") as kill,
        ):
            status, err = self.run_cli("build", "edit", "--verify", "true")
        self.assertEqual(status, 2, err)
        self.assertIn("incomplete", err)
        self.assertIn("41", err)
        agent.assert_called_once()
        kill.assert_not_called()
        step = self.latest("build") / "iter_1"
        self.assertEqual(json.loads((step / "run_meta.json").read_text())["verify_exit"], 0)
        self.assertTrue((step / "verify.log.partial").exists())
        self.assertFalse((step / "verify.log").exists())
        self.assertFalse((step / "accepted.json").exists())

    def test_live_verifier_failure_precedes_interrupt_during_rescan(self):
        shell = Mock(pid=40, returncode=0)
        shell.poll.return_value = 0

        def scans():
            yield b"41 S\n"
            signal.raise_signal(signal.SIGINT)
            yield b""
            yield b""

        with (
            patch.object(engine, "agent", return_value="edited") as agent,
            patch("subprocess.Popen", return_value=shell),
            patch.object(runner, "snapshot", side_effect=scans()) as scan,
            patch("os.getsid", return_value=40),
            patch("os.getpgid", return_value=41),
            patch("os.killpg") as kill,
        ):
            status, err = self.run_cli("build", "edit", "--verify", "true")
        self.assertEqual(status, 2, err)
        self.assertRegex(err, "incomplete.*41")
        self.assertEqual(scan.call_count, 3)
        kill.assert_called_once_with(41, signal.SIGKILL)
        shell.wait.assert_called_once()
        agent.assert_called_once()
        step = self.latest("build") / "iter_1"
        meta = json.loads((step / "run_meta.json").read_text())
        self.assertEqual(meta["verify_exit"], 0)
        self.assertRegex(meta["error"], "incomplete.*41")
        self.assertTrue((step / "verify.log.partial").exists())
        self.assertFalse((step / "verify.log").exists())

    def test_denied_cleanup_precedes_interrupt_and_still_reaps(self):
        proc = Mock(pid=40, returncode=0)
        proc.poll.return_value = 0

        def scans():
            yield b"41 S\n"
            signal.raise_signal(signal.SIGINT)
            yield b""
            yield b""

        with (
            patch("subprocess.Popen", return_value=proc),
            patch.object(runner, "snapshot", side_effect=scans()) as scan,
            patch("os.getsid", return_value=40),
            patch("os.getpgid", return_value=41),
            patch("os.killpg", side_effect=PermissionError("denied")),
        ):
            status, err = self.run_cli("research", "task")
        self.assertEqual(status, 2, err)
        meta = json.loads((self.latest("research") / "run_meta.json").read_text())
        self.assertRegex(meta["error"], "41.*denied")
        self.assertEqual(meta["unresolved"][0]["pid"], 40)
        proc.wait.assert_called_once()
        self.assertEqual(scan.call_count, 3)
        self.assertFalse(Path("RESEARCH.md").exists())

    def test_pending_interrupt_prevents_format_retry(self):
        run = engine.Run(cli.WORKFLOWS["review"], cli.parser().parse_args(["review"]))
        run.step = self.root
        (self.root / "prompts").mkdir()

        def malformed(run, role, prompt, output, stdout, writable):
            output.write_text("invalid")
            signal.raise_signal(signal.SIGINT)

        with patch.object(runner, "invoke", side_effect=malformed) as invoke:
            with self.assertRaises(KeyboardInterrupt), run.jobs():
                # Keep only the wakeup byte visible, as when the main thread is blocked.
                signal.signal(signal.SIGINT, lambda *_: None)
                run.parallel(["correctness"], lambda role: runner.agent(run, role, "review"))
            invoke.assert_called_once()
        self.assertFalse((self.root / "prompts/correctness_retry.md").exists())

    def test_pending_interrupt_precedes_immediate_worker_failure(self):
        ready, joined = Event(), Event()

        def worker(run, role, body):
            if role == "correctness":
                self.assertTrue(ready.wait(2))
                signal.raise_signal(signal.SIGINT)
                raise RuntimeError("late worker failure")
            ready.set()
            for _ in range(200):
                if run.failures:
                    joined.set()
                    return
                time.sleep(.01)
            self.fail("cancellation never reached sibling")

        read, write = os.pipe()
        self.addCleanup(os.close, read)
        self.addCleanup(os.close, write)
        os.set_blocking(write, False)
        previous = signal.set_wakeup_fd(write)
        try:
            with patch.object(engine, "agent", worker):
                status, err = self.run_cli("review")
            self.assertEqual(status, 130, err)
            self.assertTrue(joined.is_set())
            self.assertFalse((self.latest("review") / "iter_1/merged.json").exists())
        finally:
            self.assertEqual(signal.set_wakeup_fd(previous), write)

    def test_thread_start_failure_cancels_before_join(self):
        start = Thread.start
        started, stopped = Event(), Event()
        invoked = []

        def limited(thread):
            if started.is_set():
                raise RuntimeError("second thread failed")
            start(thread)
            self.assertTrue(started.wait(2))

        def worker(run, role, body):
            invoked.append(role)
            started.set()
            for _ in range(200):
                if run.failures:
                    stopped.set()
                    run.check_cancelled()
                time.sleep(.01)
            raise RuntimeError("late worker failure")

        with patch.object(Thread, "start", limited), patch.object(engine, "agent", worker):
            status, err = self.run_cli("review")
        self.assertEqual(status, 2, err)
        self.assertIn("second thread failed", err)
        self.assertTrue(stopped.is_set())
        self.assertEqual(invoked, ["correctness"])
        self.assertFalse((self.latest("review") / "iter_1/merged.json").exists())

    def test_parallel_first_cause_survives_join(self):
        previous = signal.getsignal(signal.SIGINT)
        for first in ("interrupt", "failure"):
            finished = []
            ready = Barrier(2, timeout=2)

            def worker(run, role, body):
                ready.wait()
                interrupt = role == "correctness"
                if interrupt != (first == "interrupt"):
                    for _ in range(200):
                        if run.failures:
                            break
                        time.sleep(.01)
                    else:
                        raise AssertionError("first cause never observed")
                finished.append(role)
                if interrupt:
                    os.kill(os.getpid(), signal.SIGINT)
                else:
                    raise RuntimeError("primary worker error")

            with self.subTest(first=first), patch.object(engine, "agent", worker):
                status, err = self.run_cli("review")
                self.assertEqual(status, 130 if first == "interrupt" else 2, err)
                if first == "failure":
                    self.assertIn("primary worker error", err)
                self.assertCountEqual(finished, ["correctness", "simplicity"])
                self.assertIs(signal.getsignal(signal.SIGINT), previous)
                self.assertFalse((self.latest("review") / "iter_1/merged.json").exists())

    def test_interrupt_saving_revision_or_success_keeps_current_attempt(self):
        save = engine.save
        say = engine.Run.say

        def interrupt(path, data):
            save(path, data)
            if ((path.name == "run_meta.json" and path.parent.name.startswith("build-") and data["status"] == when)
                    or (path.name == "accepted.json" and data["verdict"] == when)):
                signal.raise_signal(signal.SIGINT)

        def state(run, value):
            if value == when:
                signal.raise_signal(signal.SIGINT)

        def progress(run, message):
            if when == "report" and message.startswith("passed ·"):
                signal.raise_signal(signal.SIGINT)
            else:
                say(run, message)

        for when, code in (("REVISE", 7), ("verify_failed", 7), ("passed", 0), ("done", 0), ("report", 0)):
            out = io.StringIO()
            with (
                self.subTest(when=when),
                patch.object(engine, "save", interrupt),
                patch.object(engine.Run, "state", state),
                patch.object(engine.Run, "say", progress),
                redirect_stdout(out),
            ):
                self.assertEqual(cli.main(["build", "edit", "--verify", f"exit {code}"]), 130)
                self.assertNotIn("passed ·", out.getvalue())
                run = self.latest("build")
                self.assertFalse((run / "iter_2").exists())
                for folder in (run, run / "iter_1"):
                    meta = json.loads((folder / "run_meta.json").read_text())
                    self.assertEqual((meta["status"], meta["error"]), ("error", "interrupted"))
                    self.assertEqual((meta["iteration"], meta["verify_exit"]), (1, code))

    def test_failed_done_notice_still_restores_git_and_closes_log(self):
        log = Mock()

        def setup(run):
            run.log = log
            run.saved_env["GIT_DIR"] = os.environ.pop("GIT_DIR")
            return ""

        os.environ["GIT_DIR"] = "original"
        with (
            patch.object(engine.Run, "setup", setup),
            patch.object(engine.Run, "loop", return_value="passed"),
            patch.object(engine.Run, "state", side_effect=[None, OSError("notice failed")]),
        ):
            status, err = self.run_cli("build", "edit")
        self.assertEqual(status, 2, err)
        self.assertIn("notice failed", err)
        self.assertEqual(os.environ.get("GIT_DIR"), "original")
        log.close.assert_called_once()

    def test_ignored_sigchld_cannot_turn_failed_verification_into_success(self):
        previous = signal.signal(signal.SIGCHLD, signal.SIG_IGN)
        try:
            status, err = self.run_cli("build", "edit", "--verify", "exit 9")
            self.assertEqual(status, 2, err)
            self.assertIn("SIGCHLD", err)
            self.assertFalse((self.home / "invocations").exists())
            self.assertEqual(signal.getsignal(signal.SIGCHLD), signal.SIG_IGN)
        finally:
            signal.signal(signal.SIGCHLD, previous)

    def test_interrupted_discovery_does_not_add_worktree(self):
        original = engine.git

        def discover(root, *args):
            if args == ("rev-parse", "--show-toplevel"):
                signal.raise_signal(signal.SIGINT)
                return str(self.root)
            self.assertNotIn("worktree", args)
            return original(root, *args)

        with patch.object(engine, "git", discover):
            status, err = self.run_cli("build", "edit", "--worktree")
        self.assertEqual(status, 130, err)
        self.assertFalse((self.home / "invocations").exists())

    def test_finalization_preserves_first_cause_and_restores_handler(self):
        save = engine.save
        handler = signal.getsignal(signal.SIGINT)

        def interrupt(path, data):
            if data.get("status") == "error":
                signal.raise_signal(signal.SIGINT)
            save(path, data)

        def setup(run):
            run.log = Mock()
            run.log.close.side_effect = OSError("close failed")
            return ""

        for cause, expected in ((RuntimeError("worker failed"), 2), (KeyboardInterrupt(), 130)):
            with (
                self.subTest(expected=expected),
                patch.object(engine.Run, "setup", setup),
                patch.object(engine, "save", interrupt),
                patch.object(engine, "agent", side_effect=cause),
            ):
                status, err = self.run_cli("review")
                self.assertEqual(status, expected, err)
                if expected == 2:
                    self.assertIn("worker failed", err)
                meta = json.loads((self.latest("review") / "run_meta.json").read_text())
                self.assertEqual(meta["error"], str(cause) or "interrupted")
                self.assertIs(signal.getsignal(signal.SIGINT), handler)

    def test_unresolved_cleanup_reports_identity_and_preserves_agent_error(self):
        for code in (0, 4):
            self.agent(f'print("summary")\nprint("agent failed", file=sys.stderr)\nsys.exit({code})')
            with patch.object(runner, "snapshot", side_effect=OSError("ps failed")):
                status, err = self.run_cli("research", "goal")
            self.assertEqual(status, 2, err)
            meta = json.loads((self.latest("research") / "run_meta.json").read_text())
            entry, = meta["unresolved"]
            self.assertEqual(entry["role"], "producer")
            self.assertIn(str(entry["pid"]), err)
            self.assertIn("ps failed", entry["reason"])
            self.assertIn("ps failed", err)
            if code:
                self.assertIn("producer exited with 4", meta["error"])
                self.assertIn("agent failed", err)
            self.assertFalse(Path("RESEARCH.md").exists())

    def test_deterministic_merge_and_review_stdout(self):
        self.repository()
        self.agent(FINDINGS)
        result = self.command("review")
        self.assertEqual(result.returncode, 0, result.stderr)
        step = self.latest("review") / "iter_1"
        merged = json.loads((step / "merged.json").read_text())
        self.assertEqual([i["lens"] for i in merged], ["correctness", "simplicity"])
        accepted = json.loads((step / "accepted.json").read_text())
        self.assertEqual(accepted["comments"], [dict(merged[1], decision="ADVISORY")])
        self.assertIn("claim-simplicity", result.stdout)
        self.assertNotIn("claim-correctness", result.stdout)
        notes = (self.root / ".runs/lessons.md").read_text()
        self.assertIn(step.parent.name + "/iter_1/", notes)
        for lens in ("correctness", "simplicity"):
            self.assertIn("private-" + lens, notes)
        for lens in ("factual_validity", "materiality"):
            self.assertNotIn("private-", (step / f"prompts/{lens}.md").read_text())

    def test_document_revision_retains_intent_and_only_survivors(self):
        self.agent(r'''
assert "goal" in body
if role == "producer":
    if step.name == "iter_2":
        assert "previous full draft" in body and "claim-edge_cases" in body
        assert "claim-simplicity" not in body and "private" not in body
        print("revised")
    else:
        print("previous full draft\nWF-LESSON: private")
else:
    assert "supplied document" in body and "live target" not in body
    data = answer([issue(claim="claim-" + role)] if step.name == "iter_1" else [])
    if role == "factual_validity" and data["decisions"]:
        data["decisions"][0]["decision"] = "REFUTED"
    print(json.dumps(data))
''')
        result = self.command("plan", "--small", "goal")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.root / "PLAN.md").read_text(), "revised\n")

    def test_each_failed_attempt_records_one_final_status(self):
        save = engine.save
        statuses = []

        def track(path, data):
            if path.name == "run_meta.json" and path.parent.name.startswith("iter_"):
                statuses.append((data["iteration"], data["status"]))
            save(path, data)

        with patch.object(engine, "save", track):
            status, err = self.run_cli("build", "task", "--verify", "exit 7", "--max-iters", "2")
        self.assertEqual(status, 1, err)
        self.assertEqual(statuses, [(1, "running"), (1, "verify_failed"),
                                    (2, "running"), (2, "escalated")])

    def test_verify_launch_failure(self):
        self.repository()
        original = subprocess.Popen
        handler = signal.getsignal(signal.SIGINT)

        def fail(command, **kwargs):
            if kwargs.get("shell"):
                raise OSError("spawn failed")
            return original(command, **kwargs)

        with patch("subprocess.Popen", fail):
            status, err = self.run_cli("build", "goal", "--verify", "trusted check")
        self.assertIs(signal.getsignal(signal.SIGINT), handler)
        self.assertEqual(status, 2)
        for part in ("trusted check", str(self.root), "spawn failed"):
            self.assertIn(part, err)
        meta = json.loads((self.latest("build") / "run_meta.json").read_text())
        self.assertNotIn("verify_exit", meta)
        self.assertEqual(len((self.home / "invocations").read_text().splitlines()), 1)

    def test_interrupt_before_local_process_handle_is_returned(self):
        previous = signal.signal(signal.SIGINT, signal.default_int_handler)
        self.addCleanup(signal.signal, signal.SIGINT, previous)
        original = subprocess.Popen

        def interrupt(command, **kwargs):
            nonlocal child, capture
            proc = original(command, **kwargs)
            if command == target:
                child = proc
                capture = kwargs["stdout"]
                self.addCleanup(proc.wait)
                signal.raise_signal(signal.SIGINT)
            return proc

        check = "(sleep 1 && touch late) & wait"
        for target, args in ((check, ("--verify", check)), (["sleep", "1"], ("--agent-cmd", "sleep 1"))):
            with self.subTest(target=target), patch("subprocess.Popen", interrupt):
                child = capture = None
                status, err = self.run_cli("build", "edit", *args)
                self.assertEqual(status, 130, err)
                self.assertIs(signal.getsignal(signal.SIGINT), signal.default_int_handler)
                self.assertEqual(child.returncode, -signal.SIGKILL)
                self.assertTrue(capture.closed)
                if target == check:
                    step = self.latest("build") / "iter_1"
                    self.assertEqual(Path(capture.name), step / "verify.log.partial")
                    self.assertFalse((step / "verify.log").exists())

    def test_interrupt_during_verification_logging_stops_redirected_descendant(self):
        check = "echo failed; (sleep .5 && touch late-write) >/dev/null 2>&1 & exit 1"
        stop = runner.stop_local
        observed = []

        def interrupt(proc, **options):
            partial = self.latest("build") / "iter_1/verify.log.partial"
            if partial.exists():
                observed.append(partial.read_bytes())
                signal.raise_signal(signal.SIGINT)
            return stop(proc, **options)

        with patch.object(runner, "stop_local", interrupt):
            status, err = self.run_cli("build", "edit", "--verify", check)
        self.assertEqual(status, 130, err)
        self.assertEqual(observed, [b"failed\n"])
        step = self.latest("build") / "iter_1"
        self.assertFalse((step / "verify.log").exists())
        self.assertEqual(json.loads((step / "run_meta.json").read_text())["verify_exit"], 1)
        time.sleep(.6)
        self.assertFalse(Path("late-write").exists())

    def test_detached_environment_restored_after_failure(self):
        self.repository()
        overrides = {"GIT_DIR": str(self.root / ".git"), "GIT_WORK_TREE": str(self.root),
                         "GIT_COMMON_DIR": str(self.root / ".git"), "GIT_INDEX_FILE": str(self.home / "index")}
        os.environ.update(overrides)
        self.agent("""
assert not {"GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE"}.intersection(os.environ)
print("summary")
""")
        status, err = self.run_cli("build", "goal", "--worktree", "--verify", "exit 7", "--max-iters", "1")
        self.assertEqual(status, 1, err)
        self.assertEqual({key: os.environ[key] for key in overrides}, overrides)

    def test_invalid_split_and_preflight(self):
        args = ("plan", "goal", "--multi-phase")
        self.agent('print("missing separator")')
        self.assertEqual(self.run_cli(*args)[0], 2)
        self.assertFalse(Path("SPEC.md").exists())
        self.assertFalse(Path("PHASES.md").exists())
        self.agent(DOCUMENTS)
        Path("PHASES.md").write_text("old")
        status, err = self.run_cli(*args)
        self.assertEqual(status, 0)
        self.assertIn("Nothing published", err)
        self.assertFalse(Path("SPEC.md").exists())
        self.assertEqual(Path("PHASES.md").read_text(), "old")
        self.assert_saved()

    def assert_saved(self):
        step = self.latest("plan") / "iter_1"
        self.assertEqual((step / "SPEC.md").read_text(), "spec")
        self.assertEqual((step / "PHASES.md").read_text(), "phases\n")
        return step

    def test_interrupt_between_publications(self):
        read = Path.read_text

        def interrupt(path, **kwargs):
            if path.name == "PHASES.md" and Path("SPEC.md").exists():
                raise KeyboardInterrupt
            return read(path, **kwargs)

        with patch.object(Path, "read_text", interrupt):
            status, err = self.run_cli("plan", "goal", "--multi-phase")
        self.assertEqual(status, 130, err)
        inventory = json.loads((self.assert_saved() / "publication.json").read_text())
        self.assertEqual(inventory, {"completed": ["SPEC.md"], "possibly_incomplete": None,
                                         "unpublished": ["PHASES.md"]})

    def test_publication_race_failure_and_interruption_with_disk_full(self):
        original = Path.open
        for mode in ("race", "failure", "interrupt"):
            with self.subTest(mode=mode):
                def inject(path, *args, scenario=mode, **kwargs):
                    if path == self.root / "PHASES.md" and args[:1] == ("x",):
                        if scenario == "race":
                            path.write_text("competitor")
                        else:
                            handle = original(path, *args, **kwargs)
                            def partial(text):
                                handle.buffer.write(text[:3].encode())
                                raise KeyboardInterrupt() if scenario == "interrupt" else OSError("disk full")
                            handle.write = partial
                            return handle
                    if Path("SPEC.md").exists() and path.suffix == ".tmp":
                        raise OSError("disk full")
                    return original(path, *args, **kwargs)

                with patch.object(Path, "open", inject):
                    status, err = self.run_cli("plan", "goal", "--multi-phase")
                self.assertEqual(status, 130 if mode == "interrupt" else 2, err)
                self.assertIn("disk full", err)
                self.assertIn("'completed': ['SPEC.md']", err)
                self.assertIn("'unpublished': ['PHASES.md']" if mode == "race" else
                              "'possibly_incomplete': 'PHASES.md'", err)
                self.assertIn(str(self.assert_saved()), err)
                self.assertEqual(Path("SPEC.md").read_text(), "spec")
                self.assertEqual(Path("PHASES.md").read_text(), "competitor" if mode == "race" else "pha")
                Path("SPEC.md").unlink()
                Path("PHASES.md").unlink()
