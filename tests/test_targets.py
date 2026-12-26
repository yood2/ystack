import json
import os

from tests.support import ProjectTest

LIVE = '''
import subprocess
if role == "producer":
    if os.getenv("EDIT"):
        Path("source").write_text("new")
    print("summary")
    sys.exit()
exclusions = json.loads(body.split("Exclusions relative to cwd: ")[1].splitlines()[0])
assert str(Path.cwd()) in body
assert "read-only" in body and "staged and unstaged" in body
assert "GIT_INDEX_FILE" not in os.environ
def names(*args):
    return subprocess.check_output(["git", *args, "--", "."], text=True)
files = names("diff", "--cached", "--relative", "--name-only")
files += names("diff", "--relative", "--name-only")
if "Include new files" in body:
    files += names("ls-files", "--others", "--exclude-standard")
eligible = [p for p in files.splitlines() if not any(Path(p).is_relative_to(x) for x in exclusions)]
if os.getenv("EDIT"):
    assert "source" in eligible
    if os.getenv("CHECK"):
        assert "generated" in eligible
scope = "inspected" if eligible else "empty"
print(json.dumps(answer(scope=scope)))
'''


class Targets(ProjectTest):
    def test_tracked_review_preserves_staged_and_unstaged_scopes(self):
        self.repository()
        self.agent(LIVE)
        (self.root / "untracked").touch()
        self.assertEqual(self.command("review").returncode, 2)
        (self.root / "tracked").write_text("staged")
        self.git("add", "tracked")
        self.assertEqual(self.command("review").returncode, 0)
        (self.root / "tracked").write_text("base\n")
        self.assertEqual(self.command("review").returncode, 0)

    def test_deleted_directory_is_not_a_lesson_file(self):
        self.repository()
        self.agent(LIVE)
        folder = self.root / "src"
        folder.mkdir()
        (folder / "code").touch()
        self.git("add", "src")
        self.git("commit", "-qm", "source")
        os.environ["WF_LESSONS"] = "src"
        (folder / "code").unlink()
        folder.rmdir()
        for staged in (False, True):
            if staged:
                self.git("add", "-u")
            result = self.command("review")
            self.assertIn("tracked directory", result.stderr)
            self.assertFalse(folder.exists())
        self.assertFalse((self.home / "invocations").exists())

    def test_case_alias_excluded_from_inspection(self):
        self.repository()
        if not (self.root / ".GIT").exists():
            self.skipTest("requires case-insensitive filesystem")
        self.agent(LIVE)
        log = self.root / "notes.md"
        log.touch()
        self.git("add", "notes.md")
        self.git("commit", "-qm", "log")
        log.write_text("private")
        os.environ["WF_LESSONS"] = "NOTES.md"
        for args in (("review",), ("build", "task")):
            result = self.command(*args)
            self.assertEqual(result.returncode, 2)
            self.assertIn("empty scope", result.stderr)

    def test_redirected_log_cannot_modify_git_metadata(self):
        admin = self.home / "admin"
        self.git("init", "-q", "--separate-git-dir", str(admin))
        self.agent('print("document\\nWF-LESSON: observation")')
        config = admin / "config"
        before = config.read_bytes()
        for path in (config, admin / "index", admin / "missing/log"):
            os.environ["WF_LESSONS"] = str(path)
            result = self.command("research", "task")
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertIn("Git metadata", result.stderr)
        self.assertEqual(config.read_bytes(), before)
        self.assertFalse((admin / "missing").exists())
        self.assertFalse((admin / "index").exists())
        self.assertFalse((self.home / "invocations").exists())

    def test_case_aliases_of_exclusions(self):
        self.repository()
        if not (self.root / ".GIT").exists():
            self.skipTest("requires case-insensitive filesystem")
        self.agent('sys.exit("unexpected agent")')
        (self.root / "notes.md").touch()
        (self.root / ".RUNS").mkdir()
        (self.root / ".RUNS/private").touch()
        os.environ["WF_LESSONS"] = str(self.home / "PROJECT/NOTES.md")
        for name in ("notes.md", ".RUNS/private"):
            result = self.command("review", "--untracked", name)
            self.assertEqual(result.returncode, 2)
            self.assertIn("unsafe selection", result.stderr)
        self.assertFalse((self.home / "invocations").exists())

    def test_empty_build_and_new_source(self):
        self.repository()
        self.agent(LIVE)
        for custom in (False, True):
            if custom:
                os.environ["WF_LESSONS"] = "observations.md"
            for workflow in ("review", "build"):
                result = self.command(workflow, *(["task"] if workflow == "build" else []))
                self.assertEqual(result.returncode, 2)
                self.assertIn("empty scope", result.stderr)
                self.assertFalse(list(self.latest(workflow).glob("iter_1/prompts/*retry*")))
        os.environ["EDIT"] = "1"
        result = self.command("build", "real edit")
        self.assertEqual(result.returncode, 0, result.stderr)
        step = self.latest("build") / "iter_1"
        for role in ("simplicity", "correctness", "factual_validity", "materiality"):
            body = (step / f"prompts/{role}.md").read_text()
            self.assertIn('[".runs", "observations.md"]', body)
            self.assertIn("real edit", body)

    def test_detached_git_overrides_leave_original_index_untouched(self):
        self.repository()
        self.agent(LIVE)
        index = self.root / ".git/index"
        before = index.read_bytes()
        os.environ.update(GIT_DIR=str(index.parent), EDIT="1")
        result = self.command("build", "task", "--worktree", "--verify",
                              "echo detached > tracked && git add tracked")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(index.read_bytes(), before)
        del os.environ["GIT_DIR"]
        checkout = self.latest("build") / "worktree"
        self.assertEqual(self.git("show", ":tracked", cwd=checkout), b"detached\n")

    def test_nested_detached_lesson_excluded(self):
        self.repository()
        sub = self.root / "sub"
        sub.mkdir()
        (sub / "notes.md").write_text("original")
        self.git("add", "sub/notes.md")
        self.git("commit", "-qm", "notes")
        os.environ["WF_LESSONS"] = "notes.md"
        self.agent(LIVE)
        result = self.command("build", "task", "--worktree", "--verify",
                              "echo changed > notes.md", cwd=sub)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("empty scope", result.stderr)
        step = self.latest("build", sub) / "iter_1"
        self.assertEqual(json.loads((step / "run_meta.json").read_text())["exclusions"], ["notes.md"])
        self.assertIn('Exclusions relative to cwd: ["notes.md"]',
                      (step / "prompts/producer.md").read_text())
        self.assertEqual((step.parent / "worktree/sub/notes.md").read_text(), "changed\n")
        self.assertEqual((sub / "notes.md").read_text(), "original")

    def test_changed_lesson_stops_dispatch_and_append(self):
        self.repository()
        self.agent('print("summary")')
        os.environ["WF_LESSONS"] = "notes.md"
        notes = self.root / "notes.md"
        generated = self.root / "generated.md"
        for command in ("mv notes.md generated.md && touch notes.md", "ln notes.md generated.md",
                        "mv notes.md generated.md && touch notes.md && exit 1"):
            notes.write_text("original")
            result = self.command("build", "task", "--verify", command)
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertIn("lesson target changed", result.stderr)
            self.assertEqual(generated.read_text(), "original")
            self.assertEqual(notes.read_text(), "original" if command.startswith("ln") else "")
            self.assertEqual(len((self.home / "invocations").read_text().splitlines()), 1)
            (self.home / "invocations").unlink()
            generated.unlink()

    def test_detached_cwd_and_missing_subdirectory(self):
        self.repository()
        self.agent(LIVE)
        sub = self.root / "sub"
        sub.mkdir()
        index = self.home / "alternate"
        index.write_text("untouched")
        os.environ.update(GIT_INDEX_FILE=str(index), EDIT="1", CHECK="1")
        args = ("build", "task", "--worktree", "--verify-cmd", "touch generated")
        result = self.command(*args, cwd=sub)
        checkout = self.latest("build", sub) / "worktree"
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn(str(checkout / "sub"), result.stderr)
        self.assertTrue(checkout.exists())
        self.assertFalse((checkout / "sub").exists())
        self.assertFalse((self.home / "invocations").exists())
        self.assertEqual([p.name for p in sub.iterdir()], [".runs"])
        del os.environ["GIT_INDEX_FILE"]
        (sub / "committed").touch()
        self.git("add", "sub/committed")
        self.git("commit", "-qm", "sub")
        os.environ["GIT_INDEX_FILE"] = str(index)
        result = self.command(*args, cwd=sub)
        self.assertEqual(result.returncode, 0, result.stderr)
        dest = self.latest("build", sub) / "worktree/sub"
        self.assertTrue((dest / "generated").is_file())
        for line in (self.home / "invocations").read_text().splitlines():
            self.assertIn(str(dest), line)
        self.assertFalse((sub / "source").exists())
        self.assertEqual(index.read_text(), "untouched")

    def test_literal_selection_before_first_commit(self):
        self.git("init", "-q")
        self.agent('''
assert '["b[*]", "--"]' in body and "private marker" not in body
print(json.dumps(answer()))
''')
        for name in ("b[*]", "--", "ignored", "tracked", "log"):
            (self.root / name).write_text("private marker")
        self.git("add", "tracked")
        (self.root / ".gitignore").write_text("ignored\n")
        (self.root / "link").symlink_to("b[*]")
        (self.root / "parent").symlink_to(".")
        (self.root / "hard").hardlink_to(self.root / "tracked")
        os.environ["WF_LESSONS"] = "log"
        for bad in ("b[*]/", "missing", "tracked", "ignored", "log", "link", "hard", "parent/b[*]", ".",
                    "..", "a/../b[*]", "/absolute", ".runs/lessons.md"):
            result = self.command("review", "--untracked", "b[*]", "--untracked", bad)
            self.assertEqual(result.returncode, 2, bad)
        self.assertFalse((self.home / "invocations").exists())
        result = self.command("review", "--untracked", "b[*]", "--untracked=--")
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_pr_no_fallback_and_terminal_refuter_scope(self):
        os.environ["WF_LESSONS"] = "notes.md"
        self.agent('''
assert "through gh" in body and "No local fallback" in body
assert "Exclusions relative to cwd: []" in body and "notes.md" not in body
assert "staged and unstaged" not in body
print(json.dumps(answer(scope="unavailable" if refuting else "inspected")))
''')
        for target in ("42", "https://github.com/example/project/pull/42"):
            result = self.command("review", "--pr", target)
            self.assertEqual(result.returncode, 2)
            self.assertIn("unavailable scope", result.stderr)
            self.assertFalse(list(self.latest("review").glob("iter_1/prompts/*retry*")))

    def test_unsafe_log_and_runs(self):
        self.repository()
        self.agent('print("doc")')
        (self.root / "link").symlink_to("tracked")
        (self.root / "hard").hardlink_to(self.root / "tracked")
        for name in ("link", "hard", ".git/index", ".git", "tracked"):
            os.environ["WF_LESSONS"] = name
            self.assertEqual(self.command("research", "task").returncode, 2)
        self.assertFalse((self.home / "invocations").exists())

    def test_detached_symlink_redirection_stops_verification(self):
        self.repository()
        sub = self.root / "sub"
        sub.mkdir()
        (sub / "committed").touch()
        self.git("add", "sub/committed")
        self.git("commit", "-qm", "sub")
        self.agent('''
cwd = Path.cwd()
cwd.rename(cwd.with_name("moved"))
cwd.symlink_to(Path.home())
print("summary")
''')
        result = self.command("build", "task", "--worktree", "--verify", "touch unexpected", cwd=sub)
        self.assertEqual(result.returncode, 2)
        self.assertIn(str(self.latest("build", sub) / "worktree/sub"), result.stderr)
        self.assertFalse((self.home / "unexpected").exists())
        self.assertEqual(len((self.home / "invocations").read_text().splitlines()), 1)
