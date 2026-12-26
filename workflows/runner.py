"""One fresh process per response, with one format retry for read-only jobs."""

import json
import os
import signal
import subprocess
import sys
import time
from contextlib import suppress

from .configs import REFUTER_DECISIONS, REFUTERS, SCHEMAS
from .decisions import check_findings, check_refutation
from .herdr import herdr


def unique_object(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate JSON key")
    return obj


def report(text, role, merged, code, criteria=()):
    data = json.loads(text, object_pairs_hook=unique_object)
    if isinstance(data, dict) and data.get("scope") in ("empty", "unavailable"):
        raise RuntimeError(f"{role} reported {data['scope']} scope")
    if not isinstance(data, dict) or data.get("lens") != role:
        raise ValueError(f"expected a JSON report from {role}")
    lesson = data.pop("lesson", "")
    if not isinstance(lesson, str):
        raise TypeError("expected a lesson string")
    if (code or "scope" in data) and data.get("scope") != "inspected":
        raise ValueError("expected inspected, empty or unavailable scope")
    arrays = {"decisions", "criteria"} if role in REFUTERS else {"comments"}
    if data.keys() - {"scope", "lens"} != arrays or not all(isinstance(data[k], list) for k in arrays):
        raise ValueError(f"expected arrays for {', '.join(sorted(arrays))}")
    if role in REFUTERS:
        check_refutation(data, role, merged, criteria)
        return data, data, lesson
    return data, check_findings(data["comments"], role), lesson


def mock(run, role, merged):
    if role == "producer":
        return "\n<!-- PHASES.md -->\n".join(f"# Mock {name}" for name in run.wf.outputs) or "Mock edits"
    data = {"scope": "inspected", "lens": role, "lesson": ""}
    if role in REFUTERS:
        data["criteria"] = [{"id": k, "status": "MET", "evidence": "Mock check"} for k in run.criteria]
        data["decisions"] = []
        for i, c in enumerate(merged):
            duplicate = role == "materiality" and i > 0
            fixed = role == "factual_validity" and run.meta["iteration"] > 1
            decision = "DUPLICATE" if duplicate else "CONFIRMED"
            data["decisions"].append({
                "lens": c["lens"], "id": c["id"], "decision": "REFUTED" if fixed else decision,
                "reason": "Same root cause" if duplicate else "Checked mock regression",
                "evidence": "Sample now succeeds" if fixed else "Mock trace",
                "duplicate_of": {"lens": merged[0]["lens"], "id": merged[0]["id"]} if duplicate else None,
            })
    else:
        issue = {"id": "1", "category": "correctness", "location": "example", "severity": "blocker",
                 "claim": "Mock failure", "suggested_fix": "Repair",
                 "evidence": {"type": "demonstrated", "trigger": "sample input", "expected": "success",
                              "observed": "failure", "reproduction": ""}}
        data["comments"] = [issue] if run.meta["iteration"] == 1 else []
    return json.dumps(data)


def agent(run, role, body, merged=()):
    names = run.wf.outputs
    producer = role == "producer"
    writable = producer and not names
    body = run.rules["Every agent"] + body
    for suffix in ("", "_retry"):
        run.check_cancelled()
        run.check_workspace()
        stem = role + suffix
        path = run.step / "prompts" / f"{stem}.md"
        path.write_text(body, encoding="utf-8")
        output = run.step / f"{stem}.response"
        stdout = run.step / f"{stem}.stdout"
        if os.path.lexists(output) or os.path.lexists(stdout):
            raise RuntimeError(f"attempt output already exists for {stem}")
        if run.args.dry_run:
            output.write_text(mock(run, role, merged), encoding="utf-8")
        else:
            invoke(run, role, path, output, stdout, writable)
        run.check_cancelled()
        source = stdout if run.args.agent_cmd and not os.path.lexists(output) else output
        try:
            if source.is_symlink() or not source.is_file():
                raise ValueError("expected a regular response file")
            text = source.read_text(encoding="utf-8")
            if producer:
                value, marker, lesson = text.rstrip().rpartition("\nWF-LESSON:")
                if not marker:
                    value, lesson = text, ""
                if not value.strip() or value.startswith("WF-LESSON:") or "\n" in lesson or "\nWF-LESSON:" in value:
                    raise ValueError("empty producer response or invalid lesson")
                parts = value.split("\n<!-- PHASES.md -->\n") if len(names) > 1 else [value]
                if names and (len(parts) != len(names) or not all(p.strip() for p in parts)):
                    raise ValueError("expected two documents separated by the PHASES.md marker")
                files = dict(zip(names, parts)) or {"producer.md": value}
            else:
                data, value, lesson = report(text, role, merged, not names, run.criteria)
                filename = f"refuter_{role}.json" if role in REFUTERS else f"comments_{role}.json"
                files = {filename: json.dumps(data, indent=2) + "\n"}
        except (ValueError, TypeError) as error:
            run.note(role, "Invalid response. Check the required format.")
            if writable or suffix:
                raise RuntimeError(f"invalid {role}: {error}") from error
            body += f"\nOutput validation failed ({error}). Follow the required format exactly.\n"
            continue
        run.check_cancelled()
        for name, content in files.items():
            (run.step / name).write_text(content, encoding="utf-8")
        run.note(role, lesson)
        return value


def snapshot(deadline):
    # run() and the Popen context manager can wait indefinitely after a timeout.
    ps = subprocess.Popen(["ps", "-A", "-o", "pid=,stat="], stdout=subprocess.PIPE,
                          env={"PATH": os.defpath}, start_new_session=True)
    try:
        output, _ = ps.communicate(timeout=max(0, deadline - time.monotonic()))
    except BaseException:
        if ps.stdout:
            ps.stdout.close()
        ps.kill()
        try:
            ps.wait(timeout=max(0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired as error:
            raise RuntimeError(f"could not reap ps PID {ps.pid}: {error}") from error
        raise
    if ps.returncode:
        raise RuntimeError(f"ps exited with {ps.returncode}")
    return output


def stop_local(proc, *, native, cancel=None, verify=False):
    """Stop a private session and return any live PIDs observed during cleanup."""
    deadline = time.monotonic() + 2
    if os.name != "posix":
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=deadline - time.monotonic())
        return set()

    seen, errors = set(), {}

    def check_deadline():
        if time.monotonic() >= deadline:
            raise RuntimeError(f"cleanup timed out checking PIDs {sorted(seen)}, group errors {errors}")

    def kill(group):
        try:
            os.killpg(group, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except OSError as error:
            errors[group] = str(error)
            if cancel:
                cancel(RuntimeError(f"could not stop group {group} in session {proc.pid}: {error}"))

    if native and proc.poll() is None:
        with suppress(OSError, subprocess.TimeoutExpired):
            proc.send_signal(signal.SIGINT)
            proc.wait(timeout=.25)
    # Only an unreaped leader reserves the original group number. After
    # reaping, require a live session member even for the original group.
    if proc.poll() is None:
        kill(proc.pid)
        if errors:
            with suppress(OSError):
                proc.kill()
    try:
        # A worker can create a new group and exit during enumeration.
        empty = 0
        while empty < 2:
            check_deadline()
            empty += 1
            groups = set()
            processes = dict(row.split() for row in snapshot(deadline).splitlines())
            # A reaped PID visible again may even lead a new, same-numbered session.
            if proc.returncode is not None and str(proc.pid).encode() in processes:
                break
            for pid, state in processes.items():
                check_deadline()
                if state.startswith(b"Z"):
                    continue
                pid = int(pid)
                with suppress(ProcessLookupError):
                    if os.getsid(pid) != proc.pid:
                        continue
                    # Even a worker gone by the next lookup invalidates verification.
                    if verify and not seen:
                        cancel(RuntimeError(f"verification may be incomplete: live PID {pid} "
                                            f"in session {proc.pid} after shell exit"))
                    seen.add(pid)
                    empty = 0
                    group = os.getpgid(pid)
                    if group > 0 and group not in groups and os.getsid(pid) == proc.pid:
                        groups.add(group)
                        kill(group)
        check_deadline()
    finally:
        proc.wait(timeout=max(0, deadline - time.monotonic()))
    if errors:
        raise RuntimeError(f"could not stop process groups: {errors}")
    return seen


def local_process(run, role, command, *, stdout, log=None, **kwargs):
    """Wait without a runtime limit. Only cancellation and cleanup are timed."""
    verify = role == "verify"
    run.check_cancelled()
    try:
        proc = subprocess.Popen(command, cwd=run.cwd, start_new_session=os.name == "posix",
                                shell=verify, stdout=stdout, **kwargs)
    except OSError as error:
        raise RuntimeError(f"cannot launch {role} {command!r} in {run.cwd}: {error}") from error
    try:
        while proc.poll() is None:
            run.check_cancelled()
            time.sleep(.05)
        if verify:
            return os.fstat(stdout.fileno())
        if proc.returncode:
            message = f"{role} exited with {proc.returncode} (see {log})"
            error = RuntimeError(message)
            run.cancel(error)
            with suppress(OSError), log.open("rb") as stream:
                stream.seek(max(0, log.stat().st_size - 1500))
                error.args = (f"{message}: {stream.read(1500).decode(errors='replace')}",)
    except BaseException as error:
        run.cancel(error)
    finally:
        try:
            stop_local(proc, native=not verify and run.args.agent_cmd is None,
                       cancel=run.cancel, verify=verify)
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
            message = f"unresolved {role} cleanup for PID/session {proc.pid}: {error}"
            primary = run.cancel(RuntimeError(message))
            run.unresolved.append({"role": role, "pid": proc.pid, "reason": str(error)})
            if not primary:
                print(f"wf: {message}", file=sys.stderr)
        if verify and proc.returncode is not None:
            run.meta["verify_exit"] = proc.returncode
        run.check_cancelled()


def output_schema(role, output):
    """Specialize a fresh copy for each refuter, including format retries."""
    if role not in REFUTERS:
        return SCHEMAS / "reviewer.json"
    schema = json.loads((SCHEMAS / "refuter.json").read_text(encoding="utf-8"))
    fields = schema["properties"]
    fields["lens"]["enum"] = [role]
    row = fields["decisions"]["items"]["properties"]
    row["decision"]["enum"] = REFUTER_DECISIONS[role]
    if "DUPLICATE" not in REFUTER_DECISIONS[role]:
        row["duplicate_of"] = {"type": "null"}
    path = output.with_suffix(".schema.json")
    with path.open("x", encoding="utf-8") as stream:
        json.dump(schema, stream, indent=2)
    return path


def invoke(run, role, prompt, output, stdout, writable):
    env = {"WF_ROLE": role, "WF_OUTPUT": str(output), "WF_PROMPT": str(prompt)}
    log = run.step / f"{prompt.stem}.stderr.log"
    argv = run.args.agent_cmd
    if argv is None:
        argv = ["codex", "--no-daemon", "exec", "--ephemeral", "--no-read-memories",
                "--no-subagents", "--skip-git-repo-check", "--sandbox",
                "workspace-write" if writable else "read-only", "-o", str(output)]
        if role != "producer":
            argv.extend(["--output-schema", str(output_schema(role, output))])
        argv.append("-")
    run.check_cancelled()
    if run.args.runner == "herdr":
        return herdr(run, role, argv, env, stdout, log)
    with (
        prompt.open("rb") as stdin,
        stdout.open("xb") as out,
        log.open("wb") as err,
    ):
        local_process(run, role, argv, stdin=stdin, stdout=out, stderr=err, log=log,
                      env={**os.environ, **env})
