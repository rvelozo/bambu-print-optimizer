"""`slicer-opt open` and an app that started before its code changed.

Each test starts a real app in another process, from a copy of the package with
one comment added (older code, so another fingerprint), on a free port with its
own data, cache and log folders. A shell script that sleeps stands in for Bambu
Studio where a slice has to be running.
"""

import contextlib
import importlib
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request
from pathlib import Path
from unittest import mock

from slicer_optimizer import launcher

from .fixtures import make_project

PACKAGE = Path(launcher.__file__).parent


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class StaleApp(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        old = root / "old" / "slicer_optimizer"
        shutil.copytree(PACKAGE, old, ignore=shutil.ignore_patterns("__pycache__"))
        with open(old / "fmt.py", "a") as f:
            f.write("\n# the code as it was before an update\n")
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


if __name__ == "__main__":
    unittest.main()
