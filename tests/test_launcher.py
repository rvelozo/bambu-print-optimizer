"""`slicer-opt open`: an app that started before its code changed, an app of another
copy of the tool, problems reported without a terminal, and an app that is killed.

The tests of a running app start a real one in another process, on a free port
with its own data, cache, log and temporary folders. A shell script that sleeps
stands in for Bambu Studio where a slice has to be running. No alert is ever
shown: the alert's command is looked at, and run only with a script that returns
its arguments.
"""

import contextlib
import importlib
import io
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

from slicer_optimizer import launcher, paths

from .fixtures import make_project

PACKAGE = Path(launcher.__file__).parent


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class StaleApp(unittest.TestCase):
    """The app runs from a copy of the package with one comment added: older code, so another
    fingerprint. The launcher is told that copy is its own (launcher.PACKAGE), as when the code
    of one checkout changed after its app started."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        old = root / "old" / "slicer_optimizer"
        shutil.copytree(PACKAGE, old, ignore=shutil.ignore_patterns("__pycache__"))
        with open(old / "fmt.py", "a") as f:
            f.write("\n# the code as it was before an update\n")
        self.same_copy = mock.patch.object(launcher, "PACKAGE", old)
        self.same_copy.start()
        fake = root / "fake-bambu"
        fake.write_text("#!/bin/sh\nexec sleep 60\n")
        fake.chmod(0o755)
        self.env = {"SLICER_OPT_DATA": str(root / "data"), "SLICER_OPT_CACHE": str(root / "cache"),
                    "SLICER_OPT_LOG": str(root / "app.log"), "BAMBU_STUDIO_CLI": str(fake),
                    "BAMBU_STUDIO_VERSION": "01.00.00.01"}
        self.patch_env = mock.patch.dict(os.environ, self.env)
        self.patch_env.start()
        from slicer_optimizer import server
        self.server = importlib.reload(server)  # its DATA is this test's
        self.patch_log = mock.patch.object(launcher, "LOG", root / "app.log")
        self.patch_log.start()
        self.port = free_port()
        self.base = f"http://127.0.0.1:{self.port}"
        self.old = subprocess.Popen([sys.executable, "-m", "slicer_optimizer", "serve", "--port", str(self.port)],
                                    cwd=root, env={**os.environ, "PYTHONPATH": str(root / "old")},
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        t0 = time.monotonic()
        while launcher.health(self.base) is None:
            self.assertLess(time.monotonic() - t0, 20, "the old app didn't start")
            time.sleep(0.1)
        self.project = make_project(root / "part.3mf")

    def tearDown(self):
        for _ in range(2):  # the old app, or the one the launcher started in its place
            if launcher.health(self.base) is not None:
                with contextlib.suppress(OSError, launcher.LaunchError):
                    launcher._quit(self.base, 20)
        if self.old.poll() is None:
            self.old.kill()
        self.old.wait()
        self.same_copy.stop()
        self.patch_log.stop()
        self.patch_env.stop()
        importlib.reload(self.server)
        self.tmp.cleanup()

    def test_an_idle_app_with_older_code_is_restarted(self):
        before = launcher.health(self.base)
        self.assertNotEqual(before["code"], self.server.code_fingerprint())
        self.assertEqual(before["busy"], 0)
        self.assertEqual(launcher.ensure_running(self.port), self.base)  # the same place: its pages still work
        self.assertEqual(self.old.wait(timeout=10), 0)
        after = launcher.health(self.base)
        self.assertEqual(after["code"], self.server.code_fingerprint())
        self.assertNotEqual(after["pid"], before["pid"])
        self.assertIn("restarted: its code changed", (Path(self.tmp.name) / "app.log").read_text())
        self.assertEqual(launcher.ensure_running(self.port), self.base)  # now current: left alone
        self.assertEqual(launcher.health(self.base)["pid"], after["pid"])

    def test_an_app_with_slices_waiting_keeps_running(self):
        # A restart would stop the running slice, which starts again from zero
        req = urllib.request.Request(f"{self.base}/api/projects", data=json.dumps({"path": str(self.project)}).encode(),
                                     headers={"Content-Type": "application/json"}, method="POST")
        urllib.request.urlopen(req, timeout=30).read()
        before = launcher.health(self.base)
        self.assertEqual(before["busy"], 2)  # the two plates' current settings: one slicing, one waiting
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(launcher.ensure_running(self.port), self.base)
        self.assertEqual(launcher.health(self.base)["pid"], before["pid"])
        self.assertIn("it has 2 slices waiting; it keeps running", err.getvalue())
        # its pages say so (they poll the runs and the projects, not /api/health): the code it runs
        # from changed after it started, as a commit or a pull changes it
        with open(Path(self.tmp.name) / "old" / "slicer_optimizer" / "fmt.py", "a") as f:
            f.write("# and updated since\n")
        with urllib.request.urlopen(f"{self.base}/api/projects", timeout=10) as r:
            self.assertTrue(json.loads(r.read())["stale"])
        # an app from before /api/health had "busy": the projects list counts what's waiting
        self.assertEqual(launcher._busy(self.base, {}), 2)

    def test_an_app_of_another_copy_is_used_as_it_is(self):
        # "Other code" isn't "older code" when the app runs another copy of the tool (a checkout and
        # an installed command): each copy's `open` replaced the other's idle app, the older
        # copy's too. Three runs of `open` from two copies gave three different apps on one port.
        self.same_copy.stop()  # the launcher is the tests' own package again; the app runs the copy
        try:
            before = launcher.health(self.base)
            self.assertEqual(before["package"], str((Path(self.tmp.name) / "old" / "slicer_optimizer").resolve()))
            self.assertNotEqual(before["code"], self.server.code_fingerprint())
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                self.assertEqual(launcher.ensure_running(self.port), self.base)
            self.assertEqual(launcher.health(self.base)["pid"], before["pid"])  # the same app, still running
            self.assertIsNone(self.old.poll())
            self.assertIn("is another copy of this tool", err.getvalue())
            self.assertIn("using it as it is", err.getvalue())
        finally:
            self.same_copy.start()

    def test_an_app_that_doesnt_say_where_its_code_is_counts_as_this_copy(self):
        # apps from before /api/health had "package": restarted as before when their code is older
        self.assertIsNone(launcher.other_copy({"code": "0" * 16}))
        self.assertIsNone(launcher.other_copy({"package": str(Path(self.tmp.name) / "moved away")}))  # its folder is gone
        self.assertIsNone(launcher.other_copy({"package": str(launcher.PACKAGE)}))
        self.assertEqual(launcher.other_copy({"package": str(PACKAGE)}), str(PACKAGE))


class Problems(unittest.TestCase):
    """What the macOS launcher shows when a file can't be opened. It has no terminal."""

    def alert_command(self, message):
        with mock.patch.object(launcher.paths, "MAC", True), mock.patch.object(launcher.subprocess, "run") as run:
            launcher.alert(message)
        return run.call_args.args[0]

    def test_the_alert_takes_the_message_as_text(self):
        # The message starts with the file's name. A file named `-eproperty x : (do shell script
        # "...") --.3mf` that couldn't be opened ran its shell command: osascript read the name as
        # one more line of script. Names starting with any other "-" got no alert at all.
        name = '-eproperty x : (do shell script "echo ran") --.3mf'
        cmd = self.alert_command(f"{name}: {name} is not a .3mf (zip) file")
        self.assertEqual(cmd[0], "osascript")
        self.assertEqual(cmd[-2:], ["--", f"{name}: {name} is not a .3mf (zip) file"])  # after "--": never an option
        self.assertEqual(cmd[1:-2], [x for line in launcher.ALERT for x in ("-e", line)])
        self.assertIn("display alert", " ".join(launcher.ALERT))

    @unittest.skipUnless(paths.MAC and shutil.which("osascript"), "needs macOS")
    def test_osascript_hands_such_a_name_to_the_script(self):
        # the alert's own command, with a script in its place that returns the message instead of showing it
        marker = Path(tempfile.mkdtemp()) / "ran"
        self.addCleanup(shutil.rmtree, marker.parent, True)
        for name in (f'-eproperty x : (do shell script "touch {marker}") --.3mf', "-draft.3mf"):
            cmd = self.alert_command(f"{name}: not a .3mf (zip) file")
            echo = ["on run argv", "return item 1 of argv", "end run"]
            cmd = ["osascript"] + [x for line in echo for x in ("-e", line)] + cmd[cmd.index("--"):]
            out = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
            self.assertEqual((out.returncode, out.stdout.strip()), (0, f"{name}: not a .3mf (zip) file"), out.stderr)
        self.assertFalse(marker.exists())

    def test_a_file_that_cant_be_opened_is_reported_by_name(self):
        def refused(url, payload=None, timeout=30):
            raise urllib.error.HTTPError(url, 400, "Bad Request", {}, io.BytesIO(b'{"error": "x.3mf is not a .3mf (zip) file"}'))

        with mock.patch.object(launcher, "ensure_running", return_value="http://127.0.0.1:1"), \
                mock.patch.object(launcher, "_request", refused):
            with self.assertRaisesRegex(launcher.LaunchError, r"^-draft\.3mf: x\.3mf is not a \.3mf \(zip\) file$"):
                launcher.open_projects(["/somewhere/-draft.3mf"], browser=False)

    def test_an_app_that_stops_answering_is_a_problem_not_a_traceback(self):
        # only HTTP errors were caught: a timeout or a dropped connection ended `open` with a
        # traceback, which the launcher app sends to /dev/null
        for error in (urllib.error.URLError("timed out"), ConnectionResetError(54, "Connection reset by peer"), TimeoutError()):
            def unreachable(url, payload=None, timeout=30, error=error):
                raise error

            with mock.patch.object(launcher, "ensure_running", return_value="http://127.0.0.1:1"), \
                    mock.patch.object(launcher, "_request", unreachable):
                with self.assertRaisesRegex(launcher.LaunchError, "part.3mf: the app didn't answer"):
                    launcher.open_projects(["/somewhere/part.3mf"], browser=False)

    def test_something_else_on_the_port(self):
        for answer in ([], "ok", {"app": "another"}):
            with mock.patch.object(launcher, "_request", return_value=answer):
                with self.assertRaisesRegex(launcher.LaunchError, "another program is using"):
                    launcher.running("http://127.0.0.1:1")


