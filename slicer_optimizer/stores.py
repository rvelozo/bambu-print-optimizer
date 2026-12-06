"""The app's small JSON files: read without taking the app down, written without leaving half a file.

A store that can't be read (a half-written file after a crash, a sync conflict, a
hand edit gone wrong) is moved aside under a dated name and the app starts with
an empty one, saying which file it was. Nothing is deleted. Writes go through a
temporary file of their own in the same folder and replace the store in one step,
so a reader never sees a partial file and two writers never share a temp name.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from pathlib import Path


def read_json(path: Path, default, what: str = "file"):
    """The JSON in path, or default when it's missing, unreadable or of another shape
    (a list where an object belongs). An unusable file is kept beside it as
    <name>.bad-<date>, never overwritten."""
    try:
        text = path.read_text()
    except FileNotFoundError:
        return default
    except (OSError, UnicodeDecodeError) as e:
        return _set_aside(path, default, what, str(e))
    try:
        data = json.loads(text)
    except ValueError as e:
        return _set_aside(path, default, what, str(e))
    if not isinstance(data, type(default)):
        return _set_aside(path, default, what, f"holds a {type(data).__name__}, not a {type(default).__name__}")
    return data


def _set_aside(path: Path, default, what: str, why: str):
    bad = path.with_name(f"{path.name}.bad-{time.strftime('%Y%m%d-%H%M%S')}")
    try:
        os.replace(path, bad)
        kept = f"kept as {bad.name}"
    except OSError:
        kept = "left in place"
    print(f"slicer-opt: the {what} in {path} couldn't be read ({why}); {kept}, starting with an empty one",
          file=sys.stderr, flush=True)
    return default


def write_json(path: Path, obj, indent: int | None = 1, allow_nan: bool = True) -> None:
    """Replace path with obj as JSON, in one step. allow_nan=False refuses NaN and
    infinity, which a browser's JSON parser rejects."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(obj, f, indent=indent, allow_nan=allow_nan)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
