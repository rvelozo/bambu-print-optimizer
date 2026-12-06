"""Slice with the slicer's command line and read what it reports.

Each slice runs in its own temporary folder (Bambu Studio writes result.json
into its working directory) on a private copy of the project, so the user's
file is never handed to the CLI. Results are cached by the exact bytes of the
project, the plate number and the slicer's tag (its version).

Bambu Studio reports its numbers in result.json. Snapmaker Orca writes none on
macOS, so its numbers come from the end of the G-code it wrote: total time,
grams per filament, tool changes and layers (no time per feature: the app's time
model adds that). Both end up in meta.json as the same "measured" record.

Repeat slices of the same bytes are not always identical: on the v7 panel the
time estimate varied by 13.8 s over four runs (grams did not), while the lid and
rails were identical every time; Snapmaker Orca's tree supports moved a painted
owl by 0.16 g and 15 s. So every real slice of the same bytes is kept as a
sample, and a result carries the spread of its samples.

A slice of a large painted model takes minutes and gigabytes of memory, so only
one runs at a time on this machine: a lock file in the system's temporary
folder, shared by the app, the command line and the tests whatever cache each
of them uses. A process takes its turn before it looks in the cache for good,
slices and puts the result in place, so two that want the same bytes slice them
once.
"""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import os
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import uuid
import zipfile
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from . import paths, slicers, stores

CACHE = paths.cache_dir()


class SliceError(RuntimeError):
    pass


def cli_path(slicer: slicers.Slicer | None = None) -> Path:
    return (slicer or slicers.BAMBU).cli()


def studio_version(slicer: slicers.Slicer | None = None) -> str:
    """The slicer's tag (Bambu Studio: its version), or SliceError if it isn't installed."""
    slicer = slicer or slicers.BAMBU
    v = slicer.tag()
    if v is None:
        raise SliceError(f"{slicer.name} not found at {slicer.cli()}: {slicer.setup_hint()}")
    return v


@dataclass
class SliceResult:
    plate: int
    total_s: float  # what the slicer shows as total time (Bambu: including heating and calibration)
    model_s: float  # printing the model only
    grams: float
    feature_s: dict[str, float]
    objects: list[dict]
    sha256: str
    wall_s: float  # how long slicing took
    cached: bool = False
    warning: str = ""
    folder: Path | None = field(default=None, repr=False)
    samples: int = 1
    noise_s: float | None = None  # max - min of total_s over samples; None with one sample
    filament_g: dict[int, float] = field(default_factory=dict)  # grams per filament slot (1-based)
    version: str | None = None  # the tag of the slicer that sliced it
    tool_changes: int | None = None
    layers: int | None = None
    # presets a re-basing slicer couldn't be given because they aren't installed ("process X"):
    # the slice then uses the file's own values for that kind of setting, unlike the slicer's window
    rebase_missing: list[str] = field(default_factory=list)
    noise_g: float | None = None  # max - min of grams over samples; None with one sample

    @property
    def support_s(self) -> float:
        return sum(v for k, v in self.feature_s.items() if k.startswith("Support"))

    @property
    def gcode_path(self) -> Path | None:
        if self.folder is None:
            return None
        p = self.folder / f"plate_{self.plate}.gcode.gz"
        return p if p.exists() else None

    @property
    def tolerance_s(self) -> float:
        """Time differences up to this are indistinguishable from repeat-slice noise."""
        if not self.noise_s:
            return 0.5
        return max(3 * self.noise_s, 0.002 * self.total_s)

    @property
    def tolerance_g(self) -> float:
        """Weight differences up to this are indistinguishable from repeat-slice noise.

        Bambu Studio's repeats weigh the same, so this is the 0.005 g of its rounding. Snapmaker
        Orca's tree supports move the weight too (a painted owl: 441.70 to 442.02 g over four
        slices of the same file), and a setting must not be credited with that."""
        if not self.noise_g:
            return 0.005
        return max(3 * self.noise_g, 0.005)

    def same_as(self, other: "SliceResult", tol_s: float | None = None, tol_g: float | None = None) -> bool:
        tol = max(self.tolerance_s, other.tolerance_s) if tol_s is None else tol_s
        tol_g = max(self.tolerance_g, other.tolerance_g) if tol_g is None else tol_g
        if abs(self.total_s - other.total_s) > tol or abs(self.grams - other.grams) > tol_g:
            return False
        keys = set(self.feature_s) | set(other.feature_s)
        return all(abs(self.feature_s.get(k, 0) - other.feature_s.get(k, 0)) <= tol for k in keys)


