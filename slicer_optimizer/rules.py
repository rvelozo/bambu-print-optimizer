"""Project rules: settings that must hold everywhere, and features a slice must not contain.

Rules come from a JSON file next to the project: either "<project>.rules.json"
or "slicer-rules.json" in the same folder, or one passed explicitly:

    {
      "require": {"enable_support": "0"},
      "forbid_features": ["Support"]
    }

"require" is checked against the print-wide value and every per-object and
per-part override. Where a setting holds one value per nozzle variant (speeds
on a P2S: Standard, High Flow, ...), the value for the installed variant is the
one that counts; a filament setting is checked for every filament slot.
"forbid_features" is checked against a slice's time per feature; a name matches
any feature that starts with it ("Support" also catches "Support interface").
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

from .slicing import SliceResult
from .project3mf import Project


@dataclass
class Rules:
    require: dict[str, str] = field(default_factory=dict)
    forbid_features: list[str] = field(default_factory=list)
    source: Path | None = None

    @property
    def empty(self) -> bool:
        return not self.require and not self.forbid_features


@dataclass
class Finding:
    level: str  # "error" breaks a rule; "warning" deserves a look; "info" is context
    where: str
    message: str


def find_rules_file(project_path: Path) -> Path | None:
    for cand in (project_path.with_suffix(".rules.json"), project_path.parent / "slicer-rules.json"):
        if cand.exists():
            return cand
    return None


def _rule_value(v) -> str:
    """A required value as the project files write it: true and false are "1" and "0" there."""
    if isinstance(v, bool):
        return "1" if v else "0"
    return str(v)


def load_rules(project_path: Path, explicit: Path | None = None) -> Rules:
    path = explicit or find_rules_file(project_path)
    if path is None:
        return Rules()
    try:
        data = json.loads(Path(path).read_text())
    except ValueError as e:
        raise ValueError(f"{path} is not valid JSON: {e}") from None
    if not isinstance(data, dict):
        raise ValueError(f'{path}: the rules must be a JSON object like {{"require": {{...}}, "forbid_features": [...]}}')
    unknown = set(data) - {"require", "forbid_features"}
    if unknown:
        raise ValueError(f"{path}: unknown rule section(s) {', '.join(sorted(unknown))}")
    require, forbid = data.get("require", {}), data.get("forbid_features", [])
    if not isinstance(require, dict) or any(isinstance(v, (dict, list)) or v is None for v in require.values()):
        raise ValueError(f'{path}: "require" must be an object of setting: value, like {{"enable_support": "0"}}')
    if not isinstance(forbid, list) or not all(isinstance(f, str) and f for f in forbid):
        raise ValueError(f'{path}: "forbid_features" must be a list of feature names, like ["Support"]')
    return Rules({k: _rule_value(v) for k, v in require.items()}, list(forbid), Path(path))


def _print_wide(project: Project, key: str) -> list[str]:
    """The print-wide values of a setting that apply on this printer.

    A process or printer setting can hold one value per nozzle variant; only the installed
    variant's is sliced with (Bambu's own 0.20mm Standard @BBL P2S has outer wall speeds
    200, 500, 500, and "200" is what a P2S with the standard nozzle prints at). A filament
    setting holds one value per slot, or per slot and variant: every slot counts."""
    value = project.used(key)
    if not isinstance(value, list):
        return [str(value)]
    slots = len(project.print_settings.get("filament_settings_id") or [])
    variants = len(project.variants()) or 1
    if project.presets.group(key) == "filament":
        if variants > 1 and slots and len(value) == slots * variants:
            return [str(value[s * variants + project.variant_index()]) for s in range(slots)]
        return [str(x) for x in value]
    active = project.active(value)
    return [str(x) for x in active] if isinstance(active, list) else [str(active)]


def _override(project: Project, value: str) -> list[str]:
    """An object's or part's own values that apply: per-variant vectors look like "80%,nil,nil"
    (nil: not set for that variant)."""
    parts = str(value).split(",")
    variants = len(project.variants())
    if variants > 1 and len(parts) == variants:
        parts = [parts[project.variant_index()]]
    return [x for x in parts if x != "nil"]


def check_settings(project: Project, rules: Rules) -> list[Finding]:
    out: list[Finding] = []
    for key, want in rules.require.items():
        if not project.has_key(key):
            out.append(Finding("warning", "rules", f"{key} is not a setting in this project (typo?)"))
            continue
        got = _print_wide(project, key)
        if any(v != want for v in got):
            out.append(Finding("error", "print-wide", f"{key} = {', '.join(got)} (rule: {want})"))
        for o in project.objects:
            where = f"plate {project.plate_of(o.id)}, {o.label}"
            if key in o.overrides and any(v != want for v in _override(project, o.overrides[key])):
                out.append(Finding("error", where, f"{key} = {o.overrides[key]} set on the object (rule: {want})"))
            for p in o.parts:
                if key in p.overrides and any(v != want for v in _override(project, p.overrides[key])):
                    out.append(Finding("error", f"{where}, part {p.id}",
                                       f"{key} = {p.overrides[key]} set on the part (rule: {want})"))

    # Not rules, but worth knowing about in any project.
    if "enable_support" not in rules.require:
        if project.print_settings.get("enable_support") == "1":
            out.append(Finding("warning", "print-wide", "supports are enabled"))
        for o in project.objects:
            if o.overrides.get("enable_support") == "1":
                out.append(Finding("warning", f"plate {project.plate_of(o.id)}, {o.label}",
                                   "supports are enabled on this object"))
    for o in project.objects:
        for p in o.parts:
            shadowed = sorted(set(p.overrides) & set(o.overrides))
            if shadowed:
                out.append(Finding("info", f"{o.label}, part {p.id}",
                                   f"part-level value wins over the object's for: {', '.join(shadowed)}"))
    return out


def check_slice(result: SliceResult, rules: Rules, feature_s: dict[str, float] | None = None) -> list[Finding]:
    """The forbidden features a slice contains. `feature_s`: its time per feature when the
    slicer reported none (Snapmaker Orca), from this tool's reading of the G-code. With no
    times at all the rule can't be checked, and that is said rather than passed."""
    features = feature_s if feature_s is not None else result.feature_s
    out = []
    if rules.forbid_features and not features:
        # an error, not a pass: a check that couldn't be made must not read as "the rule holds"
        return [Finding("error", f"plate {result.plate}",
                        "no time per feature for this slice, so forbidden features can't be checked")]
    for name in rules.forbid_features:
        hits = {k: v for k, v in features.items() if k.startswith(name) and v > 0}
        if hits:
            detail = ", ".join(f"{k} {v:.0f} s" for k, v in hits.items())
            out.append(Finding("error", f"plate {result.plate}", f"slice contains {detail} (rule: no {name})"))
    return out
