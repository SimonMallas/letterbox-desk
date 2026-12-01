import json
import os
import pathlib
import re
import shlex
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from bell_desk import cli, launch, letterbox, service  # noqa: E402
from bell_desk.sender import file_sha256, from_config  # noqa: E402
from bell_desk.store import State  # noqa: E402
from tests.test_listener import make_bus  # noqa: E402

HELPER = "#!/bin/sh\necho 'letterbox 0.7.4'\n"
# Takes the listener's lock the way the listener does, then waits to be stopped.
HOLD_LOCK = ("import sys, time; sys.path.insert(0, sys.argv[1]); from bell_desk.store import State; "
             "State(sys.argv[2]).lock_instance(); time.sleep(60)")


class Done:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode, self.stdout, self.stderr = returncode, stdout, stderr


class Fixture(unittest.TestCase):
    edition = "tmux"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = os.path.realpath(self.tmp.name)
        self.bus = os.path.join(root, "bus")
        make_bus(self.bus, ["alice", "desk"])
        install = os.path.join(root, f"agent-letterbox-{self.edition}")
        os.makedirs(os.path.join(install, "bin"))
        os.makedirs(os.path.join(install, "lib"))
        self.helper = os.path.join(install, "bin", "letterbox")
        self.door = os.path.join(install, "lib", "doorbell.sh")
        for path, text in ((self.helper, HELPER), (self.door, "#!/bin/sh\n")):
            pathlib.Path(path).write_text(text)
            os.chmod(path, stat.S_IRWXU)
        pathlib.Path(self.bus, "env.sh").write_text(f"export LETTERBOX_DOORBELL='{self.door}'\n")
        home = os.path.join(root, "home")  # no Letterbox of this Mac's is ever looked at
        os.mkdir(home)
        env = patch.dict(os.environ, {"HOME": home})
        env.start()
        self.addCleanup(env.stop)
        self.state_dir = os.path.join(root, "state")
        self.state = State(self.state_dir)
        self.state.save_config({"bus": self.bus, "seats": ["alice"], "helper": self.helper, "helper_kind": "letterbox",
                                "helper_sha256": file_sha256(self.helper),
                                "doorbell": {"LETTERBOX_DOORBELL": self.door}, "doorbell_sha256": file_sha256(self.door)})

    def tearDown(self):
        self.state.unlock_instance()
        self.tmp.cleanup()

    def run_cli(self, *argv, tty=False, answer=None):
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err), \
                patch("sys.stdin.isatty", return_value=tty, create=True), \
                patch("builtins.input", side_effect=answer or AssertionError("asked when it should not")):
            status = cli.main(["--state", self.state_dir, *argv])
        return status, out.getvalue(), err.getvalue()