# ---- what a slice measured ---------------------------------------------------------------

def _plate_entry(result: dict, plate: int) -> dict:
    entry = next((p for p in result.get("sliced_plates", []) if p.get("id") == plate), None)
    if entry is None:
        raise SliceError(f"result.json has no plate {plate}: {result.get('error_string')}")
    return entry


def measured_from_result(result: dict, plate: int) -> dict:
    """Bambu Studio's result.json, as the measured record."""
    entry = _plate_entry(result, plate)
    return {
        "source": "result.json",
        "total_s": float(entry["total_predication"]),
        "model_s": float(entry["main_predication"]),
        "grams": float(sum(f.get("total_used_g", 0.0) for f in entry.get("filaments", []))),
        "filament_g": {str(int(f["id"])): float(f.get("total_used_g", 0.0)) for f in entry.get("filaments", []) if "id" in f},
        "feature_s": {k: float(v) for k, v in entry.get("feature_type_times", {}).items()},
        "objects": [{"name": o.get("name"), "bbox": o.get("bbox")} for o in entry.get("objects", [])],
        "warning": entry.get("warning_message", "") or "",
        "tool_changes": None,
        "layers": None,
    }


def measured_from_gcode(gcode: Path) -> dict:
    """Snapmaker Orca's own numbers from the end of its G-code, as the measured record."""
    from . import gcode as gc
    _, totals = gc.read_tail(gcode)
    if "time" not in totals:
        raise SliceError(f"{gcode.name} has no estimated printing time")
    each = totals.get("filament_g_each") or []
    grams = totals.get("filament_g", sum(each))
    return {
        "source": "gcode",
        "total_s": float(totals["time"]),
        "model_s": float(totals["time"]),
        "grams": float(grams),
        "filament_g": {str(i + 1): float(g) for i, g in enumerate(each) if g > 0},
        "feature_s": {},  # Orca reports none; the app's time model adds them
        "objects": [],
        "warning": "",
        # the prime tower's count of changes: a plate without a tower has no such line (None, not 0)
        "tool_changes": int(totals["tool_changes"]) if "tool_changes" in totals else None,
        "layers": int(totals["layers"]) if "layers" in totals else None,
    }


def _sample(measured: dict, wall_s: float) -> dict:
    return {"total_s": measured["total_s"], "grams": measured["grams"],
            "feature_s": dict(measured["feature_s"]), "wall_s": round(wall_s, 2)}


def _from_measured(m: dict, plate: int, sha: str, wall_s: float, cached: bool, folder: Path,
                   samples: list[dict], version: str | None = None,
                   rebase_missing: list[str] | None = None) -> SliceResult:
    totals = [x["total_s"] for x in samples]
    grams = [x["grams"] for x in samples if isinstance(x.get("grams"), (int, float))]
    return SliceResult(
        plate=plate, total_s=m["total_s"], model_s=m["model_s"], grams=m["grams"],
        feature_s=dict(m["feature_s"]), objects=list(m.get("objects") or []), sha256=sha, wall_s=wall_s,
        cached=cached, warning=m.get("warning") or "", folder=folder, samples=len(samples),
        noise_s=(max(totals) - min(totals)) if len(totals) > 1 else None,
        filament_g={int(k): float(v) for k, v in (m.get("filament_g") or {}).items()},
        version=version, tool_changes=m.get("tool_changes"), layers=m.get("layers"),
        rebase_missing=list(rebase_missing or []),
        noise_g=(max(grams) - min(grams)) if len(grams) > 1 and len(grams) == len(samples) else None,
    )


_FOLDER = re.compile(r"[0-9a-f]{24}-p\d+-(.+)")


def version_of_folder(folder: str | os.PathLike | None) -> str | None:
    """The slicer tag in a cache folder's name (`<sha>-p<plate>-<tag>`)."""
    m = _FOLDER.fullmatch(Path(folder).name) if folder else None
    return m.group(1) if m else None