class Killed(unittest.TestCase):
    """`kill`, or Quit in Activity Monitor: the app gets SIGTERM and nothing else does."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        (root / "tmp").mkdir()
        self.pidfile = root / "slicer.pid"
        fake = root / "fake-bambu"
        fake.write_text(f'#!/bin/sh\necho $$ > "{self.pidfile}"\nexec sleep 60\n')
        fake.chmod(0o755)
        # TMPDIR: its own "one slice at a time" lock, so a real slice elsewhere on this machine can't hold it up
        self.env = {**os.environ, "SLICER_OPT_DATA": str(root / "data"), "SLICER_OPT_CACHE": str(root / "cache"),
                    "SLICER_OPT_LOG": str(root / "app.log"), "BAMBU_STUDIO_CLI": str(fake),
                    "BAMBU_STUDIO_VERSION": "01.00.00.01", "TMPDIR": str(root / "tmp"),
                    "PYTHONPATH": str(PACKAGE.parent), "PYTHONUNBUFFERED": "1"}
        self.port = free_port()
        self.base = f"http://127.0.0.1:{self.port}"
        self.project = make_project(root / "part.3mf")
        self.out = open(root / "serve.out", "w")
        self.app = subprocess.Popen([sys.executable, "-m", "slicer_optimizer", "serve", str(self.project),
                                     "--port", str(self.port)], cwd=root, env=self.env,
                                    stdout=self.out, stderr=subprocess.STDOUT)

    def tearDown(self):
        if self.app.poll() is None:
            self.app.kill()
        self.app.wait()
        self.out.close()
        if self.pidfile.exists():
            with contextlib.suppress(OSError, ValueError):
                os.kill(int(self.pidfile.read_text()), signal.SIGKILL)
        self.tmp.cleanup()

    def slicer_running(self) -> bool:
        try:
            os.kill(int(self.pidfile.read_text()), 0)
            return True
        except (OSError, ValueError):
            return False

    @unittest.skipIf(paths.WINDOWS, "signals")
    def test_the_slicer_stops_with_the_app(self):
        # The cleanup ran only after Ctrl-C or Quit. Killed, the app left the slicer slicing on (for
        # minutes, with gigabytes), next to the one a restarted app would start.
        t0 = time.monotonic()
        while not (self.pidfile.exists() and self.pidfile.read_text().strip() and launcher.health(self.base)):
            self.assertLess(time.monotonic() - t0, 20, "no slice started")
            self.assertIsNone(self.app.poll(), "the app stopped")
            time.sleep(0.05)
        self.assertTrue(self.slicer_running())
        self.app.send_signal(signal.SIGTERM)
        self.assertEqual(self.app.wait(timeout=15), 0)
        t0 = time.monotonic()
        while self.slicer_running() and time.monotonic() - t0 < 5:
            time.sleep(0.05)
        self.assertFalse(self.slicer_running())
        self.out.flush()
        said = (Path(self.tmp.name) / "serve.out").read_text()
        self.assertIn("stopped 1 slice in progress; it continues next time", said)
        self.assertNotIn("Traceback", said)
        runs = json.loads(next((Path(self.tmp.name) / "data" / "projects").glob("*/runs.json")).read_text())["runs"]
        self.assertEqual(sorted(r["status"] for r in runs), ["queued", "slicing"])  # neither failed: both run next time


if __name__ == "__main__":
    unittest.main()
