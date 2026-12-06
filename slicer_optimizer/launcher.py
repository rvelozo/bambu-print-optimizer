"""Start the app if it isn't running, open projects in it, and show them in the browser.

Used by `slicer-opt open` and by the macOS launcher (macos/make-app.sh), which
runs without a terminal: then problems are shown in a macOS alert.

An app that was started before its code changed (an update, a commit) keeps
running the old code while the pages it serves come from disk. Opening a project
then restarts it, unless it has slices waiting or running: those would start
again from zero, so it keeps running and its pages say why.

Only an app that runs this copy of the tool is restarted. One started from
another copy (a checkout and an installed command, say) is used as it is:
"different code" there doesn't mean "older code", and each copy's `open` would
replace the other's app in turn.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
import webbrowser
from pathlib import Path

from . import paths

LOG = paths.log_file()
PACKAGE = Path(__file__).resolve().parent  # this copy of the tool
ALERT = ["on run argv", 'display alert "Slicer optimizer" message (item 1 of argv) as warning', "end run"]
UNREACHABLE = (urllib.error.URLError, ConnectionError, TimeoutError, OSError)


class LaunchError(RuntimeError):
    pass


def _request(url: str, payload: dict | None = None, timeout: float = 30):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"} if data else {},
                                 method="POST" if data is not None else "GET")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def health(base: str) -> dict | None:
    """What /api/health says, or None if nothing answers."""
    try:
        return _request(f"{base}/api/health", timeout=2)
    except (urllib.error.URLError, ConnectionError, TimeoutError, OSError, ValueError):
        return None


def _busy(base: str, info: dict) -> int | None:
    """Slices waiting or running in the app at `base` (None if it can't say)."""
    if isinstance(info.get("busy"), int):
        return info["busy"]
    try:  # an app from before 2026-10-23 has no "busy" in /api/health; its projects list counts them
        waiting = _request(f"{base}/api/projects", timeout=5).get("waiting")
    except (urllib.error.URLError, ConnectionError, TimeoutError, OSError, ValueError):
        return None
    return waiting if isinstance(waiting, int) else None


def _quit(base: str, wait_s: float) -> None:
    """Ask the app to quit and wait until it has let go of its data folder (server.lock)."""
    from .server import running_instance
    req = urllib.request.Request(f"{base}/api/quit", data=b"", method="POST")  # bodyless: no Content-Type
    try:
        urllib.request.urlopen(req, timeout=10).read()
    except (urllib.error.URLError, ConnectionError, TimeoutError, OSError):
        pass  # it may close the connection as it stops
    t0 = time.monotonic()
    while running_instance() is not None:
        if time.monotonic() - t0 > wait_s:
            raise LaunchError(f"the running app didn't stop within {wait_s:.0f} s; quit it from its page and try again")
        time.sleep(0.1)


def other_copy(info: dict) -> str | None:
    """Where the running app's code is, if that is another copy of the tool than this one.
    An app from before 2026-12-06 doesn't say where its code is: it counts as this copy."""
    package = info.get("package")
    if not isinstance(package, str) or not package or not Path(package).is_dir():
        return None  # unknown, or its folder is gone: its pages can't be served any more either
    return None if paths.same_file(package, PACKAGE) else package


def restart_if_stale(base: str, wait_s: float = 30) -> bool:
    """Quit the app at `base` if it runs older code than what's on disk and has nothing to slice.
    True if it was stopped (start it again)."""
    from .server import code_fingerprint
    info = health(base)
    if info is None or info.get("code") == code_fingerprint():
        return False
    elsewhere = other_copy(info)
    if elsewhere is not None:
        print(f"slicer-opt: the running app is another copy of this tool ({elsewhere}); using it as it is "
              "(quit it first to start this copy instead)", file=sys.stderr)
        return False
    busy = _busy(base, info)
    if busy is None or busy > 0:
        what = f"{busy} slice{'s' if busy != 1 else ''} waiting" if busy else "slices it may be running"
        print(f"slicer-opt: the running app is older than this code, but it has {what}; it keeps running "
              "(quit it and open it again to update)", file=sys.stderr)
        return False
    _quit(base, wait_s)
    LOG.parent.mkdir(parents=True, exist_ok=True)
    with open(LOG, "a") as log:
        log.write(f"\n--- {time.strftime('%Y-%m-%d %H:%M:%S')} restarted: its code changed "
                  f"({info.get('code') or 'no fingerprint'} -> {code_fingerprint()})\n")
    return True


def running(base: str) -> bool:
    """True if this app answers at `base`; LaunchError if something else holds the port."""
    try:
        info = _request(f"{base}/api/health", timeout=2)
    except urllib.error.HTTPError as e:
        raise LaunchError(f"another program is using {base}; start this app with --port") from e
    except (urllib.error.URLError, ConnectionError, TimeoutError, OSError):
        return False
    except ValueError as e:
        raise LaunchError(f"another program is using {base}; start this app with --port") from e
    if not isinstance(info, dict) or info.get("app") != "slicer-optimizer":
        raise LaunchError(f"another program is using {base}; start this app with --port")
    return True


def start_server(port: int) -> None:
    """Start `serve` in the background, logging to paths.log_file()."""
    LOG.parent.mkdir(parents=True, exist_ok=True)
    pkg_root = str(Path(__file__).resolve().parent.parent)
    env = {**os.environ, "PYTHONPATH": pkg_root + (os.pathsep + os.environ["PYTHONPATH"] if os.environ.get("PYTHONPATH") else "")}
    with open(LOG, "ab") as log:
        log.write(f"\n--- {time.strftime('%Y-%m-%d %H:%M:%S')} starting on port {port}\n".encode())
        detach = ({"creationflags": subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP}
                  if paths.WINDOWS else {"start_new_session": True})
        subprocess.Popen([sys.executable, "-m", "slicer_optimizer", "serve", "--port", str(port)],
                         stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                         cwd=str(Path.home()), env=env, **detach)


def ensure_running(port: int, wait_s: float = 20) -> str:
    from .server import running_instance
    other = running_instance()
    if other and other.get("port") and running(f"http://127.0.0.1:{other['port']}"):
        base = f"http://127.0.0.1:{other['port']}"  # already running, maybe on another port
        if not restart_if_stale(base):
            return base
        port = other["port"]  # where its open pages expect it
    else:
        base = f"http://127.0.0.1:{port}"
        if running(base):
            return base
    start_server(port)
    t0 = time.monotonic()
    while time.monotonic() - t0 < wait_s:
        time.sleep(0.25)
        if running(base):
            return base
    raise LaunchError(f"the app didn't start within {wait_s:.0f} s; see {LOG}")


def open_projects(files: list[str], port: int = 8765, browser: bool = True) -> list[str]:
    """Open each file in the app; returns the pages to show (the home page if no file)."""
    base = ensure_running(port)
    pages, problems = [], []
    for f in files:
        try:
            res = _request(f"{base}/api/projects", {"path": str(Path(f).expanduser().resolve())}, timeout=120)
            pages.append(f"{base}/p/{res['id']}/")
        except urllib.error.HTTPError as e:
            try:
                msg = json.loads(e.read()).get("error") or str(e)
            except (ValueError, AttributeError):
                msg = str(e)
            finally:
                e.close()
            problems.append(f"{Path(f).name}: {msg}")
        except UNREACHABLE as e:  # it stopped, or took too long: say so instead of a traceback nobody sees
            problems.append(f"{Path(f).name}: the app didn't answer ({getattr(e, 'reason', None) or e})")
    if not pages:
        pages = [f"{base}/"]
    if browser:
        for page in pages:
            webbrowser.open(page)
    if problems:
        raise LaunchError("\n".join(problems))
    return pages


def alert(message: str) -> None:
    """A macOS alert, for when there's no terminal to print to."""
    if not paths.MAC:
        return
    # the message can start with a file's name, and a name can start with "-": see osascript_command
    subprocess.run(paths.osascript_command(ALERT, [message]), capture_output=True)
