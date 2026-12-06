"""The browser frontend (slicer_optimizer/web), checked with node: no browser, no npm packages.

The page's real modules run against a small fake DOM (tests/web/fakedom.mjs). Skipped when
node isn't installed.
"""

import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

WEB = Path(__file__).resolve().parent.parent / "slicer_optimizer" / "web"
SCRIPTS = Path(__file__).resolve().parent / "web"
NODE = shutil.which("node")


@unittest.skipUnless(NODE, "node is not on PATH")
class WebTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # a copy marked as ES modules, so every node version reads the files as the browser does
        cls.tmp = tempfile.TemporaryDirectory()
        cls.web = Path(cls.tmp.name) / "web"
        shutil.copytree(WEB, cls.web)
        (cls.web / "package.json").write_text('{"type": "module"}')

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def node(self, script: str) -> str:
        proc = subprocess.run([NODE, str(SCRIPTS / script), str(self.web)], capture_output=True, text=True, timeout=120)
        out = proc.stdout + proc.stderr
        failed = [line for line in out.splitlines() if line.startswith("FAIL")]
        self.assertEqual(proc.returncode, 0, out)
        self.assertEqual(failed, [], out)
        return out

    def test_every_module_parses(self):
        files = sorted(self.web.glob("*.js"))
        self.assertGreaterEqual(len(files), 15)
        for f in files:
            proc = subprocess.run([NODE, "--check", str(f)], capture_output=True, text=True, timeout=60)
            self.assertEqual(proc.returncode, 0, f"{f.name}: {proc.stderr}")

    def test_shared_helpers(self):
        out = self.node("helpers.mjs")
        self.assertIn("ok   safeColor keeps #RRGGBB and #RRGGBBAA", out)

    def test_file_text_never_becomes_markup(self):
        """A payload in a setting value, an error text, a feature name, a color and a run label comes out inert."""
        out = self.node("injection.mjs")
        for route in ("error text is inert in the summary", "a hostile color and name are inert in the legend",
                      "a hostile role name is inert in the legend", "inert in #mc-adjust", "a hostile run label is inert in the caption"):
            self.assertIn(route, out)

    def test_late_answers_and_stale_state(self):
        out = self.node("state.mjs")
        self.assertIn("ok   plate 2's layer stays on screen after plate 1's late answer", out)

    def test_the_other_tabs_draw(self):
        out = self.node("tabs.mjs")
        self.assertIn("ok   Designer: the candidates are a table that can pick one", out)

    def test_contrast_of_the_color_tokens(self):
        self.node("contrast.mjs")

    def test_nothing_needs_inline_script(self):
        """The app's Content-Security-Policy allows no inline handlers, javascript: addresses or eval."""
        for f in sorted(WEB.glob("*.js")) + sorted(WEB.glob("*.html")):
            text = f.read_text()
            self.assertIsNone(re.search(r"<[a-zA-Z][^>]*\son[a-z]+\s*=\s*[\"'$]", text), f"inline handler in {f.name}")
            self.assertNotIn("javascript:", text, f.name)
            self.assertIsNone(re.search(r"\beval\(|new Function\(|document\.write\(", text), f.name)

    def test_tooltip_is_outside_the_tab_sections(self):
        """Inside a tab's section it is hidden with that tab, and every other tab's hover shows nothing."""
        html = (WEB / "index.html").read_text()
        self.assertEqual(html.count('id="tooltip"'), 1)
        self.assertGreater(html.index('id="tooltip"'), html.index("</main>"))

    def test_every_built_in_tab_names_its_panel(self):
        html = (WEB / "index.html").read_text()
        tabs = re.findall(r'role="tab" id="tabbtn-(\w+)" data-tab="(\w+)" aria-controls="tab-(\w+)"', html)
        self.assertEqual(len(tabs), 4)
        for a, b, c in tabs:
            self.assertEqual((a, b), (b, c))
            self.assertRegex(html, rf'<section id="tab-{a}" class="tab" role="tabpanel" aria-labelledby="tabbtn-{a}"')


if __name__ == "__main__":
    unittest.main()
