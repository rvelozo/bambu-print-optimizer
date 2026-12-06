"""The print log: what really happened when a sliced file was printed.

Each entry links a print to the run that was sliced (its estimate) and records
what the printer and a scale said: actual time, actual weight, the outcome,
any issues, and whether it was a real part or a test piece (an adhesion test,
a coupon). The calibration turns finished prints into a correction per printer
and filament: "your prints take 4% longer than the slicer's estimate (3 prints,
+2% to +6%)". Only real entries count; nothing here is estimated.

The app and `slicer-opt log` both write the same file, each from its own
process. So the list is read again whenever the file changed, and before every
change: an entry the other one added is neither missing from the page nor
written over.
"""

from __future__ import annotations

import math
import re
import statistics
import threading
import time
import uuid
from pathlib import Path

from . import stores

ISSUES = ["adhesion", "warping", "stringing", "under-extrusion", "over-extrusion", "layer shift",
          "fit too tight", "fit too loose", "bridges sag", "surface", "supports needed", "jam"]
OUTCOMES = ["ok", "partial", "failed"]
KINDS = ["part", "test"]


def parse_duration(text: str | float | int) -> float:
    """'2h10m', '2h 10m 30s', '2:10', '2:10:30', '130m', '7800s' or plain seconds."""
    if isinstance(text, bool):
        raise ValueError(f"can't read {text!r} as a duration (try 2h10m)")
    if isinstance(text, (int, float)):
        return _finite(float(text), text)
    s = str(text).strip().lower().replace(" ", "")
    if not s:
        raise ValueError("empty duration")
    if ":" in s:
        try:
            parts = [_finite(float(p), text) for p in s.split(":")]
        except ValueError:
            raise ValueError(f"can't read {text!r} as a duration (try 2h10m or 2:10)") from None
        if len(parts) == 2:
            return parts[0] * 3600 + parts[1] * 60
        if len(parts) == 3:
            return parts[0] * 3600 + parts[1] * 60 + parts[2]
        raise ValueError(f"can't read {text!r} as a duration")
    m = re.fullmatch(r"(?:(\d+(?:\.\d+)?)h)?(?:(\d+(?:\.\d+)?)m(?:in)?)?(?:(\d+(?:\.\d+)?)s)?", s)
    if m and any(m.groups()):
        h, mi, sec = (float(x) if x else 0.0 for x in m.groups())
        return h * 3600 + mi * 60 + sec
    try:
        return _finite(float(s), text)
    except ValueError:
        raise ValueError(f"can't read {text!r} as a duration (try 2h10m)") from None


def _finite(value: float, text) -> float:
    """float() also reads "nan" and "inf", which are no times or weights, and which a browser
    can't read back from the log."""
    if not math.isfinite(value):
        raise ValueError(f"can't read {text!r} as a number")
    return value


def _number(value) -> float | None:
    """A stored time or weight as it can be used: None for anything that isn't a positive, finite number."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) and value > 0 else None


class PrintLog:
    def __init__(self, folder: Path):
        self.file = Path(folder) / "prints.json"
        self.lock = threading.RLock()
        self._items: list[dict] = []
        self._seen: tuple | None = ()  # the file as last read or written: (time, size), None for no file
        self._refresh()

    def _stamp(self) -> tuple | None:
        try:
            st = self.file.stat()
        except OSError:
            return None
        return (st.st_mtime_ns, st.st_size)

    def _refresh(self) -> None:
        """Read the file again if it isn't the one last read or written here."""
        stamp = self._stamp()
        if stamp == self._seen:
            return
        prints = stores.read_json(self.file, {}, "print log").get("prints")
        items = [i for i in prints if isinstance(i, dict) and "id" in i] if isinstance(prints, list) else []
        for i in items:  # entries from before nan and inf were refused
            for k in ("actual_s", "actual_g"):
                if i.get(k) is not None:
                    i[k] = _number(i[k])
        self._items, self._seen = items, self._stamp()

    @property
    def items(self) -> list[dict]:
        """The entries as the file has them now."""
        with self.lock:
            self._refresh()
            return self._items

    def save(self) -> None:
        with self.lock:
            stores.write_json(self.file, {"prints": self._items}, allow_nan=False)
            self._seen = self._stamp()

    def add(self, entry: dict) -> dict:
        outcome = entry.get("outcome", "ok")
        if outcome not in OUTCOMES:
            raise ValueError(f"outcome must be one of {', '.join(OUTCOMES)}")
        kind = entry.get("kind", "part")
        if kind not in KINDS:
            raise ValueError(f"kind must be one of {', '.join(KINDS)}")
        issues = entry.get("issues") or []
        if not isinstance(issues, list) or not all(isinstance(i, str) for i in issues):
            raise ValueError("issues must be a list of words")
        issues = [i for i in issues if i]
        actual_s = parse_duration(entry["actual_s"]) if entry.get("actual_s") not in (None, "") else None
        if actual_s is not None and actual_s <= 0:
            raise ValueError("actual time must be positive")
        actual_g = None
        if entry.get("actual_g") not in (None, ""):
            try:
                if isinstance(entry["actual_g"], bool):
                    raise ValueError
                actual_g = _finite(float(entry["actual_g"]), entry["actual_g"])
            except (TypeError, ValueError):
                raise ValueError(f"can't read {entry['actual_g']!r} as a weight in grams") from None
            if actual_g <= 0:
                raise ValueError("actual weight must be positive")
        item = {
            "id": uuid.uuid4().hex[:10], "created": time.time(),
            "date": entry.get("date") or time.strftime("%Y-%m-%d"),
            "kind": kind, "plate": entry.get("plate"), "run_id": entry.get("run_id"),
            "label": entry.get("label", ""), "sha": entry.get("sha"),
            "bambu_studio": entry.get("bambu_studio"),  # the slicer version whose estimate predicted_s is
            "printer": entry.get("printer"), "filament": entry.get("filament"),
            "predicted_s": entry.get("predicted_s"), "predicted_g": entry.get("predicted_g"),
            "actual_s": actual_s, "actual_g": actual_g,
            "outcome": outcome, "issues": issues, "note": entry.get("note", ""),
        }
        with self.lock:
            self._refresh()  # what the app or the command line added since
            self._items.append(item)
            self.save()
        return item

    def remove(self, item_id: str) -> bool:
        with self.lock:
            self._refresh()
            n = len(self._items)
            self._items = [i for i in self._items if i["id"] != item_id]
            self.save()
            return len(self._items) < n

    def calibration(self) -> list[dict]:
        """Actual vs the slicer's estimate per printer and filament, from finished prints."""
        groups: dict[tuple, dict] = {}
        for p in self.items:
            if p.get("outcome") == "failed":
                continue
            key = (p.get("printer"), p.get("filament"))
            g = groups.setdefault(key, {"printer": key[0], "filament": key[1], "time": [], "weight": []})
            if p.get("actual_s") and p.get("predicted_s"):
                g["time"].append(p["actual_s"] / p["predicted_s"])
            if p.get("actual_g") and p.get("predicted_g"):
                g["weight"].append(p["actual_g"] / p["predicted_g"])
        out = []
        for g in groups.values():
            row = {"printer": g["printer"], "filament": g["filament"]}
            for k in ("time", "weight"):
                v = g[k]
                row[k] = None if not v else {"ratio": statistics.median(v), "n": len(v), "lo": min(v), "hi": max(v)}
            if row["time"] or row["weight"]:
                out.append(row)
        return out
