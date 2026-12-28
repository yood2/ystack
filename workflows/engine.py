"""Coordinate attempts and persist their results."""

import json
import os
import signal
import socket
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, suppress
from datetime import date, datetime, timezone
from pathlib import Path
from threading import Lock, current_thread, main_thread
from urllib.parse import quote

from .configs import PROMPTS, REFUTER_DECISIONS, REFUTERS
from .decisions import CATEGORIES, assess, carry_forward, outstanding, revision
from .runner import agent, local_process


def save(path, value):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def prompt(name):
    return (PROMPTS / f"{name}.md").read_text(encoding="utf-8")


def git(cwd, *args):
    env = {k: v for k, v in os.environ.items() if not (k.startswith("GIT_") and k.endswith("_PATHSPECS"))}
    result = subprocess.run(["git", *args], cwd=cwd, env=env, capture_output=True, check=False)
    if result.returncode:
        raise RuntimeError(result.stderr.decode(errors="replace"))
    return os.fsdecode(result.stdout).removesuffix("\n")


def relative_path(path, root):
    """Recognize alternate spellings of existing files and directories."""
    prefix = Path(*path.parts[:len(root.parts)])
    if prefix == root or (prefix.exists() and root.exists() and prefix.samefile(root)):
        return path.relative_to(prefix)
    return None


def check_log(root, log, index):
    if (log.resolve() != log or ".git" in str(log).casefold().split("/")
            or log.exists() and (not log.is_file() or log.stat().st_nlink != 1)):
        raise ValueError(f"unsafe lessons path: {log}")
    protected = [root / index] if index else []
    redirected = "WF_LESSONS" in os.environ and any((p / ".git").exists() for p in (root, *root.parents))
    if redirected or "GIT_DIR" in os.environ or "GIT_COMMON_DIR" in os.environ:
        paths = git(root, "rev-parse", "--path-format=absolute", "--git-dir",
                    "--git-common-dir", "--git-path", "index").split("\n")
        if len(paths) != 3:
            raise ValueError("cannot identify Git metadata")
        protected.extend(map(Path, paths))
    for path in protected:
        path = path.resolve()
        if (relative_path(log, path) is not None
                or Path(str(log).casefold()).is_relative_to(str(path).casefold())):
            raise ValueError(f"lessons cannot use Git metadata: {log}")
    # Ask Git only about a redirected lesson file. Its path may have
    # tracked descendants even after a staged directory deletion.
    if redirected and (rel := relative_path(log, root)) is not None:
        tree = ["--with-tree=HEAD"] if git(root, "rev-parse", "--revs-only", "HEAD") else []
        tracked = git(root, "ls-files", "-z", *tree, "--", f":(icase,literal){rel}")
        for name in tracked.split("\0")[:-1]:
            if len(Path(name).parts) > len(rel.parts):
                raise ValueError(f"lesson path covers a tracked directory: {log}")
            if log.exists() and (root / name).exists() and log.samefile(root / name):
                return root / name
    return log


