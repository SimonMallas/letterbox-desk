"""Starting the listener for `letterbox desk`, and saying plainly what state it is in.

cmux only lets a process started inside it reach its panes, so on the cmux edition the listener is started in a
labelled cmux pane and a listener started any other way reports that it is running and cannot ring."""

import fcntl
import hashlib
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import time

from . import letterbox
from .sender import DEFAULT_PATH, PASS_ENV
from .store import _write_private

HEALTH_SCHEMA = "letterbox-desk.health.v1"
RING_FILE = "ring.json"
WORKSPACE = "⚠️ relays dont close"  # the same default the Bridge uses; "cmux_workspace" in the config changes it
PANE_TITLE = "Letterbox Desk: keep open"
CMUX_APP = "/Applications/cmux.app/Contents/Resources/bin"
CANNOT_RING = ("running, cannot ring: cmux only lets a process started inside it reach its panes. "
               "Start the Desk from a cmux pane with: letterbox desk")


def find_cmux():
    return shutil.which("cmux", path=os.pathsep.join([os.environ.get("PATH", ""), DEFAULT_PATH, CMUX_APP]))


def _cmux(*args, timeout: float = 10, env=None, cmux=None):
    """The finished cmux command, or None when cmux is missing or does not answer."""
    cmux = cmux or find_cmux()
    if not cmux:
        return None
    try:
        return subprocess.run([cmux, *args], capture_output=True, text=True, timeout=timeout,
                              env={**(os.environ if env is None else env), "CMUX_QUIET": "1"})
    except (OSError, subprocess.TimeoutExpired):
        return None


def probe_ring(edition: str) -> str:
    """Whether this process can reach the agents' panes: ok, cannot_ring or unknown. Only cmux has a rule to test,
    and ok means cmux let this process in, not that a particular agent was rung."""
    if edition != "cmux":
        return "unknown"
    # Asked the way a send asks. The doorbell looks for cmux on the path a send is given, and the helper runs without
    # cmux's own environment, so cmux judges it only by where the listener was started. A probe that kept that
    # environment, or found cmux somewhere a send does not look, said ok when the rings were refused.
    cmux = shutil.which("cmux", path=DEFAULT_PATH)
    if not cmux:
        return "cannot_ring"
    done = _cmux("tree", "--all", cmux=cmux, env={**{key: os.environ[key] for key in PASS_ENV if key in os.environ},
                                                  "PATH": DEFAULT_PATH})
    if done is None:
        return "unknown"
    return "ok" if done.returncode == 0 else "cannot_ring"


def record_ring(state, edition: str) -> str:
    """Called by the listener while it holds the lock, so health reports what this very process last found."""
    ring = probe_ring(edition)
    _write_private(state.path(RING_FILE), json.dumps({"pid": os.getpid(), "ring": ring}).encode())
    return ring