META = "meta.json"
USED = "used"   # touched each time the cache answers with this folder (see _created)


def _read_meta(folder: Path) -> dict:
    """A cache folder's record; {} when it has none or it can't be read (a write cut short by a
    full disk or a kill): the folder then counts as not sliced, never as an error."""
    try:
        meta = json.loads((folder / META).read_text())
    except (OSError, ValueError):
        return {}
    return meta if isinstance(meta, dict) else {}


def _write_meta(folder: Path, meta: dict) -> None:
    """Replace the folder's record in one step: a reader sees the old one or the new one."""
    stores.write_json(folder / META, meta, indent=None)


def _measured_of_folder(folder: Path, plate: int, meta: dict) -> dict | None:
    if isinstance(meta.get("measured"), dict):
        return meta["measured"]
    try:
        return measured_from_result(json.loads((folder / "result.json").read_text()), plate)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, SliceError):
        return None


def folder_complete(folder: str | os.PathLike | None) -> bool:
    """Whether a cache folder holds a finished slice (its numbers and its record)."""
    if not folder:
        return False
    folder = Path(folder)
    meta = _read_meta(folder)
    return bool(meta.get("samples")) and (bool(meta.get("measured")) or (folder / "result.json").exists())


def load_result(folder: str | os.PathLike, plate: int) -> SliceResult | None:
    """A slice already in the cache, read from its own folder; None if it isn't complete.

    Never slices: this is how stored runs get new metrics after an update, and the
    folder may be from another slicer version than the installed one.
    """
    folder = Path(folder)
    meta = _read_meta(folder)
    samples = meta.get("samples") or []
    m = _measured_of_folder(folder, plate, meta)
    if not samples or m is None:
        return None
    return _from_measured(m, plate, meta.get("sha256", ""), samples[0]["wall_s"], True, folder, samples,
                          meta.get("version") or version_of_folder(folder), meta.get("rebase_missing"))


# ---- running the command line ------------------------------------------------------------

_running: set[subprocess.Popen] = set()
_stopped: set[subprocess.Popen] = set()   # those this app asked to stop, as opposed to those that died


def stop_all() -> int:
    """Stop slices in progress (the app is quitting). Returns how many were stopped."""
    procs = list(_running)
    for p in procs:
        _stopped.add(p)
        p.terminate()
    for p in procs:
        try:
            p.wait(timeout=5)
        except subprocess.TimeoutExpired:
            p.kill()
    return len(procs)


def _ended_by_signal(slicer: slicers.Slicer, plate: int, proc: subprocess.CompletedProcess, asked: bool) -> str:
    """What to say of a slicer that a signal ended: stopped when this app sent it, crashed otherwise
    (a malformed value in the file made Snapmaker Orca abort, and that read "was stopped")."""
    if asked:
        return f"slicing plate {plate} was stopped"
    try:
        name = signal.Signals(-proc.returncode).name
    except ValueError:
        name = str(-proc.returncode)
    tail = _tail(proc)
    return f"{slicer.name} crashed while slicing plate {plate} (signal {name})" + (f": {tail}" if tail else "")


LOCK = Path(tempfile.gettempdir()) / "slicer-optimizer-slicing.lock"