class Run:
    git_overrides = ("GIT_DIR", "GIT_COMMON_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE")

    def __init__(self, wf, args):
        self.wf, self.args = wf, args
        sections = ("\n" + prompt("review")).split("\n## ")[1:]
        self.rules = dict(section.split("\n", 1) for section in sections)
        for name in ("Every agent", "Review", "Code", "Document", "Reviewer", "Refuter", "Producer lesson",
                     "Acceptance criteria"):
            if not self.rules.get(name, "").strip():
                raise ValueError(f"review.md needs a '## {name}' section")
        if wf.producer:
            self.instructions, defaults = prompt(wf.name).split("\n## Acceptance criteria\n", 1)
        else:
            defaults = self.rules["Acceptance criteria"]
        items = [line.strip() for line in defaults.splitlines() if line.strip()] + args.criterion
        if not items:
            raise ValueError("missing mandatory acceptance criteria")
        self.criteria = {f"C{i}": item for i, item in enumerate(items, 1)}
        self.root = self.cwd = Path.cwd()
        self.failures = []
        self.wakeup = None
        self.blocked = set()
        self.lock = Lock()
        self.saved_env = {}
        self.unresolved = []
        self.started = time.monotonic()
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        self.directory = self.root / ".runs" / f"{wf.name}-{stamp}"
        self.step = self.log = None
        self.meta = {"workflow": wf.name, "directory": str(self.directory), "iteration": 0,
                     "runner": "mock" if args.dry_run else args.runner,
                     "max_iters": wf.max_iters, "verify_cmd": wf.verify_cmd}

    def execute(self, task):
        if self.directory.parent.is_symlink():
            raise ValueError(".runs cannot be a symlink")
        self.directory.mkdir(parents=True, mode=0o700)
        self.state("working")
        print(f"Running {self.wf.name} in {self.directory}", flush=True)
        with self.jobs():
            try:
                scope = self.setup()
                self.check_cancelled()
                intent = f"## Original intent\n{task or 'Assess the selected scope against its stated purpose.'}"
                save(self.directory / "criteria.json", self.criteria)
                intent += "\n\n## Mandatory acceptance criteria\n" + json.dumps(self.criteria)
                status = self.loop(intent if self.wf.outputs else f"{intent}\n\n{scope}")
                self.check_cancelled()
                self.record(status)
            except BaseException as error:
                self.cancel(error)
                if self.unresolved:
                    self.meta["unresolved"] = self.unresolved
                    with suppress(OSError, RuntimeError):
                        kind = "local" if "pid" in self.unresolved[0] else "Herdr"
                        self.note("cleanup", f"Unresolved {kind} cleanup. Check run_meta.json.")
            try:
                self.state("done")
            except BaseException as error:
                self.cancel(error)
            try:
                os.environ.update(self.saved_env)
                if self.log:
                    self.log.close()
                self.check_cancelled()
                self.say(f"{self.meta['status']} · {self.step}")
                self.check_cancelled()
            except BaseException as error:
                self.cancel(error)
                self.record("error", error=str(self.failures[0]) or "interrupted")
        return self.meta

    def loop(self, intent):
        wf = self.wf
        feedback, last_review, previous = "", {}, None
        for n in range(1, wf.max_iters + 1):
            self.check_cancelled()
            self.step = self.directory / f"iter_{n}"
            (self.step / "prompts").mkdir(parents=True)
            for key in ("verify_exit", "verdict", "finding_count"):
                self.meta.pop(key, None)
            self.record("running", iteration=n)
            document = self.produce(intent, feedback) if wf.producer else ""
            failure = self.verify() if wf.verify_cmd and not self.args.dry_run else None
            self.check_cancelled()
            if failure:
                result = {"verdict": "REVISE", "reason": "Verification failed. See verify.log.",
                          "comments": [], "criteria": []}
                if last_review:
                    result["awaiting_reassessment"] = last_review
            elif wf.reviewers:
                result = self.review(intent + document, last_review.get("comments", []))
            else:
                result = {"verdict": None, "reason": "Unchecked research.", "comments": [], "criteria": []}

            if result["verdict"] == "ESCALATE":
                result["stop_cause"] = "unresolved"
            elif result["verdict"] == "REVISE" and wf.producer:
                pending = failure or outstanding(result)
                stalled = previous == pending
                if stalled or n == wf.max_iters:
                    why = "No progress on consecutive attempts" if stalled else "Iteration limit reached"
                    result.update(verdict="ESCALATE", reason=f"{why}. {result['reason']}",
                                  stop_cause="stalled" if stalled else "iteration_limit")
                previous = pending
            self.check_cancelled()
            save(self.step / "accepted.json", result)
            self.check_cancelled()
            verdict = result["verdict"]
            self.meta.update(verdict=verdict, finding_count=len(result["comments"]))
            self.say(f"{verdict or 'Unchecked'} · {result['reason']}")
            if verdict in ("PASS", None):
                if wf.outputs and not self.args.dry_run:
                    self.publish()
                return "passed" if verdict else "completed"
            if verdict == "ESCALATE":
                return "escalated"
            if not wf.producer:
                return "revise"
            if failure:
                code, output = failure
                feedback = f"Verification failure: {wf.verify_cmd} (exit {code})\n{output.decode(errors='replace')}"
            else:
                fixes, open_issues = revision(result)
                last_review = {"source": str(self.step / "accepted.json"),
                               "comments": open_issues, "criteria": fixes["unmet"]}
                feedback = document + "\n## Surviving issues and unmet criteria\n" + json.dumps(fixes)
            self.record("verify_failed" if failure else "revise")

    def produce(self, intent, feedback):
        self.say("producing artifact")
        files = f"Requested files: {', '.join(self.wf.outputs)}" if self.wf.outputs else ""
        body = "\n".join((files, self.instructions, self.rules["Producer lesson"], intent, feedback))
        artifact = agent(self, "producer", body)
        return f"\n## Artifact\n{artifact}\n" if self.wf.outputs else ""

    def verify(self):
        self.check_cancelled()
        command = self.wf.verify_cmd
        self.say(f"verifying with {command}")
        self.check_workspace()
        partial = self.step / "verify.log.partial"
        final = self.step / "verify.log"

        def create(path, flags):
            return os.open(path, flags | os.O_APPEND, 0o600)

        def validate():
            info = partial.lstat()
            if (partial.resolve() != partial or info.st_nlink != 1 or not os.path.samestat(before, info)
                    or info.st_size != before.st_size or info.st_mtime_ns != before.st_mtime_ns
                    or info.st_ctime_ns != before.st_ctime_ns):
                raise RuntimeError(f"verification capture changed: {partial}")

        with open(partial, "xb", opener=create) as capture:
            before = local_process(self, "verify", command, stdout=capture, stderr=subprocess.STDOUT)
            if os.name == "posix":
                import fcntl
                if not fcntl.fcntl(capture, fcntl.F_GETFL) & os.O_APPEND:
                    raise RuntimeError(f"verification capture lost append mode: {partial}")
            os.fsync(capture.fileno())
        validate()
        self.check_cancelled()
        code = self.meta["verify_exit"]
        if code:
            output = partial.read_bytes()
            if len(output) != before.st_size:
                raise RuntimeError(f"incomplete verification capture: {partial}")
            validate()
        if os.path.lexists(final):
            raise RuntimeError(f"verification log already exists: {final}")
        self.check_cancelled()
        partial.rename(final)
        if code:
            self.note("verify", f"Verification exited with {code}. See verify.log.")
            return code, output

    def parallel(self, roles, invoke):
        def worker(role):
            try:
                self.check_cancelled()
                return invoke(role)
            except BaseException as error:
                self.cancel(error)

        results = []
        with ThreadPoolExecutor() as pool:
            try:
                results.extend(pool.map(worker, roles))
            except BaseException as error:
                # Submission can fail with work already queued. Cancel before joining.
                self.cancel(error)
        self.check_cancelled()
        return results

    def review(self, context, open_issues):
        rules = self.rules
        shared = rules["Review"] + rules["Document" if self.wf.outputs else "Code"]

        def check(lens):
            instructions = rules["Reviewer"].replace("$categories", json.dumps(CATEGORIES))
            body = shared + instructions.replace("$lens", lens) + prompt(f"lenses/{lens}")
            return agent(self, lens, body + "\n" + context)

        self.say("reviewing with " + ", ".join(self.wf.reviewers))
        batches = self.parallel(self.wf.reviewers, check)
        merged = [item for batch in batches for item in batch]
        carry_forward(merged, open_issues)
        save(self.step / "merged.json", merged)

        def refute(lens):
            instructions = rules["Refuter"].replace("$decisions", json.dumps(REFUTER_DECISIONS[lens]))
            body = shared + instructions.replace("$lens", lens) + prompt(f"lenses/{lens}")
            body += "\n" + prompt(f"lenses/{self.wf.domain_lens}")
            return agent(self, lens, f"{body}\n{context}\n## Candidate findings\n{json.dumps(merged)}", merged)

        self.say(f"checking {len(merged)} candidates with " + ", ".join(REFUTERS))
        reports = self.parallel(REFUTERS, refute)
        result, audit = assess(merged, reports)
        save(self.step / "refuter.json", {"decisions": audit, "criteria": result["criteria"]})
        return result

    def publish(self):
        names = self.wf.outputs
        completed = []
        current = None
        if any(os.path.lexists(self.root / name) for name in names):
            print(f"Existing destination. Nothing published. Saved set in {self.step}", file=sys.stderr)
            return
        try:
            for name in names:
                text = (self.step / name).read_text(encoding="utf-8")
                self.check_cancelled()
                current = name
                with (self.root / name).open("x", encoding="utf-8") as output:
                    output.write(text)
                completed.append(name)
                self.check_cancelled()
        except (OSError, KeyboardInterrupt) as error:
            pending = names[len(completed):]
            if current not in pending or isinstance(error, FileExistsError):
                current = None
            inventory = {"completed": completed, "possibly_incomplete": current,
                             "unpublished": [name for name in pending if name != current]}
            print(f"Publication stopped. {inventory}. Complete saved set in {self.step}", file=sys.stderr)
            self.meta["publication"] = inventory
            with suppress(OSError):
                save(self.step / "publication.json", inventory)
            raise

    def state(self, state):
        if self.args.runner == "herdr" or os.getenv("HC_TERMINAL_ID"):
            print(f"\x1b]7501;state={state}:app={self.wf.name}\x1b\\", end="", flush=True)

    def say(self, message):
        print(f"[iter {self.meta['iteration']}/{self.wf.max_iters}] {message}", flush=True)

    def record(self, status, **extra):
        self.meta.update(status=status, elapsed_seconds=round(time.monotonic() - self.started, 3), **extra)
        for folder in (self.directory, self.step):
            if folder:
                try:
                    save(folder / "run_meta.json", self.meta)
                except OSError as error:
                    print(f"wf: failed to save {folder}/run_meta.json: {error}", file=sys.stderr)
                    if status != "error":
                        raise RuntimeError("failed to save workflow metadata") from error

    def note(self, role, message):
        if self.log and message.strip():
            self.check_log_identity()
            link = quote(os.path.relpath(self.step, Path(self.log.name).parent))
            text = " ".join(message.split())[:600].replace("`", "'")
            self.log.write(f"- [ ] {date.today()} · [{role}]({link}/) · `{text}`\n".encode())

    def cancel(self, error=None):
        """Record the first failure, including a SIGINT pending at a cancellation check."""
        if self.failures:
            return False
        # A worker can fail after SIGINT delivery but before the main thread
        # runs its handler. Peek so concurrent failures see the same signal.
        if self.wakeup and not isinstance(error, KeyboardInterrupt):
            with suppress(BlockingIOError):
                if signal.SIGINT in self.wakeup.recv(4096, socket.MSG_PEEK):
                    self.failures.append(KeyboardInterrupt())
                    return False
        if error is None:
            return False
        self.failures.append(error)
        return self.failures[0] is error

    def check_cancelled(self):
        self.cancel()
        if self.failures:
            raise self.failures[0]

    @contextmanager
    def jobs(self):
        """Defer Ctrl-C through acquisition, worker joins and final reporting."""
        if current_thread() is not main_thread():
            yield
            self.check_cancelled()
            return
        reader, writer = socket.socketpair()
        with reader, writer:
            reader.setblocking(False)
            writer.setblocking(False)
            previous = signal.signal(signal.SIGINT, lambda *_: self.cancel(KeyboardInterrupt()))
            try:
                old_fd = signal.set_wakeup_fd(writer.fileno())
                self.wakeup = reader
                yield
            except BaseException as error:
                self.cancel(error)
            finally:
                if self.wakeup:
                    signal.set_wakeup_fd(old_fd)
                    self.wakeup = None
                signal.signal(signal.SIGINT, previous)
        self.check_cancelled()

    def check_log_identity(self):
        path = Path(self.log.name)
        info = os.fstat(self.log.fileno())
        if info.st_nlink != 1 or path.resolve() != path or not os.path.samestat(info, path.lstat()):
            raise RuntimeError(f"lesson target changed: {path}")

    def check_workspace(self):
        if self.log:
            self.check_log_identity()
        if not self.args.worktree or self.args.dry_run:
            return
        with suppress(RuntimeError, OSError):
            if (self.cwd.is_dir() and self.cwd.resolve() == self.cwd
                    and Path(git(self.cwd, "rev-parse", "--show-toplevel")) == self.checkout):
                return
        raise RuntimeError(f"expected directory {self.cwd} in retained checkout {self.checkout}")

    def setup(self):
        args = self.args
        excluded = []
        if not args.dry_run:
            # Auto-reaping can make Popen report zero for a failed check.
            if os.name == "posix" and signal.getsignal(signal.SIGCHLD) == signal.SIG_IGN:
                raise RuntimeError("SIGCHLD is ignored. Cannot collect reliable child exit status.")
            log = self.root / Path(os.getenv("WF_LESSONS", ".runs/lessons.md")).expanduser()
            log = check_log(self.root, log, os.getenv("GIT_INDEX_FILE"))
            private = [self.directory.parent, log]
            if args.worktree:
                self.saved_env = {key: os.environ[key] for key in self.git_overrides if key in os.environ}
                for key in self.saved_env:
                    del os.environ[key]
                top = Path(git(self.root, "rev-parse", "--show-toplevel"))
                self.checkout = self.directory / "worktree"
                self.check_cancelled()
                git(self.root, "worktree", "add", "--detach", str(self.checkout), "HEAD")
                self.cwd = self.checkout / self.root.relative_to(top)
                print(f"Retained checkout {self.checkout}", flush=True)
                self.check_workspace()
                if (relative := relative_path(log, top)) is not None:
                    private.append(self.checkout / relative)
            if not args.pr:
                excluded = [str(rel) for p in private if (rel := relative_path(p, self.cwd)) is not None]
        target = self.target(excluded)
        if not args.dry_run:
            self.check_cancelled()
            log.parent.mkdir(parents=True, exist_ok=True)
            self.log = log.open("ab", buffering=0)
        self.meta.update(target=target, cwd=str(self.cwd), exclusions=excluded)
        return f"{target}\nWorking directory: {self.cwd}\nExclusions relative to cwd: {json.dumps(excluded)}"

    def target(self, excluded):
        args = self.args
        if self.wf.outputs:
            return "Supplied document"
        if args.pr:
            return f"Inspect only PR {args.pr} through gh. Use its description as intent. No local fallback."
        if args.untracked:
            names = []
            for raw in args.untracked:
                path = Path(raw)
                file = self.root / path
                if (raw.endswith("/") or path.is_absolute() or ".." in path.parts or not path.name
                        or any(relative_path(file, self.cwd / p) is not None for p in excluded)):
                    raise ValueError(f"unsafe selection: {raw}")
                if not args.dry_run and (
                    file.resolve() != file or not file.is_file() or file.stat().st_nlink != 1
                    or git(self.cwd, "--literal-pathspecs", "ls-files", "-z", "--others", "--exclude-standard", "--", str(path))
                    != str(path) + "\0"
                ):
                    raise ValueError(f"expected an untracked, nonignored regular file: {raw}")
                names.append(str(path))
            return "Inspect only these untracked files: " + json.dumps(names)
        target = "Inspect staged and unstaged tracked changes separately under cwd."
        if self.wf.producer:
            target += " Include new files and verification-generated edits in the current checkout."
        return target