class HealthTests(Fixture):
    def test_nothing_set_up_is_unknown_not_a_guess(self):
        os.remove(self.state.path("config.json"))
        self.assertEqual(launch.health(self.state_dir), {"schema": "letterbox-desk.health.v1", "listener": "down",
                                                     "ring": "unknown", "pin": "unknown"})

    def test_down_listener_with_good_pins(self):
        report = launch.health(self.state_dir)
        self.assertEqual((report["listener"], report["ring"], report["pin"]), ("down", "unknown", "ok"))

    def test_changed_helper_and_doorbell_are_named(self):
        pathlib.Path(self.door).write_text("#!/bin/sh\n# changed\n")
        self.assertEqual(launch.health(self.state_dir)["pin"], "doorbell_changed")
        pathlib.Path(self.helper).write_text(HELPER + "# changed\n")
        self.assertEqual(launch.health(self.state_dir)["pin"], "helper_changed")

    def test_no_doorbell_is_not_configured(self):
        self.state.update_config({"doorbell": {}, "doorbell_sha256": ""})
        report = launch.health(self.state_dir)
        self.assertEqual((report["ring"], report["pin"]), ("not_configured", "no_doorbell"))

    def test_ring_comes_only_from_the_listener_that_is_running(self):
        self.state.lock_instance()
        self.assertEqual(launch.health(self.state_dir)["listener"], "running")
        with patch.object(launch, "probe_ring", return_value="cannot_ring"):
            launch.record_ring(self.state, "cmux")
        self.assertEqual(launch.health(self.state_dir)["ring"], "cannot_ring")
        # A finding left by an earlier listener says nothing about this one.
        pathlib.Path(self.state.path(launch.RING_FILE)).write_text(json.dumps({"pid": 1, "ring": "ok"}))
        self.assertEqual(launch.health(self.state_dir)["ring"], "unknown")

    def test_asking_changes_nothing_and_never_waits(self):
        bare = os.path.join(self.tmp.name, "bare")
        os.mkdir(bare, 0o755)
        self.assertEqual(launch.health(bare)["listener"], "down")
        self.assertEqual((stat.S_IMODE(os.stat(bare).st_mode), os.listdir(bare)), (0o755, []))
        missing = os.path.join(self.tmp.name, "never-made")
        self.assertEqual(launch.health(missing)["listener"], "down")
        self.assertFalse(os.path.exists(missing))
        os.mkfifo(os.path.join(bare, "listener.lock"))
        started = time.monotonic()
        self.assertEqual(launch.health(bare)["listener"], "unknown")
        self.assertLess(time.monotonic() - started, 1)
        os.remove(os.path.join(bare, "listener.lock"))
        pathlib.Path(self.state.path("listener.lock")).write_text("")  # a real, free lock: followed, it would say down
        os.symlink(self.state.path("listener.lock"), os.path.join(bare, "listener.lock"))
        self.assertEqual(launch.health(bare)["listener"], "unknown")

    def test_a_helper_that_is_not_a_file_is_unknown_and_never_read(self):
        os.remove(self.helper)
        os.mkfifo(self.helper)
        started = time.monotonic()
        self.assertEqual(launch.health(self.state_dir)["pin"], "unknown")
        self.assertLess(time.monotonic() - started, 1)

    def test_a_helper_swapped_for_a_pipe_after_any_check_never_holds_health_up(self):
        real = os.open

        def swap_then_open(path, *args, **kwargs):
            if path == self.helper:  # whatever was checked before, this is what is there when it is opened
                os.remove(self.helper)
                os.mkfifo(self.helper)
            return real(path, *args, **kwargs)
        started = time.monotonic()
        with patch.object(launch.os, "open", side_effect=swap_then_open):
            self.assertEqual(launch.health(self.state_dir)["pin"], "unknown")
        self.assertLess(time.monotonic() - started, 1)

    def test_a_file_too_large_to_be_a_program_is_not_read(self):
        with patch.object(launch, "HASH_LIMIT", 8):
            self.assertEqual(launch.health(self.state_dir)["pin"], "unknown")

    def test_pin_matches_what_a_send_would_do(self):
        for change in (lambda: None, lambda: pathlib.Path(self.door).write_text("#!/bin/sh\n#x\n"),
                       lambda: pathlib.Path(self.helper).write_text(HELPER + "#x\n")):
            change()
            config = self.state.config()
            self.assertEqual(launch.health(self.state_dir)["pin"], from_config(config, config["bus"]).refusal() or "ok")

    def test_probe(self):
        self.assertEqual(launch.probe_ring("tmux"), "unknown")
        for answer, expected in ((Done(0), "ok"), (Done(1), "cannot_ring"), (None, "unknown")):
            with patch.object(launch, "_cmux", return_value=answer), \
                    patch.object(launch.shutil, "which", return_value="/somewhere/cmux"):
                self.assertEqual(launch.probe_ring("cmux"), expected)

    def test_probe_looks_for_cmux_where_a_send_looks(self):
        """The doorbell finds cmux on the path a send is given. A cmux that only this process can find, on its
        own path or inside the app, rings nobody, so it must not count."""
        empty = os.path.join(self.tmp.name, "nothing here")
        os.mkdir(empty)
        with patch.object(launch, "DEFAULT_PATH", empty), patch.object(launch, "find_cmux", return_value="/bin/echo"), \
                patch.object(launch.subprocess, "run", return_value=Done(0)) as run:
            self.assertEqual(launch.probe_ring("cmux"), "cannot_ring")
        run.assert_not_called()

    def test_probe_asks_cmux_the_way_a_send_does(self):
        """cmux lets a caller in by where it was started or by the capability in its environment. A send runs the
        helper without that environment, so a probe that kept it said ok for a Desk whose rings were refused."""
        config = self.state.config()
        sent_with = from_config(config, config["bus"])._env()
        with patch.dict(os.environ, {"CMUX_SOCKET_CAPABILITY": "x", "CMUX_SOCKET_PATH": "/x"}), \
                patch.object(launch.shutil, "which", return_value="/bin/echo"), \
                patch.object(launch.subprocess, "run", return_value=Done(0)) as run:
            self.assertEqual(launch.probe_ring("cmux"), "ok")
        self.assertEqual(run.call_args.args[0][0], "/bin/echo")
        env = run.call_args.kwargs["env"]
        self.assertEqual([key for key in env if key.startswith("CMUX_") and key != "CMUX_QUIET"], [])
        self.assertEqual({key for key in env if key != "CMUX_QUIET"}, set(sent_with) - {"LETTERBOX_AGENT", "LETTERBOX_DIR"}
                         - set(config.get("doorbell") or {}))

    def test_typing_switched_off_is_not_reported_as_able_to_ring(self):
        config = self.state.config()
        config["doorbell"]["LETTERBOX_CMUX_SUBMIT"] = "0"
        self.state.save_config(config)
        self.state.lock_instance()
        with patch("bell_desk.launch.shutil.which", return_value="/bin/echo"), \
                patch("bell_desk.launch._cmux", return_value=Done(0)):
            launch.record_ring(self.state, "cmux")
        self.assertEqual(launch.health(self.state_dir)["ring"], "cannot_ring")

    def test_the_edition_is_known_when_the_install_folder_was_renamed(self):
        install = os.path.join(os.path.dirname(self.bus), "my-checkout")
        os.makedirs(os.path.join(install, "bin"))
        os.makedirs(os.path.join(install, "adapters"))
        for name in ("cmux.sh", "noop.sh"):
            pathlib.Path(install, "adapters", name).write_text("#!/bin/sh\n")
        helper = os.path.join(install, "bin", "letterbox")
        self.assertEqual(letterbox.edition(helper), "cmux")
        pathlib.Path(install, "adapters", "tmux.sh").write_text("#!/bin/sh\n")
        self.assertEqual(letterbox.edition(helper), "", "two editions' adapters name neither")
        self.assertEqual(letterbox.edition(self.helper), "tmux", "the usual folder name still decides")

    def test_health_json_is_what_doctor_reads(self):
        status, out, _ = self.run_cli("health", "--json")
        self.assertEqual(status, 0)
        self.assertEqual(json.loads(out), {"schema": "letterbox-desk.health.v1", "listener": "down",
                                           "ring": "unknown", "pin": "ok"})


