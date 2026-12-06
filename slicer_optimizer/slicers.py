"""The slicers the app drives, and which one a project belongs to.

Bambu Studio slices projects for Bambu Lab printers, as before 2.0. Snapmaker
Orca (an OrcaSlicer fork) slices projects for Snapmaker printers such as the U1.
A project goes to Bambu Studio whenever Bambu Studio has its printer, so every
existing project keeps its slicer and its cached slices; otherwise to Snapmaker
Orca if its Snapmaker presets have the printer. The 3MF's Application line
decides when neither has it.

Runs and cache folders record a slicer by its tag: Bambu Studio's bare version
(02.08.02.61, as before 2.0) or "snapmaker-<version>-<REBASE>".
"""

from __future__ import annotations

import io
import os
import re
import time
import zipfile
import zlib
from dataclasses import dataclass
from pathlib import Path

from . import paths

# Snapmaker projects are sliced the way the app opens them: brought up to date with the
# installed system presets (see rebase.py). Bump this when that changes, so runs measured
# the old way read as another slicer version and are measured again.
REBASE = "r1"

MODEL_FILE = "3D/3dmodel.model"
# What reading a zip entry raises when the file is damaged or made to be: a broken archive or
# deflate stream, a compression method Python lacks, an encrypted entry, a file cut short
UNREADABLE = (OSError, zipfile.BadZipFile, zlib.error, NotImplementedError, RuntimeError, EOFError)


@dataclass(frozen=True)
class Slicer:
    id: str
    name: str
    vendor: str       # the profile vendor folder that holds this slicer's own printers
    rebases: bool     # projects are brought up to date with the installed presets, as the app does

    def app(self) -> Path:
        return paths.studio_app() if self.id == "bambu" else paths.snapmaker_app()

    def cli(self) -> Path:
        return paths.studio_cli() if self.id == "bambu" else paths.snapmaker_cli()

    def profiles(self) -> Path:
        return paths.studio_profiles() if self.id == "bambu" else paths.snapmaker_profiles()

    @property
    def _env(self) -> str:
        """The prefix of this slicer's environment variables (BAMBU_STUDIO_CLI, ...)."""
        return "BAMBU_STUDIO" if self.id == "bambu" else "SNAPMAKER_ORCA"

    def needs_version(self) -> str | None:
        """The variable that moved this slicer's program (or, for a slicer that re-bases, its
        presets) away from the app, when no version was given with it; None otherwise.

        Slices are cached and compared per version. The version otherwise comes from the app
        in /Applications, which says nothing about a program or presets pointed elsewhere:
        its slices would be filed under the wrong version."""
        if os.environ.get(f"{self._env}_VERSION"):
            return None
        moved = [f"{self._env}_CLI"] + ([f"{self._env}_PROFILES"] if self.rebases else [])
        return next((name for name in moved if os.environ.get(name)), None)

    def version(self) -> str | None:
        if self.needs_version():
            return None
        return paths.studio_version() if self.id == "bambu" else paths.snapmaker_version()

    def stamp(self) -> tuple:
        """Changes when this slicer is installed, updated, removed or pointed elsewhere, without
        opening anything: what was read from its presets is good for as long as this holds.

        Its parts are what the tag and the presets come from: the version given by hand, the
        app's Info.plist (rewritten by every update) and the presets folder. Looked at once a
        second at most (STAMP_S): a page asks hundreds of times while it is put together."""
        now = time.monotonic()
        held = _stamps.get(self.id)
        if held is None or now - held[0] > STAMP_S:
            look = (os.environ.get(f"{self._env}_VERSION"), os.environ.get(f"{self._env}_CLI"),
                    _stat(self.app() / "Contents" / "Info.plist"), str(self.profiles()), _stat(self.profiles()))
            held = _stamps[self.id] = (now, look)
        return held[1]

    def tag(self) -> str | None:
        """How runs and cache folders record this slicer; None if it isn't installed."""
        v = self.version()
        if v is None:
            return None
        return v if self.id == "bambu" else f"{self.id}-{v}-{REBASE}"

    def setup_hint(self) -> str:
        moved = self.needs_version()
        if moved:
            return (f"{moved} is set, so set {self._env}_VERSION too: slices are kept per version, and nothing "
                    "else says which version that is")
        return paths.setup_hint() if self.id == "bambu" else paths.snapmaker_setup_hint()

    def installed(self) -> bool:
        return self.version() is not None and self.cli().exists()

    def label(self) -> str:
        v = self.version()
        return f"{self.name} {v}" if v else self.name


