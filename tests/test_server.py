"""The local app: its HTTP layer, and its API against the real v7 project (slices come from the cache)."""

import base64
import contextlib
import hashlib
import http.client
import importlib
import io
import json
import os
import struct
import tempfile
import threading
import time
import unittest
import urllib.request
from pathlib import Path
from unittest import mock

from slicer_optimizer import slicing, paths
from . import check_time_model

V7 = Path(os.environ.get("SLICER_OPT_V7", "/nonexistent/gaveta_painel_v7.3mf"))
SLOW = os.environ.get("SLICER_OPT_SLOW") == "1"


class Http(unittest.TestCase):
    """Connections, request checks and errors. No slicing and no project needed."""

    def setUp(self):
        self.data = tempfile.TemporaryDirectory()
        self.old = os.environ.get("SLICER_OPT_DATA")
        os.environ["SLICER_OPT_DATA"] = self.data.name
        from slicer_optimizer import server
        self.server = importlib.reload(server)
        self.httpd, self.hub = self.server.make_server(port=0, start_worker=False)
        self.port = self.httpd.server_address[1]
        self.serving = False

    def tearDown(self):
        if self.serving:
            self.httpd.shutdown()
        self.httpd.server_close()
        if self.old is None:
            os.environ.pop("SLICER_OPT_DATA", None)
        else:
            os.environ["SLICER_OPT_DATA"] = self.old
        importlib.reload(self.server)
        self.data.cleanup()

    def serve(self):
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.serving = True

    def request(self, method, path, body=None, headers=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            c.request(method, path, body=body, headers=headers or {})
            r = c.getresponse()
            data = r.read()
        finally:
            c.close()
        self.headers = r.headers  # of the last answer
        return r.status, json.loads(data) if data and "json" in r.headers.get("Content-Type", "") else data

    def done_run(self, app, **more):
        """A finished run without slicing: what the layer and print-log routes need to exist."""
        run = app.runs.current()[0]
        app.runs.update(run["id"], status="done", folder=self.data.name, bambu_studio=paths.studio_version(),
                        metrics={"total_s": 3600.0, "grams": 50.0, "filament": "PLA"}, **more)
        return run

    def test_a_burst_of_connections_is_answered(self):
        # The project page asks for 13 module files at once, one connection each (HTTP/1.0).
        # Connections not accepted yet wait in the listen backlog; with the default 5 the
        # kernel reset the rest, and the page lost tabs or never started.
        conns = [http.client.HTTPConnection("127.0.0.1", self.port, timeout=3) for _ in range(20)]
        refused = []
        for c in conns:
            try:
                c.connect()  # every one waiting before the server accepts any
            except OSError as e:
                refused.append(type(e).__name__)
        self.serve()
        codes = []
        for c in conns:
            try:
                if c.sock is not None:
                    c.request("GET", "/web/app.js")
                    codes.append(c.getresponse().status)
            except OSError as e:
                codes.append(type(e).__name__)
            finally:
                c.close()
        self.assertEqual((refused, codes), ([], [200] * 20))

    def test_other_hosts_are_refused(self):
        # A site whose name points at 127.0.0.1 (DNS rebinding) could read every answer
        self.serve()
        status, body = self.request("GET", "/api/projects", headers={"Host": f"rebind.example:{self.port}"})
        self.assertEqual(status, 403)
        self.assertNotIn("home", body)
        self.assertEqual(self.request("GET", "/", headers={"Host": f"rebind.example:{self.port}"})[0], 403)
        self.assertEqual(self.request("GET", "/api/health", headers={"Host": f"localhost:{self.port}"})[0], 200)
        self.assertEqual(self.request("GET", "/api/health")[0], 200)

    def test_other_sites_cant_post(self):
        # A page elsewhere can send a "simple" POST (text/plain, no preflight) without reading the answer
        self.serve()
        evil = {"Origin": "https://evil.example", "Content-Type": "text/plain"}
        self.assertEqual(self.request("POST", "/api/quit", headers=evil)[0], 403)
        self.assertFalse(self.hub.stopping)
        self.assertEqual(self.request("GET", "/api/health")[0], 200)  # still running
        body = json.dumps({"path": "~/Downloads/x.3mf"})
        self.assertEqual(self.request("POST", "/api/projects", body, evil)[0], 403)
        other_port = {"Origin": "http://127.0.0.1:1", "Content-Type": "application/json"}
        self.assertEqual(self.request("POST", "/api/projects", body, other_port)[0], 403)
        # Without a preflight-free way in, a body has to be JSON
        status, res = self.request("POST", "/api/projects", body, {"Content-Type": "text/plain"})
        self.assertEqual((status, res["error"]), (415, "send the request body as application/json"))
        # The app's own page, and tools that send no Origin
        own = {"Origin": f"http://127.0.0.1:{self.port}", "Content-Type": "application/json"}
        status, res = self.request("POST", "/api/projects", body, own)
        self.assertEqual(status, 400)
        self.assertIn("no file at", res["error"])
        status, res = self.request("POST", "/api/projects")  # no body, no Content-Type (Stop, Continue, Quit)
        self.assertEqual(status, 400)
        self.assertIn("pick a .3mf file", res["error"])

    def test_health_says_which_code_runs_and_how_busy_it_is(self):
        from .fixtures import make_project
        self.serve()
        status, health = self.request("GET", "/api/health")
        self.assertEqual((health["code"], health["busy"]), (self.server.CODE, 0))
        self.hub.open(make_project(Path(self.data.name) / "part.3mf"))  # two plates' current settings queued
        self.assertEqual(self.request("GET", "/api/health")[1]["busy"], 2)

    def test_pages_hear_when_the_code_changed_on_disk(self):
        # The launcher only checks when it's run; the pages poll the runs and the projects
        from .fixtures import make_project
        self.serve()
        app = self.hub.open(make_project(Path(self.data.name) / "part.3mf"))
        self.assertFalse(self.request("GET", "/api/projects")[1]["stale"])
        self.assertFalse(app.runs_view()["stale"])
        t0 = time.perf_counter()
        for _ in range(20):
            self.server.code_fingerprint()
        self.assertLess((time.perf_counter() - t0) / 20, 0.02)  # about 1 ms: fine on every poll
        with mock.patch.object(self.server, "CODE", "0" * 16):  # as if it started before an update
            self.assertTrue(self.request("GET", "/api/projects")[1]["stale"])
            self.assertTrue(app.runs_view()["stale"])

    def test_the_fingerprint_follows_the_code(self):
        import shutil
        copy = Path(self.data.name) / "pkg"
        shutil.copytree(self.server.PACKAGE, copy, ignore=shutil.ignore_patterns("__pycache__", "web"))
        with mock.patch.object(self.server, "PACKAGE", copy):
            same = self.server.code_fingerprint()
            self.assertEqual(same, self.server.CODE)
            (copy / "web").mkdir()
            (copy / "web" / "app.js").write_text("// pages are read on every request")
            self.assertEqual(self.server.code_fingerprint(), same)
            with open(copy / "catalog.json", "a") as f:
                f.write("\n")
            self.assertNotEqual(self.server.code_fingerprint(), same)

    def test_every_answer_limits_what_a_page_can_do(self):
        # A name or a color from a project file that got into the page as markup could run script
        # there and call the app; another site could frame the app and have its buttons clicked.
        self.serve()
        html = (self.server.WEB / "index.html").read_text()
        for method, path, code in (("GET", "/", 200), ("GET", "/p/0123456789abcdef/", 200), ("GET", "/web/app.js", 200),
                                   ("GET", "/api/health", 200), ("GET", "/nothing", 404), ("POST", "/api/quit?", 403),
                                   ("PUT", "/api/projects", 501)):
            evil = {"Origin": "https://evil.example"} if code == 403 else {}
            self.assertEqual(self.request(method, path, headers=evil)[0], code, path)
            h = self.headers
            self.assertEqual((h["X-Content-Type-Options"], h["X-Frame-Options"], h["Referrer-Policy"]),
                             ("nosniff", "DENY", "no-referrer"), path)
            policy = dict(part.strip().split(" ", 1) for part in h["Content-Security-Policy"].split(";"))
            self.assertEqual(policy["default-src"], "'self'", path)
            self.assertEqual(policy["frame-ancestors"], "'none'", path)
            self.assertEqual((policy["object-src"], policy["base-uri"], policy["form-action"]), ("'none'", "'none'", "'self'"))
            self.assertEqual(policy["connect-src"], "'self'")
            self.assertEqual(policy["style-src"], "'self' https://fonts.googleapis.com")
            self.assertEqual(policy["font-src"], "https://fonts.gstatic.com")
            self.assertEqual(policy["img-src"], "'self' data: blob:")
            script = policy["script-src"].split()
            self.assertNotIn("'unsafe-inline'", script)
            self.assertEqual(script[:2], ["'self'", "https://cdn.jsdelivr.net"])
            # the one inline block the project page has, its import map, by its hash
            if '<script type="importmap">' in html:
                block = html.split('<script type="importmap">', 1)[1].split("</script>", 1)[0]
                digest = base64.b64encode(hashlib.sha256(block.encode()).digest()).decode()
                self.assertEqual(script[2:], [f"'sha256-{digest}'"], path)
            else:
                self.assertEqual(script[2:], [], path)

    def test_the_policy_follows_the_page_on_disk(self):
        # the pages are read from disk on every request, so the import map can change under a running app
        import shutil
        web = Path(self.data.name) / "web"
        shutil.copytree(self.server.WEB, web)
        with mock.patch.object(self.server, "WEB", web):
            page = web / "index.html"
            page.write_text('<html><script type="importmap">\r\n{"imports": {}}\r\n</script></html>')
            digest = base64.b64encode(hashlib.sha256(b'\n{"imports": {}}\n').digest()).decode()  # line ends as a browser reads them
            self.assertIn(f"script-src 'self' https://cdn.jsdelivr.net 'sha256-{digest}';", self.server.content_security_policy())
            page.write_text("<html><body>no import map</body></html>")
            self.assertIn("script-src 'self' https://cdn.jsdelivr.net;", self.server.content_security_policy())
            page.unlink()
            self.assertIn("script-src 'self' https://cdn.jsdelivr.net;", self.server.content_security_policy())

    def test_text_says_its_encoding(self):
        self.serve()
        for path, ctype in (("/", "text/html; charset=utf-8"), ("/web/app.js", "text/javascript; charset=utf-8"),
                            ("/web/app.css", "text/css; charset=utf-8"), ("/api/health", "application/json")):
            self.request("GET", path)
            self.assertEqual(self.headers["Content-Type"], ctype)

    def test_requests_that_make_no_sense_are_refused_not_crashed_on(self):
        self.serve()
        log = io.StringIO()
        with contextlib.redirect_stderr(log):
            self.assertEqual(self.request("POST", "/")[0], 404)     # were 500 IndexError
            self.assertEqual(self.request("DELETE", "/")[0], 404)
            for body in ("[]", '"x"', "3"):
                status, res = self.request("POST", "/api/projects", body, {"Content-Type": "application/json"})
                self.assertEqual((status, res["error"]), (400, "send the request body as a JSON object"), body)
            c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)  # announces a body it never sends:
            try:                                                                # refused before any of it is read
                c.putrequest("POST", "/api/projects")
                c.putheader("Content-Type", "application/json")
                c.putheader("Content-Length", str(self.server.MAX_BODY + 1))
                c.endheaders()
                r = c.getresponse()
                self.assertEqual((r.status, json.loads(r.read())["error"]), (400, "the request body is too large"))
            finally:
                c.close()
        self.assertEqual(log.getvalue(), "")  # nothing to trace

    def test_a_project_still_opening_asks_the_page_to_wait(self):
        # Another request opened it and its file is still being read. These answered 500
        # ('NoneType' object has no attribute 'plates'): 20 of 21 requests in 170 ms for a 400 MB file.
        from .fixtures import make_project
        self.serve()
        app = self.hub.open(make_project(Path(self.data.name) / "part.3mf"))
        loading = self.server.App(self.hub, app.path)  # as Hub._create has it while load() runs
        self.hub.apps[app.id] = loading
        log = io.StringIO()
        with contextlib.redirect_stderr(log):
            for path in ("project", "runs", "prints", "overview?plate=1"):
                status, res = self.request("GET", f"/api/p/{app.id}/{path}")
                self.assertEqual((status, res), (503, {"error": "the project is still opening"}), path)
            status, res = self.request("GET", "/api/projects")
            self.assertEqual((status, [(p["id"], p["open"]) for p in res["projects"]]), (200, [(app.id, False)]))
            self.assertEqual(self.request("GET", f"/api/projects/{app.id}/thumbnail")[0], 200)
        self.assertEqual(log.getvalue(), "")
        loading.load()
        self.assertEqual(self.request("GET", f"/api/p/{app.id}/project")[0], 200)

    def test_remove_from_list_takes_only_a_project_id(self):
        self.serve()
        victim = Path(self.data.name) / "victim"
        victim.mkdir()
        (victim / "project.json").write_text('{"name": "another tool\'s file"}')
        (Path(self.data.name) / "projects").mkdir(exist_ok=True)
        status, _ = self.request("DELETE", "/api/projects/..%2Fvictim")
        self.assertEqual(status, 404)
        self.assertEqual((victim / "project.json").read_text(), '{"name": "another tool\'s file"}')

    def test_health_says_where_the_code_is(self):
        self.serve()
        self.assertEqual(self.request("GET", "/api/health")[1]["package"], str(self.server.PACKAGE.resolve()))

    def test_a_layer_that_isnt_there(self):
        from .fixtures import make_project
        self.serve()
        app = self.hub.open(make_project(Path(self.data.name) / "part.3mf"))
        run = self.done_run(app)
        analysis = {"layers": [{"index": 0}, {"index": 1}, {"index": 2}]}
        asked = []
        with mock.patch.object(self.server.layers, "load_or_build", lambda folder, plate: analysis), \
                mock.patch.object(self.server.layers, "layer_blob", lambda folder, plate, an, i: asked.append(i) or b"layer"):
            for index, code in (("0", 200), ("2", 200), ("3", 404), ("-1", 404), ("99999", 404), ("x", 400)):
                self.assertEqual(self.request("GET", f"/api/p/{app.id}/runs/{run['id']}/layer/{index}")[0], code, index)
        self.assertEqual(asked, [0, 2])  # -1 read the last layer; 3 was a 500

    def test_the_print_log_takes_only_real_numbers(self):
        from .fixtures import make_project
        self.serve()
        app = self.hub.open(make_project(Path(self.data.name) / "part.3mf"))
        run = self.done_run(app)
        post = lambda **body: self.request("POST", f"/api/p/{app.id}/prints", json.dumps({"run_id": run["id"], **body}),
                                           {"Content-Type": "application/json"})
        for body in ({"actual_s": "nan"}, {"actual_s": "1h", "actual_g": "nan"}, {"actual_s": "1h", "actual_g": "inf"},
                     {"actual_s": "1h", "actual_g": -5}, {"actual_s": -60}, {"actual_s": "1h", "issues": "adhesion"}):
            self.assertEqual(post(**body)[0], 400, body)
        self.assertEqual(self.request("GET", f"/api/p/{app.id}/prints")[1]["prints"], [])
        status, res = post(actual_s="1h02m", actual_g=51.5, issues=["stringing"])
        self.assertEqual((status, [(p["actual_s"], p["actual_g"]) for p in res["prints"]]), (200, [(3720.0, 51.5)]))

    def test_a_server_error_is_logged_with_its_traceback(self):
        self.serve()

        def broken():
            raise RuntimeError("boom")

        self.hub.recent = broken
        log = io.StringIO()
        with contextlib.redirect_stderr(log):  # under `slicer-opt open`, stderr is the app's log file
            status, res = self.request("GET", "/api/projects")
        self.assertEqual((status, res["error"]), (500, "RuntimeError: boom"))
        self.assertIn("GET /api/projects failed:\nTraceback", log.getvalue())
        self.assertIn('raise RuntimeError("boom")', log.getvalue())


