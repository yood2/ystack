"""Exercise the CLI and real helper lifetimes against a private stand-in for hc."""
import json
import os
import signal
import subprocess
import sys
import time

from tests.support import ProjectTest

FAKE = r'''
import json, os, sys, time
from pathlib import Path

base = Path(os.environ["HOME"])
mode = os.environ["MODE"]
cmd, *args = sys.argv[1:]
def record(line):
    with (base / "calls").open("a") as log:
        print(line, file=log)

def respond(**data):
    print(json.dumps(data), flush=True)

def hang(role):
    (base / ("blocked-" + role)).write_text(str(os.getpid()))
    time.sleep(30)

if cmd == "run":
    name = args[args.index("--name") + 1]
    labels = dict(args[i+1].split("=", 1) for i, arg in enumerate(args) if arg == "--label")
    role = labels["role"]
    path = base / (role + ".json")
    if mode == "ambiguous":
        labels["attempt"] = "another-attempt"
    data = dict(address=role, name=name, labels=labels, state="live")
    path.write_text(json.dumps(data))
    record(f"run {role} {name}")
    if mode in ("lost", "ambiguous", "launch-timeout"):
        hang(role)
    if mode in ("finish", "resume", "remove"):
        output = next(s.split("=", 1)[1] for s in args if s.startswith("WF_OUTPUT="))
        Path(output).write_text("document")
    respond(address=role)
    sys.exit()

target = args[0]
record(f"{cmd} {target}")
path = base / (target + ".json")
if not path.exists():
    assert cmd == "get"
    path = next(p for p in base.glob("*.json") if json.loads(p.read_text())["name"] == target)
data = json.loads(path.read_text())
role = data["address"]
if cmd == "get":
    polls = (base / "calls").read_text().splitlines().count(f"get {target}")
    if mode == "resume" and polls == 2:
        respond(**data, status={"state":"working"})
        sys.exit()
    if (mode == "finish" and polls == 2) or (mode == "resume" and polls == 3) or mode == "remove":
        data.update(state="finished", exit_code=0)
        path.write_text(json.dumps(data))
    path.with_suffix(".seen").touch()
    respond(**data, status={"state":"blocked"})
elif cmd == "wait":
    assert "--timeout" in args
    if mode in ("fail", "stall") and path.with_suffix(".seen").exists() and (mode != "stall" or role == "correctness"):
        hang(role)
    if mode == "writing":
        (Path.cwd() / "tracked").write_text("partial edit")
        hang(role)
    if mode == "stall" and role == "simplicity":
        for _ in range(300):
            if (base / "blocked-correctness").exists():
                break
            time.sleep(.01)
        sys.exit("primary failure")
    respond(reason="status")
elif cmd == "kill":
    assert data["state"] == "live" and data["labels"]["attempt"] != "another-attempt"
    if mode == "fail":
        sys.exit("private kill diagnostics")
    if mode == "stall" and role == "simplicity":
        hang(role)
    data.update(state="finished", exit_code=130)
    path.write_text(json.dumps(data))
    respond(killed=role)
elif cmd == "rm":
    assert data["state"] == "finished"
    if mode == "remove":
        sys.exit("private rm diagnostics")
    path.unlink()
    respond(removed=role)
else:
    raise AssertionError(cmd)
'''

MAIN = '''
import os, signal, sys
from workflows import cli, engine, herdr
# The test suite may itself be a background job that inherited SIG_IGN.
signal.signal(signal.SIGINT, signal.default_int_handler)
if os.environ["MODE"] == "launch-timeout":
    herdr.LAUNCH_TIMEOUT = 0.6
herdr.CLEANUP_TIMEOUT = 2
save = engine.save
def injected(path, data):
    which = "iteration" if path.parent.name.startswith("iter_") else "run"
    if (path.name == "run_meta.json" and data.get("status") == os.environ["WHEN"]
            and which in os.environ["FAULTS"]):
        raise OSError("fault writing " + which)
    save(path, data)
engine.save = injected
sys.exit(cli.main(sys.argv[1:]))
'''