STAMP_S = 1.0   # how long a look at a slicer's files stands (Slicer.stamp)
_stamps: dict[str, tuple[float, tuple]] = {}


def forget_stamps() -> None:
    """Look at the slicers' files again on the next question (tests that move them use this)."""
    _stamps.clear()


def _stat(path: Path) -> tuple | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return (st.st_ino, st.st_mtime_ns, st.st_size)


BAMBU = Slicer("bambu", "Bambu Studio", "BBL", False)
SNAPMAKER = Slicer("snapmaker", "Snapmaker Orca", "Snapmaker", True)
ALL = (BAMBU, SNAPMAKER)
BY_ID = {s.id: s for s in ALL}

_TAG = re.compile(r"(?P<id>[a-z]+)-(?P<version>.+?)(?:-(?P<rebase>r\d+))?")


def of_tag(tag: str | None) -> Slicer:
    """The slicer a run or cache folder was measured with (a bare version is Bambu Studio's)."""
    m = _TAG.fullmatch(tag or "")
    if m and m.group("id") in BY_ID:
        return BY_ID[m.group("id")]
    return BAMBU


def label_of(tag: str | None) -> str:
    """'Bambu Studio 02.08.02.61', 'Snapmaker Orca 2.4.2'."""
    if not tag:
        return "an unknown slicer"
    m = _TAG.fullmatch(tag)
    if m and m.group("id") in BY_ID:
        return f"{BY_ID[m.group('id')].name} {m.group('version')}"
    return f"Bambu Studio {tag}"


def printer_name(print_settings: dict) -> str | None:
    """The system printer preset a project is based on (its parent when it's a user preset)."""
    group = print_settings.get("inherits_group")
    if isinstance(group, list) and group and isinstance(group[-1], str) and group[-1]:
        return group[-1]
    name = print_settings.get("printer_settings_id")
    return name if isinstance(name, str) and name else None   # anything else is a damaged file


def has_printer(slicer: Slicer, print_settings: dict) -> bool:
    """Whether the slicer's own vendor folder has the project's printer preset."""
    from . import presets
    name = printer_name(print_settings)
    return bool(name) and presets.find("machine", name, slicer, vendor_only=True) is not None


def application(data: bytes | None = None, path: str | Path | None = None) -> str | None:
    """The 3MF's <metadata name="Application"> ("BambuStudio-02.08.02.61", "Snapmaker_Orca-2.4.0")."""
    try:
        with zipfile.ZipFile(io.BytesIO(data) if data is not None else path) as z:
            if MODEL_FILE not in z.namelist():
                return None
            with z.open(MODEL_FILE) as f:
                head = f.read(65536).decode("utf-8", errors="replace")
    except UNREADABLE:
        return None
    m = re.search(r'<metadata name="Application">([^<]*)</metadata>', head)
    return m.group(1).strip() if m else None


def for_project(print_settings: dict, app_name: str | None = None) -> Slicer:
    if has_printer(BAMBU, print_settings):
        return BAMBU
    if has_printer(SNAPMAKER, print_settings):
        return SNAPMAKER
    if app_name and app_name.lower().startswith("snapmaker"):
        return SNAPMAKER
    return BAMBU


def for_bytes(data: bytes) -> Slicer:
    import json
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            print_settings = json.loads(z.read("Metadata/project_settings.config"))
    except (KeyError, ValueError, RecursionError, *UNREADABLE):
        return BAMBU
    if not isinstance(print_settings, dict):
        return BAMBU
    return for_project(print_settings, application(data))
