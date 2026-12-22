"""Plate-loading math, independent of Streamlit.

A plate configuration ("cfg") is a JSON-serialisable dict stored per set in set_logs.plate_config:
    {"layout": "symmetric" | "independent" | "single",
     "sides": [{"45": 2, "25": 1}, ...],   # symmetric: [per side]; independent: [left, right]; single: [load]
     "base": 0.0,                           # unloaded machine resistance at the time of logging
     "base_included": false}                # whether `base` is part of the recorded weight

Recorded weight = plate total (+ base only when base_included). Symmetric layouts mirror the one
listed side onto the second loading point, so their plate total is twice the side total.
"""
from __future__ import annotations

import copy
import json
from typing import Optional

LAYOUTS = ("symmetric", "independent", "single")
LAYOUT_LABELS = {
    "symmetric": "Two loading points, mirrored",
    "independent": "Two loading points, loaded separately",
    "single": "Single loading point",
}
DEFAULT_DENOMINATIONS = (45.0, 35.0, 25.0, 10.0, 5.0)


def side_labels(layout: str) -> list[str]:
    return {"symmetric": ["Per side"], "independent": ["Left", "Right"], "single": ["Load"]}[layout]


def plate_key(plate: float) -> str:
    return f"{float(plate):g}"


def empty(layout: str = "symmetric", base: float = 0.0, base_included: bool = False) -> dict:
    if layout not in LAYOUTS:
        raise ValueError(f"Unknown plate layout: {layout}")
    return {"layout": layout, "sides": [{} for _ in side_labels(layout)], "base": float(base or 0),
            "base_included": bool(base_included)}


def side_total(side: dict) -> float:
    return sum(float(p) * int(n) for p, n in side.items())


def plates_total(cfg: dict) -> float:
    totals = [side_total(s) for s in cfg["sides"]]
    return totals[0] * 2 if cfg["layout"] == "symmetric" else sum(totals)


def recorded_weight(cfg: dict) -> float:
    total = plates_total(cfg)
    if cfg.get("base_included"):
        total += float(cfg.get("base") or 0)
    return round(total, 2)


def per_side(cfg: dict) -> Optional[list[float]]:
    """Weight on each loading point, or None for a single loading point."""
    if cfg["layout"] == "single":
        return None
    totals = [side_total(s) for s in cfg["sides"]]
    return totals * 2 if cfg["layout"] == "symmetric" else totals


def has_load(cfg: Optional[dict]) -> bool:
    return bool(cfg) and recorded_weight(cfg) > 0


def adjust(cfg: dict, side: int, plate: float, delta: int) -> dict:
    """Return a copy with ``delta`` plates of ``plate`` lb added to (or removed from) one side."""
    new = copy.deepcopy(cfg)
    key = plate_key(plate)
    count = max(0, int(new["sides"][side].get(key, 0)) + delta)
    if count:
        new["sides"][side][key] = count
    else:
        new["sides"][side].pop(key, None)
    return new


def with_exercise_settings(cfg: Optional[dict], layout: str, base: float, base_included: bool) -> dict:
    """Restore a previous cfg under the exercise's current settings.

    Plates carry over only when the layout still matches; otherwise loading starts empty rather than
    guessing how plates would be redistributed.
    """
    if not cfg or cfg.get("layout") != layout:
        return empty(layout, base, base_included)
    new = copy.deepcopy(cfg)
    new["base"], new["base_included"] = float(base or 0), bool(base_included)
    return new


def describe(cfg: Optional[dict]) -> str:
    """Compact plate list, e.g. '2×45 + 25 /side' or 'L 45 · R 45 + 10'."""
    if not cfg:
        return ""

    def side_text(side: dict) -> str:
        parts = [f"{n}×{p}" if n > 1 else p
                 for p, n in sorted(side.items(), key=lambda kv: -float(kv[0])) if n]
        return " + ".join(parts) or "empty"

    sides = cfg["sides"]
    if cfg["layout"] == "symmetric":
        text = f"{side_text(sides[0])} /side"
    elif cfg["layout"] == "independent":
        text = f"L {side_text(sides[0])} · R {side_text(sides[1])}"
    else:
        text = side_text(sides[0])
    if cfg.get("base_included") and cfg.get("base"):
        text += f" + {float(cfg['base']):g} machine"
    return text


def change(previous: Optional[float], current: Optional[float]) -> Optional[tuple[float, Optional[float]]]:
    """Absolute and percentage change from the previous working weight (pct None if previous is 0)."""
    if previous is None or current is None:
        return None
    diff = round(float(current) - float(previous), 2)
    pct = round(diff / float(previous) * 100, 1) if previous else None
    return diff, pct


def dumps(cfg: Optional[dict]) -> Optional[str]:
    return json.dumps(cfg, sort_keys=True) if cfg else None


def loads(text: Optional[str]) -> Optional[dict]:
    if not text:
        return None
    try:
        cfg = json.loads(text)
    except (TypeError, ValueError):
        return None
    if not isinstance(cfg, dict) or cfg.get("layout") not in LAYOUTS or not isinstance(cfg.get("sides"), list):
        return None
    return cfg


def parse_denominations(text: str) -> list[float]:
    """'45, 35, 25' -> [45.0, 35.0, 25.0] (positive, unique, heaviest first)."""
    values = sorted({float(x) for x in text.replace(";", ",").split(",") if x.strip()}, reverse=True)
    if not values or any(v <= 0 or v > 200 for v in values):
        raise ValueError("Plate weights must be positive numbers up to 200 lb.")
    return values
