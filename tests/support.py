"""Private project and environment inherited by every test child."""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


class ProjectTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(prefix="wf space ")
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name).resolve()
        self.root = self.home / "project"
        self.root.mkdir()
        self.bin = self.home / "bin"
        self.bin.mkdir()
        env = {k: v for k, v in os.environ.items() if not k.startswith(("WF_", "HC_", "GIT_"))}
        env.update(
            HOME=str(self.home), XDG_CONFIG_HOME=str(self.home), GIT_CONFIG_NOSYSTEM="1",
            GIT_CONFIG_GLOBAL=os.devnull, GIT_CEILING_DIRECTORIES=str(self.home),
            GIT_AUTHOR_NAME="Test", GIT_AUTHOR_EMAIL="test@example.org",
            GIT_COMMITTER_NAME="Test", GIT_COMMITTER_EMAIL="test@example.org",
            PATH=f"{self.bin}{os.pathsep}{env['PATH']}",
            PYTHONPATH=str(Path(__file__).resolve().parents[1]), PYTHONDONTWRITEBYTECODE="1",
        )
        isolated = patch.dict(os.environ, env, clear=True)
        isolated.start()
        self.addCleanup(isolated.stop)
        for name in ("hc", "codex", "gh"):
            self.program(name, "#!/bin/sh\nexit 99\n")

    def program(self, name, body):
        path = self.bin / name
        path.write_text(body)
        path.chmod(0o700)
        return path

    def git(self, *args, cwd=None):
        return subprocess.run(
            ["git", *args], cwd=cwd or self.root, check=True, capture_output=True
        ).stdout

    def repository(self):
        self.git("init", "-q")
        (self.root / "tracked").write_text("base\n")
        self.git("add", "tracked")
        self.git("commit", "-qm", "base")

    def command(self, *args, cwd=None, stdin=""):
        return subprocess.run(
            [sys.executable, "-B", "-m", "workflows", *args], cwd=cwd or self.root,
            capture_output=True, text=True, input=stdin, timeout=30, check=False
        )

    def latest(self, workflow, cwd=None):
        return max(((cwd or self.root) / ".runs").glob(workflow + "-*"))

    def agent(self, code):
        self.program("answer", f"#!{sys.executable}\n" + HEADER + code)
        os.environ["WF_AGENT_CMD"] = "answer"


HEADER = """
import json, os, sys, time
from pathlib import Path
body = sys.stdin.read()
role = os.environ["WF_ROLE"]
output = Path(os.environ["WF_OUTPUT"])
step = output.parent
assert Path(os.environ["WF_PROMPT"]).read_text() == body
assert not output.exists()
with (Path.home() / "invocations").open("a") as log:
    print(role, Path.cwd(), output.name, file=log)
"""

HEADER += r"""
refuting = role in ("factual_validity", "materiality")
def issue(lens_id="1", claim="fixture finding", severity="major", category="correctness"):
    return dict(id=lens_id, severity=severity, category=category, location="tracked:1",
                claim=claim, suggested_fix="apply fix",
                evidence=dict(type="demonstrated", trigger="input", expected="ok",
                              observed="error", reproduction=""))

def answer(comments=(), scope="inspected", lesson="", decision="CONFIRMED"):
    data = dict(lens=role, scope=scope, lesson=lesson)
    if refuting:
        criteria = json.loads(body.split("## Mandatory acceptance criteria\n")[-1].splitlines()[0])
        merged = json.loads(body.split("## Candidate findings\n")[-1].splitlines()[0])
        data["criteria"] = [dict(id=k, status="MET", evidence="verified " + k) for k in criteria]
        data["decisions"] = [dict(lens=c["lens"], id=c["id"], decision=decision,
                                  reason="tested " + c["id"], evidence="trace " + role,
                                  duplicate_of=None) for c in merged]
    else:
        data["comments"] = list(comments)
    return data
"""