class StartTests(Fixture):
    def test_already_running_starts_nothing(self):
        self.state.lock_instance()
        with patch.object(launch, "_start_detached", side_effect=AssertionError("started a second copy")):
            status, message = launch.start(self.state, ["unused"])
        self.assertEqual(status, 0)
        self.assertIn(f"already running (pid {os.getpid()})", message)

    def test_a_lock_that_cannot_be_read_starts_nothing(self):
        os.mkfifo(self.state.path("listener.lock"))
        with patch.object(launch, "_start_detached", side_effect=AssertionError("started without knowing")):
            status, message = launch.start(self.state, ["unused"])
        self.assertEqual(status, 1)
        self.assertIn("Cannot tell whether Letterbox Desk is running", message)

    def test_another_start_winning_is_not_claimed_as_ours(self):
        self.state.unlock_instance()

        def someone_else(argv, state_dir):
            self.state.lock_instance()
            return "", 999999
        with patch.object(launch, "_start_detached", side_effect=someone_else):
            status, message = launch.start(self.state, ["unused"])
        self.assertEqual((status, message), (0, f"Letterbox Desk is running (pid {os.getpid()}); another start got there first."))

    def test_not_set_up(self):
        os.remove(self.state.path("config.json"))
        status, message = launch.start(self.state, ["unused"])
        self.assertEqual(status, 2)
        self.assertIn("not set up", message)

    def test_starts_in_the_background_and_reports_only_once_it_holds_the_lock(self):
        argv = [sys.executable, "-c", HOLD_LOCK, os.path.join(os.path.dirname(__file__), ".."), self.state_dir]
        status, message = launch.start(self.state, argv)
        pid = service.lock_holder_pid(self.state_dir)
        try:
            self.assertEqual((status, message), (0, "Letterbox Desk started in the background."))
            self.assertTrue(pid)
            self.assertEqual(launch.start(self.state, ["unused"])[1], f"Letterbox Desk is already running (pid {pid}).")
        finally:
            if pid:
                os.kill(pid, signal.SIGTERM)

    def test_a_start_that_never_runs_is_a_failure(self):
        status, message = launch.start(self.state, ["/usr/bin/true"], wait=1)
        self.assertEqual(status, 1)
        self.assertIn("is not running after 1 seconds", message)


def tree(*spaces):
    return Done(0, json.dumps({"windows": [{"workspaces": [{"ref": ref, "title": title} for ref, title in spaces]}]}))