@unittest.skipUnless(slicing.cli_path().exists() and V7.exists(), "needs Bambu Studio and the v7 project")
class ServerApi(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.data = tempfile.TemporaryDirectory()
        os.environ["SLICER_OPT_DATA"] = cls.data.name
        import importlib
        from slicer_optimizer import server
        importlib.reload(server)
        cls.server = server
        cls.httpd, cls.hub = server.make_server(port=0)
        cls.base = f"http://127.0.0.1:{cls.httpd.server_address[1]}"
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()
        opened = cls.post_static(cls.base + "/api/projects", {"path": str(V7)})
        cls.pid = opened["id"]
        cls.api = f"/api/p/{cls.pid}"
        if not SLOW:
            cls.drop_panel(cls.api)

    @classmethod
    def drop_panel(cls, api):
        # Opening queues every plate's current settings, the panel's too: two slices of
        # 1-1.5 min that every trial here would wait behind on a cold cache. Removed as the
        # page's Remove does; the worker skips removed runs.
        with urllib.request.urlopen(cls.base + f"{api}/runs", timeout=30) as r:
            runs = json.loads(r.read())["runs"]
        for run in runs:
            if run["plate"] == 3:
                req = urllib.request.Request(cls.base + f"{api}/runs/{run['id']}", method="DELETE")
                urllib.request.urlopen(req, timeout=10).read()

    @classmethod
    def tearDownClass(cls):
        cls.hub.stopping = True
        cls.httpd.shutdown()
        slicing.stop_all()  # a slice still running would outlive the tests
        cls.data.cleanup()

    @staticmethod
    def post_static(url, payload):
        req = urllib.request.Request(url, data=json.dumps(payload).encode(),
                                     headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.loads(r.read())

    def get(self, path):
        with urllib.request.urlopen(self.base + path, timeout=30) as r:
            body = r.read()
            return json.loads(body) if "json" in r.headers.get("Content-Type", "") else body

    def post(self, path, payload):
        req = urllib.request.Request(self.base + path, data=json.dumps(payload).encode(),
                                     headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read())

    def wait_done(self, run_id, timeout=900 if SLOW else 300):
        t0 = time.time()
        while time.time() - t0 < timeout:
            run = self.get(f"{self.api}/runs/{run_id}")
            if run["status"] in ("done", "error"):
                return run
            time.sleep(0.5)
        self.fail(f"run {run_id} not done after {timeout} s")

    def test_project_and_baseline_lid(self):
        info = self.get(f"{self.api}/project")
        self.assertEqual([p["index"] for p in info["plates"]], [1, 2, 3])
        self.assertTrue(all(p["thumbnail"] for p in info["plates"]))
        self.assertEqual(info["disk"], "same")
        runs = self.get(f"{self.api}/runs")["runs"]
        lid = next(r for r in runs if r["plate"] == 1 and r["kind"] == "baseline")
        lid = self.wait_done(lid["id"])
        self.assertEqual(lid["status"], "done")
        self.assertEqual(lid["bambu_studio"], paths.studio_version())
        # the same numbers as a slice of the same bytes outside the app (a cache hit)
        self.assertEqual(lid["metrics"]["total_s"], slicing.slice_file(V7, 1).total_s)
        check_time_model(self, lid["folder"], 1)
        self.assertEqual(lid["metrics"]["noise_s"], 0)
        analysis = self.get(f"{self.api}/runs/{lid['id']}/analysis")
        self.assertAlmostEqual(analysis["bambu_total_s"], lid["metrics"]["total_s"], delta=0.00005 * lid["metrics"]["total_s"])
        blob = self.get(f"{self.api}/runs/{lid['id']}/layer/7")
        n_ext, n_tr = struct.unpack("<II", blob[:8])
        self.assertEqual(len(blob), 8 + 4 * (len(analysis["ext_fields"]) * n_ext + 5 * n_tr))
        self.assertEqual(n_ext, analysis["layers"][7]["ext_count"])

    def test_trial_through_the_api(self):
        run = self.post(f"{self.api}/runs", {"plate": 1, "scope": "plate",
                                      "changes": [{"key": "bridge_speed", "value": "100", "object_id": None}]})
        run = self.wait_done(run["id"])
        base = self.wait_done(next(r for r in self.get(f"{self.api}/runs")["runs"] if r["plate"] == 1 and r["kind"] == "baseline")["id"])
        self.assertEqual(run["bambu_studio"], base["bambu_studio"])
        # −18m50s, measured in P1 with 02.08.04.57 (8670.84 → 7540.84 s) and again with 02.08.02.61 (8663.40 → 7533.37 s)
        self.assertAlmostEqual(run["metrics"]["total_s"] - base["metrics"]["total_s"], -1130.0, delta=5)
        again = self.post(f"{self.api}/runs", {"plate": 1, "scope": "plate",
                                        "changes": [{"key": "bridge_speed", "value": "100", "object_id": None}]})
        self.assertEqual(again["id"], run["id"])  # the same change is one run

    def test_print_log_and_calibration(self):
        runs = self.get(f"{self.api}/runs")["runs"]
        lid = self.wait_done(next(r for r in runs if r["plate"] == 1 and r["kind"] == "baseline")["id"])
        view = self.post(f"{self.api}/prints", {"run_id": lid["id"], "actual_s": lid["metrics"]["total_s"] * 1.05,
                                         "actual_g": 131.5, "outcome": "ok", "issues": ["adhesion"], "kind": "test"})
        self.assertEqual(len(view["prints"]), 1)
        cal = view["calibration"][0]
        self.assertAlmostEqual(cal["time"]["ratio"], 1.05, places=6)
        self.assertEqual(cal["filament"], "Bambu PLA Lite @BBL P2S 0.4 nozzle")
        req = urllib.request.Request(self.base + f"{self.api}/prints/{view['prints'][0]['id']}", method="DELETE")
        with urllib.request.urlopen(req, timeout=10) as r:
            self.assertEqual(json.loads(r.read())["prints"], [])

    def test_rejects_unknown_settings(self):
        req = urllib.request.Request(self.base + f"{self.api}/runs", method="POST",
                                     data=json.dumps({"plate": 1, "changes": [{"key": "brdige_speed", "value": "1"}]}).encode(),
                                     headers={"Content-Type": "application/json"})
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(req, timeout=10)
        self.assertEqual(ctx.exception.code, 400)

    def test_static_files_and_traversal(self):
        self.assertIn(b"Recent projects", self.get("/"))
        self.assertIn(b"Try a change", self.get(f"/p/{self.pid}/"))
        self.assertEqual(self.get(f"/api/projects/{self.pid}/thumbnail")[:8], b"\x89PNG\r\n\x1a\n")
        self.assertEqual(self.get(f"{self.api}/thumbnail/3")[:8], b"\x89PNG\r\n\x1a\n")
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(self.base + "/web/../server.py", timeout=10)
        self.assertIn(ctx.exception.code, (403, 404))

    def test_save_through_the_dialog_route(self):
        # The macOS Save dialog itself needs a click; here it answers like osascript does
        # (a POSIX path, or None for Cancel) and the rest is the real route.
        import hashlib
        run = self.post(f"{self.api}/runs", {"plate": 1, "scope": "plate",
                                             "changes": [{"key": "bridge_speed", "value": "100", "object_id": None}]})
        run = self.wait_done(run["id"])
        original = self.server.choose_save_path
        try:
            with tempfile.TemporaryDirectory() as out:
                asked = {}

                def fake_dialog(start_dir, name):
                    asked.update(start_dir=start_dir, name=name)
                    return str(Path(out) / "lid variant")  # no extension typed

                self.server.choose_save_path = fake_dialog
                res = self.post(f"{self.api}/runs/{run['id']}/save", {"dialog": True})
                saved = Path(res["saved"])
                self.assertEqual(saved.name, "lid variant.3mf")
                self.assertEqual(hashlib.sha256(saved.read_bytes()).hexdigest(), run["sha"])
                self.assertEqual(asked["start_dir"], V7.parent)
                self.assertEqual(asked["name"], "gaveta_painel_v7 - Bridge 100.3mf")
                again = self.post(f"{self.api}/runs/{run['id']}/save", {"dialog": True})  # replace: the dialog asked
                self.assertEqual(again["saved"], res["saved"])
                self.server.choose_save_path = lambda start_dir, name: None
                self.assertEqual(self.post(f"{self.api}/runs/{run['id']}/save", {"dialog": True}), {"cancelled": True})
                self.server.choose_save_path = lambda start_dir, name: str(V7)
                req = urllib.request.Request(self.base + f"{self.api}/runs/{run['id']}/save", method="POST",
                                             data=b'{"dialog": true}', headers={"Content-Type": "application/json"})
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(req, timeout=30)
                self.assertIn("refusing to overwrite the source project", json.loads(ctx.exception.read())["error"])
        finally:
            self.server.choose_save_path = original

    def test_projects_list_and_errors(self):
        listing = self.get("/api/projects")
        self.assertIn(self.pid, [p["id"] for p in listing["projects"]])
        self.assertEqual(self.get("/api/health")["app"], "slicer-optimizer")
        for path, code in (("/api/projects", 400), ("/api/p/0123456789abcdef/project", 404)):
            req = urllib.request.Request(self.base + path, method="POST" if path == "/api/projects" else "GET",
                                         data=json.dumps({"path": "/nowhere/x.3mf"}).encode() if path == "/api/projects" else None,
                                         headers={"Content-Type": "application/json"})
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(req, timeout=10)
            self.assertEqual(ctx.exception.code, code)

    def test_upload_through_the_api(self):
        data = V7.read_bytes()
        req = urllib.request.Request(self.base + "/api/projects/upload", data=data, method="POST",
                                     headers={"X-Filename": "v7%20copy.3mf", "Content-Type": "application/octet-stream"})
        with urllib.request.urlopen(req, timeout=60) as r:
            res = json.loads(r.read())
        self.assertNotEqual(res["id"], self.pid)
        info = self.get(f"/api/p/{res['id']}/project")
        self.assertEqual((info["name"], info["uploaded"]), ("v7 copy.3mf", True))
        # the copy is the same bytes, so its baselines come straight from the slice cache
        runs = self.get(f"/api/p/{res['id']}/runs")["runs"]
        self.assertEqual(sorted(r["plate"] for r in runs), [1, 2, 3])
        if not SLOW:
            self.drop_panel(f"/api/p/{res['id']}")


if __name__ == "__main__":
    unittest.main()
