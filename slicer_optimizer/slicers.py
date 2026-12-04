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
import re
import zipfile
from dataclasses import dataclass
from pathlib import Path

from . import paths

# Snapmaker projects are sliced the way the app opens them: brought up to date with the
# installed system presets (see rebase.py). Bump this when that changes, so runs measured
# the old way read as another slicer version and are measured again.
REBASE = "r1"

MODEL_FILE = "3D/3dmodel.model"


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

    def version(self) -> str | None:
        return paths.studio_version() if self.id == "bambu" else paths.snapmaker_version()

    def tag(self) -> str | None:
        """How runs and cache folders record this slicer; None if it isn't installed."""
        v = self.version()
        if v is None:
            return None
        return v if self.id == "bambu" else f"{self.id}-{v}-{REBASE}"

    def setup_hint(self) -> str:
        return paths.setup_hint() if self.id == "bambu" else paths.snapmaker_setup_hint()

    def installed(self) -> bool:
        return self.version() is not None and self.cli().exists()

    def label(self) -> str:
        v = self.version()
        return f"{self.name} {v}" if v else self.name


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
    group = print_settings.get("inherits_group") or []
    if group and group[-1]:
        return group[-1]
    return print_settings.get("printer_settings_id") or None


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
    except (OSError, zipfile.BadZipFile):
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
    except (KeyError, ValueError, zipfile.BadZipFile):
        return BAMBU
    return for_project(print_settings, application(data))