def _open_regular(path: str):
    """A read-only descriptor for a regular file, or None. Never creates, follows a link, or waits on a pipe."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        return None
    return fd


def _read_json(path: str, limit: int = 65536):
    fd = _open_regular(path)
    if fd is None:
        return None
    try:
        value = json.loads(os.read(fd, limit))
    except (OSError, ValueError):
        return None
    finally:
        os.close(fd)
    return value if isinstance(value, dict) else None


def observe_lock(state_dir: str):
    """("held", pid or None), ("free", None) or ("unknown", None), without creating or changing anything."""
    path = os.path.join(state_dir, "listener.lock")
    if not os.path.lexists(path):
        return ("free", None) if os.path.isdir(state_dir) or not os.path.lexists(state_dir) else ("unknown", None)
    fd = _open_regular(path)
    if fd is None:
        return "unknown", None
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            data = os.read(fd, 32).decode("ascii", errors="ignore").strip()
            return "held", int(data) if data.isdigit() else None
        fcntl.flock(fd, fcntl.LOCK_UN)
        return "free", None
    except OSError:
        return "unknown", None
    finally:
        os.close(fd)


HASH_LIMIT = 16 * 1024 * 1024  # far above any Letterbox program; a larger file is not one


def _digest(path):
    """sha256 of a regular file, or None. One descriptor is opened without waiting and checked as opened, so a pipe
    or an endless file put there between a check and a read can never hold health up."""
    if not isinstance(path, str) or not path:
        return None
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > HASH_LIMIT:
            return None
        digest, left = hashlib.sha256(), HASH_LIMIT + 1
        while left > 0:
            block = os.read(fd, min(65536, left))
            if not block:
                return digest.hexdigest()
            digest.update(block)
            left -= len(block)
        return None
    except OSError:
        return None
    finally:
        os.close(fd)


def health(state_dir: str) -> dict:
    """What `letterbox doctor` reads. Read-only and bounded: it creates nothing, and anything that cannot be read
    safely is unknown, never a guess. The pin answer follows the same rule a send does."""
    report = {"schema": HEALTH_SCHEMA, "listener": "unknown", "ring": "unknown", "pin": "unknown"}
    held, pid = observe_lock(state_dir)
    report["listener"] = {"held": "running", "free": "down"}.get(held, "unknown")
    config = _read_json(os.path.join(state_dir, "config.json")) or {}
    door, pinned = config.get("doorbell") or {}, config.get("helper_sha256")
    if config.get("helper_kind") != "letterbox" or not isinstance(door, dict) or not isinstance(pinned, str):
        return report
    helper = _digest(config.get("helper"))
    adapter = _digest(door.get("LETTERBOX_DOORBELL")) if door else None
    if helper is None or (door and adapter is None):
        return report
    if helper != pinned.lower():
        report["pin"] = "helper_changed"
    elif not door:
        report["pin"] = "no_doorbell"
    else:
        report["pin"] = "ok" if adapter == str(config.get("doorbell_sha256") or "").lower() else "doorbell_changed"
    if not door:
        report["ring"] = "not_configured"
    elif pid:
        saved = _read_json(os.path.join(state_dir, RING_FILE), 256) or {}
        if saved.get("pid") == pid and saved.get("ring") in ("ok", "cannot_ring"):
            report["ring"] = saved["ring"]
        # With typing switched off the doorbell only posts a notice, which wakes no agent.
        if report["ring"] == "ok" and any(key.endswith("_SUBMIT") and value == "0" for key, value in door.items()):
            report["ring"] = "cannot_ring"
    return report


def start_lock_path() -> str:
    """The lock the Bridge's start command also takes, so two first starts never both create the workspace."""
    return os.path.join(os.path.expanduser("~"), ".cache", "agent-letter-bridge", "start.lock")


def take_start_lock(path: str, wait: float = 10):
    """(fd, "") holding the lock, or (None, why). The folder and file must be this user's alone; a lock another
    start holds is waited for briefly, then refused, never raced."""
    folder = os.path.dirname(path)
    try:
        os.makedirs(folder, mode=0o700, exist_ok=True)
        info = os.lstat(folder)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            return None, f"{folder} is not a private folder of yours"
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    except OSError as exc:
        return None, f"the start lock {path} cannot be used ({exc.strerror})"
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        os.close(fd)
        return None, f"{path} is not a private file of yours"
    deadline = time.monotonic() + wait
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fd, ""
        except OSError:
            if time.monotonic() >= deadline:
                os.close(fd)
                return None, "another Letterbox start is still in progress; run this again in a moment"
            time.sleep(0.25)


def _workspace_ref(name: str):
    """(ref, "") for the one cmux workspace with exactly this name in any window, ("", "") when there is none,
    and (None, why) when cmux does not answer or more than one has the name."""
    done = _cmux("tree", "--all", "--json")
    try:
        windows = json.loads(done.stdout)["windows"] if done and done.returncode == 0 else None
        found = [space["ref"] for window in windows for space in window["workspaces"] if space.get("title") == name]
    except (ValueError, KeyError, TypeError):
        windows = None
    if windows is None:
        return None, ("cmux did not answer. Run this from a cmux pane: on cmux the Desk can only ring your agents "
                      "when it is started inside cmux")
    # cmux goes on listing a workspace for about a minute after its last pane closed. Asked for its panes, it says
    # the workspace is not there; that one is not a candidate.
    found = [ref for ref in found if "not_found" not in (getattr(_cmux("list-panes", "--workspace", ref), "stderr", "") or "")]
    if len(found) > 1:
        return None, (f"{len(found)} cmux workspaces are named \"{name}\", so there is no telling which one is "
                      "meant. Rename or close the extra one, then run this again")
    return (found[0] if found else ""), ""


def workspace_name(config: dict) -> str:
    named = config.get("cmux_workspace")
    return named if isinstance(named, str) and named else WORKSPACE


