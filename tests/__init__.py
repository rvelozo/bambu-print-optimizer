"""Optional local settings for the tests, and the tests' own slice cache.

Put machine-specific values, such as the paths to your own reference projects,
in `.env.local` at the repository root (it is git-ignored):

    SLICER_OPT_V7=~/projects/my-part.3mf
    SLICER_OPT_V6_DIR=~/projects/older-version
    SLICER_OPT_CIRCLE=~/projects/multi-color.3mf

Values already set in the environment win.
"""

import os
from pathlib import Path

_LOCAL = Path(__file__).resolve().parent.parent / ".env.local"
if _LOCAL.is_file():
    for _line in _LOCAL.read_text().splitlines():
        _key, _sep, _value = _line.strip().partition("=")
        if _sep and _key and not _key.startswith("#"):
            os.environ.setdefault(_key.strip(), os.path.expanduser(_value.strip().strip('"').strip("'")))

# The tests slice into a cache of their own, next to the app's (slicer-optimizer-tests): what they
# check never depends on what the app happened to slice, and they never fill the app's cache.
# Set before anything imports slicing, which reads it once. SLICER_OPT_CACHE moves it.
if not os.environ.get("SLICER_OPT_CACHE"):
    from slicer_optimizer import paths as _paths
    _app_cache = _paths.cache_dir()
    os.environ["SLICER_OPT_CACHE"] = str(_app_cache.with_name(_app_cache.name + "-tests"))


def check_time_model(case, folder, plate, single_filament=True):
    """The ported time estimator on a slice's G-code against what Bambu Studio reported for it
    (result.json), whichever Bambu Studio sliced it. Returns (analysis, result.json's plate)."""
    import json
    from slicer_optimizer import gcode
    folder = Path(folder)
    entry = json.loads((folder / "result.json").read_text())["sliced_plates"][0]
    a = gcode.analyze(folder / f"plate_{plate}.gcode.gz")
    case.assertAlmostEqual(a.bambu_total_s, entry["total_predication"], delta=0.00005 * entry["total_predication"])
    case.assertAlmostEqual(a.bambu_model_s, entry["main_predication"], delta=0.00005 * entry["main_predication"])
    ours = a.time_by_feature(bambu=True)
    for name, t in entry["feature_type_times"].items():
        if t >= 1:
            case.assertAlmostEqual(ours.get(name, 0.0), t, delta=max(0.05, 0.0003 * t), msg=name)
    if single_filament:  # with several filaments the header also counts flushed filament
        grams = sum(f.get("total_used_g", 0.0) for f in entry.get("filaments", []))
        case.assertAlmostEqual(a.header["filament_g"], grams, delta=0.006)  # the header rounds to 0.01 g
        case.assertAlmostEqual(a.extruded_mm, a.header["filament_mm"], delta=0.02)
    return a, entry