class CmuxStartTests(Fixture):
    edition = "cmux"

    def start(self, answers):
        calls = []

        def fake(*args, **_):
            calls.append(args)
            return answers.get(args[0])
        with patch.object(launch, "_cmux", side_effect=fake), \
                patch.object(launch, "start_lock_path", return_value=os.path.join(self.tmp.name, "cache", "start.lock")):
            status, message = launch.start(self.state, ["/x/bell-desk", "--state", "/s d", "serve"], wait=0.5)
        return status, message, calls

    def test_existing_workspace_gets_a_pane(self):
        listing = tree(("workspace:7", "Agent Grid"), ("workspace:9", launch.WORKSPACE))
        _, message, calls = self.start({"tree": listing, "new-split": Done(0, "OK surface:40 workspace:9\n"),
                                        "rename-tab": Done(0)})
        self.assertNotIn("not labelled", message)
        self.assertEqual(calls[1], ("list-panes", "--workspace", "workspace:9"))  # is the listed one still there
        self.assertEqual(calls[2], ("new-split", "down", "--workspace", "workspace:9",
                                    "--command", "/x/bell-desk --state '/s d' serve && exit", "--focus", "false"))
        self.assertEqual(calls[3], ("rename-tab", "--workspace", "workspace:9", "--surface", "surface:40", launch.PANE_TITLE))

    def test_workspace_name_can_be_set_and_is_matched_exactly(self):
        self.state.update_config({"cmux_workspace": "My agents"})
        listing = tree(("workspace:3", "My agents too"), ("workspace:4", "My agents"))
        _, message, calls = self.start({"tree": listing, "new-split": Done(0)})
        self.assertEqual(calls[2][3], "workspace:4")
        self.assertEqual([call[0] for call in calls], ["tree", "list-panes", "new-split"])  # no pane named, none titled

    def test_two_workspaces_with_the_name_in_any_window_open_no_pane(self):
        listing = Done(0, json.dumps({"windows": [{"workspaces": [{"ref": "workspace:1", "title": launch.WORKSPACE}]},
                                                  {"workspaces": [{"ref": "workspace:2", "title": launch.WORKSPACE}]}]}))
        status, message, calls = self.start({"tree": listing})
        self.assertEqual((status, [call[0] for call in calls]), (1, ["tree", "list-panes", "list-panes"]))
        self.assertIn("2 cmux workspaces are named", message)

    def test_a_title_cmux_refuses_is_said(self):
        listing = tree(("workspace:9", launch.WORKSPACE))
        self.state.lock_instance()  # stands in for the listener the pane started
        with patch.object(launch, "observe_lock", side_effect=[("free", None), ("held", 42)]):
            status, message, _ = self.start({"tree": listing, "new-split": Done(0, "OK surface:40 workspace:9\n"),
                                             "rename-tab": Done(1)})
        self.assertEqual(status, 0)
        self.assertIn("a Letterbox Desk listener is running (pid 42)", message)
        self.assertIn("not labelled", message)

    def test_missing_workspace_is_created(self):
        _, _, calls = self.start({"tree": tree(("workspace:7", "Agent Grid")),
                                  "new-workspace": Done(0, "OK workspace:31\n"), "rename-tab": Done(0)})
        self.assertEqual(calls[1][:3], ("new-workspace", "--name", launch.WORKSPACE))
        self.assertEqual(calls[2], ("rename-tab", "--workspace", "workspace:31", launch.PANE_TITLE))

    def test_a_listed_workspace_that_is_gone_does_not_count(self):
        """Two of the name are listed for a minute when a Desk alone in its workspace quit and was started again.
        The closed one must not make the name ambiguous, or Restart would fall back to a copy that cannot ring."""
        gone = Done(1, stderr="Error: not_found: Workspace not found")
        listing = tree(("workspace:9", launch.WORKSPACE), ("workspace:12", launch.WORKSPACE))

        def panes(*args, **_):
            return listing if args[0] == "tree" else gone if args[-1] == "workspace:9" else Done(0)
        with patch.object(launch, "_cmux", side_effect=panes):
            self.assertEqual(launch._workspace_ref(launch.WORKSPACE), ("workspace:12", ""))
        with patch.object(launch, "_cmux", side_effect=lambda *args, **_: listing if args[0] == "tree" else Done(0)):
            self.assertIn("2 cmux workspaces are named", launch._workspace_ref(launch.WORKSPACE)[1])
        with patch.object(launch, "_cmux", side_effect=lambda *args, **_: listing if args[0] == "tree" else gone):
            self.assertEqual(launch._workspace_ref(launch.WORKSPACE), ("", ""))

    def test_a_listed_workspace_that_is_gone_is_made_again(self):
        """cmux lists a workspace for about a minute after its last pane closed, which is what a clean quit leaves."""
        gone = Done(1)
        gone.stderr = "Error: not_found: Workspace not found"
        _, _, calls = self.start({"tree": tree(("workspace:9", launch.WORKSPACE)), "new-split": gone,
                                  "new-workspace": Done(0, "OK workspace:31\n"), "rename-tab": Done(0)})
        self.assertEqual([call[0] for call in calls], ["tree", "list-panes", "new-split", "new-workspace", "rename-tab"])
        self.assertEqual(calls[3][:3], ("new-workspace", "--name", launch.WORKSPACE))
        refused = Done(1)
        refused.stderr = "Error: something else"
        status, message, calls = self.start({"tree": tree(("workspace:9", launch.WORKSPACE)), "new-split": refused})
        self.assertEqual((status, [call[0] for call in calls]), (1, ["tree", "list-panes", "new-split"]))
        self.assertIn("something else", message)

    def test_outside_cmux_nothing_is_started_and_the_reason_is_given(self):
        status, message, calls = self.start({"tree": Done(1, stderr="Access denied")})
        self.assertEqual((status, len(calls)), (1, 1))
        self.assertIn("Run this from a cmux pane", message)

    def test_pane_that_cmux_refuses(self):
        status, message, _ = self.start({"tree": tree(), "new-workspace": Done(1, stderr="no window")})
        self.assertEqual(status, 1)
        self.assertIn("no window", message)


class StartLockTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "cache", "start.lock")

    def tearDown(self):
        self.tmp.cleanup()

    def test_created_private_and_held_until_closed(self):
        fd, why = launch.take_start_lock(self.path)
        self.assertEqual(why, "")
        self.assertEqual(stat.S_IMODE(os.stat(os.path.dirname(self.path)).st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o600)
        second, why = launch.take_start_lock(self.path, wait=0.3)
        self.assertIsNone(second)
        self.assertIn("still in progress", why)
        os.close(fd)
        third, _ = launch.take_start_lock(self.path, wait=0)
        self.assertIsNotNone(third)
        os.close(third)

    def test_a_folder_or_file_others_can_reach_is_refused(self):
        os.makedirs(os.path.dirname(self.path))
        os.chmod(os.path.dirname(self.path), 0o755)
        self.assertEqual(launch.take_start_lock(self.path)[0], None)
        os.chmod(os.path.dirname(self.path), 0o700)
        pathlib.Path(self.path).write_text("")
        os.chmod(self.path, 0o644)
        fd, why = launch.take_start_lock(self.path)
        self.assertIsNone(fd)
        self.assertIn("not a private file", why)

    def test_a_link_is_never_followed(self):
        os.makedirs(os.path.dirname(self.path), mode=0o700)
        target = os.path.join(self.tmp.name, "elsewhere")
        pathlib.Path(target).write_text("")
        os.chmod(target, 0o600)
        os.symlink(target, self.path)
        self.assertIsNone(launch.take_start_lock(self.path)[0])

    def test_a_busy_or_unsafe_lock_opens_no_pane(self):
        os.makedirs(os.path.dirname(self.path))
        os.chmod(os.path.dirname(self.path), 0o755)
        with patch.object(launch, "start_lock_path", return_value=self.path), \
                patch.object(launch, "_cmux", side_effect=AssertionError("touched cmux without the lock")):
            self.assertIn("was not started", launch._start_in_cmux("true", "any")[0])


REAL = os.environ.get("BELL_DESK_TEST_REAL_CMUX") == "1"
SERVE = "import sys; sys.path.insert(0, sys.argv.pop(1)); from bell_desk.cli import main; sys.exit(main(sys.argv[1:]))"


@unittest.skipUnless(REAL, "set BELL_DESK_TEST_REAL_CMUX=1 inside a cmux pane to open a scratch pane and a launchd job")
class RealCmuxTests(Fixture):
    """The real listener against the real cmux rule, with scratch state, a scratch workspace and a scratch job."""
    edition = "cmux"
    workspace = f"zz letterbox desk test {os.getpid()}"

    def serve_argv(self):
        return [sys.executable, "-c", SERVE, os.path.realpath(os.path.join(os.path.dirname(__file__), "..")),
                "--state", self.state_dir, "serve", "--no-bonjour"]

    def ring_of_running_listener(self, wait=20):
        deadline = time.monotonic() + wait
        while time.monotonic() < deadline:
            pid = service.lock_holder_pid(self.state_dir)
            try:
                saved = json.loads(pathlib.Path(self.state.path(launch.RING_FILE)).read_text())
            except (OSError, ValueError):
                saved = {}
            if pid and saved.get("pid") == pid:
                return pid, saved["ring"]
            time.sleep(0.25)
        self.fail("no listener recorded its ring state")

    def stop(self, pid):
        os.kill(pid, signal.SIGTERM)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not service.lock_free(self.state_dir):
            time.sleep(0.2)
        self.assertTrue(service.lock_free(self.state_dir), "the scratch listener did not stop")

    def test_launch_in_a_pane_can_ring(self):
        self.state.update_config({"cmux_workspace": self.workspace, "phone": False})
        try:
            status, message = launch.start(self.state, self.serve_argv(), wait=30)
            self.assertEqual(status, 0, message)
            pid, ring = self.ring_of_running_listener()
            self.assertEqual(ring, "ok")
            self.assertEqual(launch.health(self.state_dir), {"schema": "letterbox-desk.health.v1", "listener": "running",
                                                         "ring": "ok", "pin": "ok"})
            self.assertIn(f"already running (pid {pid})", launch.start(self.state, self.serve_argv())[1])
            self.stop(pid)
        finally:
            ref, _ = launch._workspace_ref(self.workspace)
            if ref:  # only ever the scratch workspace, found by its exact name
                launch._cmux("close-workspace", "--workspace", ref, "--force")

    def pane_of(self, workspace):
        tree = launch._cmux("tree", "--all").stdout
        return re.search(r"surface:\d+", tree[tree.index(workspace):]).group(0)

    def pane_is_gone(self, surface, wait=20):
        """Asked of the pane itself: cmux goes on listing a workspace for about a minute after its last pane closed."""
        deadline = time.monotonic() + wait
        while time.monotonic() < deadline:
            if "not_found" in launch._cmux("read-screen", "--surface", surface).stderr:
                return True
            time.sleep(0.5)
        return False

    def test_a_clean_quit_closes_its_pane_and_the_next_start_still_works(self):
        """Quit and Restart end the listener cleanly; the pane it ran in must not stay behind as an empty shell
        that still says keep open. (A listener that fails keeps its pane, so what it said can be read.) Starting
        again straight away must work although cmux still lists the workspace that closed with its last pane."""
        workspace = self.workspace + " quit"
        self.state.update_config({"cmux_workspace": workspace, "phone": False})
        try:
            status, message = launch.start(self.state, self.serve_argv(), wait=30)
            self.assertEqual(status, 0, message)
            self.ring_of_running_listener()
            surface = self.pane_of(workspace)
            self.assertEqual(launch._cmux("send", "--surface", surface, "quit\n").returncode, 0)
            self.assertTrue(self.pane_is_gone(surface), "the pane stayed behind after a clean quit")
            self.assertTrue(service.lock_free(self.state_dir), "the listener did not quit")
            status, message = launch.start(self.state, self.serve_argv(), wait=30)
            self.assertEqual(status, 0, message)
            pid, ring = self.ring_of_running_listener()
            self.assertEqual(ring, "ok")
            # Restart looks the workspace up next. cmux now lists two of the name, the one that closed and the
            # new one; only the new one is there, and it is the one to use.
            ref, why = launch._workspace_ref(workspace)
            self.assertTrue(ref, why)
            self.assertEqual(launch._cmux("list-panes", "--workspace", ref).returncode, 0)
            self.stop(pid)
        finally:
            holder = service.lock_holder_pid(self.state_dir)
            if holder:
                self.stop(holder)
            for _ in range(2):  # the one just made and, while cmux still lists it, the one that closed
                ref, _why = launch._workspace_ref(workspace)
                if ref:  # only ever the scratch workspace, found by its exact name
                    launch._cmux("close-workspace", "--workspace", ref, "--force")

    def test_restart_comes_back_in_a_pane_and_can_ring(self):
        """The restart the menu asks for, run from a process cmux lets in, as the listener in its pane is."""
        workspace = self.workspace + " restart"  # its own: cmux still lists a workspace just after it is closed
        self.state.update_config({"cmux_workspace": workspace, "phone": False})
        pid = None
        try:
            with patch.object(sys, "argv", self.serve_argv()):
                cli.spawn_restart(self.state.config())
            pid, ring = self.ring_of_running_listener()
            self.assertEqual(ring, "ok")
            deadline = time.monotonic() + 5  # cmux lists a new workspace a moment after it makes it
            while not launch._workspace_ref(workspace)[0] and time.monotonic() < deadline:
                time.sleep(0.2)
            self.assertTrue(launch._workspace_ref(workspace)[0], "the restart did not open a pane")
        finally:
            if pid:
                self.stop(pid)
            ref, _ = launch._workspace_ref(workspace)
            if ref:  # only ever the scratch workspace, found by its exact name
                launch._cmux("close-workspace", "--workspace", ref, "--force")

    def test_a_listener_cut_loose_from_its_pane_cannot_ring(self):
        """What a restart that only spawns a copy does: the copy outlives its parent, keeps cmux's environment and
        is no longer a process cmux started. Its rings are refused, so that is what it must report."""
        self.state.update_config({"phone": False})
        pid = None
        try:
            subprocess.Popen(["/bin/sh", "-c", shlex.join(self.serve_argv()) + " >/dev/null 2>&1 &"],
                             start_new_session=True, stdin=subprocess.DEVNULL).wait()
            pid, ring = self.ring_of_running_listener()
            parent = subprocess.run(["/bin/ps", "-o", "ppid=", "-p", str(pid)], capture_output=True, text=True)
            self.assertEqual(parent.stdout.strip(), "1")
            self.assertEqual(ring, "cannot_ring")
        finally:
            if pid:
                self.stop(pid)

    def test_started_by_launchd_runs_and_cannot_ring(self):
        self.state.update_config({"phone": False})
        label = f"dev.aitortoise.letterboxdesk.test.{os.getpid()}"
        try:
            done = subprocess.run(["/bin/launchctl", "submit", "-l", label, "--", *self.serve_argv()],
                                  capture_output=True, text=True)
            self.assertEqual(done.returncode, 0, done.stderr)
            _, ring = self.ring_of_running_listener()
            self.assertEqual(ring, "cannot_ring")
            self.assertEqual(launch.health(self.state_dir)["ring"], "cannot_ring")
        finally:
            subprocess.run(["/bin/launchctl", "remove", label], capture_output=True)
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline and not service.lock_free(self.state_dir):
                time.sleep(0.2)
        self.assertTrue(service.lock_free(self.state_dir), "the scratch job did not stop")


class UpdateTests(Fixture):
    def change_helper(self):
        pathlib.Path(self.helper).write_text(HELPER + "# a newer letterbox\n")
        return file_sha256(self.helper)

    def pins(self):
        config = self.state.config()
        return config["helper_sha256"], config["doorbell_sha256"]

    def test_nothing_changed(self):
        status, out, _ = self.run_cli("update")
        self.assertEqual(status, 0)
        self.assertIn("Nothing has changed", out)

    def test_shows_both_full_digests_and_keeps_pins_when_nobody_can_answer(self):
        old, new = self.pins(), self.change_helper()
        status, out, err = self.run_cli("update")
        self.assertEqual(status, 1)
        self.assertIn(old[0], out)
        self.assertIn(new, out)
        self.assertIn("letterbox 0.7.4", out)
        self.assertIn("nothing was accepted", err)
        self.assertEqual(self.pins(), old)

    def test_no_keeps_pins(self):
        old = self.pins()
        self.change_helper()
        status, out, _ = self.run_cli("update", tty=True, answer=[""])
        self.assertEqual(status, 1)
        self.assertIn("Nothing changed.", out)
        self.assertEqual(self.pins(), old)

    def test_yes_accepts_exactly_what_was_shown(self):
        new = self.change_helper()
        pathlib.Path(self.door).write_text("#!/bin/sh\n# newer\n")
        for argv, kwargs in ((("update", "--yes"), {}), (("update",), {"tty": True, "answer": ["y"]})):
            with self.subTest(argv=argv):
                self.state.update_config({"helper_sha256": "0" * 64})
                status, _, _ = self.run_cli(*argv, **kwargs)
                self.assertEqual(status, 0)
                self.assertEqual(self.pins(), (new, file_sha256(self.door)))
                self.assertEqual(launch.health(self.state_dir)["pin"], "ok")

    def test_a_file_that_changes_after_it_is_shown_is_not_accepted(self):
        old = self.pins()
        self.change_helper()

        def swap(_prompt):
            pathlib.Path(self.helper).write_text(HELPER + "# swapped while the person was reading\n")
            return "y"
        status, _, err = self.run_cli("update", tty=True, answer=swap)
        self.assertEqual(status, 1)
        self.assertIn("changed again after it was shown", err)
        self.assertEqual(self.pins(), old)

    def test_only_the_digest_that_was_shown_can_be_saved(self):
        """The file is B while it is shown and A again by the time it is accepted: A was never shown."""
        old = self.pins()
        a_text = HELPER + "# version A\n"
        pathlib.Path(self.helper).write_text(a_text)
        a = file_sha256(self.helper)
        real = cli.describe

        def swapping(path, digest):
            pathlib.Path(self.helper).write_text(HELPER + "# version B, on disk only while it is shown\n")
            try:
                return real(path, digest)
            finally:
                pathlib.Path(self.helper).write_text(a_text)
        with patch.object(cli, "describe", side_effect=swapping):
            status, out, _ = self.run_cli("update", "--yes")
        self.assertIn(a, out)  # what is saved is exactly what was printed
        self.assertEqual((status, self.pins()[0]), (0, a))
        self.assertNotEqual(old[0], a)

    def test_a_setup_made_while_waiting_is_not_overwritten(self):
        self.change_helper()

        def set_up_again(_prompt):
            self.state.update_config({"bus": "/another/letterbox"})
            return "y"
        old = self.pins()
        status, _, err = self.run_cli("update", tty=True, answer=set_up_again)
        self.assertEqual(status, 1)
        self.assertIn("set up again while this was waiting", err)
        self.assertEqual((self.pins(), self.state.config()["bus"]), (old, "/another/letterbox"))

    def test_two_candidate_programs_need_the_persons_choice(self):
        old = self.pins()
        home = os.environ["HOME"]
        os.makedirs(os.path.join(home, ".local", "bin"))
        other = os.path.join(self.tmp.name, "agent-letterbox-tmux-new", "bin", "letterbox")
        os.makedirs(os.path.dirname(other))
        pathlib.Path(other).write_text(HELPER)
        os.chmod(other, stat.S_IRWXU)
        os.symlink(other, os.path.join(home, ".local", "bin", "letterbox"))
        status, _, err = self.run_cli("update", "--yes")
        self.assertEqual(status, 2)
        self.assertIn("Nothing was accepted", err)
        self.assertEqual(self.pins(), old)

    def test_missing_doorbell_keeps_pins(self):
        old = self.pins()
        self.change_helper()
        os.remove(os.path.join(self.bus, "env.sh"))
        status, _, err = self.run_cli("update", "--yes")
        self.assertEqual(status, 2)
        self.assertIn("no doorbell settings", err)
        self.assertEqual(self.pins(), old)


class ServiceStatusTests(Fixture):
    def test_a_listener_started_by_hand_is_not_reported_as_absent(self):
        self.state.lock_instance()
        with patch.object(service, "status", return_value="not installed as a login item"):
            _, out, _ = self.run_cli("service", "status")
        self.assertEqual(out.strip(), f"running (pid {os.getpid()}), started by hand; not installed as a login item")


class ServiceInstallTests(Fixture):
    def test_a_desk_started_by_hand_is_reported_and_nothing_is_stopped(self):
        self.state.lock_instance()
        with patch.object(service, "status", return_value="not installed as a login item"), \
                patch.object(service, "_launchctl", side_effect=AssertionError("touched launchd")), \
                patch.object(service, "install", side_effect=AssertionError("tried to install")):
            status, _, err = self.run_cli("service", "install")
        self.assertEqual(status, 1)
        self.assertIn(f"already running (pid {os.getpid()}), started by hand, so nothing was changed", err)


class InstalledScriptTests(unittest.TestCase):
    def test_letterbox_desk_is_an_installed_command(self):
        text = pathlib.Path(os.path.dirname(__file__), "..", "pyproject.toml").read_text()
        self.assertIn('letterbox-desk = "bell_desk.cli:main"', text)


class InstallerTests(unittest.TestCase):
    """install-mac.sh run for real, with every program it calls replaced by one that records the call."""

    def install(self, cmux, launch_status=0):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = os.path.realpath(tmp.name)
        here, home, log = os.path.join(root, "desk"), os.path.join(root, "home"), os.path.join(root, "calls")
        for folder in ("mac/.venv/bin", "mac/Tools", "bin"):
            os.makedirs(os.path.join(here, folder))
        os.makedirs(os.path.join(home, ".bell-desk"))
        pathlib.Path(home, ".bell-desk", "config.json").write_text('{"helper_sha256": "x"}')
        source = os.path.join(os.path.dirname(__file__), "..", "..", "install-mac.sh")
        pathlib.Path(here, "install-mac.sh").write_text(pathlib.Path(source).read_text())
        scripts = {
            "mac/.venv/bin/python": f"#!/bin/sh\nexit {0 if cmux else 1}\n",  # asked only: is this the cmux edition?
            "mac/.venv/bin/bell-desk": f"#!/bin/sh\necho \"$*\" >> {shlex.quote(log)}\n"
                                       f"case \"$*\" in 'service update') exit 4 ;; launch) exit {launch_status} ;; esac\n",
            "mac/Tools/build-window.sh": "#!/bin/sh\n", "mac/Tools/setup-pictures.sh": "#!/bin/sh\n",
            "bin/uv": "#!/bin/sh\n"}
        for name, text in scripts.items():
            pathlib.Path(here, name).write_text(text)
            os.chmod(os.path.join(here, name), stat.S_IRWXU)
        done = subprocess.run(["/bin/bash", os.path.join(here, "install-mac.sh")], stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, timeout=30,
                              env={"HOME": home, "PATH": os.path.join(here, "bin") + ":/usr/bin:/bin"})
        calls = pathlib.Path(log).read_text().splitlines() if os.path.exists(log) else []
        return done, calls

    def test_on_cmux_a_first_install_starts_a_pane_and_never_a_login_item(self):
        done, calls = self.install(cmux=True)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("launch", calls)
        self.assertNotIn("service install", calls)

    def test_on_cmux_outside_a_pane_the_install_finishes_and_says_how_to_start(self):
        done, calls = self.install(cmux=True, launch_status=1)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertNotIn("service install", calls)
        self.assertIn("letterbox desk", done.stdout)

    def test_no_answer_to_the_login_item_question_is_not_a_yes(self):
        done, calls = self.install(cmux=False)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertNotIn("service install", calls)
        self.assertNotIn("launch", calls)


if __name__ == "__main__":
    unittest.main()
