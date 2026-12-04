#!/usr/bin/env python3
"""Rebuild slicer_optimizer/snapmaker_option_kinds.json from Snapmaker Orca's source.

Which settings a process, filament or printer preset holds is compiled into the
slicer (Preset.cpp lists them; PrintConfig.cpp adds the per-extruder keys, which
printer presets hold). The re-base needs these lists to give each preset file
only its own settings' built-in defaults.

usage: python3 tools/extract_option_kinds.py [TAG]   (default v2.4.2; reads GitHub)
"""

import json
import re
import sys
import urllib.request
from pathlib import Path

TAG = sys.argv[1] if len(sys.argv) > 1 else "v2.4.2"
BASE = f"https://raw.githubusercontent.com/Snapmaker/OrcaSlicer/{TAG}/src/libslic3r/"
SKIP = {"compatible_printers", "compatible_printers_condition", "inherits"}


def fetch(name: str) -> str:
    with urllib.request.urlopen(BASE + name, timeout=60) as r:
        return r.read().decode("utf-8")


def array(src: str, name: str) -> list[str]:
    m = re.search(r"static std::vector<std::string> " + name + r"\s*\{(.*?)\};", src, re.S)
    if not m:
        raise SystemExit(f"{name} not found")
    return re.findall(r'"([^"]+)"', re.sub(r"//[^\n]*", "", m.group(1)))


def main() -> None:
    preset, config = fetch("Preset.cpp"), fetch("PrintConfig.cpp")
    m = re.search(r"m_extruder_option_keys = \{(.*?)\};", config, re.S)
    extruder = re.findall(r'"([^"]+)"', re.sub(r"//[^\n]*", "", m.group(1)))
    machine = array(preset, "s_Preset_printer_options") + array(preset, "s_Preset_machine_limits_options")
    out = {
        "source": f"Snapmaker/OrcaSlicer {TAG}: s_Preset_print_options, s_Preset_filament_options, "
                  "s_Preset_printer_options + s_Preset_machine_limits_options (src/libslic3r/Preset.cpp) and "
                  "m_extruder_option_keys (src/libslic3r/PrintConfig.cpp). Regenerate with tools/extract_option_kinds.py.",
        "process": [k for k in array(preset, "s_Preset_print_options") if k not in SKIP],
        "filament": [k for k in array(preset, "s_Preset_filament_options") if k not in SKIP],
        "machine": [k for k in machine if k not in SKIP] + [k for k in extruder if k not in machine],
    }
    dest = Path(__file__).resolve().parent.parent / "slicer_optimizer" / "snapmaker_option_kinds.json"
    dest.write_text(json.dumps(out, indent=1))
    print(dest, {k: len(out[k]) for k in ("process", "filament", "machine")})


if __name__ == "__main__":
    main()
