"""Goal metrics for a run: measured by the slicer, computed from the toolpaths, or proxies.

Every metric says where it comes from (catalog.json, "source"), so a proxy is
never shown as a measurement.
"""

from __future__ import annotations


SLAB_AREA = 0.5  # layers whose footprint is at least this share of the largest one form the slab


def stiffness_proxy(analysis: dict) -> float | None:
    """Bending stiffness of the part's main slab, relative to a solid slab.

    Only the part's own plastic counts (each layer's part_mm3 and part_bbox, from
    layers.build): supports, a prime tower, a skirt, a brim and priming lines are
    not the part, and counting them read a towered plate as 100 % solid whatever
    its infill, and a small part with a wide brim as its first layer alone.

    The slab is the layers whose footprint (the part's bounding box) is at least
    half the largest layer's, so a tall rib or tab on a flat part (the v7 lid's
    front bar) doesn't count as part of the plate. Material fraction per layer is
    the part's extruded volume over the volume inside its outer walls (outline_mm2
    x h), capped at 1: solid layers read 0.95-1.02, a thick bridge layer 1.4. The
    reference is the part's own outline, so less infill always reads as less
    material. (A reference taken from the densest slab layers moved with the
    infill wherever most layers have sparse infill: the v7 rails read 88/82/79 %
    at 5/15/25 % infill.) Beam theory with perfect layer bonding, about the
    slab's own neutral axis: meaningful for flat parts, and only to compare
    variants of the same part. None when a slab layer's outline isn't known, or
    when the slab holds no plastic to measure.
    """
    layers = [l for l in analysis["layers"] if l["index"] > 0 and l["h"] > 0 and l.get("part_bbox")]
    if not layers:
        return None
    area = lambda l: (l["part_bbox"][2] - l["part_bbox"][0]) * (l["part_bbox"][3] - l["part_bbox"][1])
    biggest = max(area(l) for l in layers)
    rows = [(l["z"], l["h"], l.get("part_mm3") or 0.0, l.get("outline_mm2")) for l in layers if area(l) >= SLAB_AREA * biggest]
    if not rows or any(not outline or outline <= 0 for *_, outline in rows):
        return None
    parts = [(z - h / 2, h, min(v / (outline * h), 1.0)) for z, h, v, outline in rows]
    mass = sum(f * h for _, h, f in parts)
    if mass <= 0:
        return None
    zbar = sum(f * h * zc for zc, h, f in parts) / mass
    inertia = sum(f * (h ** 3 / 12 + h * (zc - zbar) ** 2) for zc, h, f in parts)
    height = max(z for z, *_ in rows) - min(z - h for z, h, *_ in rows)
    return inertia / (height ** 3 / 12) if height > 0 else None


def filament_cost(res, fil: dict) -> float | None:
    """Each filament's grams (from Bambu's result) at its own price; None if a price is missing."""
    prices = {f["slot"]: f.get("cost_per_kg") for f in fil.get("filaments", [])}
    grams = getattr(res, "filament_g", None) or {}
    if grams and prices:
        if any(prices.get(slot) is None for slot in grams):
            return None
        return sum(g * prices[slot] / 1000.0 for slot, g in grams.items())
    c = fil.get("cost_per_kg")
    return res.grams * c / 1000.0 if c else None


def run_metrics(res, analysis: dict) -> dict:
    fil = analysis.get("filament") or {}
    stiff = stiffness_proxy(analysis)
    return {
        "time_s": res.total_s,
        "grams": res.grams,
        "cost": filament_cost(res, fil),
        "stiffness": None if stiff is None else round(stiff * 100, 2),
        "near_cap_s": analysis["flow"]["near_cap_s"] if analysis["flow"]["cap"] else None,
    }