class HerdrTests(ProjectTest):
    def setUp(self):
        super().setUp()
        self.repository()
        self.program("hc", f"#!{sys.executable}\n" + FAKE)
        (self.root / "tracked").write_text("change")

    def scenario(self, workflow, mode, *, interrupt=(), keep=False, faults="", when="error"):
        for pattern in ("blocked-*", "*.json", "*.seen", "calls"):
            for path in self.home.glob(pattern):
                path.unlink()
        (self.home / "calls").touch()
        args = [workflow, "--runner", "herdr"]
        if workflow != "review":
            args.append("task")
        if keep:
            args.append("--keep-children")
        env = dict(os.environ, MODE=mode, FAULTS=faults, WHEN=when)
        with subprocess.Popen(
            [sys.executable, "-B", "-c", MAIN, *args], cwd=self.root, env=env,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
        ) as proc:
            try:
                start = time.monotonic()
                if interrupt:
                    for role in interrupt:
                        marker = self.home / f"blocked-{role}"
                        while not marker.exists() or not marker.read_text():
                            if proc.poll() is not None:
                                self.fail(proc.communicate())
                            if time.monotonic() - start > 6:
                                self.fail("fixture did not block")
                            time.sleep(.01)
                    start = time.monotonic()
                    proc.send_signal(signal.SIGINT)
                out, err = proc.communicate(timeout=7)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.communicate()
        self.assertLess(time.monotonic() - start, 6)
        self.assertEqual(proc.returncode, 130 if interrupt else 0 if mode in ("finish", "resume") else 2, err)
        self.directory = max((self.root / ".runs").glob(workflow + "-*"))
        self.calls = (self.home / "calls").read_text().splitlines()
        for path in self.home.glob("blocked-*"):
            with self.assertRaises(ProcessLookupError, msg=str(path)):
                os.kill(int(path.read_text()), 0)
        return out, err

    def test_writing_producer_and_lost_receipt(self):
        for mode in ("writing", "lost", "ambiguous", "launch-timeout"):
            for keep in (False, True):
                with self.subTest(mode=mode, keep=keep):
                    interrupt = () if mode == "launch-timeout" else ("producer",)
                    _, err = self.scenario("build", mode, interrupt=interrupt, keep=keep)
                    if mode == "ambiguous":
                        self.assertIn("liveness_unknown", err)
                        self.assertFalse(any(s.startswith(("kill", "rm")) for s in self.calls))
                    else:
                        self.assertIn("kill producer", self.calls)
                        self.assertEqual("rm producer" in self.calls, not keep)
                        self.assertNotIn("liveness_unknown", err)
                        if keep:
                            data = json.loads((self.home / "producer.json").read_text())
                            self.assertEqual(data["state"], "finished")
        self.assertEqual((self.root / "tracked").read_text(), "partial edit")

    def test_blocked_reviewers_recover_even_when_metadata_fails(self):
        roles = ("correctness", "simplicity")
        for faults in ("", "run", "iteration", "run iteration"):
            out, err = self.scenario("review", "fail", interrupt=roles, faults=faults)
            self.assertEqual(out.count("needs input"), 2)
            self.assertEqual(out.count("state=blocked:app=review"), 1)
            self.assertEqual(err.count("liveness_unknown"), 2)
            self.assertEqual(err.count("failed to save"), len(faults.split()))
            for role in roles:
                self.assertIn(f"kill {role}", self.calls)
                self.assertNotIn(f"rm {role}", self.calls)
                data = json.loads((self.home / f"{role}.json").read_text())
                self.assertIn(data["name"], err)
                self.assertIn(data["labels"]["attempt"], err)
                self.assertIn("hc attach " + data["name"], out)
            for key, folder in (("run", self.directory), ("iteration", self.directory / "iter_1")):
                if key not in faults:
                    meta = json.loads((folder / "run_meta.json").read_text())
                    self.assertEqual(meta["error"], "interrupted")
                    self.assertEqual({x["role"] for x in meta["unresolved"]}, set(roles))
            notes = (self.root / ".runs/lessons.md").read_text()
            self.assertIn(self.directory.name + "/iter_1/", notes)
            self.assertIn("Unresolved Herdr cleanup", notes)
            self.assertNotIn("private", notes)

    def test_failure_cancels_sibling_before_stalled_cleanup(self):
        _, err = self.scenario("review", "stall")
        self.assertIn("primary failure", err)
        self.assertIn("liveness_unknown", err)
        self.assertIn("rm correctness", self.calls)
        self.assertIn("kill simplicity", self.calls)
        self.assertNotIn("rm simplicity", self.calls)

    def test_blocked_then_finished(self):
        out, _ = self.scenario("research", "finish")
        self.assertEqual(out.count("needs input"), 1)
        self.assertEqual(out.count("no longer blocked"), 1)
        self.assertEqual(out.count("state=blocked:app=research"), 1)
        self.assertEqual(out.count("state=working:app=research"), 2)
        self.assertEqual(out.count("state=done:app=research"), 1)
        self.assertEqual(self.calls[-1], "rm producer")
        self.assertGreaterEqual(self.calls.count("get producer"), 2)

    def test_blocked_then_working_then_finished(self):
        out, _ = self.scenario("research", "resume")
        self.assertEqual(out.count("needs input"), 1)
        self.assertEqual(out.count("no longer blocked"), 1)
        self.assertEqual(out.count("state=blocked:app=research"), 1)
        self.assertEqual(out.count("state=working:app=research"), 2)
        self.assertEqual(out.count("state=done:app=research"), 1)
        self.assertEqual(self.calls.count("get producer"), 3)

    def test_removal_and_persistence_failures_cannot_pass(self):
        _, err = self.scenario("research", "remove")
        self.assertIn("removal_failed", err)
        self.assertNotIn("kill producer", self.calls)
        _, err = self.scenario("research", "persist", faults="run", when="running")
        self.assertIn("failed to save workflow metadata", err)
