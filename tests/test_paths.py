"""Where things live on each operating system, and the environment overrides."""

import os
import shutil
import subprocess
import unittest
from pathlib import Path
from unittest import mock

from slicer_optimizer import paths, slicing  # slicing reads its cache folder once, when it's first imported


class PathsTest(unittest.TestCase):
    def setUp(self):
        keys = ["SLICER_OPT_DATA", "SLICER_OPT_CACHE", "SLICER_OPT_LOG", "BAMBU_STUDIO_APP", "BAMBU_STUDIO_CLI",
                "BAMBU_STUDIO_PROFILES", "BAMBU_STUDIO_VERSION", "XDG_DATA_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME",
                "LOCALAPPDATA"]
        self.env = mock.patch.dict(os.environ, {k: "" for k in keys})
        self.env.start()
        for k in keys:
            os.environ.pop(k)

    def tearDown(self):
        self.env.stop()

    def on(self, mac=False, windows=False):
        return mock.patch.multiple(paths, MAC=mac, WINDOWS=windows)

    def test_the_tests_slice_into_their_own_cache(self):
        # tests/__init__.py sets it before slicing is imported; the app's own cache is never touched
        self.assertNotEqual(slicing.CACHE, paths.cache_dir())  # setUp removed SLICER_OPT_CACHE: the app's default

    def test_defaults_per_system(self):
        home = Path.home()
        with self.on(mac=True):
            self.assertEqual(paths.data_dir(), home / "Library/Application Support/slicer-optimizer")
            self.assertEqual(paths.log_file(), home / "Library/Logs/slicer-optimizer.log")
        with self.on():
            self.assertEqual(paths.data_dir(), home / ".local/share/slicer-optimizer")
            self.assertEqual(paths.cache_dir(), home / ".cache/slicer-optimizer")
            os.environ["XDG_CACHE_HOME"] = "/tmp/xdg-cache"
            self.assertEqual(paths.cache_dir(), Path("/tmp/xdg-cache/slicer-optimizer"))
        with self.on(windows=True):
            os.environ["LOCALAPPDATA"] = "C:/Users/me/AppData/Local"
            self.assertEqual(paths.data_dir(), Path("C:/Users/me/AppData/Local/slicer-optimizer/data"))
            self.assertEqual(paths.log_file(), Path("C:/Users/me/AppData/Local/slicer-optimizer/logs/slicer-optimizer.log"))

    def test_overrides_win_everywhere(self):
        os.environ.update(SLICER_OPT_DATA="~/sd", BAMBU_STUDIO_CLI="/opt/bambu/bambu-studio",
                          BAMBU_STUDIO_PROFILES="/opt/bambu/resources/profiles", BAMBU_STUDIO_VERSION=" 02.08.04.57 ")
        for flags in ({"mac": True}, {}, {"windows": True}):
            with self.on(**flags):
                self.assertEqual(paths.data_dir(), Path.home() / "sd")
                self.assertEqual(paths.studio_cli(), Path("/opt/bambu/bambu-studio"))
                self.assertEqual(paths.studio_profiles(), Path("/opt/bambu/resources/profiles"))
                self.assertEqual(paths.studio_version(), "02.08.04.57")

    def test_no_version_without_the_mac_app(self):
        os.environ["BAMBU_STUDIO_APP"] = "/nonexistent/Bambu.app"
        self.assertIsNone(paths.studio_version())
        with self.on():
            self.assertIn("BAMBU_STUDIO_CLI", paths.setup_hint())

    def test_lock_is_exclusive(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "x.lock"
            a = os.open(f, os.O_RDWR | os.O_CREAT)
            b = os.open(f, os.O_RDWR)
            try:
                self.assertTrue(paths.try_lock(a))
                self.assertFalse(paths.try_lock(b))
                self.assertFalse(paths.try_lock(b, exclusive=False))
            finally:
                os.close(a)
                os.close(b)


# What a hostile file name looks like to osascript: "-e" plus a line of AppleScript whose value is
# worked out when the script is compiled. Here the line is harmless; in the wild it was
# `property x : (do shell script "...")`.
DASH_E = '-eproperty x : "ran as script" --.3mf: not a .3mf (zip) file'
ECHO = ["on run argv", "set out to (count of argv) as text", "repeat with a in argv",
        'set out to out & "|" & a', "end repeat", "return out", "end run"]  # returns its arguments, shows nothing


class Osascript(unittest.TestCase):
    """Arguments handed to an AppleScript are data, whatever they start with. No dialog is shown:
    the script here only returns what it was given."""

    def test_arguments_come_after_a_double_dash(self):
        cmd = paths.osascript_command(["on run argv", "end run"], ["-e bad", "second"])
        self.assertEqual(cmd, ["osascript", "-e", "on run argv", "-e", "end run", "--", "-e bad", "second"])

    @unittest.skipUnless(paths.MAC and shutil.which("osascript"), "needs macOS")
    def test_a_leading_dash_is_not_an_option(self):
        for first in (DASH_E, "-draft.3mf: no file", "--", "plain"):
            out = subprocess.run(paths.osascript_command(ECHO, [first, "-s o"]), capture_output=True, text=True, timeout=30)
            self.assertEqual((out.returncode, out.stdout.strip()), (0, f"2|{first}|-s o"), out.stderr)

    @unittest.skipUnless(paths.MAC and shutil.which("osascript"), "needs macOS")
    def test_without_the_double_dash_the_name_was_script(self):
        # the defect itself, so the test above can't pass by accident: the same call as before the fix
        cmd = ["osascript"] + [x for line in ECHO for x in ("-e", line)] + [DASH_E]
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        self.assertEqual(out.stdout.strip(), "0")  # no argument arrived: the name was read as a line of script


if __name__ == "__main__":
    unittest.main()
