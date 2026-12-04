"""Server side of the Colors tab: multi-color plates, what their paint is made of, and where
their plastic goes.

The paint is read from the file once per version (paint.py, a few seconds even for
millions of triangles) in a background thread; the page asks again until it's done.
Where the plastic goes comes from each run's analysis (layers.py "filaments").
"""

from __future__ import annotations

import threading
import traceback

from . import paint, slicing
from .project3mf import ProjectError


def _first(settings: dict, key: str, default: float) -> float:
    v = settings.get(key)
    if isinstance(v, list):
        v = v[0] if v else None
    try:
        return float(str(v).split(",")[0])
    except (TypeError, ValueError):
        return default


class PaintReader:
    """Reads the loaded file's paint per plate, in the background, once per version of the file."""

    def __init__(self, app):
        self.app = app
        self.lock = threading.Lock()
        self.state: dict[tuple[str, int], dict] = {}

    def get(self, plate: int) -> dict:
        app = self.app
        sha = app.runs.source_sha
        key = (sha, plate)
        with self.lock:
            st = self.state.get(key)
            if st is None:
                st = self.state[key] = {"status": "reading"}
                threading.Thread(target=self._read, args=(key, app.project), daemon=True,
                                 name=f"paint-{app.id}-{plate}").start()
            return dict(st)

    def _read(self, key: tuple[str, int], project) -> None:
        sha, plate = key
        ps = project.print_settings
        lh, first = _first(ps, "layer_height", 0.2), _first(ps, "initial_layer_print_height", 0.0) or None
        try:
            result = paint.cached(slicing.CACHE / "paint", sha, plate,
                                  lambda: paint.examine(project.source_bytes(), plate, lh, first))
            st = {"status": "done", "result": result}
        except (paint.PaintError, ProjectError, KeyError, ValueError) as e:
            st = {"status": "error", "error": f"The model's paint couldn't be read: {e}"}
        except Exception as e:  # noqa: BLE001 - shown on the page, logged for the developer
            traceback.print_exc()
            st = {"status": "error", "error": f"The model's paint couldn't be read: {e}"}
        with self.lock:
            self.state[key] = st


def register(app) -> None:
    app.paint = PaintReader(app)

    def get_paint(h, route, qs):
        plate = int(qs.get("plate") or 1)
        app.project.plate(plate)  # raises for an unknown plate
        return h._json(app.paint.get(plate))

    app.extensions.update({"GET paint": get_paint})
