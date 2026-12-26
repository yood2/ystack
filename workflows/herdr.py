"""Bound individual hc calls. Only a matching attempt label authorizes cleanup."""

import json
import subprocess
import sys
import time
import uuid

LAUNCH_TIMEOUT = CLEANUP_TIMEOUT = 10


def hc(*args, run=None, deadline=None):
    end = deadline or time.monotonic() + LAUNCH_TIMEOUT
    if run:
        run.check_cancelled()
    with subprocess.Popen(["hc", *args], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE) as proc:
        try:
            while time.monotonic() < end:
                if run:
                    run.check_cancelled()
                try:
                    out, err = proc.communicate(timeout=.1)
                    break
                except subprocess.TimeoutExpired:
                    continue
            else:
                raise RuntimeError(f"hc {args[0]} timed out")
        finally:
            if proc.poll() is None:
                proc.kill()
    if proc.returncode:
        raise RuntimeError(f"hc {args[0]} failed: {(err or out).decode(errors='replace')}")
    data = json.loads(out)
    if isinstance(data, dict):
        return data
    raise RuntimeError("invalid hc response")


def blocked(run, name, waiting):
    with run.lock:
        if waiting == (name in run.blocked):
            return
        if waiting:
            if not run.blocked:
                run.state("blocked")
            run.blocked.add(name)
            run.say(f"{name} needs input. Run hc attach {name}")
        else:
            run.blocked.remove(name)
            if not run.blocked:
                run.state("working")
            run.say(f"{name} is no longer blocked.")


def herdr(run, role, argv, env, stdout, log):
    attempt = uuid.uuid4().hex
    suffix = f"-{run.meta['iteration']}-{attempt[:10]}"
    name = f"{run.wf.name}-{role}"[:32 - len(suffix)] + suffix
    address = None
    finished = False

    def owned(deadline=None):
        data = hc("get", address or name, "--json", deadline=deadline, run=None if deadline else run)
        labels = data.get("labels")
        if isinstance(labels, list):
            matches = [x for x in labels if str(x).startswith("attempt=")] == [f"attempt={attempt}"]
        else:
            matches = isinstance(labels, dict) and labels.get("attempt") == attempt
        if (not matches or data.get("name", name) != name
                or address and data.get("address", address) != address):
            raise RuntimeError(f"cannot confirm ownership of {name}")
        return data

    # The terminal may inherit Git overrides from a separate Herdr server.
    unset = [arg for key in run.git_overrides for arg in ("-u", key)] if run.args.worktree else []
    try:
        # Herdr reads status from the terminal. Keep stderr visible while logging it.
        receipt = hc("run", "--bg", "--name", name, "--label", f"workflow={run.wf.name}",
                     "--label", f"role={role}", "--label", f"attempt={attempt}",
                     "--cwd", str(run.cwd), "--no-notify", "--json", "--", "env", *unset,
                     *(f"{k}={v}" for k, v in env.items()), "/bin/bash", "-c",
                     'out=$1; err=$2; shift 2; exec "$@" < "$WF_PROMPT" > "$out" 2> >(tee "$err" >&2)',
                     "wf", str(stdout), str(log), *argv, run=run)
        address = receipt.get("address")
        if not isinstance(address, str) or not address:
            address = None
            raise RuntimeError(f"missing launch address for {name}")
        run.say(f"spawned {name} ({address})")
        while True:
            hc("wait", address, "--timeout", "2", "--json", run=run)
            child = owned()
            finished = child.get("state") == "finished"
            if finished:
                if child.get("exit_code") != 0:
                    raise RuntimeError(f"{name} exited with {child.get('exit_code')} (see {log})")
                break
            if child.get("state") != "live":
                raise RuntimeError(f"unknown terminal state for {name}")
            status = child.get("status") or {}
            try:
                waiting = status.get("state") == "blocked"
            except AttributeError as error:
                raise RuntimeError("invalid terminal status") from error
            blocked(run, name, waiting)
            if waiting:  # hc wait returns immediately for an already blocked terminal.
                time.sleep(.2)
    except BaseException as error:
        run.cancel(error)
        raise
    finally:
        primary = sys.exc_info()[1]
        deadline = time.monotonic() + CLEANUP_TIMEOUT
        try:
            if not finished:
                child = owned(deadline)
                address = address or child.get("address")
                if not address:
                    raise RuntimeError("missing recovery address")
                if child.get("state") == "live":
                    hc("kill", address, "--json", deadline=deadline)
                    child = owned(deadline)
                    while child.get("state") == "live":
                        hc("wait", address, "--timeout", "1", "--json", deadline=deadline)
                        child = owned(deadline)
                if child.get("state") != "finished":
                    raise RuntimeError("could not confirm exit")
                finished = True
            if not run.args.keep_children:
                hc("rm", address, "--json", deadline=deadline)
            blocked(run, name, False)
        except BaseException as error:
            status = "removal_failed" if finished else "liveness_unknown"
            run.unresolved.append({"role": role, "name": name, "address": address, "attempt": attempt, "status": status})
            print(f"wf: {status} for {name} attempt={attempt}. Inspect with hc get {address or name} --json",
                  file=sys.stderr)
            if primary is None or isinstance(error, KeyboardInterrupt):
                raise