def _start_in_cmux(command: str, workspace: str):
    """(problem, note). Opens the listener in a labelled pane of the keep-open workspace, creating the workspace
    only if it is missing, all under the lock shared with the Bridge's start."""
    lock, why = take_start_lock(start_lock_path())
    if lock is None:
        return f"Letterbox Desk was not started: {why}.", ""
    try:
        ref, why = _workspace_ref(workspace)
        if ref is None:
            return f"Letterbox Desk was not started: {why}.", ""
        # cmux types the command into a shell in the new pane. Ending that shell after a clean exit (quit, restart)
        # closes the pane; after a failure the shell stays, so what the listener said can still be read.
        command += " && exit"
        done = ref and _cmux("new-split", "down", "--workspace", ref, "--command", command, "--focus", "false")
        # cmux goes on listing a workspace for about a minute after its last pane closed; a split into it is refused.
        if not ref or (done is not None and done.returncode != 0 and "not_found" in done.stderr):
            done = _cmux("new-workspace", "--name", workspace, "--command", command, "--focus", "false")
        if done is None or done.returncode != 0:
            return f"cmux could not open a pane for Letterbox Desk: {(done.stderr.strip() if done else '') or 'no answer'}", ""
        made = dict(re.findall(r"\b(workspace|surface):(\d+)", done.stdout))
        named = "workspace" in made and _cmux(
            "rename-tab", "--workspace", f"workspace:{made['workspace']}",
            *(["--surface", f"surface:{made['surface']}"] if "surface" in made else []), PANE_TITLE)
        if not named or named.returncode != 0:
            return "", " Its pane could not be given its title, so it is not labelled: take care not to close it."
        return "", ""
    finally:
        os.close(lock)


def _start_detached(argv: list, state_dir: str):
    """(problem, child pid). Its own session, so it outlives this command and the terminal."""
    log = os.path.join(state_dir, "listener.log")
    fd = os.open(log, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    null = os.open(os.devnull, os.O_RDONLY)
    try:
        return "", os.posix_spawn(argv[0], argv, os.environ, setsid=True, file_actions=[
            (os.POSIX_SPAWN_DUP2, null, 0), (os.POSIX_SPAWN_DUP2, fd, 1), (os.POSIX_SPAWN_DUP2, fd, 2)])
    except OSError as exc:
        return f"Letterbox Desk could not be started: {exc}", 0
    finally:
        os.close(fd)
        os.close(null)


def start(state, argv: list, wait: float = 15):
    """(exit status, message). Starts the listener unless one is running; never a second copy, because the
    listener itself stands down when another holds the lock. Says what was seen, not what was hoped."""
    held, pid = observe_lock(state.root)
    if held == "held":
        return 0, f"Letterbox Desk is already running{f' (pid {pid})' if pid else ''}."
    if held != "free":
        return 1, (f"Cannot tell whether Letterbox Desk is running: {os.path.join(state.root, 'listener.lock')} "
                   "is not a file this can read. Nothing was started.")
    config = state.config()
    if not config.get("helper") or not config.get("bus"):
        return 2, "Letterbox Desk is not set up yet. Run its installer (install-mac.sh) first."
    cmux = letterbox.edition(config["helper"]) == "cmux"
    workspace = workspace_name(config)
    child, note = 0, ""
    if cmux:
        problem, note = _start_in_cmux(shlex.join(argv), workspace)
    else:
        problem, child = _start_detached(argv, state.root)
    if problem:
        return 1, problem
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline:
        held, pid = observe_lock(state.root)
        if held == "held" and cmux:
            # The pane cannot be tied to the holder from here, so the two are said as two things that were seen.
            return 0, (f"A pane was opened in the cmux workspace \"{workspace}\", and a Letterbox Desk listener is "
                       f"running{f' (pid {pid})' if pid else ''}. Keep that pane open.{note}")
        if held == "held":
            return 0, ("Letterbox Desk started in the background." if pid == child else
                       f"Letterbox Desk is running{f' (pid {pid})' if pid else ''}; another start got there first.")
        time.sleep(0.25)
    return 1, (f"Letterbox Desk was started but is not running after {int(wait)} seconds. "
               + ("Look at its pane in cmux." if cmux else f"See {os.path.join(state.root, 'listener.log')}."))
