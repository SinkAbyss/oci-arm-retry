"""Single Osaka job. Files in the checkout's persistent, private .oci-state/."""
import argparse
import json
import os
import sys
import time
import uuid
from pathlib import Path

import oci

from osaka import Cloud, NAME, REGION, SHAPE, SPECS, Guard, capacity_error

BASE = Path(__file__).resolve().parent / ".oci-state"
DURATION = 72 * 3600
INTERVAL = 300
POLL = 60
TERMINAL = {"DONE", "STOPPED", "EXPIRED"}
CONFIRM = "--confirm-free-budget"


def log(message):
    print(time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), message, flush=True)


def claim(file):
    # OS releases the lock when Muse kills a worker, including an unclean exit.
    try:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        raise Guard("Another worker holds the lock, or locking is unavailable.") from exc


def save(folder, state):
    tmp = folder / "state.tmp"
    with tmp.open("w", encoding="utf-8") as f:
        json.dump(state, f, sort_keys=True)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, folder / "state.json")
    if os.name == "posix":
        fd = os.open(folder, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def read_state(folder):
    path = folder / "state.json"
    if not path.exists():
        if (folder / "state.tmp").exists():
            raise Guard("Incomplete state. Inspect OCI before starting a new job.")
        return None
    state = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(state, dict) or state.get("schema") != 1:
        raise Guard("Invalid job file. Inspect OCI manually.")
    return state


def begin(scope, now):
    return dict(schema=1, job=uuid.uuid4().hex, scope=scope, started=now,
                deadline=now + DURATION, phase="READY", attempts=0, misses=0,
                throttles=0, next_at=now, pending=None, instance_id=None)


def summary(state, *, private=False):
    if state is None:
        return "No local job."
    fields = ("phase", "attempts", "misses", "throttles", "started", "deadline",
              "next_at", "last_event")
    if private:
        fields += ("public_ip",)
    return json.dumps({k: state[k] for k in fields if k in state}, ensure_ascii=False)


def update(folder, state, phase, event, delay=0):
    now = int(time.time())
    state.update(phase=phase, next_at=now + delay, last_event=event, updated=now)
    save(folder, state)
    log(f"{phase} #{state['attempts']} {event}" + (f" (+{delay}s)" if delay else ""))


def failure(err):
    # SDK exceptions may contain headers, IDs, full request bodies and paths.
    if isinstance(err, Guard):
        return str(err)
    if isinstance(err, oci.exceptions.ServiceError):
        return f"OCI HTTP {err.status} {err.code}, request ID {err.request_id}"
    return f"{type(err).__name__}: review credentials, network and state locally."


def stopped(folder, state):
    if (folder / "STOP").exists():
        update(folder, state, "STOPPED", "Stop requested. Existing resources untouched.")
        return True
    if time.time() >= state["deadline"]:
        update(folder, state, "EXPIRED", "72h deadline reached. Inspect OCI.")
        return True
    return False


def observe(cloud, folder, state, instance):
    pending = state["pending"]
    if not pending or (state["instance_id"] and instance.id != state["instance_id"]):
        raise Guard("Unexpected instance. Inspect OCI before continuing.")
    state["instance_id"] = instance.id
    save(folder, state)
    if instance.lifecycle_state in ("PROVISIONING", "STARTING"):
        update(folder, state, "VERIFYING", instance.lifecycle_state, POLL)
        return
    if instance.lifecycle_state != "RUNNING":
        raise Guard(f"Instance in {instance.lifecycle_state}. Inspect OCI.")
    ip = cloud.verify(instance, pending)
    if not ip:
        if time.time() - pending["sent_at"] >= 1800:
            raise Guard("Missing public IP or boot attachment after 30 min. Inspect OCI.")
        update(folder, state, "VERIFYING", "Waiting for boot volume and public IP", POLL)
        return
    state["public_ip"] = ip
    update(folder, state, "DONE", f"RUNNING {pending['cpu']} OCPU / {pending['cpu'] * 6} GB, 50 GB boot")


def step(cloud, folder, state):
    """At most one LaunchInstance call. Never infer failure from an empty list."""
    existing = cloud.find(state)
    if existing:
        observe(cloud, folder, state, existing)
        return
    if state["pending"] or state["instance_id"]:
        raise Guard("Previous request unresolved. Check instances, work requests and audit logs.")
    cpu = SPECS[state["misses"] % len(SPECS)]
    image, ad = cloud.preflight(cpu)
    details = cloud.details(state["job"], cpu, image.id, ad)
    if stopped(folder, state):
        return
    if cloud.find(state):
        raise Guard("Instance appeared during preflight. Inspect OCI.")

    # Durable intent BEFORE sending. A lost reply, kill or failed disk write
    # must never turn into a second logical creation request.
    intent = dict(token=uuid.uuid4().hex, sent_at=int(time.time()), cpu=cpu,
                  ad=ad, image=image.id)
    state["pending"] = intent
    state["attempts"] += 1
    update(folder, state, "SUBMITTING", f"{cpu} OCPU / {cpu * 6} GB")
    if stopped(folder, state):
        return
    try:
        result = cloud.launch(details, intent["token"])
    except oci.exceptions.ServiceError as err:
        if capacity_error(err):
            state["pending"] = None
            state["misses"] += 1
            update(folder, state, "WAITING", "Out of host capacity", INTERVAL)
            return
        if (err.status in (401, 403, 429)
                or (err.status == 400 and err.code in (
                    "LimitExceeded", "QuotaExceeded", "InvalidParameter", "MissingParameter"))):
            state["pending"] = None  # explicit rejection, same size next time
        raise
    if not result.id:
        raise Guard("Launch returned no instance ID. Reconcile manually.")
    state["instance_id"] = result.id
    update(folder, state, "VERIFYING", "Accepted, waiting for RUNNING", POLL)


def worker(cloud, folder, command):
    state = read_state(folder)
    if state is None:
        if command != "start":
            raise Guard("No saved job. Automatic recovery cannot create one.")
        state = begin(cloud.scope, int(time.time()))
        save(folder, state)
    elif command == "start":
        raise Guard("Job already exists. Check status first.")
    if state["scope"] != cloud.scope:
        raise Guard("Tenancy, compartment, subnet or SSH key changed.")
    if state["phase"] == "PAUSED" and command != "resume":
        raise Guard("Paused. Review status and OCI before manual resume.")
    if command == "resume":
        if state["phase"] != "PAUSED":
            raise Guard("Only a paused job can be resumed. Check status.")
        update(folder, state, "READY", "Manual resume: reconcile first")
    while state["phase"] not in TERMINAL:
        if stopped(folder, state):
            break
        wait = state["next_at"] - time.time()
        if wait > 0:
            time.sleep(min(wait, 5))
            continue
        try:
            step(cloud, folder, state)
        except Exception as err:
            if isinstance(err, oci.exceptions.ServiceError) and err.status == 429:
                state["throttles"] += 1
                delay = min(3600, INTERVAL * 2 ** min(state["throttles"], 4))
                hint = (err.headers or {}).get("retry-after", "")
                if str(hint).isdigit():
                    delay = max(delay, int(hint))
                update(folder, state, "WAITING", "Rate limited", delay)
                continue
            # If a launch may have reached OCI, only a read may resolve it.
            if state["pending"] and not state["instance_id"]:
                try:
                    found = cloud.find(state)
                    if found:
                        observe(cloud, folder, state, found)
                        continue
                except Exception as check_error:
                    log(f"Reconciliation failed: {failure(check_error)}")
            update(folder, state, "PAUSED", failure(err))
            return 2
    log(summary(state))
    return 0 if state["phase"] == "DONE" else 3


def main():
    parser = argparse.ArgumentParser(description="Osaka A1 single instance worker", allow_abbrev=False)
    parser.add_argument("command", nargs="?", default="plan",
                        choices=["plan", "check", "start", "watch", "resume", "status", "stop"])
    parser.add_argument(CONFIRM, action="store_true",
                        help="I verified pricing, usage and IAM. Authorize real launch.")
    args = parser.parse_args()
    if os.getenv("GITHUB_ACTIONS"):
        raise Guard("This ARM worker does not run in GitHub Actions.")
    if args.command == "plan":
        print(f"OFFLINE {REGION} | {NAME} | {SHAPE} 2/12 or 1/6 | Ubuntu 24.04 ARM64")
        print("50 GB Balanced, existing subnet, public IPv4, no fault domain, max 72h")
        return 0
    if args.command == "status":
        print(summary(read_state(BASE), private=True))
        if (BASE / "STOP").exists():
            print("STOP present. No new requests allowed.")
        return 0
    if args.command == "check":
        Cloud().check()
        return 0
    BASE.mkdir(mode=0o700, exist_ok=True)
    if args.command == "stop":
        (BASE / "STOP").touch()
        log("STOP saved. Cancel scheduled tasks. Check OCI for in-flight requests.")
        return 0
    if not args.confirm_free_budget:
        raise Guard(f"Manual approval required: {CONFIRM}.")
    if (BASE / "STOP").exists():
        raise Guard("STOP present. No new requests allowed.")
    with (BASE / "worker.lock").open("a+b") as lock:
        claim(lock)
        return worker(Cloud(), BASE, args.command)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        log("Worker interrupted. Use stop to block scheduled restarts.")
        sys.exit(130)
    except Exception as exc:
        log(failure(exc))
        sys.exit(2)