@contextmanager
def _one_at_a_time():
    """One slice at a time on this machine (the app, the command line and the tests each wait).
    Not to be taken twice by one thread: the second wait would never end."""
    fd = os.open(LOCK, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        while not paths.try_lock(fd):
            time.sleep(0.5)
        yield
    finally:
        os.close(fd)


def _datadir(slicer: slicers.Slicer) -> Path:
    """A settings folder of the app's own, so the slicer never reads or writes the user's."""
    d = CACHE / f"{slicer.id}-datadir"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _settings_of(data: bytes) -> dict:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            settings = json.loads(z.read("Metadata/project_settings.config"))
    except (KeyError, ValueError, RecursionError, *slicers.UNREADABLE):
        return {}
    return settings if isinstance(settings, dict) else {}


def _rebase_missing(data: bytes, slicer: slicers.Slicer) -> list[str]:
    """What a slice of these bytes is not brought up to date with (rebase.sources), as things are
    installed now; [] for a slicer that slices the file as it is."""
    if not slicer.rebases:
        return []
    from . import rebase
    return rebase.missing(_settings_of(data), slicer)


def command(data: bytes, plate: int, work: Path, src: Path, slicer: slicers.Slicer) -> list[str]:
    """The command line that slices this project as the slicer's app would."""
    cmd = [str(slicer.cli())]
    if slicer is slicers.SNAPMAKER:
        from . import rebase
        cmd += ["--datadir", str(_datadir(slicer))]
        settings = _settings_of(data)
        src_presets = rebase.sources(settings, slicer)
        if src_presets["machine"] or src_presets["process"]:
            defaults = builtin_defaults(slicer)
            if not defaults:
                # the re-base files would lack every setting no preset names, and the slice would
                # be filed as an ordinary one
                raise SliceError(f"{slicer.name} didn't give its built-in settings (exporting a bare model with it "
                                 "failed), so the project can't be brought up to date as its window would")
            cmd += rebase.arguments(settings, slicer, defaults, work)
    return cmd + ["--slice", str(plate), "--outputdir", str(work), str(src)]


def _run_cli(data: bytes, plate: int, timeout: float,
             slicer: slicers.Slicer = slicers.BAMBU) -> tuple[Path, dict, str, float]:
    """Slice in a fresh folder; the caller holds the one-at-a-time lock (the folder is made once
    the turn has come, so its age is that of the slice and never of the wait).
    Returns (folder, measured record, log, seconds)."""
    (CACHE / "slices").mkdir(parents=True, exist_ok=True)
    if not cli_path(slicer).exists():
        raise SliceError(f"{slicer.name} not found at {cli_path(slicer)}: {slicer.setup_hint()}")
    slicers.forget_stamps()   # a slice takes its presets from the slicer as it is this moment, not a second ago
    work = Path(tempfile.mkdtemp(prefix="work-", dir=CACHE / "slices"))
    try:
        src = work / "input.3mf"
        src.write_bytes(data)
        t0 = time.monotonic()
        # errors="replace": a log line that isn't valid text must not fail a slice that worked
        popen = subprocess.Popen(command(data, plate, work, src, slicer), cwd=work, stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, text=True, errors="replace")
        _running.add(popen)
        try:
            out, err = popen.communicate(timeout=timeout)
        except subprocess.TimeoutExpired as e:
            popen.kill()
            popen.communicate()
            raise SliceError(f"slicing plate {plate} took longer than {timeout:.0f} s") from e
        finally:
            _running.discard(popen)
            asked = popen in _stopped
            _stopped.discard(popen)
        wall = time.monotonic() - t0
        proc = subprocess.CompletedProcess(popen.args, popen.returncode, out, err)
        log = (proc.stdout or "") + (proc.stderr or "")
        gcode = work / f"plate_{plate}.gcode"
        if slicer is slicers.BAMBU:
            if proc.returncode < 0 and not (work / "result.json").exists():
                raise SliceError(_ended_by_signal(slicer, plate, proc, asked))
            rpath = work / "result.json"
            if not rpath.exists():
                raise SliceError(f"Bambu Studio wrote no result (exit {proc.returncode}): {_tail(proc)}")
            result = json.loads(rpath.read_text())
            if result.get("return_code", proc.returncode) != 0:
                raise SliceError(f"Bambu Studio failed on plate {plate}: {result.get('error_string')} {_tail(proc)}")
            measured = measured_from_result(result, plate)
        else:
            if proc.returncode < 0:
                raise SliceError(_ended_by_signal(slicer, plate, proc, asked))
            if proc.returncode != 0 or not gcode.exists():
                raise SliceError(f"{slicer.name} failed on plate {plate} (exit {proc.returncode}): {_tail(proc)}")
            measured = measured_from_gcode(gcode)
        if not gcode.exists():
            # numbers without toolpaths: kept, the folder would answer every later request and fail each one
            raise SliceError(f"{slicer.name} reported plate {plate} sliced but wrote no G-code "
                             f"(exit {proc.returncode}): {_tail(proc)}")
        for f in work.glob("uptodate-*.json"):
            f.unlink()
        src.unlink()
        return work, measured, log, wall
    except BaseException:
        shutil.rmtree(work, ignore_errors=True)
        raise


def _held(folder: Path, plate: int, missing: list[str]) -> tuple[list[dict], dict] | None:
    """A finished slice in this cache folder as (samples, measured record); None when there is
    none, its record can't be read, or it was sliced with other presets missing than now (a preset
    installed since would otherwise never be used for these bytes)."""
    meta = _read_meta(folder)
    samples = meta.get("samples")
    if not isinstance(samples, list) or not samples:
        return None
    measured = _measured_of_folder(folder, plate, meta)
    if measured is None or (meta.get("rebase_missing") or []) != missing:
        return None
    return samples, measured


def _install(work: Path, folder: Path) -> None:
    """Put a finished slice in its place in the cache. A folder already there (a slice asked for
    again, or one that never finished) is moved aside and removed afterwards: the place is empty
    for the time of two renames, and whoever reads the old files keeps them until done."""
    old = None
    if folder.exists():
        old = folder.with_name(f"work-old-{uuid.uuid4().hex[:8]}")
        os.replace(folder, old)
    os.replace(work, folder)
    if old is not None:
        shutil.rmtree(old, ignore_errors=True)


def slice_bytes(data: bytes, plate: int, *, use_cache: bool = True, repeats: int = 1,
                timeout: float = 1800, slicer: slicers.Slicer | None = None) -> SliceResult:
    """Slice (or reuse) these exact bytes, making sure at least `repeats` real slices exist.

    The slicer is the project's own (slicers.for_bytes) unless given. use_cache=False
    forces one more real slice; earlier samples of the same bytes are kept.
    """
    slicer = slicer or slicers.for_bytes(data)
    sha = hashlib.sha256(data).hexdigest()
    version = studio_version(slicer)
    folder = CACHE / "slices" / f"{sha[:24]}-p{plate}-{version}"
    missing = _rebase_missing(data, slicer)

    def result(measured: dict, samples: list[dict], wall: float, cached: bool) -> SliceResult:
        return _from_measured(measured, plate, sha, round(wall, 2), cached, folder, samples, version, missing)

    def record(measured: dict, samples: list[dict]) -> dict:
        meta = {"sha256": sha, "plate": plate, "version": version, "slicer": slicer.id,
                "created": time.time(), "samples": samples, "measured": measured}
        if slicer.rebases:
            meta["rebase_missing"] = missing
        return meta

    held = _held(folder, plate, missing) if use_cache else None
    if held is not None and len(held[0]) >= repeats:
        _mark_used(folder)   # nothing to slice: no waiting for a turn, and the record stays as it is
        return result(held[1], held[0], held[0][0]["wall_s"], True)

    with _one_at_a_time():
        # Looked at again now that the turn is this process's: another one may have sliced these
        # very bytes while this one waited (both would slice, and the second would replace the
        # first's folder under whoever was reading it)
        held = _held(folder, plate, missing)
        cached = use_cache and held is not None
        samples = list(held[0]) if held is not None else []
        if cached:
            measured = held[1]
            first_wall = samples[0]["wall_s"]
            _mark_used(folder)
        else:
            work, measured, log, wall = _run_cli(data, plate, timeout, slicer)
            gcode = work / f"plate_{plate}.gcode"
            with open(gcode, "rb") as fi, gzip.open(work / f"plate_{plate}.gcode.gz", "wb", compresslevel=6) as fo:
                shutil.copyfileobj(fi, fo)
            gcode.unlink()
            (work / "cli.log").write_text(log)
            samples.append(_sample(measured, wall))
            # The record goes in before the folder takes its place, and again after each repeat: a
            # slice stopped during a repeat keeps what was measured (it used to be sliced twice again)
            _write_meta(work, record(measured, samples))
            _install(work, folder)
            first_wall = wall
        while len(samples) < repeats:
            work, measured_n, _, wall = _run_cli(data, plate, timeout, slicer)
            shutil.rmtree(work, ignore_errors=True)
            samples.append(_sample(measured_n, wall))
            _write_meta(folder, record(measured, samples))
    return result(measured, samples, first_wall, cached)


def slice_file(path: str | os.PathLike, plate: int, **kw) -> SliceResult:
    return slice_bytes(Path(path).read_bytes(), plate, **kw)


# ---- the cache ---------------------------------------------------------------------------

def cleanup_work_dirs(max_age_s: float = 3600) -> int:
    """Remove slice folders left by a process killed mid-slice (only old ones: another process may be slicing)."""
    root = CACHE / "slices"
    if not root.exists():
        return 0
    n = 0
    for d in root.glob("work-*"):
        if d.is_dir() and time.time() - d.stat().st_mtime > max_age_s:
            shutil.rmtree(d, ignore_errors=True)
            n += 1
    return n


def _dir_size(d: Path) -> int:
    return sum(f.stat().st_size for f in d.rglob("*") if f.is_file())


def _mark_used(folder: Path) -> None:
    """Note that the cache just answered with this folder, so pruning sees it as in use. A
    file of its own: the record is written only by whoever slices, under the lock, so no
    answer from the cache can undo a sample being added at the same moment."""
    try:
        (folder / USED).touch()
    except OSError:
        pass   # the folder is going away: whoever asked finds that out by itself


def _created(d: Path) -> float:
    """When the slice was last written or last answered a request (its record's time, or the
    folder's when it has none)."""
    try:
        created = float(_read_meta(d)["created"])
    except (KeyError, TypeError, ValueError):
        created = d.stat().st_mtime
    try:
        return max(created, (d / USED).stat().st_mtime)
    except OSError:
        return created


def cache_entries() -> list[dict]:
    """Every folder in the slice cache: {"path", "name", "version", "bytes", "created", "work"}."""
    root = CACHE / "slices"
    out = []
    for d in sorted(root.iterdir()) if root.exists() else []:
        if not d.is_dir():
            continue
        work = d.name.startswith("work-")
        out.append({"path": d, "name": d.name, "version": None if work else version_of_folder(d),
                    "bytes": _dir_size(d), "created": d.stat().st_mtime if work else _created(d), "work": work})
    return out


def installed_tags() -> dict[str, str | None]:
    """The installed tag of each slicer, by slicer id."""
    return {s.id: s.tag() for s in slicers.ALL}


def prune_plan(entries: list[dict], referenced: set[str], installed: str | dict | None, days: float,
               work_age_s: float = 3600, now: float | None = None) -> list[tuple[dict, str]]:
    """What `cache --prune` removes, with why: slices of other versions of their slicer, slices
    no run uses that are older than `days`, and work folders of slices killed midway (older
    than an hour: another process may be slicing). `installed` is the installed tag of each
    slicer ({id: tag}; a bare string is Bambu Studio's). A slicer whose installed version
    isn't known keeps all its slices."""
    now = time.time() if now is None else now
    tags = installed if isinstance(installed, dict) else {"bambu": installed}
    out = []
    for e in entries:
        if e["work"]:
            if now - e["created"] > work_age_s:
                out.append((e, "left by a stopped slice"))
            continue
        slicer = slicers.of_tag(e["version"])
        current = tags.get(slicer.id)
        if current and e["version"] != current:
            out.append((e, slicers.label_of(e["version"]) if e["version"] else f"{slicer.name} unknown"))
        elif e["name"] not in referenced and now - e["created"] > days * 86400:
            out.append((e, "no run uses it"))
    return out


def remove_entries(plan: list[tuple[dict, str]]) -> int:
    """Delete these cache folders (from prune_plan). Returns the bytes freed."""
    freed = 0
    for e, _ in plan:
        shutil.rmtree(e["path"], ignore_errors=True)
        freed += e["bytes"]
    return freed


def clear_cache() -> None:
    shutil.rmtree(CACHE / "slices", ignore_errors=True)


_NOISE = ("Invalid T command (T65535)", "gl_FragColor", "sentry", "Sentry", "Not precalculated Placeable areas")


def _tail(proc: subprocess.CompletedProcess, n: int = 400) -> str:
    text = (proc.stdout or "") + (proc.stderr or "")
    lines = [l for l in text.splitlines() if l.strip() and not any(x in l for x in _NOISE)]
    return "\n".join(lines)[-n:]


_BOX = "solid box\n" + "".join(
    f" facet normal 0 0 0\n  outer loop\n" + "".join(f"   vertex {x} {y} {z}\n" for x, y, z in t) + "  endloop\n endfacet\n"
    for t in [((0, 0, 0), (10, 10, 0), (10, 0, 0)), ((0, 0, 0), (0, 10, 0), (10, 10, 0)),
              ((0, 0, 10), (10, 0, 10), (10, 10, 10)), ((0, 0, 10), (10, 10, 10), (0, 10, 10)),
              ((0, 0, 0), (10, 0, 0), (10, 0, 10)), ((0, 0, 0), (10, 0, 10), (0, 0, 10)),
              ((10, 0, 0), (10, 10, 0), (10, 10, 10)), ((10, 0, 0), (10, 10, 10), (10, 0, 10)),
              ((10, 10, 0), (0, 10, 0), (0, 10, 10)), ((10, 10, 0), (0, 10, 10), (10, 10, 10)),
              ((0, 10, 0), (0, 0, 0), (0, 0, 10)), ((0, 10, 0), (0, 0, 10), (0, 10, 10))]) + "endsolid box\n"


DEFAULTS_RETRY_S = 600   # how long a failed export of the built-in defaults stands before another try
_defaults: dict[tuple, dict] = {}          # (slicer id, its stamp, cache folder) -> its built-in defaults
_defaults_failed: dict[tuple, float] = {}  # (slicer id, version, cache folder) -> when the export last failed
_defaults_lock = threading.Lock()


def builtin_defaults(slicer: slicers.Slicer | None = None) -> dict:
    """The value the slicer gives each setting when no preset names it (its compiled-in defaults).

    System presets don't name every setting; the slicer fills the rest from
    PrintConfig.cpp. Its command line writes exactly those values when it
    exports a model without loading any preset. Read once per slicer version and
    cached (Bambu Studio's file name is unchanged from before 2.0). Empty if the
    slicer isn't installed, or if the export failed: that is remembered for ten
    minutes, not tried again for every setting looked up (five lookups started
    the slicer five times). The result is shared between callers: read it,
    don't change it.
    """
    slicer = slicer or slicers.BAMBU
    quick = (slicer.id, slicer.stamp(), str(CACHE))
    if quick in _defaults:
        return _defaults[quick]
    if not cli_path(slicer).exists() or slicer.tag() is None:
        return {}
    version = slicer.version()
    key = (slicer.id, version, str(CACHE))
    with _defaults_lock:   # one thread exports; two at once shared a temp file and one of them lost it
        if quick in _defaults:
            return _defaults[quick]
        prefix = "builtin-defaults-" if slicer is slicers.BAMBU else f"builtin-defaults-{slicer.id}-"
        path = CACHE / f"{prefix}{version}.json"
        try:
            values = json.loads(path.read_text())
        except (OSError, ValueError):
            values = None
        if not isinstance(values, dict) or not values:
            if time.monotonic() - _defaults_failed.get(key, float("-inf")) < DEFAULTS_RETRY_S:
                return {}
            values = _export_defaults(slicer)
            if not values:
                _defaults_failed[key] = time.monotonic()
                return {}
            stores.write_json(path, values, indent=None)
        if len(_defaults) > 16:
            _defaults.clear()
        _defaults[quick] = values
        return values


def _export_defaults(slicer: slicers.Slicer) -> dict:
    """The settings of a bare model exported with no preset loaded; {} when that doesn't work."""
    CACHE.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="defaults-", dir=CACHE))
    try:
        (work / "box.stl").write_text(_BOX)
        extra = ["--datadir", str(_datadir(slicer))] if slicer is slicers.SNAPMAKER else []
        subprocess.run([str(cli_path(slicer)), *extra, "--outputdir", str(work), "--export-3mf", "bare.3mf",
                        str(work / "box.stl")], cwd=work, capture_output=True, timeout=300)
        with zipfile.ZipFile(work / "bare.3mf") as z:
            values = json.loads(z.read("Metadata/project_settings.config"))
        return values if isinstance(values, dict) else {}
    except (OSError, ValueError, KeyError, subprocess.SubprocessError, *slicers.UNREADABLE):
        return {}
    finally:
        shutil.rmtree(work, ignore_errors=True)
