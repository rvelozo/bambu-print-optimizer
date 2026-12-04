"""What test prints have shown on this printer: the calibration that limits the Colors adjustments.

Every adjustment that saves plastic on a multi-color print can also spoil it: too thin a
color skin lets the core show through, too little priming smears the last color into the
next. The app measures what each value would save, but recommends only values a test
print has shown to look right on this printer with these filaments. Each record is one
result: what was tested, the value, and how it looked.

    color_depth   a color over a core: "good" means no core showed through at that depth
    prime_volume  a filament after a tool change: "good" means it started cleanly

Records live in one file for the whole app (calibration.json in the data folder), since a
printer and its filaments are the same whatever the project.
"""

from __future__ import annotations

import json
import threading
import time
import uuid
from pathlib import Path

KINDS = ("color_depth", "prime_volume")
VERDICTS = ("good", "shows_core", "bad")


def filament_id(name: str | None, colour: str | None) -> str:
    """How a filament is recognized across projects: its preset name and color."""
    return f"{(name or '?').strip()}|{(colour or '?').strip().upper()}"


def floor(records: list[dict], kind: str, printer: str, surface: str, base: str | None = None) -> float | None:
    """The smallest value recorded as good for this case, or None if nothing is.

    A good value counts only while no failed record sits at or above it: a deeper skin
    that showed the core makes a thinner "good" doubtful, so the floor moves up.
    """
    good = sorted(r["value"] for r in records if r["kind"] == kind and r["printer"] == printer
                  and r["surface"] == surface and (base is None or r.get("base") == base) and r["verdict"] == "good")
    bad = [r["value"] for r in records if r["kind"] == kind and r["printer"] == printer
           and r["surface"] == surface and (base is None or r.get("base") == base) and r["verdict"] != "good"]
    for v in good:
        if not any(b >= v for b in bad):
            return v
    return None


def plate_floor(records: list[dict], kind: str, printer: str, surfaces: list[str], base: str | None = None) -> float | None:
    """The smallest value good for every surface (each color over the core, or each filament
    that starts after a tool change), or None while any of them has no good record."""
    floors = [floor(records, kind, printer, s, base) for s in surfaces]
    if not floors or any(f is None for f in floors):
        return None
    return max(floors)


def proven(value: float, kind: str, records: list[dict], printer: str, surfaces: list[str],
           base: str | None = None, safe: float | None = None) -> bool:
    """Whether a value has been shown to look right. `safe` is the value that needs no test
    (the file's own prime volume; color depth 0, no limit)."""
    if safe is not None and value == safe:
        return True
    if kind == "color_depth" and value == 0:
        return True
    f = plate_floor(records, kind, printer, surfaces, base)
    return f is not None and value >= f


class Calibrations:
    """calibration.json: the records, added and removed from the Colors tab."""

    def __init__(self, path: Path):
        self.path = path
        self.lock = threading.RLock()
        self.records: list[dict] = []
        if path.exists():
            try:
                self.records = json.loads(path.read_text()).get("records", [])
            except ValueError:
                self.records = []

    def save(self) -> None:
        with self.lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps({"records": self.records}, indent=1))
            tmp.replace(self.path)

    def add(self, kind: str, printer: str, surface: str, value: float, verdict: str, base: str | None = None,
            note: str = "", labels: dict | None = None) -> dict:
        if kind not in KINDS:
            raise ValueError(f"unknown kind of test: {kind}")
        if verdict not in VERDICTS:
            raise ValueError(f"unknown result: {verdict}")
        rec = {"id": uuid.uuid4().hex[:10], "kind": kind, "printer": printer, "surface": surface, "base": base,
               "value": float(value), "verdict": verdict, "note": note, "date": time.strftime("%Y-%m-%d"),
               "labels": labels or {}}
        with self.lock:
            self.records.append(rec)
            self.save()
        return rec

    def remove(self, rid: str) -> None:
        with self.lock:
            self.records = [r for r in self.records if r["id"] != rid]
            self.save()

    def for_printer(self, printer: str) -> list[dict]:
        with self.lock:
            return [dict(r) for r in self.records if r["printer"] == printer]
